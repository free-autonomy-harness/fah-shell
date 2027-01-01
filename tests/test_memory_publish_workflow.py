"""Stage C workflow `fah-shell / memory-publish`: manual publish, fail-closed.

Проверяется статически (yaml-структура workflow):
- только workflow_dispatch, permissions только contents:read;
- F2: job-level guard только на refs/heads/main и декларация
  environment memory-publish (настройки environment — owner-only,
  тест проверяет только декларацию в workflow);
- concurrency fah-shell-memory-publish без отмены;
- work_repo валидируется (owner/repo + `..` + allowlist ровно
  `<owner>/fah-work`, case-insensitive) до токенов;
- GH-токен — App token существующего pattern, scoped ровно на целевой
  репозиторий и только contents:write + pull-requests:write;
- checkout целевого репозитория — этим токеном в work-checkout без
  persisted credentials;
- publish запускается по bundled-схеме этого репозитория (без лишних
  publisher-флагов и без модели), PR создаётся, но не принимается;
- upload содержит только report.json и quarantine/ на 30 дней;
- F7: Open PR стартует с `set -euo pipefail`, все счётчики (включая
  TOTAL) fail-closed, `gh pr create` не подавляется;
- P4 №11: токен не попадает в argv `git push` (URL без credentials,
  GIT_ASKPASS-скрипт 0700 читает GH_TOKEN из env), битый published.json
  валит шаг (без `|| echo 0`);
- §5.9: body печатает `GC удалено уроков` (gc.removed) и `Конфликты id`
  (conflicts); отсутствующие поля — явные нули/«нет данных», не падение.
- F1/F2 (fuzz): lone surrogate в строковом id экранируется при печати
  (не UnicodeEncodeError), пустой id печатается как `''`, а не «нет».

И динамически: shell-валидация inputs реально принимает/отвергает
случаи (ловит битые regex), `bash -n` проходит по каждому run-блоку,
черновик несёт мигрированные из fah-core уроки.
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

    def test_only_manual_and_repo_dispatch(self) -> None:
        # Manual dispatch preserved; auto-chain uses repository_dispatch from fah-work.
        self.assertEqual(set(self.on), {"workflow_dispatch", "repository_dispatch"})
        self.assertEqual(self.on["repository_dispatch"]["types"], ["lessons-extract-ready"])
        for trigger in ("schedule", "pull_request", "push", "workflow_run"):
            self.assertNotIn(trigger, self.on)

    def test_f2_job_guard_is_main_ref_and_environment_declaration(self) -> None:
        # F2 (§2.1/§2.3): точный job-level guard на полный ref main и
        # декларация environment memory-publish.
        self.assertEqual(self.job["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("ref_name", self.job["if"])
        self.assertEqual(self.job["environment"], "memory-publish")
        # Guard стоит на job, не на step: ни у одного шага нет if с
        # ref-условием (шаг upload с always() сюда не относится).
        for step in self.steps:
            step_if = step.get("if") or ""
            self.assertNotIn("github.ref", step_if, step.get("name"))
            self.assertNotIn("refs/heads/main", step_if, step.get("name"))
        # Честная граница (§2.2): настройки environment (deployment branch
        # policy только main, required reviewers, environment secrets)
        # задаёт только владелец в GitHub UI/API — код их не создаёт и не
        # проверяет. Этот тест проверяет лишь декларацию в workflow; если
        # environment ещё не создан/настроен, GitHub создаст его при первом
        # запуске без защиты, и guard остаётся defense-in-depth от
        # случайного запуска, а не границей безопасности (workflow_dispatch
        # исполняет workflow-файл выбранного ref).

    def test_permissions_are_contents_read_only(self) -> None:
        self.assertEqual(self.doc["permissions"], {"contents": "read"})
        self.assertIn(self.job.get("permissions"), (None, {"contents": "read"}))

    def test_inputs_contract_preserves_work_repo_and_adds_artifact_mode(self) -> None:
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(
            set(inputs),
            {"work_repo", "draft_source", "artifact_run_id", "artifact_name", "source_repo"},
        )
        self.assertFalse(inputs["work_repo"]["required"])
        self.assertEqual(inputs["work_repo"]["type"], "string")
        # A-39: workflow-дефолт пуст, work собирается из owner репо в env.
        self.assertEqual(inputs["work_repo"]["default"], "")
        # local mode is the default (backward-compat).
        self.assertEqual(inputs["draft_source"]["default"], "local")
        self.assertEqual(inputs["draft_source"]["options"], ["local", "artifact"])
        self.assertEqual(inputs["artifact_run_id"]["default"], "")
        self.assertEqual(inputs["artifact_name"]["default"], "")
        self.assertEqual(inputs["source_repo"]["default"], "")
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

    def test_publish_job_is_guarded_to_main_branch(self) -> None:
        # Настройки environment (deployment branch policy, required
        # reviewers, environment secrets) проверяет владелец в UI/API;
        # тест проверяет только декларацию в workflow. Guard не является
        # границей безопасности: workflow_dispatch запускает workflow-файл
        # из выбранного ref.
        self.assertEqual(self.job["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("ref_name", self.job["if"])
        # Guard стоит на job, а не на step.
        for step in self.steps:
            self.assertNotIn("github.ref", step.get("if") or "", step.get("name"))

    def test_publish_job_declares_memory_publish_environment(self) -> None:
        self.assertEqual(self.job["environment"], "memory-publish")

    def test_checkouts_without_persisted_credentials(self) -> None:
        checkouts = [
            s for s in self.steps if (s.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertEqual(len(checkouts), 2)
        for checkout in checkouts:
            self.assertEqual(checkout["with"]["persist-credentials"], False)

    def test_app_token_is_write_scoped_to_work_repo_only(self) -> None:
        local = self._step("Work write token (local)")
        artifact = self._step("Work write token (artifact)")
        self.assertEqual(local.get("id"), "work-write-local")
        self.assertEqual(artifact.get("id"), "work-write-artifact")
        self.assertEqual(local.get("if"), "steps.draft.outputs.mode != 'artifact'")
        self.assertEqual(artifact.get("if"), "steps.draft.outputs.mode == 'artifact'")
        for step in (local, artifact):
            self.assertRegex(step["uses"], r"^actions/create-github-app-token@[0-9a-f]{40}$")
            self.assertEqual(step["with"]["app-id"], "${{ secrets.APP_ID }}")
            self.assertEqual(step["with"]["private-key"], "${{ secrets.APP_PRIVATE_KEY }}")
            self.assertEqual(step["with"]["owner"], "${{ github.repository_owner }}")
            self.assertEqual(step["with"]["repositories"], "${{ steps.work.outputs.name }}")
            self.assertEqual(step["with"]["permission-contents"], "write")
            self.assertEqual(step["with"]["permission-pull-requests"], "write")
        # NIT-2: actions:read only for artifact mode (download from fah-work).
        self.assertNotIn("permission-actions", local["with"])
        self.assertEqual(
            [k for k in local["with"] if k.startswith("permission-")],
            ["permission-contents", "permission-pull-requests"],
        )
        self.assertEqual(artifact["with"]["permission-actions"], "read")
        self.assertEqual(
            [k for k in artifact["with"] if k.startswith("permission-")],
            ["permission-contents", "permission-pull-requests", "permission-actions"],
        )

    def test_work_checkout_uses_app_token_with_not_persisted_credentials(self) -> None:
        work_checkouts = [
            s for s in self.steps if (s.get("with") or {}).get("path") == "work-checkout"
        ]
        self.assertEqual(len(work_checkouts), 1)
        checkout = work_checkouts[0]
        self.assertRegex(checkout["uses"], r"^actions/checkout@[0-9a-f]{40}$")
        self.assertEqual(
            checkout["with"],
            {
                "repository": "${{ steps.work.outputs.repo }}",
                "token": "${{ steps.work-write-artifact.outputs.token || steps.work-write-local.outputs.token }}",
                "path": "work-checkout",
                "persist-credentials": False,
            },
        )

    def test_artifact_mode_downloads_draft_from_work_run(self) -> None:
        step = self._step("Download draft artifact")
        self.assertEqual(step.get("if"), "steps.draft.outputs.mode == 'artifact'")
        self.assertRegex(step["uses"], r"^actions/download-artifact@[0-9a-f]{40}$")
        self.assertEqual(
            step["with"],
            {
                "name": "${{ steps.draft.outputs.artifact_name }}",
                "run-id": "${{ steps.draft.outputs.artifact_run_id }}",
                "repository": "${{ steps.draft.outputs.source_repo }}",
                "github-token": "${{ steps.work-write-artifact.outputs.token }}",
                "path": "artifact-draft",
            },
        )

    def test_resolve_draft_source_defaults_to_local_and_supports_dispatch(self) -> None:
        step = self._step("Resolve draft source")
        env = step["env"]
        self.assertEqual(env["EVENT_NAME"], "${{ github.event_name }}")
        self.assertEqual(env["INPUT_DRAFT_SOURCE"], "${{ inputs.draft_source || '' }}")
        self.assertEqual(env["PAYLOAD_ARTIFACT_RUN_ID"], "${{ github.event.client_payload.artifact_run_id || '' }}")
        self.assertEqual(env["PAYLOAD_ARTIFACT_NAME"], "${{ github.event.client_payload.artifact_name || '' }}")
        self.assertEqual(env["PAYLOAD_SOURCE_REPO"], "${{ github.event.client_payload.work_repo || '' }}")
        run = step["run"]
        self.assertIn('mode="local"', run)
        self.assertIn('draft_path="memory/draft.json"', run)
        self.assertIn('draft_path="artifact-draft/draft.json"', run)
        self.assertIn('lessons-extract-ready', self.text)


    def test_resolve_work_repo_step_exposes_canonical_outputs(self) -> None:
        step = self._step("Resolve work repo name")
        self.assertEqual(step["id"], "work")
        self.assertEqual(
            step["env"],
            {
                "WORK_REPO": "${{ inputs.work_repo || github.event.client_payload.work_repo || format('{0}/fah-work', github.repository_owner) }}",
                "REPO_OWNER": "${{ github.repository_owner }}",
            },
        )
        run = step["run"]
        # F3: оба выхода канонические и считаются из REPO_OWNER, а не из
        # сырого input: repo=<owner-lower>/fah-work, name=fah-work.
        self.assertIn('repo=${REPO_OWNER,,}/fah-work', run)
        self.assertIn('name=fah-work', run)
        self.assertIn('>> "$GITHUB_OUTPUT"', run)
        self.assertNotIn("WORK_REPO", run)
        self.assertNotIn("${{ inputs.", run)
        self.assertNotIn("${{ github.event.", run)

    def test_resolve_step_dynamic_outputs_are_canonical_lowercase(self) -> None:
        """F3: реальный GITHUB_OUTPUT, case-variant входа → lower-case owner."""
        run = self._step("Resolve work repo name")["run"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "resolve.sh"
            script.write_text(run, encoding="utf-8")
            github_output = root / "github-output"
            github_output.touch()
            env = {
                **os.environ,
                "REPO_OWNER": "Free-Autonomy-Harness",
                "WORK_REPO": "FREE-AUTONOMY-HARNESS/FAH-WORK",
                "GITHUB_OUTPUT": str(github_output),
            }
            proc = subprocess.run(
                ["bash", str(script)], capture_output=True, text=True, env=env
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [
                line
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if line
            ]
            self.assertEqual(
                lines,
                ["repo=free-autonomy-harness/fah-work", "name=fah-work"],
            )

    def test_downstream_steps_use_resolved_outputs_not_raw_inputs(self) -> None:
        # inputs.work_repo попадает в workflow только через env шагов
        # Validate/Resolve; все downstream-шаги используют outputs Resolve.
        for name in ("Work write token (local)", "Work write token (artifact)"):
            token = self._step(name)["with"]
            self.assertEqual(token["repositories"], "${{ steps.work.outputs.name }}")
        checkout = [
            s for s in self.steps if (s.get("with") or {}).get("path") == "work-checkout"
        ][0]
        self.assertEqual(
            checkout["with"]["repository"], "${{ steps.work.outputs.repo }}"
        )
        pr = self._step("Open PR with new snapshot")
        self.assertEqual(pr["env"]["WORK_REPO"], "${{ steps.work.outputs.repo }}")
        # После шага Resolve сырой input больше нигде не используется.
        resolve_at = self.steps.index(self._step("Resolve work repo name"))
        for step in self.steps[resolve_at + 1 :]:
            self.assertNotIn(
                "${{ inputs.work_repo }}", json.dumps(step), step.get("name")
            )

    def test_input_validation_is_fail_closed(self) -> None:
        run = self._step("Validate inputs")["run"]
        self.assertIn(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", run)
        self.assertIn('".."', run)
        # F3: allowlist ровно <owner>/fah-work, сравнение case-insensitive.
        self.assertIn('"${WORK_REPO,,}" != "${REPO_OWNER,,}/fah-work"', run)
        # Валидация идёт до создания write-токена и checkout целевого репо.
        names = [step.get("name") for step in self.steps]
        self.assertLess(
            names.index("Validate inputs"), names.index("Work write token (local)")
        )
        self.assertLess(
            names.index("Validate inputs"), names.index("Work write token (artifact)")
        )

    def test_validate_step_env_is_pinned(self) -> None:
        """T50-нит: env шага Validate запинен (сырой input/payload только здесь)."""
        self.assertEqual(
            self._step("Validate inputs")["env"],
            {
                "WORK_REPO": "${{ inputs.work_repo || github.event.client_payload.work_repo || format('{0}/fah-work', github.repository_owner) }}",
                "REPO_OWNER": "${{ github.repository_owner }}",
            },
        )

    def test_validate_step_shell_accepts_and_rejects(self) -> None:
        """Динамическая проверка shell-валидации (ловит битые regex/allowlist)."""
        script_text = self._step("Validate inputs")["run"]
        base = {
            "WORK_REPO": DEFAULT_WORK_REPO,
            "REPO_OWNER": "free-autonomy-harness",
        }
        cases = [
            # accept: ровно <owner>/fah-work, case-insensitive.
            ({}, 0),
            ({"WORK_REPO": "FREE-AUTONOMY-HARNESS/FAH-WORK"}, 0),
            ({"WORK_REPO": "Free-Autonomy-Harness/Fah-Work"}, 0),
            # reject: другой репозиторий/владелец, лишние сегменты, обход.
            ({"WORK_REPO": "free-autonomy-harness/other-repo"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/harness-work"}, 1),
            ({"WORK_REPO": "other/fah-work"}, 1),
            ({"WORK_REPO": "../evil"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/../x"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/fah-work/extra"}, 1),
            ({"WORK_REPO": "free-autonomy-harness"}, 1),
            ({"WORK_REPO": ""}, 1),
            ({"WORK_REPO": "free-autonomy-harness/fah-work; echo x"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/fah work"}, 1),
        ]
        # Реальные inputs GitHub Actions строковые: динамические кейсы
        # передают только строки (boolean/number сюда не попадают).
        self.assertIsInstance(base["WORK_REPO"], str)
        self.assertIsInstance(base["REPO_OWNER"], str)
        for overrides, _ in cases:
            for value in overrides.values():
                self.assertIsInstance(value, str)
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
        # Draft path comes from resolved draft source (local default = memory/draft.json).
        self.assertIn('--draft "$DRAFT_PATH"', run)
        self.assertIn('--snapshot work-checkout/memory/published.json', run)
        self.assertIn('--quarantine quarantine', run)
        self.assertIn('--report report.json', run)
        self.assertNotIn("--work-scripts", run)
        self.assertNotIn("--model", run)
        self.assertNotIn("--work-scripts", self.text)
        self.assertNotIn("--model", self.text)
        self.assertEqual(publish.get("env"), {"DRAFT_PATH": "${{ steps.draft.outputs.draft_path }}"})
        # Default local mode keeps using the in-repo draft.
        draft_step = self._step("Resolve draft source")
        self.assertIn('draft_path="memory/draft.json"', draft_step["run"])
        # Черновик этого репозитория несёт мигрированные из fah-core уроки
        # (migrated draft lessons, byte-for-byte как в fah-core).
        draft = json.loads(DRAFT.read_text(encoding="utf-8"))
        self.assertEqual(
            [lesson["id"] for lesson in draft["lessons"]],
            ["pages-source-only-deploy", "route-failure-keeps-work"],
        )

    def test_pr_create_only_no_merge_no_push_to_main(self) -> None:
        pr = self._step("Open PR with new snapshot")
        run = pr["run"]
        self.assertEqual(
            pr["env"]["GH_TOKEN"],
            "${{ steps.work-write-artifact.outputs.token || steps.work-write-local.outputs.token }}",
        )
        # Step fail-closed: явный set -euo pipefail первой строкой скрипта,
        # ошибка gh pr create не подавляется и валит шаг.
        self.assertEqual(run.strip().splitlines()[0], "set -euo pipefail")
        gh_block = run[run.index("gh pr create") :]
        self.assertNotIn("||", gh_block)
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

    def test_open_pr_step_strict_shell_all_counters_fail_closed(self) -> None:
        """F7 + P4 №11: строгий shell, все счётчики fail-closed без fallback.

        §6 предполагал `gh pr create … || echo`; живой контракт fail-closed
        (коммит 6fbf0ae) сохранён намеренно и проверяется выше отдельным
        тестом. P4 №11: `TOTAL=… || echo 0` убран — битый/отсутствующий
        published.json валит шаг, а не подменяется нулём.
        """
        run = self._step("Open PR with new snapshot")["run"]
        self.assertEqual(run.strip().splitlines()[0], "set -euo pipefail")
        total_lines = [
            line for line in run.splitlines() if line.strip().startswith("TOTAL=")
        ]
        self.assertEqual(len(total_lines), 1)
        self.assertNotIn("||", total_lines[0])
        self.assertNotIn("/dev/null", total_lines[0])
        # ADDED/VERSION/QUARANTINED/WITH_CONTRAST/GC_REMOVED/CONFLICTS
        # намеренно без fallback: битый report.json валит шаг, частичный PR
        # не публикуется. Отсутствие полей обрабатывается внутри python
        # (явные нули/«нет данных»), а не shell-fallback'ом.
        for var in (
            "ADDED",
            "VERSION",
            "QUARANTINED",
            "WITH_CONTRAST",
            "GC_REMOVED",
            "CONFLICTS",
            "TOTAL",
        ):
            lines = [
                line
                for line in run.splitlines()
                if line.strip().startswith(f"{var}=")
            ]
            self.assertEqual(len(lines), 1, var)
            self.assertNotIn("||", lines[0], var)

    def test_no_token_in_git_push_argv_and_askpass_is_used(self) -> None:
        """P4 №11: токен не в URL/argv; только GIT_ASKPASS из env."""
        step = self._step("Open PR with new snapshot")
        run = step["run"]
        self.assertNotIn("x-access-token:${GH_TOKEN}", run)
        self.assertNotIn("x-access-token:$GH_TOKEN", run)
        self.assertNotIn("${GH_TOKEN}@", run)
        self.assertNotIn("$GH_TOKEN@", run)
        for line in run.splitlines():
            if "git push" in line:
                # В argv push нет ни токена, ни URL с credentials, ни
                # -c http.extraHeader (тоже виден в /proc/<pid>/cmdline).
                self.assertNotIn("GH_TOKEN", line)
                self.assertNotIn("x-access-token", line)
                self.assertNotIn("@", line)
                self.assertNotIn("extraHeader", line)
                self.assertNotIn("extraheader", line)
        # Askpass-скрипт создаётся 0700 во временном каталоге, токен
        # читается скриптом из env; git push идёт на URL без credentials.
        self.assertIn("GIT_ASKPASS", run)
        self.assertIn("GIT_TERMINAL_PROMPT=0", run)
        self.assertIn('"https://github.com/${WORK_REPO}.git"', run)
        self.assertIn("mktemp -d", run)
        self.assertIn("chmod 700", run)
        self.assertIn("trap 'rm -rf \"$ASKPASS_DIR\"' EXIT", run)
        self.assertIn('"${GH_TOKEN:?}"', run)

    def test_open_pr_step_push_uses_askpass_without_token_in_argv(self) -> None:
        """Функционально: подставной git видит argv без токена и askpass из env."""
        run = self._step("Open PR with new snapshot")["run"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "work-checkout" / "memory").mkdir(parents=True)
        (root / "work-checkout" / "memory" / "EXPERIENCE.md").write_text("x\n")
        (root / "work-checkout" / "memory" / "published.json").write_text(
            json.dumps({"lessons": [{"id": "a"}]})
        )
        (root / "report.json").write_text(
            json.dumps(
                {
                    "added": ["lesson-1"],
                    "version_after": 2,
                    "quarantined": [],
                    "lessons_with_contrast": 1,
                }
            )
        )
        bindir = root / "bin"
        bindir.mkdir()
        capture = root / "capture"
        capture.mkdir()
        git_stub = """#!/bin/sh
if [ "$1" = "status" ]; then echo " M memory/published.json"; exit 0; fi
if [ "$1" = "push" ]; then
  printf '%s\\n' "$@" > "$CAPTURE/argv"
  printf '%s' "$GIT_ASKPASS" > "$CAPTURE/askpass_path"
  printf '%s' "$GIT_TERMINAL_PROMPT" > "$CAPTURE/terminal_prompt"
  stat -c '%a' "$GIT_ASKPASS" > "$CAPTURE/askpass_mode"
  "$GIT_ASKPASS" "Username for 'https://github.com': " > "$CAPTURE/username"
  "$GIT_ASKPASS" "Password for 'https://x-access-token@github.com': " > "$CAPTURE/password"
fi
exit 0
"""
        for name, body in {"git": git_stub, "gh": "#!/bin/sh\nexit 0\n"}.items():
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        script = root / "open-pr.sh"
        script.write_text(run, encoding="utf-8")
        secret = "ghs_SUPERSECRET123"
        env = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "WORK_REPO": DEFAULT_WORK_REPO,
            "GH_TOKEN": secret,
            "CAPTURE": str(capture),
            "GITHUB_OUTPUT": str(root / "gh-output"),
        }
        proc = subprocess.run(
            ["bash", str(script)], cwd=root, capture_output=True, text=True, env=env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = (capture / "argv").read_text(encoding="utf-8")
        # Токен не попал ни в один argv-аргумент git push.
        self.assertNotIn(secret, argv)
        self.assertNotIn("x-access-token", argv)
        self.assertIn("push\n", argv)
        self.assertIn("https://github.com/free-autonomy-harness/fah-work.git", argv)
        self.assertEqual(
            (capture / "terminal_prompt").read_text(encoding="utf-8"), "0"
        )
        self.assertEqual((capture / "askpass_mode").read_text(encoding="utf-8").strip(), "700")
        self.assertEqual(
            (capture / "username").read_text(encoding="utf-8").strip(),
            "x-access-token",
        )
        self.assertEqual(
            (capture / "password").read_text(encoding="utf-8").strip(), secret
        )
        # Временный askpass-каталог убран trap'ом после шага.
        askpass_path = Path((capture / "askpass_path").read_text(encoding="utf-8"))
        self.assertTrue(str(askpass_path).startswith("/"))
        self.assertFalse(askpass_path.exists())

    def test_open_pr_step_fails_on_broken_published_json(self) -> None:
        """P4 №11: битый/отсутствующий published.json валит шаг (fail-closed)."""
        cases = {
            "broken json": "{not json",
            "missing lessons": json.dumps({"version": 1}),
            "wrong lessons type": json.dumps({"lessons": 5}),
            "empty file": "",
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                proc, body = self._run_open_pr_step(
                    gh_rc=0, published_text=text
                )
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(body, "")

    def test_every_run_block_is_valid_bash(self) -> None:
        """F7: `bash -n` по каждому run-блоку workflow."""
        run_steps = [step for step in self.steps if step.get("run")]
        self.assertTrue(run_steps)
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "step.sh"
            for step in run_steps:
                with self.subTest(step=step.get("name")):
                    script.write_text(step["run"], encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-n", str(script)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)

    def _run_open_pr_step(
        self,
        gh_rc: int,
        report: dict | None = None,
        report_text: str | None = None,
        git_changed: bool = True,
        published_text: str | None = None,
    ) -> tuple[subprocess.CompletedProcess, str]:
        """Прогнать run-блок Open PR со стабами git/gh.

        Возвращает (proc, pr-body.md): body пуст, если шаг упал до записи.
        """
        run = self._step("Open PR with new snapshot")["run"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "work-checkout" / "memory").mkdir(parents=True)
        (root / "work-checkout" / "memory" / "EXPERIENCE.md").write_text("x\n")
        (root / "work-checkout" / "memory" / "published.json").write_text(
            json.dumps({"lessons": []}) if published_text is None else published_text
        )
        if report_text is not None:
            (root / "report.json").write_text(report_text, encoding="utf-8")
        else:
            (root / "report.json").write_text(
                json.dumps(
                    report
                    if report is not None
                    else {
                        "added": ["lesson-1"],
                        "version_after": 2,
                        "quarantined": [],
                        "lessons_with_contrast": 1,
                    }
                )
            )
        bindir = root / "bin"
        bindir.mkdir()
        git_stub = "#!/bin/sh\n"
        if git_changed:
            git_stub += 'if [ "$1" = "status" ]; then echo " M memory/published.json"; fi\n'
        git_stub += "exit 0\n"
        stubs = {
            "git": git_stub,
            "gh": f"#!/bin/sh\nexit {gh_rc}\n",
        }
        for name, body in stubs.items():
            stub = bindir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        script = root / "open-pr.sh"
        script.write_text(run, encoding="utf-8")
        # Литеральный env шага (без ${{ }} выражений) применяется как в
        # реальном workflow: F1-фикс PYTHONIOENCODING проверяется именно
        # через объявление шага, а не только через окружение теста.
        step_env = {
            key: value
            for key, value in (self._step("Open PR with new snapshot").get("env") or {}).items()
            if isinstance(value, str) and "${{" not in value
        }
        env = {
            **os.environ,
            **step_env,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "WORK_REPO": DEFAULT_WORK_REPO,
            "GH_TOKEN": "test-token",
            "GITHUB_OUTPUT": str(root / "gh-output"),
        }
        proc = subprocess.run(
            ["bash", str(script)], cwd=root, capture_output=True, text=True, env=env
        )
        body_file = root / "pr-body.md"
        body = body_file.read_text(encoding="utf-8") if body_file.exists() else ""
        return proc, body

    def test_pr_create_failure_fails_the_step(self) -> None:
        """gh pr create не подавляется: ненулевой rc валит шаг, а не «echo»."""
        proc, _ = self._run_open_pr_step(gh_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        # Успешный путь по-прежнему проходит.
        proc_ok, _ = self._run_open_pr_step(gh_rc=0)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)

    def test_open_pr_body_reports_gc_and_conflicts_from_report(self) -> None:
        """§5.9: body читает gc.removed и conflicts из report.json."""
        run = self._step("Open PR with new snapshot")["run"]
        self.assertIn("GC_REMOVED=", run)
        self.assertIn("CONFLICTS=", run)
        self.assertIn("r.get('gc')", run)
        self.assertIn("g.get('removed')", run)
        self.assertIn("r.get('conflicts')", run)
        self.assertIn('- GC удалено уроков: ${GC_REMOVED}', run)
        self.assertIn('- Конфликты id: ${CONFLICTS}', run)

    def test_open_pr_body_prints_gc_and_conflict_ids(self) -> None:
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
            "gc": {
                "removed": ["old-1", "old-2"],
                "kept_by_reason": {"retention": ["keep-1"]},
            },
            "conflicts": ["dup-1"],
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("- GC удалено уроков: 2 (ids: old-1, old-2)", body)
        self.assertIn("- Конфликты id: 1 (ids: dup-1)", body)

    def test_open_pr_body_gc_only_run_still_prints_gc_line(self) -> None:
        """GC-only PR (0 добавлений, снапшот изменён) печатает GC-строку."""
        report = {
            "added": [],
            "version_after": 1,
            "quarantined": [],
            "lessons_with_contrast": 0,
            "gc": {"removed": ["old-1"], "kept_by_reason": {}},
            "conflicts": [],
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("- GC удалено уроков: 1 (ids: old-1)", body)
        self.assertIn("- Конфликты id: 0 (ids: нет)", body)

    def test_open_pr_body_missing_fields_use_explicit_defaults(self) -> None:
        """Старый report без gc/conflicts: нули и «нет данных», не падение."""
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("- GC удалено уроков: 0 (ids: нет данных)", body)
        self.assertIn("- Конфликты id: 0 (ids: нет данных)", body)

    def test_open_pr_body_wrong_type_fields_are_explicit_no_data(self) -> None:
        """T68 §5.9: неверные типы gc/removed/conflicts → «нет данных».

        Для каждой формы: шаг не падает, нет traceback, счётчик не выдуман
        (неверный список не превращается в «N (ids: ...)» через str()).
        """
        base = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
        }
        no_data = "0 (ids: нет данных)"
        cases = [
            ("gc null", {"gc": None}, no_data, no_data),
            ("gc string", {"gc": "garbage"}, no_data, no_data),
            ("gc list", {"gc": ["old-1"]}, no_data, no_data),
            ("removed string", {"gc": {"removed": "old-1"}}, no_data, no_data),
            ("removed dict", {"gc": {"removed": {"old-1": True}}}, no_data, no_data),
            ("removed number", {"gc": {"removed": 5}}, no_data, no_data),
            (
                "removed non-string element",
                {"gc": {"removed": ["old-1", {"x": 1}]}},
                no_data,
                no_data,
            ),
            ("removed null element", {"gc": {"removed": [None]}}, no_data, no_data),
            ("conflicts dict", {"conflicts": {"dup-1": True}}, no_data, no_data),
            ("conflicts string", {"conflicts": "dup-1"}, no_data, no_data),
            ("conflicts number", {"conflicts": 5}, no_data, no_data),
            (
                "conflicts non-string element",
                {"conflicts": ["dup-1", 2]},
                no_data,
                no_data,
            ),
            (
                "valid gc, wrong conflicts",
                {"gc": {"removed": ["old-1"]}, "conflicts": {"x": 1}},
                "1 (ids: old-1)",
                no_data,
            ),
            (
                "wrong gc, valid conflicts",
                {"gc": {"removed": 5}, "conflicts": ["dup-1"]},
                no_data,
                "1 (ids: dup-1)",
            ),
        ]
        for label, extra, want_gc, want_conflicts in cases:
            with self.subTest(label=label):
                proc, body = self._run_open_pr_step(gh_rc=0, report={**base, **extra})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                gc_lines = [
                    line
                    for line in body.splitlines()
                    if line.startswith("- GC удалено уроков:")
                ]
                conflict_lines = [
                    line for line in body.splitlines() if line.startswith("- Конфликты id:")
                ]
                self.assertEqual(gc_lines, [f"- GC удалено уроков: {want_gc}"])
                self.assertEqual(conflict_lines, [f"- Конфликты id: {want_conflicts}"])

    def test_open_pr_body_empty_gc_and_conflicts_lists(self) -> None:
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
            "gc": {"removed": [], "kept_by_reason": {}},
            "conflicts": [],
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("- GC удалено уроков: 0 (ids: нет)", body)
        self.assertIn("- Конфликты id: 0 (ids: нет)", body)

    def test_open_pr_step_pins_pyioencoding_for_unprintable_ids(self) -> None:
        """F1: шаг печатает отчёт с backslashreplace, а не падает на stdout."""
        env = self._step("Open PR with new snapshot")["env"]
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8:backslashreplace")

    def test_open_pr_body_lone_surrogate_id_is_escaped_not_fatal(self) -> None:
        """F1 (fuzz): lone surrogate проходит isinstance(str), но печатается.

        Без фикса print в UTF-8 stdout падает UnicodeEncodeError, шаг rc=1
        и pr-body.md не создаётся. С фиксом id экранируется как \\ud800.
        """
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
            "gc": {"removed": ["\ud800"]},
            "conflicts": ["\ud800"],
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(r"- GC удалено уроков: 1 (ids: \ud800)", body)
        self.assertIn(r"- Конфликты id: 1 (ids: \ud800)", body)

    def test_open_pr_body_empty_string_id_is_shown_explicitly(self) -> None:
        """F2: [""] → 1 (ids: ''), а не «1 (ids: нет)»; [] остаётся «нет»."""
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
            "gc": {"removed": [""]},
            "conflicts": ["", "dup-1"],
        }
        proc, body = self._run_open_pr_step(gh_rc=0, report=report)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("- GC удалено уроков: 1 (ids: '')", body)
        self.assertIn("- Конфликты id: 2 (ids: '', dup-1)", body)

    def test_open_pr_step_fails_on_broken_report(self) -> None:
        """Битый report.json валит шаг: GC/conflicts без fallback (§6)."""
        for broken in ("{not json", '{"added": ["lesson-1"]'):
            with self.subTest(report=broken):
                proc, body = self._run_open_pr_step(gh_rc=0, report_text=broken)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(body, "")

    def test_upload_contains_only_report_and_quarantine_retention_30(self) -> None:
        upload = self._step("Upload publish report and quarantine artifacts")
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        self.assertEqual(upload.get("if"), "${{ always() }}")
        paths = [
            line.strip() for line in upload["with"]["path"].splitlines() if line.strip()
        ]
        self.assertEqual(paths, ["report.json", "quarantine/"])
        self.assertEqual(upload["with"]["if-no-files-found"], "warn")
        self.assertEqual(upload["with"]["retention-days"], 30)
        self.assertIn("memory-publish-", upload["with"]["name"])

    def test_redact_report_step_precedes_upload_and_uses_shell_support(self) -> None:
        """P4 F5: report.json проходит redact-гейт перед upload в artifact."""
        names = [step.get("name") for step in self.steps]
        self.assertLess(
            names.index("Redact report artifact"),
            names.index("Upload publish report and quarantine artifacts"),
        )
        step = self._step("Redact report artifact")
        self.assertEqual(step.get("if"), "${{ always() }}")
        run = step["run"]
        self.assertEqual(run.strip().splitlines()[0], "set -euo pipefail")
        self.assertIn(
            "from scripts.publish_lessons import redact_quarantine_value",
            run,
        )
        self.assertIn("redact_quarantine_value(data)", run)
        self.assertIn('Path("report.json")', run)
        # Upload-инвариант зафиксирован комментарием у шага.
        self.assertIn("redacted report.json", self.text)

    def _run_redact_report_step(self, report_text: str | None) -> tuple[subprocess.CompletedProcess, Path, tempfile.TemporaryDirectory]:
        run = self._step("Redact report artifact")["run"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        script = root / "redact.sh"
        script.write_text(run, encoding="utf-8")
        if report_text is not None:
            (root / "report.json").write_text(report_text, encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.run(
            ["bash", str(script)], cwd=root, capture_output=True, text=True, env=env
        )
        return proc, root, tmp

    def test_redact_report_step_redacts_secret_values_and_keys(self) -> None:
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "gc": {"removed": ["old-1"], "kept_by_reason": {}},
            "conflicts": [],
            "error": "boom nvapi-testsecret-0123456789abcdef",
            "NVIDIA_API_KEY": "hunter2-plain-value",
        }
        proc, root, _ = self._run_redact_report_step(json.dumps(report))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        redacted_text = (root / "report.json").read_text(encoding="utf-8")
        redacted = json.loads(redacted_text)
        self.assertEqual(redacted["added"], ["lesson-1"])
        self.assertEqual(redacted["gc"], {"removed": ["old-1"], "kept_by_reason": {}})
        self.assertNotIn("nvapi-testsecret-0123456789abcdef", redacted_text)
        # redact-гейт использует полный канон quarantine: KEY=value-строка
        # не из env (NVIDIA_API_KEY=hunter2) тоже маскируется в ***.
        self.assertIn("***", redacted["error"])
        self.assertNotIn("hunter2", redacted["error"])
        self.assertEqual(redacted["NVIDIA_API_KEY"], "***")

    def test_redact_report_step_masks_env_assignment_not_in_env(self) -> None:
        """Nit: KEY=value не из окружения (NVIDIA_API_KEY=hunter2) → ***."""
        report = {
            "added": ["lesson-1"],
            "version_after": 2,
            "quarantined": [],
            "lessons_with_contrast": 1,
            "error": "auth failed: NVIDIA_API_KEY=hunter2",
            "echo": "config has db_password: s3cr3t-value, untouched_field=keepme",
        }
        proc, root, _ = self._run_redact_report_step(json.dumps(report))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        redacted_text = (root / "report.json").read_text(encoding="utf-8")
        redacted = json.loads(redacted_text)
        self.assertNotIn("hunter2", redacted_text)
        self.assertIn("NVIDIA_API_KEY=***", redacted["error"])
        self.assertNotIn("s3cr3t-value", redacted_text)
        self.assertIn("db_password: ***", redacted["echo"])
        self.assertIn("untouched_field=keepme", redacted["echo"])
        self.assertEqual(redacted["added"], ["lesson-1"])

    def test_redact_report_step_missing_report_is_noop(self) -> None:
        proc, root, _ = self._run_redact_report_step(None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((root / "report.json").exists())

    def test_redact_report_step_broken_json_fails_closed_removes_file(self) -> None:
        proc, root, _ = self._run_redact_report_step("{not json nvapi-testsecret-0123456789abcdef")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("nvapi-testsecret-0123456789abcdef", proc.stderr)
        self.assertFalse((root / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
