"""P3.4 M1: offline-режим, seed, demo, lab-manifest и report v2.

Все проверки детерминированные: сеть, pip/npm/uv/setup и модели заменены
stub-командами, которые пишут маркеры. Тест падает, если offline-прогон
вызывает запрещённую команду.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "harness2_lab.sh"
REPORT = ROOT / "scripts" / "harness2_report.py"
WF = ROOT / ".github" / "workflows" / "harness2-lab.yml"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import harness2_report as hr  # noqa: E402

FAKE_SECRET = "nvapi-testsecret-0123456789abcdef"
DEFAULT_DOMAIN = "bookkeeping_accounting_and_auditing_clerks"
UPSTREAM_COMMIT = "6868817518876de8fd170c6a8354daca273b6191"


class LabFixture(unittest.TestCase):
    """Песочница: stub-команды, warm snapshot и запуск shell-скрипта."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab = self.root / "lab"
        self.upstream = self.lab / "upstream"
        self.venv = self.upstream / ".venv"
        self.stubs = self.root / "stubs"
        self.stubs.mkdir()
        self.command_log = self.root / "commands.log"
        self.marker = self.root / "marker.log"
        self.run_id = "bench-1"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------- fixtures
    def _write_exec(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def _venv_bin(self) -> Path:
        return self.venv / "bin"

    def _install_stub_package(self) -> None:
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

    def warm_snapshot(self) -> None:
        """Готовый снапшот: .git, fake upstream package и .venv/bin/python."""
        (self.upstream / ".git").mkdir(parents=True)
        self._install_stub_package()
        self._venv_bin().mkdir(parents=True)
        (self._venv_bin() / "activate").write_text(
            "export VIRTUAL_ENV=" + shlex.quote(str(self.venv)) + "\n"
            'export PATH="$VIRTUAL_ENV/bin:$PATH"\n',
            encoding="utf-8",
        )
        wrapper = self._venv_bin() / "python"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "pip" ]; then\n'
            f'  printf "pip %s\\n" "$*" >> {shlex.quote(str(self.marker))}\n'
            "  exit 0\n"
            "fi\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        (self._venv_bin() / "python3").write_text(wrapper.read_text(encoding="utf-8"), encoding="utf-8")
        (self._venv_bin() / "python3").chmod(0o755)

    def dataset_record(self, revision: str = "rev-abc") -> None:
        record = self.upstream / "dependencies" / "job-bench-eval" / "dataset" / "main"
        record.mkdir(parents=True, exist_ok=True)
        (record / ".harness2-download.json").write_text(
            json.dumps({"revision": revision}), encoding="utf-8"
        )

    def install_stubs(self) -> None:
        log = shlex.quote(str(self.command_log))
        marker = shlex.quote(str(self.marker))
        self._write_exec(
            self.stubs / "git",
            "#!/usr/bin/env bash\n"
            f'printf "git %s\\n" "$*" >> {log}\n'
            'if [ "${1:-}" = "-C" ]; then shift 2; fi\n'
            'case "${1:-}" in\n'
            '  cat-file) exit "${FAKE_CATFILE_RC:-0}" ;;\n'
            '  checkout) exit "${FAKE_CHECKOUT_RC:-0}" ;;\n'
            "  *) exit 0 ;;\n"
            "esac\n",
        )
        for name in ("npm", "uv", "harness2-setup"):
            self._write_exec(
                self.stubs / name,
                "#!/usr/bin/env bash\n"
                f'printf "{name}\\n" >> {marker}\n'
                "exit 0\n",
            )
        self._write_exec(
            self.stubs / "harness2-check",
            "#!/usr/bin/env bash\n"
            f'printf "harness2-check %s\\n" "$*" >> {log}\n'
            "exit 0\n",
        )
        self._write_exec(
            self.stubs / "harness2",
            "#!/usr/bin/env bash\n"
            f'printf "harness2 %s\\n" "$*" >> {log}\n'
            'if [ -f "$HARNESS2_RUNS_DIR/lab-manifest.json" ]; then\n'
            f'  printf "manifest-before-solver\\n" >> {marker}\n'
            "fi\n"
            'mkdir -p "$HARNESS2_RUNS_DIR/jb/adapt/current"\n'
            "cat > \"$HARNESS2_RUNS_DIR/jb/adapt/current/judged.json\" <<'JSON'\n"
            '[{"task_id": "bookkeeping/task1", "mode": "agg", "k": 1, "label": "final1", '
            '"run_id": "run-1", "n_passed": 3, "n_criteria": 4, "all_pass": false, '
            '"raw": {}, "error": ""}]\n'
            "JSON\n"
            'exit "${FAKE_RUN_RC:-0}"\n',
        )
        for name in ("harness2-judge", "harness2-report"):
            self._write_exec(
                self.stubs / name,
                "#!/usr/bin/env bash\n"
                f'printf "{name} %s\\n" "$*" >> {log}\n'
                "exit 0\n",
            )
        self._write_exec(
            self.stubs / "harness2-demo",
            "#!/usr/bin/env bash\n"
            f'printf "harness2-demo %s\\n" "$*" >> {log}\n'
            'out=""; k=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            '    --output) out="$2"; shift 2 ;;\n'
            '    --k) k="$2"; shift 2 ;;\n'
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            '[ -n "$out" ] || { echo "missing --output" >&2; exit 2; }\n'
            '[ "$k" = "2" ] || { echo "missing --k 2" >&2; exit 2; }\n'
            'mkdir -p "$out"\n'
            "printf 'raw demo output nvapi-demosecret-0123456789\\n'\n"
            'if [ "${FAKE_DEMO_NO_JSON:-0}" != "1" ]; then\n'
            'python3 - "$out/demo.json" "${FAKE_DEMO_FAILED:-0}" <<\'PY\'\n'
            "import json, sys\n"
            'json.dump({"done": 2, "failed": int(sys.argv[2]), '
            '"note": "nvapi-demo-0123456789"}, open(sys.argv[1], "w"))\n'
            "PY\n"
            "fi\n"
            'exit "${FAKE_DEMO_RC:-0}"\n',
        )

    # --------------------------------------------------------------- runner
    def run_script(
        self,
        mode: str,
        extra_env: dict[str, str] | None = None,
        drop: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.stubs}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HARNESS2_LAB_DIR": str(self.lab),
            "HARNESS2_RUN_ID": self.run_id,
            "PYTHONPATH": str(self.upstream),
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

    def commands(self) -> list[str]:
        if not self.command_log.is_file():
            return []
        return self.command_log.read_text(encoding="utf-8").splitlines()

    def markers(self) -> str:
        return self.marker.read_text(encoding="utf-8") if self.marker.is_file() else ""

    def manifest_path(self) -> Path:
        return self.lab / "runs" / self.run_id / "lab-manifest.json"


class OfflineModeTest(LabFixture):
    """HARNESS2_OFFLINE=1: никакой сети/установок, только проверка снапшота."""

    def setUp(self) -> None:
        super().setUp()
        self.install_stubs()

    def test_offline_warm_setup_is_verify_only_without_network_or_installs(self):
        self.warm_snapshot()
        proc = self.run_script("setup", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("offline: setup is verify-only", proc.stdout)
        self.assertIn("snapshot ready", proc.stdout)
        self.assertNotIn("harness2-setup", self.markers())
        self.assertNotIn("pip ", self.markers())
        self.assertNotIn("npm", self.markers())
        self.assertNotIn("uv", self.markers())
        for line in self.commands():
            self.assertNotIn("git clone", line)
            self.assertNotIn("git fetch", line)

    def test_offline_cold_snapshot_rc5_with_recipe_and_no_acquisition(self):
        proc = self.run_script("setup", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("offline snapshot is not ready", proc.stderr)
        self.assertIn("HARNESS2_OFFLINE=0", proc.stderr)
        self.assertIn("harness2_lab.sh setup", proc.stderr)
        # Никакой acquisition: lab/upstream даже не создан.
        self.assertFalse(self.lab.exists())
        self.assertEqual(self.commands(), [])

    def test_offline_wrong_commit_rc5(self):
        self.warm_snapshot()
        proc = self.run_script(
            "setup", {"HARNESS2_OFFLINE": "1", "FAKE_CATFILE_RC": "1"}
        )
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("pinned commit", proc.stderr)
        self.assertIn(UPSTREAM_COMMIT, proc.stderr)

    def test_offline_checkout_failure_rc5(self):
        self.warm_snapshot()
        proc = self.run_script(
            "setup", {"HARNESS2_OFFLINE": "1", "FAKE_CHECKOUT_RC": "1"}
        )
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("cannot checkout pinned commit", proc.stderr)

    def test_offline_missing_venv_rc5(self):
        (self.upstream / ".git").mkdir(parents=True)
        proc = self.run_script("setup", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("missing executable .venv/bin/python", proc.stderr)

    def test_offline_import_failure_rc5(self):
        self.warm_snapshot()
        (self.upstream / "harness2").rename(self.upstream / "not-harness2")
        proc = self.run_script("setup", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("harness2 is not importable", proc.stderr)

    def test_offline_install_check_failure_rc5(self):
        self.warm_snapshot()
        (self.upstream / "harness2" / "preflight.py").write_text(
            "def check(adapter, *, judge=False):\n    return ['pin mismatch']\n",
            encoding="utf-8",
        )
        proc = self.run_script("setup", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        self.assertIn("FAIL: pin mismatch", proc.stdout)
        self.assertIn("install check failed", proc.stderr)

    def test_offline_verify_supplies_model_defaults_to_preflight(self):
        # Pinned preflight вызывает config.validate_models(judge=False),
        # которому нужен HARNESS2_SOLVER_MODEL: тёплый снапшот не должен
        # падать rc5 без модельного env (README обещает verify-only setup).
        self.warm_snapshot()
        (self.upstream / "harness2" / "preflight.py").write_text(
            "import os\n"
            "def check(adapter, *, judge=False):\n"
            "    errors = []\n"
            "    solver = os.environ.get('HARNESS2_SOLVER_MODEL', '')\n"
            "    improver = os.environ.get('HARNESS2_IMPROVER_MODEL', solver)\n"
            "    if not solver:\n"
            "        errors.append('HARNESS2_SOLVER_MODEL is required by executor rollouts')\n"
            "    if '/' not in solver or '/' not in improver:\n"
            "        errors.append('models must use provider/model syntax')\n"
            "    if errors:\n"
            "        return errors\n"
            "    if solver != 'nvidia/nemotron-3.5-super-vl-120b-a12b' or improver != solver:\n"
            "        return ['unexpected model defaults']\n"
            "    return []\n",
            encoding="utf-8",
        )
        for mode in ("setup", "check"):
            with self.subTest(mode=mode):
                proc = self.run_script(mode, {"HARNESS2_OFFLINE": "1"})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_offline_verify_keeps_explicit_model_env(self):
        self.warm_snapshot()
        (self.upstream / "harness2" / "preflight.py").write_text(
            "import os\n"
            "def check(adapter, *, judge=False):\n"
            "    if os.environ.get('HARNESS2_SOLVER_MODEL') != 'custom/solver':\n"
            "        return ['solver env was overridden']\n"
            "    if os.environ.get('HARNESS2_IMPROVER_MODEL') != 'custom/improver':\n"
            "        return ['improver env was overridden']\n"
            "    return []\n",
            encoding="utf-8",
        )
        proc = self.run_script(
            "setup",
            {
                "HARNESS2_OFFLINE": "1",
                "HARNESS2_SOLVER_MODEL": "custom/solver",
                "HARNESS2_IMPROVER_MODEL": "custom/improver",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_offline_strictly_zero_or_one(self):
        self.warm_snapshot()
        for value in ("true", "yes", "2", "-1", "offline"):
            with self.subTest(value=value):
                proc = self.run_script("path", {"HARNESS2_OFFLINE": value})
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("HARNESS2_OFFLINE must be 0 or 1", proc.stderr)
        proc = self.run_script("path", {"HARNESS2_OFFLINE": "0"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_offline_check_runs_install_check_and_skips_judge(self):
        self.warm_snapshot()
        proc = self.run_script("check", {"HARNESS2_OFFLINE": "1"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("offline verify", proc.stdout)
        self.assertNotIn("check complete (без модельных вызовов", proc.stdout)
        for line in self.commands():
            self.assertNotIn("git clone", line)
            self.assertNotIn("git fetch", line)
            self.assertFalse(line.startswith("harness2-check "), line)


class SeedAndManifestTest(LabFixture):
    """Seed одинаков для трёх команд; манифест metadata-only и без секретов."""

    def setUp(self) -> None:
        super().setUp()
        self.install_stubs()
        self.warm_snapshot()
        self.dataset_record("rev-abc")

    def _run(self, extra_env: dict[str, str] | None = None):
        env = {
            "HARNESS2_OFFLINE": "1",
            "NVIDIA_API_KEY": FAKE_SECRET,
            "HARNESS2_SEED": "42",
        }
        env.update(extra_env or {})
        return self.run_script("run", env)

    def _command(self, prefix: str) -> str:
        matches = [line for line in self.commands() if line.startswith(prefix + " ")]
        self.assertEqual(len(matches), 1, self.commands())
        return matches[0]

    def test_run_writes_manifest_fields_without_secrets(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        text = self.manifest_path().read_text(encoding="utf-8")
        data = json.loads(text)
        self.assertEqual(data["schema"], "harness2-lab-manifest/v1")
        self.assertEqual(data["run_id"], self.run_id)
        self.assertEqual(data["bench"], "jb")
        self.assertEqual(data["domain"], DEFAULT_DOMAIN)
        self.assertEqual(data["max_tasks"], 1)
        self.assertEqual(data["seed"], 42)
        self.assertEqual(data["k"], 1)
        self.assertEqual(data["mode"], "run")
        self.assertIs(data["offline"], True)
        self.assertEqual(data["upstream_commit"], UPSTREAM_COMMIT)
        self.assertEqual(data["dataset_revision"], "rev-abc")
        self.assertEqual(data["solver_model"], "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.assertEqual(data["improver_model"], "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.assertEqual(data["judge_model"], "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.assertEqual(data["judge_base_url_host"], "integrate.api.nvidia.com")
        self.assertEqual(data["lab_dir"], str(self.lab))
        self.assertNotIn(FAKE_SECRET, text)
        self.assertNotIn("https://", text)

    def test_memory_mode_recorded_in_manifest_and_report_lab(self):
        proc = self._run({"HARNESS2_MEMORY_MODE": "retrieved"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(self.manifest_path().read_text(encoding="utf-8"))
        self.assertEqual(data["memory_mode"], "retrieved")
        report = json.loads(
            (self.lab / "runs" / self.run_id / "jb" / "sanitized" / "harness2-report.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(report["lab"]["memory_mode"], "retrieved")

    def test_memory_mode_defaults_to_null_and_invalid_rejected(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(self.manifest_path().read_text(encoding="utf-8"))
        self.assertIsNone(data["memory_mode"])
        proc = self._run({"HARNESS2_MEMORY_MODE": "shadow"})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("HARNESS2_MEMORY_MODE must be baseline or retrieved", proc.stderr)

    def test_manifest_is_written_before_model_commands(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.manifest_path().is_file())
        # Solver увидел манифест на диске в момент своего запуска.
        self.assertIn("manifest-before-solver", self.markers())

    def test_report_v2_has_lab_and_per_task_rows(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(
            (self.lab / "runs" / self.run_id / "jb" / "sanitized" / "harness2-report.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(report["schema"], "harness2-lab-report/v2")
        self.assertEqual(report["lab"]["run_id"], self.run_id)
        self.assertEqual(report["lab"]["dataset_revision"], "rev-abc")
        self.assertEqual(len(report["tasks"]), 1)
        self.assertEqual(report["tasks"][0]["task_id"], "bookkeeping/task1")
        self.assertEqual(report["tasks"][0]["graded"], 1)
        self.assertAlmostEqual(report["tasks"][0]["score"], 0.75)

    def test_seed_is_passed_identically_to_solver_judge_report(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = {
            name: self._command(name)
            for name in ("harness2", "harness2-judge", "harness2-report")
        }
        for name, line in lines.items():
            with self.subTest(command=name):
                self.assertIn("--seed 42", line)
        seeds = {
            name: line.split("--seed ", 1)[1].split()[0]
            for name, line in lines.items()
        }
        self.assertEqual(set(seeds.values()), {"42"})

    def test_no_seed_env_omits_seed_flag_everywhere(self):
        proc = self._run({"HARNESS2_SEED": ""})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name in ("harness2", "harness2-judge", "harness2-report"):
            with self.subTest(command=name):
                self.assertNotIn("--seed", self._command(name))
        self.assertIsNone(json.loads(self.manifest_path().read_text())["seed"])

    def test_invalid_seed_is_rejected(self):
        proc = self._run({"HARNESS2_SEED": "not-a-number"})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("HARNESS2_SEED must be an integer", proc.stderr)
        self.assertFalse(self.manifest_path().exists())

    def test_expected_dataset_revision_mismatch_fails_before_model_calls(self):
        proc = self._run({"HARNESS2_EXPECTED_DATASET_REVISION": "rev-other"})
        self.assertEqual(proc.returncode, 6, proc.stdout + proc.stderr)
        self.assertIn("dataset revision mismatch", proc.stderr)
        self.assertIn("rev-other", proc.stderr)
        self.assertIn("rev-abc", proc.stderr)
        model_calls = [
            line
            for line in self.commands()
            if line.startswith(("harness2 ", "harness2-judge ", "harness2-report ", "harness2-check "))
        ]
        self.assertEqual(model_calls, [])
        self.assertFalse((self.lab / "runs" / self.run_id / "jb").exists())

    def test_expected_dataset_revision_match_proceeds(self):
        proc = self._run({"HARNESS2_EXPECTED_DATASET_REVISION": "rev-abc"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_manifest_without_dataset_record_has_null_revision(self):
        (self.upstream / "dependencies" / "job-bench-eval" / "dataset" / "main" / ".harness2-download.json").unlink()
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNone(json.loads(self.manifest_path().read_text())["dataset_revision"])

    def test_manifest_with_non_object_dataset_record_has_null_revision(self):
        record = (
            self.upstream / "dependencies" / "job-bench-eval" / "dataset" / "main"
            / ".harness2-download.json"
        )
        record.write_text("[]", encoding="utf-8")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIsNone(json.loads(self.manifest_path().read_text())["dataset_revision"])

    def test_judge_host_strips_userinfo_and_query(self):
        proc = self._run(
            {
                "HARNESS2_JUDGE_BASE_URL": (
                    "https://user:pass@judge.example.com:8443/v1?token=secret"
                ),
                # Не-NVIDIA judge host: solver-ключ не fallback, нужен явный.
                "HARNESS2_JUDGE_API_KEY": "judge-key-explicit",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(self.manifest_path().read_text(encoding="utf-8"))
        self.assertEqual(data["judge_base_url_host"], "judge.example.com:8443")


class DemoModeTest(LabFixture):
    """mode=demo: без JobBench setup и model secret, k=2, sanitized artifacts."""

    def setUp(self) -> None:
        super().setUp()
        self.install_stubs()
        self.warm_snapshot()

    def test_demo_without_model_secret_runs_k2_and_skips_jobbench_setup(self):
        proc = self.run_script("demo", drop=("NVIDIA_API_KEY",))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("demo: 2 completed, 0 failed", proc.stdout)
        self.assertNotIn("harness2-setup", self.markers())
        demo_calls = [line for line in self.commands() if line.startswith("harness2-demo ")]
        self.assertEqual(len(demo_calls), 1)
        self.assertIn("--k 2", demo_calls[0])
        self.assertIn("--output", demo_calls[0])
        self.assertNotIn("--seed", demo_calls[0])

        sanitized = self.lab / "runs" / self.run_id / "demo" / "sanitized"
        for name in ("demo.log", "demo.json"):
            path = sanitized / name
            self.assertTrue(path.is_file(), path)
            self.assertNotIn("nvapi-demo", path.read_text(encoding="utf-8"))
        payload = json.loads((sanitized / "demo.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["failed"], 0)

    def test_demo_failed_tasks_exit_nonzero(self):
        proc = self.run_script("demo", {"FAKE_DEMO_FAILED": "1"}, drop=("NVIDIA_API_KEY",))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("refusing success", proc.stderr)
        self.assertIn("1 failed", proc.stdout)

    def test_demo_nonzero_upstream_rc_exits_nonzero(self):
        proc = self.run_script("demo", {"FAKE_DEMO_RC": "3"}, drop=("NVIDIA_API_KEY",))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_demo_missing_demo_json_fails(self):
        proc = self.run_script("demo", {"FAKE_DEMO_NO_JSON": "1"}, drop=("NVIDIA_API_KEY",))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("did not produce demo.json", proc.stderr)

    def test_demo_does_not_reuse_existing_run_root(self):
        run_root = self.lab / "runs" / self.run_id
        run_root.mkdir(parents=True)
        (run_root / "old-result").write_text("keep", encoding="utf-8")
        proc = self.run_script("demo", drop=("NVIDIA_API_KEY",))
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertIn("run root already exists", proc.stderr)
        self.assertTrue((run_root / "old-result").is_file())

    def test_demo_offline_does_not_require_install_check(self):
        # demo не использует JobBench: даже «сломанный» preflight не должен
        # вызываться, иначе offline demo зависел бы от dataset/setup.
        (self.upstream / "harness2" / "preflight.py").write_text(
            "def check(adapter, *, judge=False):\n"
            "    return ['install check must not run for demo']\n",
            encoding="utf-8",
        )
        proc = self.run_script(
            "demo",
            {"HARNESS2_OFFLINE": "1"},
            drop=("NVIDIA_API_KEY",),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("install check must not run", proc.stdout)


class PathModeTest(LabFixture):
    """path только печатает контракт и ничего не создаёт."""

    def setUp(self) -> None:
        super().setUp()
        self.install_stubs()

    def _paths(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        proc = self.run_script("path", extra_env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
        return out

    def test_path_has_no_side_effects_and_prints_offline_seed_manifest(self):
        paths = self._paths({"HARNESS2_SEED": "7"})
        self.assertEqual(paths["OFFLINE"], "0")
        self.assertEqual(paths["SEED"], "7")
        self.assertTrue(paths["MANIFEST"].endswith(f"/runs/{self.run_id}/lab-manifest.json"))
        self.assertFalse(self.lab.exists())
        self.assertEqual(self.commands(), [])

    def test_path_offline_flag_is_printed_without_acquisition(self):
        paths = self._paths({"HARNESS2_OFFLINE": "1"})
        self.assertEqual(paths["OFFLINE"], "1")
        self.assertFalse(self.lab.exists())

    def test_path_rejects_unsafe_run_id(self):
        proc = self.run_script("path", {"HARNESS2_RUN_ID": "../escape"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("RUNS_BASE=", proc.stdout)


class WorkflowM1Test(unittest.TestCase):
    """Workflow: offline/seed inputs, demo mode и NVIDIA secret только в run."""

    def setUp(self) -> None:
        self.text = WF.read_text(encoding="utf-8")
        self.doc = yaml.safe_load(self.text)
        self.on = self.doc.get("on", self.doc.get(True))
        self.inputs = self.on["workflow_dispatch"]["inputs"]
        self.steps = self.doc["jobs"]["lab"]["steps"]

    def _step(self, name: str) -> dict:
        matches = [step for step in self.steps if step.get("name") == name]
        self.assertEqual(len(matches), 1, name)
        return matches[0]

    def test_inputs_include_offline_seed_and_demo(self):
        self.assertIn("offline", self.inputs)
        self.assertEqual(self.inputs["offline"]["options"], ["0", "1"])
        self.assertIn("seed", self.inputs)
        self.assertIn("demo", self.inputs["mode"]["options"])

    def test_offline_and_seed_env_are_passed_to_script_steps(self):
        for name in ("Harness² lab setup/check", "Harness² lab model run"):
            with self.subTest(step=name):
                env = self._step(name)["env"]
                self.assertEqual(env["HARNESS2_OFFLINE"], "${{ inputs.offline }}")
                self.assertEqual(env["HARNESS2_SEED"], "${{ inputs.seed }}")

    def test_nvidia_secret_only_in_model_steps(self):
        q2_allowlist = [f"NVIDIA_API_KEY_{idx}" for idx in range(2, 17, 2)]
        q1_keys = {"NVIDIA_API_KEY"} | {
            f"NVIDIA_API_KEY_{idx}" for idx in range(1, 17, 2)
        }
        self.assertNotIn("toJSON(secrets)", self.text)
        selector = self._step("Select NVIDIA Q2 key")
        self.assertEqual(selector["id"], "nvidia-key")
        self.assertEqual(
            selector["if"], "${{ inputs.mode == 'run' || inputs.mode == 'bench' }}"
        )
        allowlist = selector["env"]
        self.assertEqual(
            [k for k in allowlist if k.startswith("NVIDIA_API_KEY")], q2_allowlist
        )
        for q2_key in q2_allowlist:
            self.assertEqual(allowlist[q2_key], f"${{{{ secrets.{q2_key} }}}}")
        for q1_key in q1_keys:
            self.assertNotIn(q1_key, allowlist)

        # Два платных режима: run (одна задача+judge) и bench (A/B benchmark).
        model_steps = [
            self._step(name)
            for name in ("Harness² lab model run", "A/B benchmark model run")
        ]
        self.assertEqual(
            sorted(step.get("if", "") for step in model_steps),
            ["${{ inputs.mode == 'bench' }}", "${{ inputs.mode == 'run' }}"],
        )
        for step in model_steps:
            env = step["env"]
            self.assertEqual(
                env["NVIDIA_API_KEY"],
                "${{ secrets[steps.nvidia-key.outputs.name] }}",
            )
            self.assertFalse(any(k.startswith("NVIDIA_API_KEY_") for k in env))
            self.assertEqual(env.get("FAH_KEY_DISCRIMINATOR"), "${{ github.run_id }}")
        non_model = self._step("Harness² lab setup/check")
        self.assertIn("inputs.mode != 'run'", non_model.get("if", ""))
        self.assertIn("inputs.mode != 'bench'", non_model.get("if", ""))
        self.assertFalse(
            any(k.startswith("NVIDIA_API_KEY") for k in (non_model.get("env") or {}))
        )

    def test_demo_upload_contains_only_sanitized_files(self):
        upload = self._step("Upload sanitized demo artifacts")
        self.assertEqual(upload["uses"], "actions/upload-artifact@v4")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        paths = [line.strip() for line in upload["with"]["path"].splitlines() if line.strip()]
        self.assertEqual(len(paths), 2)
        self.assertTrue(all("/sanitized/" in path for path in paths))
        self.assertTrue(all(path.endswith(("/demo.log", "/demo.json")) for path in paths))
        self.assertNotIn(".raw", upload["with"]["path"])


class ReportV2Test(unittest.TestCase):
    """Report v2: lab + per-task rows и чтение сохранённых v1-отчётов."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "runs" / "jb"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _row(self, task: str, passed: int, criteria: int, error: str = "") -> dict:
        return {
            "task_id": task,
            "mode": "agg",
            "k": 1,
            "label": "final1",
            "run_id": "run-1",
            "n_passed": passed,
            "n_criteria": criteria,
            "all_pass": passed == criteria,
            "raw": {},
            "error": error,
        }

    def test_scan_adds_lab_and_per_task_rows(self):
        ns = self.root / "adapt" / "jb-oc-agg-k1"
        self._write(
            ns / "judged.json",
            json.dumps(
                [
                    self._row("bookkeeping/task1", 3, 4),
                    self._row("bookkeeping/task2", 1, 2),
                    self._row("bookkeeping/task2", 2, 2),
                ]
            ),
        )
        self._write(
            self.root.parent / "lab-manifest.json",
            json.dumps(
                {
                    "schema": "harness2-lab-manifest/v1",
                    "run_id": "bench-1",
                    "seed": 42,
                    "offline": True,
                    "dataset_revision": "rev-abc",
                    "judge_base_url_host": "integrate.api.nvidia.com",
                    "unknown_field": "must not leak into the report",
                }
            ),
        )
        report = hr.scan(self.root)
        self.assertEqual(report["schema"], "harness2-lab-report/v2")
        self.assertEqual(report["lab"]["run_id"], "bench-1")
        self.assertEqual(report["lab"]["seed"], 42)
        self.assertNotIn("unknown_field", report["lab"])
        tasks = {task["task_id"]: task for task in report["tasks"]}
        self.assertEqual(set(tasks), {"bookkeeping/task1", "bookkeeping/task2"})
        self.assertAlmostEqual(tasks["bookkeeping/task1"]["score"], 0.75)
        self.assertEqual(tasks["bookkeeping/task2"]["rows"], 2)
        self.assertAlmostEqual(tasks["bookkeeping/task2"]["score"], (0.5 + 1.0) / 2)
        self.assertEqual([task["task_id"] for task in report["tasks"]], sorted(tasks))

    def test_scan_without_manifest_keeps_null_lab(self):
        ns = self.root / "adapt" / "jb-oc-agg-k1"
        self._write(ns / "judged.json", json.dumps([self._row("d/t", 1, 2)]))
        report = hr.scan(self.root)
        self.assertIsNone(report["lab"])
        self.assertEqual(len(report["tasks"]), 1)

    def test_v1_report_is_normalized_without_losing_fields(self):
        v1 = {
            "schema": "harness2-lab-report/v1",
            "status": "success",
            "score": 0.75,
            "rows": 1,
            "graded": 1,
            "errors": [],
        }
        normalized = hr.normalize_report(v1)
        self.assertEqual(normalized["schema"], "harness2-lab-report/v2")
        self.assertEqual(normalized["migrated_from"], "harness2-lab-report/v1")
        self.assertEqual(normalized["status"], "success")
        self.assertEqual(normalized["score"], 0.75)
        self.assertIsNone(normalized["lab"])
        self.assertEqual(normalized["tasks"], [])

    def test_normalize_v2_is_idempotent(self):
        v2 = {"schema": "harness2-lab-report/v2", "status": "error", "lab": {"run_id": "r"}, "tasks": []}
        self.assertEqual(hr.normalize_report(v2), v2)
        self.assertNotIn("migrated_from", hr.normalize_report(v2))

    def test_read_cli_normalizes_stored_v1_report(self):
        path = self._write(
            Path(self.tmp.name) / "stored-v1.json",
            json.dumps({"schema": "harness2-lab-report/v1", "status": "no_score", "score": None}),
        )
        import io
        from unittest import mock

        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            rc = hr.main(["--read", str(path)])
        self.assertEqual(rc, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["schema"], "harness2-lab-report/v2")
        self.assertEqual(payload["status"], "no_score")
        self.assertEqual(payload["migrated_from"], "harness2-lab-report/v1")

    def test_read_cli_rejects_invalid_json(self):
        path = self._write(Path(self.tmp.name) / "broken.json", "{not json")
        proc = subprocess.run(
            [sys.executable, str(REPORT), "--read", str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("read failed", proc.stderr)

    def test_manifest_secret_shape_is_redacted_in_lab_section(self):
        ns = self.root / "adapt" / "jb-oc-agg-k1"
        self._write(ns / "judged.json", json.dumps([self._row("d/t", 1, 2)]))
        self._write(
            self.root.parent / "lab-manifest.json",
            json.dumps({"schema": "harness2-lab-manifest/v1", "judge_model": "nvapi-leaked-0123456789"}),
        )
        report = hr.scan(self.root)
        self.assertEqual(report["lab"]["judge_model"], "***")


if __name__ == "__main__":
    unittest.main()
