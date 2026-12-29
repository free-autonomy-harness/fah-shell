"""candidate_report: отчёт по двум кандидатам и assembler'у Harness²."""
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
    model: str | None = None,
    strategy: str | None = None,
) -> Path:
    text = ""
    if decision is not None:
        text += f"DECISION: {decision}\n"
    if rationale:
        text += rationale + "\n"
    _write(root / "assembler" / "decision.md", text)
    if patch is not None:
        _write(root / "assembler" / "patch.diff", patch)
    if model is not None or strategy is not None:
        meta = {}
        if model is not None:
            meta["model"] = model
        if strategy is not None:
            meta["strategy"] = strategy
        _write(root / "assembler" / "meta.json", json.dumps(meta))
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
        self.assertNotIn("Traceback", stderr)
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

    def test_full_tie_ranking_is_deterministic(self):
        # All four sort keys except the name are equal: the name decides and
        # the input order must not matter.
        candidates = [
            {
                "name": "B",
                "verify": {"verdict": "pass", "attempts": 1},
                "patch": {"bytes": 7},
            },
            {
                "name": "A",
                "verify": {"verdict": "pass", "attempts": 1},
                "patch": {"bytes": 7},
            },
        ]
        first = cr.rank_candidates(candidates)
        second = cr.rank_candidates(list(reversed(candidates)))
        self.assertEqual(first, second)
        self.assertEqual([row["name"] for row in first], ["A", "B"])

    # --- assembler DECISION ----------------------------------------------
    def test_assembler_own_version_is_kept_verbatim(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(
            self.run_dir,
            decision="own_version",
            patch="--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n",
            rationale="own improved version",
        )
        report = self.report()
        self.assertEqual(report["decision"], "own_version")
        self.assertEqual(report["decision_source"], "assembler")
        self.assertIsNone(report["fallback_decision"])
        assembler = report["assembler"]
        self.assertTrue(assembler["valid"])
        self.assertEqual(assembler["decision"], "own_version")
        self.assertEqual(assembler["decision_raw"], "DECISION: own_version")
        self.assertEqual(assembler["rationale"], "own improved version")
        self.assertEqual(report["final_patch"]["source"], "assembler")

    def test_assembler_own_version_requires_patch(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertEqual(report["fallback_decision"], report["ranking"][0]["name"])
        self.assertFalse(report["assembler"]["valid"])
        self.assertTrue(
            any(
                "requires a non-empty assembler patch" in note
                for note in report["assembler"]["notes"]
            )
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
        _assembler(self.run_dir, decision="own_version", patch="+DECISION: B\n")
        report = self.report()
        self.assertEqual(report["decision"], "own_version")
        self.assertEqual(report["final_patch"]["source"], "assembler")

    def test_assembler_dir_is_not_a_candidate(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version", patch="+own\n", model="asm-model")
        report = self.report()
        self.assertEqual([c["name"] for c in report["candidates"]], ["A", "B"])

    def test_decision_regex_is_line_anchored(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "assembler" / "decision.md",
            "The assembler would say DECISION: B but this is prose.\n",
        )
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision_raw"])

    def test_decision_with_trailing_punctuation_is_unsupported(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="A.")
        report = self.report()
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision"])
        self.assertEqual(
            report["fallback_decision"], report["ranking"][0]["name"]
        )
        self.assertTrue(
            any(
                "unsupported DECISION" in note
                for note in report["assembler"]["notes"]
            )
        )

    def test_decision_payload_is_not_executed(self):
        marker = self.base / "pwned"
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        payload = f"__import__('pathlib').Path('{marker}').write_text('x')"
        _assembler(self.run_dir, decision=payload)
        report = self.report()
        self.assertFalse(marker.exists())
        self.assertEqual(report["decision_source"], "fallback")
        self.assertIsNone(report["assembler"]["decision"])

    def test_rationale_excludes_decision_lines(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "assembler" / "decision.md",
            "reason one\nDECISION: A\nreason two\n",
        )
        assembler = self.report()["assembler"]
        self.assertEqual(assembler["rationale"], "reason one\nreason two")
        self.assertEqual(assembler["decision_raw"], "DECISION: A")

    def test_invalid_decision_reports_fallback_in_both_outputs(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="NOPE")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertEqual(
            report["fallback_decision"], report["ranking"][0]["name"]
        )
        self.assertIn("Fallback decision:", self.load_markdown())

    def test_patch_only_assembler_has_no_misleading_decision_note(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "assembler" / "patch.diff", "orphan patch\n")
        assembler = self.report()["assembler"]
        self.assertFalse(assembler["valid"])
        self.assertFalse(
            any("no DECISION line" in note for note in assembler["notes"])
        )

    # --- assembler provenance (model/strategy) ----------------------------
    def test_assembler_meta_is_reported(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(
            self.run_dir,
            decision="own_version",
            patch="--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n",
            model="assembler-model",
            strategy="assemble",
        )
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertEqual(report["assembler"]["model"], "assembler-model")
        self.assertEqual(report["assembler"]["strategy"], "assemble")
        markdown = self.load_markdown()
        self.assertIn("assembler-model", markdown)
        self.assertIn("assemble", markdown)

    def test_assembler_meta_without_decision_is_present_but_invalid(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision=None, rationale=None, model="asm-model")
        report = self.report()
        self.assertTrue(report["assembler"]["present"])
        self.assertFalse(report["assembler"]["valid"])
        self.assertEqual(report["assembler"]["model"], "asm-model")
        self.assertIsNone(report["assembler"]["strategy"])
        self.assertEqual(report["decision_source"], "fallback")

    def test_assembler_model_must_differ_from_candidates(self):
        for other in ("A", "B"):
            with self.subTest(candidate=other):
                self.fresh_run_dir()
                _candidate(self.run_dir, "A")
                _candidate(self.run_dir, "B")
                _assembler(self.run_dir, model=f"model-{other.lower()}")
                self.assert_fails_closed()

    def test_assembler_model_whitespace_collision_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, model="  model-a \t")
        self.assert_fails_closed()

    def test_assembler_meta_invalid_json_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir)
        _write(self.run_dir / "assembler" / "meta.json", "{not json")
        self.assert_fails_closed()

    def test_assembler_meta_not_object_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir)
        _write(self.run_dir / "assembler" / "meta.json", json.dumps(["x"]))
        self.assert_fails_closed()

    def test_assembler_meta_bad_model_fails_closed(self):
        for meta in ({}, {"model": ""}, {"model": "  "}, {"model": 5}, {"model": None}):
            with self.subTest(meta=meta):
                self.fresh_run_dir()
                _candidate(self.run_dir, "A")
                _candidate(self.run_dir, "B")
                _assembler(self.run_dir)
                _write(
                    self.run_dir / "assembler" / "meta.json", json.dumps(meta)
                )
                self.assert_fails_closed()

    def test_assembler_meta_bad_strategy_fails_closed(self):
        for strategy in ("", "  ", 3, ["s"]):
            with self.subTest(strategy=strategy):
                self.fresh_run_dir()
                _candidate(self.run_dir, "A")
                _candidate(self.run_dir, "B")
                _assembler(self.run_dir)
                _write(
                    self.run_dir / "assembler" / "meta.json",
                    json.dumps({"model": "asm-model", "strategy": strategy}),
                )
                self.assert_fails_closed()

    def test_assembler_meta_secrets_are_redacted(self):
        with mock.patch.dict(os.environ, {"ASSEMBLER_TEST_TOKEN": SECRET}):
            _candidate(self.run_dir, "A")
            _candidate(self.run_dir, "B")
            _assembler(
                self.run_dir,
                model=f"asm-{SECRET}",
                strategy=f"strategy-{SECRET}",
            )
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        for name in ("candidate_report.json", "candidate_report.md"):
            text = (self.out / name).read_text(encoding="utf-8")
            with self.subTest(output=name):
                self.assertNotIn(SECRET, text)
                self.assertIn("***", text)

    def test_report_is_independent_of_creation_order(self):
        other = self.base / "run-reversed"
        other.mkdir()
        final_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n"
        _assembler(
            other, decision="own_version", patch=final_patch, model="asm-model"
        )
        _candidate(other, "B", verdict="fail", attempts=2)
        _candidate(other, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "B", verdict="fail", attempts=2)
        _assembler(
            self.run_dir, decision="own_version", patch=final_patch, model="asm-model"
        )
        first, second = self.report(), cr.build_report(other)
        first.pop("run_dir")
        second.pop("run_dir")
        self.assertEqual(first, second)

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

    def test_third_dir_with_only_meta_is_a_candidate(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "C" / "meta.json",
            json.dumps(
                {"model": "m-c", "strategy": "s-c",
                 "verify": {"verdict": "pass", "attempts": 0}}
            ),
        )
        self.assert_fails_closed()

    def test_third_dir_with_only_patch_is_a_candidate(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "C" / "patch.diff", "+x\n")
        self.assert_fails_closed()

    def test_unrelated_directory_is_ignored(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "notes" / "readme.txt", "hi")
        report = self.report()
        self.assertEqual([c["name"] for c in report["candidates"]], ["A", "B"])

    def test_same_model_after_whitespace_strip(self):
        _candidate(self.run_dir, "A", model="same-model")
        _candidate(self.run_dir, "B", model="  same-model \t")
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

    def test_meta_wrong_types_fail_closed_with_message(self):
        cases = [
            ("model", {"model": 123}),
            ("model", {"model": ""}),
            ("strategy", {"strategy": None}),
            ("strategy", {"strategy": ["s"]}),
            ("verify", {"verify": "pass"}),
            ("verify", {"verify": None}),
            ("verdict", {"verify": {"verdict": 1, "attempts": 0}}),
            ("attempts", {"verify": {"verdict": "pass", "attempts": 1.5}}),
        ]
        for field, override in cases:
            with self.subTest(field=field, override=override):
                self.fresh_run_dir()
                meta = {
                    "model": "m-a",
                    "strategy": "s-a",
                    "verify": {"verdict": "pass", "attempts": 0},
                }
                meta.update(override)
                _candidate(self.run_dir, "A")
                _write(self.run_dir / "A" / "meta.json", json.dumps(meta))
                _candidate(self.run_dir, "B")
                rc, _, stderr = self.run_cli()
                self.assertEqual(rc, 2)
                self.assertIn(field, stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertFalse(self.out.exists())

    def test_meta_json_directory_fails_closed(self):
        _candidate(self.run_dir, "B")
        (self.run_dir / "A" / "meta.json").mkdir(parents=True)
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        self.assert_fails_closed()

    def test_patch_directory_fails_closed(self):
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "A" / "meta.json",
            json.dumps(
                {"model": "m-a", "strategy": "s-a",
                 "verify": {"verdict": "pass", "attempts": 0}}
            ),
        )
        (self.run_dir / "A" / "patch.diff").mkdir(parents=True)
        self.assert_fails_closed()

    def test_symlink_assembler_decision_is_not_read(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        outside = self.base / "outside.txt"
        outside.write_text("DECISION: A\nSECRET-OUTSIDE-CONTENT\n", encoding="utf-8")
        assembler = self.run_dir / "assembler"
        assembler.mkdir(parents=True)
        (assembler / "decision.md").symlink_to(outside)
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unsafe path", stderr)
        self.assertNotIn("SECRET-OUTSIDE-CONTENT", stderr)
        self.assertFalse(self.out.exists())

    def test_symlink_assembler_decision_rejected_even_if_parseable(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        outside = self.base / "external_decision.md"
        outside.write_text("DECISION: B\nrationale from outside\n", encoding="utf-8")
        assembler = self.run_dir / "assembler"
        assembler.mkdir(parents=True)
        (assembler / "decision.md").symlink_to(outside)
        with self.assertRaises(cr.ReportError):
            cr.build_report(self.run_dir)
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unsafe path", stderr)
        self.assertNotIn("rationale from outside", stderr)
        self.assertFalse(self.out.exists())

    def test_symlink_candidate_meta_fails_closed(self):
        _candidate(self.run_dir, "B")
        outside = self.base / "outside_meta.json"
        outside.write_text(json.dumps({
            "model": "model-a", "strategy": "strategy-a",
            "verify": {"verdict": "pass", "attempts": 0},
        }), encoding="utf-8")
        (self.run_dir / "A" / "meta.json").parent.mkdir(parents=True)
        (self.run_dir / "A" / "meta.json").symlink_to(outside)
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        self.assert_fails_closed()
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("unsafe path", stderr)

    def test_symlink_candidate_patch_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        outside = self.base / "outside_patch.diff"
        outside.write_text("+outside\n", encoding="utf-8")
        (self.run_dir / "A" / "patch.diff").unlink()
        (self.run_dir / "A" / "patch.diff").symlink_to(outside)
        self.assert_fails_closed()

    def test_symlink_assembler_patch_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        outside = self.base / "outside_assembler_patch.diff"
        outside.write_text("+outside\n", encoding="utf-8")
        assembler = self.run_dir / "assembler"
        assembler.mkdir(parents=True)
        _write(assembler / "decision.md", "DECISION: MERGED\nrationale\n")
        (assembler / "patch.diff").symlink_to(outside)
        self.assert_fails_closed()

    def test_internal_symlink_rejected(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        internal = self.run_dir / "A" / "real_meta.json"
        internal.write_text(json.dumps({
            "model": "model-a", "strategy": "strategy-a",
            "verify": {"verdict": "pass", "attempts": 0},
        }), encoding="utf-8")
        (self.run_dir / "A" / "meta.json").unlink()
        (self.run_dir / "A" / "meta.json").symlink_to(internal)
        self.assert_fails_closed()

    def test_symlink_parent_dir_rejected(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        outside_dir = self.base / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "meta.json").write_text(json.dumps({
            "model": "model-b", "strategy": "strategy-b",
            "verify": {"verdict": "pass", "attempts": 0},
        }), encoding="utf-8")
        (outside_dir / "patch.diff").write_text("+x\n", encoding="utf-8")
        import shutil
        shutil.rmtree(self.run_dir / "B")
        (self.run_dir / "B").symlink_to(outside_dir)
        self.assert_fails_closed()

    def test_normal_files_still_read(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="A", model="asm-model")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        report = self.load_json()
        self.assertEqual(report["decision"], "A")
        self.assertEqual(report["assembler"]["model"], "asm-model")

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

    def test_run_dir_is_a_file(self):
        self.run_dir = self.base / "not-a-dir"
        self.run_dir.write_text("x", encoding="utf-8")
        self.assert_fails_closed()

    # --- hygiene -----------------------------------------------------------
    def test_secrets_are_redacted(self):
        with mock.patch.dict(os.environ, {"CANDIDATE_TEST_TOKEN": SECRET}):
            _candidate(self.run_dir, "A", model=f"model-a-{SECRET}")
            _candidate(self.run_dir, "B")
            _assembler(
                self.run_dir,
                decision="own_version",
                patch="--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n",
                rationale=f"token is {SECRET}",
            )
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        payload = (self.out / "candidate_report.json").read_text(encoding="utf-8")
        markdown = (self.out / "candidate_report.md").read_text(encoding="utf-8")
        for text in (payload, markdown):
            self.assertNotIn(SECRET, text)
            self.assertIn("***", text)

    def test_credential_shaped_secrets_redacted_in_both_outputs(self):
        github_token = "ghp_" + "a1" * 15
        bearer_value = "abcdefghijklmnop12345"
        query_value = "topsecretqueryvalue"
        _candidate(self.run_dir, "A", model=f"model-{github_token}")
        _candidate(self.run_dir, "B")
        _assembler(
            self.run_dir,
            decision="own_version",
            patch="--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n",
            rationale=(
                f"Bearer {bearer_value} and "
                f"https://example.test/cb?token={query_value}"
            ),
        )
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        for name in ("candidate_report.json", "candidate_report.md"):
            text = (self.out / name).read_text(encoding="utf-8")
            with self.subTest(output=name):
                self.assertNotIn(github_token, text)
                self.assertNotIn(bearer_value, text)
                self.assertNotIn(query_value, text)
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

    def test_no_network_on_cli_path(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        with mock.patch("socket.socket", side_effect=AssertionError("network used")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("network used")), \
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("network used")):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertTrue((self.out / "candidate_report.json").is_file())

    def test_module_source_has_no_eval_exec_or_network(self):
        source = Path(cr.__file__).read_text(encoding="utf-8")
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

    def test_output_is_byte_stable_across_runs(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=1)
        _candidate(self.run_dir, "B", verdict="fail", attempts=0)
        final_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n"
        _assembler(
            self.run_dir,
            decision="own_version",
            patch=final_patch,
            model="asm-model",
            strategy="assemble",
        )
        out1, out2 = self.base / "out1", self.base / "out2"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cr.main(["--run-dir", str(self.run_dir), "--out", str(out1)]), 0)
            self.assertEqual(cr.main(["--run-dir", str(self.run_dir), "--out", str(out2)]), 0)
        for name in ("candidate_report.json", "candidate_report.md"):
            with self.subTest(output=name):
                self.assertEqual(
                    (out1 / name).read_bytes(), (out2 / name).read_bytes()
                )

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
        (self.out / "candidate_report.md").mkdir()  # makes the markdown move fail
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertFalse((self.out / "candidate_report.json").exists())

    def test_failed_replace_leaves_no_partial_output(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        self.out.mkdir()
        with mock.patch.object(cr.os, "replace", side_effect=OSError("boom")):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertEqual([path.name for path in self.out.iterdir()], [])

    def test_out_path_is_a_file(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.write_text("not a directory", encoding="utf-8")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("cannot write output", stderr)
        self.assertNotIn("Traceback", stderr)


    # --- error-path / surrogate hardening (P3 №6) ------------------------
    def test_huge_int_in_meta_fails_closed_without_traceback(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        huge = "9" * 5000
        (self.run_dir / "A" / "meta.json").write_text(
            '{"model": "m", "strategy": "s", "verify": {"verdict": "pass"}, "n": '
            + huge
            + "}",
            encoding="utf-8",
        )
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("candidate_report:", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists())

    def test_lone_surrogate_in_meta_is_sanitized_not_crashing(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _write(
            self.run_dir / "A" / "meta.json",
            '{"model": "m\\ud800x", "strategy": "s\\udfff", "verify": {"verdict": "pass", "attempts": 0}}',
        )
        rc, stdout, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertIn("decision=", stdout)
        report = self.load_json()
        row = next(r for r in report["candidates"] if r["name"] == "A")
        self.assertEqual(row["model"], "m\ufffdx")
        self.assertEqual(row["strategy"], "s\ufffd")
        markdown = self.load_markdown()
        self.assertNotIn("\ud800", markdown)
        self.assertIn("\ufffd", markdown)

    def test_surrogateescape_out_path_does_not_crash_print(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        bad = self.base / ("out\udcff")
        with mock.patch.object(
            cr, "write_outputs", return_value=(bad / "j.json", bad / "m.md")
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = cr.main(["--run-dir", str(self.run_dir), "--out", str(self.out)])
        self.assertEqual(rc, 0, stderr.getvalue())
        captured = stdout.getvalue()
        self.assertIn("decision=", captured)
        self.assertIn("\ufffd", captured)


class CandidateReportBoundsTest(unittest.TestCase):
    """Bounded fail-closed reads for untrusted run-directory inputs."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.out = self.base / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cr.main(["--run-dir", str(self.run_dir), "--out", str(self.out)])
        return rc, stdout.getvalue(), stderr.getvalue()

    def assert_clean_exit_2(self, needle: str) -> str:
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 2, stderr)
        self.assertIn("candidate_report:", stderr)
        self.assertIn(needle, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertFalse(self.out.exists(), "no output may be written on failure")
        return stderr

    # --- meta.json -------------------------------------------------------
    def test_oversized_meta_fails_closed_without_truncation(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        meta = {
            "model": "model-a",
            "strategy": "strategy-a",
            "verify": {"verdict": "pass", "attempts": 0},
            "pad": "x" * 2000,
        }
        _write(self.run_dir / "A" / "meta.json", json.dumps(meta))
        with mock.patch.object(cr, "MAX_JSON_FILE_BYTES", 512):
            stderr = self.assert_clean_exit_2("exceeds 512 bytes")
        self.assertIn("unreadable", stderr)
        self.assertIn("meta.json", stderr)

    def test_meta_at_cap_is_accepted(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        meta_path = self.run_dir / "A" / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["pad"] = "x" * 100
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        size = meta_path.stat().st_size
        with mock.patch.object(cr, "MAX_JSON_FILE_BYTES", size):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertTrue((self.out / "candidate_report.json").is_file())

    def test_oversized_assembler_meta_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version", patch="+own\n")
        _write(
            self.run_dir / "assembler" / "meta.json",
            json.dumps({"model": "asm-model", "pad": "x" * 2000}),
        )
        with mock.patch.object(cr, "MAX_JSON_FILE_BYTES", 512):
            self.assert_clean_exit_2("exceeds 512 bytes")

    def test_deeply_nested_meta_fails_closed_without_traceback(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        # 10000 levels exceed the json parser recursion limit.
        _write(self.run_dir / "A" / "meta.json", "[" * 10000 + "]" * 10000)
        self.assert_clean_exit_2("unreadable")

    def test_meta_over_depth_guard_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        # Root object is depth 1 and the leaf scalar adds one more, so
        # MAX_JSON_DEPTH - 1 nested dicts put the leaf at MAX_JSON_DEPTH + 1.
        nested: object = 1
        for _ in range(cr.MAX_JSON_DEPTH - 1):
            nested = {"n": nested}
        _write(
            self.run_dir / "A" / "meta.json",
            '{"model": "m", "strategy": "s", '
            '"verify": {"verdict": "pass", "attempts": 0}, '
            f'"extra": {json.dumps(nested)}}}',
        )
        self.assert_clean_exit_2(f"nested deeper than {cr.MAX_JSON_DEPTH}")

    def test_meta_at_depth_guard_is_accepted(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        # Leaf at exactly MAX_JSON_DEPTH: accepted, report unchanged.
        nested: object = 1
        for _ in range(cr.MAX_JSON_DEPTH - 2):
            nested = {"n": nested}
        _write(
            self.run_dir / "A" / "meta.json",
            '{"model": "m", "strategy": "s", '
            '"verify": {"verdict": "pass", "attempts": 0}, '
            f'"extra": {json.dumps(nested)}}}',
        )
        report = cr.build_report(self.run_dir)
        self.assertEqual(report["decision"], "A")

    def test_invalid_utf8_meta_fails_closed(self):
        _candidate(self.run_dir, "B")
        _write(self.run_dir / "A" / "patch.diff", "+x\n")
        (self.run_dir / "A" / "meta.json").write_bytes(
            b'{"model": "\xff", "strategy": "s", '
            b'"verify": {"verdict": "pass", "attempts": 0}}'
        )
        self.assert_clean_exit_2("unreadable")

    def test_invalid_utf8_assembler_meta_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version", patch="+own\n")
        (self.run_dir / "assembler" / "meta.json").write_bytes(
            b'{"model": "asm-\xff"}'
        )
        self.assert_clean_exit_2("unreadable")

    # --- decision.md -----------------------------------------------------
    def test_oversized_decision_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(
            self.run_dir,
            decision="own_version",
            rationale="r" * 2000,
            patch="+own\n",
        )
        with mock.patch.object(cr, "MAX_TEXT_FILE_BYTES", 512):
            stderr = self.assert_clean_exit_2("exceeds 512 bytes")
        self.assertIn("decision.md", stderr)

    def test_invalid_utf8_decision_fails_closed(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version", patch="+own\n")
        (self.run_dir / "assembler" / "decision.md").write_bytes(
            b"DECISION: own_version\nrationale \xff\n"
        )
        stderr = self.assert_clean_exit_2("unreadable")
        self.assertIn("decision.md", stderr)

    def test_decision_at_cap_is_accepted(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="own_version", patch="+own\n")
        decision = self.run_dir / "assembler" / "decision.md"
        decision.write_text("DECISION: own_version\nrationale\n", encoding="utf-8")
        size = decision.stat().st_size
        with mock.patch.object(cr, "MAX_TEXT_FILE_BYTES", size):
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            json.loads((self.out / "candidate_report.json").read_text(encoding="utf-8"))[
                "decision"
            ],
            "own_version",
        )

    # --- patch.diff ------------------------------------------------------
    def test_oversized_candidate_patch_fails_closed(self):
        _candidate(self.run_dir, "A", patch="+a\n" * 400)
        _candidate(self.run_dir, "B")
        with mock.patch.object(cr, "MAX_PATCH_FILE_BYTES", 512):
            stderr = self.assert_clean_exit_2("exceeds 512 bytes")
        self.assertIn("patch.diff", stderr)

    def test_oversized_assembler_patch_is_never_trusted(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(
            self.run_dir,
            decision="own_version",
            patch="+own\n" * 400,
        )
        with mock.patch.object(cr, "MAX_PATCH_FILE_BYTES", 512):
            report = cr.build_report(self.run_dir)
        assembler = report["assembler"]
        self.assertFalse(assembler["valid"])
        self.assertIsNone(assembler["patch"])
        self.assertEqual(report["decision_source"], "fallback")
        self.assertTrue(
            any("unreadable assembler patch" in note for note in assembler["notes"])
        )
        self.assertTrue(
            any("exceeds 512 bytes" in note for note in assembler["notes"])
        )

    def test_patch_at_cap_is_measured_exactly(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        raw = b"--- a/f\r\n+++ b/f\r\n@@ -1 +1 @@\r\n-old\r\n+new\r"
        patch_path = self.run_dir / "A" / "patch.diff"
        patch_path.write_bytes(raw)
        with mock.patch.object(
            cr, "MAX_PATCH_FILE_BYTES", len(raw)
        ), mock.patch.object(cr, "PATCH_STREAM_CHUNK_BYTES", 2):
            report = cr.build_report(self.run_dir)
        row = next(r for r in report["candidates"] if r["name"] == "A")
        self.assertEqual(
            row["patch"],
            {
                "bytes": len(raw),
                "lines": len(raw.splitlines()),
                "sha256": hashlib.sha256(raw).hexdigest(),
            },
        )

    def test_patch_stream_metrics_match_splitlines_across_chunks(self):
        _candidate(self.run_dir, "A")
        raw_variants = [
            b"",
            b"\n",
            b"\r",
            b"\r\n",
            b"\n\r",
            b"\r\r",
            b"a\r\nb\rc\n",
            b" \n\t\n",
            b"a\rb\nc\r\nd\x0be\x0cf",
            b"+line\r\n" * 50,
        ]
        patch_path = self.run_dir / "A" / "patch.diff"
        for raw in raw_variants:
            for chunk in (1, 2, 3, 7, 64):
                with self.subTest(raw=raw, chunk=chunk):
                    patch_path.write_bytes(raw)
                    with mock.patch.object(cr, "PATCH_STREAM_CHUNK_BYTES", chunk):
                        stats = cr._stream_patch(
                            patch_path, cr.MAX_PATCH_FILE_BYTES
                        )
                    self.assertEqual(stats["bytes"], len(raw))
                    self.assertEqual(stats["lines"], len(raw.splitlines()))
                    self.assertEqual(
                        stats["sha256"], hashlib.sha256(raw).hexdigest()
                    )
                    self.assertEqual(stats["empty"], not raw.strip())

    def test_bounded_read_refuses_symlink_and_fifo(self):
        target = self.base / "outside.bin"
        target.write_bytes(b"x" * 16)
        link = self.base / "link.bin"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            cr._read_bounded(link, 1024)
        fifo = self.base / "pipe.bin"
        os.mkfifo(fifo)
        with self.assertRaises(OSError):
            cr._read_bounded(fifo, 1024)


class CandidateComparisonTest(unittest.TestCase):
    """Additive ``comparison`` block: deterministic A/B/assembler comparison."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.out = self.base / "out"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def report(self) -> dict:
        return cr.build_report(self.run_dir)

    def run_cli(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = cr.main(["--run-dir", str(self.run_dir), "--out", str(self.out)])
        return rc, stdout.getvalue(), stderr.getvalue()

    def load_markdown(self) -> str:
        return (self.out / "candidate_report.md").read_text(encoding="utf-8")

    def test_no_assembler_comparison_is_additive_only(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "B", verdict="fail", attempts=2)
        report = self.report()
        # Additive key only: schema and all pre-existing fields keep their
        # values, order and names ("comparison" is the only new top-level key).
        self.assertEqual(report["schema"], "harness2-candidate-report/v1")
        self.assertEqual(
            list(report),
            [
                "schema",
                "run_dir",
                "candidates",
                "assembler",
                "decision",
                "decision_source",
                "fallback_decision",
                "ranking",
                "final_patch",
                "comparison",
            ],
        )
        without_comparison = {
            key: value for key, value in report.items() if key != "comparison"
        }
        self.assertEqual(
            set(without_comparison),
            {
                "schema",
                "run_dir",
                "candidates",
                "assembler",
                "decision",
                "decision_source",
                "fallback_decision",
                "ranking",
                "final_patch",
            },
        )
        self.assertIsNone(without_comparison["assembler"])
        self.assertEqual(without_comparison["decision"], "A")
        self.assertEqual(without_comparison["decision_source"], "fallback")
        self.assertEqual(without_comparison["fallback_decision"], "A")
        comparison = report["comparison"]
        self.assertEqual(
            comparison,
            {
                "candidates_agree": False,
                "assembler_vs_candidates": "no_assembler",
                "assembler_patch_equals": None,
                "verify": {"A": "pass", "B": "fail"},
                "summary": (
                    "A/B differ (verify pass vs fail); no assembler output"
                ),
            },
        )

    def test_invalid_assembler_uses_fallback_semantics(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        _assembler(self.run_dir, decision="NOPE", patch="+orphan\n")
        comparison = self.report()["comparison"]
        self.assertEqual(comparison["assembler_vs_candidates"], "fallback")
        self.assertIsNone(comparison["assembler_patch_equals"])
        self.assertIn("assembler fallback", comparison["summary"])

    def test_own_distinct_assembler_and_disagreeing_candidates(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "B", verdict="fail", attempts=1)
        _assembler(
            self.run_dir,
            decision="own_version",
            patch="+assembler own distinct patch\n",
        )
        report = self.report()
        self.assertEqual(report["decision_source"], "assembler")
        comparison = report["comparison"]
        self.assertFalse(comparison["candidates_agree"])
        self.assertEqual(comparison["assembler_vs_candidates"], "own_distinct")
        self.assertEqual(comparison["assembler_patch_equals"], "none")
        self.assertEqual(comparison["verify"], {"A": "pass", "B": "fail"})
        self.assertEqual(
            comparison["summary"],
            "A/B differ (verify pass vs fail); "
            "assembler own version distinct from both",
        )

    def test_assembler_patch_matches_a(self):
        _candidate(self.run_dir, "A", patch="+patch a\n")
        _candidate(self.run_dir, "B", patch="+patch b\n")
        _assembler(self.run_dir, decision="own_version", patch="+patch a\n")
        comparison = self.report()["comparison"]
        self.assertEqual(comparison["assembler_vs_candidates"], "matches_a")
        self.assertEqual(comparison["assembler_patch_equals"], "A")
        self.assertFalse(comparison["candidates_agree"])
        self.assertIn("assembler patch equals candidate A", comparison["summary"])

    def test_assembler_patch_matches_b(self):
        _candidate(self.run_dir, "A", patch="+patch a\n")
        _candidate(self.run_dir, "B", patch="+patch b\n")
        _assembler(self.run_dir, decision="own_version", patch="+patch b\n")
        comparison = self.report()["comparison"]
        self.assertEqual(comparison["assembler_vs_candidates"], "matches_b")
        self.assertEqual(comparison["assembler_patch_equals"], "B")
        self.assertIn("assembler patch equals candidate B", comparison["summary"])

    def test_identical_candidates_and_assembler_match_both(self):
        same_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+same\n"
        _candidate(self.run_dir, "A", verdict="pass", attempts=0, patch=same_patch)
        _candidate(self.run_dir, "B", verdict="pass", attempts=0, patch=same_patch)
        _assembler(self.run_dir, decision="own_version", patch=same_patch)
        report = self.report()
        comparison = report["comparison"]
        self.assertTrue(comparison["candidates_agree"])
        self.assertEqual(comparison["assembler_vs_candidates"], "matches_both")
        self.assertEqual(comparison["assembler_patch_equals"], "both")
        self.assertEqual(comparison["verify"], {"A": "pass", "B": "pass"})
        self.assertEqual(
            comparison["summary"],
            "A/B agree (verify pass, identical patch); "
            "assembler patch equals both candidates",
        )
        # The final patch still comes from the assembler; the comparison
        # block never changes the decision fields.
        self.assertEqual(report["decision"], "own_version")
        self.assertEqual(report["final_patch"]["source"], "assembler")

    def test_equal_verdicts_but_different_patches_do_not_agree(self):
        _candidate(self.run_dir, "A", verdict="pass", patch="+patch a\n")
        _candidate(self.run_dir, "B", verdict="pass", patch="+patch b\n")
        comparison = self.report()["comparison"]
        self.assertFalse(comparison["candidates_agree"])
        self.assertEqual(comparison["assembler_vs_candidates"], "no_assembler")
        self.assertEqual(
            comparison["summary"],
            "A/B agree on verify pass but patches differ; no assembler output",
        )

    def test_empty_patch_uses_computed_empty_sha256(self):
        import hashlib

        empty_sha = hashlib.sha256(b"").hexdigest()
        candidates = [
            {
                "name": "A",
                "verify": {"verdict": "pass", "attempts": 0},
                "patch": {"bytes": 0, "lines": 0},
            },
            {
                "name": "B",
                "verify": {"verdict": "pass", "attempts": 0},
                "patch": {"bytes": 0, "sha256": empty_sha},
            },
        ]
        comparison = cr.build_comparison(candidates, None, "fallback")
        self.assertTrue(comparison["candidates_agree"])
        self.assertIn("identical patch", comparison["summary"])

    def test_missing_patch_agrees_by_verdict_only_and_is_noted(self):
        candidates = [
            {
                "name": "A",
                "verify": {"verdict": "pass", "attempts": 0},
                "patch": {"sha256": "a" * 64, "bytes": 1},
            },
            {
                "name": "B",
                "verify": {"verdict": "pass", "attempts": 0},
            },
        ]
        comparison = cr.build_comparison(candidates, None, "fallback")
        self.assertTrue(comparison["candidates_agree"])
        self.assertEqual(comparison["assembler_vs_candidates"], "no_assembler")
        self.assertIn("by verdict only (patch missing: B)", comparison["summary"])

    def test_missing_patch_hash_fails_closed_for_assembler_match(self):
        assembler = {
            "valid": True,
            "patch": {"sha256": "a" * 64, "bytes": 1, "empty": False},
        }
        candidates = [
            {
                "name": "A",
                "verify": {"verdict": "pass", "attempts": 0},
                "patch": {"sha256": "a" * 64, "bytes": 1},
            },
            {
                "name": "B",
                "verify": {"verdict": "pass", "attempts": 0},
            },
        ]
        comparison = cr.build_comparison(candidates, assembler, "assembler")
        self.assertEqual(comparison["assembler_vs_candidates"], "fallback")
        self.assertIsNone(comparison["assembler_patch_equals"])
        self.assertIn("assembler patch hash missing: B", comparison["summary"])
        # Fail-closed on missing verify verdicts too.
        comparison = cr.build_comparison(
            [{"name": "A", "patch": {"sha256": "a" * 64}}, {"name": "B"}],
            None,
            "fallback",
        )
        self.assertFalse(comparison["candidates_agree"])
        self.assertEqual(comparison["verify"], {"A": None, "B": None})
        self.assertIn("A/B verify missing: A, B", comparison["summary"])

    def test_markdown_contains_comparison_section(self):
        _candidate(self.run_dir, "A", verdict="pass", attempts=0)
        _candidate(self.run_dir, "B", verdict="pass", attempts=1)
        _assembler(self.run_dir, decision="own_version", patch="+own\n")
        rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        markdown = self.load_markdown()
        self.assertIn("## Comparison", markdown)
        self.assertIn("## Assembler", markdown)
        self.assertLess(markdown.index("## Assembler"), markdown.index("## Comparison"))
        self.assertIn("- Candidates agree: no", markdown)
        self.assertIn("- Assembler vs candidates: own_distinct", markdown)
        self.assertIn("- Assembler patch equals: none", markdown)
        self.assertIn(
            "- Summary: A/B agree on verify pass but patches differ; "
            "assembler own version distinct from both",
            markdown,
        )
        # The existing candidate table stays intact.
        self.assertIn("| Rank | Name | Model | Strategy |", markdown)
        self.assertIn("| 1 | A |", markdown)

    def test_markdown_handles_missing_comparison_and_escapes_cells(self):
        _candidate(self.run_dir, "A")
        _candidate(self.run_dir, "B")
        report = self.report()
        old_report = {
            key: value for key, value in report.items() if key != "comparison"
        }
        markdown = cr.render_markdown(old_report)
        self.assertIn("## Comparison", markdown)
        self.assertIn("No comparison data.", markdown)

        report["comparison"] = {
            "candidates_agree": True,
            "assembler_vs_candidates": "matches_both",
            "assembler_patch_equals": "both",
            "verify": {"A": "pass", "B": "pass"},
            "summary": "line with | pipe\nand newline",
        }
        markdown = cr.render_markdown(report)
        self.assertIn("- Candidates agree: yes", markdown)
        self.assertIn("- Assembler vs candidates: matches_both", markdown)
        self.assertIn("- Assembler patch equals: both", markdown)
        self.assertIn("- Summary: line with \\| pipe and newline", markdown)

    def test_comparison_is_deterministic_and_order_independent(self):
        other = self.base / "run-reversed"
        other.mkdir()
        same_patch = "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+own\n"
        _assembler(
            other, decision="own_version", patch=same_patch, model="asm-model"
        )
        _candidate(other, "B", verdict="pass", attempts=1, patch=same_patch)
        _candidate(other, "A", verdict="pass", attempts=0, patch=same_patch)
        _candidate(self.run_dir, "A", verdict="pass", attempts=0, patch=same_patch)
        _candidate(self.run_dir, "B", verdict="pass", attempts=1, patch=same_patch)
        _assembler(
            self.run_dir, decision="own_version", patch=same_patch, model="asm-model"
        )
        self.assertEqual(
            self.report()["comparison"],
            cr.build_report(other)["comparison"],
        )

    def test_comparison_does_not_leak_secrets(self):
        with mock.patch.dict(os.environ, {"COMPARISON_TEST_TOKEN": SECRET}):
            _candidate(self.run_dir, "A", model=f"model-a-{SECRET}")
            _candidate(self.run_dir, "B")
            _assembler(
                self.run_dir,
                decision="own_version",
                patch="+own\n",
                rationale=f"token is {SECRET}",
            )
            rc, _, stderr = self.run_cli()
        self.assertEqual(rc, 0, stderr)
        payload = (self.out / "candidate_report.json").read_text(encoding="utf-8")
        markdown = self.load_markdown()
        for text in (payload, markdown):
            self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET, self.report()["comparison"]["summary"])


if __name__ == "__main__":
    unittest.main()
