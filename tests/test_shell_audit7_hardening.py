"""shell audit7: redirect origin-strict (shell_support) + JSON bounds."""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_support, meta_review_report, shell_support  # noqa: E402
from scripts.ab_support import HarnessError  # noqa: E402


class _Resp:
    headers: dict[str, str] = {}

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, size: int = -1) -> bytes:
        body, self._body = self._body, b""
        return body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def _redirect(url: str, newurl: str):
    handler = shell_support.CrossHostRedirectHandler()
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer secret")
    new = handler.redirect_request(
        req, io.BytesIO(), 302, "Found", {}, newurl
    )
    if new is None:
        return None
    return {k.lower(): v for k, v in new.header_items()}


class RedirectOriginTest(unittest.TestCase):
    def test_https_to_http_same_host_drops_authorization(self) -> None:
        headers = _redirect("https://api.github.com/x", "http://api.github.com/x")
        self.assertNotIn("authorization", headers)

    def test_cross_host_still_drops_authorization(self) -> None:
        headers = _redirect(
            "https://api.github.com/x", "https://blobstorage.example/zip"
        )
        self.assertNotIn("authorization", headers)

    def test_same_origin_default_port_keeps_authorization(self) -> None:
        headers = _redirect("https://api.github.com/a", "https://api.github.com:443/b")
        self.assertEqual(headers.get("authorization"), "Bearer secret")

    def test_different_port_drops_authorization(self) -> None:
        headers = _redirect("https://api.github.com/a", "https://api.github.com:8443/b")
        self.assertNotIn("authorization", headers)

    def test_invalid_port_fail_closed_drops_authorization(self) -> None:
        headers = _redirect("https://api.github.com/a", "https://api.github.com:99999/b")
        self.assertNotIn("authorization", headers)
        self.assertNotEqual(
            shell_support._origin("https://api.github.com:99999/x"),
            shell_support._origin("https://api.github.com/x"),
        )

    def test_distinct_invalid_ports_are_not_same_origin(self) -> None:
        origin_a = shell_support._origin("https://api.github.com:99999/x")
        origin_b = shell_support._origin("https://api.github.com:88888/x")
        canon = shell_support._origin("https://api.github.com/x")
        self.assertNotEqual(origin_a, origin_b)
        self.assertNotEqual(origin_a, canon)
        self.assertNotEqual(origin_b, canon)

    def test_http_to_https_same_host_drops_authorization(self) -> None:
        headers = _redirect("http://api.github.com/a", "https://api.github.com/a")
        self.assertNotIn("authorization", headers)


class JsonBoundsTest(unittest.TestCase):
    def test_shell_support_request_huge_int_is_harness_error(self) -> None:
        gh = shell_support.GitHub(token="t")
        payload = b'{"value": 9' + b"9" * 5000 + b"}"
        with mock.patch.object(shell_support._HTTP_OPENER, "open",
                               return_value=_Resp(payload)):
            with self.assertRaises(HarnessError):
                gh._request("GET", "/repos/o/r/actions/variables/V")

    def test_shell_support_request_deep_json_is_harness_error(self) -> None:
        gh = shell_support.GitHub(token="t")
        payload = b'{"a":' + b"[" * 100000 + b"]" * 100000 + b"}"
        with mock.patch.object(shell_support._HTTP_OPENER, "open",
                               return_value=_Resp(payload)):
            with self.assertRaises(HarnessError):
                gh._request("GET", "/x")

    def test_ab_support_get_variable_huge_int_is_harness_error(self) -> None:
        gh = ab_support.GitHub(token="t")
        payload = b'{"value": 9' + b"9" * 5000 + b"}"
        with mock.patch.object(ab_support.urllib.request, "urlopen",
                               return_value=_Resp(payload)):
            with self.assertRaises(HarnessError):
                gh.get_variable("o/r", "V")

    def test_ab_support_get_variable_deep_json_is_harness_error(self) -> None:
        gh = ab_support.GitHub(token="t")
        payload = b'{"a":' + b"[" * 100000 + b"]" * 100000 + b"}"
        with mock.patch.object(ab_support.urllib.request, "urlopen",
                               return_value=_Resp(payload)):
            with self.assertRaises(HarnessError):
                gh.get_variable("o/r", "V")


class MetaReviewPrBoundsTest(unittest.TestCase):
    def test_huge_pr_string_is_report_error_exit_2(self) -> None:
        payload = {
            "repo": "o/r", "pr": "9" * 5000, "verdict": "approve",
            "conclusion": "success", "degraded": False, "harness2": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            import json
            result = Path(tmp) / "result.json"
            result.write_text(json.dumps(payload), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = meta_review_report.main(
                    ["--result", str(result), "--out", str(Path(tmp) / "out")]
                )
            self.assertEqual(rc, 2)
            self.assertIn("too large", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
