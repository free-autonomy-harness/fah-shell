#!/usr/bin/env python3
"""JobBench adapter, slice 1 (#195): фиксированный манифест → две ноги → отчёт.

Контракт среза 1 (T54, #195):
- манифест `benchmarks/jobbench-v1/tasks.json` фиксирует набор задач
  `{id, issue_body, base_sha, model_pin, seed}`; порядок объявления стабилен,
  дубли id запрещены;
- каждая задача гоняется двумя ногами (`baseline`, `retrieved`) строго
  последовательно через инжектируемый runner-callable `runner(task, leg)`;
  параллельных пар нет (обычный цикл, без потоков/процессов);
- per-task строка отчёта собирает pass/fail, patch diff (текст + размер +
  sha256), verify-исход, attempts, seed/base SHA/model, а также retry-
  (`pr_iterations`/`retry_count`/`retried`/`retry_reason`) и merge-поля
  (`merged`/`merge_sha`/`valid_pr`/`reverted`) — неизвестное остаётся `None`;
- агрегаты детерминированы: тот же манифест + те же ответы runner дают
  побайтно тот же `bench_report.json` (в отчёте нет времени и случайных id,
  строки идут в порядке манифеста, JSON пишется с sorted keys);
- `bench_report.json` + `bench_report.md` пишет `write_report` (или CLI
  `run` по офлайн-фикстурам).

Импорт существующих модулей — только через публичный API: переиспользуются
redaction-хелперы `scripts/ab_support.py` (`redact_text`/`redact_obj`) плюс
канон `KEY=value`-маскирования из `publish_lessons.redact_quarantine_text`
(секрет может не лежать в env).
`ab_report.py`, `ab_compare.py`, `ab_quality.py` не импортируются и не
меняются (T8/#25); `ab_benchmark.py` тоже не меняется.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_support import redact_text  # noqa: E402

# Канон redaction из `publish_lessons.redact_quarantine_text` (P2 №2+№3):
# env-секреты + высоконадёжные паттерны + `KEY=value`-присваивания, даже
# если секрет не лежит в os.environ (`NVIDIA_API_KEY=hunter2`). Паттерн —
# линейный (без O(n²) бэктрекинга), см. publish_lessons._ENV_ASSIGNMENT.
_ENV_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?=[A-Za-z0-9_.-]*(?:KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY))"
    r"([A-Za-z0-9_.-]*\s*[=:]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\])\"']+)",
    re.IGNORECASE,
)


def _redact_canonical(value: Any) -> str:
    """redact_text + KEY=value → *** (секрет мог не быть в env)."""
    out = redact_text(value)
    return _ENV_ASSIGNMENT.sub(lambda m: m.group(1) + "***", out)


def _redact_obj_canonical(value: Any) -> Any:
    """Рекурсивно отредактировать строки в JSON-совместимой структуре."""
    if isinstance(value, str):
        return _redact_canonical(value)
    if isinstance(value, list):
        return [_redact_obj_canonical(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_obj_canonical(item) for item in value)
    if isinstance(value, dict):
        return {key: _redact_obj_canonical(item) for key, item in value.items()}
    return value

SCHEMA_MANIFEST = "fah-shell-jobbench-bench-manifest/v1"
SCHEMA_FIXTURES = "fah-shell-jobbench-bench-fixtures/v1"
SCHEMA_REPORT = "fah-shell-jobbench-bench-report/v1"

# Предел размера JSON-входа (манифест/фикстуры): реальные файлы — единицы КБ,
# 4 МиБ с большим запасом. Файл больше лимита не читается целиком (fail-closed),
# как в extract_lesson.MAX_JSON_FILE_BYTES / ab_benchmark.MAX_JSON_FILE_BYTES.
MAX_JSON_FILE_BYTES = 4 * 1024 * 1024

# Порядок ног фиксирован и одинаков для каждой задачи: пара baseline→retrieved
# идёт подряд, задачи — в порядке манифеста.
LEGS = ("baseline", "retrieved")
DEFAULT_MANIFEST = ROOT / "benchmarks" / "jobbench-v1" / "tasks.json"
REPORT_JSON = "bench_report.json"
REPORT_MARKDOWN = "bench_report.md"

_MANIFEST_KEYS = {"schema", "name", "tasks"}
_TASK_KEYS = {"id", "issue_body", "base_sha", "model_pin", "seed"}
_FIXTURES_KEYS = {"schema", "results"}
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_STATUS_PASS = {"passed", "pass", "success", "succeeded", "ok"}
_STATUS_FAIL = {"failed", "fail", "failure"}


class BenchError(ValueError):
    """Ошибка входа/конфигурации адаптера, которую можно показать пользователю."""


# --------------------------------------------------------------------------- helpers
def _safe_text(value: str) -> str:
    """Заменить lone surrogate на U+FFFD: строка остаётся валидным UTF-8.

    JSON допускает escape вида ``"\\ud800"``, но такая строка не кодируется в
    UTF-8 и позже роняет sha256/запись отчёта. Замена (как ``errors=replace``
    при чтении внешних данных) сохраняет длину смыслового текста и не даёт
    трейсбека; валидный unicode не меняется. (Перенос из ab_benchmark.)
    """
    return _SURROGATE_RE.sub("\ufffd", value)


def _field_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BenchError(f"{field}: ожидается строка, получено {type(value).__name__}")
    text = _safe_text(value).strip()
    return text or None


def _field_body(value: Any, field: str) -> str | None:
    """Текст issue_body сохраняется дословно; пустым считается только whitespace."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise BenchError(f"{field}: ожидается строка, получено {type(value).__name__}")
    value = _safe_text(value)
    return value if value.strip() else None


def _field_int(value: Any, field: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise BenchError(f"{field}: ожидается целое число, получено {value!r}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            number = int(value.strip())
        except ValueError as exc:
            # int() отказывается от строк длиннее лимита цифр (Python 3.11+):
            # это ошибка входа, а не трейсбек наружу.
            raise BenchError(f"{field}: слишком длинное целое число") from exc
    else:
        raise BenchError(f"{field}: ожидается целое число, получено {value!r}")
    if number < minimum:
        raise BenchError(f"{field}: значение {number} меньше допустимого {minimum}")
    return number


def _field_bool(value: Any, field: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise BenchError(f"{field}: ожидается bool/1/0, получено {value!r}")


def _canonical_sha(value: Any) -> str | None:
    """Канонический регистр base SHA: валидный 40-hex приводится к lower-case.

    Невалидное значение возвращается как есть, чтобы расхождение пина было
    честно зафиксировано, а не замаскировано ошибкой парсинга.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text.lower() if _SHA_RE.fullmatch(text.lower()) else text


def _require_sha(value: Any, field: str) -> str:
    text = _field_str(value, field)
    if text is None or not _SHA_RE.fullmatch(text.lower()):
        raise BenchError(f"{field}: ожидается base SHA (40 hex), получено {value!r}")
    return _canonical_sha(text) or text.lower()


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _avg(values: list[int | float]) -> float | None:
    if not values:
        return None
    try:
        return round(sum(values) / len(values), 2)
    except OverflowError as exc:
        # Огромное целое (attempts/retry_count) не представимо float:
        # это ошибка входа отчёта, а не трейсбек.
        raise BenchError("aggregate: число вне представимого диапазона float") from exc


# --------------------------------------------------------------------------- manifest
@dataclass(frozen=True)
class BenchTask:
    """Одна фиксированная задача манифеста с собственными пинами."""

    id: str
    issue_body: str
    base_sha: str
    model_pin: str
    seed: int


@dataclass(frozen=True)
class BenchManifest:
    """Фиксированный набор задач; порядок `tasks` — стабильный порядок прогона."""

    name: str
    tasks: tuple[BenchTask, ...]

    @property
    def task_ids(self) -> list[str]:
        return [task.id for task in self.tasks]

    def task(self, task_id: str) -> BenchTask:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise BenchError(f"manifest: неизвестная задача {task_id!r}")

    def canonical(self) -> dict[str, Any]:
        """Нормализованное содержимое, от которого считается sha256 манифеста."""
        return {
            "schema": SCHEMA_MANIFEST,
            "name": self.name,
            "tasks": [
                {
                    "id": task.id,
                    "issue_body": task.issue_body,
                    "base_sha": task.base_sha,
                    "model_pin": task.model_pin,
                    "seed": task.seed,
                }
                for task in self.tasks
            ],
        }

    def sha256(self) -> str:
        canonical = json.dumps(
            self.canonical(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_manifest(data: Any) -> BenchManifest:
    """Строго разобрать манифест (без чтения сети/файлов)."""
    if not isinstance(data, dict):
        raise BenchError(f"manifest: ожидается JSON-объект, получено {type(data).__name__}")
    unknown = set(data) - _MANIFEST_KEYS
    if unknown:
        raise BenchError(f"manifest: неизвестные поля {sorted(unknown)}")
    if data.get("schema") != SCHEMA_MANIFEST:
        raise BenchError(
            f"manifest.schema: ожидается {SCHEMA_MANIFEST!r}, получено {data.get('schema')!r}"
        )
    name = _field_str(data.get("name"), "manifest.name")
    if name is None:
        raise BenchError("manifest.name: обязательное непустое поле")
    tasks_raw = data.get("tasks")
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise BenchError("manifest.tasks: ожидается непустой список задач")

    tasks: list[BenchTask] = []
    seen: set[str] = set()
    for index, entry in enumerate(tasks_raw):
        where = f"manifest.tasks[{index}]"
        if not isinstance(entry, dict):
            raise BenchError(f"{where}: ожидается объект задачи")
        extra = set(entry) - _TASK_KEYS
        if extra:
            raise BenchError(f"{where}: неизвестные поля {sorted(extra)}")
        task_id = _field_str(entry.get("id"), f"{where}.id")
        if task_id is None or any(ch.isspace() for ch in task_id):
            raise BenchError(f"{where}.id: обязательная непустая строка без пробелов")
        if task_id in seen:
            raise BenchError(f"{where}.id: дубль задачи {task_id!r}")
        seen.add(task_id)
        issue_body = _field_body(entry.get("issue_body"), f"{where}.issue_body")
        if issue_body is None:
            raise BenchError(f"{where}.issue_body: обязательный непустой текст")
        base_sha = _require_sha(entry.get("base_sha"), f"{where}.base_sha")
        model_pin = _field_str(entry.get("model_pin"), f"{where}.model_pin")
        if model_pin is None or any(ch.isspace() for ch in model_pin):
            raise BenchError(f"{where}.model_pin: обязательная непустая строка без пробелов")
        seed = _field_int(entry.get("seed"), f"{where}.seed", minimum=-2**63)
        if seed is None:
            raise BenchError(f"{where}.seed: обязательное целое поле")
        tasks.append(
            BenchTask(
                id=task_id,
                issue_body=issue_body,
                base_sha=base_sha,
                model_pin=model_pin,
                seed=seed,
            )
        )
    return BenchManifest(name=name, tasks=tuple(tasks))


def _reject_json_constant(token: str) -> Any:
    """Отклонить NaN/Infinity/-Infinity: вход бенча — строгий JSON."""
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _parse_json_float(text: str) -> float:
    """Разобрать JSON-float, только конечный (1e400 → inf → отказ).

    ``parse_constant`` не ловит переполнение валидного литерала ``1e400``:
    Python ``json.loads`` молча отдаёт ``inf``, поэтому нужен ``parse_float``
    с проверкой ``math.isfinite`` (канон extract_lesson PR #100).
    """
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number {text!r} is not allowed")
    return value


def _read_regular_bounded(path: Path, limit: int, what: str) -> bytes:
    """Прочитать обычный файл не больше limit байт (fail-closed на symlink).

    lstat отсекает symlink/не-обычный файл до open; O_NOFOLLOW + O_NONBLOCK
    закрывают гонку подмены (symlink→ELOOP, FIFO не блокирует); fstat
    подтверждает обычный файл. Файл больше limit байт не читается целиком
    (читается максимум limit+1 байт).
    """
    if path.is_symlink():
        raise BenchError(f"{what}: refusing symlink file: {path}")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise BenchError(f"{what}: refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise BenchError(f"{what}: not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BenchError(f"{what}: not a regular file: {path}")
        if st.st_size > limit:
            raise BenchError(
                f"{what}: файл больше лимита {limit} байт ({path})"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        raise BenchError(f"{what}: файл больше лимита {limit} байт ({path})")
    return raw


def _load_json_file(path: str | Path, what: str) -> Any:
    """Прочитать локальный JSON fail-closed: любая ошибка входа → BenchError.

    Symlink/не-обычный файл и файл больше ``MAX_JSON_FILE_BYTES`` отклоняются
    до чтения целиком (как в extract_lesson._read_regular_bounded). Строгий
    JSON: NaN/Infinity-литералы и float-переполнение (``1e400`` → ``inf``)
    запрещены. ``json.loads`` на гигантском целом числе поднимает ValueError
    (лимит цифр int в Python 3.11+), а на глубоко вложенном документе —
    RecursionError; оба случая — контролируемая ошибка входа, не трейсбек.
    """
    file_path = Path(path)
    try:
        raw = _read_regular_bounded(file_path, MAX_JSON_FILE_BYTES, what)
    except FileNotFoundError as exc:
        raise BenchError(f"{what}: файл не найден: {file_path}") from exc
    except BenchError:
        raise
    except OSError as exc:
        raise BenchError(f"{what}: не читается файл ({file_path}): {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BenchError(f"{what}: не читается UTF-8 текст ({file_path}): {exc}") from exc
    try:
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float,
        )
    except json.JSONDecodeError as exc:
        raise BenchError(f"{what}: не читается JSON ({file_path}): {exc}") from exc
    except RecursionError as exc:
        raise BenchError(f"{what}: слишком глубокая вложенность JSON ({file_path})") from exc
    except ValueError as exc:
        raise BenchError(f"{what}: недопустимое число в JSON ({file_path}): {exc}") from exc


def load_manifest(path: str | Path) -> BenchManifest:
    """Загрузить манифест с диска (только локальный файл, без сети)."""
    return parse_manifest(_load_json_file(path, "manifest"))


# --------------------------------------------------------------------------- results
@dataclass(frozen=True)
class TaskResult:
    """Нормализованный результат одной (задача, нога)."""

    task_id: str
    leg: str
    passed: bool | None
    status: str
    verify_passed: bool | None
    attempts: int | None
    seed: int
    base_sha: str
    model: str
    patch: str | None
    pr_iterations: int | None = None
    retry_count: int | None = None
    retry_reason: str | None = None
    merged: bool | None = None
    merge_sha: str | None = None
    valid_pr: bool | None = None
    reverted: bool | None = None

    @property
    def patch_size(self) -> int | None:
        return None if self.patch is None else len(self.patch)

    @property
    def patch_sha256(self) -> str | None:
        if self.patch is None:
            return None
        return hashlib.sha256(self.patch.encode("utf-8")).hexdigest()

    @property
    def retried(self) -> bool | None:
        return None if self.retry_count is None else self.retry_count > 0

    def pin_ok(self, task: BenchTask) -> bool:
        return (self.seed, self.base_sha, self.model) == (
            task.seed,
            task.base_sha,
            task.model_pin,
        )

    def row(self, task: BenchTask) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "leg": self.leg,
            "passed": self.passed,
            "status": self.status,
            "verify_passed": self.verify_passed,
            "attempts": self.attempts,
            "seed": self.seed,
            "base_sha": self.base_sha,
            "model": self.model,
            "patch": self.patch,
            "patch_size": self.patch_size,
            "patch_sha256": self.patch_sha256,
            "pr_iterations": self.pr_iterations,
            "retry_count": self.retry_count,
            "retried": self.retried,
            "retry_reason": self.retry_reason,
            "merged": self.merged,
            "merge_sha": self.merge_sha,
            "valid_pr": self.valid_pr,
            "reverted": self.reverted,
            "pin_ok": self.pin_ok(task),
        }


def normalize_result(raw: Mapping[str, Any], task: BenchTask, leg: str) -> TaskResult:
    """Привести сырой ответ runner-а к строке отчёта.

    Неизвестное качество остаётся `None` (никогда не выдуманные True/False/0).
    Отсутствующие seed/base_sha/model берутся из пинов задачи; явно заданное
    расхождение сохраняется как есть и ловится сравнением `pin_ok`, а не
    затирается.
    """
    if leg not in LEGS:
        raise BenchError(f"result: нога {leg!r} не поддерживается, ожидается {list(LEGS)}")
    if not isinstance(raw, Mapping):
        raise BenchError(f"result[{task.id}/{leg}]: ожидается объект результата")
    where = f"result[{task.id}/{leg}]"

    raw_id = _field_str(raw.get("id"), f"{where}.id")
    if raw_id != task.id:
        raise BenchError(f"{where}.id: {raw_id!r} != {task.id!r}")
    raw_leg = _field_str(raw.get("leg"), f"{where}.leg")
    if raw_leg != leg:
        raise BenchError(f"{where}.leg: {raw_leg!r} != {leg!r}")

    passed = _field_bool(raw.get("passed"), f"{where}.passed")
    status = _field_str(raw.get("status"), f"{where}.status")
    if passed is None and status is not None:
        lowered = status.lower()
        if lowered in _STATUS_PASS:
            passed = True
        elif lowered in _STATUS_FAIL:
            passed = False
    if status is None:
        status = "passed" if passed is True else "failed" if passed is False else "unknown"

    seed = _field_int(raw.get("seed"), f"{where}.seed", minimum=-2**63)
    if seed is None:
        seed = task.seed
    base_sha = _canonical_sha(_field_str(raw.get("base_sha"), f"{where}.base_sha")) or task.base_sha
    model = _field_str(raw.get("model"), f"{where}.model") or task.model_pin

    # retry: явный retry_count важнее производных; pr_iterations и attempts
    # дают его только когда явного нет (та же семантика, что ab_benchmark).
    pr_iterations = _field_int(raw.get("pr_iterations"), f"{where}.pr_iterations", minimum=0)
    attempts = _field_int(raw.get("attempts"), f"{where}.attempts", minimum=0)
    retry_count = _field_int(raw.get("retry_count"), f"{where}.retry_count", minimum=0)
    if retry_count is None and pr_iterations is not None:
        retry_count = max(0, pr_iterations - 1)
    if retry_count is None and attempts is not None:
        retry_count = max(0, attempts - 1)

    patch_raw = raw.get("patch")
    if patch_raw is None:
        patch = None
    elif isinstance(patch_raw, str):
        # Патч хранится уже отредактированным: sha256/размер в отчёте обязаны
        # соответствовать именно тому тексту, который записан.
        patch = _redact_canonical(_safe_text(patch_raw))
    else:
        raise BenchError(f"{where}.patch: ожидается строка unified diff, получено {patch_raw!r}")

    return TaskResult(
        task_id=task.id,
        leg=leg,
        passed=passed,
        status=status,
        verify_passed=_field_bool(raw.get("verify_passed"), f"{where}.verify_passed"),
        attempts=attempts,
        seed=seed,
        base_sha=base_sha,
        model=model,
        patch=patch,
        pr_iterations=pr_iterations,
        retry_count=retry_count,
        retry_reason=_field_str(raw.get("retry_reason"), f"{where}.retry_reason"),
        merged=_field_bool(raw.get("merged"), f"{where}.merged"),
        merge_sha=_field_str(raw.get("merge_sha"), f"{where}.merge_sha"),
        valid_pr=_field_bool(raw.get("valid_pr"), f"{where}.valid_pr"),
        reverted=_field_bool(raw.get("reverted"), f"{where}.reverted"),
    )


# --------------------------------------------------------------------------- report
def _leg_metrics(rows: list[TaskResult]) -> dict[str, Any]:
    known = [row for row in rows if row.passed is not None]
    verify_known = [row for row in rows if row.verify_passed is not None]
    attempts = [row.attempts for row in rows if row.attempts is not None]
    patches = [row.patch_size for row in rows if row.patch_size is not None]
    merged_known = [row for row in rows if row.merged is not None]
    retry_known = [row for row in rows if row.retried is not None]
    retry_counts = [row.retry_count for row in rows if row.retry_count is not None]
    return {
        "runs": len(rows),
        "passed_count": sum(1 for row in rows if row.passed is True),
        "failed_count": sum(1 for row in rows if row.passed is False),
        "unknown_count": sum(1 for row in rows if row.passed is None),
        "pass_rate": _rate(sum(1 for row in rows if row.passed is True), len(known)),
        "verify_passed_count": sum(1 for row in rows if row.verify_passed is True),
        "verify_known_count": len(verify_known),
        "verify_rate": _rate(
            sum(1 for row in rows if row.verify_passed is True), len(verify_known)
        ),
        "attempts_total": sum(attempts) if attempts else None,
        "attempts_avg": _avg(attempts),
        "patch_total_size": sum(patches) if patches else None,
        "retry_rate": _rate(sum(1 for row in retry_known if row.retried), len(retry_known)),
        "avg_retry_count": _avg(retry_counts),
        "merged_count": sum(1 for row in merged_known if row.merged is True),
        "merged_rate": _rate(
            sum(1 for row in merged_known if row.merged is True), len(merged_known)
        ),
    }


def build_report(
    manifest: BenchManifest, raw_results: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Собрать детерминированный отчёт из сырых результатов.

    Каждая пара (задача, нога) обязана присутствовать ровно один раз
    (fail-closed): адаптер всегда гоняет обе ноги. Порядок строк отчёта не
    зависит от порядка входа — он всегда «манифест × baseline,retrieved».
    """
    by_key: dict[tuple[str, str], TaskResult] = {}
    for index, raw in enumerate(raw_results):
        if not isinstance(raw, Mapping):
            raise BenchError(f"results[{index}]: ожидается объект результата")
        task_id = _field_str(raw.get("id"), f"results[{index}].id")
        if task_id is None:
            raise BenchError(f"results[{index}].id: обязательное поле")
        try:
            task = manifest.task(task_id)
        except BenchError as exc:
            raise BenchError(f"results[{index}].id: {exc}") from exc
        leg = _field_str(raw.get("leg"), f"results[{index}].leg")
        if leg not in LEGS:
            raise BenchError(f"results[{index}].leg: ожидается одно из {list(LEGS)}, получено {leg!r}")
        key = (task_id, leg)
        if key in by_key:
            raise BenchError(f"results: дубль {task_id} ({leg})")
        by_key[key] = normalize_result(raw, task, leg)

    missing = [
        f"{task.id} ({leg})"
        for task in manifest.tasks
        for leg in LEGS
        if (task.id, leg) not in by_key
    ]
    if missing:
        raise BenchError(f"results: нет результатов для {missing} (обе ноги обязательны)")

    rows = [by_key[(task.id, leg)] for task in manifest.tasks for leg in LEGS]
    by_leg = {leg: _leg_metrics([row for row in rows if row.leg == leg]) for leg in LEGS}

    pin_mismatches: list[str] = []
    regressions: list[str] = []
    improvements: list[str] = []
    for task in manifest.tasks:
        baseline = by_key[(task.id, "baseline")]
        retrieved = by_key[(task.id, "retrieved")]
        for row in (baseline, retrieved):
            if row.seed != task.seed:
                pin_mismatches.append(
                    f"{task.id} ({row.leg}): seed={row.seed!r} != pinned {task.seed!r}"
                )
            if row.base_sha != task.base_sha:
                pin_mismatches.append(
                    f"{task.id} ({row.leg}): base_sha={row.base_sha!r} != pinned {task.base_sha!r}"
                )
            if row.model != task.model_pin:
                pin_mismatches.append(
                    f"{task.id} ({row.leg}): model={row.model!r} != pinned {task.model_pin!r}"
                )
        if baseline.passed is True and retrieved.passed is False:
            regressions.append(task.id)
        if baseline.passed is False and retrieved.passed is True:
            improvements.append(task.id)

    baseline_rate = by_leg["baseline"]["pass_rate"]
    retrieved_rate = by_leg["retrieved"]["pass_rate"]
    delta = (
        round(retrieved_rate - baseline_rate, 4)
        if baseline_rate is not None and retrieved_rate is not None
        else None
    )
    comparison = {
        "legs": list(LEGS),
        "paired_tasks": len(manifest.tasks),
        "baseline_pass_rate": baseline_rate,
        "retrieved_pass_rate": retrieved_rate,
        "pass_rate_delta": delta,
        "regressions": regressions,
        "regression_count": len(regressions),
        "improvements": improvements,
        "improvement_count": len(improvements),
        "pinning_ok": not pin_mismatches,
        "pin_mismatches": pin_mismatches,
        "comparable": not pin_mismatches,
    }
    report = {
        "schema": SCHEMA_REPORT,
        "manifest": {
            "name": manifest.name,
            "sha256": manifest.sha256(),
            "task_count": len(manifest.tasks),
            "task_ids": manifest.task_ids,
        },
        "order": manifest.task_ids,
        "rows": [row.row(manifest.task(row.task_id)) for row in rows],
        "by_leg": by_leg,
        "comparison": comparison,
    }
    return _redact_obj_canonical(report)


class RunnerCallable(Protocol):
    """Интерфейс исполнения одной (задача, нога) — slice 1 офлайн/инжектируемо."""

    def __call__(self, task: BenchTask, leg: str) -> Mapping[str, Any]:
        """Вернуть сырой результат; id/leg можно не дублировать (их знает адаптер)."""
        ...


def run_benchmark(manifest: BenchManifest, runner: RunnerCallable) -> dict[str, Any]:
    """Прогнать все задачи обеими ногами строго последовательно и собрать отчёт.

    Порядок вызовов фиксирован: задача в порядке манифеста × (baseline,
    retrieved). Никакой параллельности: каждый вызов runner завершается до
    следующего.
    """
    if not callable(runner):
        raise BenchError("runner: ожидается callable runner(task, leg)")
    raw_results: list[dict[str, Any]] = []
    for task in manifest.tasks:
        for leg in LEGS:
            raw = runner(task, leg)
            if not isinstance(raw, Mapping):
                raise BenchError(
                    f"runner[{task.id}/{leg}]: ожидается объект результата, "
                    f"получено {type(raw).__name__}"
                )
            entry = dict(raw)
            # id/leg знает адаптер: runner может их не дублировать, но если
            # задал явно — normalize_result поймает расхождение.
            entry.setdefault("id", task.id)
            entry.setdefault("leg", leg)
            raw_results.append(entry)
    return build_report(manifest, raw_results)


# --------------------------------------------------------------------------- markdown
def _fmt_rate(value: Any) -> str:
    return f"{value:.0%}" if isinstance(value, (int, float)) else "—"


def _fmt_bool(value: Any) -> str:
    return "да" if value is True else "нет" if value is False else "unknown"


def _fmt_num(value: Any) -> str:
    return "—" if value is None else str(value)


def render_markdown(report: Mapping[str, Any]) -> str:
    """Markdown-представление отчёта (детерминированное, без времени)."""
    manifest = report.get("manifest") or {}
    lines = [
        "# JobBench A/B: baseline vs retrieved (#195, slice 1)",
        "",
        f"- манифест: `{manifest.get('name')}`, задач: {manifest.get('task_count')}, "
        f"sha256 `{str(manifest.get('sha256') or '')[:12]}…`",
        f"- порядок задач: {', '.join(f'`{task}`' for task in manifest.get('task_ids') or [])}",
        "",
        "| нога | прогонов | pass | fail | unknown | pass rate | verify rate | "
        "retry rate | merged rate | attempts avg | patch size |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    by_leg = report.get("by_leg") or {}
    for leg in LEGS:
        agg = by_leg.get(leg)
        if not agg:
            continue
        lines.append(
            f"| {leg} | {agg.get('runs')} "
            f"| {agg.get('passed_count')} "
            f"| {agg.get('failed_count')} "
            f"| {agg.get('unknown_count')} "
            f"| {_fmt_rate(agg.get('pass_rate'))} "
            f"| {_fmt_rate(agg.get('verify_rate'))} "
            f"| {_fmt_rate(agg.get('retry_rate'))} "
            f"| {_fmt_rate(agg.get('merged_rate'))} "
            f"| {_fmt_num(agg.get('attempts_avg'))} "
            f"| {_fmt_num(agg.get('patch_total_size'))} |"
        )

    comparison = report.get("comparison") or {}
    lines += [
        "",
        "## Сравнение baseline → retrieved",
        "",
        f"- пар задач: {comparison.get('paired_tasks')}",
        f"- pass rate: baseline {_fmt_rate(comparison.get('baseline_pass_rate'))}, "
        f"retrieved {_fmt_rate(comparison.get('retrieved_pass_rate'))}, "
        f"delta {_fmt_num(comparison.get('pass_rate_delta'))}",
        f"- regressions: {comparison.get('regression_count')} "
        f"({', '.join(comparison.get('regressions') or []) or '—'})",
        f"- improvements: {comparison.get('improvement_count')} "
        f"({', '.join(comparison.get('improvements') or []) or '—'})",
        f"- pinning_ok: {_fmt_bool(comparison.get('pinning_ok'))}, "
        f"comparable: {_fmt_bool(comparison.get('comparable'))}",
        "",
        "| задача | нога | passed | verify | merged | retry | attempts | seed | base SHA | patch |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report.get("rows") or []:
        patch_cell = (
            f"{row.get('patch_size')}B `{str(row.get('patch_sha256') or '')[:12]}`"
            if row.get("patch") is not None
            else "—"
        )
        lines.append(
            f"| {row.get('task_id')} | {row.get('leg')} "
            f"| {_fmt_bool(row.get('passed'))} "
            f"| {_fmt_bool(row.get('verify_passed'))} "
            f"| {_fmt_bool(row.get('merged'))} "
            f"| {_fmt_num(row.get('retry_count'))} "
            f"| {_fmt_num(row.get('attempts'))} "
            f"| {row.get('seed')} "
            f"| {str(row.get('base_sha') or '')[:12]} "
            f"| {patch_cell} |"
        )

    lines += ["", "## Пины", ""]
    mismatches = comparison.get("pin_mismatches") or []
    if mismatches:
        lines.append("Нарушения:")
        lines += [f"- {item}" for item in mismatches]
    else:
        lines.append(
            "Нарушений нет: seed/base SHA/model каждой строки совпадают с пинами манифеста."
        )

    patch_rows = [row for row in report.get("rows") or [] if row.get("patch")]
    if patch_rows:
        lines += ["", "## Патчи", ""]
        for row in patch_rows:
            lines += [f"### {row.get('task_id')} ({row.get('leg')})", "", "```diff"]
            lines += str(row.get("patch")).rstrip("\n").splitlines()
            lines += ["```", ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def write_report(report: Mapping[str, Any], out_dir: str | Path) -> dict[str, Path]:
    """Записать `bench_report.json` + `bench_report.md` в `out_dir`."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / REPORT_JSON
    markdown_path = out / REPORT_MARKDOWN
    payload = _redact_obj_canonical(dict(report))
    json_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    markdown_path.write_text(render_markdown(payload), encoding="utf-8")
    return {"json": json_path, "markdown": markdown_path}


# --------------------------------------------------------------------------- fixtures
def load_fixtures(path: str | Path) -> list[dict[str, Any]]:
    """Загрузить локальные фикстуры результатов (офлайн-исполнение slice 1)."""
    raw = _load_json_file(path, "fixtures")
    if not isinstance(raw, dict):
        raise BenchError("fixtures: ожидается JSON-объект {schema, results}")
    unknown = set(raw) - _FIXTURES_KEYS
    if unknown:
        raise BenchError(f"fixtures: неизвестные поля {sorted(unknown)}")
    schema = raw.get("schema")
    if schema is not None and schema != SCHEMA_FIXTURES:
        raise BenchError(f"fixtures.schema: ожидается {SCHEMA_FIXTURES!r}, получено {schema!r}")
    results = raw.get("results")
    if not isinstance(results, list):
        raise BenchError("fixtures.results: ожидается список per-task результатов")
    checked: list[dict[str, Any]] = []
    for index, entry in enumerate(results):
        if not isinstance(entry, dict):
            raise BenchError(f"fixtures.results[{index}]: ожидается объект результата")
        checked.append(dict(entry))
    return checked


class FixtureRunner:
    """Офлайн-runner: отдаёт заранее записанные результаты по (id, нога).

    Сеть и модель не нужны; отсутствующая пара (задача, нога) — ошибка входа,
    а не выдуманный fail.
    """

    def __init__(self, results: Iterable[Mapping[str, Any]]) -> None:
        self._by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for index, raw in enumerate(results):
            if not isinstance(raw, Mapping):
                raise BenchError(f"fixtures.results[{index}]: ожидается объект результата")
            task_id = _field_str(raw.get("id"), f"fixtures.results[{index}].id")
            if task_id is None:
                raise BenchError(f"fixtures.results[{index}].id: обязательное поле")
            leg = _field_str(raw.get("leg"), f"fixtures.results[{index}].leg")
            if leg not in LEGS:
                raise BenchError(
                    f"fixtures.results[{index}].leg: ожидается одно из {list(LEGS)}, получено {leg!r}"
                )
            key = (task_id, leg)
            if key in self._by_key:
                raise BenchError(f"fixtures: дубль результата {task_id} ({leg})")
            self._by_key[key] = dict(raw)

    @classmethod
    def from_path(cls, path: str | Path) -> "FixtureRunner":
        return cls(load_fixtures(path))

    def __call__(self, task: BenchTask, leg: str) -> dict[str, Any]:
        try:
            return dict(self._by_key[(task.id, leg)])
        except KeyError as exc:
            raise BenchError(f"fixtures: нет результата для {task.id} ({leg})") from exc


# --------------------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="JobBench adapter slice 1 (#195): manifest → baseline/retrieved → report",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="провалидировать манифест и напечатать сводку")
    p_check.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)

    p_run = sub.add_parser("run", help="офлайн-прогон по фикстурам и запись отчёта")
    p_run.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p_run.add_argument("--fixtures", required=True, type=Path,
                       help="JSON с per-task результатами фикстур")
    p_run.add_argument("--out-dir", required=True, type=Path,
                       help="куда записать bench_report.json + bench_report.md")
    p_run.add_argument("--strict", action="store_true",
                       help="exit 1 при нарушениях пинов (pinning_ok=false)")

    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        if args.command == "check":
            summary = {
                "name": manifest.name,
                "sha256": manifest.sha256(),
                "task_count": len(manifest.tasks),
                "task_ids": manifest.task_ids,
            }
            print(json.dumps(_redact_obj_canonical(summary), indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        report = run_benchmark(manifest, FixtureRunner.from_path(args.fixtures))
        paths = write_report(report, args.out_dir)
        print(render_markdown(report), end="")
        # Путь из argv может нести surrogateescape-байты ОС: на strict-stderr
        # такой print падал бы UnicodeEncodeError уже после записи отчёта.
        written = f"{_safe_text(str(paths['json']))}, {_safe_text(str(paths['markdown']))}"
        print(f"written: {written}", file=sys.stderr)
        return 1 if args.strict and not report["comparison"]["comparable"] else 0
    except (BenchError, OSError) as exc:
        # Lone surrogate в тексте ошибки (путь/сырое JSON-значение) не
        # кодируется в UTF-8 и роняет print на strict-stderr → санитизируем
        # перед печатью вместе с редактированием секретов.
        message = _redact_canonical(_safe_text(str(exc)))
        print(f"error: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
