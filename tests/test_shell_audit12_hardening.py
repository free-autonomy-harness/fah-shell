"""shell audit12: JSON/float/zip bounds in free files (ab_quality, ab_benchmark,
shell_support)."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import ab_benchmark, ab_quality, shell_support
from scripts.ab_support import HarnessError


class AbQualityAudit12Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_load_json_any_rejects_non_finite_and_overflow(self) -> None:
        for name, text in (
            ("nan.json", '{"x": NaN}'),
            ("inf.json", '{"x": Infinity}'),
            ("neg_inf.json", '{"x": -Infinity}'),
            ("overflow.json", '{"x": 1e400}'),
        ):
            with self.subTest(name=name):
                path = self.root / name
                path.write_text(text, encoding="utf-8")
                self.assertIsNone(ab_quality.load_json_any(path))
        ok = self.root / "ok.json"
        ok.write_text('{"x": 1.5, "n": 2}', encoding="utf-8")
        self.assertEqual(ab_quality.load_json_any(ok), {"x": 1.5, "n": 2})

    def test_load_json_any_rejects_deep_nesting(self) -> None:
        path = self.root / "deep.json"
        depth = 1000
        path.write_text("[" * depth + "1" + "]" * depth, encoding="utf-8")
        self.assertIsNone(ab_quality.load_json_any(path))
        # глубина в пределах лимита читается
        ok = self.root / "shallow.json"
        ok.write_text('{"a": [1, [2]]}', encoding="utf-8")
        self.assertEqual(ab_quality.load_json_any(ok), {"a": [1, [2]]})

    def test_huge_hunk_header_digits_do_not_crash(self) -> None:
        patch = (
            "diff --git a/x.py b/x.py\n"
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1," + "9" * 5000 + " +1,1 @@\n"
            "+x\n"
        )
        text = "@@ -1," + "9" * 5000 + " +1,1 @@\n+x\n"
        self.assertEqual(ab_quality.parse_patch_text(text), (1, []))
        self.assertEqual(ab_quality.parse_patch_text(patch), (1, ["x.py"]))
        # через patch_stats_from_dir (файл патча прогона) — без исключения
        run = self.root / "run"
        run.mkdir()
        (run / "patch.diff").write_text(patch, encoding="utf-8")
        self.assertEqual(ab_quality.patch_stats_from_dir(run), (1, ["x.py"]))

    def test_patch_size_value_deep_nesting_no_recursion_error(self) -> None:
        value: object = 1
        for _ in range(1000):
            value = [value]
        self.assertIsNone(
            ab_quality.patch_size_from_sources([{"patch_size": value}])
        )

    def test_pr_from_sources_huge_digits_is_unknown(self) -> None:
        huge = "https://github.com/o/r/pull/" + "9" * 5000
        self.assertEqual(
            ab_quality.pr_from_sources([{"pr_url": huge}]), (None, None)
        )
        self.assertEqual(
            ab_quality.pr_from_sources([{"pr": huge}]), (None, None)
        )
        self.assertEqual(
            ab_quality.pr_from_sources([{"pr_url": "https://x/o/r/pull/123"}]),
            (123, True),
        )

    def test_pr_url_zero_is_unknown(self) -> None:
        # /pull/0 — невалидный номер PR: unknown, а не (0, True).
        self.assertIsNone(ab_quality._safe_pr_number("0"))
        self.assertEqual(
            ab_quality.pr_from_sources(
                [{"pr_url": "https://x/o/r/pull/0"}]
            ),
            (None, None),
        )

    def test_too_deep_boundary_root_depth_one(self) -> None:
        # Граница MAX_JSON_DEPTH=100: корень depth=1, скаляр внутри 99
        # списков — depth=100 (принято), внутри 100 — depth=101 (отказ).
        def nested_json(n: int) -> str:
            return "[" * n + "1" + "]" * n

        accepted = self.root / "depth99.json"
        accepted.write_text(nested_json(99), encoding="utf-8")
        self.assertIsNotNone(ab_quality.load_json_any(accepted))
        rejected = self.root / "depth100.json"
        rejected.write_text(nested_json(100), encoding="utf-8")
        self.assertIsNone(ab_quality.load_json_any(rejected))


class AbBenchmarkAudit12Test(unittest.TestCase):
    def test_lab_score_huge_int_is_benchmark_error(self) -> None:
        with self.assertRaises(ab_benchmark.BenchmarkError):
            ab_benchmark._lab_score(10 ** 400, "lab[t/baseline]")
        with self.assertRaises(ab_benchmark.BenchmarkError):
            ab_benchmark._lab_score(float("nan"), "lab[t/baseline]")
        self.assertEqual(ab_benchmark._lab_score(1.0, "x"), 1.0)
        self.assertIsNone(ab_benchmark._lab_score(None, "x"))

    def test_avg_overflow_is_benchmark_error_not_inf(self) -> None:
        with self.assertRaises(ab_benchmark.BenchmarkError):
            ab_benchmark._avg([1e308, 1e308])
        self.assertEqual(ab_benchmark._avg([1.0, 2.0]), 1.5)

    def test_report_wall_time_overflow_fails_closed(self) -> None:
        subset = ab_benchmark.load_subset(
            Path(__file__).resolve().parents[1] / "benchmarks" / "ab_subset.json"
        )
        tasks = subset.tasks[:2]
        rows = [
            {
                "task_id": task.task_id,
                "mode": mode,
                "passed": True,
                "wall_time_s": 1e308,
            }
            for task in tasks
            for mode in ("baseline", "retrieved")
        ]
        with self.assertRaises(ab_benchmark.BenchmarkError):
            ab_benchmark.build_benchmark_report(subset, rows, tasks)


class ShellSupportZipAudit12Test(unittest.TestCase):
    def test_conflicting_zip_entries_raise_harness_error(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a", b"file")
            zf.writestr("a/b", b"nested")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
                with self.assertRaises(HarnessError):
                    shell_support.safe_extract_zip(zf, dest)
            self.assertEqual(list(dest.iterdir()), [dest / "a"])

    def test_conflicting_zip_reverse_order_hits_open_branch(self) -> None:
        # Обратный порядок записей: сначала `a/b` (создаёт каталог `a`),
        # затем файл `a` — падает на open(target, "wb"), а не на mkdir.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a/b", b"nested")
            zf.writestr("a", b"file")
        zip_bytes = buf.getvalue()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                with self.assertRaises(HarnessError):
                    shell_support.safe_extract_zip(zf, dest)
            # staging-вариант: dest не создан, .tmp-* убран.
            staged_dest = Path(tmp) / "staged"
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                with self.assertRaises(HarnessError):
                    shell_support._extract_staged(zf, staged_dest)
            self.assertFalse(staged_dest.exists())
            self.assertEqual(
                [p.name for p in Path(tmp).iterdir() if p.name.startswith("staged.tmp")],
                [],
            )

    def test_download_artifact_conflicting_zip_fails_closed_clean(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a", b"file")
            zf.writestr("a/b", b"nested")
        zip_bytes = buf.getvalue()

        gh = shell_support.GitHub(token="t")

        def fake_request(method, path, data=None, *, raw=False, timeout=60,
                         accept="application/vnd.github+json"):
            if path.endswith("/artifacts?per_page=100"):
                return {"artifacts": [
                    {"id": 11, "name": "harness-output", "expired": False}
                ]}
            if path.endswith("/artifacts/11/zip"):
                return zip_bytes
            raise AssertionError(f"unexpected request: {path}")

        gh._request = fake_request  # type: ignore[assignment]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "download"
            with self.assertRaises(HarnessError):
                gh.download_artifact_named("o/r", 7, "harness-output", dest)
            self.assertFalse(dest.exists())
            self.assertEqual(
                [p.name for p in Path(tmp).iterdir() if p.name.startswith("download.tmp")],
                [],
            )


if __name__ == "__main__":
    unittest.main()
