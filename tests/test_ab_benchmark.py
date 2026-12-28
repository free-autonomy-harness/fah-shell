"""Slices 1–2 #195: subset loader, schema нормализации, отчёт, runner-ы.

Все проверки офлайн: FixtureRunner на локальных фикстурах, JobBenchLabRunner —
на stub-`harness2_lab.sh` в tmp (поддельный исполняемый пишет ожидаемый
lab-отчёт/лог в `$HARNESS2_LAB_DIR/runs/$HARNESS2_RUN_ID/...`). Сеть и
живая модель не вызываются; настоящий lab дёргается только в режиме
`path` (без mkdir/clone/модельных вызовов) для проверки memory-mode env.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_benchmark import (  # noqa: E402
    DEFAULT_LAB_TIMEOUT_S,
    MODES,
    BenchmarkError,
    BenchmarkTask,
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
    run_benchmark,
    select_tasks,
)

BASE_SHA = "ca4a53f43c4d5fd57cca804778045d8d2dfce488"
# Python 3.11+ ограничивает число цифр при int()/json.loads; если лимит выключен
# (sys.set_int_max_str_digits(0) или старый Python), huge-int кейсы не применимы.
INT_DIGIT_LIMIT_ACTIVE = (
    hasattr(sys, "get_int_max_str_digits") and sys.get_int_max_str_digits() > 0
)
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
            "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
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


def write_stub_lab(path: Path) -> Path:
    """Поддельный исполняемый harness2_lab.sh для slice-2 тестов.

    Поведение задаётся env `AB_STUB_SCENARIO`; задачи берутся из файла
    `AB_STUB_TASKS_FILE` (по одной task_id в строке) с фильтром по
    `HARNESS2_DOMAIN`/`HARNESS2_MAX_TASKS` — как настоящий lab выбирает
    доменом и числом. Каждый вызов дописывает argv/env в `AB_STUB_CAPTURE`
    и (кроме сценариев no_report/sleep/stdout_only) пишет
    `runs/$HARNESS2_RUN_ID/jb/sanitized/harness2-report.json` + логи
    и печатает отчёт в stdout, как настоящий lab.
    """
    script = textwrap.dedent("""\
        #!/usr/bin/env bash
        set -u
        capture="${AB_STUB_CAPTURE:-}"
        scenario="${AB_STUB_SCENARIO:-success}"
        {
          printf 'argv=%s\\n' "$*"
          printf 'run_id=%s\\n' "${HARNESS2_RUN_ID:-}"
          printf 'offline=%s\\n' "${HARNESS2_OFFLINE:-}"
          printf 'memory_mode=%s\\n' "${HARNESS2_MEMORY_MODE:-}"
          printf 'domain=%s\\n' "${HARNESS2_DOMAIN:-}"
          printf 'max_tasks=%s\\n' "${HARNESS2_MAX_TASKS:-}"
          printf 'seed=%s\\n' "${HARNESS2_SEED:-}"
          printf 'solver_model=%s\\n' "${HARNESS2_SOLVER_MODEL:-}"
          printf 'lab_dir=%s\\n' "${HARNESS2_LAB_DIR:-}"
          printf 'key_names=%s\\n' "$(printf '%s\\n' "${!NVIDIA_API_KEY@}" "${!SUBQ_API_KEY@}" | sort | tr '\\n' ',')"
          printf -- '---\\n'
        } >> "$capture"
        if [ "${1:-}" != "run" ]; then echo "stub: expected run" >&2; exit 9; fi
        if [ "$scenario" = "sleep" ]; then exec sleep 10; fi
        if [ "$scenario" = "no_report" ]; then echo "stub lab failed without report" >&2; exit 3; fi
        python3 - "$scenario" <<'PY'
        import json, os, sys
        scenario = sys.argv[1]
        lab_dir = os.environ["HARNESS2_LAB_DIR"]
        run_id = os.environ["HARNESS2_RUN_ID"]
        seed_text = os.environ.get("HARNESS2_SEED", "")
        seed = int(seed_text) if seed_text.lstrip("-").isdigit() else None
        solver = os.environ.get("HARNESS2_SOLVER_MODEL", "unknown")
        if scenario == "missing_task":
            task_ids = ["other_domain/taskX"]
        else:
            domain = os.environ.get("HARNESS2_DOMAIN", "")
            max_tasks = int(os.environ.get("HARNESS2_MAX_TASKS", "1"))
            all_ids = [ln.strip() for ln in open(os.environ["AB_STUB_TASKS_FILE"], encoding="utf-8") if ln.strip()]
            task_ids = [t for t in all_ids if t.startswith(domain + "/")][:max_tasks]
        if scenario == "partial":
            status, score, graded, rc = "success", 0.5, 1, 0
        elif scenario == "lab_fail":
            status, score, graded, rc = "error", None, 0, 1
        else:
            status, score, graded, rc = "success", 1.0, 1, 0
        errors = ["solver exploded"] if scenario == "lab_fail" else []
        if scenario == "wrong_model":
            solver, seed = "other/model", 7
        k_text = os.environ.get("AB_STUB_K", "1")
        if k_text == "null":
            k = None
        elif k_text in ("true", "false"):
            # JSON bool как в живом отчёте: bool -- подкласс int в Python.
            k = k_text == "true"
        else:
            k = int(k_text)
        report = {
            "schema": "harness2-lab-report/v2",
            "status": status,
            "score": score,
            "unscored": 0 if graded else len(task_ids),
            "wall_s": 12.5,
            "domain": os.environ.get("HARNESS2_DOMAIN", "unknown"),
            "task": ",".join(task_ids),
            "solver_model": solver,
            "judge_model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "k": k,
            "rows": len(task_ids),
            "graded": graded * len(task_ids),
            "lab": {
                "run_id": run_id,
                "seed": seed,
                "offline": os.environ.get("HARNESS2_OFFLINE") == "1",
                "memory_mode": os.environ.get("HARNESS2_MEMORY_MODE") or None,
                "solver_model": solver,
                "upstream_commit": "6868817518876de8fd170c6a8354daca273b6191",
            },
            "tasks": [
                {
                    "task_id": tid,
                    "domain": tid.split("/", 1)[0],
                    "rows": 1,
                    "graded": graded,
                    "score": score,
                    "errors": list(errors),
                }
                for tid in task_ids
            ],
            "reason": "command_failed" if scenario == "lab_fail" else None,
            "errors": list(errors),
            "criteria": None,
            "artifacts": {"judged": 1, "summaries": 0, "logs": 2, "trajectories": 0},
        }
        if scenario != "stdout_only":
            san = os.path.join(lab_dir, "runs", run_id, "jb", "sanitized")
            os.makedirs(san, exist_ok=True)
            with open(os.path.join(san, "harness2-report.json"), "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2)
                fh.write("\\n")
            with open(os.path.join(san, "solver.log"), "w", encoding="utf-8") as fh:
                fh.write("stub solver log\\n")
            with open(os.path.join(san, "judge.log"), "w", encoding="utf-8") as fh:
                fh.write("stub judge log\\n")
        print(json.dumps(report))
        sys.exit(rc)
        PY
        """)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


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
        self.assertEqual(manifest["model"], "nvidia/nemotron-3.5-super-vl-120b-a12b")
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
                       "model": "nvidia/nemotron-3.5-super-vl-120b-a12b"},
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

    def test_per_task_base_sha_override_canonicalised_to_lowercase(self) -> None:
        upper = subset_data()
        upper["tasks"] = [{**upper["tasks"][0], "base_sha": "C" * 40}]
        lower = subset_data()
        lower["tasks"] = [{**lower["tasks"][0], "base_sha": "c" * 40}]
        parsed = parse_subset(upper)
        self.assertEqual(parsed.tasks[0].base_sha, "c" * 40)
        self.assertEqual(parsed.pinned.base_sha, BASE_SHA)
        # Канонизация регистра не меняет subset_sha256.
        self.assertEqual(parsed.subset_sha256(), parse_subset(lower).subset_sha256())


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

    def test_unknown_attempts_not_counted_as_zero_in_avg(self) -> None:
        """Unknown attempts не занижают avg_attempts: None пропускается, не 0."""
        report = build_benchmark_report(
            self.subset,
            [
                {"task_id": T1, "mode": "baseline", "attempts": 2},
                {"task_id": T2, "mode": "baseline"},  # attempts unknown
            ],
            tasks=self.subset.tasks[:2],
        )
        self.assertIsNone(report["rows"][1]["attempts"])
        self.assertEqual(report["by_mode"]["baseline"]["avg_attempts"], 2.0)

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

    def test_pinning_uses_effective_per_task_base_sha(self) -> None:
        # Per-task override: обе строки задачи идут с override-SHA (верхний
        # регистр в raw) — pinning_ok, хотя глобальный пин subset другой.
        data = subset_data()
        data["tasks"] = [{**data["tasks"][0], "base_sha": "D" * 40}]
        subset = parse_subset(data)
        task = subset.tasks[0]
        results = [
            {"task_id": T1, "mode": "baseline", "passed": True, "base_sha": "D" * 40},
            {"task_id": T1, "mode": "retrieved", "passed": True, "base_sha": "d" * 40},
        ]
        report = build_benchmark_report(subset, results, tasks=[task])
        self.assertTrue(report["comparison"]["pinning_ok"], report["baseline_check"])
        self.assertEqual(report["rows"][0]["base_sha"], "d" * 40)
        # А глобальный manifest-пин вместо effective — уже нарушение.
        wrong = [
            {**results[0], "base_sha": BASE_SHA},
            {**results[1], "base_sha": BASE_SHA},
        ]
        bad = build_benchmark_report(subset, wrong, tasks=[task])
        self.assertFalse(bad["comparison"]["pinning_ok"])
        self.assertIn("base_sha=", "\n".join(bad["baseline_check"]))

    def test_pinning_canonicalises_base_sha_case(self) -> None:
        subset = parse_subset(subset_data())
        results = [
            {"task_id": T1, "mode": mode, "passed": True, "base_sha": BASE_SHA.upper()}
            for mode in MODES
        ]
        report = build_benchmark_report(
            subset, results, tasks=[self.subset.tasks[0]]
        )
        self.assertTrue(report["comparison"]["pinning_ok"], report["baseline_check"])
        self.assertEqual(report["rows"][0]["base_sha"], BASE_SHA)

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


class MemoryInjectionCapabilityTest(unittest.TestCase):
    """#195: comparable по пинам != измеримый эффект памяти без инъекции."""

    def setUp(self) -> None:
        self.subset = parse_subset(subset_data())

    def _report(self, memory_injection=None, results=None):
        return build_benchmark_report(
            self.subset,
            raw_results() if results is None else results,
            memory_injection=memory_injection,
        )

    def test_unknown_capability_keeps_comparable_but_not_effect(self) -> None:
        comparison = self._report(memory_injection=None)["comparison"]
        self.assertTrue(comparison["comparable"])
        self.assertIsNone(comparison["memory_injection"])
        self.assertIs(comparison["effect_comparable"], False)
        self.assertIn("memory_injection_unknown", comparison["effect_reason"])

    def test_false_capability_is_not_an_effect_even_with_full_pairs(self) -> None:
        comparison = self._report(memory_injection=False)["comparison"]
        self.assertTrue(comparison["comparable"])
        self.assertIs(comparison["memory_injection"], False)
        self.assertIs(comparison["effect_comparable"], False)
        self.assertIn("memory_injection_false", comparison["effect_reason"])

    def test_true_capability_makes_effect_comparable(self) -> None:
        comparison = self._report(memory_injection=True)["comparison"]
        self.assertTrue(comparison["comparable"])
        self.assertIs(comparison["memory_injection"], True)
        self.assertIs(comparison["effect_comparable"], True)
        self.assertIsNone(comparison["effect_reason"])

    def test_true_capability_does_not_bypass_pin_or_pair_checks(self) -> None:
        results = raw_results()[:-1]  # нет retrieved у T3
        comparison = self._report(memory_injection=True, results=results)["comparison"]
        self.assertFalse(comparison["comparable"])
        self.assertIs(comparison["effect_comparable"], False)
        self.assertIn("not_comparable", comparison["effect_reason"])

    def test_effect_never_true_without_injection(self) -> None:
        for capability in (None, False):
            for results in (raw_results(), raw_results()[:-1]):
                comparison = self._report(
                    memory_injection=capability, results=results
                )["comparison"]
                self.assertIsNot(comparison["effect_comparable"], True)

    def test_invalid_capability_is_rejected(self) -> None:
        for bad in ("yes", 1, 0, [], {}):
            with self.assertRaises(BenchmarkError):
                build_benchmark_report(
                    self.subset, raw_results(), memory_injection=bad
                )

    def test_jobbench_runner_capability_is_false(self) -> None:
        # Lab пробрасывает только маркер режима; уроки в solver не инжектятся.
        self.assertIs(JobBenchLabRunner.memory_injection, False)
        self.assertIs(JobBenchLabRunner("scripts/harness2_lab.sh").memory_injection, False)

    def test_fixture_runner_capability_default_unknown_and_explicit(self) -> None:
        self.assertIsNone(FixtureRunner(raw_results()).memory_injection)
        self.assertIs(
            FixtureRunner(raw_results(), memory_injection=True).memory_injection, True
        )
        self.assertIs(
            FixtureRunner(raw_results(), memory_injection=False).memory_injection, False
        )
        with self.assertRaises(BenchmarkError):
            FixtureRunner(raw_results(), memory_injection="true")  # type: ignore[arg-type]

    def test_run_benchmark_propagates_runner_capability(self) -> None:
        report = run_benchmark(
            self.subset, FixtureRunner(raw_results(), memory_injection=False)
        )
        self.assertIs(report["comparison"]["memory_injection"], False)
        self.assertIs(report["comparison"]["effect_comparable"], False)
        honest = run_benchmark(
            self.subset, FixtureRunner(raw_results(), memory_injection=True)
        )
        self.assertIs(honest["comparison"]["effect_comparable"], True)

    def test_markdown_shows_memory_injection_and_effect(self) -> None:
        text = render_markdown(self._report(memory_injection=False))
        self.assertIn("memory_injection: нет", text)
        self.assertIn("effect_comparable: нет", text)
        self.assertIn("effect_reason: memory_injection_false", text)
        unknown = render_markdown(self._report())
        self.assertIn("memory_injection: unknown", unknown)
        self.assertIn("effect_reason: memory_injection_unknown", unknown)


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
                             "nvidia/nemotron-3.5-super-vl-120b-a12b")
            self.assertEqual(invocation["env"]["HARNESS2_IMPROVER_MODEL"],
                             invocation["env"]["HARNESS2_SOLVER_MODEL"])
            self.assertLessEqual(invocation["max_tasks"], 3)

    def test_plan_carries_timeout_and_memory_mode_manifest(self) -> None:
        subset = parse_subset(subset_data())
        plan = build_jobbench_plan(subset, timeout_s=7)
        self.assertEqual(plan["timeout_s"], 7)
        self.assertEqual(plan["memory_mode_env"], "HARNESS2_MEMORY_MODE")
        self.assertEqual(plan["modes"], ["baseline", "retrieved"])
        self.assertFalse(plan["memory_modes"]["baseline"]["memory_enabled"])
        self.assertFalse(plan["memory_modes"]["baseline"]["playbook"])
        self.assertTrue(plan["memory_modes"]["retrieved"]["memory_enabled"])
        for invocation in plan["invocations"]:
            self.assertEqual(invocation["timeout_s"], 7)
        self.assertEqual(build_jobbench_plan(subset)["timeout_s"], DEFAULT_LAB_TIMEOUT_S)
        with self.assertRaises(BenchmarkError):
            build_jobbench_plan(subset, timeout_s=0)

    def test_jobbench_runner_build_plan_uses_own_script_and_timeout(self) -> None:
        subset = parse_subset(subset_data())
        runner = JobBenchLabRunner("/tmp/stub-lab.sh", timeout_s=9)
        plan = runner.build_plan(subset)
        self.assertEqual(plan["lab_script"], "/tmp/stub-lab.sh")
        self.assertEqual(plan["timeout_s"], 9)
        for invocation in plan["invocations"]:
            self.assertEqual(invocation["argv"], ["bash", "/tmp/stub-lab.sh", "run"])
            self.assertEqual(invocation["timeout_s"], 9)

    def test_plan_embeds_no_key_value_or_single_key_requirement(self) -> None:
        """Multi-key: план не содержит ключей и не требует один конкретный.

        Выбор ключа делает lab (scripts/key_select.py) из живых алиасов;
        count ключей нигде не захардкожен, значения в план не попадают.
        """
        subset = parse_subset(subset_data())
        plan = build_jobbench_plan(subset)
        notes = " ".join(plan["notes"])
        self.assertNotIn("requires NVIDIA_API_KEY", notes)
        self.assertIn("key_select", notes)
        rendered = json.dumps(plan)
        for name in (
            "NVIDIA_API_KEY",
            "NVIDIA_API_KEY_2",
            "SUBQ_API_KEY",
            "SUBQ_API_KEY_2",
        ):
            self.assertNotIn(name, rendered)


class JobBenchLabRunnerTest(unittest.TestCase):
    """Slice 2: исполнение через stub harness2_lab.sh в tmp (без сети/модели)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.subset = parse_subset(subset_data())
        self.tasks_file = self.dir / "tasks.txt"
        self.tasks_file.write_text(
            "".join(f"{task_id}\n" for task_id in (T1, T2, T3)), encoding="utf-8"
        )
        self.stub = write_stub_lab(self.dir / "harness2_lab.sh")
        # Stub сам по себе синтаксически валиден.
        proc = subprocess.run(
            ["bash", "-n", str(self.stub)], capture_output=True, text=True, check=False
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.capture = self.dir / "capture.log"
        self.lab_dir = self.dir / "lab"

    def _runner(
        self,
        scenario: str = "success",
        env_overrides: dict[str, str] | None = None,
        **kwargs,
    ) -> JobBenchLabRunner:
        kwargs.setdefault("lab_dir", self.lab_dir)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AB_STUB_CAPTURE": str(self.capture),
            "AB_STUB_TASKS_FILE": str(self.tasks_file),
            "AB_STUB_SCENARIO": scenario,
        }
        env.update(env_overrides or {})
        return JobBenchLabRunner(self.stub, env=env, **kwargs)

    def _captures(self) -> list[dict[str, str]]:
        if not self.capture.exists():
            return []
        blocks = []
        current: dict[str, str] = {}
        for line in self.capture.read_text(encoding="utf-8").splitlines():
            if line == "---":
                blocks.append(current)
                current = {}
            elif "=" in line:
                key, value = line.split("=", 1)
                current[key] = value
        return blocks

    def test_run_task_success_parses_lab_report(self) -> None:
        runner = self._runner()
        # Вторая задача чанка: lab исполняется чанком max_tasks=3, строка
        # задачи извлекается из per-task tasks[] lab-отчёта.
        raw = runner.run_task(self.subset.tasks[1], "retrieved", self.subset)
        self.assertEqual(raw["task_id"], T2)
        self.assertEqual(raw["mode"], "retrieved")
        self.assertIs(raw["passed"], True)
        self.assertIs(raw["verify_passed"], True)
        self.assertEqual(raw["status"], "passed")
        self.assertEqual(raw["attempts"], 1)
        self.assertIsNone(raw["patch_ref"])
        self.assertIsNone(raw["patch_size"])
        self.assertIsNone(raw["merged"])
        self.assertEqual(raw["model"], self.subset.pinned.model)
        self.assertEqual(raw["seed"], 42)
        self.assertEqual(raw["base_sha"], BASE_SHA)
        self.assertEqual(raw["memory_mode"], "retrieved")
        self.assertEqual(raw["lab_score"], 1.0)
        self.assertTrue(raw["log_ref"].endswith("harness2-report.json"))
        self.assertTrue(Path(raw["log_ref"]).is_file())
        self.assertIsNone(raw["lessons_selected"])  # lab уроков не сообщает
        # Чанк из 3 задач: wall чанка задаче не приписывается.
        self.assertIsNone(raw["wall_time_s"])
        # Нормализованная строка среза 1 собирается из результата как есть.
        row = normalize_task_result(raw, self.subset, self.subset.tasks[1], "retrieved")
        self.assertIs(row["passed"], True)
        self.assertEqual(row["attempts"], 1)

        captures = self._captures()
        self.assertEqual(len(captures), 1)
        seen = captures[0]
        self.assertEqual(seen["argv"], "run")
        self.assertEqual(seen["offline"], "1")
        self.assertEqual(seen["memory_mode"], "retrieved")
        self.assertEqual(seen["domain"], DOMAIN)
        self.assertEqual(seen["max_tasks"], "3")
        self.assertEqual(seen["seed"], "42")
        self.assertEqual(seen["solver_model"], self.subset.pinned.model)
        self.assertEqual(seen["lab_dir"], str(self.lab_dir))
        self.assertTrue(seen["run_id"].startswith("ab195-"))
        self.assertIn("retrieved", seen["run_id"])

    def test_run_task_baseline_memory_mode_off(self) -> None:
        raw = self._runner().run_task(self.subset.tasks[0], "baseline", self.subset)
        self.assertEqual(raw["lessons_selected"], 0)  # baseline = без памяти
        self.assertEqual(self._captures()[0]["memory_mode"], "baseline")

    def test_attempts_come_from_lab_report_k(self) -> None:
        """k lab-отчёта переносится в attempts/retry_count, а не берётся 1.

        Lab гоняет solver/judge/report с одним k; если k станет 2, строка не
        должна молча врать про одну попытку.
        """
        raw = self._runner(env_overrides={"AB_STUB_K": "2"}).run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertEqual(raw["lab_k"], 2)
        self.assertEqual(raw["attempts"], 2)
        self.assertEqual(raw["retry_count"], 1)
        row = normalize_task_result(raw, self.subset, self.subset.tasks[0], "baseline")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["retry_count"], 1)

    def test_missing_lab_k_stays_unknown(self) -> None:
        """Нет k в lab-отчёте → attempts/retry_count unknown (None), не 1/0."""
        raw = self._runner(env_overrides={"AB_STUB_K": "null"}).run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertIsNone(raw["lab_k"])
        self.assertIsNone(raw["attempts"])
        self.assertIsNone(raw["retry_count"])
        row = normalize_task_result(raw, self.subset, self.subset.tasks[0], "baseline")
        self.assertIsNone(row["attempts"])
        self.assertIsNone(row["retry_count"])

    def test_k1_keeps_previous_retry_semantics(self) -> None:
        """k=1 не меняет main-семантику: passed → 0, failed → unknown."""
        passed_raw = self._runner().run_task(self.subset.tasks[0], "baseline", self.subset)
        self.assertEqual(passed_raw["lab_k"], 1)
        self.assertEqual(passed_raw["retry_count"], 0)
        failed_raw = self._runner(scenario="lab_fail").run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertEqual(failed_raw["lab_k"], 1)
        self.assertIsNone(failed_raw["retry_count"])
        # Нормализатор по-прежнему выводит retry_count из attempts=1
        # (поведение main), поэтому в строке среза будет 0/False.
        row = normalize_task_result(failed_raw, self.subset, self.subset.tasks[0], "baseline")
        self.assertEqual(row["retry_count"], 0)
        self.assertIs(row["retried"], False)

    def test_invalid_lab_k_is_fail_closed(self) -> None:
        """k < 1 в отчёте — ошибка, а не тихая подмена единицей."""
        with self.assertRaises(BenchmarkError):
            self._runner(env_overrides={"AB_STUB_K": "0"}).run_task(
                self.subset.tasks[0], "baseline", self.subset
            )

    def test_boolean_lab_k_is_rejected(self) -> None:
        """JSON true/false — не int: k=true не должен дать lab_k=1/attempts=true."""
        for value in ("true", "false"):
            with self.subTest(k=value):
                with self.assertRaises(BenchmarkError):
                    self._runner(env_overrides={"AB_STUB_K": value}).run_task(
                        self.subset.tasks[0], "baseline", self.subset
                    )

    def test_all_provider_key_aliases_reach_lab_unchanged(self) -> None:
        """Multi-key: каждый живой алиас ключа доходит до lab как есть.

        Число ключей не хардкодится и ни один ключ не подменяется: runner
        передаёт окружение целиком, а имена (не значения) видны в stub-lab.
        """
        key_values = {
            "NVIDIA_API_KEY": "nvapi-fake-base-0001",
            "NVIDIA_API_KEY_2": "nvapi-fake-second-0002",
            "SUBQ_API_KEY": "subq-fake-first-0001",
            "SUBQ_API_KEY_2": "subq-fake-second-0002",
        }
        env = {
            "PATH": os.environ.get("PATH", ""),
            "AB_STUB_CAPTURE": str(self.capture),
            "AB_STUB_TASKS_FILE": str(self.tasks_file),
            "AB_STUB_SCENARIO": "success",
            **key_values,
        }
        runner = JobBenchLabRunner(self.stub, env=env, lab_dir=self.lab_dir)
        runner.run_task(self.subset.tasks[0], "baseline", self.subset)
        block = self._captures()[-1]
        names = {name for name in block["key_names"].split(",") if name}
        self.assertEqual(names, set(key_values))
        captured = str(block)
        for value in key_values.values():
            self.assertNotIn(value, captured)  # значения не логируются

    def test_run_task_stdout_only_report_fallback(self) -> None:
        raw = self._runner("stdout_only").run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertIs(raw["passed"], True)
        self.assertTrue(raw["log_ref"].startswith("lab-run:ab195-"))

    def test_partial_score_is_failed_result(self) -> None:
        raw = self._runner("partial").run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertIs(raw["passed"], False)
        self.assertIs(raw["verify_passed"], False)
        self.assertEqual(raw["lab_score"], 0.5)
        self.assertIn("score=0.5", raw["retry_reason"])

    def test_lab_failure_with_report_is_failed_result(self) -> None:
        raw = self._runner("lab_fail").run_task(
            self.subset.tasks[2], "retrieved", self.subset
        )
        self.assertIs(raw["passed"], False)
        self.assertIs(raw["verify_passed"], False)
        self.assertEqual(raw["status"], "failed")
        self.assertEqual(raw["lab_status"], "error")
        self.assertIn("rc=1", raw["retry_reason"])
        self.assertIn("solver exploded", raw["retry_reason"])

    def test_lab_failure_without_report_fails_closed(self) -> None:
        with self.assertRaises(BenchmarkError) as caught:
            self._runner("no_report").run_task(
                self.subset.tasks[0], "baseline", self.subset
            )
        self.assertIn("rc=3", str(caught.exception))
        self.assertIn("fail-closed", str(caught.exception))

    def test_missing_lab_script_fails_closed_without_invocation(self) -> None:
        runner = JobBenchLabRunner(
            self.dir / "no-such-lab.sh",
            lab_dir=self.lab_dir,
            env={"PATH": os.environ.get("PATH", "")},
        )
        with self.assertRaises(BenchmarkError) as caught:
            runner.run_task(self.subset.tasks[0], "baseline", self.subset)
        self.assertIn("lab script не найден", str(caught.exception))
        self.assertFalse(self.lab_dir.exists())

    def test_task_absent_from_lab_report_fails_closed(self) -> None:
        with self.assertRaises(BenchmarkError) as caught:
            self._runner("missing_task").run_task(
                self.subset.tasks[0], "baseline", self.subset
            )
        self.assertIn("отсутствует в lab-отчёте", str(caught.exception))

    def test_timeout_fails_closed_fast(self) -> None:
        runner = self._runner("sleep", timeout_s=1)
        started = time.monotonic()
        with self.assertRaises(BenchmarkError) as caught:
            runner.run_task(self.subset.tasks[0], "baseline", self.subset)
        self.assertLess(time.monotonic() - started, 8)
        self.assertIn("таймаут 1с", str(caught.exception))

    def test_invalid_mode_and_foreign_task_fail_before_lab(self) -> None:
        runner = self._runner()
        with self.assertRaises(BenchmarkError):
            runner.run_task(self.subset.tasks[0], "shadow", self.subset)
        with self.assertRaises(BenchmarkError):
            runner.run_task(
                BenchmarkTask(task_id="other_domain/task9", domain="other_domain"),
                "baseline",
                self.subset,
            )
        self.assertEqual(self._captures(), [])

    def test_lab_pin_mismatch_preserved_and_flagged_by_report(self) -> None:
        runner = self._runner("wrong_model")
        raw_results = [runner.run_task(self.subset.tasks[0], mode, self.subset) for mode in MODES]
        self.assertEqual(raw_results[0]["model"], "other/model")
        self.assertEqual(raw_results[0]["seed"], 7)
        report = build_benchmark_report(
            self.subset, raw_results, tasks=[self.subset.tasks[0]]
        )
        self.assertFalse(report["comparison"]["pinning_ok"])
        joined = "\n".join(report["baseline_check"])
        self.assertIn("model='other/model'", joined)
        self.assertIn("seed=7", joined)

    def test_chunk_cached_once_per_mode_and_run_plan(self) -> None:
        runner = self._runner()
        results = runner.run_plan(self.subset)
        self.assertEqual(
            [(r["task_id"], r["mode"]) for r in results],
            [(t, m) for t in (T1, T2, T3) for m in MODES],
        )
        self.assertTrue(all(r["passed"] for r in results))
        # 3 задачи одного чанка × 2 режима = 2 вызова lab, не 6.
        self.assertEqual(len(self._captures()), 2)
        report = run_benchmark(self.subset, runner, task_ids=[T1])
        self.assertEqual(len(self._captures()), 2)  # кэш инстанса переиспользован
        self.assertTrue(report["comparison"]["comparable"])

    def test_no_cache_reexecutes_chunk_per_task(self) -> None:
        runner = self._runner(use_cache=False)
        runner.run_task(self.subset.tasks[0], "baseline", self.subset)
        runner.run_task(self.subset.tasks[1], "baseline", self.subset)
        self.assertEqual(len(self._captures()), 2)

    def test_offline_can_be_disabled_explicitly(self) -> None:
        self._runner(offline=False).run_task(
            self.subset.tasks[0], "baseline", self.subset
        )
        self.assertEqual(self._captures()[0]["offline"], "0")

    def test_second_tempfile_oserror_closes_first(self) -> None:
        from scripts import ab_benchmark

        closed: list[str] = []

        class SpyTemp:
            def __init__(self, name: str) -> None:
                self.name = name

            def close(self) -> None:
                closed.append(self.name)

        created = iter([SpyTemp("out")])

        def fake_tempfile() -> SpyTemp:
            try:
                return next(created)
            except StopIteration:
                raise OSError("disk full") from None

        runner = self._runner()
        with patch.object(ab_benchmark.tempfile, "TemporaryFile", side_effect=fake_tempfile):
            with self.assertRaisesRegex(BenchmarkError, "временный файл"):
                runner.run_task(self.subset.tasks[0], "baseline", self.subset)
        self.assertEqual(closed, ["out"])


class LabMemoryModeScriptTest(unittest.TestCase):
    """Настоящий harness2_lab.sh в режиме path: сеть/clone/mkdir не нужны."""

    def _path_mode(self, memory_mode: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["HARNESS2_MEMORY_MODE"] = memory_mode
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "harness2_lab.sh"), "path"],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
            check=False,
        )

    def test_bash_syntax_and_path_memory_mode(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(ROOT / "scripts" / "harness2_lab.sh")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        for mode in ("baseline", "retrieved"):
            with self.subTest(mode=mode):
                proc = self._path_mode(mode)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"MEMORY_MODE={mode}", proc.stdout)

    def test_path_rejects_unknown_memory_mode(self) -> None:
        proc = self._path_mode("shadow")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("HARNESS2_MEMORY_MODE must be baseline or retrieved", proc.stderr)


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
        self.assertEqual(plan["timeout_s"], DEFAULT_LAB_TIMEOUT_S)
        self.assertEqual(plan["memory_modes"]["baseline"]["memory_enabled"], False)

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

    def test_run_lab_cli_with_stub_writes_report(self) -> None:
        stub = write_stub_lab(self.dir / "harness2_lab.sh")
        tasks_file = self.dir / "tasks.txt"
        tasks_file.write_text(f"{T1}\n{T2}\n{T3}\n", encoding="utf-8")
        lab_dir = self.dir / "lab"
        report_path = self.dir / "lab-report.json"
        env = {
            "AB_STUB_CAPTURE": str(self.dir / "capture.log"),
            "AB_STUB_TASKS_FILE": str(tasks_file),
            "AB_STUB_SCENARIO": "success",
        }
        with patch.dict(os.environ, env):
            rc, out, err = self._run_cli([
                "run-lab", "--subset", str(self.subset_path),
                "--lab-script", str(stub), "--lab-dir", str(lab_dir),
                "--timeout-s", "30",
                "--report", str(report_path), "--strict",
            ])
        self.assertEqual(rc, 0, err)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["comparison"]["paired_tasks"], 3)
        self.assertTrue(report["comparison"]["comparable"])
        self.assertIn("baseline", out)

    def test_run_lab_cli_missing_script_is_rc2(self) -> None:
        rc, _, err = self._run_cli([
            "run-lab", "--subset", str(self.subset_path),
            "--lab-script", str(self.dir / "missing.sh"),
            "--lab-dir", str(self.dir / "lab"),
        ])
        self.assertEqual(rc, 2)
        self.assertIn("lab script не найден", err)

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


class HostileInputTest(unittest.TestCase):
    """Враждебные JSON/числа: контролируемая ошибка или unknown, не трейсбек."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.subset = parse_subset(subset_data())
        self.task = self.subset.tasks[0]

    def _file(self, name: str, payload: str | bytes) -> Path:
        path = self.dir / name
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        else:
            path.write_text(payload, encoding="utf-8")
        return path

    @unittest.skipUnless(INT_DIGIT_LIMIT_ACTIVE, "лимит цифр int отключён в окружении")
    def test_huge_integer_literal_fails_closed(self) -> None:
        for name, loader in (("subset", load_subset), ("fixtures", load_fixture_results)):
            with self.subTest(loader=name):
                path = self._file(f"{name}.json", '{"n": ' + "9" * 5000 + "}")
                with self.assertRaisesRegex(BenchmarkError, "число"):
                    loader(path)

    @unittest.skipUnless(INT_DIGIT_LIMIT_ACTIVE, "лимит цифр int отключён в окружении")
    def test_huge_integer_string_field_fails_closed(self) -> None:
        data = subset_data()
        data["pinned"] = {**data["pinned"], "seed": "9" * 5000}
        with self.assertRaisesRegex(BenchmarkError, "длинное целое"):
            parse_subset(data)

    def test_invalid_utf8_fails_closed(self) -> None:
        for name, loader in (("subset", load_subset), ("fixtures", load_fixture_results)):
            with self.subTest(loader=name):
                path = self._file(f"{name}-utf8.json", b'{"schema": "\xff\xfe"}')
                with self.assertRaisesRegex(BenchmarkError, "UTF-8"):
                    loader(path)

    @unittest.skipIf(sys.getrecursionlimit() >= 100_000, "recursion limit слишком высок")
    def test_deeply_nested_json_fails_closed(self) -> None:
        path = self._file("deep.json", "[" * 200_000 + "]" * 200_000)
        with self.assertRaisesRegex(BenchmarkError, "вложенность"):
            load_subset(path)

    def test_non_finite_and_huge_numbers_rejected(self) -> None:
        for raw in (
            {"task_id": T1, "mode": "baseline", "cost_usd": float("inf")},
            {"task_id": T1, "mode": "baseline", "cost_usd": float("nan")},
            {"task_id": T1, "mode": "baseline", "cost_usd": 10 ** 400},
            {"task_id": T1, "mode": "baseline", "wall_time_s": 10 ** 400},
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(BenchmarkError):
                    normalize_task_result(raw, self.subset, self.task, "baseline")

    def test_unknown_cost_is_none_not_zero(self) -> None:
        row = normalize_task_result(
            {"task_id": T1, "mode": "baseline"}, self.subset, self.task, "baseline"
        )
        self.assertIsNone(row["cost_usd"])
        report = build_benchmark_report(
            self.subset,
            [{"task_id": T1, "mode": "baseline"}, {"task_id": T1, "mode": "retrieved"}],
            tasks=self.subset.tasks[:1],
        )
        agg = report["by_mode"]["baseline"]
        self.assertIsNone(agg["total_cost_usd"])
        self.assertEqual(agg["known_cost_usd_total"], 0.0)
        self.assertEqual(agg["cost_usd_unknown"], 1)
        self.assertIn("unknown", render_markdown(report))

    def test_partial_cost_total_is_not_presented_as_complete(self) -> None:
        report = build_benchmark_report(
            self.subset,
            [
                {"task_id": T1, "mode": "baseline", "cost_usd": 1.5},
                {"task_id": T1, "mode": "retrieved", "cost_usd": 0.5},
                {"task_id": T2, "mode": "baseline"},
                {"task_id": T2, "mode": "retrieved", "cost_usd": 0.25},
            ],
            tasks=self.subset.tasks[:2],
        )
        baseline = report["by_mode"]["baseline"]
        self.assertIsNone(baseline["total_cost_usd"])
        self.assertEqual(baseline["known_cost_usd_total"], 1.5)
        self.assertEqual(baseline["cost_usd_unknown"], 1)
        self.assertEqual(report["by_mode"]["retrieved"]["total_cost_usd"], 0.75)

    def test_all_known_cost_total_is_summed(self) -> None:
        report = build_benchmark_report(
            self.subset,
            [
                {"task_id": T1, "mode": "baseline", "cost_usd": 1.5},
                {"task_id": T1, "mode": "retrieved", "cost_usd": 0.5},
            ],
            tasks=self.subset.tasks[:1],
        )
        self.assertEqual(report["by_mode"]["baseline"]["total_cost_usd"], 1.5)
        self.assertEqual(report["by_mode"]["retrieved"]["total_cost_usd"], 0.5)

    def test_huge_attempts_aggregate_fails_closed(self) -> None:
        with self.assertRaisesRegex(BenchmarkError, "представимого"):
            build_benchmark_report(
                self.subset,
                [
                    {"task_id": T1, "mode": "baseline", "attempts": 10 ** 400},
                    {"task_id": T1, "mode": "retrieved"},
                ],
                tasks=self.subset.tasks[:1],
            )

    def test_boolean_is_not_an_int(self) -> None:
        """bool -- подкласс int, но JSON true/false не должны давать 1/0."""
        from scripts.ab_benchmark import _field_int

        for value in (True, False):
            with self.subTest(value=value):
                with self.assertRaises(BenchmarkError):
                    _field_int(value, "k", minimum=1)
        self.assertEqual(_field_int(0, "graded"), 0)
        self.assertEqual(_field_int("2", "k", minimum=1), 2)

    def test_cost_sum_overflow_fails_closed(self) -> None:
        """Сумма конечных cost не публикует Infinity: переполнение -> ошибка."""
        with self.assertRaisesRegex(BenchmarkError, "cost_usd"):
            build_benchmark_report(
                self.subset,
                [
                    {"task_id": T1, "mode": "baseline", "cost_usd": 1e308},
                    {"task_id": T2, "mode": "baseline", "cost_usd": 1e308},
                ],
                tasks=self.subset.tasks[:2],
            )

    def test_deeply_nested_lab_stdout_is_not_a_traceback(self) -> None:
        from scripts.ab_benchmark import _extract_lab_report_json

        self.assertIsNone(_extract_lab_report_json("[" * 200_000))
        self.assertIsNone(_extract_lab_report_json('{"a":' * 200_000))

    def test_json_file_over_cap_fails_closed_subset_and_fixtures(self) -> None:
        from scripts import ab_benchmark

        data = subset_data()
        path = self._file("subset.json", json.dumps(data))
        with patch.object(ab_benchmark, "MAX_JSON_FILE_BYTES", 8):
            with self.assertRaisesRegex(BenchmarkError, "больше лимита"):
                load_subset(path)
            with self.assertRaisesRegex(BenchmarkError, "больше лимита"):
                load_fixture_results(
                    self._file("fixtures.json", '{"results": [], "pad": "1234567890"}')
                )
        # Нормальный путь (в пределах капа) байт-в-байт даёт тот же результат.
        self.assertEqual(load_subset(path).subset_sha256(), parse_subset(data).subset_sha256())

    def test_read_file_capped_requests_at_most_limit_plus_one(self) -> None:
        from scripts import ab_benchmark

        class SpyHandle:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self.read_sizes: list[int] = []

            def __enter__(self):
                return self

            def __exit__(self, *args) -> bool:
                return False

            def read(self, size: int = -1) -> bytes:
                self.read_sizes.append(size)
                if size < 0:
                    return self._data  # без размера материализовало бы всё
                return self._data[:size]

        path = self._file("capped.json", b"x" * 20)
        ok_handle = SpyHandle(b"x" * 7)
        over_handle = SpyHandle(b"x" * 20)
        with patch.object(Path, "open", autospec=True, side_effect=[ok_handle, over_handle]) as opened:
            raw = ab_benchmark._read_file_capped(path, 7, "test")
            self.assertEqual(raw, b"x" * 7)
            self.assertEqual(ok_handle.read_sizes, [8])
            with self.assertRaisesRegex(BenchmarkError, "больше лимита"):
                ab_benchmark._read_file_capped(path, 7, "test")
            self.assertEqual(over_handle.read_sizes, [8])
            self.assertEqual(opened.call_count, 2)
            for call in opened.call_args_list:
                self.assertEqual(call.args[0], path)
                self.assertEqual(call.args[1], "rb")

    def test_read_lab_output_requests_at_most_limit_plus_one(self) -> None:
        from scripts import ab_benchmark

        class SpyFile:
            def __init__(self, data: bytes) -> None:
                self._io = io.BytesIO(data)
                self.read_sizes: list[int] = []
                self.seeks: list[int] = []

            def seek(self, offset: int) -> None:
                self.seeks.append(offset)
                self._io.seek(offset)

            def read(self, size: int = -1) -> bytes:
                self.read_sizes.append(size)
                if size < 0:
                    return self._io.read()  # без размера материализовало бы всё
                return self._io.read(size)

        ok_spy = SpyFile(b"x" * 7)
        over_spy = SpyFile(b"x" * 20)
        with patch.object(ab_benchmark, "MAX_LAB_OUTPUT_BYTES", 7):
            out = ab_benchmark._read_lab_output(ok_spy, "stdout", "run-1")
            self.assertEqual(out, "x" * 7)
            self.assertEqual(ok_spy.seeks, [0])
            self.assertEqual(ok_spy.read_sizes, [8])
            with self.assertRaisesRegex(BenchmarkError, "stdout превышает лимит"):
                ab_benchmark._read_lab_output(over_spy, "stdout", "run-1")
            self.assertEqual(over_spy.seeks, [0])
            self.assertEqual(over_spy.read_sizes, [8])

    def test_lab_report_file_over_cap_fails_closed(self) -> None:
        from scripts import ab_benchmark

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        tasks_file = d / "tasks.txt"
        tasks_file.write_text(f"{T1}\n", encoding="utf-8")
        stub = write_stub_lab(d / "harness2_lab.sh")
        runner = JobBenchLabRunner(
            stub,
            lab_dir=d / "lab",
            env={
                "PATH": os.environ.get("PATH", ""),
                "AB_STUB_CAPTURE": str(d / "capture.log"),
                "AB_STUB_TASKS_FILE": str(tasks_file),
                "AB_STUB_SCENARIO": "success",
            },
        )
        subset = parse_subset(subset_data(tasks=[{"task_id": T1, "domain": DOMAIN}]))
        with patch.object(ab_benchmark, "MAX_JSON_FILE_BYTES", 16):
            with self.assertRaisesRegex(BenchmarkError, "больше лимита"):
                runner.run_task(subset.tasks[0], "baseline", subset)

    def test_lab_stdout_over_cap_fails_closed(self) -> None:
        from scripts import ab_benchmark

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        tasks_file = d / "tasks.txt"
        tasks_file.write_text(f"{T1}\n", encoding="utf-8")
        stub = write_stub_lab(d / "harness2_lab.sh")
        runner = JobBenchLabRunner(
            stub,
            lab_dir=d / "lab",
            env={
                "PATH": os.environ.get("PATH", ""),
                "AB_STUB_CAPTURE": str(d / "capture.log"),
                "AB_STUB_TASKS_FILE": str(tasks_file),
                "AB_STUB_SCENARIO": "stdout_only",
            },
        )
        subset = parse_subset(subset_data(tasks=[{"task_id": T1, "domain": DOMAIN}]))
        with patch.object(ab_benchmark, "MAX_LAB_OUTPUT_BYTES", 16):
            with self.assertRaisesRegex(BenchmarkError, "stdout превышает лимит"):
                runner.run_task(subset.tasks[0], "baseline", subset)

    def test_lone_surrogate_replaced_not_crashing(self) -> None:
        subset = parse_subset(subset_data(tasks=[{"task_id": T1 + "\ud800", "domain": DOMAIN}]))
        task = subset.tasks[0]
        self.assertNotIn("\ud800", task.task_id)
        self.assertTrue(task.task_id.endswith("\ufffd"))
        self.assertRegex(subset.subset_sha256(), r"^[0-9a-f]{64}$")
        row = normalize_task_result(
            {"task_id": task.task_id, "mode": "baseline",
             "patch_ref": "p\ud800", "log_ref": "\ud800", "retry_reason": "\ud800"},
            subset, task, "baseline",
        )
        self.assertEqual(row["patch_ref"], "p\ufffd")
        self.assertEqual(row["log_ref"], "\ufffd")
        self.assertEqual(row["retry_reason"], "\ufffd")
        report = build_benchmark_report(
            subset,
            [{"task_id": task.task_id, "mode": "baseline"},
             {"task_id": task.task_id, "mode": "retrieved"}],
            tasks=[task],
        )
        # Итоговый отчёт и markdown обязаны кодироваться в UTF-8 без ошибок.
        json.dumps(report, ensure_ascii=False).encode("utf-8")
        render_markdown(report).encode("utf-8")

    def test_retry_count_above_attempts_rejected(self) -> None:
        with self.assertRaisesRegex(BenchmarkError, "retry_count"):
            normalize_task_result(
                {"task_id": T1, "mode": "baseline", "attempts": 1, "retry_count": 5},
                self.subset, self.task, "baseline",
            )
        # Проверка именно на строгое превышение: равенство не запрещается.
        row = normalize_task_result(
            {"task_id": T1, "mode": "baseline", "attempts": 2, "retry_count": 2},
            self.subset, self.task, "baseline",
        )
        self.assertEqual(row["retry_count"], 2)

    def test_render_markdown_tolerates_hand_built_report(self) -> None:
        text = render_markdown({
            "manifest": [1],
            "by_mode": {"baseline": "x",
                        "retrieved": {"pass_rate": "x", "attempts_avg": float("inf")}},
            "rows": [1, {"task_id": {"a": 1}, "patch_ref": {"b": 2}}],
            "comparison": {"regressions": [1, None], "improvements": "x",
                           "pin_mismatches": 5},
            "baseline_check": "single violation",
        })
        self.assertIn("# Benchmark", text)
        self.assertIn("1, None", text)
        self.assertIn("single violation", text)


if __name__ == "__main__":
    unittest.main()
