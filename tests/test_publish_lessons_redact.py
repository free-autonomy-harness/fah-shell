"""Регрессия P2 №2+№3 аудита fah-shell: redact на записи EXPERIENCE.md и
на трёх traceback-точках publish_lessons.py.

- EXPERIENCE.md пишется через `redact_quarantine_text(render_experience(...))`
  (канон :237: env-секреты + паттерны + KEY=value), а не только
  `redact_secret_values`; env-секрет legacy-урока не попадает сырым в
  коммитимый индекс.
- `collect_garbage.gc_error_report` (:591), `cached_static_reason` (:760) и
  `publish` eligible-fallback (:1046) печатают traceback в stderr через
  `redact_quarantine_text(traceback.format_exc())`, а не `print_exc()`.

Секреты генерируются в рантайме (никаких литералов); нормальные данные
рендерятся/печатаются байт-в-байт как раньше.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.publish_lessons import (  # noqa: E402
    collect_garbage,
    load_validator,
    publish,
    render_experience,
)

WORK_SCRIPTS = ROOT / "scripts"
MEMORY = load_validator(WORK_SCRIPTS)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def valid_lesson(**updates) -> dict:
    data = {
        "id": "test-lesson",
        "target": "sandbox",
        "task_type": "frontend",
        "language": "typescript",
        "symptom": "Production отдаёт исходный index вместо dist",
        "cause": "Deploy-workflow отсутствовал",
        "action": "Ставить deploy-workflow scaffold-PR до merge",
        "verify_evidence": "external verify run упал на сломанном SHA, прошёл на фиксе",
        "evidence_contrast": "Без правила verify красный на run-1, с правилом — зелёный на merge SHA",
        "source_run": "run-1",
        "source_issue": 1,
        "provenance": {"run": "run-1", "issue": 1},
        "created_at": "2026-12-03T09:00:00Z",
        "ttl_days": 30,
        "outcomes": {"successes": 1},
    }
    data.update(updates)
    return data


class _RaisingEligibleMemory:
    """Обёртка validator: eligible_lessons падает RuntimeError с секретом."""

    def __init__(self, base, message: str, *, min_lessons: int = 1) -> None:
        self._base = base
        self._message = message
        self._min_lessons = min_lessons

    def __getattr__(self, name):
        return getattr(self._base, name)

    def eligible_lessons(self, lessons, *, now=None, report=None):
        if len(lessons) >= self._min_lessons:
            raise RuntimeError(self._message)
        return self._base.eligible_lessons(lessons, now=now, report=report)


class ExperienceRedactTest(unittest.TestCase):
    """P2 №2: env-секрет legacy-урока не попадает сырым в EXPERIENCE.md."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.snapshot = root / "memory" / "published.json"
        self.experience = root / "memory" / "EXPERIENCE.md"
        self.quarantine = root / "memory" / "quarantine"
        self.draft = root / "draft.json"

    def write_snapshot(self, lessons: list[dict]) -> str:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({"version": "old-version", "lessons": lessons})
        self.snapshot.write_text(text, encoding="utf-8")
        return text

    def run_publish(self, draft_lessons: list[dict]) -> dict:
        self.draft.write_text(
            json.dumps({"lessons": draft_lessons}), encoding="utf-8"
        )
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            now=NOW,
        )

    def test_experience_md_redacts_legacy_env_secret_key_value(self) -> None:
        secret = "topsecret-" + secrets.token_hex(12)
        legacy = valid_lesson(
            id="legacy-leak",
            symptom=f"env HARNESS_TEST_TOKEN={secret} leaked",
        )
        legacy.pop("evidence_contrast")
        snapshot_before = self.write_snapshot([legacy])
        with mock.patch.dict(os.environ, {"HARNESS_TEST_TOKEN": secret}):
            report = self.run_publish([])
        self.assertTrue(report["noop"])
        text = self.experience.read_text(encoding="utf-8")
        self.assertIn("## legacy-leak", text)
        self.assertNotIn(secret, text)
        self.assertIn("HARNESS_TEST_TOKEN=***", text)
        # Legacy-снапшот по-прежнему не переписывается (noop сохраняет байты).
        self.assertEqual(
            self.snapshot.read_text(encoding="utf-8"), snapshot_before
        )

    def test_experience_md_redacts_bare_env_secret_without_key_value(self) -> None:
        secret = "baresecret" + secrets.token_hex(12)
        legacy = valid_lesson(
            id="legacy-bare",
            symptom=f"token leaked {secret} in log",
        )
        legacy.pop("evidence_contrast")
        self.write_snapshot([legacy])
        with mock.patch.dict(os.environ, {"HARNESS_TEST_TOKEN": secret}):
            report = self.run_publish([])
        self.assertTrue(report["noop"])
        text = self.experience.read_text(encoding="utf-8")
        self.assertIn("## legacy-bare", text)
        self.assertNotIn(secret, text)
        self.assertIn("***", text)

    def test_experience_md_redacts_key_value_even_without_env(self) -> None:
        secret = "hunter2-" + secrets.token_hex(12)
        legacy = valid_lesson(
            id="legacy-key-value",
            symptom=f"config had DB_PASSWORD={secret} inline",
        )
        legacy.pop("evidence_contrast")
        self.write_snapshot([legacy])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNESS_TEST_TOKEN", None)
            report = self.run_publish([])
        self.assertTrue(report["noop"])
        text = self.experience.read_text(encoding="utf-8")
        self.assertIn("## legacy-key-value", text)
        self.assertNotIn(secret, text)
        self.assertIn("DB_PASSWORD=***", text)

    def test_experience_md_normal_output_byte_for_byte(self) -> None:
        report = self.run_publish(
            [valid_lesson(id="clean-one", evidence_contrast="contrast text")]
        )
        self.assertEqual(report["added"], ["clean-one"])
        expected = render_experience(
            json.loads(self.snapshot.read_text(encoding="utf-8"))["lessons"]
        )
        text = self.experience.read_text(encoding="utf-8")
        self.assertEqual(text, expected)
        self.assertNotIn("***", text)
        self.assertIn("- target: sandbox", text)


class TracebackRedactTest(unittest.TestCase):
    """P2 №3: три traceback-точки publish_lessons печатают redacted stderr."""

    @staticmethod
    def _secret(prefix: str = "trsecret") -> str:
        return prefix + secrets.token_hex(12)

    def test_gc_error_report_traceback_redacted(self) -> None:
        """collect_garbage :591 gc_error_report — сырой traceback не течёт."""
        secret = self._secret()
        stderr = io.StringIO()
        memory = _RaisingEligibleMemory(MEMORY, f"boom {secret}")
        with mock.patch.dict(os.environ, {"HARNESS_TEST_TOKEN": secret}):
            with contextlib.redirect_stderr(stderr):
                kept, report = collect_garbage(
                    [valid_lesson(id="keep-a")], memory=memory, now=NOW
                )
        logged = stderr.getvalue()
        self.assertIn("Traceback (most recent call last):", logged)
        self.assertIn("RuntimeError", logged)
        self.assertIn("***", logged)
        self.assertNotIn(secret, logged)
        self.assertEqual([item["id"] for item in kept], ["keep-a"])
        self.assertEqual(report["kept_by_reason"]["gc_error"], ["keep-a"])

    def test_cached_static_reason_traceback_redacted(self) -> None:
        """collect_garbage :760 cached_static_reason — секрет в traceback → ***."""
        secret = self._secret()
        expired = valid_lesson(
            id="cand-a",
            created_at="2026-01-01T00:00:00Z",
            ttl_days=30,
        )
        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ, {"HARNESS_TEST_TOKEN": secret}
        ), mock.patch(
            "scripts.publish_lessons.static_keep_reason",
            side_effect=RuntimeError(f"boom HARNESS_TEST_TOKEN={secret}"),
        ):
            with contextlib.redirect_stderr(stderr):
                kept, report = collect_garbage(
                    [expired], memory=MEMORY, now=NOW
                )
        logged = stderr.getvalue()
        self.assertIn("Traceback (most recent call last):", logged)
        self.assertIn("RuntimeError", logged)
        self.assertIn("***", logged)
        self.assertNotIn(secret, logged)
        self.assertEqual([item["id"] for item in kept], ["cand-a"])
        self.assertEqual(report["kept_by_reason"]["gc_error"], ["cand-a"])

    def test_publish_eligible_fallback_traceback_redacted(self) -> None:
        """publish :1046 eligible fallback — секрет в traceback → ***."""
        secret = self._secret()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        snapshot = root / "memory" / "published.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(
            json.dumps(
                {
                    "version": "old-version",
                    "lessons": [
                        valid_lesson(id="live-a", symptom="живой симптом"),
                        valid_lesson(id="live-b", symptom="другой симптом"),
                    ],
                }
            ),
            encoding="utf-8",
        )
        draft = root / "draft.json"
        draft.write_text(
            json.dumps(
                {
                    "lessons": [
                        valid_lesson(id="fresh-c", symptom="совсем новый симптом"),
                    ]
                }
            ),
            encoding="utf-8",
        )
        # min_lessons=2: падает только первый вызов publish по всему снапшоту;
        # collect_garbage зовёт eligible_lessons по одной записи — работает.
        memory = _RaisingEligibleMemory(
            MEMORY, f"eligible boom HARNESS_TEST_TOKEN={secret}", min_lessons=2
        )
        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ, {"HARNESS_TEST_TOKEN": secret}
        ), mock.patch(
            "scripts.publish_lessons.load_validator", return_value=memory
        ):
            with contextlib.redirect_stderr(stderr):
                report = publish(
                    draft_path=draft,
                    snapshot_path=snapshot,
                    quarantine_dir=root / "memory" / "quarantine",
                    work_scripts=WORK_SCRIPTS,
                    now=NOW,
                )
        logged = stderr.getvalue()
        self.assertIn("Traceback (most recent call last):", logged)
        self.assertIn("RuntimeError", logged)
        self.assertIn("***", logged)
        self.assertNotIn(secret, logged)
        self.assertIn("fresh-c", report["added"])

    def test_clean_traceback_unchanged_byte_for_byte(self) -> None:
        """Без секрета redacted traceback совпадает с исходным текстом."""
        from scripts.publish_lessons import redact_quarantine_text

        try:
            raise ValueError("ordinary failure")
        except ValueError:
            import traceback

            raw = traceback.format_exc()
        self.assertEqual(redact_quarantine_text(raw), raw)


if __name__ == "__main__":
    unittest.main()
