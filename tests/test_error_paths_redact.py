"""Регрессия P3-F1: error-принты обоих CLI-скриптов проходят через redact.

`publish_lessons.py` (HarnessError в __main__) и `extract_lesson.py`
(ExtractError в main) печатают текст исключения в stderr; текст может
содержать путь артефакта или тело HTTP-ответа GitHub API. Секрет-подобная
подстрока из окружения не должна попадать в stderr в сыром виде.

Запуск через subprocess, чтобы покрыть настоящий блок `__main__`.
Секреты генерируются в рантайме (никаких литералов).
"""
from __future__ import annotations

import contextlib
import io
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.publish_lessons import render_experience  # noqa: E402

PUBLISH = ROOT / "scripts" / "publish_lessons.py"
EXTRACT = ROOT / "scripts" / "extract_lesson.py"


class _ExplodingValue:
    """Значение, чей __str__ кидает исключение с секретом в тексте."""

    def __init__(self, message: str) -> None:
        self._message = message

    def __str__(self) -> str:
        raise ValueError(self._message)


class ErrorPathsRedactTest(unittest.TestCase):
    """Секрет в сообщении об ошибке редактируется до stderr."""

    @staticmethod
    def _runtime_secret(prefix: str) -> str:
        return prefix + secrets.token_hex(16)

    def test_publish_lessons_error_stderr_redacted(self) -> None:
        """publish: HarnessError с секретом в пути → в stderr `***`, не сырое значение."""
        secret = self._runtime_secret("sk-")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / f"draft-{secret}.json"
            env = {**os.environ, "FAH_TEST_REDACT_TOKEN": secret}
            proc = subprocess.run(
                [
                    sys.executable, str(PUBLISH), "publish",
                    "--draft", str(draft),
                    "--snapshot", str(root / "snapshot.json"),
                    "--quarantine", str(root / "quarantine"),
                ],
                capture_output=True, text=True, env=env,
            )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)
        self.assertIn("***", proc.stderr)
        self.assertNotIn(secret, proc.stderr)

    def test_extract_lesson_error_stderr_redacted(self) -> None:
        """extract: ExtractError с секретом в пути артефакта → `***`, не сырьё."""
        secret = self._runtime_secret("ghp_")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / f"artifact-{secret}"
            env = {**os.environ, "FAH_TEST_REDACT_SECRET": secret}
            proc = subprocess.run(
                [
                    sys.executable, str(EXTRACT),
                    "--artifact-dir", str(artifact),
                    "--out", str(root / "draft.json"),
                ],
                capture_output=True, text=True, env=env,
            )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)
        self.assertIn("***", proc.stderr)
        self.assertNotIn(secret, proc.stderr)

    def test_publish_lessons_render_warning_redacted(self) -> None:
        """render_experience: исключение рендера с секретом → warning с `***`."""
        secret = self._runtime_secret("ghp_")
        broken = {"id": "broken", "evidence_contrast": _ExplodingValue(secret)}
        valid = {
            "id": "ok-one",
            "target": "sandbox",
            "task_type": "frontend",
            "symptom": "symptom",
            "action": "action",
            "evidence_contrast": "contrast",
        }
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            text = render_experience([broken, valid])
        logged = stderr.getvalue()
        self.assertIn("warning: skipping unrenderable lesson record", logged)
        self.assertIn("***", logged)
        self.assertNotIn(secret, logged)
        self.assertIn("## ok-one", text)
        self.assertNotIn("## broken", text)

    def test_publish_lessons_render_warning_redacts_env_secret(self) -> None:
        """render_experience: env-секрет в тексте исключения тоже маскируется."""
        secret = self._runtime_secret("plain")
        broken = {"id": "broken", "evidence_contrast": _ExplodingValue(f"boom {secret}")}
        stderr = io.StringIO()
        previous = os.environ.get("FAH_TEST_WARNING_TOKEN")
        os.environ["FAH_TEST_WARNING_TOKEN"] = secret
        try:
            with contextlib.redirect_stderr(stderr):
                render_experience([broken])
        finally:
            if previous is None:
                os.environ.pop("FAH_TEST_WARNING_TOKEN", None)
            else:
                os.environ["FAH_TEST_WARNING_TOKEN"] = previous
        logged = stderr.getvalue()
        self.assertIn("***", logged)
        self.assertNotIn(secret, logged)


if __name__ == "__main__":
    unittest.main()
