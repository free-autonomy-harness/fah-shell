"""P3-остаток гейта shell#99: числовой overflow float в JSON extract_lesson.

``1e400`` — валидный по RFC 8259 литерал, но Python ``json.loads`` разбирает
его как ``inf`` (``-1e400`` как ``-inf``) и НЕ зовёт ``parse_constant`` (тот
срабатывает только на токены NaN/Infinity/-Infinity). Без ``parse_float``
non-finite float проходил в draft/facts и уезжал в json.dumps литералом
``Infinity``. Проверяем fail-closed на всех точках разбора внешнего JSON:
meta/state/usage (_read_json), ответ NIM (_post_json/parse_lessons), draft.
Нормальные float и строки с «1e400» проходят; NaN/Infinity-токены отклоняются
по-прежнему.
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
from tests.test_extract_lesson import (  # noqa: E402
    META,
    FakeHTTPOpener,
    write_artifact,
)

OVERFLOW_TOKENS = ("1e400", "-1e400", "1e309", "-1e309")


class _NumbersTestBase(unittest.TestCase):
    def _artifact_with_raw_meta(self, root: Path, raw_meta: str) -> Path:
        artifact = write_artifact(root)
        (artifact / "meta.json").write_text(raw_meta, encoding="utf-8")
        return artifact


class ParseJsonFloatUnitTest(_NumbersTestBase):
    def test_parse_json_float_rejects_overflow_with_value_error(self) -> None:
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    extractor._parse_json_float(token)

    def test_parse_json_float_accepts_finite_numbers(self) -> None:
        for token, expected in (
            ("0.5", 0.5),
            ("1e-9", 1e-9),
            ("1.5e300", 1.5e300),
            ("-2.25", -2.25),
            ("0.0", 0.0),
        ):
            with self.subTest(token=token):
                value = extractor._parse_json_float(token)
                self.assertEqual(value, expected)
                self.assertIsInstance(value, float)

    def test_reject_json_constant_still_rejects_nan_infinity_tokens(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    extractor._reject_json_constant(token)


class ParseLessonsNumbersTest(_NumbersTestBase):
    def test_overflow_float_in_model_answer_is_extract_error(self) -> None:
        for token in OVERFLOW_TOKENS:
            raw = '{"lessons": [{"id": "x", "junk": ' + token + "}]}"
            with self.subTest(token=token):
                with self.assertRaises(extractor.ExtractError):
                    extractor.parse_lessons(raw)

    def test_normal_floats_in_model_answer_pass(self) -> None:
        raw = (
            '{"lessons": [{"id": "x", "junk": 0.5, "tiny": 1e-9, '
            '"huge": 1.5e300}]}'
        )
        lessons = extractor.parse_lessons(raw)
        self.assertEqual(len(lessons), 1)
        self.assertEqual(lessons[0]["junk"], 0.5)
        self.assertEqual(lessons[0]["tiny"], 1e-9)
        self.assertEqual(lessons[0]["huge"], 1.5e300)

    def test_nan_infinity_tokens_in_model_answer_still_rejected(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            raw = '{"lessons": [{"id": "x", "ttl_days": ' + token + "}]}"
            with self.subTest(token=token):
                with self.assertRaises(extractor.ExtractError):
                    extractor.parse_lessons(raw)


class PostJsonNumbersTest(_NumbersTestBase):
    def test_overflow_float_in_api_response_is_extract_error(self) -> None:
        for token in OVERFLOW_TOKENS:
            raw = ('{"choices": [{"message": {"content": "x"}, '
                   '"score": ' + token + "}]}").encode("utf-8")
            with self.subTest(token=token):
                with mock.patch.object(extractor, "HTTP_OPENER", FakeHTTPOpener(raw)):
                    with self.assertRaises(extractor.ExtractError):
                        extractor.post_json("https://example.invalid", {}, {}, 1)

    def test_normal_float_in_api_response_passes(self) -> None:
        raw = b'{"choices": [{"score": 0.5, "tiny": 1e-9, "huge": 1.5e300}]}'
        with mock.patch.object(extractor, "HTTP_OPENER", FakeHTTPOpener(raw)):
            data = extractor.post_json("https://example.invalid", {}, {}, 1)
        self.assertEqual(data["choices"][0]["score"], 0.5)
        self.assertEqual(data["choices"][0]["tiny"], 1e-9)
        self.assertEqual(data["choices"][0]["huge"], 1.5e300)

    def test_nan_infinity_tokens_in_api_response_still_rejected(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            raw = ('{"choices": [{"score": ' + token + "}]}").encode("utf-8")
            with self.subTest(token=token):
                with mock.patch.object(extractor, "HTTP_OPENER", FakeHTTPOpener(raw)):
                    with self.assertRaises(extractor.ExtractError):
                        extractor.post_json("https://example.invalid", {}, {}, 1)


class ReadJsonArtifactNumbersTest(_NumbersTestBase):
    def test_meta_overflow_float_fails_closed(self) -> None:
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token), tempfile.TemporaryDirectory() as tmp:
                meta_text = json.dumps(META, ensure_ascii=False).replace(
                    '"issue": 13', '"issue": 13, "junk": ' + token, 1
                )
                self.assertIn(token, meta_text)
                artifact = self._artifact_with_raw_meta(Path(tmp), meta_text)
                with self.assertRaises(extractor.ExtractError):
                    extractor.build_facts(artifact)

    def test_meta_normal_floats_pass_and_are_finite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta_text = json.dumps(META, ensure_ascii=False).replace(
                '"issue": 13',
                '"issue": 13, "junk": 0.5, "tiny": 1e-9, "huge": 1.5e300',
                1,
            )
            artifact = self._artifact_with_raw_meta(Path(tmp), meta_text)
            facts = extractor.build_facts(artifact)
        json.dumps(facts, allow_nan=False)

    def test_quoted_overflow_like_string_in_meta_still_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meta_text = json.dumps(META, ensure_ascii=False).replace(
                '"issue": 13', '"issue": 13, "junk": "1e400"', 1
            )
            artifact = self._artifact_with_raw_meta(Path(tmp), meta_text)
            extractor.build_facts(artifact)

    def test_state_and_usage_overflow_float_fail_closed_or_skipped(self) -> None:
        # _read_json общий для meta/state/usage: overflow в любом — ValueError
        # внутри, наружу ExtractError у state/meta. usage при битом JSON
        # пропускается (справочный факт), а не роняет извлечение.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            (artifact / "usage-bad.json").write_text(
                '{"model": "m", "api_calls": 1e400}', encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
            # usage-bad.json отброшен, а не стал inf: в facts только 1 usage.
            self.assertEqual(len(facts["usage"]), 1)
            json.dumps(facts, allow_nan=False)

            artifact2 = write_artifact(root / "second")
            # _final_summary читает state только если нет route-*-answer.md.
            (artifact2 / "route-minimax-answer.md").unlink()
            (artifact2 / "harness-state.json").write_text(
                '{"summary": "x", "score": 1e400}', encoding="utf-8"
            )
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact2)

    def test_read_json_overflow_rejected_while_nan_token_sanitized(self) -> None:
        # _read_json (meta/state/usage) исторически принимает NaN/Infinity-
        # токены: _finite_json превращает их в null в facts (см.
        # test_non_finite_numbers_never_reach_facts_json). Overflow 1e400 же
        # отклоняется уже парсером, а не доезжает как inf.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = dict(META)
            meta["attempts"] = [{"duration_s": float("nan")}]
            artifact = write_artifact(root, meta=meta)
            facts = extractor.build_facts(artifact)
            self.assertIsNone(facts["attempts"][0]["duration_s"])
            json.dumps(facts, allow_nan=False)

            bad = root / "bad.json"
            bad.write_text('{"x": 1e400}', encoding="utf-8")
            with self.assertRaises(extractor.ExtractError):
                extractor._read_json(bad)


class ExistingDraftNumbersTest(_NumbersTestBase):
    def test_existing_draft_overflow_float_is_extract_error(self) -> None:
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "draft.json"
                path.write_text(
                    '{"lessons": [{"id": "x", "junk": ' + token + "}]}",
                    encoding="utf-8",
                )
                with self.assertRaises(extractor.ExtractError):
                    extractor._load_existing_draft(path)

    def test_existing_draft_normal_floats_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.json"
            path.write_text(
                '{"lessons": [{"id": "x", "junk": 0.5, "tiny": 1e-9, '
                '"huge": 1.5e300}]}',
                encoding="utf-8",
            )
            lessons = extractor._load_existing_draft(path)
        self.assertEqual(len(lessons), 1)
        self.assertEqual(lessons[0]["junk"], 0.5)
        self.assertEqual(lessons[0]["tiny"], 1e-9)
        self.assertEqual(lessons[0]["huge"], 1.5e300)

    def test_existing_draft_nan_infinity_tokens_still_rejected(self) -> None:
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "draft.json"
                path.write_text(
                    '{"lessons": [{"id": "x", "ttl_days": ' + token + "}]}",
                    encoding="utf-8",
                )
                with self.assertRaises(extractor.ExtractError):
                    extractor._load_existing_draft(path)

    def test_extract_lesson_refuses_draft_with_overflow_float(self) -> None:
        # Курированный draft с 1e400: --force не задан → fail-closed до
        # записи какого-либо Infinity.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            raw = '{"lessons": [{"id": "x", "junk": 1e400}]}'
            draft.write_text(raw, encoding="utf-8")
            with self.assertRaises(extractor.ExtractError):
                extractor._load_existing_draft(draft)
            self.assertEqual(draft.read_text(encoding="utf-8"), raw)


if __name__ == "__main__":
    unittest.main()
