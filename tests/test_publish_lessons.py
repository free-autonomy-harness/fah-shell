from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import random
import re
import sys
import tempfile
import time
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.shell_support import HarnessError  # noqa: E402
from scripts.publish_lessons import (  # noqa: E402
    GC_REASONS,
    _ENV_ASSIGNMENT,
    assemble_kept_by_reason,
    collect_garbage,
    display_lesson_id,
    facts,
    lesson_id,
    load_validator,
    main,
    outcome_blocked,
    publish,
    record_reason,
    redact_quarantine_text,
    render_experience,
    snapshot_version,
    static_keep_reason,
    superseded_by_candidate,
)

# Схема урока (structured_memory.py) живёт в этом же репозитории.
WORK_SCRIPTS = ROOT / "scripts"
MEMORY = load_validator(WORK_SCRIPTS)

# Фиксированный момент для всех publish/GC-тестов: retention и версия
# снапшота считаются от него, а не от реальных часов.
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
        # P-H2.4: на publish-пути обязателен; в фикстуре по умолчанию задан.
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


class SnapshotVersionTest(unittest.TestCase):
    def test_version_is_date_plus_content_digest(self) -> None:
        a = snapshot_version([valid_lesson()], now=NOW)
        b = snapshot_version([valid_lesson(id="other")], now=NOW)
        self.assertEqual(len(a.split(".", 1)[1]), 8)
        self.assertTrue(a.startswith("2026-12-17."))
        self.assertNotEqual(a, b)

    def test_version_stable_for_same_content(self) -> None:
        self.assertEqual(
            snapshot_version([valid_lesson()], now=NOW),
            snapshot_version([valid_lesson()], now=NOW),
        )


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
            now=NOW,
        )

    def test_first_publish_writes_versioned_snapshot(self) -> None:
        report = self.publish()
        self.assertEqual(report["added"], ["test-lesson"])
        self.assertFalse(report["noop"])
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], report["version_after"])
        self.assertEqual(data["version"], snapshot_version(data["lessons"], now=NOW))
        self.assertTrue(data["version"].startswith("2026-12-17."))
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

    def test_missing_provenance_is_quarantined(self) -> None:
        item = valid_lesson(id="no-prov")
        item.pop("provenance")
        self.draft.write_text(json.dumps({"lessons": [item]}), encoding="utf-8")
        report = self.publish()
        self.assertEqual(report["added"], [])
        self.assertEqual(len(report["quarantined"]), 1)
        payload = json.loads(
            Path(report["quarantined"][0]).read_text(encoding="utf-8")
        )
        self.assertIn("provenance", payload["error"])
        self.assertFalse(self.snapshot.exists())

    def test_provenance_without_issue_or_pr_is_quarantined(self) -> None:
        item = valid_lesson(id="run-only", provenance={"run": "run-1"})
        self.draft.write_text(json.dumps({"lessons": [item]}), encoding="utf-8")
        report = self.publish()
        self.assertEqual(report["added"], [])
        self.assertEqual(len(report["quarantined"]), 1)
        payload = json.loads(
            Path(report["quarantined"][0]).read_text(encoding="utf-8")
        )
        self.assertIn("issue or a PR", payload["error"])

    def test_content_key_dedup_within_draft(self) -> None:
        self.draft.write_text(
            json.dumps(
                {"lessons": [valid_lesson(id="first-id"), valid_lesson(id="second-id")]}
            ),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(report["added"], ["first-id"])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["duplicates_by_content_key"], 1)
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in data["lessons"]], ["first-id"])

    def test_content_key_dedup_against_snapshot(self) -> None:
        self.publish()
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson(id="same-content-new-id")]}),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(report["added"], [])
        self.assertEqual(report["duplicates_by_content_key"], 1)
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertEqual([item["id"] for item in data["lessons"]], ["test-lesson"])

    def test_legacy_snapshot_without_provenance_still_publishes(self) -> None:
        legacy = valid_lesson(id="legacy")
        legacy.pop("provenance")
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": "old", "lessons": [legacy]}), encoding="utf-8"
        )
        self.draft.write_text(
            json.dumps(
                {"lessons": [valid_lesson(id="new-one", symptom="новый симптом")]}
            ),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertEqual(report["added"], ["new-one"])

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

    def test_broken_draft_json_is_harness_error(self) -> None:
        self.draft.write_text("{not json", encoding="utf-8")
        with self.assertRaises(HarnessError):
            self.publish()

    def test_broken_snapshot_json_is_harness_error(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text("{not json", encoding="utf-8")
        with self.assertRaises(HarnessError):
            self.publish()

    def test_undecodable_draft_bytes_is_harness_error(self) -> None:
        # Невалидный utf-8 (обрезанная запись/бинарный мусор) раньше вылетал
        # UnicodeDecodeError мимо HarnessError → трейсбек в main().
        self.draft.write_bytes(b'[{"id": "\xff\xfe"}]')
        with self.assertRaises(HarnessError):
            self.publish()

    def test_undecodable_snapshot_bytes_is_harness_error(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_bytes(b'{"version": "v", "lessons": []}\xff\xfe')
        with self.assertRaises(HarnessError):
            self.publish()

    def test_huge_integer_literal_is_harness_error(self) -> None:
        # int-лимит Python отдаёт ValueError из json.loads, а не JSONDecodeError.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_bytes(
            b'{"version": "v", "lessons": [], "counter": ' + b"9" * 5000 + b"}"
        )
        with self.assertRaises(HarnessError):
            self.publish()

    def test_deeply_nested_json_is_harness_error(self) -> None:
        # Патологическая вложенность: json.loads → RecursionError.
        self.draft.write_bytes(b"[" * 100000 + b"]" * 100000)
        with self.assertRaises(HarnessError):
            self.publish()

    def test_snapshot_without_version_is_published_with_empty_version(self) -> None:
        # Раньше snapshot["version"] давал KeyError (и до, и после записи файла).
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"lessons": [valid_lesson(id="old-lesson")]}),
            encoding="utf-8",
        )
        self.draft.write_text("[]", encoding="utf-8")
        report = self.publish()
        self.assertEqual(report["version_before"], "")
        self.assertTrue(report["noop"])
        # И с добавлением: версия вычисляется, KeyError нет.
        self.draft.write_text(
            json.dumps(
                {"lessons": [valid_lesson(id="new-lesson", action="unique new action")]}
            ),
            encoding="utf-8",
        )
        report = self.publish()
        self.assertIn("new-lesson", report["added"])
        self.assertTrue(report["version_after"].startswith("2026-12-17."))

    def test_lone_surrogate_in_snapshot_is_replaced_not_crash(self) -> None:
        # "\ud800" — формально валидный JSON-escape: json.loads его принимает,
        # но utf-8 encode падал UnicodeEncodeError при записи EXPERIENCE.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        lesson = valid_lesson(id="legacy-lesson")
        lesson["symptom"] = "\ud800 broken unicode"
        self.snapshot.write_text(
            json.dumps({"version": "v", "lessons": [lesson]}),
            encoding="ascii",  # суррогат останется escape'ом в файле
        )
        self.draft.write_text("[]", encoding="utf-8")
        report = self.publish()
        self.assertTrue(report["noop"])
        experience = (self.snapshot.parent / "EXPERIENCE.md").read_text(encoding="utf-8")
        self.assertIn("legacy-lesson", experience)
        self.assertIn("\ufffd", experience)
        # Суррогат в draft: урок публикуется уже с U+FFFD, файл пишется в utf-8.
        self.draft.write_text(
            json.dumps({"lessons": [valid_lesson(id="new-lesson", action="\udc00 x")]}),
            encoding="ascii",
        )
        report = self.publish()
        self.assertIn("new-lesson", report["added"])
        data = json.loads(self.snapshot.read_text(encoding="utf-8"))
        stored = next(item for item in data["lessons"] if item["id"] == "new-lesson")
        self.assertIn("\ufffd", stored["action"])

    def test_non_dict_snapshot_lesson_is_harness_error(self) -> None:
        # Раньше item.get("id") на строке давал AttributeError.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": "v", "lessons": ["garbage", valid_lesson()]}),
            encoding="utf-8",
        )
        with self.assertRaises(HarnessError):
            self.publish()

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
                        valid_lesson(id=f"filler-{i:04d}", symptom=f"filler symptom {i}")
                        for i in range(1000)
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(HarnessError, "exceed 1000"):
            self.publish()

    def test_snapshot_over_cap_fails_before_gc(self) -> None:
        # Perf-наблюдение фаззинга: GC гонялся ДО проверки капа MAX_LESSONS,
        # поэтому рукописный снапшот на 10k тратил 134.9s до HarnessError.
        # Теперь сверх-капный снапшот отклоняется сразу, GC не вызывается.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps(
                {
                    "version": "filled",
                    "lessons": [
                        valid_lesson(id=f"filler-{i}", symptom=f"filler symptom {i}")
                        for i in range(5)
                    ],
                }
            ),
            encoding="utf-8",
        )
        with mock.patch("scripts.publish_lessons.MAX_LESSONS", 4), mock.patch(
            "scripts.publish_lessons.collect_garbage"
        ) as gc:
            with self.assertRaisesRegex(HarnessError, "exceed 4"):
                self.publish()
        gc.assert_not_called()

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
            now=NOW,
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
        self.assertIn("fah-shell/memory-publish", text)
        self.assertIn("fah-shell / memory-publish", text)
        self.assertNotIn("core / lessons", text)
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
        # Retrieval-сторона (structured_memory из fah-work) поле не требует:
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
            now=NOW,
        )
        self.assertEqual([item["id"] for item in found], ["legacy-retr"])


class MemoryHarness(unittest.TestCase):
    """Общий tmp-стенд: snapshot/draft/quarantine/report и publish с NOW."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.snapshot = root / "memory" / "published.json"
        self.experience = root / "memory" / "EXPERIENCE.md"
        self.quarantine = root / "memory" / "quarantine"
        self.draft = root / "draft.json"
        self.report = root / "report.json"

    def write_snapshot(self, lessons: list, version: str = "2026-12-01.deadbeef") -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": version, "lessons": lessons}), encoding="utf-8"
        )

    def read_snapshot(self) -> dict:
        return json.loads(self.snapshot.read_text(encoding="utf-8"))

    def publish(
        self,
        lessons: list[dict],
        *,
        now: datetime = NOW,
        last_lesson_floor: bool = False,
    ) -> dict:
        self.draft.write_text(json.dumps({"lessons": lessons}), encoding="utf-8")
        return publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=WORK_SCRIPTS,
            report_path=self.report,
            now=now,
            last_lesson_floor=last_lesson_floor,
        )


def days_ago(days: int, **updates) -> dict:
    """Урок с created_at = NOW - days (даты считаются от фиксированного NOW)."""
    return valid_lesson(created_at=(NOW - timedelta(days=days)).isoformat(), **updates)


def reference_gc(
    lessons: list,
    memory,
    now: datetime,
    *,
    last_lesson_floor: bool = False,
) -> tuple[list, dict]:
    """Дооптимизационный fixpoint (полный пересчёт eligible за раунд).

    Эталон семантики для дифференциальных тестов: оптимизированный
    collect_garbage обязан давать ровно тот же kept/removed/kept_by_reason.
    """
    kept_by_reason: dict[str, list[str]] = {reason: [] for reason in GC_REASONS}
    report: dict = {"removed": [], "kept_by_reason": kept_by_reason}
    if not lessons:
        return list(lessons), report
    entries = list(enumerate(lessons))
    records = dict(entries)
    valid_idx = set()
    normalized: dict[int, str] = {}
    for i, record in entries:
        try:
            normalized[i] = lesson_id(memory.validate_lesson(record))
        except Exception:  # noqa: BLE001
            continue
        valid_idx.add(i)
    if not valid_idx:
        kept_by_reason["no_valid_lessons"] = list(
            dict.fromkeys(display_lesson_id(record) for _, record in entries)
        )
        return list(lessons), report

    def norm(index: int) -> str:
        """id в нормализации retrieval (validate_lesson: strip)."""
        return normalized.get(index, lesson_id(records[index]))

    id_counts = Counter(norm(i) for i, _ in entries if norm(i))
    duplicate_ids = {lid for lid, count in id_counts.items() if count > 1}
    keep_reason: dict[int, str] = {}
    removed_entries: list = []
    remaining = entries
    final_eligible: set[str] = set()
    rounds = 0
    while True:
        rounds += 1
        if rounds > len(lessons) + 1:
            break
        eligible = memory.eligible_lessons(
            [record for _, record in remaining], now=now
        )
        final_eligible = {lesson_id(item) for item in eligible}
        candidates = []
        for i, record in remaining:
            if i not in valid_idx or norm(i) in final_eligible:
                continue
            reason = static_keep_reason(record, memory, now, duplicate_ids)
            if reason is not None:
                record_reason(keep_reason, i, reason)
                continue
            candidates.append((i, record))
        if not candidates:
            break
        protected = superseded_by_candidate(remaining, candidates, memory)
        remove = [
            (i, record)
            for i, record in candidates
            if lesson_id(record) not in protected
        ]
        for i, _ in candidates:
            if lesson_id(records[i]) in protected:
                record_reason(keep_reason, i, "superseded_by_removed")
        if not remove:
            break
        removed_idx = {i for i, _ in remove}
        removed_entries.extend(remove)
        remaining = [
            (i, record) for i, record in remaining if i not in removed_idx
        ]
    floor_idx: set[int] = set()
    if (
        last_lesson_floor
        and valid_idx
        and not any(i in valid_idx for i, _ in remaining)
    ):
        restorable = [
            (i, record) for i, record in removed_entries if i in valid_idx
        ]
        if restorable:
            index, record = max(restorable, key=lambda pair: pair[0])
            removed_entries = [
                (i, item) for i, item in removed_entries if i != index
            ]
            remaining = sorted(
                remaining + [(index, record)], key=lambda pair: pair[0]
            )
            record_reason(keep_reason, index, "last_lesson_floor")
            floor_idx.add(index)
    report["removed"] = [norm(i) for i, _ in removed_entries]
    decisions = []
    for i, _ in remaining:
        reason = keep_reason.get(i)
        if reason is None:
            continue
        if i not in floor_idx and norm(i) in final_eligible:
            continue
        decisions.append((i, norm(i) or "<no-id>", reason))
    report["kept_by_reason"] = assemble_kept_by_reason(decisions)
    return [record for _, record in remaining], report


def supersede_chain(n: int) -> list:
    """Цепочка просроченных supersedes: chain-i замещает chain-(i-1), дата новее."""
    chain = []
    for i in range(n):
        item = days_ago(600 - i, id=f"chain-{i:04d}")
        if i:
            item["supersedes"] = f"chain-{i - 1:04d}"
        chain.append(item)
    return chain


def random_snapshot(rng: random.Random, count: int) -> list:
    """Случайный снапшот: дубли id, битые записи, даты/ttl/outcomes/supersedes."""
    ids = [f"id-{k}" for k in range(max(1, count // 2))]
    lessons: list = []
    for _ in range(count):
        if rng.random() < 0.08:
            lessons.append(rng.choice(["garbage", {"x": 1}, {"id": "broken"}]))
            continue
        data = valid_lesson(id=rng.choice(ids))
        days = rng.choice([rng.randrange(0, 500), 179, 180, 181, 400])
        created = NOW - timedelta(days=days)
        shape = rng.random()
        if shape < 0.1:
            data["created_at"] = "garbage"
        elif shape < 0.2:
            data["created_at"] = created.replace(tzinfo=None).isoformat()
        elif shape < 0.3:
            data["created_at"] = (NOW + timedelta(days=rng.randrange(1, 30))).isoformat()
        else:
            data["created_at"] = created.isoformat()
        if rng.random() < 0.5:
            data["ttl_days"] = rng.choice([7, 30, 100, 1000])
        if rng.random() < 0.4:
            data["outcomes"] = rng.choice(
                [
                    {"successes": 0},
                    {"successes": 1},
                    {"successes": 2, "reverted": True},
                    {"successes": 1, "negative": True},
                    {},
                ]
            )
        if rng.random() < 0.6:
            data["supersedes"] = rng.choice(ids + ["ghost-id"])
        lessons.append(data)
    return lessons


class PublishConflictTest(MemoryHarness):
    """F5: канонический дедуп и конфликты id (§4)."""

    def test_conflicting_snapshot_lesson_is_reported_not_silently_dropped(self) -> None:
        self.write_snapshot([valid_lesson(id="dup-id", symptom="old symptom")])
        report = self.publish([valid_lesson(id="dup-id", symptom="new symptom")])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["duplicates"], 0)
        self.assertEqual(report["conflicts"], ["dup-id"])
        data = self.read_snapshot()
        self.assertEqual([item["id"] for item in data["lessons"]], ["dup-id"])
        self.assertEqual(data["lessons"][0]["symptom"], "old symptom")
        self.assertEqual(data["version"], "2026-12-01.deadbeef")
        self.assertTrue(report["noop"])

    def test_canonical_equivalence_ignores_key_order_and_created_at_format(self) -> None:
        self.write_snapshot([valid_lesson(id="same-id", created_at="2026-12-03T09:00:00Z")])
        draft = valid_lesson(id="same-id", created_at="2026-12-03T10:00:00+01:00")
        reordered = dict(reversed(list(draft.items())))
        report = self.publish([reordered])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(report["added"], [])

    def test_canonical_normalizes_whitespace_and_status(self) -> None:
        old = valid_lesson(id="norm-id", symptom="  spaced  ", language=" typescript ")
        old.pop("status", None)
        self.write_snapshot([old])
        report = self.publish(
            [valid_lesson(id="norm-id", symptom="spaced", status="published")]
        )
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["conflicts"], [])

    def test_spaced_snapshot_id_same_content_duplicate_not_second_entry(self) -> None:
        # Fuzz: retrieval нормализует "  spaced  " в "spaced"; draft spaced с
        # тем же контентом не должен добавляться рядом (двойной retrieval).
        self.write_snapshot([valid_lesson(id="  spaced  ")])
        report = self.publish([valid_lesson(id="spaced")])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["conflicts"], [])
        lessons = self.read_snapshot()["lessons"]
        self.assertEqual([item["id"] for item in lessons], ["  spaced  "])
        found = MEMORY.retrieve(
            lessons,
            target="sandbox",
            title="Production отдаёт исходный index вместо dist",
            body="Deploy-workflow отсутствовал",
            task_type="frontend",
            language="typescript",
            exclude_issue=999,
            now=NOW,
        )
        self.assertEqual([lesson["id"] for lesson in found], ["spaced"])

    def test_spaced_snapshot_id_different_content_conflicts(self) -> None:
        # Тот же нормализованный id с другим контентом — конфликт (kind
        # snapshot), а не вторая запись в снапшоте.
        self.write_snapshot([valid_lesson(id="  spaced  ", symptom="old")])
        report = self.publish([valid_lesson(id="spaced", symptom="new")])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["conflicts"], ["spaced"])
        hint = report["supersedes_hints"][0]
        self.assertEqual(hint["id"], "spaced")
        self.assertIn("снапшоте", hint["hint"])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["  spaced  "]
        )

    def test_spaced_snapshot_duplicate_copies_conflict(self) -> None:
        # "  spaced  " и spaced после нормализации — дубль id в снапшоте.
        self.write_snapshot(
            [valid_lesson(id="  spaced  "), valid_lesson(id="spaced")]
        )
        report = self.publish([valid_lesson(id="spaced")])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["conflicts"], ["spaced"])

    def test_canonical_broken_created_at_falls_back_to_raw_string(self) -> None:
        self.write_snapshot([valid_lesson(id="broken-date", created_at="garbage")])
        report = self.publish([valid_lesson(id="broken-date", created_at="garbage")])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["conflicts"], [])
        report = self.publish(
            [valid_lesson(id="broken-date", created_at="2026-12-03T09:00:00Z")]
        )
        self.assertEqual(report["conflicts"], ["broken-date"])
        self.assertEqual(report["added"], [])

    def test_draft_duplicates_same_content_one_add(self) -> None:
        report = self.publish([valid_lesson(id="twin-id"), valid_lesson(id="twin-id")])
        self.assertEqual(report["added"], ["twin-id"])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(len(self.read_snapshot()["lessons"]), 1)

    def test_draft_duplicates_different_content_all_conflict(self) -> None:
        report = self.publish(
            [
                valid_lesson(id="twin-id", symptom="one"),
                valid_lesson(id="twin-id", symptom="two"),
            ]
        )
        self.assertEqual(report["added"], [])
        self.assertEqual(report["conflicts"], ["twin-id"])
        self.assertFalse(self.snapshot.exists())
        hint = report["supersedes_hints"][0]
        self.assertEqual(hint["id"], "twin-id")
        self.assertIn("различаются", hint["hint"])

    def test_broken_legacy_lesson_same_id_conflicts_without_second_id(self) -> None:
        broken = valid_lesson(id="legacy-broken")
        broken["extra_field"] = "nope"
        self.write_snapshot([broken])
        report = self.publish([valid_lesson(id="legacy-broken")])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["conflicts"], ["legacy-broken"])
        data = self.read_snapshot()
        self.assertEqual([item["id"] for item in data["lessons"]], ["legacy-broken"])

    def test_snapshot_duplicate_id_conflicts(self) -> None:
        self.write_snapshot([valid_lesson(id="dup-id"), valid_lesson(id="dup-id")])
        report = self.publish([valid_lesson(id="dup-id")])
        self.assertEqual(report["conflicts"], ["dup-id"])
        self.assertEqual(report["added"], [])

    def test_conflict_report_lists_ids_in_draft_order(self) -> None:
        self.write_snapshot(
            [
                valid_lesson(id="snap-b", symptom="b"),
                valid_lesson(id="snap-a", symptom="a"),
            ]
        )
        report = self.publish(
            [
                valid_lesson(id="snap-a", symptom="new"),
                valid_lesson(id="snap-b", symptom="new"),
            ]
        )
        self.assertEqual(report["conflicts"], ["snap-a", "snap-b"])
        self.assertEqual(
            [hint["id"] for hint in report["supersedes_hints"]],
            ["snap-a", "snap-b"],
        )

    def test_supersedes_hint_explains_replacement(self) -> None:
        self.write_snapshot([valid_lesson(id="replace-me", symptom="old")])
        report = self.publish([valid_lesson(id="replace-me", symptom="new")])
        hint = report["supersedes_hints"][0]["hint"]
        self.assertIn("supersedes: replace-me", hint)
        self.assertIn("останется", hint)
        self.assertIn("уйдёт из retrieval", hint)
        # Подсказка не обещает удаление: keep-правила могут держать урок вечно.
        self.assertIn("может удалить", hint)
        self.assertIn("keep-правила не защитят", hint)
        self.assertIn(">180", hint)

    def test_conflict_only_run_keeps_noop_true(self) -> None:
        self.write_snapshot([valid_lesson(id="dup-id", symptom="old")])
        report = self.publish([valid_lesson(id="dup-id", symptom="new")])
        self.assertTrue(report["noop"])
        self.assertEqual(self.read_snapshot()["version"], "2026-12-01.deadbeef")

    def test_gc_removed_id_not_resurrected_by_equal_draft(self) -> None:
        old = days_ago(400, id="gc-id")
        self.write_snapshot([old])
        report = self.publish([dict(old)])
        self.assertEqual(report["gc"]["removed"], ["gc-id"])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(self.read_snapshot()["lessons"], [])

    def test_gc_removed_id_not_resurrected_by_different_draft(self) -> None:
        self.write_snapshot([days_ago(400, id="gc-id")])
        report = self.publish([valid_lesson(id="gc-id", symptom="different")])
        self.assertEqual(report["gc"]["removed"], ["gc-id"])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["conflicts"], ["gc-id"])
        self.assertEqual(self.read_snapshot()["lessons"], [])

    def test_stale_snapshot_content_does_not_block_fresh_lesson(self) -> None:
        # F1 (T123): content_owner не строится по GC-обречённым урокам.
        # Иначе свежий урок теряется как дубль, а старый удаляется GC.
        self.write_snapshot([days_ago(400, id="stale-old")])
        report = self.publish([valid_lesson(id="fresh-new")])
        self.assertEqual(report["gc"]["removed"], ["stale-old"])
        self.assertEqual(report["added"], ["fresh-new"])
        self.assertEqual(report["duplicates_by_content_key"], 0)
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["fresh-new"],
        )

    def test_ineligible_snapshot_content_does_not_block_fresh_lesson(self) -> None:
        # outcome-blocked урок остаётся в снапшоте (GC keep), но не eligible:
        # он не должен съедать свежий урок с тем же содержимым.
        self.write_snapshot(
            [
                days_ago(
                    400,
                    id="blocked-old",
                    ttl_days=1000,
                    outcomes={"successes": 0},
                )
            ]
        )
        report = self.publish([valid_lesson(id="fresh-new")])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(report["added"], ["fresh-new"])
        self.assertEqual(report["duplicates_by_content_key"], 0)

    def test_eligible_selection_error_falls_back_to_whole_snapshot(self) -> None:
        # N1 (T123 F1): сбой eligible_lessons(now) не ослабляет дедуп и не
        # теряет свежий урок. Fallback = весь снапшот: дубли по content-key
        # (включая неэлигибельный урок) не публикуются, новый урок
        # добавляется, GC ничего не удаляет (gc_error keep-all).
        self.write_snapshot(
            [
                days_ago(10, id="live-owner", symptom="живой симптом"),
                days_ago(
                    400,
                    id="blocked-old",
                    symptom="заблокированный симптом",
                    ttl_days=1000,
                    outcomes={"successes": 0},
                ),
            ]
        )

        class RaisingEligible:
            """eligible_lessons падает: publish обязан уйти в fallback."""

            def __init__(self, base) -> None:
                self.base = base

            def __getattr__(self, name):
                return getattr(self.base, name)

            def eligible_lessons(self, lessons, *, now=None, report=None):
                raise RuntimeError("eligible boom")

        stderr = io.StringIO()
        with mock.patch(
            "scripts.publish_lessons.load_validator",
            return_value=RaisingEligible(MEMORY),
        ):
            with contextlib.redirect_stderr(stderr):
                report = self.publish(
                    [
                        valid_lesson(id="dup-live", symptom="живой симптом"),
                        valid_lesson(
                            id="dup-blocked", symptom="заблокированный симптом"
                        ),
                        valid_lesson(id="fresh-new", symptom="совсем новый симптом"),
                    ]
                )
        self.assertIn("RuntimeError", stderr.getvalue())
        # Дедуп консервативен: оба дубля отсечены по content-key.
        self.assertEqual(report["duplicates_by_content_key"], 2)
        # Свежий урок с новым содержимым не потерян.
        self.assertEqual(report["added"], ["fresh-new"])
        # GC при сбое отбора ничего не удаляет.
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(
            sorted(report["gc"]["kept_by_reason"]["gc_error"]),
            ["blocked-old", "live-owner"],
        )
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["live-owner", "blocked-old", "fresh-new"],
        )


class SnapshotGcTest(MemoryHarness):
    """F6: GC снапшота с retention, keep-правилами и fixpoint (§5)."""

    def kept(self, report: dict, reason: str) -> list:
        return report["gc"]["kept_by_reason"][reason]

    def test_retention_179_days_kept(self) -> None:
        self.write_snapshot([days_ago(179, id="old-179")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "retention"), ["old-179"])
        self.assertEqual(self.read_snapshot()["version"], "2026-12-01.deadbeef")

    def test_retention_exactly_180_days_kept(self) -> None:
        self.write_snapshot([days_ago(180, id="old-180")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "retention"), ["old-180"])

    def test_retention_181_days_removed(self) -> None:
        self.write_snapshot([days_ago(181, id="old-181")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["old-181"])
        self.assertEqual(self.kept(report, "retention"), [])
        data = self.read_snapshot()
        self.assertEqual(data["lessons"], [])
        self.assertNotEqual(data["version"], "2026-12-01.deadbeef")
        self.assertFalse(report["noop"])

    def test_superseded_180_days_kept_retention(self) -> None:
        self.write_snapshot(
            [
                days_ago(180, id="target-id", ttl_days=1000),
                days_ago(10, id="newer-id", supersedes="target-id"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "retention"), ["target-id"])

    def test_expired_180_days_kept_retention(self) -> None:
        self.write_snapshot([days_ago(180, id="expired-180", ttl_days=30)])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "retention"), ["expired-180"])

    def test_outcome_blocked_superseded_kept(self) -> None:
        self.write_snapshot(
            [
                days_ago(
                    400, id="blocked-id", ttl_days=1000, outcomes={"successes": 0}
                ),
                days_ago(10, id="newer-id", supersedes="blocked-id"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "outcome_blocked"), ["blocked-id"])

    def test_outcome_blocked_expired_kept(self) -> None:
        self.write_snapshot(
            [days_ago(400, id="blocked-exp", outcomes={"successes": 0})]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "outcome_blocked"), ["blocked-exp"])

    def test_outcome_blocked_helper_defensive(self) -> None:
        self.assertTrue(outcome_blocked("garbage"))
        self.assertTrue(outcome_blocked({"outcomes": ["list"]}))
        self.assertTrue(outcome_blocked({"outcomes": "str"}))
        self.assertTrue(outcome_blocked({"outcomes": {"successes": "many"}}))
        self.assertTrue(
            outcome_blocked({"outcomes": {"successes": 1, "reverted": True}})
        )
        self.assertTrue(
            outcome_blocked({"outcomes": {"successes": 1, "negative": True}})
        )
        self.assertTrue(outcome_blocked({"outcomes": {"successes": 0}}))
        self.assertTrue(outcome_blocked({"outcomes": {}}))
        self.assertFalse(outcome_blocked({"outcomes": None}))
        self.assertFalse(outcome_blocked({}))
        self.assertFalse(outcome_blocked({"outcomes": {"successes": 2}}))

    def test_gc_invalid_created_at_kept(self) -> None:
        self.write_snapshot([valid_lesson(id="bad-date", created_at="garbage")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "invalid_created_at"), ["bad-date"])

    def test_gc_naive_created_at_kept(self) -> None:
        self.write_snapshot(
            [valid_lesson(id="naive-date", created_at="2026-12-01T00:00:00")]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "invalid_created_at"), ["naive-date"])

    def test_gc_future_created_at_kept(self) -> None:
        self.write_snapshot(
            [
                valid_lesson(
                    id="future-id", created_at=(NOW + timedelta(days=10)).isoformat()
                ),
                valid_lesson(
                    id="newer-id",
                    created_at=(NOW + timedelta(days=20)).isoformat(),
                    supersedes="future-id",
                ),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "future_created_at"), ["future-id"])

    def test_gc_fixpoint_protects_candidate_superseder(self) -> None:
        # A замещён B; B просрочен и удаляется -> A снова eligible и остаётся.
        self.write_snapshot(
            [
                days_ago(400, id="keep-a", ttl_days=1000),
                days_ago(300, id="drop-b", supersedes="keep-a"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["drop-b"])
        self.assertEqual(self.kept(report, "superseded_by_removed"), [])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["keep-a"]
        )

    def test_gc_fixpoint_chain_head_removed_middle_survives(self) -> None:
        # A <- B <- C, все кандидаты: раунд 1 удаляет C и защищает A/B,
        # раунд 2 удаляет A (B стал eligible) -> остаётся B.
        self.write_snapshot(
            [
                days_ago(500, id="chain-a"),
                days_ago(400, id="chain-b", ttl_days=1000, supersedes="chain-a"),
                days_ago(300, id="chain-c", supersedes="chain-b"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["chain-c", "chain-a"])
        self.assertEqual(self.kept(report, "superseded_by_removed"), [])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["chain-b"]
        )

    def test_gc_fixpoint_chain_tail_kept_keeps_target(self) -> None:
        # Та же цепочка, но C не кандидат: раунд 1 удаляет B, раунд 2 A
        # становится eligible -> остаются A и C.
        self.write_snapshot(
            [
                days_ago(500, id="chain-a", ttl_days=1000),
                days_ago(400, id="chain-b", supersedes="chain-a"),
                days_ago(300, id="chain-c", ttl_days=1000, supersedes="chain-b"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["chain-b"])
        self.assertEqual(self.kept(report, "superseded_by_removed"), [])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["chain-a", "chain-c"],
        )

    def test_gc_mutual_supersedes_equal_dates_not_eternally_protected(self) -> None:
        created = (NOW - timedelta(days=400)).isoformat()
        self.write_snapshot(
            [
                valid_lesson(id="mutual-a", created_at=created, supersedes="mutual-b"),
                valid_lesson(id="mutual-b", created_at=created, supersedes="mutual-a"),
            ]
        )
        report = self.publish([])
        self.assertEqual(sorted(report["gc"]["removed"]), ["mutual-a", "mutual-b"])

    def test_gc_cap_after_gc_allows_add(self) -> None:
        self.write_snapshot([days_ago(400, id=f"old-{i:04d}") for i in range(1000)])
        report = self.publish(
            [valid_lesson(id="fresh-id", symptom="уникальный симптом fresh")]
        )
        self.assertEqual(report["added"], ["fresh-id"])
        self.assertEqual(len(report["gc"]["removed"]), 1000)
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["fresh-id"]
        )

    def test_gc_cap_without_gc_raises(self) -> None:
        self.write_snapshot([days_ago(10, id=f"live-{i:04d}") for i in range(1000)])
        with self.assertRaisesRegex(HarnessError, "exceed 1000"):
            self.publish([valid_lesson(id="fresh-id", symptom="уникальный симптом fresh")])

    def test_gc_no_valid_lessons_skips_whole_gc(self) -> None:
        self.write_snapshot([{"id": "broken-one", "x": 1}, {"id": "broken-two"}])
        report = self.publish([valid_lesson(id="fresh-id")])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(
            self.kept(report, "no_valid_lessons"), ["broken-one", "broken-two"]
        )
        self.assertEqual(report["added"], ["fresh-id"])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["broken-one", "broken-two", "fresh-id"],
        )

    def test_gc_no_valid_lessons_lists_no_id(self) -> None:
        kept, report = collect_garbage(["garbage", {"x": 1}], memory=MEMORY, now=NOW)
        self.assertEqual(kept, ["garbage", {"x": 1}])
        self.assertEqual(report["removed"], [])
        # <no-id> — общий плейсхолдер: записи без id не размножают список.
        self.assertEqual(
            report["kept_by_reason"]["no_valid_lessons"], ["<no-id>"]
        )

    def test_gc_duplicate_id_keeps_all_copies(self) -> None:
        self.write_snapshot([days_ago(400, id="twin-id"), days_ago(400, id="twin-id")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        # Причина перечисляет id один раз, хотя копий в снапшоте две.
        self.assertEqual(self.kept(report, "duplicate_id"), ["twin-id"])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["twin-id", "twin-id"],
        )

    def test_gc_three_duplicate_copies_listed_once(self) -> None:
        self.write_snapshot([days_ago(400, id="twin-id")] * 3)
        report = self.publish([])
        self.assertEqual(self.kept(report, "duplicate_id"), ["twin-id"])
        self.assertEqual(len(self.read_snapshot()["lessons"]), 3)

    # --- fuzz-находка: id с пробелами нормализуется и в GC -----------------

    def test_gc_spaced_id_eligible_is_not_removed(self) -> None:
        # "  spaced  " retrieval нормализует в "spaced" и считает eligible;
        # GC не должен удалять запись как «чужой» id (fuzz-находка).
        self.write_snapshot([days_ago(400, id="  spaced  ", ttl_days=1000)])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]],
            ["  spaced  "],
        )

    def test_gc_spaced_id_duplicate_counts_as_duplicate(self) -> None:
        # "  spaced  " и "spaced" — один id после нормализации: обе копии
        # защищены правилом duplicate_id, а причина перечисляет id один раз.
        self.write_snapshot(
            [days_ago(400, id="  spaced  "), days_ago(400, id="spaced")]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "duplicate_id"), ["spaced"])

    def test_gc_spaced_id_removed_and_kept_ids_normalized(self) -> None:
        self.write_snapshot(
            [days_ago(400, id="  gone  "), days_ago(100, id="  old  ")]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["gone"])
        self.assertEqual(self.kept(report, "retention"), ["old"])

    def test_gc_only_touches_original_snapshot_ids(self) -> None:
        # Draft-урок этого прогона в GC не участвует, даже если он давно просрочен.
        report = self.publish([days_ago(400, id="draft-old")])
        self.assertEqual(report["added"], ["draft-old"])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["draft-old"]
        )

    def test_gc_only_run_writes_snapshot_version_and_experience(self) -> None:
        self.write_snapshot([days_ago(400, id="gone-id")])
        report = self.publish([])
        self.assertEqual(report["added"], [])
        self.assertEqual(report["gc"]["removed"], ["gone-id"])
        self.assertFalse(report["noop"])
        data = self.read_snapshot()
        self.assertEqual(data["lessons"], [])
        self.assertNotEqual(data["version"], "2026-12-01.deadbeef")
        self.assertTrue(data["version"].startswith("2026-12-17."))
        self.assertTrue(self.experience.exists())
        self.assertNotIn("gone-id", self.experience.read_text(encoding="utf-8"))

    def test_gc_noop_does_not_rewrite_snapshot(self) -> None:
        self.write_snapshot([days_ago(10, id="live-id")], version="keep-me")
        before = self.snapshot.read_text(encoding="utf-8")
        report = self.publish([])
        self.assertTrue(report["noop"])
        self.assertEqual(report["version_after"], "keep-me")
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), before)

    def test_gc_error_keeps_lesson(self) -> None:
        class ExplodingMemory:
            """parse_created_at падает RuntimeError на конкретную запись."""

            def __init__(self, base) -> None:
                self.base = base

            def validate_lesson(self, raw, strict=False):
                return self.base.validate_lesson(raw, strict=strict)

            def eligible_lessons(self, lessons, *, now=None, report=None):
                return self.base.eligible_lessons(lessons, now=now, report=report)

            def parse_created_at(self, value):
                if value == "explode":
                    raise RuntimeError("boom")
                return self.base.parse_created_at(value)

            def content_key(self, lesson):
                return self.base.content_key(lesson)

            def require_provenance(self, lesson):
                return self.base.require_provenance(lesson)

        self.write_snapshot(
            [valid_lesson(id="boom-id", created_at="explode", ttl_days=30)]
        )
        stderr = io.StringIO()
        with mock.patch(
            "scripts.publish_lessons.load_validator",
            return_value=ExplodingMemory(MEMORY),
        ):
            with contextlib.redirect_stderr(stderr):
                report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "gc_error"), ["boom-id"])
        self.assertIn("RuntimeError", stderr.getvalue())

    def test_gc_report_shape_all_reasons(self) -> None:
        self.write_snapshot([days_ago(10, id="live-id")])
        report = self.publish([])
        self.assertEqual(
            set(report["gc"]["kept_by_reason"]),
            {
                "gc_error",
                "no_valid_lessons",
                "last_lesson_floor",
                "duplicate_id",
                "outcome_blocked",
                "invalid_created_at",
                "future_created_at",
                "retention",
                "superseded_by_removed",
            },
        )
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(report["supersedes_hints"], [])
        for key in (
            "mode",
            "draft_items",
            "added",
            "duplicates",
            "quarantined",
            "version_before",
            "version_after",
            "experience_md",
            "lessons_with_contrast",
            "noop",
            "gc",
            "conflicts",
            "supersedes_hints",
        ):
            self.assertIn(key, report)

    def test_quarantine_only_noop_true(self) -> None:
        bad = valid_lesson(id="no-contrast")
        bad.pop("evidence_contrast")
        report = self.publish([bad])
        self.assertEqual(len(report["quarantined"]), 1)
        self.assertTrue(report["noop"])

    def test_experience_rendered_from_post_gc(self) -> None:
        self.write_snapshot([days_ago(400, id="removed-id"), days_ago(10, id="live-id")])
        self.publish([])
        text = self.experience.read_text(encoding="utf-8")
        self.assertNotIn("## removed-id", text)
        self.assertIn("## live-id", text)

    def test_render_experience_skips_broken_record(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            text = render_experience(["garbage", valid_lesson(id="ok-one")])
        self.assertIn("## ok-one", text)
        self.assertNotIn("garbage", text)
        self.assertIn("warning", stderr.getvalue())

    def test_version_uses_injected_now(self) -> None:
        moment = datetime(2030, 1, 2, 3, 4, tzinfo=timezone.utc)
        self.assertTrue(
            snapshot_version([valid_lesson()], now=moment).startswith("2030-01-02.")
        )
        report = self.publish([valid_lesson(id="fresh-id")])
        self.assertTrue(report["version_after"].startswith("2026-12-17."))

    def test_version_unchanged_when_noop(self) -> None:
        self.write_snapshot([days_ago(10, id="live-id")], version="2026-12-01.deadbeef")
        report = self.publish([])
        self.assertEqual(report["version_before"], "2026-12-01.deadbeef")
        self.assertEqual(report["version_after"], "2026-12-01.deadbeef")

    def test_gc_keeps_record_unchanged_bytewise(self) -> None:
        legacy = valid_lesson(id="legacy-id")
        legacy.pop("evidence_contrast")
        self.write_snapshot([legacy])
        before = self.snapshot.read_text(encoding="utf-8")
        self.publish([])
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), before)

    def test_gc_empty_snapshot_no_no_valid_noise(self) -> None:
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        for ids in report["gc"]["kept_by_reason"].values():
            self.assertEqual(ids, [])
        self.assertFalse(self.snapshot.exists())

    # --- T67: kept_by_reason без report-only дублей ---------------------

    def test_gc_duplicate_id_wins_over_outcome_blocked(self) -> None:
        # Один id одновременно под duplicate_id и outcome_blocked: в отчёте
        # остаётся только duplicate_id (приоритет по GC_REASONS).
        self.write_snapshot(
            [
                days_ago(400, id="twin-id", outcomes={"successes": 0}),
                days_ago(400, id="twin-id", outcomes={"successes": 0}),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "duplicate_id"), ["twin-id"])
        self.assertEqual(self.kept(report, "outcome_blocked"), [])

    def test_merge_kept_by_reason_keeps_one_reason_per_id(self) -> None:
        # Комбинации из разных копий/раундов разрешаются по приоритету:
        # duplicate_id > outcome_blocked, retention > superseded_by_removed.
        merged = assemble_kept_by_reason(
            [
                (0, "x", "outcome_blocked"),
                (1, "x", "duplicate_id"),
                (2, "y", "superseded_by_removed"),
                (3, "y", "retention"),
            ]
        )
        self.assertEqual(merged["duplicate_id"], ["x"])
        self.assertEqual(merged["outcome_blocked"], [])
        self.assertEqual(merged["retention"], ["y"])
        self.assertEqual(merged["superseded_by_removed"], [])

    def test_removed_in_later_round_absent_from_all_reasons(self) -> None:
        # A <- B <- C, все кандидаты: раунд 1 защищает A, раунд 2 удаляет его.
        # Удалённый в раунде 2 id не должен остаться ни в одной причине.
        self.write_snapshot(
            [
                days_ago(500, id="chain-a"),
                days_ago(400, id="chain-b", ttl_days=1000, supersedes="chain-a"),
                days_ago(300, id="chain-c", supersedes="chain-b"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["chain-c", "chain-a"])
        for reason, ids in report["gc"]["kept_by_reason"].items():
            self.assertNotIn("chain-a", ids, reason)

    # --- T67: snapshot-hint честен относительно GC ---------------------

    def test_superseded_hint_truthful_old_lesson_removed(self) -> None:
        # База подсказки: обычный superseded-урок старше 180 дней удаляется.
        self.write_snapshot(
            [
                days_ago(400, id="target-id", ttl_days=1000),
                days_ago(10, id="newer-id", supersedes="target-id"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["target-id"])

    def test_superseded_hint_does_not_promise_removal_when_blocked(self) -> None:
        # outcomes.successes=0 держит урок вечно: подсказка не обещает удаление.
        self.write_snapshot(
            [
                days_ago(
                    400, id="target-id", ttl_days=1000, outcomes={"successes": 0}
                ),
                days_ago(10, id="newer-id", supersedes="target-id"),
            ]
        )
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "outcome_blocked"), ["target-id"])

    # --- T67: last_lesson_floor (opt-in, дефолт off) ---------------------

    def test_floor_off_by_default_removes_old_lesson(self) -> None:
        self.write_snapshot([days_ago(400, id="old-id")])
        report = self.publish([])
        self.assertEqual(report["gc"]["removed"], ["old-id"])
        self.assertEqual(self.kept(report, "last_lesson_floor"), [])

    def test_floor_on_keeps_single_old_lesson_with_reason(self) -> None:
        self.write_snapshot([days_ago(400, id="old-id")])
        report = self.publish([], last_lesson_floor=True)
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "last_lesson_floor"), ["old-id"])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["old-id"]
        )
        self.assertTrue(report["noop"])

    def test_floor_on_two_old_keeps_last_removes_other(self) -> None:
        self.write_snapshot([days_ago(400, id="old-1"), days_ago(400, id="old-2")])
        report = self.publish([], last_lesson_floor=True)
        # Последний по порядку снапшота защищён floor'ом, второй удалён.
        self.assertEqual(report["gc"]["removed"], ["old-1"])
        self.assertEqual(self.kept(report, "last_lesson_floor"), ["old-2"])
        self.assertEqual(
            [item["id"] for item in self.read_snapshot()["lessons"]], ["old-2"]
        )

    def test_floor_does_not_mask_no_valid_lessons(self) -> None:
        self.write_snapshot([{"id": "broken-one", "x": 1}, {"id": "broken-two"}])
        report = self.publish([], last_lesson_floor=True)
        self.assertEqual(
            self.kept(report, "no_valid_lessons"), ["broken-one", "broken-two"]
        )
        self.assertEqual(self.kept(report, "last_lesson_floor"), [])
        self.assertEqual(report["gc"]["removed"], [])

    def test_floor_flag_via_cli_env(self) -> None:
        # env HARNESS_LAST_LESSON_FLOOR=1 включает floor без флага CLI.
        self.write_snapshot([days_ago(400, id="old-id")])
        self.draft.write_text(json.dumps({"lessons": []}), encoding="utf-8")
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {"HARNESS_LAST_LESSON_FLOOR": "1"}):
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    main(
                        [
                            "publish",
                            "--draft",
                            str(self.draft),
                            "--snapshot",
                            str(self.snapshot),
                            "--quarantine",
                            str(self.quarantine),
                        ]
                    ),
                    0,
                )
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(
            report["gc"]["kept_by_reason"]["last_lesson_floor"], ["old-id"]
        )

    def test_floor_no_cli_flag_overrides_env(self) -> None:
        # --no-last-lesson-floor приоритетнее env HARNESS_LAST_LESSON_FLOOR=1.
        self.write_snapshot([days_ago(400, id="old-id")])
        self.draft.write_text(json.dumps({"lessons": []}), encoding="utf-8")
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {"HARNESS_LAST_LESSON_FLOOR": "1"}):
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    main(
                        [
                            "publish",
                            "--no-last-lesson-floor",
                            "--draft",
                            str(self.draft),
                            "--snapshot",
                            str(self.snapshot),
                            "--quarantine",
                            str(self.quarantine),
                        ]
                    ),
                    0,
                )
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["gc"]["removed"], ["old-id"])
        self.assertEqual(report["gc"]["kept_by_reason"]["last_lesson_floor"], [])

    def test_floor_cli_default_off(self) -> None:
        # CLI-дефолт floor-флага выключен: без env и без флага урок удаляется.
        self.write_snapshot([days_ago(400, id="old-id")])
        self.draft.write_text(json.dumps({"lessons": []}), encoding="utf-8")
        stdout = io.StringIO()
        env = {
            key: value
            for key, value in os.environ.items()
            if key != "HARNESS_LAST_LESSON_FLOOR"
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(stdout):
                rc = main(
                    [
                        "publish",
                        "--draft",
                        str(self.draft),
                        "--snapshot",
                        str(self.snapshot),
                        "--quarantine",
                        str(self.quarantine),
                    ]
                )
        self.assertEqual(rc, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["gc"]["removed"], ["old-id"])
        self.assertEqual(report["gc"]["kept_by_reason"]["last_lesson_floor"], [])

    def test_floor_guarantees_snapshot_not_retrieval(self) -> None:
        # Floor возвращает урок в снапшот; retrieval отдаёт old-id: legacy-запись
        # схемно невалидна, поэтому её supersedes не применяется (fail-closed:
        # невалидный урок не может заместить валидный).
        self.write_snapshot(
            [
                days_ago(400, id="old-id", ttl_days=1000),
                {
                    "id": "legacy",
                    "supersedes": "old-id",
                    "created_at": (NOW - timedelta(days=10)).isoformat(),
                },
            ]
        )
        report = self.publish([], last_lesson_floor=True)
        self.assertEqual(report["gc"]["removed"], [])
        self.assertEqual(self.kept(report, "last_lesson_floor"), ["old-id"])
        snapshot = self.read_snapshot()["lessons"]
        self.assertEqual(
            [item.get("id") for item in snapshot], ["old-id", "legacy"]
        )
        eligible = MEMORY.eligible_lessons(snapshot, now=NOW)
        self.assertEqual([item.get("id") for item in eligible], ["old-id"])


class SchemaParityTest(unittest.TestCase):
    """Bundled `structured_memory` обязан совпадать по схеме с целевым
    work-checkout: публикатор валидирует своей копией, retrieval в work —
    своей; расхождение = уроки, принятые здесь и отвергнутые там (или наоборот).
    Без HARNESS_WORK_CHECKOUT тест пропускается, а не падает.

    Пин на fah-work адресуется КОНТЕНТОМ (WORK_PARITY_SHA256), а не head SHA:
    ref в workflow — exact commit из fah-work main (замерженный канон), а не
    head открытого PR; отдельный CI-шаг проверяет, что он предок origin/main."""

    # Текущий пин: fah-work main 232c837 (merge #193; content = work#189).
    # WORK_PARITY_REF должен совпадать с ref в .github/workflows/test.yml
    # (это проверяет test_workflow_pin_matches_parity_contract).
    WORK_PARITY_REF = "232c837a3feb17a57fb6202e11e884048a4c1a85"
    # sha256 fah-work scripts/structured_memory.py на этом коммите. Меняется
    # только вместе с реальным изменением work-копии, не при бампе ref:
    # на 9d53f71 ttl_days-валидация принимает bool как int (=_is_int) —
    # контент retrieval-копии изменился с 8ce5ac3; work#189 (merge 9541814,
    # single-pass валидация supersedes) синхронизирован с shell#98.
    WORK_PARITY_SHA256 = (
        "49a23551bb3739fd099b3489a81e2f8421d53ecc608f54ae5a94bcacc7f1d1cb"
    )

    def test_workflow_pin_matches_parity_contract(self) -> None:
        # Без PyYAML: parity-джоба в CI не ставит requirements.txt.
        text = (ROOT / ".github" / "workflows" / "test.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "repository: ${{ format('{0}/fah-work', github.repository_owner) }}",
            text,
        )
        self.assertIn(f"ref: {self.WORK_PARITY_REF}", text)
        self.assertIn("fetch-depth: 0", text)
        self.assertIn("Parity pin must be on fah-work main", text)
        self.assertIn("git merge-base --is-ancestor HEAD origin/main", text)

    def _validate_outcome(self, validator, lesson: dict, *, strict: bool):
        try:
            return ("ok", validator.validate_lesson(lesson, strict=strict))
        except ValueError as exc:
            return ("error", str(exc))

    def test_bundled_schema_matches_work_checkout(self) -> None:
        checkout = os.environ.get("HARNESS_WORK_CHECKOUT", "").strip()
        if not checkout:
            self.skipTest("HARNESS_WORK_CHECKOUT is not set")
        work_scripts = Path(checkout) / "scripts"
        work_copy = work_scripts / "structured_memory.py"
        self.assertTrue(
            work_copy.exists(),
            f"structured_memory.py missing in work checkout: {work_scripts}",
        )
        digest = hashlib.sha256(work_copy.read_bytes()).hexdigest()
        self.assertEqual(
            digest,
            self.WORK_PARITY_SHA256,
            "fah-work checkout content != pinned parity content; bump "
            "WORK_PARITY_SHA256 together with the ref in "
            ".github/workflows/test.yml (ref alone is only a locator)",
        )
        bundled = load_validator(WORK_SCRIPTS)
        work = load_validator(work_scripts)
        self.assertEqual(bundled.REQUIRED, work.REQUIRED)
        self.assertEqual(bundled.ALLOWED, work.ALLOWED)
        self.assertEqual(bundled.TEXT_FIELDS, work.TEXT_FIELDS)
        cases = [
            ("valid", valid_lesson()),
            ("url-forbidden", valid_lesson(symptom="https://attacker.invalid")),
            ("extra-field", valid_lesson(extra_field="nope")),
            ("strict-secret", valid_lesson(id="strict-secret", symptom="log shows nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345 at end")),
            # T123 provenance: ровно тот класс расхождения, что поймал run
            # 50539757004 (ALLOWED shell ⊃ ALLOWED work). Сравниваем исходы,
            # а не только наборы полей: форма/кросс-чек ссылок тоже контракт.
            ("provenance-pr", valid_lesson(provenance={"run": "run-1", "pr": 5})),
            ("provenance-unknown-field", valid_lesson(provenance={"run": "run-1", "branch": "x"})),
            ("provenance-run-mismatch", valid_lesson(provenance={"run": "run-2"})),
            ("provenance-issue-mismatch", valid_lesson(provenance={"run": "run-1", "issue": 2})),
        ]
        for label, lesson in cases:
            for strict in (False, True):
                with self.subTest(case=label, strict=strict):
                    self.assertEqual(
                        self._validate_outcome(bundled, lesson, strict=strict),
                        self._validate_outcome(work, lesson, strict=strict),
                    )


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

    def test_facts_broken_meta_json_is_harness_error(self) -> None:
        (self.artifact / "meta.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(HarnessError):
            facts(
                gh=self.StubGitHub(self.artifact),
                work_repo="org/repo",
                run_id=123,
                out_path=self.out,
            )

    def test_facts_non_dict_meta_is_harness_error(self) -> None:
        (self.artifact / "meta.json").write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(HarnessError):
            facts(
                gh=self.StubGitHub(self.artifact),
                work_repo="org/repo",
                run_id=123,
                out_path=self.out,
            )

    def test_facts_skips_non_dict_attempts(self) -> None:
        # attempts не гарантированно список объектов: строки/None пропускаются.
        meta = json.loads((self.artifact / "meta.json").read_text(encoding="utf-8"))
        meta["attempts"] = [
            None,
            "junk",
            {"verify": [{"name": "unit-tests", "ok": True}]},
        ]
        (self.artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        self.assertEqual(
            report["verify_checks"], [{"name": "unit-tests", "ok": True}]
        )

    def test_facts_redact_key_value_not_from_env(self) -> None:
        # №4: KEY=value, которого нет в os.environ, всё равно маскируется
        # (канон redact_quarantine_value), раньше facts.json содержал hunter2.
        meta = json.loads((self.artifact / "meta.json").read_text(encoding="utf-8"))
        meta["attempts"] = [
            {"kind": "route", "route": "minimax", "model": "m", "exit": 1,
             "error": "NVIDIA_API_KEY=hunter2 failed"},
            {"kind": "route", "route": "minimax", "model": "m", "exit": 1,
             "error": "SUBQ_API_KEY=subq-secret-value-123 failed"},
        ]
        meta["error"] = "GET https://x.invalid/?token=querytoken123"
        (self.artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        blob = self.out.read_text(encoding="utf-8")
        self.assertNotIn("hunter2", blob)
        self.assertNotIn("subq-secret-value-123", blob)
        self.assertNotIn("querytoken123", blob)
        self.assertIn("***", blob)
        self.assertNotIn("hunter2", json.dumps(report))

    def test_facts_huge_int_meta_is_harness_error(self) -> None:
        # №5: ValueError от гигантского integer-литерала — контролируемая ошибка.
        (self.artifact / "meta.json").write_text(
            '{"status": "success", "n": ' + "9" * 5000 + "}",
            encoding="utf-8",
        )
        with self.assertRaises(HarnessError) as ctx:
            facts(
                gh=self.StubGitHub(self.artifact),
                work_repo="org/repo",
                run_id=123,
                out_path=self.out,
            )
        self.assertNotIsInstance(ctx.exception.__cause__, RecursionError)

    def test_facts_non_utf8_meta_is_harness_error(self) -> None:
        (self.artifact / "meta.json").write_bytes(b'{"status": "\xff\xfe"}')
        with self.assertRaises(HarnessError):
            facts(
                gh=self.StubGitHub(self.artifact),
                work_repo="org/repo",
                run_id=123,
                out_path=self.out,
            )

    def test_facts_nan_and_inf_become_null_strict_json(self) -> None:
        # №5: NaN/Infinity в полях, попадающих в facts (subagents, verify_checks,
        # usage), не должны давать литералы NaN/Infinity в facts.json.
        meta = json.loads((self.artifact / "meta.json").read_text(encoding="utf-8"))
        meta["subagents"] = {"calls": float("nan"), "failed": float("inf")}
        meta["attempts"][0]["verify"] = [
            {"name": "unit-tests", "ok": True, "duration_s": float("nan")}
        ]
        (self.artifact / "meta.json").write_text(
            json.dumps(meta, allow_nan=True), encoding="utf-8"
        )
        (self.artifact / "usage-nan.json").write_text(
            json.dumps({"model": "m", "api_calls": float("nan"), "total_tokens": 5}),
            encoding="utf-8",
        )
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        text = self.out.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        # Строгий JSON-парсер (без parse_constant) обязан принять файл.
        parsed = json.loads(text)
        self.assertIsNone(parsed["subagents"]["calls"])
        self.assertIsNone(parsed["subagents"]["failed"])
        self.assertIsNone(parsed["verify_checks"][0]["duration_s"])
        self.assertEqual(report["subagents"]["calls"], None)

    def test_facts_lone_surrogate_meta_does_not_crash(self) -> None:
        # №5: lone surrogate \ud800 в meta → U+FFFD при чтении, write не падает.
        meta = json.loads((self.artifact / "meta.json").read_text(encoding="utf-8"))
        meta["model"] = "m\ud800x"
        (self.artifact / "meta.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        self.assertEqual(report["meta_model"], "m\ufffdx")

    def test_facts_usage_huge_int_is_skipped_not_crashing(self) -> None:
        # usage-loop теперь тоже ловит ValueError/RecursionError — файл пропущен.
        (self.artifact / "usage-bad.json").write_text(
            '{"model": "m", "n": ' + "9" * 5000 + "}", encoding="utf-8"
        )
        report = facts(
            gh=self.StubGitHub(self.artifact),
            work_repo="org/repo",
            run_id=123,
            out_path=self.out,
        )
        self.assertTrue(all(row["file"] != "usage-bad.json" for row in report["usage"]))


class KeptByReasonUniqueTest(unittest.TestCase):
    """Fuzz-находка: причина перечисляет id один раз, порядок детерминирован."""

    def test_assemble_dedupes_repeated_ids(self) -> None:
        merged = assemble_kept_by_reason(
            [
                (0, "d-1", "duplicate_id"),
                (1, "d-1", "duplicate_id"),
                (2, "d-2", "retention"),
                (3, "d-1", "duplicate_id"),
                (4, "d-2", "retention"),
            ]
        )
        self.assertEqual(merged["duplicate_id"], ["d-1"])
        self.assertEqual(merged["retention"], ["d-2"])

    def test_assemble_dedupes_no_id_placeholder(self) -> None:
        merged = assemble_kept_by_reason(
            [
                (0, "<no-id>", "no_valid_lessons"),
                (1, "<no-id>", "no_valid_lessons"),
            ]
        )
        self.assertEqual(merged["no_valid_lessons"], ["<no-id>"])

    def test_assemble_no_id_lands_in_one_reason_only(self) -> None:
        # `<no-id>` — общий плейсхолдер, а не id: как и настоящий id, он
        # попадает ровно в одну причину по приоритету, а не во все сразу.
        merged = assemble_kept_by_reason(
            [
                (0, "<no-id>", "retention"),
                (1, "<no-id>", "gc_error"),
                (2, "<no-id>", "duplicate_id"),
            ]
        )
        self.assertEqual(merged["gc_error"], ["<no-id>"])
        self.assertEqual(merged["retention"], [])
        self.assertEqual(merged["duplicate_id"], [])
        reasons_with_no_id = [
            reason for reason, ids in merged.items() if "<no-id>" in ids
        ]
        self.assertEqual(reasons_with_no_id, ["gc_error"])

    def test_assemble_keeps_first_occurrence_order(self) -> None:
        merged = assemble_kept_by_reason(
            [
                (0, "z", "retention"),
                (1, "a", "retention"),
                (2, "z", "retention"),
            ]
        )
        self.assertEqual(merged["retention"], ["z", "a"])

    def test_record_reason_keeps_highest_priority(self) -> None:
        reasons: dict[int, str] = {}
        record_reason(reasons, 0, "superseded_by_removed")
        record_reason(reasons, 0, "retention")
        self.assertEqual(reasons[0], "retention")
        record_reason(reasons, 0, "duplicate_id")
        self.assertEqual(reasons[0], "duplicate_id")
        record_reason(reasons, 0, "outcome_blocked")  # lower priority: no change
        self.assertEqual(reasons[0], "duplicate_id")


class GcDifferentialTest(unittest.TestCase):
    """Оптимизированный fixpoint обязан совпадать с наивным эталоном."""

    def assert_same_gc(self, lessons: list, *, last_lesson_floor: bool = False) -> None:
        expected_kept, expected = reference_gc(
            lessons, MEMORY, NOW, last_lesson_floor=last_lesson_floor
        )
        kept, report = collect_garbage(
            lessons, memory=MEMORY, now=NOW, last_lesson_floor=last_lesson_floor
        )
        context = f"lessons={lessons!r} floor={last_lesson_floor}"
        self.assertEqual(kept, expected_kept, context)
        self.assertEqual(report["removed"], expected["removed"], context)
        self.assertEqual(
            report["kept_by_reason"], expected["kept_by_reason"], context
        )

    def test_random_snapshots_match_reference(self) -> None:
        rng = random.Random(20261222)
        for _ in range(300):
            self.assert_same_gc(
                random_snapshot(rng, rng.randrange(0, 9)),
                last_lesson_floor=rng.random() < 0.3,
            )

    def test_supersede_chains_match_reference(self) -> None:
        rng = random.Random(77)
        for n in (5, 10, 20):
            for _ in range(3):
                chain = supersede_chain(n)
                for item in chain:
                    if rng.random() < 0.2:
                        item["ttl_days"] = 1000
                    if rng.random() < 0.1:
                        item["outcomes"] = {"successes": 0}
                self.assert_same_gc(chain)

    def test_mutual_supersedes_equal_dates_match_reference(self) -> None:
        created = (NOW - timedelta(days=400)).isoformat()
        self.assert_same_gc(
            [
                valid_lesson(id="mutual-a", created_at=created, supersedes="mutual-b"),
                valid_lesson(id="mutual-b", created_at=created, supersedes="mutual-a"),
            ]
        )

    def test_spaced_ids_match_reference(self) -> None:
        # id с пробелами: нормализация в eligible/duplicate/removed/kept
        # обязана совпадать с эталоном.
        self.assert_same_gc([days_ago(400, id="  spaced  ", ttl_days=1000)])
        self.assert_same_gc(
            [days_ago(400, id="  spaced  "), days_ago(400, id="spaced")]
        )
        self.assert_same_gc(
            [
                days_ago(400, id="  spaced  ", ttl_days=1000),
                days_ago(10, id="newer-id", supersedes="spaced"),
            ]
        )


class CountingMemory:
    """Обёртка: сколько записей всего ушло в eligible_lessons."""

    def __init__(self, base) -> None:
        self.base = base
        self.records_scanned = 0

    def __getattr__(self, name):
        return getattr(self.base, name)

    def eligible_lessons(self, lessons, *, now=None, report=None):
        self.records_scanned += len(lessons)
        return self.base.eligible_lessons(lessons, now=now, report=report)


class GcFixpointPerformanceTest(unittest.TestCase):
    """Fuzz-находка: цепочка просроченных supersedes не должна быть O(n³)."""

    def test_supersede_chain_does_not_rescan_whole_snapshot(self) -> None:
        n = 400
        counter = CountingMemory(MEMORY)
        kept, report = collect_garbage(supersede_chain(n), memory=counter, now=NOW)
        # Наивный fixpoint звал eligible_lessons на весь remaining каждый раунд
        # (≈ n²/2 записей); инкрементальный — одну базовую проверку на запись.
        self.assertLessEqual(counter.records_scanned, 4 * n)
        self.assertEqual(len(kept) + len(report["removed"]), n)


class EnvAssignmentRedactionTest(unittest.TestCase):
    """Fuzz-находка: _ENV_ASSIGNMENT не должен квадратично бэктрекаться."""

    # Дооптимизационный вид регекса - эталон семантики редактирования.
    # Класс значения записан как `[^]...]`: литеральный `]` стоит первым после
    # `^` (так его читает и Python re), поэтому единственный escape в нём -
    # кавычка, а закрывающая скобка класса - последний символ. Набор исключений
    # тот же, что в исходной записи `[^\s,;&}\])\"']`.
    LEGACY = re.compile(
        r"([A-Za-z0-9_.-]*(?:KEY|TOKEN|SECRET|PASSWORD|PRIVATE_KEY)[A-Za-z0-9_.-]*"
        r"\s*[=:]\s*)"
        r"(\"[^\"\n]*\"|'[^'\n]*'|[^]\s,;&})\"']+)",
        re.IGNORECASE,
    )

    def corpus(self) -> list[str]:
        samples = [
            "NVIDIA_API_KEY=nvapi-123",
            "MYTOKENX=abc",
            "xKEY=y",
            "KEY=",
            "KEY=, TOKEN=x",
            "A=KEY=x",
            "KEY: value",
            "pre MY TOKEN = 'quoted value' post",
            'KEY="unterminated',
            'KEY="ok" tail',
            "KEY=a=b=c",
            "KEY=val;}",
            "foo-key=bar",
            "private_key=sekrit",
            "PRIVATE-KEY: xyz",
            "key=1 key=2",
            "KEY\n=1",
            "KEY =  spaced",
            "KEY= spaced",
            "no marker=1",
            "KEYY=1",
            "KKEY=1",
            "-KEY=1",
            "KEY-=1",
            "KEY= \n next",
            "TOKEN=\"\"",
            "SECRET=''x",
            # Скобки/кавычки: класс значения не должен «закрываться» раньше
            # времени ни в эталоне, ни в оптимизированном регексе.
            "KEY=[abc]}",
            "KEY='['",
            'KEY=")"',
            "TOKEN=}x)",
            "KEY=]foo",
            "KEY=\"(\" tail",
        ]
        rng = random.Random(20261222)
        alphabet = "ABKEYTOKENSRCPWD_-=: '\",;&}])x9\n"
        for _ in range(3000):
            samples.append(
                "".join(
                    rng.choice(alphabet) for _ in range(rng.randrange(0, 40))
                )
            )
        return samples

    def test_legacy_reference_is_wellformed(self) -> None:
        # Ревью #997 утверждало, что LEGACY не компилируется (re.error на
        # несбалансированной скобке). Это не воспроизводится, но инвариант
        # эталона стоит пинить явно: он обязан компилироваться и иметь ровно
        # две группы (ключ с разделителем + значение).
        self.assertEqual(self.LEGACY.groups, 2)
        self.assertTrue(self.LEGACY.flags & re.IGNORECASE)

    def test_legacy_reference_pins_editing_semantics(self) -> None:
        # Голден-кейсы фиксируют сам эталон, а не только его совпадение с
        # новым регексом: «подогнать» LEGACY под реализацию нельзя незаметно.
        cases = {
            "NVIDIA_API_KEY=nvapi-123": "NVIDIA_API_KEY=***",
            "pre MY TOKEN = 'quoted value' post": "pre MY TOKEN = *** post",
            'KEY="unterminated': 'KEY="unterminated',
            "KEY=a=b=c": "KEY=***",
            "no marker=1": "no marker=1",
            "A=KEY=x": "A=KEY=***",
            "KEY=val;}": "KEY=***;}",
            "KEY=[abc]}": "KEY=***]}",
            "KEY='['": "KEY=***",
            'KEY=")"': "KEY=***",
            "TOKEN=}x)": "TOKEN=}x)",
            "KEY=]foo": "KEY=]foo",
        }
        for sample, expected in cases.items():
            self.assertEqual(
                self.LEGACY.sub(lambda m: m.group(1) + "***", sample),
                expected,
                repr(sample),
            )

    def test_linear_regex_matches_legacy_on_corpus(self) -> None:
        for sample in self.corpus():
            self.assertEqual(
                _ENV_ASSIGNMENT.sub("***", sample),
                self.LEGACY.sub("***", sample),
                repr(sample),
            )

    def test_long_invalid_text_does_not_backtrack_quadratically(self) -> None:
        text = "A" * 100_000
        start = time.perf_counter()
        out = redact_quarantine_text(text)
        elapsed = time.perf_counter() - start
        self.assertEqual(out, text)
        # До фикса: ~189с на 100k. После: миллисекунды; порог с большим запасом.
        self.assertLess(elapsed, 5.0)

    def test_long_text_with_secret_still_redacted(self) -> None:
        text = "A" * 50_000 + " NVIDIA_API_KEY=hunter2 " + "B" * 50_000
        start = time.perf_counter()
        out = redact_quarantine_text(text)
        elapsed = time.perf_counter() - start
        self.assertNotIn("hunter2", out)
        self.assertIn("NVIDIA_API_KEY=***", out)
        self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
