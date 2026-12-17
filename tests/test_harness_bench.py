"""T54/#195 slice 1: JobBench-адаптер (манифест → две ноги → детерминированный отчёт).

Все проверки офлайн: runner-ы в тестах фиктивные, модельные вызовы не
выполняются, сеть не используется. Живой runner инжектируется вызывающим кодом
и в этом модуле не появляется.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.harness_bench import (  # noqa: E402
    DEFAULT_MANIFEST,
    LEGS,
    REPORT_JSON,
    REPORT_MARKDOWN,
    SCHEMA_FIXTURES,
    SCHEMA_MANIFEST,
    SCHEMA_REPORT,
    BenchError,
    BenchManifest,
    BenchTask,
    FixtureRunner,
    build_report,
    load_fixtures,
    load_manifest,
    main,
    normalize_result,
    parse_manifest,
    render_markdown,
    run_benchmark,
    write_report,
)

BASE = "60c0f5e55f74a907b1605bff9af27fdc47009bc6"
OTHER_SHA = "ca4a53f43c4d5fd57cca804778045d8d2dfce488"
MODEL = "nvidia/z-ai/glm-5.3-flash"
ROW_KEYS = {
    "task_id", "leg", "passed", "status", "verify_passed", "attempts",
    "seed", "base_sha", "model", "patch", "patch_size", "patch_sha256", "pin_ok",
}


def make_task(task_id: str = "demo/t1", *, seed: int = 42, base_sha: str = BASE,
              model: str = MODEL) -> BenchTask:
    return BenchTask(
        id=task_id,
        issue_body=f"issue body for {task_id}",
        base_sha=base_sha,
        model_pin=model,
        seed=seed,
    )


def make_manifest(*tasks: BenchTask) -> BenchManifest:
    if not tasks:
        tasks = (
            make_task("demo/t1", seed=42),
            make_task("demo/t2", seed=43),
            make_task("demo/t3", seed=44),
        )
    return BenchManifest(name="unit-subset", tasks=tuple(tasks))


class RecordingRunner:
    """Фиктивный runner: пишет порядок вызовов и запрещает реентерабельность."""

    def __init__(self, results: dict[tuple[str, str], dict] | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.seen_bodies: list[str] = []
        self._active = False
        self._results = dict(results or {})

    def __call__(self, task: BenchTask, leg: str) -> dict:
        if self._active:
            raise AssertionError("runner вызван повторно до завершения предыдущего вызова")
        self._active = True
        try:
            self.calls.append((task.id, leg))
            self.seen_bodies.append(task.issue_body)
            return dict(self._results.get((task.id, leg), {"passed": True}))
        finally:
            self._active = False


def raw_results(manifest: BenchManifest, passed: dict[tuple[str, str], bool | None] | None = None,
                **extra_by_key: dict) -> list[dict]:
    passed = passed or {}
    out = []
    for task in manifest.tasks:
        for leg in LEGS:
            entry = {"id": task.id, "leg": leg}
            if (task.id, leg) in passed:
                entry["passed"] = passed[(task.id, leg)]
            entry.update(extra_by_key.get(f"{task.id}:{leg}", {}))
            out.append(entry)
    return out


class ManifestTest(unittest.TestCase):
    def test_shipped_manifest_is_fixed_three_tasks(self) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST)
        self.assertEqual(manifest.name, "jobbench-v1")
        self.assertEqual(len(manifest.tasks), 3)
        self.assertEqual(
            manifest.task_ids,
            [f"bookkeeping_accounting_and_auditing_clerks/task{i}" for i in (1, 2, 3)],
        )
        for task in manifest.tasks:
            self.assertRegex(task.base_sha, r"^[0-9a-f]{40}$")
            self.assertTrue(task.model_pin)
            self.assertIsInstance(task.seed, int)
            self.assertTrue(task.issue_body.strip())

    def test_manifest_digest_is_stable_and_content_addressed(self) -> None:
        manifest = load_manifest(DEFAULT_MANIFEST)
        self.assertEqual(manifest.sha256(), load_manifest(DEFAULT_MANIFEST).sha256())
        self.assertRegex(manifest.sha256(), r"^[0-9a-f]{64}$")
        changed = dataclasses.replace(
            manifest,
            tasks=(
                dataclasses.replace(manifest.tasks[0], issue_body="different body"),
                *manifest.tasks[1:],
            ),
        )
        self.assertNotEqual(manifest.sha256(), changed.sha256())

    def test_parse_rejects_unknown_manifest_field(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["extra"] = True
        with self.assertRaisesRegex(BenchError, "неизвестные поля"):
            parse_manifest(data)

    def test_parse_rejects_unknown_task_field(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"][0]["domain"] = "x"
        with self.assertRaisesRegex(BenchError, "неизвестные поля"):
            parse_manifest(data)

    def test_parse_rejects_duplicate_ids(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"][1]["id"] = data["tasks"][0]["id"]
        with self.assertRaisesRegex(BenchError, "дубль"):
            parse_manifest(data)

    def test_parse_rejects_bad_base_sha(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"][0]["base_sha"] = "deadbeef"
        with self.assertRaisesRegex(BenchError, "40 hex"):
            parse_manifest(data)

    def test_parse_rejects_blank_issue_body(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"][0]["issue_body"] = "   \n"
        with self.assertRaisesRegex(BenchError, "issue_body"):
            parse_manifest(data)

    def test_parse_rejects_bad_model_pin(self) -> None:
        for value in ("", "two words"):
            data = load_manifest(DEFAULT_MANIFEST).canonical()
            data["tasks"][0]["model_pin"] = value
            with self.assertRaises(BenchError):
                parse_manifest(data)

    def test_parse_rejects_non_integer_seed(self) -> None:
        for value in (True, "not-a-number", 1.5):
            data = load_manifest(DEFAULT_MANIFEST).canonical()
            data["tasks"][0]["seed"] = value
            with self.assertRaises(BenchError):
                parse_manifest(data)

    def test_parse_rejects_wrong_schema(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["schema"] = "other/v1"
        with self.assertRaisesRegex(BenchError, "schema"):
            parse_manifest(data)

    def test_parse_rejects_empty_task_list(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"] = []
        with self.assertRaisesRegex(BenchError, "непустой список"):
            parse_manifest(data)

    def test_base_sha_is_canonicalized_to_lowercase(self) -> None:
        data = load_manifest(DEFAULT_MANIFEST).canonical()
        data["tasks"][0]["base_sha"] = BASE.upper()
        manifest = parse_manifest(data)
        self.assertEqual(manifest.tasks[0].base_sha, BASE)

    def test_load_manifest_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(BenchError, "не найден"):
                load_manifest(Path(tmp) / "nope.json")

    def test_task_lookup_rejects_unknown(self) -> None:
        with self.assertRaisesRegex(BenchError, "неизвестная задача"):
            make_manifest().task("nope")


class OrderingTest(unittest.TestCase):
    def test_runner_is_called_strictly_sequentially_in_manifest_order(self) -> None:
        manifest = make_manifest()
        runner = RecordingRunner()
        run_benchmark(manifest, runner)
        self.assertEqual(
            runner.calls,
            [
                ("demo/t1", "baseline"),
                ("demo/t1", "retrieved"),
                ("demo/t2", "baseline"),
                ("demo/t2", "retrieved"),
                ("demo/t3", "baseline"),
                ("demo/t3", "retrieved"),
            ],
        )

    def test_pairs_are_adjacent_no_parallel_interleaving(self) -> None:
        runner = RecordingRunner()
        run_benchmark(make_manifest(), runner)
        for index in range(0, len(runner.calls), 2):
            self.assertEqual(runner.calls[index][0], runner.calls[index + 1][0])
        # Каждая задача встречается ровно в одной паре подряд.
        self.assertEqual([task for task, _ in runner.calls[::2]], ["demo/t1", "demo/t2", "demo/t3"])

    def test_runner_receives_manifest_task_with_issue_body(self) -> None:
        manifest = make_manifest()
        runner = RecordingRunner()
        run_benchmark(manifest, runner)
        self.assertEqual(runner.seen_bodies[:2], [manifest.tasks[0].issue_body] * 2)

    def test_report_rows_follow_manifest_order(self) -> None:
        report = run_benchmark(make_manifest(), RecordingRunner())
        self.assertEqual(report["order"], ["demo/t1", "demo/t2", "demo/t3"])
        self.assertEqual(
            [(row["task_id"], row["leg"]) for row in report["rows"]],
            [(task, leg) for task in ("demo/t1", "demo/t2", "demo/t3") for leg in LEGS],
        )

    def test_non_callable_runner_rejected(self) -> None:
        with self.assertRaisesRegex(BenchError, "callable"):
            run_benchmark(make_manifest(), object())  # type: ignore[arg-type]


class NormalizationTest(unittest.TestCase):
    def test_defaults_come_from_task_pins(self) -> None:
        task = make_task(seed=7)
        result = normalize_result({"id": task.id, "leg": "baseline"}, task, "baseline")
        self.assertEqual((result.seed, result.base_sha, result.model), (7, BASE, MODEL))
        self.assertIsNone(result.passed)
        self.assertIsNone(result.verify_passed)
        self.assertIsNone(result.attempts)
        self.assertIsNone(result.patch)
        self.assertEqual(result.status, "unknown")

    def test_status_maps_to_passed_and_explicit_wins(self) -> None:
        task = make_task()
        self.assertTrue(normalize_result({"id": task.id, "leg": "baseline", "status": "success"}, task, "baseline").passed)
        self.assertFalse(normalize_result({"id": task.id, "leg": "baseline", "status": "failure"}, task, "baseline").passed)
        explicit = normalize_result({"id": task.id, "leg": "baseline", "status": "passed", "passed": False}, task, "baseline")
        self.assertFalse(explicit.passed)

    def test_status_is_derived_when_absent(self) -> None:
        task = make_task()
        self.assertEqual(normalize_result({"id": task.id, "leg": "retrieved", "passed": True}, task, "retrieved").status, "passed")
        self.assertEqual(normalize_result({"id": task.id, "leg": "retrieved", "passed": False}, task, "retrieved").status, "failed")

    def test_patch_is_collected_with_size_and_sha(self) -> None:
        task = make_task()
        patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
        result = normalize_result({"id": task.id, "leg": "baseline", "patch": patch}, task, "baseline")
        self.assertEqual(result.patch, patch)
        self.assertEqual(result.patch_size, len(patch))
        self.assertEqual(result.patch_sha256, hashlib.sha256(patch.encode()).hexdigest())

    def test_empty_patch_is_distinct_from_unknown(self) -> None:
        task = make_task()
        empty = normalize_result({"id": task.id, "leg": "baseline", "patch": ""}, task, "baseline")
        unknown = normalize_result({"id": task.id, "leg": "baseline"}, task, "baseline")
        self.assertEqual(empty.patch_size, 0)
        self.assertEqual(empty.patch_sha256, hashlib.sha256(b"").hexdigest())
        self.assertIsNone(unknown.patch_size)

    def test_explicit_mismatch_is_kept_not_overwritten(self) -> None:
        task = make_task(seed=7)
        result = normalize_result(
            {"id": task.id, "leg": "baseline", "seed": 99, "base_sha": OTHER_SHA.upper(),
             "model": "other/model"},
            task,
            "baseline",
        )
        self.assertEqual(result.seed, 99)
        self.assertEqual(result.base_sha, OTHER_SHA)
        self.assertEqual(result.model, "other/model")
        self.assertFalse(result.pin_ok(task))

    def test_rejects_wrong_id_and_leg(self) -> None:
        task = make_task()
        with self.assertRaisesRegex(BenchError, "id"):
            normalize_result({"id": "other/task", "leg": "baseline"}, task, "baseline")
        with self.assertRaisesRegex(BenchError, "leg"):
            normalize_result({"id": task.id, "leg": "retrieved"}, task, "baseline")
        with self.assertRaisesRegex(BenchError, "не поддерживается"):
            normalize_result({"id": task.id, "leg": "sideways"}, task, "sideways")

    def test_rejects_invalid_types(self) -> None:
        task = make_task()
        for raw in (
            {"id": task.id, "leg": "baseline", "passed": "yes"},
            {"id": task.id, "leg": "baseline", "attempts": -1},
            {"id": task.id, "leg": "baseline", "patch": 5},
            {"id": task.id, "leg": "baseline", "seed": True},
        ):
            with self.assertRaises(BenchError, msg=raw):
                normalize_result(raw, task, "baseline")

    def test_runner_may_omit_id_and_leg(self) -> None:
        report = run_benchmark(make_manifest(), lambda task, leg: {"passed": True})
        self.assertEqual(len(report["rows"]), 6)
        self.assertTrue(all(row["passed"] for row in report["rows"]))

    def test_runner_returning_wrong_id_is_rejected(self) -> None:
        def runner(task: BenchTask, leg: str) -> dict:
            return {"id": "other/task", "leg": leg, "passed": True}

        with self.assertRaisesRegex(BenchError, "id"):
            run_benchmark(make_manifest(), runner)

    def test_row_has_stable_key_set(self) -> None:
        report = run_benchmark(make_manifest(), RecordingRunner())
        self.assertEqual(set(report["rows"][0]), ROW_KEYS)


class ReportTest(unittest.TestCase):
    def test_aggregates_and_comparison(self) -> None:
        manifest = make_manifest()
        passed = {
            ("demo/t1", "baseline"): True, ("demo/t1", "retrieved"): False,
            ("demo/t2", "baseline"): False, ("demo/t2", "retrieved"): True,
            ("demo/t3", "baseline"): True, ("demo/t3", "retrieved"): True,
        }
        report = build_report(manifest, raw_results(manifest, passed))
        self.assertEqual(report["by_leg"]["baseline"]["passed_count"], 2)
        self.assertEqual(report["by_leg"]["retrieved"]["passed_count"], 2)
        self.assertEqual(report["by_leg"]["baseline"]["pass_rate"], 0.6667)
        comparison = report["comparison"]
        self.assertEqual(comparison["pass_rate_delta"], 0.0)
        self.assertEqual(comparison["regressions"], ["demo/t1"])
        self.assertEqual(comparison["improvements"], ["demo/t2"])
        self.assertTrue(comparison["pinning_ok"])
        self.assertTrue(comparison["comparable"])

    def test_unknown_results_are_not_counted_in_rates(self) -> None:
        manifest = make_manifest()
        passed = {
            ("demo/t1", "baseline"): True,
            ("demo/t2", "baseline"): None,
            ("demo/t3", "baseline"): False,
        }
        report = build_report(manifest, raw_results(manifest, passed))
        agg = report["by_leg"]["baseline"]
        self.assertEqual((agg["passed_count"], agg["failed_count"], agg["unknown_count"]), (1, 1, 1))
        self.assertEqual(agg["pass_rate"], 0.5)

    def test_all_unknown_gives_none_rates(self) -> None:
        manifest = make_manifest()
        report = build_report(manifest, raw_results(manifest))
        self.assertIsNone(report["by_leg"]["baseline"]["pass_rate"])
        self.assertIsNone(report["comparison"]["pass_rate_delta"])
        self.assertTrue(report["comparison"]["comparable"])

    def test_attempts_and_patch_totals(self) -> None:
        manifest = make_manifest()
        extra = {
            "demo/t1:baseline": {"attempts": 1, "patch": "abc"},
            "demo/t1:retrieved": {"attempts": 2, "patch": "de"},
            "demo/t2:baseline": {"attempts": 3},
        }
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        baseline = report["by_leg"]["baseline"]
        self.assertEqual(baseline["attempts_total"], 4)
        self.assertEqual(baseline["attempts_avg"], 2.0)
        self.assertEqual(baseline["patch_total_size"], 3)
        self.assertEqual(report["by_leg"]["retrieved"]["patch_total_size"], 2)

    def test_verify_rate_only_counts_known(self) -> None:
        manifest = make_manifest()
        extra = {
            "demo/t1:baseline": {"verify_passed": True},
            "demo/t2:baseline": {"verify_passed": False},
            "demo/t3:baseline": {"verify_passed": None},
        }
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        self.assertEqual(report["by_leg"]["baseline"]["verify_known_count"], 2)
        self.assertEqual(report["by_leg"]["baseline"]["verify_rate"], 0.5)
        self.assertEqual(report["by_leg"]["retrieved"]["verify_rate"], None)

    def test_pin_mismatch_is_reported_not_hidden(self) -> None:
        manifest = make_manifest()
        extra = {"demo/t2:retrieved": {"seed": 999, "model": "other/model"}}
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        comparison = report["comparison"]
        self.assertFalse(comparison["pinning_ok"])
        self.assertFalse(comparison["comparable"])
        text = "\n".join(comparison["pin_mismatches"])
        self.assertIn("demo/t2 (retrieved)", text)
        self.assertIn("seed=999", text)
        self.assertIn("other/model", text)
        row = next(r for r in report["rows"] if r["task_id"] == "demo/t2" and r["leg"] == "retrieved")
        self.assertFalse(row["pin_ok"])

    def test_missing_pair_is_fail_closed(self) -> None:
        manifest = make_manifest()
        partial = [r for r in raw_results(manifest) if not (r["id"] == "demo/t2" and r["leg"] == "retrieved")]
        with self.assertRaisesRegex(BenchError, "нет результатов"):
            build_report(manifest, partial)

    def test_duplicate_result_rejected(self) -> None:
        manifest = make_manifest()
        rows = raw_results(manifest)
        rows.append(dict(rows[0]))
        with self.assertRaisesRegex(BenchError, "дубль"):
            build_report(manifest, rows)

    def test_unknown_task_rejected(self) -> None:
        manifest = make_manifest()
        rows = raw_results(manifest)
        rows.append({"id": "nope/task", "leg": "baseline", "passed": True})
        with self.assertRaisesRegex(BenchError, "неизвестная задача"):
            build_report(manifest, rows)

    def test_input_order_does_not_change_report(self) -> None:
        manifest = make_manifest()
        rows = raw_results(manifest, {("demo/t1", "baseline"): True})
        forward = build_report(manifest, rows)
        backward = build_report(manifest, list(reversed(rows)))
        self.assertEqual(
            json.dumps(forward, sort_keys=True),
            json.dumps(backward, sort_keys=True),
        )


class DeterminismTest(unittest.TestCase):
    def test_same_manifest_and_runner_gives_identical_report(self) -> None:
        manifest = make_manifest()
        first = run_benchmark(manifest, RecordingRunner())
        second = run_benchmark(manifest, RecordingRunner())
        self.assertEqual(
            json.dumps(first, sort_keys=True, ensure_ascii=False),
            json.dumps(second, sort_keys=True, ensure_ascii=False),
        )
        self.assertEqual(render_markdown(first), render_markdown(second))

    def test_report_has_no_runtime_fields(self) -> None:
        report = run_benchmark(make_manifest(), RecordingRunner())
        self.assertEqual(
            set(report), {"schema", "manifest", "order", "rows", "by_leg", "comparison"}
        )
        self.assertEqual(report["schema"], SCHEMA_REPORT)
        self.assertEqual(
            set(report["comparison"]),
            {
                "legs", "paired_tasks", "baseline_pass_rate", "retrieved_pass_rate",
                "pass_rate_delta", "regressions", "regression_count", "improvements",
                "improvement_count", "pinning_ok", "pin_mismatches", "comparable",
            },
        )

    def test_written_json_is_byte_stable(self) -> None:
        report = run_benchmark(make_manifest(), RecordingRunner())
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report(report, Path(tmp) / "a")
            second = write_report(report, Path(tmp) / "b")
            self.assertEqual(first["json"].read_bytes(), second["json"].read_bytes())
            self.assertEqual(first["markdown"].read_bytes(), second["markdown"].read_bytes())


class FixturesAndCliTest(unittest.TestCase):
    def _fixtures(self, *, seed_override: int | None = None) -> dict:
        manifest = load_manifest(DEFAULT_MANIFEST)
        results = []
        for index, task in enumerate(manifest.tasks):
            for leg in LEGS:
                entry = {
                    "id": task.id,
                    "leg": leg,
                    "passed": leg == "retrieved" or index == 0,
                    "verify_passed": leg == "retrieved",
                    "attempts": 1 + index,
                    "patch": f"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+{task.id}-{leg}\n",
                }
                if seed_override is not None and index == 0 and leg == "baseline":
                    entry["seed"] = seed_override
                results.append(entry)
        return {"schema": SCHEMA_FIXTURES, "results": results}

    def test_fixture_runner_returns_copies(self) -> None:
        runner = FixtureRunner([{"id": "t", "leg": "baseline", "passed": True}])
        first = runner(make_task("t"), "baseline")
        first["passed"] = False
        self.assertTrue(runner(make_task("t"), "baseline")["passed"])

    def test_fixture_runner_missing_pair_raises(self) -> None:
        runner = FixtureRunner([{"id": "t", "leg": "baseline", "passed": True}])
        with self.assertRaisesRegex(BenchError, "нет результата"):
            runner(make_task("t"), "retrieved")

    def test_fixture_runner_duplicate_rejected(self) -> None:
        with self.assertRaisesRegex(BenchError, "дубль"):
            FixtureRunner(
                [
                    {"id": "t", "leg": "baseline", "passed": True},
                    {"id": "t", "leg": "baseline", "passed": False},
                ]
            )

    def test_fixture_runner_rejects_bad_leg(self) -> None:
        with self.assertRaisesRegex(BenchError, "leg"):
            FixtureRunner([{"id": "t", "leg": "sideways", "passed": True}])

    def test_load_fixtures_rejects_wrong_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixtures.json"
            path.write_text(json.dumps({"schema": "other/v1", "results": []}), encoding="utf-8")
            with self.assertRaisesRegex(BenchError, "schema"):
                load_fixtures(path)

    def test_cli_check_prints_manifest_summary(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["check", "--manifest", str(DEFAULT_MANIFEST)])
        self.assertEqual(code, 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["task_count"], 3)
        self.assertEqual(summary["name"], "jobbench-v1")
        self.assertRegex(summary["sha256"], r"^[0-9a-f]{64}$")

    def test_cli_run_writes_json_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures.json"
            fixtures.write_text(json.dumps(self._fixtures()), encoding="utf-8")
            out = Path(tmp) / "out"
            stderr = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                code = main(
                    ["run", "--manifest", str(DEFAULT_MANIFEST), "--fixtures", str(fixtures),
                     "--out-dir", str(out)]
                )
            self.assertEqual(code, 0)
            report = json.loads((out / REPORT_JSON).read_text(encoding="utf-8"))
            markdown = (out / REPORT_MARKDOWN).read_text(encoding="utf-8")
            self.assertEqual(report["schema"], SCHEMA_REPORT)
            self.assertEqual(len(report["rows"]), 6)
            self.assertTrue(report["comparison"]["pinning_ok"])
            self.assertIn("# JobBench A/B", markdown)
            self.assertIn("| baseline |", markdown)
            self.assertIn("```diff", markdown)

    def test_cli_strict_exits_1_on_pin_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures.json"
            fixtures.write_text(json.dumps(self._fixtures(seed_override=999)), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = main(
                    ["run", "--manifest", str(DEFAULT_MANIFEST), "--fixtures", str(fixtures),
                     "--out-dir", str(Path(tmp) / "out"), "--strict"]
                )
            self.assertEqual(code, 1)

    def test_cli_invalid_manifest_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text(json.dumps({"schema": SCHEMA_MANIFEST, "name": "x", "tasks": []}), encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = main(["check", "--manifest", str(path)])
            self.assertEqual(code, 2)
            self.assertIn("error:", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
