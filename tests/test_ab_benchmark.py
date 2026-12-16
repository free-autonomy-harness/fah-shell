"""Slice 1 #195: subset loader, schema нормализации, отчёт, runner-интерфейс.

Все проверки офлайн: FixtureRunner на локальных фикстурах, JobBench —
только построение плана (живой baseline/retrieved — шаг 2). Сеть и модель
не вызываются.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_benchmark import (  # noqa: E402
    MODES,
    BenchmarkError,
    FixtureRunner,
    JobBenchLabRunner,
    build_benchmark_report,
    build_jobbench_plan,
    load_fixture_results,
    load_subset,
    main,
    normalize_task_result,
    parse_subset,
    render_markdown,
    select_tasks,
)

BASE_SHA = "ca4a53f43c4d5fd57cca804778045d8d2dfce488"
DOMAIN = "bookkeeping_accounting_and_auditing_clerks"
T1 = f"{DOMAIN}/task1"
T2 = f"{DOMAIN}/task2"
T3 = f"{DOMAIN}/task3"

AB_REPORT_ROW_KEYS = {
    "run", "pair", "mode", "status", "route", "model", "attempts",
    "wall_time_s", "api_calls", "tokens", "cost_usd", "lessons_selected",
    "lessons_skipped", "playbook", "playbook_sha256", "issue_sha256",
    "merged", "reverted", "pr_iterations", "memory_error", "valid_pr",
    "verify_passed", "retry_reason", "patch_size", "merge_sha",
}
AB_REPORT_MODE_KEYS = {
    "runs", "merged_rate", "revert_rate", "avg_attempts", "avg_wall_time_s",
    "total_cost_usd", "avg_lessons_selected",
}


def subset_data(**overrides) -> dict:
    data = {
        "schema": "fah-shell-ab-benchmark-subset/v1",
        "name": "test-subset",
        "backend": "jobbench-fallback",
        "pinned": {
            "model": "nvidia/z-ai/glm-5.3-flash",
            "seed": 42,
            "base_sha": BASE_SHA,
        },
        "modes": ["baseline", "retrieved"],
        "tasks": [
            {"task_id": T1, "domain": DOMAIN},
            {"task_id": T2, "domain": DOMAIN},
            {"task_id": T3, "domain": DOMAIN},
        ],
    }
    data.update(overrides)
    return data


def raw_results() -> list[dict]:
    """Сквозной пример: task2 — improvement, task3 — regression."""
    return [
        {"task_id": T1, "mode": "baseline", "passed": True, "verify_passed": True,
         "merged": True, "attempts": 1, "pr_iterations": 1, "retry_count": 0,
         "patch_ref": "fixture://p1b.diff", "patch_size": 120, "wall_time_s": 10.0,
         "merge_sha": "a" * 40},
        {"task_id": T1, "mode": "retrieved", "passed": True, "verify_passed": True,
         "merged": True, "attempts": 1, "pr_iterations": 1, "retry_count": 0,
         "patch_ref": "fixture://p1r.diff", "patch_size": 110, "wall_time_s": 9.0,
         "merge_sha": "b" * 40},
        {"task_id": T2, "mode": "baseline", "passed": False, "verify_passed": False,
         "merged": False, "attempts": 2, "pr_iterations": 2, "retry_count": 1,
         "retry_reason": "test_failure", "patch_ref": "fixture://p2b.diff",
         "patch_size": 80, "wall_time_s": 20.0},
        {"task_id": T2, "mode": "retrieved", "passed": True, "verify_passed": True,
         "merged": True, "attempts": 3, "pr_iterations": 3, "retry_count": 2,
         "patch_ref": "fixture://p2r.diff", "patch_size": 90, "wall_time_s": 25.0,
         "merge_sha": "c" * 40},
        {"task_id": T3, "mode": "baseline", "passed": True, "verify_passed": True,
         "merged": True, "attempts": 1, "pr_iterations": 1, "retry_count": 0,
         "patch_ref": "fixture://p3b.diff", "patch_size": 200, "wall_time_s": 12.0,
         "merge_sha": "d" * 40},
        {"task_id": T3, "mode": "retrieved", "passed": False, "verify_passed": False,
         "merged": False, "attempts": 2, "pr_iterations": 2, "retry_count": 1,
         "retry_reason": "verify_failed", "patch_ref": "fixture://p3r.diff",
         "patch_size": 210, "wall_time_s": 22.0},
    ]


class SubsetLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _write(self, data: dict, name: str = "subset.json") -> Path:
        path = self.dir / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_manifest_pins_model_seed_base_and_hash(self) -> None:
        subset = parse_subset(subset_data())
        manifest = subset.manifest()
        self.assertEqual(manifest["schema"], "fah-shell-ab-benchmark-manifest/v1")
        self.assertEqual(manifest["model"], "nvidia/z-ai/glm-5.3-flash")
        self.assertEqual(manifest["seed"], 42)
        self.assertEqual(manifest["base_sha"], BASE_SHA)
        self.assertEqual(manifest["modes"], ["baseline", "retrieved"])
        self.assertEqual(manifest["task_ids"], [T1, T2, T3])
        self.assertEqual(len(manifest["subset_sha256"]), 64)

    def test_subset_hash_stable_under_key_order(self) -> None:
        data = subset_data()
        shuffled = {
            "tasks": [
                {"domain": DOMAIN, "task_id": T1},
                {"domain": DOMAIN, "task_id": T2},
                {"domain": DOMAIN, "task_id": T3},
            ],
            "pinned": {"base_sha": BASE_SHA, "seed": 42,
                       "model": "nvidia/z-ai/glm-5.3-flash"},
            "backend": "jobbench-fallback",
            "name": "test-subset",
            "schema": "fah-shell-ab-benchmark-subset/v1",
            "modes": ["retrieved", "baseline"][::-1],
        }
        self.assertEqual(
            parse_subset(data).subset_sha256(),
            parse_subset(shuffled).subset_sha256(),
        )
        changed = copy.deepcopy(data)
        changed["pinned"]["seed"] = 43
        self.assertNotEqual(
            parse_subset(data).subset_sha256(),
            parse_subset(changed).subset_sha256(),
        )

    def test_loader_from_file(self) -> None:
        subset = load_subset(self._write(subset_data()))
        self.assertEqual(subset.task_ids, [T1, T2, T3])

    def test_loader_rejects_missing_or_bad_pins(self) -> None:
        mutations = []
        missing_seed = subset_data()
        del missing_seed["pinned"]["seed"]
        mutations.append(missing_seed)
        bad_sha = subset_data()
        bad_sha["pinned"] = {**bad_sha["pinned"], "base_sha": "deadbeef"}
        mutations.append(bad_sha)
        blank_model = subset_data()
        blank_model["pinned"] = {**blank_model["pinned"], "model": " " }
        mutations.append(blank_model)
        extra_pin = subset_data()
        extra_pin["pinned"] = {**extra_pin["pinned"], "temperature": 0}
        mutations.append(extra_pin)
        for data in mutations:
            with self.subTest(data=data["pinned"]):
                with self.assertRaises(BenchmarkError):
                    parse_subset(data)

    def test_loader_rejects_bad_schema_backend_modes_and_tasks(self) -> None:
        cases = []
        cases.append(subset_data(schema="other/v9"))
        cases.append(subset_data(backend="unknown-bench"))
        cases.append(subset_data(modes=["retrieved", "baseline"]))
        cases.append(subset_data(modes=["baseline"]))
        cases.append(subset_data(tasks=[]))
        dup = subset_data()
        dup["tasks"] = [dup["tasks"][0], dict(dup["tasks"][0])]
        cases.append(dup)
        extra_task = subset_data()
        extra_task["tasks"] = [{**extra_task["tasks"][0], "url": "https://x"}]
        cases.append(extra_task)
        for data in cases:
            with self.subTest(data={k: data.get(k) for k in ("schema", "backend", "modes")}):
                with self.assertRaises(BenchmarkError):
                    parse_subset(data)

    def test_swe_bench_lite_backend_accepted_on_fixed_subset(self) -> None:
        # Тело #195: SWE-bench Lite предпочтителен; loader принимает его как
        # пин фиксированного подмножества, но сам ничего не качает.
        subset = parse_subset(subset_data(backend="swe-bench-lite"))
        self.assertEqual(subset.backend, "swe-bench-lite")

    def test_select_tasks_uses_declared_order(self) -> None:
        subset = parse_subset(subset_data())
        self.assertEqual(
            [t.task_id for t in select_tasks(subset, [T3, T1])], [T1, T3]
        )
        self.assertEqual([t.task_id for t in select_tasks(subset, limit=2)], [T1, T2])
        with self.assertRaises(BenchmarkError):
            select_tasks(subset, ["nope/task9"])
        with self.assertRaises(BenchmarkError):
            select_tasks(subset, limit=0)

    def test_committed_subset_is_valid_and_pinned(self) -> None:
        subset = load_subset(ROOT / "benchmarks" / "ab_subset.json")
        self.assertEqual(subset.backend, "jobbench-fallback")
        self.assertEqual(subset.pinned.base_sha, BASE_SHA)
        self.assertEqual(subset.pinned.seed, 42)
        self.assertEqual(len(subset.tasks), 3)
        self.assertTrue(all(t.domain == DOMAIN for t in subset.tasks))


class NormalizeSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.subset = parse_subset(subset_data())
        self.task = self.subset.tasks[0]

    def test_minimal_result_unknowns_are_none_not_false(self) -> None:
        row = normalize_task_result(
            {"task_id": T1, "mode": "baseline"}, self.subset, self.task, "baseline"
        )
        self.assertIsNone(row["passed"])
        self.assertIsNone(row["verify_passed"])
        self.assertIsNone(row["merged"])
        self.assertIsNone(row["patch_size"])
        self.assertIsNone(row["patch_ref"])
        self.assertIsNone(row["pr_iterations"])
        self.assertIsNone(row["retry_count"])
        self.assertIsNone(row["retried"])
        self.assertEqual(row["status"], "unknown")
        # Runner-контекст пина подставляется, а не выдумывается результатом.
        self.assertEqual(row["model"], self.subset.pinned.model)
        self.assertEqual(row["seed"], 42)
        self.assertEqual(row["base_sha"], BASE_SHA)
        self.assertEqual(row["lessons_selected"], 0)  # baseline = память выключена

    def test_passed_derived_from_status_and_verify_from_tests(self) -> None:
        row = normalize_task_result(
            {"task_id": T1, "mode": "retrieved", "status": "success",
             "tests_run": 4, "tests_passed": 4},
            self.subset, self.task, "retrieved",
        )
        self.assertIs(row["passed"], True)
        self.assertIs(row["verify_passed"], True)
        self.assertIsNone(row["lessons_selected"])  # retrieved без данных — unknown

    def test_retry_derivation_precedence(self) -> None:
        by_iterations = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "pr_iterations": 3},
            self.subset, self.task, "baseline",
        )
        self.assertEqual(by_iterations["retry_count"], 2)
        self.assertIs(by_iterations["retried"], True)
        by_attempts = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "attempts": 2},
            self.subset, self.task, "baseline",
        )
        self.assertEqual(by_attempts["retry_count"], 1)
        explicit_wins = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "pr_iterations": 5, "retry_count": 1},
            self.subset, self.task, "baseline",
        )
        self.assertEqual(explicit_wins["retry_count"], 1)

    def test_bool_int_one_zero_accepted(self) -> None:
        row = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "passed": 1, "merged": 0},
            self.subset, self.task, "baseline",
        )
        self.assertIs(row["passed"], True)
        self.assertIs(row["merged"], False)

    def test_bad_types_rejected(self) -> None:
        bad_results = [
            {"task_id": T1, "mode": "baseline", "passed": "yes"},
            {"task_id": T1, "mode": "baseline", "patch_size": -1},
            {"task_id": T1, "mode": "baseline", "attempts": True},
            {"task_id": T1, "mode": "baseline", "wall_time_s": "soon"},
            {"task_id": T1, "mode": "shadow"},
            {"task_id": T2, "mode": "baseline"},
        ]
        for raw in bad_results:
            with self.subTest(raw=raw):
                with self.assertRaises(BenchmarkError):
                    normalize_task_result(raw, self.subset, self.task, "baseline")

    def test_patch_link_alias_maps_to_patch_ref(self) -> None:
        row = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "patch_link": "https://example.test/p.diff"},
            self.subset, self.task, "baseline",
        )
        self.assertEqual(row["patch_ref"], "https://example.test/p.diff")


class FixtureRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.subset = parse_subset(subset_data())

    def test_missing_and_duplicate_fixtures_raise(self) -> None:
        runner = FixtureRunner([{"task_id": T1, "mode": "baseline", "passed": True}])
        with self.assertRaises(BenchmarkError):
            runner.run_task(self.subset.tasks[1], "baseline", self.subset)
        with self.assertRaises(BenchmarkError):
            FixtureRunner([
                {"task_id": T1, "mode": "baseline"},
                {"task_id": T1, "mode": "baseline"},
            ])

    def test_load_fixture_results_validates_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixtures.json"
            path.write_text(json.dumps({
                "schema": "wrong/v1", "results": [],
            }), encoding="utf-8")
            with self.assertRaises(BenchmarkError):
                load_fixture_results(path)
            path.write_text(json.dumps({
                "schema": "fah-shell-ab-benchmark-fixtures/v1",
                "results": [{"task_id": T1, "mode": "baseline", "passed": True}],
            }), encoding="utf-8")
            self.assertEqual(len(load_fixture_results(path)), 1)


class ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.subset = parse_subset(subset_data())
        self.report = build_benchmark_report(self.subset, raw_results())

    def test_quality_metrics_and_comparison(self) -> None:
        by_mode = self.report["by_mode"]
        self.assertAlmostEqual(by_mode["baseline"]["pass_rate"], 2 / 3, places=4)
        self.assertAlmostEqual(by_mode["retrieved"]["pass_rate"], 2 / 3, places=4)
        self.assertAlmostEqual(by_mode["baseline"]["verify_success_rate"], 2 / 3, places=4)
        self.assertAlmostEqual(by_mode["retrieved"]["merged_rate"], 2 / 3, places=4)
        self.assertAlmostEqual(by_mode["baseline"]["retry_rate"], 1 / 3, places=4)
        self.assertAlmostEqual(by_mode["retrieved"]["retry_rate"], 2 / 3, places=4)
        self.assertAlmostEqual(by_mode["baseline"]["avg_patch_size"], (120 + 80 + 200) / 3, places=2)
        comparison = self.report["comparison"]
        self.assertEqual(comparison["regressions"], [T3])
        self.assertEqual(comparison["regression_count"], 1)
        self.assertEqual(comparison["improvements"], [T2])
        self.assertEqual(comparison["pass_rate_delta"], 0.0)
        self.assertTrue(comparison["pinning_ok"])
        self.assertTrue(comparison["complete_pairs"])
        self.assertTrue(comparison["comparable"])
        self.assertEqual(self.report["baseline_check"], [])
        self.assertIs(self.report["by_pair"][T3]["regression"], True)
        self.assertIs(self.report["by_pair"][T2]["improvement"], True)

    def test_rows_order_deterministic_regardless_of_input_order(self) -> None:
        shuffled = list(reversed(raw_results()))
        report = build_benchmark_report(self.subset, shuffled)
        self.assertEqual(
            [(r["task_id"], r["mode"]) for r in report["rows"]],
            [(t, m) for t in (T1, T2, T3) for m in MODES],
        )

    def test_unknown_rates_are_none_not_zero(self) -> None:
        report = build_benchmark_report(
            self.subset,
            [{"task_id": T1, "mode": "baseline"}, {"task_id": T1, "mode": "retrieved"}],
            tasks=[self.subset.tasks[0]],
        )
        self.assertIsNone(report["by_mode"]["baseline"]["pass_rate"])
        self.assertIsNone(report["by_mode"]["retrieved"]["verify_success_rate"])
        self.assertIsNone(report["by_mode"]["baseline"]["avg_patch_size"])
        self.assertIsNone(report["by_pair"][T1]["regression"])

    def test_pinning_mismatch_and_missing_mode_flagged(self) -> None:
        results = raw_results()
        results[1] = {**results[1], "model": "other/model", "seed": 7}
        results = results[:-1]  # retrieved у T3 отсутствует
        report = build_benchmark_report(self.subset, results)
        comparison = report["comparison"]
        self.assertFalse(comparison["pinning_ok"])
        self.assertFalse(comparison["complete_pairs"])
        self.assertFalse(comparison["comparable"])
        joined = "\n".join(report["baseline_check"])
        self.assertIn("model=", joined)
        self.assertIn("seed=", joined)
        self.assertIn(f"{T3}: missing retrieved", joined)

    def test_report_compatible_with_ab_report_fields(self) -> None:
        self.assertTrue({"rows", "by_mode", "by_pair", "baseline_check"} <= set(self.report))
        for row in self.report["rows"]:
            self.assertTrue(AB_REPORT_ROW_KEYS <= set(row), set(row))
            self.assertIn(row["mode"], MODES)
            self.assertEqual(row["pair"], row["task_id"])
        for agg in self.report["by_mode"].values():
            self.assertTrue(AB_REPORT_MODE_KEYS <= set(agg), set(agg))

    def test_report_rejects_unknown_task_and_duplicate(self) -> None:
        with self.assertRaises(BenchmarkError):
            build_benchmark_report(self.subset, [{"task_id": "x/y", "mode": "baseline"}])
        with self.assertRaises(BenchmarkError):
            build_benchmark_report(self.subset, [
                {"task_id": T1, "mode": "baseline"},
                {"task_id": T1, "mode": "baseline"},
            ])

    def test_secrets_redacted_in_report_and_markdown(self) -> None:
        secret = "nvapi-" + "A" * 24
        results = raw_results()
        results[0] = {
            **results[0],
            "patch_ref": f"https://example.test/p.diff?token={secret}",
            "log_ref": f"leaked {secret}",
        }
        report = build_benchmark_report(self.subset, results)
        markdown = render_markdown(report)
        for text in (json.dumps(report), markdown):
            self.assertNotIn(secret, text)
        self.assertIn("***", markdown)

    def test_markdown_shows_quality_not_only_wall(self) -> None:
        text = render_markdown(self.report)
        self.assertIn("pass rate", text)
        self.assertIn("verify success", text)
        self.assertIn("retry rate", text)
        self.assertIn("regressions: 1", text)
        self.assertIn(T3, text)


class JobBenchPlanTest(unittest.TestCase):
    def test_plan_offline_same_seed_chunked_by_three(self) -> None:
        data = subset_data()
        data["tasks"] = [
            {"task_id": f"{DOMAIN}/task{i}", "domain": DOMAIN} for i in range(1, 5)
        ] + [{"task_id": "other_domain/task1", "domain": "other_domain"}]
        subset = parse_subset(data)
        plan = build_jobbench_plan(subset)
        self.assertEqual(plan["schema"], "fah-shell-ab-benchmark-jobbench-plan/v1")
        self.assertEqual(
            [(i["domain"], i["task_ids"]) for i in plan["invocations"]],
            [
                (DOMAIN, [f"{DOMAIN}/task{i}" for i in (1, 2, 3)]),
                (DOMAIN, [f"{DOMAIN}/task4"]),
                ("other_domain", ["other_domain/task1"]),
            ],
        )
        for invocation in plan["invocations"]:
            self.assertEqual(invocation["argv"], ["bash", "scripts/harness2_lab.sh", "run"])
            self.assertEqual(invocation["env"]["HARNESS2_OFFLINE"], "1")
            self.assertEqual(invocation["env"]["HARNESS2_SEED"], "42")
            self.assertEqual(invocation["env"]["HARNESS2_SOLVER_MODEL"],
                             "nvidia/z-ai/glm-5.3-flash")
            self.assertEqual(invocation["env"]["HARNESS2_IMPROVER_MODEL"],
                             invocation["env"]["HARNESS2_SOLVER_MODEL"])
            self.assertLessEqual(invocation["max_tasks"], 3)

    def test_jobbench_runner_live_run_is_explicit_step2(self) -> None:
        subset = parse_subset(subset_data())
        runner = JobBenchLabRunner()
        self.assertEqual(runner.build_plan(subset)["lab_script"], "scripts/harness2_lab.sh")
        with self.assertRaises(BenchmarkError) as caught:
            runner.run_task(subset.tasks[0], "baseline", subset)
        self.assertIn("шаг 2", str(caught.exception))


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.subset_path = self.dir / "subset.json"
        self.subset_path.write_text(json.dumps(subset_data()), encoding="utf-8")
        self.fixtures_path = self.dir / "fixtures.json"
        self.fixtures_path.write_text(json.dumps({
            "schema": "fah-shell-ab-benchmark-fixtures/v1",
            "results": raw_results(),
        }), encoding="utf-8")

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_check_cli_prints_manifest(self) -> None:
        rc, out, _ = self._run_cli(["check", "--subset", str(self.subset_path)])
        self.assertEqual(rc, 0)
        manifest = json.loads(out)
        self.assertEqual(manifest["seed"], 42)
        self.assertEqual(manifest["selected_task_ids"], [T1, T2, T3])

    def test_plan_cli_prints_jobbench_plan(self) -> None:
        rc, out, _ = self._run_cli(["plan", "--subset", str(self.subset_path)])
        self.assertEqual(rc, 0)
        plan = json.loads(out)
        self.assertEqual(len(plan["invocations"]), 1)
        self.assertEqual(plan["invocations"][0]["max_tasks"], 3)

    def test_run_cli_writes_report_and_markdown(self) -> None:
        report_path = self.dir / "report.json"
        markdown_path = self.dir / "report.md"
        rc, out, _ = self._run_cli([
            "run", "--subset", str(self.subset_path),
            "--fixtures", str(self.fixtures_path),
            "--report", str(report_path), "--markdown", str(markdown_path),
        ])
        self.assertEqual(rc, 0)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["schema"], "fah-shell-ab-benchmark-report/v1")
        self.assertEqual(report["comparison"]["regression_count"], 1)
        self.assertIn("regressions: 1", markdown_path.read_text(encoding="utf-8"))
        self.assertIn("regressions: 1", out)

    def test_run_cli_committed_benchmark_files_offline(self) -> None:
        rc, out, err = self._run_cli([
            "run",
            "--subset", str(ROOT / "benchmarks" / "ab_subset.json"),
            "--fixtures", str(ROOT / "benchmarks" / "ab_fixture_results.example.json"),
        ])
        self.assertEqual(rc, 0, err)
        self.assertIn("baseline", out)

    def test_run_cli_missing_fixture_pair_is_rc2(self) -> None:
        broken = self.dir / "broken.json"
        broken.write_text(json.dumps({
            "schema": "fah-shell-ab-benchmark-fixtures/v1",
            "results": raw_results()[:-1],
        }), encoding="utf-8")
        rc, _, err = self._run_cli([
            "run", "--subset", str(self.subset_path), "--fixtures", str(broken),
        ])
        self.assertEqual(rc, 2)
        self.assertIn("нет результата", err)


if __name__ == "__main__":
    unittest.main()
