"""Регрессия P3-F1: error-принты обоих CLI-скриптов проходят через redact.

`publish_lessons.py` (HarnessError в __main__) и `extract_lesson.py`
(ExtractError в main) печатают текст исключения в stderr; текст может
содержать путь артефакта или тело HTTP-ответа GitHub API. Секрет-подобная
подстрока из окружения не должна попадать в stderr в сыром виде.

Запуск через subprocess, чтобы покрыть настоящий блок `__main__`.
Секреты генерируются в рантайме (никаких литералов).
"""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PUBLISH = ROOT / "scripts" / "publish_lessons.py"
EXTRACT = ROOT / "scripts" / "extract_lesson.py"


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


if __name__ == "__main__":
    unittest.main()
