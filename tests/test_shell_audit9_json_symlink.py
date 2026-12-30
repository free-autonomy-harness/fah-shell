"""Shell audit9 (P3): 1e400 float overflow + bounded/symlink existing draft.

publish_lessons.load_draft/load_snapshot принимали RFC-валидный ``1e400`` как
``inf``: враждебный снапшот/черновик проходил через publish и уезжал в
снапшот/карантин литералом ``Infinity`` (не строгий JSON) или ронял
json.dumps. Эталон — extract_lesson._parse_json_float (PR #100).

extract_lesson._load_existing_draft читал draft через unbounded read_text и
следовал symlink (в отличие от всех прочих входов extract_lesson после #93).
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

from scripts import extract_lesson as extractor  # noqa: E402
from scripts import publish_lessons as pl  # noqa: E402
from scripts.shell_support import HarnessError  # noqa: E402
from tests.test_publish_lessons import valid_lesson  # noqa: E402

OVERFLOW_TOKENS = ("1e400", "-1e400", "1e309", "-1e309")


class PublishOverflowFloatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.root = Path(self.tmp_obj.name)
        self.draft = self.root / "draft.json"
        self.snapshot = self.root / "memory" / "published.json"
        self.quarantine = self.root / "memory" / "quarantine"

    def _publish(self) -> dict:
        return pl.publish(
            draft_path=self.draft,
            snapshot_path=self.snapshot,
            quarantine_dir=self.quarantine,
            work_scripts=ROOT / "scripts",
        )

    def test_parse_json_float_rejects_overflow(self) -> None:
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    pl._parse_json_float(token)

    def test_load_draft_overflow_is_harness_error(self) -> None:
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                self.draft.write_text(
                    '[{"id": "lesson-one", "score": ' + token + "}]",
                    encoding="utf-8",
                )
                with self.assertRaises(HarnessError):
                    pl.load_draft(self.draft)

    def test_load_snapshot_overflow_is_harness_error(self) -> None:
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                self.snapshot.write_text(
                    '{"version": "v1", "lessons": [{"id": "old", '
                    '"score": ' + token + "}]}",
                    encoding="utf-8",
                )
                with self.assertRaises(HarnessError):
                    pl.load_snapshot(self.snapshot)

    def test_publish_rejects_draft_overflow_without_infinity(self) -> None:
        # Два урока: валидный + с 1e400 в неизвестном поле (раньше уходил в
        # карантин с литералом Infinity). Теперь весь черновик fail-closed
        # до записи снапшота/карантина.
        raw = json.dumps(
            [valid_lesson(), valid_lesson(id="bad-lesson", score=1e400)]
        ).replace("Infinity", "1e400")
        self.draft.write_text(raw, encoding="utf-8")
        with self.assertRaises(HarnessError):
            self._publish()
        self.assertFalse(self.snapshot.exists())
        self.assertFalse(self.quarantine.exists())

    def test_publish_rejects_snapshot_overflow(self) -> None:
        # Снапшот со старым уроком и 1e400: без parse_float publish добавлял
        # новый урок и переписывал снапшот с "score": Infinity.
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(
            {"version": "v1", "lessons": [valid_lesson(id="old-lesson")]}
        ).replace('"ttl_days": 30', '"ttl_days": 30, "score": 1e400')
        self.snapshot.write_text(raw, encoding="utf-8")
        self.draft.write_text(
            json.dumps([valid_lesson(id="new-lesson")]), encoding="utf-8"
        )
        with self.assertRaises(HarnessError):
            self._publish()
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), raw)

    def test_publish_still_accepts_finite_float(self) -> None:
        self.draft.write_text(
            json.dumps([valid_lesson()]), encoding="utf-8"
        )
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text(
            json.dumps({"version": "v1", "lessons": []}), encoding="utf-8"
        )
        report = self._publish()
        self.assertEqual(len(report["added"]), 1)
        self.assertIn("test-lesson", self.snapshot.read_text(encoding="utf-8"))

    def test_write_atomic_rejects_non_finite_without_creating_file(self) -> None:
        target = self.root / "out.json"
        for bad in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(bad=bad):
                with self.assertRaises(HarnessError):
                    pl.write_atomic(target, {"x": bad})
                self.assertFalse(target.exists())
                self.assertFalse(target.with_suffix(".json.tmp").exists())

    def test_write_atomic_non_finite_does_not_overwrite_existing(self) -> None:
        target = self.root / "existing.json"
        original = '{"x": 1}\n'
        target.write_text(original, encoding="utf-8")
        with self.assertRaises(HarnessError):
            pl.write_atomic(target, {"x": float("inf")})
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_write_atomic_finite_payload_written(self) -> None:
        target = self.root / "ok.json"
        pl.write_atomic(target, {"x": 1.5})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"x": 1.5})

    def test_quarantine_rejects_non_finite_without_file(self) -> None:
        with self.assertRaises(HarnessError):
            pl.quarantine(
                [({"id": "bad-lesson", "score": float("inf")}, "invalid")],
                self.quarantine,
            )
        self.assertEqual(list(self.quarantine.glob("*.json")), [])
        for path in self.quarantine.iterdir():
            self.assertNotIn("Infinity", path.read_text(encoding="utf-8"))

    def test_quarantine_finite_payload_written(self) -> None:
        written = pl.quarantine(
            [({"id": "bad-lesson", "score": 1.5}, "invalid")],
            self.quarantine,
        )
        self.assertEqual(len(written), 1)
        data = json.loads(Path(written[0]).read_text(encoding="utf-8"))
        self.assertEqual(data["lesson"]["id"], "bad-lesson")
        self.assertEqual(data["lesson"]["score"], 1.5)

    def test_publish_non_finite_in_bad_is_harness_error(self) -> None:
        # Искусственный non-finite в bad (мимо парсера): публикация обязана
        # упасть контролируемым HarnessError, а не ValueError/трейсбеком.
        self.draft.write_text(json.dumps([valid_lesson()]), encoding="utf-8")
        real_classify = pl.classify_draft

        def fake_classify(*args, **kwargs):
            valid, duplicate, conflicts, kinds, _bad, content_dup = real_classify(
                *args, **kwargs
            )
            return (
                valid,
                duplicate,
                conflicts,
                kinds,
                [({"id": "bad-lesson", "score": float("inf")}, "invalid")],
                content_dup,
            )

        with mock.patch.object(pl, "classify_draft", side_effect=fake_classify):
            with self.assertRaises(HarnessError):
                self._publish()
        self.assertFalse(self.snapshot.exists())
        self.assertEqual(list(self.quarantine.glob("*.json")), [])

    def test_publish_non_finite_in_lessons_is_harness_error(self) -> None:
        # Искусственный non-finite в valid-уроках: запись снапшота —
        # контролируемый HarnessError (не ValueError от allow_nan=False).
        self.draft.write_text(json.dumps([valid_lesson()]), encoding="utf-8")
        real_classify = pl.classify_draft

        def fake_classify(*args, **kwargs):
            valid, duplicate, conflicts, kinds, bad, content_dup = real_classify(
                *args, **kwargs
            )
            poisoned = [dict(item, extra=float("inf")) for item in valid]
            return poisoned, duplicate, conflicts, kinds, bad, content_dup

        with mock.patch.object(pl, "classify_draft", side_effect=fake_classify):
            with self.assertRaises(HarnessError):
                self._publish()
        self.assertFalse(self.snapshot.exists())


class ExistingDraftBoundedSymlinkTest(unittest.TestCase):
    def test_symlink_existing_draft_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text(
                '{"lessons": [{"id": "secret-lesson"}]}', encoding="utf-8"
            )
            draft = root / "draft.json"
            draft.symlink_to(outside)
            with self.assertRaises(extractor.ExtractError):
                extractor._load_existing_draft(draft)

    def test_oversized_existing_draft_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / "draft.json"
            draft.write_text(
                '{"lessons": [], "pad": "'
                + "a" * (extractor.MAX_JSON_FILE_BYTES + 10)
                + '"}',
                encoding="utf-8",
            )
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor._load_existing_draft(draft)
            self.assertIn("too large", str(raised.exception))

    def test_regular_existing_draft_still_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / "draft.json"
            draft.write_text(
                '{"lessons": [{"id": "kept-lesson", "score": 0.5}]}',
                encoding="utf-8",
            )
            self.assertEqual(
                extractor._load_existing_draft(draft),
                [{"id": "kept-lesson", "score": 0.5}],
            )


if __name__ == "__main__":
    unittest.main()
