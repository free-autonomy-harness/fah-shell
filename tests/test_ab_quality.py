"""Leaf AB quality/seed tests (#208/#301) для fah-shell.

Порт из fah-core: helper-тесты ``scripts.ab_quality`` (core #302) и классы
``build_report``/``render_markdown``/``ab_compare`` (core #297). Batch-тесты
остаются в core: ``scripts/ab_batch.py`` живёт там, в fah-shell только
leaf-скрипты.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_compare, ab_quality  # noqa: E402
from scripts.ab_report import build_report, render_markdown  # noqa: E402

PATCH_A = (
    "diff --git a/src/a.py b/src/a.py\n"
    "--- a/src/a.py\n"
    "+++ b/src/a.py\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
    "+new2\n"
)
PATCH_AB = PATCH_A + (
    "diff --git a/src/b.py b/src/b.py\n"
    "--- a/src/b.py\n"
    "+++ b/src/b.py\n"
    "@@ -1 +1 @@\n"
    "-x\n"
    "+y\n"
)
VERIFY_OK = [{"name": "unit", "ok": True}, {"name": "lint", "ok": True}]


class ComputeValidPrTest(unittest.TestCase):
    def test_valid_pr_true_from_all_facts(self) -> None:
        self.assertIs(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True), True)

    def test_valid_pr_false_components(self) -> None:
        base = dict(pr_exists=True, patch_size=3, patch_files=["src/a.py"],
                    status="success", review_passed=True)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "patch_size": 0, "patch_files": []}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "status": "partial"}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "review_passed": False}), False)
        self.assertIs(ab_quality.compute_valid_pr(
            **{**base, "pr_exists": False}), False)

    def test_valid_pr_unknown_without_review_or_pr(self) -> None:
        # Нет review-evidence — unknown, а не ложное False/True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=None))
        # До find_pr в run_mode компонента PR ещё нет: unknown, не True.
        self.assertIsNone(ab_quality.compute_valid_pr(
            pr_exists=None, patch_size=3, patch_files=["src/a.py"],
            status="success", review_passed=True))

    def test_valid_pr_false_on_empty_files_contradicting_patch_size(self) -> None:
        # Пустой список файлов при положительном patch_size — противоречие:
        # известный [] решает сам (fail-closed), а не проваливается в
        # patch_size > 0 (fail-open).
        result = ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=5, patch_files=[],
            status="success", review_passed=True)
        self.assertIsNot(result, True)
        self.assertIs(result, False)
        # Без списка файлов (None) решает patch_size, как раньше.
        self.assertIs(ab_quality.compute_valid_pr(
            pr_exists=True, patch_size=5, patch_files=None,
            status="success", review_passed=True), True)


class PatchStatsTest(unittest.TestCase):
    def test_patch_size_counts_insertions_deletions_and_files(self) -> None:
        # a.py: -old +new +new2 = 3; b.py: -x +y = 2; заголовки +++/--- не считаются.
        self.assertEqual(ab_quality.parse_patch_text(PATCH_AB),
                         (5, ["src/a.py", "src/b.py"]))
        self.assertEqual(ab_quality.parse_patch_text(""), (0, []))

    def test_hunk_content_looking_like_headers_counted(self) -> None:
        """Внутри hunk'а `+++`/`---` — строки патча, а не заголовки файлов."""
        patch = (
            "diff --git a/f.py b/f.py\n"
            "--- a/f.py\n"
            "+++ b/f.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-old\n"
            "+++ added content\n"
            "--- removed content\n"
        )
        self.assertEqual(ab_quality.parse_patch_text(patch), (3, ["f.py"]))

    def test_diff_text_size_matches_parse_patch_text_on_hunk_headers(self) -> None:
        """Один tokenizer: строки `---`/`+++` внутри hunk'а считаются как
        удаление/добавление в обоих путях, а не 0 против 2."""
        patch = "@@ -1,2 +1,2 @@\n--- comment\n+++ added\n context\n"
        parse_size, _ = ab_quality.parse_patch_text(patch)
        self.assertEqual(parse_size, 2)
        self.assertEqual(ab_quality._diff_text_size(patch), parse_size)
        self.assertEqual(
            ab_quality.patch_size_from_sources([{"patch": patch}]), parse_size
        )

    def test_patch_path_with_spaces(self) -> None:
        """Пробелы в имени файла не режут путь из diff --git."""
        patch = (
            "diff --git a/a b.txt b/a b.txt\n"
            "--- a/a b.txt\t\n"
            "+++ b/a b.txt\t\n"
            "@@ -1 +1,2 @@\n"
            "-old\n"
            "+new\n"
            "+second\n"
        )
        self.assertEqual(ab_quality.parse_patch_text(patch), (3, ["a b.txt"]))

    def test_plain_unified_diff_two_files(self) -> None:
        """Без diff --git: hunk заканчивается по счётчикам @@, заголовки файлов
        следующего файла не считаются строками патча."""
        patch = (
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "-a\n"
            "+b\n"
            "--- a/y.py\n"
            "+++ b/y.py\n"
            "@@ -1 +1 @@\n"
            "-c\n"
            "+d\n"
        )
        self.assertEqual(ab_quality.parse_patch_text(patch), (4, ["x.py", "y.py"]))

    def test_binary_diff_without_headers_keeps_path(self) -> None:
        patch = (
            "diff --git a/img.png b/img.png\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/img.png and b/img.png differ\n"
        )
        self.assertEqual(ab_quality.parse_patch_text(patch), (0, ["img.png"]))

    def test_patch_stats_from_dir_missing_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (None, None))
            (run / "patch.diff").write_text("", encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run), (0, []))
            (run / "patch.diff").write_text(PATCH_A, encoding="utf-8")
            self.assertEqual(ab_quality.patch_stats_from_dir(run),
                             (3, ["src/a.py"]))

    def test_patch_size_from_sources_diffstat_and_embedded_diff(self) -> None:
        size = ab_quality.patch_size_from_sources
        self.assertEqual(size([{"diffstat": {"additions": 10, "deletions": 2}}]), 12)
        self.assertEqual(size([{"patch_size": {"insertions": 3, "deletions": 1}}]), 4)
        self.assertEqual(size([{"patch_size": {"total_lines": 7}}]), 7)
        self.assertEqual(size([{"patch_size": [3, {"additions": 1, "deletions": 1}]}]), 5)
        self.assertEqual(size([{"patch_size": "17"}]), 17)
        # Встроенный unified diff: считаются только строки +/-.
        self.assertEqual(size([{"patch": PATCH_A}]), 3)
        self.assertEqual(size([{"diff": PATCH_AB}]), 5)
        self.assertEqual(size([{"patch": ""}]), 0)
        # Не-diff текст и мусорные значения — unknown, а не ложный размер.
        self.assertIsNone(size([{"patch": "plain text"}]))
        self.assertIsNone(size([{"patch_size": True}]))
        self.assertIsNone(size([{"patch_size": {"additions": 1}}]))
        self.assertIsNone(size([{}]))


class VerifyReviewHelpersTest(unittest.TestCase):
    def test_verify_last_attempt_wins_and_failures(self) -> None:
        retry = {"attempts": [
            {"verify": [{"name": "unit", "ok": False}]},
            {"verify": VERIFY_OK},
        ]}
        fail = {"attempts": [
            {"verify": [{"name": "unit", "ok": True}, {"name": "lint", "ok": False}]},
        ]}
        nochecks = {"attempts": [{"verify": []}]}
        broken = {"attempts": [{"verify": ["oops"]}]}
        self.assertIs(ab_quality.verify_passed_from_sources([retry]), True)
        self.assertIs(ab_quality.verify_passed_from_sources([fail]), False)
        # Пустые чеки — неизвестно, а не «пройдено».
        self.assertIsNone(ab_quality.verify_passed_from_sources([nochecks]))
        self.assertIs(ab_quality.verify_passed_from_sources([broken]), False)

    def test_verify_explicit_flag_fallback_without_checks(self) -> None:
        self.assertIs(ab_quality.verify_passed_from_sources(
            [{"verify_passed": True}]), True)
        self.assertIsNone(ab_quality.verify_passed_from_sources([{}]))

    def test_review_passed_from_words_and_flags(self) -> None:
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "PASS"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "approved"}]), True)
        self.assertIs(ab_quality.review_passed_from_sources([{"review": "FAIL"}]), False)
        self.assertIs(ab_quality.review_passed_from_sources(
            [{"review_passed": False}]), False)
        self.assertIsNone(ab_quality.review_passed_from_sources([{"review": "???"}]))
        self.assertIsNone(ab_quality.review_passed_from_sources([{}]))


class ScalarHelpersTest(unittest.TestCase):
    def test_int_str_file_list_edges(self) -> None:
        self.assertIsNone(ab_quality.int_or_none(True))  # bool — не число
        self.assertEqual(ab_quality.int_or_none("17"), 17)
        self.assertEqual(ab_quality.int_or_none(2.0), 2)
        self.assertIsNone(ab_quality.int_or_none(-1))
        self.assertIsNone(ab_quality.int_or_none("bogus"))
        self.assertEqual(ab_quality.str_or_none(" x "), "x")
        self.assertIsNone(ab_quality.str_or_none("  "))
        self.assertEqual(ab_quality.file_list_or_none([]), [])
        self.assertEqual(ab_quality.file_list_or_none(
            [{"path": "a.py"}, "b.py", "a.py"]), ["a.py", "b.py"])
        # Непустой, но ни одного читаемого пути — unknown, не [].
        self.assertIsNone(ab_quality.file_list_or_none([123]))

    def test_regression_files_scope_logic(self) -> None:
        self.assertEqual(ab_quality.regression_from(
            ["src/a.py", "src/b.py"], ["src/a.py"]), ["src/b.py"])
        self.assertEqual(ab_quality.regression_from(
            ["src/b.py", "src/a.py"], ["src/keep.py"]),
            ["src/a.py", "src/b.py"])  # отсортировано
        # Без scope или без списка файлов — unknown, а не [].
        self.assertIsNone(ab_quality.regression_from(["src/a.py"], None))
        self.assertIsNone(ab_quality.regression_from(None, ["src/a.py"]))

    def test_regression_files_glob_scope(self) -> None:
        files = ["src/a.py", "src/nested/b.py", "README.md", "tests/test_x.py"]
        # Каталог с завершающим `/` — префикс, а не точное имя.
        self.assertEqual(ab_quality.regression_from(files, ["src/"]),
                         ["README.md", "tests/test_x.py"])
        # fnmatch-glob (как в core#330): `*` в fnmatch пересекает `/`.
        self.assertEqual(ab_quality.regression_from(files, ["src/**"]),
                         ["README.md", "tests/test_x.py"])
        self.assertEqual(ab_quality.regression_from(files, ["*.md"]),
                         ["src/a.py", "src/nested/b.py", "tests/test_x.py"])
        # Точное имя файла остаётся точным совпадением.
        self.assertEqual(ab_quality.regression_from(files, ["src/a.py"]),
                         ["README.md", "src/nested/b.py", "tests/test_x.py"])

    def test_regression_files_scope_normalizes_paths(self) -> None:
        # Выход из scope через `..` — регрессия, а не ложный PASS.
        self.assertEqual(ab_quality.regression_from(
            ["src/../secret.py"], ["src/"]), ["src/../secret.py"])
        # `./src/a.py` лексически в scope `src/`, а не ложная регрессия.
        self.assertEqual(ab_quality.regression_from(
            ["./src/a.py"], ["src/"]), [])
        # Абсолютный путь и выход за корень не считаются in-scope.
        self.assertEqual(ab_quality.regression_from(
            ["/src/a.py", "../src/a.py"], ["src/"]),
            ["../src/a.py", "/src/a.py"])

    def test_seed_or_none_and_sources(self) -> None:
        self.assertEqual(ab_quality.seed_or_none(0), 0)  # 0 валиден
        self.assertEqual(ab_quality.seed_or_none("42"), 42)
        self.assertIsNone(ab_quality.seed_or_none(True))  # bool — не seed
        self.assertIsNone(ab_quality.seed_or_none("bogus"))
        self.assertIsNone(ab_quality.seed_or_none(None))
        self.assertEqual(ab_quality.seed_from_sources(
            [{"seed": "bogus"}, {"seed": 7}], "seed"), 7)

    def test_cost_unknown_constant(self) -> None:
        self.assertEqual(ab_quality.COST_UNKNOWN, "unknown")
def by_run(report: dict) -> dict[str, dict]:
    return {row["run"]: row for row in report["rows"]}


def split_md_row(line: str) -> list[str]:
    """Ячейки markdown-строки: разделитель — только неэкранированный `|`."""
    cells: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(line):
        char = line[i]
        if char == "\\" and i + 1 < len(line):
            current.append(line[i:i + 2])  # пара `\x`: `|` внутри неё экранирован
            i += 2
            continue
        if char == "|":
            cells.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    cells.append("".join(current))
    return cells


class QualityFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "artifacts"
        self.dir.mkdir()

    def make_run(
        self,
        name: str,
        *,
        status: str = "success",
        memory: dict | None = None,
        meta: dict | None = None,
        attempts: list | None = None,
        patch: str | None = PATCH_A,
        usage_cost: float | None = 0.5,
        extra_files: dict | None = None,
    ) -> Path:
        run = self.dir / name
        run.mkdir(parents=True)
        meta_data: dict = {
            "status": status,
            "route": "glm-test",
            "model": "test-model",
            "attempts": (
                attempts
                if attempts is not None
                else [{"kind": "route", "duration_s": 10, "verify": VERIFY_OK}]
            ),
        }
        if meta:
            meta_data.update(meta)
        (run / "meta.json").write_text(json.dumps(meta_data), encoding="utf-8")
        (run / "memory.json").write_text(
            json.dumps(memory if memory is not None else {"enabled": True}),
            encoding="utf-8",
        )
        if patch is not None:
            (run / "patch.diff").write_text(patch, encoding="utf-8")
        if usage_cost is not None:
            (run / "usage.json").write_text(
                json.dumps({
                    "api_calls": 2, "input_tokens": 10, "output_tokens": 5,
                    "estimated_cost": usage_cost,
                }),
                encoding="utf-8",
            )
        for filename, content in (extra_files or {}).items():
            text = content if isinstance(content, str) else json.dumps(content)
            (run / filename).write_text(text, encoding="utf-8")
        return run

    def write_outcomes(self, outcomes: dict, *, inside: bool = False) -> Path:
        path = (self.dir if inside else self.dir.parent) / "outcomes.json"
        path.write_text(json.dumps(outcomes), encoding="utf-8")
        return path


class ValidPrTest(QualityFixture):
    def test_valid_pr_true_from_all_facts(self) -> None:
        self.make_run("run-ok")
        path = self.write_outcomes(
            {"run-ok": {"pr": 42, "review": "PASS", "merged": False}}
        )
        report = build_report(self.dir, path)
        row = by_run(report)["run-ok"]
        self.assertEqual(row["pr"], 42)
        self.assertIs(row["valid_pr"], True)
        self.assertIs(row["verify_passed"], True)
        self.assertEqual(row["patch_size"], 3)
        self.assertEqual(row["patch_files"], ["src/a.py"])
        self.assertIsNone(row["merge_sha"])
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["valid_pr_rate"], 1.0)
        self.assertEqual(agg["verify_pass_rate"], 1.0)

    def test_valid_pr_false_on_empty_patch(self) -> None:
        self.make_run("run-empty", patch="")
        path = self.write_outcomes({"run-empty": {"pr": 42, "review": "PASS"}})
        row = by_run(build_report(self.dir, path))["run-empty"]
        self.assertEqual(row["patch_size"], 0)
        self.assertEqual(row["patch_files"], [])
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_false_on_partial_status(self) -> None:
        self.make_run("run-partial", status="partial")
        path = self.write_outcomes({"run-partial": {"pr": 42, "review_passed": True}})
        row = by_run(build_report(self.dir, path))["run-partial"]
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_false_on_review_fail(self) -> None:
        self.make_run("run-fail")
        path = self.write_outcomes({"run-fail": {"pr": 42, "review": "FAIL"}})
        row = by_run(build_report(self.dir, path))["run-fail"]
        self.assertIs(row["valid_pr"], False)

    def test_valid_pr_unknown_without_review(self) -> None:
        """Нет review-evidence — unknown, а не ложное False/True."""
        self.make_run("run-noreview")
        path = self.write_outcomes({"run-noreview": {"pr": 42}})
        report = build_report(self.dir, path)
        self.assertIsNone(by_run(report)["run-noreview"]["valid_pr"])
        self.assertIsNone(report["by_mode"]["retrieved"]["valid_pr_rate"])

    def test_explicit_valid_pr_only_as_fallback(self) -> None:
        self.make_run("run-explicit")
        self.make_run("run-conflict", patch="")
        path = self.write_outcomes({
            "run-explicit": {"pr": 1, "valid_pr": True},
            "run-conflict": {"pr": 2, "review": "PASS", "valid_pr": True},
        })
        rows = by_run(build_report(self.dir, path))
        self.assertIs(rows["run-explicit"]["valid_pr"], True)
        # Вычисленное False (пустой patch) побеждает явный True.
        self.assertIs(rows["run-conflict"]["valid_pr"], False)

    def test_verify_last_attempt_wins_and_failures(self) -> None:
        self.make_run("run-retry", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": False}]},
            {"kind": "route", "duration_s": 1, "verify": VERIFY_OK},
        ])
        self.make_run("run-fail", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": True}, {"name": "lint", "ok": False}]},
        ])
        self.make_run("run-nochecks", attempts=[
            {"kind": "route", "duration_s": 1, "verify": []},
        ])
        self.make_run("run-broken-check", attempts=[
            {"kind": "route", "duration_s": 1, "verify": ["oops"]},
        ])
        rows = by_run(build_report(self.dir, None))
        self.assertIs(rows["run-retry"]["verify_passed"], True)
        self.assertIs(rows["run-fail"]["verify_passed"], False)
        # Пустые чеки — неизвестно, а не «пройдено».
        self.assertIsNone(rows["run-nochecks"]["verify_passed"])
        self.assertIs(rows["run-broken-check"]["verify_passed"], False)

    def test_verify_explicit_flag_fallback_without_checks(self) -> None:
        self.make_run("run-flag", attempts=[{"kind": "route", "duration_s": 1}])
        path = self.write_outcomes({"run-flag": {"verify_passed": True}})
        row = by_run(build_report(self.dir, path))["run-flag"]
        self.assertIs(row["verify_passed"], True)


class PatchRegressionRetriesTest(QualityFixture):
    def test_patch_size_counts_insertions_deletions_and_files(self) -> None:
        self.make_run("run-patch", patch=PATCH_AB)
        row = by_run(build_report(self.dir, None))["run-patch"]
        # a.py: -old +new +new2 = 3; b.py: -x +y = 2; заголовки +++/--- не считаются.
        self.assertEqual(row["patch_size"], 5)
        self.assertEqual(row["patch_files"], ["src/a.py", "src/b.py"])

    def test_patch_size_explicit_fallback_and_invalid(self) -> None:
        self.make_run("run-explicit", patch=None, meta={"patch_size": 17})
        self.make_run("run-invalid", patch=None, meta={"patch_size": True})
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-explicit"]["patch_size"], 17)
        self.assertIsNone(rows["run-invalid"]["patch_size"])

    def test_regression_files_scope_logic(self) -> None:
        self.make_run("run-out", patch=PATCH_AB)
        self.make_run("run-noscope", patch=PATCH_AB)
        self.make_run("run-in", patch=PATCH_AB)
        path = self.write_outcomes({
            "run-out": {"scope_files": ["src/a.py"]},
            "run-in": {"scope_files": ["src/a.py", "src/b.py"]},
        })
        rows = by_run(build_report(self.dir, path))
        self.assertEqual(rows["run-out"]["regression_files"], ["src/b.py"])
        # Без scope — unknown, а не ложное «регрессий нет».
        self.assertIsNone(rows["run-noscope"]["regression_files"])
        self.assertEqual(rows["run-in"]["regression_files"], [])

    def test_regression_files_glob_scope(self) -> None:
        self.make_run("run-glob", patch=PATCH_AB)
        self.make_run("run-dir", patch=PATCH_AB)
        path = self.write_outcomes({
            "run-glob": {"scope_files": ["src/a*"]},
            "run-dir": {"scope_files": ["src/"]},
        })
        rows = by_run(build_report(self.dir, path))
        self.assertEqual(rows["run-glob"]["regression_files"], ["src/b.py"])
        self.assertEqual(rows["run-dir"]["regression_files"], [])

    def test_patch_size_from_diffstat_and_embedded_diff(self) -> None:
        self.make_run("run-diffstat", patch=None,
                      meta={"diffstat": {"additions": 7, "deletions": 2}})
        self.make_run("run-diff", patch=None, meta={"diff": PATCH_AB})
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-diffstat"]["patch_size"], 9)
        self.assertEqual(rows["run-diff"]["patch_size"], 5)
        # patch.diff прогона приоритетнее явного patch_size источников.
        self.make_run("run-both", patch=PATCH_A, meta={"patch_size": 99})
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-both"]["patch_size"], 3)

    def test_retries_explicit_only_never_from_attempts(self) -> None:
        self.make_run("run-retried", meta={
            "retries": 2, "retry_reason": "verify failed",
        }, attempts=[
            {"kind": "route", "duration_s": 1}, {"kind": "route", "duration_s": 1},
        ])
        self.make_run("run-plain", attempts=[
            {"kind": "route", "duration_s": 1}, {"kind": "route", "duration_s": 1},
            {"kind": "route", "duration_s": 1},
        ])
        self.make_run("run-zero", meta={
            "retries": 0, "retry_reason": "stale reason",
        })
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-retried"]["retries"], 2)
        self.assertEqual(rows["run-retried"]["retry_reason"], "verify failed")
        # Три route-attempt не превращаются в retries=2.
        self.assertIsNone(rows["run-plain"]["retries"])
        self.assertIsNone(rows["run-plain"]["retry_reason"])
        self.assertEqual(rows["run-zero"]["retries"], 0)
        self.assertIsNone(rows["run-zero"]["retry_reason"])

    def test_merge_sha_alias_and_merge_rate(self) -> None:
        self.make_run("run-sha")
        self.make_run("run-unmerged")
        path = self.write_outcomes({
            "run-sha": {"merge_commit_sha": "abc123def456"},
            "run-unmerged": {"merged": False},
        })
        report = build_report(self.dir, path)
        rows = by_run(report)
        self.assertEqual(rows["run-sha"]["merge_sha"], "abc123def456")
        self.assertIsNone(rows["run-sha"]["merged"])
        agg = report["by_mode"]["retrieved"]
        # merged_rate — прежняя семантика (только outcomes.merged): 0/1.
        self.assertEqual(agg["merged_rate"], 0.0)
        # merge_rate учитывает merge_sha как факт merge: 1 из 2 известных.
        self.assertEqual(agg["merge_rate"], 0.5)


class CostTest(QualityFixture):
    def test_cost_unknown_without_usage(self) -> None:
        self.make_run("run-nocost", usage_cost=None)
        report = build_report(self.dir, None)
        row = by_run(report)["run-nocost"]
        self.assertEqual(row["cost_usd"], "unknown")
        self.assertEqual(row["api_calls"], 0)
        agg = report["by_mode"]["retrieved"]
        # Строгая сумма: ничего не известно — "unknown", не None и не 0.
        self.assertEqual(agg["total_cost_usd"], "unknown")
        self.assertEqual(agg["known_cost_usd_total"], 0.0)
        self.assertEqual(agg["cost_usd_known"], 0)
        self.assertEqual(agg["cost_usd_unknown"], 1)
        self.assertEqual(agg["cost_known_runs"], 0)
        markdown = render_markdown(report)
        self.assertIn("unknown", markdown)
        self.assertNotIn("None", markdown.split("Baseline-проверка")[0])

    def test_cost_zero_is_known_with_usage_record(self) -> None:
        self.make_run("run-free", usage_cost=0.0)
        report = build_report(self.dir, None)
        row = by_run(report)["run-free"]
        self.assertEqual(row["cost_usd"], 0.0)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["total_cost_usd"], 0.0)
        self.assertEqual(agg["known_cost_usd_total"], 0.0)
        self.assertEqual(agg["cost_usd_unknown"], 0)
        self.assertEqual(agg["cost_known_runs"], 1)

    def test_total_cost_sums_only_known(self) -> None:
        """Частично известная стоимость не выдаётся за полную сумму."""
        self.make_run("run-known", usage_cost=0.5)
        self.make_run("run-unknown", usage_cost=None)
        agg = build_report(self.dir, None)["by_mode"]["retrieved"]
        self.assertEqual(agg["total_cost_usd"], "unknown")
        self.assertEqual(agg["known_cost_usd_total"], 0.5)
        self.assertEqual(agg["cost_usd_known"], 1)
        self.assertEqual(agg["cost_usd_unknown"], 1)
        self.assertEqual(agg["cost_known_runs"], 1)


class EvidenceLayersTest(QualityFixture):
    def test_outcomes_autodiscovery_inside_artifacts(self) -> None:
        self.make_run("run-auto")
        self.write_outcomes({"run-auto": {"pr": 5, "review": "PASS"}}, inside=True)
        row = by_run(build_report(self.dir, None))["run-auto"]
        self.assertEqual(row["pr"], 5)
        self.assertIs(row["valid_pr"], True)

    def test_global_dry_run_prs_mapping_and_list_forms(self) -> None:
        self.make_run("run-map")
        self.make_run("run-list")
        (self.dir / "dry_run_prs.json").write_text(json.dumps({
            "run-map": {"pr": 7, "review": "PASS"},
        }), encoding="utf-8")
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-map"]["pr"], 7)
        self.assertIs(rows["run-map"]["valid_pr"], True)
        self.assertIsNone(rows["run-list"]["pr"])
        # Список записей с полем run читается так же.
        (self.dir / "dry_run_prs.json").write_text(json.dumps([
            {"run": "run-list", "pr_url": "https://example.test/o/r/pull/88",
             "review_passed": True},
        ]), encoding="utf-8")
        rows = by_run(build_report(self.dir, None))
        self.assertEqual(rows["run-list"]["pr"], 88)
        self.assertIs(rows["run-list"]["valid_pr"], True)

    def test_per_run_layers_priority(self) -> None:
        # Per-run dry_run перекрывает общий; outcomes перекрывает ab_report.
        self.make_run("run-dry", extra_files={
            "dry_run_prs.json": {"pr": 9, "review": "PASS"},
        })
        self.make_run("run-oc", extra_files={
            "ab_report.json": {"pr": 11, "review": "FAIL"},
        })
        (self.dir / "dry_run_prs.json").write_text(json.dumps({
            "run-dry": {"pr": 7, "review": "FAIL"},
        }), encoding="utf-8")
        path = self.write_outcomes({"run-oc": {"pr": 13, "review": "PASS"}})
        rows = by_run(build_report(self.dir, path))
        self.assertEqual(rows["run-dry"]["pr"], 9)
        self.assertIs(rows["run-dry"]["valid_pr"], True)
        self.assertEqual(rows["run-oc"]["pr"], 13)
        self.assertIs(rows["run-oc"]["valid_pr"], True)

    def test_per_run_ab_report_rows_form(self) -> None:
        self.make_run("run-rows", extra_files={
            "ab_report.json": {"rows": [
                {"run": "someone-else", "pr": 1},
                {"run": "run-rows", "pr": 21, "review": "APPROVED"},
            ]},
        })
        row = by_run(build_report(self.dir, None))["run-rows"]
        self.assertEqual(row["pr"], 21)
        self.assertIs(row["valid_pr"], True)

    def test_pr_from_url_shapes(self) -> None:
        self.make_run("run-url")
        path = self.write_outcomes({
            "run-url": {"pr_url": "https://example.test/owner/repo/pull/123"},
        })
        row = by_run(build_report(self.dir, path))["run-url"]
        self.assertEqual(row["pr"], 123)


class AggregatesCompatTest(QualityFixture):
    def test_rates_use_known_denominator_only(self) -> None:
        self.make_run("run-true", attempts=[
            {"kind": "route", "duration_s": 1, "verify": VERIFY_OK}])
        self.make_run("run-false", attempts=[
            {"kind": "route", "duration_s": 1,
             "verify": [{"name": "unit", "ok": False}]}])
        self.make_run("run-unknown", attempts=[
            {"kind": "route", "duration_s": 1}])
        path = self.write_outcomes({
            "run-true": {"pr": 1, "review": "PASS"},
            "run-false": {"pr": 2, "review": "FAIL"},
            "run-unknown": {"pr": 3},
        })
        report = build_report(self.dir, path)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["valid_pr_rate"], 0.5)
        self.assertEqual(agg["verify_pass_rate"], 0.5)

    def test_old_fields_preserved(self) -> None:
        self.make_run("run-old", attempts=[
            {"kind": "preflight", "duration_s": 1},
            {"kind": "route", "duration_s": 60},
            {"kind": "route", "duration_s": 30},
        ], meta={"retries": 1})
        path = self.write_outcomes({
            "run-old": {"merged": True, "reverted": False, "iterations": 3},
        })
        report = build_report(self.dir, path)
        row = by_run(report)["run-old"]
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["wall_time_s"], 91.0)
        self.assertIs(row["merged"], True)
        self.assertIs(row["reverted"], False)
        self.assertEqual(row["pr_iterations"], 3)
        self.assertEqual(row["api_calls"], 2)
        agg = report["by_mode"]["retrieved"]
        self.assertEqual(agg["merged_rate"], 1.0)
        self.assertEqual(agg["revert_rate"], 0.0)
        self.assertEqual(agg["avg_wall_time_s"], 91.0)
        self.assertEqual(agg["retries_total"], 1)
        for key in ("run", "mode", "status", "attempts", "wall_time_s",
                    "cost_usd", "merged", "reverted"):
            self.assertIn(key, row)

    def test_markdown_quality_columns(self) -> None:
        self.make_run("pair1-baseline", memory={})
        self.make_run("pair1-retrieved")
        path = self.write_outcomes({
            "pair1-baseline": {"pr": 1, "review": "PASS"},
            "pair1-retrieved": {"pr": 2},
        })
        markdown = render_markdown(build_report(self.dir, path))
        self.assertIn("valid PR rate", markdown)
        self.assertIn("| body | valid_pr | verify_passed |", markdown)
        self.assertIn("unknown", markdown)

    def test_quality_aggregates_unknown_counters(self) -> None:
        self.make_run("run-a", patch=None, meta={
            "retries": 2, "retry_reason": "verify failed", "patch_size": 4})
        self.make_run("run-b", patch=None, meta={
            "retries": 1, "retry_reason": "timeout", "patch_size": 6})
        self.make_run("run-c", patch=None)
        path = self.write_outcomes({
            "run-a": {"pr": 1, "review": "PASS"},
            "run-b": {"pr": 2, "review": "FAIL"},
        })
        agg = build_report(self.dir, path)["by_mode"]["retrieved"]
        self.assertEqual(agg["retry_reasons"], ["timeout", "verify failed"])
        self.assertEqual(agg["retries_known_runs"], 2)
        self.assertEqual(agg["retries_unknown"], 1)
        self.assertEqual(agg["avg_retries"], 1.5)
        self.assertEqual(agg["retry_reason_unknown"], 1)  # run-c без retries/reason
        self.assertEqual(agg["patch_size_known"], 2)
        self.assertEqual(agg["patch_size_unknown"], 1)
        self.assertEqual(agg["avg_patch_size"], 5.0)
        self.assertEqual(agg["valid_pr_count"], 1)
        self.assertEqual(agg["valid_pr_known"], 2)
        self.assertEqual(agg["valid_pr_unknown"], 1)
        self.assertEqual(agg["valid_pr_rate"], 0.5)
        self.assertEqual(agg["verify_passed_known"], 3)
        self.assertEqual(agg["verify_passed_unknown"], 0)
        self.assertEqual(agg["verify_pass_rate"], 1.0)
        self.assertEqual(agg["merge_known"], 0)
        self.assertEqual(agg["merge_unknown"], 3)
        self.assertIsNone(agg["merge_rate"])
        self.assertEqual(agg["regression_files"], [])
        self.assertEqual(agg["regression_files_known"], 0)
        self.assertEqual(agg["regression_files_unknown"], 3)

    def test_markdown_per_run_quality_table(self) -> None:
        self.make_run("unpaired-run", meta={"retries": 2, "retry_reason": "a|b"})
        text = render_markdown(build_report(self.dir, None))
        self.assertIn("## Quality по прогонам", text)
        self.assertIn(
            "| run | mode | valid_pr | verify_passed | merge_sha | retries "
            "| retry_reason | regression_files | patch_size | cost_usd |",
            text,
        )
        self.assertIn(
            "| unpaired-run | retrieved | unknown | да | unknown | 2 | a\\|b "
            "| unknown | 3 | 0.5 |",
            text,
        )

    def test_markdown_cell_escapes_backslashes_before_pipes(self) -> None:
        # `a\|b` после наивного экранирования только `|` стало бы `a\\|b`:
        # чётное число `\` перед `|` -> таблица разваливается на лишнюю
        # колонку. Порядок обязателен: сначала `\` -> `\\`, потом `|` -> `\|`.
        self.make_run("run-bs-pipe", meta={"retries": 1, "retry_reason": r"a\|b"})
        self.make_run("run-bs", meta={"retries": 1, "retry_reason": r"a\b|c"})
        lines = render_markdown(build_report(self.dir, None)).splitlines()
        header = next(line for line in lines if line.startswith("| run | mode |"))
        width = len(split_md_row(header))
        cells_by_run = {
            split_md_row(line)[1].strip(): split_md_row(line)
            for line in lines
            if line.startswith("| run-bs")
        }
        self.assertEqual(set(cells_by_run), {"run-bs-pipe", "run-bs"})
        self.assertEqual(cells_by_run["run-bs-pipe"][7].strip(), r"a\\\|b")
        self.assertEqual(cells_by_run["run-bs"][7].strip(), r"a\\b\|c")
        for run, cells in cells_by_run.items():
            self.assertEqual(len(cells), width, (run, cells))

    def test_deterministic_repeat_and_sorted_regression(self) -> None:
        patch = (
            "diff --git a/src/z.py b/src/z.py\n--- a/src/z.py\n+++ b/src/z.py\n+x\n"
            "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n+y\n"
        )
        self.make_run("run-det", patch=patch)
        path = self.write_outcomes({"run-det": {"scope_files": ["src/keep.py"]}})
        first = build_report(self.dir, path)
        second = build_report(self.dir, path)
        # Без sort_keys: стабилен сам порядок ключей/списков, не только значения.
        self.assertEqual(
            json.dumps(first, ensure_ascii=False),
            json.dumps(second, ensure_ascii=False),
        )
        self.assertEqual(render_markdown(first), render_markdown(second))
        self.assertEqual(
            by_run(first)["run-det"]["regression_files"],
            ["src/a.py", "src/z.py"],
        )
def arm(**overrides) -> dict:
    data = {
        "status": "success", "pr": 1, "attempts": 1, "wall_s": 100.0,
        "cost_usd": 0.01, "lessons": 0,
    }
    data.update(overrides)
    return data


class CompareQualityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def compare(self, pairs: list[dict], **kwargs) -> dict:
        path = self.root / "ab_batch_report.json"
        path.write_text(json.dumps({
            "version": 1, "status": "completed",
            "finished_at": "2026-01-01T00:00:00+00:00",
            "pairs": pairs,
        }), encoding="utf-8")
        return ab_compare.compare([str(path)], **kwargs)

    def test_quality_rates_unknown_excluded_and_winner_unchanged(self) -> None:
        pairs = [
            {"pair": "p1",
             "baseline": arm(valid_pr=True, verify_passed=True,
                             merge_sha="abc123", patch_size=10, retries=1,
                             cost_usd="unknown",
                             regression_files=["src/b.py"]),
             "retrieved": arm(valid_pr=False, verify_passed=None,
                              merged=False, patch_size=20, retries=None,
                              cost_usd=0.02, regression_files=[])},
            {"pair": "p2", "baseline": arm(cost_usd="unknown"),
             "retrieved": arm(cost_usd="unknown")},
        ]
        result = self.compare(pairs, min_pairs=2)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(baseline["valid_pr_rate"], 1.0)
        self.assertEqual(baseline["valid_pr_known"], 1)
        self.assertEqual(retrieved["valid_pr_rate"], 0.0)
        self.assertEqual(baseline["verify_pass_rate"], 1.0)
        self.assertIsNone(retrieved["verify_pass_rate"])
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_rate"], 0.0)
        self.assertEqual(baseline["patch_size_avg"], 10.0)
        self.assertEqual(retrieved["patch_size_avg"], 20.0)
        self.assertEqual(baseline["retries_sum"], 1)
        self.assertIsNone(retrieved["retries_sum"])
        self.assertEqual(baseline["regression_files_total"], 1)
        self.assertEqual(retrieved["regression_files_total"], 0)
        # "unknown" cost не посчитан нулём: у baseline нет известных стоимостей.
        self.assertIsNone(baseline["cost_usd_sum"])
        self.assertEqual(baseline["cost_usd_count"], 0)
        self.assertEqual(result["delta"]["valid_pr_rate"], -1.0)
        self.assertIsNone(result["delta"]["verify_pass_rate"])
        # Вердикт прежний: success PR и wall равны, cost baseline неизвестен.
        self.assertEqual(result["winner"], "tie")
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("verify pass rate", markdown)

    def test_old_report_without_quality_fields(self) -> None:
        result = self.compare([
            {"pair": "p1", "baseline": arm(), "retrieved": arm()},
        ])
        self.assertIsNone(result["baseline"]["valid_pr_rate"])
        self.assertIsNone(result["baseline"]["verify_pass_rate"])
        self.assertIsNone(result["baseline"]["merge_rate"])
        self.assertIsNone(result["delta"]["valid_pr_rate"])
        markdown = ab_compare.format_md(result)
        self.assertIn("valid PR rate", markdown)
        self.assertIn("n/a", markdown)


class LoadJsonAnyHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_bad_utf8_deep_json_and_giant_int_return_none(self) -> None:
        from unittest import mock

        from scripts.ab_quality import load_json_any

        bad_utf8 = self.root / "bad_utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        self.assertIsNone(load_json_any(bad_utf8))

        deep_json = self.root / "deep.json"
        deep_json.write_text("{}", encoding="utf-8")
        with mock.patch("scripts.ab_quality.json.loads", side_effect=RecursionError("depth")):
            self.assertIsNone(load_json_any(deep_json))

        giant_int = self.root / "giant.json"
        giant_int.write_text('{"n": ' + ("9" * 4301) + "}", encoding="utf-8")
        self.assertIsNone(load_json_any(giant_int))

        self.assertIsNone(load_json_any(self.root / "missing.json"))

if __name__ == "__main__":
    unittest.main()
