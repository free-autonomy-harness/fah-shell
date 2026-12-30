#!/usr/bin/env python3
"""P1.3 + P-H2.1: A/B-отчёт по режимам памяти (baseline/shadow/playbook/retrieved).

Вход — каталог с выгрузками артефактов прогонов: один подкаталог на прогон,
внутри `meta.json` и опционально `memory.json`/`usage.json`/`prompt.txt`.
Факт публикации (merge/revert/итерации) — опциональный `outcomes.json` рядом
с отчётом, заполняется оператором по факту PR.

Quality-поля (#208) вычисляются детерминированно из артефактов, без сети.
Источники фактов по каждому прогону в порядке приоритета (первое известное
значение поля побеждает): запись в `outcomes.json` → per-run `ab_report.json`
→ per-run `dry_run_prs.json` → общий `dry_run_prs.json` каталога артефактов
→ `meta.json`. Если `--outcomes` не задан, `outcomes.json`
ищется в каталоге артефактов. Формы dry_run/ab_report:
run -> запись, список записей с полем `run` или одиночная запись прогона.

- `pr` — номер PR (`pr`/`pr_number`/`pr_url` в источниках);
- `valid_pr` — трёхзначная AND: PR существует, patch непустой, `status=success`,
  review PASS (`review_passed` или `review`/`review_verdict` PASS…). Любой
  компонент False → False; все True → True; иначе None (unknown), а не ложное
  «нет». Явный `valid_pr` из источников — только fallback, когда вычисление
  неизвестно (конвенция fah-shell: passthrough заменён вычислением);
- `verify_passed` — все checks последнего непустого verify-среза True
  (`meta.attempts[].verify`, `verify_checks`, `verify_report`); пустой список
  чеков — unknown, не «пройдено». Явный флаг — только fallback без чеков;
- `merge_sha` — `merge_sha`/`merge_commit_sha`; агрегат `merge_rate` учитывает
  его как merged, даже если `outcomes.merged` неизвестен (`merged_rate`
  сохраняет прежний смысл: только явный `outcomes.merged`);
- `retries`/`retry_reason` — только явные поля источников; из числа attempts
  не выводятся (attempts — попытки маршрутов, не повторы задачи);
- `patch_size` — insertions+deletions из `patch.diff`/`patch` прогона (строки
  +/- без заголовков +++/---); `patch_files` — файлы из diff-заголовков. Без
  файла патча — явный `patch_size`/`diffstat` ({additions, deletions}),
  встроенный diff-текст `patch`/`diff` или `patch_files`/`files` источников,
  иначе None;
- `regression_files` — `patch_files` вне `scope_files`/`allowed_files`
  источников; scope понимает каталог `dir/` и fnmatch-glob; без scope или без
  списка файлов — None (unknown), не [];
- `cost_usd` — "unknown", если нет ни одного usable `usage*.json`; 0.0 при
  наличии usage-записи — известное значение (бесплатный маршрут).

Выбор assembler'а (T123, аддитивно): `decision`/`decision_source` — чей
результат выбран и кем решено (контракт `candidate_report.py`:
`own_version` — собственная улучшенная версия assembler'а, либо
"fallback"; `decision_source` — "assembler"|"fallback"), `assembler` —
компактная проекция секции
assembler (model/strategy/valid) из sidecar `candidate_report.json`,
`assembler_verify` — tri-state вердикт шага ("pass"/"fail"/None). Источники —
sidecar и явные поля outcomes/ab_report/dry_run/batch; нет данных — None
(unknown), не «выбора не было». Агрегат `by_mode` дополняется
`assembler_choices`/`assembler_known`/`assembler_unknown`/`assembler_models`/
`assembler_verify_pass`/`assembler_verify_fail`.

Harness² agreement (fah-verify#77, PR3, аддитивно): строка прогона несёт
`agreement` (unanimous|majority|split|assembler_overrides; значение движка,
только нормализуется/валидируется по списку `AGREEMENTS` из
`meta_review_report.py`, не переопределяется). Источники: `harness2.agreement`
в sidecar `meta-review.json`/`meta-review-result.json`, плоское поле
`agreement` в outcomes/ab_report/…, иначе None (unknown). Агрегат `by_mode`
дополняется `agreement_counts`/`agreement_shares`/`agreement_known`/
`agreement_unknown`; markdown получает колонку `agreement`.

Агрегаты `by_mode` не выдают частичное за целое: `total_cost_usd` —
"unknown", если стоимость известна не у всех прогонов режима
(`known_cost_usd_total` — сумма известных), а счётчики `*_unknown`
показывают, сколько прогонов исключено из каждой метрики. Сумма известных
стоимостей, переполнившая float (конечные слагаемые вида 1e308+1e308),
тоже "unknown" (как у usage.aggregate), а не Infinity. `retry_reasons` —
отсортированный список причин повторов.

Старые поля (wall_time_s, attempts, merged/reverted, merged_rate/revert_rate)
сохраняют прежний смысл; quality-поля и агрегаты — только добавление.

Seed-пин (AB-NEW): строка прогона несёт аддитивное `seed` (первый валидный
из источников/meta, 0 валиден), пара — общий `seed` и `seed_mismatch`
(известные разные seed внутри пары); отсутствие seed — None, не mismatch.

P-H2.1 (парная группировка): опциональный `--pairs FILE` (JSON `run -> pair_id`)
или конвенция имён подкаталогов `pair<N>-<что-то>` → pair=`pair<N>`. Внутри пары
режимы сравниваются напрямую (один и тот же issue). Тело issue берётся из
`meta.json:issue_body` (sha256 полного тела); расхождение хэшей внутри пары —
`body_mismatch: true` у пары; если тел нет ни у одного прогона пары —
`body_unverified: true` (идентичность не проверялась, в markdown «n/a»).
Повторный прогон того же режима не затирает первый: попадает в
`duplicates` и в таблицу с пометкой `(dup)`, а хэши считаются по всем строкам
пары. `baseline_prompt_check` проверяет, что baseline-прогоны **одной пары**
имеют побайтово идентичный `prompt.txt` (у разных задач промпты и обязаны
различаться) и выключенные флаги памяти (`enabled=false, playbook=false`).

Скрипт ничего не решает: он строит таблицу и агрегаты. Вердикт по совокупности
метрик (verified PR rate, revert rate, iterations, wall-time, cost) принимает
и фиксирует в плане оператор — план явно запрещает вывод по одному прогону.

Режим прогона выводится из `memory.json` (его пишет fetch_issue):
- `full`      — enabled=true и playbook=true (обе memory-секции в промпте);
- `retrieved` — enabled=true (уроки в промпте);
- `playbook`  — playbook=true, shadow=false, enabled=false (статические правила
  в промпте, снапшот не читается);
- `shadow`    — shadow=true, enabled=false (отчёт пишется, prompt не менялся;
  это также playbook+shadow, где правила намеренно не попали в prompt);
- `baseline`  — все режимы выключены или memory.json отсутствует.

Фичи arm'а (features) берутся по приоритету: `--arms` (явный JSON
`run -> [features]`) → `features.json` прогона → запись `ab_batch_report.json`
(`--batch-report`) → вывод из memory.json (`derive_mode`). Агрегат
`by_features` группирует прогоны по набору фич и считает tri-state rate
(valid PR, verify): неизвестное значение не считается провалом и не занижает
долю. Quality-поля (PR, patch size, review, regression) дополнительно читаются
из sidecar-файлов прогона, если они есть (`publish-report.json`, `pr.json`,
`meta-review.json`, `judge.json`), и из батч-отчёта; отсутствие данных = None.

CLI: exit 0 при успехе; exit 2 при ошибке входа или записи (сообщение в
stderr, без traceback) — как у остальных CLI fah-shell.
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
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_quality import (  # noqa: E402
    COST_UNKNOWN,
    parse_patch_text,
    _ENTRY_KEYS,
    _entry_from_loaded,
    bool_from_sources,
    bool_or_none,
    compute_valid_pr,
    first_present,
    int_from_sources,
    int_or_none,
    list_from_sources,
    patch_size_from_sources,
    pr_from_sources,
    regression_from,
    review_passed_from_sources,
    seed_from_sources,
    seed_or_none,
    str_from_sources,
    str_or_none,
    verify_passed_from_sources,
)
from scripts.ab_support import (  # noqa: E402
    SUMMARY_END,
    SUMMARY_START,
    redact_obj,
    redact_text,
)
from scripts.meta_review_report import (  # noqa: E402
    AGREEMENTS,
    agreement_from_result,
)
from scripts.usage import aggregate, number  # noqa: E402

MODES = ("baseline", "shadow", "playbook", "retrieved", "full")

#: Фичи arm'а по режиму памяти (features.json отсутствует → fallback).
MODE_FEATURES: dict[str, list[str]] = {
    "baseline": [],
    "shadow": ["memory_shadow"],
    "playbook": ["meta_evo_playbook"],
    "retrieved": ["memory_lessons"],
    "full": ["memory_full"],
}
#: Флаги, которые features.json добавляет к memory-режиму.
FLAG_FEATURES = (
    ("en_prompt", "en_prompt_ru_response"),
    ("complexity_grading", "complexity_grading"),
)
#: Поля качества, которые батч-отчёт отдаёт в форме строки отчёта.
BATCH_QUALITY_FIELDS = (
    "pr", "valid_pr", "verify_passed", "patch_size", "patch_files",
    "review_passed", "merge_sha", "retries", "retry_reason",
    "regression_files", "seed",
)

#: Поля выбора assembler'а (T123) перечислены в docstring модуля
#: (decision/decision_source/assembler/assembler_verify); список
#: фиксированный, схема расширяется только аддитивно.

# Конвенция имён подкаталогов артефактов: `pair<N>-<суффикс>` → пара `pair<N>`.
PAIR_NAME_RE = re.compile(r"^(pair\d+)-")


def derive_mode(memory: dict[str, Any]) -> str:
    enabled = bool(memory.get("enabled"))
    shadow = bool(memory.get("shadow"))
    playbook = bool(memory.get("playbook"))
    if shadow and not enabled:
        # Shadow означает «prompt не менять»: playbook+shadow остаётся shadow.
        return "shadow"
    if enabled and playbook:
        # Обе memory-секции в prompt: отдельный экспериментальный режим full.
        return "full"
    if enabled:
        return "retrieved"
    if playbook:
        return "playbook"
    return "baseline"


def _flag_on(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() not in {"", "0", "false", "off", "no", "none"}


def features_from_memory(memory: dict[str, Any]) -> list[str]:
    """Фичи arm'а из memory.json (fallback, когда features.json нет)."""
    return list(MODE_FEATURES.get(derive_mode(memory), []))


def features_from_flags(data: dict[str, Any]) -> list[str]:
    """Фичи arm'а из features.json: memory-режим + флаги Agent-шага."""
    if not isinstance(data, dict) or not data:
        return []
    features: list[str] = []
    mode = str(data.get("memory_mode") or "").strip().lower()
    memory = data.get("memory") if isinstance(data.get("memory"), dict) else {}
    if mode:
        flags = {
            "enabled": mode in {"retrieved", "full"},
            "playbook": mode in {"playbook", "full"},
            "shadow": mode == "shadow",
        }
        features.extend(features_from_memory(flags))
    elif memory:
        features.extend(features_from_memory(memory))
    else:
        features.extend(features_from_memory(data))
    for feature, key in FLAG_FEATURES:
        if _flag_on(data.get(key)):
            features.append(feature)
    return list(dict.fromkeys(features))


def feature_key(features: list[str] | tuple[str, ...] | None) -> str:
    """Ключ группы by_features: отсортированные фичи или bare."""
    return "+".join(sorted(str(f) for f in (features or []))) or "bare"


def features_of(
    memory: dict[str, Any],
    features_data: dict[str, Any] | None = None,
    batch_info: dict[str, Any] | None = None,
    arms_features: list[str] | None = None,
) -> tuple[list[str], str]:
    """Фичи arm'а и источник: --arms → features.json → batch report → memory.

    Последняя ступень выводит memory-режим из memory.json (derive_mode):
    без features.json и батч-отчёта старые прогоны группируются как раньше,
    поэтому by_mode не меняется. Запись батч-отчёта без секции features
    (``features is None``) считается неизвестной и тоже уходит в memory;
    явный пустой список остаётся ответом батч-отчёта.
    """
    if arms_features is not None:
        return list(arms_features), "arms"
    if features_data:
        return features_from_flags(features_data), "features.json"
    if batch_info is not None and batch_info.get("features") is not None:
        return list(batch_info.get("features") or []), "batch-report"
    return features_from_memory(memory), "memory"


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


MAX_ARTIFACT_FILE_BYTES = 4 * 1024 * 1024


def _read_regular_bounded(path: Path, limit: int | None = None) -> bytes:
    if limit is None:
        limit = MAX_ARTIFACT_FILE_BYTES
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


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(_read_regular_bounded(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_any_safe(path: Path) -> Any:
    """JSON любого типа через bounded/symlink-safe чтение; ошибка → None."""
    try:
        return json.loads(_read_regular_bounded(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def _patch_stats_from_dir_safe(run_dir: Path) -> tuple[int | None, list[str] | None]:
    """(patch_size, patch_files) из patch.diff/patch прогона; symlink/лимит
    отклоняются до чтения (канон patch_stats_from_dir из ab_quality)."""
    for name in ("patch.diff", "patch"):
        path = Path(run_dir) / name
        try:
            raw = _read_regular_bounded(path)
        except FileNotFoundError:
            continue
        except OSError:
            return None, None
        return parse_patch_text(raw.decode("utf-8", errors="replace"))
    return None, None


def strip_run_summary(body: str) -> str:
    """Убрать блок `<!-- harness-summary v1 -->…<!-- /harness-summary -->`.

    Сводку текущего прогона (итерация, план, «Следующий шаг») дописывает в
    тело issue сам харнес — у baseline и retrieved прогонов одной пары она
    разная по построению. Сверять надо постановку задачи, а не состояние
    прогона (живой факт 2026-12-06: пары issues 18/19, 20/21, 22/23 давали
    body_mismatch только из-за этого хвоста).
    """
    text = str(body or "")
    while True:
        start = text.find(SUMMARY_START)
        if start < 0:
            return text
        end = text.find(SUMMARY_END, start)
        if end < 0:
            # Незакрытый блок: считаем телом всё до него (хвост — сводка).
            return text[:start].rstrip()
        text = (text[:start].rstrip() + "\n" + text[end + len(SUMMARY_END):].lstrip("\n")).rstrip() + "\n"


def issue_body_sha256(meta: dict[str, Any]) -> str:
    """sha256 постановки задачи (`issue_body` без run-сводки) из meta.json.

    Поле опционально: если его нет — пустая строка (пара не участвует в
    сверке тел: идентичность не подтверждена, а не «ok»).
    """
    if "issue_body" not in meta:
        return ""
    body = strip_run_summary(str(meta.get("issue_body") or ""))
    if not body.strip():
        # Пустое тело (или тело из одной run-сводки) не подтверждает
        # идентичность задачи: это unverified, а не валидный sha256 "".
        return ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def pair_from_name(name: str) -> str | None:
    """Fallback-конвенция: имя подкаталога `pair<N>-...` → `pair<N>`."""
    match = PAIR_NAME_RE.match(name)
    return match.group(1) if match else None


def mode_from_name(name: str) -> str | None:
    """Режим из суффикса имени подкаталога (`...-baseline` и т.п.), если есть."""
    for mode in MODES:
        if name.endswith(f"-{mode}"):
            return mode
    return None


def load_pairs(path: Path | None, strict: bool = False) -> dict[str, str]:
    """JSON `run -> pair_id` из `--pairs FILE`; пустой словарь, если файла нет.

    strict=True (CLI): явно переданный, но нечитаемый/некорректный файл —
    ошибка ввода (ValueError), а не молчаливый пустой словарь.
    """
    if not path:
        return {}
    if not path.exists():
        if strict:
            raise ValueError(f"--pairs: файл не найден: {path}")
        return {}
    try:
        raw = json.loads(_read_regular_bounded(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        if strict:
            raise ValueError(f"--pairs: не читается JSON ({path}): {exc}") from exc
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(
                f"--pairs: ожидается JSON-объект run->pair_id, получено "
                f"{type(raw).__name__}: {path}"
            )
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int))}


def load_batch_index(path: Path | None, strict: bool = False) -> dict[str, Any]:
    """Индекс ab_batch_report.json: features/quality по issue и run_id.

    Артефакты прогонов не всегда знают run_id (meta.json содержит issue), а
    батч-отчёт содержит и issue, и run_id — индексируем по обоим ключам.
    Quality-поля берутся только те, что уже есть в строке отчёта
    (``BATCH_QUALITY_FIELDS``): схема батч-отчёта не расширяется догадками.
    """
    empty: dict[str, Any] = {"by_issue": {}, "by_run": {}, "pairs": {}}
    if not path:
        return empty
    if not path.exists():
        if strict:
            raise ValueError(f"--batch-report: файл не найден: {path}")
        return empty
    try:
        data = json.loads(_read_regular_bounded(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        if strict:
            raise ValueError(f"--batch-report: не читается JSON ({path}): {exc}") from exc
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("pairs"), list):
        if strict:
            raise ValueError(
                f"--batch-report: ожидается JSON ab_batch_report.json с pairs[], "
                f"получено {type(data).__name__}: {path}"
            )
        return empty
    index: dict[str, Any] = {"by_issue": {}, "by_run": {}, "pairs": {}}
    for entry in data["pairs"]:
        if not isinstance(entry, dict):
            continue
        pair_name = entry.get("pair")
        if pair_name:
            index["pairs"][str(pair_name)] = entry
        raw_features = entry.get("features")
        features = raw_features if isinstance(raw_features, dict) else {}
        for mode in MODES:
            record = entry.get(mode)
            if not isinstance(record, dict):
                continue
            # features=None — старый батч-отчёт без секции features: это
            # «неизвестно», а не явный пустой набор, иначе теряется fallback
            # на memory.json в features_of. Явный [] остаётся известным.
            raw_mode_features = (
                features.get(mode) if mode in features else record.get("features")
            )
            info = {
                "pair": pair_name,
                "mode": mode,
                "features": (
                    list(raw_mode_features or [])
                    if raw_mode_features is not None
                    else None
                ),
                "quality": {field: record.get(field) for field in BATCH_QUALITY_FIELDS},
                "arm_inputs": record.get("arm_inputs"),
                "wall_s": record.get("wall_s"),
                "cost_usd": record.get("cost_usd"),
            }
            issue = record.get("issue")
            if issue is not None:
                index["by_issue"][str(issue)] = info
            run_id = record.get("run_id")
            if run_id is not None:
                index["by_run"][str(run_id)] = info
    return index


def _load_dry_run_entries_safe(artifact_dir: Path) -> dict[str, dict[str, Any]]:
    """Общий dry_run_prs.json через bounded/symlink-safe чтение (как
    load_dry_run_entries из ab_quality, но с лимитом и отказом symlink/FIFO)."""
    candidate = artifact_dir / "dry_run_prs.json"
    data = _load_json_any_safe(candidate)
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(data, dict):
        mapping = {str(k): v for k, v in data.items() if isinstance(v, dict)}
        if mapping and len(mapping) == len(data):
            entries = mapping
        elif isinstance(data.get("run"), str) and any(
            key in data for key in _ENTRY_KEYS
        ):
            entries[str(data["run"])] = data
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("run"), str) and item["run"].strip():
                entries[item["run"]] = item
    return entries


def load_arms(path: Path | None, strict: bool = False) -> dict[str, list[str]]:
    """JSON ``run -> [features]`` из --arms (альтернатива --batch-report)."""
    if not path:
        return {}
    if not path.exists():
        if strict:
            raise ValueError(f"--arms: файл не найден: {path}")
        return {}
    try:
        raw = json.loads(_read_regular_bounded(path).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        if strict:
            raise ValueError(f"--arms: не читается JSON ({path}): {exc}") from exc
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError(
                f"--arms: ожидается JSON-объект run -> [features], получено "
                f"{type(raw).__name__}: {path}"
            )
        return {}
    out: dict[str, list[str]] = {}
    for run, value in raw.items():
        if isinstance(value, str):
            out[str(run)] = [value] if value else []
        elif isinstance(value, list):
            out[str(run)] = [str(item) for item in value if str(item).strip()]
        elif strict:
            raise ValueError(f"--arms: у {run!r} ожидается список фич, получено {value!r}")
    return out


def group_pairs(
    rows: list[dict[str, Any]], pairs: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Сгруппировать строки отчёта по парам: pair_id -> {mode: row}.

    `pairs` — отображение `run -> pair_id` (из `--pairs`); для прогонов без
    записи там действует fallback по имени подкаталога `pair<N>-...`.
    В строку добавляется `pair`; у пары выставляется `body_mismatch: true`,
    если sha256 тел issue внутри пары расходятся; если тел нет ни у одного
    прогона пары — `body_unverified: true` (сверка не проводилась).
    Повторный прогон того же режима не затирает первый: первая строка остаётся
    в `entry[mode]`, повторные — в `entry["duplicates"][mode]` (список), а хэши
    тел считаются по всем строкам пары, включая дубли.
    """
    by_pair: dict[str, dict[str, Any]] = {}
    for row in rows:
        run = str(row.get("run") or "")
        pair_id = pairs.get(run) or pair_from_name(run)
        if not pair_id:
            continue
        row["pair"] = pair_id
        entry = by_pair.setdefault(pair_id, {})
        mode = str(row["mode"])
        if mode in entry:
            entry.setdefault("duplicates", {}).setdefault(mode, []).append(row)
        else:
            entry[mode] = row
    for entry in by_pair.values():
        # Только строки прогонов: служебные ключи записи пары (duplicates,
        # body_mismatch, seed, ...) не должны попадать в сверку тел и seed.
        all_rows = [
            r for r in entry.values() if isinstance(r, dict) and "run" in r
        ] + [
            d
            for dups in (entry.get("duplicates") or {}).values()
            for d in dups
        ]
        hashes = {
            str(r.get("issue_sha256")) for r in all_rows if r.get("issue_sha256")
        }
        entry["body_mismatch"] = len(hashes) > 1
        entry["body_unverified"] = not hashes
        # Seed-пин пары (аддитивно): общий известный seed или mismatch.
        # Отсутствие seed у старых прогонов — не mismatch (unknown).
        seeds = {
            seed for r in all_rows
            if (seed := seed_or_none(r.get("seed"))) is not None
        }
        entry["seed"] = next(iter(seeds)) if len(seeds) == 1 else None
        entry["seed_mismatch"] = len(seeds) > 1
    return by_pair


def baseline_prompt_check(
    artifact_dir: Path, pairs: dict[str, str] | None = None
) -> list[str]:
    """Проверка baseline-прогонов пакета; возвращает список нарушений.

    Baseline-прогон — подкаталог с суффиксом `-baseline` в имени либо (без
    суффикса режима) с `derive_mode(memory) == "baseline"`. Для каждого такого
    прогона:
    - в `memory.json` обязаны быть `enabled=false, playbook=false` (или файла
      нет вообще);
    - `prompt.txt` обязан существовать, и внутри **каждой пары** baseline-
      промпты обязаны совпадать побайтово. Промпты baseline-прогонов РАЗНЫХ
      пар закономерно различаются (номер/тело issue подставляются в шаблон),
      поэтому межпарное сравнение — ложный сигнал и не делается. Пары берутся
      из `pairs` (run -> pair_id) либо по имени `pair<N>-...`; baseline-прогон
      без пары промпт-сверке не подлежит (нет эталона).
    Нарушения — строки с именем прогона.
    """
    violations: list[str] = []
    pairs = pairs or {}
    pair_prompts: dict[str, dict[str, str]] = {}  # pair_id -> {run: digest}
    for run_dir in sorted(
        p for p in artifact_dir.iterdir()
        if p.is_dir() and not p.is_symlink()
    ):
        meta_path = run_dir / "meta.json"
        if meta_path.is_symlink() or not meta_path.is_file():
            continue  # не прогон — пропускаем, как и summarize_run
        name = run_dir.name
        memory = load_json(run_dir / "memory.json")
        declared = mode_from_name(name)
        if declared is not None:
            is_baseline = declared == "baseline"
        else:
            is_baseline = derive_mode(memory) == "baseline"
        if not is_baseline:
            continue
        if bool(memory.get("enabled")) or bool(memory.get("playbook")):
            violations.append(
                f"{name}: baseline run must have enabled=false, playbook=false "
                f"(memory.json: enabled={memory.get('enabled')!r}, "
                f"playbook={memory.get('playbook')!r})"
            )
        prompt = run_dir / "prompt.txt"
        if prompt.is_symlink() or not prompt.is_file():
            violations.append(f"{name}: prompt.txt missing in artifact")
            continue
        pair_id = pairs.get(name) or pair_from_name(name)
        if not pair_id:
            continue  # baseline без пары: сверять не с чем
        try:
            prompt_bytes = _read_regular_bounded(prompt)
        except OSError:
            violations.append(f"{name}: prompt.txt unreadable in artifact")
            continue
        digest = hashlib.sha256(prompt_bytes).hexdigest()
        pair_prompts.setdefault(pair_id, {})[name] = digest
    for pair_id, runs in sorted(pair_prompts.items()):
        ref_digest = None
        ref_run = None
        for name, digest in sorted(runs.items()):
            if ref_digest is None:
                ref_digest, ref_run = digest, name
            elif digest != ref_digest:
                violations.append(
                    f"{name}: baseline prompt sha256 {digest[:12]}… differs "
                    f"from {ref_run} {ref_digest[:12]}… (пара {pair_id})"
                )
    return violations


REVIEW_PASS = {"pass", "passed", "success", "ok", "approve", "approved", "lgtm"}
REVIEW_FAIL = {"fail", "failed", "failure", "error", "reject", "rejected", "request_changes"}
VERIFY_OK = {"ok", "pass", "passed", "success", "true"}
VERIFY_FAIL = {"fail", "failed", "error", "failure", "false"}


def _verdict_head(text: str) -> str:
    """Первое слово вердикта: "PASS: ..." → "pass", "FAIL: tests red" → "fail"."""
    return re.split(r"[\s:;,.!?()\[\]{}]+", text.strip().lower(), maxsplit=1)[0]


def review_state(value: Any) -> str:
    """Tri-state вердикта ревью: pass/fail/missing.

    Реальная форма ``attempts[].review`` (fah-work run_chain):
    ``{"status": "completed", "result": "PASS: ..." | "FAIL: ...", "model": ...}``.
    Вердикт живёт в тексте ``result``, а не отдельным полем, поэтому парсим
    префикс PASS/FAIL; отсутствие вердикта (в т.ч. status=completed без
    result) — missing, а не pass.
    """
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, dict):
        result = value.get("result")
        if result is not None:
            state = review_state(result)
            if state != "missing":
                return state
        for key in ("verdict", "passed", "status"):
            if value.get(key) is not None:
                state = review_state(value[key])
                if state != "missing":
                    return state
        return "missing"
    text = str(value or "").strip().lower()
    if text in REVIEW_PASS:
        return "pass"
    if text in REVIEW_FAIL:
        return "fail"
    head = _verdict_head(text)
    if head in REVIEW_PASS:
        return "pass"
    if head in REVIEW_FAIL:
        return "fail"
    return "missing"


def _verify_check(item: Any) -> bool | None:
    """Одна проверка verify: {name, ok, duration_s, error} (run_chain)."""
    if isinstance(item, dict):
        state = tri_verify(item.get("ok"))
        if state is False:
            return False
        error = item.get("error")
        # error при ok=True тоже провал: проверка оставила ошибку в артефакте.
        if error is not None and str(error).strip():
            return False
        return state
    return tri_verify(item)


def tri_verify(value: Any) -> bool | None:
    """Tri-state verify-значения попытки.

    ``attempts[].verify`` в fah-work run_chain — список проверок
    ``[{"name", "ok", "duration_s", "error"}]``: пусто = проверок не было
    (None), любая ok=False/error = провал, все ok = успех. Скалярные формы
    (bool/строка) поддерживаются для старых артефактов.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        return combine_tristate([_verify_check(item) for item in value])
    text = str(value).strip().lower()
    if text in VERIFY_OK:
        return True
    if text in VERIFY_FAIL:
        return False
    return None


def combine_tristate(values: list[bool | None]) -> bool | None:
    """Свести tri-state: явный False важнее; True только если все известные True.

    None (нет данных/pending) не считается провалом и не тянет результат вниз.
    """
    known = [value for value in values if value is not None]
    if any(value is False for value in known):
        return False
    if known and len(known) == len(values) and all(value is True for value in known):
        return True
    return None


def _int_unknown(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _str_unknown(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _first_key(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if data.get(key) is not None:
            return data[key]
    return None


#: Sidecar-файлы прогона (роль → имена по порядку; читается первый найденный).
#: Их может положить рядом с meta.json сборщик A/B-артефактов; отсутствие любого
#: из них штатно: quality-поле остаётся None (неизвестно), а не «провал».
SIDECAR_FILES = (
    ("publish-report", ("publish-report.json", "publish_report.json")),
    ("pr", ("pr.json", "pull-request.json")),
    ("meta-review", ("meta-review.json", "meta_review.json")),
    ("judge", ("judge.json", "judged.json")),
    # T123: отчёт candidate_report.py (двух-кандидатный A/B + assembler).
    # Это публикуемый артефакт (redact_obj на producer'е), поэтому redact_obj
    # на читателе — защита в глубину, а не исправление утечки.
    ("candidate-report", ("candidate_report.json", "candidate-report.json")),
    # Harness² meta-review (fah-verify#77, PR3): result meta_review.py --out
    # несёт harness2.agreement кандидатов vs assembler.
    ("meta-review-result", (
        "meta-review-result.json",
        "meta_review_result.json",
        "meta_review_report.json",
    )),
)


def _tri_conclusion(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"success", "succeeded", "passed", "pass", "ok", "completed", "true"}:
        return True
    if text in {
        "failure", "failed", "fail", "error", "cancelled", "timed_out",
        "timed-out", "action_required", "startup_failure", "false",
    }:
        return False
    return None


def _checks_tristate(checks: Any) -> bool | None:
    """Сводка check-runs: dict name→conclusion или список {name, conclusion}."""
    values: list[bool | None] = []
    if isinstance(checks, dict):
        values = [_tri_conclusion(value) for value in checks.values()]
    elif isinstance(checks, list):
        for item in checks:
            if isinstance(item, dict):
                values.append(_tri_conclusion(
                    _first_key(item, "conclusion", "state", "status", "result")
                ))
            else:
                values.append(_tri_conclusion(item))
    return combine_tristate(values) if values else None


def _pr_number(value: Any) -> int | None:
    if isinstance(value, dict):
        value = _first_key(value, "number", "pr", "pull", "pr_number")
    number = _int_unknown(value)
    return number if number is not None and number > 0 else None


def sidecar_quality(run_dir: Path) -> dict[str, Any]:
    """Quality-поля из sidecar-файлов прогона, если они есть.

    Читаются (первый найденный файл роли, см. ``SIDECAR_FILES``):
    - ``publish-report.json``: ``pr``/``number``, ``conclusion``/``status``/
      ``result``, ``merged``, ``checks`` (dict или список);
    - ``pr.json``: ``number``, ``state``, ``merged``/``merged_at``,
      ``head.sha``/``head_sha``, ``changed_files``/``additions``/``deletions``;
    - ``meta-review.json``: ``verdict``/``result``/``conclusion``/``review``;
    - ``judge.json``: ``verdict``/``result``/``passed``/``pass``/``score``;
    - ``candidate_report.json``: отчёт candidate_report.py; поля выбора
      assembler'а (T123) извлекает summarize_run из сырого документа,
      который сохраняется под ключом ``candidate_report``;
    - ``meta-review-result.json``: ``meta-review.json``/``meta-review-result.json``
      (result meta_review.py --out); ``agreement`` из ``harness2``-блока
      нормализуется/валидируется по ``AGREEMENTS`` (значение движка).

    Всё tri-state: нет файла/поля или проверка pending → None, это НЕ провал.
    Возвращает PR-поля, patch-размер, verify/valid PR, review-вердикт,
    judge_score и quality_sources (имена прочитанных файлов).
    """
    files: dict[str, dict[str, Any]] = {}
    sources: list[str] = []
    for role, names in SIDECAR_FILES:
        for name in names:
            path = run_dir / name
            if not path.is_file():
                continue
            data = load_json(path)
            if not data:
                # Невалидный/пустой JSON первого имени не должен прятать
                # альтернативное имя роли (publish_report.json, pull-request.json…).
                continue
            files[role] = data
            sources.append(path.name)
            break
    if not files:
        return {}
    publish = files.get("publish-report") or {}
    pr_data = files.get("pr") or {}
    review = files.get("meta-review") or {}
    judge = files.get("judge") or {}

    quality: dict[str, Any] = {}
    pr_number = _pr_number(
        _first_key(pr_data, "number", "pr", "pull_number", "pull")
    )
    if pr_number is None:
        pr_number = _pr_number(_first_key(publish, "pr", "pull", "pr_number", "number"))
    if pr_number is not None:
        quality["pr"] = pr_number
    head = pr_data.get("head")
    head_sha = _str_unknown(
        (head.get("sha") if isinstance(head, dict) else None)
        or pr_data.get("head_sha")
        or publish.get("head_sha")
    )
    if head_sha:
        quality["pr_head_sha"] = head_sha
    state = _str_unknown(pr_data.get("state") or publish.get("state"))
    if pr_data.get("merged_at") or pr_data.get("merged") is True or publish.get("merged") is True:
        state = "merged"
    if state:
        quality["pr_state"] = state.lower()

    files_n = _int_unknown(_first_key(pr_data, "changed_files", "files"))
    additions = _int_unknown(pr_data.get("additions"))
    deletions = _int_unknown(pr_data.get("deletions"))
    if files_n is None:
        files_n = _int_unknown(_first_key(publish, "changed_files", "files"))
    if additions is None:
        additions = _int_unknown(publish.get("additions"))
    if deletions is None:
        deletions = _int_unknown(publish.get("deletions"))
    if any(value is not None for value in (files_n, additions, deletions)):
        quality["patch_size"] = {
            "files": files_n,
            "additions": additions,
            "deletions": deletions,
            "lines": (
                additions + deletions
                if additions is not None and deletions is not None
                else None
            ),
        }

    verify_values: list[bool | None] = []
    publish_tri = _tri_conclusion(_first_key(publish, "conclusion", "status", "result"))
    if publish_tri is not None:
        verify_values.append(publish_tri)
    if publish.get("checks") is not None:
        verify_values.append(_checks_tristate(publish.get("checks")))
    if pr_data.get("checks") is not None:
        verify_values.append(_checks_tristate(pr_data.get("checks")))
    verify_passed = combine_tristate(verify_values) if verify_values else None
    if verify_passed is not None:
        quality["verify_passed"] = verify_passed

    review_values = [
        review_state(_first_key(review, "verdict", "result", "conclusion", "review")),
        review_state(_first_key(judge, "verdict", "result", "passed", "pass")),
    ]
    if any(value == "fail" for value in review_values):
        quality["review_verdict"] = "fail"
    elif any(value == "pass" for value in review_values):
        quality["review_verdict"] = "pass"

    # valid_pr: явный провал публикации → False; PR открыт/смержен → True
    # только при известном непустом патче, иначе None (неизвестно).
    if verify_passed is False:
        quality["valid_pr"] = False
    elif pr_number is not None and quality.get("pr_state") in {"open", "merged"}:
        patch = quality.get("patch_size") or {}
        if patch.get("files") is not None:
            quality["valid_pr"] = int(patch["files"]) > 0
        elif patch.get("lines") is not None:
            quality["valid_pr"] = int(patch["lines"]) > 0
    score = _first_key(judge, "score", "grade")
    if _is_finite_number(score):
        quality["judge_score"] = float(score)
    # T123: сырой отчёт candidate_report сохраняется под отдельным ключом:
    # поля выбора assembler'а (decision/decision_source/модель) извлекает
    # summarize_run, а сам dict попадает в sources как слой evidence.
    if "candidate-report" in files:
        quality["candidate_report"] = files["candidate-report"]
    # Harness² meta-review agreement: значение движка из harness2-блока
    # (или плоского agreement); вне AGREEMENTS — unknown (None), не выдумка.
    for role in ("meta-review", "meta-review-result"):
        agreement = agreement_from_result(files.get(role))
        if agreement is not None:
            quality["agreement"] = agreement
            break
    quality["quality_sources"] = sources
    return quality


def assembler_fields_from_report(report: dict[str, Any]) -> dict[str, Any]:
    """Поля выбора assembler'а (T123) из отчёта candidate_report.

    Имена сверены с producer'ом (``candidate_report.py``,
    ``harness2-candidate-report/v1``): ``decision`` — эффективное решение
    (``own_version`` — собственный патч assembler'а, либо fallback-имя
    кандидата), ``decision_source`` —
    "assembler"|"fallback", секция ``assembler`` несёт ``model``.
    Нечитаемый/чужой JSON sidecar не должен создавать поля: без валидного
    ``decision_source`` считаем выбор неизвестным (None), а не «нет выбора».
    """
    if not isinstance(report, dict):
        return {}
    fields: dict[str, Any] = {}
    decision = _str_unknown(report.get("decision"))
    source = _str_unknown(report.get("decision_source"))
    if decision and source:
        fields["decision"] = decision
        fields["decision_source"] = source
        assembler = report.get("assembler")
        if isinstance(assembler, dict):
            # Компактная проекция секции assembler: только поля выбора,
            # rationale/patch/notes в строку A/B-отчёта не переносятся.
            projection: dict[str, Any] = {}
            for key in ("model", "strategy"):
                value = _str_unknown(assembler.get(key))
                if value:
                    projection[key] = value
            if isinstance(assembler.get("valid"), bool):
                projection["valid"] = assembler["valid"]
            if projection:
                fields["assembler"] = projection
    return fields


def assembler_verify_from_sources(sources: list[dict[str, Any]]) -> str | None:
    """Tri-state вердикта verify assembler-шага: "pass"/"fail"/None.

    Источник — только явные поля артефактов (outcomes/ab_report/dry_run/
    batch/…): ``assembler_verify`` ("pass"/"fail") или ``assembler.verdict``
    в форме ``candidate_report``. Поле ``verify.verdict`` внутри
    ``assembler/meta.json`` — это вердикт кандидата после сборки, а не
    самопроверка assembler'а, поэтому им сознательно не пользуемся:
    выдумывать факт нельзя. Нет поля — None (unknown).
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        value = source.get("assembler_verify")
        if value is not None:
            state = _tri_conclusion(value)
            if state is not None:
                return "pass" if state else "fail"
        assembler = source.get("assembler")
        if isinstance(assembler, dict):
            # candidate_report: {"assembler": {"valid": bool, ...}} или
            # сырой шаг: {"assembler": {"verdict": "pass"|"fail", ...}}.
            verdict = assembler.get("verdict")
            if verdict is not None:
                state = _tri_conclusion(verdict)
                if state is not None:
                    return "pass" if state else "fail"
            if isinstance(assembler.get("valid"), bool):
                return "pass" if assembler["valid"] else "fail"
    return None


def summarize_run(
    run_dir: Path,
    outcomes: dict[str, Any],
    dry_run_entry: dict[str, Any] | None = None,
    batch: dict[str, Any] | None = None,
    arms: dict[str, list[str]] | None = None,
) -> dict[str, Any] | None:
    meta = load_json(run_dir / "meta.json")
    if not meta:
        return None
    memory = load_json(run_dir / "memory.json")
    features_data = load_json(run_dir / "features.json")
    usage = aggregate(run_dir)
    # memory.json пишет fetch_issue, но битый/чужой файл не должен ронять
    # отчёт: неверные типы считаются отсутствием данных (unknown), не 0-выводом.
    filtered = memory.get("filtered")
    skipped = filtered.get("skipped") if isinstance(filtered, dict) else None
    lessons_skipped = 0
    if isinstance(skipped, dict):
        for value in skipped.values():
            parsed = int_or_none(value)
            if parsed is not None:
                lessons_skipped += parsed
    lesson_ids = memory.get("lesson_ids")
    lessons_selected = len(lesson_ids) if isinstance(lesson_ids, list) else 0
    attempts = meta.get("attempts")
    if not isinstance(attempts, list):
        attempts = []
    oc = outcomes.get(run_dir.name)
    if not isinstance(oc, dict):
        oc = {}
    # features: явный --arms → features.json → ab_batch_report.json → memory.
    info = None
    if batch:
        run_id = meta.get("run_id")
        if run_id is None and isinstance(meta.get("run"), dict):
            run_id = meta["run"].get("id")
        if run_id is not None:
            info = batch["by_run"].get(str(run_id))
        if info is None and meta.get("issue") is not None:
            info = batch["by_issue"].get(str(meta["issue"]))
    arms_features = (
        arms.get(run_dir.name) if arms and run_dir.name in arms else None
    )
    features, features_source = features_of(memory, features_data, info, arms_features)
    batch_entry = {
        key: value
        for key, value in ((info or {}).get("quality") or {}).items()
        if value is not None
    }
    sidecar = sidecar_quality(run_dir)
    # Слои evidence по приоритету (см. заголовок модуля); meta — последний.
    sources: list[dict[str, Any]] = []
    if oc:
        sources.append(oc)
    ab_entry = _entry_from_loaded(
        _load_json_any_safe(run_dir / "ab_report.json"),
        run_dir.name,
    )
    if ab_entry:
        sources.append(ab_entry)
    per_run_dry = _entry_from_loaded(
        _load_json_any_safe(run_dir / "dry_run_prs.json"),
        run_dir.name,
    )
    if per_run_dry:
        sources.append(per_run_dry)
    if isinstance(dry_run_entry, dict) and dry_run_entry:
        sources.append(dry_run_entry)
    if batch_entry:
        sources.append(batch_entry)
    if sidecar:
        sources.append(sidecar)
    sources.append(meta)

    # attempts[].verify/review в реальной форме fah-work run_chain:
    # вердикт по попыткам tri-state, PASS/FAIL не теряются.
    review_values = [
        review_state(a.get("review")) for a in attempts
        if isinstance(a, dict) and "review" in a
    ]
    if any(value == "fail" for value in review_values):
        review_agent = "fail"
    elif any(value == "pass" for value in review_values):
        review_agent = "pass"
    else:
        review_agent = "missing"
    verify_values = [
        tri_verify(a.get("verify")) for a in attempts
        if isinstance(a, dict) and "verify" in a
    ]
    verify_agent = combine_tristate(verify_values) if verify_values else None

    computed_patch_size, computed_patch_files = _patch_stats_from_dir_safe(run_dir)
    patch_size = (
        computed_patch_size
        if computed_patch_size is not None
        else patch_size_from_sources(sources)
    )
    sidecar_patch = sidecar.get("patch_size")
    if patch_size is None and isinstance(sidecar_patch, dict):
        patch_size = sidecar_patch.get("lines")
        if patch_size is None:
            additions, deletions = sidecar_patch.get("additions"), sidecar_patch.get("deletions")
            if additions is not None and deletions is not None:
                patch_size = int(additions) + int(deletions)
    patch_files = (
        computed_patch_files
        if computed_patch_files is not None
        else list_from_sources(sources, "patch_files", "files")
    )
    if isinstance(patch_files, list):
        patch_file_count = len(patch_files)
    elif isinstance(sidecar_patch, dict):
        patch_file_count = _int_unknown(sidecar_patch.get("files"))
    else:
        patch_file_count = None
    scope_files = list_from_sources(sources, "scope_files", "allowed_files")
    pr_number, pr_exists = pr_from_sources(sources)
    review_passed = review_passed_from_sources(sources)
    retries = int_from_sources(sources, "retries", "retry_count")
    retry_reason = (
        None if retries == 0
        else str_from_sources(sources, "retry_reason")
    )
    status_value = meta.get("status")
    if status_value is None:
        status_value = first_present(sources, "status")
    valid_pr = compute_valid_pr(
        pr_exists=pr_exists,
        patch_size=patch_size,
        patch_files=patch_files,
        status=status_value,
        review_passed=review_passed,
    )
    if valid_pr is None:
        # Явный valid_pr (конвенция fah-shell) — только fallback, когда
        # вычислить нечего; вычисленное значение всегда побеждает.
        valid_pr = bool_from_sources(sources, "valid_pr")
    verify_passed = verify_passed_from_sources(sources)
    if verify_passed is None and verify_agent is False:
        # Явный провал проверок в попытках не маскируется отсутствием поля.
        verify_passed = False
    # Выбор assembler'а (T123): candidate_report.json sidecar первичен
    # (producer соблюдает fail-closed валидацию), явные поля источников —
    # fallback для прогонов, где отчёт ещё не разложен рядом с meta.json.
    candidate_sidecar = (
        sidecar.get("candidate_report")
        if isinstance(sidecar.get("candidate_report"), dict)
        else None
    )
    assembler_report = assembler_fields_from_report(candidate_sidecar or {})
    if assembler_report:
        decision = str_or_none(assembler_report.get("decision"))
        decision_source = str_or_none(assembler_report.get("decision_source"))
    else:
        decision = str_or_none(first_present(sources, "decision"))
        decision_source = str_or_none(first_present(sources, "decision_source"))
    assembler_verify = assembler_verify_from_sources(sources)
    if assembler_verify is None and candidate_sidecar:
        assembler_verify = assembler_verify_from_sources([candidate_sidecar])
    assembler_section = assembler_report.get("assembler")
    # Harness² agreement (fah-verify#77, PR3): первый известный источник
    # (sidecar meta-review → outcomes/ab_report/… → meta); None = unknown.
    agreement = None
    for source in sources:
        agreement = agreement_from_result(source)
        if agreement is not None:
            break
    review_verdict = sidecar.get("review_verdict")
    if review_verdict is None and isinstance(batch_entry.get("review_passed"), bool):
        review_verdict = "pass" if batch_entry["review_passed"] else "fail"
    if review_verdict is None:
        review_verdict = "fail" if review_agent == "fail" else "missing"
    quality_sources = list(sidecar.get("quality_sources") or [])
    if info is not None:
        quality_sources.insert(0, "batch-report")
    if not quality_sources:
        quality_sources = ["artifact"]
    row = {
        "run": run_dir.name,
        "pair": None,
        "mode": derive_mode(memory),
        "features": features,
        "feature_key": feature_key(features),
        "features_source": features_source,
        "status": meta.get("status"),
        "route": meta.get("route"),
        "model": meta.get("model"),
        "issue": meta.get("issue"),
        "attempts": len([a for a in attempts if isinstance(a, dict) and a.get("kind") == "route"]),
        "wall_time_s": round(
            sum(number(a.get("duration_s")) for a in attempts if isinstance(a, dict)), 1
        ),
        "api_calls": usage["totals"]["api_calls"],
        "tokens": usage["totals"]["input_tokens"] + usage["totals"]["output_tokens"],
        # Нет ни одной usable usage-записи — стоимость неизвестна, а не 0.
        "cost_usd": (
            usage["totals"]["estimated_cost_usd"]
            if usage["rows"] and _is_finite_number(usage["totals"]["estimated_cost_usd"])
            else COST_UNKNOWN
        ),
        "lessons_selected": lessons_selected,
        "lessons_skipped": lessons_skipped,
        "playbook": bool(memory.get("playbook")),
        "playbook_sha256": str(memory.get("playbook_sha256") or ""),
        "issue_sha256": issue_body_sha256(meta),
        "merged": bool_or_none(oc.get("merged")),
        "reverted": bool_or_none(oc.get("reverted")),
        "pr_iterations": oc.get("iterations"),
        "memory_error": memory.get("error"),
        # Seed-пин прогона (аддитивно): первый валидный из источников/meta;
        # старые артефакты без seed — None (unknown), не 0.
        "seed": seed_from_sources(sources, "seed"),
        # Quality-поля #208: вычисленные; отсутствие данных — None (unknown).
        "pr": pr_number,
        "pr_head_sha": sidecar.get("pr_head_sha"),
        "pr_state": sidecar.get("pr_state"),
        "valid_pr": valid_pr,
        "verify_passed": verify_passed,
        "verify_agent": verify_agent,
        "review_agent": review_agent,
        "review_verdict": review_verdict,
        "merge_sha": str_from_sources(sources, "merge_sha", "merge_commit_sha"),
        # Выбор assembler'а (T123, аддитивно): None = неизвестно; поля
        # повторяют контракт candidate_report.py, чтобы читать их тем же
        # потребителем.
        "assembler": assembler_section,
        "decision": decision,
        "decision_source": decision_source,
        "assembler_verify": assembler_verify,
        # Harness² meta-review agreement (аддитивно): None = неизвестно.
        "agreement": agreement,
        "retries": retries,
        "retry_reason": retry_reason,
        "regression_files": regression_from(patch_files, scope_files),
        "patch_size": patch_size,
        "patch_files": patch_files,
        "patch_file_count": patch_file_count,
        "judge_score": sidecar.get("judge_score"),
        "quality_source": ",".join(quality_sources),
    }
    return row


def build_report(
    artifact_dir: Path,
    outcomes_path: Path | None,
    pairs_path: Path | None = None,
    strict: bool = False,
    batch_report_path: Path | None = None,
    arms_path: Path | None = None,
) -> dict[str, Any]:
    outcomes: dict[str, Any] = {}
    if outcomes_path is None:
        # Auto-discovery: только outcomes.json внутри каталога артефактов.
        # Родитель не просматривается: build_report(dir, None) — «исходов нет».
        for candidate in (artifact_dir / "outcomes.json",):
            if candidate.is_file():
                outcomes_path = candidate
                break
    if outcomes_path:
        if not outcomes_path.exists():
            if strict:
                raise ValueError(f"--outcomes: файл не найден: {outcomes_path}")
        else:
            try:
                raw = json.loads(
                    _read_regular_bounded(outcomes_path).decode("utf-8")
                )
            except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
                if strict:
                    raise ValueError(
                        f"--outcomes: не читается JSON ({outcomes_path}): {exc}"
                    ) from exc
                raw = {}
            if isinstance(raw, dict):
                outcomes = raw
            elif strict:
                raise ValueError(
                    f"--outcomes: ожидается JSON-объект run->{{merged,reverted,"
                    f"iterations}}, получено {type(raw).__name__}: {outcomes_path}"
                )
    pairs = load_pairs(pairs_path, strict=strict)
    batch = load_batch_index(batch_report_path, strict=strict)
    arms = load_arms(arms_path, strict=strict)
    dry_run_entries = _load_dry_run_entries_safe(artifact_dir)
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(
        p for p in artifact_dir.iterdir()
        if p.is_dir() and not p.is_symlink()
    ):
        row = summarize_run(
            run_dir, outcomes, dry_run_entries.get(run_dir.name), batch, arms
        )
        if row:
            rows.append(row)
    by_mode: dict[str, list[dict[str, Any]]] = {mode: [] for mode in MODES}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)

    def merged_rate(items: list[dict[str, Any]]) -> float | None:
        # Прежняя семантика: только явный outcomes.merged (int 1/0 — тоже
        # известный исход, как в строке отчёта).
        known = [bool_or_none(i.get("merged")) for i in items]
        known = [value for value in known if value is not None]
        if not known:
            return None
        return sum(1 for value in known if value) / len(known)

    def merge_outcomes(items: list[dict[str, Any]]) -> list[bool]:
        # merge_sha — факт merge из артефакта: засчитывается, даже если
        # outcomes.merged неизвестен. Явный merged важнее merge_sha.
        known: list[bool] = []
        for item in items:
            merged = bool_or_none(item.get("merged"))
            if merged is not None:
                known.append(merged)
            elif str_or_none(item.get("merge_sha")):
                known.append(True)
        return known

    def merge_rate(items: list[dict[str, Any]]) -> float | None:
        known = merge_outcomes(items)
        if not known:
            return None
        return round(sum(known) / len(known), 4)

    def numeric_values(items: list[dict[str, Any]], field: str) -> list[int | float]:
        values: list[int | float] = []
        for item in items:
            value = item.get(field)
            if _is_finite_number(value):
                values.append(value)
        return values

    def finite_cost_total(values: list[int | float], *, empty: Any) -> Any:
        """Сумма известных стоимостей: «unknown», если сумма переполнилась.

        Слагаемые конечны (numeric_values отфильтровал inf/NaN), но их сумма
        может выйти за float (1e308 + 1e308 = inf): литерал Infinity ломает
        --report (allow_nan=False). Честнее «неизвестно», чем inf в отчёте —
        как usage.aggregate поступает с total прогона. Арифметика fsum+isfinite
        как в ab_benchmark._mode_metrics, но семантика разная: бенчмарк
        re-raise'ит BenchmarkError (ошибка данных), а отчёт нормализует
        переполнение сюда же в COST_UNKNOWN («unknown»). Пустой список даёт
        `empty` (прежний смысл: 0 для by_mode, None для by_features).
        """
        if not values:
            return empty
        try:
            total = math.fsum(values)
        except OverflowError:
            return COST_UNKNOWN
        if not math.isfinite(total):
            return COST_UNKNOWN
        return round(total, 4)

    def quality_avg(items: list[dict[str, Any]], field: str) -> float | None:
        values = numeric_values(items, field)
        return round(sum(values) / len(values), 2) if values else None

    def bool_stats(items: list[dict[str, Any]], field: str) -> dict[str, Any]:
        known = [item[field] for item in items if isinstance(item.get(field), bool)]
        return {
            f"{field}_count": sum(value is True for value in known),
            f"{field}_rate": round(sum(known) / len(known), 4) if known else None,
            f"{field}_known": len(known),
            f"{field}_unknown": len(items) - len(known),
        }

    def revert_rate(items: list[dict[str, Any]]) -> float | None:
        # Знаменатель — только прогоны с известным исходом: иначе неполный
        # outcomes.json занижает долю откатов (2 unknown + 1 revert = 33%).
        known = [bool_or_none(i.get("reverted")) for i in items]
        known = [value for value in known if value is not None]
        if not known:
            return None
        return sum(1 for value in known if value) / len(known)

    def avg(items: list[dict[str, Any]], field: str) -> float | None:
        values = [number(i.get(field)) for i in items if i.get(field) is not None]
        return round(sum(values) / len(values), 2) if values else None

    def rate_summary(items: list[dict[str, Any]], field: str) -> dict[str, Any]:
        """Tri-state rate: знаменатель — только известные True/False."""
        known = [i[field] for i in items if isinstance(i.get(field), bool)]
        if not known:
            return {"known": 0, "passed": 0, "rate": None}
        passed = sum(1 for value in known if value)
        return {
            "known": len(known),
            "passed": passed,
            "rate": round(passed / len(known), 4),
        }

    def regressions_of(items: list[dict[str, Any]]) -> tuple[int, int]:
        """(прогонов с регрессией, прогонов с известным списком файлов)."""
        known = [
            i.get("regression_files") for i in items
            if i.get("regression_files") is not None
        ]
        return sum(1 for files in known if files), len(known)

    def avg_patch_files(items: list[dict[str, Any]]) -> float | None:
        values = [
            int(i["patch_file_count"]) for i in items
            if isinstance(i.get("patch_file_count"), int)
            and not isinstance(i.get("patch_file_count"), bool)
        ]
        return round(sum(values) / len(values), 2) if values else None

    summary: dict[str, Any] = {}
    for mode in MODES:
        items = by_mode.get(mode) or []
        known_costs = numeric_values(items, "cost_usd")
        known_retries = numeric_values(items, "retries")
        known_patch_sizes = numeric_values(items, "patch_size")
        cost_unknown = len(items) - len(known_costs)
        known_cost_total = finite_cost_total(known_costs, empty=0)
        merge_values = merge_outcomes(items)
        regressions = [item.get("regression_files") for item in items]
        known_regressions = [value for value in regressions if isinstance(value, list)]
        retry_reasons = sorted({
            reason for item in items
            if isinstance((reason := item.get("retry_reason")), str) and reason
        })
        valid_stats = bool_stats(items, "valid_pr")
        verify_stats = bool_stats(items, "verify_passed")
        # Выбор assembler'а (T123): по режиму считаем только известные
        # решения; assembler_known/unknown показывают знаменатель.
        assembler_decisions = [
            str(item["decision"]) for item in items
            if item.get("decision") is not None and item.get("decision_source")
        ]
        assembler_models = sorted({
            str(item["assembler"]["model"]) for item in items
            if isinstance(item.get("assembler"), dict)
            and str_or_none(item["assembler"].get("model"))
        })
        assembler_verify_values = [
            str(item["assembler_verify"]) for item in items
            if item.get("assembler_verify") in {"pass", "fail"}
        ]
        # Harness² agreement (fah-verify#77, PR3): распределение и доли
        # только по известным значениям схемы движка (AGREEMENTS).
        agreement_values = [
            str(item["agreement"]) for item in items
            if item.get("agreement") in AGREEMENTS
        ]
        agreement_known = len(agreement_values)
        agreement_counts = {
            value: agreement_values.count(value) for value in AGREEMENTS
        }
        agreement_shares = {
            value: round(count / agreement_known, 4)
            for value, count in agreement_counts.items()
        } if agreement_known else {}
        summary[mode] = {
            "runs": len(items),
            "merged_rate": merged_rate(items),
            # merge_rate дополнительно принимает merge_sha как факт merge;
            # merge_known/unknown показывают знаменатель.
            "merge_rate": merge_rate(items),
            "merge_known": len(merge_values),
            "merge_unknown": len(items) - len(merge_values),
            "revert_rate": revert_rate(items),
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            # Строгая сумма: частично известная стоимость не выдаётся за
            # полную. known_cost_usd_total показывает фактически известное.
            "total_cost_usd": (
                known_cost_total if known_costs and not cost_unknown
                else COST_UNKNOWN
            ),
            "known_cost_usd_total": known_cost_total,
            "cost_usd_known": len(known_costs),
            "cost_usd_unknown": cost_unknown,
            "cost_known_runs": len(known_costs),  # прежнее имя, совместимость
            "avg_lessons_selected": avg(items, "lessons_selected"),
            "valid_pr_rate": valid_stats["valid_pr_rate"],
            "valid_pr_count": valid_stats["valid_pr_count"],
            "valid_pr_known": valid_stats["valid_pr_known"],
            "valid_pr_unknown": valid_stats["valid_pr_unknown"],
            "verify_pass_rate": verify_stats["verify_passed_rate"],
            "verify_passed_count": verify_stats["verify_passed_count"],
            "verify_passed_known": verify_stats["verify_passed_known"],
            "verify_passed_unknown": verify_stats["verify_passed_unknown"],
            "avg_patch_size": quality_avg(items, "patch_size"),
            "patch_size_known": len(known_patch_sizes),
            "patch_size_unknown": len(items) - len(known_patch_sizes),
            "retries_total": sum(known_retries) if known_retries else None,
            "retries_known_runs": len(known_retries),
            "avg_retries": quality_avg(items, "retries"),
            "retries_unknown": len(items) - len(known_retries),
            "retry_reasons": retry_reasons,
            # Прогон с retries=0 причину не имеет по определению — не unknown.
            "retry_reason_unknown": sum(
                1 for item in items
                if item.get("retry_reason") is None and item.get("retries") != 0
            ),
            "regression_files": sorted({
                path for value in known_regressions for path in value
            }),
            "regression_files_known": len(known_regressions),
            "regression_files_unknown": len(regressions) - len(known_regressions),
            # Выбор assembler'а (T123, аддитивно): распределение решений,
            # счётчик известных и модели assembler'а по прогонам режима.
            "assembler_choices": {
                str(choice): assembler_decisions.count(choice)
                for choice in sorted(set(assembler_decisions))
            },
            "assembler_known": len(assembler_decisions),
            "assembler_unknown": len(items) - len(assembler_decisions),
            "assembler_models": assembler_models,
            "assembler_verify_pass": sum(
                value == "pass" for value in assembler_verify_values
            ),
            "assembler_verify_fail": sum(
                value == "fail" for value in assembler_verify_values
            ),
            # Harness² meta-review agreement (аддитивно): счётчики по всем
            # значениям AGREEMENTS, доли от известных, known/unknown.
            "agreement_counts": agreement_counts,
            "agreement_shares": agreement_shares,
            "agreement_known": agreement_known,
            "agreement_unknown": len(items) - agreement_known,
        }

    by_features: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_features.setdefault(row["feature_key"], []).append(row)
    features_summary: dict[str, Any] = {}
    for key, items in sorted(by_features.items()):
        review = {"pass": 0, "fail": 0, "missing": 0}
        for item in items:
            verdict = item.get("review_verdict")
            review[verdict if verdict in review else "missing"] += 1
        regressions, regression_known = regressions_of(items)
        known_costs = [float(v) for v in numeric_values(items, "cost_usd")]
        features_summary[key] = {
            "features": list(items[0]["features"]),
            "runs": len(items),
            "little_data": len(items) < 3,
            "valid_pr": rate_summary(items, "valid_pr"),
            "verify_passed": rate_summary(items, "verify_passed"),
            "merged_rate": merged_rate(items),
            "merge_rate": merge_rate(items),
            "revert_rate": revert_rate(items),
            "avg_patch_size": avg(items, "patch_size"),
            "avg_patch_files": avg_patch_files(items),
            "review": review,
            "regressions": regressions,
            "regression_known": regression_known,
            "avg_attempts": avg(items, "attempts"),
            "avg_wall_time_s": avg(items, "wall_time_s"),
            "total_cost_usd": finite_cost_total(known_costs, empty=None),
            "cost_known_runs": len(known_costs),
            "avg_lessons_selected": avg(items, "lessons_selected"),
        }
    by_pair = group_pairs(rows, pairs)
    report = {
        "rows": rows,
        "by_mode": summary,
        "by_features": features_summary,
        "by_pair": by_pair,
        "baseline_check": baseline_prompt_check(artifact_dir, pairs),
    }
    # Артефакты могут содержать текст ошибки/метаданные от внешних сервисов.
    # Публикуемый JSON и Markdown не должны переносить секреты из них.
    return redact_obj(report)


def _fmt_merged(value: Any) -> str:
    if not isinstance(value, bool):
        return "—"
    return "да" if value else "нет"


def _fmt_rate(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    return f"{float(value):.0%}"


def _fmt_tri_rate(value: Any) -> str:
    """Tri-state rate из by_features: «50% (1/2)», «—» при нуле известных."""
    if not isinstance(value, dict) or not value.get("known"):
        return "—"
    rate = value.get("rate")
    if rate is None:
        return "—"
    return f"{rate:.0%} ({value.get('passed')}/{value.get('known')})"


def _fmt_any(value: Any) -> str:
    return "—" if value is None else str(value)


def _fmt_quality(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    return "unknown"


def _fmt_quality_number(value: Any) -> str:
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, (int, float)):
        return str(value)
    return "unknown"


def _fmt_agreement_shares(agg: dict[str, Any]) -> str:
    """Доли agreement по режиму: «unanimous=50% (1/2)» или «unknown»."""
    known = agg.get("agreement_known") or 0
    counts = agg.get("agreement_counts") or {}
    shares = agg.get("agreement_shares") or {}
    if not known:
        return "unknown"
    parts = [
        f"{value}={float(shares.get(value, 0.0)):.0%} ({counts.get(value, 0)}/{known})"
        for value in AGREEMENTS
    ]
    return ", ".join(parts)


def _md_cell(value: Any) -> str:
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, list):
        text = ", ".join(str(item) for item in value) if value else "[]"
    else:
        text = "unknown" if value is None else str(value)
    # Порядок важен: сначала экранируем существующие `\`, иначе `a\|b`
    # превратится в `a\\|b` (чётное число `\` перед `|`), и markdown-таблица
    # развалится на лишнюю колонку.
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any]) -> str:
    # Библиотечный вызов может получить неотредактированную структуру, поэтому
    # редактирование выполняется и на границе Markdown, а не только в CLI.
    report = redact_obj(report)
    lines = ["# A/B: память агента (baseline vs shadow vs playbook vs retrieved vs full)", ""]
    features_agg = report.get("by_features") or {}
    if features_agg:
        lines += ["## По фичам arm'а: качество кода", ""]
        lines.append(
            "| features | runs | valid PR | verify | avg patch size/files "
            "| review pass/fail/missing | regressions | merge/revert |"
        )
        lines.append("|---|---|---|---|---|---|---|---|")
        for key, agg in features_agg.items():
            marker = " ⚠ мало данных" if agg.get("little_data") else ""
            review = agg.get("review") or {}
            merged, reverted = agg.get("merge_rate"), agg.get("revert_rate")
            lines.append(
                f"| {key}{marker} | {agg['runs']} "
                f"| {_fmt_tri_rate(agg.get('valid_pr'))} "
                f"| {_fmt_tri_rate(agg.get('verify_passed'))} "
                f"| {_fmt_any(agg.get('avg_patch_size'))} / {_fmt_any(agg.get('avg_patch_files'))} "
                f"| {review.get('pass', 0)}/{review.get('fail', 0)}/{review.get('missing', 0)} "
                f"| {agg.get('regressions', 0)}/{agg.get('regression_known', 0)} "
                f"| {'—' if merged is None else f'{merged:.0%}'}/"
                f"{'—' if reverted is None else f'{reverted:.0%}'} |"
            )
        lines += [
            "",
            "Rate считается только по известным значениям (tri-state: неизвестное "
            "не считается провалом). При runs < 3 — «мало данных», выводов не делать.",
        ]
    lines += ["", "## По режимам памяти", ""]
    lines.append("| режим | прогонов | merged rate | revert rate | avg attempts | avg wall, с | cost, $ | уроков в промпте | valid PR rate | verify rate | merge rate | retries avg | patch size avg | regression files | agreement |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for mode, agg in report["by_mode"].items():
        merged = agg["merged_rate"]
        reverted = agg["revert_rate"]
        lessons = agg["avg_lessons_selected"]
        total_cost = agg.get("total_cost_usd")
        regressions = agg.get("regression_files") or []
        regression_text = ", ".join(regressions) if regressions else "[]"
        regression_unknown = agg.get("regression_files_unknown", 0)
        if regression_unknown:
            regression_text += f" ({regression_unknown} runs unknown)"
        lines.append(
            f"| {mode} | {agg['runs']} "
            f"| {'—' if merged is None else f'{merged:.0%}'} "
            f"| {'—' if reverted is None else f'{reverted:.0%}'} "
            f"| {agg['avg_attempts'] if agg['avg_attempts'] is not None else '—'} "
            f"| {agg['avg_wall_time_s'] if agg['avg_wall_time_s'] is not None else '—'} "
            f"| {'unknown' if total_cost is None else total_cost} "
            f"| {'—' if lessons is None else lessons} "
            f"| {_fmt_rate(agg.get('valid_pr_rate'))} "
            f"| {_fmt_rate(agg.get('verify_pass_rate'))} "
            f"| {_fmt_rate(agg.get('merge_rate'))} "
            f"| {_fmt_quality_number(agg.get('avg_retries'))} "
            f"| {_fmt_quality_number(agg.get('avg_patch_size'))} "
            f"| {_md_cell(regression_text)} "
            f"| {_md_cell(_fmt_agreement_shares(agg))} |"
        )
    lines += [
        "",
        "Вердикт по совокупности метрик принимает оператор (не по одному прогону)",
        "и фиксирует его в HARNESS_RECOVERY_AND_MEMORY_PLAN.md (раздел P1.3).",
        "",
        "Quality rates используют только известные результаты; unknown не считается "
        "ни успехом, ни ошибкой.",
        "",
        # Per-run quality: прогон без пары тоже виден (раньше quality-колонки
        # были только в таблице пар).
        "## Quality по прогонам",
        "",
        "| run | mode | valid_pr | verify_passed | merge_sha | retries "
        "| retry_reason | regression_files | patch_size | cost_usd "
        "| assembler | assembler decision | assembler verify | agreement |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report.get("rows") or []:
        assembler_cell = row.get("assembler")
        if isinstance(assembler_cell, dict):
            assembler_text = ", ".join(
                f"{key}={assembler_cell[key]}"
                for key in ("model", "strategy", "valid")
                if assembler_cell.get(key) is not None
            ) or "unknown"
        else:
            assembler_text = "unknown"
        decision_cell = (
            f"{row.get('decision')} ({row.get('decision_source')})"
            if row.get("decision") is not None and row.get("decision_source")
            else "unknown"
        )
        lines.append(
            f"| {_md_cell(row.get('run'))} | {_md_cell(row.get('mode'))} "
            f"| {_fmt_quality(row.get('valid_pr'))} "
            f"| {_fmt_quality(row.get('verify_passed'))} "
            f"| {_md_cell(row.get('merge_sha'))} "
            f"| {_md_cell(row.get('retries'))} "
            f"| {_md_cell(row.get('retry_reason'))} "
            f"| {_md_cell(row.get('regression_files'))} "
            f"| {_md_cell(row.get('patch_size'))} "
            f"| {_md_cell(row.get('cost_usd'))} "
            f"| {_md_cell(assembler_text)} "
            f"| {_md_cell(decision_cell)} "
            f"| {_md_cell(row.get('assembler_verify'))} "
            f"| {_md_cell(row.get('agreement'))} |"
        )

    by_pair = report.get("by_pair") or {}
    if by_pair:
        lines += ["", "## Пары: один issue на набор режимов (P-H2.1)", ""]
        lines.append(
            "| пара | режим | прогон | merged | attempts | wall, с | cost, $ | "
            "PR iter | retry_reason | patch_size | merge_sha | body | valid_pr | verify_passed |"
        )
        lines.append(
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
        )
        for pair_id in sorted(by_pair):
            entry = by_pair[pair_id]
            mismatch = bool(entry.get("body_mismatch"))
            unverified = bool(entry.get("body_unverified"))
            body_cell = "⚠ MISMATCH" if mismatch else ("n/a" if unverified else "ok")
            first = True
            for mode in MODES:
                row = entry.get(mode)
                if not isinstance(row, dict):
                    continue
                pr = row.get("pr_iterations")
                lines.append(
                    f"| {pair_id if first else ''} | {mode} | {row['run']} "
                    f"| {_fmt_merged(row.get('merged'))} "
                    f"| {row.get('attempts')} "
                    f"| {row.get('wall_time_s')} "
                    f"| {row.get('cost_usd')} "
                    f"| {'—' if pr is None else pr} "
                    f"| {row.get('retry_reason') or '—'} "
                    f"| {row.get('patch_size') if row.get('patch_size') is not None else '—'} "
                    f"| {(row.get('merge_sha') or '')[:12] or '—'} "
                    f"| {body_cell if first else ''} "
                    f"| {_fmt_quality(row.get('valid_pr'))} "
                    f"| {_fmt_quality(row.get('verify_passed'))} |"
                )
                first = False
            # Повторные прогоны того же режима — отдельными строками (dup):
            # они не должны исчезать из отчёта и участвуют в сверке тел.
            for mode, dups in sorted((entry.get("duplicates") or {}).items()):
                for dup in dups:
                    pr = dup.get("pr_iterations")
                    lines.append(
                        f"| {pair_id if first else ''} | {mode} (dup) | {dup['run']} "
                        f"| {_fmt_merged(dup.get('merged'))} "
                        f"| {dup.get('attempts')} "
                        f"| {dup.get('wall_time_s')} "
                        f"| {dup.get('cost_usd')} "
                        f"| {'—' if pr is None else pr} "
                        f"| {dup.get('retry_reason') or '—'} "
                        f"| {dup.get('patch_size') if dup.get('patch_size') is not None else '—'} "
                        f"| {(dup.get('merge_sha') or '')[:12] or '—'} "
                        f"| {body_cell if first else ''} "
                        f"| {_fmt_quality(dup.get('valid_pr'))} "
                        f"| {_fmt_quality(dup.get('verify_passed'))} |"
                    )
                    first = False
            if first:  # пара без распознанных режимов — всё равно видна
                lines.append(
                    f"| {pair_id} | — | нет строк | — | — | — | — | — | — | — | — | {body_cell} "
                    f"| unknown | unknown |"
                )

    baseline = report.get("baseline_check")
    if baseline is not None:
        lines += ["", "## Baseline-проверка артефактов (P-H2.1)", ""]
        if baseline:
            lines.append("Нарушения:")
            lines += [f"- {v}" for v in baseline]
        else:
            lines.append(
                "Нарушений нет: baseline-промпты побайтово идентичны внутри "
                "каждой пары, флаги памяти (enabled/playbook) выключены."
            )
    if features_agg:
        lines += ["", "## Диагностика (не решающие метрики: wall-time и cost)", ""]
        lines.append("| features | avg wall, с | cost, $ | avg attempts | avg уроков |")
        lines.append("|---|---|---|---|---|")
        for key, agg in features_agg.items():
            lines.append(
                f"| {key} | {_fmt_any(agg.get('avg_wall_time_s'))} "
                f"| {_fmt_any(agg.get('total_cost_usd'))} "
                f"| {_fmt_any(agg.get('avg_attempts'))} "
                f"| {_fmt_any(agg.get('avg_lessons_selected'))} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path,
                         help="каталог: подкаталог на прогон с meta.json/memory.json")
    parser.add_argument("--outcomes", type=Path, default=None,
                         help="JSON: run -> {merged, reverted, iterations, ...}; "
                              "без флага ищется outcomes.json в каталоге артефактов")
    parser.add_argument("--pairs", type=Path, default=None,
                         help="JSON: run -> pair_id (пары A/B); fallback — имя "
                              "подкаталога pair<N>-...")
    parser.add_argument("--batch-report", type=Path, default=None,
                         help="ab_batch_report.json: features/quality по issue/run_id")
    parser.add_argument("--arms", type=Path, default=None,
                         help="JSON: run -> [features] (альтернатива --batch-report)")
    parser.add_argument("--report", type=Path, default=None,
                        help="куда записать JSON-отчёт")
    parser.add_argument("--markdown", type=Path, default=None,
                        help="куда записать markdown-таблицу")
    args = parser.parse_args(argv)

    if not args.artifacts.is_dir():
        print(f"error: {redact_text(args.artifacts)} is not a directory",
              file=sys.stderr)
        return 2
    try:
        report = build_report(
            args.artifacts,
            args.outcomes,
            args.pairs,
            strict=True,
            batch_report_path=args.batch_report,
            arms_path=args.arms,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        return 2
    try:
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(
                json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                encoding="utf-8",
            )
        markdown = render_markdown(report)
        if args.markdown:
            args.markdown.write_text(markdown, encoding="utf-8")
    except (OSError, ValueError) as exc:
        # ValueError приносит json.dumps(allow_nan=False): метрика отчёта
        # осталась inf/NaN (сумма конечных слагаемых переполнилась:
        # 1e308 + 1e308 = inf). Это ошибка данных на шаге записи отчёта:
        # сообщение в stderr и exit 2 без traceback (контракт docstring),
        # а не сырой падёж мимо except OSError.
        print(f"error: cannot write report: {redact_text(exc)}", file=sys.stderr)
        return 2
    print(markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
