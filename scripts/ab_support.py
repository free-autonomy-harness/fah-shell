"""Общие минимальные helpers для standalone A/B-анализа в ``fah-shell``.

Модуль намеренно не зависит от fah-core: он содержит только функции,
которые нужны перенесённым ``ab_report``/``probe_budget``:

* fail-closed чтение GitHub repo variable для probe-бюджета;
* редактирование секретов в JSON/Markdown-выводе.

Остальная логика A/B-пайплайна (dispatch, очередь, пакетные прогоны) в
``fah-shell`` не переносится.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_API = "https://api.github.com"
USER_AGENT = "fah-shell-ab-analysis"

# Контракт issue-артефакта harness: блок текущего прогона не участвует в
# хэше постановки задачи.
SUMMARY_START = "<!-- harness-summary v1 -->"
SUMMARY_END = "<!-- /harness-summary -->"

# Высоконадёжные форматы секретов, не зависящие от наличия переменной в env.
SECRET_VALUE_RES = (
    re.compile(r"nvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # Bearer-токен: значение после схемы часто не похоже ни на один формат выше.
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)

# Query-параметры часто содержат токены даже тогда, когда значение не похоже
# ни на один из форматов выше.
QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret)=)"
    r"[^&\s\"'`<>]+"
)
_INDEXED_ENV_SUFFIX_RE = re.compile(r"_[0-9]+$")


def redact_text(value: Any) -> str:
    """Удалить из текста известные секреты и типовые bearer/query-токены."""
    text = str(value or "")
    seen: set[str] = set()
    for name, secret in os.environ.items():
        upper = _INDEXED_ENV_SUFFIX_RE.sub("", name.upper())
        if not (
            upper.endswith(("_TOKEN", "_KEY", "_SECRET", "_PRIVATE_KEY"))
            or upper in {"GH_TOKEN", "GITHUB_TOKEN", "APP_PRIVATE_KEY"}
        ):
            continue
        if not secret or len(secret) < 8 or secret in seen:
            continue
        seen.add(secret)
        text = text.replace(secret, "***")
    for pattern in SECRET_VALUE_RES:
        text = pattern.sub("***", text)
    return QUERY_SECRET_RE.sub(r"\1***", text)


def redact_obj(value: Any) -> Any:
    """Рекурсивно отредактировать строки в JSON-совместимой структуре."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item) for item in value)
    if isinstance(value, dict):
        return {key: redact_obj(item) for key, item in value.items()}
    return value


class HarnessError(RuntimeError):
    """Ошибка окружения/входа, которую можно показать пользователю."""


class GitHubError(HarnessError):
    """HTTP-ошибка GitHub API."""

    def __init__(self, status: int, body: str, url: str = "") -> None:
        self.status = status
        self.body = body
        self.url = url
        # Сырое тело ответа может содержать токен/env-секрет: редактим ДО
        # обрезки до 800 символов, чтобы секрет на границе среза не утёк
        # частично (redact_text определён выше и не зависит от GitHubError).
        super().__init__(
            f"GitHub API {status} for {url}: {redact_text(body)[:800]}"
        )


class GitHub:
    """Минимальный stdlib-клиент: только чтение Actions repo variable."""

    def __init__(self, token: str | None = None, api: str = DEFAULT_API) -> None:
        self.token = (
            token
            or os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or ""
        ).strip()
        self.api = api.rstrip("/")

    def get_variable(self, repo: str, name: str) -> str | None:
        """Вернуть значение variable или ``None`` для отсутствующей variable."""
        url = (
            f"{self.api}/repos/{repo}/actions/variables/"
            f"{urllib.parse.quote(name, safe='')}"
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 404:
                return None
            raise GitHubError(exc.code, body, url) from exc
        except urllib.error.URLError as exc:
            raise HarnessError(f"network error for {url}: {exc.reason}") from exc

        if not payload:
            raise HarnessError(f"invalid JSON from {url}: empty response")
        try:
            data = json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError и лимит int-цифр (>4300),
            # RecursionError — патологически вложенный JSON: доменная ошибка.
            raise HarnessError(
                f"invalid JSON from {url}: {redact_text(repr(payload[:300]))}"
            ) from exc
        if not isinstance(data, dict):
            raise HarnessError(
                f"unexpected response for variable {name} in {repo}: {data!r}"
            )
        value = data.get("value")
        return str(value) if value is not None else None
