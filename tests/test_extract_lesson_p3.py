"""P3 №4+№5 post-merge аудита fah-shell: extract_lesson.py.

№4: redact_obj/redact_text не ловят KEY=value не из env (NVIDIA_API_KEY=hunter2)
    в facts/quarantine. Канон quarantine (publish_lessons.redact_quarantine_*:
    env-секреты + паттерны + _ENV_ASSIGNMENT + redact_by_secret_key) применяется
    к facts и карантину.
№5: facts-путь не должен падать трейсбеком на не-UTF8/огромном int в meta,
    NaN в meta (facts.json обязан быть строгим JSON), surrogate в meta/карантине,
    --facts-out каталог/карантин-путь-файл → IsADirectoryError/OSError с
    аккуратной ошибкой `error:`, без traceback.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import extract_lesson as extractor  # noqa: E402
from tests.test_extract_lesson import (  # noqa: E402
    META,
    RUN_ID,
    write_artifact,
)


def _clean_meta() -> dict:
    return json.loads(json.dumps(META))


class FactsCanonicalRedactionTest(unittest.TestCase):
    """№4: KEY=value не из env маскируется в facts полным каноном."""

    def test_key_value_not_in_env_is_redacted_in_all_facts_fields(self) -> None:
        # "hunter2" отсутствует в os.environ: старый redact_obj пропускал.
        meta = _clean_meta()
        meta["error"] = "call failed: NVIDIA_API_KEY=hunter2 rejected"
        meta["files"] = ["src/NVIDIA_API_KEY=hunter2.tsx", "src/main.tsx"]
        meta["attempts"] = [
            {
                "kind": "route",
                "route": "minimax",
                "model": "m",
                "exit": 1,
                "duration_s": 1.0,
                "error": "TOKEN=supersecret",
                "verify": [
                    {
                        "name": "unit-tests",
                        "ok": False,
                        "duration_s": 1.0,
                        "error": "DB_PASSWORD=leak123",
                    }
                ],
            }
        ]
        run = {
            "name": "agent sandbox SECRET=runsecret",
            "conclusion": "success",
            "run_started_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:05:00Z",
        }
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact, run_id=RUN_ID, run=run)
        blob = json.dumps(facts)
        for raw in ("hunter2", "supersecret", "leak123", "runsecret"):
            self.assertNotIn(raw, blob)
        self.assertIn("NVIDIA_API_KEY=***", facts["error"])
        self.assertTrue(facts["files"][0].startswith("src/NVIDIA_API_KEY=***"))
        self.assertEqual(facts["files"][1], "src/main.tsx")
        self.assertIn("TOKEN=***", facts["attempts"][0]["error"])
        self.assertIn("DB_PASSWORD=***", facts["verify_evidence"][0]["error"])
        self.assertIn("SECRET=***", facts["run_name"])

    def test_normal_facts_are_byte_identical(self) -> None:
        # Норма: очистка не меняет ни байта facts.json (sha256 зафиксирован).
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            facts = extractor.build_facts(artifact, run_id=RUN_ID)
            path = Path(tmp) / "facts.json"
            extractor.write_json_atomic(path, facts)
            raw = path.read_bytes()
        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "eef272f5f850510bd0fb964dc063c20b74d4efcba84a9b60144518c038d72a3f",
        )


class QuarantineCanonicalRedactionTest(unittest.TestCase):
    """№4: канон quarry применяется и к карантинной записи."""

    def test_key_value_not_in_env_is_redacted_in_quarantine(self) -> None:
        raw = {
            "id": "bad-key",
            "symptom": "NVIDIA_API_KEY=hunter2 rejected",
            "cause": "TOKEN=supersecret",
            "action": "open https://example.invalid/x",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = extractor.quarantine_lesson(
                raw, "bad DB_PASSWORD=leak123", Path(tmp) / "q"
            )
            blob = Path(path).read_text(encoding="utf-8")
        for secret in ("hunter2", "supersecret", "leak123"):
            self.assertNotIn(secret, blob)
        self.assertIn("NVIDIA_API_KEY=***", blob)
        self.assertIn("DB_PASSWORD=***", blob)
        self.assertIn("[url-redacted]", blob)
        # Обычные значения не превращаются в маску.
        payload = json.loads(blob)
        self.assertEqual(payload["lesson"]["id"], "bad-key")
        self.assertIn("rejected", payload["lesson"]["symptom"])


class FactsPathHardeningTest(unittest.TestCase):
    """№5: враждебный meta/facts-out → аккуратная ошибка без traceback."""

    @staticmethod
    def _cli(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "extract_lesson.py"), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_non_utf8_meta_cli_is_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_bytes(b'{"target": "\xff"}')
            proc = self._cli([
                "--artifact-dir", str(artifact),
                "--facts-out", str(Path(tmp) / "facts.json"),
            ])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("UnicodeDecodeError", proc.stderr)

    def test_oversized_int_meta_cli_is_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_bytes(
                b'{"target": "sandbox", "subagents": {"calls": '
                + b"9" * 5000
                + b"}}"
            )
            proc = self._cli([
                "--artifact-dir", str(artifact),
                "--facts-out", str(Path(tmp) / "facts.json"),
            ])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_nan_in_meta_facts_is_strict_json(self) -> None:
        # raw NaN в meta.json принимается json.loads; в facts.json его быть не должно.
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_bytes(
                b'{"target": "sandbox", "issue": 1, "status": "success", '
                b'"attempts": [{"kind": "route", "duration_s": NaN}], '
                b'"subagents": {"calls": NaN, "failed": 0}}'
            )
            facts_path = Path(tmp) / "facts.json"
            proc = self._cli([
                "--artifact-dir", str(artifact),
                "--facts-out", str(facts_path),
            ])
            raw = facts_path.read_text(encoding="utf-8") if facts_path.exists() else ""
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("NaN", raw)
        self.assertNotIn("Infinity", raw)
        if raw:
            json.loads(
                raw,
                parse_constant=lambda token: (_ for _ in ()).throw(
                    AssertionError(f"non-standard JSON constant {token}")
                ),
            )

    def test_surrogate_in_meta_cli_no_traceback(self) -> None:
        meta = _clean_meta()
        meta["target"] = "\ud800"
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            proc = self._cli([
                "--artifact-dir", str(artifact),
                "--facts-out", str(Path(tmp) / "facts.json"),
            ])
            facts_exists = (Path(tmp) / "facts.json").exists()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(facts_exists)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("\\ud800", proc.stdout)

    def test_surrogate_in_quarantine_written_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = extractor.quarantine_lesson(
                {"id": "\ud800", "symptom": "NVIDIA_API_KEY=hunter2"},
                "bad",
                Path(tmp) / "q",
            )
            blob = Path(path).read_text(encoding="utf-8")
        self.assertIn("\\ud800", blob)
        self.assertNotIn("hunter2", blob)

    def test_facts_out_is_directory_is_extract_error_not_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            out_dir = Path(tmp) / "outdir"
            out_dir.mkdir()
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor.write_json_atomic(out_dir, {"x": 1})
            self.assertIn("cannot write JSON", str(raised.exception))
            with self.assertRaises(extractor.ExtractError):
                extractor.collect_facts(
                    artifact_dir=artifact, facts_out=out_dir
                )
            proc = self._cli([
                "--artifact-dir", str(artifact),
                "--facts-out", str(out_dir),
            ])
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error:", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("IsADirectoryError", proc.stderr)

    def test_quarantine_dir_is_file_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "q"
            blocker.write_text("not a dir", encoding="utf-8")
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor.quarantine_lesson(
                    {"id": "x", "symptom": "bad"}, "bad", blocker
                )
            self.assertIn("cannot write quarantine", str(raised.exception))

    def test_cli_last_resort_catches_oserror_without_traceback(self) -> None:
        # NUL в пути: OSError/ValueError из pathlib доходит до main и не печатает
        # traceback; ошибка редактируется каноном.
        meta = _clean_meta()
        meta["error"] = "NVIDIA_API_KEY=hunter2"
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = extractor.main([
                    "--artifact-dir", str(artifact),
                    "--facts-out", "\x00bad",
                ])
        self.assertEqual(rc, 1)
        self.assertIn("error:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
