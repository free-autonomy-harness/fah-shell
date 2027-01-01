"""Stage B workflow `fah-shell / memory-facts`: manual facts-only, fail-closed.

Проверяется статически (yaml-структура workflow):
- только workflow_dispatch, permissions только contents:read;
- inputs не интерполируются в run-скрипты, а идут через env;
- GH_TOKEN — только read-only App token существующего pattern
  (core/lessons facts-путь): permission-actions: read и ничего больше;
- Q2-ключи NVIDIA (allowlist чётных NVIDIA_API_KEY_2..16, без toJSON(secrets)
  и без Q1 NVIDIA_API_KEY) видны ровно одному отдельному opt-in шагу, который
  без живого Q2-ключа падает через scripts/key_select.py до вызова CLI;
- facts-шаг не передаёт --model; публикация/запись в репо отсутствует;
- upload содержит только redacted facts/report из memory-stage-out/.

И CLI-контур (subprocess/in-process, без сети):
- facts-only по умолчанию пишет redacted facts и не создаёт draft,
  модель не вызывается даже при присутствующем ключе;
- явный model opt-in без ключа — fail-closed, draft не создан.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import extract_lesson as extractor  # noqa: E402

WF = ROOT / ".github" / "workflows" / "memory-facts.yml"
SCRIPT = ROOT / "scripts" / "extract_lesson.py"
FAKE_SECRET = "nvapi-testsecret-0123456789abcdef0123"

RUN_ID = "46933134418"
TARGET = "sandbox"
ISSUE = 13

META = {
    "target": TARGET,
    "issue": ISSUE,
    "base_sha": "fa5168a1c0de",
    "created_at": "2026-12-08T10:00:00+00:00",
    "status": "success",
    "route": "minimax",
    "provider": "nvidia",
    "model": "minimaxai/minimax-m3.1-flash",
    "files": ["src/main.tsx"],
    "error": None,
    "attempts": [
        {
            "kind": "route",
            "route": "minimax",
            "model": "minimaxai/minimax-m3.1-flash",
            "exit": 0,
            "duration_s": 120.0,
            "error": None,
            "verify": [
                {"name": "unit-tests", "ok": True, "duration_s": 12.3, "error": None}
            ],
        },
    ],
    "subagents": {"calls": 1, "failed": 0},
}


def write_artifact(directory: Path, meta=None) -> Path:
    artifact = directory / "harness-output"
    artifact.mkdir(parents=True, exist_ok=True)
    (artifact / "meta.json").write_text(
        json.dumps(meta if meta is not None else META, ensure_ascii=False),
        encoding="utf-8",
    )
    (artifact / "route-minimax-answer.md").write_text(
        "Собран бандл, страница отдаёт dist.", encoding="utf-8"
    )
    return artifact


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("NVIDIA_API_KEY", "SUBQ_API_KEY"))
        and k not in ("GH_TOKEN", "GITHUB_TOKEN")
    }
    env.update(extra or {})
    return env


class MemoryFactsWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))
        self.job = self.doc["jobs"]["facts"]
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
        self.assertNotIn("contents: write", self.text)
        self.assertNotIn("pull-requests:", self.text)
        self.assertNotIn("issues:", self.text)
        self.assertNotIn("id-token:", self.text)

    def test_inputs_contract_matches_extract_lesson(self) -> None:
        inputs = self.on["workflow_dispatch"]["inputs"]
        self.assertTrue(inputs["run_id"]["required"])
        self.assertEqual(inputs["run_id"]["type"], "string")
        self.assertFalse(inputs["work_repo"]["required"])
        self.assertEqual(
            extractor.DEFAULT_WORK_REPO,
            "free-autonomy-harness/fah-work",
        )
        # A-39: workflow-дефолт пуст, work собирается из owner репо в env.
        self.assertEqual(inputs["work_repo"]["default"], "")
        self.assertEqual(inputs["use_model"]["type"], "boolean")
        self.assertEqual(inputs["use_model"]["default"], False)
        self.assertEqual(inputs["model"]["type"], "string")
        self.assertEqual(inputs["model"]["default"], extractor.DEFAULT_MODEL)

    def test_inputs_and_secrets_not_interpolated_into_run_scripts(self) -> None:
        for step in self.steps:
            run = step.get("run") or ""
            self.assertNotIn("${{ inputs.", run, step.get("name"))
            self.assertNotIn("${{ secrets.", run, step.get("name"))
        # Новые secret-имена не выдумываются: GH_TOKEN — не secret,
        # а шаговый output App-токена существующего pattern.
        self.assertNotIn("secrets.GH_TOKEN", self.text)
        self.assertNotIn("secrets.GITHUB_TOKEN", self.text)
        self.assertNotIn("${{ github.token }}", self.text)

    def test_checkout_without_persisted_credentials(self) -> None:
        checkouts = [
            s for s in self.steps if (s.get("uses") or "").startswith("actions/checkout@")
        ]
        self.assertEqual(len(checkouts), 1)
        self.assertEqual(checkouts[0]["with"]["persist-credentials"], False)

    def test_app_token_is_read_only_existing_pattern(self) -> None:
        token = self._step("Work read token")
        self.assertRegex(token["uses"], r"^actions/create-github-app-token@[0-9a-f]{40}$")
        self.assertEqual(
            token["with"],
            {
                "app-id": "${{ secrets.APP_ID }}",
                "private-key": "${{ secrets.APP_PRIVATE_KEY }}",
                "owner": "${{ github.repository_owner }}",
                "repositories": "${{ steps.work.outputs.name }}",
                "permission-actions": "read",
            },
        )
        writes = [k for k in token["with"] if k.startswith("permission-")]
        self.assertEqual(writes, ["permission-actions"])

    def test_gh_token_comes_only_from_app_token_step(self) -> None:
        values = [
            step["env"]["GH_TOKEN"]
            for step in self.steps
            if "GH_TOKEN" in (step.get("env") or {})
        ]
        self.assertEqual(
            values, ["${{ steps.work-read.outputs.token }}"] * 2
        )

    def test_nvidia_secret_only_in_separate_model_step(self) -> None:
        self.assertNotIn("tojson(secrets)", self.text.lower())
        secret_steps = [
            step
            for step in self.steps
            if any(k.startswith("NVIDIA_API_KEY") for k in (step.get("env") or {}))
        ]
        self.assertEqual(len(secret_steps), 1)
        model_step = secret_steps[0]
        self.assertEqual(model_step["name"], "Extract lesson draft (model opt-in)")
        env = model_step["env"]
        expected_q2 = [f"NVIDIA_API_KEY_{n}" for n in range(2, 17, 2)]
        actual_nvidia = [k for k in env if k.startswith("NVIDIA_API_KEY")]
        self.assertEqual(actual_nvidia, expected_q2)
        for key in expected_q2:
            self.assertEqual(env[key], f"${{{{ secrets.{key} }}}}")
        self.assertNotIn("NVIDIA_API_KEY", env)
        self.assertIn("inputs.use_model", model_step.get("if", ""))
        facts = self._step("Facts from run (no model)")
        self.assertFalse(
            any(k.startswith("NVIDIA_API_KEY") for k in (facts.get("env") or {}))
        )
        self.assertFalse(
            any(k.startswith("NVIDIA_API_KEY") for k in (self.job.get("env") or {}))
        )
        self.assertNotIn("if", facts)

    def test_model_step_fails_closed_before_cli(self) -> None:
        run = self._step("Extract lesson draft (model opt-in)")["run"]
        guard = run.index("scripts/key_select.py select")
        cli = run.index("scripts/extract_lesson.py")
        self.assertLess(guard, cli)
        self.assertIn("--provider nvidia", run)
        self.assertIn("--queue service", run)
        self.assertIn("--config fah.config.yml", run)
        self.assertIn("--model \"$MODEL_NAME\"", run)

    def test_q2_key_selector_rejects_q1_and_accepts_q2_without_leaking_value(self) -> None:
        base_env = clean_env()
        q1_only = {
            **base_env,
            "NVIDIA_API_KEY": FAKE_SECRET,
            "NVIDIA_API_KEY_3": FAKE_SECRET,
        }
        fail_proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "key_select.py"),
                "select",
                "--provider",
                "nvidia",
                "--queue",
                "service",
                "--discriminator",
                RUN_ID,
                "--config",
                str(ROOT / "fah.config.yml"),
            ],
            capture_output=True,
            text=True,
            env=q1_only,
        )
        self.assertNotEqual(fail_proc.returncode, 0)
        self.assertNotIn(FAKE_SECRET, fail_proc.stdout + fail_proc.stderr)

        q2_env = {**base_env, "NVIDIA_API_KEY_4": FAKE_SECRET}
        ok_proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "key_select.py"),
                "select",
                "--provider",
                "nvidia",
                "--queue",
                "service",
                "--discriminator",
                RUN_ID,
                "--config",
                str(ROOT / "fah.config.yml"),
            ],
            capture_output=True,
            text=True,
            env=q2_env,
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
        self.assertEqual(ok_proc.stdout.strip(), "NVIDIA_API_KEY_4")
        self.assertNotIn(FAKE_SECRET, ok_proc.stdout + ok_proc.stderr)

    def test_facts_step_is_facts_only(self) -> None:
        run = self._step("Facts from run (no model)")["run"]
        self.assertIn("scripts/extract_lesson.py", run)
        self.assertIn('--run-id "$RUN_ID"', run)
        self.assertIn('--work-repo "$WORK_REPO"', run)
        self.assertIn('--facts-out "$MEMORY_STAGE_OUT/facts.json"', run)
        self.assertNotIn("--model", run)
        self.assertNotIn("--out ", run)
        self.assertNotIn("--quarantine", run)

    def test_model_outputs_stay_outside_tracked_paths(self) -> None:
        run = self._step("Extract lesson draft (model opt-in)")["run"]
        self.assertIn('--out "$MEMORY_STAGE_OUT/draft.json"', run)
        self.assertIn('--quarantine "$MEMORY_STAGE_OUT/quarantine"', run)
        self.assertNotIn("memory/", self.text)
        self.assertNotIn('Path("memory/quarantine")', self.text)

    def test_no_publish_or_repo_write_surface(self) -> None:
        for token in (
            "publish_lessons",
            "git push",
            "git commit",
            "gh pr create",
            "--snapshot",
            "memory/published",
            "EXPERIENCE.md",
        ):
            self.assertNotIn(token, self.text)

    def test_input_validation_is_fail_closed(self) -> None:
        run = self._step("Validate inputs")["run"]
        self.assertIn(r"^[0-9]+$", run)
        self.assertIn(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", run)
        self.assertIn('".."', run)
        self.assertIn("$REPO_OWNER/", run)
        self.assertIn("use_model=true", run)
        # Точный класс символов: `\-` внутри ERE-скобок ломает матч `/`.
        self.assertIn(r"^[A-Za-z0-9][A-Za-z0-9_./-]*$", run)

    def test_validate_step_shell_accepts_and_rejects(self) -> None:
        """Динамическая проверка shell-валидации (ловит битые regex)."""
        script_text = self._step("Validate inputs")["run"]
        base = {
            "RUN_ID": RUN_ID,
            "WORK_REPO": extractor.DEFAULT_WORK_REPO,
            "REPO_OWNER": "free-autonomy-harness",
            "USE_MODEL": "false",
            "MODEL_NAME": "",
        }
        cases = [
            ({}, 0),
            ({"USE_MODEL": "true", "MODEL_NAME": extractor.DEFAULT_MODEL}, 0),
            ({"USE_MODEL": "true", "MODEL_NAME": ""}, 1),
            ({"USE_MODEL": "true", "MODEL_NAME": "x; rm -rf /"}, 1),
            ({"RUN_ID": "12a"}, 1),
            ({"RUN_ID": ""}, 1),
            ({"WORK_REPO": "other/fah-work"}, 1),
            ({"WORK_REPO": "../evil"}, 1),
            ({"WORK_REPO": "free-autonomy-harness/../x"}, 1),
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

    def test_upload_contains_only_redacted_facts_and_reports(self) -> None:
        upload = self._step("Upload redacted facts/report artifacts")
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        paths = [
            line.strip() for line in upload["with"]["path"].splitlines() if line.strip()
        ]
        self.assertEqual(
            paths,
            [
                "memory-stage-out/facts.json",
                "memory-stage-out/report.json",
                "memory-stage-out/model-report.json",
            ],
        )
        self.assertEqual(upload["with"]["if-no-files-found"], "warn")
        self.assertEqual(upload["with"]["retention-days"], 30)
        joined = "\n".join(paths)
        self.assertNotIn("draft", joined)
        self.assertNotIn("quarantine", joined)
        self.assertNotIn("harness-output", joined)
        self.assertNotIn("meta.json", joined)

    def test_readme_stage_b_contract_is_accurate(self) -> None:
        # memory-facts.yml теперь в main (stage C merge): README описывает
        # реальный файл, а «inputs только через env» относится к shell.
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        flat = " ".join(readme.split())
        self.assertIn("`.github/workflows/memory-facts.yml`", flat)
        self.assertIn("в shell-скрипты inputs идут только через `env`", flat)
        self.assertNotIn("все inputs идут в шаги только через `env`", flat)

    def test_job_bounds(self) -> None:
        self.assertEqual(self.job["runs-on"], "ubuntu-latest")
        self.assertEqual(self.job["timeout-minutes"], 30)
        self.assertEqual(self.job["env"]["MEMORY_STAGE_OUT"], "memory-stage-out")
        self.assertEqual(self.doc["concurrency"]["group"], "fah-shell-memory-facts")
        self.assertEqual(self.doc["concurrency"]["cancel-in-progress"], False)


class MemoryFactsCliTest(unittest.TestCase):
    """CLI-контур stage B: subprocess даёт exit-код шага workflow."""

    def _run_cli(
        self, args: list[str], *, cwd: Path, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            cwd=str(cwd),
            env=env,
        )

    def test_facts_only_default_without_key_writes_redacted_facts_no_draft(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = json.loads(json.dumps(META))
            meta["error"] = f"auth failed: {FAKE_SECRET}"
            artifact = write_artifact(root, meta=meta)
            facts_out = root / "memory-stage-out" / "facts.json"
            facts_out.parent.mkdir()
            proc = self._run_cli(
                [
                    "--artifact-dir", str(artifact),
                    "--facts-out", str(facts_out),
                ],
                cwd=root,
                env=clean_env(),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["mode"], "facts")
            blob = facts_out.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SECRET, blob)
            self.assertIn("***", blob)
            self.assertFalse((root / "draft.json").exists())
            self.assertFalse((root / "memory").exists())

    def test_facts_only_never_calls_model_even_with_key_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            facts_out = Path(tmp) / "facts.json"
            with mock.patch.object(
                extractor,
                "call_nvidia",
                side_effect=AssertionError("model must not be called"),
            ), mock.patch.dict(
                os.environ,
                {"NVIDIA_API_KEY": FAKE_SECRET, "NVIDIA_API_KEY_2": FAKE_SECRET},
                clear=False,
            ):
                code = extractor.main(
                    ["--artifact-dir", str(artifact), "--facts-out", str(facts_out)]
                )
            self.assertEqual(code, 0)
            self.assertTrue(facts_out.exists())

    def test_model_opt_in_without_key_fails_closed_no_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            proc = self._run_cli(
                [
                    "--artifact-dir", str(artifact),
                    "--out", str(draft),
                    "--model",
                ],
                cwd=root,
                env=clean_env(),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("NVIDIA_API_KEY", proc.stderr)
            self.assertFalse(draft.exists())

    def test_model_opt_in_without_key_never_calls_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("NVIDIA_API_KEY", "SUBQ_API_KEY"))
            }
            with mock.patch.object(
                extractor,
                "post_json",
                side_effect=AssertionError("API must not be called without key"),
            ), mock.patch.dict(os.environ, env, clear=True):
                code = extractor.main(
                    [
                        "--artifact-dir", str(artifact),
                        "--out", str(draft),
                        "--model",
                    ]
                )
            self.assertEqual(code, 1)
            self.assertFalse(draft.exists())


if __name__ == "__main__":
    unittest.main()
