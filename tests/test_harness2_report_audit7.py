"""shell audit7b: lone-surrogate output safety + lab-manifest symlink containment."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import harness2_report as hr  # noqa: E402

SCRIPT = ROOT / "scripts" / "harness2_report.py"
CHR_SURR = chr(0xD800)
CHR_LOW = chr(0xDFFF)
ESC_SURR = "\\ud800"
ESC_LOW = "\\udfff"


def _run_cli(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        timeout=60,
    )


class SurrogateOutputTest(unittest.TestCase):
    """JSON-escape lone surrogate валиден для json.loads, но не в UTF-8."""

    def test_render_report_replaces_lone_surrogate(self) -> None:
        report = {
            "schema": hr.SCHEMA,
            "status": "success",
            "score": 1.0,
            "task": "domain/" + CHR_SURR + "task",
            "errors": ["boom " + CHR_LOW + " end"],
            "tasks": [{"task_id": "d/" + CHR_SURR, "errors": [CHR_SURR]}],
        }
        rendered = hr.render_report(report)
        rendered.encode("utf-8")  # strict: must not raise
        self.assertNotIn(CHR_SURR, rendered)
        self.assertNotIn(CHR_LOW, rendered)
        self.assertIn("\ufffd", rendered)
        self.assertEqual(json.loads(rendered)["status"], "success")

    def test_scan_cleans_surrogate_from_judged_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "judged.json").write_bytes(
                b'[{"task_id":"d/\\ud800t","n_passed":1,"n_criteria":1,'
                b'"error":"boom \\ud800"}]'
            )
            (root / "summary.json").write_bytes(
                b'{"task_id":"d/\\ud800","errors":["bad \\udfff"]}'
            )
            report = hr.scan(root)
            json.dumps(report, ensure_ascii=False).encode("utf-8")

    def test_main_stdout_and_out_with_surrogate_are_valid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "judged.json").write_bytes(
                b'[{"task_id":"d/\\ud800t","n_passed":1,"n_criteria":1,'
                b'"error":"boom \\ud800"}]'
            )
            out = root / "out.json"
            proc = _run_cli("--root", str(root), "--out", str(out))
            self.assertEqual(
                proc.returncode, 0, proc.stderr.decode("utf-8", "replace")
            )
            stdout = proc.stdout.decode("utf-8")
            written = out.read_bytes().decode("utf-8")
            self.assertTrue(json.loads(stdout)["status"] == "success")
            self.assertNotIn(CHR_SURR, stdout)
            self.assertNotIn(CHR_SURR, written)

    def test_main_writes_valid_utf8_out_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "judged.json").write_bytes(
                b'[{"task_id":"d/\\ud800t","n_passed":2,"n_criteria":2,'
                b'"error":""}]'
            )
            out = root / "out.json"
            proc = _run_cli("--root", str(root), "--out", str(out))
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            raw = out.read_bytes()
        text = raw.decode("utf-8")
        self.assertNotIn(CHR_SURR, text)
        self.assertEqual(json.loads(text)["status"], "success")

    def test_main_read_replaces_surrogate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stored = Path(tmp) / "stored.json"
            stored.write_text(
                json.dumps(
                    {
                        "schema": hr.SCHEMA,
                        "status": "error",
                        "score": None,
                        "task": "d/" + CHR_SURR,
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            proc = _run_cli("--read", str(stored))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        text = proc.stdout.decode("utf-8")
        self.assertNotIn(CHR_SURR, text)
        self.assertIn("\ufffd", text)

    def test_redact_obj_cleans_dict_keys(self) -> None:
        out = hr._redact_obj({CHR_SURR + "key": CHR_LOW + "value"}, [])
        self.assertEqual(out, {"\ufffdkey": "\ufffdvalue"})
        json.dumps(out, ensure_ascii=False).encode("utf-8")


class LabManifestSymlinkTest(unittest.TestCase):
    def _manifest(self) -> bytes:
        return json.dumps(
            {"solver_model": "LEAKED-OUTSIDE", "judge_model": "outside"}
        ).encode("utf-8")

    def test_parent_manifest_symlink_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "runs" / "r1" / "jb"
            root.mkdir(parents=True)
            outside = base / "outside.json"
            outside.write_bytes(self._manifest())
            (base / "runs" / "r1" / "lab-manifest.json").symlink_to(outside)
            self.assertIsNone(hr.scan(root)["lab"])

    def test_inside_root_manifest_symlink_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "runs" / "r1" / "jb"
            root.mkdir(parents=True)
            outside = base / "outside.json"
            outside.write_bytes(self._manifest())
            (root / "lab-manifest.json").symlink_to(outside)
            self.assertIsNone(hr.scan(root)["lab"])

    def test_regular_manifest_still_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "runs" / "r1" / "jb"
            root.mkdir(parents=True)
            (root.parent / "lab-manifest.json").write_bytes(
                json.dumps({"solver_model": "s", "judge_model": "j"}).encode("utf-8")
            )
            lab = hr.scan(root)["lab"]
            self.assertEqual(lab, {"solver_model": "s", "judge_model": "j"})


class AbQualitySymlinkBoundsTest(unittest.TestCase):
    """ab_quality: symlink/oversized JSON и patch.diff не читаются."""

    def test_load_json_any_rejects_symlink(self) -> None:
        from scripts import ab_quality

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside.json"
            outside.write_text(json.dumps({"pr_url": "x"}), encoding="utf-8")
            link = base / "dry_run_prs.json"
            link.symlink_to(outside)
            self.assertIsNone(ab_quality.load_json_any(link))

    def test_load_json_any_rejects_oversized(self) -> None:
        from scripts import ab_quality

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            big = base / "big.json"
            big.write_text(json.dumps({"x": "a" * 100}), encoding="utf-8")
            with mock.patch.object(ab_quality, "MAX_JSON_ANY_BYTES", 16):
                self.assertIsNone(ab_quality.load_json_any(big))

    def test_load_json_any_reads_regular(self) -> None:
        from scripts import ab_quality

        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "ok.json"
            f.write_text(json.dumps({"a": 1}), encoding="utf-8")
            self.assertEqual(ab_quality.load_json_any(f), {"a": 1})

    def test_patch_stats_from_dir_skips_symlink(self) -> None:
        from scripts import ab_quality

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside.diff"
            outside.write_text(
                "diff --git a/OUTSIDE.py b/OUTSIDE.py\n"
                "--- a/OUTSIDE.py\n+++ b/OUTSIDE.py\n@@ -1 +1 @@\n-x\n+y\n",
                encoding="utf-8",
            )
            run = base / "run"
            run.mkdir()
            (run / "patch.diff").symlink_to(outside)
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))

    def test_patch_stats_from_dir_bounds_size(self) -> None:
        from scripts import ab_quality

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            run.mkdir()
            (run / "patch.diff").write_text(
                "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-x\n+y\n",
                encoding="utf-8",
            )
            with mock.patch.object(ab_quality, "MAX_JSON_ANY_BYTES", 8):
                self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))


if __name__ == "__main__":
    unittest.main()
