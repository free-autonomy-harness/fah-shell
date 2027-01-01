"""Workflow `fah-shell / harness2-lab`: безопасный benchmark и fail-closed artifacts."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "harness2-lab.yml"
SCRIPT = ROOT / "scripts" / "harness2_lab.sh"
INSTALL_CHECK = ROOT / "scripts" / "harness2_install_check.py"
REPORT = ROOT / "scripts" / "harness2_report.py"
CI_WF = ROOT / ".github" / "workflows" / "test.yml"
DEFAULT_LAB_DIR = ROOT / ".harness-state" / "harness2-lab"
FAKE_SECRET = "nvapi-testsecret-0123456789abcdef"


class Harness2LabWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))
        self.steps = self.doc["jobs"]["lab"]["steps"]

    def _step(self, name: str) -> dict:
        matches = [step for step in self.steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

    def test_only_manual_dispatch(self) -> None:
        self.assertIn("workflow_dispatch", self.on)
        self.assertNotIn("schedule", self.on)
        self.assertNotIn("pull_request", self.on)
        self.assertNotIn("push", self.on)

    def test_run_requires_confirm(self) -> None:
        self.assertIn("inputs.mode == 'run' && inputs.confirm != 'run-harness2'", self.text)
        self.assertIn("run-harness2", self.text)

    def test_bench_mode_requires_confirm(self) -> None:
        options = self.on["workflow_dispatch"]["inputs"]["mode"]["options"]
        self.assertIn("bench", options)
        self.assertIn("inputs.mode == 'bench' && inputs.confirm != 'bench-ab'", self.text)
        self.assertIn("bench-ab", self.text)

    def test_inputs_not_interpolated_into_run_script(self) -> None:
        # Вызов скрипта только через $MODE, не через inputs напрямую (CV103).
        self.assertIn('bash scripts/harness2_lab.sh "$MODE"', self.text)
        self.assertNotIn('bash scripts/harness2_lab.sh "${{ inputs.mode }}"', self.text)

    def test_q2_allowlist_selector_and_dynamic_model_key(self) -> None:
        q2_allowlist = [f"NVIDIA_API_KEY_{idx}" for idx in range(2, 17, 2)]
        q1_keys = {"NVIDIA_API_KEY"} | {
            f"NVIDIA_API_KEY_{idx}" for idx in range(1, 17, 2)
        }
        self.assertNotIn("toJSON(secrets)", self.text)
        self.assertNotIn("tojson(secrets)", self.text.lower())

        selector = self._step("Select NVIDIA Q2 key")
        self.assertEqual(selector["id"], "nvidia-key")
        self.assertEqual(
            selector["if"], "${{ inputs.mode == 'run' || inputs.mode == 'bench' }}"
        )
        env = selector["env"]
        self.assertEqual(
            [k for k in env if k.startswith("NVIDIA_API_KEY")], q2_allowlist
        )
        for q2_key in q2_allowlist:
            self.assertEqual(env[q2_key], f"${{{{ secrets.{q2_key} }}}}")
        for q1_key in q1_keys:
            self.assertNotIn(q1_key, env)
        self.assertEqual(env["RUN_ID"], "${{ github.run_id }}")
        self.assertNotIn("NVIDIA_API_KEY", self.doc["jobs"]["lab"].get("env") or {})

        for name, guard in (
            ("Harness² lab model run", "${{ inputs.mode == 'run' }}"),
            ("A/B benchmark model run", "${{ inputs.mode == 'bench' }}"),
        ):
            with self.subTest(step=name):
                step = self._step(name)
                self.assertEqual(step["if"], guard)
                step_env = step["env"]
                self.assertEqual(
                    step_env["NVIDIA_API_KEY"],
                    "${{ secrets[steps.nvidia-key.outputs.name] }}",
                )
                self.assertFalse(
                    any(k.startswith("NVIDIA_API_KEY_") for k in step_env)
                )
                self.assertEqual(
                    step_env["FAH_KEY_DISCRIMINATOR"], "${{ github.run_id }}"
                )

        setup_check = self._step("Harness² lab setup/check")
        self.assertFalse(
            any(k.startswith("NVIDIA_API_KEY") for k in (setup_check.get("env") or {}))
        )
        self.assertIn("inputs.mode != 'run' && inputs.mode != 'bench'", setup_check.get("if", ""))
        self.assertNotIn("HARNESS2_JUDGE_API_KEY", setup_check.get("env") or {})

    def test_selector_is_fail_closed_and_writes_only_name(self) -> None:
        run = self._step("Select NVIDIA Q2 key")["run"]
        self.assertIn("set -euo pipefail", run)
        self.assertIn("python3 scripts/key_select.py select", run)
        self.assertIn("--provider nvidia", run)
        self.assertIn("--queue service", run)
        self.assertIn('--discriminator "$RUN_ID"', run)
        self.assertIn("--config fah.config.yml", run)
        self.assertIn('echo "name=$name" >> "$GITHUB_OUTPUT"', run)
        self.assertIn("exit 1", run)
        for line in run.splitlines():
            if "$GITHUB_OUTPUT" in line:
                self.assertIn("name=$name", line)
        self.assertNotIn("toJSON", run)

    @staticmethod
    def _key_select_env(**extra: str) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("NVIDIA_API_KEY", "SUBQ_API_KEY"))
        }
        env.update(extra)
        return env

    def _key_select(
        self, env: dict[str, str], discriminator: str = "1"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "key_select.py"),
                "select",
                "--provider",
                "nvidia",
                "--queue",
                "service",
                "--discriminator",
                discriminator,
                "--config",
                str(ROOT / "fah.config.yml"),
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_q2_selector_auto_adds_even_key_4_without_leak(self) -> None:
        q1_only = self._key_select(
            self._key_select_env(
                NVIDIA_API_KEY=FAKE_SECRET,
                NVIDIA_API_KEY_1=FAKE_SECRET,
            ),
            discriminator="1",
        )
        self.assertNotEqual(q1_only.returncode, 0)
        self.assertEqual(q1_only.stdout.strip(), "")
        self.assertNotIn(FAKE_SECRET, q1_only.stdout + q1_only.stderr)

        auto_added = self._key_select(
            self._key_select_env(
                NVIDIA_API_KEY=FAKE_SECRET,
                NVIDIA_API_KEY_1=FAKE_SECRET,
                NVIDIA_API_KEY_4=FAKE_SECRET,
            ),
            discriminator="1",
        )
        self.assertEqual(auto_added.returncode, 0, auto_added.stderr)
        self.assertEqual(auto_added.stdout.strip(), "NVIDIA_API_KEY_4")
        self.assertNotIn(FAKE_SECRET, auto_added.stdout + auto_added.stderr)

    def test_q2_selector_rotates_dynamically_without_leak(self) -> None:
        env = self._key_select_env(
            NVIDIA_API_KEY=FAKE_SECRET,
            NVIDIA_API_KEY_4=FAKE_SECRET,
            NVIDIA_API_KEY_6=FAKE_SECRET,
        )
        for discriminator, expected in (("0", "NVIDIA_API_KEY_4"), ("1", "NVIDIA_API_KEY_6")):
            with self.subTest(discriminator=discriminator):
                proc = self._key_select(env, discriminator=discriminator)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.strip(), expected)
                self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)

    def test_q2_selector_empty_queue_is_fail_closed_without_leak(self) -> None:
        proc = self._key_select(
            self._key_select_env(
                NVIDIA_API_KEY=FAKE_SECRET,
                NVIDIA_API_KEY_1=FAKE_SECRET,
                NVIDIA_API_KEY_3=FAKE_SECRET,
                NVIDIA_API_KEY_2X=FAKE_SECRET,
                NVIDIA_API_KEY_02=FAKE_SECRET,
            ),
            discriminator="1",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)

    def test_bench_runs_pinned_subset_and_uploads_report(self) -> None:
        step = self._step("A/B benchmark model run")
        self.assertIn("inputs.mode == 'bench'", step["if"])
        self.assertNotIn("${{ inputs.", step["run"])
        self.assertIn("python3 scripts/ab_benchmark.py run-lab", step["run"])
        self.assertIn("--subset benchmarks/ab_subset.json", step["run"])
        self.assertIn("--strict", step["run"])
        self.assertIn("ab-benchmark-report.json", step["run"])
        self.assertIn("ab-benchmark-report.md", step["run"])

        upload = self._step("Upload A/B benchmark report")
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        self.assertTrue(upload["with"]["name"].startswith("ab-benchmark-report"))
        paths = [p.strip() for p in upload["with"]["path"].splitlines() if p.strip()]
        self.assertEqual(
            paths,
            [
                ".harness-state/ab-benchmark/ab-benchmark-report.json",
                ".harness-state/ab-benchmark/ab-benchmark-report.md",
            ],
        )
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertIn("inputs.mode == 'bench'", upload["if"])

    def test_bench_job_runs_only_on_main_ref(self) -> None:
        self.assertEqual(self.doc["jobs"]["lab"]["if"], "github.ref == 'refs/heads/main'")

    def test_judge_base_url_and_no_separate_judge_secret(self) -> None:
        self.assertIn("HARNESS2_JUDGE_BASE_URL: https://integrate.api.nvidia.com/v1", self.text)
        self.assertNotIn("HARNESS2_JUDGE_API_KEY: ${{ secrets", self.text)

    def test_cache_excludes_results(self) -> None:
        cache = self._step("Cache Harness² upstream dependencies")
        self.assertRegex(cache["uses"], r"^actions/cache@[0-9a-f]{40}$")
        self.assertEqual(cache["with"]["path"], ".harness-state/harness2-lab/upstream")
        self.assertNotIn("runs", cache["with"]["path"])
        self.assertIn("hashFiles('scripts/harness2_lab.sh')", cache["with"]["key"])

    def test_upload_contains_only_explicit_sanitized_files(self) -> None:
        upload = self._step("Upload sanitized lab artifacts")
        self.assertRegex(upload["uses"], r"^actions/upload-artifact@[0-9a-f]{40}$")
        paths = [line.strip() for line in upload["with"]["path"].splitlines() if line.strip()]
        self.assertEqual(len(paths), 5)
        self.assertTrue(all("/sanitized/" in path or path.endswith("/lab-manifest.json") for path in paths))
        self.assertTrue(all(path.endswith(("/solver.log", "/judge.log", "/report.txt", "/harness2-report.json", "/lab-manifest.json")) for path in paths))
        self.assertNotIn(".raw", upload["with"]["path"])
        self.assertNotIn(".staging", upload["with"]["path"])
        self.assertNotIn("/jb/\n", upload["with"]["path"])
        self.assertEqual(upload["with"]["if-no-files-found"], "error")

    def test_script_modes_and_commit_pinned(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("6868817518876de8fd170c6a8354daca273b6191", script)
        for mode in ("setup", "check", "run"):
            self.assertIn(mode, script)
        self.assertIn("NVIDIA_API_KEY is required for run", script)
        self.assertIn(
            "A non-Gemini JobBench judge requires "
            "HARNESS2_JUDGE_BASE_URL and HARNESS2_JUDGE_API_KEY (mode=run)",
            script,
        )

    def test_install_only_check_helper_uses_judge_false(self) -> None:
        # Upstream harness2-check hardcodes judge=True; mode=check must use
        # the same pinned preflight with judge=False instead of a fake key.
        helper = INSTALL_CHECK.read_text(encoding="utf-8")
        self.assertIn('make_adapter("jb", None, "oc")', helper)
        self.assertIn("check(adapter, judge=False)", helper)
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('python "$REPO_ROOT/scripts/harness2_install_check.py"', script)

    def test_max_tasks_contract_is_identical(self) -> None:
        self.assertIn("description: \"Сколько задач домена: строго integer 1..3\"", self.text)
        self.assertIn("HARNESS2_MAX_TASKS must be an integer in 1..3", SCRIPT.read_text(encoding="utf-8"))


class Harness2LabScaleTest(unittest.TestCase):
    """k (upstream scale) идёт из одной константы в solver/judge/report/манифест."""

    def setUp(self) -> None:
        self.script = SCRIPT.read_text(encoding="utf-8")

    def test_k_is_a_single_documented_constant(self) -> None:
        # k входит в namespace upstream: три команды и манифест не должны
        # разъезжаться по значению.
        self.assertRegex(self.script, r"(?m)^K=1$")
        self.assertEqual(self.script.count('--k "$K"'), 3)
        self.assertNotIn("--k 1", self.script)
        # Семантика pinned upstream: R=4k rollouts и P=3k improver sessions
        # на задачу, а не число ключей и не параллелизм.
        self.assertIn("R=4k", self.script)
        self.assertIn("P=3k", self.script)

    def test_manifest_k_comes_from_the_same_constant(self) -> None:
        self.assertIn('H2_K="$K"', self.script)
        self.assertIn('"k": int(os.environ["H2_K"])', self.script)


class Harness2LabDurablePathTest(unittest.TestCase):
    """Durable lab: source кэшируется, результаты изолированы по run-id."""

    def setUp(self) -> None:
        self.script = SCRIPT.read_text(encoding="utf-8")
        self.workflow = WF.read_text(encoding="utf-8")

    def _paths(
        self,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> dict[str, str]:
        environ = dict(os.environ)
        environ.pop("HARNESS2_LAB_DIR", None)
        environ.pop("HARNESS2_RUN_ID", None)
        environ.update(env or {})
        proc = subprocess.run(
            ["bash", str(SCRIPT), "path"],
            capture_output=True,
            text=True,
            env=environ,
            cwd=cwd or str(ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
        return out

    def test_default_lab_dir_is_durable_state_dir(self) -> None:
        paths = self._paths()
        self.assertEqual(paths["LAB_DIR"], str(DEFAULT_LAB_DIR))
        self.assertEqual(paths["UPSTREAM_DIR"], str(DEFAULT_LAB_DIR / "upstream"))

    def test_default_run_id_is_unique_and_results_are_isolated(self) -> None:
        paths = self._paths()
        run_id = paths["RUN_ID"]
        self.assertTrue(run_id.startswith("local-"))
        self.assertEqual(paths["RUNS_BASE"], str(DEFAULT_LAB_DIR / "runs" / run_id))
        self.assertEqual(paths["RUNS_DIR"], str(DEFAULT_LAB_DIR / "runs" / run_id / "jb"))
        self.assertEqual(
            paths["SANITIZED_DIR"],
            str(DEFAULT_LAB_DIR / "runs" / run_id / "jb" / "sanitized"),
        )

    def test_default_lab_dir_independent_of_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._paths(cwd=tmp)
        self.assertEqual(paths["LAB_DIR"], str(DEFAULT_LAB_DIR))

    def test_env_override_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lab = str(Path(tmp) / "lab")
            paths = self._paths(env={"HARNESS2_LAB_DIR": lab})
            self.assertEqual(paths["LAB_DIR"], lab)
            self.assertEqual(paths["UPSTREAM_DIR"], str(Path(lab) / "upstream"))

    def test_env_override_relative_resolves_against_repo_root(self) -> None:
        paths = self._paths(env={"HARNESS2_LAB_DIR": "custom/lab"})
        self.assertEqual(paths["LAB_DIR"], str(ROOT / "custom" / "lab"))

    def test_safe_run_id_override(self) -> None:
        paths = self._paths(env={"HARNESS2_RUN_ID": "123-2"})
        self.assertEqual(paths["RUN_ID"], "123-2")
        self.assertEqual(paths["RUNS_BASE"], str(DEFAULT_LAB_DIR / "runs" / "123-2"))

    def test_unsafe_run_id_override_is_rejected(self) -> None:
        for run_id in ("../escape", "a/b", "..", "bad id", ""):
            with self.subTest(run_id=run_id):
                environ = dict(os.environ)
                environ["HARNESS2_RUN_ID"] = run_id
                proc = subprocess.run(
                    ["bash", str(SCRIPT), "path"],
                    capture_output=True,
                    text=True,
                    env=environ,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("RUNS_BASE=", proc.stdout)

    def test_max_tasks_accepts_only_integer_one_to_three(self) -> None:
        for value in ("1", "2", "3"):
            with self.subTest(value=value):
                paths = self._paths(env={"HARNESS2_MAX_TASKS": value})
                self.assertEqual(paths["RUN_ID"], paths["RUN_ID"])
        for value in ("0", "4", "-1", "1.5", "two", "", "01x"):
            with self.subTest(value=value):
                environ = dict(os.environ)
                environ["HARNESS2_MAX_TASKS"] = value
                proc = subprocess.run(
                    ["bash", str(SCRIPT), "path"],
                    capture_output=True,
                    text=True,
                    env=environ,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("integer in 1..3", proc.stderr)

    def test_no_ephemeral_paths(self) -> None:
        # /tmp может упоминаться только в комментарии-контракте, но не в путях.
        self.assertNotIn("/tmp/opencode", self.script)
        self.assertNotIn("/tmp/opencode", self.workflow)
        for text in (self.script, self.workflow):
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                self.assertNotRegex(stripped, r"[\"']?/tmp(/|[\"'\s]|$)")

    def test_lab_dir_resolved_absolute_before_cd(self) -> None:
        code = [line for line in self.script.splitlines() if not line.strip().startswith("#")]
        resolve = next(i for i, line in enumerate(code) if 'LAB_DIR="$REPO_ROOT/$LAB_DIR"' in line)
        cd = next(i for i, line in enumerate(code) if line.strip() == 'cd "$UPSTREAM_DIR"')
        self.assertLess(resolve, cd)

    def test_report_scans_only_current_run_root(self) -> None:
        self.assertIn('RUNS_BASE="$LAB_DIR/runs/$RUN_ID"', self.script)
        self.assertIn('RUNS_DIR="$RUNS_BASE/jb"', self.script)
        self.assertIn('export HARNESS2_RUNS_DIR="$RUNS_BASE"', self.script)
        self.assertIn('--root "$RUNS_DIR"', self.script)
        self.assertIn('--out "$RAW_DIR/harness2-report.json"', self.script)
        self.assertIn('$SANITIZED_DIR/harness2-report.json', self.script)

    def test_script_documents_durable_contract(self) -> None:
        self.assertIn("DURABLE LAB", self.script)
        self.assertIn("HARNESS2_LAB_DIR", self.script)
        self.assertIn("HARNESS2_RUN_ID", self.script)
        self.assertIn(".harness-state/harness2-lab", self.script)

    def test_history_is_not_deleted(self) -> None:
        # Единственное удаление — временный private .raw текущего run.
        self.assertIn("cleanup_raw() { rm -rf -- \"$RAW_DIR\"; }", self.script)
        self.assertIn("trap cleanup_raw EXIT", self.script)
        self.assertNotIn("rm -rf -- \"$RUNS_BASE\"", self.script)
        self.assertNotIn("rm -rf -- \"$RUNS_DIR\"", self.script)

    def test_raw_logs_are_removed_on_exit_int_and_term(self) -> None:
        # EXIT — обычный выход; INT/TERM завершают процесс (и триггерят EXIT).
        self.assertIn("trap cleanup_raw EXIT", self.script)
        self.assertIn("trap 'exit 130' INT", self.script)
        self.assertIn("trap 'exit 143' TERM", self.script)

    def test_workflow_uses_durable_lab_dir_and_current_report(self) -> None:
        self.assertIn("HARNESS2_LAB_DIR: .harness-state/harness2-lab", self.workflow)
        self.assertIn("HARNESS2_RUN_ID: ${{ github.run_id }}-${{ github.run_attempt }}", self.workflow)
        self.assertIn("runs/${{ github.run_id }}-${{ github.run_attempt }}/jb/sanitized/harness2-report.json", self.workflow)

    def test_state_dir_ignored_by_git(self) -> None:
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".harness-state/", ignore)


class Harness2LabRedactionBoundaryTest(unittest.TestCase):
    """Raw model output не попадает ни в stdout, ни в upload paths."""

    def test_model_secret_is_removed_before_setup_and_install_check(self) -> None:
        code = [
            line
            for line in SCRIPT.read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("#")
        ]
        text = "\n".join(code)
        scrub = next(
            i for i, line in enumerate(code)
            if 'for _raw_key_name in "${!NVIDIA_API_KEY@}"' in line
        )
        setup = next(i for i, line in enumerate(code) if line.strip() == "harness2-setup jb")
        check_branch = next(i for i, line in enumerate(code) if line.strip() == 'if [ "$MODE" = "check" ]; then')
        install_check = next(
            i
            for i, line in enumerate(code)
            if 'python "$REPO_ROOT/scripts/harness2_install_check.py"' in line
        )
        gate = next(
            i for i, line in enumerate(code) if "A non-Gemini JobBench judge requires" in line
        )
        judge_export = next(
            i
            for i, line in enumerate(code)
            if line.strip() == 'export HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE"'
        )
        check = next(i for i, line in enumerate(code) if "harness2-check --bench jb" in line)
        export = next(i for i, line in enumerate(code) if line.strip() == 'export NVIDIA_API_KEY="$SOLVER_KEY_VALUE"')
        # setup/install-only check run credential-less; only mode=run, after
        # the non-Gemini judge gate, exports the judge key for the full
        # judge-aware upstream check. NVIDIA_API_KEY stays unexported until
        # after that check.
        self.assertLess(scrub, setup)
        self.assertLess(scrub, install_check)
        self.assertLess(check_branch, install_check)
        self.assertLess(install_check, gate)
        self.assertLess(gate, judge_export)
        self.assertLess(judge_export, check)
        self.assertLess(check, export)
        self.assertIn('export HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE"', text)

    def test_credentials_are_scoped_per_upstream_command(self) -> None:
        """Solver получает solver-ключ, judge — judge-ключ, report — ни одного."""
        code = [
            line
            for line in SCRIPT.read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("#")
        ]
        text = "\n".join(code)
        solver = text.index("harness2 --bench jb")
        judge = text.index("harness2-judge --bench jb")
        report = text.index("harness2-report --bench jb")
        export_solver = text.rindex(
            'export NVIDIA_API_KEY="$SOLVER_KEY_VALUE"', 0, solver
        )
        unset_solver = text.index("unset NVIDIA_API_KEY", solver)
        export_judge = text.rindex(
            'export HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE"', 0, judge
        )
        unset_judge = text.index("unset HARNESS2_JUDGE_API_KEY", judge)
        self.assertLess(export_solver, solver)
        self.assertLess(solver, unset_solver)
        self.assertLess(unset_solver, export_judge)
        self.assertLess(export_judge, judge)
        self.assertLess(judge, unset_judge)
        self.assertLess(unset_judge, report)
        # Между снятием judge-ключа и upstream report новых export нет.
        between = text[unset_judge:report]
        self.assertNotIn("export NVIDIA_API_KEY", between)
        self.assertNotIn("export HARNESS2_JUDGE_API_KEY", between)

    def test_check_output_goes_through_sanitizer(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        # install-only check и judge-aware check: raw → sanitize → cat.
        self.assertIn('> "$RAW_DIR/check.raw.log" 2>&1', script)
        self.assertEqual(
            script.count('sanitize_copy "$RAW_DIR/check.raw.log" "$SANITIZED_DIR/check.log"'),
            2,
        )

    def test_helpers_run_with_minimal_env(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('env -i PATH="$PATH" HOME="${HOME:-/tmp}" LANG="${LANG:-C.UTF-8}"', script)
        # Санитайзер получает только значения, которые обязан вырезать.
        self.assertIn('min_env NVIDIA_API_KEY="$SOLVER_KEY_VALUE"', script)
        self.assertIn('HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE" -- \\', script)

    def test_solver_and_judge_stdout_are_redirected_not_teed(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("| tee", script)
        self.assertIn('> "$RAW_DIR/solver.raw.log" 2>&1', script)
        self.assertIn('> "$RAW_DIR/judge.raw.log" 2>&1', script)
        self.assertIn('> "$RAW_DIR/report.raw.txt" 2>&1', script)
        self.assertIn('sanitize_copy "$RAW_DIR/solver.raw.log" "$SANITIZED_DIR/solver.log"', script)
        self.assertIn('sanitize_copy "$RAW_DIR/judge.raw.log" "$SANITIZED_DIR/judge.log"', script)
        self.assertIn('sanitize_copy "$RAW_DIR/report.raw.txt" "$SANITIZED_DIR/report.txt"', script)
        self.assertIn('sanitize_copy "$RAW_DIR/harness2-report.json" "$SANITIZED_DIR/harness2-report.json"', script)
        self.assertIn('staged="${dst}.staging"', script)
        self.assertIn('mv -f -- "$staged" "$dst"', script)

    def test_fake_secret_absent_from_redaction_stdout_and_sanitized_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", str(root)),
                "HARNESS2_JUDGE_API_KEY": FAKE_SECRET,
            }
            for name in ("solver.log", "judge.log", "report.txt", "harness2-report.json"):
                path = root / name
                path.write_text(f"raw value={FAKE_SECRET}\n", encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(REPORT), "--redact-file", str(path)],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn(FAKE_SECRET, proc.stdout)
                self.assertNotIn(FAKE_SECRET, proc.stderr)
                self.assertNotIn(FAKE_SECRET, path.read_text(encoding="utf-8"))

    def test_upload_manifest_has_no_raw_or_broad_runs_tree(self) -> None:
        text = WF.read_text(encoding="utf-8")
        upload = text.split("Upload sanitized lab artifacts", 1)[1].split("Job summary", 1)[0]
        self.assertNotIn(".raw", upload)
        self.assertNotIn(".staging", upload)
        self.assertNotIn("runs/${{ github.run_id }}-${{ github.run_attempt }}/jb/\n", upload)
        self.assertIn("sanitized/solver.log", upload)
        self.assertIn("sanitized/judge.log", upload)
        self.assertIn("sanitized/report.txt", upload)
        self.assertIn("sanitized/harness2-report.json", upload)


class NativeCiWorkflowTest(unittest.TestCase):
    """PR/main CI остаётся полностью no-model; из секретов — только App
    для wake merge-train (APP_ID/APP_PRIVATE_KEY, job wake)."""

    def test_native_test_ci_has_no_model_secret(self) -> None:
        text = CI_WF.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        on = doc.get("on", doc.get(True))
        self.assertIn("pull_request", on)
        self.assertIn("push", on)
        self.assertEqual(doc["permissions"]["contents"], "read")
        self.assertNotIn("NVIDIA_API_KEY", text)
        self.assertNotIn("HARNESS2_JUDGE_API_KEY", text)
        # Единственные secrets в test.yml — App-ключи job'а wake
        # (dispatch в manage); model-секретов и GITHUB_TOKEN нет.
        secret_names = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", text))
        self.assertEqual(secret_names, {"APP_ID", "APP_PRIVATE_KEY"})
        self.assertNotIn("secrets.GITHUB_TOKEN", text)
        self.assertIn("python -m unittest discover -s tests -v", text)
        self.assertIn("bash -n scripts/harness2_lab.sh", text)
        self.assertIn("bash scripts/harness2_lab.sh path", text)


class Harness2LabShellIntegrationTest(unittest.TestCase):
    """Динамический shell-контур без сети: rc-gate и redaction boundary."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab = self.root / "lab"
        self.upstream = self.lab / "upstream"
        self.venv = self.upstream / ".venv"
        self.stubs = self.root / "stubs"
        self.marker = self.root / "credential-marker"
        self.check_marker = self.root / "check-marker"
        self.calls = self.root / "calls.log"

        self.upstream.mkdir(parents=True)
        (self.upstream / ".git").mkdir()
        (self.venv / "bin").mkdir(parents=True)
        self.stubs.mkdir()

        activate = self.venv / "bin" / "activate"
        activate.write_text(
            "export VIRTUAL_ENV=" + shlex.quote(str(self.venv)) + "\n"
            'export PATH="$VIRTUAL_ENV/bin:$PATH"\n',
            encoding="utf-8",
        )
        wrapper = self.venv / "bin" / "python"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "pip" ]; then exit 0; fi\n'
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        (self.venv / "bin" / "python3").write_text(wrapper.read_text(encoding="utf-8"), encoding="utf-8")
        (self.venv / "bin" / "python3").chmod(0o755)

        self._write_exec(self.stubs / "git", "#!/usr/bin/env bash\nexit 0\n")
        self._write_exec(
            self.stubs / "harness2-setup",
            "#!/usr/bin/env bash\n"
            # Ни один сырой ключ (NVIDIA/SubQ/judge) не должен дойти до setup.
            'for _name in "${!NVIDIA_API_KEY@}" "${!SUBQ_API_KEY@}" HARNESS2_JUDGE_API_KEY; do\n'
            '  if [ -n "${!_name:-}" ]; then printf "leaked %s\\n" "$_name" >> "$FAKE_MARKER_FILE"; fi\n'
            "done\n"
            "exit 0\n",
        )
        # mode=run's judge-aware harness2-check intentionally receives the
        # judge key (upstream judge=True presence check, no model call), so
        # only the solver credential under its NVIDIA_API_KEY name is a leak
        # here. The call itself is recorded to prove run still checks.
        self._write_exec(
            self.stubs / "harness2-check",
            "#!/usr/bin/env bash\n"
            'if [ -n "${FAKE_CHECK_MARKER_FILE:-}" ]; then printf "checked\\n" >> "$FAKE_CHECK_MARKER_FILE"; fi\n'
            'if [ -n "${NVIDIA_API_KEY:-}" ]; then\n'
            '  printf "leaked\\n" >> "$FAKE_MARKER_FILE"\n'
            "fi\n"
            "exit 0\n",
        )
        # Stub for the installed pinned upstream `harness2` package, used by
        # scripts/harness2_install_check.py in mode=check (found via
        # PYTHONPATH in tests; in real runs it is pip-installed into the venv).
        pkg = self.upstream / "harness2"
        (pkg / "cli").mkdir(parents=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "cli" / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "cli" / "_common.py").write_text(
            "class _Spec:\n"
            "    name = 'jb'\n"
            "class _Adapter:\n"
            "    spec = _Spec()\n"
            "    def tasks(self):\n"
            "        return [object()]\n"
            "def make_adapter(bench, subset, substrate, split_file=None):\n"
            "    assert bench == 'jb' and substrate == 'oc'\n"
            "    return _Adapter()\n",
            encoding="utf-8",
        )
        (pkg / "preflight.py").write_text(
            "import os\n"
            "def check(adapter, *, judge=False):\n"
            "    if judge:\n"
            "        return ['judge=True used in install-only check']\n"
            "    if os.environ.get('NVIDIA_API_KEY') or os.environ.get('HARNESS2_JUDGE_API_KEY'):\n"
            "        return ['credential leaked into install-only check']\n"
            "    return []\n",
            encoding="utf-8",
        )
        judged = json.dumps(
            [
                {
                    "task_id": "bookkeeping/task1",
                    "mode": "agg",
                    "k": 1,
                    "label": "final1",
                    "run_id": "current-run",
                    "n_passed": 3,
                    "n_criteria": 4,
                    "all_pass": False,
                    "raw": {},
                    "error": "",
                }
            ]
        )
        self._write_exec(
            self.stubs / "harness2",
            "#!/usr/bin/env bash\n"
            'printf "harness2 %s\\n" "$*" >> "$FAKE_CALLS_FILE"\n'
            'if [ -n "${FAKE_SOLVER_KEY_FILE:-}" ]; then\n'
            '  printf "%s" "${NVIDIA_API_KEY:-}" > "$FAKE_SOLVER_KEY_FILE"\n'
            "fi\n"
            f"printf '%s\\n' {shlex.quote(FAKE_SECRET)}\n"
            'mkdir -p "$HARNESS2_RUNS_DIR/jb/adapt/current"\n'
            f"printf '%s\\n' {shlex.quote(judged)} > \"$HARNESS2_RUNS_DIR/jb/adapt/current/judged.json\"\n"
            'exit "${FAKE_RUN_RC:-0}"\n',
        )
        self._write_exec(
            self.stubs / "harness2-judge",
            "#!/usr/bin/env bash\n"
            'printf "harness2-judge %s\\n" "$*" >> "$FAKE_CALLS_FILE"\n'
            f"printf '%s\\n' {shlex.quote(FAKE_SECRET)}\n"
            'exit "${FAKE_JUDGE_RC:-0}"\n',
        )
        self._write_exec(
            self.stubs / "harness2-report",
            "#!/usr/bin/env bash\n"
            'printf "harness2-report %s\\n" "$*" >> "$FAKE_CALLS_FILE"\n'
            f"printf '%s\\n' {shlex.quote(FAKE_SECRET)}\n"
            'exit "${FAKE_REPORT_RC:-0}"\n',
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _write_exec(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def _run(
        self,
        run_id: str,
        run_rc: int = 0,
        mode: str = "run",
        extra_env: dict[str, str] | None = None,
        drop: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.stubs}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HARNESS2_LAB_DIR": str(self.lab),
            "HARNESS2_RUN_ID": run_id,
            "NVIDIA_API_KEY": FAKE_SECRET,
            "FAKE_MARKER_FILE": str(self.marker),
            "FAKE_CHECK_MARKER_FILE": str(self.check_marker),
            "FAKE_CALLS_FILE": str(self.calls),
            "FAKE_RUN_RC": str(run_rc),
            "FAKE_JUDGE_RC": "0",
            "FAKE_REPORT_RC": "0",
        }
        for key in drop:
            env.pop(key, None)
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", str(SCRIPT), mode],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )

    def test_old_cached_score_plus_current_nonzero_rc_exits_nonzero(self):
        old = self.lab / "runs" / "old" / "jb" / "adapt" / "old"
        old.mkdir(parents=True)
        old_score = [{"n_passed": 3, "n_criteria": 4, "error": ""}]
        (old / "judged.json").write_text(json.dumps(old_score), encoding="utf-8")

        proc = self._run("current", run_rc=7)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["reason"], "command_failed")
        self.assertEqual(payload["graded"], 1)
        self.assertAlmostEqual(payload["score"], 0.75)
        self.assertTrue((old / "judged.json").is_file())

    def test_setup_mode_passes_without_credentials(self):
        proc = self._run("setuponly", mode="setup", drop=("NVIDIA_API_KEY",))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("setup complete", proc.stdout)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.check_marker.exists())

    def test_check_mode_passes_without_credentials_and_skips_judge_check(self):
        proc = self._run(
            "checkonly",
            mode="check",
            drop=("NVIDIA_API_KEY",),
            extra_env={"PYTHONPATH": str(self.upstream)},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("install-only", proc.stdout)
        self.assertIn("check complete (без модельных вызовов и без judge credentials)", proc.stdout)
        self.assertFalse(self.marker.exists())
        # Upstream judge-aware harness2-check is a mode=run gate, not check.
        self.assertFalse(self.check_marker.exists())

    def test_run_mode_without_credentials_fails_at_judge_gate_before_checks(self):
        proc = self._run("nocreds", drop=("NVIDIA_API_KEY",))
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn(
            "A non-Gemini JobBench judge requires "
            "HARNESS2_JUDGE_BASE_URL and HARNESS2_JUDGE_API_KEY (mode=run)",
            proc.stderr,
        )
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.check_marker.exists())
        self.assertFalse(
            (self.lab / "runs" / "nocreds" / "jb" / "sanitized" / "harness2-report.json").exists()
        )

    def test_non_nvidia_judge_host_does_not_fallback_to_solver_key(self):
        # P4: judge на api.openai.com не имеет права пройти gate на
        # solver NVIDIA-ключе: нужен явный HARNESS2_JUDGE_API_KEY.
        proc = self._run(
            "openai-judge-no-key",
            extra_env={
                "HARNESS2_JUDGE_BASE_URL": "https://api.openai.com/v1",
                "HARNESS2_JUDGE_MODEL": "openai/gpt-4o-mini",
            },
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn(
            "A non-Gemini JobBench judge requires "
            "HARNESS2_JUDGE_BASE_URL and HARNESS2_JUDGE_API_KEY (mode=run)",
            proc.stderr,
        )
        self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.check_marker.exists())
        self.assertFalse(
            (self.lab / "runs" / "openai-judge-no-key" / "jb").exists()
        )

    def test_non_nvidia_judge_host_accepts_explicit_judge_key(self):
        proc = self._run(
            "openai-judge-explicit-key",
            extra_env={
                "HARNESS2_JUDGE_BASE_URL": "https://api.openai.com/v1",
                "HARNESS2_JUDGE_MODEL": "openai/gpt-4o-mini",
                "HARNESS2_JUDGE_API_KEY": "judge-key-explicit",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        manifest = json.loads(
            (self.lab / "runs" / "openai-judge-explicit-key" / "lab-manifest.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["judge_base_url_host"], "api.openai.com")

    def test_nvidia_judge_host_falls_back_to_solver_key(self):
        # NVIDIA integrate (lab-default) — прежний контракт: fallback на
        # solver-ключ без явного HARNESS2_JUDGE_API_KEY работает.
        for base in (
            "https://integrate.api.nvidia.com/v1",
            "https://user:pass@integrate.api.nvidia.com/v1?token=x",
        ):
            with self.subTest(base=base):
                run_id = "nvidia-judge-fallback"
                if base.startswith("https://user"):
                    run_id = "nvidia-judge-fallback-userinfo"
                proc = self._run(
                    run_id,
                    extra_env={
                        "HARNESS2_JUDGE_BASE_URL": base,
                        "HARNESS2_JUDGE_MODEL": "nvidia/nemotron-3-ultra-550b-a55b",
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn("harness2-judge ", self.calls.read_text(encoding="utf-8"))
                self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)

    def test_install_check_helper_propagates_preflight_errors(self):
        (self.upstream / "harness2" / "preflight.py").write_text(
            "def check(adapter, *, judge=False):\n"
            "    return ['pin mismatch']\n",
            encoding="utf-8",
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root),
            "PYTHONPATH": str(self.upstream),
        }
        proc = subprocess.run(
            [sys.executable, str(INSTALL_CHECK)],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("FAIL: pin mismatch", proc.stdout)

    def test_fake_secret_absent_from_stdout_and_sanitized_artifacts(self):
        proc = self._run("successful")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn(FAKE_SECRET, proc.stdout)
        self.assertNotIn(FAKE_SECRET, proc.stderr)
        self.assertFalse(self.marker.exists())
        # mode=run still performs the full judge-aware upstream check.
        self.assertTrue(self.check_marker.is_file())

        sanitized = self.lab / "runs" / "successful" / "jb" / "sanitized"
        for name in (
            "check.log",
            "solver.log",
            "judge.log",
            "report.txt",
            "harness2-report.json",
        ):
            path = sanitized / name
            self.assertTrue(path.is_file(), path)
            self.assertNotIn(FAKE_SECRET, path.read_text(encoding="utf-8"))

    def test_k_is_identical_for_solver_judge_report_and_manifest(self):
        proc = self._run("kconsistent")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        calls: dict[str, list[str]] = {}
        for line in self.calls.read_text(encoding="utf-8").splitlines():
            name, _, rest = line.partition(" ")
            calls[name] = shlex.split(rest)
        self.assertEqual(set(calls), {"harness2", "harness2-judge", "harness2-report"})
        ks = {}
        for name, args in calls.items():
            self.assertIn("--k", args, name)
            ks[name] = args[args.index("--k") + 1]
        self.assertEqual(set(ks.values()), {"1"}, ks)
        manifest = json.loads(
            (self.lab / "runs" / "kconsistent" / "lab-manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(str(manifest["k"]), ks["harness2"])

    # --- multi-key (MULTI_KEY_SUPPORT.md): выбор по имени, значения не логируются
    def test_numbered_q2_key_is_used_when_base_absent(self):
        solver_key = self.root / "solver-key"
        proc = self._run(
            "numbered",
            drop=("NVIDIA_API_KEY",),
            extra_env={
                "NVIDIA_API_KEY_2": FAKE_SECRET,
                "FAKE_SOLVER_KEY_FILE": str(solver_key),
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(solver_key.read_text(encoding="utf-8"), FAKE_SECRET)
        self.assertNotIn(FAKE_SECRET, proc.stdout)
        self.assertNotIn(FAKE_SECRET, proc.stderr)
        self.assertFalse(self.marker.exists())

    def test_alias_q2_key_wins_over_dynamic_rotation(self):
        solver_key = self.root / "solver-key"
        reserve = "nvapi-reserve-9876543210"
        proc = self._run(
            "alias",
            drop=("NVIDIA_API_KEY",),
            extra_env={
                "NVIDIA_API_KEY_2": FAKE_SECRET,
                "NVIDIA_API_KEY_4": reserve,
                # discriminator=1 выбрал бы _4 динамически; alias из
                # fah.config.yml (NVIDIA_API_KEY_2) приоритетнее.
                "FAH_KEY_DISCRIMINATOR": "1",
                "FAKE_SOLVER_KEY_FILE": str(solver_key),
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(solver_key.read_text(encoding="utf-8"), FAKE_SECRET)
        self.assertNotIn(reserve, proc.stdout + proc.stderr)

    def test_dead_alias_falls_back_to_live_q2_key(self):
        solver_key = self.root / "solver-key"
        reserve = "nvapi-reserve-9876543210"
        proc = self._run(
            "deadalias",
            drop=("NVIDIA_API_KEY",),
            extra_env={
                "NVIDIA_API_KEY_4": reserve,
                "FAKE_SOLVER_KEY_FILE": str(solver_key),
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(solver_key.read_text(encoding="utf-8"), reserve)

    def test_garbage_key_names_are_ignored_fail_closed(self):
        proc = self._run(
            "garbage",
            drop=("NVIDIA_API_KEY",),
            extra_env={
                "NVIDIA_API_KEY_2X": FAKE_SECRET,
                "NVIDIA_API_KEY_02": FAKE_SECRET,
                "NVIDIA_API_KEY_": FAKE_SECRET,
                # judge-ключ задан явно: проверяется именно solver-гейт Q2.
                "HARNESS2_JUDGE_API_KEY": "judge-key",
            },
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("NVIDIA_API_KEY is required for run", proc.stderr)
        # Причина деградации видна (без 2>/dev/null у key_select).
        self.assertIn("key-select: no live key", proc.stderr)
        self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)
        self.assertFalse(self.marker.exists())

    def test_odd_key_is_not_substituted_into_q2(self):
        proc = self._run(
            "oddonly",
            drop=("NVIDIA_API_KEY",),
            extra_env={
                "NVIDIA_API_KEY_1": FAKE_SECRET,
                "HARNESS2_JUDGE_API_KEY": "judge-key",
            },
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertIn("NVIDIA_API_KEY is required for run", proc.stderr)
        self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)

    def test_subq_key_does_not_leak_to_children(self):
        proc = self._run("subq", extra_env={"SUBQ_API_KEY": FAKE_SECRET})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.marker.exists())
        self.assertNotIn(FAKE_SECRET, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
