"""Регрессия P4 F2+F3: error-принты и lone-surrogate из входного JSON.

F2: `candidate_report.py` печатает ReportError в stderr через redact_text
(конвенция probe_budget/ab_report/extract_lesson): секрет из окружения в
пути артефакта не попадает в stderr в сыром виде.

F3: `harness_bench.py` принимает JSON-манифест/фикстуры, где строка может
содержать lone surrogate (JSON допускает escape вида "\\ud800"). Такая
строка не кодируется в UTF-8 и роняла sha256/запись отчёта/print вне
BenchError-хендлера. `_safe_text` (перенос из ab_benchmark) заменяет
surrogate на U+FFFD в _field_str/_field_body/patch.

Секреты генерируются в рантайме (никаких литералов).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import candidate_report as cr  # noqa: E402
from scripts.harness_bench import (  # noqa: E402
    SCHEMA_FIXTURES,
    SCHEMA_MANIFEST,
    _field_body,
    _field_str,
    main,
    normalize_result,
    parse_manifest,
)

BASE = "60c0f5e55f74a907b1605bff9af27fdc47009bc6"
MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
LONE_SURROGATE = "\ud800"


def _manifest_payload(task_id: str, *, issue_body: str = "body") -> dict:
    return {
        "schema": SCHEMA_MANIFEST,
        "name": "unit-surrogate",
        "tasks": [
            {
                "id": task_id,
                "issue_body": issue_body,
                "base_sha": BASE,
                "model_pin": MODEL,
                "seed": 42,
            },
        ],
    }


class CandidateReportErrorRedactTest(unittest.TestCase):
    """F2: ReportError с секретом в пути → stderr содержит `***`, не сырьё."""

    def test_report_error_stderr_redacted(self) -> None:
        secret = "sk-" + secrets.token_hex(16)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {**os.environ, "FAH_TEST_REDACT_TOKEN": secret}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "candidate_report.py"),
                    "--run-dir", str(root / f"run-{secret}"),
                    "--out", str(root / "out"),
                ],
                capture_output=True, text=True, env=env,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("candidate_report:", proc.stderr)
        self.assertIn("***", proc.stderr)
        self.assertNotIn(secret, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


class SafeTextUnitTest(unittest.TestCase):
    """F3: хелпер сам по себе + валидный текст не меняется."""

    def test_field_str_replaces_lone_surrogate(self) -> None:
        raw = f"task-{LONE_SURROGATE}-x"
        out = _field_str(raw, "f.id")
        self.assertIsNotNone(out)
        self.assertNotIn(LONE_SURROGATE, out)  # type: ignore[union-attr]
        out.encode("utf-8")  # не падает
        self.assertEqual(out, "task-\ufffd-x")

    def test_field_str_keeps_valid_unicode(self) -> None:
        self.assertEqual(_field_str("demo/t1", "f.id"), "demo/t1")

    def test_field_body_replaces_lone_surrogate(self) -> None:
        raw = f"body \ud83d\ude00 {LONE_SURROGATE}"
        out = _field_body(raw, "f.issue_body")
        self.assertIsNotNone(out)
        self.assertNotIn(LONE_SURROGATE, out)  # type: ignore[union-attr]
        out.encode("utf-8")  # не падает


class ManifestSurrogateTest(unittest.TestCase):
    """F3: манифест с surrogate в id/issue_body не роняет parse/sha256."""

    def test_parse_manifest_task_id_surrogate(self) -> None:
        manifest = parse_manifest(_manifest_payload(f"task{LONE_SURROGATE}1"))
        self.assertEqual(len(manifest.tasks), 1)
        self.assertNotIn(LONE_SURROGATE, manifest.tasks[0].id)
        manifest.sha256()  # canonical → encode("utf-8") не падает

    def test_parse_manifest_issue_body_surrogate(self) -> None:
        manifest = parse_manifest(
            _manifest_payload("task1", issue_body=f"text {LONE_SURROGATE} tail")
        )
        self.assertNotIn(LONE_SURROGATE, manifest.tasks[0].issue_body)
        manifest.sha256()


class RunReportSurrogateTest(unittest.TestCase):
    """F3 end-to-end: surrogate в task_id/retry_reason/patch доходит до
    render_markdown/write_text/print и не роняет процесс."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, path: Path, payload) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        # ensure_ascii=True (по умолчанию): surrogate попадает в файл как
        # escape "\ud800" — ровно так он приходит из реального JSON-манифеста.
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _run_cli(self, manifest_path: Path, fixtures_path: Path) -> tuple[int, str, str]:
        out_dir = self.root / "out"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = main([
                "run",
                "--manifest", str(manifest_path),
                "--fixtures", str(fixtures_path),
                "--out-dir", str(out_dir),
            ])
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_manifest_json_with_surrogate_task_id_end_to_end(self) -> None:
        task_id = f"task{LONE_SURROGATE}1"
        manifest_path = self._write(
            self.root / "manifest.json",
            _manifest_payload(task_id),
        )
        results = []
        for leg in ("baseline", "retrieved"):
            results.append({
                "id": task_id,  # тот же (уже санитизированный) id
                "leg": leg,
                "passed": leg == "retrieved",
                "verify_passed": leg == "retrieved",
                "attempts": 1,
                "patch": f"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+{leg}\n",
            })
        fixtures_path = self._write(
            self.root / "fixtures.json",
            {"schema": SCHEMA_FIXTURES, "results": results},
        )
        rc, stdout, stderr = self._run_cli(manifest_path, fixtures_path)
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn("Traceback", stderr)
        # markdown в stdout и на диске — валидный UTF-8 без сырого surrogate
        self.assertNotIn(LONE_SURROGATE, stdout)
        report_md = (self.root / "out" / "bench_report.md").read_text(encoding="utf-8")
        self.assertNotIn(LONE_SURROGATE, report_md)
        report_json = (self.root / "out" / "bench_report.json").read_text(encoding="utf-8")
        self.assertNotIn(LONE_SURROGATE, report_json)
        # значение санитизировано, а не выброшено: задача присутствует в отчёте
        self.assertIn("task\ufffd1", stdout)

    def test_fixtures_surrogate_retry_reason_and_patch(self) -> None:
        manifest_payload = _manifest_payload("task1")
        manifest_path = self._write(self.root / "manifest.json", manifest_payload)
        bad_patch = f"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+patch {LONE_SURROGATE}\n"
        results = []
        for leg in ("baseline", "retrieved"):
            results.append({
                "id": "task1",
                "leg": leg,
                "passed": leg == "retrieved",
                "attempts": 2,
                "retry_reason": f"flaky {LONE_SURROGATE} reason",
                "patch": bad_patch,
            })
        fixtures_path = self._write(
            self.root / "fixtures.json",
            {"schema": SCHEMA_FIXTURES, "results": results},
        )
        # нормализация результата не падает и санитизирует оба поля
        manifest = parse_manifest(manifest_payload)
        normalized = normalize_result(results[0], manifest.tasks[0], "baseline")
        self.assertNotIn(LONE_SURROGATE, normalized.retry_reason or "")
        self.assertNotIn(LONE_SURROGATE, normalized.patch or "")
        normalized.patch.encode("utf-8")  # sha256 на записи не падает
        normalized.retry_reason.encode("utf-8")

        rc, stdout, stderr = self._run_cli(manifest_path, fixtures_path)
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(LONE_SURROGATE, stdout)


class MainErrorPrintSurrogateTest(unittest.TestCase):
    """F3b: BenchError/OSError с lone surrogate в тексте не роняет print.

    stderr в CI/логгере может быть strict UTF-8; сырой surrogate в сообщении
    об ошибке (путь или сырое JSON-значение) давал UnicodeEncodeError на
    print вместо контролируемого exit 2.
    """

    def _main_with_strict_stderr(self, argv: list[str]) -> int:
        """Вызвать main со strict UTF-8 stderr — как в CI/логгере."""
        raw = io.BytesIO()
        strict = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
        try:
            with contextlib.redirect_stderr(strict):
                rc = main(argv)
            strict.flush()
        finally:
            strict.detach()
        self._strict_bytes = raw.getvalue()
        return rc

    def test_missing_manifest_path_with_surrogate_strict_stderr(self) -> None:
        # Реальный путь с недекодируемым байтом ОС (surrogateescape, U+DCFF):
        # OSError/BenchError с таким путём не должен ронять print на strict stderr.
        path = Path(os.fsdecode(b"missing-\xff.json"))
        rc = self._main_with_strict_stderr(["check", "--manifest", str(path)])
        self.assertEqual(rc, 2)
        stderr = self._strict_bytes.decode("utf-8")
        self.assertIn("error:", stderr)
        self.assertNotIn("\udcff", stderr)
        self.assertIn("\ufffd", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_bench_error_with_lone_surrogate_strict_stderr(self) -> None:
        from unittest import mock

        from scripts import harness_bench as hb

        error = hb.BenchError(f"raw json value {LONE_SURROGATE} leaked")
        with mock.patch.object(hb, "load_manifest", side_effect=error):
            rc = self._main_with_strict_stderr(["check", "--manifest", "unused.json"])
        self.assertEqual(rc, 2)
        stderr = self._strict_bytes.decode("utf-8")
        self.assertIn("error:", stderr)
        self.assertNotIn(LONE_SURROGATE, stderr)
        self.assertIn("\ufffd", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_unknown_manifest_field_surrogate_strict_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "manifest.json"
            payload = {
                "schema": SCHEMA_MANIFEST,
                "name": "unit-surrogate",
                "tasks": [],
                f"bad{LONE_SURROGATE}": 1,
            }
            manifest_path.write_text(json.dumps(payload), encoding="utf-8")
            rc = self._main_with_strict_stderr(
                ["check", "--manifest", str(manifest_path)]
            )
        self.assertEqual(rc, 2)
        stderr = self._strict_bytes.decode("utf-8")
        self.assertIn("error:", stderr)
        self.assertNotIn(LONE_SURROGATE, stderr)
        self.assertNotIn("Traceback", stderr)

    def test_run_written_path_with_surrogate_strict_stderr(self) -> None:
        # Успешный run: путь --out-dir с недекодируемым байтом (U+DCFF) не
        # должен ронять stderr-принт `written: ...` на strict-потоке.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = root / "manifest.json"
            manifest_path.write_text(
                json.dumps(_manifest_payload("task1")), encoding="utf-8"
            )
            results = [
                {
                    "id": "task1",
                    "leg": leg,
                    "passed": True,
                    "patch": f"--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+{leg}\n",
                }
                for leg in ("baseline", "retrieved")
            ]
            fixtures_path = root / "fixtures.json"
            fixtures_path.write_text(
                json.dumps({"schema": SCHEMA_FIXTURES, "results": results}),
                encoding="utf-8",
            )
            out_dir = root / os.fsdecode(b"out-\xff")
            raw_out = io.BytesIO()
            strict_out = io.TextIOWrapper(
                raw_out, encoding="utf-8", errors="strict"
            )
            try:
                with contextlib.redirect_stderr(strict_out), contextlib.redirect_stdout(
                    io.StringIO()
                ):
                    rc = main([
                        "run",
                        "--manifest", str(manifest_path),
                        "--fixtures", str(fixtures_path),
                        "--out-dir", str(out_dir),
                    ])
                strict_out.flush()
            finally:
                strict_out.detach()
            stderr = raw_out.getvalue().decode("utf-8")
            self.assertEqual(rc, 0, stderr)
            self.assertIn("written:", stderr)
            self.assertNotIn("\udcff", stderr)
            self.assertIn("\ufffd", stderr)
            self.assertNotIn("Traceback", stderr)


if __name__ == "__main__":
    unittest.main()
