"""P4/GAP аудита fah-shell (shell-audit6): JSON-входы harness_bench и ab_benchmark.

Канон shell (PR #93/#99/#100): локальный JSON читается fail-closed —
symlink/не-обычный файл и файл больше лимита отклоняются до чтения целиком,
NaN/Infinity-литералы и float-переполнение (``1e400`` → ``inf``) запрещены.
Проверяем:
- harness_bench._load_json_file / load_manifest / load_fixtures: symlink,
  не-обычный файл (каталог/FIFO), oversized > MAX_JSON_FILE_BYTES, NaN/Infinity
  и 1e400 → BenchError; нормальный манифест/фикстуры проходят;
- ab_benchmark.load_subset / load_fixture_results: symlink/не-обычный файл,
  oversized и non-finite числа → BenchmarkError; нормальный вход проходит.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_benchmark  # noqa: E402
from scripts import harness_bench as hb  # noqa: E402
from scripts.ab_benchmark import (  # noqa: E402
    BenchmarkError,
    load_fixture_results,
    load_subset,
)
from tests.test_ab_benchmark import subset_data  # noqa: E402

BASE = "60c0f5e55f74a907b1605bff9af27fdc47009bc6"
OVERFLOW_TOKENS = ("1e400", "-1e400", "1e309", "-1e309")
NON_FINITE_TOKENS = ("NaN", "Infinity", "-Infinity")


def manifest_payload() -> dict:
    return {
        "schema": hb.SCHEMA_MANIFEST,
        "name": "json-safety",
        "tasks": [
            {
                "id": "demo/t1",
                "issue_body": "body",
                "base_sha": BASE,
                "model_pin": "m/x",
                "seed": 42,
            }
        ],
    }


def fixtures_payload() -> dict:
    return {
        "schema": hb.SCHEMA_FIXTURES,
        "results": [
            {"id": "demo/t1", "leg": "baseline", "attempts": 1, "seed": 42},
            {"id": "demo/t1", "leg": "retrieved", "attempts": 1, "seed": 42},
        ],
    }


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, payload: str | bytes) -> Path:
        path = self.dir / name
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        else:
            path.write_text(payload, encoding="utf-8")
        return path

    def make_symlink(self, name: str, target_payload: str) -> tuple[Path, Path]:
        outside = self.write(f"outside-{name}", target_payload)
        link = self.dir / name
        link.symlink_to(outside)
        return link, outside


class HarnessBenchJsonFilePathsTest(_Base):
    def test_normal_manifest_and_fixtures_still_load(self) -> None:
        manifest = hb.load_manifest(self.write("manifest.json", json.dumps(manifest_payload())))
        self.assertEqual(list(manifest.task_ids), ["demo/t1"])
        rows = hb.load_fixtures(self.write("fixtures.json", json.dumps(fixtures_payload())))
        self.assertEqual(len(rows), 2)

    def test_symlink_manifest_is_rejected(self) -> None:
        link, _ = self.make_symlink("manifest.json", json.dumps(manifest_payload()))
        with self.assertRaisesRegex(hb.BenchError, "symlink"):
            hb.load_manifest(link)

    def test_symlink_fixtures_is_rejected(self) -> None:
        link, _ = self.make_symlink("fixtures.json", json.dumps(fixtures_payload()))
        with self.assertRaisesRegex(hb.BenchError, "symlink"):
            hb.load_fixtures(link)

    def test_internal_symlink_is_rejected_too(self) -> None:
        real = self.write("real-manifest.json", json.dumps(manifest_payload()))
        link = self.dir / "manifest.json"
        link.symlink_to(real)
        with self.assertRaisesRegex(hb.BenchError, "symlink"):
            hb.load_manifest(link)

    def test_directory_and_fifo_are_rejected_as_non_regular(self) -> None:
        directory = self.dir / "manifest-dir.json"
        directory.mkdir()
        with self.assertRaisesRegex(hb.BenchError, "regular"):
            hb.load_manifest(directory)
        if hasattr(os, "mkfifo"):
            fifo = self.dir / "fifo.json"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(hb.BenchError, "regular"):
                hb.load_fixtures(fifo)

    def test_oversized_file_is_rejected(self) -> None:
        path = self.write("manifest.json", json.dumps(manifest_payload()))
        with mock.patch.object(hb, "MAX_JSON_FILE_BYTES", 16):
            with self.assertRaisesRegex(hb.BenchError, "больше лимита"):
                hb.load_manifest(path)
            with self.assertRaisesRegex(hb.BenchError, "больше лимита"):
                hb.load_fixtures(self.write("fixtures.json", json.dumps(fixtures_payload())))

    def test_file_exactly_at_limit_is_accepted(self) -> None:
        text = json.dumps(manifest_payload())
        path = self.write("manifest.json", text)
        with mock.patch.object(hb, "MAX_JSON_FILE_BYTES", len(text.encode("utf-8"))):
            self.assertEqual(list(hb.load_manifest(path).task_ids), ["demo/t1"])

    def test_non_finite_and_overflow_numbers_are_rejected(self) -> None:
        for token in NON_FINITE_TOKENS + OVERFLOW_TOKENS:
            with self.subTest(token=token):
                raw = (
                    '{"schema": "fah-shell-jobbench-bench-manifest/v1", '
                    '"name": "x", "junk": ' + token + ', "tasks": []}'
                )
                path = self.write(f"bad-{token}.json", raw)
                with self.assertRaises(hb.BenchError):
                    hb.load_manifest(path)

    def test_fixtures_nan_and_overflow_rejected(self) -> None:
        for token in NON_FINITE_TOKENS + OVERFLOW_TOKENS:
            with self.subTest(token=token):
                raw = '{"results": [], "junk": ' + token + "}"
                path = self.write(f"fixtures-{token}.json", raw)
                with self.assertRaises(hb.BenchError):
                    hb.load_fixtures(path)

    def test_normal_floats_pass(self) -> None:
        raw = (
            '{"results": [{"id": "demo/t1", "leg": "baseline", '
            '"x": 0.5, "tiny": 1e-9, "huge": 1.5e300}]}'
        )
        rows = hb.load_fixtures(self.write("fixtures.json", raw))
        self.assertEqual(rows[0]["x"], 0.5)

    def test_parse_float_helper_accepts_finite_and_rejects_overflow(self) -> None:
        self.assertEqual(hb._parse_json_float("0.5"), 0.5)
        self.assertEqual(hb._parse_json_float("1.5e300"), 1.5e300)
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    hb._parse_json_float(token)


class AbBenchmarkJsonFilePathsTest(_Base):
    def test_normal_subset_and_fixtures_still_load(self) -> None:
        data = subset_data()
        subset = load_subset(self.write("subset.json", json.dumps(data)))
        self.assertEqual(subset.subset_sha256(), ab_benchmark.parse_subset(data).subset_sha256())
        fixtures = self.write(
            "fixtures.json",
            json.dumps(
                {
                    "results": [
                        {"task_id": "demo/t1", "mode": "baseline"},
                        {"task_id": "demo/t1", "mode": "retrieved"},
                    ]
                }
            ),
        )
        self.assertEqual(len(load_fixture_results(fixtures)), 2)

    def test_symlink_subset_and_fixtures_are_rejected(self) -> None:
        link, _ = self.make_symlink("subset.json", json.dumps(subset_data()))
        with self.assertRaisesRegex(BenchmarkError, "symlink"):
            load_subset(link)
        link, _ = self.make_symlink("fixtures.json", '{"results": []}')
        with self.assertRaisesRegex(BenchmarkError, "symlink"):
            load_fixture_results(link)

    def test_directory_and_fifo_are_rejected_as_non_regular(self) -> None:
        directory = self.dir / "subset-dir.json"
        directory.mkdir()
        with self.assertRaisesRegex(BenchmarkError, "regular"):
            load_subset(directory)
        if hasattr(os, "mkfifo"):
            fifo = self.dir / "fifo-fixtures.json"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(BenchmarkError, "regular"):
                load_fixture_results(fifo)

    def test_oversized_is_rejected(self) -> None:
        path = self.write("subset.json", json.dumps(subset_data()))
        with mock.patch.object(ab_benchmark, "MAX_JSON_FILE_BYTES", 16):
            with self.assertRaisesRegex(BenchmarkError, "больше лимита"):
                load_subset(path)

    def test_non_finite_and_overflow_numbers_are_rejected(self) -> None:
        for token in NON_FINITE_TOKENS + OVERFLOW_TOKENS:
            with self.subTest(token=token):
                raw = '{"results": [], "junk": ' + token + "}"
                path = self.write(f"fixtures-{token}.json", raw)
                with self.assertRaises(BenchmarkError):
                    load_fixture_results(path)

    def test_parse_float_helper_accepts_finite_and_rejects_overflow(self) -> None:
        self.assertEqual(ab_benchmark._parse_json_float("0.5"), 0.5)
        for token in OVERFLOW_TOKENS:
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    ab_benchmark._parse_json_float(token)

    def test_regular_file_mode_is_preserved(self) -> None:
        # Обычный файл после stat.S_ISREG-проверки читается как раньше.
        path = self.write("subset.json", json.dumps(subset_data()))
        self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
        self.assertEqual(load_subset(path).name, subset_data()["name"])


if __name__ == "__main__":
    unittest.main()
