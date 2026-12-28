"""shell_support: redaction, safe zip extraction, Actions read-only клиент."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import shell_support  # noqa: E402
from scripts.shell_support import (  # noqa: E402
    GitHub,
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

    def test_redact_text_masks_bearer_tokens(self) -> None:
        token = "abc.def-1234567890"
        with mock.patch.dict("os.environ", {}, clear=True):
            out = redact_text(f"Authorization: Bearer {token}")
        self.assertNotIn(token, out)
        self.assertIn("***", out)

    def test_redact_by_secret_key_masks_values_under_secret_keys(self) -> None:
        payload = {
            "NVIDIA_API_KEY": "opaque-without-markers",
            "nested": {"db_password": "also-opaque"},
            "keep": "visible",
            "items": [{"deploy_token": "opaque"}],
        }
        out = shell_support.redact_by_secret_key(payload, lambda value: value)
        self.assertEqual(out["NVIDIA_API_KEY"], "***")
        self.assertEqual(out["nested"]["db_password"], "***")
        self.assertEqual(out["items"][0]["deploy_token"], "***")
        self.assertEqual(out["keep"], "visible")
        self.assertTrue(shell_support.is_secret_key("AWS_SECRET_ACCESS_KEY"))
        self.assertFalse(shell_support.is_secret_key("successes"))

    def test_redact_text_masks_indexed_secret_env_vars(self) -> None:
        env = {
            "NVIDIA_API_KEY_2": "nvidia-indexed-secret-2",
            "SUBQ_API_KEY_2": "subq-indexed-secret-2",
            "CUSTOM_TOKEN_10": "custom-indexed-token-10",
            "FOO_BAR_1": "non-secret-foo-bar-1",
        }
        text = (
            "n=nvidia-indexed-secret-2 "
            "s=subq-indexed-secret-2 "
            "c=custom-indexed-token-10 "
            "f=non-secret-foo-bar-1"
        )
        with mock.patch.dict("os.environ", env, clear=True):
            out = redact_text(text)
        self.assertNotIn("nvidia-indexed-secret-2", out)
        self.assertNotIn("subq-indexed-secret-2", out)
        self.assertNotIn("custom-indexed-token-10", out)
        self.assertIn("non-secret-foo-bar-1", out)
        self.assertEqual(out, "n=*** s=*** c=*** f=non-secret-foo-bar-1")


class ReadLimitedTest(unittest.TestCase):
    """Raw-ответ читается с лимитом, а не целиком в память."""

    def test_reads_exactly_up_to_limit(self) -> None:
        self.assertEqual(
            shell_support._read_limited(io.BytesIO(b"0123456789"), 10),
            b"0123456789",
        )

    def test_rejects_stream_over_limit(self) -> None:
        with self.assertRaises(HarnessError):
            shell_support._read_limited(io.BytesIO(b"x" * 11), 10)

    def test_rejects_declared_content_length_over_limit(self) -> None:
        class Response:
            headers = {"Content-Length": "999"}

            def read(self, size: int = -1) -> bytes:  # pragma: no cover
                return b""

        with self.assertRaises(HarnessError):
            shell_support._read_limited(Response(), 10)

    def test_json_github_request_uses_limited_read(self) -> None:
        class Response:
            headers = {}

            def __init__(self, data: bytes) -> None:
                self._io = io.BytesIO(data)

            def read(self, size: int = -1) -> bytes:
                return self._io.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

        gh = GitHub(token="t")
        with mock.patch.object(shell_support, "_HTTP_OPENER") as opener, \
                mock.patch.object(shell_support, "MAX_API_RESPONSE_BYTES", 4):
            opener.open.return_value = Response(b'{"x": 1}')  # 8 > limit 4
            with self.assertRaises(HarnessError):
                gh._request("GET", "/repos/o/r/actions/runs/1")

    def test_json_github_request_normal_payload_byte_exact(self) -> None:
        class Response:
            headers = {}

            def __init__(self, data: bytes) -> None:
                self._io = io.BytesIO(data)

            def read(self, size: int = -1) -> bytes:
                return self._io.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

        payload = {"id": 1, "name": "agent / sandbox issue-1", "conclusion": "success"}
        gh = GitHub(token="t")
        with mock.patch.object(shell_support, "_HTTP_OPENER") as opener:
            opener.open.return_value = Response(json.dumps(payload).encode("utf-8"))
            self.assertEqual(gh._request("GET", "/repos/o/r/actions/runs/1"), payload)

    def test_http_error_body_read_capped(self) -> None:
        import urllib.error

        class ErrorResponse(io.BytesIO):
            def read(self, size: int = -1) -> bytes:
                self.last_size = size
                return super().read(size)

        body = b"x" * 100
        exc = urllib.error.HTTPError(
            "https://api.github.com/x", 500, "err", {}, ErrorResponse(body)
        )
        gh = GitHub(token="t")
        with mock.patch.object(shell_support, "_HTTP_OPENER") as opener, \
                mock.patch.object(shell_support, "MAX_ERROR_BODY_BYTES", 16):
            opener.open.side_effect = exc
            with self.assertRaises(shell_support.GitHubError) as caught:
                gh._request("GET", "/repos/o/r/actions/runs/1")
        self.assertEqual(caught.exception.body, "x" * 16)

    def test_raw_github_request_uses_limited_read(self) -> None:
        class Response:
            headers = {}

            def __init__(self, data: bytes) -> None:
                self._io = io.BytesIO(data)

            def read(self, size: int = -1) -> bytes:
                return self._io.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

        gh = GitHub(token="t")
        with mock.patch.object(shell_support, "_HTTP_OPENER") as opener, \
                mock.patch.object(shell_support, "MAX_ARTIFACT_ZIP_BYTES", 4):
            opener.open.return_value = Response(b"x" * 9)  # limit = 8
            with self.assertRaises(HarnessError):
                gh._request("GET", "/repos/o/r/actions/artifacts/1/zip", raw=True)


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


if __name__ == "__main__":
    unittest.main()
