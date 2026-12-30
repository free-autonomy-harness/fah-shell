"""Общие минимальные helpers для переносимых memory/extract-инструментов fah-shell.

Базируется на ``scripts/ab_support`` (те же допущения: stdlib-only, fail-closed)
и НЕ дублирует его: redaction env/паттернов/URL берётся оттуда же по смыслу.

Добавляет (то, чего не было в ab_support):

* имена redaction в стиле ``fah-core/scripts/common.py`` —
  ``redact_secrets`` / ``redact_secret_values`` / ``contains_secret_value`` —
  тонкие обёртки над ``ab_support`` (единственный источник env-redaction),
  чтобы перенесённый publish_lessons не тянул весь core;
* ``GitHub`` с read-only доступом к Actions API: ``get_workflow_run``,
  ``list_run_artifacts``, ``find_artifact``, ``download_artifact_named``
  с безопасной распаковкой zip (zip-slip / symlink / абсолютные пути /
  лимиты размера и числа файлов — всё fail-closed);
* cross-host redirect без Authorization (артефакт-редирект на S3 ломается
  о Bearer, см. живой инцидент 2026-12-09 в core).

Ничего из fah-core не импортируется: модуль самостоятелен.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from scripts.ab_support import (  # noqa: F401  (реэкспорт: единственный источник истины)
    HarnessError,
    GitHubError,
    QUERY_SECRET_RE,
    SECRET_VALUE_RES,
    redact_obj,
    redact_text,
)

DEFAULT_API = "https://api.github.com"
USER_AGENT = "fah-shell-shell-support"

# Лимиты распаковки артефакта: защита от zip-бомб и «случайно большого» zip.
MAX_ARTIFACT_ZIP_BYTES = 256 * 1024 * 1024
MAX_EXTRACTED_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_FILES = 2000
MAX_EXTRACTED_FILE_BYTES = 128 * 1024 * 1024
# Ответы GitHub API (JSON workflow run/artifacts/variables) — единицы КБ;
# 4 МиБ с запасом. Не-raw ответ читается потоково через _read_limited, а не
# целиком в память: враждебно огромный ответ — fail-closed HarnessError.
MAX_API_RESPONSE_BYTES = 4 * 1024 * 1024
# Тело HTTP-ошибки уходит в GitHubError (там всё равно [:800]): читаем не
# больше 64 КиБ, чтобы гигантское тело ошибки не материализовалось целиком.
MAX_ERROR_BODY_BYTES = 64 * 1024
_DOWNLOAD_TIMEOUT = 120
_API_TIMEOUT = 60


# ------------------------------------------------------------------ redaction
def redact_secrets(text: str) -> str:
    """Вырезать значения секретов (env + высоконадёжные паттерны + query).

    Тонкая обёртка над ``redact_text`` из ``ab_support`` — окружение,
    паттерны и query-параметры редактируются одним и тем же кодом.
    """
    return redact_text(text)


def redact_secret_values(text: str) -> str:
    """Вырезать высоконадёжные паттерны (nvapi-…, ghp_…, AKIA…) из текста."""
    out = str(text or "")
    for pattern in SECRET_VALUE_RES:
        out = pattern.sub("***", out)
    return out


def contains_secret_value(text: str) -> bool:
    """True, если в тексте есть хотя бы один высоконадёжный маркер секрета."""
    text = str(text or "")
    return any(pattern.search(text) for pattern in SECRET_VALUE_RES)


# redact_text/redact_obj реэкспортированы из ab_support (env + паттерны +
# query-параметры); здесь не переопределяем — единственный источник истины.

# Сегменты имени ключа/переменной, по которым значение считается секретным.
SECRET_KEY_SEGMENTS = frozenset(
    {
        "KEY",
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "PRIVATE",
        "CREDENTIAL",
        "CREDENTIALS",
    }
)


def is_secret_key(key: str) -> bool:
    """True, если имя ключа выглядит секретным (NVIDIA_API_KEY, db_password, …)."""
    segments = re.split(r"[^A-Za-z0-9]+", str(key).upper())
    return any(segment in SECRET_KEY_SEGMENTS for segment in segments)


def redact_by_secret_key(
    value: Any, redact_string: Callable[[str], str]
) -> Any:
    """Рекурсивно отредактировать JSON-подобную структуру.

    Строки проходят через ``redact_string``, а значение под ключом-секретом
    (NVIDIA_API_KEY, AWS_SECRET_ACCESS_KEY, deploy_token, …) заменяется на
    ``***`` целиком: само значение может не содержать ни одного маркера,
    поэтому текстовый redaction его не поймает.
    """
    if isinstance(value, dict):
        return {
            key: "***"
            if is_secret_key(str(key))
            else redact_by_secret_key(item, redact_string)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_by_secret_key(item, redact_string) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    return value


# ------------------------------------------------------------------- redirect
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int | object]:
    """(scheme, hostname, port) с нормализацией регистра/дефолтных портов.

    Невалидный/вне диапазона порт даёт свежий уникальный sentinel на каждый
    вызов: два разных невалидных порта не равны ни друг другу, ни
    каноническому origin (fail-closed, без подмены дефолтом).
    """
    parts = urllib.parse.urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = object()
    if port is None:
        port = _DEFAULT_PORTS.get(parts.scheme.lower(), object())
    return (parts.scheme.lower(), (parts.hostname or "").lower(), port)


class CrossHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редирект на ДРУГОЙ origin — без заголовка Authorization.

    GitHub отдаёт zip артефакта редиректом на pre-signed S3-URL; повторная
    отправка Bearer на тот хост ломает подпись (401). На том же origin
    (scheme + host + port: переименование репо внутри GitHub) токен
    сохраняем; смена схемы (включая https→http на том же хосте), хоста или
    порта снимает Authorization.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if _origin(newurl) != _origin(req.full_url):
            new.headers.pop("Authorization", None)
            new.headers.pop("authorization", None)
        return new


_HTTP_OPENER = urllib.request.build_opener(CrossHostRedirectHandler())

# Публичный алиас: модули пакета открывают URL через тот же opener
# (кросс-хост редирект снимает Authorization).
HTTP_OPENER = _HTTP_OPENER


def _read_limited(response: Any, limit: int) -> bytes:
    """Прочитать HTTP-ответ потоком, не больше ``limit`` байт (fail-closed).

    Content-Length проверяется до чтения (если заголовок есть), затем тело
    читается чанками: гигантский ответ не материализуется в памяти целиком.
    """
    declared = None
    headers = getattr(response, "headers", None)
    if headers is not None:
        declared = headers.get("Content-Length")
    if declared is not None:
        try:
            declared_int = int(declared)
        except (TypeError, ValueError):
            declared_int = None
        if declared_int is not None and declared_int > limit:
            raise HarnessError(
                f"response declares {declared_int} bytes (limit {limit})"
            )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(min(1 << 20, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HarnessError(f"response exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------- zip
def _is_symlink_entry(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == 0o120000


def safe_extract_zip(zf: zipfile.ZipFile, dest_dir: Path) -> list[Path]:
    """Безопасно распаковать zip в ``dest_dir`` (fail-closed).

    Отклоняются: абсолютные пути и ``..`` (zip-slip), backslash и drive
    letters, symlink-записи, превышение лимитов по числу/размеру файлов.
    Возвращает список записанных путей.
    """
    root = Path(dest_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    total = 0
    names = zf.infolist()
    if len(names) > MAX_EXTRACTED_FILES:
        raise HarnessError(
            f"artifact zip содержит {len(names)} файлов (лимит {MAX_EXTRACTED_FILES})"
        )
    for info in names:
        raw_name = info.filename
        if "\\" in raw_name:
            raise HarnessError(f"unsafe path in artifact zip: {raw_name!r}")
        if PurePosixPath(raw_name).is_absolute():
            raise HarnessError(f"unsafe path in artifact zip: {raw_name!r}")
        # "."-сегменты нормализуем; ".." и пустые сегменты — отказ.
        parts = tuple(part for part in PurePosixPath(raw_name).parts if part != ".")
        if not parts:
            raise HarnessError(f"unsafe path in artifact zip: {raw_name!r}")
        if any(part == ".." for part in parts):
            raise HarnessError(f"unsafe path in artifact zip: {raw_name!r}")
        # drive letter (C:) или любой диск-префикс — отказ.
        if len(parts[0]) == 2 and parts[0][1] == ":":
            raise HarnessError(f"unsafe path in artifact zip: {raw_name!r}")
        if _is_symlink_entry(info):
            raise HarnessError(f"symlink entry in artifact zip: {raw_name!r}")
        target = root.joinpath(*parts)
        resolved = target.resolve()
        if resolved != root and root not in resolved.parents:
            raise HarnessError(f"artifact entry escapes destination: {raw_name!r}")
        try:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
        except OSError as exc:
            # Конфликт записей zip (файл `a` и каталог `a/b`): fail-closed
            # доменная ошибка, а не сырой FileExistsError/OSError.
            raise HarnessError(
                f"artifact zip contains conflicting entries: {raw_name!r}: {exc}"
            ) from exc
        if info.file_size > MAX_EXTRACTED_FILE_BYTES:
            raise HarnessError(
                f"artifact entry {raw_name!r} слишком велика "
                f"({info.file_size} > {MAX_EXTRACTED_FILE_BYTES} байт)"
            )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HarnessError(
                f"artifact zip contains conflicting entries: {raw_name!r}: {exc}"
            ) from exc
        copied = 0
        try:
            dst_ctx = open(target, "wb")
        except OSError as exc:
            raise HarnessError(
                f"artifact entry {raw_name!r} not writable (conflicting entry?): {exc}"
            ) from exc
        with zf.open(info) as src, dst_ctx as dst:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > MAX_EXTRACTED_FILE_BYTES:
                    raise HarnessError(
                        f"artifact entry {raw_name!r} превысила лимит "
                        f"{MAX_EXTRACTED_FILE_BYTES} байт при распаковке"
                    )
                total += len(chunk)
                if total > MAX_EXTRACTED_BYTES:
                    raise HarnessError(
                        f"artifact zip превышает {MAX_EXTRACTED_BYTES} байт после распаковки"
                    )
                dst.write(chunk)
        written.append(target)
    return written


# -------------------------------------------------------------------- client
class GitHub:
    """Минимальный stdlib-клиент: переменные + Actions read-only + артефакты."""

    def __init__(self, token: str | None = None, api: str = DEFAULT_API) -> None:
        self.token = (
            token
            or os.environ.get("GH_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or ""
        ).strip()
        self.api = api.rstrip("/")

    # ------------------------------------------------------------ request
    def _request(
        self,
        method: str,
        path: str,
        data: Any = None,
        *,
        raw: bool = False,
        timeout: int = _API_TIMEOUT,
        accept: str = "application/vnd.github+json",
    ) -> Any:
        url = path if path.startswith("http") else self.api + path
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _HTTP_OPENER.open(request, timeout=timeout) as response:
                payload = (
                    _read_limited(response, MAX_ARTIFACT_ZIP_BYTES * 2)
                    if raw
                    else _read_limited(response, MAX_API_RESPONSE_BYTES)
                )
        except urllib.error.HTTPError as exc:
            detail = exc.read(MAX_ERROR_BODY_BYTES).decode("utf-8", "replace")
            raise GitHubError(exc.code, detail, url) from exc
        except urllib.error.URLError as exc:
            raise HarnessError(f"network error for {url}: {exc.reason}") from exc
        if raw:
            return payload
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # ValueError покрывает JSONDecodeError и лимит int-цифр (>4300),
            # RecursionError — патологически вложенный JSON: доменная ошибка.
            raise HarnessError(
                f"invalid JSON from {url}: {redact_text(repr(payload[:300]))}"
            ) from exc

    def get(self, path: str, **kwargs: Any) -> Any:
        return self._request("GET", path, **kwargs)

    def get_variable(self, repo: str, name: str) -> str | None:
        """Значение Actions repo variable или None, если её нет."""
        url = (
            f"/repos/{repo}/actions/variables/"
            f"{urllib.parse.quote(name, safe='')}"
        )
        try:
            data = self.get(url)
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(data, dict):
            raise HarnessError(f"unexpected response for variable {name} in {repo}")
        value = data.get("value")
        return str(value) if value is not None else None

    # ------------------------------------------------------------- Actions
    def get_workflow_run(self, repo: str, run_id: int | str) -> dict[str, Any]:
        data = self.get(f"/repos/{repo}/actions/runs/{run_id}")
        if not isinstance(data, dict):
            raise HarnessError(f"unexpected workflow run payload for {repo}#{run_id}")
        return data

    def list_run_artifacts(self, repo: str, run_id: int | str) -> list[dict[str, Any]]:
        data = self.get(f"/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")
        if not isinstance(data, dict):
            raise HarnessError(f"unexpected artifacts payload for {repo}#{run_id}")
        artifacts = data.get("artifacts")
        if artifacts is None:
            return []
        if not isinstance(artifacts, list):
            raise HarnessError(f"unexpected artifacts list for {repo}#{run_id}")
        return [item for item in artifacts if isinstance(item, dict)]

    def find_artifact(
        self, repo: str, run_id: int | str, name: str
    ) -> dict[str, Any] | None:
        for artifact in self.list_run_artifacts(repo, run_id):
            if artifact.get("name") == name and not artifact.get("expired"):
                return artifact
        return None

    def download_artifact_named(
        self, repo: str, run_id: int | str, name: str, dest_dir: Path
    ) -> Path:
        """Скачать artifact `name` и безопасно распаковать в `dest_dir`.

        Fail-closed: нет артефакта, пустой/битый zip, zip-slip, symlink,
        превышение лимитов — ошибка, частично распакованного каталога не
        остаётся (запись идёт во временный каталог рядом с dest_dir).
        """
        artifact = self.find_artifact(repo, run_id, name)
        if not artifact:
            raise HarnessError(f"artifact {name!r} not found in {repo} run {run_id}")
        payload = self._request(
            "GET",
            f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip",
            raw=True,
            timeout=_DOWNLOAD_TIMEOUT,
        )
        if len(payload) > MAX_ARTIFACT_ZIP_BYTES:
            raise HarnessError(
                f"artifact {name!r} is {len(payload)} bytes "
                f"(limit {MAX_ARTIFACT_ZIP_BYTES})"
            )
        try:
            archive = zipfile.ZipFile(io.BytesIO(payload))
        except zipfile.BadZipFile as exc:
            raise HarnessError(f"artifact {name!r} is not a valid zip: {exc}") from exc
        with archive:
            return _extract_staged(archive, dest_dir)


def _extract_staged(zf: zipfile.ZipFile, dest_dir: Path) -> Path:
    """Распаковать в <dest>.tmp-<pid> и атомарно переставить на место."""
    dest = Path(dest_dir)
    staging = dest.with_name(f"{dest.name}.tmp-{os.getpid()}")
    if staging.exists():
        shutil.rmtree(staging)
    try:
        safe_extract_zip(zf, staging)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        os.replace(staging, dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return dest
