from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import ab_compare  # noqa: E402


def arm(
    *,
    status: str = "success",
    pr: int | None = 1,
    attempts: int | None = 2,
    wall_s: float | None = 100.0,
    cost_usd: float | None = 0.01,
    lessons: int | None = 0,
    seed=None,
) -> dict:
    data = {
        "status": status,
        "pr": pr,
        "attempts": attempts,
        "wall_s": wall_s,
        "cost_usd": cost_usd,
        "lessons": lessons,
    }
    if seed is not None:
        data["seed"] = seed
    return data


def pair(name: str, baseline, retrieved, status: str = "done") -> dict:
    return {"pair": name, "baseline": baseline, "retrieved": retrieved, "status": status}


def report(pairs: list[dict], finished_at: str = "2026-01-01T00:00:00+00:00", **extra) -> dict:
    data = {
        "version": 1,
        "status": extra.pop("status", "completed"),
        "started_at": extra.pop("started_at", finished_at),
        "finished_at": finished_at,
        "pairs": pairs,
    }
    data.update(extra)
    return data


def write_report(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def good_pairs(count: int, *, retrieved_pr: int | None = None, retrieved_wall: float = 100.0) -> list[dict]:
    """count сравнимых пар; retrieved_pr — сколько пар с PR у retrieved (None = все)."""
    if retrieved_pr is None:
        retrieved_pr = count
    pairs = []
    for i in range(count):
        pairs.append(
            pair(
                f"pair{i}",
                arm(pr=1000 + i, wall_s=100.0),
                arm(pr=(2000 + i) if i < retrieved_pr else None, wall_s=retrieved_wall),
            )
        )
    return pairs


class CompareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def compare_one(self, data: dict, **kwargs) -> dict:
        path = write_report(self.root / "ab_batch_report.json", data)
        return ab_compare.compare([str(path)], **kwargs)

    # ---- вердикты -------------------------------------------------------
    def test_baseline_better(self) -> None:
        # retrieved потерял 10 PR — baseline побеждает несмотря на меньший wall_s.
        data = report(good_pairs(50, retrieved_pr=40, retrieved_wall=80.0))
        result = self.compare_one(data)
        self.assertEqual(result["winner"], "baseline")
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["baseline"]["success_pr"], 50)
        self.assertEqual(result["retrieved"]["success_pr"], 40)
        self.assertEqual(result["delta"]["success_pr"], -10)

    def test_retrieved_better(self) -> None:
        pairs = good_pairs(50)
        # У retrieved не хватает PR у 5 пар -> baseline хуже.
        for i in range(5):
            pairs[i]["baseline"]["pr"] = None
        result = self.compare_one(report(pairs))
        self.assertEqual(result["winner"], "retrieved")
        self.assertEqual(result["retrieved"]["success_pr"], 50)
        self.assertEqual(result["baseline"]["success_pr"], 45)
        self.assertEqual(result["delta"]["success_pr"], 5)

    def test_tie(self) -> None:
        result = self.compare_one(report(good_pairs(50)))
        self.assertEqual(result["winner"], "tie")
        self.assertEqual(result["delta"]["success_pr"], 0)
        self.assertEqual(result["delta"]["wall_s_median"], 0)

    def test_winner_tie_break_order_is_deterministic(self) -> None:
        # success PR равны → меньше медиана wall_s; retrieved 92.5 < 100.
        pairs = [
            pair("p1", arm(pr=1, wall_s=100.0), arm(pr=1, wall_s=90.0)),
            pair("p2", arm(pr=1, wall_s=100.0), arm(pr=1, wall_s=95.0)),
        ]
        result = self.compare_one(report(pairs), min_pairs=2)
        self.assertEqual(result["winner"], "retrieved")
        # wall_s равны → меньше cost_usd; иначе tie.
        pairs = [pair("p1", arm(pr=1, wall_s=100.0, cost_usd=0.02),
                      arm(pr=1, wall_s=100.0, cost_usd=0.01))]
        self.assertEqual(
            self.compare_one(report(pairs), min_pairs=1)["winner"], "retrieved")
        pairs = [pair("p1", arm(pr=1, wall_s=100.0, cost_usd=0.01),
                      arm(pr=1, wall_s=100.0, cost_usd=0.01))]
        self.assertEqual(
            self.compare_one(report(pairs), min_pairs=1)["winner"], "tie")

    def test_broken_report_file_skipped_not_fatal(self) -> None:
        write_report(self.root / "good" / "ab_batch_report.json", report(good_pairs(1)))
        broken = self.root / "bad" / "ab_batch_report_broken.json"
        broken.parent.mkdir(parents=True)
        broken.write_text("{not json", encoding="utf-8")
        result = ab_compare.compare([str(self.root)])
        self.assertEqual(result["pairs_total"], 1)
        self.assertEqual(len(result["skipped_files"]), 1)
        self.assertEqual(result["skipped_files"][0]["reason"],
                         "not_an_ab_batch_report")

    def test_insufficient_data(self) -> None:
        result = self.compare_one(report(good_pairs(49)))
        self.assertEqual(result["winner"], "insufficient_data")
        self.assertIn("49", result["winner_reason"])
        # порог можно понизить
        result = self.compare_one(report(good_pairs(49)), min_pairs=49)
        self.assertEqual(result["winner"], "tie")

    # ---- дубликаты отчётов ---------------------------------------------
    def test_duplicate_reports_last_wins_and_not_summed(self) -> None:
        old = report(
            [
                pair("p1", arm(pr=None, attempts=9, wall_s=900.0, status="failed"),
                     arm(pr=None, status="failed"), status="failed"),
                pair("p2", arm(pr=1), arm(pr=2)),
            ],
            finished_at="2026-01-01T00:00:00+00:00",
        )
        new = report(
            [
                pair("p1", arm(pr=11, attempts=2), arm(pr=12, attempts=3)),
                pair("p2", arm(pr=1), arm(pr=2)),
            ],
            finished_at="2026-01-02T00:00:00+00:00",
        )
        write_report(self.root / "nested" / "run1" / "ab_batch_report.json", old)
        write_report(self.root / "nested" / "run2" / "ab_batch_report.json", new)

        result = ab_compare.compare([str(self.root)])
        self.assertEqual(result["pairs_total"], 2)
        self.assertEqual(result["comparable_pairs"], 2)
        self.assertEqual(result["baseline"]["pairs_done"], 2)
        self.assertEqual(result["retrieved"]["pairs_done"], 2)
        # старая запись p1 (attempts=9) не суммируется: берём только новую.
        self.assertEqual(result["baseline"]["attempts_sum"], 4)  # 2 + 2
        self.assertEqual(result["retrieved"]["attempts_sum"], 5)  # 3 + 2
        dup = {(d["pair"], d["mode"]) for d in result["duplicates"]}
        self.assertIn(("p1", "baseline"), dup)
        self.assertIn(("p1", "retrieved"), dup)
        self.assertIn(("p2", "baseline"), dup)  # p2 есть в обоих отчётах

    def test_later_report_wins_by_finished_at_not_path(self) -> None:
        # Лексикографически первым идёт "a", но он новее.
        write_report(
            self.root / "a" / "ab_batch_report.json",
            report([pair("p1", arm(pr=1), arm(pr=2))], finished_at="2026-02-01T00:00:00+00:00"),
        )
        write_report(
            self.root / "b" / "ab_batch_report.json",
            report([pair("p1", arm(pr=None, status="failed"), arm(pr=None), status="failed")],
                   finished_at="2026-01-01T00:00:00+00:00"),
        )
        result = ab_compare.compare([str(self.root)])
        self.assertEqual(result["baseline"]["pairs_done"], 1)
        self.assertEqual(result["retrieved"]["pairs_done"], 1)

    # ---- исключения провайдера/слота -----------------------------------
    def test_provider_error_and_slot_busy_excluded(self) -> None:
        pairs = good_pairs(50)
        pairs.append(
            pair(
                "pair_provider",
                arm(pr=1),
                arm(status="provider_error", pr=None, attempts=None, wall_s=None),
                status="provider_error",
            )
        )
        pairs.append(pair("pair_slot", None, None, status="slot_busy"))
        result = self.compare_one(report(pairs))

        self.assertEqual(result["pairs_total"], 52)
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["winner"], "tie")
        self.assertEqual(result["retrieved"]["pairs_provider_error"], 1)
        self.assertEqual(result["retrieved"]["pairs_done"], 50)
        self.assertEqual(result["baseline"]["pairs_provider_error"], 0)
        # slot_busy виден у обеих рук и не входит в done.
        self.assertEqual(result["baseline"]["pairs_slot_busy"], 1)
        self.assertEqual(result["retrieved"]["pairs_slot_busy"], 1)
        self.assertEqual(result["baseline"]["pairs_done"], 51)  # baseline отработал и в provider-паре
        # 50 сравнимых — вердикт возможен; с порогом 51 — уже нет.
        self.assertEqual(self.compare_one(report(pairs), min_pairs=51)["winner"], "insufficient_data")

    def test_report_level_slot_busy_excluded(self) -> None:
        data = report(
            [pair("p1", None, None, status="pending"), pair("p2", None, None, status="pending")],
            status="slot_busy",
        )
        result = self.compare_one(data)
        self.assertEqual(result["baseline"]["pairs_slot_busy"], 2)
        self.assertEqual(result["retrieved"]["pairs_slot_busy"], 2)
        self.assertEqual(result["comparable_pairs"], 0)
        self.assertEqual(result["winner"], "insufficient_data")

    def test_incomplete_pair_not_counted(self) -> None:
        pairs = good_pairs(50)
        pairs.append(pair("pair_half", arm(pr=1), None, status="done"))
        result = self.compare_one(report(pairs))
        self.assertEqual(result["pairs_total"], 51)
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["retrieved"]["pairs_pending"], 1)
        self.assertEqual(result["winner"], "tie")

    # ---- seed-пин --------------------------------------------------------
    def test_seed_mismatch_pair_not_comparable(self) -> None:
        pairs = good_pairs(50)
        for entry in pairs:
            entry["baseline"]["seed"] = 42
            entry["retrieved"]["seed"] = 42
        pairs[0]["retrieved"]["seed"] = 43  # разные известные seed
        result = self.compare_one(report(pairs))
        self.assertEqual(result["comparable_pairs"], 49)
        self.assertEqual(result["seed_mismatch_pairs"], 1)
        self.assertEqual(result["winner"], "insufficient_data")
        self.assertEqual(
            self.compare_one(report(pairs), min_pairs=49)["comparable_pairs"], 49
        )

    def test_seed_equal_including_zero_and_string_comparable(self) -> None:
        pairs = [
            pair("pair0", arm(seed=0), arm(seed=0)),
            pair("pair42", arm(seed=42), arm(seed="42")),
            pair("pair7", arm(seed=7), arm(seed=7)),
        ]
        result = self.compare_one(report(pairs))
        self.assertEqual(result["comparable_pairs"], 3)
        self.assertEqual(result["seed_mismatch_pairs"], 0)

    def test_missing_seed_legacy_artefacts_comparable(self) -> None:
        # arm() без seed — старые артефакты до plumbing: прежние пины решают.
        result = self.compare_one(report(good_pairs(50)))
        self.assertEqual(result["comparable_pairs"], 50)
        self.assertEqual(result["seed_mismatch_pairs"], 0)
        self.assertEqual(result["winner"], "tie")
        # Одна нога с seed, вторая без (unknown) — тоже не mismatch.
        pairs = [pair("p1", arm(seed=42), arm())]
        result = self.compare_one(report(pairs))
        self.assertEqual(result["comparable_pairs"], 1)

    def test_seed_fallback_entry_and_report_levels(self) -> None:
        # Ноги без seed, но пара/отчёт несут общий пин — сравнима.
        entry = pair("p1", arm(), arm())
        entry["seed"] = 42
        result = self.compare_one(report([entry], seed=42))
        self.assertEqual(result["comparable_pairs"], 1)
        self.assertEqual(result["reports"][0]["seed"], 42)
        # Прямой state: разные entry_seed ног — mismatch на уровне is_comparable.
        state = {"modes": {
            "baseline": {"result": arm(), "entry_seed": 42},
            "retrieved": {"result": arm(), "entry_seed": 43},
        }}
        self.assertTrue(ab_compare.seed_mismatch(state))
        self.assertFalse(ab_compare.is_comparable(state))
        state["modes"]["retrieved"]["entry_seed"] = 42
        self.assertTrue(ab_compare.is_comparable(state))
        self.assertEqual(ab_compare.leg_seed(state["modes"]["baseline"], state), 42)

    # ---- вывод и redaction ---------------------------------------------
    def test_json_output_is_parseable(self) -> None:
        data = report(good_pairs(50))
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ab_compare.main([str(path), "--format", "json"])
        self.assertEqual(code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["winner"], "tie")
        self.assertEqual(parsed["min_pairs"], 50)

    def test_md_output_compact_table(self) -> None:
        data = report(good_pairs(50))
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = ab_compare.main([str(path), "--format", "md"])
        self.assertEqual(code, 0)
        text = buf.getvalue()
        self.assertIn("# A/B памяти", text)
        self.assertIn("| success PR |", text)
        self.assertIn("provider_error", text)
        self.assertIn("tie", text)

    def test_redaction_of_query_tokens(self) -> None:
        url = "https://api.example.test/run?api_key=SUPERSECRET123&token=TOPSECRET456"
        data = report(good_pairs(50), status="failed", error=f"request failed: {url}")
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            ab_compare.main([str(path), "--format", "json"])
        out = buf.getvalue()
        self.assertNotIn("SUPERSECRET123", out)
        self.assertNotIn("TOPSECRET456", out)
        self.assertIn("api_key=***", out)
        self.assertIn("token=***", out)

        md_buf = io.StringIO()
        with redirect_stdout(md_buf):
            ab_compare.main([str(path), "--format", "md"])
        self.assertNotIn("SUPERSECRET123", md_buf.getvalue())

    def test_redact_text_standalone(self) -> None:
        text = "GET /x?api_key=abc123&access_token=zzz&plain=1"
        redacted = ab_compare.redact_text(text)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("zzz", redacted)
        self.assertIn("plain=1", redacted)

    def test_missing_input_returns_2(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = ab_compare.main([str(self.root / "nope")])
        self.assertEqual(code, 2)

    def test_out_write_error_returns_2_without_traceback(self) -> None:
        path = write_report(self.root / "ab_batch_report.json", report(good_pairs(1)))
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = ab_compare.main([str(path), "--out", str(blocker / "out.json")])
        self.assertEqual(code, 2)
        self.assertIn("ошибка", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_int_flags_normalized_like_report_rows(self) -> None:
        """int 1/0 у флагов ноги считается известным, как в строках ab_report."""
        pairs = [
            pair("p1",
                 {**arm(), "valid_pr": 1, "verify_passed": 0, "merged": 1},
                 {**arm(), "valid_pr": 0, "verify_passed": 1, "merged": 0}),
        ]
        result = self.compare_one(report(pairs), min_pairs=1)
        baseline, retrieved = result["baseline"], result["retrieved"]
        self.assertEqual(
            (baseline["valid_pr_count"], baseline["valid_pr_known"]), (1, 1))
        self.assertEqual(
            (retrieved["valid_pr_count"], retrieved["valid_pr_known"]), (0, 1))
        self.assertEqual(
            (baseline["verify_passed_count"], baseline["verify_passed_known"]),
            (0, 1))
        self.assertEqual(
            (retrieved["verify_passed_count"], retrieved["verify_passed_known"]),
            (1, 1))
        self.assertEqual(baseline["merge_rate"], 1.0)
        self.assertEqual(retrieved["merge_rate"], 0.0)

    def test_output_json_and_markdown_are_deterministic(self) -> None:
        pairs = good_pairs(3)
        pairs.append(pair("p_dup", arm(attempts=1), arm(attempts=2)))
        data = report(pairs)
        write_report(self.root / "a" / "ab_batch_report.json", data)
        write_report(self.root / "b" / "ab_batch_report.json", data)
        first = ab_compare.compare([str(self.root)])
        second = ab_compare.compare([str(self.root)])
        # Порядок ключей и списков стабилен без sort_keys.
        self.assertEqual(json.dumps(first, ensure_ascii=False),
                         json.dumps(second, ensure_ascii=False))
        self.assertEqual(ab_compare.format_md(first), ab_compare.format_md(second))
        # Ровный finished_at разрешается детерминированно (позже встреченный
        # отчёт в отсортированном обходе), а не порядком файловой системы.
        self.assertEqual(first["comparable_pairs"], 4)
        self.assertIn("p_dup", {d["pair"] for d in first["duplicates"]})

    def test_bearer_token_redacted(self) -> None:
        token = "abcDEF123456789"
        data = report(good_pairs(1), status="failed",
                      error=f"auth failed: Bearer {token}")
        path = write_report(self.root / "ab_batch_report.json", data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            ab_compare.main([str(path), "--format", "json"])
        out = buf.getvalue()
        self.assertNotIn(token, out)
        self.assertIn("***", out)

    def test_uses_canonical_ab_support_redaction(self) -> None:
        """ab_compare не держит локальных дублей regex'ов redaction."""
        from scripts import ab_support

        self.assertIs(ab_compare.redact_text, ab_support.redact_text)
        self.assertFalse(hasattr(ab_compare, "QUERY_SECRET_RE"))
        self.assertFalse(hasattr(ab_compare, "BEARER_RE"))
        # Канон маскирует Bearer-токены длиной ≥8 символов; 15-символьный
        # тестовый токен выше порога.
        self.assertNotIn("abcDEF123456789",
                         ab_compare.redact_text("Bearer abcDEF123456789"))

    def test_canonical_bearer_threshold_is_8_chars(self) -> None:
        """Граница канона: Bearer 1–7 символов не маскируется, ≥8 → ***."""
        # 7 символов — ниже порога канона, документируем реальное отличие от
        # прежнего локального [...]+ (без притязаний на безопасность).
        self.assertEqual(ab_compare.redact_text("Bearer abcdefg"),
                         "Bearer abcdefg")
        # 8 символов — ровно порог: матчится вся пара «Bearer <token>».
        self.assertEqual(ab_compare.redact_text("Bearer abcdefgh"), "***")

    def test_no_socket_calls(self) -> None:
        path = write_report(self.root / "ab_batch_report.json", report(good_pairs(1)))
        guard = AssertionError("network call from ab_compare")
        with mock.patch("socket.socket", side_effect=guard), \
                mock.patch("socket.create_connection", side_effect=guard):
            result = ab_compare.compare([str(path)])
            ab_compare.format_md(result)
            with redirect_stdout(io.StringIO()):
                code = ab_compare.main([str(path)])
        self.assertEqual(code, 0)

    def test_num_rejects_non_finite_and_overflow(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", 10**400, True):
            self.assertIsNone(ab_compare.num(bad), f"expected None for {bad!r}")
        self.assertEqual(ab_compare.num(1.5), 1.5)

    def test_load_report_handles_bad_utf8_deep_json_and_giant_int(self) -> None:
        bad_utf8 = self.root / "bad_utf8_ab_batch_report.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        self.assertIsNone(ab_compare.load_report(bad_utf8))

        deep_json = self.root / "deep_ab_batch_report.json"
        deep_json.write_text('{"pairs": []}', encoding="utf-8")
        with mock.patch("scripts.ab_compare.json.loads", side_effect=RecursionError("depth")):
            self.assertIsNone(ab_compare.load_report(deep_json))

        giant_int = self.root / "giant_ab_batch_report.json"
        giant_int.write_text('{"pairs": [], "x": ' + ("9" * 4301) + "}", encoding="utf-8")
        self.assertIsNone(ab_compare.load_report(giant_int))

    def test_nan_in_metrics_ignored_and_main_outputs_strict_json(self) -> None:
        bad_report = self.root / "nan_ab_batch_report.json"
        bad_report.write_text(
            '{"version": 1, "status": "completed", "finished_at": "2026-01-01T00:00:00+00:00", '
            '"pairs": [{"pair": "p1", '
            '"baseline": {"status": "success", "pr": 1, "wall_s": NaN, "cost_usd": Infinity}, '
            '"retrieved": {"status": "success", "pr": 2, "wall_s": 5.0, "cost_usd": 0.01}}]}',
            encoding="utf-8",
        )
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = ab_compare.main([str(bad_report), "--format", "json"])
        self.assertEqual(code, 0)
        parsed = json.loads(stdout.getvalue(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        self.assertEqual(parsed["baseline"]["wall_s_count"], 0)
        self.assertEqual(parsed["baseline"]["cost_usd_count"], 0)

    def test_main_redacts_secrets_in_stderr(self) -> None:
        path = write_report(self.root / "ab_batch_report.json", report(good_pairs(1)))
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        secret_out = blocker / "out?api_key=supersecret123"
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = ab_compare.main([str(path), "--out", str(secret_out)])
        self.assertEqual(code, 2)
        self.assertNotIn("supersecret123", stderr.getvalue())
        self.assertIn("***", stderr.getvalue())


class BoundedReportReadTest(unittest.TestCase):
    """load_report: JSON-отчёт bounded (лимит ab_compare), symlink/oversize -> None."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_oversized_report_is_skipped_not_read(self) -> None:
        path = self.root / "huge_ab_batch_report.json"
        path.write_bytes(b'{"pairs": [], "pad": "' + b"a" * (
            ab_compare.MAX_REPORT_FILE_BYTES + 10
        ) + b'"}')
        self.assertIsNone(ab_compare.load_report(path))
        self.assertEqual(
            ab_compare.MAX_REPORT_FILE_BYTES, 4 * 1024 * 1024
        )

    def test_symlink_report_is_rejected(self) -> None:
        outside = self.root / "outside.json"
        actually = write_report(outside, report(good_pairs(1)))
        link = self.root / "link_ab_batch_report.json"
        link.symlink_to(actually)
        self.assertIsNone(ab_compare.load_report(link))

    def test_report_at_limit_reads_identically(self) -> None:
        data = report(good_pairs(1))
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        pad = ab_compare.MAX_REPORT_FILE_BYTES - len(raw)
        self.assertGreaterEqual(pad, 0)
        # Добиваем ровно до лимита валидным JSON-полем.
        exact = raw[:-1] + b',"pad":"' + b"a" * (pad - len(',"pad":""')) + b'"}'
        self.assertEqual(len(exact), ab_compare.MAX_REPORT_FILE_BYTES)
        path = self.root / "exact_ab_batch_report.json"
        path.write_bytes(exact)
        loaded = ab_compare.load_report(path)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["pairs"], data["pairs"])
        self.assertEqual(loaded["finished_at"], data["finished_at"])


if __name__ == "__main__":
    unittest.main()
