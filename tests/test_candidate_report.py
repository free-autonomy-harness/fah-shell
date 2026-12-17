"""candidate_report: отчёт по двум кандидатам Harness² (slice 1)."""
from __future__ import annotations

import contextlib
import hashlib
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

from scripts import candidate_report as cr  # noqa: E402

SECRET = "cand-secret-value-0123456789"


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")
    return path


def _candidate(
    root: Path,
    name: str,
    *,
    model: str | None = None,
    strategy: str | None = None,
    verdict: str = "pass",
    attempts: int = 0,
    patch: str | None = None,
) -> Path:
    meta = {
        "model": model if model is not None else f"model-{name.lower()}",
        "strategy": strategy if strategy is not None else f"strategy-{name.lower()}",
        "verify": {"verdict": verdict, "attempts": attempts},
    }
    _write(root / name / "meta.json", json.dumps(meta))
    _write(
        root / name / "patch.diff",
        patch if patch is not None else f"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+{name}\n",
    )
    return root / name


def _assembler(
    root: Path,
    *,
    decision: str | None = "A",
    rationale: str | None = "because reasons",
    patch: str | None = None,
) -> Path:
    text = ""
    if decision is not None:
        text += f"DECISION: {decision}\n"
    if rationale:
        text += rationale + "\n"
    _write(root / "assembler" / "decision.md", text)
    if patch is not None:
        _write(root / "assembler" / "patch.diff", patch)
    return root / "assembler"


class CandidateReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.out = self.base / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- helpers ---------------------------------------------------------
    def run_cli(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cr.main(["--run-dir", str(self.run_dir), "--out", str(self.out)])
        return rc, stdout.getvalue(), stderr.getvalue()

    def report(self) -> dict:
        return cr.build_report(self.run_dir)

    def load_json(self) -> dict:
        path = self.out / "candidate_report.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def load_markdown(self) -> str:
        return (self.out / "candidate_report.md").read_text(encoding="utf-8")

    def assert_fails_closed(self) -> None:
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("candidate_report:", stderr)
        self.assertFalse(self.out.exists(), "no output may be written on failure")

    def fresh_run_dir(self) -> Path:
        if self.run_dir.exists():
            for path in sorted(self.run_dir.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
        self.run_dir.mkdir(exist_ok=True)
        return self.run_dir

    # --- happy path / fallback ranking -----------------------------------
    def test_happy_path_fallback_writes_outputs(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "B", verdict="fail", attempts=2)
        rc, stdout, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertIn("decision=A", stdout)
        self.assertTrue((self.out / "candidate_report.json").is_file())
        self.assertTrue((self.out / "candidate_report.md").is_file())

        report = self.load_json()
        self.assertEqual(report["schema"], cr.SCHEMA)
        self.assertEqual(report["decision"], "A")
        self.assertEqual(report["decision_source"], "fallback")
        self.assertEqual(report["fallback_decision"], "A")
        self.assertEqual([row["name"] for row in report["ranking"]], ["A", "B"])
        self.assertEqual(report["final_patch"]["source"], "A")

        markdown = self.load_markdown()
        self.assertIn("| Rank | Name | Model | Strategy |", markdown)
        self.assertIn("| 1 | A |", markdown)
        self.assertIn("Fallback decision: **A**", markdown)

    def test_ranking_prefers_pass_over_fail(self):
        _candidate(self.run_dir, "A", verdict="fail", attempts=0, patch="x")
        _candidate(self.run_dir, "B", verdict="pass", attempts=9, patch="y" * 500)
        ranking = self.report()["ranking"]
        self.assertEqual([row["name"] for row in ranking], ["B", "A"])

    def test_ranking_attempts_ascending(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=3)
        _candidate(self.run_dir, "B", verdict="pass", attempts=1)
        ranking = self.report()["ranking"]
        self.assertEqual([row["name"] for row in ranking], ["B", "A"])

    def test_ranking_patch_size_ascending(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=0, patch="x" * 100)
        _candidate(self.run_dir, "B", verdict="pass", attempts=0, patch="y")
        ranking = self.report()["ranking"]
        self.assertEqual([row["name"] for row in ranking], ["B", "A"])

    def test_ranking_name_tiebreak(self):
        same_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
        _candidate(self.run_dir, "A", verdict="pass", attempts=0, patch=same_patch)
        _candidate(self.run_dir, "B", verdict="pass", attempts=0, patch=same_patch)
        ranking = self.report()["ranking"]
        self.assertEqual([row["name"] for row in ranking], ["A", "B"])

    # --- assembler DECISION ----------------------------------------------
    def test_assembler_decision_is_kept_verbatim(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="A", rationale="A is simpler")
        report = self.report()
        self.assertEqual(report["decision"], "A")
        self.assertEqual(report["decision_source"], "assembler")
        self.assertIsNone(report["fallback_decision"])
        assembler = report["assembler"]
        self.assertTrue(assembler["valid"])
        self.assertEqual(assembler["decision"], "A")
        self.assertEqual(assembler["decision_raw"], "DECISION: A")
        self.assertEqual(assembler["rationale"], "A is simpler")
        self.assertEqual(report["final_patch"]["source"], "A")

    def test_assembler_merged_uses_assembler_patch(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        final_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+merged\n"
        _assembler(self.run_dir, decision="MERGED", patch=final_patch)
        report = self.report()
        self.assertEqual(report["decision"], "MERGED")
        self.assertEqual(report["decision_source"], "assembler")
        self.assertEqual(report["assembler"]["decision_raw"], "DECISION: MERGED")
        self.assertEqual(report["final_patch"]["source"], "assembler")
        self.assertEqual(
            report["final_patch"]["sha256"],
            hashlib.sha256(final_patch.encode("utf-8")).hexdigest(),
        )

    def test_assembler_rewritten_without_patch_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="REWRITTEN")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertEqual(report["fallback_decision"], report["ranking"][0]["name"])
        self.assertFalse(report["assembler"]["valid"])
        self.assertTrue(report["assembler"]["notes"])

    def test_assembler_merged_with_whitespace_patch_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="MERGED", patch=" \n\t\n")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertFalse(report["assembler"]["valid"])

    def test_assembler_ab_decision_with_patch_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="A", patch="unexpected patch\n")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertFalse(report["assembler"]["valid"])
        self.assertTrue(
            any("must be empty" in note for note in report["assembler"]["notes"])
        )

    def test_invalid_decision_token_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="MAYBE")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision"])

    def test_missing_decision_line_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision=None, rationale="just rationale")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision_raw"])

    def test_conflicting_decisions_fall_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "assembler" / "decision.md",
            "DECISION: A\nDECISION: B\n",
        )
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision"])

    def test_assembler_patch_without_decision_falls_back(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "assembler" / "patch.diff", "orphan patch\n")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertFalse(report["assembler"]["valid"])

    def test_decision_is_data_not_instruction(self):
        # A DECISION line inside a candidate patch must not steer the report.
        _candidate(self.run_dir, "A", patch="--- a/f\n+++ b/f\n+DECISION: B\n")
        _candidate(self.run_dir, "B")
        self.assertEqual(self.report()["decision"], "A")
        # ...and the same for the assembler's own final patch.
        _assembler(self.run_dir, decision="MERGED", patch="+DECISION: A\n")
        report = self.report()
        self.assertEqual(report["decision"], "MERGED")
        self.assertEqual(report["final_patch"]["source"], "assembler")

    def test_assembler_dir_is_not_a_candidate(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="B")
        report = self.report()
        self.assertEqual([c["name"] for c in report["candidates"]], ["A", "B"])

    # --- fail closed -------------------------------------------------------
    def test_zero_candidates(self):
        self.assert_fails_closed()

    def test_one_candidate(self):
        _candidate(self.run_dir, "A")
        self.assert_fails_closed()

    def test_three_candidates(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _candidate(self.run_dir, "C")
        self.assert_fails_closed()

    def test_same_model(self):
        _candidate(self.run_dir, "A", model="same-model")
        _candidate(self.run_dir, "B", model="same-model")
        self.assert_fails_closed()

    def test_same_strategy(self):
        _candidate(self.run_dir, "A", strategy="same-strategy")
        _candidate(self.run_dir, "B", strategy="same-strategy")
        self.assert_fails_closed()

    def test_empty_patch(self):
        _candidate(self.run_dir, "A", patch="")
        _candidate(self.run_dir, "B")
        self.assert_fails_closed()

    def test_whitespace_only_patch(self):
        _candidate(self.run_dir, "A", patch=" \n\t\n")
        _candidate(self.run_dir, "B")
        self.assert_fails_closed()

    def test_missing_meta(self):
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        self.assert_fails_closed()

    def test_missing_patch(self):
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "A" / "meta.json", json.dumps(
            {"model": "m-a", "strategy": "s-a",
             "verify": {"verdict": "pass", "attempts": 0}}
        ))
        self.assert_fails_closed()

    def test_invalid_meta_json(self):
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "A" / "meta.json", "{not json")
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        self.assert_fails_closed()

    def test_meta_not_an_object(self):
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "A" / "meta.json", json.dumps(["not", "an", "object"]))
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        self.assert_fails_closed()

    def test_invalid_verify_fields(self):
        for verdict, attempts in (("maybe", 0), ("pass", -1), ("pass", "2"), ("pass", True)):
            with self.subTest(verdict=verdict, attempts=attempts):
                self.fresh_run_dir()
                _candidate(self.run_dir, "A", verdict=verdict, attempts=attempts)
                _candidate(self.run_dir, "B")
                self.assert_fails_closed()

    def test_candidate_names_must_be_ab(self):
        _candidate(self.run_dir, "X")
        _candidate(self.run_dir, "Y")
        self.assert_fails_closed()

    def test_missing_run_dir(self):
        self.run_dir = self.base / "does-not-exist"
        self.assert_fails_closed()

    # --- hygiene -----------------------------------------------------------
    def test_secrets_are_redacted(self):
        with mock.patch.dict(os.environ, {"CANDIDATE_TEST_TOKEN": SECRET}):
            _candidate(self.run_dir, "A", model=f"model-a-{SECRET}")
            _candidate(self.run_dir, "B")
            _assembler(self.run_dir, decision="A", rationale=f"token is {SECRET}")
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        payload = (self.out / "candidate_report.json").read_text(encoding="utf-8")
        markdown = (self.out / "candidate_report.md").read_text(encoding="utf-8")
        for text in (payload, markdown):
            self.assertNotIn(SECRET, text)
            self.assertIn("***", text)

    def test_patches_are_not_executed_or_embedded(self):
        marker = self.base / "pwned"
        patch = (
            "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n"
            f"+$(touch {marker})\n+UNIQUE_PATCH_MARKER\n"
        )
        _candidate(self.run_dir, "A", patch=patch)
        _candidate(self.run_dir, "B")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertFalse(marker.exists())
        payload = (self.out / "candidate_report.json").read_text(encoding="utf-8")
        self.assertNotIn("UNIQUE_PATCH_MARKER", payload)

    def test_no_network(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        with mock.patch("socket.socket", side_effect=AssertionError("network used")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("network used")):
            report = self.report()
        self.assertEqual(report["decision"], "A")

    def test_markdown_escapes_table_pipes(self):
        _candidate(self.run_dir, "A", model="model|with|pipes")
        _candidate(self.run_dir, "B")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        markdown = self.load_markdown()
        self.assertIn("model\\|with\\|pipes", markdown)
        row = next(line for line in markdown.splitlines() if line.startswith("| 1 | A |"))
        self.assertEqual(row.count(" | "), 7)

    def test_cli_creates_nested_out_dir(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        self.out = self.base / "nested" / "deep"
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertTrue((self.out / "candidate_report.json").is_file())
        self.assertTrue((self.out / "candidate_report.md").is_file())

    def test_failed_markdown_write_leaves_no_partial_json(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        self.out.mkdir()
        (self.out / "candidate_report.md").mkdir()  # makes write_text fail
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertFalse((self.out / "candidate_report.json").exists())


if __name__ == "__main__":
    unittest.main()
