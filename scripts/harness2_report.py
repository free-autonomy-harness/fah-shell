#!/usr/bin/env python3
"""Machine-readable report for a Harness² lab run (`runs/jb/**`).

Scans a `runs/jb` directory produced by `harness2 --bench jb` (+ `harness2-judge`,
`harness2-report`) and emits one JSON document:

    {
      "schema": "harness2-lab-report/v2",
      "status": "success | provider_error | no_score | error",
      "score": <float 0..1 | null>,       # mean of graded rows, null when unscored
      "unscored": <int>,                  # judged rows without a grade
      "wall_s": <float>,                  # wall clock span of the run, best effort
      "domain": "<domain[,domain...]>",
      "task": "<task_id[,task_id...]>",
      "solver_model": "...",
      "judge_model": "...",
      "k": <int | null>,                  # null: нет k или несколько разных
      "rows": <int>, "graded": <int>,
      "lab": {...},                      # run conditions from lab-manifest.json
      "tasks": [{"task_id": "...", "domain": "...", "rows": <int>,
                 "graded": <int>, "score": <float|null>,
                 "errors": ["..."]}, ...],   # one row per task
      "criteria": {"passed": <int>, "failed": <int>, "total": <int>,
                   "missing": ["<failed criterion name/id>", ...]} | null,
      "errors": ["...redacted..."],
      "artifacts": {...}
    }

`lab` is read from `<runs-root>/../lab-manifest.json` (metadata only: models,
seed, offline flag, upstream commit, dataset revision, judge host). `tasks`
aggregates the judged rows per task so a single weak task is visible instead of
being hidden by the mean.

Schema v2 stays backwards compatible with stored v1 reports: every v1 field is
kept as-is, `lab`/`tasks` are added, and `--read FILE` normalizes any stored
report (v1 or v2) to the current schema.

Inputs it understands (all optional, all under `--root`):
  - `**/judged.json`            rows written by `harness2-judge` (score source)
  - `**/*_judge.json`           rubric/criterion results (breakdown source)
  - `**/summary.json`           per-task sweep summaries (domain/task/errors)
  - `**/config.json`            namespace identity (executor/judge model)
  - `**/judge.log`, `**/*.log`  judge/runner output scanned for failure reasons
  - `**/*.jsonl`                runner trajectories; min/max timestamps -> wall_s
  - `**/report.json`            optional pre-existing report (wall_s fallback only)

Default `--root` (durable lab, без /tmp):
  1. `$HARNESS2_RUNS_DIR/jb` — если задан корень runs (семантика upstream);
  2. `$HARNESS2_LAB_DIR/runs/jb` — если задан каталог lab;
  3. иначе `./runs/jb` (текущий каталог).

Status semantics:
  success         at least one graded score; `score` is set
  provider_error  no score; runner/provider-side failure (429/quota/auth/5xx/timeout)
  no_score        no score; judge-side failure or missing evidence, with `reason`
                  derived from judge.log / judged rows (429/quota/auth/parse/...) —
                  retryable once the provider recovers
  error           the report itself could not be built (no artifacts / unreadable)

Secrets: any env var whose name contains KEY/TOKEN/SECRET/PASSWORD/CREDENTIAL
is redacted *by value* from every string in the output. Multi-key is supported
without a hardcoded count: every provider key alias (NVIDIA_API_KEY,
NVIDIA_API_KEY_<N>, SUBQ_API_KEY, SUBQ_API_KEY_<N>) and HARNESS2_JUDGE_API_KEY
is redacted even for short values, and `--redact-file` rewrites a file in place
the same way (used by the lab wrapper on judge.log before it is uploaded as an
artifact).

Exit codes: 0 always, unless --strict and status != "success" (then 1); 2 on
unexpected internal failure (with a redacted error document on stdout).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_support import QUERY_SECRET_RE  # noqa: E402

SCHEMA = "harness2-lab-report/v2"
SCHEMA_V1 = "harness2-lab-report/v1"
LAB_FIELDS = (
    "schema",
    "run_id",
    "bench",
    "domain",
    "max_tasks",
    "seed",
    "k",
    "mode",
    "offline",
    "memory_mode",
    "upstream_commit",
    "dataset_revision",
    "solver_model",
    "improver_model",
    "judge_model",
    "judge_base_url_host",
    "lab_dir",
)
MAX_ERRORS = 20
MAX_ERROR_LEN = 300
MAX_MISSING_CRITERIA = 20
MAX_CRITERION_LEN = 240
MAX_LOG_SCAN_BYTES = 4 * 1024 * 1024  # per log/trajectory file
MAX_JSON_SCAN_BYTES = 4 * 1024 * 1024  # per JSON artifact file
# --redact-file обрабатывает стадированные копии solver/judge/report-логов и
# манифеста (run-derived). 8 МиБ — тот же предел, что
# ab_benchmark.MAX_LAB_OUTPUT_BYTES для stdout/stderr lab-вызова: файл больше
# лимита не читается целиком и не перезаписывается (fail-closed, rc 2).
MAX_REDACT_FILE_BYTES = 8 * 1024 * 1024

_SECRET_NAME_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.IGNORECASE)
# Lone surrogates из JSON-escape ("\ud800") валидны для json.loads, но не
# кодируются в UTF-8: print/write_text падают UnicodeEncodeError. Канон
# meta_review_report/_safe_text — заменять на U+FFFD до отдачи наружу.
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
# Multi-key: любой алиас провайдерского ключа (NVIDIA_API_KEY[_N],
# SUBQ_API_KEY[_N]) и judge-ключ считаются секретом даже при коротком
# значении; число ключей не хардкодится.
_PROVIDER_KEY_NAME_RE = re.compile(r"^(?:NVIDIA|SUBQ)_API_KEY(?:_[0-9]+)?$")
_EXPLICIT_SECRET_NAMES = frozenset({"HARNESS2_JUDGE_API_KEY"})
_MIN_SECRET_LEN = 8
_MIN_EXPLICIT_SECRET_LEN = 4
_SHAPE_RES = [
    re.compile(r"nvapi-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9_]{8,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{8,}"),
    # Закрытый PEM или незакрытый (BEGIN без END) — тело до конца текста.
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
        r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    ),
    re.compile(r"PRIVATE KEY"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"AIza[A-Za-z0-9_\-]{8,}"),
]
# Query-токены переиспользуют канонический regex из ab_support; заголовки
# x-api-key/api_key и т.п. закрывают тот же класс утечек в логах.
_QUERY_SECRET_RE = QUERY_SECRET_RE
_HEADER_SECRET_RE = re.compile(
    r"(?i)(\b(?:x-api-key|x-auth-token|x-api-token|api[_-]?key)\s*:\s*)"
    r"([^\s\"'`,;<>]+)"
)

_REASON_PATTERNS = [
    ("429", re.compile(r"(\b429\b|rate[ _-]?limit|too many requests|throttl)", re.I)),
    ("quota", re.compile(r"(quota|resource[ _-]?exhausted|insufficient[^\n]{0,40}(quota|credit|balance|limit)|billing|exceeded[^\n]{0,40}(quota|limit))", re.I)),
    ("auth", re.compile(r"(\b401\b|\b403\b|unauthori[sz]ed|forbidden|authentication|invalid[^\n]{0,30}(api[ _-]?key|token|credential)|api[ _-]?key[^\n]{0,20}(invalid|expired|missing)|permission[ _-]?denied)", re.I)),
    ("parse", re.compile(r"(parse|json[d ]|decode|invalid[^\n]{0,30}(json|response|schema)|schema validation|could not extract)", re.I)),
    ("timeout", re.compile(r"(timed?[ _-]?out|deadline exceeded|timeout)", re.I)),
    ("connection", re.compile(r"(connection (reset|refused|error|aborted)|ECONNRESET|ENOTFOUND|5\d\d\b|service unavailable|bad gateway|overloaded)", re.I)),
]
_PROVIDER_REASONS = {"429", "quota", "auth", "timeout", "connection"}


# --------------------------------------------------------------------------- secrets
def _min_secret_len(name: str) -> int:
    """Порог длины значения: алиасы ключей и judge-ключ скрываем и короткими."""
    if name in _EXPLICIT_SECRET_NAMES or _PROVIDER_KEY_NAME_RE.match(name):
        return _MIN_EXPLICIT_SECRET_LEN
    return _MIN_SECRET_LEN


def collect_secrets(env: dict[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    secrets: set[str] = set()
    for name, value in env.items():
        if value and len(value) >= _min_secret_len(name) and _SECRET_NAME_RE.search(name):
            secrets.add(value)
    return sorted(secrets, key=len, reverse=True)


def _safe_text(value: str) -> str:
    """Заменить lone surrogate на U+FFFD: строка остаётся валидным UTF-8."""
    return _SURROGATE_RE.sub("\ufffd", value)


def redact_text(text: str, secrets: list[str] | None = None) -> str:
    if secrets is None:
        secrets = collect_secrets()
    out = _safe_text(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    for rex in _SHAPE_RES:
        out = rex.sub("***", out)
    out = _QUERY_SECRET_RE.sub(lambda m: m.group(1) + "***", out)
    out = _HEADER_SECRET_RE.sub(lambda m: m.group(1) + "***", out)
    return out


def _redact_obj(obj, secrets: list[str]):
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, list):
        return [_redact_obj(item, secrets) for item in obj]
    if isinstance(obj, dict):
        return {
            _safe_text(str(key)): _redact_obj(value, secrets)
            for key, value in obj.items()
        }
    return obj


def _contains_secret(text: str, secrets: list[str]) -> bool:
    """Return True when a known secret or a credential-shaped token remains."""
    if any(secret and secret in text for secret in secrets):
        return True
    if any(rex.search(text) for rex in _SHAPE_RES):
        return True
    for match in _QUERY_SECRET_RE.finditer(text):
        value = match.group(0)[len(match.group(1)):]
        if value.strip("*"):
            return True
    for match in _HEADER_SECRET_RE.finditer(text):
        if match.group(2).strip("*"):
            return True
    return False


class _BoundedReadError(OSError):
    """Bounded regular-file read refused the path (symlink/non-regular/oversize)."""


def _read_regular_bounded(
    path: Path, limit: int, *, truncate: bool = False
) -> bytes:
    """Read a regular file of at most ``limit`` bytes (fail-closed on symlink).

    Mirrors extract_lesson._read_regular_bounded / candidate_report._read_bounded:
    lstat rejects symlink/non-regular files before open; O_NOFOLLOW + O_NONBLOCK
    close the swap race (symlink→ELOOP, FIFO does not block); fstat confirms a
    regular descriptor; at most ``limit + 1`` bytes are requested.
    """
    if path.is_symlink():
        raise _BoundedReadError(f"refusing symlink file: {path}")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise _BoundedReadError(f"refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise _BoundedReadError(f"not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _BoundedReadError(f"not a regular file: {path}")
        if not truncate and st.st_size > limit:
            raise _BoundedReadError(f"file too large ({st.st_size} > {limit} bytes): {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit if truncate else limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not truncate and len(raw) > limit:
        raise _BoundedReadError(f"file too large (> {limit} bytes): {path}")
    return raw


def redact_file(path: Path) -> int:
    """Rewrite `path` in place with secrets masked; returns number of secrets.

    The rewrite is verified before the file can be published.  A leftover
    value is an error rather than a best-effort redaction: callers use this
    function as a fail-closed gate for CI artifacts.
    """
    raw = _read_regular_bounded(path, MAX_REDACT_FILE_BYTES)
    text = raw.decode("utf-8", errors="replace")
    secrets = collect_secrets()
    redacted = redact_text(text, secrets)
    if redacted != text:
        path.write_text(redacted, encoding="utf-8")
    if _contains_secret(redacted, secrets):
        raise ValueError(f"secret remains after redaction: {path}")
    return len(secrets)


# --------------------------------------------------------------------------- helpers
def _read_json(path: Path):
    try:
        raw = _read_regular_bounded(path, MAX_JSON_SCAN_BYTES)
    except FileNotFoundError:
        return None, f"missing: {path}"
    except _BoundedReadError as exc:
        if "file too large" in str(exc):
            return None, f"unreadable JSON {path}: file exceeds {MAX_JSON_SCAN_BYTES} bytes"
        return None, f"unreadable {path}: {exc}"
    except OSError as exc:
        return None, f"unreadable {path}: {exc}"
    try:
        return json.loads(raw.decode("utf-8")), None
    except json.JSONDecodeError as exc:
        return None, f"unreadable JSON {path}: {exc}"
    except UnicodeDecodeError as exc:
        # Файл с не-UTF-8 байтами не должен ронять весь отчёт.
        return None, f"unreadable JSON {path}: {exc}"
    except (RecursionError, ValueError) as exc:
        return None, f"unreadable JSON {path}: {exc}"


def _read_log(path: Path) -> str:
    try:
        data = _read_regular_bounded(path, MAX_LOG_SCAN_BYTES, truncate=True)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _truncate(text: str, limit: int = MAX_ERROR_LEN) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def classify_reason(text: str) -> str | None:
    for name, rex in _REASON_PATTERNS:
        if rex.search(text):
            return name
    return None


def _is_provider_reason(reason: str | None) -> bool:
    return reason in _PROVIDER_REASONS


def _criterion_label(criterion: dict, rubric_index: int, criterion_index: int) -> str:
    """Return a compact, human-readable criterion name or identifier."""
    identifier = ""
    for key in ("criterion_id", "id", "code"):
        value = criterion.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            identifier = str(value).strip()
            if identifier:
                break

    name = ""
    for key in ("criterion", "name", "title", "description", "text"):
        value = criterion.get(key)
        if isinstance(value, str) and value.strip():
            name = " ".join(value.split())
            break

    if identifier and name and identifier not in name:
        label = f"{identifier}: {name}"
    else:
        label = name or identifier
    if not label:
        label = f"rubric {rubric_index} criterion {criterion_index}"
    return _truncate(label, MAX_CRITERION_LEN)


def _rubric_criterion_results(rubric: dict, rubric_index: int) -> list[tuple[bool, str]]:
    """Extract atomic criterion outcomes from one judge-detail rubric."""
    result = rubric.get("result")
    if not isinstance(result, dict):
        result = {}

    raw_results = result.get("criteria_results")
    if not isinstance(raw_results, list):
        raw_results = rubric.get("criteria_results")

    outcomes: list[tuple[bool, str]] = []
    if isinstance(raw_results, list):
        for criterion_index, criterion in enumerate(raw_results):
            if not isinstance(criterion, dict):
                continue
            passed = criterion.get("passed")
            if not isinstance(passed, bool):
                continue
            outcomes.append(
                (passed, _criterion_label(criterion, rubric_index, criterion_index))
            )
        return outcomes

    criteria = result.get("criteria")
    if not isinstance(criteria, list):
        criteria = rubric.get("criteria")
    if isinstance(criteria, list):
        for criterion_index, criterion in enumerate(criteria):
            if not isinstance(criterion, dict):
                continue
            passed = criterion.get("passed")
            if not isinstance(passed, bool):
                continue
            outcomes.append(
                (passed, _criterion_label(criterion, rubric_index, criterion_index))
            )
        if outcomes:
            return outcomes

    # Some detail producers retain only a rubric-level pass/fail result. It is
    # safe to use that only when the rubric explicitly declares at most one
    # atomic criterion; otherwise it would undercount the breakdown.
    declared_count = result.get("criteria_count")
    passed = result.get("passed")
    criterion = rubric.get("criterion")
    if not isinstance(criterion, str):
        criterion = rubric.get("rubric")
    single_criterion = isinstance(criterion, str) and criterion.strip()
    if isinstance(passed, bool) and (
        (isinstance(declared_count, (int, float)) and declared_count <= 1)
        or (declared_count is None and single_criterion)
    ):
        label = _criterion_label(
            {"criterion": criterion, "id": rubric.get("id")},
            rubric_index,
            0,
        )
        outcomes.append((passed, label))
    return outcomes


def _criteria_outcomes(detail: dict) -> list[tuple[bool, str]]:
    """Extract ``(passed, readable_name)`` outcomes from a judge-detail file."""
    rubrics = detail.get("rubrics")
    if not isinstance(rubrics, list):
        rubrics = detail.get("details")

    if isinstance(rubrics, list):
        outcomes: list[tuple[bool, str]] = []
        for rubric_index, rubric in enumerate(rubrics):
            if isinstance(rubric, dict):
                outcomes.extend(_rubric_criterion_results(rubric, rubric_index))
        if outcomes:
            return outcomes

    criteria = detail.get("criteria")
    if not isinstance(criteria, list):
        criteria = detail.get("criteria_results")
    if isinstance(criteria, list):
        outcomes = []
        for criterion_index, criterion in enumerate(criteria):
            if not isinstance(criterion, dict):
                continue
            passed = criterion.get("passed")
            if not isinstance(passed, bool):
                continue
            outcomes.append((passed, _criterion_label(criterion, 0, criterion_index)))
        return outcomes
    return []


def _detail_model(detail: dict, path: Path) -> str:
    """Identify the evaluated rollout represented by a judge-detail file."""
    evaluated_model = detail.get("evaluated_model")
    if isinstance(evaluated_model, str) and evaluated_model.strip():
        return evaluated_model.strip()

    # Upstream normally writes evaluated_model explicitly. The path fallback
    # covers equivalent artifacts whose directory is eval_<run-label>.
    for parent in path.parents:
        if parent.name.startswith("eval_") and parent.name != "eval_result":
            return parent.name[len("eval_") :]
    return ""


def _embedded_criteria_outcomes(row: dict) -> list[tuple[bool, str]]:
    """Read criterion outcomes embedded directly in a judged.json row."""
    sources: list[dict] = [row]
    raw = row.get("raw")
    if isinstance(raw, dict):
        sources.append(raw)
    for source in sources:
        if any(
            isinstance(source.get(key), list)
            for key in ("rubrics", "details", "criteria", "criteria_results")
        ):
            outcomes = _criteria_outcomes(source)
            if outcomes:
                return outcomes
    return []


def _match_judge_detail(row: dict, judge_by_model: dict[str, dict]) -> dict | None:
    """Match one judged row to its detail without borrowing another row's data."""
    run_id = str(row.get("run_id") or "").strip()
    candidates: list[str] = []
    if run_id:
        candidates.append(run_id.replace("/", "__"))

    task_id = str(row.get("task_id") or row.get("task") or "").strip()
    label = str(row.get("label") or "").strip()
    if task_id and label:
        task_run = f"{task_id.replace('/', '__')}__{label}"
        candidates.append(task_run)

    for candidate in candidates:
        detail = judge_by_model.get(candidate)
        if detail is not None:
            return detail

    matches = [
        detail
        for model, detail in judge_by_model.items()
        if any(model.endswith(candidate) for candidate in candidates)
    ]
    return matches[0] if len(matches) == 1 else None


def _criteria_breakdown(
    rows: list[dict], judge_by_model: dict[str, dict]
) -> tuple[dict | None, str | None]:
    """Build the compact atomic-criterion breakdown and explain unavailability.

    JobBench's public score may be weighted rubric points, while this section
    counts the judge's atomic criteria. The two units are intentionally kept
    separate so a weighted score is not mistaken for a criterion count.
    """
    if not rows:
        return None, "no valid judged rows were found"

    eligible_rows = [row for row in rows if _is_graded(row)] or rows
    outcomes: list[tuple[bool, str]] = []
    unmatched = 0
    malformed = 0

    for row in eligible_rows:
        row_outcomes = _embedded_criteria_outcomes(row)
        if row_outcomes:
            outcomes.extend(row_outcomes)
            continue
        detail = _match_judge_detail(row, judge_by_model)
        if detail is None:
            unmatched += 1
            continue
        row_outcomes = _criteria_outcomes(detail)
        if not row_outcomes:
            malformed += 1
            continue
        outcomes.extend(row_outcomes)

    if unmatched and not judge_by_model:
        return None, "no judge detail files containing rubrics or criteria were found"
    if unmatched:
        return None, f"judge details were not found for {unmatched} judged row(s)"
    if malformed:
        return None, "matched judge detail contained no usable criterion results"

    passed = sum(1 for outcome, _ in outcomes if outcome)
    failed = len(outcomes) - passed
    missing: list[str] = []
    for outcome, label in outcomes:
        if not outcome and label not in missing:
            missing.append(label)

    return (
        {
            "passed": passed,
            "failed": failed,
            "total": len(outcomes),
            "missing": missing[:MAX_MISSING_CRITERIA],
        },
        None,
    )


def _is_safe_artifact(path: Path, root: Path) -> bool:
    """Обычный файл внутри root без symlink-компонентов (как candidate_report)."""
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
    except (OSError, ValueError):
        return False


def _iter_files(root: Path):
    try:
        candidates = list(root.rglob("*"))
    except OSError:
        return
    for path in candidates:
        try:
            if _is_safe_artifact(path, root):
                yield path
        except OSError:
            continue


def _matched_lines(text: str, limit: int = 5):
    hits = []
    for line in text.splitlines():
        if classify_reason(line):
            hits.append(_truncate(line.strip()))
        if len(hits) >= limit:
            break
    return hits


# --------------------------------------------------------------------------- scanning
def scan(root: Path) -> dict:
    artifacts = {
        "judged": [],
        "summaries": [],
        "configs": [],
        "logs": [],
        "trajectories": [],
        "reports": [],
        "judge_details": [],
    }
    errors: list[str] = []

    for path in _iter_files(root):
        name = path.name.lower()
        if name == "judged.json":
            artifacts["judged"].append(path)
        elif name == "summary.json":
            artifacts["summaries"].append(path)
        elif name == "config.json":
            artifacts["configs"].append(path)
        elif name.endswith(".jsonl"):
            artifacts["trajectories"].append(path)
        elif name == "report.json":
            artifacts["reports"].append(path)
        elif name.endswith(".json"):
            # Judge details normally end in _judge.json, but equivalent
            # producers may use another name. Parse all remaining JSON files
            # and retain only those that actually contain rubric/criterion data.
            artifacts["judge_details"].append(path)
        elif name.endswith(".log") or name.startswith("hevo_"):
            artifacts["logs"].append(path)

    # --- judged rows (score source) --------------------------------------
    rows: list[dict] = []
    for path in artifacts["judged"]:
        data, err = _read_json(path)
        if err:
            errors.append(err)
            continue
        if not isinstance(data, list):
            errors.append(f"unexpected judged.json shape in {path} (expected list)")
            continue
        rows.extend(r for r in data if isinstance(r, dict))

    graded = [r for r in rows if _is_graded(r)]
    ungraded = [r for r in rows if not _is_graded(r)]
    # Поля есть, но вне 0..n_criteria / bool / не число: такие строки не graded
    # и не должны молча давать score > 1 или отрицательный.
    invalid_score_rows = [r for r in ungraded if _invalid_score_row(r)]
    score = round(sum(_frac(r) for r in graded) / len(graded), 4) if graded else None

    # --- judge detail files (per-criterion results) ----------------------
    judge_by_model: dict[str, dict] = {}
    for path in sorted(artifacts["judge_details"]):
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if not any(
            isinstance(data.get(key), list)
            for key in ("rubrics", "details", "criteria", "criteria_results")
        ):
            continue
        model = _detail_model(data, path)
        if not model:
            continue
        previous = judge_by_model.get(model)
        if previous is None or len(_criteria_outcomes(data)) > len(
            _criteria_outcomes(previous)
        ):
            judge_by_model[model] = data
    criteria, criteria_error = _criteria_breakdown(rows, judge_by_model)

    # --- summaries (domain/task/errors) ----------------------------------
    domains, tasks, summary_errors, selections = set(), set(), [], 0
    ks: set[int] = set()
    for path in artifacts["summaries"]:
        data, err = _read_json(path)
        if err:
            errors.append(err)
            continue
        if not isinstance(data, dict):
            errors.append(f"unexpected summary.json shape in {path} (expected object)")
            continue
        task_id = str(data.get("task_id") or "").strip()
        if task_id:
            tasks.add(task_id)
            domains.add(str(data.get("domain") or task_id.split("/", 1)[0]))
        if isinstance(data.get("k"), int) and not isinstance(data.get("k"), bool):
            ks.add(data["k"])
        for e in data.get("errors") or []:
            summary_errors.append(str(e))
        for mode, rec in (data.get("modes") or {}).items():
            if not isinstance(rec, dict):
                continue
            for stage in rec.get("stages") or []:
                if isinstance(stage, dict):
                    if stage.get("error"):
                        summary_errors.append(f"{mode}/{stage.get('label', '?')}: {stage['error']}")
                    if stage.get("execution_failed") and not stage.get("error"):
                        summary_errors.append(f"{mode}/{stage.get('label', '?')}: execution failed")
            if rec.get("error"):
                summary_errors.append(f"{mode}: {rec['error']}")
        for mode, sel in (data.get("selections") or {}).items():
            if not isinstance(sel, dict):
                continue
            selections += 1
            if sel.get("error"):
                summary_errors.append(f"selection {mode}: {sel['error']}")

    if not tasks:  # fall back to judged rows
        for row in rows:
            task_id = str(row.get("task_id") or row.get("task") or "").strip()
            if task_id:
                tasks.add(task_id)
                domains.add(task_id.split("/", 1)[0])
            if isinstance(row.get("k"), int) and not isinstance(row.get("k"), bool):
                ks.add(row["k"])

    # --- namespace identity (models) --------------------------------------
    solver_model = os.environ.get("HARNESS2_SOLVER_MODEL") or ""
    judge_model = os.environ.get("HARNESS2_JUDGE_MODEL") or ""
    for path in artifacts["configs"]:
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        solver_model = solver_model or str(data.get("executor") or "")
        judge_model = judge_model or str(data.get("judge") or "")

    # --- signal texts for failure classification ---------------------------
    judged_signals = [str(r.get("error") or "") for r in rows if r.get("error")]
    runner_signals = list(summary_errors)
    log_texts = []
    for path in artifacts["logs"]:
        text = _read_log(path)
        if text:
            log_texts.append((path, text))
    judge_logs = [(p, t) for p, t in log_texts if "judge" in p.name.lower()]
    runner_logs = [(p, t) for p, t in log_texts if "judge" not in p.name.lower()]
    judged_signals += [t for _, t in judge_logs]
    runner_signals += [t for _, t in runner_logs]

    judge_blob = "\n".join(judged_signals)
    runner_blob = "\n".join(runner_signals)
    judge_reason = classify_reason(judge_blob)
    runner_reason = classify_reason(runner_blob)

    # --- unscored count ----------------------------------------------------
    if rows:
        unscored = len(ungraded)
    else:
        unscored = selections  # selections exist but judge produced nothing

    # --- status --------------------------------------------------------------
    if score is not None:
        status = "success"
        reason = None
    elif judge_reason:
        status = "no_score"
        reason = judge_reason
    elif runner_reason and _is_provider_reason(runner_reason):
        status = "provider_error"
        reason = runner_reason
    elif invalid_score_rows:
        status = "error"
        reason = "invalid judged rows"
    elif rows or selections or artifacts["summaries"] or log_texts:
        status = "no_score"
        reason = judge_reason or "unknown"
    elif artifacts["judged"]:
        status = "error"
        reason = "no valid judged rows"
    else:
        status = "error"
        reason = "no artifacts found under root"

    # --- wall clock ---------------------------------------------------------
    wall_s = _wall_seconds(root, artifacts)

    # Optional pre-existing report.json supplies wall time only.  Its score is
    # deliberately not trusted: without a graded row in this root there is no
    # current benchmark result to report as success.
    for path in artifacts["reports"]:
        data, err = _read_json(path)
        if err or not isinstance(data, dict):
            continue
        if (
            wall_s is None
            and isinstance(data.get("wall_s"), (int, float))
            and not isinstance(data.get("wall_s"), bool)
            and math.isfinite(data["wall_s"])
        ):
            wall_s = float(data["wall_s"])

    # --- error strings --------------------------------------------------------
    for sig in judged_signals + runner_signals:
        for line in _matched_lines(sig):
            entry = f"signal: {line}"
            if entry not in errors:
                errors.append(entry)
    for e in summary_errors:
        entry = _truncate(str(e))
        if entry and entry not in errors:
            errors.append(entry)
    for e in (str(r.get("error")) for r in ungraded if r.get("error")):
        entry = f"judge row {e}"
        if entry not in errors:
            errors.append(entry)
    if status == "no_score" and reason:
        errors.append(f"no_score reason: {reason} (from judge output)")
    elif status == "provider_error" and reason:
        errors.append(f"provider_error reason: {reason} (from runner output)")
    elif status == "error":
        errors.append(reason or "unknown error")
    if invalid_score_rows:
        entry = (
            f"invalid judged rows: {len(invalid_score_rows)} row(s) with "
            "n_passed/n_criteria outside 0..n_criteria or non-integer/bool"
        )
        if entry not in errors:
            errors.append(entry)
    if criteria_error:
        criteria_message = f"criteria breakdown unavailable: {criteria_error}"
        if criteria_message not in errors:
            errors.insert(0, criteria_message)
    errors = errors[:MAX_ERRORS]

    report = {
        "schema": SCHEMA,
        "status": status,
        "score": score,
        "unscored": unscored,
        "wall_s": wall_s,
        "domain": ",".join(sorted(domains)) or "unknown",
        "task": ",".join(sorted(tasks)) or "unknown",
        "solver_model": solver_model or "unknown",
        "judge_model": judge_model or "unknown",
        # Один тип во всех случаях: int или null. Несколько разных k
        # несводимы к одному числу — null, а не список.
        "k": sorted(ks)[0] if len(ks) == 1 else None,
        "rows": len(rows),
        "graded": len(graded),
        "lab": _lab_section(root),
        "tasks": _task_rows(rows),
        "reason": reason,
        "errors": errors,
        "criteria": criteria,
        "artifacts": {
            "judged": len(artifacts["judged"]),
            "summaries": len(artifacts["summaries"]),
            "logs": len(artifacts["logs"]),
            "trajectories": len(artifacts["trajectories"]),
        },
    }
    return _redact_obj(report, collect_secrets())


def _is_score_int(value) -> bool:
    """Счётчик критериев — целое (не bool) и представимое конечным float."""
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_graded(row: dict) -> bool:
    """Строка даёт дробь только при целых 0 <= n_passed <= n_criteria."""
    if not isinstance(row, dict):
        return False
    n_passed, n_criteria = row.get("n_passed"), row.get("n_criteria")
    if not (_is_score_int(n_passed) and _is_score_int(n_criteria)):
        return False
    return n_criteria > 0 and 0 <= n_passed <= n_criteria


def _invalid_score_row(row: dict) -> bool:
    """Score-поля присутствуют, но не проходят тип/границы (не просто absent)."""
    if row.get("n_passed") is None and row.get("n_criteria") is None:
        return False
    return not _is_graded(row)


def _frac(row: dict) -> float:
    try:
        n_passed = float(row["n_passed"])
        n_criteria = float(row["n_criteria"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("score components must be numbers") from exc
    if not (math.isfinite(n_passed) and math.isfinite(n_criteria)) or n_criteria <= 0:
        raise ValueError("score components must be finite with positive n_criteria")
    frac = n_passed / n_criteria
    if not math.isfinite(frac):
        raise ValueError("score fraction must be finite")
    return frac


def _task_rows(rows: list[dict]) -> list[dict]:
    """Aggregate judged rows per task so one weak task is not hidden by the mean."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        task_id = str(row.get("task_id") or row.get("task") or "").strip() or "unknown"
        grouped.setdefault(task_id, []).append(row)

    tasks: list[dict] = []
    for task_id in sorted(grouped):
        task_rows = grouped[task_id]
        graded = [row for row in task_rows if _is_graded(row)]
        score = round(sum(_frac(row) for row in graded) / len(graded), 4) if graded else None
        errors: list[str] = []
        for row in task_rows:
            error = str(row.get("error") or "").strip()
            if error:
                entry = _truncate(error)
                if entry not in errors:
                    errors.append(entry)
        tasks.append(
            {
                "task_id": task_id,
                "domain": task_id.split("/", 1)[0],
                "rows": len(task_rows),
                "graded": len(graded),
                "score": score,
                "errors": errors[:MAX_ERRORS],
            }
        )
    return tasks


def _lab_section(root: Path) -> dict | None:
    """Read the run conditions from lab-manifest.json, keeping known fields only.

    The manifest lives next to the benchmark directory (`runs/<id>/lab-manifest.json`
    for `runs/<id>/jb`); a manifest written inside the root is accepted too.
    Unknown keys are dropped so the report contract cannot grow silently.
    """
    for candidate in (root.parent / "lab-manifest.json", root / "lab-manifest.json"):
        # Fail-closed как _iter_files: symlink (в т.ч. на файл вне root)
        # читать нельзя — иначе внешние данные утекают в поле lab отчёта.
        if candidate == root / "lab-manifest.json":
            if not _is_safe_artifact(candidate, root):
                continue
        elif candidate.is_symlink() or not candidate.is_file():
            continue
        data, err = _read_json(candidate)
        if err or not isinstance(data, dict):
            return None
        return {key: data[key] for key in LAB_FIELDS if key in data}
    return None


def normalize_report(doc: dict) -> dict:
    """Return a v2 report; a stored v1 document is upgraded without losing fields."""
    if not isinstance(doc, dict):
        raise ValueError("report must be a JSON object")
    out = dict(doc)
    source = out.get("schema")
    if source == SCHEMA:
        out.setdefault("lab", None)
        if not isinstance(out.get("tasks"), list):
            out["tasks"] = []
        return out
    # v1 (and legacy documents without a schema) keep every field; the v2
    # sections are additive and explicitly marked as a migration.
    out["schema"] = SCHEMA
    out["migrated_from"] = source or SCHEMA_V1
    out.setdefault("lab", None)
    if not isinstance(out.get("tasks"), list):
        out["tasks"] = []
    return out


def _wall_seconds(root: Path, artifacts: dict) -> float | None:
    # 1) trajectory event timestamps (epoch ms) — most precise
    lo = hi = None
    for path in artifacts["trajectories"]:
        try:
            raw = _read_regular_bounded(path, MAX_LOG_SCAN_BYTES, truncate=True)
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or '"timestamp"' not in line:
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            ts = row.get("timestamp")
            if (
                isinstance(ts, (int, float))
                and not isinstance(ts, bool)
                and math.isfinite(ts)
                and ts > 0
            ):
                lo = ts if lo is None else min(lo, ts)
                hi = ts if hi is None else max(hi, ts)
    if lo is not None and hi is not None:
        wall = round((hi - lo) / 1000.0, 1)
        if math.isfinite(wall):
            return wall
    # 2) mtime span of everything under root
    mtimes = []
    for path in _iter_files(root):
        try:
            mtimes.append(path.stat().st_mtime)
        except OSError:
            continue
    if len(mtimes) >= 2:
        return round(max(mtimes) - min(mtimes), 1)
    return 0.0 if mtimes else None


# --------------------------------------------------------------------------- output
def build_report(root: Path) -> dict:
    return scan(root)


def apply_command_status(
    report: dict,
    *,
    run_rc: int | None = None,
    judge_rc: int | None = None,
    report_rc: int | None = None,
) -> dict:
    """Fail closed when any upstream command in the current run failed.

    A stale graded score must never turn a failed solver/judge/report into a
    successful benchmark.  The command exit codes therefore have precedence
    over the score/status inferred from artifacts.
    """
    exit_codes = {
        "run": run_rc,
        "judge": judge_rc,
        "report": report_rc,
    }
    failed = {name: rc for name, rc in exit_codes.items() if rc is not None and rc != 0}
    if not failed:
        return report

    details = ", ".join(f"{name}={rc}" for name, rc in failed.items())
    report["status"] = "error"
    report["reason"] = "command_failed"
    errors = report.get("errors")
    if not isinstance(errors, list):
        errors = []
    entry = f"current run command failure: {details}"
    if entry not in errors:
        errors.insert(0, entry)
    report["errors"] = errors
    return report


def default_runs_root(env: dict[str, str] | None = None) -> Path:
    """Durable default for `--root`: upstream runs root > durable lab > ./runs/jb."""
    env = os.environ if env is None else env
    explicit = (env.get("HARNESS2_RUNS_DIR") or "").strip()
    if explicit:
        # Upstream HARNESS2_RUNS_DIR is the parent of benchmark-specific
        # directories; JobBench therefore lives under <root>/jb.
        return Path(explicit) / "jb"
    lab_dir = (env.get("HARNESS2_LAB_DIR") or "").strip()
    if lab_dir:
        return Path(lab_dir) / "runs" / "jb"
    return Path("runs/jb")


def render_report(report: dict) -> str:
    return redact_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))


def _exit_code(value: str) -> int:
    try:
        rc = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("exit code must be an integer") from exc
    if rc < 0:
        raise argparse.ArgumentTypeError("exit code must be non-negative")
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=default_runs_root(),
                        help="path to the runs/jb directory "
                             "(default: $HARNESS2_RUNS_DIR/jb, else $HARNESS2_LAB_DIR/runs/jb, else ./runs/jb)")
    parser.add_argument("--out", type=Path, default=None,
                        help="also write the JSON report to this path")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless status == success")
    parser.add_argument("--run-rc", type=_exit_code, default=None, metavar="RC",
                        help="exit code of the current solver command; nonzero forces status=error")
    parser.add_argument("--judge-rc", type=_exit_code, default=None, metavar="RC",
                        help="exit code of the current judge command; nonzero forces status=error")
    parser.add_argument("--report-rc", type=_exit_code, default=None, metavar="RC",
                        help="exit code of the current upstream report command; nonzero forces status=error")
    parser.add_argument("--redact-file", type=Path, default=None, metavar="PATH",
                        help="rewrite PATH with secrets masked (values of KEY/TOKEN/SECRET env vars) and exit")
    parser.add_argument("--read", type=Path, default=None, metavar="FILE",
                        help="read a stored report (v1 or v2), normalize it to the current schema and print it")
    args = parser.parse_args(argv)

    if args.read is not None:
        data, err = _read_json(args.read)
        if err or not isinstance(data, dict):
            print(redact_text(f"read failed: {err or 'not a JSON object'}"), file=sys.stderr)
            return 2
        try:
            print(render_report(normalize_report(data)))
        except (TypeError, ValueError) as exc:
            print(redact_text(f"read failed: {exc}"), file=sys.stderr)
            return 2
        return 0

    if args.redact_file is not None:
        try:
            redact_file(args.redact_file)
        except (OSError, ValueError) as exc:
            print(redact_text(f"redact-file failed: {exc}"), file=sys.stderr)
            return 2
        return 0

    root = args.root
    if not root.is_dir():
        report = {
            "schema": SCHEMA,
            "status": "error",
            "score": None,
            "unscored": 0,
            "wall_s": None,
            "domain": "unknown",
            "task": "unknown",
            "solver_model": os.environ.get("HARNESS2_SOLVER_MODEL") or "unknown",
            "judge_model": os.environ.get("HARNESS2_JUDGE_MODEL") or "unknown",
            "k": None,
            "rows": 0,
            "graded": 0,
            "lab": None,
            "tasks": [],
            "reason": "root not found",
            "errors": [
                f"runs root not found: {root}",
                "criteria breakdown unavailable: runs root not found",
            ],
            "criteria": None,
            "artifacts": {"judged": 0, "summaries": 0, "logs": 0, "trajectories": 0},
        }
    else:
        try:
            report = build_report(root)
        except Exception as exc:  # never leak a traceback with secrets into CI logs
            report = _redact_obj({
                "schema": SCHEMA,
                "status": "error",
                "score": None,
                "unscored": 0,
                "wall_s": None,
                "domain": "unknown",
                "task": "unknown",
                "solver_model": "unknown",
                "judge_model": "unknown",
                "k": None,
                "rows": 0,
                "graded": 0,
                "lab": None,
                "tasks": [],
                "reason": "internal error",
                "errors": [
                    f"internal error: {_truncate(str(exc))}",
                    "criteria breakdown unavailable: report could not be built",
                ],
                "criteria": None,
                "artifacts": {"judged": 0, "summaries": 0, "logs": 0, "trajectories": 0},
            }, collect_secrets())

    report = apply_command_status(
        report,
        run_rc=args.run_rc,
        judge_rc=args.judge_rc,
        report_rc=args.report_rc,
    )
    try:
        rendered = render_report(report)
    except (TypeError, ValueError) as exc:
        print(redact_text(f"cannot render report: {exc}"), file=sys.stderr)
        return 2
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            print(redact_text(f"cannot write --out {args.out}: {exc}"), file=sys.stderr)
            return 2
    print(rendered)
    if args.strict and report.get("status") != "success":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
