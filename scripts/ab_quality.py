"""Quality-хелперы A/B (#208/#301): детерминированные эвристики из артефактов.

Вынесено из бывшего ``scripts/ab_report.py`` (удалён из core в #280,
leaf-живёт в fah-shell): чистые stdlib-хелперы без сети и без импортов
скриптов харнеса, которыми пользуется core-ный ``scripts/ab_batch.py``
(сбор quality-метрик ноги) и которые leaf-отчёт подхватит при переносе.

Трёхзначная логика: известное значение или None (unknown). Отсутствие
данных никогда не подменяется ложным True/False/0/"" — иначе агрегаты
по качеству показывали бы выводы, которых в артефактах нет.
"""
from __future__ import annotations

import fnmatch
import json
import math
import os
import posixpath
import re
import stat
from pathlib import Path
from typing import Any

MAX_JSON_ANY_BYTES = 4 * 1024 * 1024
MAX_JSON_DEPTH = 100


def _reject_json_constant(token: str) -> Any:
    """Отклонить NaN/Infinity/-Infinity: артефакты — строгий JSON."""
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _parse_json_float(text: str) -> float:
    """Только конечный JSON-float (1e400 → inf → отказ)."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number {text!r} is not allowed")
    return value


def _too_deep(value: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """True, если структура вложена глубже limit (итеративно, без рекурсии)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
    return False


def _read_regular_bounded(path: Path, limit: int) -> bytes | None:
    """Прочитать обычный файл не больше limit байт без следования symlink/FIFO."""
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size > limit:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size > limit:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        return None
    return raw


def load_json_any(path: Path) -> Any:
    """JSON любого типа или None; битый/symlink/огромный файл — отсутствие
    evidence, не crash и не чтение внешнего файла через symlink.

    Строгий JSON (NaN/Infinity/1e400 запрещены) и ограниченная вложенность:
    глубокая структура иначе роняла рекурсивные потребители (patch_size)."""
    try:
        raw = _read_regular_bounded(path, MAX_JSON_ANY_BYTES)
        if raw is None:
            return None
        data = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float,
        )
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if _too_deep(data):
        return None
    return data


# ------------------------------------------------------------------ quality
# Трёхзначная логика: известное значение / None (unknown). Отсутствие данных
# никогда не подменяется ложным True/False/0/"" — иначе агрегаты по качеству
# показывали бы выводы, которых в артефактах нет (#208).

COST_UNKNOWN = "unknown"


def bool_or_none(value: Any) -> bool | None:
    """Явный bool или int 1/0, иначе None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def int_or_none(value: Any) -> int | None:
    """Целое число (или цифровой JSON-текст/целочисленный float), иначе None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        result = value
    elif isinstance(value, float) and float(value).is_integer():
        result = int(value)
    elif isinstance(value, str):
        try:
            result = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if result >= 0 else None


def seed_or_none(value: Any) -> int | None:
    """Seed пина A/B: целое число (0 валиден), иначе None (unknown/отсутствует).

    bool не seed (True == 1 молча): отбрасывается. Отрицательные значения
    допускаются — plumbing не сужает пины сверх формата int.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def str_or_none(value: Any) -> str | None:
    """Непустая строка, иначе None."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def first_present(sources: list[dict[str, Any]], *keys: str) -> Any:
    """Первое не-None значение по приоритету источников, затем ключей."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source and source[key] is not None:
                return source[key]
    return None


def bool_from_sources(sources: list[dict[str, Any]], *keys: str) -> bool | None:
    """Первый известный bool по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = bool_or_none(source[key])
                if value is not None:
                    return value
    return None


def int_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый известный int по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = int_or_none(source[key])
                if value is not None:
                    return value
    return None


def seed_from_sources(sources: list[dict[str, Any]], *keys: str) -> int | None:
    """Первый валидный seed по источникам; мусорные значения пропускаются."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = seed_or_none(source[key])
                if value is not None:
                    return value
    return None


def str_from_sources(sources: list[dict[str, Any]], *keys: str) -> str | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                value = str_or_none(source[key])
                if value is not None:
                    return value
    return None


def file_list_or_none(value: Any) -> list[str] | None:
    """Список путей строкой или dict{path|file}; пустой список — известное []."""
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("path") or item.get("file")
        path = str_or_none(item)
        if path and path not in out:
            out.append(path)
    if value and not out:
        return None  # непустой, но ни одного читаемого пути — unknown, не []
    return out


def list_from_sources(
    sources: list[dict[str, Any]], *keys: str
) -> list[str] | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            if key in source:
                result = file_list_or_none(source[key])
                if result is not None:
                    return result
    return None


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _tokenize_diff(text: str) -> tuple[int, list[str]]:
    """Единый tokenizer unified diff: (patch_size, patch_files).

    Границы hunk'а берутся из его заголовка `@@ -a,b +c,d @@`: внутри hunk'а
    любая строка — строка патча, даже если она начинается с `+++ `/`--- `
    (добавленная строка с содержимым `++ ...`). Поэтому `+++ `/`--- ` вне
    hunk'а распознаются как заголовки файлов, а внутри — только считаются.
    Путь из `diff --git` берётся после последнего ` b/`, поэтому пробелы в
    имени файла не режут путь.
    """
    size = 0
    files: list[str] = []
    seen: set[str] = set()

    def _add_file(raw: str) -> None:
        path = raw.strip().split("\t")[0].strip()
        if path.startswith("b/"):
            path = path[2:]
        if path and path != "/dev/null" and path not in seen:
            seen.add(path)
            files.append(path)

    in_hunk = False
    old_left = new_left = 0
    for line in str(text or "").splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            rest = line[len("diff --git "):]
            split_at = rest.rfind(" b/")
            if split_at >= 0:
                _add_file(rest[split_at:])
            else:
                parts = rest.split()
                if parts:
                    _add_file(parts[-1])
            continue
        if not in_hunk and line.startswith("@@"):
            match = _HUNK_HEADER_RE.match(line)
            if match:
                try:
                    old_left = int(match.group(1) or 1)
                    new_left = int(match.group(2) or 1)
                except ValueError:
                    # Счётчик hunk'а из >4300 цифр — не валидный diff-заголовок:
                    # строка игнорируется, а не роняет отчёт сырым ValueError.
                    continue
                in_hunk = True
            continue
        if in_hunk:
            if line.startswith("\\"):  # "\ No newline at end of file"
                continue
            if line.startswith("+"):
                new_left -= 1
                size += 1
            elif line.startswith("-"):
                old_left -= 1
                size += 1
            else:  # context (включая пустую строку)
                old_left -= 1
                new_left -= 1
            if old_left <= 0 and new_left <= 0:
                in_hunk = False
            continue
        if line.startswith("+++ "):
            _add_file(line[4:])
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("+") or line.startswith("-"):
            size += 1
    return size, files


def parse_patch_text(text: str) -> tuple[int, list[str]]:
    """(patch_size, patch_files) из unified diff.

    patch_size — insertions+deletions (строки +/- без +++/--- заголовков);
    patch_files — пути из `diff --git`/`+++ b/...` в порядке появления.
    """
    return _tokenize_diff(text)


def patch_stats_from_dir(run_dir: Path) -> tuple[int | None, list[str] | None]:
    """(patch_size, patch_files) из patch.diff/patch прогона; (None, None),
    если файла патча нет. Пустой файл — известное (0, []), как в load_patch."""
    for name in ("patch.diff", "patch"):
        path = Path(run_dir) / name
        try:
            raw = _read_regular_bounded(path, MAX_JSON_ANY_BYTES)
        except OSError:
            return None, None
        if raw is None:
            continue
        return parse_patch_text(raw.decode("utf-8", errors="replace"))
    return None, None


def _diff_text_size(text: str) -> int | None:
    """Размер unified diff (строки +/-); None, если текст не похож на diff.

    Пустая строка — известное 0. Заголовки `+++`/`---` не считаются, как и
    в parse_patch_text; наличие diff-маркеров обязательно, чтобы обычный
    текст не был принят за патч размера N.
    """
    if not text:
        return 0
    lines = text.splitlines()
    if not any(
        line.startswith(("diff --git ", "@@", "--- ", "+++ ")) for line in lines
    ):
        return None
    return _tokenize_diff(text)[0]


def _patch_size_value(value: Any, _depth: int = 0) -> int | None:
    """patch_size из числа, diff-текста, списка или diffstat-словаря.

    Словарь понимает `{additions, deletions}` (insertions — alias) и
    вложенные `total_lines`/`total`/`lines`/`patch_size`. Глубина ограничена:
    враждебно вложенный список/dict даёт None, а не RecursionError."""
    if _depth > MAX_JSON_DEPTH:
        return None
    numeric = int_or_none(value)
    if numeric is not None:
        return numeric
    if isinstance(value, str):
        return _diff_text_size(value)
    if isinstance(value, list):
        total = 0
        for item in value:
            size = _patch_size_value(item, _depth + 1)
            if size is None:
                return None
            total += size
        return total
    if not isinstance(value, dict):
        return None
    for key in ("total_lines", "total", "lines", "patch_size"):
        if key in value:
            return _patch_size_value(value[key], _depth + 1)
    additions = first_present([value], "additions", "insertions")
    deletions = first_present([value], "deletions")
    if additions is not None and deletions is not None:
        add_count = int_or_none(additions)
        del_count = int_or_none(deletions)
        if add_count is not None and del_count is not None:
            return add_count + del_count
    return None


def patch_size_from_sources(sources: list[dict[str, Any]]) -> int | None:
    """patch_size из источников: число, diffstat-dict, список или diff-текст.

    Приоритет: явный `patch_size`/`diffstat`, затем встроенный текст
    `patch`/`diff`. `patch.diff` прогона парсится раньше и приоритетнее
    (patch_stats_from_dir): здесь только fallback по записанным источникам.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("patch_size", "diffstat"):
            if key in source:
                size = _patch_size_value(source[key])
                if size is not None:
                    return size
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("patch", "diff"):
            value = source.get(key)
            if isinstance(value, str):
                size = _diff_text_size(value)
                if size is not None:
                    return size
    return None


def _check_ok(check: Any) -> bool:
    """Producer-конвенция verify_pr: ok только явный True (passed — alias)."""
    if not isinstance(check, dict):
        return False
    if "ok" in check:
        return check.get("ok") is True
    if "passed" in check:
        return check.get("passed") is True
    return False


def _checks_from_verify_value(value: Any) -> list[Any] | None:
    if isinstance(value, list) and value:
        return value
    if isinstance(value, dict):
        checks = value.get("checks")
        if isinstance(checks, list) and checks:
            return checks
    return None


def verify_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Все checks в последнем непустом verify-срезе — True; пусто — None.

    Ищет verify-срезы (`verify_checks`/`verify_report`/`verify`/`checks`)
    по источникам в порядке приоритета, внутри источника — попытки meta в
    обратном порядке (поздняя попытка замещает раннюю). Явный
    `verify_passed` — fallback только когда чеков нет нигде.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("verify_checks", "verify_report", "verify", "checks"):
            checks = _checks_from_verify_value(source.get(key))
            if checks:
                return all(_check_ok(check) for check in checks)
        attempts = source.get("attempts")
        if isinstance(attempts, list):
            for attempt in reversed(attempts):
                if not isinstance(attempt, dict):
                    continue
                for key in ("verify_checks", "verify_report", "verify", "checks"):
                    checks = _checks_from_verify_value(attempt.get(key))
                    if checks:
                        return all(_check_ok(check) for check in checks)
    return bool_from_sources(sources, "verify_passed")


_REVIEW_PASS = {"PASS", "PASSED", "APPROVE", "APPROVED", "OK", "SUCCESS"}
_REVIEW_FAIL = {"FAIL", "FAILED", "REJECT", "REJECTED", "PENDING"}


def review_passed_from_sources(sources: list[dict[str, Any]]) -> bool | None:
    """Review PASS по явным полям источников; иные слова — unknown."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        if "review_passed" in source:
            value = bool_or_none(source["review_passed"])
            if value is not None:
                return value
        for key in ("review", "review_verdict", "verdict"):
            if key not in source:
                continue
            word = str_or_none(source[key])
            if word is None:
                continue
            upper = word.upper()
            if upper in _REVIEW_PASS:
                return True
            if upper in _REVIEW_FAIL:
                return False
    return None


_PR_URL_RE = re.compile(r"/pull/(\d+)(?:[/?#].*)?$")


def _safe_pr_number(digits: str) -> int | None:
    """Номер PR из цифр URL: >4300 цифр — не число PR, а unknown."""
    try:
        number = int(digits)
    except ValueError:
        return None
    return number if number > 0 else None


def pr_from_sources(
    sources: list[dict[str, Any]],
) -> tuple[int | None, bool | None]:
    """(номер PR, существует ли PR): (None, None) — неизвестно нигде."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("pr", "pr_number"):
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, bool):
                return None, value
            if isinstance(value, dict):
                value = value.get("number")
            number = int_or_none(value)
            if number is not None:
                return (number if number > 0 else None), number > 0
            url_text = str_or_none(value)
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    number = _safe_pr_number(match.group(1))
                    if number is not None:
                        return number, True
        for key in ("pr_url", "pull_url", "url"):
            url_text = str_or_none(source.get(key))
            if url_text:
                match = _PR_URL_RE.search(url_text)
                if match:
                    number = _safe_pr_number(match.group(1))
                    if number is not None:
                        return number, True
    return None, None


def _and3(*components: bool | None) -> bool | None:
    """Трёхзначное И: False гасит всё, True требует всех компонентов."""
    result: bool | None = True
    for component in components:
        if component is False:
            return False
        if component is None:
            result = None
    return result


def compute_valid_pr(
    *,
    pr_exists: bool | None,
    patch_size: int | None,
    patch_files: list[str] | None,
    status: Any,
    review_passed: bool | None,
) -> bool | None:
    """valid_pr по определению #208; None — хотя бы один компонент неизвестен
    и ни один не False."""
    # Явный список файлов решает сам: пустой список — это False, даже если
    # рядом лежит противоречивый patch_size > 0 (fail-closed, не fail-open).
    if patch_files is not None:
        patch_component: bool | None = bool(patch_files)
    elif patch_size is not None:
        patch_component = patch_size > 0
    else:
        patch_component = None
    status_component: bool | None
    if status is None:
        status_component = None
    else:
        status_component = str(status).strip().lower() == "success"
    return _and3(pr_exists, patch_component, status_component, review_passed)


def regression_from(patch_files: list[str] | None,
                    scope_files: list[str] | None) -> list[str] | None:
    """Файлы патча вне scope; нужен и scope, и список файлов, иначе None.

    Scope-паттерны понимают каталог с завершающим `/` (префикс) и fnmatch-glob
    (`src/**`, `*.md`); точное имя файла остаётся точным совпадением.
    """
    if patch_files is None or scope_files is None:
        return None

    def normalize_path(path: str) -> str | None:
        """Лексически нормализованный относительный путь; выход за корень
        или абсолютный путь — None (запрещены, а не «в scope»)."""
        normalized = posixpath.normpath(path)
        if (
            normalized in ("", ".", "..")
            or normalized.startswith("/")
            or normalized.startswith("../")
        ):
            return None
        return normalized

    def normalize_pattern(pattern: str) -> str | None:
        normalized = posixpath.normpath(pattern)
        if (
            normalized in ("", "..")
            or normalized.startswith("/")
            or normalized.startswith("../")
        ):
            return None
        return normalized

    def allowed(path: str) -> bool:
        normalized = normalize_path(path)
        if normalized is None:
            return False
        for pattern in scope_files:
            norm_pattern = normalize_pattern(pattern)
            if norm_pattern is None:
                continue
            if pattern.endswith("/"):
                if normalized.startswith(norm_pattern.rstrip("/") + "/"):
                    return True
                continue
            if fnmatch.fnmatchcase(normalized, norm_pattern):
                return True
        return False

    return sorted({path for path in patch_files if not allowed(path)})


_ENTRY_KEYS = (
    "pr", "pr_number", "pr_url", "valid_pr", "verify_passed", "merge_sha",
    "merge_commit_sha", "merged", "review", "review_passed", "patch_size",
    "patch_files", "files", "scope_files", "retries", "retry_reason", "seed",
)


def _entry_from_loaded(data: Any, run_name: str) -> dict[str, Any]:
    """Запись прогона из загруженного ab_report/dry_run_prs JSON любой формы."""
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and str(item.get("run") or "") == run_name:
                return item
        if len(data) == 1 and isinstance(data[0], dict):
            return data[0]
        return {}
    if isinstance(data, dict):
        rows = data.get("rows")
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and str(row.get("run") or "") == run_name:
                    return row
            return {}
        candidate = data.get(run_name)
        if isinstance(candidate, dict):
            return candidate
        if str(data.get("run") or run_name) == run_name and any(
            key in data for key in _ENTRY_KEYS
        ):
            return data
    return {}


def load_dry_run_entries(artifact_dir: Path) -> dict[str, dict[str, Any]]:
    """Общий dry_run_prs.json в каталоге артефактов.

    Формы: run -> запись или список записей с полем `run`.
    """
    for candidate in (artifact_dir / "dry_run_prs.json",):
        if not candidate.is_file():
            continue
        data = load_json_any(candidate)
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
                if isinstance(item, dict) and str_or_none(item.get("run")):
                    entries[str(item["run"])] = item
        return entries
    return {}
