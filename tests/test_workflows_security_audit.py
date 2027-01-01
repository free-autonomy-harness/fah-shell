"""Security audit invariants for all .github/workflows/*.yml files."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
RUN_EVENT_INJECTION_RE = re.compile(r"\$\{\{\s*(?:github\.event\.|inputs\.)")
TOJSON_SECRETS_RE = re.compile(r"toJSON\(\s*secrets\s*\)", re.IGNORECASE)


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert files, f"no workflow files found in {WORKFLOWS_DIR}"
    return files


class WorkflowsSecurityAuditTest(unittest.TestCase):
    """Verify supply-chain and security invariants on all workflow files."""

    def test_all_actions_pinned_to_full_40_char_sha(self) -> None:
        for wf in _workflow_files():
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
            jobs = doc.get("jobs") or {}
            self.assertTrue(jobs, f"{wf.name}: missing jobs")
            for job_name, job in jobs.items():
                for idx, step in enumerate(job.get("steps") or ()):
                    uses = step.get("uses")
                    if not uses:
                        continue
                    with self.subTest(workflow=wf.name, job=job_name, step=idx, uses=uses):
                        self.assertRegex(
                            uses,
                            SHA_PIN_RE,
                            f"{wf.name} job={job_name} step={idx} must pin action to 40-char SHA: {uses}",
                        )

    def test_minimal_permissions(self) -> None:
        for wf in _workflow_files():
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
            with self.subTest(workflow=wf.name):
                self.assertEqual(
                    doc.get("permissions"),
                    {"contents": "read"},
                    f"{wf.name}: top-level permissions must be minimal (contents: read)",
                )
                for job_name, job in (doc.get("jobs") or {}).items():
                    self.assertNotIn(
                        "permissions",
                        job,
                        f"{wf.name} job={job_name}: unexpected job-level permissions override",
                    )

    def test_no_event_or_input_interpolation_in_run_blocks(self) -> None:
        for wf in _workflow_files():
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
            for job_name, job in (doc.get("jobs") or {}).items():
                for idx, step in enumerate(job.get("steps") or ()):
                    run = step.get("run")
                    if not run:
                        continue
                    with self.subTest(workflow=wf.name, job=job_name, step=idx):
                        self.assertIsNone(
                            RUN_EVENT_INJECTION_RE.search(run),
                            f"{wf.name} job={job_name} step={idx}: unsafe expression in run block",
                        )

    def test_no_tojson_secrets(self) -> None:
        for wf in _workflow_files():
            text = wf.read_text(encoding="utf-8")
            with self.subTest(workflow=wf.name):
                self.assertIsNone(
                    TOJSON_SECRETS_RE.search(text),
                    f"{wf.name}: toJSON(secrets) is forbidden",
                )

    def test_all_jobs_have_timeout_minutes(self) -> None:
        for wf in _workflow_files():
            doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
            for job_name, job in (doc.get("jobs") or {}).items():
                with self.subTest(workflow=wf.name, job=job_name):
                    timeout = job.get("timeout-minutes")
                    self.assertIsInstance(
                        timeout,
                        int,
                        f"{wf.name} job={job_name}: timeout-minutes must be an int",
                    )
                    self.assertGreater(
                        timeout,
                        0,
                        f"{wf.name} job={job_name}: timeout-minutes must be > 0",
                    )


if __name__ == "__main__":
    unittest.main()
