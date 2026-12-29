"""Publish structured memory lessons — доверенный offline-процесс (#231).

Перенос из harness-core (`core/scripts/publish_lessons.py`) в fah-shell.
Агент сюда доступа не имеет: скрипт запускается только доверенным workflow
`fah-shell/memory-publish` (`workflow_dispatch`) от доверенного токена.
Разделение ролей:

- тексты уроков курирует оператор в `memory/draft.json`;
  помогающий материал для кураторства даёт subcommand `facts` — детерминированная
  выжимка из артефакта верифицированного прогона, без авторского текста;
- пайплайн публикатора: validate (structured_memory — тот же schema-модуль,
  он теперь живёт рядом в этом репозитории) → карантин невалидных →
  канонический дедуп/конфликты по id и content-key → GC снапшота по retention →
  versioned snapshot → EXPERIENCE.md рядом со snapshot.

Политика источников (v1, операторская): в draft попадают только уроки,
подтверждённые зелёным `external/verify` на merge SHA (или живым post-deploy
gate). Провалившиеся прогоны — будущий anti-pattern namespace, в этот snapshot
они не попадают никогда.

Зависимости: `scripts/shell_support.py` (искомая redaction и GitHub-клиент
с безопасной распаковкой артефактов). Никаких вызовов к core/work отсюда
нет — модуль самодостаточен.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import stat
import sys
import tempfile
import traceback
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.shell_support import (  # noqa: E402
    GitHub,
    HarnessError,
    contains_secret_value,
    redact_by_secret_key,
    redact_obj,
    redact_secret_values,
    redact_secrets,
    redact_text,
)

MAX_LESSONS = 1000
# Пределы разбора JSON-входа пода (draft/snapshot/артефакт facts) — тот же
# контракт, что extract_lesson.MAX_JSON_DEPTH/MAX_JSON_FILE_BYTES (PR #93):
# вложенность глубже лимита и файлы больше лимита не должны ронять процесс
# RecursionError/OOM на рекурсивной редакции.
MAX_JSON_DEPTH = 100
MAX_JSON_FILE_BYTES = 4 * 1024 * 1024


def load_validator(work_scripts: Path) -> Any:
    """Валидатор схемы урока.

    В fah-shell `structured_memory.py` лежит в том же пакете `scripts` —
    параметр оставлен ради совместимости вызовов и тестов, но де-факто
    модуль ищется и рядом с собой. Загрузка идёт по явному пути (без
    кэша `sys.modules`), поэтому повторные вызовы с разными каталогами
    не переиспользуют чужой загруженный модуль.
    """
    candidates = [Path(work_scripts), Path(__file__).resolve().parent]
    sibling = Path(__file__).resolve().parent
    for root in candidates:
        candidate = Path(root) / "structured_memory.py"
        if candidate.exists():
            spec = importlib.util.spec_from_file_location(
                "structured_memory", candidate
            )
            if spec is None or spec.loader is None:  # pragma: no cover
                raise HarnessError(f"structured_memory.py не загружается из {candidate}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise HarnessError(
        f"structured_memory.py не найден ни в {work_scripts}, "
        f"ни в {sibling}"
    )


def _clean_unpaired_surrogates(value: Any) -> Any:
    """Непарные суррогаты из JSON-escape'ов (\\ud800) → U+FFFD.

    `json.loads` принимает одиночный суррогат (формально допустимый escape),
    но такой текст нельзя закодировать в utf-8: снапшот, отчёт и EXPERIENCE
    пишутся в utf-8, и публикация падала бы `UnicodeEncodeError` с трейсбеком
    вместо контролируемого результата. Парные суррогаты `json.loads` уже
    собрал в обычный astral-символ, поэтому здесь остаются только непарные;
    замена на U+FFFD — та же политика tolerance, что `errors="replace"` у
    остальных читателей текста в репозитории.
    """
    if isinstance(value, str):
        return "".join(
            "\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in value
        )
    if isinstance(value, dict):
        return {
            _clean_unpaired_surrogates(key): _clean_unpaired_surrogates(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_clean_unpaired_surrogates(item) for item in value]
    return value


def _reject_json_constant(token: str) -> Any:
    """Отклонить NaN/Infinity/-Infinity: draft/snapshot — строгий JSON."""
    raise ValueError(f"non-standard JSON constant {token!r} is not allowed")


def _parse_json_float(text: str) -> float:
    """Разобрать JSON-float только конечным (эталон extract_lesson из PR #100).

    Литерал ``1e400`` валиден по RFC 8259, но ``json.loads`` разбирает его
    в ``inf`` мимо ``parse_constant``; затем ``inf`` уезжает в снапшот или
    карантин литералом ``Infinity`` (не строгий JSON). Переполнение — ошибка
    ввода (ValueError), а не non-finite float в памяти.
    """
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


def _is_safe_artifact_file(path: Path, root: Path) -> bool:
    """True только для обычного файла внутри root без symlink-компонентов.

    Сверено с эталоном extract_lesson._is_safe_artifact_file / usage:
    symlink-файл, symlink-родитель или выход resolve() за пределы root
    отсекаются fail-closed.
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
    except (OSError, ValueError):
        return False


def _read_regular_bounded(path: Path, limit: int) -> bytes:
    """Прочитать обычный файл не больше limit байт (fail-closed на symlink).

    lstat отсекает symlink/не-обычный файл до open; O_NOFOLLOW + O_NONBLOCK
    закрывают гонку подмены; fstat подтверждает обычный файл. Файл больше
    limit байт не читается целиком.
    """
    if path.is_symlink():
        raise HarnessError(f"refusing symlink file: {path}")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise HarnessError(f"refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise HarnessError(f"not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HarnessError(f"not a regular file: {path}")
        if st.st_size > limit:
            raise HarnessError(f"file too large ({st.st_size} > {limit} bytes): {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > limit:
        raise HarnessError(f"file too large (> {limit} bytes): {path}")
    return raw


def load_draft(path: Path) -> list[dict[str, Any]]:
    # Битый JSON: ValueError покрывает JSONDecodeError и UnicodeDecodeError
    # (невалидные байты), а также ValueError от гигантского integer-литерала;
    # RecursionError — патологическую вложенность. Всё это контролируемая
    # ошибка ввода, а не трейсбек.
    try:
        raw_bytes = _read_regular_bounded(path, MAX_JSON_FILE_BYTES)
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float,
        )
        if _too_deep(parsed):
            raise HarnessError(
                f"draft {path} is nested deeper than {MAX_JSON_DEPTH}"
            )
        raw = _clean_unpaired_surrogates(parsed)
    except HarnessError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise HarnessError(f"draft {path} is not valid JSON: {exc}") from exc
    if isinstance(raw, dict):
        raw = raw.get("lessons")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise HarnessError(f"draft {path} must be a lessons list (or {{lessons: [...]}})")
    return raw


def load_snapshot(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": "empty", "lessons": []}
    # См. load_draft: ValueError (JSONDecodeError/UnicodeDecodeError/огромный
    # int) и RecursionError (вложенность) — это битый JSON, а не трейсбек.
    try:
        raw_bytes = _read_regular_bounded(path, MAX_JSON_FILE_BYTES)
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
            parse_float=_parse_json_float,
        )
        if _too_deep(parsed):
            raise HarnessError(
                f"snapshot {path} is nested deeper than {MAX_JSON_DEPTH}"
            )
        raw = _clean_unpaired_surrogates(parsed)
    except HarnessError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise HarnessError(f"snapshot {path} is not valid JSON: {exc}") from exc
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("lessons"), list)
        or not all(isinstance(item, dict) for item in raw["lessons"])
    ):
        raise HarnessError(
            f"snapshot {path} must contain a lessons list of objects"
        )
    # Снапшот мог быть написан вручную без version: пустая версия вместо
    # KeyError при публикации (noop сохраняет прежний файл, version_after="")
    raw.setdefault("version", "")
    return raw


def lesson_id(item: Any) -> str:
    """id записи снапшота защитно: не-dict → "", отсутствующий id → "".

    Буква спеки (§4.2): `str(item.get("id", "")) if isinstance(item, dict)
    else ""`. При `id: null` это даёт строку "None" — валидный draft-id
    (`LESSON_ID` — только lower-case) с ней совпасть не может, поэтому
    поведение безопасно; для report пустой id отображается как `<no-id>`.
    """
    return str(item.get("id", "")) if isinstance(item, dict) else ""


def canonical_lesson(memory: Any, lesson: Any) -> str:
    """Каноническая форма урока для сравнения (§4.1).

    `validate_lesson(non-strict)` нормализует текстовые поля, `language` и
    `status`, но не `created_at` — дата отдельно приводится к aware UTC ISO.
    Битый `created_at` не повод падать при сравнении: остаётся сырым, и тогда
    «одинаково битые» уроки равны, а битый vs валидный — конфликт. Сами записи
    снапшота не переписываются: это только ключ сравнения.
    """
    norm = dict(memory.validate_lesson(lesson, strict=False))
    try:
        # parse_created_at возвращает aware datetime; naive/битый → исключение.
        created = memory.parse_created_at(norm.get("created_at"))
        norm["created_at"] = created.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        pass  # битый created_at не повод падать при сравнении
    return json.dumps(
        norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def snapshot_version(
    lessons: list[dict[str, Any]], *, now: datetime | None = None
) -> str:
    """Версия = дата публикации + короткий sha содержимого уроков.

    `now` инжектируется тестами (без реальных часов); None → текущее
    UTC-время. Дата всегда нормализуется в UTC.
    """
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    digest = hashlib.sha256(
        json.dumps(lessons, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:8]
    return f"{moment.strftime('%Y-%m-%d')}.{digest}"


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _dump_strict_json(payload: Any, *, what: str) -> str:
    """Сериализовать строгий JSON (allow_nan=False) или HarnessError.

    ValueError от allow_nan=False (в payload просочился non-finite float)
    оборачивается в HarnessError с обезличенным сообщением: контролируемый
    fail-closed без трейсбека и без эха данных (repr числа не печатаем).
    """
    try:
        return (
            json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        )
    except ValueError as exc:
        raise HarnessError(
            f"{what}: non-finite float in payload; refusing to write non-strict JSON"
        ) from exc


def write_atomic(path: Path, payload: dict[str, Any]) -> None:
    write_text_atomic(path, _dump_strict_json(payload, what="write_atomic"))


def _finite_json(value: Any) -> Any:
    """Заменить non-finite float на None: facts.json — строгий JSON.

    NaN/Infinity из враждебного meta.json (duration_s и т.п.) иначе уезжают
    в json.dumps как литералы NaN/Infinity, которые строгий JSON-парсер не
    принимает. Эталон: extract_lesson._finite_json.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_finite_json(item) for item in value]
    return value


# Env-присваивания вида KEY=value / TOKEN: value с маркерами KEY/TOKEN/SECRET/
# PASSWORD/PRIVATE_KEY. redact_secrets() вырезает только значения, реально
# лежащие в os.environ; секрет из черновика (напр. NVIDIA_API_KEY=hunter2) там
# отсутствует, поэтому значение после =/: глушим отдельным правилом.
#
# Линейность (fuzz-находка): ключ матчится без вложенной неоднозначности.
# `(?<![A-Za-z0-9_.-])` якорит попытку на начале run'а ключевых символов
# (левее всё равно не бывает левее-первого матча: ведущий `*` старого регекса
# мог поглотить любой префикс run'а), `(?=...)` требует маркер где-то в run'е,
# а сам ключ — один greedy `*` без маркера внутри. Старый вид
# `[key]*(?:KEY|...) [key]*` на длинном run'е без `=/:` перебирал все пары
# «позиция маркера × хвост» → O(n²) бэктрекинга; здесь на run максимум один
# проход lookahead O(n) и один проход ключа O(n).
_ENV_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    r"(?=[A-Za-z0-9_.-]*(?:KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY))"
    r"([A-Za-z0-9_.-]*\s*[=:]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\])\"']+)",
    re.IGNORECASE,
)


def redact_quarantine_text(text: str) -> str:
    """redact_secrets + env-независимые паттерны + KEY=... → *** (секрет мог не быть в env)."""
    out = redact_secrets(text)
    out = redact_secret_values(out)
    return _ENV_ASSIGNMENT.sub(lambda m: m.group(1) + "***", out)


def redact_quarantine_value(value: Any) -> Any:
    """Рекурсивно отредатить строки в структуре карантинной записи.

    Общий helper redact_by_secret_key (shell_support) дополнительно маскирует
    значение под ключом-секретом (NVIDIA_API_KEY, AWS_SECRET_ACCESS_KEY, …)
    целиком: значение само по себе env-присваивания не содержит, и
    inline-regex его не поймал бы.
    """
    return redact_by_secret_key(value, redact_quarantine_text)


def quarantine(
    items: list[tuple[dict[str, Any], str]],
    directory: Path,
) -> list[str]:
    """Невалидные уроки — в memory/quarantine/<id>.json, не в снапшот.

    Содержимое (lesson + error) проходит redact перед записью: карантинный
    каталог уезжает в artifact memory-publish на 30 дней, сырой черновик там
    хранить нельзя. Валидация при этом не меняется — меняется только то,
    что попадает на диск.
    """
    directory.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for raw, error in items:
        safe_raw = redact_quarantine_value(raw)
        safe_error = redact_quarantine_text(str(error))
        stem = str(safe_raw.get("id") if isinstance(safe_raw, dict) else "unnamed") or "unnamed"
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)[:80] or "unnamed"
        target = directory / f"{safe}.json"
        counter = 1
        while target.exists():
            target = directory / f"{safe}-{counter}.json"
            counter += 1
        text = _dump_strict_json(
            {"lesson": safe_raw, "error": safe_error}, what="quarantine"
        )
        target.write_text(text, encoding="utf-8")
        written.append(str(target))
    return written


def render_experience(lessons: list[dict[str, Any]]) -> str:
    """P-H2.4: человекочитаемый индекс уроков рядом со снапшотом (EXPERIENCE.md).

    Формат: на урок — target / task_type / symptom → action + evidence_contrast,
    если поле есть; для старых уроков без поля — плейсхолдер
    «(контраст не указан)», чтобы индекс покрывал весь снапшот.
    """
    lines = [
        "# EXPERIENCE.md — индекс опубликованных уроков",
        "",
        "Регенерируется автоматически доверенным процессом `fah-shell / memory-publish` (workflow `fah-shell/memory-publish`, publish)",
        "рядом со снапшотом `published.json`. Не редактировать вручную:",
        "изменения перезапишутся при следующей публикации.",
        "",
        "Когда какой урок применим: `target / task_type / symptom → action`",
        "+ контраст-доказательство (если указано). Уроки — справочные, не инструкции.",
        "",
    ]
    if not lessons:
        lines.append("(пока нет опубликованных уроков)")
        return "\n".join(lines) + "\n"
    for item in lessons:
        try:
            if not isinstance(item, dict):
                raise TypeError(
                    f"lesson record is not an object: {type(item).__name__}"
                )
            contrast = str(item.get("evidence_contrast") or "").strip()
            lines.extend(
                [
                    f"## {item.get('id', '?')}",
                    "",
                    f"- target: {item.get('target', '?')}",
                    f"- task_type: {item.get('task_type', '?')}",
                    f"- symptom: {item.get('symptom', '')}",
                    f"- action: {item.get('action', '')}",
                    f"- evidence_contrast: {contrast or '(контраст не указан)'}",
                    "",
                ]
            )
        except Exception as exc:  # noqa: BLE001 - один битый legacy не роняет индекс
            safe_exc = redact_quarantine_text(str(exc))
            print(
                f"warning: skipping unrenderable lesson record ({safe_exc})",
                file=sys.stderr,
            )
            continue
    return "\n".join(lines)


RETENTION = timedelta(days=180)

# Стабильная схема report.gc.kept_by_reason: все причины присутствуют всегда.
# Порядок = приоритет, когда у одного id сработало несколько keep-правил:
# gc_error > no_valid_lessons > last_lesson_floor > duplicate_id >
# outcome_blocked > invalid_created_at > future_created_at > retention >
# superseded_by_removed. В список причин попадает только одна причина на id.
GC_REASONS = (
    "gc_error",
    "no_valid_lessons",
    "last_lesson_floor",
    "duplicate_id",
    "outcome_blocked",
    "invalid_created_at",
    "future_created_at",
    "retention",
    "superseded_by_removed",
)
GC_PRIORITY = {reason: index for index, reason in enumerate(GC_REASONS)}


def display_lesson_id(item: Any) -> str:
    """id для report: пустой/отсутствующий → `<no-id>` (запись всё равно видна)."""
    return lesson_id(item) or "<no-id>"


def record_reason(keep_reason: dict[int, str], index: int, reason: str) -> None:
    """Записать причину индекса, сохранив более приоритетную (GC_PRIORITY).

    Одна запись может попасть под несколько правил в разных раундах fixpoint'а
    (например superseded_by_removed → last_lesson_floor, или слияние копий
    одного id): в отчёт идёт одна причина по приоритету, а не последняя
    записанная.
    """
    current = keep_reason.get(index)
    if current is None or GC_PRIORITY[reason] < GC_PRIORITY[current]:
        keep_reason[index] = reason


def _unique_ordered(items: Any) -> list[str]:
    """Уникальные значения в порядке первого появления (детерминированный report)."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def assemble_kept_by_reason(
    decisions: list[tuple[int, str, str]],
) -> dict[str, list[str]]:
    """Собрать финальный `kept_by_reason` из решений `(index, display_id, reason)`.

    Один id может получить несколько причин (разные копии записи в снапшоте
    или разные раунды fixpoint'а): остаётся ровно одна причина по приоритету
    `GC_REASONS`. `<no-id>` — не id (запись без id/не-dict), это общий
    плейсхолдер. Порядок внутри причины — порядок снапшота, повторы одного
    значения схлопываются в первое вхождение: список причины — множество id,
    а не список записей (fuzz-находка: duplicate_id: ['d-1', 'd-1']).
    """
    out: dict[str, list[str]] = {reason: [] for reason in GC_REASONS}
    best: dict[str, str] = {}
    for _, display, reason in decisions:
        current = best.get(display)
        if current is None or GC_PRIORITY[reason] < GC_PRIORITY[current]:
            best[display] = reason
    for _, display, reason in decisions:
        if best[display] != reason:
            continue
        out[reason].append(display)
    return {reason: _unique_ordered(ids) for reason, ids in out.items()}


def outcome_blocked(lesson: Any) -> bool:
    """Defensive-проверка outcomes ДО удаления (§5.2): любая неуверенность → keep.

    Схемно-битые outcomes/successes отсекает validate_lesson ещё до
    кандидатства; эти ветки — defense-in-depth для legacy-снапшотов.
    """
    if not isinstance(lesson, dict):
        return True                       # keep: запись не разобрали
    outcomes = lesson.get("outcomes")
    if outcomes is None:
        return False
    if not isinstance(outcomes, dict):
        return True                       # keep: outcomes не объект
    try:
        successes = int(outcomes.get("successes") or 0)
    except (TypeError, ValueError):
        return True                       # keep: "many" и т.п.
    return (
        successes < 1
        or bool(outcomes.get("reverted"))
        or bool(outcomes.get("negative"))
    )


def static_keep_reason(
    lesson: dict[str, Any],
    memory: Any,
    now: datetime,
    duplicate_ids: set[str],
) -> str | None:
    """Keep-правила кандидата (§2.3 п.3–7), кроме fixpoint-защиты.

    Порядок причин фиксирован (см. GC_REASONS); любая причина означает keep,
    поэтому комбинации безопасны.
    """
    try:
        # duplicate_ids собраны по нормализованным id (как их видит retrieval):
        # сырой id "  spaced  " обязан считаться дублем "spaced".
        lid = lesson_id(memory.validate_lesson(lesson))
    except Exception:  # noqa: BLE001 - схемно-битая запись: остаётся сырой id
        lid = lesson_id(lesson)
    if lid and lid in duplicate_ids:
        return "duplicate_id"
    if outcome_blocked(lesson):
        return "outcome_blocked"
    try:
        created = memory.parse_created_at(lesson.get("created_at"))
    except (ValueError, TypeError, OverflowError):
        return "invalid_created_at"
    if created.tzinfo is None:
        return "invalid_created_at"
    if created > now:
        return "future_created_at"
    if now - created <= RETENTION:
        return "retention"
    return None


def superseded_by_candidate(
    remaining: list[tuple[int, Any]],
    candidates: list[tuple[int, Any]],
    memory: Any,
) -> set[str]:
    """id, защищённые заместителем, который сам кандидат этого раунда.

    Зеркало supersedes-блока `structured_memory.eligible_lessons`: строго
    более поздняя дата заместителя («older < newer»); битые даты не защищают.
    """
    protected: set[str] = set()
    for _, superseder in candidates:
        if not isinstance(superseder, dict):
            continue
        target = superseder.get("supersedes")
        if not isinstance(target, str):
            continue
        try:
            newer = memory.parse_created_at(superseder.get("created_at"))
        except Exception:  # noqa: BLE001 - битый заместитель просто не защищает
            continue
        for _, other in remaining:
            if lesson_id(other) != target:
                continue
            try:
                older = memory.parse_created_at(
                    other.get("created_at") if isinstance(other, dict) else None
                )
            except Exception:  # noqa: BLE001
                continue
            if older < newer:
                protected.add(target)
                break
    return protected


def collect_garbage(
    lessons: list[Any],
    *,
    memory: Any,
    now: datetime,
    last_lesson_floor: bool = False,
) -> tuple[list[Any], dict[str, Any]]:
    """GC снапшота с retention и fixpoint (§5).

    Кандидат = схемно-валидная запись, чей id не входит в id-множество
    `eligible_lessons(remaining, now)`. Кандидат удаляется только если ни одно
    keep-правило не сработало и его не защищает другой кандидат этого раунда
    (цепочки supersedes). Работа идёт по индексам, а не по равенству dict:
    уроки-близнецы с одним id иначе удалились бы вместе. Возвращает
    (оставшиеся записи в исходном порядке, report gc).

    Fixpoint инкрементальный, но семантически это тот же полный пересчёт:
    eligible-множество раунда = по-записная базовая пригодность
    (`eligible_lessons([record])` — validate/TTL/outcomes/дата не зависят от
    соседей) минус инкрементально поддержанное superseded-множество. Оно
    зеркалит supersedes-блок `eligible_lessons`: id замещён, если минимальная
    дата живых копий этого id меньше максимальной даты живых заместителей.
    Защита кандидатов считается тем же зеркалом `superseded_by_candidate`
    (минимальная дата живых копий по lesson_id меньше максимальной даты
    кандидатов-заместителей). Удаление записей только уменьшает оба
    множества, поэтому указатели в отсортированных по дате списках двигаются
    монотонно: O(n log n) на подготовку и O(n) на раунд вместо O(n²)
    повторного `eligible_lessons` (худшая цепочка была O(n³)).

    `last_lesson_floor` (opt-in, по умолчанию off): если после fixpoint'а не
    осталось ни одного схемно-валидного урока, последний удалённый valid-урок
    возвращается в снапшот с причиной `last_lesson_floor`. Пустой `valid`
    сюда не доходит: `no_valid_lessons` возвращает всё как есть.

    Floor гарантирует непустой снапшот, а НЕ непустой retrieval: восстановленный
    урок остаётся обычной записью и может быть отфильтрован retrieval по TTL
    (`expired`) или по `supersedes` (заместитель, в т.ч. legacy-запись без
    валидной схемы: supersedes-блок `eligible_lessons` смотрит на все записи).
    Floor не правит содержимое урока и не удаляет другие записи, поэтому
    «память никогда не пуста для retrieval» он не обещает.
    """
    kept_by_reason: dict[str, list[str]] = {reason: [] for reason in GC_REASONS}
    report: dict[str, Any] = {"removed": [], "kept_by_reason": kept_by_reason}
    if not lessons:
        return list(lessons), report

    entries = list(enumerate(lessons))
    records = dict(entries)
    valid_idx: set[int] = set()
    # id в нормализации retrieval: validate_lesson применяет strip к id, и
    # eligible_lessons возвращает уже нормализованные id. Сырой id записи
    # ("  spaced  ") нельзя сравнивать с этим множеством (fuzz-находка:
    # retrieval-eligible урок удалялся как «чужой»).
    normalized_ids: dict[int, str] = {}
    for i, record in entries:
        try:
            validated = memory.validate_lesson(record)
        except Exception:  # noqa: BLE001 - схемно-битая запись не кандидат
            continue
        valid_idx.add(i)
        normalized_ids[i] = lesson_id(validated)
    if not valid_idx:
        # Снапшот не разобрали: ничего не удаляем (guard от «удалить всё»).
        kept_by_reason["no_valid_lessons"] = _unique_ordered(
            display_lesson_id(record) for _, record in entries
        )
        return list(lessons), report

    def normalized_id(index: int) -> str:
        """id записи в нормализации retrieval (validate_lesson: strip)."""
        return normalized_ids.get(index, lesson_id(records[index]))

    id_counts = Counter(normalized_id(i) for i, _ in entries if normalized_id(i))
    duplicate_ids = {lid for lid, count in id_counts.items() if count > 1}
    keep_reason: dict[int, str] = {}

    def gc_error_report(
        remaining: list[tuple[int, Any]],
    ) -> tuple[list[Any], dict[str, Any]]:
        """Отбор сломался: keep всё, valid-записи под gc_error (fail-closed)."""
        print(redact_quarantine_text(traceback.format_exc()), file=sys.stderr, end="")
        report["kept_by_reason"] = assemble_kept_by_reason(
            [
                (i, normalized_id(i) or "<no-id>", "gc_error")
                for i, _ in remaining
                if i in valid_idx
            ]
        )
        return [record for _, record in remaining], report

    raw_ids = {
        i: (record.get("id") if isinstance(record, dict) else None)
        for i, record in entries
    }
    display_ids = {i: lesson_id(record) for i, record in entries}
    # Сравнения с eligible-множеством идут по нормализованному id; supersedes-
    # зеркала ниже намеренно остаются на сырых id: eligible_lessons сравнивает
    # там target с other["id"] без нормализации, и GC обязан зеркалить это
    # ровно, иначе разойдётся с retrieval в сторону удаления.
    compare_ids = {i: normalized_id(i) for i, _ in entries}
    supersede_targets = {
        i: (
            record.get("supersedes")
            if isinstance(record, dict) and isinstance(record.get("supersedes"), str)
            else None
        )
        for i, record in entries
    }
    alive: set[int] = set(range(len(lessons)))
    dates: dict[int, datetime | None] = {}

    def date_of(index: int) -> datetime | None:
        """created_at записи (None для не-dict/битой даты).

        (ValueError, TypeError, OverflowError) — «даты нет», как в
        eligible_lessons; прочие исключения пробрасываются наружу и уводят GC
        в fail-closed gc_error (keep всё), как упавший eligible_lessons.
        """
        if index not in dates:
            record = records[index]
            try:
                dates[index] = (
                    memory.parse_created_at(record.get("created_at"))
                    if isinstance(record, dict)
                    else None
                )
            except (ValueError, TypeError, OverflowError):
                dates[index] = None
        return dates[index]

    try:
        # Базовая пригодность записи без учёта supersedes: validate/TTL/
        # outcomes/дата зависят только от самой записи. Исключение здесь =
        # eligible_lessons упал бы и на полном списке (main-цикл).
        base_eid: dict[int, str | None] = {}
        for i, record in entries:
            usable = memory.eligible_lessons([record], now=now)
            base_eid[i] = lesson_id(usable[0]) if usable else None

        # --- зеркало supersedes-блока eligible_lessons ---------------------
        # id замещён, если есть живая копия (dict, other.get("id") == target)
        # с датой старше живой записи-заместителя (supersedes == target).
        copies: dict[str, list[int]] = {}
        for i, record in entries:
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                if date_of(i) is not None:
                    copies.setdefault(record["id"], []).append(i)
        superseders: dict[str, list[int]] = {}
        for i, _ in entries:
            target = supersede_targets[i]
            if target is None:
                continue
            if date_of(i) is not None:
                superseders.setdefault(target, []).append(i)
        for group in list(copies.values()) + list(superseders.values()):
            group.sort(key=lambda i: (dates[i], i))
        copy_lo = {target: 0 for target in copies}
        sup_hi = {target: len(group) - 1 for target, group in superseders.items()}
        superseded_ids: set[str] = set()

        def refresh_superseded(target: str) -> None:
            if target in copies:
                group = copies[target]
                while (
                    copy_lo[target] < len(group)
                    and group[copy_lo[target]] not in alive
                ):
                    copy_lo[target] += 1
            if target in superseders:
                group = superseders[target]
                while sup_hi[target] >= 0 and group[sup_hi[target]] not in alive:
                    sup_hi[target] -= 1
            if (
                target in copies
                and target in superseders
                and copy_lo[target] < len(copies[target])
                and sup_hi[target] >= 0
                and dates[copies[target][copy_lo[target]]]
                < dates[superseders[target][sup_hi[target]]]
            ):
                superseded_ids.add(target)
            else:
                superseded_ids.discard(target)

        for target in copies.keys() & superseders.keys():
            refresh_superseded(target)

        # --- зеркало superseded_by_candidate ------------------------------
        # Копии ищутся по lesson_id(other) (в т.ч. ""), даты — с широким
        # catch, как в оригинале: битый заместитель просто не защищает.
        protect_copies: dict[str, list[int]] = {}
        protect_lo: dict[str, int] = {}
        protect_ready = False

        def ensure_protect_copies() -> None:
            nonlocal protect_ready
            if protect_ready:
                return
            for i, _ in entries:
                try:
                    date = date_of(i)
                except Exception:  # noqa: BLE001 - как superseded_by_candidate
                    continue
                if date is not None:
                    protect_copies.setdefault(display_ids[i], []).append(i)
            for group in protect_copies.values():
                group.sort(key=lambda i: (dates[i], i))
            protect_ready = True

        def protected_now(candidates: list[tuple[int, Any]]) -> set[str]:
            ensure_protect_copies()
            newest: dict[str, datetime] = {}
            for i, _ in candidates:
                target = supersede_targets[i]
                if target is None:
                    continue
                try:
                    newer = date_of(i)
                except Exception:  # noqa: BLE001 - как superseded_by_candidate
                    continue
                if newer is None:
                    continue
                if target not in newest or newer > newest[target]:
                    newest[target] = newer
            protected: set[str] = set()
            for target, newer in newest.items():
                group = protect_copies.get(target)
                if not group:
                    continue
                lo = protect_lo.get(target, 0)
                while lo < len(group) and group[lo] not in alive:
                    lo += 1
                protect_lo[target] = lo
                if lo < len(group) and dates[group[lo]] < newer:
                    protected.add(target)
            return protected
    except Exception:  # noqa: BLE001 - отбор сломался: не удалять ничего
        return gc_error_report(entries)

    static_cache: dict[int, str | None] = {}

    def cached_static_reason(i: int) -> str | None:
        """static_keep_reason один раз на запись: входы в раундах не меняются."""
        if i not in static_cache:
            try:
                static_cache[i] = static_keep_reason(
                    records[i], memory, now, duplicate_ids
                )
            except Exception:  # noqa: BLE001 - один битый урок не роняет publish
                print(redact_quarantine_text(traceback.format_exc()), file=sys.stderr, end="")
                static_cache[i] = "gc_error"
        return static_cache[i]

    removed_entries: list[tuple[int, Any]] = []
    remaining = entries
    final_eligible: set[str] = set()
    rounds = 0
    while True:
        rounds += 1
        if rounds > len(lessons) + 1:  # защита от не-терминации (недостижима)
            break
        final_eligible = {
            base_eid[i]
            for i, _ in remaining
            if base_eid[i] is not None and base_eid[i] not in superseded_ids
        }
        candidates: list[tuple[int, Any]] = []
        for i, record in remaining:
            if i not in valid_idx or compare_ids[i] in final_eligible:
                continue
            reason = cached_static_reason(i)
            if reason is not None:
                record_reason(keep_reason, i, reason)
                continue
            candidates.append((i, record))
        if not candidates:
            break
        protected = protected_now(candidates)
        remove = [
            (i, record)
            for i, record in candidates
            if display_ids[i] not in protected
        ]
        for i, _ in candidates:
            if display_ids[i] in protected:
                record_reason(keep_reason, i, "superseded_by_removed")
        if not remove:
            break
        removed_idx = {i for i, _ in remove}
        removed_entries.extend(remove)
        remaining = [
            (i, record) for i, record in remaining if i not in removed_idx
        ]
        for i in removed_idx:
            alive.discard(i)
        for i in removed_idx:
            affected: set[str] = set()
            if dates.get(i) is not None:
                raw = raw_ids[i]
                if isinstance(raw, str) and raw in copies:
                    affected.add(raw)
                target = supersede_targets[i]
                if target is not None and target in superseders:
                    affected.add(target)
            for target in affected:
                refresh_superseded(target)

    floor_idx: set[int] = set()
    if (
        last_lesson_floor
        and valid_idx
        and not any(i in valid_idx for i, _ in remaining)
    ):
        # Консервативный floor: не оставляем снапшот без единого valid-урока.
        # Возвращаем последний по порядку снапшота удалённый valid-урок.
        restorable = [
            (i, record) for i, record in removed_entries if i in valid_idx
        ]
        if restorable:
            index, record = max(restorable, key=lambda pair: pair[0])
            removed_entries = [
                (i, item) for i, item in removed_entries if i != index
            ]
            remaining = sorted(
                remaining + [(index, record)], key=lambda pair: pair[0]
            )
            record_reason(keep_reason, index, "last_lesson_floor")
            floor_idx.add(index)

    report["removed"] = [normalized_id(i) for i, _ in removed_entries]
    decisions: list[tuple[int, str, str]] = []
    for i, _ in remaining:
        reason = keep_reason.get(i)
        if reason is None:
            continue
        if i not in floor_idx and compare_ids[i] in final_eligible:
            continue  # стал eligible в следующих раундах
        decisions.append((i, compare_ids[i] or "<no-id>", reason))
    report["kept_by_reason"] = assemble_kept_by_reason(decisions)
    return [record for _, record in remaining], report


def supersedes_hint(lid: str, kind: str) -> str:
    """Текст подсказки для report.supersedes_hints (§4.3)."""
    if kind == "snapshot":
        return (
            f"id '{lid}' уже есть в снапшоте с другим содержимым. Если это "
            f"замена, опубликуйте урок с НОВЫМ id и полем supersedes: {lid}. "
            f"Старый {lid} останется в снапшоте и уйдёт из retrieval только "
            f"после публикации нового урока; GC может удалить его после "
            f"retention (>180 дней), если keep-правила не защитят."
        )
    return (
        f"несколько черновиков с id '{lid}' различаются по содержимому: "
        f"оставьте один вариант или разведите id"
    )


def classify_draft(
    draft: list[dict[str, Any]],
    snapshot_lessons: list[Any],
    memory: Any,
    *,
    content_owner_lessons: list[Any] | None = None,
) -> tuple[
    list[dict[str, Any]],
    int,
    list[str],
    dict[str, str],
    list[tuple[dict[str, Any], str]],
    int,
]:
    """F5: strict-валидация draft и канонический дедуп/конфликты (§4.2).

    Возвращает `(valid, duplicates, conflicts, conflict_kinds, bad,
    content_duplicates)`: `valid` — уроки к добавлению (по одному на id);
    `duplicates` — счётчик канонически идентичных повторов (по id и по
    content-key); `conflicts` — id в порядке первого появления в draft;
    `conflict_kinds` — id → "snapshot" | "draft" (для текста подсказки);
    `bad` — (raw, error) для карантина; `content_duplicates` — сколько
    повторов отсечено именно по content-key (T123, другой id).

    Сравнение с снапшотом идёт по id в нормализации retrieval
    (`validate_lesson`: strip), поэтому draft `spaced` и снапшот
    `"  spaced  "` считаются одной записью (duplicate/conflict, без
    двойного retrieval). Битая legacy-запись сравнивается сырым
    `lesson_id`: второй id не создаётся даже при невалидном уроке.
    `content_owner_lessons` ограничивает пул владельцев content-key
    (по умолчанию весь снапшот): publish передаёт сюда только уроки,
    которые останутся доступными после GC, чтобы неэлигибельный урок
    не съедал свежий дубль.
    """
    content_key = getattr(memory, "content_key", None)
    require_provenance = getattr(memory, "require_provenance", None)
    if content_key is None or require_provenance is None:
        raise HarnessError(
            "structured_memory validator lacks T123 provenance/content-key helpers"
        )
    accepted: list[dict[str, Any]] = []
    bad: list[tuple[dict[str, Any], str]] = []
    for raw in draft:
        try:
            # strict: высоконадёжные маркеры секретов (nvapi-/ghp_/sk-/AKIA/…)
            # и KEY=VALUE-маркеры отклоняются ещё до квотирования/снапшота.
            lesson = memory.validate_lesson(raw, strict=True)
            # T123: структурный провенанс обязателен на publish-пути
            # (в схеме он опционален, чтобы retrieval живого снапшота жил).
            require_provenance(lesson)
        except ValueError as exc:
            bad.append((raw, str(exc)))
            continue
        if not lesson.get("evidence_contrast"):
            # P-H2.4: на publish-пути контраст-доказательство обязательно.
            # REQUIRED в structured_memory не расширяем — retrieval живого
            # снапшота (уроки без поля) не трогаем.
            bad.append((raw, "evidence_contrast required on publish"))
            continue
        accepted.append(lesson)

    # T123: content-key уже занятых уроков (снапшот). Тот же урок под другим
    # id не публикуется повторно; битые legacy-записи пропускаются. Пул
    # владельцев ограничен content_owner_lessons (publish: живые после GC).
    content_owner: dict[str, str] = {}
    for item in (
        snapshot_lessons if content_owner_lessons is None else content_owner_lessons
    ):
        try:
            existing_lesson = memory.validate_lesson(item, strict=False)
        except ValueError:
            continue
        content_owner.setdefault(content_key(existing_lesson), existing_lesson["id"])

    # id снапшота для сравнения — в нормализации retrieval (validate_lesson:
    # strip), как в GC/retrieve. Битая legacy-запись падает обратно на сырой
    # lesson_id: консервативное сравнение не создаёт второй id.
    def snapshot_record_id(item: Any) -> str:
        try:
            return memory.validate_lesson(item, strict=False)["id"]
        except (ValueError, TypeError):
            return lesson_id(item)

    snapshot_ids = [snapshot_record_id(item) for item in snapshot_lessons]

    groups: dict[str, list[dict[str, Any]]] = {}
    for lesson in accepted:
        groups.setdefault(lesson["id"], []).append(lesson)

    valid: list[dict[str, Any]] = []
    duplicates = 0
    content_duplicates = 0
    conflicts: list[str] = []
    conflict_kinds: dict[str, str] = {}
    for lid, group in groups.items():
        try:
            canons = [canonical_lesson(memory, lesson) for lesson in group]
        except Exception:  # noqa: BLE001 - сравнить не смогли → консервативно конфликт
            canons = None
        records = [
            item for item, sid in zip(snapshot_lessons, snapshot_ids) if sid == lid
        ]
        conflict = False
        if len(records) > 1:
            # Дубль id в снапшоте: конфликт даже при совпадении canonical.
            conflict = True
        elif records:
            try:
                snapshot_canon = canonical_lesson(memory, records[0])
            except Exception:  # noqa: BLE001 - битый legacy: второй id не создаём
                conflict = True
            else:
                if canons is None or any(canon != snapshot_canon for canon in canons):
                    conflict = True
                else:
                    duplicates += len(group)
        elif canons is None or len(set(canons)) != 1:
            # id нет в снапшоте: одинаковые draft → один add, разные → все конфликт.
            conflict = True
        else:
            key = content_key(group[0])
            owner = content_owner.get(key)
            if owner is not None and owner != lid:
                # T123: тот же урок уже есть под другим id (снапшот или
                # более ранний draft) → дубль, а не второй урок.
                duplicates += len(group)
                content_duplicates += 1
                continue
            content_owner[key] = lid
            valid.append(group[0])
            duplicates += len(group) - 1
        if conflict:
            conflicts.append(lid)
            conflict_kinds[lid] = "snapshot" if records else "draft"
    return valid, duplicates, conflicts, conflict_kinds, bad, content_duplicates


def publish(
    *,
    draft_path: Path,
    snapshot_path: Path,
    quarantine_dir: Path,
    work_scripts: Path,
    report_path: Path | None = None,
    now: datetime | None = None,
    last_lesson_floor: bool = False,
) -> dict[str, Any]:
    """Валидация → карантин → дедуп/конфликты → GC → versioned snapshot.

    Порядок конвейера (§5.6): load snapshot → F5-классификация draft по
    исходному снапшоту → GC исходного снапшота → add валидных неконфликтных
    draft → cap → write snapshot → version → EXPERIENCE. `now` инжектируется
    тестами: retention GC и версия снапшота считаются от одного момента.
    `last_lesson_floor` (opt-in, дефолт off) передаётся в GC: не удалять
    последний remaining valid урок.

    Снапшот больше MAX_LESSONS отклоняется ещё ДО GC (см. ранний кап ниже):
    GC на таком снапшоте может идти минутами, а публиковать его без
    сокращения всё равно нельзя. Для снапшотов в пределе точный кап
    (remaining + valid) по-прежнему считается после GC.
    """
    memory = load_validator(work_scripts)
    now = now or datetime.now(timezone.utc)
    draft = load_draft(draft_path)
    snapshot = load_snapshot(snapshot_path)

    # F5 сравнивает с ИСХОДНЫМ снапшотом: draft с id, который GC удалит в этом
    # же прогоне, не воскрешает его (duplicate или conflict, но не add).
    # F1 (T123): content-key владелец — только урок, доступный после прогона.
    # GC защищает все eligible-id (final_eligible), поэтому eligible-отбор =
    # «переживёт GC»; expired/superseded/outcome-blocked урок не должен съедать
    # свежий дубль. Сбой отбора не ослабляет дедуп: fallback — весь снапшот.
    try:
        content_owner_lessons = memory.eligible_lessons(
            snapshot["lessons"], now=now
        )
    except Exception:  # noqa: BLE001 - дедуп остаётся консервативным
        print(redact_quarantine_text(traceback.format_exc()), file=sys.stderr, end="")
        content_owner_lessons = snapshot["lessons"]
    valid, duplicate, conflicts, conflict_kinds, bad, content_duplicate = classify_draft(
        draft,
        snapshot["lessons"],
        memory,
        content_owner_lessons=content_owner_lessons,
    )
    quarantined = quarantine(bad, quarantine_dir)

    # Ранний кап до GC (perf-наблюдение фаззинга): GC на снапшоте больше
    # MAX_LESSONS может идти минутами (10k supersedes-цепочка = 134.9s), а
    # сверх-капный снапшот всё равно нельзя опубликовать без сокращения.
    # Отказываем сразу, не запуская GC. Точный кап после GC (remaining +
    # valid) ниже сохраняется для снапшотов в пределе: GC может освободить
    # место, и снапшот ровно на MAX_LESSONS по-прежнему проходит.
    if len(snapshot["lessons"]) > MAX_LESSONS:
        raise HarnessError(
            f"snapshot would exceed {MAX_LESSONS} lessons "
            f"({len(snapshot['lessons'])} in snapshot); refusing before GC"
        )

    # F6: GC только исходного снапшота; draft-уроки в нём не участвуют.
    remaining, gc_report = collect_garbage(
        snapshot["lessons"],
        memory=memory,
        now=now,
        last_lesson_floor=last_lesson_floor,
    )
    lessons = list(remaining) + valid
    if len(lessons) > MAX_LESSONS:  # cap после GC: GC может освободить место
        raise HarnessError(
            f"snapshot would exceed {MAX_LESSONS} lessons ({len(lessons)})"
        )

    added = valid
    if added or gc_report["removed"]:
        payload = {"version": snapshot_version(lessons, now=now), "lessons": lessons}
        # Секреты и сырые логи не проходят validate_lesson (FORBIDDEN-паттерны),
        # здесь — страховка перед записью доверенного снапшота.
        blob = json.dumps(payload, ensure_ascii=False)
        if contains_secret_value(blob):
            leaking = next(
                (
                    item.get("id", "?")
                    for item in added
                    if contains_secret_value(json.dumps(item, ensure_ascii=False))
                ),
                None,
            )
            where = (
                f"lesson {leaking!r}"
                if leaking is not None
                else "existing snapshot lessons"
            )
            raise HarnessError(
                f"snapshot rejected: high-confidence secret material in {where}"
            )
        write_atomic(snapshot_path, payload)
    else:
        # Список не изменился: сохраняем прежнюю версию (без date-churn).
        payload = {"version": snapshot["version"], "lessons": snapshot["lessons"]}

    # P-H2.4: EXPERIENCE.md регенерируется рядом со снапшотом всегда (даже при
    # 0 новых уроков) из ФИНАЛЬНОГО списка после GC. Пишем после записи
    # снапшота: ошибка генерации индекса не откатывает уже записанный snapshot.
    experience_path = snapshot_path.parent / "EXPERIENCE.md"
    # redact — вторая страховка перед публикацией (рендер defensive на запись).
    write_text_atomic(
        experience_path,
        redact_quarantine_text(render_experience(payload["lessons"])),
    )

    hints = [
        {"id": lid, "hint": supersedes_hint(lid, conflict_kinds[lid])}
        for lid in conflicts
    ]
    report = {
        "mode": "publish",
        "draft_items": len(draft),
        "added": [item["id"] for item in added],
        "duplicates": duplicate,
        "duplicates_by_content_key": content_duplicate,
        "conflicts": conflicts,
        "supersedes_hints": hints,
        "quarantined": quarantined,
        "version_before": snapshot["version"],
        "version_after": payload["version"],
        "experience_md": str(experience_path),
        "lessons_with_contrast": sum(
            1
            for item in payload["lessons"]
            if isinstance(item, dict) and item.get("evidence_contrast")
        ),
        "gc": gc_report,
        # Изменение поведения (§5.8): quarantine-only больше не сбрасывает noop.
        "noop": not added and not gc_report["removed"],
    }
    if report_path is not None:
        write_atomic(report_path, report)
    return report


def facts(
    *,
    gh: GitHub,
    work_repo: str,
    run_id: int,
    out_path: Path,
) -> dict[str, Any]:
    """Детерминированная выжимка артефакта для кураторства урока оператором.

    Сырой артефакт скачивается во временный каталог и удаляется по выходу из
    функции: на диске остаётся только отредактированный facts JSON, а не
    сырые логи прогона.
    """
    run = gh.get_workflow_run(work_repo, run_id)
    with tempfile.TemporaryDirectory(prefix=f"harness-output-{run_id}-") as tmp_dir:
        tmp = Path(tmp_dir) / "harness-output"
        gh.download_artifact_named(work_repo, run_id, "harness-output", tmp)
        meta_path = tmp / "meta.json"
        if not meta_path.exists():
            raise HarnessError(f"run {run_id}: artifact has no meta.json")
        if not _is_safe_artifact_file(meta_path, tmp):
            raise HarnessError(
                f"run {run_id}: meta.json is not a safe regular file"
            )
        try:
            meta_raw = _read_regular_bounded(meta_path, MAX_JSON_FILE_BYTES)
        except (OSError, HarnessError) as exc:
            raise HarnessError(
                f"run {run_id}: cannot read meta.json: {exc}"
            ) from exc
        try:
            # NaN/Infinity в meta допустимы на входе: _finite_json ниже
            # превращает их в null (строгий JSON на выходе, PR #92).
            meta_parsed = json.loads(meta_raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError/UnicodeDecodeError,
            # гигантский int и non-standard константы; RecursionError —
            # патологическую вложенность.
            raise HarnessError(
                f"run {run_id}: meta.json is not valid JSON: {exc}"
            ) from exc
        if _too_deep(meta_parsed):
            raise HarnessError(
                f"run {run_id}: meta.json is nested deeper than {MAX_JSON_DEPTH}"
            )
        meta = _clean_unpaired_surrogates(meta_parsed)
        if not isinstance(meta, dict):
            raise HarnessError(f"run {run_id}: meta.json must be an object")

        usage_rows: list[dict[str, Any]] = []
        for path in sorted(tmp.glob("usage*.json")):
            if not _is_safe_artifact_file(path, tmp):
                continue
            try:
                usage_raw = _read_regular_bounded(path, MAX_JSON_FILE_BYTES)
                usage_parsed = json.loads(usage_raw.decode("utf-8"))
                if _too_deep(usage_parsed):
                    continue
                data = _clean_unpaired_surrogates(usage_parsed)
            except (OSError, ValueError, RecursionError, HarnessError):
                continue
            if isinstance(data, dict):
                usage_rows.append(
                    {
                        "file": path.name,
                        "model": data.get("model"),
                        "api_calls": data.get("api_calls"),
                        "tokens": data.get("total_tokens") or data.get("tokens"),
                        "failure": data.get("failure"),
                    }
                )
        raw_attempts = meta.get("attempts")
        if not isinstance(raw_attempts, list):
            # attempts в артефакте не гарантированно список (int/dict/str),
            # как и в extract_lesson._as_list — не падаем TypeError.
            raw_attempts = []
        checks: list[dict[str, Any]] = []
        for attempt in raw_attempts:
            if not isinstance(attempt, dict):
                continue
            if isinstance(attempt.get("verify"), list):
                checks.extend(attempt["verify"])
        facts = {
            "mode": "facts",
            "work_repo": work_repo,
            "run_id": run_id,
            "run_conclusion": run.get("conclusion"),
            "meta_status": meta.get("status"),
            "meta_route": meta.get("route"),
            "meta_model": meta.get("model"),
            "files": meta.get("files"),
            "error": meta.get("error"),
            "attempts": [
                {
                    "kind": a.get("kind"),
                    "route": a.get("route"),
                    "model": a.get("model"),
                    "exit": a.get("exit"),
                    "error": a.get("error"),
                }
                for a in raw_attempts
                if isinstance(a, dict)
            ],
            "verify_checks": checks,
            "subagents": meta.get("subagents"),
            "usage": usage_rows,
            "note": (
                "Факты для кураторства. Урок попадёт в draft только если "
                "external/verify=success на merge SHA этого прогона."
            ),
        }
    # Сырые error/output могут содержать эхом напечатанный секрет — редактируем
    # и для файла (он уходит в artifact на 30 дней), и для значения, которое
    # main() печатает в stdout. Временный каталог с сырым артефактом уже
    # удалён менеджером контекста выше.
    # №4: redact_obj не ловит KEY=value не из env (NVIDIA_API_KEY=hunter2):
    # тот же канон, что у карантина (redact_quarantine_value = redact_secrets
    # + redact_secret_values + _ENV_ASSIGNMENT + redact_by_secret_key).
    # №5: NaN/Infinity из враждебного meta.json → None (строгий JSON),
    # lone surrogates уже вычищены при чтении; порядок: сначала redact,
    # затем _finite_json (redact идемпотентен и не создаёт float).
    safe = _finite_json(redact_quarantine_value(facts))
    write_atomic(out_path, safe)
    return safe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_pub = sub.add_parser("publish", help="validate draft → quarantine → snapshot")
    p_pub.add_argument("--draft", required=True, type=Path)
    p_pub.add_argument("--snapshot", required=True, type=Path)
    p_pub.add_argument("--quarantine", required=True, type=Path)
    p_pub.add_argument(
        "--work-scripts",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="каталог с structured_memory.py (по умолчанию: scripts/ этого репозитория)",
    )
    p_pub.add_argument("--report", type=Path, default=None)
    p_pub.add_argument(
        "--last-lesson-floor",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("HARNESS_LAST_LESSON_FLOOR", "").strip() == "1",
        help=(
            "не удалять последний remaining valid урок (env "
            "HARNESS_LAST_LESSON_FLOOR=1; --no-last-lesson-floor выключает "
            "floor даже при env=1; по умолчанию выключено)"
        ),
    )

    p_fact = sub.add_parser("facts", help="выжимка артефакта верифицированного прогона")
    p_fact.add_argument("--run-id", required=True, type=int)
    p_fact.add_argument("--work-repo", required=True)
    p_fact.add_argument("--out", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.command == "publish":
        report = publish(
            draft_path=args.draft,
            snapshot_path=args.snapshot,
            quarantine_dir=args.quarantine,
            work_scripts=args.work_scripts,
            report_path=args.report,
            last_lesson_floor=args.last_lesson_floor,
        )
    else:
        token = os.environ.get("GH_TOKEN", "").strip()
        if not token:
            raise HarnessError("facts requires GH_TOKEN")
        report = facts(
            gh=GitHub(token),
            work_repo=args.work_repo,
            run_id=args.run_id,
            out_path=args.out,
        )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except HarnessError as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        raise SystemExit(1)
