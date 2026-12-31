#!/usr/bin/env python3
"""Benchmark-контур для A/B (#195, срезы 1–2): подмножество и lab-исполнение.

Что реализовано (slice 1):
- детерминированный loader фиксированного подмножества задач из JSON
  (`scripts/ab_benchmark.py check --subset ...`): задачи берутся в объявленном
  порядке, дубли запрещены, подмножество хэшируется канонически
  (`subset_sha256` в манифесте);
- пин модели/seed/base SHA в манифесте подмножества: baseline и retrieved
  обязаны идти с одинаковыми пинами, расхождение — нарушение
  (`comparison.pinning_ok=false`, строка в `baseline_check`), а не тихий 0;
- runner-интерфейс поверх существующего JobBench/fallback bench:
  `FixtureRunner` — офлайн-исполнение на локальных фикстурах результатов
  (без внешней сети, без модели, без SWE-bench Lite целиком);
  `JobBenchLabRunner.build_plan` — детерминированный план вызовов
  существующего `scripts/harness2_lab.sh` (offline=1, тот же seed во всех
  вызовах, домены и чанки по 1..3 задач — лимит lab);
- исполнение плана (slice 2): `JobBenchLabRunner.run_task`/`run_plan`
  запускают тот чанк lab (`bash scripts/harness2_lab.sh run`), который
  содержит задачу, с явным различителем режима
  `HARNESS2_MEMORY_MODE=baseline|retrieved` (baseline — память выключена,
  retrieved — включена, по конвенции `ab_report.derive_mode`; lab этот
  env валидирует и пишет в свой манифест, upstream solver он не инжектит —
  см. README), таймаутом из плана и fail-closed ошибками при отсутствии
  lab/плана/отчёта. Результат lab (`harness2-report.json`) разбирается в
  ту же per-task схему среза 1; отсутствие данных остаётся `None`;
- per-task результаты: pass/fail, patch (ссылка/размер/хэш), verify,
  retry (attempts/pr_iterations/retry_count/retry_reason), merge
  (merged/merge_sha/valid_pr/reverted), wall-time и логи (log_ref);
- отчёт `fah-shell-ab-benchmark-report/v1` с quality-метриками
  (pass rate, retry rate, verify success, реальный merge, размер патча,
  regression/improvement по парам задач), а не только wall time;
- честность A/B: runner объявляет capability `memory_injection: bool | None`
  (инжектит ли он уроки в solver). Отчёт несёт
  `comparison.memory_injection`, `comparison.effect_comparable`
  (= `comparable` и инъекция подтверждена) и `comparison.effect_reason`:
  `comparable` по пинам/парам не подменяется, а дельта baseline/retrieved
  не атрибутируется памяти без подтверждённой инъекции. `JobBenchLabRunner`
  объявляет `False` (lab только пробрасывает маркер режима), fixture-runner
  по умолчанию `None` (unknown: записанные результаты инъекцию не доказывают).

Совместимость с `scripts/ab_report.py` — по полям: строки отчёта содержат
все поля строки ab_report (`run/pair/mode/status/model/attempts/
wall_time_s/merged/reverted/pr_iterations/valid_pr/verify_passed/
retry_reason/patch_size/merge_sha/...`) с той же семантикой unknown
(отсутствующие данные — `None`, никогда выдуманные `True/False/0`),
а `by_mode`/`by_pair`/`baseline_check` повторяют форму агрегатов ab_report.
Бенчмарк всегда гоняет ровно два режима — `baseline` и `retrieved`.

Внешние бэкенды из тела #195: предпочтительный SWE-bench Lite слишком
тяжёл для срезов 1–2, поэтому loader принимает его (и fallback-варианты
HumanEval+/MBPP+/LiveCodeBench) как допустимые значения `backend` для
фиксированного подмножества, но ничего не качает: subset-файл всегда
локальный, а исполнение lab идёт только через существующий
`harness2_lab.sh` (по умолчанию offline=1 — без clone/install; живой
`run` на модели по-прежнему требует ключей в окружении вызывающего).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_support import redact_obj, redact_text  # noqa: E402

SCHEMA_SUBSET = "fah-shell-ab-benchmark-subset/v1"
SCHEMA_MANIFEST = "fah-shell-ab-benchmark-manifest/v1"
SCHEMA_REPORT = "fah-shell-ab-benchmark-report/v1"
SCHEMA_FIXTURES = "fah-shell-ab-benchmark-fixtures/v1"
SCHEMA_PLAN = "fah-shell-ab-benchmark-jobbench-plan/v1"

MODES = ("baseline", "retrieved")
BACKENDS = (
    "swe-bench-lite",
    "jobbench-fallback",
    "humaneval-plus",
    "mbpp-plus",
    "livecodebench",
    "fixture",
)
_SHA256_RE = re.compile(r"^[0-9a-f]{40}$")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")
# harness2_lab.sh принимает HARNESS2_MAX_TASKS только в диапазоне 1..3.
JOBBENCH_MAX_TASKS_PER_RUN = 3
LAB_SCRIPT = "scripts/harness2_lab.sh"
# Таймаут одного lab-вызова по умолчанию (секунды): пишется в план и
# используется runner-ом, если явный timeout конструктора не задан.
DEFAULT_LAB_TIMEOUT_S = 3600
# Предел размера JSON-входа бенчмарка (subset/fixtures/lab-report): реальные
# файлы — единицы КБ, 4 МиБ с большим запасом. Файл больше лимита — отказ
# (BenchmarkError), читается не больше limit+1 байт: огромный артефакт не
# материализуется в памяти целиком (как usage.MAX_USAGE_FILE_BYTES).
MAX_JSON_FILE_BYTES = 4 * 1024 * 1024
# Предел stdout/stderr одного lab-вызова: lab печатает отчёт JSON, логи
# solver-а идут файлами. Вывод пишется во временные файлы, читается не больше
# limit+1 байт; превышение — fail-closed BenchmarkError.
MAX_LAB_OUTPUT_BYTES = 8 * 1024 * 1024
# Явный различитель режимов памяти для lab (slice 2). Существующий lab
# режимов baseline/retrieved не различал: env добавлен в план/runner и
# валидируется+записывается самим lab (см. harness2_lab.sh), но pinned
# upstream solver память через него не получает (см. README).
MEMORY_MODE_ENV = "HARNESS2_MEMORY_MODE"
MEMORY_MODES: dict[str, dict[str, Any]] = {
    "baseline": {"memory_mode": "baseline", "memory_enabled": False, "playbook": False},
    "retrieved": {"memory_mode": "retrieved", "memory_enabled": True, "playbook": False},
}

_SUBSET_KEYS = {"schema", "name", "backend", "description", "pinned", "tasks", "modes"}
_PINNED_KEYS = {"model", "seed", "base_sha"}
_TASK_KEYS = {"task_id", "domain", "base_sha", "prompt_ref"}
_STATUS_PASS = {"passed", "pass", "success", "succeeded", "ok"}
_STATUS_FAIL = {"failed", "fail", "failure"}


class BenchmarkError(ValueError):
    """Ошибка входа/конфигурации бенчмарка, которую можно показать пользователю."""


# --------------------------------------------------------------------------- helpers
def _bool_unknown(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _field_bool(value: Any, field: str) -> bool | None:
    if value is None:
        return None
    parsed = _bool_unknown(value)
    if parsed is None:
        raise BenchmarkError(f"{field}: ожидается bool/1/0, получено {value!r}")
    return parsed


def _capability(value: Any, field: str = "memory_injection") -> bool | None:
    """Runner-capability: строго bool или None (unknown), без приведения 1/0.

    «Умеет инжектить» — факт о runner-е, а не числовой флаг: строка/число
    здесь означали бы догадку, поэтому принимаются только явные true/false/null.
    """
    if value is None or isinstance(value, bool):
        return value
    raise BenchmarkError(
        f"{field}: ожидается bool или null (неизвестно), получено {value!r}"
    )


def _field_int(value: Any, field: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    # bool -- подкласс int: JSON true/false отклоняем явно, иначе k=true
    # превратился бы в 1 и attempts=true. Проверка строго до isinstance(int).
    if isinstance(value, bool):
        raise BenchmarkError(f"{field}: ожидается целое число, получено {value!r}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            number = int(value.strip())
        except ValueError as exc:
            # int() отказывается от строк длиннее лимита цифр (Python 3.11+):
            # это ошибка входа, а не трейсбек наружу.
            raise BenchmarkError(f"{field}: слишком длинное целое число") from exc
    else:
        raise BenchmarkError(f"{field}: ожидается целое число, получено {value!r}")
    if number < minimum:
        raise BenchmarkError(f"{field}: значение {number} меньше допустимого {minimum}")
    return number


def _field_float(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BenchmarkError(f"{field}: ожидается число, получено {value!r}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise BenchmarkError(f"{field}: число вне представимого диапазона float") from exc
    if not math.isfinite(number):
        raise BenchmarkError(f"{field}: ожидается конечное число, получено {value!r}")
    if number < 0:
        raise BenchmarkError(f"{field}: отрицательное значение {value!r}")
    return number


def _safe_text(value: str) -> str:
    """Заменить lone surrogate на U+FFFD: строка остаётся валидным UTF-8.

    JSON допускает escape вида ``"\\ud800"``, но такая строка не кодируется в
    UTF-8 и позже роняет sha256/запись отчёта. Замена (как ``errors=replace``
    при чтении внешних данных) сохраняет длину смыслового текста и не даёт
    трейсбеку; валидный unicode не меняется.
    """
    return _SURROGATE_RE.sub("\ufffd", value)


def _field_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BenchmarkError(f"{field}: ожидается строка, получено {type(value).__name__}")
    text = _safe_text(value).strip()
    return text or None


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text).strip("-") or "task"


def _canonical_sha(value: Any) -> str | None:
    """Канонический регистр base_sha: валидный 40-hex приводится к lower-case.

    Невалидное значение возвращается как есть (после strip), чтобы проверка
    пинов честно зафиксировала расхождение, а не маскировала его ошибкой
    парсинга/тихим исправлением.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text.lower() if _SHA256_RE.fullmatch(text.lower()) else text


def _rate(numerator: int, denominator: int) -> float | None:
    """Доля по известным значениям; знаменатель 0 — метрика не определена."""
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _avg(values: list[int | float]) -> float | None:
    if not values:
        return None
    try:
        result = sum(values) / len(values)
    except OverflowError as exc:
        # Огромное целое (attempts/retry/patch_size) не представимо float:
        # это ошибка входа отчёта, а не трейсбек.
        raise BenchmarkError("aggregate: число вне представимого диапазона float") from exc
    if not math.isfinite(result):
        # Сумма конечных слагаемых (1e308 + 1e308) переполняет float в inf:
        # отчёт обязан оставаться строгим JSON, а не публиковать Infinity.
        raise BenchmarkError("aggregate: число вне представимого диапазона float")
    return round(result, 2)


# --------------------------------------------------------------------------- subset
@dataclass(frozen=True)
class PinnedConfig:
    model: str
    seed: int
    base_sha: str


@dataclass(frozen=True)
class BenchmarkTask:
    task_id: str
    domain: str
    base_sha: str | None = None
    prompt_ref: str | None = None

    def effective_base_sha(self, pinned: PinnedConfig) -> str:
        # Per-task override (если задан) побеждает глобальный пин subset;
        # проверка пинов в отчёте сверяет именно effective значение.
        return _canonical_sha(self.base_sha or pinned.base_sha) or pinned.base_sha

    def normalized(self) -> dict[str, Any]:
        data: dict[str, Any] = {"task_id": self.task_id, "domain": self.domain}
        if self.base_sha is not None:
            data["base_sha"] = _canonical_sha(self.base_sha)
        if self.prompt_ref is not None:
            data["prompt_ref"] = self.prompt_ref
        return data


@dataclass(frozen=True)
class BenchmarkSubset:
    name: str
    backend: str
    pinned: PinnedConfig
    tasks: tuple[BenchmarkTask, ...]
    modes: tuple[str, ...] = MODES
    description: str = ""

    @property
    def task_ids(self) -> list[str]:
        return [task.task_id for task in self.tasks]

    def canonical(self) -> dict[str, Any]:
        """Нормализованное содержимое, от которого считается subset_sha256."""
        return {
            "schema": SCHEMA_SUBSET,
            "name": self.name,
            "backend": self.backend,
            "description": self.description,
            "pinned": {
                "model": self.pinned.model,
                "seed": self.pinned.seed,
                "base_sha": _canonical_sha(self.pinned.base_sha),
            },
            "modes": list(self.modes),
            "tasks": [task.normalized() for task in self.tasks],
        }

    def subset_sha256(self) -> str:
        canonical = json.dumps(
            self.canonical(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def manifest(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_MANIFEST,
            "name": self.name,
            "backend": self.backend,
            "description": self.description,
            "model": self.pinned.model,
            "seed": self.pinned.seed,
            "base_sha": _canonical_sha(self.pinned.base_sha),
            "subset_sha256": self.subset_sha256(),
            "modes": list(self.modes),
            "task_count": len(self.tasks),
            "task_ids": self.task_ids,
        }


def _require_sha(value: Any, field: str) -> str:
    text = _field_str(value, field)
    if text is None or not _SHA256_RE.fullmatch(text.lower()):
        raise BenchmarkError(f"{field}: ожидается base SHA (40 hex), получено {value!r}")
    return _canonical_sha(text) or text.lower()


def parse_subset(data: Any) -> BenchmarkSubset:
    """Разобрать и строго провалидировать содержимое subset-JSON (без чтения сети)."""
    if not isinstance(data, dict):
        raise BenchmarkError(f"subset: ожидается JSON-объект, получено {type(data).__name__}")
    unknown = set(data) - _SUBSET_KEYS
    if unknown:
        raise BenchmarkError(f"subset: неизвестные поля {sorted(unknown)}")
    if data.get("schema") != SCHEMA_SUBSET:
        raise BenchmarkError(f"subset.schema: ожидается {SCHEMA_SUBSET!r}, получено {data.get('schema')!r}")

    name = _field_str(data.get("name"), "subset.name")
    if name is None:
        raise BenchmarkError("subset.name: обязательное непустое поле")
    backend = _field_str(data.get("backend"), "subset.backend")
    if backend not in BACKENDS:
        raise BenchmarkError(
            f"subset.backend: ожидается одно из {list(BACKENDS)}, получено {backend!r}"
        )
    description = _field_str(data.get("description"), "subset.description") or ""

    pinned_raw = data.get("pinned")
    if not isinstance(pinned_raw, dict):
        raise BenchmarkError("subset.pinned: ожидается объект {model, seed, base_sha}")
    extra_pinned = set(pinned_raw) - _PINNED_KEYS
    if extra_pinned:
        raise BenchmarkError(f"subset.pinned: неизвестные поля {sorted(extra_pinned)}")
    model = _field_str(pinned_raw.get("model"), "subset.pinned.model")
    if model is None or any(ch.isspace() for ch in model):
        raise BenchmarkError("subset.pinned.model: обязательная непустая строка без пробелов")
    seed = _field_int(pinned_raw.get("seed"), "subset.pinned.seed", minimum=-2**63)
    if seed is None:
        # seed==0 допустим; отсутствие поля недопустимо — пин обязан быть явным.
        raise BenchmarkError("subset.pinned.seed: обязательное целое поле")
    pinned = PinnedConfig(
        model=model, seed=seed, base_sha=_require_sha(pinned_raw.get("base_sha"), "subset.pinned.base_sha")
    )

    modes_raw = data.get("modes", list(MODES))
    if not isinstance(modes_raw, list) or tuple(str(m) for m in modes_raw) != MODES:
        raise BenchmarkError(f"subset.modes: бенчмарк гоняет ровно {list(MODES)} по порядку")

    tasks_raw = data.get("tasks")
    if not isinstance(tasks_raw, list) or not tasks_raw:
        raise BenchmarkError("subset.tasks: ожидается непустой список задач")
    tasks: list[BenchmarkTask] = []
    seen: set[str] = set()
    for index, entry in enumerate(tasks_raw):
        where = f"subset.tasks[{index}]"
        if not isinstance(entry, dict):
            raise BenchmarkError(f"{where}: ожидается объект задачи")
        extra = set(entry) - _TASK_KEYS
        if extra:
            raise BenchmarkError(f"{where}: неизвестные поля {sorted(extra)}")
        task_id = _field_str(entry.get("task_id"), f"{where}.task_id")
        if task_id is None or any(ch.isspace() for ch in task_id):
            raise BenchmarkError(f"{where}.task_id: обязательная непустая строка без пробелов")
        if task_id in seen:
            raise BenchmarkError(f"{where}.task_id: дубль задачи {task_id!r}")
        seen.add(task_id)
        domain = _field_str(entry.get("domain"), f"{where}.domain") or task_id.split("/", 1)[0]
        base_sha = None
        if entry.get("base_sha") is not None:
            base_sha = _require_sha(entry.get("base_sha"), f"{where}.base_sha")
        tasks.append(
            BenchmarkTask(
                task_id=task_id,
                domain=domain,
                base_sha=base_sha,
                prompt_ref=_field_str(entry.get("prompt_ref"), f"{where}.prompt_ref"),
            )
        )
    return BenchmarkSubset(
        name=name, backend=backend, pinned=pinned, tasks=tuple(tasks),
        modes=MODES, description=description,
    )


def _reject_json_constant(token: str) -> Any:
    """Отклонить NaN/Infinity/-Infinity: вход бенчмарка — строгий JSON."""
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


def _read_file_capped(path: Path, limit: int, what: str) -> bytes:
    """Прочитать локальный файл не больше ``limit`` байт (fail-closed).

    Читается максимум ``limit + 1`` байт: превышение (включая гонку роста
    файла после stat) ловится по длине, гигантский файл не читается целиком.
    Symlink/не-обычный файл отклоняется до open (как в extract_lesson PR #93).
    """
    try:
        st = path.lstat()
    except OSError as exc:
        raise BenchmarkError(
            f"{what}: не читается файл ({path}): {exc}"
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise BenchmarkError(f"{what}: refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise BenchmarkError(f"{what}: not a regular file: {path}")
    with path.open("rb") as fh:
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise BenchmarkError(
            f"{what}: файл больше лимита {limit} байт ({path})"
        )
    return raw


def _read_regular_bounded(path: Path, limit: int, what: str) -> bytes:
    """Прочитать обычный файл не больше ``limit`` байт без symlink-гонки.

    lstat отсекает symlink/не-обычный файл до open; O_NOFOLLOW + O_NONBLOCK
    закрывают гонку подмены (symlink→ELOOP, FIFO не блокирует); fstat
    подтверждает обычный файл. Файл больше limit байт не читается целиком
    (как extract_lesson._read_regular_bounded, PR #93).
    """
    if path.is_symlink():
        raise BenchmarkError(f"{what}: refusing symlink file: {path}")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise BenchmarkError(f"{what}: refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise BenchmarkError(f"{what}: not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise BenchmarkError(f"{what}: not a regular file: {path}")
        if st.st_size > limit:
            raise BenchmarkError(
                f"{what}: файл больше лимита {limit} байт ({path})"
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        raise BenchmarkError(
            f"{what}: файл больше лимита {limit} байт ({path})"
        )
    return raw


def _load_json_file(path: str | Path, what: str) -> Any:
    """Прочитать локальный JSON fail-closed: любая ошибка входа → BenchmarkError.

    Symlink/не-обычный файл и файл больше ``MAX_JSON_FILE_BYTES`` отклоняются
    до чтения целиком (канон extract_lesson._read_regular_bounded). Строгий
    JSON: NaN/Infinity-литералы и float-переполнение (``1e400`` → ``inf``)
    запрещены. ``json.loads`` на гигантском целом числе поднимает ValueError
    (лимит цифр int в Python 3.11+), а на глубоко вложенном документе —
    RecursionError; оба случая обязаны быть контролируемой ошибкой входа, а не
    трейсбеком. JSONDecodeError (подкласс ValueError) ловится отдельно ради
    точного сообщения, UnicodeDecodeError — до ValueError.
    """
    file_path = Path(path)
    try:
        raw = _read_regular_bounded(file_path, MAX_JSON_FILE_BYTES, what)
    except FileNotFoundError as exc:
        raise BenchmarkError(f"{what}: файл не найден: {file_path}") from exc
    except BenchmarkError:
        raise
    except OSError as exc:
        raise BenchmarkError(f"{what}: не читается файл ({file_path}): {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BenchmarkError(f"{what}: не читается UTF-8 текст ({file_path}): {exc}") from exc
    try:
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float,
        )
    except json.JSONDecodeError as exc:
        raise BenchmarkError(f"{what}: не читается JSON ({file_path}): {exc}") from exc
    except RecursionError as exc:
        raise BenchmarkError(f"{what}: слишком глубокая вложенность JSON ({file_path})") from exc
    except ValueError as exc:
        raise BenchmarkError(f"{what}: недопустимое число в JSON ({file_path}): {exc}") from exc


def load_subset(path: Path) -> BenchmarkSubset:
    """Загрузить subset JSON с диска (только локальный файл, без сети)."""
    return parse_subset(_load_json_file(path, "subset"))


def select_tasks(
    subset: BenchmarkSubset,
    task_ids: Iterable[str] | None = None,
    limit: int | None = None,
) -> list[BenchmarkTask]:
    """Детерминированный выбор задач: порядок объявления в subset, не вызывающего.

    `task_ids` лишь фильтрует множество; результат всегда идёт в порядке
    subset — повторный выбор одного и того же набора даёт один и тот же
    порядок независимо от порядка аргументов.
    """
    if limit is not None:
        limit = _field_int(limit, "limit", minimum=1)
        if limit is None:
            raise BenchmarkError("limit: ожидается целое >= 1")
    selected = list(subset.tasks)
    if task_ids is not None:
        wanted = [str(t) for t in task_ids]
        unknown = [t for t in wanted if t not in subset.task_ids]
        if unknown:
            raise BenchmarkError(f"subset: неизвестные task_id {unknown}")
        keep = set(wanted)
        selected = [task for task in selected if task.task_id in keep]
    if limit is not None:
        selected = selected[:limit]
    if not selected:
        raise BenchmarkError("subset: выборка задач пуста")
    return selected


# --------------------------------------------------------------------------- results
def _validate_raw_result(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BenchmarkError(f"{where}: ожидается объект результата")
    # Типы канонических полей проверяются строго; неизвестные поля
    # игнорируются при нормализации (совместимость будущих runner-ов).
    task_id = _field_str(raw.get("task_id"), f"{where}.task_id")
    if task_id is None:
        raise BenchmarkError(f"{where}.task_id: обязательное поле")
    mode = _field_str(raw.get("mode"), f"{where}.mode")
    if mode not in MODES:
        raise BenchmarkError(f"{where}.mode: ожидается одно из {list(MODES)}, получено {mode!r}")
    for field in ("passed", "verify_passed", "merged", "reverted", "valid_pr"):
        _field_bool(raw.get(field), f"{where}.{field}")
    for field in ("attempts", "pr_iterations", "retry_count", "patch_size",
                  "tests_run", "tests_passed", "api_calls", "tokens", "lessons_selected", "lessons_skipped"):
        _field_int(raw.get(field), f"{where}.{field}")
    _field_int(raw.get("seed"), f"{where}.seed", minimum=-2**63)
    _field_float(raw.get("wall_time_s"), f"{where}.wall_time_s")
    cost = raw.get("cost_usd")
    if cost is not None:
        _field_float(cost, f"{where}.cost_usd")
    for field in ("status", "model", "route", "patch_ref", "patch_link", "patch_url",
                  "patch_sha256", "merge_sha", "retry_reason", "log_ref", "base_sha", "issue_sha256"):
        _field_str(raw.get(field), f"{where}.{field}")
    return dict(raw)


def load_fixture_results(path: Path) -> list[dict[str, Any]]:
    """Загрузить локальные фикстуры результатов (офлайн slice-1 исполнение)."""
    raw = _load_json_file(path, "fixtures")
    if not isinstance(raw, dict):
        raise BenchmarkError("fixtures: ожидается JSON-объект {schema, results}")
    schema = raw.get("schema")
    if schema is not None and schema != SCHEMA_FIXTURES:
        raise BenchmarkError(f"fixtures.schema: ожидается {SCHEMA_FIXTURES!r}, получено {schema!r}")
    results = raw.get("results")
    if not isinstance(results, list):
        raise BenchmarkError("fixtures.results: ожидается список per-task результатов")
    checked = [_validate_raw_result(entry, f"fixtures.results[{i}]") for i, entry in enumerate(results)]
    seen: set[tuple[str, str]] = set()
    for entry in checked:
        key = (str(entry["task_id"]), str(entry["mode"]))
        if key in seen:
            raise BenchmarkError(f"fixtures: дубль результата {key[0]} ({key[1]})")
        seen.add(key)
    return checked


def normalize_task_result(
    raw: dict[str, Any], subset: BenchmarkSubset, task: BenchmarkTask, mode: str
) -> dict[str, Any]:
    """Привести сырой per-task результат runner-а к строке отчёта.

    Поля строки повторяют строку `ab_report.summarize_run` там, где есть
    пересечение, и добавляют benchmark-поля (`task_id/passed/patch_ref/
    retry_count/tests_*`). Неизвестное качество — `None`, не `False`.
    Модель/seed берутся из пина subset, а base_sha — из effective пина
    задачи (per-task override или глобальный пин), если runner их не задал
    явно; регистр SHA канонизируется к lower-case. Явно заданное
    расхождение сохраняется как есть и позже ловится сравнением
    (`pinning_ok` против того же effective пина), а не затирается.
    """
    raw = _validate_raw_result(raw, f"result[{task.task_id}/{mode}]")
    if str(raw.get("task_id")) != task.task_id:
        raise BenchmarkError(f"result: task_id {raw.get('task_id')!r} != {task.task_id!r}")
    if str(raw.get("mode")) != mode:
        raise BenchmarkError(f"result: mode {raw.get('mode')!r} != {mode!r}")

    passed = _field_bool(raw.get("passed"), "passed")
    raw_status = _field_str(raw.get("status"), "status")
    if passed is None and raw_status is not None:
        lowered = raw_status.lower()
        if lowered in _STATUS_PASS:
            passed = True
        elif lowered in _STATUS_FAIL:
            passed = False
    if raw_status is not None:
        status = raw_status
    elif passed is True:
        status = "passed"
    elif passed is False:
        status = "failed"
    else:
        status = "unknown"

    tests_run = _field_int(raw.get("tests_run"), "tests_run")
    tests_passed = _field_int(raw.get("tests_passed"), "tests_passed")
    verify_passed = _field_bool(raw.get("verify_passed"), "verify_passed")
    if verify_passed is None and tests_run is not None and tests_passed is not None and tests_run > 0:
        verify_passed = tests_passed == tests_run

    pr_iterations = _field_int(raw.get("pr_iterations"), "pr_iterations")
    attempts_present = raw.get("attempts") is not None
    # Unknown остаётся None и не превращается в ложный 0: агрегаты (avg_attempts)
    # пропускают None, а 0 считали бы реальной попыткой.
    attempts = _field_int(raw.get("attempts"), "attempts")
    retry_count = _field_int(raw.get("retry_count"), "retry_count")
    if retry_count is None and pr_iterations is not None:
        retry_count = max(0, pr_iterations - 1)
    if retry_count is None and attempts_present:
        retry_count = max(0, attempts - 1)
    if retry_count is not None and attempts is not None and retry_count > attempts:
        # Явный retry_count не может превышать число попыток: это несогласованные
        # данные отчёта, а не повод молча завысить retry-метрики.
        raise BenchmarkError(
            f"result[{task.task_id}/{mode}].retry_count: {retry_count} "
            f"больше attempts {attempts}"
        )
    retried = (retry_count > 0) if retry_count is not None else None

    patch_ref = (
        _field_str(raw.get("patch_ref"), "patch_ref")
        or _field_str(raw.get("patch_link"), "patch_link")
        or _field_str(raw.get("patch_url"), "patch_url")
    )
    wall = _field_float(raw.get("wall_time_s"), "wall_time_s")
    cost = _field_float(raw.get("cost_usd"), "cost_usd")
    lessons = _field_int(raw.get("lessons_selected"), "lessons_selected")
    if lessons is None:
        # baseline по режиму означает «память выключена» (см. ab_report);
        # у retrieved отсутствие данных остаётся unknown.
        lessons = 0 if mode == "baseline" else None

    model = _field_str(raw.get("model"), "model") or subset.pinned.model
    seed = _field_int(raw.get("seed"), "seed", minimum=-2**63)
    if seed is None:
        seed = subset.pinned.seed
    base_sha = _canonical_sha(_field_str(raw.get("base_sha"), "base_sha")) or task.effective_base_sha(subset.pinned)

    return {
        # --- поля строки ab_report (совместимость по именам и unknown-семантике)
        "run": f"{_slug(task.task_id)}-{mode}",
        "pair": task.task_id,
        "mode": mode,
        "status": status,
        "route": _field_str(raw.get("route"), "route") or subset.backend,
        "model": model,
        "attempts": attempts,
        "wall_time_s": wall if wall is not None else 0.0,
        "api_calls": _field_int(raw.get("api_calls"), "api_calls") or 0,
        "tokens": _field_int(raw.get("tokens"), "tokens") or 0,
        "cost_usd": cost,
        "lessons_selected": lessons,
        "lessons_skipped": _field_int(raw.get("lessons_skipped"), "lessons_skipped") or 0,
        "playbook": False,
        "playbook_sha256": "",
        "issue_sha256": _field_str(raw.get("issue_sha256"), "issue_sha256") or "",
        "merged": _field_bool(raw.get("merged"), "merged"),
        "reverted": _field_bool(raw.get("reverted"), "reverted"),
        "pr_iterations": pr_iterations,
        "memory_error": _field_str(raw.get("memory_error"), "memory_error"),
        "valid_pr": _field_bool(raw.get("valid_pr"), "valid_pr"),
        "verify_passed": verify_passed,
        "retry_reason": _field_str(raw.get("retry_reason"), "retry_reason"),
        "patch_size": _field_int(raw.get("patch_size"), "patch_size"),
        "merge_sha": _field_str(raw.get("merge_sha"), "merge_sha"),
        # --- benchmark-расширения per-task
        "task_id": task.task_id,
        "domain": task.domain,
        "passed": passed,
        "patch_ref": patch_ref,
        "patch_sha256": _field_str(raw.get("patch_sha256"), "patch_sha256"),
        "retry_count": retry_count,
        "retried": retried,
        "tests_run": tests_run,
        "tests_passed": tests_passed,
        "seed": seed,
        "base_sha": base_sha,
        "subset_sha256": subset.subset_sha256(),
        "log_ref": _field_str(raw.get("log_ref"), "log_ref"),
    }


def normalize_results(
    subset: BenchmarkSubset,
    raw_results: Iterable[dict[str, Any]],
    tasks: Iterable[BenchmarkTask] | None = None,
) -> list[dict[str, Any]]:
    """Нормализация с детерминированным порядком: задача (subset) × режим."""
    selected = list(tasks) if tasks is not None else list(subset.tasks)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    order = {task.task_id: index for index, task in enumerate(subset.tasks)}
    selected_ids = {task.task_id for task in selected}
    for raw in raw_results:
        checked = _validate_raw_result(raw, "result")
        key = (str(checked["task_id"]), str(checked["mode"]))
        if key[0] not in selected_ids:
            raise BenchmarkError(f"result: задача {key[0]!r} вне выбранного подмножества")
        if key in by_key:
            raise BenchmarkError(f"result: дубль {key[0]} ({key[1]})")
        by_key[key] = checked
    rows: list[dict[str, Any]] = []
    task_by_id = {task.task_id: task for task in subset.tasks}
    for key in sorted(by_key, key=lambda k: (order.get(k[0], 0), MODES.index(k[1]))):
        task_id, mode = key
        rows.append(normalize_task_result(by_key[key], subset, task_by_id[task_id], mode))
    return rows


# --------------------------------------------------------------------------- runners
class TaskRunner(Protocol):
    """Интерфейс исполнения одной задачи в одном режиме (slice 1 — офлайн).

    ``memory_injection`` — capability runner-а: True, только если retrieved-нога
    реально получает уроки памяти в solver; False, если режимы различаются лишь
    маркером; None, если runner не может это подтвердить. Capability не влияет
    на ``comparable`` (пины/полнота пар), но гейтит ``effect_comparable``.
    """

    memory_injection: bool | None

    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        """Выполнить задачу и вернуть сырой per-task результат (см. normalize_*)."""
        ...


class FixtureRunner:
    """Офлайн-runner: отдаёт заранее записанные локальные фикстуры результатов.

    Это fallback bench slice 1: сеть и модель не нужны, результат полностью
    определяется файлом фикстур. Отсутствующая пара (задача, режим) —
    ошибка входа, а не выдуманный fail.

    ``memory_injection`` по умолчанию None (unknown): фикстуры — запись чужих
    результатов, по ним нельзя доказать, получал ли retrieved-solver уроки.
    Вызывающий может объявить True/False явно, если это известно про источник
    записей; строка/число отвергаются (см. ``_capability``).
    """

    def __init__(
        self,
        results: Iterable[dict[str, Any]],
        *,
        memory_injection: bool | None = None,
    ) -> None:
        self.memory_injection = _capability(memory_injection)
        self._by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for index, raw in enumerate(results):
            checked = _validate_raw_result(raw, f"fixtures.results[{index}]")
            key = (str(checked["task_id"]), str(checked["mode"]))
            if key in self._by_key:
                raise BenchmarkError(f"fixtures: дубль результата {key[0]} ({key[1]})")
            self._by_key[key] = checked

    @classmethod
    def from_path(
        cls, path: Path, *, memory_injection: bool | None = None
    ) -> "FixtureRunner":
        return cls(load_fixture_results(path), memory_injection=memory_injection)

    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        try:
            return dict(self._by_key[(task.task_id, mode)])
        except KeyError as exc:
            raise BenchmarkError(
                f"fixtures: нет результата для {task.task_id} ({mode})"
            ) from exc


def _validate_timeout_s(value: Any, field: str = "timeout_s") -> int:
    timeout = _field_int(value, field, minimum=1)
    if timeout is None:
        raise BenchmarkError(f"{field}: обязательное целое >= 1")
    return timeout


def build_jobbench_plan(
    subset: BenchmarkSubset,
    tasks: Iterable[BenchmarkTask] | None = None,
    *,
    timeout_s: int = DEFAULT_LAB_TIMEOUT_S,
) -> dict[str, Any]:
    """Детерминированный план вызовов существующего JobBench lab (без запуска).

    Группировка — по доменам в порядке первого появления в subset; внутри
    домена задачи режутся чанками по лимиту lab (1..3). План фиксирует тот
    же seed/модель для baseline и retrieved, offline=1, argv существующего
    скрипта и таймаут вызова. Различитель режимов памяти
    (`HARNESS2_MEMORY_MODE`) в шаблонный env чанка не вшит намеренно: он
    добавляется при исполнении конкретного режима в
    `JobBenchLabRunner` (см. `memory_modes` ниже) — сами чанки от режима
    не зависят и остаются детерминированными.
    """
    timeout = _validate_timeout_s(timeout_s)
    selected = list(tasks) if tasks is not None else list(subset.tasks)
    by_domain: dict[str, list[BenchmarkTask]] = {}
    for task in selected:
        by_domain.setdefault(task.domain, []).append(task)
    invocations: list[dict[str, Any]] = []
    for domain, domain_tasks in by_domain.items():
        for start in range(0, len(domain_tasks), JOBBENCH_MAX_TASKS_PER_RUN):
            chunk = domain_tasks[start:start + JOBBENCH_MAX_TASKS_PER_RUN]
            env = {
                "HARNESS2_OFFLINE": "1",
                "HARNESS2_SEED": str(subset.pinned.seed),
                "HARNESS2_DOMAIN": domain,
                "HARNESS2_MAX_TASKS": str(len(chunk)),
                "HARNESS2_SOLVER_MODEL": subset.pinned.model,
                "HARNESS2_IMPROVER_MODEL": subset.pinned.model,
            }
            invocations.append({
                "domain": domain,
                "task_ids": [task.task_id for task in chunk],
                "max_tasks": len(chunk),
                "timeout_s": timeout,
                "env": env,
                "argv": ["bash", LAB_SCRIPT, "run"],
            })
    return {
        "schema": SCHEMA_PLAN,
        "backend": subset.backend,
        "lab_script": LAB_SCRIPT,
        "lab_mode": "run",
        "timeout_s": timeout,
        "modes": list(MODES),
        "memory_modes": {mode: dict(spec) for mode, spec in MEMORY_MODES.items()},
        "memory_mode_env": MEMORY_MODE_ENV,
        "manifest": subset.manifest(),
        "invocations": invocations,
        "notes": [
            "run_task/run_plan execute each invocation per mode with HARNESS2_MEMORY_MODE=baseline|retrieved",
            "lab mode=run resolves provider keys itself (scripts/key_select.py, NVIDIA Q2/service); no key value or key count is embedded in the plan",
            "same pinned model/seed for every invocation",
            "per-invocation timeout_s bounds each lab subprocess",
        ],
    }


def _lab_score(value: Any, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BenchmarkError(f"{where}.score: ожидается число 0..1 или null, получено {value!r}")
    try:
        score = float(value)
    except OverflowError as exc:
        # Целое из JSON (10**400, <=4300 цифр) не приводится к float:
        # контролируемая ошибка входа, а не сырой OverflowError/трейсбек.
        raise BenchmarkError(f"{where}.score: число вне представимого диапазона float") from exc
    if not math.isfinite(score) or not 0.0 <= score <= 1.0:
        raise BenchmarkError(f"{where}.score: значение вне 0..1: {value!r}")
    return score


def _extract_lab_report_json(text: str) -> dict[str, Any] | None:
    """Найти JSON-объект lab-отчёта в stdout (lab печатает его последним)."""
    stripped = text.strip()
    if stripped:
        try:
            data = json.loads(stripped)
        except (ValueError, RecursionError):
            # Глубоко вложенный мусор: json падает RecursionError, а не
            # ValueError; отчёт в таком stdout не ищем (fail-closed).
            data = None
        if isinstance(data, dict):
            return data
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text[start:])
        except RecursionError:
            break
        except ValueError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
        index = start + max(end, 1)
    for candidate in reversed(candidates):
        schema = str(candidate.get("schema") or "")
        if schema.startswith("harness2-lab-report") or (
            "status" in candidate and "tasks" in candidate
        ):
            return candidate
    return candidates[-1] if candidates else None


def _read_lab_output(fh: Any, stream: str, run_id: str) -> str:
    """Прочитать вывод lab из файла не больше ``MAX_LAB_OUTPUT_BYTES`` байт.

    Превышение — fail-closed ``BenchmarkError`` (гигантский вывод lab не
    материализуется в памяти и не разбирается как отчёт).
    """
    fh.seek(0)
    raw = fh.read(MAX_LAB_OUTPUT_BYTES + 1)
    if len(raw) > MAX_LAB_OUTPUT_BYTES:
        raise BenchmarkError(
            f"JobBenchLabRunner: lab {stream} превышает лимит "
            f"{MAX_LAB_OUTPUT_BYTES} байт (run_id={run_id}, fail-closed)"
        )
    return raw.decode("utf-8", "replace")


def _lab_reason_text(parts: Iterable[Any]) -> str | None:
    bits: list[str] = []
    for part in parts:
        if part is None:
            continue
        text = redact_text(_safe_text(str(part))).strip()
        if text and text not in bits:
            bits.append(" ".join(text.split()))
    if not bits:
        return None
    joined = "; ".join(bits)
    return joined[:300]


class JobBenchLabRunner:
    """Исполнение плана поверх существующего JobBench lab (slice 2).

    `run_task` находит в плане полного subset чанк, содержащий задачу,
    и исполняет его через `bash <lab_script> run` для нужного режима:
    env плана (offline/seed/domain/max_tasks/model) + явный
    `HARNESS2_MEMORY_MODE=baseline|retrieved` + свежий `HARNESS2_RUN_ID`
    и `HARNESS2_LAB_DIR`. Lab выбирает задачи только доменом и числом
    (`--only-domains`/`--max-tasks`), task_id-селектора у него нет, поэтому
    результат разбирается из `harness2-report.json`: если задачи в отчёте
    нет — `BenchmarkError` (fail-closed), а не выдуманный результат.

    Внутри одного инстанса результат чанка кэшируется по
    (режим, чанк, пины subset, offline, таймаут): `run_benchmark` зовёт
    `run_task` по каждой задаче, а lab-чанк при этом исполняется один раз
    на режим. `use_cache=False` отключает кэш (каждый вызов — свежий lab).

    Маппинг lab -> per-task (подробно в README): passed = rc==0 и
    status==success и graded>=1 и score==1.0; verify_passed — то же
    условие (в lab-отчёте нет отдельного verify-suite, есть только
    judge-оценки); attempts=k из lab-отчёта (у smoke-run k=1),
    retry_count=k-1 (при k=1 — прежняя семантика main: 0 для passed,
    unknown для failed); нет k в отчёте → attempts/retry_count unknown
    (None); patch/merge/pr_iterations остаются
    unknown (`None`) — их в lab-отчёте нет; wall_time_s проставляется
    только для однозадачного чанка (иначе это время всего чанка, а не
    задачи); log_ref — путь к sanitized `harness2-report.json`.
    Lab с rc!=0, но с разбираемым отчётом, даёт failed-результат (падение
    lab — данные прогона), а без отчёта — `BenchmarkError` (fail-closed).
    Расхождения пинов из lab-манифеста (model/seed) сохраняются в
    результате и ловятся отчётом (`pinning_ok`), как в slice 1.

    Capability памяти: ``memory_injection = False``. Lab валидирует и
    пробрасывает `HARNESS2_MEMORY_MODE`, но pinned upstream solver уроков
    через него не получает (см. README) — поэтому baseline/retrieved
    различаются только маркером, и отчёт не должен выдавать их дельту за
    эффект памяти (`effect_comparable=false`).
    """

    memory_injection: bool | None = False

    def __init__(
        self,
        lab_script: str = LAB_SCRIPT,
        *,
        lab_dir: str | Path | None = None,
        timeout_s: int | None = None,
        offline: bool = True,
        use_cache: bool = True,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> None:
        self.lab_script = str(lab_script)
        self.lab_dir = Path(lab_dir) if lab_dir is not None else None
        self.timeout_s = _validate_timeout_s(timeout_s) if timeout_s is not None else None
        self.offline = bool(offline)
        self.use_cache = bool(use_cache)
        self._base_env: dict[str, str] = (
            dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
        )
        if "PATH" not in self._base_env and os.environ.get("PATH"):
            self._base_env["PATH"] = os.environ["PATH"]
        self.cwd = Path(cwd) if cwd is not None else ROOT
        self._cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._counter = 0

    # -- plan -------------------------------------------------------------
    def build_plan(
        self,
        subset: BenchmarkSubset,
        tasks: Iterable[BenchmarkTask] | None = None,
        *,
        timeout_s: int | None = None,
    ) -> dict[str, Any]:
        effective = (
            _validate_timeout_s(timeout_s)
            if timeout_s is not None
            else (self.timeout_s if self.timeout_s is not None else DEFAULT_LAB_TIMEOUT_S)
        )
        plan = build_jobbench_plan(subset, tasks, timeout_s=effective)
        plan["lab_script"] = self.lab_script
        for invocation in plan["invocations"]:
            invocation["argv"] = ["bash", self.lab_script, "run"]
        return plan

    # -- resolution ---------------------------------------------------------
    def _resolve_lab_script(self) -> Path:
        raw = Path(self.lab_script).expanduser()
        if raw.is_absolute():
            candidates = [raw]
        else:
            candidates = []
            for base in (ROOT, Path.cwd(), self.cwd):
                candidate = base / raw
                if candidate not in candidates:
                    candidates.append(candidate)
            if raw not in candidates:
                candidates.append(raw)
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise BenchmarkError(
            f"JobBenchLabRunner: lab script не найден: {self.lab_script!r} "
            "(fail-closed: без существующего harness2_lab.sh прогон не имитируется)"
        )

    def _resolve_lab_dir(self) -> Path:
        raw = self.lab_dir
        if raw is None and self._base_env.get("HARNESS2_LAB_DIR"):
            raw = Path(self._base_env["HARNESS2_LAB_DIR"]).expanduser()
        if raw is None:
            return ROOT / ".harness-state" / "harness2-lab"
        raw = Path(raw).expanduser()
        return raw if raw.is_absolute() else (self.cwd / raw)

    def _canonical_task(self, task: BenchmarkTask, subset: BenchmarkSubset) -> BenchmarkTask:
        for candidate in subset.tasks:
            if candidate.task_id == task.task_id:
                return candidate
        raise BenchmarkError(
            f"JobBenchLabRunner: задача {task.task_id!r} отсутствует в subset "
            f"{subset.name!r} (fail-closed)"
        )

    def _find_invocation(
        self, subset: BenchmarkSubset, task: BenchmarkTask
    ) -> tuple[int, dict[str, Any], BenchmarkTask]:
        canonical = self._canonical_task(task, subset)
        plan = self.build_plan(subset)
        invocations = plan.get("invocations")
        if not isinstance(invocations, list) or not invocations:
            raise BenchmarkError(
                "JobBenchLabRunner: план lab пуст — нечего исполнять (fail-closed)"
            )
        for index, invocation in enumerate(invocations):
            if task.task_id in (invocation.get("task_ids") or []):
                return index, invocation, canonical
        raise BenchmarkError(
            f"JobBenchLabRunner: задача {task.task_id!r} не найдена ни в одном "
            "вызове плана (fail-closed)"
        )

    def _new_run_id(self, invocation: dict[str, Any], mode: str) -> str:
        self._counter += 1
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        label = _slug(str(invocation.get("domain") or "domain"))[:24]
        unique = f"{time.time_ns() % 10**12:012d}"
        run_id = f"ab195-{stamp}-{unique}-{os.getpid()}-{self._counter}-{label}-{mode}"
        return run_id[:127]

    # -- execution ----------------------------------------------------------
    def _execute_invocation(
        self, invocation: dict[str, Any], mode: str, *, lab_path: Path, lab_dir: Path
    ) -> dict[str, Any]:
        """Исполнить один concrete-вызов lab и вернуть разобранный отчёт."""
        if mode not in MEMORY_MODES:
            raise BenchmarkError(
                f"JobBenchLabRunner: mode={mode!r} не поддерживается, ожидается {list(MODES)}"
            )
        argv = invocation.get("argv")
        template_env = invocation.get("env")
        if (
            not isinstance(argv, list)
            or len(argv) != 3
            or argv[0] != "bash"
            or argv[2] != "run"
            or not isinstance(template_env, dict)
        ):
            raise BenchmarkError(
                "JobBenchLabRunner: некорректный вызов плана "
                "(ожидается argv=[bash, <lab>, run] и env) — fail-closed"
            )
        timeout = _validate_timeout_s(
            self.timeout_s if self.timeout_s is not None else invocation.get("timeout_s")
        )
        run_id = self._new_run_id(invocation, mode)
        env = dict(self._base_env)
        env.update({str(k): str(v) for k, v in template_env.items()})
        env["HARNESS2_OFFLINE"] = "1" if self.offline else "0"
        env[MEMORY_MODE_ENV] = mode
        env["HARNESS2_LAB_DIR"] = str(lab_dir)
        env["HARNESS2_RUN_ID"] = run_id
        concrete_argv = ["bash", str(lab_path), "run"]
        report_path = lab_dir / "runs" / run_id / "jb" / "sanitized" / "harness2-report.json"
        if report_path.exists():
            # run_id обязан быть свежим: существующий отчёт — чужой/старый
            # результат текущего прогона, доверять ему нельзя.
            raise BenchmarkError(
                f"JobBenchLabRunner: lab-отчёт уже существует до запуска "
                f"({report_path}, run_id={run_id}) — fail-closed"
            )
        # Отдельная сессия/группа процесса: по таймауту убиваем всю группу,
        # иначе внуки lab (harness2) удержат stdout/stderr-пайпы, и ожидание
        # продолжится уже после формального таймаута.
        # Вывод lab идёт во временные файлы (не безлимитный PIPE в память):
        # после завершения читается не больше MAX_LAB_OUTPUT_BYTES+1 байт.
        out_fh = None
        try:
            out_fh = tempfile.TemporaryFile()
            err_fh = tempfile.TemporaryFile()
        except OSError as exc:
            if out_fh is not None:
                out_fh.close()
            raise BenchmarkError(
                f"JobBenchLabRunner: не удалось создать временный файл вывода lab: "
                f"{redact_text(exc)}"
            ) from exc
        try:
            try:
                proc = subprocess.Popen(
                    concrete_argv,
                    env=env,
                    cwd=str(self.cwd),
                    stdout=out_fh,
                    stderr=err_fh,
                    start_new_session=True,
                )
            except OSError as exc:
                raise BenchmarkError(
                    f"JobBenchLabRunner: не удалось запустить lab {lab_path}: {redact_text(exc)}"
                ) from exc
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise BenchmarkError(
                    f"JobBenchLabRunner: lab превысил таймаут {timeout}с "
                    f"(run_id={run_id}, fail-closed)"
                ) from exc
            proc_rc = proc.returncode
            proc_stdout = _read_lab_output(out_fh, "stdout", run_id)
            proc_stderr = _read_lab_output(err_fh, "stderr", run_id)
        finally:
            out_fh.close()
            err_fh.close()

        report: dict[str, Any] | None = None
        report_file: Path | None = None
        if report_path.is_file():
            try:
                raw = _read_regular_bounded(
                    report_path, MAX_JSON_FILE_BYTES, "JobBenchLabRunner: lab-отчёт"
                )
                data = json.loads(
                    raw.decode("utf-8"),
                    parse_constant=_reject_json_constant,
                    parse_float=_parse_json_float,
                )
            except (OSError, ValueError, BenchmarkError) as exc:
                raise BenchmarkError(
                    f"JobBenchLabRunner: lab-отчёт не читается ({report_path}): "
                    f"{redact_text(exc)} (fail-closed)"
                ) from exc
            if not isinstance(data, dict):
                raise BenchmarkError(
                    f"JobBenchLabRunner: lab-отчёт не объект ({report_path}) — fail-closed"
                )
            report = data
            report_file = report_path
        else:
            report = _extract_lab_report_json(proc_stdout or "")
        if report is None:
            tail = redact_text((proc_stderr or "")[-500:])
            raise BenchmarkError(
                "JobBenchLabRunner: lab не произвёл harness2-report "
                f"(rc={proc_rc}, run_id={run_id}): {tail or 'no stderr'} "
                "(fail-closed)"
            )
        return {
            "report": report,
            "returncode": proc_rc,
            "run_id": run_id,
            "report_path": report_file,
            "stdout": proc_stdout or "",
            "stderr": proc_stderr or "",
        }

    def _raw_result_for_task(
        self,
        executed: dict[str, Any],
        invocation: dict[str, Any],
        task: BenchmarkTask,
        mode: str,
        subset: BenchmarkSubset,
    ) -> dict[str, Any]:
        report = executed["report"]
        if not isinstance(report, dict):
            raise BenchmarkError("JobBenchLabRunner: lab-отчёт не объект — fail-closed")
        tasks_rows = report.get("tasks")
        if not isinstance(tasks_rows, list) or not tasks_rows:
            raise BenchmarkError(
                "JobBenchLabRunner: lab-отчёт без per-task строк (tasks[]) — "
                f"задача {task.task_id!r} не подтверждена (fail-closed)"
            )
        row: dict[str, Any] | None = None
        for entry in tasks_rows:
            if isinstance(entry, dict) and str(entry.get("task_id") or "") == task.task_id:
                row = entry
                break
        if row is None:
            present = [
                str(e.get("task_id"))
                for e in tasks_rows
                if isinstance(e, dict) and e.get("task_id")
            ]
            raise BenchmarkError(
                f"JobBenchLabRunner: задача {task.task_id!r} отсутствует в lab-отчёте "
                f"(есть: {present}); lab выбирает задачи доменом+max_tasks, "
                "task_id-селектора нет (fail-closed)"
            )
        where = f"lab[{task.task_id}/{mode}]"
        score = _lab_score(row.get("score"), where)
        graded = _field_int(row.get("graded"), f"{where}.graded") or 0
        lab_status = _field_str(report.get("status"), f"{where}.status") or "unknown"
        rc = executed["returncode"]
        passed = rc == 0 and lab_status == "success" and graded >= 1 and score == 1.0

        lab_section = report.get("lab") if isinstance(report.get("lab"), dict) else {}
        lab_model = _field_str(
            lab_section.get("solver_model") or report.get("solver_model"), f"{where}.solver_model"
        )
        if lab_model == "unknown":
            lab_model = None
        lab_seed = _field_int(lab_section.get("seed"), f"{where}.seed", minimum=-2**63)
        # k lab-отчёта (upstream scale, не число ключей): solver/judge/report
        # исполняются с одним k, поэтому attempts берём из факта отчёта, а не
        # из константы 1. Нет k (или он разный у строк) → unknown (None).
        lab_k = _field_int(report.get("k"), f"{where}.k", minimum=1)
        if lab_k is None:
            retry_count = None
        elif lab_k == 1:
            # k=1 не меняет прежнюю семантику main: 0 для passed, unknown
            # (None) для failed. k>1 уже даёт точное число повторов.
            retry_count = 0 if passed else None
        else:
            retry_count = lab_k - 1

        errors: list[Any] = []
        if isinstance(row.get("errors"), list):
            errors.extend(row["errors"])
        if isinstance(report.get("errors"), list):
            errors.extend(report["errors"][:1])
        retry_reason = None
        if not passed:
            retry_reason = _lab_reason_text([
                f"lab rc={rc}" if rc != 0 else None,
                f"lab status={lab_status}" if lab_status != "success" else None,
                report.get("reason"),
                errors[0] if errors else None,
                f"score={score}" if score is not None and score != 1.0 else None,
            ])

        report_path: Path | None = executed.get("report_path")
        log_ref = str(report_path) if report_path is not None else f"lab-run:{executed['run_id']}"
        wall: float | None = None
        if len(invocation.get("task_ids") or []) == 1:
            wall = _field_float(report.get("wall_s"), f"{where}.wall_s")

        raw: dict[str, Any] = {
            "task_id": task.task_id,
            "mode": mode,
            "passed": passed,
            "status": "passed" if passed else "failed",
            "verify_passed": passed,
            "attempts": lab_k,
            "pr_iterations": None,
            "retry_count": retry_count,
            "retry_reason": retry_reason,
            "patch_ref": None,
            "patch_size": None,
            "patch_sha256": None,
            "merged": None,
            "valid_pr": None,
            "wall_time_s": wall,
            "log_ref": log_ref,
            "base_sha": task.effective_base_sha(subset.pinned),
            # Lab-поля сверх схемы среза 1: нормализатор их отбрасывает,
            # прямой потребитель run_task видит provenance lab-прогона.
            "lab_status": lab_status,
            "lab_score": score,
            "lab_graded": graded,
            "lab_k": lab_k,
            "lab_run_id": executed["run_id"],
            "lab_rc": rc,
            "memory_mode": mode,
            "lessons_selected": 0 if mode == "baseline" else None,
        }
        if lab_model is not None:
            raw["model"] = lab_model
        if lab_seed is not None:
            raw["seed"] = lab_seed
        upstream_commit = _field_str(lab_section.get("upstream_commit"), f"{where}.upstream_commit")
        if upstream_commit is not None:
            # upstream_commit lab — не subset base_sha; пином не считается.
            raw["lab_upstream_commit"] = upstream_commit
        return raw

    # -- public runner API ----------------------------------------------------
    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        """Исполнить задачу в режиме через lab; вернуть сырой per-task результат."""
        if mode not in MODES:
            raise BenchmarkError(
                f"JobBenchLabRunner: mode={mode!r} не поддерживается, ожидается {list(MODES)}"
            )
        _index, invocation, canonical = self._find_invocation(subset, task)
        lab_path = self._resolve_lab_script()
        lab_dir = self._resolve_lab_dir()
        chunk_ids = tuple(invocation.get("task_ids") or [])
        timeout = (
            self.timeout_s
            if self.timeout_s is not None
            else _validate_timeout_s(invocation.get("timeout_s"))
        )
        cache_key = (
            mode,
            chunk_ids,
            str(invocation.get("domain") or ""),
            subset.subset_sha256(),
            subset.pinned.model,
            subset.pinned.seed,
            tuple(
                next(t.effective_base_sha(subset.pinned) for t in subset.tasks if t.task_id == tid)
                for tid in chunk_ids
            ),
            self.offline,
            timeout,
            str(lab_path),
            str(lab_dir),
        )
        executed: dict[str, Any] | None = None
        if self.use_cache:
            executed = self._cache.get(cache_key)
        if executed is None:
            executed = self._execute_invocation(
                invocation, mode, lab_path=lab_path, lab_dir=lab_dir
            )
            if self.use_cache:
                self._cache[cache_key] = executed
        return self._raw_result_for_task(executed, invocation, canonical, mode, subset)

    def run_plan(
        self,
        subset: BenchmarkSubset,
        tasks: Iterable[BenchmarkTask] | None = None,
    ) -> list[dict[str, Any]]:
        """Исполнить план по всем задачам и режимам; вернуть сырые результаты.

        Порядок — задача (порядок subset) × (baseline, retrieved), как у
        `run_benchmark`. Чанк lab при этом исполняется один раз на режим
        (кэш инстанса), а не по разу на задачу.
        """
        if tasks is None:
            selected = list(subset.tasks)
        else:
            wanted: list[BenchmarkTask] = []
            seen: set[str] = set()
            for task in tasks:
                canonical = self._canonical_task(task, subset)
                if canonical.task_id in seen:
                    raise BenchmarkError(
                        f"JobBenchLabRunner.run_plan: дубль задачи {canonical.task_id!r}"
                    )
                seen.add(canonical.task_id)
                wanted.append(canonical)
            order = {task.task_id: i for i, task in enumerate(subset.tasks)}
            selected = sorted(wanted, key=lambda t: order[t.task_id])
        if not selected:
            raise BenchmarkError("JobBenchLabRunner.run_plan: выборка задач пуста (fail-closed)")
        return [
            self.run_task(task, mode, subset)
            for task in selected
            for mode in subset.modes
        ]


# --------------------------------------------------------------------------- report
def _mode_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    passed_known = [r for r in rows if r.get("passed") is not None]
    verify_known = [r for r in rows if r.get("verify_passed") is not None]
    retry_known = [r for r in rows if r.get("retried") is not None]
    merged_known = [r for r in rows if r.get("merged") is not None]
    reverted_known = [r for r in rows if r.get("reverted") is not None]
    patch_known = [r.get("patch_size") for r in rows if r.get("patch_size") is not None]
    lessons_known = [r.get("lessons_selected") for r in rows if r.get("lessons_selected") is not None]
    costs_known = [r.get("cost_usd") for r in rows if r.get("cost_usd") is not None]
    cost_unknown = len(rows) - len(costs_known)
    # Конечные слагаемые могут переполнить float при суммировании
    # (1e308 + 1e308 = inf): публиковать Infinity нельзя, это ошибка данных.
    try:
        known_cost_total = math.fsum(float(c) for c in costs_known)
    except OverflowError as exc:
        raise BenchmarkError("cost_usd: сумма стоимости переполнила диапазон float") from exc
    if not math.isfinite(known_cost_total):
        raise BenchmarkError(
            f"cost_usd: сумма стоимости не конечна ({known_cost_total!r})"
        )
    known_cost_total = round(known_cost_total, 4)
    return {
        # --- ключи агрегата ab_report.by_mode (совместимость)
        "runs": len(rows),
        "merged_rate": _rate(sum(1 for r in merged_known if r.get("merged")), len(merged_known)),
        "revert_rate": _rate(sum(1 for r in reverted_known if r.get("reverted")), len(reverted_known)),
        "avg_attempts": _avg(
            [r["attempts"] for r in rows if r.get("attempts") is not None]
        ),
        "avg_wall_time_s": _avg([float(r.get("wall_time_s") or 0.0) for r in rows]) if rows else None,
        # Частичную сумму за целое не выдаём (как ab_report): total известен,
        # только когда стоимость известна у всех строк режима.
        "total_cost_usd": known_cost_total if costs_known and not cost_unknown else None,
        "known_cost_usd_total": known_cost_total,
        "cost_usd_unknown": cost_unknown,
        "avg_lessons_selected": _avg(lessons_known),
        # --- quality-метрики #195 (не только wall time)
        "passed_count": sum(1 for r in rows if r.get("passed") is True),
        "failed_count": sum(1 for r in rows if r.get("passed") is False),
        "pass_rate": _rate(sum(1 for r in rows if r.get("passed") is True), len(passed_known)),
        "verify_passed_count": sum(1 for r in rows if r.get("verify_passed") is True),
        "verify_success_rate": _rate(
            sum(1 for r in rows if r.get("verify_passed") is True), len(verify_known)
        ),
        "retried_count": sum(1 for r in rows if r.get("retried") is True),
        "retry_rate": _rate(sum(1 for r in rows if r.get("retried") is True), len(retry_known)),
        "merged_count": sum(1 for r in rows if r.get("merged") is True),
        "avg_patch_size": _avg(patch_known),
        "total_patch_size": int(sum(patch_known)) if patch_known else None,
        "avg_pr_iterations": _avg(
            [r["pr_iterations"] for r in rows if r.get("pr_iterations") is not None]
        ),
        "avg_retry_count": _avg(
            [r["retry_count"] for r in rows if r.get("retry_count") is not None]
        ),
    }


def build_benchmark_report(
    subset: BenchmarkSubset,
    raw_results: Iterable[dict[str, Any]],
    tasks: Iterable[BenchmarkTask] | None = None,
    *,
    memory_injection: bool | None = None,
) -> dict[str, Any]:
    """Собрать benchmark-отчёт из сырых per-task результатов.

    Порядок строк детерминирован (задача в порядке subset × baseline,
    retrieved), дубли и задачи вне выборки — ошибки входа. Сравнение
    baseline/retrieved считается по парам одной задачи на пинах манифеста.

    ``memory_injection`` — capability runner-а (bool|None). Она не меняет
    ``comparable`` (это только пины и полнота пар): ``effect_comparable``
    истинно лишь при ``comparable`` И подтверждённой инъекции, иначе
    ``effect_reason`` объясняет, почему дельту нельзя приписать памяти.
    """
    memory_injection = _capability(memory_injection)
    selected = list(tasks) if tasks is not None else list(subset.tasks)
    rows = normalize_results(subset, raw_results, selected)
    manifest = subset.manifest()

    by_mode: dict[str, Any] = {}
    for mode in subset.modes:
        by_mode[mode] = _mode_metrics([r for r in rows if r["mode"] == mode])

    by_pair: dict[str, Any] = {}
    regressions: list[str] = []
    improvements: list[str] = []
    violations: list[str] = []
    pin_violations: list[str] = []
    missing: list[str] = []
    for task in selected:
        entry: dict[str, Any] = {}
        pair_rows = {r["mode"]: r for r in rows if r["task_id"] == task.task_id}
        for mode in subset.modes:
            if mode in pair_rows:
                entry[mode] = pair_rows[mode]
            else:
                missing.append(f"{task.task_id}: missing {mode} result")
        baseline_row = pair_rows.get("baseline")
        retrieved_row = pair_rows.get("retrieved")
        regression: bool | None = None
        improvement: bool | None = None
        if baseline_row is not None and retrieved_row is not None:
            if baseline_row.get("passed") is not None and retrieved_row.get("passed") is not None:
                regression = baseline_row["passed"] is True and retrieved_row["passed"] is False
                improvement = baseline_row["passed"] is False and retrieved_row["passed"] is True
                if regression:
                    regressions.append(task.task_id)
                if improvement:
                    improvements.append(task.task_id)
        entry["task_id"] = task.task_id
        entry["regression"] = regression
        entry["improvement"] = improvement
        by_pair[task.task_id] = entry

    subset_task_by_id = {task.task_id: task for task in subset.tasks}
    for row in rows:
        where = f"{row['task_id']} ({row['mode']})"
        row_task = subset_task_by_id.get(str(row.get("task_id")))
        # base_sha сверяется с effective пином задачи (override или глобальный
        # пин), а не только с глобальным manifest["base_sha"].
        expected_base = (
            row_task.effective_base_sha(subset.pinned)
            if row_task is not None
            else _canonical_sha(manifest["base_sha"])
        )
        for field, expected in (
            ("model", manifest["model"]),
            ("seed", manifest["seed"]),
            ("base_sha", expected_base),
        ):
            actual = _canonical_sha(row.get(field)) if field == "base_sha" else row.get(field)
            if actual != expected:
                pin_violations.append(
                    f"{where}: {field}={row.get(field)!r} != pinned {expected!r}"
                )
        if row.get("subset_sha256") != manifest["subset_sha256"]:
            pin_violations.append(f"{where}: subset_sha256 mismatch")

    violations = pin_violations + missing
    baseline_rate = by_mode["baseline"]["pass_rate"]
    retrieved_rate = by_mode["retrieved"]["pass_rate"]
    delta = None
    if baseline_rate is not None and retrieved_rate is not None:
        delta = round(retrieved_rate - baseline_rate, 4)
    complete_pairs = not missing
    pinning_ok = not pin_violations
    comparable = pinning_ok and complete_pairs
    effect_comparable = comparable and memory_injection is True
    effect_reason: str | None
    if memory_injection is None:
        effect_reason = (
            "memory_injection_unknown: runner does not confirm memory injection "
            "into the solver"
        )
    elif memory_injection is False:
        effect_reason = (
            "memory_injection_false: baseline/retrieved differ only by the "
            "memory-mode marker; lessons are not injected into the solver"
        )
    elif not comparable:
        effect_reason = (
            "not_comparable: pinning or task pairs incomplete (see baseline_check)"
        )
    else:
        effect_reason = None
    comparison = {
        "modes": list(subset.modes),
        "paired_tasks": sum(
            1 for entry in by_pair.values() if "baseline" in entry and "retrieved" in entry
        ),
        "selected_tasks": len(selected),
        "baseline_pass_rate": baseline_rate,
        "retrieved_pass_rate": retrieved_rate,
        "pass_rate_delta": delta,
        "regressions": regressions,
        "regression_count": len(regressions),
        "improvements": improvements,
        "improvement_count": len(improvements),
        "pinning_ok": pinning_ok,
        "pin_mismatches": pin_violations,
        "missing_results": missing,
        "complete_pairs": complete_pairs,
        "comparable": comparable,
        # Честность A/B: comparable отвечает за пины/пары, effect_* — за то,
        # можно ли приписать дельту именно памяти. Без инъекции (False/None)
        # effect_comparable всегда false, каким бы ни был comparable.
        "memory_injection": memory_injection,
        "effect_comparable": effect_comparable,
        "effect_reason": effect_reason,
    }

    report = {
        "schema": SCHEMA_REPORT,
        "manifest": manifest,
        "rows": rows,
        "by_mode": by_mode,
        "by_pair": by_pair,
        "comparison": comparison,
        "baseline_check": violations,
    }
    return redact_obj(report)


def run_benchmark(
    subset: BenchmarkSubset,
    runner: TaskRunner,
    task_ids: Iterable[str] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Прогнать выбранные задачи в обоих режимах одним runner-ом и собрать отчёт."""
    selected = select_tasks(subset, task_ids, limit)
    raw_results: list[dict[str, Any]] = []
    for task in selected:
        for mode in subset.modes:
            raw_results.append(runner.run_task(task, mode, subset))
    return build_benchmark_report(
        subset,
        raw_results,
        selected,
        memory_injection=getattr(runner, "memory_injection", None),
    )


# --------------------------------------------------------------------------- markdown
def _fmt_rate(value: Any) -> str:
    if value is None:
        return "—"
    return f"{value:.0%}" if isinstance(value, (int, float)) else "—"


def _fmt_bool(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return "unknown"


def _fmt_num(value: Any) -> str:
    return "—" if value is None else str(value)


def _as_mapping(value: Any) -> dict[str, Any]:
    """Только реальный mapping: ручной/битый отчёт не должен ронять рендер."""
    return value if isinstance(value, dict) else {}


def _as_items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _join_items(value: Any) -> str:
    return ", ".join(str(item) for item in _as_items(value)) or "—"


def render_markdown(report: dict[str, Any]) -> str:
    report = redact_obj(report)
    manifest = _as_mapping(report.get("manifest"))
    lines = [
        "# Benchmark для A/B (#195): baseline vs retrieved",
        "",
        f"- subset: `{manifest.get('name')}` (`{manifest.get('backend')}`), "
        f"sha256 `{str(manifest.get('subset_sha256') or '')[:12]}…`",
        f"- pin: model `{manifest.get('model')}`, seed `{manifest.get('seed')}`, "
        f"base_sha `{str(manifest.get('base_sha') or '')[:12]}…`",
        f"- задач в подмножестве: {manifest.get('task_count')}",
        "",
        "| режим | задач | pass rate | verify success | retry rate | merged rate | "
        "revert rate | avg patch | avg attempts | avg wall, с | cost, $ |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for mode, agg in _as_mapping(report.get("by_mode")).items():
        if not isinstance(agg, dict):
            continue
        lines.append(
            f"| {mode} | {agg.get('runs')} "
            f"| {_fmt_rate(agg.get('pass_rate'))} "
            f"| {_fmt_rate(agg.get('verify_success_rate'))} "
            f"| {_fmt_rate(agg.get('retry_rate'))} "
            f"| {_fmt_rate(agg.get('merged_rate'))} "
            f"| {_fmt_rate(agg.get('revert_rate'))} "
            f"| {_fmt_num(agg.get('avg_patch_size'))} "
            f"| {agg.get('avg_attempts') if agg.get('avg_attempts') is not None else '—'} "
            f"| {agg.get('avg_wall_time_s') if agg.get('avg_wall_time_s') is not None else '—'} "
            f"| {agg.get('total_cost_usd') if agg.get('total_cost_usd') is not None else 'unknown'} |"
        )

    comparison = _as_mapping(report.get("comparison"))
    lines += [
        "",
        "## Сравнение по задачам (quality, не только wall time)",
        "",
        f"- пар с обоими режимами: {comparison.get('paired_tasks')}/"
        f"{comparison.get('selected_tasks')}",
        f"- pass rate delta (retrieved − baseline): "
        f"{comparison.get('pass_rate_delta') if comparison.get('pass_rate_delta') is not None else '—'}",
        f"- regressions: {comparison.get('regression_count')} "
        f"({_join_items(comparison.get('regressions'))})",
        f"- improvements: {comparison.get('improvement_count')} "
        f"({_join_items(comparison.get('improvements'))})",
        f"- pinning_ok: {_fmt_bool(comparison.get('pinning_ok'))}, "
        f"comparable: {_fmt_bool(comparison.get('comparable'))}",
        f"- memory_injection: {_fmt_bool(comparison.get('memory_injection'))}, "
        f"effect_comparable: {_fmt_bool(comparison.get('effect_comparable'))}",
    ]
    if comparison.get("effect_reason"):
        lines.append(f"- effect_reason: {comparison.get('effect_reason')}")
    lines += [
        "",
        "| задача | режим | passed | verify | merged | retry | pr iter | "
        "patch_size | patch_ref | merge_sha |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in _as_items(report.get("rows")):
        if not isinstance(row, dict):
            continue
        lines.append(
            f"| {row.get('task_id')} | {row.get('mode')} "
            f"| {_fmt_bool(row.get('passed'))} "
            f"| {_fmt_bool(row.get('verify_passed'))} "
            f"| {_fmt_bool(row.get('merged'))} "
            f"| {_fmt_num(row.get('retry_count'))} "
            f"| {_fmt_num(row.get('pr_iterations'))} "
            f"| {_fmt_num(row.get('patch_size'))} "
            f"| {row.get('patch_ref') or '—'} "
            f"| {str(row.get('merge_sha') or '')[:12] or '—'} |"
        )

    violations = report.get("baseline_check")
    if violations is not None:
        items = [violations] if isinstance(violations, str) else _as_items(violations)
        lines += ["", "## Проверка пинов и полноты пар", ""]
        if items:
            lines.append("Нарушения:")
            lines += [f"- {v}" for v in items]
        else:
            lines.append(
                "Нарушений нет: модель/seed/base SHA совпадают с пином манифеста, "
                "у каждой задачи есть baseline и retrieved."
            )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI
def _selected(subset: BenchmarkSubset, args: argparse.Namespace) -> list[BenchmarkTask]:
    return select_tasks(subset, args.task_id or None, args.limit)


def _emit_report(
    report: dict[str, Any],
    report_path: Path | None,
    markdown_path: Path | None,
    *,
    strict: bool = False,
) -> int:
    markdown = render_markdown(report)
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    if markdown_path:
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(markdown, encoding="utf-8")
    print(markdown, end="")
    return 1 if strict and report.get("baseline_check") else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_selection(p: argparse.ArgumentParser) -> None:
        p.add_argument("--subset", required=True, type=Path,
                       help="JSON фиксированного подмножества задач")
        p.add_argument("--task-id", action="append", default=[],
                       help="task_id из подмножества (повторяемо); порядок — по subset")
        p.add_argument("--limit", type=int, default=None,
                       help="первые N задач подмножества (детерминированно)")

    p_check = sub.add_parser("check", help="проверить subset и напечатать манифест")
    _add_selection(p_check)

    p_plan = sub.add_parser("plan", help="напечатать план JobBench lab без запуска")
    _add_selection(p_plan)
    p_plan.add_argument("--timeout-s", type=int, default=DEFAULT_LAB_TIMEOUT_S,
                        help="таймаут одного lab-вызова в плане (секунды)")

    p_lab = sub.add_parser(
        "run-lab",
        help="исполнить план через scripts/harness2_lab.sh run (baseline/retrieved)",
    )
    _add_selection(p_lab)
    p_lab.add_argument("--lab-script", default=LAB_SCRIPT, help="путь к harness2_lab.sh")
    p_lab.add_argument("--lab-dir", type=Path, default=None,
                       help="HARNESS2_LAB_DIR (по умолчанию durable .harness-state/harness2-lab)")
    p_lab.add_argument("--timeout-s", type=int, default=None,
                       help="таймаут lab-вызова; без флага — из плана")
    p_lab.add_argument("--online", action="store_true",
                       help="HARNESS2_OFFLINE=0 (по умолчанию runner ставит offline=1)")
    p_lab.add_argument("--no-cache", action="store_true",
                       help="не кэшировать чанки lab внутри прогона")
    p_lab.add_argument("--report", type=Path, default=None, help="куда записать JSON-отчёт")
    p_lab.add_argument("--markdown", type=Path, default=None, help="куда записать Markdown")
    p_lab.add_argument("--strict", action="store_true",
                       help="exit 1 при нарушениях пинов/полноты пар (baseline_check)")

    p_run = sub.add_parser("run", help="офлайн-прогон FixtureRunner по локальным фикстурам")
    _add_selection(p_run)
    p_run.add_argument("--fixtures", required=True, type=Path,
                       help="JSON с per-task результатами фикстур")
    p_run.add_argument("--report", type=Path, default=None, help="куда записать JSON-отчёт")
    p_run.add_argument("--markdown", type=Path, default=None, help="куда записать Markdown")
    p_run.add_argument("--strict", action="store_true",
                       help="exit 1 при нарушениях пинов/полноты пар (baseline_check)")

    args = parser.parse_args(argv)
    try:
        subset = load_subset(args.subset)
        selected = _selected(subset, args)
        if args.command == "check":
            manifest = subset.manifest()
            manifest["selected_task_ids"] = [task.task_id for task in selected]
            print(json.dumps(redact_obj(manifest), indent=2, ensure_ascii=False))
            return 0
        if args.command == "plan":
            plan = build_jobbench_plan(subset, selected, timeout_s=args.timeout_s)
            plan["manifest"]["selected_task_ids"] = [task.task_id for task in selected]
            print(json.dumps(redact_obj(plan), indent=2, ensure_ascii=False))
            return 0
        if args.command == "run-lab":
            lab_runner = JobBenchLabRunner(
                args.lab_script,
                lab_dir=args.lab_dir,
                timeout_s=args.timeout_s,
                offline=not args.online,
                use_cache=not args.no_cache,
            )
            raw_results = lab_runner.run_plan(subset, selected)
            report = build_benchmark_report(
                subset,
                raw_results,
                selected,
                memory_injection=lab_runner.memory_injection,
            )
            return _emit_report(
                report, args.report, args.markdown, strict=args.strict
            )
        # run (fixtures)
        runner = FixtureRunner.from_path(args.fixtures)
        raw_results = [
            runner.run_task(task, mode, subset)
            for task in selected
            for mode in subset.modes
        ]
        report = build_benchmark_report(
            subset,
            raw_results,
            selected,
            memory_injection=runner.memory_injection,
        )
        return _emit_report(
            report, args.report, args.markdown, strict=args.strict
        )
    except (BenchmarkError, OSError) as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
