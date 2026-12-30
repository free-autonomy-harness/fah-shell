"""harness2_report: машинный отчёт о прогоне Harness² (runs/jb/**)."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import harness2_report as hr  # noqa: E402

SECRET = "nvapi-testsecret-0123456789abcdef"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _judged_row(task="bookkeeping/task1", n_passed=3, n_criteria=4, error="", k=1, run_id="run-1"):
    row = {
        "task_id": task,
        "mode": "agg",
        "k": k,
        "label": "final1",
        "run_id": run_id,
        "chosen_is_base": False,
        "selected_at": "2026-12-10T00:00:00+00:00",
        "n_passed": n_passed,
        "n_criteria": n_criteria,
        "all_pass": n_passed == n_criteria,
        "raw": {},
        "error": error,
    }
    if n_passed is None:
        row["n_passed"] = None
        row["n_criteria"] = None
        row["all_pass"] = False
    return row


def _judge_detail(model="jb-oc-agg1__bookkeeping_accounting_and_auditing_clerks__task1__agg1", rubrics=None):
    if rubrics is None:
        rubrics = [
            {
                "index": 0,
                "weight": 10,
                "result": {
                    "passed": False,
                    "score": 0,
                    "criteria_count": 2,
                    "criteria_passed": 1,
                    "criteria_results": [
                        {"index": 0, "criterion": "criterion alpha", "passed": True, "reasoning": "", "evidence": ""},
                        {"index": 1, "criterion": "criterion beta", "passed": False, "reasoning": "", "evidence": ""},
                    ],
                },
            },
        ]
    return {"evaluated_model": model, "rubrics": rubrics}


def _summary(task="bookkeeping/task1", domain="bookkeeping", errors=None):
    return {
        "task_id": task,
        "domain": domain,
        "k": 1,
        "seed": None,
        "status": "ok" if not errors else "partial",
        "inputs": "abc",
        "base": [],
        "modes": {
            "agg": {
                "mode": "agg",
                "ok": not errors,
                "errors": [],
                "stages": [
                    {"label": "s1", "dim": "d", "error": "", "execution_failed": False, "usd": 0.01}
                ],
            }
        },
        "selections": {"agg": {"mode": "agg", "ok": True, "chosen_label": "final1", "error": ""}},
        "errors": errors or [],
    }


def _ns(root: Path, name="jb-oc-agg-k1") -> Path:
    return root / "adapt" / name


def _populate_graded(root: Path, score_rows=((3, 4),)):
    ns = _ns(root)
    rows = [_judged_row(n_passed=p, n_criteria=c) for p, c in score_rows]
    _write(ns / "judged.json", json.dumps(rows))
    _write(ns / "config.json", json.dumps({"executor": "nvidia/nemotron-3-ultra-550b-a55b", "judge": "nvidia/nemotron-3-ultra-550b-a55b"}))
    task_dir = ns / "bookkeeping" / "task1"
    _write(task_dir / "summary.json", json.dumps(_summary()))
    return ns


class Harness2ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "runs" / "jb"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def report(self, env=None):
        env = {"PATH": os.environ.get("PATH", ""), **(env or {})}
        with mock.patch.dict(os.environ, env, clear=True):
            return hr.scan(self.root)

    # --- score present ------------------------------------------------------
    def test_score_present_success(self):
        _populate_graded(self.root, [(3, 4)])
        rep = self.report()
        self.assertEqual(rep["status"], "success")
        self.assertAlmostEqual(rep["score"], 0.75)
        self.assertEqual(rep["unscored"], 0)
        self.assertEqual(rep["graded"], 1)
        self.assertEqual(rep["domain"], "bookkeeping")
        self.assertEqual(rep["task"], "bookkeeping/task1")
        self.assertEqual(rep["solver_model"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(rep["judge_model"], "nvidia/nemotron-3-ultra-550b-a55b")
        self.assertEqual(rep["k"], 1)

    def test_score_mean_over_rows(self):
        ns = _ns(self.root)
        rows = [_judged_row("d/a", 1, 2), _judged_row("d/b", 1, 4)]
        _write(ns / "judged.json", json.dumps(rows))
        rep = self.report()
        self.assertEqual(rep["status"], "success")
        self.assertAlmostEqual(rep["score"], (0.5 + 0.25) / 2)
        self.assertEqual(rep["rows"], 2)

    def test_old_cached_score_plus_current_nonzero_rc_is_not_success(self):
        """Regression: stale/cached score cannot mask a failed current command."""
        cached_root = Path(self.tmp.name) / "cached" / "jb"
        _populate_graded(cached_root, [(3, 4)])
        current_root = Path(self.tmp.name) / "current" / "jb"
        shutil.copytree(cached_root, current_root)

        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            rc = hr.main(
                [
                    "--root",
                    str(current_root),
                    "--run-rc",
                    "1",
                    "--judge-rc",
                    "0",
                    "--report-rc",
                    "0",
                    "--strict",
                ]
            )
        payload = json.loads(output.getvalue())
        self.assertNotEqual(rc, 0)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["reason"], "command_failed")
        self.assertEqual(payload["graded"], 1)
        self.assertAlmostEqual(payload["score"], 0.75)
        self.assertIn("run=1", payload["errors"][0])

    def test_current_root_does_not_scan_sibling_cached_score(self):
        cached_root = Path(self.tmp.name) / "cached" / "jb"
        _populate_graded(cached_root, [(3, 4)])
        current_root = Path(self.tmp.name) / "current" / "jb"
        current_root.mkdir(parents=True)

        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            rc = hr.main(["--root", str(current_root), "--strict"])
        payload = json.loads(output.getvalue())
        self.assertNotEqual(rc, 0)
        self.assertIsNone(payload["score"])
        self.assertEqual(payload["graded"], 0)
        self.assertEqual(hr.scan(cached_root)["status"], "success")

    def test_each_nonzero_command_rc_forces_error(self):
        _populate_graded(self.root, [(3, 4)])
        for option in ("run-rc", "judge-rc", "report-rc"):
            with self.subTest(option=option):
                report = hr.apply_command_status(
                    {"status": "success", "score": 0.75, "errors": []},
                    **{option.replace("-", "_"): 7},
                )
                self.assertEqual(report["status"], "error")
                self.assertEqual(report["reason"], "command_failed")
                self.assertIn(f"{option.removesuffix('-rc')}=7", report["errors"][0])

    # --- unscored / no_score --------------------------------------------------
    def test_unscored_judge_error_is_no_score(self):
        ns = _ns(self.root)
        rows = [_judged_row(n_passed=None, error="openai.RateLimitError: 429 quota exceeded")]
        _write(ns / "judged.json", json.dumps(rows))
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertIsNone(rep["score"])
        self.assertEqual(rep["unscored"], 1)
        self.assertEqual(rep["reason"], "429")

    def test_judge_log_429_reason(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=None, error="")]))
        _write(ns / "judge.log", "judging 1 selection(s)\nError: 429 rate limit reached, retry later\n")
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertEqual(rep["reason"], "429")

    def test_judge_log_quota_reason(self):
        ns = _ns(self.root)
        _write(ns / "judge.log", "google.api_core.exceptions.ResourceExhausted: quota exceeded for metric\n")
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertEqual(rep["reason"], "quota")

    def test_judge_log_auth_reason(self):
        ns = _ns(self.root)
        _write(ns / "judge.log", "HTTP 401 unauthorized: invalid api key provided\n")
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertEqual(rep["reason"], "auth")

    def test_judge_log_parse_reason(self):
        ns = _ns(self.root)
        _write(ns / "judge.log", "JSONDecodeError: failed to parse judge response as JSON\n")
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertEqual(rep["reason"], "parse")

    def test_no_score_never_raises_and_marks_unknown(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=None, error="")]))
        rep = self.report()
        self.assertEqual(rep["status"], "no_score")
        self.assertEqual(rep["reason"], "unknown")
        self.assertTrue(rep["errors"])

    # --- provider_error --------------------------------------------------------
    def test_provider_error_from_runner_log(self):
        ns = _ns(self.root)
        _write(self.root / "dataset" / ".harness2-logs" / "hevo_t_final1_20260101_000000.log",
               "[00:00:01] run x\n[00:00:02] Error: 429 too many requests from provider\n")
        _write(ns / "summary.json", json.dumps(_summary(errors=["agg: proposer execution failed: 429 rate limit"])))
        rep = self.report()
        self.assertEqual(rep["status"], "provider_error")
        self.assertIsNone(rep["score"])
        self.assertEqual(rep["reason"], "429")

    # --- missing files ---------------------------------------------------------
    def test_missing_root_is_error_not_exception(self):
        missing = Path(self.tmp.name) / "nope"
        # main() handles missing roots; scan() on an empty dir must not raise either
        empty = self.root / "empty"
        empty.mkdir()
        rep = hr.scan(empty)
        self.assertEqual(rep["status"], "error")
        self.assertTrue(rep["errors"])
        self.assertIsNone(rep["score"])
        self.assertIsNone(rep["criteria"])
        self.assertFalse(missing.exists())

    def test_missing_root_via_main(self):
        rc = hr.main(["--root", str(Path(self.tmp.name) / "missing")])
        self.assertEqual(rc, 0)  # no --strict: reporter never crashes CI by itself

    def test_strict_exit_code(self):
        rc = hr.main(["--root", str(self.root), "--strict"])
        self.assertEqual(rc, 1)
        _populate_graded(self.root)
        rc = hr.main(["--root", str(self.root), "--strict"])
        self.assertEqual(rc, 0)

    def test_corrupt_judged_json_does_not_raise(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", "{not json")
        rep = self.report()
        self.assertIn(rep["status"], ("no_score", "error"))
        self.assertTrue(any("unreadable" in e or "JSON" in e for e in rep["errors"]))
        self.assertIsNone(rep["criteria"])
        self.assertTrue(
            any("criteria breakdown unavailable" in error for error in rep["errors"]),
            rep["errors"],
        )

    def test_non_utf8_judged_json_does_not_crash_report(self):
        ns = _ns(self.root)
        path = ns / "judged.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe{not utf-8")
        rep = self.report()
        self.assertIn(rep["status"], ("no_score", "error"))
        self.assertTrue(any("unreadable" in e for e in rep["errors"]), rep["errors"])
        self.assertEqual(rep["graded"], 0)

    # --- score bounds -------------------------------------------------------------
    def test_out_of_bounds_or_bool_score_rows_are_not_graded(self):
        ns = _ns(self.root)
        for row in (
            _judged_row(n_passed=5, n_criteria=4),
            _judged_row(n_passed=-1, n_criteria=4),
            _judged_row(n_passed=1, n_criteria=0),
            _judged_row(n_passed=True, n_criteria=4),
            _judged_row(n_passed=1, n_criteria=True),
            _judged_row(n_passed="1", n_criteria=4),
        ):
            with self.subTest(row=row):
                _write(ns / "judged.json", json.dumps([row]))
                rep = self.report()
                self.assertEqual(rep["graded"], 0)
                self.assertIsNone(rep["score"])
                self.assertEqual(rep["status"], "error")
                self.assertTrue(
                    any("invalid judged rows" in e for e in rep["errors"]),
                    rep["errors"],
                )

    def test_non_finite_score_rows_are_not_graded_and_frac_rejects_them(self):
        ns = _ns(self.root)
        for bad in (float("nan"), float("inf"), float("-inf")):
            for row in (
                _judged_row(n_passed=1, n_criteria=bad),
                _judged_row(n_passed=bad, n_criteria=4),
            ):
                with self.subTest(bad=bad, row=row):
                    self.assertFalse(hr._is_graded(row))
                    with self.assertRaises(ValueError):
                        hr._frac(row)
                    _write(ns / "judged.json", json.dumps([row], allow_nan=True))
                    rep = self.report()
                    self.assertEqual(rep["graded"], 0)
                    self.assertIsNone(rep["score"])
                    self.assertEqual(rep["status"], "error")
                    self.assertTrue(
                        any("invalid judged rows" in e for e in rep["errors"]),
                        rep["errors"],
                    )
                    rendered = hr.render_report(rep)
                    self.assertTrue(json.loads(rendered))

    def test_render_report_rejects_nan_and_infinity(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    hr.render_report({"status": "error", "score": bad})

    def test_mixed_valid_and_invalid_rows_score_only_valid(self):
        ns = _ns(self.root)
        rows = [_judged_row(n_passed=5, n_criteria=4), _judged_row(n_passed=3, n_criteria=4)]
        _write(ns / "judged.json", json.dumps(rows))
        rep = self.report()
        self.assertEqual(rep["status"], "success")
        self.assertAlmostEqual(rep["score"], 0.75)
        self.assertEqual(rep["graded"], 1)
        self.assertTrue(any("invalid judged rows" in e for e in rep["errors"]))

    # --- k type ------------------------------------------------------------------
    def test_k_is_one_type_int_or_null(self):
        ns = _ns(self.root)
        _write(ns / "summary.json", json.dumps(_summary()))
        rep = self.report()
        self.assertEqual(rep["k"], 1)
        self.assertIsInstance(rep["k"], int)
        # Несколько разных k несводимы к одному числу: null, не список.
        _write(_ns(self.root, "jb-oc-agg-k2") / "summary.json", json.dumps({**_summary(), "k": 2}))
        rep = self.report()
        self.assertIsNone(rep["k"])
        self.assertNotIsInstance(rep["k"], list)

    # --- secrets -----------------------------------------------------------------
    def test_secret_never_appears_in_report(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps(
            [_judged_row(n_passed=None, error=f"request failed with key {SECRET} 429")]))
        _write(ns / "judge.log", f"authorization: Bearer {SECRET}\n429 too many requests\n")
        env = {"HARNESS2_JUDGE_API_KEY": SECRET, "NVIDIA_API_KEY": SECRET}
        with mock.patch.dict(os.environ, env, clear=True):
            rep = hr.scan(self.root)
            rendered = hr.render_report(rep)
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn(SECRET, json.dumps(rep))
        self.assertIn("***", rendered)

    def test_multi_key_aliases_are_redacted_without_hardcoded_count(self):
        """Multi-key: секреты под всеми алиасами ключей скрыты, число не задано."""
        values = {
            "NVIDIA_API_KEY": "nvapi-fake-base-0001",
            "NVIDIA_API_KEY_2": "nvapi-fake-second-0002",
            "NVIDIA_API_KEY_17": "nvapi-fake-many-0017",
            "SUBQ_API_KEY": "subq-fake-first-0001",
            "SUBQ_API_KEY_2": "subq-fake-second-0002",
            "SUBQ_API_KEY_3": "sq3k",
            "HARNESS2_JUDGE_API_KEY": "jsh1",
        }
        text = " ".join(values.values()) + " plain text stays"
        out = hr.redact_text(text, hr.collect_secrets(dict(values)))
        for value in values.values():
            self.assertNotIn(value, out)
        self.assertIn("plain text stays", out)

    def test_redact_file_masks_judgge_log(self):
        log = _write(self.root / "judge.log", f"key is {SECRET}\nplain line\n")
        with mock.patch.dict(os.environ, {"HARNESS2_JUDGE_API_KEY": SECRET}, clear=True):
            hr.redact_file(log)
        content = log.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, content)
        self.assertIn("***", content)
        self.assertIn("plain line", content)

    def test_redact_shape_patterns(self):
        tokens = [
            "sk-abcdef123456",
            "nvapi-zzzz9999yyyy",
            "ghp_1234567890abcdef",
            "github_pat_11ABCDEF0123456789_xyz",
            "xoxb-12345678-abcdef",
            "xoxp-12345678-abcdef",
            "AKIAIOSFODNN7EXAMPLE",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            "PRIVATE KEY",
            "bearer abc.def.ghi12345",
            "BEARER xyz.123.456789",
        ]
        out = hr.redact_text(" | ".join(tokens), [])
        for tok in tokens:
            self.assertNotIn(tok, out)
        self.assertIn("***", out)

    def test_redact_ghp_and_akia_in_report_and_main_stderr(self):
        ghp_tok = "ghp_secretToken1234567890"
        akia_tok = "AKIAIOSFODNN7EXAMPLE"
        ns = _ns(self.root)
        _write(
            ns / "judged.json",
            json.dumps([_judged_row(n_passed=None, error=f"auth failed for {ghp_tok} and {akia_tok}")]),
        )
        _write(ns / "judge.log", f"Authorization: bearer {ghp_tok}\naws_key={akia_tok}\n")
        rep = self.report()
        rendered = hr.render_report(rep)
        self.assertNotIn(ghp_tok, rendered)
        self.assertNotIn(akia_tok, rendered)
        self.assertNotIn(ghp_tok, json.dumps(rep))
        self.assertNotIn(akia_tok, json.dumps(rep))

        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf), mock.patch.object(
            hr, "render_report", side_effect=ValueError(f"bad value with {ghp_tok} and {akia_tok}")
        ):
            rc = hr.main(["--root", str(self.root)])
        self.assertEqual(rc, 2)
        stderr_out = err_buf.getvalue()
        self.assertNotIn(ghp_tok, stderr_out)
        self.assertNotIn(akia_tok, stderr_out)
        self.assertIn("***", stderr_out)

    def test_redact_file_fails_closed_if_secret_would_remain(self):
        log = _write(self.root / "judge.log", f"key is {SECRET}\n")
        with mock.patch.dict(os.environ, {"HARNESS2_JUDGE_API_KEY": SECRET}, clear=True):
            with mock.patch.object(hr, "redact_text", return_value=f"key is {SECRET}\n"):
                with self.assertRaises(ValueError):
                    hr.redact_file(log)

    def test_redact_file_oversized_fails_closed_and_leaves_file(self):
        body = f"key is {SECRET}\n"
        log = _write(self.root / "judge.log", body)
        with mock.patch.dict(os.environ, {"HARNESS2_JUDGE_API_KEY": SECRET}, clear=True):
            with mock.patch.object(hr, "MAX_REDACT_FILE_BYTES", 8):
                with self.assertRaises(OSError):
                    hr.redact_file(log)
                err_buf = io.StringIO()
                with mock.patch("sys.stderr", err_buf):
                    rc = hr.main(["--redact-file", str(log)])
        self.assertEqual(rc, 2)
        self.assertIn("redact-file failed", err_buf.getvalue())
        self.assertNotIn("Traceback", err_buf.getvalue())
        # Файл не перезаписан частично отредактированным префиксом.
        self.assertEqual(log.read_text(encoding="utf-8"), body)

    def test_redact_file_rejects_symlink_without_touching_target(self):
        target = _write(self.root / "real.log", f"key is {SECRET}\n")
        link = self.root / "linked.log"
        link.symlink_to(target)
        with mock.patch.dict(os.environ, {"HARNESS2_JUDGE_API_KEY": SECRET}, clear=True):
            with self.assertRaises(OSError):
                hr.redact_file(link)
        self.assertIn(SECRET, target.read_text(encoding="utf-8"))

    def test_redact_file_at_limit_is_byte_identical_rewrite(self):
        body = f"key is {SECRET}\nplain line\n"
        log = _write(self.root / "judge.log", body)
        size = len(body.encode("utf-8"))
        with mock.patch.dict(os.environ, {"HARNESS2_JUDGE_API_KEY": SECRET}, clear=True):
            with mock.patch.object(hr, "MAX_REDACT_FILE_BYTES", size):
                hr.redact_file(log)
        content = log.read_text(encoding="utf-8")
        self.assertNotIn(SECRET, content)
        self.assertIn("plain line", content)
        # Ровно на лимите без секретов — файл не меняется побайтово.
        clean_body = "plain line\n"
        clean = _write(self.root / "clean.log", clean_body)
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(hr, "MAX_REDACT_FILE_BYTES", len(clean_body.encode("utf-8"))):
                hr.redact_file(clean)
        self.assertEqual(clean.read_bytes(), clean_body.encode("utf-8"))

    # --- wall clock -----------------------------------------------------------
    def test_wall_seconds_from_trajectory_timestamps(self):
        traj = _write(
            self.root / "dataset" / "t" / "model_traj" / "base1" / "t_base1_attempt1_x.jsonl",
            '{"timestamp": 1000000, "type": "start"}\n{"timestamp": 1065000, "type": "end"}\n',
        )
        self.assertTrue(traj.is_file())
        _populate_graded(self.root)
        rep = self.report()
        self.assertEqual(rep["wall_s"], 65.0)

    def test_wall_seconds_ignores_nan_and_infinity_timestamps(self):
        _write(
            self.root / "dataset" / "t" / "model_traj" / "base1" / "t_base1_attempt1_x.jsonl",
            '{"timestamp": NaN, "type": "bad1"}\n'
            '{"timestamp": Infinity, "type": "bad2"}\n'
            '{"timestamp": -Infinity, "type": "bad3"}\n'
            '{"timestamp": 1000000, "type": "start"}\n'
            '{"timestamp": 1025000, "type": "end"}\n',
        )
        _populate_graded(self.root)
        rep = self.report()
        self.assertEqual(rep["wall_s"], 25.0)
        rendered = hr.render_report(rep)
        self.assertEqual(json.loads(rendered)["wall_s"], 25.0)

    def test_wall_seconds_mtime_fallback(self):
        _populate_graded(self.root)
        rep = self.report()
        self.assertIsNotNone(rep["wall_s"])
        self.assertGreaterEqual(rep["wall_s"], 0.0)

    def test_criteria_breakdown_present(self):
        ns = _ns(self.root)
        run_id = "jb-oc-agg1/bookkeeping_accounting_and_auditing_clerks/task1/agg1"
        model = run_id.replace("/", "__")
        row = _judged_row(
            task="bookkeeping_accounting_and_auditing_clerks/task1",
            run_id=run_id,
            n_passed=2,
            n_criteria=4,
        )
        _write(ns / "judged.json", json.dumps([row]))
        _write(ns / "eval_detail" / model / "glm-x_judge.json", json.dumps(_judge_detail(model)))
        rep = self.report()
        self.assertEqual(
            rep["criteria"],
            {
                "passed": 1,
                "failed": 1,
                "total": 2,
                "missing": ["criterion beta"],
            },
        )

    def test_criteria_breakdown_can_be_embedded_in_judged_row(self):
        ns = _ns(self.root)
        row = _judged_row(n_passed=1, n_criteria=2)
        row["raw"] = {
            "criteria": [
                {"id": "C1", "criterion": "criterion alpha", "passed": True},
                {"id": "C2", "criterion": "criterion beta", "passed": False},
            ]
        }
        _write(ns / "judged.json", json.dumps([row]))
        rep = self.report()
        self.assertEqual(
            rep["criteria"],
            {
                "passed": 1,
                "failed": 1,
                "total": 2,
                "missing": ["C2: criterion beta"],
            },
        )

    def test_criteria_breakdown_absent_without_judge_details(self):
        _populate_graded(self.root)
        rep = self.report()
        self.assertIsNone(rep["criteria"])
        self.assertTrue(
            any("criteria breakdown unavailable" in error for error in rep["errors"]),
            rep["errors"],
        )

    def test_criteria_missing_items_are_capped(self):
        ns = _ns(self.root)
        run_id = "jb-oc-agg1/bookkeeping_accounting_and_auditing_clerks/task1/agg1"
        model = run_id.replace("/", "__")
        row = _judged_row(run_id=run_id, n_passed=0, n_criteria=25)
        criteria_results = [
            {
                "index": index,
                "criterion": f"failed criterion {index}",
                "passed": False,
                "reasoning": "long raw judge reasoning must not be copied into the report",
                "evidence": "long raw evidence must not be copied into the report",
            }
            for index in range(25)
        ]
        detail = _judge_detail(
            model,
            rubrics=[
                {
                    "index": 0,
                    "result": {"criteria_results": criteria_results},
                }
            ],
        )
        _write(ns / "judged.json", json.dumps([row]))
        _write(ns / "eval_detail" / model / "glm-x_judge.json", json.dumps(detail))
        rep = self.report()
        self.assertEqual(rep["criteria"]["passed"], 0)
        self.assertEqual(rep["criteria"]["failed"], 25)
        self.assertEqual(rep["criteria"]["total"], 25)
        self.assertEqual(len(rep["criteria"]["missing"]), 20)
        self.assertEqual(rep["criteria"]["missing"][0], "failed criterion 0")
        self.assertNotIn("raw judge reasoning", json.dumps(rep["criteria"]))
        self.assertNotIn("raw evidence", json.dumps(rep["criteria"]))

    def test_criteria_breakdown_is_redacted(self):
        ns = _ns(self.root)
        run_id = "jb-oc-agg1/bookkeeping_accounting_and_auditing_clerks/task1/agg1"
        model = run_id.replace("/", "__")
        row = _judged_row(run_id=run_id, n_passed=0, n_criteria=1)
        detail = _judge_detail(
            model,
            rubrics=[
                {
                    "index": 0,
                    "result": {
                        "criteria_results": [
                            {
                                "index": 0,
                                "criterion": f"criterion beta {SECRET}",
                                "passed": False,
                                "reasoning": f"reasoning {SECRET}",
                                "evidence": f"evidence {SECRET}",
                            }
                        ]
                    },
                }
            ],
        )
        _write(ns / "judged.json", json.dumps([row]))
        _write(ns / "eval_detail" / model / "glm-x_judge.json", json.dumps(detail))
        env = {"HARNESS2_JUDGE_API_KEY": SECRET}
        with mock.patch.dict(os.environ, env, clear=True):
            rep = hr.scan(self.root)
            rendered = hr.render_report(rep)
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn(SECRET, json.dumps(rep))
        self.assertIn("***", rep["criteria"]["missing"][0])

    # --- report.json fallback ---------------------------------------------------
    def test_report_json_wall_fallback(self):
        _populate_graded(self.root)
        _write(self.root / "report.json", json.dumps({"wall_s": 123.5}))
        # mtime fallback would also kick in; trajectory absence makes report.json win only
        # when mtime span is smaller — just assert it is a float and present
        rep = self.report()
        self.assertIsInstance(rep["wall_s"], float)

    def test_report_json_score_does_not_promote_ungraded_run(self):
        _write(self.root / "report.json", json.dumps({"score": 0.99, "wall_s": 123.5}))
        rep = self.report()
        self.assertNotEqual(rep["status"], "success")
        self.assertIsNone(rep["score"])
        self.assertEqual(rep["graded"], 0)


class ShellAudit4HardeningTest(unittest.TestCase):
    """shell-audit4 P2/P3: redaction leaks, JSONL/JSON hardening, int grades."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "runs" / "jb"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def report(self):
        with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True):
            return hr.scan(self.root)

    # --- P2 redaction leak --------------------------------------------------
    def test_query_and_header_tokens_redacted_in_log_and_report(self):
        ns = _ns(self.root)
        token = "SUPERSECRETXYZ123"
        pem_body = "PEMSECRETBODY0001"
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=None)]))
        log = _write(
            ns / "judge.log",
            "401 Unauthorized GET https://api.example/v1?api_key=SUPERSECRETXYZ123\n"
            "x-api-key: HEADERSECRET999\n"
            "Authorization: Bearer BEARERSECRET123456\n"
            f"-----BEGIN RSA PRIVATE KEY-----\n{pem_body}\n",
        )
        with mock.patch.dict(os.environ, {"PATH": ""}, clear=True):
            rep = hr.scan(self.root)
            rendered = hr.render_report(rep)
            blob = json.dumps(rep) + rendered
            self.assertTrue(rep["errors"], rep)
            self.assertNotIn(token, blob)
            self.assertNotIn("HEADERSECRET999", blob)
            self.assertNotIn("BEARERSECRET123456", blob)
            self.assertNotIn(pem_body, blob)
            self.assertIn("***", blob)
            # fail-closed gate accepts the redacted file
            hr.redact_file(log)
            content = log.read_text(encoding="utf-8")
            self.assertNotIn(token, content)
            self.assertNotIn("HEADERSECRET999", content)
            self.assertNotIn(pem_body, content)
            self.assertIn("api_key=***", content)
            self.assertIn("x-api-key: ***", content)

    def test_unclosed_pem_body_is_masked(self):
        body = "MIIEowIBAAKCAQEASECRETBODY"
        out = hr.redact_text(f"leak: -----BEGIN RSA PRIVATE KEY-----\n{body}\n", [])
        self.assertNotIn(body, out)
        self.assertIn("***", out)
        self.assertFalse(hr._contains_secret(out, []))

    def test_normal_text_is_byte_identical(self):
        text = "plain judge output 200 OK\npath=/tmp/x?reason=ok\n"
        self.assertEqual(hr.redact_text(text, []), text)
        self.assertFalse(hr._contains_secret(text, []))

    def test_contains_secret_detects_query_and_header(self):
        for bad in (
            "https://api.example/v1?api_key=SUPERSECRETXYZ123",
            "x-api-key: something",
            "401 Unauthorized GET https://api.example/v1?api_key=SUPERSECRETXYZ123",
        ):
            with self.subTest(bad=bad):
                self.assertTrue(hr._contains_secret(bad, []))

    # --- P2 JSONL non-object row -------------------------------------------
    def test_jsonl_non_object_line_does_not_crash_scan(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=3, n_criteria=4)]))
        _write(
            self.root / "dataset" / "x.jsonl",
            '["timestamp"]\n'
            '{"timestamp": 1000000}\n'
            '{"timestamp": 1065000}\n',
        )
        rep = self.report()
        self.assertEqual(rep["status"], "success")
        self.assertEqual(rep["rows"], 1)
        self.assertEqual(rep["graded"], 1)
        self.assertEqual(rep["wall_s"], 65.0)

    def test_trajectory_read_is_limited(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=3, n_criteria=4)]))
        traj = self.root / "dataset" / "big.jsonl"
        traj.parent.mkdir(parents=True, exist_ok=True)
        with traj.open("w", encoding="utf-8") as fh:
            fh.write('{"timestamp": 1000000}\n')
            fh.write("x" * 2000 + "\n")
            fh.write('{"timestamp": 1065000}\n')
        with mock.patch.object(hr, "MAX_LOG_SCAN_BYTES", 64):
            with mock.patch.object(hr, "scan", wraps=hr.scan):
                rep = self.report()
        # Хвост за лимитом не читается: второй timestamp не виден.
        self.assertIsNotNone(rep["wall_s"])
        self.assertNotEqual(rep["wall_s"], 65.0)

    # --- P2 _is_graded integer ---------------------------------------------
    def test_is_graded_requires_integers(self):
        for row in (
            _judged_row(n_passed=1.5, n_criteria=2),
            _judged_row(n_passed=2, n_criteria=4.0),
            _judged_row(n_passed=1e308, n_criteria=1e308),
            _judged_row(n_passed=2.0, n_criteria=4.0),
            _judged_row(n_passed=10**400, n_criteria=10**400),
        ):
            with self.subTest(row=row):
                self.assertFalse(hr._is_graded(row))
        for row in (
            _judged_row(n_passed=0, n_criteria=1),
            _judged_row(n_passed=3, n_criteria=4),
            _judged_row(n_passed=4, n_criteria=4),
        ):
            with self.subTest(ok=row):
                self.assertTrue(hr._is_graded(row))

    def test_float_score_row_is_invalid_in_scan(self):
        ns = _ns(self.root)
        _write(
            ns / "judged.json",
            json.dumps([_judged_row(n_passed=1.5, n_criteria=2)]),
        )
        rep = self.report()
        self.assertEqual(rep["graded"], 0)
        self.assertIsNone(rep["score"])
        self.assertEqual(rep["status"], "error")
        self.assertTrue(any("invalid judged rows" in e for e in rep["errors"]), rep["errors"])

    # --- P3 symlink + JSON size limit --------------------------------------
    def test_symlinked_judged_json_outside_root_is_ignored(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "judged.json").write_text(
            json.dumps([_judged_row(n_passed=4, n_criteria=4)]), encoding="utf-8"
        )
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "judged.json").symlink_to(outside / "judged.json")
        (sub / "judge.log").write_text("429 too many requests\n", encoding="utf-8")
        log_link = self.root / "linked.log"
        log_link.symlink_to(outside / "judged.json")
        rep = self.report()
        self.assertEqual(rep["rows"], 0)
        self.assertEqual(rep["graded"], 0)
        self.assertIsNone(rep["score"])
        self.assertNotEqual(rep["status"], "success")
        self.assertEqual(rep["artifacts"]["judged"], 0)
        # sub/judge.log — обычный файл, linked.log (symlink вне root) отброшен.
        self.assertEqual(rep["artifacts"]["logs"], 1)

    def test_oversized_json_artifact_is_skipped_with_error(self):
        ns = _ns(self.root)
        _write(ns / "judged.json", json.dumps([_judged_row(n_passed=3, n_criteria=4)]))
        with mock.patch.object(hr, "MAX_JSON_SCAN_BYTES", 64):
            rep = self.report()
        self.assertEqual(rep["rows"], 0)
        self.assertTrue(any("exceeds" in e for e in rep["errors"]), rep["errors"])
        self.assertIsNone(rep["score"])


class DurableRootDefaultTest(unittest.TestCase):
    """Durable lab: дефолтный корень отчёта — лаборатория, а не /tmp."""

    def test_explicit_runs_dir_wins(self):
        root = hr.default_runs_root({"HARNESS2_RUNS_DIR": "/state/runs", "HARNESS2_LAB_DIR": "/state/lab"})
        self.assertEqual(root, Path("/state/runs/jb"))

    def test_lab_dir_used_when_runs_dir_missing(self):
        root = hr.default_runs_root({"HARNESS2_LAB_DIR": "/state/lab"})
        self.assertEqual(root, Path("/state/lab/runs/jb"))

    def test_upstream_runs_dir_uses_jobbench_subdirectory(self):
        root = hr.default_runs_root({"HARNESS2_RUNS_DIR": "/state/runs/123"})
        self.assertEqual(root, Path("/state/runs/123/jb"))

    def test_fallback_to_local_runs(self):
        root = hr.default_runs_root({})
        self.assertEqual(root, Path("runs/jb"))

    def test_main_default_root_follows_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab = Path(tmp) / "lab"
            (lab / "runs" / "jb").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HARNESS2_LAB_DIR": str(lab)}, clear=True):
                with mock.patch.object(hr, "build_report", return_value={"status": "success"}) as build:
                    rc = hr.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(build.call_args.args[0], lab / "runs" / "jb")


if __name__ == "__main__":
    unittest.main()
