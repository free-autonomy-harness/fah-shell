#!/usr/bin/env python3
"""Usage: агрегировать usage*.json прогонов в отчёт по маршрутам и стоимости."""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_support import redact_obj, redact_text  # noqa: E402

# Предел вложенности JSON-входа: парсер json принимает структуры глубже,
# чем выдерживает рекурсивная обработка (str()/json.dumps с indent). Реальные
# usage-файлы вложены на единицы уровней, 100 — с большим запасом.
MAX_JSON_DEPTH = 100

# Предел размера одного usage-файла: реальные артефакты — единицы КБ, 4 МиБ
# с большим запасом. Файл больше лимита пропускается (как битый JSON), а не
# читается целиком: враждебно огромный usage.json не должен съесть память.
MAX_USAGE_FILE_BYTES = 4 * 1024 * 1024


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


def _finite_json(value: Any) -> Any:
    """Заменить non-finite float на None: --json обязан быть строгим JSON.

    NaN/Infinity из враждебного usage-файла (route/model) иначе уезжают в
    json.dumps литералами, которые не парсит строгий JSON.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_json(item) for item in value]
    return value


def load_usage(path: Path) -> dict[str, Any]:
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return {}
        if st.st_size > MAX_USAGE_FILE_BYTES:
            return {}
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_USAGE_FILE_BYTES:
                return {}
            # Чтение ограничено капом (плюс один байт для детекта гонки роста
            # файла после fstat): огромный файл не читается целиком.
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw = fh.read(MAX_USAGE_FILE_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
    except (OSError, ValueError, RecursionError):
        return {}
    if len(raw) > MAX_USAGE_FILE_BYTES:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        # ValueError покрывает json.JSONDecodeError и UnicodeDecodeError;
        # RecursionError — патологически вложенный JSON: файл пропускается,
        # отчёт не падает.
        return {}
    if not isinstance(data, dict) or _too_deep(data):
        # Глубина, которую парсер ещё принял, но последующая рекурсивная
        # обработка (json.dumps в --json) уже нет: файл пропускается.
        return {}
    return data


def _safe_float(value: Any) -> float | None:
    """Число для валидного конечного значения, None для отсутствия или мусора.

    None означает «неизвестно», а не «ноль»: явный 0 остаётся 0.0.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except OverflowError:
            # JSON-число вида 10**400 не приводится к float: это «неизвестно»,
            # а не повод уронить агрегацию.
            return None
    elif isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if math.isfinite(result) else None


def number(value: Any) -> float:
    """Совместимость для внешних потребителей: float или 0.0 для невалидных значений."""
    parsed = _safe_float(value)
    return parsed if parsed is not None else 0.0


def _int_field(data: dict[str, Any], *keys: str) -> int:
    for key in keys:
        parsed = _safe_float(data.get(key))
        if parsed is not None and parsed >= 0:
            return int(parsed)
    return 0


def _cost(data: dict[str, Any]) -> float | None:
    """Стоимость из estimated_cost (приоритет) или estimated_cost_usd.

    Отсутствие обоих полей, отрицательные значения и мусор дают None;
    явный 0 остаётся 0.0 и не подменяется вторым полем.
    """
    for key in ("estimated_cost", "estimated_cost_usd"):
        if key in data:
            parsed = _safe_float(data[key])
            if parsed is not None and parsed >= 0:
                return parsed
    return None


def _is_safe_usage_path(path: Path, root: Path) -> bool:
    """True только для обычного файла внутри root без symlink-компонентов.

    rglob следует symlink-каталогам (на Python 3.12 ``**`` заходит в них),
    а symlink-файл usage.json читается как обычный файл — внешний файл
    утёк бы в отчёт. Поэтому fail-closed: symlink-файл, любой symlink-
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


def aggregate(directory: Path) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    totals: dict[str, Any] = {
        "api_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "estimated_cost_usd": 0.0,
        "cost_unknown_count": 0,
    }
    for path in sorted(directory.rglob("usage*.json")):
        if not _is_safe_usage_path(path, directory):
            continue
        data = load_usage(path)
        if not data:
            continue
        cost = _cost(data)
        row = {
            "file": redact_text(str(path)),
            "route": redact_obj(_finite_json(
                data.get("route") or data.get("model") or path.stem
            )),
            "model": redact_obj(_finite_json(data.get("model"))),
            "api_calls": _int_field(data, "api_calls"),
            "input_tokens": _int_field(data, "input_tokens", "prompt_tokens"),
            "output_tokens": _int_field(data, "output_tokens", "completion_tokens"),
            "estimated_cost_usd": cost,
            "cost_missing": cost is None,
        }
        rows.append(row)
        totals["api_calls"] += row["api_calls"]
        totals["input_tokens"] += row["input_tokens"]
        totals["output_tokens"] += row["output_tokens"]
        if cost is None:
            totals["cost_unknown_count"] += 1
        else:
            totals["estimated_cost_usd"] += cost
    if not math.isfinite(totals["estimated_cost_usd"]):
        # Переполнение суммы (несколько огромных стоимостей): честнее
        # «неизвестно», чем inf в отчёте и Infinity в --json.
        totals["estimated_cost_usd"] = None
    return {"rows": rows, "totals": totals}


def format_cost(value: float | None) -> str:
    """Колонка стоимости: unknown вместо ложного нуля для None/inf/NaN."""
    if value is None or not math.isfinite(value):
        return f"{'unknown':>10}"
    return f"{value:10.4f}"


def _safe_text(text: str) -> str:
    """Текст, безопасный для печати: lone surrogates → \\udXXX escape."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=".", help="каталог с usage*.json")
    parser.add_argument("--json", action="store_true", help="вывести JSON")
    args = parser.parse_args(argv)

    directory = Path(args.dir)
    if not directory.is_dir():
        # Fail-closed, как ab_report/probe_budget: несуществующий каталог
        # или файл вместо каталога — ошибка (2), а не пустой отчёт с rc=0.
        print(f"error: {redact_text(args.dir)} is not a directory",
              file=sys.stderr)
        return 2
    report = aggregate(directory)
    rows = report["rows"]
    totals = report["totals"]
    if args.json:
        try:
            # allow_nan=False: любой пропущенный non-finite лучше поймать здесь
            # чистым rc=1, чем напечатать невалидный для строгого парсера JSON.
            payload = json.dumps(
                report, indent=2, ensure_ascii=False, allow_nan=False
            )
        except (ValueError, RecursionError) as exc:
            print(f"error: cannot serialize usage report: {redact_text(exc)}",
                  file=sys.stderr)
            return 1
        print(_safe_text(payload))
        return 0
    print(f"{'route':28} {'model':40} {'calls':>6} {'in':>10} {'out':>10} {'usd':>10}")
    for row in rows:
        print(_safe_text(
            f"{str(row['route'])[:28]:28} {str(row['model'])[:40]:40} "
            f"{row['api_calls']:6d} {row['input_tokens']:10d} {row['output_tokens']:10d} "
            f"{format_cost(row['estimated_cost_usd'])}"
        ))
    total_cost: float | None = totals["estimated_cost_usd"]
    if rows and totals["cost_unknown_count"] == len(rows):
        total_cost = None
    print(_safe_text(
        f"{'TOTAL':28} {'':40} {totals['api_calls']:6d} "
        f"{totals['input_tokens']:10d} {totals['output_tokens']:10d} "
        f"{format_cost(total_cost)}"
    ))
    if totals["cost_unknown_count"]:
        print(
            f"({totals['cost_unknown_count']} artifact(s) with unknown cost "
            "are not included in the total)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
