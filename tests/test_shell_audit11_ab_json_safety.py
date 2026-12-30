"""P3 shell audit11: bounded/symlink-safe чтения и числовые границы в
ab_report.py / ab_compare.py / probe_budget.py / meta_review_report.py /
key_select.py (свободные файлы после merge #75/#76/#102/#104).

Контракт-канон shell: локальный файл читается fail-closed — symlink, FIFO и
файл больше лимита отклоняются до чтения целиком; целое вне диапазона float
(JSON-литерал 1e400 -> inf) не должно ронять CLI сырым OverflowError/ValueError.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_compare, ab_report, key_select, meta_review_report  # noqa: E402
from scripts import probe_budget  # noqa: E402


def _run_module(module: str, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    mod = {
        "ab_report": ab_report,
        "ab_compare": ab_compare,
        "probe_budget": probe_budget,
        "meta_review_report": meta_review_report,
    }[module]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mod.main(argv)
    return rc, out.getvalue(), err.getvalue()


class AbReportAudit11Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def _run(self, name: str, meta: str = '{"status":"success","attempts":[]}') -> Path:
        run = self.dir / name
        run.mkdir(parents=True, exist_ok=True)
        (run / "meta.json").write_text(meta, encoding="utf-8")
        return run

    def test_overflow_integer_sidecar_does_not_crash_cli(self) -> None:
        run = self._run("run-a")
        # 1e400 json.loads -> inf; int(inf) раньше кидал OverflowError мимо
        # main() (только except (ValueError, OSError)) -> сырой traceback.
        (run / "pr.json").write_text(
            '{"number": 1, "state": "open", "changed_files": 1, '
            '"additions": 1e400, "deletions": 0}',
            encoding="utf-8",
        )
        out = Path(self.tmp.name) / "report.json"
        rc, _, err = _run_module(
            "ab_report", ["--artifacts", str(self.dir), "--report", str(out)]
        )
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        written = json.loads(out.read_text(encoding="utf-8"))
        row = written["rows"][0]
        patch = row["patch_size"]
        if isinstance(patch, dict):
            self.assertIsNone(patch.get("additions"))
        else:
            self.assertIsNone(patch)

    def test_symlink_meta_is_not_read(self) -> None:
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text('{"status":"success","attempts":[]}', encoding="utf-8")
        run = self.dir / "run-symlink"
        run.mkdir()
        (run / "meta.json").symlink_to(outside)
        self.assertEqual(ab_report.load_json(run / "meta.json"), {})
        rc, out, err = _run_module("ab_report", ["--artifacts", str(self.dir)])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("run-symlink", out)

    def test_fifo_meta_does_not_hang(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unavailable")
        run = self.dir / "run-fifo"
        run.mkdir()
        os.mkfifo(run / "meta.json")
        rc, out, err = _run_module("ab_report", ["--artifacts", str(self.dir)])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("run-fifo", out)

    def test_oversized_meta_is_ignored(self) -> None:
        run = self._run("run-big", '{"status":"success","x":"' + "a" * 100 + '"}')
        import scripts.ab_report as ab
        original = ab.MAX_ARTIFACT_FILE_BYTES
        ab.MAX_ARTIFACT_FILE_BYTES = 16
        try:
            self.assertEqual(ab.load_json(run / "meta.json"), {})
        finally:
            ab.MAX_ARTIFACT_FILE_BYTES = original

    def test_symlink_dry_run_and_outcomes_and_prompt_not_followed(self) -> None:
        outside = Path(self.tmp.name) / "outside.json"
        outside.write_text('{"run-a": {"pr": 99}}', encoding="utf-8")
        run = self._run("run-a")
        (run / "dry_run_prs.json").symlink_to(outside)
        (self.dir / "outcomes.json").symlink_to(outside)
        report = ab_report.build_report(self.dir, None)
        self.assertIsNone(report["rows"][0]["pr"])
        self.assertIsNone(report["rows"][0]["merged"])

    def test_symlink_run_dir_is_skipped(self) -> None:
        outside = Path(self.tmp.name) / "outside-run"
        outside.mkdir()
        (outside / "meta.json").write_text('{"status":"success","attempts":[]}')
        (self.dir / "run-link").symlink_to(outside, target_is_directory=True)
        self.assertEqual(ab_report.build_report(self.dir, None)["rows"], [])

    def test_prompt_symlink_is_violation_not_read(self) -> None:
        outside = Path(self.tmp.name) / "outside-prompt.txt"
        outside.write_text("PROMPT", encoding="utf-8")
        run = self._run("pair1-baseline")
        (run / "prompt.txt").symlink_to(outside)
        violations = ab_report.baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-baseline" in v for v in violations))


class AbCompareAudit11Test(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_symlink_report_rejected_and_windows_not_followed(self) -> None:
        outside = self.dir / "outside.json"
        outside.write_text(json.dumps({
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": [{"pair": "p1",
                       "baseline": {"status": "success", "pr": 1},
                       "retrieved": {"status": "success", "pr": 1}}],
        }), encoding="utf-8")
        link = self.dir / "ab_batch_report.json"
        link.symlink_to(outside)
        rc, out, err = _run_module(
            "ab_compare", [str(link), "--min-pairs", "1"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("ошибка", err)
        self.assertNotIn("Traceback", err)
        # symlink внутри каталога обхода не читается
        sub = self.dir / "sub"
        sub.mkdir()
        (sub / "link_ab_batch_report.json").symlink_to(outside)
        with self.assertRaises(FileNotFoundError):
            ab_compare.compare([str(sub)])

    def test_fifo_report_does_not_hang(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unavailable")
        fifo = self.dir / "ab_batch_report.json"
        os.mkfifo(fifo)
        with self.assertRaises(FileNotFoundError):
            ab_compare.compare([str(fifo)])

    def test_huge_integer_patch_size_and_finite_metric_overflow(self) -> None:
        # patch_size = 10**400 (валидный JSON-int): раньше round(sum/len)
        # кидал OverflowError; теперь unknown (None), CLI rc=0.
        huge = 10 ** 400
        pair = {
            "pair": "p1",
            "baseline": {"status": "success", "pr": 1, "wall_s": 10,
                         "cost_usd": 0.1, "patch_size": huge},
            "retrieved": {"status": "success", "pr": 1, "wall_s": 10,
                          "cost_usd": 0.1, "patch_size": huge},
        }
        path = self.dir / "ab_batch_report.json"
        path.write_text(json.dumps({"finished_at": "2026-01-01T00:00:00+00:00",
                                    "pairs": [pair]}), encoding="utf-8")
        result = ab_compare.compare([str(path)], min_pairs=1)
        self.assertIsNone(result["baseline"]["patch_size_avg"])
        self.assertIsNone(result["baseline"]["retries_sum"])

    def test_finite_float_sum_overflow_is_unknown_not_strict_json_crash(self) -> None:
        # Две конечные 1e308 в wall_s/cost_usd дают inf-сумму: раньше JSON
        # dumps(allow_nan=False) кидал ValueError мимо main() -> traceback rc=1.
        def leg():
            return {"status": "success", "pr": 1, "wall_s": 1e308,
                    "cost_usd": 1e308, "attempts": 1, "lessons": 1}
        path = self.dir / "ab_batch_report.json"
        path.write_text(json.dumps({
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": [{"pair": f"p{i}", "baseline": leg(), "retrieved": leg()}
                      for i in range(2)],
        }), encoding="utf-8")
        rc, out, err = _run_module(
            "ab_compare", [str(path), "--min-pairs", "1", "--format", "json"]
        )
        self.assertEqual(rc, 0, err)
        parsed = json.loads(out, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        self.assertIsNone(parsed["baseline"]["wall_s_avg"])
        self.assertIsNone(parsed["baseline"]["cost_usd_sum"])

    def test_empty_mode_stats_sums_are_zero_like_base(self) -> None:
        # nit: пустой список attempts/lessons на базе давал 0, а не None.
        stats = ab_compare.mode_stats([], "baseline", [])
        self.assertEqual(stats["attempts_sum"], 0)
        self.assertEqual(stats["lessons_sum"], 0)
        # Остальные поля пустого отчёта — как на базе:
        self.assertIsNone(stats["attempts_avg"])
        self.assertIsNone(stats["wall_s_avg"])
        self.assertIsNone(stats["wall_s_median"])
        self.assertEqual(stats["wall_s_count"], 0)
        self.assertIsNone(stats["cost_usd_sum"])
        self.assertIsNone(stats["cost_usd_avg"])
        self.assertEqual(stats["cost_usd_count"], 0)
        self.assertEqual(stats["lessons_count"], 0)
        self.assertIsNone(stats["retries_sum"])
        self.assertEqual(stats["retries_known"], 0)
        self.assertIsNone(stats["patch_size_avg"])
        self.assertEqual(stats["patch_size_count"], 0)
        self.assertIsNone(stats["regression_files_total"])
        self.assertEqual(stats["regression_files_known"], 0)
        self.assertEqual(stats["pairs_total"], 0)
        self.assertIsNone(stats["success_pr_rate"])

    def test_empty_report_cli_success_pr_json(self) -> None:
        path = self.dir / "empty_ab_batch_report.json"
        path.write_text(json.dumps({
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": [],
        }), encoding="utf-8")
        rc, out, err = _run_module(
            "ab_compare", [str(path), "--min-pairs", "1", "--format", "json"]
        )
        self.assertEqual(rc, 0, err)
        parsed = json.loads(out)
        self.assertEqual(parsed["baseline"]["attempts_sum"], 0)
        self.assertEqual(parsed["baseline"]["lessons_sum"], 0)
        self.assertEqual(parsed["retrieved"]["attempts_sum"], 0)
        self.assertEqual(parsed["retrieved"]["lessons_sum"], 0)


class ProbeBudgetSymlinkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_symlink_run_dir_is_skipped(self) -> None:
        outside = Path(self.tmp.name) / "outside-run"
        outside.mkdir()
        (outside / "meta.json").write_text('{"status":"success"}', encoding="utf-8")
        (outside / "memory.json").write_text('{"enabled": true}', encoding="utf-8")
        (outside / "usage.json").write_text(
            '{"estimated_cost": 1.0, "api_calls": 1, "input_tokens": 1, "output_tokens": 1}',
            encoding="utf-8",
        )
        (self.dir / "run-link").symlink_to(outside, target_is_directory=True)
        report = probe_budget.build_report(self.dir)
        self.assertEqual(report["probes"], [])
        self.assertEqual(report["stats"]["runs_without_meta"], 0)


class MetaReviewInputSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_symlink_and_fifo_result_rejected_without_hang(self) -> None:
        payload = {
            "repo": "o/r", "pr": 1, "verdict": "approve",
            "conclusion": "success", "degraded": False, "harness2": None,
        }
        outside = self.dir / "outside.json"
        outside.write_text(json.dumps(payload), encoding="utf-8")
        link = self.dir / "result.json"
        link.symlink_to(outside)
        rc, _, err = _run_module(
            "meta_review_report",
            ["--result", str(link), "--out", str(self.dir / "out")],
        )
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", err)
        self.assertNotIn("Traceback", err)
        if hasattr(os, "mkfifo"):
            fifo = self.dir / "fifo.json"
            os.mkfifo(fifo)
            rc2, _, err2 = _run_module(
                "meta_review_report",
                ["--result", str(fifo), "--out", str(self.dir / "out2")],
            )
            self.assertEqual(rc2, 2)
            self.assertIn("unreadable", err2)

    def test_oversized_result_rejected(self) -> None:
        payload = {
            "repo": "o/r", "pr": 1, "verdict": "approve",
            "conclusion": "success", "degraded": False, "harness2": None,
            "pad": "a" * 100,
        }
        path = self.dir / "big.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        original = meta_review_report.MAX_INPUT_FILE_BYTES
        meta_review_report.MAX_INPUT_FILE_BYTES = 16
        try:
            rc, _, err = _run_module(
                "meta_review_report",
                ["--result", str(path), "--out", str(self.dir / "out")],
            )
        finally:
            meta_review_report.MAX_INPUT_FILE_BYTES = original
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", err)


class KeySelectIntegerBoundsTest(unittest.TestCase):
    def test_huge_key_index_is_garbage_not_crash(self) -> None:
        name = "NVIDIA_API_KEY_" + "9" * 5000
        self.assertIsNone(key_select.numbered_index("nvidia", name))
        self.assertFalse(key_select.is_canonical_name("nvidia", name))
        self.assertIsNone(key_select.key_queue("nvidia", name))

    def test_huge_discriminator_is_contract_error(self) -> None:
        env = {"NVIDIA_API_KEY_2": "a"}
        with self.assertRaises(key_select.KeySelectionError):
            key_select.select_key_name("nvidia", "service", "9" * 5000, env,
                                       {"providers": {"nvidia": {"limit": 1}}})
        with self.assertRaises(key_select.KeySelectionError):
            key_select.per_key_limit(
                "nvidia", {"providers": {"nvidia": {"limit": "9" * 5000}}}
            )

    def test_huge_native_int_is_contract_error_not_valueerror(self) -> None:
        # repr(-10**5000) > 4300 цифр кидает сырой ValueError; контракт —
        # KeySelectionError.
        with self.assertRaises(key_select.KeySelectionError):
            key_select._positive_int(-(10 ** 5000), "x")
        with self.assertRaises(key_select.KeySelectionError):
            key_select._discriminator(-(10 ** 5000))
        # Публичный путь: discriminator как native int через select_key_name.
        env = {"NVIDIA_API_KEY_2": "a"}
        with self.assertRaises(key_select.KeySelectionError):
            key_select.select_key_name(
                "nvidia", "service", -(10 ** 5000), env,
                {"providers": {"nvidia": {"limit": 1}}},
            )

    def test_huge_yaml_limit_is_contract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "providers:\n  nvidia:\n    limit: " + "9" * 5000 + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(key_select.KeySelectionError):
                key_select.load_config(path)


if __name__ == "__main__":
    unittest.main()
