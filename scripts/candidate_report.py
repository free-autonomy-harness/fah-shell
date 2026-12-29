#!/usr/bin/env python3
"""Harness² candidate report (slice 1) for a two-candidate run directory.

Reads a run directory of the Harness² "two candidates + final assembler"
stage, validates it, and writes a machine-readable JSON report plus a
markdown table.  The script is a pure reader: patches are measured and
hashed, never executed, and no network call is made.

Run directory layout (exactly two candidates)::

    <run-dir>/
      A/
        patch.diff
        meta.json          # {"model": "...", "strategy": "...",
                           #  "verify": {"verdict": "pass"|"fail",
                           #             "attempts": <int >= 0>}}
      B/
        patch.diff
        meta.json
      assembler/           # optional assembler output
        meta.json          # optional: {"model": "...", "strategy": "..."}
                           # model must be a non-empty string and must
                           # differ from both candidate models
        decision.md        # DECISION: own_version + rationale
        patch.diff         # final patch: required (non-empty) for
                           # own_version, absent/empty only when the
                           # decision is missing/unsupported (fallback)

Validation is fail-closed: anything other than exactly the candidates ``A``
and ``B`` with distinct ``model`` and ``strategy`` values and non-empty
patches exits with code 2 and writes nothing.  The same applies to a
malformed ``assembler/meta.json`` or an assembler model equal to one of the
candidate models: the assembler must be a distinct model.

The assembler ``DECISION`` line is parsed strictly as data (never as an
instruction) and kept verbatim in ``decision_raw``.  The assembler contract
is ``DECISION: own_version``: the assembler always publishes its own
non-empty final patch instead of reusing a candidate patch as is.  A
missing, conflicting or unsupported decision falls back to a deterministic
ranking:

    verify pass > fail, then attempts ascending, then patch size
    ascending, then candidate name ascending.

The fallback winner is written as ``fallback_decision`` (only when the
fallback is actually used; ``decision``/``decision_source`` always describe
the effective decision).

``build_report`` also emits an additive ``comparison`` block (schema
unchanged): a deterministic A/B/assembler comparison derived only from the
validated report data (verify verdicts, attempts-free patch sha256 equality).
The exact rules are documented on ``build_comparison``; ``render_markdown``
prints the block as a ``## Comparison`` section.

Outputs (inside ``--out``):
  - ``candidate_report.json`` -- schema ``harness2-candidate-report/v1``;
  - ``candidate_report.md``   -- markdown summary and candidate table.

Secrets: values of ``*_KEY``/``*_TOKEN``/``*_SECRET`` environment variables
and credential-shaped tokens are redacted from every string in both outputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_support import redact_obj, redact_text  # noqa: E402

SCHEMA = "harness2-candidate-report/v1"
CANDIDATE_NAMES = ("A", "B")
# The assembler always writes its own improved final version; taking a
# candidate patch as is (the retired A|B choices) is no longer a decision.
DECISIONS = ("own_version",)
VERDICTS = ("pass", "fail")
ASSEMBLER_DIR = "assembler"
META_FILE = "meta.json"
PATCH_FILE = "patch.diff"
DECISION_FILE = "decision.md"
JSON_NAME = "candidate_report.json"
MARKDOWN_NAME = "candidate_report.md"

# Run directories are untrusted container output: every read is bounded and
# fail-closed.  Limits mirror the neighboring harness readers (usage.py,
# extract_lesson.py, harness2_report.py, ab_benchmark.py) and are patchable
# in tests: meta.json is a few hundred bytes, 4 MiB and depth 100 leave a
# wide margin; 1 MiB covers long DECISION rationales; patches are streamed
# in small chunks and capped at 64 MiB (memory stays flat, absurd inputs are
# refused instead of being materialised).
MAX_JSON_FILE_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 100
MAX_TEXT_FILE_BYTES = 1 * 1024 * 1024
MAX_PATCH_FILE_BYTES = 64 * 1024 * 1024
PATCH_STREAM_CHUNK_BYTES = 64 * 1024

# DECISION is a data marker at the start of a line; only the first token is
# the decision, the rest of the line (if any) is kept in the raw text.
DECISION_RE = re.compile(r"^[ \t]*DECISION[ \t]*:[ \t]*(\S+)")


class ReportError(Exception):
    """Fail-closed input error; the CLI turns it into exit code 2."""


_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


# --------------------------------------------------------------------------- helpers
def _safe_text(value: str) -> str:
    """Заменить lone surrogate на U+FFFD: строка остаётся валидным UTF-8.

    JSON допускает escape вида ``"\\ud800"``, но такая строка не кодируется в
    UTF-8 и позже роняет запись отчёта/печать. Замена (как ``errors=replace``
    при чтении внешних данных) сохраняет длину смыслового текста и не даёт
    трейсбека; валидный unicode не меняется. (Эталон: harness_bench._safe_text.)
    """
    return _SURROGATE_RE.sub("\ufffd", value)


def _safe_obj(value: Any) -> Any:
    """Рекурсивно применить ``_safe_text`` ко всем строкам отчёта."""
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, list):
        return [_safe_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_safe_obj(item) for item in value)
    if isinstance(value, dict):
        return {
            (_safe_text(key) if isinstance(key, str) else key): _safe_obj(item)
            for key, item in value.items()
        }
    return value


def _is_safe_regular_file(path: Path, root: Path) -> bool:
    """True только для обычного файла внутри root без symlink-компонентов.

    run_dir — недоверенный вход: symlink вместо meta.json/patch.diff/
    decision.md (или symlink-родитель) читал бы файл вне run_dir (утечка
    содержимого в отчёт). Fail-closed, как ``usage._is_safe_usage_path``
    и ``shell_support.safe_extract_zip``: symlink-файл, любой symlink-
    родитель или выход resolve() за пределы root отсекаются.
    """
    try:
        if path.is_symlink() or not path.is_file():
            return False
        rel = path.relative_to(root)
        current = root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                return False
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _require_safe_file(path: Path, root: Path) -> None:
    """Fail closed if ``path`` под ``root`` — symlink/выход наружу."""
    if not _is_safe_regular_file(path, root):
        raise ReportError(f"unsafe path (symlink or outside run dir): {path}")


class _ReadTooLarge(OSError):
    """Bounded read exceeded its byte cap (fail-closed, no full read)."""


def _open_regular_nofollow(path: Path) -> int:
    """Open ``path`` read-only without following symlinks or blocking on FIFOs.

    Complements ``_require_safe_file`` against a symlink swap between the
    walk check and the open: ``O_NOFOLLOW`` turns a swapped symlink into
    ELOOP, ``O_NONBLOCK`` keeps a FIFO from blocking, and the ``fstat``
    check confirms the opened descriptor is a regular file.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_bounded(path: Path, limit: int) -> bytes:
    """Read at most ``limit`` bytes: ``limit + 1`` are requested, never more.

    An oversized file is refused before its content is materialised in
    memory, including a file that grows after a previous stat.
    """
    fd = _open_regular_nofollow(path)
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise _ReadTooLarge(f"file exceeds {limit} bytes")
    return raw


def _too_deep(value: Any) -> bool:
    """True if the parsed JSON structure is nested deeper than the cap.

    Iterative (no recursion) so a hostile document cannot exhaust the stack
    here; matches the guard used by usage.py / extract_lesson.py.
    """
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            return True
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
    return False


def _read_json(path: Path, root: Path) -> Any:
    _require_safe_file(path, root)
    try:
        raw = _read_bounded(path, MAX_JSON_FILE_BYTES)
    except FileNotFoundError as exc:
        raise ReportError(f"missing: {path}") from exc
    except OSError as exc:
        raise ReportError(f"unreadable {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReportError(f"unreadable {path}: {exc}") from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReportError(f"invalid JSON in {path}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        # ValueError ловит лимит int (5000+ цифр), RecursionError — глубоко
        # вложенный JSON: fail-closed без traceback.
        raise ReportError(f"unreadable {path}: {exc}") from exc
    if _too_deep(value):
        raise ReportError(
            f"unreadable {path}: JSON nested deeper than {MAX_JSON_DEPTH} levels"
        )
    return value


def _non_empty_str(meta: dict, key: str, where: Path) -> str:
    value = meta.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{where}: '{key}' must be a non-empty string")
    return value.strip()


def _verify(meta: dict, where: Path) -> dict:
    verify = meta.get("verify")
    if not isinstance(verify, dict):
        raise ReportError(f"{where}: 'verify' must be an object with verdict/attempts")
    verdict = verify.get("verdict")
    if not isinstance(verdict, str) or verdict.strip().lower() not in VERDICTS:
        raise ReportError(
            f"{where}: 'verify.verdict' must be one of {'/'.join(VERDICTS)}"
        )
    attempts = verify.get("attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        raise ReportError(f"{where}: 'verify.attempts' must be a non-negative integer")
    return {"verdict": verdict.strip().lower(), "attempts": attempts}


def _stream_patch(path: Path, limit: int) -> dict:
    """Measure and hash a patch in bounded chunks; never hold it in memory.

    The returned values are byte-identical to ``len(raw)``,
    ``len(raw.splitlines())`` and ``sha256(raw)`` for a fully read file
    (``bytes.splitlines`` only breaks on CR/LF/CRLF).  Exceeding ``limit``
    raises ``_ReadTooLarge`` before more than ``limit + 1`` bytes are read.
    """
    digest = hashlib.sha256()
    size = 0
    breaks = 0
    prev_cr = False
    last_byte: int | None = None
    non_whitespace = False
    fd = _open_regular_nofollow(path)
    with os.fdopen(fd, "rb") as fh:
        while True:
            remaining = limit + 1 - size
            chunk = fh.read(min(PATCH_STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise _ReadTooLarge(f"file exceeds {limit} bytes")
            digest.update(chunk)
            breaks += (
                chunk.count(b"\n") + chunk.count(b"\r") - chunk.count(b"\r\n")
            )
            if prev_cr and chunk[:1] == b"\n":
                # CRLF split across the chunk boundary is one line break.
                breaks -= 1
            prev_cr = chunk.endswith(b"\r")
            last_byte = chunk[-1]
            if not non_whitespace and chunk.strip():
                non_whitespace = True
    # bytes.splitlines() semantics: a trailing CR/LF does not open a new
    # line, an empty file has zero lines, and all other files end with a
    # final (possibly empty) line after the last break.
    lines = 0 if size == 0 else breaks + (0 if last_byte in (10, 13) else 1)
    return {
        "bytes": size,
        "lines": lines,
        "sha256": digest.hexdigest(),
        "empty": not non_whitespace,
    }


def _patch_summary(path: Path, root: Path) -> dict:
    """Size/hash of a candidate patch; empty patches fail closed."""
    _require_safe_file(path, root)
    try:
        stats = _stream_patch(path, MAX_PATCH_FILE_BYTES)
    except FileNotFoundError as exc:
        raise ReportError(f"missing: {path}") from exc
    except OSError as exc:
        raise ReportError(f"unreadable {path}: {exc}") from exc
    if stats["empty"]:
        raise ReportError(f"empty patch: {path}")
    return {
        "bytes": stats["bytes"],
        "lines": stats["lines"],
        "sha256": stats["sha256"],
    }


# --------------------------------------------------------------------------- input
def collect_candidates(run_dir: Path) -> list[dict]:
    """Read and validate exactly the candidates A and B (fail closed)."""
    if not run_dir.is_dir():
        raise ReportError(f"run dir not found: {run_dir}")
    try:
        entries = sorted(run_dir.iterdir(), key=lambda entry: entry.name)
    except OSError as exc:
        raise ReportError(f"unreadable run dir {run_dir}: {exc}") from exc

    names: list[str] = []
    for entry in entries:
        if not entry.is_dir() or entry.name == ASSEMBLER_DIR:
            continue
        meta_entry = entry / META_FILE
        patch_entry = entry / PATCH_FILE
        if (
            meta_entry.exists()
            or patch_entry.exists()
            or meta_entry.is_symlink()
            or patch_entry.is_symlink()
        ):
            names.append(entry.name)

    if len(names) != 2:
        found = f" ({', '.join(names)})" if names else ""
        raise ReportError(f"expected exactly 2 candidates, found {len(names)}{found}")
    if set(names) != set(CANDIDATE_NAMES):
        raise ReportError(
            "candidate directories must be named A and B, "
            f"found: {', '.join(names)}"
        )

    candidates: list[dict] = []
    for name in CANDIDATE_NAMES:
        base = run_dir / name
        meta_path = base / META_FILE
        meta = _read_json(meta_path, run_dir)
        if not isinstance(meta, dict):
            raise ReportError(f"{meta_path}: meta.json must be a JSON object")
        candidates.append(
            {
                "name": name,
                "model": _non_empty_str(meta, "model", meta_path),
                "strategy": _non_empty_str(meta, "strategy", meta_path),
                "verify": _verify(meta, meta_path),
                "patch": _patch_summary(base / PATCH_FILE, run_dir),
            }
        )

    if candidates[0]["model"] == candidates[1]["model"]:
        raise ReportError("candidates must use different models")
    if candidates[0]["strategy"] == candidates[1]["strategy"]:
        raise ReportError("candidates must use different strategies")
    return candidates


def read_assembler(run_dir: Path) -> dict | None:
    """Read the optional assembler output; invalid output never decides.

    A malformed ``assembler/meta.json`` is an input error (ReportError), not
    an invalid decision: provenance is harness metadata, not model output.
    """
    assembler_dir = run_dir / ASSEMBLER_DIR
    decision_path = assembler_dir / DECISION_FILE
    patch_path = assembler_dir / PATCH_FILE
    meta_path = assembler_dir / META_FILE
    decision_exists = decision_path.is_file() or decision_path.is_symlink()
    patch_exists = patch_path.is_file() or patch_path.is_symlink()
    meta_exists = meta_path.exists() or meta_path.is_symlink()
    if not decision_exists and not patch_exists and not meta_exists:
        return None

    meta: dict | None = None
    if meta_exists:
        raw_meta = _read_json(meta_path, run_dir)
        if not isinstance(raw_meta, dict):
            raise ReportError(f"{meta_path}: meta.json must be a JSON object")
        meta = {"model": _non_empty_str(raw_meta, "model", meta_path)}
        strategy = raw_meta.get("strategy")
        if strategy is not None:
            if not isinstance(strategy, str) or not strategy.strip():
                raise ReportError(
                    f"{meta_path}: 'strategy' must be a non-empty string when present"
                )
            meta["strategy"] = strategy.strip()
        else:
            meta["strategy"] = None

    notes: list[str] = []
    text = ""
    if decision_exists:
        _require_safe_file(decision_path, run_dir)
        try:
            raw = _read_bounded(decision_path, MAX_TEXT_FILE_BYTES)
        except FileNotFoundError as exc:
            raise ReportError(f"missing: {decision_path}") from exc
        except OSError as exc:
            raise ReportError(f"unreadable {decision_path}: {exc}") from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReportError(f"unreadable {decision_path}: {exc}") from exc

    lines = text.splitlines()
    matches = [
        (index, line, match.group(1))
        for index, line in enumerate(lines)
        if (match := DECISION_RE.match(line))
    ]
    tokens = {token for _, _, token in matches}
    decision = next(iter(tokens)) if len(tokens) == 1 else None
    if len(tokens) > 1:
        notes.append("conflicting DECISION lines")
    elif not matches and decision_exists and text:
        notes.append(f"no DECISION line in {ASSEMBLER_DIR}/{DECISION_FILE}")
    if decision is not None and decision not in DECISIONS:
        notes.append(f"unsupported DECISION value: {decision}")
        decision = None

    patch: dict | None = None
    patch_error = False
    if patch_exists:
        _require_safe_file(patch_path, run_dir)
        try:
            patch = _stream_patch(patch_path, MAX_PATCH_FILE_BYTES)
        except OSError as exc:
            notes.append(f"unreadable assembler patch: {exc}")
            patch_error = True

    valid = False
    final_patch_source: str | None = None
    if decision == "own_version":
        if patch is None or patch["empty"]:
            notes.append("DECISION own_version requires a non-empty assembler patch")
        else:
            valid = True
            final_patch_source = "assembler"
    if patch_error:
        valid = False

    matched_indexes = {index for index, _, _ in matches}
    rationale = "\n".join(
        line for index, line in enumerate(lines) if index not in matched_indexes
    ).strip()

    return {
        "present": True,
        "valid": valid,
        "model": meta["model"] if meta else None,
        "strategy": meta["strategy"] if meta else None,
        "decision": decision,
        "decision_raw": matches[0][1] if matches else None,
        "rationale": rationale or None,
        "patch": patch,
        "final_patch_source": final_patch_source,
        "notes": notes,
    }


# --------------------------------------------------------------------------- report
def rank_candidates(candidates: list[dict]) -> list[dict]:
    """Deterministic fallback order: verify pass > fail, attempts, size, name."""

    def sort_key(candidate: dict) -> tuple:
        return (
            0 if candidate["verify"]["verdict"] == "pass" else 1,
            candidate["verify"]["attempts"],
            candidate["patch"]["bytes"],
            candidate["name"],
        )

    ranking = []
    for rank, candidate in enumerate(sorted(candidates, key=sort_key), start=1):
        ranking.append(
            {
                "rank": rank,
                "name": candidate["name"],
                "verify": candidate["verify"]["verdict"],
                "attempts": candidate["verify"]["attempts"],
                "patch_bytes": candidate["patch"]["bytes"],
            }
        )
    return ranking


def _candidate_verdict(candidate: dict | None) -> str | None:
    """Normalized verify verdict of one candidate, or None when missing."""
    if not isinstance(candidate, dict):
        return None
    verify = candidate.get("verify")
    if not isinstance(verify, dict):
        return None
    verdict = verify.get("verdict")
    if isinstance(verdict, str) and verdict.strip().lower() in VERDICTS:
        return verdict.strip().lower()
    return None


def _candidate_patch_sha256(candidate: dict | None) -> str | None:
    """Patch sha256 of one candidate; a missing patch has no hash (None).

    An explicitly empty patch (``bytes == 0``) without a stored hash is not
    treated as missing: its computed sha256 (hash of empty bytes) is used.
    """
    if not isinstance(candidate, dict):
        return None
    patch = candidate.get("patch")
    if not isinstance(patch, dict):
        return None
    sha = patch.get("sha256")
    if isinstance(sha, str) and sha:
        return sha
    size = patch.get("bytes")
    if isinstance(size, int) and not isinstance(size, bool) and size == 0:
        return hashlib.sha256(b"").hexdigest()
    return None


def build_comparison(
    candidates: list[dict],
    assembler: dict | None,
    decision_source: str | None,
) -> dict:
    """Deterministic A/B/assembler comparison derived only from report data.

    Pure data computation: only validated fields already present in the
    report are inspected (verify verdicts and patch sha256 values); nothing
    is executed, read or fetched.

    Rules (fail-closed on missing data):

    - ``candidates_agree`` is true only when both candidates exist, their
      verify verdicts are equal, and -- when both patch sha256 values are
      present -- those sha256 values are also equal.  If either patch hash
      is absent (None), agreement falls back to the verdict comparison only
      and ``summary`` names the candidate with the missing patch.  Missing
      or invalid verdicts never agree.
    - ``assembler_vs_candidates``: no assembler output at all ->
      ``"no_assembler"``; assembler present but not the effective source
      (invalid assembler or ``decision_source != "assembler"``) ->
      ``"fallback"``.  For a valid assembler patch with both candidate
      patch hashes available: sha256 equals both candidates ->
      ``"matches_both"``, equals A only -> ``"matches_a"``, equals B only
      -> ``"matches_b"``, equals neither -> ``"own_distinct"``.  If a hash
      needed for the comparison is missing, no match is claimed and
      ``"fallback"`` is used.
    - ``assembler_patch_equals`` mirrors that sha256 equality as
      ``"both"`` / ``"A"`` / ``"B"`` / ``"none"``; it is ``None`` (JSON
      ``null``) when there is no valid, comparable assembler patch.
    - An empty patch (``bytes == 0``) is not special-cased as missing: its
      computed sha256 is compared like any other hash.  A patch absent from
      the candidate dict has sha256 ``None`` and is noted in ``summary``.
    - ``verify`` copies the normalized verdicts for convenience and
      ``summary`` is a short deterministic human-readable line.
    """
    by_name = {
        candidate.get("name"): candidate
        for candidate in candidates or []
        if isinstance(candidate, dict)
        and candidate.get("name") in CANDIDATE_NAMES
    }
    candidate_a = by_name.get("A")
    candidate_b = by_name.get("B")
    verdict_a = _candidate_verdict(candidate_a)
    verdict_b = _candidate_verdict(candidate_b)
    sha_a = _candidate_patch_sha256(candidate_a)
    sha_b = _candidate_patch_sha256(candidate_b)

    verdicts_equal = verdict_a is not None and verdict_a == verdict_b
    patches_present = sha_a is not None and sha_b is not None
    if patches_present:
        candidates_agree = verdicts_equal and sha_a == sha_b
    else:
        candidates_agree = verdicts_equal

    if assembler is None:
        assembler_vs_candidates = "no_assembler"
        assembler_patch_equals = None
    elif (
        not isinstance(assembler, dict)
        or not assembler.get("valid")
        or decision_source != "assembler"
    ):
        assembler_vs_candidates = "fallback"
        assembler_patch_equals = None
    else:
        patch = assembler.get("patch")
        asm_sha = patch.get("sha256") if isinstance(patch, dict) else None
        if not (isinstance(asm_sha, str) and asm_sha and patches_present):
            # Fail closed: a valid assembler patch is compared only when
            # its sha256 and both candidate patch hashes are present.
            assembler_vs_candidates = "fallback"
            assembler_patch_equals = None
        elif asm_sha == sha_a and asm_sha == sha_b:
            assembler_vs_candidates = "matches_both"
            assembler_patch_equals = "both"
        elif asm_sha == sha_a:
            assembler_vs_candidates = "matches_a"
            assembler_patch_equals = "A"
        elif asm_sha == sha_b:
            assembler_vs_candidates = "matches_b"
            assembler_patch_equals = "B"
        else:
            assembler_vs_candidates = "own_distinct"
            assembler_patch_equals = "none"

    verify = {"A": verdict_a, "B": verdict_b}
    missing_patches = [
        name for name, sha in (("A", sha_a), ("B", sha_b)) if sha is None
    ]
    if verdict_a is None or verdict_b is None:
        missing_verdicts = [
            name
            for name, verdict in (("A", verdict_a), ("B", verdict_b))
            if verdict is None
        ]
        candidate_part = f"A/B verify missing: {', '.join(missing_verdicts)}"
        if missing_patches:
            candidate_part += f"; patch missing: {', '.join(missing_patches)}"
    elif verdict_a != verdict_b:
        candidate_part = f"A/B differ (verify {verdict_a} vs {verdict_b})"
        if missing_patches:
            candidate_part += f"; patch missing: {', '.join(missing_patches)}"
    elif missing_patches:
        candidate_part = (
            f"A/B agree on verify {verdict_a} by verdict only "
            f"(patch missing: {', '.join(missing_patches)})"
        )
    elif sha_a == sha_b:
        candidate_part = f"A/B agree (verify {verdict_a}, identical patch)"
    else:
        candidate_part = f"A/B agree on verify {verdict_a} but patches differ"

    assembler_parts = {
        "no_assembler": "no assembler output",
        "matches_a": "assembler patch equals candidate A",
        "matches_b": "assembler patch equals candidate B",
        "matches_both": "assembler patch equals both candidates",
        "own_distinct": "assembler own version distinct from both",
    }
    if assembler_vs_candidates == "fallback":
        valid_assembler = (
            isinstance(assembler, dict)
            and bool(assembler.get("valid"))
            and decision_source == "assembler"
        )
        if valid_assembler:
            # Valid decision but incomplete comparison data: name the
            # missing patch hashes instead of claiming a match.
            patch = assembler.get("patch")
            asm_sha = patch.get("sha256") if isinstance(patch, dict) else None
            missing = (
                ["assembler"]
                if not (isinstance(asm_sha, str) and asm_sha)
                else []
            )
            missing.extend(missing_patches)
            assembler_part = (
                "assembler patch hash missing: " + ", ".join(missing)
                if missing
                else "assembler fallback"
            )
        else:
            assembler_part = "assembler fallback"
    else:
        assembler_part = assembler_parts[assembler_vs_candidates]

    return {
        "candidates_agree": candidates_agree,
        "assembler_vs_candidates": assembler_vs_candidates,
        "assembler_patch_equals": assembler_patch_equals,
        "verify": verify,
        "summary": f"{candidate_part}; {assembler_part}",
    }


def build_report(run_dir: Path) -> dict:
    """Validate the run directory and build the (redacted) report document."""
    candidates = collect_candidates(run_dir)
    assembler = read_assembler(run_dir)
    if assembler is not None and assembler["model"] is not None:
        candidate_models = {candidate["model"] for candidate in candidates}
        if assembler["model"] in candidate_models:
            raise ReportError(
                "assembler model must differ from both candidate models"
            )
    ranking = rank_candidates(candidates)
    fallback = ranking[0]["name"]

    if assembler is not None and assembler["valid"]:
        decision = assembler["decision"]
        decision_source = "assembler"
        fallback_decision = None
        final_source = assembler["final_patch_source"]
    else:
        decision = fallback
        decision_source = "fallback"
        fallback_decision = fallback
        final_source = fallback

    by_name = {candidate["name"]: candidate for candidate in candidates}
    if final_source == "assembler":
        chosen = assembler["patch"]
    else:
        chosen = by_name[final_source]["patch"]
    final_patch = {
        "source": final_source,
        "bytes": chosen["bytes"],
        "sha256": chosen["sha256"],
    }
    comparison = build_comparison(candidates, assembler, decision_source)

    report = {
        "schema": SCHEMA,
        "run_dir": str(run_dir),
        "candidates": candidates,
        "assembler": assembler,
        "decision": decision,
        "decision_source": decision_source,
        "fallback_decision": fallback_decision,
        "ranking": ranking,
        "final_patch": final_patch,
        # Additive key (schema stays harness2-candidate-report/v1), placed
        # last so all pre-existing fields keep their order and bytes.
        "comparison": comparison,
    }
    return redact_obj(_safe_obj(report))


# --------------------------------------------------------------------------- output
def _cell(value: Any) -> str:
    """One markdown table cell: no newlines, pipes escaped, no backticks."""
    text = " ".join(str(value).split()).replace("`", "'")
    return text.replace("|", "\\|")


def render_markdown(report: dict) -> str:
    lines = ["# Harness² candidate report", ""]
    lines.append(f"- Run dir: `{_cell(report['run_dir'])}`")
    lines.append(
        f"- Decision: **{_cell(report['decision'])}** "
        f"({_cell(report['decision_source'])})"
    )
    if report.get("fallback_decision"):
        lines.append(f"- Fallback decision: **{_cell(report['fallback_decision'])}**")
    final = report.get("final_patch") or {}
    if final:
        lines.append(
            f"- Final patch: {_cell(final['source'])} "
            f"({final['bytes']} bytes, sha256 `{final['sha256'][:12]}`)"
        )
    lines.extend(
        [
            "",
            "## Candidates",
            "",
            "| Rank | Name | Model | Strategy | Verify | Attempts | Patch bytes | Patch sha256 |",
            "|------|------|-------|----------|--------|----------|-------------|--------------|",
        ]
    )
    by_name = {candidate["name"]: candidate for candidate in report["candidates"]}
    for row in report["ranking"]:
        candidate = by_name[row["name"]]
        lines.append(
            f"| {row['rank']} | {_cell(candidate['name'])} "
            f"| {_cell(candidate['model'])} | {_cell(candidate['strategy'])} "
            f"| {_cell(row['verify'])} | {row['attempts']} | {row['patch_bytes']} "
            f"| `{candidate['patch']['sha256'][:12]}` |"
        )

    lines.extend(["", "## Assembler", ""])
    assembler = report.get("assembler")
    if not assembler:
        lines.append("No assembler output.")
    else:
        lines.append(f"- Valid: {'yes' if assembler['valid'] else 'no'}")
        model = assembler.get("model")
        lines.append(f"- Model: {_cell(model) if model else 'n/a'}")
        strategy = assembler.get("strategy")
        lines.append(f"- Strategy: {_cell(strategy) if strategy else 'n/a'}")
        raw = assembler.get("decision_raw")
        lines.append(f"- DECISION raw: {_cell(raw) if raw else 'n/a'}")
        lines.append(f"- Parsed decision: {_cell(assembler.get('decision') or 'n/a')}")
        rationale = assembler.get("rationale")
        lines.append(f"- Rationale: {_cell(rationale) if rationale else 'n/a'}")
        patch = assembler.get("patch")
        if patch:
            lines.append(
                f"- Assembler patch: {patch['bytes']} bytes, "
                f"sha256 `{patch['sha256'][:12]}`"
            )
        else:
            lines.append("- Assembler patch: none")
        for note in assembler.get("notes") or []:
            lines.append(f"- Note: {_cell(note)}")

    lines.extend(["", "## Comparison", ""])
    comparison = report.get("comparison")
    if not isinstance(comparison, dict) or not comparison:
        lines.append("No comparison data.")
    else:
        agree = comparison.get("candidates_agree")
        lines.append(f"- Candidates agree: {'yes' if agree else 'no'}")
        lines.append(
            "- Assembler vs candidates: "
            f"{_cell(comparison.get('assembler_vs_candidates', 'n/a'))}"
        )
        equals = comparison.get("assembler_patch_equals")
        lines.append(
            f"- Assembler patch equals: {_cell(equals) if equals else 'n/a'}"
        )
        lines.append(f"- Summary: {_cell(comparison.get('summary', 'n/a'))}")
    lines.append("")
    return "\n".join(lines)


def write_outputs(report: dict, out_dir: Path) -> tuple[Path, Path]:
    """Write both artifacts as a pair; a failure never leaves a partial pair.

    Both files are first written to temporary siblings and then moved into
    place, so a failing write can neither leave half a JSON document nor a
    lone JSON without its markdown counterpart.
    """
    json_path = out_dir / JSON_NAME
    markdown_path = out_dir / MARKDOWN_NAME
    json_tmp = out_dir / f".{JSON_NAME}.tmp"
    markdown_tmp = out_dir / f".{MARKDOWN_NAME}.tmp"
    json_text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    markdown_text = render_markdown(report) + "\n"
    json_replaced = False
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        json_tmp.write_text(json_text, encoding="utf-8")
        markdown_tmp.write_text(markdown_text, encoding="utf-8")
        os.replace(json_tmp, json_path)
        json_replaced = True
        os.replace(markdown_tmp, markdown_path)
    except OSError as exc:
        for path in (json_tmp, markdown_tmp):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if json_replaced:
            try:
                json_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise ReportError(f"cannot write output to {out_dir}: {exc}") from exc
    return json_path, markdown_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        required=True,
        help="run directory with candidates A/ and B/ (and optional assembler/)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help=f"output directory for {JSON_NAME} and {MARKDOWN_NAME}",
    )
    args = parser.parse_args(argv)

    try:
        report = build_report(args.run_dir)
        json_path, markdown_path = write_outputs(report, args.out)
    except ReportError as exc:
        print(
            f"candidate_report: {_safe_text(redact_text(exc))}",
            file=sys.stderr,
        )
        return 2

    print(
        f"decision={report['decision']} source={report['decision_source']} "
        f"-> {_safe_text(str(json_path))}, {_safe_text(str(markdown_path))}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
