"""P3/P4 аудит fah-shell (post-merge #92/#93): publish_lessons отстал от
канона extract_lesson — разбор JSON пода и артефакта facts.

Что проверяется:
- facts: враждебный meta.json (вложенность ~994, где json.loads ещё
  проходит, а рекурсивная redaction падает RecursionError; symlink;
  oversized > MAX_JSON_FILE_BYTES) и non-list attempts (int) дают
  контролируемую HarnessError/пропуск, а не сырой traceback;
- facts: symlink/oversized usage*.json пропускаются, как в extract_lesson;
- publish: draft/snapshot с non-standard JSON (NaN/Infinity) отклоняются
  HarnessError (раньше NaN уезжал в карантин/снапшот невалидным JSON), а
  вложенность глубже MAX_JSON_DEPTH — контролируемая ошибка до рекурсивной
  редакции.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.publish_lessons import (  # noqa: E402
    MAX_JSON_DEPTH,
    MAX_JSON_FILE_BYTES,
    facts,
    load_validator,
    publish,
)
from scripts.shell_support import HarnessError  # noqa: E402

WORK_SCRIPTS = ROOT / "scripts"
MEMORY = load_validator(WORK_SCRIPTS)


def valid_lesson(**updates) -> dict:
    data = {
        "id": "test-lesson",
        "target": "sandbox",
        "task_type": "frontend",
        "language": "typescript",
        "symptom": "symptom text",
        "cause": "cause text",
        "action": "action text",
        "verify_evidence": "verify evidence text",
        "evidence_contrast": "before -> after contrast",
        "source_run": "run-1",
        "source_issue": 1,
        "provenance": {"run": "run-1", "issue": 1},
        "created_at": "2026-12-03T09:00:00Z",
        "ttl_days": 30,
        "outcomes": {"successes": 1},
    }
    data.update(updates)
    return data


class _StubGitHub:
    """Артефакт в памяти: meta задаётся текстом/чтением из prepare()."""

    def __init__(self, prepare) -> None:
        self._prepare = prepare

    def get_workflow_run(self, repo, run_id):
        return {"conclusion": "success", "name": "agent sandbox issue-1"}

    def download_artifact_named(self, repo, run_id, name, dest):
        dest.mkdir(parents=True, exist_ok=True)
        self._prepare(dest)
        return dest


def _facts_with(prepare, tmp: Path) -> dict:
    return facts(
        gh=_StubGitHub(prepare),
        work_repo="org/repo",
        run_id=123,
        out_path=tmp / "facts.json",
    )


def _deep_json_text(depth: int) -> str:
    """JSON-текст, который json.loads принимает, но рекурсия на нём глубока."""
    return '{"status": "ok", "attempts": [], "error": ' + (
        '{"k":' * depth + "1" + "}" * depth
    ) + "}"


class FactsHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)

    def test_non_list_attempts_is_controlled(self) -> None:
        # Раньше meta.attempts=5 давало TypeError: 'int' object is not iterable
        # в обоих циклах facts (сырой traceback в CLI).
        def prepare(dest: Path) -> None:
            (dest / "meta.json").write_text(
                json.dumps({"status": "ok", "attempts": 5}), encoding="utf-8"
            )

        report = _facts_with(prepare, self.tmp)
        self.assertEqual(report["attempts"], [])
        self.assertEqual(report["verify_checks"], [])

    def test_deep_meta_is_harness_error_not_recursion_escape(self) -> None:
        # 994 уровня: json.loads ещё проходит, redact_quarantine_value падал
        # RecursionError мимо HarnessError. Теперь — fail-closed HarnessError.
        depth = 994
        self.assertGreater(depth, MAX_JSON_DEPTH)
        self.assertIsInstance(json.loads(_deep_json_text(depth)), dict)

        def prepare(dest: Path) -> None:
            (dest / "meta.json").write_text(_deep_json_text(depth), encoding="utf-8")

        with self.assertRaises(HarnessError) as ctx:
            _facts_with(prepare, self.tmp)
        self.assertNotIsInstance(ctx.exception, RecursionError)
        self.assertIn("nested deeper", str(ctx.exception))

    def test_symlink_meta_is_harness_error(self) -> None:
        outside = self.tmp / "outside-meta.json"
        outside.write_text(
            json.dumps({"status": "ok", "attempts": []}), encoding="utf-8"
        )

        def prepare(dest: Path) -> None:
            (dest / "meta.json").symlink_to(outside)

        with self.assertRaises(HarnessError):
            _facts_with(prepare, self.tmp)

    def test_symlink_and_oversized_usage_are_skipped(self) -> None:
        outside = self.tmp / "outside-usage.json"
        outside.write_text(
            json.dumps({"model": "evil-model", "api_calls": 999}),
            encoding="utf-8",
        )

        def prepare(dest: Path) -> None:
            (dest / "meta.json").write_text(
                json.dumps({"status": "ok", "attempts": []}), encoding="utf-8"
            )
            (dest / "usage-evil.json").symlink_to(outside)
            (dest / "usage-big.json").write_text(
                '{"model": "big", "pad": "' + "a" * (MAX_JSON_FILE_BYTES + 10) + '"}',
                encoding="utf-8",
            )
            (dest / "usage-ok.json").write_text(
                json.dumps({"model": "ok-model", "api_calls": 1}), encoding="utf-8"
            )

        report = _facts_with(prepare, self.tmp)
        self.assertEqual([row["file"] for row in report["usage"]], ["usage-ok.json"])
        self.assertNotIn("evil-model", json.dumps(report))

    def test_oversized_meta_is_harness_error(self) -> None:
        with mock.patch("scripts.publish_lessons.MAX_JSON_FILE_BYTES", 128):
            def prepare(dest: Path) -> None:
                (dest / "meta.json").write_text(
                    '{"status": "ok", "attempts": [], "pad": "' + "a" * 200 + '"}',
                    encoding="utf-8",
                )

            with self.assertRaises(HarnessError) as ctx:
                _facts_with(prepare, self.tmp)
        self.assertIn("too large", str(ctx.exception))


class PublishStrictJsonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        root = Path(self.tmp_obj.name)
        self.draft = root / "draft.json"
        self.snapshot = root / "memory" / "published.json"
        self.quarantine = root / "memory" / "quarantine"
        self.report = root / "report.json"

    def _publish(self) -> dict:
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            report_path=self.report,
        )

    def test_nan_in_draft_is_harness_error(self) -> None:
        # Раньше NaN из draft уезжал литералом NaN в карантин (невалидный
        # строгий JSON в artifact на 30 дней) и/или в снапшот.
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson(extra=float("nan"))]}),
            encoding="utf-8",
        )
        with self.assertRaises(HarnessError):
            self._publish()
        self.assertFalse(self.quarantine.exists())
        self.assertFalse(self.snapshot.exists())

    def test_nan_in_snapshot_is_harness_error(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps(
                {
                    "version": "v0",
                    "lessons": [valid_lesson(id="legacy", extra=float("inf"))],
                }
            ),
            encoding="utf-8",
        )
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson(id="new-one")]}), encoding="utf-8"
        )
        with self.assertRaises(HarnessError):
            self._publish()

    def test_draft_nested_deeper_than_limit_is_harness_error(self) -> None:
        # 150 уровней: json.loads проходит, но MAX_JSON_DEPTH=100 отсекает
        # до рекурсивной редакции (как extract_lesson).
        inner = '[{"k":' * 150 + "1" + "}]" * 150
        raw = (
            '{"lessons": ['
            + json.dumps(valid_lesson())[:-1]
            + ', "junk": '
            + inner
            + "}]}"
        )
        self.draft.write_text(raw, encoding="utf-8")
        with self.assertRaises(HarnessError) as ctx:
            self._publish()
        self.assertIn("nested deeper", str(ctx.exception))

    def test_snapshot_nested_deeper_than_limit_is_harness_error(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        inner = '[{"k":' * 150 + "1" + "}]" * 150
        raw = (
            '{"version": "v0", "lessons": ['
            + json.dumps(valid_lesson())[:-1]
            + ', "junk": '
            + inner
            + "}]}"
        )
        self.snapshot.write_text(raw, encoding="utf-8")
        self.draft.write_text(json.dumps({"lessons": []}), encoding="utf-8")
        with self.assertRaises(HarnessError) as ctx:
            self._publish()
        self.assertIn("nested deeper", str(ctx.exception))

    def test_symlink_draft_is_harness_error(self) -> None:
        outside = Path(self.tmp_obj.name) / "outside-draft.json"
        outside.write_text(
            json.dumps({"lessons": [valid_lesson()]}), encoding="utf-8"
        )
        self.draft.symlink_to(outside)
        with self.assertRaises(HarnessError):
            self._publish()


if __name__ == "__main__":
    unittest.main()
