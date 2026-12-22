"""Unit tests for scripts/harness2_install_check.py."""
from __future__ import annotations

import contextlib
import io
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import harness2_install_check as hic  # noqa: E402


def _fake_harness2_modules(make_adapter_fn, check_fn) -> dict[str, types.ModuleType]:
    harness2_mod = types.ModuleType("harness2")
    cli_mod = types.ModuleType("harness2.cli")
    common_mod = types.ModuleType("harness2.cli._common")
    common_mod.make_adapter = make_adapter_fn
    preflight_mod = types.ModuleType("harness2.preflight")
    preflight_mod.check = check_fn
    return {
        "harness2": harness2_mod,
        "harness2.cli": cli_mod,
        "harness2.cli._common": common_mod,
        "harness2.preflight": preflight_mod,
    }


def _make_fake_adapter(name: str = "jobbench", task_count: int = 12):
    adapter = mock.MagicMock()
    adapter.spec.name = name
    adapter.tasks.return_value = [f"task-{i}" for i in range(task_count)]
    return adapter


class Harness2InstallCheckTests(unittest.TestCase):
    def _run_main(self, modules: dict[str, object]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(sys.modules, modules):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = hic.main()
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_success_passes_judge_false_and_prints_ready(self) -> None:
        adapter = _make_fake_adapter(name="jobbench", task_count=7)
        make_adapter = mock.MagicMock(return_value=adapter)
        check = mock.MagicMock(return_value=[])

        rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        make_adapter.assert_called_once_with("jb", None, "oc")
        check.assert_called_once_with(adapter, judge=False)
        self.assertIn("Ready (install-only, judge not checked): jobbench/oc;", out)
        self.assertIn("7 tasks", out)

    def test_check_errors_return_1_and_print_fail_summary(self) -> None:
        adapter = _make_fake_adapter()
        make_adapter = mock.MagicMock(return_value=adapter)
        check = mock.MagicMock(return_value=["missing venv", "broken pin"])

        rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        check.assert_called_once_with(adapter, judge=False)
        self.assertIn("FAIL: missing venv", out)
        self.assertIn("FAIL: broken pin", out)
        self.assertIn("Setup incomplete: 2 issue(s). See docs/BENCHMARKS.md.", out)

    def test_missing_harness2_import_error_returns_1_without_traceback(self) -> None:
        missing_modules = {
            "harness2": None,
            "harness2.cli": None,
            "harness2.cli._common": None,
            "harness2.preflight": None,
        }

        rc, out, err = self._run_main(missing_modules)

        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertNotIn("Traceback", out)
        self.assertIn("FAIL:", out)
        self.assertIn("Setup incomplete: 1 issue(s). See docs/BENCHMARKS.md.", out)

    def test_caught_exceptions_return_1_without_traceback(self) -> None:
        for exc_cls in (ImportError, RuntimeError, ValueError, OSError):
            with self.subTest(exc_cls=exc_cls.__name__):
                make_adapter = mock.MagicMock(side_effect=exc_cls(f"boom {exc_cls.__name__}"))
                check = mock.MagicMock()

                rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

                self.assertEqual(rc, 1)
                self.assertEqual(err, "")
                self.assertNotIn("Traceback", out)
                self.assertIn(f"FAIL: boom {exc_cls.__name__}", out)
                self.assertIn("Setup incomplete: 1 issue(s). See docs/BENCHMARKS.md.", out)
                check.assert_not_called()

    def test_broken_manifest_exceptions_return_1_without_traceback(self) -> None:
        # Битый манифест upstream может бросить любой тип: preflight обязан
        # напечатать FAIL и вернуть 1, а не трейсбек.
        for exc_cls in (KeyError, TypeError, AttributeError, OverflowError):
            with self.subTest(exc_cls=exc_cls.__name__):
                make_adapter = mock.MagicMock(side_effect=exc_cls("manifest"))
                check = mock.MagicMock()

                rc, out, err = self._run_main(
                    _fake_harness2_modules(make_adapter, check)
                )

                self.assertEqual(rc, 1)
                self.assertEqual(err, "")
                self.assertNotIn("Traceback", out)
                self.assertIn("FAIL:", out)
                self.assertIn("Setup incomplete: 1 issue(s).", out)
                check.assert_not_called()

    def test_non_list_preflight_result_is_failure_not_success(self) -> None:
        for result in (None, "boom", {"k": "v"}):
            with self.subTest(result=result):
                adapter = _make_fake_adapter()
                make_adapter = mock.MagicMock(return_value=adapter)
                check = mock.MagicMock(return_value=result)

                rc, out, err = self._run_main(
                    _fake_harness2_modules(make_adapter, check)
                )

                self.assertEqual(rc, 1)
                self.assertEqual(err, "")
                self.assertNotIn("Traceback", out)
                self.assertIn("FAIL:", out)
                self.assertIn("expected list", out)

    def test_tasks_failure_returns_1_without_traceback(self) -> None:
        adapter = _make_fake_adapter()
        adapter.tasks = mock.MagicMock(side_effect=RuntimeError("tasks broken"))
        make_adapter = mock.MagicMock(return_value=adapter)
        check = mock.MagicMock(return_value=[])

        rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertNotIn("Traceback", out)
        self.assertIn("FAIL: tasks broken", out)

    def test_lone_surrogate_in_error_is_escaped(self) -> None:
        # Ошибка upstream с lone surrogate не должна ронять печать.
        adapter = _make_fake_adapter()
        make_adapter = mock.MagicMock(return_value=adapter)
        check = mock.MagicMock(return_value=["\ud800"])

        rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertIn("\\ud800", out)
        self.assertNotIn("\ud800", out)

    def test_adapter_none_returns_1_and_skips_check(self) -> None:
        make_adapter = mock.MagicMock(return_value=None)
        check = mock.MagicMock(return_value=[])

        rc, out, err = self._run_main(_fake_harness2_modules(make_adapter, check))

        self.assertEqual(rc, 1)
        self.assertEqual(err, "")
        self.assertNotIn("Traceback", out)
        self.assertIn("FAIL:", out)
        self.assertIn("Setup incomplete: 1 issue(s). See docs/BENCHMARKS.md.", out)
        check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
