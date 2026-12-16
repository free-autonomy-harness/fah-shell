#!/usr/bin/env python3
"""Benchmark-контур для A/B (#195, срез 1): фиксированное подмножество, офлайн-каркас.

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
  вызовах, домены и чанки по 1..3 задач — лимит lab). Живой прогон
  baseline/retrieved на модели — шаг 2: `run_task` у JobBench runner
  честно падает с `BenchmarkError`, а не имитирует результат;
- per-task результаты: pass/fail, patch (ссылка/размер/хэш), verify,
  retry (attempts/pr_iterations/retry_count/retry_reason), merge
  (merged/merge_sha/valid_pr/reverted), wall-time и логи (log_ref);
- отчёт `fah-shell-ab-benchmark-report/v1` с quality-метриками
  (pass rate, retry rate, verify success, реальный merge, размер патча,
  regression/improvement по парам задач), а не только wall time.

Совместимость с `scripts/ab_report.py` — по полям: строки отчёта содержат
все поля строки ab_report (`run/pair/mode/status/model/attempts/
wall_time_s/merged/reverted/pr_iterations/valid_pr/verify_passed/
retry_reason/patch_size/merge_sha/...`) с той же семантикой unknown
(отсутствующие данные — `None`, никогда выдуманные `True/False/0`),
а `by_mode`/`by_pair`/`baseline_check` повторяют форму агрегатов ab_report.
Бенчмарк всегда гоняет ровно два режима — `baseline` и `retrieved`.

Внешние бэкенды из тела #195: предпочтительный SWE-bench Lite слишком
тяжёл для slice 1, поэтому loader принимает его (и fallback-варианты
HumanEval+/MBPP+/LiveCodeBench) как допустимые значения `backend` для
фиксированного подмножества, но ничего не качает: subset-файл всегда
локальный, а исполнение slice 1 — только фикстуры/`plan` без сети.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol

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
_SLUG_RE = re.compile(r"[^A-Za-z0-9]+")
# harness2_lab.sh принимает HARNESS2_MAX_TASKS только в диапазоне 1..3.
JOBBENCH_MAX_TASKS_PER_RUN = 3
LAB_SCRIPT = "scripts/harness2_lab.sh"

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


def _field_int(value: Any, field: str, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise BenchmarkError(f"{field}: ожидается целое число, получено {value!r}")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        number = int(value.strip())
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
    if value < 0:
        raise BenchmarkError(f"{field}: отрицательное значение {value!r}")
    return float(value)


def _field_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BenchmarkError(f"{field}: ожидается строка, получено {type(value).__name__}")
    text = value.strip()
    return text or None


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text).strip("-") or "task"


def _rate(numerator: int, denominator: int) -> float | None:
    """Доля по известным значениям; знаменатель 0 — метрика не определена."""
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _avg(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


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
        return self.base_sha or pinned.base_sha

    def normalized(self) -> dict[str, Any]:
        data: dict[str, Any] = {"task_id": self.task_id, "domain": self.domain}
        if self.base_sha is not None:
            data["base_sha"] = self.base_sha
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
                "base_sha": self.pinned.base_sha,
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
            "base_sha": self.pinned.base_sha,
            "subset_sha256": self.subset_sha256(),
            "modes": list(self.modes),
            "task_count": len(self.tasks),
            "task_ids": self.task_ids,
        }


def _require_sha(value: Any, field: str) -> str:
    text = _field_str(value, field)
    if text is None or not _SHA256_RE.fullmatch(text.lower()):
        raise BenchmarkError(f"{field}: ожидается base SHA (40 hex), получено {value!r}")
    return text.lower()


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


def load_subset(path: Path) -> BenchmarkSubset:
    """Загрузить subset JSON с диска (только локальный файл, без сети)."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchmarkError(f"subset: файл не найден: {path}") from exc
    except json.JSONDecodeError as exc:
        raise BenchmarkError(f"subset: не читается JSON ({path}): {exc}") from exc
    except OSError as exc:
        raise BenchmarkError(f"subset: не читается файл ({path}): {exc}") from exc
    return parse_subset(raw)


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
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchmarkError(f"fixtures: файл не найден: {path}") from exc
    except json.JSONDecodeError as exc:
        raise BenchmarkError(f"fixtures: не читается JSON ({path}): {exc}") from exc
    except OSError as exc:
        raise BenchmarkError(f"fixtures: не читается файл ({path}): {exc}") from exc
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
    Модель/seed/base_sha берутся из пина subset, если runner их не задал
    явно; явно заданное расхождение сохраняется как есть и позже ловится
    сравнением (`pinning_ok`), а не затирается.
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
    attempts = _field_int(raw.get("attempts"), "attempts") or 0
    retry_count = _field_int(raw.get("retry_count"), "retry_count")
    if retry_count is None and pr_iterations is not None:
        retry_count = max(0, pr_iterations - 1)
    if retry_count is None and attempts_present:
        retry_count = max(0, attempts - 1)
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
    base_sha = _field_str(raw.get("base_sha"), "base_sha") or task.effective_base_sha(subset.pinned)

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
        "cost_usd": cost if cost is not None else 0.0,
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
    """Интерфейс исполнения одной задачи в одном режиме (slice 1 — офлайн)."""

    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        """Выполнить задачу и вернуть сырой per-task результат (см. normalize_*)."""
        ...


class FixtureRunner:
    """Офлайн-runner: отдаёт заранее записанные локальные фикстуры результатов.

    Это fallback bench slice 1: сеть и модель не нужны, результат полностью
    определяется файлом фикстур. Отсутствующая пара (задача, режим) —
    ошибка входа, а не выдуманный fail.
    """

    def __init__(self, results: Iterable[dict[str, Any]]) -> None:
        self._by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for index, raw in enumerate(results):
            checked = _validate_raw_result(raw, f"fixtures.results[{index}]")
            key = (str(checked["task_id"]), str(checked["mode"]))
            if key in self._by_key:
                raise BenchmarkError(f"fixtures: дубль результата {key[0]} ({key[1]})")
            self._by_key[key] = checked

    @classmethod
    def from_path(cls, path: Path) -> "FixtureRunner":
        return cls(load_fixture_results(path))

    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        try:
            return dict(self._by_key[(task.task_id, mode)])
        except KeyError as exc:
            raise BenchmarkError(
                f"fixtures: нет результата для {task.task_id} ({mode})"
            ) from exc


def build_jobbench_plan(
    subset: BenchmarkSubset, tasks: Iterable[BenchmarkTask] | None = None
) -> dict[str, Any]:
    """Детерминированный план вызовов существующего JobBench lab (без запуска).

    Группировка — по доменам в порядке первого появления в subset; внутри
    домена задачи режутся чанками по лимиту lab (1..3). План фиксирует тот
    же seed/модель для baseline и retrieved (режим lab не различает, поэтому
    живой A/B-разделитель — шаг 2), offline=1 и argv существующего скрипта.
    """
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
                "env": env,
                "argv": ["bash", LAB_SCRIPT, "run"],
            })
    return {
        "schema": SCHEMA_PLAN,
        "backend": subset.backend,
        "lab_script": LAB_SCRIPT,
        "lab_mode": "run",
        "manifest": subset.manifest(),
        "invocations": invocations,
        "notes": [
            "live baseline/retrieved execution is step 2; plan only",
            "lab mode=run requires NVIDIA_API_KEY in live execution",
            "same pinned model/seed for every invocation",
        ],
    }


class JobBenchLabRunner:
    """Адаптер поверх существующего JobBench lab: пока только построение плана.

    Живой прогон lab запускает solver/judge на модели и не имеет
    baseline/retrieved-разделителя режимов памяти — честная реализация
    этого на slice 1 невозможна без выдумывания результатов. Поэтому
    `run_task` падает с объяснением, а план доступен через `build_plan`.
    """

    def __init__(self, lab_script: str = LAB_SCRIPT) -> None:
        self.lab_script = lab_script

    def build_plan(
        self, subset: BenchmarkSubset, tasks: Iterable[BenchmarkTask] | None = None
    ) -> dict[str, Any]:
        plan = build_jobbench_plan(subset, tasks)
        plan["lab_script"] = self.lab_script
        for invocation in plan["invocations"]:
            invocation["argv"] = ["bash", self.lab_script, "run"]
        return plan

    def run_task(self, task: BenchmarkTask, mode: str, subset: BenchmarkSubset) -> dict[str, Any]:
        raise BenchmarkError(
            "JobBenchLabRunner: живой baseline/retrieved прогон — шаг 2; "
            "на slice 1 используйте build_plan() или FixtureRunner офлайн"
        )


# --------------------------------------------------------------------------- report
def _mode_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    passed_known = [r for r in rows if r.get("passed") is not None]
    verify_known = [r for r in rows if r.get("verify_passed") is not None]
    retry_known = [r for r in rows if r.get("retried") is not None]
    merged_known = [r for r in rows if r.get("merged") is not None]
    reverted_known = [r for r in rows if r.get("reverted") is not None]
    patch_known = [r.get("patch_size") for r in rows if r.get("patch_size") is not None]
    lessons_known = [r.get("lessons_selected") for r in rows if r.get("lessons_selected") is not None]
    return {
        # --- ключи агрегата ab_report.by_mode (совместимость)
        "runs": len(rows),
        "merged_rate": _rate(sum(1 for r in merged_known if r.get("merged")), len(merged_known)),
        "revert_rate": _rate(sum(1 for r in reverted_known if r.get("reverted")), len(reverted_known)),
        "avg_attempts": _avg([float(r.get("attempts") or 0) for r in rows]) if rows else None,
        "avg_wall_time_s": _avg([float(r.get("wall_time_s") or 0.0) for r in rows]) if rows else None,
        "total_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in rows), 4),
        "avg_lessons_selected": _avg([float(v) for v in lessons_known]),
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
        "avg_patch_size": _avg([float(v) for v in patch_known]),
        "total_patch_size": int(sum(patch_known)) if patch_known else None,
        "avg_pr_iterations": _avg(
            [float(r["pr_iterations"]) for r in rows if r.get("pr_iterations") is not None]
        ),
        "avg_retry_count": _avg(
            [float(r["retry_count"]) for r in rows if r.get("retry_count") is not None]
        ),
    }


def build_benchmark_report(
    subset: BenchmarkSubset,
    raw_results: Iterable[dict[str, Any]],
    tasks: Iterable[BenchmarkTask] | None = None,
) -> dict[str, Any]:
    """Собрать benchmark-отчёт из сырых per-task результатов.

    Порядок строк детерминирован (задача в порядке subset × baseline,
    retrieved), дубли и задачи вне выборки — ошибки входа. Сравнение
    baseline/retrieved считается по парам одной задачи на пинах манифеста.
    """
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

    for row in rows:
        where = f"{row['task_id']} ({row['mode']})"
        for field, expected in (
            ("model", manifest["model"]),
            ("seed", manifest["seed"]),
            ("base_sha", manifest["base_sha"]),
        ):
            if row.get(field) != expected:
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
        "comparable": pinning_ok and complete_pairs,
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
    return build_benchmark_report(subset, raw_results, selected)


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


def render_markdown(report: dict[str, Any]) -> str:
    report = redact_obj(report)
    manifest = report.get("manifest") or {}
    lines = [
        "# Benchmark для A/B (#195, slice 1): baseline vs retrieved",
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
    for mode, agg in (report.get("by_mode") or {}).items():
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
            f"| {agg.get('total_cost_usd')} |"
        )

    comparison = report.get("comparison") or {}
    lines += [
        "",
        "## Сравнение по задачам (quality, не только wall time)",
        "",
        f"- пар с обоими режимами: {comparison.get('paired_tasks')}/"
        f"{comparison.get('selected_tasks')}",
        f"- pass rate delta (retrieved − baseline): "
        f"{comparison.get('pass_rate_delta') if comparison.get('pass_rate_delta') is not None else '—'}",
        f"- regressions: {comparison.get('regression_count')} "
        f"({', '.join(comparison.get('regressions') or []) or '—'})",
        f"- improvements: {comparison.get('improvement_count')} "
        f"({', '.join(comparison.get('improvements') or []) or '—'})",
        f"- pinning_ok: {_fmt_bool(comparison.get('pinning_ok'))}, "
        f"comparable: {_fmt_bool(comparison.get('comparable'))}",
        "",
        "| задача | режим | passed | verify | merged | retry | pr iter | "
        "patch_size | patch_ref | merge_sha |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report.get("rows") or []:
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
        lines += ["", "## Проверка пинов и полноты пар", ""]
        if violations:
            lines.append("Нарушения:")
            lines += [f"- {v}" for v in violations]
        else:
            lines.append(
                "Нарушений нет: модель/seed/base SHA совпадают с пином манифеста, "
                "у каждой задачи есть baseline и retrieved."
            )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- CLI
def _selected(subset: BenchmarkSubset, args: argparse.Namespace) -> list[BenchmarkTask]:
    return select_tasks(subset, args.task_id or None, args.limit)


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
            plan = build_jobbench_plan(subset, selected)
            plan["manifest"]["selected_task_ids"] = [task.task_id for task in selected]
            print(json.dumps(redact_obj(plan), indent=2, ensure_ascii=False))
            return 0
        # run
        runner = FixtureRunner.from_path(args.fixtures)
        raw_results = [
            runner.run_task(task, mode, subset)
            for task in selected
            for mode in subset.modes
        ]
        report = build_benchmark_report(subset, raw_results, selected)
        markdown = render_markdown(report)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(
                json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        if args.markdown:
            args.markdown.parent.mkdir(parents=True, exist_ok=True)
            args.markdown.write_text(markdown, encoding="utf-8")
        print(markdown, end="")
        if args.strict and report.get("baseline_check"):
            return 1
        return 0
    except (BenchmarkError, OSError) as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
