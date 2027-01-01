"""Аудит 2026-12-19: workflow_dispatch-джобы с секретами пиннятся на main.

`workflow_dispatch` исполняет workflow-файл выбранного ref, поэтому job,
который читает секреты (App token, NVIDIA_API_KEY), должен иметь
job-level guard: dispatch разрешён только с default branch.

Честная граница: guard -- defense-in-depth, а не граница безопасности.
`workflow_dispatch` исполняет workflow выбранного ref, и guard лишь не даёт
секрето-читающим job'ам стартовать вне default branch. Настоящей границей
был бы environment с deployment branch policy (как
memory-publish: `environment: memory-publish`).

Проверяется статически (yaml-структура workflow):
- точный guard на `lab` (harness2-lab.yml) и `facts` (memory-facts.yml);
- оба файла парсятся как YAML и имеют ровно один триггер workflow_dispatch
  (точное множество, а не blocklist: pull_request_target тоже должен ловиться);
- каждый job во всех workflow (*.yml и *.yaml), где встречаются `secrets.`
  (с учётом workflow-level env), имеет ref-guard на полный `refs/heads/main`
  (memory-publish уже был защищён — не ослаблен);
- шаги `actions/create-github-app-token` лежат внутри защищённого job;
- guard стоит на job, а не на отдельном step;
- исключение (PR-только wake merge-train в test.yml): job, достижимый
  ТОЛЬКО на `pull_request` (guard требует `github.event_name ==
  'pull_request'`), недоступен через workflow_dispatch ни с какого ref;
  для него проверяется точный PR-guard (same-repo + always()), а не
  refs/heads/main.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"

# Единый паттерн: только default branch (dispatch-only workflow).
GUARD = "github.ref == 'refs/heads/main'"

# Аудит: job → workflow, где guard обязателен (секреты/App token внутри).
NEEDS_GUARD = {
    "harness2-lab.yml": "lab",
    "memory-facts.yml": "facts",
}

# PR-только job'ы с секретами: недостижимы через workflow_dispatch, поэтому
# вместо ref-guard'а на main проверяется точный guard (same-repo PR + always).
PR_ONLY_SECRET_JOBS = {
    ("test.yml", "wake"): (
        "always() && github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository"
    ),
}


def workflow_paths() -> list[Path]:
    return sorted({*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")})


def load_workflow(name: str) -> dict:
    doc = yaml.safe_load((WORKFLOW_DIR / name).read_text(encoding="utf-8"))
    return doc if isinstance(doc, dict) else {}


def jobs(doc: dict) -> dict:
    raw = doc.get("jobs") or {}
    return {
        name: job if isinstance(job, dict) else {}
        for name, job in raw.items()
    }


def secret_payload(doc: dict, job: dict) -> str:
    # Workflow-level env наследуется каждым job: секрет там тоже требует guard.
    return json.dumps({"workflow_env": doc.get("env"), "job": job})


class WorkflowDispatchRefGuardTest(unittest.TestCase):
    def test_needs_guard_jobs_have_exact_guard(self) -> None:
        for name, job_name in NEEDS_GUARD.items():
            with self.subTest(workflow=name, job=job_name):
                doc = load_workflow(name)
                self.assertEqual(doc["jobs"][job_name]["if"], GUARD)

    def test_workflows_parse_as_yaml_and_stay_manual_dispatch(self) -> None:
        for name in NEEDS_GUARD:
            with self.subTest(workflow=name):
                doc = load_workflow(name)
                self.assertIsInstance(doc, dict)
                on = doc.get("on", doc.get(True))
                self.assertEqual(set(on), {"workflow_dispatch"})

    def test_every_secret_bearing_job_is_ref_guarded(self) -> None:
        # Аудит всего каталога: job, читающий secrets.* (включая
        # workflow-level env), без guard на refs/heads/main недопустим.
        # memory-publish уже имеет более строгий guard (только main).
        checked = 0
        for path in workflow_paths():
            doc = load_workflow(path.name)
            for job_name, job in jobs(doc).items():
                if "secrets." not in secret_payload(doc, job):
                    continue
                checked += 1
                with self.subTest(workflow=path.name, job=job_name):
                    guard = job.get("if") or ""
                    pr_only = PR_ONLY_SECRET_JOBS.get((path.name, job_name))
                    if pr_only is not None:
                        # PR-только job: workflow_dispatch его не запускает;
                        # точный guard проверяется, чтобы его нельзя было снять.
                        self.assertEqual(guard, pr_only)
                        continue
                    self.assertIn(GUARD, guard)
                    # Нельзя полагаться на github.ref_name вместо полного ref.
                    self.assertNotIn("ref_name", guard)
        self.assertGreaterEqual(checked, 3)  # lab + facts + publish

    def test_app_token_steps_live_inside_guarded_jobs(self) -> None:
        found = 0
        for path in workflow_paths():
            doc = load_workflow(path.name)
            for job_name, job in jobs(doc).items():
                for step in job.get("steps") or []:
                    if not str(step.get("uses", "")).startswith(
                        "actions/create-github-app-token"
                    ):
                        continue
                    found += 1
                    with self.subTest(workflow=path.name, job=job_name):
                        guard = job.get("if") or ""
                        pr_only = PR_ONLY_SECRET_JOBS.get((path.name, job_name))
                        if pr_only is not None:
                            self.assertEqual(guard, pr_only)
                            continue
                        self.assertIn(GUARD, guard)
        self.assertGreaterEqual(found, 2)  # memory-facts + memory-publish

    def test_guard_is_job_level_not_step_level(self) -> None:
        for name, job_name in NEEDS_GUARD.items():
            with self.subTest(workflow=name):
                doc = load_workflow(name)
                for step in doc["jobs"][job_name]["steps"]:
                    step_if = step.get("if") or ""
                    self.assertNotIn("github.ref", step_if, step.get("name"))
                    self.assertNotIn("refs/heads/main", step_if, step.get("name"))

    def test_memory_publish_existing_guard_and_environment_not_weakened(self) -> None:
        job = load_workflow("memory-publish.yml")["jobs"]["publish"]
        self.assertEqual(job["if"], GUARD)
        self.assertEqual(job["environment"], "memory-publish")


if __name__ == "__main__":
    unittest.main()
