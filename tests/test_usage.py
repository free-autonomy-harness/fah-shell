from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

from scripts import usage


def write_usage(directory: Path, name: str, payload: Any) -> Path:
    path = directory / name
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def strict_loads(text: str) -> Any:
    """json.loads, который отвергает литералы NaN/Infinity (строгий JSON)."""

    def reject(value: str) -> None:
        raise AssertionError(f"non-finite JSON literal: {value}")

    return json.loads(text, parse_constant=reject)


class LoadUsageTests(unittest.TestCase):
    def test_missing_file_returns_empty_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(usage.load_usage(Path(tmp) / "missing.json"), {})

    def test_empty_file_returns_empty_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", "")
            self.assertEqual(usage.load_usage(path), {})

    def test_broken_json_returns_empty_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", "{broken")
            self.assertEqual(usage.load_usage(path), {})

    def test_non_dict_json_returns_empty_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", [1, 2, 3])
            self.assertEqual(usage.load_usage(path), {})

    def test_invalid_utf8_returns_empty_dict(self) -> None:
        # Битые байты в артефакте: пропуск файла, а не UnicodeDecodeError.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_bytes(b'{"model": "\xff"}')
            self.assertEqual(usage.load_usage(path), {})

    def test_deeply_nested_json_returns_empty_dict(self) -> None:
        # Патологическая вложенность: файл пропускается, а не RecursionError.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
            self.assertEqual(usage.load_usage(path), {})

    def test_parser_boundary_nesting_returns_empty_dict(self) -> None:
        # Глубина, которую json-парсер ещё принимает, но рекурсивный
        # json.dumps(indent=2) уже нет: guard обязан отклонить файл.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text(
                '{"route": ' + "[" * 996 + "1" + "]" * 996 + ', "api_calls": 1}',
                encoding="utf-8",
            )
            self.assertEqual(usage.load_usage(path), {})

    def test_normal_nesting_is_preserved(self) -> None:
        # Обычные вложенные route/model не теряются и не обрезаются guard'ом.
        payload = {"route": [["minimax"]], "model": {"name": "m"}, "api_calls": 1}
        with tempfile.TemporaryDirectory() as tmp:
            path = write_usage(Path(tmp), "usage.json", payload)
            self.assertEqual(usage.load_usage(path), payload)


class SafeFloatAndNumberTests(unittest.TestCase):
    def test_safe_float_variants(self) -> None:
        self.assertEqual(usage._safe_float(0), 0.0)
        self.assertEqual(usage._safe_float(0.0), 0.0)
        self.assertEqual(usage._safe_float(" 1.25 "), 1.25)
        self.assertEqual(usage._safe_float(-2.5), -2.5)
        self.assertIsNone(usage._safe_float(None))
        self.assertIsNone(usage._safe_float(True))
        self.assertIsNone(usage._safe_float(False))
        self.assertIsNone(usage._safe_float("garbage"))
        self.assertIsNone(usage._safe_float(float("nan")))
        self.assertIsNone(usage._safe_float(float("inf")))
        self.assertIsNone(usage._safe_float(float("-inf")))
        self.assertIsNone(usage._safe_float(["1"]))
        # Число вне float-range: неизвестно, а не OverflowError.
        self.assertIsNone(usage._safe_float(10**400))

    def test_number_compatibility_for_consumers(self) -> None:
        self.assertEqual(usage.number(None), 0.0)
        self.assertEqual(usage.number("bad"), 0.0)
        self.assertEqual(usage.number(0), 0.0)
        self.assertEqual(usage.number("2.5"), 2.5)


class AggregateTests(unittest.TestCase):
    def aggregate(self, directory: str | Path) -> dict[str, Any]:
        return usage.aggregate(Path(directory))

    def test_empty_and_broken_files_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(directory, "usage-empty.json", "")
            write_usage(directory, "usage-broken.json", "{not-json")
            write_usage(directory, "usage-list.json", ["x"])
            report = self.aggregate(directory)
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_oversized_integer_fields_are_unknown_not_crash(self) -> None:
        # JSON-число больше float-range не должно ронять агрегацию.
        huge = "1" + "0" * 400
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "usage-huge.json").write_text(
                f'{{"api_calls": {huge}, "input_tokens": {huge}, '
                f'"estimated_cost": {huge}}}',
                encoding="utf-8",
            )
            report = self.aggregate(directory)
        row = report["rows"][0]
        self.assertEqual(row["api_calls"], 0)
        self.assertEqual(row["input_tokens"], 0)
        self.assertIsNone(row["estimated_cost_usd"])

    def test_missing_and_invalid_cost_are_none_not_zero(self) -> None:
        cases = [
            {"model": "m"},
            {"estimated_cost": None},
            {"estimated_cost_usd": "garbage"},
            {"estimated_cost": True},
            {"estimated_cost": []},
            {"estimated_cost": "NaN"},
            {"estimated_cost": "inf"},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as tmp:
                    write_usage(Path(tmp), "usage.json", payload)
                    report = self.aggregate(tmp)
                row = report["rows"][0]
                self.assertIsNone(row["estimated_cost_usd"])
                self.assertTrue(row["cost_missing"])
                self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
                self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_negative_cost_is_unknown(self) -> None:
        for bad in (-1, -0.01, "-0.5"):
            with self.subTest(bad=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": bad})
                    report = self.aggregate(tmp)
                row = report["rows"][0]
                self.assertIsNone(row["estimated_cost_usd"])
                self.assertTrue(row["cost_missing"])
                self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
                self.assertEqual(report["totals"]["cost_unknown_count"], 1)

    def test_explicit_zero_cost_is_known_zero(self) -> None:
        for zero in (0, 0.0, "0"):
            with self.subTest(zero=zero):
                with tempfile.TemporaryDirectory() as tmp:
                    write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": zero})
                    report = self.aggregate(tmp)
                row = report["rows"][0]
                self.assertEqual(row["estimated_cost_usd"], 0.0)
                self.assertFalse(row["cost_missing"])
                self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)
                self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_string_numeric_cost_is_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost": " 1.25 "})
            report = self.aggregate(tmp)
        row = report["rows"][0]
        self.assertEqual(row["estimated_cost_usd"], 1.25)
        self.assertFalse(row["cost_missing"])
        self.assertEqual(report["totals"]["estimated_cost_usd"], 1.25)
        self.assertEqual(report["totals"]["cost_unknown_count"], 0)

    def test_explicit_zero_estimated_cost_not_overridden_by_usd_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp),
                "usage.json",
                {"estimated_cost": 0, "estimated_cost_usd": 5.0},
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 0.0)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.0)

    def test_invalid_first_field_falls_back_to_second(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(
                Path(tmp),
                "usage.json",
                {"estimated_cost": "bad", "estimated_cost_usd": 3.0},
            )
            report = self.aggregate(tmp)
        self.assertEqual(report["rows"][0]["estimated_cost_usd"], 3.0)

    def test_symlink_usage_file_is_not_read(self) -> None:
        # rglob читает symlink-файл usage.json как обычный: внешний файл
        # не должен попасть в отчёт (fail-closed, как safe_extract_zip).
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            directory = Path(tmp)
            external = write_usage(
                Path(outside),
                "usage.json",
                {"route": "EXTERNAL_SECRET_ROUTE", "api_calls": 7,
                 "estimated_cost": 9.0},
            )
            (directory / "usage.json").symlink_to(external)
            report = self.aggregate(directory)
            outputs = []
            for args in ([], ["--json"]):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    rc = usage.main(["--dir", str(directory), *args])
                self.assertEqual(rc, 0)
                outputs.append(buffer.getvalue())
            text_out, json_out = outputs
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["totals"]["api_calls"], 0)
        for output in (text_out, json_out):
            self.assertNotIn("EXTERNAL_SECRET_ROUTE", output)
            self.assertNotIn("9.0000", output)

    def test_symlink_directory_is_not_traversed(self) -> None:
        # ВНИМАНИЕ: Path.rglob на Python 3.12/3.14 НЕ обходит symlink-каталоги
        # (linked/usage-leak.json не находится), поэтому этот тест сам по себе
        # НЕ пиннит фильтр symlink-родителей; он лишь фиксирует, что обход
        # ничего не читает. Пин B — прямой unit-тест
        # SafeUsagePathTests.test_symlink_parent_directory_is_rejected.
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            directory = Path(tmp)
            write_usage(
                Path(outside),
                "usage-leak.json",
                {"route": "OUTSIDE_DIR_ROUTE", "api_calls": 3},
            )
            (directory / "linked").symlink_to(Path(outside), target_is_directory=True)
            report = self.aggregate(directory)
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["totals"]["api_calls"], 0)

    def test_regular_file_still_read_alongside_rejected_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            directory = Path(tmp)
            write_usage(directory, "usage-good.json",
                        {"route": "LOCAL_ROUTE", "api_calls": 2,
                         "estimated_cost": 0.5})
            external = write_usage(
                Path(outside), "usage.json",
                {"route": "EXTERNAL_SECRET_ROUTE", "api_calls": 9},
            )
            (directory / "usage-link.json").symlink_to(external)
            report = self.aggregate(directory)
        self.assertEqual(len(report["rows"]), 1)
        row = report["rows"][0]
        self.assertEqual(row["route"], "LOCAL_ROUTE")
        self.assertEqual(row["api_calls"], 2)
        self.assertEqual(report["totals"]["api_calls"], 2)

    def test_internal_symlink_file_is_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            real = write_usage(directory, "usage-real.json",
                               {"route": "INTERNAL_ROUTE", "api_calls": 1})
            (directory / "usage-link.json").symlink_to(real)
            report = self.aggregate(directory)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(Path(report["rows"][0]["file"]).name, "usage-real.json")

    def test_mixed_known_and_unknown_totals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(
                directory,
                "usage-a.json",
                {"api_calls": 2, "input_tokens": 100, "output_tokens": 50, "estimated_cost": 0.5},
            )
            write_usage(
                directory,
                "usage-b.json",
                {"api_calls": 1, "input_tokens": 20, "output_tokens": 10, "estimated_cost": None},
            )
            write_usage(
                directory,
                "usage-c.json",
                {"api_calls": 1, "prompt_tokens": 30, "completion_tokens": 5, "estimated_cost_usd": "0.25"},
            )
            report = self.aggregate(directory)
        totals = report["totals"]
        self.assertIsInstance(totals["estimated_cost_usd"], float)
        self.assertAlmostEqual(totals["estimated_cost_usd"], 0.75)
        self.assertEqual(totals["cost_unknown_count"], 1)
        self.assertEqual(totals["api_calls"], 4)
        self.assertEqual(totals["input_tokens"], 150)
        self.assertEqual(totals["output_tokens"], 65)


class SafeUsagePathTests(unittest.TestCase):
    """Прямые unit-тесты гардов _is_safe_usage_path (пины B и C).

    rglob на 3.12/3.14 не обходит symlink-каталоги, поэтому агрегатные тесты
    выше не пинят проверку symlink-родителя (B) и resolve-выхода (C).
    """

    def test_symlink_parent_directory_is_rejected(self) -> None:
        # B: внутренний symlink-каталог root/link -> root/realdir; файл
        # root/link/usage.json — обычный файл (is_file True, is_symlink False),
        # resolve остаётся внутри root, поэтому отсекает ТОЛЬКО проверка
        # symlink-компонентов в цикле по rel.parts.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            realdir = root / "realdir"
            realdir.mkdir()
            target = write_usage(realdir, "usage.json", {"api_calls": 1})
            (root / "link").symlink_to(realdir, target_is_directory=True)
            linked = root / "link" / "usage.json"
            self.assertTrue(linked.is_file())
            self.assertFalse(linked.is_symlink())
            self.assertTrue(linked.resolve().is_relative_to(root.resolve()))
            self.assertFalse(usage._is_safe_usage_path(linked, root))
            self.assertTrue(usage._is_safe_usage_path(target, root))

    def test_regular_file_inside_root_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            target = write_usage(root / "sub", "usage.json", {"api_calls": 1})
            self.assertTrue(usage._is_safe_usage_path(target, root))

    def test_resolve_escape_outside_root_is_rejected(self) -> None:
        # C: путь задан лексически внутри root, но resolve() уходит за root
        # через '..'-компоненты (дерево симлинков не задействовано, поэтому
        # цикл по rel.parts не срабатывает). Отсекает только is_relative_to.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "root"
            (root / "sub").mkdir(parents=True)
            outside = base / "outside"
            outside.mkdir()
            target = write_usage(outside, "usage.json", {"api_calls": 1})
            sneaky = root / "sub" / ".." / ".." / "outside" / "usage.json"
            self.assertTrue(sneaky.is_file())
            self.assertFalse(sneaky.resolve().is_relative_to(root.resolve()))
            self.assertTrue(sneaky.resolve().samefile(target))
            self.assertFalse(usage._is_safe_usage_path(sneaky, root))

    def test_symlink_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            external = write_usage(
                Path(outside), "usage.json", {"api_calls": 1}
            )
            link = root / "usage.json"
            link.symlink_to(external)
            self.assertFalse(usage._is_safe_usage_path(link, root))

    def test_missing_path_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.json"
            self.assertFalse(usage._is_safe_usage_path(missing, root))


class RenderTests(unittest.TestCase):
    def render(self, directory: Path, *args: str) -> str:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            rc = usage.main(["--dir", str(directory), *args])
        self.assertEqual(rc, 0)
        return buffer.getvalue()

    def test_format_cost(self) -> None:
        self.assertEqual(len(usage.format_cost(None)), 10)
        self.assertEqual(len(usage.format_cost(0.0)), 10)
        self.assertIn("unknown", usage.format_cost(None))
        self.assertIn("0.0000", usage.format_cost(0.0))

    def test_format_cost_non_finite_is_unknown(self) -> None:
        # inf/NaN не должны печататься как правдоподобный итог.
        for bad in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(bad=bad):
                self.assertIn("unknown", usage.format_cost(bad))

    def test_overflowing_cost_total_is_unknown(self) -> None:
        # Сумма двух огромных стоимостей переполняется в inf: честнее unknown.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost": 1e308})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost": 1e308})
            report = usage.aggregate(Path(tmp))
            output = self.render(Path(tmp))
            as_json = self.render(Path(tmp), "--json")
        self.assertIsNone(report["totals"]["estimated_cost_usd"])
        self.assertIn("unknown", output)
        self.assertNotIn("inf", output)
        self.assertIsNone(json.loads(as_json)["totals"]["estimated_cost_usd"])

    def test_lone_surrogate_in_output_is_escaped(self) -> None:
        # JSON с \ud800 в строке: печать не падает и не отдаёт сырой суррогат.
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json",
                        '{"route": "r\\ud800", "model": "m\\udfff"}')
            output = self.render(Path(tmp))
            as_json = self.render(Path(tmp), "--json")
        self.assertIn("\\ud800", output)
        self.assertIn("\\udfff", as_json)
        self.assertNotIn("\ud800", output)

    def test_all_unknown_prints_unknown_not_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp))
        self.assertIn("unknown", output)
        self.assertNotIn("0.0000", output)
        self.assertIn("1 artifact(s) with unknown cost", output)

    def test_explicit_zero_prints_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage.json", {"estimated_cost_usd": 0})
            output = self.render(Path(tmp))
        self.assertIn("0.0000", output)
        self.assertNotIn("unknown", output)

    def test_mixed_prints_known_total_and_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 0.5})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp))
        self.assertIn("0.5000", output)
        self.assertIn("unknown", output)
        self.assertIn("1 artifact(s) with unknown cost", output)

    def test_empty_directory_renders_zero_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = self.render(Path(tmp))
        self.assertIn("TOTAL", output)
        self.assertIn("0.0000", output)

    def test_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_usage(Path(tmp), "usage-a.json", {"estimated_cost_usd": 0.5})
            write_usage(Path(tmp), "usage-b.json", {"estimated_cost_usd": "garbage"})
            output = self.render(Path(tmp), "--json")
        report = json.loads(output)
        self.assertEqual(report["totals"]["estimated_cost_usd"], 0.5)
        self.assertEqual(report["totals"]["cost_unknown_count"], 1)
        costs = {Path(row["file"]).name: row["estimated_cost_usd"] for row in report["rows"]}
        self.assertEqual(costs["usage-a.json"], 0.5)
        self.assertIsNone(costs["usage-b.json"])

    def test_json_output_at_parser_boundary_nesting_does_not_crash(self) -> None:
        # Ревью B1: json.loads принимает глубину 996, а json.dumps(indent=2) в
        # --json падал RecursionError. Теперь файл отсечён guard'ом.
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "usage-deep.json").write_text(
                '{"route": ' + "[" * 996 + "1" + "]" * 996 + ', "api_calls": 1}',
                encoding="utf-8",
            )
            output = self.render(directory, "--json")
        report = strict_loads(output)
        self.assertEqual(report["rows"], [])

    def test_json_output_normalizes_non_finite_route_and_model(self) -> None:
        # Ревью B1: NaN/Infinity в route/model печатались литералами NaN/
        # Infinity — невалидный строгий JSON.
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "usage.json").write_text(
                '{"route": NaN, "model": Infinity, "api_calls": 1}',
                encoding="utf-8",
            )
            output = self.render(directory, "--json")
        report = strict_loads(output)
        row = report["rows"][0]
        self.assertIsNone(row["route"])
        self.assertIsNone(row["model"])
        self.assertEqual(row["api_calls"], 1)
        self.assertNotIn("NaN", output)
        self.assertNotIn("Infinity", output)

    def test_text_output_with_non_finite_route_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "usage.json").write_text(
                '{"route": NaN, "api_calls": 2}', encoding="utf-8"
            )
            output = self.render(directory)
        self.assertIn("TOTAL", output)

    def test_redacts_secrets_in_file_route_and_model(self) -> None:
        file_secret = "nvapi-" + "B" * 24
        route_secret = "nvapi-" + "C" * 24
        model_secret = "ghp_" + "D" * 36
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(
                directory,
                f"usage-{file_secret}.json",
                {"route": route_secret, "model": model_secret, "api_calls": 1},
            )
            report = usage.aggregate(directory)
            text_out = self.render(directory)
            json_out = self.render(directory, "--json")

        row = report["rows"][0]
        for secret in (file_secret, route_secret, model_secret):
            self.assertNotIn(secret, row["file"])
            self.assertNotIn(secret, row["route"])
            self.assertNotIn(secret, row["model"])
            self.assertNotIn(secret, text_out)
            self.assertNotIn(secret, json_out)
        self.assertIn("***", row["file"])
        self.assertIn("***", row["route"])
        self.assertIn("***", row["model"])

    def test_redacts_secret_in_stderr_on_serialization_error(self) -> None:
        secret = "nvapi-" + "E" * 24
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(directory, "usage.json", {"route": "r", "api_calls": 1})
            err = io.StringIO()
            with mock.patch.object(
                usage.json, "dumps", side_effect=ValueError(f"bad {secret}")
            ), redirect_stderr(err):
                rc = usage.main(["--dir", str(directory), "--json"])
        self.assertEqual(rc, 1)
        self.assertNotIn(secret, err.getvalue())
        self.assertIn("***", err.getvalue())



class FailClosedAndSizeCapTests(unittest.TestCase):
    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = usage.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_missing_dir_is_error_not_empty_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nonexistent"
            for extra in ((), ("--json",)):
                with self.subTest(extra=extra):
                    rc, out, err = self.run_main("--dir", str(missing), *extra)
                    self.assertEqual(rc, 2)
                    self.assertEqual(out, "")
                    self.assertIn("is not a directory", err)
                    self.assertIn("nonexistent", err)

    def test_file_instead_of_dir_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = Path(tmp) / "usage.json"
            file_path.write_text(json.dumps({"api_calls": 1}), encoding="utf-8")
            rc, out, err = self.run_main("--dir", str(file_path))
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("is not a directory", err)

    def test_missing_dir_secret_redacted_in_stderr(self) -> None:
        secret = "nvapi-" + "F" * 24
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / f"usage-{secret}"
            rc, _, err = self.run_main("--dir", str(missing))
        self.assertEqual(rc, 2)
        self.assertNotIn(secret, err)
        self.assertIn("***", err)

    def test_oversized_usage_file_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            payload = json.dumps({"api_calls": 7, "estimated_cost": 1.5})
            write_usage(directory, "usage-big.json", payload)
            write_usage(directory, "usage-ok.json", {"api_calls": 1})
            cap = len(payload.encode("utf-8")) - 1
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", cap):
                report = usage.aggregate(directory)
                rc, out, _ = self.run_main("--dir", str(directory), "--json")
        self.assertEqual(rc, 0)
        self.assertEqual([Path(r["file"]).name for r in report["rows"]],
                         ["usage-ok.json"])
        self.assertEqual(report["totals"]["api_calls"], 1)
        self.assertEqual(json.loads(out)["rows"][0]["api_calls"], 1)

    def test_file_at_exact_cap_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            payload = json.dumps({"api_calls": 3})
            write_usage(directory, "usage-cap.json", payload)
            cap = len(payload.encode("utf-8"))
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", cap):
                self.assertEqual(usage.load_usage(directory / "usage-cap.json"),
                                 {"api_calls": 3})

    def test_growing_file_past_cap_is_rejected(self) -> None:
        # Файл вырос между lstat/fstat и read: лишний байт сверх капа отсекает чтение.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text(json.dumps({"api_calls": 1}), encoding="utf-8")
            fake_stat = mock.Mock(st_size=1, st_mode=stat.S_IFREG | 0o644)
            with mock.patch.object(usage, "MAX_USAGE_FILE_BYTES", 4), \
                    mock.patch.object(Path, "lstat", return_value=fake_stat), \
                    mock.patch.object(os, "fstat", return_value=fake_stat):
                self.assertEqual(usage.load_usage(path), {})

    def test_normal_path_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_usage(directory, "usage-a.json",
                        {"route": "r1", "model": "m1", "api_calls": 2,
                         "input_tokens": 10, "output_tokens": 4,
                         "estimated_cost": 0.25})
            rc_t, out_t, err_t = self.run_main("--dir", str(directory))
            rc_j, out_j, err_j = self.run_main("--dir", str(directory), "--json")
            expected_text = (
                f"{'route':28} {'model':40} {'calls':>6} {'in':>10} "
                f"{'out':>10} {'usd':>10}\n"
                f"{'r1':28} {'m1':40} {2:6d} {10:10d} {4:10d} {0.25:10.4f}\n"
                f"{'TOTAL':28} {'':40} {2:6d} {10:10d} {4:10d} {0.25:10.4f}\n"
            )
        file_str = str(Path(tmp) / "usage-a.json")
        self.assertEqual((rc_t, rc_j, err_t, err_j), (0, 0, "", ""))
        self.assertEqual(out_t, expected_text)
        report = {
            "rows": [{
                "file": file_str, "route": "r1", "model": "m1",
                "api_calls": 2, "input_tokens": 10, "output_tokens": 4,
                "estimated_cost_usd": 0.25, "cost_missing": False,
            }],
            "totals": {
                "api_calls": 2, "input_tokens": 10, "output_tokens": 4,
                "estimated_cost_usd": 0.25, "cost_unknown_count": 0,
            },
        }
        self.assertEqual(out_j,
                         json.dumps(report, indent=2, ensure_ascii=False) + "\n")

if __name__ == "__main__":
    unittest.main()
