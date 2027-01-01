#!/usr/bin/env python3
"""Harness² meta-review report (fah-verify#77, PR3): candidates vs assembler.

Reads the ``meta-review-result.json`` document produced by ``meta_review.py``
(``--out``) and writes a machine-readable JSON report plus a markdown table.
The script is a pure reader: it never executes verdict payloads, never calls
a network and never invokes a model.

Input document (forms written by the Harness² engine, PR2)::

    {
      "repo": "owner/name", "pr": 7,
      "verdict": "approve" | "reject" | "unavailable",
      "conclusion": "success" | "failure",
      "degraded": false,
      "harness2": {
        "candidates": [
          {"stream": 1, "model": "...", "strategy": "focused",
           "verdict": "approve" | "reject" | "unavailable",
           "reasons": ["..."]}, ...
        ],
        "assembler": {
          "stream": 3, "model": "...",
          "verdict": "approve" | "reject" | "unavailable" | "",
          "rationale": "..."
        },
        "agreement": "unanimous" | "majority" | "split"
                     | "assembler_overrides",
        "degraded": false,
        "assembler_changed_majority": false
      }
    }

``harness2: null`` (or a missing key) means the schema is disabled
(``enabled=false``): the report is still written and states structurally
``harness2: disabled/absent``; this is not an error.  Once a ``harness2``
block is present it is validated fail-closed (malformed types, unknown
``agreement`` or an ``agreement`` that contradicts the candidate/assembler
verdicts exits with code 2 and writes nothing).

``agreement`` is a value produced by the engine (PR2); this module only
normalizes/validates it and never recomputes it.  ``ai_summary`` compares the
candidates with the effective verdict (layout for the operator and A/B
metrics; the values themselves are not redefined).

Outputs (inside ``--out``):
  - ``meta_review_report.json`` -- schema ``harness2-review-report/v1``;
  - ``meta_review_report.md``   -- markdown summary and candidate table.

CLI: ``meta_review_report.py --result FILE --out DIR`` (``--result -`` or
omitted reads stdin).  Exit code 0 on success, 2 on input/write errors.

Secrets: values of ``*_KEY``/``*_TOKEN``/``*_SECRET`` environment variables
and credential-shaped tokens are redacted from every string in both outputs.
"""

from __future__ import annotations

import argparse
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

# --------------------------------------------------------------------------- schema constants
# All schema names/values live here (single place): the engine schema may
# change, consumers import these constants instead of repeating literals.
SCHEMA = "harness2-review-report/v1"
JSON_NAME = "meta_review_report.json"
MARKDOWN_NAME = "meta_review_report.md"

#: Values of ``harness2.agreement`` as emitted by the engine (PR2).
AGREEMENT_UNANIMOUS = "unanimous"
AGREEMENT_MAJORITY = "majority"
AGREEMENT_SPLIT = "split"
AGREEMENT_OVERRIDES = "assembler_overrides"
AGREEMENTS = (
    AGREEMENT_UNANIMOUS,
    AGREEMENT_MAJORITY,
    AGREEMENT_SPLIT,
    AGREEMENT_OVERRIDES,
)
#: Top-level conclusion domain emitted by the engine.
CONCLUSIONS = ("success", "failure")

#: Reviewer verdict domain (``meta_review.parse_verdict`` + unavailable).
VERDICT_APPROVE = "approve"
VERDICT_REJECT = "reject"
VERDICT_UNAVAILABLE = "unavailable"
VERDICTS = (VERDICT_APPROVE, VERDICT_REJECT, VERDICT_UNAVAILABLE)
#: Verdicts that count as a live (decided) candidate/assembler.
LIVE_VERDICTS = (VERDICT_APPROVE, VERDICT_REJECT)

STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
DISABLED_LABEL = "disabled/absent"

#: Schema keys in one place (the engine schema may change).
KEY_HARNESS2 = "harness2"
KEY_CANDIDATES = "candidates"
KEY_ASSEMBLER = "assembler"
KEY_AGREEMENT = "agreement"
KEY_DEGRADED = "degraded"
KEY_CHANGED_MAJORITY = "assembler_changed_majority"
KEY_STREAM = "stream"
KEY_MODEL = "model"
KEY_STRATEGY = "strategy"
KEY_VERDICT = "verdict"
KEY_REASONS = "reasons"
KEY_RATIONALE = "rationale"
KEY_REPO = "repo"
KEY_PR = "pr"
KEY_CONCLUSION = "conclusion"

#: Required keys of each schema section (unknown keys are ignored so the
#: engine schema can grow additively without breaking the reader).
BLOCK_FIELDS = (
    KEY_CANDIDATES, KEY_ASSEMBLER, KEY_AGREEMENT, KEY_DEGRADED,
)
CANDIDATE_FIELDS = (
    KEY_STREAM, KEY_MODEL, KEY_STRATEGY, KEY_VERDICT, KEY_REASONS,
)
ASSEMBLER_FIELDS = (
    KEY_STREAM, KEY_MODEL, KEY_VERDICT, KEY_RATIONALE,
)
RESULT_FIELDS = (
    KEY_REPO, KEY_PR, KEY_VERDICT, KEY_CONCLUSION, KEY_DEGRADED,
)


_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _safe_text(value: str) -> str:
    """Заменить lone surrogate на U+FFFD: строка остаётся валидным UTF-8."""
    return _SURROGATE_RE.sub("\ufffd", value)


def _safe_obj(value: Any) -> Any:
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, list):
        return [_safe_obj(item) for item in value]
    if isinstance(value, dict):
        return {_safe_text(str(key)): _safe_obj(item) for key, item in value.items()}
    return value


class ReportError(Exception):
    """Fail-closed input error; the CLI turns it into exit code 2."""


# --------------------------------------------------------------------------- loading
def _parse_json_text(text: str, where: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReportError(f"invalid JSON in {where}: {exc}") from exc
    except RecursionError as exc:
        raise ReportError(f"invalid JSON in {where}: nested too deeply") from exc
    except (TypeError, ValueError) as exc:
        raise ReportError(f"invalid JSON in {where}: {exc}") from exc


MAX_INPUT_FILE_BYTES = 4 * 1024 * 1024

#: Pre-existing report outputs (run-derived) cap for the rollback baseline read.
MAX_REPORT_FILE_BYTES = 4 * 1024 * 1024


def _read_regular_bounded(path: Path, limit: int | None = None) -> bytes:
    if limit is None:
        limit = MAX_INPUT_FILE_BYTES
    """Прочитать обычный файл не больше limit байт (fail-closed на symlink/FIFO).

    Канон extract_lesson/_read_regular_bounded: lstat отсекает symlink и
    не-обычные файлы до open, O_NOFOLLOW|O_NONBLOCK закрывают гонку подмены,
    fstat подтверждает обычный файл, размер ограничен до чтения целиком.
    """
    if path.is_symlink():
        raise OSError(f"refusing symlink file: {path}")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        if st.st_size > limit:
            raise OSError(f"file too large ({st.st_size} > {limit} bytes): {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        raise OSError(f"file too large (> {limit} bytes): {path}")
    return raw


def _read_json(path: Path) -> Any:
    try:
        raw = _read_regular_bounded(path).decode("utf-8")
    except FileNotFoundError as exc:
        raise ReportError(f"missing: {path}") from exc
    except UnicodeDecodeError as exc:
        raise ReportError(f"unreadable {path}: {exc}") from exc
    except OSError as exc:
        raise ReportError(f"unreadable {path}: {exc}") from exc
    return _parse_json_text(raw, str(path))


def load_result(path: str | Path | None) -> tuple[Any, str]:
    """Read the meta-review result from a path or stdin (``-``/None)."""
    label_path = "-" if path is None else str(path)
    if label_path == "-":
        try:
            raw = sys.stdin.read(MAX_INPUT_FILE_BYTES + 1)
        except (OSError, UnicodeDecodeError) as exc:
            raise ReportError(f"unreadable stdin: {exc}") from exc
        if (
            len(raw) > MAX_INPUT_FILE_BYTES
            or len(raw.encode("utf-8", "surrogateescape")) > MAX_INPUT_FILE_BYTES
        ):
            raise ReportError(
                f"unreadable stdin: input exceeds {MAX_INPUT_FILE_BYTES} bytes"
            )
        return _parse_json_text(raw, "stdin"), "stdin"
    file_path = Path(label_path)
    return _read_json(file_path), str(file_path)


# --------------------------------------------------------------------------- validation
def _non_empty_str(value: Any, where: str, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{where}: '{key}' must be a non-empty string")
    return value.strip()


def _str_or_empty(value: Any, where: str, key: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ReportError(f"{where}: '{key}' must be a string")
    return value.strip()


def _stream(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReportError(f"{where}: 'stream' must be an integer or null")
    return value


def _verdict(value: Any, where: str, key: str, *, allow_empty: bool) -> str:
    if value is None and allow_empty:
        return ""
    if not isinstance(value, str):
        raise ReportError(
            f"{where}: '{key}' must be one of {'/'.join(VERDICTS)}"
            + (" or an empty string" if allow_empty else "")
        )
    verdict = value.strip().lower()
    if verdict == "" and allow_empty:
        return ""
    if verdict not in VERDICTS:
        raise ReportError(
            f"{where}: '{key}' must be one of {'/'.join(VERDICTS)}"
            + (" or an empty string" if allow_empty else "")
        )
    return verdict


def _require_fields(raw: dict[str, Any], fields: tuple[str, ...], where: str) -> None:
    missing = [field for field in fields if field not in raw]
    if missing:
        raise ReportError(f"{where}: missing field(s): {', '.join(missing)}")


def _candidate(raw: Any, index: int) -> dict[str, Any]:
    where = f"harness2.candidates[{index}]"
    if not isinstance(raw, dict):
        raise ReportError(f"{where}: must be an object")
    _require_fields(raw, CANDIDATE_FIELDS, where)
    reasons = raw.get(KEY_REASONS)
    if reasons is None:
        reasons = []
    if not isinstance(reasons, list) or not all(
        isinstance(reason, str) for reason in reasons
    ):
        raise ReportError(
            f"{where}: '{KEY_REASONS}' must be a list of strings"
        )
    return {
        KEY_STREAM: _stream(raw.get(KEY_STREAM), where),
        KEY_MODEL: _str_or_empty(raw.get(KEY_MODEL), where, KEY_MODEL),
        KEY_STRATEGY: _non_empty_str(
            raw.get(KEY_STRATEGY), where, KEY_STRATEGY
        ),
        KEY_VERDICT: _verdict(
            raw.get(KEY_VERDICT), where, KEY_VERDICT, allow_empty=False
        ),
        KEY_REASONS: [reason.strip() for reason in reasons],
    }


def _assembler(raw: Any) -> dict[str, Any]:
    where = f"harness2.{KEY_ASSEMBLER}"
    if not isinstance(raw, dict):
        raise ReportError(f"{where}: must be an object")
    _require_fields(raw, ASSEMBLER_FIELDS, where)
    return {
        KEY_STREAM: _stream(raw.get(KEY_STREAM), where),
        KEY_MODEL: _str_or_empty(raw.get(KEY_MODEL), where, KEY_MODEL),
        KEY_VERDICT: _verdict(
            raw.get(KEY_VERDICT), where, KEY_VERDICT, allow_empty=True
        ),
        KEY_RATIONALE: _str_or_empty(
            raw.get(KEY_RATIONALE), where, KEY_RATIONALE
        ),
    }


def normalize_agreement(value: Any) -> str | None:
    """Engine agreement value normalized, or None when outside the schema."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in AGREEMENTS else None


def agreement_from_result(data: Any) -> str | None:
    """Projection of ``harness2.agreement`` from a meta-review result/report.

    Never raises: malformed/foreign JSON yields None (unknown), not a
    fabricated agreement. Accepts the nested layout (``harness2`` block) and
    a flat explicit ``agreement`` key (flat outcome/meta sources).
    """
    if not isinstance(data, dict):
        return None
    block = data.get(KEY_HARNESS2)
    if isinstance(block, dict):
        value = normalize_agreement(block.get(KEY_AGREEMENT))
        if value is not None:
            return value
    return normalize_agreement(data.get(KEY_AGREEMENT))


def _majority(verdicts: list[str]) -> str | None:
    """Majority of live verdicts, or None (mirrors the engine's tally)."""
    approve = verdicts.count(VERDICT_APPROVE)
    reject = verdicts.count(VERDICT_REJECT)
    if approve > reject:
        return VERDICT_APPROVE
    if reject > approve:
        return VERDICT_REJECT
    return None


def _check_agreement(
    candidates: list[dict[str, Any]],
    assembler: dict[str, Any],
    agreement: str,
    degraded: bool,
) -> None:
    """Fail closed when ``agreement`` contradicts the verdicts it describes.

    The value itself always comes from the engine; only structural
    consistency is checked here (the engine's degraded paths may emit
    ``split`` even when a majority exists, so ``split`` is checked strictly
    only for non-degraded runs).
    """
    live = [
        c[KEY_VERDICT] for c in candidates
        if c[KEY_VERDICT] in LIVE_VERDICTS
    ]
    assembler_verdict = assembler[KEY_VERDICT]
    majority = _majority(live)
    problem: str | None = None
    if agreement == AGREEMENT_UNANIMOUS:
        if not live:
            problem = "no live candidates"
        elif not degraded and len(live) < 2:
            problem = (
                f"fewer than 2 live candidates (expected {AGREEMENT_MAJORITY!r})"
            )
        elif len(set(live)) != 1:
            problem = f"live candidates disagree: {sorted(set(live))}"
        elif (
            assembler_verdict in LIVE_VERDICTS
            and live[0] != assembler_verdict
        ):
            problem = (
                f"assembler verdict {assembler_verdict!r} differs from "
                f"candidates {live[0]!r}"
            )
    elif agreement == AGREEMENT_MAJORITY:
        if assembler_verdict not in LIVE_VERDICTS:
            problem = "assembler verdict is not live"
        elif majority != assembler_verdict:
            problem = (
                f"majority {majority!r} does not match assembler verdict "
                f"{assembler_verdict!r}"
            )
        elif len(live) >= 2 and all(v == assembler_verdict for v in live):
            problem = (
                f"all live candidates agree; expected {AGREEMENT_UNANIMOUS!r}"
            )
    elif agreement == AGREEMENT_SPLIT:
        if not degraded and majority is not None:
            problem = (
                f"candidates have majority {majority!r}; expected "
                f"{AGREEMENT_MAJORITY!r}/{AGREEMENT_UNANIMOUS!r}/"
                f"{AGREEMENT_OVERRIDES!r}"
            )
    elif agreement == AGREEMENT_OVERRIDES:
        if assembler_verdict not in LIVE_VERDICTS:
            problem = "assembler verdict is not live"
        elif majority is None:
            problem = "no candidate majority to override"
        elif majority == assembler_verdict:
            problem = (
                f"assembler verdict {assembler_verdict!r} matches majority "
                f"{majority!r}"
            )
    if problem is not None:
        raise ReportError(
            f"harness2: inconsistent agreement {agreement!r}: {problem}"
        )


def _parse_block(
    result: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate ``result['harness2']`` fail-closed; None means disabled."""
    raw_block = result.get(KEY_HARNESS2)
    if raw_block is None:
        return None
    if not isinstance(raw_block, dict):
        raise ReportError(f"{KEY_HARNESS2}: must be an object or null")
    _require_fields(raw_block, BLOCK_FIELDS, KEY_HARNESS2)

    raw_candidates = raw_block.get(KEY_CANDIDATES)
    if not isinstance(raw_candidates, list) or not raw_candidates:
        raise ReportError(
            f"{KEY_HARNESS2}: '{KEY_CANDIDATES}' must be a non-empty list"
        )
    candidates = [
        _candidate(item, index)
        for index, item in enumerate(raw_candidates)
    ]
    assembler = _assembler(raw_block.get(KEY_ASSEMBLER))

    agreement = normalize_agreement(raw_block.get(KEY_AGREEMENT))
    if agreement is None:
        raise ReportError(
            f"{KEY_HARNESS2}: '{KEY_AGREEMENT}' must be one of "
            f"{'/'.join(AGREEMENTS)}"
        )

    degraded = raw_block.get(KEY_DEGRADED)
    if not isinstance(degraded, bool):
        raise ReportError(
            f"{KEY_HARNESS2}: '{KEY_DEGRADED}' must be a boolean"
        )
    changed = raw_block.get(KEY_CHANGED_MAJORITY)
    if changed is None:
        changed = False
    if not isinstance(changed, bool):
        raise ReportError(
            f"{KEY_HARNESS2}: '{KEY_CHANGED_MAJORITY}' must be a boolean"
        )

    # Top-level result.degraded mirrors harness2.degraded on the engine path;
    # a contradiction between the two is corrupt input, not a preference.
    if KEY_DEGRADED in result and result[KEY_DEGRADED] is not None:
        top_degraded = result[KEY_DEGRADED]
        if not isinstance(top_degraded, bool):
            raise ReportError(
                f"result: '{KEY_DEGRADED}' must be a boolean"
            )
        if top_degraded != degraded:
            raise ReportError(
                f"result: '{KEY_DEGRADED}' contradicts harness2.{KEY_DEGRADED} "
                f"({str(top_degraded).lower()} vs {str(degraded).lower()})"
            )

    if not degraded and assembler[KEY_VERDICT] not in LIVE_VERDICTS:
        raise ReportError(
            f"harness2.{KEY_ASSEMBLER}: '{KEY_VERDICT}' must be live "
            "when degraded is false"
        )
    _check_agreement(candidates, assembler, agreement, degraded)

    return {
        "present": True,
        "status": STATUS_ENABLED,
        KEY_CANDIDATES: candidates,
        KEY_ASSEMBLER: assembler,
        KEY_AGREEMENT: agreement,
        KEY_DEGRADED: degraded,
        KEY_CHANGED_MAJORITY: changed,
    }


# --------------------------------------------------------------------------- report
def _top_verdict(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReportError(
            f"result: '{KEY_VERDICT}' must be one of {'/'.join(VERDICTS)}"
        )
    verdict = value.strip().lower()
    if verdict == "":
        return None
    if verdict not in VERDICTS:
        raise ReportError(
            f"result: '{KEY_VERDICT}' must be one of {'/'.join(VERDICTS)}"
        )
    return verdict


def _top_conclusion(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReportError(
            f"result: '{KEY_CONCLUSION}' must be one of {'/'.join(CONCLUSIONS)}"
        )
    conclusion = value.strip().lower()
    if conclusion == "":
        return None
    if conclusion not in CONCLUSIONS:
        raise ReportError(
            f"result: '{KEY_CONCLUSION}' must be one of {'/'.join(CONCLUSIONS)}"
        )
    return conclusion


def _top_pr(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ReportError(f"result: '{KEY_PR}' must be an integer")
    if isinstance(value, int):
        pr_value = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        try:
            pr_value = int(value.strip())
        except ValueError as exc:
            # Строка из >4300 цифр: CPython int() бросает ValueError —
            # fail-closed ReportError (exit 2), не сырой traceback.
            raise ReportError(
                f"result: '{KEY_PR}' is too large"
            ) from exc
    else:
        raise ReportError(f"result: '{KEY_PR}' must be an integer")
    if pr_value < 0:
        raise ReportError(f"result: '{KEY_PR}' must be a non-negative integer")
    return pr_value


def _result_projection(result: dict[str, Any]) -> dict[str, Any]:
    verdict_norm = _top_verdict(result.get(KEY_VERDICT))
    conclusion_norm = _top_conclusion(result.get(KEY_CONCLUSION))
    repo = result.get(KEY_REPO)
    repo_norm = repo.strip() if isinstance(repo, str) and repo.strip() else None
    pr_value = _top_pr(result.get(KEY_PR))
    degraded = result.get(KEY_DEGRADED)
    if not isinstance(degraded, bool):
        degraded = None
    projection = {
        KEY_REPO: repo_norm,
        KEY_PR: pr_value,
        KEY_VERDICT: verdict_norm,
        KEY_CONCLUSION: conclusion_norm,
        KEY_DEGRADED: degraded,
    }
    return {key: projection[key] for key in RESULT_FIELDS}


def _ai_summary(
    projection: dict[str, Any],
    block: dict[str, Any] | None,
) -> dict[str, Any]:
    """Comparison of candidate verdicts with the effective verdict."""
    if block is None or not block.get("present"):
        return {
            "final_verdict": projection["verdict"],
            "assembler_verdict": None,
            "majority": None,
            "agreement": None,
            "degraded": None,
            "diverged": [],
            "diverged_count": 0,
            "live_candidates": 0,
            "text": (
                "harness2 " + DISABLED_LABEL
                + " (enabled=false): single-call meta-review, "
                + f"verdict {projection['verdict'] or 'unknown'}"
            ),
        }
    candidates = block[KEY_CANDIDATES]
    assembler = block[KEY_ASSEMBLER]
    live = [c for c in candidates if c[KEY_VERDICT] in LIVE_VERDICTS]
    live_verdicts = [c[KEY_VERDICT] for c in live]
    majority = _majority(live_verdicts)
    assembler_verdict = (
        assembler[KEY_VERDICT]
        if assembler[KEY_VERDICT] in LIVE_VERDICTS
        else None
    )
    final_verdict = projection[KEY_VERDICT] or assembler_verdict
    # Reference for the divergence list is the assembler's own verdict; when
    # the assembler did not run (degraded) the effective result verdict is
    # the reference instead.
    reference_verdict = assembler_verdict or final_verdict
    diverged = [
        {
            KEY_STREAM: candidate[KEY_STREAM],
            KEY_MODEL: candidate[KEY_MODEL],
            KEY_STRATEGY: candidate[KEY_STRATEGY],
            KEY_VERDICT: candidate[KEY_VERDICT],
        }
        for candidate in live
        if reference_verdict is not None
        and candidate[KEY_VERDICT] != reference_verdict
    ]
    counts = {
        verdict: sum(
            1 for c in candidates if c[KEY_VERDICT] == verdict
        )
        for verdict in VERDICTS
    }
    counts_text = ", ".join(
        f"{verdict}={counts[verdict]}" for verdict in VERDICTS
    )
    text = (
        f"{KEY_AGREEMENT}={block[KEY_AGREEMENT]}; "
        f"{KEY_CANDIDATES}[{counts_text}]; "
        f"{KEY_ASSEMBLER}={assembler[KEY_VERDICT] or 'not run'}; "
        f"final={final_verdict or 'unknown'}; "
        f"{len(diverged)} of {len(live)} live candidate(s) diverge from "
        f"{reference_verdict or 'unknown'}"
    )
    if block[KEY_DEGRADED]:
        text += " (degraded)"
    return {
        "final_verdict": final_verdict,
        "assembler_verdict": assembler_verdict,
        "reference_verdict": reference_verdict,
        "majority": majority,
        KEY_AGREEMENT: block[KEY_AGREEMENT],
        KEY_DEGRADED: block[KEY_DEGRADED],
        "diverged": diverged,
        "diverged_count": len(diverged),
        "live_candidates": len(live),
        "text": text,
    }


def build_report(result: Any, *, source: str = "result") -> dict[str, Any]:
    """Validate a parsed meta-review result and build the report document."""
    if not isinstance(result, dict):
        raise ReportError("meta-review result must be a JSON object")
    block = _parse_block(result)
    projection = _result_projection(result)
    if block is None:
        harness2: dict[str, Any] = {
            "present": False,
            "status": STATUS_DISABLED,
            KEY_CANDIDATES: [],
            KEY_ASSEMBLER: None,
            KEY_AGREEMENT: None,
            KEY_DEGRADED: None,
            KEY_CHANGED_MAJORITY: None,
        }
    else:
        harness2 = block
    report = {
        "schema": SCHEMA,
        "source": source,
        "result": projection,
        KEY_HARNESS2: harness2,
        "ai_summary": _ai_summary(projection, block),
    }
    return _safe_obj(redact_obj(report))


def build_report_from_path(path: str | Path | None) -> dict[str, Any]:
    result, label = load_result(path)
    return build_report(result, source=label)


# --------------------------------------------------------------------------- output
def _cell(value: Any) -> str:
    """One markdown table cell: no newlines, pipes escaped, no backticks."""
    text = " ".join(str(value).split()).replace("`", "'")
    return text.replace("|", "\\|")


def render_markdown(report: dict[str, Any]) -> str:
    report = redact_obj(report)
    projection = report.get("result") or {}
    block = report.get(KEY_HARNESS2) or {}
    summary = report.get("ai_summary") or {}
    lines = ["# Harness² meta-review report", ""]
    lines.append(f"- Schema: `{_cell(report.get('schema'))}`")
    lines.append(f"- Source: `{_cell(report.get('source'))}`")
    repo = projection.get(KEY_REPO)
    pr = projection.get(KEY_PR)
    target = ""
    if repo and pr is not None:
        target = f" ({_cell(repo)}#{pr})"
    elif repo:
        target = f" ({_cell(repo)})"
    lines.append(
        f"- Result verdict: **{_cell(projection.get(KEY_VERDICT) or 'unknown')}**"
        f"{target}"
    )
    if block.get("present"):
        lines.append(f"- harness2: {_cell(block.get('status'))}")
        lines.append(f"- Agreement: **{_cell(block.get(KEY_AGREEMENT))}**")
        lines.append(
            f"- Degraded: {'yes' if block.get(KEY_DEGRADED) else 'no'}"
        )
        lines.append(
            "- Assembler changed majority: "
            f"{'yes' if block.get(KEY_CHANGED_MAJORITY) else 'no'}"
        )
    else:
        lines.append(f"- harness2: {DISABLED_LABEL}")

    lines.extend(["", "## Candidates", ""])
    candidates = block.get(KEY_CANDIDATES) or []
    if not candidates:
        lines.append(
            "No harness2 block (disabled/absent): single-call meta-review."
        )
    else:
        lines.append("| # | Stream | Model | Strategy | Verdict |")
        lines.append("|---|--------|-------|----------|---------|")
        for index, candidate in enumerate(candidates, start=1):
            stream = candidate.get(KEY_STREAM)
            lines.append(
                f"| {index} | {'n/a' if stream is None else stream} "
                f"| {_cell(candidate.get(KEY_MODEL) or 'n/a')} "
                f"| {_cell(candidate.get(KEY_STRATEGY))} "
                f"| {_cell(candidate.get(KEY_VERDICT))} |"
            )

    lines.extend(["", "## Assembler", ""])
    assembler = block.get(KEY_ASSEMBLER)
    if not isinstance(assembler, dict):
        lines.append("No assembler (harness2 disabled/absent).")
    else:
        stream = assembler.get(KEY_STREAM)
        lines.append(f"- Stream: {'n/a' if stream is None else stream}")
        lines.append(
            f"- Model: {_cell(assembler.get(KEY_MODEL) or 'n/a')}"
        )
        lines.append(
            f"- Verdict: **{_cell(assembler.get(KEY_VERDICT) or 'not run')}**"
        )
        rationale = assembler.get(KEY_RATIONALE)
        lines.append(
            f"- Rationale: {_cell(rationale) if rationale else 'n/a'}"
        )

    lines.extend(["", "## AI summary", ""])
    lines.append(f"- {_cell(summary.get('text') or 'n/a')}")
    lines.append(
        f"- Majority: {_cell(summary.get('majority') or 'none')}"
    )
    lines.append(
        f"- Final verdict: {_cell(summary.get('final_verdict') or 'unknown')}"
    )
    diverged = summary.get("diverged") or []
    if diverged:
        lines.append("- Diverged candidates:")
        for item in diverged:
            stream = item.get(KEY_STREAM)
            lines.append(
                f"  - stream {'n/a' if stream is None else stream}"
                f" / {_cell(item.get(KEY_STRATEGY))}"
                f" / {_cell(item.get(KEY_MODEL) or 'n/a')}"
                f": {_cell(item.get(KEY_VERDICT))}"
            )
    else:
        lines.append("- Diverged candidates: none")
    lines.append("")
    return "\n".join(lines)


def _restore_file(path: Path, old: bytes | None) -> None:
    """Rollback one output file to its pre-call bytes (or absence)."""
    try:
        if old is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(old)
    except OSError:
        pass


def _read_old_output(path: Path) -> bytes | None:
    """Bounded read of a pre-existing report output; None = no baseline.

    Old report files are candidate/run-derived: symlink, non-regular or
    oversized (> MAX_REPORT_FILE_BYTES) files fall into the existing "no
    baseline" path (None) instead of crashing or comparing a prefix.
    """
    try:
        return _read_regular_bounded(path, MAX_REPORT_FILE_BYTES)
    except OSError:
        return None


def write_outputs(report: dict, out_dir: Path) -> tuple[Path, Path]:
    """Write both artifacts as a pair; a failure never leaves a partial pair.

    Оба старых файла запоминаются до замены: при ошибке второго rename
    оба возвращаются к прежнему содержимому (или отсутствию), tmp чистятся
    в finally.
    """
    report = _safe_obj(report)
    json_path = out_dir / JSON_NAME
    markdown_path = out_dir / MARKDOWN_NAME
    json_tmp = out_dir / f".{JSON_NAME}.tmp"
    markdown_tmp = out_dir / f".{MARKDOWN_NAME}.tmp"
    json_old = markdown_old = None
    replaced: list[tuple[Path, bytes | None]] = []
    try:
        json_text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        markdown_text = render_markdown(report) + "\n"
        out_dir.mkdir(parents=True, exist_ok=True)
        json_old = _read_old_output(json_path)
        markdown_old = _read_old_output(markdown_path)
        json_tmp.write_text(json_text, encoding="utf-8")
        markdown_tmp.write_text(markdown_text, encoding="utf-8")
        os.replace(json_tmp, json_path)
        replaced.append((json_path, json_old))
        os.replace(markdown_tmp, markdown_path)
        replaced.append((markdown_path, markdown_old))
    except (OSError, ValueError, TypeError) as exc:
        for path, old in replaced:
            _restore_file(path, old)
        raise ReportError(f"cannot write output to {out_dir}: {exc}") from exc
    finally:
        for path in (json_tmp, markdown_tmp):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    return json_path, markdown_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--result",
        default="-",
        help="meta-review-result.json path ('-' or omitted reads stdin)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help=f"output directory for {JSON_NAME} and {MARKDOWN_NAME}",
    )
    args = parser.parse_args(argv)

    try:
        report = build_report_from_path(args.result)
        json_path, markdown_path = write_outputs(report, args.out)
    except ReportError as exc:
        print(
            f"meta_review_report: {_safe_text(redact_text(exc))}",
            file=sys.stderr,
        )
        return 2

    block = report[KEY_HARNESS2]
    if block.get("present"):
        status = (
            f"{KEY_AGREEMENT}={block[KEY_AGREEMENT]} "
            f"{KEY_DEGRADED}={'true' if block[KEY_DEGRADED] else 'false'}"
        )
    else:
        status = f"harness2={DISABLED_LABEL}"
    print(f"{status} -> {json_path}, {markdown_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
