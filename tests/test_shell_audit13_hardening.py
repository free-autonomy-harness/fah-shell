"""shell audit13: bounded stdin/config reads, O_NOFOLLOW/FIFO safety, and
RecursionError fail-closed handling across fah-shell scripts."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import (
    ab_quality,
    harness2_report,
    key_select,
    meta_review_report,
    structured_memory,
    usage,
    wake_train,
)


def _make_fifo(path: Path) -> bool:
    if not hasattr(os, "mkfifo"):
        return False
    os.mkfifo(path)
    return True


class Audit13HardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_meta_review_report_stdin_respects_size_cap(self) -> None:
        limit = 64
        with (
            mock.patch.object(meta_review_report, "MAX_INPUT_FILE_BYTES", limit),
            mock.patch.object(meta_review_report.sys, "stdin", io.StringIO("x" * (limit + 10))),
        ):
            with self.assertRaises(meta_review_report.ReportError) as ctx:
                meta_review_report.load_result("-")
        self.assertIn("exceeds", str(ctx.exception))

    def test_usage_load_usage_rejects_symlink_and_fifo(self) -> None:
        target = self.root / "secret.json"
        target.write_text('{"estimated_cost": 1.0}', encoding="utf-8")
        link = self.root / "usage_link.json"
        link.symlink_to(target)
        self.assertEqual(usage.load_usage(link), {})

        fifo = self.root / "usage_pipe.json"
        if _make_fifo(fifo):
            self.assertEqual(usage.load_usage(fifo), {})

    def test_ab_quality_rejects_symlink_and_fifo(self) -> None:
        target = self.root / "secret.json"
        target.write_text('{"x": 1}', encoding="utf-8")
        link = self.root / "link.json"
        link.symlink_to(target)
        self.assertIsNone(ab_quality.load_json_any(link))

        fifo = self.root / "pipe.json"
        if _make_fifo(fifo):
            self.assertIsNone(ab_quality.load_json_any(fifo))

        run_dir = self.root / "run"
        run_dir.mkdir()
        patch_target = self.root / "real.diff"
        patch_target.write_text("diff --git a/x b/x\n+1\n", encoding="utf-8")
        (run_dir / "patch.diff").symlink_to(patch_target)
        self.assertEqual(ab_quality.patch_stats_from_dir(run_dir), (None, None))

        if _make_fifo(run_dir / "patch"):
            self.assertEqual(ab_quality.patch_stats_from_dir(run_dir), (None, None))

    def test_harness2_report_rejects_symlink_and_fifo(self) -> None:
        target = self.root / "secret.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        link = self.root / "link.json"
        link.symlink_to(target)
        val, err = harness2_report._read_json(link)
        self.assertIsNone(val)
        self.assertIsNotNone(err)

        log_link = self.root / "log.txt"
        log_link.symlink_to(target)
        self.assertEqual(harness2_report._read_log(log_link), "")

        traj_target = self.root / "real_traj.jsonl"
        traj_target.write_text('{"timestamp": 1000000}\n{"timestamp": 1065000}\n', encoding="utf-8")
        traj_link = self.root / "traj_link.jsonl"
        traj_link.symlink_to(traj_target)
        self.assertNotEqual(
            harness2_report._wall_seconds(self.root, {"trajectories": [traj_link]}),
            65.0,
        )

        fifo = self.root / "traj.jsonl"
        if _make_fifo(fifo):
            val, err = harness2_report._read_json(fifo)
            self.assertIsNone(val)
            self.assertIsNotNone(err)
            self.assertEqual(harness2_report._read_log(fifo), "")
            # Не блокируется на FIFO; mtime-fallback может вернуть float или None.
            harness2_report._wall_seconds(self.root, {"trajectories": [fifo]})

    def test_structured_memory_load_snapshot_deep_json_raises_value_error(self) -> None:
        snap = self.root / "deep.json"
        snap.write_text('{"version": "1", "lessons": []}', encoding="utf-8")
        with mock.patch.object(
            structured_memory.json, "loads", side_effect=RecursionError("deep")
        ):
            with self.assertRaises(ValueError):
                structured_memory.load_snapshot(snap)
        with mock.patch.object(
            structured_memory.json, "dumps", side_effect=RecursionError("deep")
        ):
            with self.assertRaises(ValueError):
                structured_memory.load_snapshot(snap)

    def test_wake_train_read_config_rejects_symlink_fifo_and_oversized(self) -> None:
        target = self.root / "fah.config.yml"
        target.write_text("repos:\n  manage: org/manage\n", encoding="utf-8")
        link = self.root / "link.yml"
        link.symlink_to(target)
        with self.assertRaises(wake_train.WakeError):
            wake_train._read_config_text(link)

        fifo = self.root / "pipe.yml"
        if _make_fifo(fifo):
            with self.assertRaises(wake_train.WakeError):
                wake_train._read_config_text(fifo)

        big = self.root / "big.yml"
        big.write_text("x" * 128, encoding="utf-8")
        with mock.patch.object(wake_train, "MAX_CONFIG_BYTES", 64):
            with self.assertRaises(wake_train.WakeError):
                wake_train._read_config_text(big)

    def test_key_select_load_config_rejects_symlink_fifo_and_oversized(self) -> None:
        target = self.root / "fah.config.yml"
        target.write_text("providers:\n  nvidia:\n    limit: 2\n", encoding="utf-8")
        link = self.root / "link.yml"
        link.symlink_to(target)
        with self.assertRaises(key_select.KeySelectionError):
            key_select.load_config(link)

        fifo = self.root / "pipe.yml"
        if _make_fifo(fifo):
            with self.assertRaises(key_select.KeySelectionError):
                key_select.load_config(fifo)

        big = self.root / "big.yml"
        big.write_text("providers: {}\n" + "#" * 128, encoding="utf-8")
        with mock.patch.object(key_select, "MAX_CONFIG_BYTES", 64):
            with self.assertRaises(key_select.KeySelectionError):
                key_select.load_config(big)


if __name__ == "__main__":
    unittest.main()
