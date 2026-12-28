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
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
SCRIPT = ROOT / "scripts" / "harness_bench.py"
ROW_KEYS = {
    "task_id", "leg", "passed", "status", "verify_passed", "attempts",
    "seed", "base_sha", "model", "patch", "patch_size", "patch_sha256",
    "pr_iterations", "retry_count", "retried", "retry_reason",
    "merged", "merge_sha", "valid_pr", "reverted", "pin_ok",
}
SECRET_PATTERNS = (
    r"ghp_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9]{16,}",
    r"nvapi-[A-Za-z0-9_-]{16,}",
    r"AKIA[0-9A-Z]{16}",
    r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
)
# Python 3.11+ ограничивает число цифр при int()/json.loads; если лимит выключен
# (sys.set_int_max_str_digits(0) или старый Python), huge-int кейсы не применимы.
INT_DIGIT_LIMIT_ACTIVE = (
    hasattr(sys, "get_int_max_str_digits") and sys.get_int_max_str_digits() > 0
)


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


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise AssertionError(f"дубль ключа в JSON: {key}")
        out[key] = value
    return out


def make_fixtures(manifest: BenchManifest, *, seed_override: int | None = None) -> dict:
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

    def test_shipped_tasks_json_schema_is_exact(self) -> None:
        text = DEFAULT_MANIFEST.read_text(encoding="utf-8")
        data = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
        self.assertEqual(set(data), {"schema", "name", "tasks"})
        self.assertEqual(data["schema"], SCHEMA_MANIFEST)
        self.assertIsInstance(data["name"], str)
        self.assertTrue(data["name"].strip())
        entries = data["tasks"]
        self.assertEqual(len(entries), 3)
        ids = [entry["id"] for entry in entries]
        self.assertEqual(len(ids), len(set(ids)), "id задач обязаны быть уникальны")
        self.assertEqual(ids, load_manifest(DEFAULT_MANIFEST).task_ids)
        for entry in entries:
            self.assertEqual(set(entry), {"id", "issue_body", "base_sha", "model_pin", "seed"})
            self.assertRegex(entry["id"], r"^[^\s]+$")
            self.assertTrue(entry["issue_body"].strip())
            self.assertRegex(entry["base_sha"], r"^[0-9a-f]{40}$")
            self.assertRegex(entry["model_pin"], r"^[^\s]+$")
            self.assertIsInstance(entry["seed"], int)
            self.assertNotIsInstance(entry["seed"], bool)

    def test_shipped_tasks_json_has_no_secrets(self) -> None:
        text = DEFAULT_MANIFEST.read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            self.assertIsNone(re.search(pattern, text), f"секрет-паттерн в tasks.json: {pattern}")
        lowered = text.lower()
        for marker in ("api_key", "apikey", "password", "bearer ", "authorization:"):
            self.assertNotIn(marker, lowered)

    def test_manifest_order_is_deterministic(self) -> None:
        first = load_manifest(DEFAULT_MANIFEST)
        second = load_manifest(DEFAULT_MANIFEST)
        self.assertEqual(first.task_ids, second.task_ids)
        self.assertEqual(first.sha256(), second.sha256())
        self.assertEqual(parse_manifest(first.canonical()).sha256(), first.sha256())


class HostileInputTest(unittest.TestCase):
    """Враждебные JSON/числа: fail-closed BenchError, никогда не трейсбек."""

    def _json_file(self, payload: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "input.json"
        path.write_text(payload, encoding="utf-8")
        return path

    @unittest.skipUnless(INT_DIGIT_LIMIT_ACTIVE, "лимит цифр int отключён в окружении")
    def test_manifest_huge_integer_literal_fails_closed(self) -> None:
        path = self._json_file('{"n": ' + "9" * 5000 + "}")
        with self.assertRaisesRegex(BenchError, "число"):
            load_manifest(path)

    @unittest.skipUnless(INT_DIGIT_LIMIT_ACTIVE, "лимит цифр int отключён в окружении")
    def test_fixtures_huge_integer_literal_fails_closed(self) -> None:
        path = self._json_file(
            '{"results": [{"id": "t", "leg": "baseline", "attempts": ' + "9" * 5000 + "}]}"
        )
        with self.assertRaisesRegex(BenchError, "число"):
            load_fixtures(path)

    @unittest.skipUnless(INT_DIGIT_LIMIT_ACTIVE, "лимит цифр int отключён в окружении")
    def test_manifest_huge_integer_string_field_fails_closed(self) -> None:
        data = {
            "schema": SCHEMA_MANIFEST,
            "name": "hostile",
            "tasks": [
                {
                    "id": "t",
                    "issue_body": "body",
                    "base_sha": BASE,
                    "model_pin": "m/x",
                    "seed": "9" * 5000,
                }
            ],
        }
        with self.assertRaisesRegex(BenchError, "длинное целое"):
            parse_manifest(data)

    @unittest.skipIf(sys.getrecursionlimit() >= 100_000, "recursion limit слишком высок")
    def test_manifest_deeply_nested_json_fails_closed(self) -> None:
        path = self._json_file("[" * 200_000 + "]" * 200_000)
        with self.assertRaisesRegex(BenchError, "вложенность"):
            load_manifest(path)

    def test_report_huge_aggregates_fail_closed(self) -> None:
        manifest = make_manifest()
        for field in ("attempts", "retry_count"):
            with self.subTest(field=field):
                raws = [
                    {"id": task.id, "leg": leg, field: 10 ** 400}
                    for task in manifest.tasks
                    for leg in LEGS
                ]
                with self.assertRaisesRegex(BenchError, "представимого"):
                    build_report(manifest, raws)

    def test_manifest_invalid_utf8_fails_closed(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "input.json"
        path.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(BenchError, "UTF-8"):
            load_manifest(path)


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

    def test_patch_metadata_is_recomputed_from_stored_patch(self) -> None:
        task = make_task()
        patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
        result = normalize_result(
            {"id": task.id, "leg": "baseline", "patch": patch,
             "patch_size": 999, "patch_sha256": "deadbeef"},
            task,
            "baseline",
        )
        self.assertEqual(result.patch_size, len(patch))
        self.assertEqual(result.patch_sha256, hashlib.sha256(patch.encode()).hexdigest())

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


class RetryMergeFieldsTest(unittest.TestCase):
    """retry/merge-поля строки не теряются и не выдумываются (unknown = None)."""

    def _row(self, report: dict, task_id: str, leg: str) -> dict:
        return next(
            row for row in report["rows"]
            if row["task_id"] == task_id and row["leg"] == leg
        )

    def test_explicit_retry_and_merge_fields_round_trip(self) -> None:
        manifest = make_manifest()
        extra = {
            "demo/t1:baseline": {
                "attempts": 3,
                "pr_iterations": 2,
                "retry_count": 4,
                "retry_reason": "flaky verify",
                "merged": True,
                "merge_sha": "abc123",
                "valid_pr": True,
                "reverted": False,
            }
        }
        row = self._row(build_report(manifest, raw_results(manifest, {}, **extra)),
                        "demo/t1", "baseline")
        self.assertEqual(row["pr_iterations"], 2)
        self.assertEqual(row["retry_count"], 4)  # явный важнее производных
        self.assertTrue(row["retried"])
        self.assertEqual(row["retry_reason"], "flaky verify")
        self.assertTrue(row["merged"])
        self.assertEqual(row["merge_sha"], "abc123")
        self.assertTrue(row["valid_pr"])
        self.assertFalse(row["reverted"])

    def test_retry_count_is_derived_from_pr_iterations_then_attempts(self) -> None:
        manifest = make_manifest()
        extra = {
            "demo/t1:baseline": {"pr_iterations": 3},
            "demo/t2:baseline": {"attempts": 2},
            "demo/t3:baseline": {"attempts": 1},
        }
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        self.assertEqual(self._row(report, "demo/t1", "baseline")["retry_count"], 2)
        self.assertEqual(self._row(report, "demo/t2", "baseline")["retry_count"], 1)
        self.assertFalse(self._row(report, "demo/t3", "baseline")["retried"])

    def test_unknown_retry_and_merge_fields_stay_none(self) -> None:
        row = self._row(run_benchmark(make_manifest(), RecordingRunner()),
                        "demo/t1", "baseline")
        for field in ("pr_iterations", "retry_count", "retried", "retry_reason",
                      "merged", "merge_sha", "valid_pr", "reverted"):
            self.assertIsNone(row[field], field)

    def test_invalid_retry_and_merge_types_are_rejected(self) -> None:
        task = make_task()
        for field, value in (
            ("retry_count", -1),
            ("pr_iterations", -1),
            ("merged", "yes"),
            ("valid_pr", 2),
            ("reverted", "no"),
            ("merge_sha", 5),
            ("retry_reason", 5),
        ):
            raw = {"id": task.id, "leg": "baseline", field: value}
            with self.assertRaises(BenchError, msg=(field, value)):
                normalize_result(raw, task, "baseline")

    def test_aggregates_count_only_known_retry_and_merge(self) -> None:
        manifest = make_manifest()
        extra = {
            "demo/t1:baseline": {"retry_count": 1, "merged": True},
            "demo/t2:baseline": {"retry_count": 3, "merged": False},
            "demo/t3:baseline": {"merged": True},
        }
        agg = build_report(manifest, raw_results(manifest, {}, **extra))["by_leg"]["baseline"]
        self.assertEqual(agg["retry_rate"], 1.0)
        self.assertEqual(agg["avg_retry_count"], 2.0)
        self.assertEqual(agg["merged_count"], 2)
        self.assertEqual(agg["merged_rate"], 0.6667)
        self.assertIsNone(build_report(manifest, raw_results(manifest))["by_leg"]["baseline"]["merged_rate"])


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

    def test_base_sha_mismatch_is_reported_not_hidden(self) -> None:
        manifest = make_manifest()
        extra = {"demo/t2:retrieved": {"base_sha": OTHER_SHA.upper()}}
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        comparison = report["comparison"]
        self.assertFalse(comparison["pinning_ok"])
        text = "\n".join(comparison["pin_mismatches"])
        self.assertIn("demo/t2 (retrieved)", text)
        self.assertIn(f"base_sha={OTHER_SHA!r}", text)
        row = next(r for r in report["rows"] if r["task_id"] == "demo/t2" and r["leg"] == "retrieved")
        self.assertEqual(row["base_sha"], OTHER_SHA)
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

    def test_markdown_ignores_by_leg_insertion_order(self) -> None:
        report = run_benchmark(make_manifest(), RecordingRunner())
        reordered = dict(report)
        reordered["by_leg"] = {leg: report["by_leg"][leg] for leg in reversed(LEGS)}
        self.assertEqual(render_markdown(report), render_markdown(reordered))

    def test_markdown_carries_retry_and_merge_columns(self) -> None:
        manifest = make_manifest()
        extra = {"demo/t1:baseline": {"retry_count": 2, "merged": True}}
        report = build_report(manifest, raw_results(manifest, {}, **extra))
        markdown = render_markdown(report)
        self.assertIn("retry rate", markdown)
        self.assertIn("merged rate", markdown)
        self.assertIn("| merged | retry |", markdown)


class FixturesAndCliTest(unittest.TestCase):
    def _fixtures(self, *, seed_override: int | None = None) -> dict:
        return make_fixtures(load_manifest(DEFAULT_MANIFEST), seed_override=seed_override)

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

    def test_load_fixtures_rejects_unknown_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixtures.json"
            path.write_text(
                json.dumps({"schema": SCHEMA_FIXTURES, "results": [], "extra": 1}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(BenchError, "неизвестные поля"):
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


class CheckRedactTest(unittest.TestCase):
    """P3 №7 аудита: `check` и отчёт/патч не печатают секреты сырьём.

    Секреты генерируются в рантайме (никаких литералов); нормальные данные
    рендерятся/печатаются байт-в-байт как раньше.
    """

    def _manifest_with_name(self, name: str, task_id: str | None = None) -> dict:
        return {
            "schema": SCHEMA_MANIFEST,
            "name": name,
            "tasks": [
                {
                    "id": task_id or name,
                    "issue_body": "issue body",
                    "base_sha": BASE,
                    "model_pin": MODEL,
                    "seed": 42,
                }
            ],
        }

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_check_redacts_ghp_token_in_manifest_name_and_task_id(self) -> None:
        token = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text(
                json.dumps(self._manifest_with_name(f"leak-{token}", f"{token}/t1")),
                encoding="utf-8",
            )
            code, stdout, _ = self._run_cli(["check", "--manifest", str(path)])
        self.assertEqual(code, 0)
        self.assertNotIn(token, stdout)
        self.assertIn("***", stdout)
        summary = json.loads(stdout)
        self.assertEqual(summary["name"], "leak-***")
        self.assertEqual(summary["task_ids"], ["***/t1"])

    def test_check_normal_manifest_output_is_byte_identical(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["check", "--manifest", str(DEFAULT_MANIFEST)])
        self.assertEqual(code, 0)
        manifest = load_manifest(DEFAULT_MANIFEST)
        expected = json.dumps(
            {
                "name": manifest.name,
                "sha256": manifest.sha256(),
                "task_count": len(manifest.tasks),
                "task_ids": manifest.task_ids,
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        self.assertEqual(stdout.getvalue(), expected + "\n")

    def test_report_and_patch_redact_key_value_secret_not_in_env(self) -> None:
        manifest = make_manifest()
        secret_value = "hunter2-" + "a1b2c3d4e5f6a7b8"
        patch = f"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+NVIDIA_API_KEY={secret_value}\n"
        raw = raw_results(manifest, {}, **{
            "demo/t1:baseline": {"patch": patch},
            "demo/t1:retrieved": {"patch": patch},
        })
        report = build_report(manifest, raw)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_report(report, Path(tmp) / "out")
            json_text = paths["json"].read_text(encoding="utf-8")
            markdown_text = paths["markdown"].read_text(encoding="utf-8")
        for text in (json_text, markdown_text, json.dumps(report), render_markdown(report)):
            self.assertNotIn(secret_value, text)
            self.assertIn("NVIDIA_API_KEY=***", text)
        self.assertEqual(report["rows"][0]["patch"], f"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+NVIDIA_API_KEY=***\n")

    def test_write_report_redacts_passed_report_mapping(self) -> None:
        manifest = make_manifest()
        report = build_report(manifest, raw_results(manifest, {}))
        report["rows"][0]["patch"] = "NVIDIA_API_KEY=hunter2-direct\n"
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_report(report, Path(tmp) / "out")
            json_text = paths["json"].read_text(encoding="utf-8")
            markdown_text = paths["markdown"].read_text(encoding="utf-8")
        self.assertNotIn("hunter2-direct", json_text)
        self.assertNotIn("hunter2-direct", markdown_text)
        self.assertIn("NVIDIA_API_KEY=***", json_text)

    def test_error_message_redacts_key_value_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            payload = self._manifest_with_name("ok")
            payload["tasks"][0]["base_sha"] = "NVIDIA_API_KEY=hunter2-in-error"
            path.write_text(json.dumps(payload), encoding="utf-8")
            code, _, stderr = self._run_cli(["check", "--manifest", str(path)])
        self.assertEqual(code, 2)
        self.assertNotIn("hunter2-in-error", stderr)
        self.assertIn("NVIDIA_API_KEY=***", stderr)


class NetworkGuardTest(unittest.TestCase):
    """Сеть запрещена: полный офлайн-путь не должен даже пытаться её открыть."""

    def _guards(self) -> tuple:
        return (
            mock.patch("socket.socket", side_effect=AssertionError("network used")),
            mock.patch("socket.create_connection", side_effect=AssertionError("network used")),
            mock.patch("socket.getaddrinfo", side_effect=AssertionError("network used")),
        )

    def test_full_offline_flow_never_touches_network(self) -> None:
        with contextlib.ExitStack() as stack:
            for guard in self._guards():
                stack.enter_context(guard)
            manifest = load_manifest(DEFAULT_MANIFEST)
            report = run_benchmark(manifest, FixtureRunner(make_fixtures(manifest)["results"]))
            markdown = render_markdown(report)
            with tempfile.TemporaryDirectory() as tmp:
                paths = write_report(report, Path(tmp) / "out")
                self.assertTrue(paths["json"].is_file())
                self.assertTrue(paths["markdown"].is_file())
        self.assertIn("# JobBench A/B", markdown)

    def test_cli_run_never_touches_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures.json"
            fixtures.write_text(
                json.dumps(make_fixtures(load_manifest(DEFAULT_MANIFEST))), encoding="utf-8"
            )
            with contextlib.ExitStack() as stack:
                for guard in self._guards():
                    stack.enter_context(guard)
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                code = main(
                    ["run", "--manifest", str(DEFAULT_MANIFEST), "--fixtures", str(fixtures),
                     "--out-dir", str(Path(tmp) / "out")]
                )
        self.assertEqual(code, 0)


class CliErrorTest(unittest.TestCase):
    """Ошибки входа/выхода → exit 2, короткое сообщение, без traceback."""

    def _run(self, argv: list[str]) -> tuple[int, str]:
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            code = main(argv)
        text = stderr.getvalue()
        self.assertNotIn("Traceback", text)
        return code, text

    def test_missing_manifest_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, stderr = self._run(["check", "--manifest", str(Path(tmp) / "nope.json")])
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)
        self.assertIn("не найден", stderr)

    def test_manifest_directory_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, stderr = self._run(["check", "--manifest", tmp])
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)

    def test_invalid_json_manifest_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            code, stderr = self._run(["check", "--manifest", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("не читается JSON", stderr)

    def test_non_utf8_manifest_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_bytes(b"\xff\xfe{}")
            code, stderr = self._run(["check", "--manifest", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)

    def test_missing_fixtures_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, stderr = self._run(
                ["run", "--manifest", str(DEFAULT_MANIFEST),
                 "--fixtures", str(Path(tmp) / "nope.json"), "--out-dir", str(Path(tmp) / "out")]
            )
        self.assertEqual(code, 2)
        self.assertIn("не найден", stderr)

    def test_fixtures_missing_pair_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = load_manifest(DEFAULT_MANIFEST)
            results = [
                entry for entry in make_fixtures(manifest)["results"]
                if not (entry["id"] == manifest.tasks[0].id and entry["leg"] == "retrieved")
            ]
            fixtures = Path(tmp) / "fixtures.json"
            fixtures.write_text(
                json.dumps({"schema": SCHEMA_FIXTURES, "results": results}), encoding="utf-8"
            )
            code, stderr = self._run(
                ["run", "--manifest", str(DEFAULT_MANIFEST), "--fixtures", str(fixtures),
                 "--out-dir", str(Path(tmp) / "out")]
            )
        self.assertEqual(code, 2)
        self.assertIn("нет результата", stderr)

    def test_unavailable_out_dir_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures.json"
            fixtures.write_text(
                json.dumps(make_fixtures(load_manifest(DEFAULT_MANIFEST))), encoding="utf-8"
            )
            blocker = Path(tmp) / "out"
            blocker.write_text("not a directory", encoding="utf-8")
            code, stderr = self._run(
                ["run", "--manifest", str(DEFAULT_MANIFEST), "--fixtures", str(fixtures),
                 "--out-dir", str(blocker)]
            )
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr)


class ByteStabilityTest(unittest.TestCase):
    """Одинаковый вход → побайтно одинаковые JSON и markdown, в т.ч. между процессами."""

    def _run_cli(self, tmp: Path, out_name: str, *, env: dict | None = None) -> tuple[bytes, bytes]:
        fixtures = tmp / "fixtures.json"
        if not fixtures.exists():
            fixtures.write_text(
                json.dumps(make_fixtures(load_manifest(DEFAULT_MANIFEST))), encoding="utf-8"
            )
        out = tmp / out_name
        run_env = dict(os.environ)
        run_env.update(env or {})
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "run", "--manifest", str(DEFAULT_MANIFEST),
             "--fixtures", str(fixtures), "--out-dir", str(out)],
            cwd=ROOT, env=run_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return (out / REPORT_JSON).read_bytes(), (out / REPORT_MARKDOWN).read_bytes()

    def test_cli_output_is_byte_stable_across_hash_seeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._run_cli(root, "a", env={"PYTHONHASHSEED": "0"})
            second = self._run_cli(root, "b", env={"PYTHONHASHSEED": "12345"})
        self.assertEqual(first, second)
        self.assertIn(b'"schema": "fah-shell-jobbench-bench-report/v1"', first[0])


if __name__ == "__main__":
    unittest.main()
