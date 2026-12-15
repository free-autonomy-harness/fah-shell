"""Stage C workflow `fah-shell / memory-publish`: manual publish, fail-closed.

Проверяется статически (yaml-структура workflow):
- только workflow_dispatch, permissions только contents:read;
- concurrency fah-shell-memory-publish без отмены;
- work_repo валидируется (owner/repo + владелец совпадает) до токенов;
- GH-токен — App token существующего pattern, scoped ровно на целевой
  репозиторий и только contents:write + pull-requests:write;
- checkout целевого репозитория — этим токеном в work-checkout без
  persisted credentials;
- publish запускается по bundled-схеме этого репозитория (без лишних
  publisher-флагов и без модели), PR создаётся, но не принимается;
- upload содержит только report.json и quarantine/ на 30 дней.

И динамически: shell-валидация inputs реально принимает/отвергает
случаи (ловит битые regex), черновик репозитория — пустой список уроков.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WF = ROOT / ".github" / "workflows" / "memory-publish.yml"
DRAFT = ROOT / "memory" / "draft.json"
DEFAULT_WORK_REPO = "free-autonomy-harness/fah-work"


class MemoryPublishWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))
        self.job = self.doc["jobs"]["publish"]
        self.steps = self.job["steps"]

    def _step(self, name: str) -> dict:
        matches = [step for step in self.steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

    def test_only_manual_dispatch(self) -> None:
        self.assertEqual(set(self.on), {"workflow_dispatch"})
        for trigger in ("schedule", "pull_request", "push", "repository_dispatch"):
            self.assertNotIn(trigger, self.on)

    def test_permissions_are_contents_read_only(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertIn(self.job.get("permissions"), (None, {"contents": "read"}))

    def test_inputs_contract_is_work_repo_only(self) -> None:
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"work_repo"})
        self.assertTrue(inputs["work_repo"]["required"])
        self.assertEqual(inputs["work_repo"]["type"], "string")
        self.assertEqual(inputs["work_repo"]["default"], DEFAULT_WORK_REPO)
        self.assertEqual(
            inputs["work_repo"]["default"], "free-autonomy-harness/fah-work"
        )
        self.assertNotIn("harness-work", self.text)

    def test_inputs_and_secrets_not_interpolated_into_run_scripts(self) -> None:
        for step in self.steps:
            run = step.get("run") or ""
            self.assertNotIn("${{ inputs.", run, step.get("name"))
            self.assertNotIn("${{ secrets.", run, step.get("name"))
        # Секреты — только существующий App-токен; GITHUB_TOKEN/NVIDIA не
        # вводятся и в run-скрипты не интерполируются.
        self.assertEqual(
            set(re.findall(r"secrets\.([A-Za-z0-9_]+)", self.text)),
            {"APP_ID", "APP_PRIVATE_KEY"},
        )
        self.assertNotIn("secrets.GITHUB_TOKEN", self.text)
        self.assertNotIn("${{ github.token }}", self.text)
        self.assertNotIn("NVIDIA_API_KEY", self.text)

    def test_concurrency_and_job_bounds(self) -> None:
        self.assertEqual(
            self.doc["concurrency"]["group"], "fah-shell-memory-publish"
        )
        self.assertEqual(self.doc["concurrency"]["cancel-in-progress"], False)
        self.assertEqual(self.job["runs-on"], "ubuntu-latest")
        self.assertEqual(self.job["timeout-minutes"], 15)

    def test_checkouts_without_persisted_credentials(self) -> None:
        checkouts = [s for s in self.steps if s.get("uses") == "actions/checkout@v4"]
        self.assertEqual(len(checkouts), 2)
        for checkout in checkouts:
            self.assertEqual(checkout["with"]["persist-credentials"], False)

    def test_app_token_is_write_scoped_to_work_repo_only(self) -> None:
        token = self._step("Work write token")
        self.assertEqual(token["uses"], "actions/create-github-app-token@v2")
        self.assertEqual(
            token["with"],
            {
                "app-id": "${{ secrets.APP_ID }}",
                "private-key": "${{ secrets.APP_PRIVATE_KEY }}",
                "owner": "${{ github.repository_owner }}",
                "repositories": "${{ steps.work.outputs.name }}",
                "permission-contents": "write",
                "permission-pull-requests": "write",
            },
        )
        writes = [k for k in token["with"] if k.startswith("permission-")]
        self.assertEqual(
            writes, ["permission-contents", "permission-pull-requests"]
        )

    def test_work_checkout_uses_app_token_with_not_persisted_credentials(self) -> None:
        work_checkouts = [
            s for s in self.steps if (s.get("with") or {}).get("path") == "work-checkout"
        ]
        self.assertEqual(len(work_checkouts), 1)
        checkout = work_checkouts[0]
        self.assertEqual(checkout["uses"], "actions/checkout@v4")
        self.assertEqual(
            checkout["with"],
            {
                "repository": "${{ inputs.work_repo }}",
                "token": "${{ steps.work-write.outputs.token }}",
                "path": "work-checkout",
                "persist-credentials": False,
            },
        )

    def test_input_validation_is_fail_closed(self) -> None:
        run = self._step("Validate inputs")["run"]
        self.assertIn(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", run)
        self.assertIn('".."', run)
        self.assertIn("$REPO_OWNER/", run)
        # Валидация идёт до создания write-токена и checkout целевого репо.
        names = [step.get("name") for step in self.steps]
        self.assertLess(
            names.index("Validate inputs"), names.index("Work write token")
        )

    def test_validate_step_shell_accepts_and_rejects(self) -> None:
        """Динамическая проверка shell-валидации (ловит битые regex)."""
        script_text = self._step("Validate inputs")["run"]
        base = {
            "WORK_REPO": DEFAULT_WORK_REPO,
            "REPO_OWNER": "free-autonomy-harness",
        }
        cases = [
            ({}, 0),
            ({"WORK_REPO": "free-autonomy-harness/other-repo"}, 0),
            ({"WORK_REPO": "other/fah-work"}, 1),
            ({"WORK_REPO": "../evil"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/../x"}, 1),
            ({"WORK_REPO": "free-autonomy-harness"}, 1),
            ({"WORK_REPO": ""}, 1),
            ({"WORK_REPO": "free-autonomy-harness/fah-work; echo x"}, 1),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "validate.sh"
            script.write_text(script_text, encoding="utf-8")
            for overrides, want_rc in cases:
                with self.subTest(overrides=overrides):
                    env = {**os.environ, **base, **overrides}
                    proc = subprocess.run(
                        ["bash", str(script)],
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    self.assertEqual(proc.returncode == 0, want_rc == 0, proc.stderr)

    def test_publish_step_uses_bundled_schema_without_extra_flags(self) -> None:
        publish = self._step("Validate draft and publish snapshot")
        run = publish["run"]
        self.assertIn("scripts/publish_lessons.py publish", run)
        self.assertIn('--draft memory/draft.json', run)
        self.assertIn('--snapshot work-checkout/memory/published.json', run)
        self.assertIn('--quarantine quarantine', run)
        self.assertIn('--report report.json', run)
        self.assertNotIn("--work-scripts", run)
        self.assertNotIn("--model", run)
        self.assertNotIn("--work-scripts", self.text)
        self.assertNotIn("--model", self.text)
        self.assertFalse(publish.get("env"))
        # Черновик этого репозитория существует и пуст на старте Stage C.
        self.assertEqual(
            json.loads(DRAFT.read_text(encoding="utf-8")), {"lessons": []}
        )

    def test_pr_create_only_no_merge_no_push_to_main(self) -> None:
        pr = self._step("Open PR with new snapshot")
        run = pr["run"]
        self.assertEqual(
            pr["env"]["GH_TOKEN"], "${{ steps.work-write.outputs.token }}"
        )
        self.assertIn('gh pr create --repo "$WORK_REPO"', run)
        self.assertIn('--base main --head "$BRANCH"', run)
        self.assertIn('--title "memory: publish lessons snapshot ${VERSION}"', run)
        self.assertIn("--body-file pr-body.md", run)
        self.assertNotIn("gh pr merge", run)
        self.assertNotIn("gh pr merge", self.text)
        self.assertIn('git checkout -b "$BRANCH"', run)
        push_lines = [line for line in run.splitlines() if "git push" in line]
        self.assertEqual(len(push_lines), 1)
        self.assertIn('"$BRANCH"', push_lines[0])
        self.assertNotIn("main", push_lines[0])
        # Тексты PR-body (stage C): источник, счётчики и ручной merge.
        self.assertIn(
            "Доверенная публикация structured memory (fah-shell / memory-publish).",
            run,
        )
        self.assertIn("Добавлено уроков:", run)
        self.assertIn("Snapshot version:", run)
        self.assertIn("memory/EXPERIENCE.md", run)
        self.assertIn("PR не мержится автоматически", run)
        # Noop-гард: без добавленных уроков и изменений PR не открывается.
        self.assertIn('[ "$ADDED" = "0" ] && [ "$CHANGED" = "0" ]', run)

    def test_upload_contains_only_report_and_quarantine_retention_30(self) -> None:
        upload = self._step("Upload publish report and quarantine artifacts")
        self.assertEqual(upload["uses"], "actions/upload-artifact@v4")
        self.assertEqual(upload.get("if"), "${{ always() }}")
        paths = [
            line.strip() for line in upload["with"]["path"].splitlines() if line.strip()
        ]
        self.assertEqual(paths, ["report.json", "quarantine/"])
        self.assertEqual(upload["with"]["if-no-files-found"], "warn")
        self.assertEqual(upload["with"]["retention-days"], 30)
        self.assertIn("memory-publish-", upload["with"]["name"])


if __name__ == "__main__":
    unittest.main()
