"""P3 shell audit8: load_config() на битом UTF-8 и глубоком YAML.

Контракт load_config(): нечитаемый конфиг (битый UTF-8 → UnicodeDecodeError,
патологически вложенный YAML → RecursionError) обязан давать контрактный
KeySelectionError, а CLI — ``key-select: … is not readable YAML`` и rc=1, а не
трейсбек мимо контракта. load_fah_config() здесь — только регресс-страховка
существующего поведения ({} на битом файле), это НЕ предмет фикса.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import key_select as keys  # noqa: E402


class LoadConfigHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_bad_utf8(self) -> Path:
        path = self.dir / "bad.yml"
        path.write_bytes(b"\xff\xfe\x00not-utf8")
        return path

    def _write_deep_yaml(self) -> Path:
        path = self.dir / "deep.yml"
        path.write_text("a: " + "[" * 2000 + "]" * 2000, encoding="utf-8")
        return path

    def test_invalid_utf8_is_contract_error(self) -> None:
        path = self._write_bad_utf8()
        with self.assertRaises(keys.KeySelectionError) as ctx:
            keys.load_config(path)
        self.assertIn("not readable YAML", str(ctx.exception))

    def test_deep_yaml_is_contract_error(self) -> None:
        path = self._write_deep_yaml()
        with self.assertRaises(keys.KeySelectionError) as ctx:
            keys.load_config(path)
        self.assertIn("not readable YAML", str(ctx.exception))

    def test_regular_and_missing_configs(self) -> None:
        missing = self.dir / "absent.yml"
        self.assertEqual(keys.load_config(missing), {})
        path = self.dir / "ok.yml"
        path.write_text(
            "providers:\n  nvidia:\n    queue: service\n    limit: 5\n",
            encoding="utf-8",
        )
        loaded = keys.load_config(path)
        self.assertEqual(loaded["providers"]["nvidia"]["limit"], 5)
        self.assertEqual(loaded["providers"]["nvidia"]["queue"], "service")

    def test_cli_bad_and_deep_config_exit_1_without_traceback(self) -> None:
        script = ROOT / "scripts" / "key_select.py"
        cases = [
            ("bad.yml", self._write_bad_utf8()),
            ("deep.yml", self._write_deep_yaml()),
        ]
        for name, path in cases:
            with self.subTest(config=name):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "select",
                        "--provider",
                        "nvidia",
                        "--queue",
                        "service",
                        "--config",
                        str(path),
                    ],
                    capture_output=True,
                    text=True,
                    cwd=str(ROOT),
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn(f"key-select: {name} is not readable YAML", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)

    def test_load_fah_config_broken_file_stays_empty_existing_contract(self) -> None:
        # Существующий контракт load_fah_config («нет файла/битый YAML → {}»):
        # регресс-страховка, не P4-фикс (RecursionError — подкласс Exception).
        for path in (self.dir / "absent.yml", self._write_bad_utf8(), self._write_deep_yaml()):
            with self.subTest(config=path.name):
                self.assertEqual(keys.load_fah_config(path), {})


if __name__ == "__main__":
    unittest.main()
