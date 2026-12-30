from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_report  # noqa: E402
from scripts.ab_quality import bool_or_none  # noqa: E402
from scripts.ab_report import (  # noqa: E402
    load_json,
    load_pairs,
    baseline_prompt_check,
    build_report,
    derive_mode,
    feature_key,
    features_of,
    group_pairs,
    load_arms,
    load_batch_index,
    main,
    render_markdown,
    review_state,
    sidecar_quality,
    tri_verify,
)


def make_run(
    root: Path,
    name: str,
    *,
    status: str,
    memory: dict | None,
    cost: float = 0.5,
    issue_body: str | None = None,
    prompt: str | None = None,
    seed: int | None = None,
    extra_meta: dict | None = None,
    files: dict[str, str] | None = None,
) -> Path:
    run = root / name
    run.mkdir(parents=True)
    meta = {
        "status": status,
        "route": "nemotron",
        "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "attempts": [
            {"kind": "preflight", "duration_s": 1},
            {"kind": "route", "duration_s": 60},
            {"kind": "route", "duration_s": 30},
        ],
    }
    if issue_body is not None:
        meta["issue_body"] = issue_body
    if seed is not None:
        meta["seed"] = seed
    if extra_meta:
        meta.update(extra_meta)
    (run / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if memory is not None:
        (run / "memory.json").write_text(json.dumps(memory), encoding="utf-8")
    if prompt is not None:
        (run / "prompt.txt").write_text(prompt, encoding="utf-8")
    for filename, content in (files or {}).items():
        (run / filename).write_text(content, encoding="utf-8")
    (run / "usage.json").write_text(
        json.dumps({"api_calls": 3, "input_tokens": 100, "output_tokens": 50,
                    "estimated_cost": cost}),
        encoding="utf-8",
    )
    return run


def body_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class AbReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_mode_derivation(self) -> None:
        self.assertEqual(derive_mode({}), "baseline")
        self.assertEqual(derive_mode({"enabled": False, "shadow": False}), "baseline")
        self.assertEqual(derive_mode({"enabled": False, "shadow": True}), "shadow")
        self.assertEqual(derive_mode({"enabled": True, "shadow": True}), "retrieved")
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": False, "enabled": False}),
            "playbook",
        )
        # Shadow означает «prompt не менять»: даже включённый playbook не должен
        # превращать такой прогон в отдельный экспериментальный режим.
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": True, "enabled": False}),
            "shadow",
        )
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": False, "enabled": True}),
            "full",
        )
        # full = обе memory-секции в prompt; shadow с playbook без enabled
        # остаётся shadow (prompt не меняется).
        self.assertEqual(
            derive_mode({"playbook": True, "shadow": True, "enabled": True}),
            "full",
        )

    def test_report_groups_modes_and_aggregates(self) -> None:
        make_run(self.dir, "run-baseline", status="success", memory={})
        make_run(self.dir, "run-shadow", status="success",
                 memory={"enabled": False, "shadow": True, "lesson_ids": ["a"],
                         "filtered": {"skipped": {"expired": 2}}})
        make_run(self.dir, "run-retrieved", status="partial",
                 memory={"enabled": True, "lesson_ids": ["a", "b"]})
        outcomes = {"run-baseline": {"merged": True, "reverted": False, "iterations": 1},
                    "run-shadow": {"merged": True, "reverted": False, "iterations": 1},
                    "run-retrieved": {"merged": False, "reverted": True, "iterations": 2}}
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual([r["run"] for r in report["rows"]],
                         ["run-baseline", "run-retrieved", "run-shadow"])
        self.assertEqual(report["by_mode"]["baseline"]["runs"], 1)
        self.assertEqual(report["by_mode"]["shadow"]["runs"], 1)
        self.assertEqual(report["by_mode"]["retrieved"]["runs"], 1)
        self.assertEqual(report["by_mode"]["shadow"]["avg_lessons_selected"], 1)
        self.assertEqual(report["rows"][2]["lessons_skipped"], 2)
        self.assertEqual(report["by_mode"]["baseline"]["merged_rate"], 1.0)
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.0)
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 1.0)
        self.assertEqual(report["rows"][0]["api_calls"], 3)
        self.assertEqual(report["rows"][0]["wall_time_s"], 91.0)

    def test_report_redacts_secrets_from_artifacts_and_output(self) -> None:
        env_secret = "env-secret-value-123456"
        nvidia_secret = "nvapi-" + "A" * 24
        query_secret = "query-secret-value-123456"
        make_run(
            self.dir,
            "run-retrieved",
            status="failed",
            memory={
                "enabled": True,
                "error": (
                    f"env={env_secret} nvidia={nvidia_secret} "
                    f"url=https://example.test/run?token={query_secret}"
                ),
            },
        )

        report_path = self.dir.parent / "ab-report.json"
        markdown_path = self.dir.parent / "ab-report.md"
        with mock.patch.dict(
            "os.environ", {"AB_TEST_TOKEN": env_secret}, clear=False
        ):
            report = build_report(self.dir, None)
            markdown = render_markdown(report)
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main([
                    "--artifacts", str(self.dir),
                    "--report", str(report_path),
                    "--markdown", str(markdown_path),
                ])

        self.assertEqual(rc, 0)
        self.assertEqual(
            set(report),
            {"rows", "by_mode", "by_features", "by_pair", "baseline_check"},
        )
        serialized = json.dumps(report, ensure_ascii=False)
        file_outputs = (
            report_path.read_text(encoding="utf-8"),
            markdown_path.read_text(encoding="utf-8"),
        )
        for secret in (env_secret, nvidia_secret, query_secret):
            self.assertNotIn(secret, serialized)
            self.assertNotIn(secret, markdown)
            for output in file_outputs:
                self.assertNotIn(secret, output)
        self.assertIn("***", report["rows"][0]["memory_error"])

    def test_playbook_mode_has_own_aggregate_and_digest(self) -> None:
        make_run(
            self.dir,
            "run-playbook",
            status="success",
            memory={"playbook": True, "shadow": False, "enabled": False,
                    "playbook_sha256": "abc123"},
        )
        report = build_report(self.dir, None)
        self.assertEqual(report["rows"][0]["mode"], "playbook")
        self.assertEqual(report["rows"][0]["playbook_sha256"], "abc123")
        self.assertEqual(report["by_mode"]["playbook"]["runs"], 1)
        self.assertEqual(report["by_mode"]["baseline"]["runs"], 0)
        markdown = render_markdown(report)
        self.assertIn("| playbook | 1 |", markdown)

    def test_empty_artifacts_dir_no_crash(self) -> None:
        report = build_report(self.dir, None)
        self.assertEqual(report["rows"], [])
        self.assertEqual(report["by_pair"], {})
        self.assertEqual(report["by_mode"]["baseline"]["runs"], 0)
        self.assertIn("| режим |", render_markdown(report))

    def test_empty_memory_json_is_baseline_and_missing_run_skipped(self) -> None:
        make_run(self.dir, "run-1", status="success", memory=None)
        (self.dir / "run-2").mkdir()  # без meta.json — пропускается
        report = build_report(self.dir, None)
        self.assertEqual(len(report["rows"]), 1)
        self.assertEqual(report["rows"][0]["mode"], "baseline")
        self.assertIsNone(report["by_mode"]["baseline"]["merged_rate"])

    def test_revert_rate_uses_known_outcomes_only(self) -> None:
        """Неполный outcomes.json не разбавляет долю откатов unknown-прогонами."""
        make_run(self.dir, "run-1", status="success", memory={"enabled": True})
        make_run(self.dir, "run-2", status="success", memory={"enabled": True})
        make_run(self.dir, "run-3", status="success", memory={"enabled": True})
        outcomes = {"run-1": {"reverted": True, "merged": False}}
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 1.0)
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.0)
        # Без исходов метрика не определена, а не 0%.
        self.assertIsNone(
            build_report(self.dir, None)["by_mode"]["retrieved"]["revert_rate"]
        )

    def test_seed_from_meta_propagated_and_zero_preserved(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={}, seed=42)
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, seed=42)
        make_run(self.dir, "pair2-baseline", status="success", memory={}, seed=0)
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True})
        report = build_report(self.dir, None)
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["pair1-baseline"]["seed"], 42)
        self.assertEqual(by_run["pair1-retrieved"]["seed"], 42)
        self.assertEqual(by_run["pair2-baseline"]["seed"], 0)  # 0 — валиден
        self.assertIsNone(by_run["pair2-retrieved"]["seed"])  # старый артефакт
        self.assertEqual(report["by_pair"]["pair1"]["seed"], 42)
        self.assertIs(report["by_pair"]["pair1"]["seed_mismatch"], False)
        # pair2: известен только один seed (0) — mismatch нет, общий seed 0.
        self.assertEqual(report["by_pair"]["pair2"]["seed"], 0)
        self.assertIs(report["by_pair"]["pair2"]["seed_mismatch"], False)

    def test_seed_mismatch_flagged_in_pair(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={}, seed=42)
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, seed=43)
        make_run(self.dir, "pair2-baseline", status="success", memory={})
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True})
        report = build_report(self.dir, None)
        self.assertIs(report["by_pair"]["pair1"]["seed_mismatch"], True)
        self.assertIsNone(report["by_pair"]["pair1"]["seed"])
        # Без seed везде — не mismatch (unknown), как у старых артефактов.
        self.assertIs(report["by_pair"]["pair2"]["seed_mismatch"], False)
        self.assertIsNone(report["by_pair"]["pair2"]["seed"])

    def test_markdown_table_renders(self) -> None:
        make_run(self.dir, "run-shadow", status="success",
                 memory={"shadow": True, "lesson_ids": ["a"]})
        text = render_markdown(build_report(self.dir, None))
        self.assertIn("| режим | прогонов |", text)
        self.assertIn("| baseline |", text)
        self.assertIn("| shadow | 1 |", text)
        self.assertIn("Вердикт", text)

    def test_quality_fields_extracted_from_artefacts(self) -> None:
        """Quality-поля берутся из meta.json / outcomes.json, без выдумок."""
        make_run(self.dir, "run-1", status="success", memory={})
        outcomes = {
            "run-1": {
                "merged": True,
                "valid_pr": True,
                "verify_passed": False,
                "merge_sha": "abcdef1234567890abcdef1234567890abcdef12",
                "retry_reason": "conflict",
                "patch_size": 142,
            }
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes),
                                                       encoding="utf-8")
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        row = report["rows"][0]
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], False)
        self.assertEqual(row["retry_reason"], "conflict")
        self.assertEqual(row["patch_size"], 142)
        self.assertEqual(row["merge_sha"],
                         "abcdef1234567890abcdef1234567890abcdef12")
        self.assertIs(row["merged"], True)

    def test_quality_fields_unknown_when_missing(self) -> None:
        """Отсутствующие данные — None ("unknown"), а не ложный вывод."""
        make_run(self.dir, "run-1", status="success", memory={})
        report = build_report(self.dir, None)
        row = report["rows"][0]
        self.assertIsNone(row["valid_pr"])
        self.assertIsNone(row["verify_passed"])
        self.assertIsNone(row["retry_reason"])
        self.assertIsNone(row["patch_size"])
        self.assertIsNone(row["merge_sha"])
        # merge_rate по режиму без исходов — не определена, а не 0.0.
        self.assertIsNone(report["by_mode"]["baseline"]["merged_rate"])

    def test_quality_fields_render_unknown_when_missing(self) -> None:
        """В markdown отсутствующие quality-поля — unknown, в конце строки."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        report = build_report(self.dir, None)
        text = render_markdown(report)
        # Позиционный порядок не ломается: merged сразу после прогона,
        # за ним attempts/wall/cost/iterations/…/body, а quality-колонки — в конце.
        self.assertIn("| pair1 | baseline | pair1-baseline | — | 2 |", text)
        self.assertIn("| ok | unknown | unknown |", text)
        self.assertNotIn("| pair1 | baseline | pair1-baseline | — | unknown |", text)
        self.assertNotIn("| pair1 | baseline | pair1-baseline | — | нет |", text)

    def test_bool_or_none_accepts_int_one_zero(self) -> None:
        """int 1/0 — известные булевы значения, а не «unknown»."""
        self.assertIs(bool_or_none(1), True)
        self.assertIs(bool_or_none(0), False)
        self.assertIs(bool_or_none(True), True)
        self.assertIs(bool_or_none(False), False)
        self.assertIsNone(bool_or_none(None))
        self.assertIsNone(bool_or_none(2))
        self.assertIsNone(bool_or_none(-1))
        self.assertIsNone(bool_or_none("1"))
        self.assertIsNone(bool_or_none("true"))

    def test_merge_and_revert_rate_with_int_flags(self) -> None:
        """int 1/0 в outcomes — известный исход, не разбавляется «unknown»."""
        make_run(self.dir, "run-1", status="success", memory={"enabled": True})
        make_run(self.dir, "run-2", status="success", memory={"enabled": True})
        outcomes = {
            "run-1": {"merged": 1, "reverted": 0},
            "run-2": {"merged": 0, "reverted": 1},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        self.assertEqual(report["by_mode"]["retrieved"]["merged_rate"], 0.5)
        self.assertEqual(report["by_mode"]["retrieved"]["revert_rate"], 0.5)
        rows = {r["run"]: r for r in report["rows"]}
        self.assertIs(rows["run-1"]["merged"], True)
        self.assertIs(rows["run-1"]["reverted"], False)
        self.assertIs(rows["run-2"]["merged"], False)
        self.assertIs(rows["run-2"]["reverted"], True)

    def test_quality_columns_at_end_of_markdown_row(self) -> None:
        """valid_pr/verify_passed — в конце строки пары, не между позиционными полями."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        outcomes = {
            "pair1-baseline": {"merged": True, "reverted": False, "iterations": 1,
                               "valid_pr": True, "verify_passed": True},
            "pair1-retrieved": {"merged": False, "reverted": True, "iterations": 2,
                                "valid_pr": False, "verify_passed": True},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        text = render_markdown(report)
        # Новый порядок колонок: пара, режим, прогон, merged, attempts, …, body,
        # valid_pr и verify_passed — последними.
        self.assertIn("| пара | режим | прогон | merged | attempts |", text)
        self.assertNotIn("merged | valid_pr | verify_passed | attempts", text)
        self.assertIn(
            "| pair1 | baseline | pair1-baseline | да | 2 | 91.0 | 0.5 | 1 | — | — | — | "
            "ok | да | да |",
            text,
        )
        self.assertIn(
            "|  | retrieved | pair1-retrieved | нет | 2 | 91.0 | 0.5 | 2 | — | — | — |  | "
            "нет | да |",
            text,
        )


class AbPairGroupingTest(unittest.TestCase):
    """P-H2.1: парная группировка A/B-отчёта, хэши тел issue, baseline-проверка."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_pair_grouping_by_pairs_json(self) -> None:
        runs = {
            "pair1": ["r-b1", "r-r1", "r-p1"],
            "pair2": ["r-b2", "r-r2", "r-p2"],
            "pair3": ["r-b3", "r-r3", "r-p3"],
        }
        memories = [
            {},
            {"enabled": True, "lesson_ids": ["a"]},
            {"playbook": True, "shadow": False, "enabled": False},
        ]
        modes = ["baseline", "retrieved", "playbook"]
        for pair_id, names in runs.items():
            for name, memory in zip(names, memories):
                make_run(self.dir, name, status="success", memory=memory,
                         issue_body=f"body of {pair_id}")
        pairs = {name: pair_id
                 for pair_id, names in runs.items() for name in names}
        pairs_path = self.dir.parent / "pairs.json"
        pairs_path.write_text(json.dumps(pairs), encoding="utf-8")
        report = build_report(self.dir, None, pairs_path)
        self.assertEqual(set(report["by_pair"]), {"pair1", "pair2", "pair3"})
        for pair_id, names in runs.items():
            entry = report["by_pair"][pair_id]
            self.assertEqual(
                {k for k in entry
                 if k not in ("body_mismatch", "body_unverified", "duplicates",
                              "seed", "seed_mismatch")},
                set(modes),
            )
            for name, mode in zip(names, modes):
                self.assertEqual(entry[mode]["run"], name)
                self.assertEqual(entry[mode]["pair"], pair_id)
            self.assertIs(entry["body_mismatch"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["r-b1"]["pair"], "pair1")
        self.assertEqual(by_run["r-r3"]["pair"], "pair3")
        # group_pairs и напрямую: rows + mapping
        direct = group_pairs(report["rows"], pairs)
        self.assertEqual(set(direct), {"pair1", "pair2", "pair3"})

    def test_pair_name_convention_fallback(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        make_run(self.dir, "pair2-baseline", status="success", memory={},
                 issue_body="other body")
        make_run(self.dir, "unrelated-run", status="success", memory={})
        report = build_report(self.dir, None)  # без --pairs: fallback по имени
        self.assertEqual(set(report["by_pair"]), {"pair1", "pair2"})
        self.assertEqual(report["by_pair"]["pair1"]["baseline"]["run"],
                         "pair1-baseline")
        self.assertEqual(report["by_pair"]["pair1"]["retrieved"]["run"],
                         "pair1-retrieved")
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["pair1-baseline"]["pair"], "pair1")
        self.assertIsNone(by_run["unrelated-run"]["pair"])
        self.assertNotIn("unrelated-run", report["by_pair"].get("pair1", {}))

    def test_pair_body_mismatch_flagged(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="body one")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body two")
        make_run(self.dir, "pair2-baseline", status="success", memory={},
                 issue_body="body three")
        make_run(self.dir, "pair2-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body three")
        report = build_report(self.dir, None)
        self.assertIs(report["by_pair"]["pair1"]["body_mismatch"], True)
        self.assertIs(report["by_pair"]["pair2"]["body_mismatch"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        # sha256 первых 4096 символов тела из meta.json
        self.assertEqual(by_run["pair1-baseline"]["issue_sha256"],
                         body_hash("body one"))
        self.assertEqual(by_run["pair1-retrieved"]["issue_sha256"],
                         body_hash("body two"))
        long_body = "x" * 5000
        make_run(self.dir, "pair3-baseline", status="success", memory={},
                 issue_body=long_body)
        make_run(self.dir, "pair3-retrieved", status="success",
                 memory={"enabled": True}, issue_body=long_body + "tail")
        report = build_report(self.dir, None)
        # хэш полного тела: различие после 4096-го символа тоже mismatch
        # (регрессия: раньше хэшировались первые 4096 символов — ложноотрицательный ok)
        self.assertEqual(by_hash(report, "pair3-baseline"),
                         body_hash(long_body))
        self.assertIs(report["by_pair"]["pair3"]["body_mismatch"], True)

    def test_run_summary_block_ignored_in_body_hash(self) -> None:
        """Run-сводка (`harness-summary`) не участвует в сверке тел пары.

        Живой факт 2026-12-06: у baseline/retrieved прогонов пар сводка в
        теле issue разная по построению («Следующий шаг», «План»), и пары
        18/19, 20/21, 22/23 давали body_mismatch при одинаковой постановке
        задачи. Сверяется задача — тело без блока сводки.
        """
        task = "<!-- ab-pair:pair1 -->\n\n## Задача\n\nСделай truncate.\n"
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body=task + "<!-- harness-summary v1 -->\n"
                          "## Harness: текущее состояние\n"
                          "- Следующий шаг: Задача выполнена.\n"
                          "<!-- /harness-summary -->\n")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True},
                 issue_body=task + "<!-- harness-summary v1 -->\n"
                          "## Harness: текущее состояние\n"
                          "- Следующий шаг: Критерии выполнены, шагов нет.\n"
                          "<!-- /harness-summary -->\n")
        report = build_report(self.dir, None)
        pair = report["by_pair"]["pair1"]
        self.assertIs(pair["body_mismatch"], False)
        self.assertIs(pair["body_unverified"], False)
        by_run = {r["run"]: r for r in report["rows"]}
        self.assertEqual(by_run["pair1-baseline"]["issue_sha256"],
                         by_run["pair1-retrieved"]["issue_sha256"])

    def test_unclosed_summary_block_stripped_to_end(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="task\n<!-- harness-summary v1 -->\nобрыв прогона A")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True},
                 issue_body="task\n<!-- harness-summary v1 -->\nобрыв прогона B")
        report = build_report(self.dir, None)
        self.assertIs(report["by_pair"]["pair1"]["body_mismatch"], False)

    def test_empty_issue_body_is_unverified_not_ok(self) -> None:
        # Пустое тело не подтверждает идентичность задачи: sha256("") был бы
        # «валидным» хэшем и давал ложный ok.
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="   \n")
        report = build_report(self.dir, None)
        entry = report["by_pair"]["pair1"]
        self.assertIs(entry["body_unverified"], True)
        self.assertIs(entry["body_mismatch"], False)
        self.assertIn("| n/a |", render_markdown(report))

    def test_pair_without_bodies_is_unverified(self) -> None:
        """Нет issue_body ни у одного прогона пары — «n/a», а не ложное «ok»."""
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True})
        report = build_report(self.dir, None)
        entry = report["by_pair"]["pair1"]
        self.assertIs(entry["body_mismatch"], False)
        self.assertIs(entry["body_unverified"], True)
        text = render_markdown(report)
        self.assertIn("| n/a |", text)
        self.assertNotIn("| ok |", text)

    def test_duplicate_mode_run_kept_and_counted(self) -> None:
        """Повторный прогон режима не затирает первый и участвует в сверке тел.

        Регрессия: раньше by_pair[pair][mode] перезаписывался, и retry с другим
        телом молча скрывал body_mismatch.
        """
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="A")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="B")
        make_run(self.dir, "pair1-retrieved-retry", status="success",
                 memory={"enabled": True}, issue_body="A")
        report = build_report(self.dir, None)
        self.assertEqual(len(report["rows"]), 3)
        entry = report["by_pair"]["pair1"]
        self.assertEqual(entry["retrieved"]["run"], "pair1-retrieved")
        self.assertEqual([d["run"] for d in entry["duplicates"]["retrieved"]],
                         ["pair1-retrieved-retry"])
        # хэши по всем строкам пары: A vs B vs A → mismatch не потерялся
        self.assertIs(entry["body_mismatch"], True)
        text = render_markdown(report)
        self.assertIn("pair1-retrieved-retry", text)
        self.assertIn("(dup)", text)

    def test_outcomes_with_non_dict_entries_no_crash(self) -> None:
        """outcomes `{"run": null}` и attempts не-список не роняют отчёт."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="A")
        meta_path = self.dir / "pair1-broken" / "meta.json"
        meta_path.parent.mkdir()
        meta_path.write_text(json.dumps(
            {"status": "success", "attempts": "garbage"}), encoding="utf-8")
        outcomes_path = self.dir.parent / "outcomes.json"
        outcomes_path.write_text(json.dumps({"pair1-baseline": None}), encoding="utf-8")
        report = build_report(self.dir, outcomes_path)
        self.assertIsNone(report["rows"][0]["merged"])
        self.assertEqual(report["rows"][1]["attempts"], 0)
        self.assertEqual(report["rows"][1]["wall_time_s"], 0.0)

    def test_malformed_memory_payload_no_crash(self) -> None:
        """memory.json с валидным JSON, но чужими типами не роняет отчёт."""
        run_a = make_run(self.dir, "run-a", status="success", memory={})
        (run_a / "memory.json").write_text(
            json.dumps({"filtered": [1, 2], "lesson_ids": "abc"}), encoding="utf-8")
        run_b = make_run(self.dir, "run-b", status="success", memory={})
        (run_b / "memory.json").write_text(
            json.dumps({"filtered": {"skipped": [1, 2]}}), encoding="utf-8")
        run_c = make_run(self.dir, "run-c", status="success", memory={})
        (run_c / "memory.json").write_text(
            json.dumps({"filtered": {"skipped": {"bad": "x", "ok": 2}}}),
            encoding="utf-8")
        rows = {r["run"]: r for r in build_report(self.dir, None)["rows"]}
        # Неверные типы = отсутствие данных, а не выдуманные счётчики.
        self.assertEqual(rows["run-a"]["lessons_selected"], 0)
        self.assertEqual(rows["run-a"]["lessons_skipped"], 0)
        self.assertEqual(rows["run-b"]["lessons_skipped"], 0)
        self.assertEqual(rows["run-c"]["lessons_skipped"], 2)

    def test_main_exit_2_on_input_and_write_errors(self) -> None:
        """CLI-ошибки входа/записи: exit 2 и stderr без traceback."""
        missing = self.dir.parent / "nope"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--artifacts", str(missing)]), 2)
        self.assertIn("error:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

        bad_pairs = self.dir.parent / "pairs.json"
        bad_pairs.write_text("[]", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["--artifacts", str(self.dir), "--pairs", str(bad_pairs)]), 2)
        self.assertNotIn("Traceback", stderr.getvalue())

        blocker = self.dir.parent / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["--artifacts", str(self.dir),
                      "--report", str(blocker / "report.json")]), 2)
        self.assertIn("error:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_report_and_markdown_are_byte_stable(self) -> None:
        """Повторный build даёт тот же порядок ключей JSON и тот же markdown."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="body", seed=1)
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body", seed=1)
        make_run(self.dir, "pair1-retrieved-retry", status="success",
                 memory={"enabled": True}, issue_body="other", seed=2)
        first = build_report(self.dir, None)
        second = build_report(self.dir, None)
        self.assertEqual(json.dumps(first, ensure_ascii=False),
                         json.dumps(second, ensure_ascii=False))
        self.assertEqual(render_markdown(first), render_markdown(second))

    def test_prompt_text_not_in_report_only_hash(self) -> None:
        """prompt.txt не попадает в отчёт: только sha256 для baseline-сверки."""
        sentinel = "PROMPT-SENTINEL-must-not-leak-1234567890"
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 prompt=sentinel)
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, prompt=sentinel + " + memory")
        report = build_report(self.dir, None)
        blob = json.dumps(report, ensure_ascii=False) + render_markdown(report)
        self.assertNotIn(sentinel, blob)

    def test_no_socket_calls(self) -> None:
        """build/render/CLI не открывают сетевых соединений."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="body", prompt="P")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="body", prompt="P+m")
        guard = AssertionError("network call from ab_report")
        with mock.patch("socket.socket", side_effect=guard), \
                mock.patch("socket.create_connection", side_effect=guard):
            report = build_report(self.dir, None)
            markdown = render_markdown(report)
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(["--artifacts", str(self.dir),
                             "--markdown", str(self.dir.parent / "out.md")])
        self.assertEqual(code, 0)
        self.assertIn("Baseline-проверка", markdown)

    def test_strict_rejects_bad_pairs_and_outcomes(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        bad_pairs = self.dir.parent / "pairs.json"
        bad_pairs.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_report(self.dir, None, bad_pairs, strict=True)
        bad_outcomes = self.dir.parent / "outcomes.json"
        bad_outcomes.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_report(self.dir, bad_outcomes, None, strict=True)
        missing = self.dir.parent / "nope.json"
        with self.assertRaises(ValueError):
            build_report(self.dir, None, missing, strict=True)
        # не-strict (библиотечный вызов) остаётся мягким: битый pairs-файл
        # игнорируется, пары собираются по имени (fallback pair<N>-)
        report = build_report(self.dir, None, bad_pairs)
        self.assertEqual(set(report["by_pair"]), {"pair1"})

    def test_baseline_prompt_identical_across_runs_passes(self) -> None:
        """Промпты baseline РАЗНЫХ пар закономерно различаются (issue в шаблоне).

        Регрессия: раньше все baseline пакета сравнивались с одним эталоном —
        корректный пакет с разными задачами браковался.
        """
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 prompt="PROMPT for issue 101")
        make_run(self.dir, "pair2-baseline", status="success", memory=None,
                 prompt="PROMPT for issue 102")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, prompt="PROMPT for issue 101 + memory")
        self.assertEqual(baseline_prompt_check(self.dir), [])
        report = build_report(self.dir, None)
        self.assertEqual(report["baseline_check"], [])

    def test_baseline_prompt_divergence_is_reported(self) -> None:
        """Два baseline одной пары с разными промптами — нарушение (смещение базы)."""
        make_run(self.dir, "pair1-a-baseline", status="success", memory={},
                 prompt="PROMPT-A")
        make_run(self.dir, "pair1-b-baseline", status="success", memory={},
                 prompt="PROMPT-A (подменён)")
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(violations)
        self.assertTrue(any("pair1-b-baseline" in v for v in violations))
        report = build_report(self.dir, None)
        self.assertEqual(report["baseline_check"], violations)

    def test_baseline_prompt_divergence_needs_pairs_map_for_custom_names(self) -> None:
        """Имена без `pair<N>-` связываются через --pairs (JSON run->pair):
        с картой — сверка внутри пары идёт (идентичные промпты проходят),
        без карты у baseline нет эталона и промпт-сверки не происходит."""
        make_run(self.dir, "exp1-base", status="success", memory={},
                 prompt="P-1")
        make_run(self.dir, "exp1-again", status="success", memory=None,
                 prompt="P-1")
        make_run(self.dir, "exp1-other", status="success", memory=None,
                 prompt="P-1")
        pairs = {"exp1-base": "p1", "exp1-again": "p1", "exp1-other": "p1"}
        self.assertEqual(baseline_prompt_check(self.dir, pairs), [])
        self.assertEqual(baseline_prompt_check(self.dir), [])
        # связка реально работает: подменённый промпт в паре ловится
        (self.dir / "exp1-other" / "prompt.txt").write_text("P-2", encoding="utf-8")
        self.assertTrue(any("exp1-other" in v
                            for v in baseline_prompt_check(self.dir, pairs)))
        # и через build_report: --pairs передаётся в baseline_check
        pairs_path = self.dir.parent / "pairs.json"
        pairs_path.write_text(json.dumps(pairs), encoding="utf-8")
        report = build_report(self.dir, None, pairs_path)
        self.assertTrue(report["baseline_check"])

    def test_baseline_memory_flags_must_be_off(self) -> None:
        # Имя говорит baseline, а memory.json включил память — нарушение.
        make_run(self.dir, "pair1-baseline", status="success",
                 memory={"enabled": True}, prompt="P")
        make_run(self.dir, "pair2-baseline", status="success",
                 memory={"playbook": True, "shadow": False, "enabled": False},
                 prompt="P")
        make_run(self.dir, "pair3-baseline", status="success", memory={},
                 prompt="P")
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-baseline" in v and "enabled" in v
                            for v in violations))
        self.assertTrue(any("pair2-baseline" in v and "playbook" in v
                            for v in violations))
        # pair3-baseline чист: флаги выключены, промпт совпадает с pair1/pair2
        self.assertFalse(any("pair3-baseline" in v for v in violations))

    def test_markdown_renders_pair_table(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same", prompt="P")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="DIFFERENT", prompt="P+m")
        outcomes = {
            "pair1-baseline": {"merged": True, "reverted": False, "iterations": 1},
            "pair1-retrieved": {"merged": False, "reverted": True, "iterations": 3},
        }
        (self.dir.parent / "outcomes.json").write_text(json.dumps(outcomes))
        report = build_report(self.dir, self.dir.parent / "outcomes.json")
        text = render_markdown(report)
        self.assertIn("## Пары", text)
        self.assertIn("| пара | режим | прогон |", text)
        self.assertIn("| pair1 | baseline | pair1-baseline | да |", text)
        self.assertIn("|  | retrieved | pair1-retrieved | нет |", text)
        self.assertIn("⚠ MISMATCH", text)
        self.assertIn("## Baseline-проверка", text)


class AbFeaturesReportTest(unittest.TestCase):
    """Arm features: приоритет источников и tri-state агрегат by_features."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def row(self, report: dict, run: str) -> dict:
        return next(r for r in report["rows"] if r["run"] == run)

    def test_features_of_source_priority(self) -> None:
        memory = {"enabled": True}
        self.assertEqual(
            features_of(memory, {"memory_mode": "full", "en_prompt_ru_response": "on"},
                        {"features": ["memory_lessons"]}, ["en_prompt"]),
            (["en_prompt"], "arms"),
        )
        self.assertEqual(
            features_of(memory, {"memory_mode": "full"}, {"features": ["memory_lessons"]}),
            (["memory_full"], "features.json"),
        )
        self.assertEqual(
            features_of(memory, {}, {"features": ["memory_full", "en_prompt"]}),
            (["memory_full", "en_prompt"], "batch-report"),
        )
        # Старый батч-отчёт без features: неизвестно → fallback на memory.json.
        self.assertEqual(
            features_of(memory, {}, {"features": None}),
            (["memory_lessons"], "memory"),
        )
        self.assertEqual(features_of(memory, {}, {}), (["memory_lessons"], "memory"))
        # Явный пустой набор остаётся ответом батч-отчёта.
        self.assertEqual(features_of(memory, {}, {"features": []}), ([], "batch-report"))
        self.assertEqual(features_of(memory), (["memory_lessons"], "memory"))
        self.assertEqual(features_of({}), ([], "memory"))

    def test_feature_key_is_order_insensitive(self) -> None:
        self.assertEqual(feature_key(["memory_full", "en_prompt"]), "en_prompt+memory_full")
        self.assertEqual(feature_key([]), "bare")
        self.assertEqual(feature_key(None), "bare")

    def test_by_features_groups_same_feature_set(self) -> None:
        for name in ("pair1-retrieved", "pair2-retrieved"):
            make_run(self.dir, name, status="success", memory={"enabled": True},
                     files={"features.json": json.dumps(
                         {"memory_mode": "full", "en_prompt_ru_response": "on"})})
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        report = build_report(self.dir, None)

        grouped = report["by_features"]
        self.assertEqual(set(grouped), {"bare", "en_prompt+memory_full"})
        full = grouped["en_prompt+memory_full"]
        self.assertEqual(full["runs"], 2)
        self.assertEqual(full["features"], ["memory_full", "en_prompt"])
        self.assertTrue(full["little_data"])  # 2 < 3
        self.assertEqual(grouped["bare"]["runs"], 1)
        self.assertEqual(self.row(report, "pair1-retrieved")["features_source"], "features.json")
        self.assertEqual(self.row(report, "pair1-baseline")["feature_key"], "bare")

    def test_tristate_rate_ignores_unknown(self) -> None:
        # Знаменатель rate — только известные valid_pr/verify: None не провал.
        make_run(self.dir, "run-a", status="success", memory={},
                 files={
                     "pr.json": json.dumps({"number": 5, "state": "open",
                                            "changed_files": 1, "additions": 1,
                                            "deletions": 0}),
                     "publish-report.json": json.dumps({"conclusion": "success"}),
                     "meta-review.json": json.dumps({"verdict": "approve"}),
                 })
        make_run(self.dir, "run-b", status="success", memory={})
        make_run(self.dir, "run-c", status="success", memory={},
                 files={"publish-report.json": json.dumps(
                     {"pr": 6, "conclusion": "failure"})})
        bare = build_report(self.dir, None)["by_features"]["bare"]
        # valid_pr: True и False известны, run-b None → 1/2, а не 1/3.
        self.assertEqual(bare["valid_pr"], {"known": 2, "passed": 1, "rate": 0.5})
        self.assertEqual(bare["verify_passed"], {"known": 2, "passed": 1, "rate": 0.5})
        self.assertEqual(bare["avg_patch_size"], 1.0)
        self.assertEqual(bare["avg_patch_files"], 1.0)
        self.assertEqual(bare["review"], {"pass": 1, "fail": 0, "missing": 2})

    def test_batch_report_index_by_run_and_issue(self) -> None:
        batch = Path(self.dir.parent) / "ab_batch_report.json"
        batch.write_text(json.dumps({"pairs": [
            {"pair": "p1", "features": {"baseline": [], "retrieved": ["memory_full"]},
             "baseline": {"issue": 7, "run_id": 21, "valid_pr": True,
                          "verify_passed": True, "patch_size": 10,
                          "patch_files": ["a.py"]},
             "retrieved": {"issue": 8, "run_id": 22, "valid_pr": False,
                           "verify_passed": False}},
        ]}), encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={}, extra_meta={"run_id": 21})
        make_run(self.dir, "run-b", status="success", memory={"enabled": True},
                 extra_meta={"run_id": 22})
        make_run(self.dir, "run-c", status="success", memory={}, extra_meta={"issue": 7})
        report = build_report(self.dir, None, batch_report_path=batch)
        a, b, c = (self.row(report, name) for name in ("run-a", "run-b", "run-c"))
        self.assertEqual((a["features"], a["features_source"]), ([], "batch-report"))
        self.assertEqual((b["features"], b["features_source"]),
                         (["memory_full"], "batch-report"))
        # run_id нет — индекс находит запись по issue.
        self.assertEqual((c["features"], c["features_source"]), ([], "batch-report"))
        # quality из батч-отчёта: patch/verify/valid_pr в форме строки отчёта.
        self.assertEqual((a["patch_size"], a["patch_files"]), (10, ["a.py"]))
        self.assertIs(a["verify_passed"], True)
        self.assertIs(a["valid_pr"], True)
        self.assertIs(b["verify_passed"], False)
        self.assertIs(b["valid_pr"], False)
        self.assertIn("batch-report", a["quality_source"])

    def test_batch_report_without_features_falls_back_to_memory(self) -> None:
        batch = Path(self.dir.parent) / "ab_batch_report.json"
        batch.write_text(json.dumps({"pairs": [
            {"pair": "p1", "retrieved": {"issue": 8, "run_id": 22}},
        ]}), encoding="utf-8")
        make_run(self.dir, "run-b", status="success", memory={"enabled": True},
                 extra_meta={"run_id": 22})
        report = build_report(self.dir, None, batch_report_path=batch)
        row = self.row(report, "run-b")
        self.assertEqual((row["features"], row["features_source"]),
                         (["memory_lessons"], "memory"))
        # Quality из батч-отчёта при этом не теряется.
        self.assertIn("batch-report", row["quality_source"])

    def test_arms_override_batch_report(self) -> None:
        batch = Path(self.dir.parent) / "ab_batch_report.json"
        batch.write_text(json.dumps({"pairs": [
            {"pair": "p1", "features": {"baseline": []},
             "baseline": {"issue": 7, "run_id": 21}},
        ]}), encoding="utf-8")
        arms = Path(self.dir.parent) / "arms.json"
        arms.write_text(json.dumps({"run-a": ["en_prompt"], "run-b": ["memory_full"]}),
                        encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={}, extra_meta={"run_id": 21})
        make_run(self.dir, "run-b", status="success", memory={"enabled": True})
        report = build_report(self.dir, None, batch_report_path=batch, arms_path=arms)
        self.assertEqual(self.row(report, "run-a")["features"], ["en_prompt"])
        self.assertEqual(self.row(report, "run-b")["features"], ["memory_full"])
        self.assertEqual(self.row(report, "run-a")["features_source"], "arms")

    def test_strict_rejects_bad_batch_and_arms(self) -> None:
        bad = Path(self.dir.parent) / "bad.json"
        bad.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_batch_index(bad, strict=True)
        with self.assertRaises(ValueError):
            load_arms(bad, strict=True)
        self.assertEqual(load_batch_index(bad),
                         {"by_issue": {}, "by_run": {}, "pairs": {}})
        self.assertEqual(load_arms(bad), {})
        missing = Path(self.dir.parent) / "nope.json"
        with self.assertRaises(ValueError):
            build_report(self.dir, None, batch_report_path=missing, strict=True)
        with self.assertRaises(ValueError):
            build_report(self.dir, None, arms_path=missing, strict=True)

    def test_by_mode_unchanged_by_features(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-retrieved", status="success", memory={"enabled": True})
        before = build_report(self.dir, None)["by_mode"]
        for name in ("pair1-baseline", "pair1-retrieved"):
            (self.dir / name / "features.json").write_text(
                json.dumps({"memory_mode": "full", "en_prompt_ru_response": "on"}),
                encoding="utf-8",
            )
        after = build_report(self.dir, None)
        self.assertEqual(after["by_mode"], before)
        # by_mode группирует по memory.json (derive_mode), а не по features.json
        self.assertEqual(after["by_mode"]["baseline"]["runs"], 1)
        self.assertEqual(after["by_mode"]["retrieved"]["runs"], 1)
        self.assertEqual(after["by_mode"]["full"]["runs"], 0)
        self.assertEqual(after["rows"][0]["feature_key"], "en_prompt+memory_full")

    def test_markdown_renders_features_tables(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={"enabled": True})
        text = render_markdown(build_report(self.dir, None))
        self.assertIn("## По фичам arm'а: качество кода", text)
        self.assertIn("| memory_lessons", text)
        self.assertIn("## Диагностика", text)
        self.assertIn("vs full", text)

    @staticmethod
    def _cells(line: str) -> list[str]:
        return [cell.strip() for cell in line.strip().strip("|").split("|")]

    def test_markdown_tables_have_matching_column_counts(self) -> None:
        """Каждая таблица: header = separator = строки данных по числу колонок."""
        make_run(self.dir, "pair1-baseline", status="success", memory={},
                 issue_body="same body")
        make_run(self.dir, "pair1-retrieved", status="success",
                 memory={"enabled": True}, issue_body="same body")
        lines = render_markdown(build_report(self.dir, None)).splitlines()
        checked = 0
        for index in range(1, len(lines)):
            cells = self._cells(lines[index])
            if not cells or not all(
                set(cell) <= {"-", ":"} and "-" in cell for cell in cells
            ):
                continue  # не разделитель таблицы
            header = self._cells(lines[index - 1])
            self.assertEqual(
                len(cells), len(header),
                f"separator/header mismatch:\n{lines[index - 1]}\n{lines[index]}",
            )
            checked += 1
            for row in lines[index + 1:]:
                if not row.startswith("|"):
                    break
                self.assertEqual(
                    len(self._cells(row)), len(header),
                    f"row/header mismatch:\n{lines[index - 1]}\n{row}",
                )
        # features, by_mode, пары, диагностика
        self.assertGreaterEqual(checked, 4)

    def test_by_features_merge_rate_counts_merge_sha(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={"enabled": True})
        make_run(self.dir, "run-b", status="success", memory={"enabled": True})
        outcomes = Path(self.dir.parent) / "outcomes.json"
        outcomes.write_text(json.dumps({
            "run-a": {"merged": False},
            "run-b": {"merge_sha": "abc123"},
        }), encoding="utf-8")
        report = build_report(self.dir, outcomes)
        agg = report["by_features"]["memory_lessons"]
        # merged_rate сохраняет прежний смысл: только явный outcomes.merged.
        self.assertEqual(agg["merged_rate"], 0.0)
        # merge_rate учитывает merge_sha как факт merge (как в by_mode).
        self.assertEqual(agg["merge_rate"], 0.5)
        text = render_markdown(report)
        row = next(line for line in text.splitlines()
                   if line.startswith("| memory_lessons"))
        self.assertIn("| 50%/— |", row)


class AbSidecarQualityTest(unittest.TestCase):
    """Quality из sidecar-файлов прогона: tri-state, pending ≠ провал."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def row(self, run: str = "run-a", **kwargs) -> dict:
        report = build_report(self.dir, None)
        return next(r for r in report["rows"] if r["run"] == run)

    def test_quality_from_sidecars(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={
                "pr.json": json.dumps({
                    "number": 12, "state": "open", "head": {"sha": "abc123"},
                    "changed_files": 2, "additions": 10, "deletions": 3,
                }),
                "publish-report.json": json.dumps({"conclusion": "success"}),
                "meta-review.json": json.dumps({"verdict": "approve"}),
                "judge.json": json.dumps({"passed": True, "score": 0.8}),
            },
        )
        row = self.row()
        self.assertEqual(row["pr"], 12)
        self.assertEqual(row["pr_head_sha"], "abc123")
        self.assertEqual(row["pr_state"], "open")
        self.assertEqual((row["patch_size"], row["patch_file_count"]), (13, 2))
        self.assertIsNone(row["patch_files"])  # список файлов sidecar не даёт
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["review_verdict"], "pass")
        self.assertIs(row["valid_pr"], True)
        self.assertEqual(row["judge_score"], 0.8)
        for name in ("pr.json", "publish-report.json", "meta-review.json", "judge.json"):
            self.assertIn(name, row["quality_source"])

    def test_sidecar_pending_is_unknown_not_failure(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={
                "publish-report.json": json.dumps({"conclusion": "queued"}),
                "meta-review.json": json.dumps({"verdict": "pending"}),
                "pr.json": json.dumps({"number": 13, "state": "open"}),
            },
        )
        row = self.row()
        self.assertIsNone(row["verify_passed"])  # pending ≠ False
        self.assertEqual(row["review_verdict"], "missing")
        self.assertIsNone(row["valid_pr"])  # PR есть, размер патча неизвестен
        self.assertEqual(row["pr"], 13)

    def test_no_sidecars_quality_unknown(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={})
        self.assertEqual(sidecar_quality(self.dir / "run-a"), {})
        row = self.row()
        self.assertIsNone(row["valid_pr"])
        self.assertIsNone(row["verify_passed"])
        self.assertEqual(row["review_verdict"], "missing")
        self.assertEqual(row["quality_source"], "artifact")

    def test_invisible_pr_is_unknown_not_invalid(self) -> None:
        """PR известен по publish-отчёту, но данных о нём нет → valid_pr None.

        Недоступный get_pull/невидимый PR не должен засчитываться как False:
        by_features rate считает только известные значения.
        """
        make_run(self.dir, "run-a", status="success", memory={},
                 files={"publish-report.json": json.dumps(
                     {"pr": 17, "conclusion": "success"})})
        row = self.row()
        self.assertEqual(row["pr"], 17)
        self.assertIsNone(row["valid_pr"])

    def test_publish_failure_is_known_invalid(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={},
                 files={"publish-report.json": json.dumps(
                     {"pr": 17, "conclusion": "failure"})})
        row = self.row()
        self.assertIs(row["valid_pr"], False)
        self.assertIs(row["verify_passed"], False)

    def test_sidecar_review_result_prefix(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"meta-review.json": json.dumps(
                {"status": "completed", "result": "FAIL: nope"})},
        )
        self.assertEqual(self.row()["review_verdict"], "fail")

    def test_sidecar_merged_state_and_fallback_name(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"pull-request.json": json.dumps(
                {"number": 14, "merged_at": "2026-12-01T00:00:00Z",
                 "changed_files": 1})},
        )
        row = self.row()
        self.assertEqual(row["pr_state"], "merged")
        self.assertIn("pull-request.json", row["quality_source"])

    def test_sidecar_invalid_first_name_tries_alternative(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={
                "publish-report.json": "{not valid json",
                "publish_report.json": json.dumps({"conclusion": "success"}),
            },
        )
        row = self.row()
        self.assertIs(row["verify_passed"], True)
        self.assertIn("publish_report.json", row["quality_source"])
        self.assertNotIn("publish-report.json", row["quality_source"])


class AttemptVerdictTest(unittest.TestCase):
    """attempts[].verify/review в реальной форме fah-work run_chain."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def row(self, name: str = "run-a") -> dict:
        report = build_report(self.dir, None)
        return next(r for r in report["rows"] if r["run"] == name)

    def test_tri_verify_real_check_list(self) -> None:
        ok = [
            {"name": "unit", "ok": True, "duration_s": 12.5, "error": None},
            {"name": "docs", "ok": True, "duration_s": 1.0, "error": None},
        ]
        self.assertIs(tri_verify(ok), True)
        failed = ok + [{"name": "lint", "ok": False, "duration_s": 0.2, "error": "exit 1"}]
        self.assertIs(tri_verify(failed), False)
        # error при ok=True не теряется: проверка оставила ошибку в артефакте
        self.assertIs(tri_verify([{"name": "x", "ok": True, "error": "boom"}]), False)
        self.assertIsNone(tri_verify([]))  # проверок не было = неизвестно
        self.assertIsNone(tri_verify([{"name": "x"}]))  # нет ok/error
        self.assertIsNone(tri_verify([{"name": "x", "ok": True}, {"name": "y"}]))
        # скалярные формы старых артефактов не сломаны
        self.assertIs(tri_verify(True), True)
        self.assertIs(tri_verify(False), False)
        self.assertIs(tri_verify("ok"), True)
        self.assertIsNone(tri_verify("garbage"))

    def test_review_state_real_review_dict(self) -> None:
        review = {"status": "completed", "result": "PASS: patch looks good", "model": "m"}
        self.assertEqual(review_state(review), "pass")
        # FAIL не должен теряться: точного членства "FAIL: ..." в множестве нет
        self.assertEqual(
            review_state({"status": "completed", "result": "FAIL: broken tests", "model": "m"}),
            "fail",
        )
        # completed без result не делает ревью пройденным
        self.assertEqual(review_state({"status": "completed", "model": "m"}), "missing")
        self.assertEqual(review_state({"verdict": "approve"}), "pass")
        self.assertEqual(review_state({"passed": False}), "fail")
        self.assertEqual(review_state("garbage"), "missing")

    def test_attempt_verify_and_review_aggregate(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            extra_meta={"attempts": [
                {"kind": "route", "duration_s": 10,
                 "verify": [{"name": "unit", "ok": False, "duration_s": 1,
                             "error": "boom"}],
                 "review": {"status": "completed", "result": "FAIL: unit red",
                            "model": "m"}},
            ]},
        )
        make_run(
            self.dir, "run-b", status="success", memory={},
            extra_meta={"attempts": [
                {"kind": "route", "duration_s": 5,
                 "verify": [{"name": "unit", "ok": True, "duration_s": 1,
                             "error": None}],
                 "review": {"status": "completed", "result": "PASS: fine",
                            "model": "m"}},
            ]},
        )
        failed = self.row("run-a")
        self.assertIs(failed["verify_agent"], False)
        self.assertIs(failed["verify_passed"], False)
        self.assertEqual(failed["review_agent"], "fail")
        self.assertEqual(failed["review_verdict"], "fail")
        passed = self.row("run-b")
        self.assertIs(passed["verify_agent"], True)
        self.assertEqual(passed["review_agent"], "pass")
        # PASS в попытке не фабрикует review_verdict: только FAIL переносится.
        self.assertEqual(passed["review_verdict"], "missing")


class AssemblerMetricsTest(unittest.TestCase):
    """T123: поля выбора assembler'а в строке отчёта и агрегате by_mode."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def report(self) -> dict:
        return build_report(self.dir, None)

    def row(self, name: str) -> dict:
        return next(r for r in self.report()["rows"] if r["run"] == name)

    def test_assembler_fields_from_candidate_report_sidecar(self) -> None:
        """decision/decision_source/assembler — из candidate_report.json."""
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"candidate_report.json": json.dumps({
                "schema": "harness2-candidate-report/v1",
                "decision": "MERGED",
                "decision_source": "assembler",
                "assembler": {"present": True, "valid": True,
                              "model": "assembler-model", "strategy": None,
                              "notes": ["internal detail"]},
            })},
        )
        row = self.row("run-a")
        self.assertEqual(row["decision"], "MERGED")
        self.assertEqual(row["decision_source"], "assembler")
        # Компактная проекция: model/strategy/valid, без notes/patch.
        self.assertEqual(row["assembler"],
                         {"model": "assembler-model", "valid": True})
        # valid=True секции assembler даёт verify=pass.
        self.assertEqual(row["assembler_verify"], "pass")
        # Sidecar читается: имя файла в quality_sources.
        self.assertIn("candidate_report.json", row["quality_source"])

    def test_assembler_fields_fallback_to_sources(self) -> None:
        """Без sidecar явные поля outcomes.json тоже признаются."""
        outcomes = Path(self.dir.parent) / "outcomes.json"
        outcomes.write_text(json.dumps({
            "run-a": {"decision": "A", "decision_source": "fallback",
                      "assembler_verify": "fail"},
        }), encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={})
        report = build_report(self.dir, outcomes)
        row = report["rows"][0]
        self.assertEqual(row["decision"], "A")
        self.assertEqual(row["decision_source"], "fallback")
        self.assertEqual(row["assembler_verify"], "fail")
        self.assertIsNone(row["assembler"])

    def test_assembler_fields_unknown_when_missing(self) -> None:
        """Нет ни sidecar, ни явных полей — None (unknown), не «нет выбора»."""
        make_run(self.dir, "run-a", status="success", memory={})
        row = self.row("run-a")
        self.assertIsNone(row["decision"])
        self.assertIsNone(row["decision_source"])
        self.assertIsNone(row["assembler"])
        self.assertIsNone(row["assembler_verify"])

    def test_assembler_sidecar_without_decision_is_unknown(self) -> None:
        """Чужой/неполный JSON sidecar не создаёт поля и не фабрикует выбор."""
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"candidate_report.json": json.dumps({"rows": []})},
        )
        row = self.row("run-a")
        self.assertIsNone(row["decision"])
        self.assertIsNone(row["decision_source"])
        self.assertIsNone(row["assembler_verify"])

    def test_assembler_choices_aggregate(self) -> None:
        """by_mode: распределение решений, known/unknown, модели, verify."""
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"candidate_report.json": json.dumps({
                "decision": "A", "decision_source": "assembler",
                "assembler": {"valid": True, "model": "asm-x"},
            })},
        )
        make_run(
            self.dir, "run-b", status="success", memory={},
            files={"candidate_report.json": json.dumps({
                "decision": "B", "decision_source": "fallback",
                "assembler": {"valid": False, "model": "asm-x"},
            })},
        )
        make_run(
            self.dir, "run-c", status="success", memory={},
            files={"candidate_report.json": json.dumps({
                "decision": "A", "decision_source": "assembler",
                "assembler": {"valid": True, "model": "asm-y"},
            })},
        )
        make_run(self.dir, "run-d", status="success", memory={})
        agg = self.report()["by_mode"]["baseline"]
        self.assertEqual(agg["assembler_choices"], {"A": 2, "B": 1})
        self.assertEqual(agg["assembler_known"], 3)
        self.assertEqual(agg["assembler_unknown"], 1)
        self.assertEqual(agg["assembler_models"], ["asm-x", "asm-y"])
        self.assertEqual(agg["assembler_verify_pass"], 2)
        self.assertEqual(agg["assembler_verify_fail"], 1)

    def test_assembler_markdown_columns(self) -> None:
        """Markdown: новые колонки в конце строки quality-таблицы."""
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"candidate_report.json": json.dumps({
                "decision": "MERGED", "decision_source": "assembler",
                "assembler": {"valid": True, "model": "asm-x"},
            })},
        )
        text = render_markdown(self.report())
        self.assertIn(
            "| run | mode | valid_pr | verify_passed | merge_sha | retries "
            "| retry_reason | regression_files | patch_size | cost_usd "
            "| assembler | assembler decision | assembler verify |",
            text,
        )
        row_line = next(
            line for line in text.splitlines() if line.startswith("| run-a ")
        )
        self.assertIn(
            "| model=asm-x, valid=True | MERGED (assembler) | pass |",
            row_line,
        )

    def test_assembler_markdown_unknown_renders(self) -> None:
        """Прогон без assembler-данных — unknown во всех трёх колонках."""
        make_run(self.dir, "run-a", status="success", memory={})
        text = render_markdown(self.report())
        row_line = next(
            line for line in text.splitlines() if line.startswith("| run-a ")
        )
        self.assertIn("| unknown | unknown | unknown |", row_line)

    def test_assembler_meta_json_verify_verdict_not_used(self) -> None:
        """verify.verdict из assembler/meta.json — вердикт кандидата, не шага:
        самопроверку assembler'а из него не фабрикуем."""
        make_run(self.dir, "run-a", status="success", memory={})
        assembler_dir = self.dir / "run-a" / "assembler"
        assembler_dir.mkdir(parents=True, exist_ok=True)
        (assembler_dir / "meta.json").write_text(
            json.dumps({"model": "asm-x",
                        "verify": {"verdict": "pass", "attempts": 1}}),
            encoding="utf-8",
        )
        self.assertIsNone(self.row("run-a")["assembler_verify"])


class AgreementMetricsTest(unittest.TestCase):
    """Harness² meta-review agreement (fah-verify#77, PR3): строка и by_mode."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def report(self) -> dict:
        return build_report(self.dir, None)

    def row(self, name: str) -> dict:
        return next(r for r in self.report()["rows"] if r["run"] == name)

    @staticmethod
    def _meta_review_result(agreement: str, verdict: str = "approve") -> str:
        return json.dumps({
            "repo": "owner/name", "pr": 7,
            "verdict": verdict, "conclusion": "success",
            "degraded": False,
            "harness2": {
                "candidates": [
                    {"stream": 1, "model": "m1", "strategy": "focused",
                     "verdict": verdict, "reasons": ["a"]},
                    {"stream": 2, "model": "m2", "strategy": "adversarial",
                     "verdict": verdict, "reasons": ["b"]},
                ],
                "assembler": {"stream": 3, "model": "m3",
                              "verdict": verdict, "rationale": "x"},
                "agreement": agreement,
                "degraded": False,
                "assembler_changed_majority": False,
            },
        })

    def test_agreement_from_meta_review_result_sidecar(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"meta-review-result.json": self._meta_review_result("unanimous")},
        )
        row = self.row("run-a")
        self.assertEqual(row["agreement"], "unanimous")
        self.assertIn("meta-review-result.json", row["quality_source"])

    def test_agreement_from_meta_review_sidecar_nested(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"meta-review.json": json.dumps({
                "verdict": "approve",
                "harness2": {"agreement": "split"},
            })},
        )
        self.assertEqual(self.row("run-a")["agreement"], "split")

    def test_agreement_flat_outcomes_fallback(self) -> None:
        outcomes = Path(self.dir.parent) / "outcomes.json"
        outcomes.write_text(json.dumps({
            "run-a": {"agreement": "assembler_overrides"},
        }), encoding="utf-8")
        make_run(self.dir, "run-a", status="success", memory={})
        row = build_report(self.dir, outcomes)["rows"][0]
        self.assertEqual(row["agreement"], "assembler_overrides")

    def test_agreement_unknown_when_missing_or_outside_schema(self) -> None:
        make_run(self.dir, "run-a", status="success", memory={})
        make_run(
            self.dir, "run-b", status="success", memory={},
            files={"meta-review.json": json.dumps({
                "verdict": "approve", "harness2": {"agreement": "bogus"},
            })},
        )
        by_run = {r["run"]: r for r in self.report()["rows"]}
        self.assertIsNone(by_run["run-a"]["agreement"])
        self.assertIsNone(by_run["run-b"]["agreement"])

    def test_agreement_aggregate_counts_and_shares(self) -> None:
        for name, agreement in (
            ("run-a", "unanimous"),
            ("run-b", "unanimous"),
            ("run-c", "split"),
            ("run-d", "assembler_overrides"),
        ):
            make_run(
                self.dir, name, status="success", memory={},
                files={
                    "meta-review-result.json": self._meta_review_result(agreement)
                },
            )
        make_run(self.dir, "run-e", status="success", memory={})
        agg = self.report()["by_mode"]["baseline"]
        self.assertEqual(
            agg["agreement_counts"],
            {
                "unanimous": 2,
                "majority": 0,
                "split": 1,
                "assembler_overrides": 1,
            },
        )
        self.assertEqual(agg["agreement_known"], 4)
        self.assertEqual(agg["agreement_unknown"], 1)
        self.assertEqual(agg["agreement_shares"]["unanimous"], 0.5)
        self.assertEqual(agg["agreement_shares"]["split"], 0.25)
        self.assertEqual(agg["agreement_shares"]["majority"], 0.0)

    def test_agreement_markdown_columns(self) -> None:
        make_run(
            self.dir, "run-a", status="success", memory={},
            files={"meta-review-result.json": self._meta_review_result("unanimous")},
        )
        make_run(self.dir, "run-b", status="success", memory={})
        text = render_markdown(self.report())
        self.assertIn(
            "| режим | прогонов | merged rate | revert rate | avg attempts "
            "| avg wall, с | cost, $ | уроков в промпте | valid PR rate "
            "| verify rate | merge rate | retries avg | patch size avg "
            "| regression files | agreement |",
            text,
        )
        mode_line = next(
            line for line in text.splitlines() if line.startswith("| baseline |")
        )
        self.assertIn(
            "| unanimous=100% (1/1), majority=0% (0/1), split=0% (0/1), "
            "assembler_overrides=0% (0/1) |",
            mode_line,
        )
        self.assertIn(
            "| run | mode | valid_pr | verify_passed | merge_sha | retries "
            "| retry_reason | regression_files | patch_size | cost_usd "
            "| assembler | assembler decision | assembler verify | agreement |",
            text,
        )
        row_a = next(
            line for line in text.splitlines() if line.startswith("| run-a ")
        )
        self.assertIn("| unanimous |", row_a)
        row_b = next(
            line for line in text.splitlines() if line.startswith("| run-b ")
        )
        self.assertIn("| unknown |", row_b)

    def test_agreement_empty_mode_renders_unknown(self) -> None:
        text = render_markdown(self.report())
        mode_line = next(
            line for line in text.splitlines() if line.startswith("| baseline |")
        )
        self.assertIn("| unknown |", mode_line)


class JsonHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_load_json_handles_bad_utf8_deep_json_and_giant_int(self) -> None:
        from scripts.ab_report import load_json

        bad_utf8 = self.dir / "bad_utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        self.assertEqual(load_json(bad_utf8), {})

        deep_json = self.dir / "deep.json"
        deep_json.write_text("{}", encoding="utf-8")
        with mock.patch("scripts.ab_report.json.loads", side_effect=RecursionError("depth")):
            self.assertEqual(load_json(deep_json), {})

        giant_int = self.dir / "giant.json"
        giant_int.write_text('{"n": ' + ("9" * 4301) + "}", encoding="utf-8")
        self.assertEqual(load_json(giant_int), {})

    def test_sidecar_and_aggregates_ignore_nan_infinity_and_allow_nan_false(self) -> None:
        from scripts.ab_report import main as report_main, sidecar_quality

        make_run(
            self.dir,
            "run-a",
            status="success",
            memory={},
            files={"judge.json": '{"verdict": "pass", "score": NaN}'},
            extra_meta={"retries": float("nan"), "patch_size": float("inf")},
        )
        make_run(
            self.dir,
            "run-b",
            status="success",
            memory={},
            files={"judge.json": '{"verdict": "pass", "score": Infinity}'},
        )
        # judge_score с NaN/Infinity не попадает в sidecar_quality.
        self.assertNotIn("judge_score", sidecar_quality(self.dir / "run-a"))
        self.assertNotIn("judge_score", sidecar_quality(self.dir / "run-b"))

        # Искусственный NaN в cost_usd через outcomes/usage не ломает отчёт и allow_nan=False.
        import io
        from contextlib import redirect_stderr, redirect_stdout

        report_file = Path(self.tmp.name) / "report.json"
        with mock.patch("scripts.ab_report.aggregate", return_value={
            "rows": [{"cost": 1}],
            "totals": {"api_calls": 1, "input_tokens": 1, "output_tokens": 1, "estimated_cost_usd": float("nan")},
        }), redirect_stdout(io.StringIO()):
            code = report_main(["--artifacts", str(self.dir), "--report", str(report_file)])
        self.assertEqual(code, 0)
        written = json.loads(
            report_file.read_text(encoding="utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
        )
        self.assertEqual(written["by_mode"]["baseline"]["cost_usd_known"], 0)
        self.assertIsNone(written["by_features"]["bare"]["total_cost_usd"])

        # inf-сумма конечных слагаемых (1e308 + 1e308 = inf) не должна
        # доходить до allow_nan=False: build_report fail-closed со значением
        # "unknown" (COST_UNKNOWN), отчёт пишется, rc=0 (как у «стоимость
        # неизвестна»), без traceback.
        with mock.patch("scripts.ab_report.aggregate", return_value={
            "rows": [{"cost": 1}, {"cost": 2}],
            "totals": {"api_calls": 2, "input_tokens": 2, "output_tokens": 2,
                       "estimated_cost_usd": float("inf")},
        }), redirect_stdout(io.StringIO()):
            code = report_main(["--artifacts", str(self.dir), "--report", str(report_file)])
        self.assertEqual(code, 0)
        written = json.loads(
            report_file.read_text(encoding="utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
        )
        self.assertEqual(written["by_mode"]["baseline"]["total_cost_usd"], "unknown")

        # Прочие не-конечные метрики вне сумм (NaN в поле строки) остаются
        # ошибкой данных: allow_nan=False в --report даёт exit 2 с сообщением
        # в stderr (контракт docstring), а не ValueError мимо except OSError.
        with mock.patch("scripts.ab_report.build_report", return_value={
            "rows": [{"cost_usd": float("nan")}],
            "by_mode": {},
        }), redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            code = report_main(["--artifacts", str(self.dir), "--report", str(report_file)])
        self.assertEqual(code, 2)
        self.assertIn("error:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_inf_cost_sum_normalized_and_json_stays_strict(self) -> None:
        # Две конечные стоимости по 1e308 дают inf-сумму known_cost_usd_total:
        # раньше allow_nan=False в json.dumps кидал ValueError мимо
        # except OSError — сырой traceback в stderr (нарушение контракта
        # docstring «без traceback»). Теперь сумма нормализуется при сборке:
        # переполнение = «unknown» (как usage.aggregate), отчёт валиден, rc=0.
        make_run(self.dir, "run-a", status="success", memory={}, cost=1e308)
        make_run(self.dir, "run-b", status="success", memory={}, cost=1e308)
        report_file = Path(self.tmp.name) / "report.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            code = main(["--artifacts", str(self.dir), "--report", str(report_file)])
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", stderr.getvalue())
        # Никаких литералов Infinity/NaN в --report (строгий JSON по RFC 8259).
        written = json.loads(
            report_file.read_text(encoding="utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)),
        )
        self.assertEqual(written["by_mode"]["baseline"]["total_cost_usd"], "unknown")
        self.assertEqual(written["by_mode"]["baseline"]["known_cost_usd_total"], "unknown")
        self.assertEqual(written["by_features"]["bare"]["total_cost_usd"], "unknown")
        # Markdown по тем же артефактам: тоже без «inf» (diag-строка cost).
        markdown_file = Path(self.tmp.name) / "report.md"
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            code = main(["--artifacts", str(self.dir), "--markdown", str(markdown_file)])
        self.assertEqual(code, 0)
        markdown_text = markdown_file.read_text(encoding="utf-8")
        self.assertNotIn("inf", markdown_text.lower())
        # Не-конечное значение, прошедшее мимо агрегатов (искусственный
        # build_report), остаётся ошибкой данных: exit 2, stderr без traceback.
        report_file.unlink()
        with mock.patch("scripts.ab_report.build_report", return_value={
            "rows": [{"cost_usd": float("nan")}],
            "by_mode": {},
        }), contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            code = main(["--artifacts", str(self.dir), "--report", str(report_file)])
        self.assertEqual(code, 2)
        self.assertIn("error:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertFalse(report_file.exists())


def by_hash(report: dict, run: str) -> str:
    return next(r["issue_sha256"] for r in report["rows"] if r["run"] == run)


class BoundedArtifactReadTest(unittest.TestCase):
    """Bounded-чтение артефактов ab_report: oversize/symlink -> существующий
    путь ошибки/пропуска, валидный файл на лимите читается байт-в-байт."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def test_load_json_rejects_oversized_and_symlink(self) -> None:
        from scripts.ab_report import load_json

        huge = self.dir / "huge.json"
        huge.write_bytes(b'{"a": "' + b"x" * (ab_report.MAX_ARTIFACT_FILE_BYTES + 10) + b'"}')
        self.assertEqual(load_json(huge), {})
        outside = self.dir / "outside.json"
        outside.write_text('{"status": "success"}', encoding="utf-8")
        link = self.dir / "meta.json"
        link.symlink_to(outside)
        self.assertEqual(load_json(link), {})

    def test_load_json_at_limit_is_identical(self) -> None:
        from scripts.ab_report import load_json

        payload = {"status": "success", "pad": ""}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        pad = ab_report.MAX_ARTIFACT_FILE_BYTES - len(raw)
        raw = raw[:-1] + b',"pad2":"' + b"a" * (pad - len(',"pad2":""')) + b'"}'
        self.assertEqual(len(raw), ab_report.MAX_ARTIFACT_FILE_BYTES)
        path = self.dir / "exact.json"
        path.write_bytes(raw)
        loaded = load_json(path)
        self.assertEqual(loaded["status"], "success")

    def test_cli_json_files_oversized_and_symlink(self) -> None:
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair2-baseline", status="success", memory={})
        huge = self.dir.parent / "huge.json"
        huge.write_bytes(b'{"a": "' + b"x" * (ab_report.MAX_ARTIFACT_FILE_BYTES + 10) + b'"}')
        # strict=True: oversize/symlink -> существующая ValueError-ветка.
        for loader, empty in (
            (load_pairs, {}),
            (load_batch_index, {"by_issue": {}, "by_run": {}, "pairs": {}}),
            (load_arms, {}),
        ):
            with self.subTest(loader=loader.__name__):
                with self.assertRaises(ValueError):
                    loader(huge, strict=True)
                self.assertEqual(loader(huge), empty)
        link = self.dir.parent / "link.json"
        link.symlink_to(huge)
        with self.assertRaises(ValueError):
            load_pairs(link, strict=True)
        # outcomes strict: oversize -> ValueError "--outcomes: не читается JSON".
        with self.assertRaises(ValueError):
            build_report(self.dir, huge, None, strict=True)
        # не-strict библиотечный путь мягкий (как для битого JSON).
        report = build_report(self.dir, huge)
        self.assertIn("rows", report)

    def test_prompt_oversized_and_symlink_fail_closed(self) -> None:
        # Oversized prompt: sha256 не считается по префиксу -> нарушение.
        run = make_run(self.dir, "pair1-baseline", status="success", memory={})
        (run / "prompt.txt").write_bytes(
            b"P" * (ab_report.MAX_ARTIFACT_FILE_BYTES + 10)
        )
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-baseline" in v and "prompt.txt" in v
                            for v in violations))
        # Symlink prompt не читается по ссылке -> нарушение.
        other = make_run(self.dir, "pair1-other", status="success", memory={})
        outside = self.dir.parent / "outside-prompt.txt"
        outside.write_text("SECRET OUTSIDE PROMPT", encoding="utf-8")
        (other / "prompt.txt").symlink_to(outside)
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-other" in v and "prompt.txt" in v
                            for v in violations))
        self.assertFalse(any("SECRET" in v for v in violations))

    def test_prompt_at_limit_digest_is_identical(self) -> None:
        import hashlib

        payload = b"Q" * ab_report.MAX_ARTIFACT_FILE_BYTES
        expected = hashlib.sha256(payload).hexdigest()
        self.assertEqual(len(payload), ab_report.MAX_ARTIFACT_FILE_BYTES)
        make_run(self.dir, "pair1-baseline", status="success", memory={})
        make_run(self.dir, "pair1-again", status="success", memory={})
        for name in ("pair1-baseline", "pair1-again"):
            (self.dir / name / "prompt.txt").write_bytes(payload)
        # Ровно на лимите оба baseline читаются целиком и хэши совпадают.
        self.assertEqual(baseline_prompt_check(self.dir), [])
        # А расхождение на лимите по-прежнему ловится (не «оба нечитаемы»).
        changed = bytearray(payload)
        changed[0] = ord("R")
        (self.dir / "pair1-again" / "prompt.txt").write_bytes(bytes(changed))
        violations = baseline_prompt_check(self.dir)
        self.assertTrue(any("pair1-again" in v and expected[:12] in v
                            for v in violations))


if __name__ == "__main__":
    unittest.main()
