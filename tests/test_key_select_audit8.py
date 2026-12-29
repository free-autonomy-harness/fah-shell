"""P3 shell audit8: load_config/load_fah_config на битом UTF-8 и глубоком YAML.

Контракт: load_config() на нечитаемом конфиге обязан бросать KeySelectionError
(а не UnicodeDecodeError/RecursionError мимо контракта); load_fah_config()
(«нет файла/битый YAML → {}») не должен падать на тех же входах.
"""
from __future__ import annotations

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

    def test_invalid_utf8_is_contract_error(self) -> None:
        path = self.dir / "bad.yml"
        path.write_bytes(b"\xff\xfe\x00not-utf8")
        with self.assertRaises(keys.KeySelectionError) as ctx:
            keys.load_config(path)
        self.assertIn("not readable YAML", str(ctx.exception))
        # load_fah_config: битый файл → {} (не падение).
        self.assertEqual(keys.load_fah_config(path), {})

    def test_deep_yaml_is_contract_error(self) -> None:
        path = self.dir / "deep.yml"
        path.write_text("a: " + "[" * 2000 + "]" * 2000, encoding="utf-8")
        with self.assertRaises(keys.KeySelectionError) as ctx:
            keys.load_config(path)
        self.assertIn("not readable YAML", str(ctx.exception))
        self.assertEqual(keys.load_fah_config(path), {})

    def test_regular_config_still_loads(self) -> None:
        path = self.dir / "ok.yml"
        path.write_text(
            "providers:\n  nvidia:\n    queue: service\n    limit: 5\n",
            encoding="utf-8",
        )
        loaded = keys.load_config(path)
        self.assertEqual(loaded["providers"]["nvidia"]["limit"], 5)
        self.assertEqual(loaded["providers"]["nvidia"]["queue"], "service")


if __name__ == "__main__":
    unittest.main()
