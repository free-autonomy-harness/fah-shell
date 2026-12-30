"""A-39: пин identity-карты owner/repos (образец STREAM_ANCHOR в core).

Карта живёт в fah.config.yml; REPO_ANCHOR + хеш в scripts/key_select.py.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import key_select  # noqa: E402
from scripts.key_select import RepoConfigError  # noqa: E402


class RepoAnchorPinTest(unittest.TestCase):
    def test_anchor_exact_pin(self) -> None:
        self.assertEqual(
            key_select.REPO_ANCHOR,
            {
                "owner": "free-autonomy-harness",
                "repos": {
                    "core": "fah-core",
                    "manage": "fah-manage-settings",
                    "verify": "fah-verify",
                    "work": "fah-work",
                    "shell": "fah-shell",
                    "docs": "fah-docs",
                    "connection": "fah-connection",
                    "console": "fah-console",
                    "proxy": "fah-proxy",
                },
            },
        )
        self.assertEqual(
            key_select._repo_map_digest(
                key_select.REPO_ANCHOR["owner"], key_select.REPO_ANCHOR["repos"]
            ),
            key_select.REPO_MAP_SHA256,
        )

    def test_no_full_fah_literals_in_scripts(self) -> None:
        for path in sorted((ROOT / "scripts").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "free-autonomy-harness/fah-", text, f"литерал в {path.name}"
            )

    def test_canonical_repo_from_real_config(self) -> None:
        self.assertEqual(key_select.canonical_owner(), "free-autonomy-harness")
        self.assertEqual(
            key_select.canonical_repo("core"),
            "free-autonomy-harness/fah-core",
        )
        # Роль proxy в карте: резолв по роли и нормализация обеих форм.
        self.assertEqual(
            key_select.canonical_repo("proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            key_select.normalize_repo("fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )
        self.assertEqual(
            key_select.normalize_repo("free-autonomy-harness/fah-proxy"),
            "free-autonomy-harness/fah-proxy",
        )

    def test_drift_and_unknown_role_raise(self) -> None:
        drift = {
            "owner": "free-autonomy-harness",
            "repos": dict(key_select.REPO_ANCHOR["repos"], work="fah-other"),
        }
        with self.assertRaises(RepoConfigError):
            key_select.canonical_repo("work", drift)
        with self.assertRaises(RepoConfigError):
            key_select.canonical_repo("no-such-role")
        with self.assertRaises(RepoConfigError):
            key_select.canonical_repo("core", {})

    def test_normalize_repo_aliases(self) -> None:
        cfg = {
            "owner": key_select.REPO_ANCHOR["owner"],
            "repos": dict(key_select.REPO_ANCHOR["repos"]),
            "repo_aliases": {
                "free-autonomy-harness/fah-manage-settings-old": "manage",
                "harness-core": "core",
            },
        }
        self.assertEqual(
            key_select.normalize_repo("free-autonomy-harness/fah-manage-settings-old", cfg),
            "free-autonomy-harness/fah-manage-settings",
        )
        self.assertEqual(key_select.normalize_repo("harness-core", cfg), "free-autonomy-harness/fah-core")
        self.assertEqual(key_select.normalize_repo("owner/fain", cfg), "owner/fain")
        self.assertTrue(key_select.same_repo("harness-core", "free-autonomy-harness/fah-core", cfg))


class RequirementsPinTest(unittest.TestCase):
    """P4 F6: CI-зависимость PyYAML запинена точной версией, не диапазоном."""

    def test_pyyaml_exact_version_pin(self) -> None:
        lines = [
            line.strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^PyYAML==6\.0\.\d+$")

    def test_test_workflow_installs_requirements(self) -> None:
        text = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertIn("python -m pip install -r requirements.txt", text)


if __name__ == "__main__":
    unittest.main()
