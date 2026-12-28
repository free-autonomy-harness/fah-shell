"""Редакция секретов в GitHubError (аудит P3 №10, ab_support.py)."""
from __future__ import annotations

import io
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_support  # noqa: E402
from scripts.ab_support import GitHub, GitHubError, redact_text  # noqa: E402


class GitHubErrorRedactTest(unittest.TestCase):
    def test_ghp_token_in_body_is_redacted_in_str(self) -> None:
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        exc = GitHubError(500, f'{{"message":"bad {token} end"}}',
                          "https://api.github.com/x")
        text = str(exc)
        self.assertNotIn(token, text)
        self.assertIn("***", text)
        self.assertEqual(exc.status, 500)
        self.assertEqual(exc.url, "https://api.github.com/x")

    def test_env_secret_in_body_is_redacted_in_str(self) -> None:
        secret = "super-secret-value-1234567890"
        with mock.patch.dict(os.environ, {"MY_SERVICE_TOKEN": secret}):
            exc = GitHubError(401, f"auth failed for {secret}!", "u")
            text = str(exc)
        self.assertNotIn(secret, text)
        self.assertIn("***", text)
        self.assertEqual(str(exc), text)

    def test_plain_body_unchanged_byte_for_byte(self) -> None:
        body = "boom: plain error text"
        exc = GitHubError(500, body, "https://api.github.com/x")
        self.assertEqual(str(exc),
                         f"GitHub API 500 for https://api.github.com/x: {body}")

    def test_long_plain_body_still_truncated_to_800(self) -> None:
        body = "x" * 1200
        exc = GitHubError(502, body, "u")
        self.assertEqual(str(exc), f"GitHub API 502 for u: {'x' * 800}")

    def test_secret_redacted_before_800_truncation(self) -> None:
        # Секрет пересекает границу 800: без редакции до среза в строке
        # остался бы префикс секрета, который уже не поймать паттерном.
        token = "ghp_" + "Z" * 40
        body = "x" * 790 + token + "tail"
        exc = GitHubError(500, body, "u")
        text = str(exc)
        self.assertNotIn("ghp_", text)
        self.assertNotIn("Z" * 10, text)
        self.assertIn("***", text)

    def test_http_path_raises_redacted_github_error(self) -> None:
        token = "ghp_" + "Q" * 36
        err = urllib.error.HTTPError(
            "https://api.github.com/x", 500, "err", {},
            io.BytesIO(f"server said {token}".encode()),
        )
        gh = GitHub(token="t", api="https://api.github.com")
        with mock.patch.object(ab_support.urllib.request, "urlopen",
                               side_effect=err):
            with self.assertRaises(GitHubError) as ctx:
                gh.get_variable("o/r", "VAR")
        self.assertNotIn(token, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))

    def test_redact_text_does_not_depend_on_github_error(self) -> None:
        token = "ghp_" + "R" * 36
        self.assertEqual(redact_text(f"a {token} b"), "a *** b")


if __name__ == "__main__":
    unittest.main()
