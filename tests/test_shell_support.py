"""shell_support: redaction, safe zip extraction, Actions read-only клиент."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import shell_support  # noqa: E402
from scripts.shell_support import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    contains_secret_value,
    redact_secret_values,
    redact_secrets,
    redact_text,
    redact_obj,
    safe_extract_zip,
)


class RedactTest(unittest.TestCase):
    def test_redact_secrets_uses_env(self) -> None:
        with mock.patch.dict("os.environ", {"MY_TOKEN": "secret-value-12345"}, clear=False):
            self.assertNotIn("secret-value-12345", redact_secrets("tok=secret-value-12345"))
            self.assertIn("***", redact_secrets("tok=secret-value-12345"))

    def test_redact_secrets_short_values_untouched(self) -> None:
        with mock.patch.dict("os.environ", {"MY_TOKEN": "short"}, clear=False):
            self.assertEqual(redact_secrets("short"), "short")

    def test_redact_secret_values_patterns(self) -> None:
        for secret in (
            "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
            "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
            "github_pat_ABCDEFGHIJKLMNOPQRSTUVWXYZ12345_a",
            "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
            "AKIAIOSFODNN7EXAMPLE",
            "-----BEGIN PRIVATE KEY-----",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret.strip("-"), redact_secret_values(secret).replace("***", ""))
                self.assertTrue(contains_secret_value(secret))

    def test_contains_secret_value_clean(self) -> None:
        self.assertFalse(contains_secret_value("обычный текст без секретов"))

    def test_redact_text_and_obj(self) -> None:
        text = "env GH_TOKEN=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12345 ok"
        self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", redact_text(text))
        obj = {"a": ["sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", {"b": "fine"}]}
        out = json.dumps(redact_obj(obj))
        self.assertNotIn("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", out)
        self.assertIn("fine", out)


def make_zip_bytes(entries: dict[str, bytes], symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = 0o120777 << 16
            zf.writestr(info, b"target")
    return buf.getvalue()


def make_zip(entries: dict[str, bytes], symlink: str | None = None) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(make_zip_bytes(entries, symlink)))


class SafeExtractZipTest(unittest.TestCase):
    def test_normal_zip_extracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            written = safe_extract_zip(
                make_zip({"meta.json": b"{}", "sub/dir/file.txt": b"hello"}), dest
            )
            self.assertEqual((dest / "meta.json").read_bytes(), b"{}")
            self.assertEqual((dest / "sub" / "dir" / "file.txt").read_bytes(), b"hello")
            self.assertEqual(len(written), 2)

    def test_dot_segments_are_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            safe_extract_zip(make_zip({"./sub/./file.txt": b"x"}), dest)
            self.assertEqual((dest / "sub" / "file.txt").read_bytes(), b"x")

    def test_parent_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({"../evil.txt": b"x"}), Path(tmp) / "out")

    def test_nested_parent_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({"a/../../evil.txt": b"x"}), Path(tmp) / "out")

    def test_absolute_path_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({"/etc/evil": b"x"}), Path(tmp) / "out")

    def test_drive_letter_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({"C:/evil.txt": b"x"}), Path(tmp) / "out")

    def test_backslash_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({"..\\evil.txt": b"x"}), Path(tmp) / "out")

    def test_symlink_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(make_zip({}, symlink="link.txt"), Path(tmp) / "out")

    def test_oversized_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shell_support, "MAX_EXTRACTED_FILE_BYTES", 8):
                with self.assertRaises(HarnessError):
                    safe_extract_zip(make_zip({"big.bin": b"x" * 64}), Path(tmp) / "out")

    def test_too_many_files_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shell_support, "MAX_EXTRACTED_FILES", 2):
                with self.assertRaises(HarnessError):
                    safe_extract_zip(
                        make_zip({f"f{i}.txt": b"x" for i in range(3)}),
                        Path(tmp) / "out",
                    )


def fake_github(payloads: dict[tuple[str, str], object]) -> GitHub:
    """GitHub с подменённым _request: (method-ish-key, url-tail) → payload."""
    gh = GitHub(token="test-token")

    def fake_request(method, path, data=None, *, raw=False, timeout=60, accept="application/vnd.github+json"):
        for (want_path,), payload in payloads.items():
            if path.endswith(want_path):
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise AssertionError(f"unexpected request: {path}")

    gh._request = fake_request  # type: ignore[assignment]
    return gh


class GitHubClientTest(unittest.TestCase):
    def test_get_workflow_run(self) -> None:
        payload = {"id": 1, "name": "agent / sandbox issue-1", "conclusion": "success"}
        gh = fake_github({("/actions/runs/42",): payload})
        self.assertEqual(gh.get_workflow_run("o/r", 42), payload)

    def test_get_workflow_run_rejects_non_dict(self) -> None:
        gh = fake_github({("/actions/runs/42",): ["not", "a", "dict"]})
        with self.assertRaises(HarnessError):
            gh.get_workflow_run("o/r", 42)

    def test_download_artifact_named_safe_and_complete(self) -> None:
        artifact_zip = make_zip_bytes({"meta.json": b'{"ok": true}'})
        gh = fake_github({
            ("/actions/runs/7/artifacts?per_page=100",): {
                "artifacts": [
                    {"id": 11, "name": "harness-output", "expired": False},
                    {"id": 12, "name": "harness-output-old", "expired": True},
                ]
            },
            ("/actions/artifacts/11/zip",): artifact_zip,
        })
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "download"
            out = gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertEqual((out / "meta.json").read_bytes(), b'{"ok": true}')

    def test_download_artifact_missing_is_fail_closed(self) -> None:
        gh = fake_github({("/actions/runs/7/artifacts?per_page=100",): {"artifacts": []}})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                gh.download_artifact_named("o/r", 7, "harness-output", Path(tmp) / "x")

    def test_download_artifact_zip_slip_rejected(self) -> None:
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../evil.txt", b"pwned")
        gh = fake_github({
            ("/actions/runs/7/artifacts?per_page=100",): {
                "artifacts": [{"id": 11, "name": "harness-output", "expired": False}]
            },
            ("/actions/artifacts/11/zip",): evil.getvalue(),
        })
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                gh.download_artifact_named("o/r", 7, "harness-output", Path(tmp) / "out")


class CrossHostRedirectTest(unittest.TestCase):
    def test_cross_host_redirect_drops_authorization(self) -> None:
        from urllib import request as urllib_request

        handler = shell_support.CrossHostRedirectHandler()
        req = urllib_request.Request("https://api.github.com/x")
        req.add_header("Authorization", "Bearer secret")
        new = handler.redirect_request(
            req, io.BytesIO(), 302, "Found", {}, "https://blobstorage.example/zip"
        )
        self.assertIsNotNone(new)
        headers = {k.lower(): v for k, v in new.header_items()}
        self.assertNotIn("authorization", headers)

    def test_same_host_redirect_keeps_authorization(self) -> None:
        from urllib import request as urllib_request

        handler = shell_support.CrossHostRedirectHandler()
        req = urllib_request.Request("https://api.github.com/repos/a")
        req.add_header("Authorization", "Bearer secret")
        new = handler.redirect_request(
            req, io.BytesIO(), 301, "Moved", {}, "https://api.github.com/repos/b"
        )
        self.assertIsNotNone(new)
        headers = {k.lower(): v for k, v in new.header_items()}
        self.assertEqual(headers.get("authorization"), "Bearer secret")


class GetVariableTest(unittest.TestCase):
    """get_variable: 404 → None, прочие HTTP-ошибки пробрасываются, null → None."""

    def _gh(self, result=None, error=None):
        gh = GitHub(token="t")
        calls: list[str] = []

        def fake_request(method, path, data=None, *, raw=False, timeout=60,
                         accept="application/vnd.github+json"):
            calls.append(path)
            if error is not None:
                raise error
            return result

        gh._request = fake_request  # type: ignore[assignment]
        gh.calls = calls  # type: ignore[attr-defined]
        return gh

    def test_missing_variable_404_is_none(self) -> None:
        gh = self._gh(error=GitHubError(404, "Not Found", "https://api.github.com/x"))
        self.assertIsNone(gh.get_variable("o/r", "VAR"))

    def test_other_http_error_propagates(self) -> None:
        gh = self._gh(error=GitHubError(500, "boom", "https://api.github.com/x"))
        with self.assertRaises(GitHubError) as ctx:
            gh.get_variable("o/r", "VAR")
        self.assertEqual(ctx.exception.status, 500)

    def test_null_or_missing_value_is_none(self) -> None:
        self.assertIsNone(self._gh(result={"value": None}).get_variable("o/r", "VAR"))
        self.assertIsNone(self._gh(result={"name": "VAR"}).get_variable("o/r", "VAR"))

    def test_value_is_stringified(self) -> None:
        self.assertEqual(self._gh(result={"value": 0}).get_variable("o/r", "VAR"), "0")

    def test_non_dict_payload_is_harness_error(self) -> None:
        with self.assertRaises(HarnessError):
            self._gh(result=["nope"]).get_variable("o/r", "VAR")

    def test_variable_name_is_url_quoted(self) -> None:
        gh = self._gh(result={"value": "v"})
        gh.get_variable("o/r", "A B/C")
        self.assertTrue(gh.calls[0].endswith("/actions/variables/A%20B%2FC"))


class _Opener:
    """Мини-замена urllib opener: отдать payload или бросить заданную ошибку."""

    def __init__(self, payload: bytes = b"", error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[urllib.request.Request, int | None]] = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return io.BytesIO(self.payload)


class RequestTest(unittest.TestCase):
    """_request: транспорт/JSON ошибки → доменные исключения, raw-лимит."""

    def _request(self, opener, **kwargs):
        with mock.patch.object(shell_support, "_HTTP_OPENER", opener):
            return GitHub(token="t")._request("GET", "/x", **kwargs)

    def test_http_error_becomes_github_error(self) -> None:
        error = urllib.error.HTTPError(
            "https://api.github.com/x", 502, "Bad Gateway", {},
            io.BytesIO(b"upstream down"),
        )
        with self.assertRaises(GitHubError) as ctx:
            self._request(_Opener(error=error))
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("upstream down", ctx.exception.body)

    def test_url_error_becomes_harness_error(self) -> None:
        error = urllib.error.URLError(OSError("dns down"))
        with self.assertRaisesRegex(HarnessError, "network error"):
            self._request(_Opener(error=error))

    def test_invalid_json_is_harness_error(self) -> None:
        with self.assertRaisesRegex(HarnessError, "invalid JSON"):
            self._request(_Opener(payload=b"{not json"))

    def test_empty_body_is_none(self) -> None:
        self.assertIsNone(self._request(_Opener(payload=b"")))

    def test_raw_returns_bytes_and_enforces_size_cap(self) -> None:
        with mock.patch.object(shell_support, "MAX_ARTIFACT_ZIP_BYTES", 8):
            # raw-лимит = MAX_ARTIFACT_ZIP_BYTES * 2 = 16.
            self.assertEqual(self._request(_Opener(payload=b"x" * 16), raw=True), b"x" * 16)
            with self.assertRaisesRegex(HarnessError, "exceeds 16 bytes"):
                self._request(_Opener(payload=b"x" * 17), raw=True)

    def test_timeout_and_headers_are_forwarded(self) -> None:
        opener = _Opener(payload=b"{}")
        self._request(opener, timeout=7)
        request, timeout = opener.calls[0]
        self.assertEqual(timeout, 7)
        self.assertEqual(request.get_header("Authorization"), "Bearer t")
        self.assertEqual(request.get_full_url(), shell_support.DEFAULT_API + "/x")

    def test_no_authorization_without_token(self) -> None:
        opener = _Opener(payload=b"{}")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "", "GITHUB_TOKEN": ""}):
            with mock.patch.object(shell_support, "_HTTP_OPENER", opener):
                GitHub(token="")._request("GET", "/x")
        request, _ = opener.calls[0]
        self.assertIsNone(request.get_header("Authorization"))


class DownloadArtifactGapsTest(unittest.TestCase):
    """download_artifact_named: fail-closed распаковка и атомарная замена dest."""

    def _artifact(self, zip_payload, name="harness-output", artifact_id=11):
        return fake_github({
            ("/actions/runs/7/artifacts?per_page=100",): {
                "artifacts": [{"id": artifact_id, "name": name, "expired": False}]
            },
            (f"/actions/artifacts/{artifact_id}/zip",): zip_payload,
        })

    def test_invalid_zip_is_fail_closed(self) -> None:
        gh = self._artifact(b"definitely not a zip")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with self.assertRaisesRegex(HarnessError, "not a valid zip"):
                gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertFalse(dest.exists())

    def test_oversized_payload_is_rejected(self) -> None:
        gh = self._artifact(b"x" * 9)
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shell_support, "MAX_ARTIFACT_ZIP_BYTES", 8):
                with self.assertRaisesRegex(HarnessError, "limit 8"):
                    gh.download_artifact_named("o/r", 7, "harness-output", Path(tmp) / "out")

    def test_no_partial_dest_after_extract_error(self) -> None:
        evil = io.BytesIO()
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../evil.txt", b"pwned")
        gh = self._artifact(evil.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "out"
            with self.assertRaises(HarnessError):
                gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertFalse(dest.exists())
            self.assertEqual(list(root.iterdir()), [])

    def test_atomic_replace_of_existing_dest(self) -> None:
        gh = self._artifact(make_zip_bytes({"meta.json": b"{}"}))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            dest.mkdir()
            (dest / "old.txt").write_text("old", encoding="utf-8")
            out = gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertEqual((out / "meta.json").read_bytes(), b"{}")
            self.assertFalse((dest / "old.txt").exists())

    def test_stale_staging_directory_is_cleaned(self) -> None:
        gh = self._artifact(make_zip_bytes({"meta.json": b"{}"}))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            staging = dest.with_name(f"{dest.name}.tmp-{os.getpid()}")
            staging.mkdir(parents=True)
            (staging / "junk.txt").write_text("junk", encoding="utf-8")
            gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertFalse(staging.exists())
            self.assertTrue((dest / "meta.json").exists())
            self.assertFalse((dest / "junk.txt").exists())

    def test_total_extracted_bytes_cap(self) -> None:
        gh = self._artifact(make_zip_bytes({"a.txt": b"abcd", "b.txt": b"abcd"}))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with mock.patch.object(shell_support, "MAX_EXTRACTED_BYTES", 5):
                with self.assertRaisesRegex(HarnessError, "после распаковки"):
                    gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertFalse(dest.exists())

    def test_streaming_per_file_cap_with_lying_metadata(self) -> None:
        # ZipInfo.file_size занижен, а поток реально отдаёт больше: срабатывает
        # поточная проверка, а не предварительная.
        info = zipfile.ZipInfo("big.bin")
        info.file_size = 4

        class _LyingZip:
            def infolist(self):
                return [info]

            def open(self, member):
                return io.BytesIO(b"x" * 10)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(shell_support, "MAX_EXTRACTED_FILE_BYTES", 8):
                with self.assertRaisesRegex(HarnessError, "при распаковке"):
                    safe_extract_zip(_LyingZip(), Path(tmp) / "out")

    def test_directory_entry_creates_directory(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("sub/", b"")
            zf.writestr("sub/f.txt", b"x")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            written = safe_extract_zip(zipfile.ZipFile(io.BytesIO(buf.getvalue())), dest)
            self.assertTrue((dest / "sub").is_dir())
            self.assertEqual((dest / "sub" / "f.txt").read_bytes(), b"x")
            self.assertEqual(len(written), 1)

    def test_empty_entry_name_is_rejected(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(zipfile.ZipInfo(""), b"x")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(HarnessError):
                safe_extract_zip(zipfile.ZipFile(io.BytesIO(buf.getvalue())), Path(tmp) / "out")

    def test_destination_symlink_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "out"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            (root / "link").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(HarnessError, "escapes destination"):
                safe_extract_zip(make_zip({"link/evil.txt": b"x"}), root)
            self.assertFalse((outside / "evil.txt").exists())

    def test_redirect_without_location_returns_none(self) -> None:
        handler = shell_support.CrossHostRedirectHandler()
        request = urllib.request.Request("https://api.github.com/x")
        self.assertIsNone(
            handler.http_error_302(request, io.BytesIO(), 302, "Found", {})
        )


if __name__ == "__main__":
    unittest.main()
