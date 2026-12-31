"""Multi-key выбор провайдерского ключа (MULTI_KEY_SUPPORT.md, 2026-12-19).

Проверяется: 1 ключ = прежнее поведение, 2 ключа = резерв/новая очередь,
мусорные имена игнорируются, пустая очередь fail-closed без подмены чужой,
значения никогда не попадают в сообщения, ёмкость считается из
декларативных лимитов на ключ (не из константы).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from scripts import key_select as keys  # noqa: E402

CONFIG = {"providers": {"nvidia": {"limit": 1}, "subq": {"limit": 5}}}


class NvidiaQueueTest(unittest.TestCase):
    def test_single_legacy_key_is_previous_behavior(self) -> None:
        env = {"NVIDIA_API_KEY": "legacy-value"}
        self.assertEqual(keys.queue_key_names("nvidia", "service", env), ["NVIDIA_API_KEY"])
        self.assertEqual(keys.queue_key_names("nvidia", "issue", env), ["NVIDIA_API_KEY"])
        self.assertEqual(
            keys.select_key_name("nvidia", "service", env=env, config=CONFIG),
            "NVIDIA_API_KEY",
        )

    def test_two_keys_are_reserve_and_q2_never_mixes_q1(self) -> None:
        env = {"NVIDIA_API_KEY": "q1", "NVIDIA_API_KEY_2": "q2"}
        self.assertEqual(keys.queue_key_names("nvidia", "service", env), ["NVIDIA_API_KEY_2"])
        self.assertEqual(keys.queue_key_names("nvidia", "issue", env), ["NVIDIA_API_KEY"])
        # Q2 выбирается детерминированно и стабильно по discriminator.
        picks = {
            keys.select_key_name("nvidia", "service", d, env, CONFIG) for d in range(4)
        }
        self.assertEqual(picks, {"NVIDIA_API_KEY_2"})

    def test_new_key_expands_rotation_without_code_changes(self) -> None:
        env = {"NVIDIA_API_KEY_2": "a", "NVIDIA_API_KEY_4": "b"}
        self.assertEqual(
            keys.queue_key_names("nvidia", "service", env),
            ["NVIDIA_API_KEY_2", "NVIDIA_API_KEY_4"],
        )
        self.assertEqual(
            [keys.select_key_name("nvidia", "service", d, env, CONFIG) for d in range(4)],
            ["NVIDIA_API_KEY_2", "NVIDIA_API_KEY_4", "NVIDIA_API_KEY_2", "NVIDIA_API_KEY_4"],
        )

    def test_odd_key_belongs_to_q1_only(self) -> None:
        env = {"NVIDIA_API_KEY_1": "odd", "NVIDIA_API_KEY_3": "odd3"}
        self.assertEqual(keys.queue_key_names("nvidia", "issue", env), ["NVIDIA_API_KEY_1", "NVIDIA_API_KEY_3"])
        self.assertEqual(keys.queue_key_names("nvidia", "service", env), [])
        with self.assertRaises(keys.KeySelectionError):
            keys.select_key_name("nvidia", "service", env=env, config=CONFIG)

    def test_q1_is_base_then_odd_keys_in_order(self) -> None:
        # MULTI_KEY_SUPPORT.md:27: Q1 = base + нечётные; base не выпадает,
        # если жив любой нечётный.
        env = {
            "NVIDIA_API_KEY_3": "odd3",
            "NVIDIA_API_KEY": "base",
            "NVIDIA_API_KEY_1": "odd1",
        }
        self.assertEqual(
            keys.queue_key_names("nvidia", "issue", env),
            ["NVIDIA_API_KEY", "NVIDIA_API_KEY_1", "NVIDIA_API_KEY_3"],
        )
        # Детерминированная ротация Q1 по всем трём слотам.
        self.assertEqual(
            [keys.select_key_name("nvidia", "issue", d, env, CONFIG) for d in range(3)],
            ["NVIDIA_API_KEY", "NVIDIA_API_KEY_1", "NVIDIA_API_KEY_3"],
        )

    def test_garbage_names_are_ignored(self) -> None:
        env = {
            "NVIDIA_API_KEY_2X": "x",
            "NVIDIA_API_KEY_02": "leading-zero",
            "NVIDIA_API_KEY_": "empty-index",
            "NVIDIA_API_KEY_0": "zero",
            "NVIDIA_API_KEY_2": "live",
        }
        self.assertEqual(keys.queue_key_names("nvidia", "service", env), ["NVIDIA_API_KEY_2"])
        self.assertEqual(keys.live_numbered_keys("nvidia", env), {2: "NVIDIA_API_KEY_2"})

    def test_empty_values_are_not_live_keys(self) -> None:
        env = {"NVIDIA_API_KEY_2": "   ", "NVIDIA_API_KEY_4": ""}
        self.assertEqual(keys.queue_key_names("nvidia", "service", env), [])

    def test_no_key_is_fail_closed(self) -> None:
        for queue in ("service", "issue"):
            with self.assertRaises(keys.KeySelectionError) as raised:
                keys.select_key_name("nvidia", queue, env={}, config=CONFIG)
            self.assertIn("no live key", str(raised.exception))
            self.assertIn("NVIDIA_API_KEY", str(raised.exception))

    def test_values_never_appear_in_errors(self) -> None:
        env = {"NVIDIA_API_KEY_2": "super-secret-value-123", "NVIDIA_API_KEY_4": "other-secret-456"}
        messages = []
        try:
            keys.select_key_name("nvidia", "service", env=env, config={"providers": {"nvidia": {"secret": "NVIDIA_API_KEY_3"}}})
        except keys.KeySelectionError as exc:
            messages.append(str(exc))
        try:
            keys.select_key_name("nvidia", "service", env={}, config=CONFIG)
        except keys.KeySelectionError as exc:
            messages.append(str(exc))
        joined = "\n".join(messages)
        self.assertNotIn("super-secret-value-123", joined)
        self.assertNotIn("other-secret-456", joined)


class AliasConfigTest(unittest.TestCase):
    def test_alias_wins_when_live(self) -> None:
        env = {"NVIDIA_API_KEY_2": "alias", "NVIDIA_API_KEY_4": "dynamic"}
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY_2", "queue": "service"}}}
        self.assertEqual(keys.select_key_name("nvidia", "service", env=env, config=config), "NVIDIA_API_KEY_2")

    def test_dead_alias_falls_back_to_dynamic_same_queue(self) -> None:
        env = {"NVIDIA_API_KEY_4": "dynamic"}
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY_2", "queue": "service"}}}
        self.assertEqual(keys.select_key_name("nvidia", "service", env=env, config=config), "NVIDIA_API_KEY_4")

    def test_alias_from_other_queue_is_rejected(self) -> None:
        env = {"NVIDIA_API_KEY": "q1"}
        config = {"providers": {"nvidia": {"secret": "NVIDIA_API_KEY", "queue": "service"}}}
        with self.assertRaises(keys.KeySelectionError):
            keys.select_key_name("nvidia", "service", env=env, config=config)

    def test_declared_queue_mismatch_is_rejected(self) -> None:
        config = {"providers": {"nvidia": {"queue": "issue"}}}
        with self.assertRaises(keys.KeySelectionError):
            keys.select_key_name("nvidia", "service", env={"NVIDIA_API_KEY_2": "x"}, config=config)


class SubqQueueTest(unittest.TestCase):
    def test_each_subq_key_is_its_own_queue(self) -> None:
        env = {"SUBQ_API_KEY": "s1", "SUBQ_API_KEY_2": "s2", "SUBQ_API_KEY_X": "bad"}
        self.assertEqual(keys.queue_key_names("subq", "subq", env), ["SUBQ_API_KEY", "SUBQ_API_KEY_2"])
        self.assertEqual(
            [keys.select_key_name("subq", "subq", d, env, CONFIG) for d in range(4)],
            ["SUBQ_API_KEY", "SUBQ_API_KEY_2", "SUBQ_API_KEY", "SUBQ_API_KEY_2"],
        )

    def test_subq_no_key_is_fail_closed(self) -> None:
        with self.assertRaises(keys.KeySelectionError):
            keys.select_key_name("subq", "subq", env={}, config=CONFIG)

    def test_subq_key_1_is_garbage_everywhere(self) -> None:
        # Канон: ключ 1 = SUBQ_API_KEY; SUBQ_API_KEY_1 не существует.
        env = {"SUBQ_API_KEY_1": "phantom", "SUBQ_API_KEY": "s1"}
        self.assertFalse(keys.is_canonical_name("subq", "SUBQ_API_KEY_1"))
        self.assertIsNone(keys.key_queue("subq", "SUBQ_API_KEY_1"))
        self.assertEqual(keys.live_numbered_keys("subq", env), {})
        self.assertEqual(keys.queue_key_names("subq", "subq", env), ["SUBQ_API_KEY"])
        self.assertEqual(
            keys.queue_slots("subq", "subq", env, {"providers": {"subq": {"limit": 5}}}), 5
        )
        config = {
            "providers": {"subq": {"secret": "SUBQ_API_KEY_1", "queue": "subq", "limit": 5}}
        }
        with self.assertRaises(keys.KeySelectionError):
            keys.select_key_name("subq", "subq", env=env, config=config)


class KeyLimitTest(unittest.TestCase):
    def test_slots_are_sum_of_declarative_limits(self) -> None:
        one = {"NVIDIA_API_KEY_2": "a"}
        two = {"NVIDIA_API_KEY_2": "a", "NVIDIA_API_KEY_4": "b"}
        self.assertEqual(keys.queue_slots("nvidia", "service", one, {"providers": {"nvidia": {"limit": 1}}}), 1)
        self.assertEqual(keys.queue_slots("nvidia", "service", two, {"providers": {"nvidia": {"limit": 1}}}), 2)
        subq = {"SUBQ_API_KEY": "s1", "SUBQ_API_KEY_2": "s2"}
        self.assertEqual(keys.queue_slots("subq", "subq", subq, {"providers": {"subq": {"limit": 5}}}), 10)
        # Лимит не константа: смена декларации меняет ёмкость.
        self.assertEqual(keys.queue_slots("subq", "subq", subq, {"providers": {"subq": {"limit": 7}}}), 14)

    def test_limit_env_overrides_config(self) -> None:
        env = {"SUBQ_API_KEY": "s1", "HARNESS_KEY_LIMIT_SUBQ": "3"}
        self.assertEqual(keys.queue_slots("subq", "subq", env, {"providers": {"subq": {"limit": 5}}}), 3)

    def test_missing_declared_limit_is_fail_closed(self) -> None:
        with self.assertRaises(keys.KeySelectionError):
            keys.queue_slots("nvidia", "service", {"NVIDIA_API_KEY_2": "a"}, {})

    def test_no_keys_means_no_slots(self) -> None:
        self.assertEqual(keys.queue_slots("nvidia", "service", {}, CONFIG), 0)

    def test_unicode_digit_limits_raise_key_selection_error(self) -> None:
        # P4: str.isdigit()/int() принимали Unicode-цифры («²», «٢») и
        # бросали ValueError/неверно парсили вместо KeySelectionError.
        for bad in ("²", "٣", "１", "12²"):
            with self.subTest(limit=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "fah.config.yml"
                    path.write_text(
                        "providers:\n  nvidia:\n    limit: " + repr(bad) + "\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(keys.KeySelectionError):
                        keys.load_config(path)
                with self.assertRaises(keys.KeySelectionError):
                    keys.per_key_limit(
                        "nvidia",
                        CONFIG,
                        {"NVIDIA_API_KEY_2": "a", "HARNESS_KEY_LIMIT_NVIDIA": bad},
                    )

    def test_unicode_digit_discriminators_raise_key_selection_error(self) -> None:
        env = {"NVIDIA_API_KEY_2": "a"}
        for bad in ("²", "٢", "1²", "١٢"):
            with self.subTest(discriminator=bad):
                with self.assertRaises(keys.KeySelectionError):
                    keys.select_key_name("nvidia", "service", bad, env, CONFIG)

    def test_ascii_limits_and_discriminators_are_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fah.config.yml"
            path.write_text(
                "providers:\n  nvidia:\n    limit: ' 5 '\n  subq:\n    limit: 7\n",
                encoding="utf-8",
            )
            loaded = keys.load_config(path)
        self.assertEqual(loaded["providers"]["nvidia"]["limit"], 5)
        self.assertEqual(loaded["providers"]["subq"]["limit"], 7)
        self.assertEqual(keys.per_key_limit("nvidia", loaded, {}), 5)
        self.assertEqual(
            keys.per_key_limit("nvidia", loaded, {"HARNESS_KEY_LIMIT_NVIDIA": " 3 "}),
            3,
        )
        env = {"NVIDIA_API_KEY_2": "a", "NVIDIA_API_KEY_4": "b"}
        self.assertEqual(
            keys.select_key_name("nvidia", "service", " 1 ", env, CONFIG),
            "NVIDIA_API_KEY_4",
        )
        self.assertEqual(
            keys.select_key_name("nvidia", "service", 1, env, CONFIG),
            "NVIDIA_API_KEY_4",
        )


class RepoConfigTest(unittest.TestCase):
    def test_fah_config_declares_only_names_and_queues(self) -> None:
        path = ROOT / "fah.config.yml"
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        providers = raw["providers"]
        self.assertEqual(set(providers), {"nvidia", "subq"})
        for entry in providers.values():
            self.assertLessEqual(set(entry), {"secret", "queue", "limit"})
            self.assertRegex(entry["secret"], r"^(NVIDIA|SUBQ)_API_KEY(_[1-9][0-9]*)?$")
        self.assertEqual(providers["nvidia"]["queue"], "service")
        self.assertEqual(providers["subq"]["queue"], "subq")
        # Единое имя лимита: providers.<provider>.limit (источник истины).
        self.assertEqual(providers["nvidia"]["limit"], 5)
        self.assertEqual(providers["subq"]["limit"], 5)
        # A-39: identity-карта рядом с providers (owner + роли → bare-имена).
        # Shared-секции (api_keys/model_templates) синхронизируются из
        # fah-manage-settings (scripts/config_sync.py) и здесь допустимы.
        self.assertLessEqual(
            set(raw),
            {"providers", "owner", "repos", "api_keys", "model_templates"},
        )
        self.assertLessEqual({"providers", "owner", "repos"}, set(raw))
        self.assertEqual(raw["owner"], "free-autonomy-harness")
        self.assertEqual(
            set(raw["repos"]),
            {
                "core",
                "manage",
                "verify",
                "work",
                "shell",
                "docs",
                "connection",
                "console",
                "proxy",
            },
        )
        for repo_name in raw["repos"].values():
            self.assertRegex(repo_name, r"^fah-[a-z-]+$")
        text = path.read_text(encoding="utf-8")
        for marker in ("nvapi-", "ghp_", "sk-", "Bearer"):
            self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
