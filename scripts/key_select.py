#!/usr/bin/env python3
"""Единый выбор ключа провайдера для fah-shell (multi-key, канон 2026-12-19).

Правила (MULTI_KEY_SUPPORT.md, DYNAMIC_KEY_QUEUES.md):

- NVIDIA: Q1 ``issue`` = base ``NVIDIA_API_KEY`` и нечётные
  ``NVIDIA_API_KEY_1/3/5…``; Q2 ``service`` = чётные ``NVIDIA_API_KEY_2/4/6…``
  (lessons/assembler/bench в этом репо). Пустая очередь никогда не подменяется
  ключом другой очереди.
- SubQ: ``SUBQ_API_KEY`` = ключ 1 (Q4), ``SUBQ_API_KEY_2`` = ключ 2 (Q5), …
  каждый живой ключ = своя очередь на 5 задач (лимит декларативный).
  Очередь-пул выбора: ``subq``. ``SUBQ_API_KEY_1`` не существует (ключ 1 —
  это ``SUBQ_API_KEY``) и трактуется как мусорное имя.
- Обнаружение динамическое: перечисляются ЖИВЫЕ канонические имена с непустым
  значением; мусорные имена (``NVIDIA_API_KEY_X``, ``NVIDIA_API_KEY_02``, …)
  игнорируются; количество ключей нигде не захардкожено.
- Внутри очереди выбор стабилен по discriminator (issue/run):
  ``index = discriminator % len(candidates)``, 0 → первый кандидат.
- Явный alias из ``fah.config.yml`` (только ИМЯ, без значения) приоритетен,
  если он живой; alias обязан принадлежать запрошенной очереди.
- Ёмкость: лимит на ключ декларативен — ``providers.<provider>.limit`` в
  ``fah.config.yml`` (источник истины) или env-override
  ``HARNESS_KEY_LIMIT_<PROVIDER>`` для workflow без файла; НЕ константа кода.
  Слоты = лимит × число живых ключей очереди.
- Обратная совместимость: единственный legacy-ключ ``NVIDIA_API_KEY`` (без
  нумерованных) = прежнее поведение для любой NVIDIA-очереди.

Значения ключей никогда не возвращаются и не печатаются: наружу отдаются
только имена, размер очереди и ёмкость.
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
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "fah.config.yml"
MAX_CONFIG_BYTES = 256 * 1024

PROVIDERS = ("nvidia", "subq")
QUEUE_ISSUE = "issue"      # Q1
QUEUE_SERVICE = "service"  # Q2
QUEUE_SUBQ = "subq"        # Q4, Q5, …: каждый ключ SubQ = своя очередь

_BASE_NAMES = {"nvidia": "NVIDIA_API_KEY", "subq": "SUBQ_API_KEY"}
_KEY_RE = {
    # Каноническое имя: префикс + ASCII-цифры без ведущих нулей. Всё прочее
    # (NVIDIA_API_KEY_X, _02, _2X, …) — мусор и в выбор не попадает.
    "nvidia": re.compile(r"^NVIDIA_API_KEY_([1-9][0-9]*)$"),
    "subq": re.compile(r"^SUBQ_API_KEY_([1-9][0-9]*)$"),
}
# Минимальный канонический номер: у SubQ ключ 1 называется SUBQ_API_KEY,
# поэтому SUBQ_API_KEY_1 не существует и трактуется как мусор везде.
_MIN_INDEX = {"nvidia": 1, "subq": 2}
_LIMIT_ENV = {"nvidia": "HARNESS_KEY_LIMIT_NVIDIA", "subq": "HARNESS_KEY_LIMIT_SUBQ"}


class KeySelectionError(RuntimeError):
    """Ключ очереди не выбран: fail-closed.

    Сообщения содержат только имена, очередь и причину — никогда значения.
    """


def _provider(provider: str) -> str:
    kind = (provider or "").strip().lower()
    if kind not in PROVIDERS:
        raise KeySelectionError(
            f"unknown provider {provider!r}: expected one of {list(PROVIDERS)}"
        )
    return kind


def _live(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def numbered_index(provider: str, name: str) -> int | None:
    """Номер канонического нумерованного ключа или None для прочих имён."""
    kind = _provider(provider)
    match = _KEY_RE[kind].fullmatch(name or "")
    if not match:
        return None
    try:
        index = int(match.group(1))
    except ValueError:
        return None
    return index if index >= _MIN_INDEX[kind] else None


def is_canonical_name(provider: str, name: str) -> bool:
    """База или каноническое нумерованное имя провайдера (без чтения значения)."""
    kind = _provider(provider)
    return name == _BASE_NAMES[kind] or numbered_index(kind, name) is not None


def key_queue(provider: str, name: str) -> str | None:
    """Очередь выбора канонического имени; None для мусорного имени.

    NVIDIA: base/нечётные → Q1 ``issue``, чётные → Q2 ``service``.
    SubQ: любой канонический ключ → пул ``subq`` (Q4, Q5, …).
    """
    kind = _provider(provider)
    if kind == "subq":
        return QUEUE_SUBQ if is_canonical_name(kind, name) else None
    if name == _BASE_NAMES["nvidia"]:
        return QUEUE_ISSUE
    index = numbered_index(kind, name)
    if index is None:
        return None
    return QUEUE_ISSUE if index % 2 == 1 else QUEUE_SERVICE


def live_numbered_keys(
    provider: str, env: Mapping[str, Any] | None = None
) -> dict[int, str]:
    """{номер: имя} живых нумерованных ключей; мусорные имена игнорируются."""
    kind = _provider(provider)
    source = os.environ if env is None else env
    found: dict[int, str] = {}
    for raw_name, raw_value in source.items():
        name = str(raw_name)
        index = numbered_index(kind, name)
        if index is None or not _live(raw_value):
            continue
        found[index] = name
    return found


def _base_live(provider: str, env: Mapping[str, Any]) -> bool:
    return _live(env.get(_BASE_NAMES[provider]))


def queue_key_names(
    provider: str, queue: str, env: Mapping[str, Any] | None = None
) -> list[str]:
    """Имена живых ключей очереди по возрастанию номера (значения не раскрываются).

    NVIDIA ``service`` (Q2): только чётные; ``issue`` (Q1): нечётные, иначе base.
    Пустая Q2 не берёт Q1. Единственный legacy base-ключ (нумерованных нет)
    сохраняет прежнее поведение. SubQ ``subq``: base = ключ 1 (Q4), затем
    ``_2..N`` (Q5, …).
    """
    kind = _provider(provider)
    source = os.environ if env is None else env
    numbered = live_numbered_keys(kind, source)
    if kind == "nvidia":
        if queue == QUEUE_SERVICE:
            even = [numbered[i] for i in sorted(numbered) if i % 2 == 0]
            if even:
                return even
            # Никакого fallback Q2→Q1 при наличии нумерованных ключей; только
            # исторический одиночный ключ = прежнее поведение.
            if _base_live(kind, source) and not numbered:
                return [_BASE_NAMES[kind]]
            return []
        if queue == QUEUE_ISSUE:
            # Q1 = base + нечётные (MULTI_KEY_SUPPORT.md:27): base первым,
            # затем нечётные по возрастанию; наличие нечётных не убирает base.
            names = []
            if _base_live(kind, source):
                names.append(_BASE_NAMES[kind])
            names.extend(numbered[i] for i in sorted(numbered) if i % 2 == 1)
            return names
        raise KeySelectionError(
            f"unknown NVIDIA queue {queue!r}: expected {QUEUE_ISSUE!r} (Q1) "
            f"or {QUEUE_SERVICE!r} (Q2)"
        )
    if queue != QUEUE_SUBQ:
        raise KeySelectionError(
            f"unknown SubQ queue {queue!r}: expected {QUEUE_SUBQ!r} "
            "(Q4 = ключ 1, Q5 = ключ 2, …)"
        )
    names: list[str] = []
    if _base_live(kind, source):
        names.append(_BASE_NAMES[kind])  # ключ 1 = Q4
    for index in sorted(numbered):
        names.append(numbered[index])  # ключ i = очередь Q(3+i): _2 = Q5, …
    return names


# --- A-39: identity репозиториев из fah.config.yml -------------------------
# Карта owner/repos живёт в fah.config.yml каждого репо; здесь — её пин
# (REPO_ANCHOR + хеш), зеркало scripts/common.py в fah-core. Дрейф карты
# или конфига = fail-closed (RepoConfigError), не молчаливое имя.
REPO_ANCHOR = {
    "owner": "free-autonomy-harness",
    "repos": {
        "core": "fah-core",
        "manage": "fah-manage-settings",
        "verify": "fah-verify",
        "work": "fah-work",
        "shell": "fah-shell",
        "docs": "fah-docs",
        "connection": "fah-connection",
        "console": "fah-console",
        "proxy": "fah-proxy",
    },
}
REPO_MAP_SHA256 = (
    "4c3f6fc9ca0d09f0b64d98b0a8904f66f1bed7e7a11831d7bbfb400cf4c2a269"
)
_REPO_ANCHOR_ROLES = frozenset(REPO_ANCHOR["repos"])
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RepoConfigError(KeySelectionError):
    """Карта owner/repos в fah.config.yml разошлась с REPO_ANCHOR-пином."""


def _repo_map_digest(owner: Any, repos: Any) -> str:
    payload = json.dumps(
        {"owner": owner, "repos": repos}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_repo_anchor(anchor: Any = None) -> dict:
    anchor = REPO_ANCHOR if anchor is None else anchor
    if not isinstance(anchor, dict) or set(anchor) != {"owner", "repos"}:
        raise RepoConfigError("REPO_ANCHOR: нужны ровно ключи owner/repos")
    owner, repos = anchor.get("owner"), anchor.get("repos")
    if not isinstance(owner, str) or not _REPO_NAME_RE.match(owner):
        raise RepoConfigError(f"REPO_ANCHOR: битый owner {owner!r}")
    if not isinstance(repos, dict) or set(repos) != _REPO_ANCHOR_ROLES:
        raise RepoConfigError(
            f"REPO_ANCHOR: роли {sorted(repos or {})} != {sorted(_REPO_ANCHOR_ROLES)}"
        )
    for role, name in repos.items():
        if not isinstance(name, str) or not _REPO_NAME_RE.match(name):
            raise RepoConfigError(f"REPO_ANCHOR: битое имя роли {role}={name!r}")
    if len(set(repos.values())) != len(repos):
        raise RepoConfigError("REPO_ANCHOR: дубли канонических имён")
    if _repo_map_digest(owner, repos) != REPO_MAP_SHA256:
        raise RepoConfigError("REPO_ANCHOR: хеш карты не совпал с REPO_MAP_SHA256")
    return anchor


validate_repo_anchor()
_FAH_CONFIG_CACHE: dict | None = None


def load_fah_config(path: str | Path | None = None) -> dict:
    """Прочитать fah.config.yml целиком: нет файла/битый YAML → {}.
    Identity-пути ходят через canonical_repo() (строгая сверка с пином)."""
    global _FAH_CONFIG_CACHE
    if path is None and _FAH_CONFIG_CACHE is not None:
        return _FAH_CONFIG_CACHE
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    data: dict = {}
    try:
        import yaml

        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    if path is None:
        _FAH_CONFIG_CACHE = data
    return data


def canonical_repo(role: str, config: dict | None = None) -> str:
    """Канонический full_name по роли из fah.config.yml (fail-closed)."""
    cfg = load_fah_config() if config is None else config
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise RepoConfigError("fah.config.yml: нет owner/repos — canonical_repo недоступен")
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise RepoConfigError("fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином")
    if role not in repos:
        resolved = normalize_repo(role, cfg)
        if resolved.casefold() != str(role).strip().casefold():
            return resolved
        raise RepoConfigError(f"неизвестная роль репо {role!r}; роли: {sorted(repos)}")
    return f"{owner}/{repos[role]}"


def normalize_repo(value: Any, config: dict | None = None) -> str:
    """Переходная нормализация к каноническому full_name (A-39): канон или
    алиас из ``repo_aliases`` конфига → канон; неизвестное внешнее — как есть.
    Карта при этом сверяется с пином. Сравнения — через same_repo()."""
    cfg = load_fah_config() if config is None else config
    owner, repos = cfg.get("owner"), cfg.get("repos")
    if not isinstance(owner, str) or not isinstance(repos, dict) or not repos:
        raise RepoConfigError("fah.config.yml: нет owner/repos — normalize_repo недоступен")
    if owner != REPO_ANCHOR["owner"] or dict(repos) != REPO_ANCHOR["repos"]:
        raise RepoConfigError("fah.config.yml: карта owner/repos разошлась с REPO_ANCHOR-пином")
    text = str(value or "").strip()
    if not text:
        return text
    by_full = {f"{owner}/{name}".casefold(): f"{owner}/{name}" for name in repos.values()}
    by_bare = {name.casefold(): full for name, full in
               ((name, f"{owner}/{name}") for name in repos.values())}
    low = text.casefold()
    if low in by_full:
        return by_full[low]
    if low in by_bare:
        return by_bare[low]
    aliases = cfg.get("repo_aliases") or {}
    if isinstance(aliases, dict):
        for alias_key, target in aliases.items():
            if str(alias_key).strip().casefold() != low:
                continue
            tgt = str(target).strip()
            if tgt in repos:
                return f"{owner}/{repos[tgt]}"
            if tgt.casefold() in by_full:
                return by_full[tgt.casefold()]
            if tgt.casefold() in by_bare:
                return by_bare[tgt.casefold()]
            raise RepoConfigError(f"repo_aliases: битый target {target!r} для {alias_key!r}")
    return text


def same_repo(left: Any, right: Any, config: dict | None = None) -> bool:
    return normalize_repo(left, config).casefold() == normalize_repo(right, config).casefold()


def canonical_owner(config: dict | None = None) -> str:
    cfg = load_fah_config() if config is None else config
    canonical_repo("core", cfg)
    return str(cfg["owner"])


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Прочитать ``fah.config.yml``: только имена, очереди и лимиты.

    Возвращает ``{"providers": {p: {"alias": …, "queue": …, "limit": N|None}}}``.
    Нет файла → ``{}`` (работает чистая динамика). Битый YAML/структура или
    невалидный лимит → :class:`KeySelectionError` (содержимое в ошибку не
    попадает).
    """
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    try:
        st = config_path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise KeySelectionError(f"{config_path.name} is not readable YAML") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise KeySelectionError(f"{config_path.name} is not a regular file")
    if st.st_size > MAX_CONFIG_BYTES:
        raise KeySelectionError(f"{config_path.name} exceeds size limit")
    try:
        import yaml  # PyYAML: обязательная зависимость репо, но не рантайма CLI
    except ImportError:  # pragma: no cover - requirements.txt всегда ставит yaml
        raise KeySelectionError(
            f"cannot read {config_path.name}: PyYAML is required to parse it"
        ) from None
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(config_path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_CONFIG_BYTES:
                raise KeySelectionError(f"{config_path.name} is not readable YAML")
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw = fh.read(MAX_CONFIG_BYTES + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if len(raw) > MAX_CONFIG_BYTES:
            raise KeySelectionError(f"{config_path.name} exceeds size limit")
        data = yaml.safe_load(raw.decode("utf-8"))
    except KeySelectionError:
        raise
    except (OSError, yaml.YAMLError, UnicodeDecodeError, RecursionError, ValueError):
        # Битый UTF-8 (UnicodeDecodeError), патологически вложенный YAML
        # (RecursionError) и int-литерал >4300 цифр (ValueError от int()) —
        # та же контрактная ошибка, что и битый YAML.
        raise KeySelectionError(f"{config_path.name} is not readable YAML") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise KeySelectionError(f"{config_path.name} must be a YAML mapping")
    providers_raw = data.get("providers")
    if providers_raw is None:
        providers_raw = {}
    if not isinstance(providers_raw, dict):
        raise KeySelectionError(f"{config_path.name}: providers must be a mapping")
    providers: dict[str, dict[str, Any]] = {}
    for kind in PROVIDERS:
        entry = providers_raw.get(kind)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            raise KeySelectionError(
                f"{config_path.name}: providers.{kind} must be a mapping"
            )
        limit = entry.get("limit")
        providers[kind] = {
            "alias": str(entry.get("secret") or "").strip(),
            "queue": str(entry.get("queue") or "").strip().lower(),
            "limit": None
            if limit is None
            else _positive_int(limit, f"{config_path.name}: providers.{kind}.limit"),
        }
    return {"providers": providers}


def _safe_repr(value: Any) -> str:
    """repr для текста ошибки, устойчивый к огромным int.

    repr/str int длиннее int_max_str_digits (4300 цифр) кидают сырой
    ValueError; контракт key_select — только KeySelectionError.
    """
    try:
        return repr(value)
    except ValueError:
        if isinstance(value, int):
            return f"<int ~{value.bit_length()} bits>"
        return f"<{type(value).__name__}>"


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise KeySelectionError(
            f"{field} must be a positive integer, got {_safe_repr(value)}"
        )
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        # Только ASCII-цифры: str.isdigit()/int() принимают Unicode-цифры
        # (например «²» или арабо-индийские), что даёт ValueError вместо
        # контрактного KeySelectionError. Строка из >4300 цифр — та же
        # контрактная ошибка, а не сырой ValueError от CPython.
        try:
            number = int(value.strip())
        except ValueError:
            raise KeySelectionError(
                f"{field} must be a positive integer, got {value[:32]!r}"
            ) from None
    else:
        raise KeySelectionError(
            f"{field} must be a positive integer, got {_safe_repr(value)}"
        )
    if number < 1:
        raise KeySelectionError(
            f"{field} must be a positive integer, got {_safe_repr(number)}"
        )
    return number


def per_key_limit(
    provider: str,
    config: Mapping[str, Any] | None = None,
    env: Mapping[str, Any] | None = None,
) -> int:
    """Лимит задач на один живой ключ: env-override → fah.config.yml → fail-closed.

    Единое имя лимита: ``providers.<provider>.limit`` (источник истины) или
    env-override ``HARNESS_KEY_LIMIT_<PROVIDER>``. Никакого дефолта-константы:
    без декларации лимита ёмкость не выдумывается.
    """
    kind = _provider(provider)
    source = os.environ if env is None else env
    env_name = _LIMIT_ENV[kind]
    raw_env = source.get(env_name)
    if raw_env is not None and str(raw_env).strip():
        return _positive_int(str(raw_env), env_name)
    entry = ((config or {}).get("providers") or {}).get(kind) or {}
    limit = entry.get("limit") if isinstance(entry, Mapping) else None
    if limit is not None:
        return _positive_int(limit, f"providers.{kind}.limit")
    raise KeySelectionError(
        f"no declarative per-key limit for {kind}: set providers.{kind}.limit "
        f"in fah.config.yml or {env_name} in env (no magic default)"
    )


def select_key_name(
    provider: str,
    queue: str,
    discriminator: int | str = 0,
    env: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> str:
    """Стабильно выбрать ИМЯ ключа очереди (значение не читается/не отдаётся).

    Alias из конфига проверяется до чтения значения и обязан принадлежать
    очереди. Пустая очередь → :class:`KeySelectionError`: другая очередь не
    подмешивается.
    """
    kind = _provider(provider)
    source = os.environ if env is None else env
    cfg = load_config() if config is None else config
    entry = (cfg.get("providers") or {}).get(kind) or {}
    declared = str(entry.get("queue") or "").strip().lower()
    if declared and declared != queue:
        raise KeySelectionError(
            f"fah.config.yml declares queue {declared!r} for {kind} but "
            f"{queue!r} was requested; refusing to mix key queues"
        )
    alias = str(entry.get("alias") or entry.get("secret") or "").strip()
    if alias:
        alias_queue = key_queue(kind, alias)
        if alias_queue is None:
            raise KeySelectionError(
                f"configured {kind} alias is not a canonical "
                f"{_BASE_NAMES[kind]}(_<N>)? secret name; refusing to use it"
            )
        if alias_queue != queue:
            raise KeySelectionError(
                f"configured alias {alias} belongs to queue {alias_queue!r} but "
                f"{queue!r} was requested; refusing to mix key queues"
            )
        if _live(source.get(alias)):
            return alias
    candidates = queue_key_names(kind, queue, source)
    if not candidates:
        if kind == "nvidia":
            expected = (
                "NVIDIA_API_KEY_2..N (Q2 service)"
                if queue == QUEUE_SERVICE
                else "NVIDIA_API_KEY / odd NVIDIA_API_KEY_<N> (Q1 issue)"
            )
        else:
            expected = "SUBQ_API_KEY / SUBQ_API_KEY_<N>"
        raise KeySelectionError(
            f"no live key for {kind} queue {queue!r}: expected {expected}; "
            "refusing to substitute another queue's key"
        )
    disc = _discriminator(discriminator)
    return candidates[disc % len(candidates)]


def _discriminator(value: int | str) -> int:
    if isinstance(value, bool):
        raise KeySelectionError(
            f"discriminator must be an integer, got {_safe_repr(value)}"
        )
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        # ASCII-only: int() принимает Unicode-цифры (например «٢»), а «²»
        # даёт ValueError; контракт — всегда KeySelectionError. Строка из
        # >4300 цифр — та же контрактная ошибка, а не сырой ValueError.
        try:
            number = int(value.strip())
        except ValueError:
            raise KeySelectionError(
                f"discriminator must be an integer, got {value[:32]!r}"
            ) from None
    else:
        raise KeySelectionError(
            f"discriminator must be an integer, got {_safe_repr(value)}"
        )
    if number < 0:
        raise KeySelectionError(
            f"discriminator must be >= 0, got {_safe_repr(number)}"
        )
    return number


def queue_slots(
    provider: str,
    queue: str,
    env: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> int:
    """Слоты очереди = лимит на ключ × число живых ключей (0 без ключей)."""
    cfg = load_config() if config is None else config
    names = queue_key_names(provider, queue, env)
    if not names:
        return 0
    return len(names) * per_key_limit(provider, cfg, env)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Select a provider key NAME for a queue (never prints values)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sel = sub.add_parser("select", help="pick a key name from a queue")
    sel.add_argument("--provider", choices=PROVIDERS, required=True)
    sel.add_argument("--queue", required=True)
    sel.add_argument("--discriminator", default="0", help="issue/run number (integer >= 0)")
    sel.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    cap = sub.add_parser("slots", help="print task slots for a queue")
    cap.add_argument("--provider", choices=PROVIDERS, required=True)
    cap.add_argument("--queue", required=True)
    cap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "select":
            name = select_key_name(
                args.provider,
                args.queue,
                discriminator=args.discriminator,
                config=config,
            )
            size = len(queue_key_names(args.provider, args.queue))
            print(name)
            print(
                f"key-select: selected {name} ({args.provider} queue "
                f"{args.queue}, size {size})",
                file=sys.stderr,
            )
        else:
            print(queue_slots(args.provider, args.queue, config=config))
    except (KeySelectionError, ValueError) as exc:
        print(f"key-select: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
