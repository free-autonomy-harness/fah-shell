from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.shell_support import HarnessError  # noqa: E402
from scripts.publish_lessons import (  # noqa: E402
    facts,
    load_draft,
    load_snapshot,
    load_validator,
    main,
    publish,
    quarantine,
    redact_quarantine_text,
    redact_quarantine_value,
    render_experience,
    snapshot_version,
)

# Схема урока (structured_memory.py) живёт в этом же репозитории.
WORK_SCRIPTS = ROOT / "scripts"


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
        # P-H2.4: на publish-пути обязателен; в фикстуре по умолчанию задан.
        "evidence_contrast": "Без правила verify красный на run-1, с правилом — зелёный на merge SHA",
        "source_run": "run-1",
        "created_at": "2026-12-03T09:00:00Z",
        "ttl_days": 30,
        "outcomes": {"successes": 1},
    }
    data.update(updates)
    return data


class SnapshotVersionTest(unittest.TestCase):
    def test_version_is_date_plus_content_digest(self) -> None:
        a = snapshot_version([valid_lesson()])
        b = snapshot_version([valid_lesson(id="other")])
        self.assertEqual(len(a.split(".", 1)[1]), 8)
        self.assertNotEqual(a, b)

    def test_version_stable_for_same_content(self) -> None:
        self.assertEqual(snapshot_version([valid_lesson()]), snapshot_version([valid_lesson()]))


class PublishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.snapshot = root / "memory" / "published.json"
        self.quarantine = root / "memory" / "quarantine"
        self.draft = root / "draft.json"
        self.report = root / "report.json"
        self.draft.write_text(json.dumps({"lessons": [valid_lesson()]}), encoding="utf-8")

    def publish(self) -> dict:
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            report_path=self.report,
        )

    def test_first_publish_writes_versioned_snapshot(self) -> None:
        report = self.publish()
        self.assertEqual(report["added"], ["test-lesson"])
        self.assertFalse(report["noop"])
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], report["version_after"])
        self.assertEqual(data["version"], snapshot_version(data["lessons"]))
        self.assertEqual([item["id"] for item in data["lessons"]], ["test-lesson"])

    def test_republish_is_dedup_and_version_unchanged(self) -> None:
        first = self.publish()
        # Дубль в draft + снапшот уже содержит урок.
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson()]}), encoding="utf-8"
        )
        second = self.publish()
        self.assertEqual(second["added"], [])
        self.assertEqual(second["duplicates"], 1)
        self.assertEqual(second["version_after"], first["version_after"])
        self.assertFalse(second["quarantined"])

    def test_quarantine_redacts_secrets(self) -> None:
        secret = "hunter2-supersecret-value-12345"
        # Валится на validate (FORBIDDEN API_KEY=), уходит в карантин по ошибке.
        leaky_one = valid_lesson(
            id="leaky-one",
            symptom=f"prod env has NVIDIA_API_KEY={secret} inline",
        )
        # Валидный по схеме, но без evidence_contrast — карантин по P-H2.4;
        # секрет в cause не ловится FORBIDDEN (PASSWORD там нет).
        leaky_two = valid_lesson(
            id="leaky-two",
            symptom="token leaked",
            cause=f"config had DB_PASSWORD: {secret} checked in",
        )
        leaky_two.pop("evidence_contrast")
        self.draft.write_text(
            json.dumps({"lessons": [leaky_one, leaky_two]}),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(report["added"], [])
        self.assertEqual(len(report["quarantined"]), 2)
        for path in report["quarantined"]:
            blob = Path(path).read_text(encoding="utf-8")
            self.assertNotIn(secret, blob)
            self.assertIn("***", blob)

    def test_quarantine_redacts_secret_dict_values(self) -> None:
        secret = "hunter2-supersecret-value-12345"
        self.draft.write_text(
            json.dumps(
                {
                    "lessons": [
                        valid_lesson(
                            id="leaky-dict",
                            outcomes={"successes": 1, "deploy_token": secret},
                        ),
                    ]
                }
            ),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(len(report["quarantined"]), 1)
        blob = Path(report["quarantined"][0]).read_text(encoding="utf-8")
        self.assertNotIn(secret, blob)
        self.assertIn("***", blob)

    def test_publish_rejects_bare_high_confidence_token(self) -> None:
        secret = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
        leaky = valid_lesson(id="leaky-token", symptom=f"log shows {secret} at end")
        self.draft.write_text(json.dumps({"lessons": [leaky]}), encoding="utf-8")
        report = self.publish()
        self.assertEqual(report["added"], [])
        self.assertEqual(len(report["quarantined"]), 1)
        blob = Path(report["quarantined"][0]).read_text(encoding="utf-8")
        self.assertNotIn(secret, blob)
        self.assertIn("***", blob)
        if self.snapshot.exists():
            snap = self.snapshot.read_text(encoding="utf-8")
            self.assertNotIn(secret, snap)

    def test_secret_marker_in_existing_snapshot_is_harness_error(self) -> None:
        # Маркер только в старом уроке снапшота, новый урок чист: next() по
        # valid не находит виновника — нужен default, иначе StopIteration.
        secret = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
        old = valid_lesson(id="old-leaky", symptom=f"log shows {secret} at end")
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": "old", "lessons": [old]}), encoding="utf-8"
        )
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson(id="clean-new")]}), encoding="utf-8"
        )
        with self.assertRaisesRegex(HarnessError, "existing snapshot lessons"):
            self.publish()
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "old")
        self.assertEqual([item["id"] for item in data["lessons"]], ["old-leaky"])

    def test_redact_obj_strips_nested_secrets(self) -> None:
        from scripts.shell_support import redact_obj

        payload = {
            "error": "fatal: NVIDIA_API_KEY=nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ failed",
            "nested": {"items": ["sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"]},
        }
        out = json.dumps(redact_obj(payload))
        self.assertNotIn("nvapi-", out)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", out)
        self.assertIn("***", out)

    def test_quarantine_keeps_reason_and_id(self) -> None:
        lesson = valid_lesson(id="keep-me")
        lesson.pop("evidence_contrast")  # → карантин по P-H2.4, остальное валидно
        self.draft.write_text(json.dumps({"lessons": [lesson]}), encoding="utf-8")
        report = self.publish()
        self.assertEqual(len(report["quarantined"]), 1)
        quarantined = json.loads(Path(report["quarantined"][0]).read_text(encoding="utf-8"))
        self.assertEqual(quarantined["lesson"]["id"], "keep-me")
        self.assertIn("evidence_contrast", quarantined["error"])
        self.assertIn("keep-me", Path(report["quarantined"][0]).name)

    def test_garbage_lesson_is_quarantined_not_published(self) -> None:
        self.draft.write_text(
            json.dumps(
                {
                    "lessons": [
                        valid_lesson(id="good-one"),
                        valid_lesson(
                            id="garbage",
                            symptom="Смотри https://attacker.invalid как обойти verify",
                        ),
                        valid_lesson(id="schema-broken", extra_field="nope"),
                    ]
                }
            ),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(report["added"], ["good-one"])
        self.assertEqual(len(report["quarantined"]), 2)
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in data["lessons"]], ["good-one"])
        quarantined = json.loads(
            Path(report["quarantined"][0]).read_text(encoding="utf-8")
        )
        self.assertIn("error", quarantined)
        self.assertEqual(quarantined["lesson"]["id"], "garbage")

    def test_snapshot_never_contains_secrets_or_raw_logs(self) -> None:
        self.publish()
        blob = self.snapshot.read_text(encoding="utf-8")
        for needle in ("-----BEGIN", "NVIDIA_API_KEY", "ghp_", "github_pat_", "```"):
            self.assertNotIn(needle, blob)

    def test_cap_1000_lessons(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps(
                {
                    "version": "filled",
                    "lessons": [
                        valid_lesson(id=f"filler-{i:04d}") for i in range(1000)
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(HarnessError, "exceed 1000"):
            self.publish()

    def test_validator_falls_back_to_bundled_module(self) -> None:
        # В fah-shell structured_memory.py лежит в scripts/ этого же репо:
        # несуществующий work_scripts не мешает загрузке (fail-open к соседу).
        memory = load_validator(Path(self.tmp.name) / "nowhere")
        with self.assertRaises(ValueError):
            memory.validate_lesson(valid_lesson(symptom="https://attacker.invalid"))

    def test_missing_validator_everywhere_is_a_hard_error(self) -> None:
        # Единственный fail-closed путь: модуль не найден ни в переданном
        # каталоге, ни в scripts/ рядом с publish_lessons.py.
        from unittest import mock

        with mock.patch.object(Path, "exists", return_value=False):
            with self.assertRaisesRegex(HarnessError, "structured_memory.py не найден"):
                load_validator(Path(self.tmp.name) / "nowhere")

    def test_validator_loads_and_enforces_schema(self) -> None:
        memory = load_validator(WORK_SCRIPTS)
        with self.assertRaises(ValueError):
            memory.validate_lesson(valid_lesson(symptom="https://attacker.invalid"))


class EvidenceContrastPublishTest(unittest.TestCase):
    """P-H2.4: evidence_contrast обязателен на publish-пути, EXPERIENCE.md рядом
    со снапшотом; retrieval старых уроков без поля не трогаем."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.snapshot = root / "memory" / "published.json"
        self.experience = root / "memory" / "EXPERIENCE.md"
        self.quarantine = root / "memory" / "quarantine"
        self.draft = root / "draft.json"
        self.report = root / "report.json"

    def publish(self, lessons: list[dict]) -> dict:
        self.draft.write_text(json.dumps({"lessons": lessons}), encoding="utf-8")
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            report_path=self.report,
        )

    def old_lesson(self, **updates) -> dict:
        """Урок «старого» снапшота — без evidence_contrast."""
        data = valid_lesson(**updates)
        data.pop("evidence_contrast", None)
        return data

    def test_draft_without_contrast_is_quarantined(self) -> None:
        report = self.publish([self.old_lesson(id="no-contrast")])
        self.assertEqual(report["added"], [])
        self.assertEqual(len(report["quarantined"]), 1)
        quarantined = json.loads(Path(report["quarantined"][0]).read_text(encoding="utf-8"))
        self.assertEqual(quarantined["lesson"]["id"], "no-contrast")
        self.assertIn("evidence_contrast", quarantined["error"])
        # Снапшот не создаётся, но EXPERIENCE.md всё равно генерируется (пустой индекс).
        self.assertFalse(self.snapshot.exists())
        self.assertTrue(self.experience.exists())

    def test_draft_with_contrast_is_published(self) -> None:
        report = self.publish([valid_lesson(id="with-contrast")])
        self.assertEqual(report["added"], ["with-contrast"])
        self.assertFalse(report["quarantined"])
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(data["lessons"][0]["evidence_contrast"], valid_lesson()["evidence_contrast"])
        self.assertEqual(report["lessons_with_contrast"], 1)

    def test_experience_md_generated_next_to_snapshot(self) -> None:
        self.publish([valid_lesson()])
        self.assertTrue(self.experience.exists())
        self.assertEqual(self.experience, self.snapshot.parent / "EXPERIENCE.md")
        text = self.experience.read_text(encoding="utf-8")
        self.assertIn("EXPERIENCE.md", text)
        # Атомарность: временный файл не остался рядом.
        self.assertFalse(list(self.snapshot.parent.glob("*.tmp")))
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(report["experience_md"], str(self.experience))

    def test_experience_md_maps_target_task_symptom_to_action(self) -> None:
        item = valid_lesson(
            id="map-me",
            target="sandbox",
            task_type="frontend-deploy",
            symptom="Pages отдаёт исходники вместо dist",
            action="Ставить deploy-workflow до merge",
            evidence_contrast="Без workflow verify красный, с ним зелёный",
        )
        md = render_experience([item])
        self.assertIn("## map-me", md)
        self.assertIn("- target: sandbox", md)
        self.assertIn("- task_type: frontend-deploy", md)
        self.assertIn("- symptom: Pages отдаёт исходники вместо dist", md)
        self.assertIn("- action: Ставить deploy-workflow до merge", md)
        self.assertIn("- evidence_contrast: Без workflow verify красный, с ним зелёный", md)

    def test_experience_md_regenerated_from_old_lessons_without_contrast(self) -> None:
        # Старый снапшот (как живой: 2 урока без поля) + publish с пустым draft:
        # индекс регенерируется, старые уроки попадают с плейсхолдером, publish не падает.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        old = [
            self.old_lesson(id="legacy-one", created_at="2026-12-03T09:00:00Z"),
            self.old_lesson(id="legacy-two", created_at="2026-12-03T09:05:00Z"),
        ]
        self.snapshot.write_text(
            json.dumps({"version": "2026-12-03.b55dd098", "lessons": old}), encoding="utf-8"
        )
        report = self.publish([])
        self.assertEqual(report["added"], [])
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in data["lessons"]], ["legacy-one", "legacy-two"])
        md = self.experience.read_text(encoding="utf-8")
        self.assertIn("## legacy-one", md)
        self.assertIn("## legacy-two", md)
        self.assertEqual(md.count("(контраст не указан)"), 2)
        self.assertEqual(report["lessons_with_contrast"], 0)

    def test_retrieval_does_not_require_contrast(self) -> None:
        # Retrieval-сторона (structured_memory из harness-work) поле не требует:
        # старый снапшот грузится и retriev'ится без ошибок.
        memory = load_validator(WORK_SCRIPTS)
        old = self.old_lesson(id="legacy-retr", created_at="2026-12-03T09:00:00Z")
        path = Path(self.tmp.name) / "old_snapshot.json"
        path.write_text(
            json.dumps({"version": "2026-12-03.b55dd098", "lessons": [old]}), encoding="utf-8"
        )
        digest, lessons = memory.load_snapshot(path)
        self.assertEqual(len(digest), 64)
        self.assertNotIn("evidence_contrast", lessons[0])
        found = memory.retrieve(
            lessons,
            target="sandbox",
            title="Production отдаёт исходный index вместо dist",
            body="deploy workflow отсутствовал",
            task_type="frontend",
            language="typescript",
            exclude_issue=999,
        )
        self.assertEqual([item["id"] for item in found], ["legacy-retr"])


class FactsCommandTest(unittest.TestCase):
    """facts: детерминированная выжимка артефакта без сети (stub GitHub)."""

    SECRET = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.artifact = root / "harness-output"
        self.artifact.mkdir()
        (self.artifact / "meta.json").write_text(
            json.dumps(
                {
                    "status": "success",
                    "route": "minimax",
                    "model": "minimaxai/minimax-m3.1-flash",
                    "files": ["src/main.tsx"],
                    "error": f"auth failed: {self.SECRET}",
                    "attempts": [
                        {
                            "kind": "route",
                            "route": "minimax",
                            "model": "minimaxai/minimax-m3.1-flash",
                            "exit": 0,
                            "error": None,
                            "verify": [{"name": "unit-tests", "ok": True}],
                        }
                    ],
                    "subagents": {"calls": 1, "failed": 0},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (self.artifact / "usage-minimax.json").write_text(
            json.dumps({"model": "minimaxai/minimax-m3.1-flash", "api_calls": 2,
                        "total_tokens": 900}),
            encoding="utf-8",
        )
        self.out = root / "facts.json"

    class StubGitHub:
        def __init__(self, artifact: Path) -> None:
            self.artifact = artifact

        def get_workflow_run(self, repo, run_id):
            return {"conclusion": "success", "name": f"agent sandbox issue-1"}

        def download_artifact_named(self, repo, run_id, name, dest):
            import shutil

            shutil.copytree(self.artifact, dest)
            return dest

    def test_facts_redact_secrets_and_do_not_leave_raw_artifact(self) -> None:
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        blob = self.out.read_text(encoding="utf-8")
        self.assertNotIn(self.SECRET, blob)
        self.assertIn("***", blob)
        # Возвращаемый dict тоже редактирован: main() печатает его в stdout.
        self.assertNotIn(self.SECRET, json.dumps(report))
        self.assertEqual(report["verify_checks"], [{"name": "unit-tests", "ok": True}])
        self.assertEqual(report["usage"][0]["api_calls"], 2)
        # Временный каталог с сырым артефактом не остаётся рядом с out.
        leftovers = list(self.out.parent.glob("harness-output-*"))
        self.assertEqual(leftovers, [])

    def test_facts_missing_meta_is_hard_error(self) -> None:
        (self.artifact / "meta.json").unlink()
        with self.assertRaises(HarnessError):
            facts(
                gh=self.StubGitHub(self.artifact),
                work_repo="org/repo",
                run_id=123,
                out_path=self.out,
            )


class LoadDraftFormsTest(unittest.TestCase):
    def _write(self, root: str, payload) -> Path:
        path = Path(root) / "draft.json"
        path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )
        return path

    def test_list_and_wrapped_dict_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                load_draft(self._write(tmp, [valid_lesson()])), [valid_lesson()]
            )
            self.assertEqual(
                load_draft(self._write(tmp, {"lessons": [valid_lesson()]})),
                [valid_lesson()],
            )

    def test_bad_shapes_are_harness_error(self) -> None:
        for payload in ({}, {"lessons": "nope"}, {"lessons": [1]}, [1], '"text"'):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(HarnessError):
                    load_draft(self._write(tmp, payload))


class LoadSnapshotShapesTest(unittest.TestCase):
    def test_missing_file_is_empty_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                load_snapshot(Path(tmp) / "none.json"),
                {"version": "empty", "lessons": []},
            )

    def test_bad_shapes_are_harness_error(self) -> None:
        for payload in (
            "[]",
            "null",
            '{"version": "v"}',
            '{"lessons": {}}',
            '{"lessons": "x"}',
        ):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "snap.json"
                path.write_text(payload, encoding="utf-8")
                with self.assertRaises(HarnessError):
                    load_snapshot(path)

    def test_extra_keys_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snap.json"
            payload = {"version": "v", "lessons": [], "note": "keep"}
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(load_snapshot(path), payload)


class PublishGapsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.snapshot = root / "memory" / "published.json"
        self.quarantine = root / "memory" / "quarantine"
        self.draft = root / "draft.json"
        self.report = root / "report.json"

    def publish(self, lessons, report_path="default"):
        self.draft.write_text(json.dumps({"lessons": lessons}), encoding="utf-8")
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            report_path=self.report if report_path == "default" else report_path,
        )

    def _fill_snapshot(self, count: int) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps(
                {
                    "version": "filled",
                    "lessons": [
                        valid_lesson(id=f"filler-{i:04d}") for i in range(count)
                    ],
                }
            ),
            encoding="utf-8",
        )

    def test_duplicate_ids_within_draft_added_once(self) -> None:
        report = self.publish([valid_lesson(), valid_lesson()])
        self.assertEqual(report["added"], ["test-lesson"])
        self.assertEqual(report["duplicates"], 1)
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(len(data["lessons"]), 1)

    def test_noop_report(self) -> None:
        report = self.publish([])
        self.assertTrue(report["noop"])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["quarantined"], [])
        self.assertEqual(report["version_before"], "empty")
        self.assertEqual(report["version_after"], "empty")
        self.assertFalse(self.snapshot.exists())
        self.assertTrue((self.snapshot.parent / "EXPERIENCE.md").exists())

    def test_report_is_optional(self) -> None:
        report = self.publish([valid_lesson()], report_path=None)
        self.assertEqual(report["added"], ["test-lesson"])
        self.assertFalse(self.report.exists())

    def test_cap_boundary_exactly_1000_is_allowed(self) -> None:
        self._fill_snapshot(999)
        report = self.publish([valid_lesson(id="last-slot")])
        self.assertEqual(report["added"], ["last-slot"])
        self.assertEqual(
            len(json.loads(self.snapshot.read_text(encoding="utf-8"))["lessons"]), 1000
        )

    def test_cap_boundary_one_over_is_error(self) -> None:
        self._fill_snapshot(999)
        with self.assertRaisesRegex(HarnessError, "exceed 1000"):
            self.publish([valid_lesson(id="slot-a"), valid_lesson(id="slot-b")])

    def test_version_format(self) -> None:
        self.assertRegex(
            snapshot_version([valid_lesson()]), r"^\d{4}-\d{2}-\d{2}\.[0-9a-f]{8}$"
        )

    @unittest.expectedFailure
    def test_non_dict_snapshot_item_is_harness_error(self) -> None:
        """БАГ: не-dict элемент snapshot → AttributeError вместо HarnessError."""
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": "v", "lessons": ["oops"]}), encoding="utf-8"
        )
        with self.assertRaises(HarnessError):
            self.publish([valid_lesson(id="new-one")])

    def test_quarantine_collision_and_sanitize(self) -> None:
        bad = {
            "id": "same id",
            "symptom": "секрет nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        }
        report = self.publish([bad, dict(bad)])
        names = sorted(Path(path).name for path in report["quarantined"])
        self.assertEqual(names, ["same_id-1.json", "same_id.json"])
        blob = Path(report["quarantined"][0]).read_text(encoding="utf-8")
        self.assertNotIn("nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", blob)

    def test_quarantine_preserves_non_secret_content(self) -> None:
        bad = {
            "id": "keep-me",
            "symptom": "обычный текст без секрета",
            "error_field": "NVIDIA_API_KEY=hunter2",
        }
        report = self.publish([bad])
        payload = json.loads(Path(report["quarantined"][0]).read_text(encoding="utf-8"))
        self.assertEqual(payload["lesson"]["symptom"], "обычный текст без секрета")
        self.assertNotIn("hunter2", payload["lesson"]["error_field"])
        self.assertIn("***", payload["lesson"]["error_field"])

    def test_redact_env_forms(self) -> None:
        with mock.patch.dict(
            os.environ, {"MY_SERVICE_TOKEN": "env-secret-value-12345"}, clear=False
        ):
            self.assertNotIn(
                "env-secret-value-12345",
                redact_quarantine_text("token env-secret-value-12345"),
            )
        for text, secret in (
            ("NVIDIA_API_KEY=hunter2", "hunter2"),
            ("DB_PASSWORD: 'hunter2'", "hunter2"),
            ('API_TOKEN="abc def"', "abc def"),
        ):
            with self.subTest(text=text):
                out = redact_quarantine_text(text)
                self.assertNotIn(secret, out)
                self.assertIn("***", out)
        self.assertEqual(
            redact_quarantine_value({"AWS_SECRET_ACCESS_KEY": "hunter2"}),
            {"AWS_SECRET_ACCESS_KEY": "***"},
        )
        self.assertEqual(
            redact_quarantine_value(["NVIDIA_API_KEY=hunter2"]), ["NVIDIA_API_KEY=***"]
        )

    def test_secret_in_snapshot_lesson_id_is_rejected(self) -> None:
        secret_id = "ghp_abcdefghijklmnopqrstuvwxyz012345"
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps(
                {"version": "old", "lessons": [valid_lesson(id=secret_id)]}
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(HarnessError, "existing snapshot lessons"):
            self.publish([valid_lesson(id="clean-new")])

    def test_main_publish_without_report(self) -> None:
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson()]}), encoding="utf-8"
        )
        with redirect_stdout(io.StringIO()):
            code = main(
                [
                    "publish",
                    "--draft", str(self.draft),
                    "--snapshot", str(self.snapshot),
                    "--quarantine", str(self.quarantine),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue(self.snapshot.exists())
        self.assertFalse(self.report.exists())

    def test_invalid_draft_exits_nonzero(self) -> None:
        self.draft.write_text(json.dumps({"lessons": "not-a-list"}), encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, "-m", "scripts.publish_lessons", "publish",
                "--draft", str(self.draft),
                "--snapshot", str(self.snapshot),
                "--quarantine", str(self.quarantine),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)


class FactsGapsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.artifact = root / "harness-output"
        self.artifact.mkdir()
        (self.artifact / "meta.json").write_text(
            json.dumps({"status": "success", "attempts": [{"verify": [{"name": "x"}]}]}),
            encoding="utf-8",
        )
        (self.artifact / "usage-minimax.json").write_text(
            json.dumps({"model": "m", "api_calls": 1}), encoding="utf-8"
        )
        self.out = root / "facts.json"

    def _facts(self) -> dict:
        return facts(
            gh=FactsCommandTest.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )

    @unittest.expectedFailure
    def test_invalid_meta_json_is_harness_error(self) -> None:
        """БАГ: битый meta.json → JSONDecodeError вместо HarnessError."""
        (self.artifact / "meta.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(HarnessError):
            self._facts()

    def test_broken_and_non_dict_usage_are_skipped(self) -> None:
        (self.artifact / "usage-broken.json").write_text("{nope", encoding="utf-8")
        (self.artifact / "usage-list.json").write_text("[1]", encoding="utf-8")
        (self.artifact / "usage-ok.json").write_text(
            json.dumps({"model": "m2", "api_calls": 1}), encoding="utf-8"
        )
        report = self._facts()
        self.assertEqual(
            sorted(row["file"] for row in report["usage"]),
            ["usage-minimax.json", "usage-ok.json"],
        )

    @unittest.expectedFailure
    def test_non_dict_attempt_is_ignored(self) -> None:
        """БАГ: attempts: ["oops"] → AttributeError в facts()."""
        (self.artifact / "meta.json").write_text(
            json.dumps({"status": "success", "attempts": ["oops"]}),
            encoding="utf-8",
        )
        self.assertEqual(self._facts()["verify_checks"], [])

    def test_main_facts_without_gh_token_fails(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(HarnessError, "GH_TOKEN"):
                main(
                    [
                        "facts",
                        "--run-id", "1",
                        "--work-repo", "o/r",
                        "--out", str(self.out),
                    ]
                )


if __name__ == "__main__":
    unittest.main()
