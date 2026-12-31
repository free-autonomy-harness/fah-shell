"""P4/GAP аудита fah-shell: extract_lesson.py — symlink и размер файлов.

Эталон usage._is_safe_usage_path: symlink-файл, symlink-родитель и выход
resolve() за пределы каталога артефакта не читаются; огромные JSON/ответ
ограничены лимитом (fail-closed) и не читаются целиком.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import extract_lesson as extractor  # noqa: E402
from tests.test_extract_lesson import (  # noqa: E402
    ANSWER,
    META,
    write_artifact,
)


def _clean_meta() -> dict:
    return json.loads(json.dumps(META))


class SymlinkArtifactFilesTest(unittest.TestCase):
    """Симлинки в артефакте не читаются (fail-closed по эталону usage.py)."""

    def test_symlink_meta_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside-meta.json"
            outside.write_text(json.dumps(_clean_meta()), encoding="utf-8")
            artifact = root / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").symlink_to(outside)
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)

    def test_internal_symlink_meta_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            real = artifact / "meta-real.json"
            (artifact / "meta.json").rename(real)
            (artifact / "meta.json").symlink_to(real)
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)

    def test_symlink_usage_is_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            outside = root / "outside-usage.json"
            outside.write_text(
                json.dumps({"model": "evil-model", "api_calls": 999}),
                encoding="utf-8",
            )
            (artifact / "usage-evil.json").symlink_to(outside)
            facts = extractor.build_facts(artifact)
        self.assertEqual(len(facts["usage"]), 1)
        self.assertEqual(facts["usage"][0]["model"], "minimaxai/minimax-m3.1-flash")
        self.assertNotIn("evil-model", json.dumps(facts))

    def test_internal_symlink_usage_is_not_read(self) -> None:
        # Внутренний symlink тоже отсекается (fail-closed, как в usage.py).
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            real = artifact / "real-usage.json"
            (artifact / "usage-minimax.json").rename(real)
            (artifact / "usage-minimax.json").symlink_to(real)
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["usage"], [])

    def test_symlink_answer_is_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            outside = root / "outside-answer.md"
            outside.write_text("SECRET ANSWER FROM OUTSIDE", encoding="utf-8")
            (artifact / "route-minimax-answer.md").unlink()
            (artifact / "route-minimax-answer.md").symlink_to(outside)
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["final_summary"], "")

    def test_symlink_answer_falls_back_to_next_regular_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            outside = root / "outside-answer.md"
            outside.write_text("SECRET ANSWER FROM OUTSIDE", encoding="utf-8")
            (artifact / "route-minimax-answer.md").unlink()
            (artifact / "route-minimax-answer.md").symlink_to(outside)
            (artifact / "route-kimi-answer.md").write_text(
                "Обычный ответ.", encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["final_summary"], "Обычный ответ.")

    def test_symlink_state_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_text(
                json.dumps(_clean_meta()), encoding="utf-8"
            )
            outside = root / "outside-state.json"
            outside.write_text(json.dumps({"summary": "SECRET"}), encoding="utf-8")
            (artifact / "harness-state.json").symlink_to(outside)
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)


class BoundedArtifactFilesTest(unittest.TestCase):
    """Огромные файлы не читаются целиком: отказ/пропуск (fail-closed)."""

    def test_oversized_meta_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_bytes(
                b'{"target": "x", "pad": "'
                + b"a" * (extractor.MAX_JSON_FILE_BYTES + 10)
                + b'"}'
            )
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor.build_facts(artifact)
            self.assertIn("too large", str(raised.exception))

    def test_oversized_usage_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "usage-huge.json").write_bytes(
                b'{"model": "huge", "pad": "'
                + b"a" * (extractor.MAX_JSON_FILE_BYTES + 10)
                + b'"}'
            )
            facts = extractor.build_facts(artifact)
        self.assertEqual(len(facts["usage"]), 1)
        self.assertEqual(facts["usage"][0]["file"], "usage-minimax.json")

    def test_oversized_answer_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "route-huge-answer.md").write_text(
                "b" * (extractor.MAX_ANSWER_FILE_BYTES + 10), encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["final_summary"], ANSWER)

    def test_oversized_answer_only_falls_back_to_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "route-minimax-answer.md").write_text(
                "b" * (extractor.MAX_ANSWER_FILE_BYTES + 10), encoding="utf-8"
            )
            (artifact / "harness-state.json").write_text(
                json.dumps({"summary": "Ответ из state."}), encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["final_summary"], "Ответ из state.")

    def test_answer_exactly_at_limit_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            text = "c" * extractor.MAX_ANSWER_FILE_BYTES
            (artifact / "route-minimax-answer.md").write_text(text, encoding="utf-8")
            facts = extractor.build_facts(artifact)
        # Норма: read укладывается в лимит, дальше работает обычная обрезка.
        self.assertEqual(
            facts["final_summary"], extractor._truncate(text, extractor.MAX_SUMMARY_CHARS)
        )


class BoundedExistingDraftTest(unittest.TestCase):
    """_load_existing_draft читает draft bounded (канон _read_regular_bounded)."""

    def test_oversized_draft_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.json"
            path.write_bytes(
                b'{"lessons": [{"id": "x"}], "pad": "'
                + b"a" * (extractor.MAX_JSON_FILE_BYTES + 10)
                + b'"}'
            )
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor._load_existing_draft(path)
            self.assertIn("use --force", str(raised.exception))
            self.assertIn("too large", str(raised.exception))

    def test_symlink_draft_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.json"
            outside.write_text(json.dumps({"lessons": []}), encoding="utf-8")
            link = root / "draft.json"
            link.symlink_to(outside)
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor._load_existing_draft(link)
            self.assertIn("symlink", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
