"""meta_review_report: отчёт Harness² meta-review (кандидаты vs assembler)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import meta_review_report as mrr  # noqa: E402

SECRET = "meta-review-secret-value-0123456789"


def _candidate(stream, model, strategy, verdict, reasons=None):
    return {
        "stream": stream,
        "model": model,
        "strategy": strategy,
        "verdict": verdict,
        "reasons": list(reasons) if reasons is not None else ["reason"],
    }


def _result(
    *,
    verdict="approve",
    candidates=None,
    assembler=None,
    agreement="unanimous",
    degraded=False,
    top_degraded=None,
    changed=False,
    repo="owner/name",
    pr=7,
):
    if candidates is None:
        candidates = [
            _candidate(1, "model/one", "focused", "approve"),
            _candidate(2, "model/two", "adversarial", "approve"),
        ]
    if assembler is None:
        assembler = {
            "stream": 3,
            "model": "model/assembler",
            "verdict": "approve",
            "rationale": "both agree",
        }
    block = {
        "candidates": candidates,
        "assembler": assembler,
        "agreement": agreement,
        "degraded": degraded,
        "assembler_changed_majority": changed,
    }
    return {
        "repo": repo,
        "pr": pr,
        "verdict": verdict,
        "conclusion": "success" if verdict == "approve" else "failure",
        "harness2": block,
        "degraded": degraded if top_degraded is None else top_degraded,
    }


class MetaReviewReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.result_path = self.base / "meta-review-result.json"
        self.out = self.base / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- helpers ---------------------------------------------------------
    def write_result(self, payload) -> Path:
        self.result_path.write_text(json.dumps(payload), encoding="utf-8")
        return self.result_path

    def run_cli(self, *args: str, result_path: Path | None = None):
        argv = list(args)
        if not argv:
            path = result_path or self.result_path
            argv = ["--result", str(path), "--out", str(self.out)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = mrr.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def report(self, payload=None) -> dict:
        data = payload if payload is not None else json.loads(
            self.result_path.read_text(encoding="utf-8")
        )
        return mrr.build_report(data)

    def load_json(self) -> dict:
        return json.loads(
            (self.out / mrr.JSON_NAME).read_text(encoding="utf-8")
        )

    def load_markdown(self) -> str:
        return (self.out / mrr.MARKDOWN_NAME).read_text(encoding="utf-8")

    def assert_fails_closed(self, *, needle: str | None = None):
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("meta_review_report:", stderr)
        self.assertNotIn("Traceback", stderr)
        if needle is not None:
            self.assertIn(needle, stderr)
        self.assertFalse(self.out.exists(), "no output may be written on failure")

    # --- valid block ------------------------------------------------------
    def test_valid_unanimous_writes_json_and_markdown(self):
        self.write_result(_result())
        rc, stdout, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertIn("agreement=unanimous", stdout)
        self.assertIn("degraded=false", stdout)
        self.assertTrue((self.out / mrr.JSON_NAME).is_file())
        self.assertTrue((self.out / mrr.MARKDOWN_NAME).is_file())

        report = self.load_json()
        self.assertEqual(report["schema"], mrr.SCHEMA)
        self.assertEqual(report["result"]["verdict"], "approve")
        self.assertEqual(report["result"]["repo"], "owner/name")
        self.assertEqual(report["result"]["pr"], 7)
        self.assertEqual(report["result"]["degraded"], False)
        block = report["harness2"]
        self.assertIs(block["present"], True)
        self.assertEqual(block["status"], "enabled")
        self.assertEqual(block["agreement"], "unanimous")
        self.assertIs(block["degraded"], False)
        self.assertEqual(
            [(c["stream"], c["strategy"], c["verdict"]) for c in block["candidates"]],
            [(1, "focused", "approve"), (2, "adversarial", "approve")],
        )
        self.assertEqual(block["assembler"]["verdict"], "approve")
        self.assertEqual(block["assembler"]["stream"], 3)
        summary = report["ai_summary"]
        self.assertEqual(summary["agreement"], "unanimous")
        self.assertEqual(summary["majority"], "approve")
        self.assertEqual(summary["final_verdict"], "approve")
        self.assertEqual(summary["diverged"], [])
        self.assertEqual(summary["live_candidates"], 2)

        markdown = self.load_markdown()
        self.assertIn("# Harness² meta-review report", markdown)
        self.assertIn("| # | Stream | Model | Strategy | Verdict |", markdown)
        self.assertIn("| 1 | 1 | model/one | focused | approve |", markdown)
        self.assertIn("| 2 | 2 | model/two | adversarial | approve |", markdown)
        self.assertIn("- Agreement: **unanimous**", markdown)
        self.assertIn("- Degraded: no", markdown)
        self.assertIn("- Verdict: **approve**", markdown)

    def test_split_candidates_markdown_and_summary(self):
        self.write_result(_result(
            verdict="approve",
            candidates=[
                _candidate(1, "model/one", "focused", "approve"),
                _candidate(2, "model/two", "adversarial", "reject"),
            ],
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "approve", "rationale": "synthesized",
            },
            agreement="split",
        ))
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertEqual(report["harness2"]["agreement"], "split")
        self.assertIsNone(report["ai_summary"]["majority"])
        self.assertEqual(report["ai_summary"]["diverged_count"], 1)
        self.assertEqual(report["ai_summary"]["diverged"][0]["strategy"], "adversarial")
        markdown = self.load_markdown()
        self.assertIn("- Agreement: **split**", markdown)
        self.assertIn("- Diverged candidates:", markdown)
        self.assertIn("adversarial", markdown)

    def test_assembler_overrides_keeps_engine_agreement(self):
        # Оба кандидата reject, assembler approve: agreement движка
        # assembler_overrides не переопределяется, majority остаётся reject.
        self.write_result(_result(
            verdict="approve",
            candidates=[
                _candidate(1, "model/one", "focused", "reject"),
                _candidate(2, "model/two", "adversarial", "reject"),
            ],
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "approve", "rationale": "override",
            },
            agreement="assembler_overrides",
            changed=True,
        ))
        report = self.report()
        block = report["harness2"]
        self.assertEqual(block["agreement"], "assembler_overrides")
        self.assertIs(block["assembler_changed_majority"], True)
        self.assertEqual(report["ai_summary"]["majority"], "reject")
        self.assertEqual(report["ai_summary"]["final_verdict"], "approve")
        self.assertEqual(report["ai_summary"]["diverged_count"], 2)
        markdown = mrr.render_markdown(report)
        self.assertIn("- Assembler changed majority: yes", markdown)
        self.assertIn("- Majority: reject", markdown)

    def test_majority_agreement(self):
        payload = _result(
            candidates=[
                _candidate(1, "m1", "a", "approve"),
                _candidate(2, "m2", "b", "approve"),
                _candidate(3, "m3", "c", "reject"),
            ],
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "approve", "rationale": "majority",
            },
            agreement="majority",
        )
        report = self.report(payload)
        self.assertEqual(report["harness2"]["agreement"], "majority")
        self.assertEqual(report["ai_summary"]["majority"], "approve")
        self.assertEqual(report["ai_summary"]["diverged_count"], 1)

    # --- degraded ---------------------------------------------------------
    def test_degraded_dead_assembler(self):
        self.write_result(_result(
            verdict="approve",
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "unavailable",
                "rationale": "not run: degraded (assembler unavailable)",
            },
            agreement="unanimous",
            degraded=True,
        ))
        rc, stdout, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertIn("degraded=true", stdout)
        report = self.load_json()
        block = report["harness2"]
        self.assertIs(block["degraded"], True)
        self.assertIs(report["result"]["degraded"], True)
        self.assertEqual(block["assembler"]["verdict"], "unavailable")
        # Сравнение идёт с итоговым вердиктом (assembler не запускался).
        summary = report["ai_summary"]
        self.assertIsNone(summary["assembler_verdict"])
        self.assertEqual(summary["final_verdict"], "approve")
        self.assertEqual(summary["reference_verdict"], "approve")
        self.assertEqual(summary["diverged"], [])
        self.assertIn("(degraded)", summary["text"])
        markdown = self.load_markdown()
        self.assertIn("- Degraded: yes", markdown)
        self.assertIn("**unavailable**", markdown)

    def test_degraded_all_candidates_unavailable_split(self):
        self.write_result(_result(
            verdict="unavailable",
            candidates=[
                _candidate(1, None, "focused", "unavailable", ["timeout"]),
                _candidate(2, None, "adversarial", "unavailable", ["timeout"]),
            ],
            assembler={
                "stream": None, "model": "",
                "verdict": "", "rationale": "not run: no live candidates",
            },
            agreement="split",
            degraded=True,
        ))
        report = self.report()
        block = report["harness2"]
        self.assertEqual(block["agreement"], "split")
        self.assertEqual(block["assembler"]["verdict"], "")
        self.assertEqual(report["ai_summary"]["live_candidates"], 0)
        self.assertEqual(report["ai_summary"]["diverged_count"], 0)
        markdown = mrr.render_markdown(report)
        self.assertIn("not run", markdown)

    def test_degraded_min_candidates_unanimous_allowed(self):
        payload = _result(
            verdict="approve",
            candidates=[
                _candidate(1, "m1", "a", "approve"),
                _candidate(2, None, "b", "unavailable", ["timeout"]),
            ],
            assembler={
                "stream": None, "model": "",
                "verdict": "", "rationale": "not run: degraded",
            },
            agreement="unanimous",
            degraded=True,
        )
        report = self.report(payload)
        self.assertEqual(report["harness2"]["agreement"], "unanimous")
        self.assertEqual(report["ai_summary"]["live_candidates"], 1)

    # --- mismatched agreement / invalid block (fail closed) ---------------
    def test_agreement_unanimous_with_disagreeing_candidates_fails(self):
        payload = _result(
            candidates=[
                _candidate(1, "m1", "a", "approve"),
                _candidate(2, "m2", "b", "reject"),
            ],
            agreement="unanimous",
        )
        self.write_result(payload)
        self.assert_fails_closed(needle="inconsistent agreement")

    def test_agreement_majority_mismatch_fails(self):
        payload = _result(
            candidates=[
                _candidate(1, "m1", "a", "reject"),
                _candidate(2, "m2", "b", "reject"),
            ],
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "approve", "rationale": "x",
            },
            agreement="majority",
        )
        self.write_result(payload)
        self.assert_fails_closed(needle="inconsistent agreement")

    def test_agreement_split_with_clear_majority_fails(self):
        payload = _result(
            candidates=[
                _candidate(1, "m1", "a", "approve"),
                _candidate(2, "m2", "b", "approve"),
            ],
            agreement="split",
        )
        self.write_result(payload)
        self.assert_fails_closed(needle="inconsistent agreement")

    def test_agreement_assembler_overrides_without_override_fails(self):
        payload = _result(
            candidates=[
                _candidate(1, "m1", "a", "approve"),
                _candidate(2, "m2", "b", "approve"),
            ],
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "approve", "rationale": "x",
            },
            agreement="assembler_overrides",
        )
        self.write_result(payload)
        self.assert_fails_closed(needle="inconsistent agreement")

    def test_unknown_agreement_fails_closed(self):
        self.write_result(_result(agreement="maybe"))
        self.assert_fails_closed(needle="agreement")

    def test_missing_block_fields_fail_closed(self):
        for field in mrr.BLOCK_FIELDS:
            with self.subTest(field=field):
                payload = _result()
                del payload["harness2"][field]
                self.write_result(payload)
                if self.out.exists():
                    for path in sorted(self.out.rglob("*"), reverse=True):
                        path.unlink() if path.is_file() else path.rmdir()
                    self.out.rmdir()
                self.assert_fails_closed(needle=field)

    def test_malformed_block_types_fail_closed(self):
        cases = [
            ("candidates", "not-a-list"),
            ("candidates", []),
            ("candidates", ["x"]),
            ("assembler", "x"),
            ("degraded", "no"),
            ("degraded", None),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                payload = _result()
                payload["harness2"][field] = value
                self.write_result(payload)
                if self.out.exists():
                    for path in sorted(self.out.rglob("*"), reverse=True):
                        path.unlink() if path.is_file() else path.rmdir()
                    self.out.rmdir()
                self.assert_fails_closed()

    def test_bad_candidate_fields_fail_closed(self):
        cases = [
            ("verdict", "maybe"),
            ("verdict", ""),
            ("strategy", ""),
            ("stream", True),
            ("stream", "1"),
            ("reasons", "not-a-list"),
            ("reasons", [1]),
            ("model", 5),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                payload = _result()
                payload["harness2"]["candidates"][0][field] = value
                self.write_result(payload)
                if self.out.exists():
                    for path in sorted(self.out.rglob("*"), reverse=True):
                        path.unlink() if path.is_file() else path.rmdir()
                    self.out.rmdir()
                self.assert_fails_closed(needle=field)

    def test_non_degraded_requires_live_assembler(self):
        payload = _result(
            assembler={
                "stream": 3, "model": "model/assembler",
                "verdict": "unavailable", "rationale": "x",
            },
            agreement="unanimous",
            degraded=False,
        )
        self.write_result(payload)
        self.assert_fails_closed(needle="verdict")

    def test_top_level_degraded_contradiction_fails(self):
        payload = _result(degraded=False, top_degraded=True)
        self.write_result(payload)
        self.assert_fails_closed(needle="degraded")

    def test_assembler_changed_majority_must_be_bool(self):
        payload = _result()
        payload["harness2"]["assembler_changed_majority"] = "yes"
        self.write_result(payload)
        self.assert_fails_closed(needle="assembler_changed_majority")

    # --- disabled / absent block ------------------------------------------
    def test_missing_harness2_key_is_disabled_not_crash(self):
        payload = {
            "repo": "owner/name", "pr": 9,
            "verdict": "approve", "conclusion": "success",
            "degraded": False,
        }
        self.write_result(payload)
        rc, stdout, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertIn("harness2=disabled/absent", stdout)
        report = self.load_json()
        self.assertIs(report["harness2"]["present"], False)
        self.assertEqual(report["harness2"]["status"], "disabled")
        self.assertIsNone(report["harness2"]["agreement"])
        self.assertIsNone(report["harness2"]["assembler"])
        self.assertEqual(report["harness2"]["candidates"], [])
        summary = report["ai_summary"]
        self.assertIsNone(summary["agreement"])
        self.assertEqual(summary["final_verdict"], "approve")
        self.assertIn("disabled/absent", summary["text"])
        markdown = self.load_markdown()
        self.assertIn("harness2: disabled/absent", markdown)
        self.assertIn("No harness2 block", markdown)
        self.assertIn("No assembler", markdown)

    def test_null_harness2_is_disabled(self):
        payload = {
            "repo": "owner/name", "pr": 9,
            "verdict": "reject", "conclusion": "failure",
            "harness2": None, "degraded": False,
        }
        self.write_result(payload)
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertIs(report["harness2"]["present"], False)
        self.assertEqual(report["harness2"]["status"], "disabled")
        self.assertEqual(report["ai_summary"]["final_verdict"], "reject")

    # --- input file errors ------------------------------------------------
    def test_missing_result_file_fails_closed(self):
        self.result_path = self.base / "does-not-exist.json"
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("missing:", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_broken_json_fails_closed(self):
        self.result_path.write_text("{not json", encoding="utf-8")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("invalid JSON", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_non_object_result_fails_closed(self):
        self.write_result(["not", "an", "object"])
        self.assert_fails_closed(needle="JSON object")

    def test_bad_utf8_fails_closed(self):
        self.result_path.write_bytes(b"\xff\xfe\xfd")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_oversized_result_fails_closed_via_unreadable_path(self):
        self.write_result(_result())
        size = self.result_path.stat().st_size
        with mock.patch.object(mrr, "MAX_INPUT_FILE_BYTES", size - 1):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", stderr)
        self.assertIn("too large", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_result_at_limit_is_byte_identical(self):
        self.write_result(_result())
        size = self.result_path.stat().st_size
        with mock.patch.object(mrr, "MAX_INPUT_FILE_BYTES", size):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertEqual(report["harness2"]["agreement"], "unanimous")

    def test_symlinked_result_is_rejected_not_followed(self):
        real = self.base / "real-result.json"
        real.write_text(json.dumps(_result()), encoding="utf-8")
        self.result_path.symlink_to(real)
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", stderr)
        self.assertIn("symlink", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_stdin_result(self):
        payload = json.dumps(_result())
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(payload)), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = mrr.main(["--result", "-", "--out", str(self.out)])
        self.assertEqual(rc, 0, stderr.getvalue())
        report = self.load_json()
        self.assertEqual(report["source"], "stdin")
        self.assertEqual(report["harness2"]["agreement"], "unanimous")

    # --- output hygiene ---------------------------------------------------
    def test_cli_creates_nested_out_dir(self):
        self.write_result(_result())
        self.out = self.base / "nested" / "deep"
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertTrue((self.out / mrr.JSON_NAME).is_file())
        self.assertTrue((self.out / mrr.MARKDOWN_NAME).is_file())

    def test_failed_markdown_write_leaves_no_partial_json(self):
        self.write_result(_result())
        self.out.mkdir()
        (self.out / mrr.MARKDOWN_NAME).mkdir()
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertFalse((self.out / mrr.JSON_NAME).exists())

    def test_failed_replace_leaves_no_partial_output(self):
        self.write_result(_result())
        self.out.mkdir()
        with mock.patch.object(mrr.os, "replace", side_effect=OSError("boom")):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual([path.name for path in self.out.iterdir()], [])

    def test_secrets_are_redacted(self):
        with mock.patch.dict(os.environ, {"META_REVIEW_TEST_TOKEN": SECRET}):
            payload = _result(
                assembler={
                    "stream": 3, "model": f"model/{SECRET}",
                    "verdict": "approve", "rationale": f"token is {SECRET}",
                },
                repo=f"owner/{SECRET}",
            )
            self.write_result(payload)
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        for name in (mrr.JSON_NAME, mrr.MARKDOWN_NAME):
            text = (self.out / name).read_text(encoding="utf-8")
            with self.subTest(output=name):
                self.assertNotIn(SECRET, text)
                self.assertIn("***", text)

    def test_error_message_is_redacted(self):
        with mock.patch.dict(os.environ, {"META_REVIEW_TEST_TOKEN": SECRET}):
            self.result_path = self.base / f"missing-{SECRET}.json"
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertNotIn(SECRET, stderr)
        self.assertIn("***", stderr)
        self.assertFalse(self.out.exists())

    def test_markdown_escapes_table_pipes(self):
        payload = _result(
            candidates=[
                _candidate(1, "model|with|pipes", "focused|pipe", "approve"),
                _candidate(2, "model/two", "adversarial", "approve"),
            ],
        )
        report = mrr.build_report(payload)
        markdown = mrr.render_markdown(report)
        self.assertIn("model\\|with\\|pipes", markdown)
        self.assertIn("focused\\|pipe", markdown)
        row = next(
            line for line in markdown.splitlines()
            if line.startswith("| 1 | 1 |")
        )
        # 5 колонок таблицы кандидатов: 4 внутренних разделителя " | ".
        self.assertEqual(row.count(" | "), 4)

    def test_vendored_agreement_helpers(self):
        self.assertEqual(mrr.AGREEMENTS, ("unanimous", "majority", "split", "assembler_overrides"))
        self.assertEqual(
            mrr.agreement_from_result({"harness2": {"agreement": " UNANIMOUS "}}),
            "unanimous",
        )
        self.assertEqual(
            mrr.agreement_from_result({"agreement": "assembler_overrides"}),
            "assembler_overrides",
        )
        self.assertIsNone(mrr.agreement_from_result({"harness2": {"agreement": "bogus"}}))
        self.assertIsNone(mrr.agreement_from_result({"harness2": None}))
        self.assertIsNone(mrr.agreement_from_result("not-a-dict"))
        self.assertIsNone(mrr.agreement_from_result({}))

    def test_output_is_byte_stable_across_runs(self):
        self.write_result(_result())
        out1, out2 = self.base / "out1", self.base / "out2"
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = mrr.main(["--result", str(self.result_path), "--out", str(out1)])
            rc2 = mrr.main(["--result", str(self.result_path), "--out", str(out2)])
        self.assertEqual((rc1, rc2), (0, 0))
        for name in (mrr.JSON_NAME, mrr.MARKDOWN_NAME):
            with self.subTest(output=name):
                self.assertEqual(
                    (out1 / name).read_bytes(), (out2 / name).read_bytes()
                )

    def test_no_network_on_cli_path(self):
        self.write_result(_result())
        guard = AssertionError("network used")
        with mock.patch("socket.socket", side_effect=guard), \
                mock.patch("socket.create_connection", side_effect=guard), \
                mock.patch("socket.getaddrinfo", side_effect=guard):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertTrue((self.out / mrr.JSON_NAME).is_file())

    def test_module_source_has_no_eval_exec_or_network(self):
        source = Path(mrr.__file__).read_text(encoding="utf-8")
        for pattern in (
            "eval(",
            "exec(",
            "subprocess",
            "os.system",
            "import socket",
            "urllib",
            "requests",
        ):
            with self.subTest(pattern=pattern):
                self.assertNotIn(pattern, source)


class ShellAudit4MetaReviewTest(unittest.TestCase):
    """shell-audit4 P2: atomic pair, top-level validation, deep JSON, surrogate."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.result_path = self.base / "meta-review-result.json"
        self.out = self.base / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = mrr.main(["--result", str(self.result_path), "--out", str(self.out)])
        return rc, stdout.getvalue(), stderr.getvalue()

    def write_raw(self, text: str) -> None:
        self.result_path.write_text(text, encoding="utf-8")

    # --- P2 atomic pair rollback -------------------------------------------
    def test_failed_second_replace_keeps_old_pair_and_removes_tmp(self):
        self.out.mkdir()
        old_json = b'{"old": "json"}\n'
        old_md = b"# old markdown\n"
        (self.out / mrr.JSON_NAME).write_bytes(old_json)
        (self.out / mrr.MARKDOWN_NAME).write_bytes(old_md)
        self.write_raw(json.dumps(_result()))
        calls = {"n": 0}
        real_replace = os.replace

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("second replace failed")
            return real_replace(src, dst)

        with mock.patch.object(mrr.os, "replace", side_effect=flaky_replace):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual((self.out / mrr.JSON_NAME).read_bytes(), old_json)
        self.assertEqual((self.out / mrr.MARKDOWN_NAME).read_bytes(), old_md)
        names = sorted(path.name for path in self.out.iterdir())
        self.assertEqual(names, sorted([mrr.JSON_NAME, mrr.MARKDOWN_NAME]))

    def test_failed_second_replace_without_old_removes_both(self):
        self.out.mkdir()
        self.write_raw(json.dumps(_result()))
        calls = {"n": 0}
        real_replace = os.replace

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("second replace failed")
            return real_replace(src, dst)

        with mock.patch.object(mrr.os, "replace", side_effect=flaky_replace):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_successful_write_replaces_pair_without_tmp(self):
        self.out.mkdir()
        (self.out / mrr.JSON_NAME).write_text("old", encoding="utf-8")
        self.write_raw(json.dumps(_result()))
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = json.loads((self.out / mrr.JSON_NAME).read_text(encoding="utf-8"))
        self.assertEqual(report["result"]["verdict"], "approve")
        self.assertIn("# Harness² meta-review report", (self.out / mrr.MARKDOWN_NAME).read_text(encoding="utf-8"))
        names = sorted(path.name for path in self.out.iterdir())
        self.assertEqual(names, sorted([mrr.JSON_NAME, mrr.MARKDOWN_NAME]))

    # --- P2 top-level validation -------------------------------------------
    def test_bad_top_level_verdict_conclusion_pr_fail_closed(self):
        cases = [
            ("verdict", "banana"),
            ("verdict", 1),
            ("conclusion", "banana"),
            ("conclusion", 0),
            ("pr", "abc"),
            ("pr", True),
            ("pr", -3),
            ("pr", 1.5),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                payload = _result()
                payload[field] = value
                self.write_raw(json.dumps(payload))
                rc, _, stderr = self.run_cli()
                self.assertEqual(rc, 2)
                self.assertIn(field, stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertFalse(self.out.exists())

    def test_pr_digit_string_is_accepted(self):
        payload = _result()
        payload["pr"] = "42"
        self.write_raw(json.dumps(payload))
        report = mrr.build_report(payload)
        self.assertEqual(report["result"]["pr"], 42)

    # --- P2 deep JSON / lone surrogate -------------------------------------
    def test_deeply_nested_json_is_report_error_not_recursion(self):
        self.write_raw("[" * 200000 + "]" * 200000)
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("meta_review_report:", stderr)
        self.assertIn("invalid JSON", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_deeply_nested_json_via_build_report_parser(self):
        with self.assertRaises(mrr.ReportError):
            mrr._parse_json_text("{\"a\":" * 100000 + "1" + "}" * 100000, "inline")

    def test_lone_surrogate_in_candidate_model_writes_valid_utf8_no_tmp(self):
        payload = _result(
            candidates=[
                _candidate(1, "model/\ud800one", "focused", "approve"),
                _candidate(2, "model/two", "adversarial", "approve"),
            ]
        )
        self.write_raw(json.dumps(payload))
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn("Traceback", stderr)
        for name in (mrr.JSON_NAME, mrr.MARKDOWN_NAME):
            data = (self.out / name).read_bytes()
            with self.subTest(output=name):
                data.decode("utf-8")  # strict: valid UTF-8, no raw surrogate
        names = sorted(path.name for path in self.out.iterdir())
        self.assertEqual(names, sorted([mrr.JSON_NAME, mrr.MARKDOWN_NAME]))
        report = json.loads((self.out / mrr.JSON_NAME).read_text(encoding="utf-8"))
        self.assertIn("\ufffd", report["harness2"]["candidates"][0]["model"])

    def test_oversized_old_report_falls_into_no_baseline_path(self):
        self.out.mkdir()
        old_json = b'{"old": "' + b"x" * 128 + b'"}\n'
        old_md = b"# old markdown " + b"y" * 128 + b"\n"
        (self.out / mrr.JSON_NAME).write_bytes(old_json)
        (self.out / mrr.MARKDOWN_NAME).write_bytes(old_md)
        self.write_raw(json.dumps(_result()))
        calls = {"n": 0}
        real_replace = os.replace

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("second replace failed")
            return real_replace(src, dst)

        with mock.patch.object(mrr, "MAX_REPORT_FILE_BYTES", 32):
            with mock.patch.object(mrr.os, "replace", side_effect=flaky_replace):
                rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertNotIn("Traceback", stderr)
        # Oversize old JSON treated as no baseline: replaced JSON is rolled back
        # (removed), never restored from a prefix; untouched markdown stays as-is.
        self.assertFalse((self.out / mrr.JSON_NAME).exists())
        self.assertEqual((self.out / mrr.MARKDOWN_NAME).read_bytes(), old_md)
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir()), [mrr.MARKDOWN_NAME]
        )
        # Successful write over an oversized old pair still replaces both cleanly.
        (self.out / mrr.JSON_NAME).write_bytes(old_json)
        (self.out / mrr.JSON_NAME).write_bytes(old_json)
        (self.out / mrr.MARKDOWN_NAME).write_bytes(old_md)
        with mock.patch.object(mrr, "MAX_REPORT_FILE_BYTES", 32):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = json.loads(
            (self.out / mrr.JSON_NAME).read_text(encoding="utf-8")
        )
        self.assertEqual(report["result"]["verdict"], "approve")

    def test_symlinked_old_report_is_not_followed(self):
        self.out.mkdir()
        outside = self.base / "outside-report.json"
        outside.write_bytes(b'{"outside": true}\n')
        (self.out / mrr.JSON_NAME).symlink_to(outside)
        self.write_raw(json.dumps(_result()))
        calls = {"n": 0}
        real_replace = os.replace

        def flaky_replace(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("second replace failed")
            return real_replace(src, dst)

        with mock.patch.object(mrr.os, "replace", side_effect=flaky_replace):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        # Symlink target never read/restored; rollback removes the replaced link.
        self.assertEqual(outside.read_bytes(), b'{"outside": true}\n')
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), [])

    def test_unwritable_second_file_failure_removes_tmp(self):
        self.out.mkdir()
        # markdown path is a directory -> os.replace(tmp, dir) fails on 2nd replace
        (self.out / mrr.MARKDOWN_NAME).mkdir()
        self.write_raw(json.dumps(_result()))
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        names = sorted(path.name for path in self.out.iterdir())
        self.assertEqual(names, [mrr.MARKDOWN_NAME])
        self.assertFalse((self.out / mrr.JSON_NAME).exists())


if __name__ == "__main__":
    unittest.main()
