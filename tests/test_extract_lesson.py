"""Регрессия: харнес сам извлекает уроки из артефакта прогона (P1.1).

Сеть не используется: NVIDIA NIM и GitHub API подменены заглушками.
Проверяются: сборка пакета фактов, fail-closed разбор ответа модели,
валидация по схеме structured_memory, карантин невалидного урока,
отсутствие URL/секретов в тексте урока и max_tokens в payload.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import extract_lesson as extractor  # noqa: E402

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
    "patch_sha256": "abc123",
    "files": ["src/main.tsx", "vite.config.ts"],
    "error": None,
    "attempts": [
        {
            "kind": "preflight",
            "route": "kimi",
            "model": "moonshotai/kimi-k3.1-pro",
            "exit": 0,
            "duration_s": 1.5,
        },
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
    "subagents": {"calls": 2, "failed": 0},
}

ANSWER = "Собран Vite-бандл, страница отдаёт dist вместо исходников."


def valid_lesson(**updates):
    data = {
        "id": "pages-source-only-deploy",
        "target": TARGET,
        "task_type": "frontend-deploy",
        "language": "typescript",
        "symptom": "Страница отдаёт исходный index.html вместо собранного бандла",
        "cause": "В репозитории не было deploy-workflow, Pages собирал исходники",
        "action": "Проверять production HTML до merge и доставлять workflow PR'ом",
        "verify_evidence": "Проверка unit-tests прошла, production HTML без /src/main.tsx",
        "evidence_contrast": "До: страница отдавала index.html с /src/main.tsx; после: отдаёт dist",
        "source_run": f"run-{RUN_ID}",
        "source_issue": ISSUE,
        "provenance": {"run": f"run-{RUN_ID}", "issue": ISSUE},
        "created_at": "2026-12-08T10:00:00+00:00",
        "ttl_days": 180,
        "outcomes": {"successes": 1, "failures": 0},
    }
    data.update(updates)
    return data


def write_artifact(directory: Path, meta=None) -> Path:
    artifact = directory / "harness-output"
    artifact.mkdir(parents=True, exist_ok=True)
    (artifact / "meta.json").write_text(
        json.dumps(meta if meta is not None else META, ensure_ascii=False),
        encoding="utf-8",
    )
    (artifact / "route-minimax-answer.md").write_text(ANSWER, encoding="utf-8")
    (artifact / "usage-minimax.json").write_text(
        json.dumps({"model": "minimaxai/minimax-m3.1-flash", "api_calls": 3, "total_tokens": 1200}),
        encoding="utf-8",
    )
    return artifact


class FakeGitHub:
    """Заглушка GitHub API: run + артефакт из локальной директории."""

    def __init__(self, artifact: Path, run=None) -> None:
        self.artifact = artifact
        self.run = run if run is not None else {
            "name": f"agent {TARGET} issue-{ISSUE}",
            "conclusion": "success",
            "run_started_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:05:00Z",
        }
        self.downloaded: list[tuple[str, str, str]] = []

    def get_workflow_run(self, repo: str, run_id: str) -> dict:
        self.downloaded.append(("run", repo, run_id))
        return dict(self.run)

    def download_artifact_named(self, repo: str, run_id: str, name: str, dest: Path) -> Path:
        self.downloaded.append(("artifact", repo, f"{run_id}:{name}"))
        dest.mkdir(parents=True, exist_ok=True)
        for item in self.artifact.iterdir():
            (dest / item.name).write_bytes(item.read_bytes())
        return dest


class NIMStub:
    """Заглушка NVIDIA chat-completions: отдаёт заготовленный ответ."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.payloads: list[dict] = []
        self.headers: list[dict] = []

    def __call__(self, url, payload, headers, timeout):
        self.payloads.append(payload)
        self.headers.append(dict(headers))
        return {"choices": [{"message": {"content": self.content}}]}


class FakeHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def read(self, size: int = -1) -> bytes:
        return self.payload

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeHTTPOpener:
    """opener для post_json: отдаёт заранее заданные байты ответа."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def open(self, request: object, timeout: int | None = None) -> FakeHTTPResponse:
        return FakeHTTPResponse(self.payload)


class FactsPackageTest(unittest.TestCase):
    def test_facts_contain_route_attempts_wall_files_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            facts = extractor.build_facts(artifact, run_id=RUN_ID)
        self.assertEqual(facts["run_id"], RUN_ID)
        self.assertEqual(facts["target"], TARGET)
        self.assertEqual(facts["issue"], ISSUE)
        self.assertEqual(facts["status"], "success")
        self.assertEqual(facts["route"], "minimax")
        self.assertEqual(facts["model"], "minimaxai/minimax-m3.1-flash")
        self.assertEqual(facts["files"], ["src/main.tsx", "vite.config.ts"])
        self.assertEqual(len(facts["attempts"]), 2)
        self.assertEqual(facts["attempts"][0]["kind"], "preflight")
        self.assertEqual(facts["attempts"][1]["route"], "minimax")
        self.assertEqual(facts["attempts"][1]["duration_s"], 120.0)
        # Без run-данных wall = сумма длительностей попыток (1.5 + 120.0).
        self.assertEqual(facts["wall_seconds"], 121.5)
        self.assertEqual(facts["verify_evidence"], [
            {"name": "unit-tests", "ok": True, "duration_s": 12.3, "error": None}
        ])
        self.assertIn("Vite", facts["final_summary"])
        self.assertEqual(facts["usage"][0]["api_calls"], 3)

    def test_facts_are_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            first = extractor.build_facts(artifact, run_id=RUN_ID)
            second = extractor.build_facts(artifact, run_id=RUN_ID)
        self.assertEqual(first, second)

    def test_wall_seconds_mixed_naive_and_aware(self) -> None:
        # naive трактуется как UTC: смешанные даты не дают TypeError.
        run = {
            "run_started_at": "2026-12-08T09:00:00",
            "updated_at": "2026-12-08T10:05:00Z",
        }
        self.assertEqual(extractor._wall_seconds(run, []), 3900.0)
        # Разные смещения одного момента приводятся к UTC до вычитания.
        run = {
            "run_started_at": "2026-12-08T09:00:00+00:00",
            "updated_at": "2026-12-08T11:05:00+02:00",
        }
        self.assertEqual(extractor._wall_seconds(run, []), 300.0)
        # Мусорная дата — fallback на сумму длительностей попыток.
        run = {
            "run_started_at": "not-a-date",
            "updated_at": "2026-12-08T10:05:00Z",
        }
        self.assertEqual(extractor._wall_seconds(run, [{"duration_s": 12.0}]), 12.0)

    def test_missing_meta_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty"
            empty.mkdir()
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(empty)

    def test_secret_in_artifact_error_is_redacted(self) -> None:
        meta = json.loads(json.dumps(META))
        meta["error"] = "auth failed: nvapi-abcdefghijklmnopqrstuvwxyz012345"
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact, run_id=RUN_ID)
        self.assertNotIn("nvapi-", facts["error"])
        self.assertIn("***", facts["error"])

    def test_secret_in_meta_files_and_run_name_is_redacted(self) -> None:
        """Whole-object redaction в build_facts (stage A).

        Поля files/run_name проходят в facts без точечного redact_text,
        поэтому финальный redact_obj обязан вычистить секрет из любого
        поля, а не только из error-полей.
        """
        secret = "ghp_abcdefghijklmnopqrstuvwxyz012345"
        meta = json.loads(json.dumps(META))
        meta["files"] = [f"src/{secret}.tsx", "src/main.tsx"]
        run = {
            "name": f"agent {TARGET} {secret}",
            "conclusion": "success",
            "run_started_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:05:00Z",
        }
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact, run_id=RUN_ID, run=run)
        self.assertNotIn(secret, json.dumps(facts))
        self.assertNotIn("ghp_", json.dumps(facts))
        self.assertEqual(facts["files"], ["src/***.tsx", "src/main.tsx"])
        self.assertIn("***", facts["run_name"])


class HostileJsonInputTest(unittest.TestCase):
    """Враждебный JSON артефакта/ответа модели: ExtractError, не трейсбек."""

    def test_meta_invalid_utf8_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_bytes(b'{"target": "\xff"}')
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)

    def test_usage_invalid_utf8_is_skipped_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "usage-broken.json").write_bytes(b'{"model": "\xff"}')
            facts = extractor.build_facts(artifact)
        self.assertEqual(len(facts["usage"]), 1)
        self.assertEqual(facts["usage"][0]["api_calls"], 3)

    def test_meta_non_list_attempts_and_files_are_ignored(self) -> None:
        meta = dict(META)
        meta["attempts"] = 5
        meta["files"] = 123
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["attempts"], [])
        self.assertEqual(facts["verify_evidence"], [])
        self.assertEqual(facts["files"], [])

    def test_oversized_integer_in_model_answer_is_extract_error(self) -> None:
        # 5000 цифр больше лимита int в json: fail-closed, не ValueError.
        raw = '{"lessons": [{"ttl_days": ' + "9" * 5000 + "}]}"
        with self.assertRaises(extractor.ExtractError):
            extractor.parse_lessons(raw)

    def test_deeply_nested_json_is_extract_error(self) -> None:
        deep = "[" * 200_000 + "]" * 200_000
        with self.assertRaises(extractor.ExtractError):
            extractor.parse_lessons(deep)
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_text(deep, encoding="utf-8")
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)

    def test_parser_boundary_nesting_is_controlled(self) -> None:
        # Глубина, которую json ещё парсит, но рекурсивная пост-обработка
        # (redact_obj/_finite_json/_strings) уже нет: fail-closed ExtractError,
        # а не RecursionError наружу.
        deep = "[" * 994 + "]" * 994
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_text(
                '{"subagents": {"calls": ' + deep + "}}", encoding="utf-8"
            )
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)
            # run-метаданные из GitHub API ограничены тем же пределом.
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact, run={"name": "agent x", "deep": deep})
        with self.assertRaises(extractor.ExtractError):
            extractor.parse_lessons('{"lessons": [{"deep": ' + deep + "}]}")

    def test_existing_draft_nesting_is_controlled(self) -> None:
        # Форма валидная (lessons list), но урок вложен глубже предела:
        # ошибка обязана быть про глубину, иначе guard не пиннится (на base
        # этот тест раньше проходил по shape-причине).
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.json"
            path.write_text(
                '{"lessons": [{"id": "deep", "extra": '
                + "[" * 994
                + "]" * 994
                + "}]}",
                encoding="utf-8",
            )
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor._load_existing_draft(path)
        self.assertIn("nested deeper", str(raised.exception))

    def test_surrogate_in_lesson_content_is_rejected_before_content_key(self) -> None:
        # Ревью B2: validate_lesson принимал суррогат, а content_key падал
        # UnicodeEncodeError с трейсбеком.
        lesson = valid_lesson(symptom="\ud800")
        validated, error = extractor.validate_lesson(lesson)
        self.assertIsNone(validated)
        self.assertIn("surrogate", error or "")
        # Defense in depth: прямые вызовы дедупа тоже дают ExtractError.
        with self.assertRaises(extractor.ExtractError):
            extractor._select_batch_lessons([lesson])
        with self.assertRaises(extractor.ExtractError):
            extractor._merge_draft_by_id([lesson], {})

    def test_existing_draft_with_surrogate_is_extract_error(self) -> None:
        # Ревью B2: существующий draft с суррогатом ронял _merge_draft_by_id.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "draft.json"
            path.write_text(
                json.dumps({"lessons": [valid_lesson(symptom="\ud800")]}),
                encoding="utf-8",
            )
            with self.assertRaises(extractor.ExtractError) as raised:
                extractor._load_existing_draft(path)
        self.assertIn("surrogate", str(raised.exception))
        self.assertIn("--force", str(raised.exception))

    def test_surrogate_lesson_is_quarantined_end_to_end(self) -> None:
        # Модель вернула урок с суррогатом: карантин + ExtractError (все уроки
        # отброшены), без UnicodeEncodeError наружу; draft не создан.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            stub = NIMStub(json.dumps({"lessons": [valid_lesson(symptom="\ud800")]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        run_id=RUN_ID,
                        artifact_dir=artifact,
                        out_path=draft,
                        quarantine_dir=root / "quarantine",
                        api_key="test-key",
                    )
            finally:
                extractor.post_json = original
            self.assertFalse(draft.exists())
            quarantined = list((root / "quarantine").glob("*.json"))
            self.assertEqual(len(quarantined), 1)
            self.assertIn(
                "\\ud800", quarantined[0].read_text(encoding="utf-8")
            )

    def test_post_json_deep_response_is_extract_error(self) -> None:
        # Non-blocking из ревью: ответ API без depth-bound ронял RecursionError.
        deep = ("[" * 200_000 + "]" * 200_000).encode("utf-8")
        with mock.patch.object(extractor, "HTTP_OPENER", FakeHTTPOpener(deep)):
            with self.assertRaises(extractor.ExtractError):
                extractor.post_json("https://example.invalid", {}, {}, 1)

    def test_post_json_invalid_utf8_is_extract_error(self) -> None:
        with mock.patch.object(extractor, "HTTP_OPENER", FakeHTTPOpener(b"\xff")):
            with self.assertRaises(extractor.ExtractError):
                extractor.post_json("https://example.invalid", {}, {}, 1)

    def test_depth_limit_boundary(self) -> None:
        value: object = 1
        for _ in range(extractor.MAX_JSON_DEPTH - 1):
            value = [value]
        self.assertFalse(extractor._too_deep(value))
        self.assertTrue(extractor._too_deep([value]))

    def test_normal_nesting_is_preserved(self) -> None:
        # Обычные (не патологические) вложенные данные не теряются и не
        # обрезаются пределом.
        nested: object = 1
        for _ in range(50):
            nested = [nested]
        meta = dict(META)
        meta["subagents"] = {"calls": nested}
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact)
        self.assertEqual(facts["subagents"]["calls"], nested)
        self.assertEqual(
            len(extractor.parse_lessons('{"lessons": [{"x": ' + json.dumps(nested) + "}]}")),
            1,
        )

    def test_non_finite_numbers_never_reach_facts_json(self) -> None:
        # NaN/Infinity из meta.json не должны попасть в facts.json литералами.
        meta = dict(META)
        meta["attempts"] = [{"duration_s": float("nan")},
                            {"duration_s": float("inf")}]
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=meta)
            facts = extractor.build_facts(artifact)
        self.assertIsNone(facts["wall_seconds"])
        self.assertIsNone(facts["attempts"][0]["duration_s"])
        self.assertIsNone(facts["attempts"][1]["duration_s"])
        json.dumps(facts, allow_nan=False)  # строгий JSON: без NaN/Infinity

    def test_lone_surrogates_are_written_and_printed_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            facts_path = Path(tmp) / "facts.json"
            extractor.write_json_atomic(facts_path, {"x": "\ud800"})
            self.assertIn("\\ud800", facts_path.read_text(encoding="utf-8"))

            quarantine = extractor.quarantine_lesson(
                {"id": "\ud800", "symptom": "\ud800"}, "bad", Path(tmp) / "q")
            self.assertIn("\\ud800", Path(quarantine).read_text(encoding="utf-8"))

    def test_cli_output_escapes_lone_surrogate(self) -> None:
        meta = dict(META)
        meta["target"] = "\ud800"
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            # ensure_ascii=True: суррогат в файле как JSON-escape, как его
            # пишет реальный json.dumps по умолчанию.
            (artifact / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = extractor.main([
                    "--artifact-dir", str(artifact),
                    "--facts-out", str(Path(tmp) / "facts.json"),
                ])
        self.assertEqual(rc, 0)
        self.assertIn("\\ud800", out.getvalue())


class FailClosedParsingTest(unittest.TestCase):
    def test_garbage_empty_and_non_json_are_rejected(self) -> None:
        for raw in (
            "",
            "   ",
            "Извините, не могу выполнить запрос",
            "{not json",
            "```json\n{\"lessons\": []}\n```",
            "[1, 2, 3]",
            "{\"lessons\": \"ничего\"}",
        ):
            with self.subTest(raw=raw), self.assertRaises(extractor.ExtractError):
                extractor.parse_lessons(raw)

    def test_valid_response_is_parsed(self) -> None:
        parsed = extractor.parse_lessons(json.dumps({"lessons": [valid_lesson()]}))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "pages-source-only-deploy")

    def test_empty_lessons_list_is_valid_insufficient_facts_result(self) -> None:
        # SYSTEM_PROMPT: «если фактов недостаточно — верни {"lessons": []}»;
        # парсер обязан принимать этот контракт, а не отклонять пустой список.
        self.assertEqual(extractor.parse_lessons('{"lessons": []}'), [])
        self.assertEqual(extractor.parse_lessons("[]"), [])

    def test_empty_nim_answer_is_error(self) -> None:
        stub = NIMStub("")
        original = extractor.post_json
        extractor.post_json = stub
        try:
            with self.assertRaises(extractor.ExtractError):
                extractor.call_nvidia("facts", model="m", api_key="k")
        finally:
            extractor.post_json = original

    def test_empty_or_missing_choices_is_extract_error(self) -> None:
        # choices=[] раньше давал IndexError вместо доменной ошибки.
        for payload in (
            {},
            {"choices": []},
            {"choices": "nope"},
            {"choices": [None]},
            {"choices": [{"message": None}]},
            {"choices": [{"message": {"content": "  "}}]},
        ):
            with self.subTest(payload=payload):
                original = extractor.post_json
                extractor.post_json = (
                    lambda url, body, headers, timeout, payload=payload: payload
                )
                try:
                    with self.assertRaises(extractor.ExtractError):
                        extractor.call_nvidia("facts", model="m", api_key="k")
                finally:
                    extractor.post_json = original


class SchemaValidationTest(unittest.TestCase):
    def test_valid_lesson_passes(self) -> None:
        lesson, error = extractor.validate_lesson(
            valid_lesson(), run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(error)
        self.assertIsNotNone(lesson)
        assert lesson is not None
        self.assertEqual(lesson["id"], "pages-source-only-deploy")

    def test_schema_violations_are_rejected(self) -> None:
        no_provenance = valid_lesson()
        no_provenance.pop("provenance")
        cases = {
            "missing field": {k: v for k, v in valid_lesson().items() if k != "cause"},
            "unknown field": valid_lesson(extra="x"),
            "bad id": valid_lesson(id="Bad ID!"),
            "empty text": valid_lesson(action="   "),
            "too long": valid_lesson(action="x" * 900),
            "naive created_at": valid_lesson(created_at="2026-12-08T10:00:00"),
            "bad ttl": valid_lesson(ttl_days=0),
            "bad issue": valid_lesson(source_issue="тринадцать"),
            "bad outcomes": valid_lesson(outcomes={"successes": -1}),
            "no contrast": valid_lesson(evidence_contrast=""),
            # T123: провенанс обязателен на publish-пути.
            "no provenance": no_provenance,
            "provenance without issue or pr": valid_lesson(
                provenance={"run": f"run-{RUN_ID}"}
            ),
            "provenance unknown key": valid_lesson(
                provenance={"run": f"run-{RUN_ID}", "issue": ISSUE, "branch": "x"}
            ),
            "provenance bad pr": valid_lesson(
                provenance={"run": f"run-{RUN_ID}", "issue": ISSUE, "pr": True}
            ),
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                lesson, error = extractor.validate_lesson(
                    raw, run_id=RUN_ID, issue=ISSUE, target=TARGET
                )
                self.assertIsNone(lesson)
                self.assertTrue(error)

    def test_lesson_must_match_run_facts(self) -> None:
        lesson, error = extractor.validate_lesson(
            valid_lesson(source_run="run-1"), run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertIn("source_run", error or "")

        lesson, error = extractor.validate_lesson(
            valid_lesson(source_issue=999), run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertIn("source_issue", error or "")

        lesson, error = extractor.validate_lesson(
            valid_lesson(target="other"), run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertIn("target", error or "")

        # T123: провенанс сверяется с фактами прогона и без source_issue.
        lesson, error = extractor.validate_lesson(
            valid_lesson(provenance={"run": "run-1", "issue": ISSUE}),
            run_id=RUN_ID,
            issue=ISSUE,
            target=TARGET,
        )
        self.assertIsNone(lesson)
        self.assertIn("provenance.run", error or "")

        raw = valid_lesson(provenance={"run": f"run-{RUN_ID}", "issue": 999})
        raw.pop("source_issue")
        lesson, error = extractor.validate_lesson(
            raw, run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertIn("provenance.issue", error or "")

    def test_huge_numeric_strings_are_schema_errors_not_exceptions(self) -> None:
        # int() от строки ограничен 4300 цифрами и бросал ValueError из
        # _coerce_ints ДО schema-try (гейт-ревью shell#52). Теперь значение
        # остаётся строкой и отклоняется схемой: fail-closed список ошибок.
        huge = "9" * 5000
        cases = {
            "source_issue": valid_lesson(source_issue=huge),
            "ttl_days": valid_lesson(ttl_days=huge),
            "outcomes.successes": valid_lesson(outcomes={"successes": huge}),
            "outcomes.failures": valid_lesson(
                outcomes={"successes": 1, "failures": huge}
            ),
            "provenance.issue": valid_lesson(
                provenance={"run": f"run-{RUN_ID}", "issue": huge}
            ),
            "provenance.pr": valid_lesson(
                provenance={"run": f"run-{RUN_ID}", "pr": huge}
            ),
        }
        for name, raw in cases.items():
            with self.subTest(case=name):
                lesson, error = extractor.validate_lesson(
                    raw, run_id=RUN_ID, issue=ISSUE, target=TARGET
                )
                self.assertIsNone(lesson)
                self.assertTrue(error)

    def test_coerce_ints_preserves_ordinary_values(self) -> None:
        coerced = extractor._coerce_ints(
            {
                "source_issue": " 42 ",
                "ttl_days": "180",
                "outcomes": {"successes": "0", "failures": "2"},
                "provenance": {"issue": "7", "pr": "3"},
            }
        )
        self.assertEqual(coerced["source_issue"], 42)
        self.assertEqual(coerced["ttl_days"], 180)
        self.assertEqual(coerced["outcomes"], {"successes": 0, "failures": 2})
        self.assertEqual(coerced["provenance"], {"issue": 7, "pr": 3})
        # Отрицательное значение source_issue по-прежнему приводится к int
        # (схема потом отклонит его сама), нечисловая строка не трогается.
        self.assertEqual(
            extractor._coerce_ints({"source_issue": "-5"})["source_issue"], -5
        )
        self.assertEqual(
            extractor._coerce_ints({"source_issue": "тринадцать"})["source_issue"],
            "тринадцать",
        )

    def test_coerce_ints_leaves_unconvertible_strings_untouched(self) -> None:
        huge = "9" * 5000
        coerced = extractor._coerce_ints(
            {
                "source_issue": huge,
                "ttl_days": huge,
                "outcomes": {"successes": huge},
                "provenance": {"issue": huge},
            }
        )
        self.assertEqual(coerced["source_issue"], huge)
        self.assertEqual(coerced["ttl_days"], huge)
        self.assertEqual(coerced["outcomes"]["successes"], huge)
        self.assertEqual(coerced["provenance"]["issue"], huge)

    def test_infinite_issue_reference_is_schema_error_not_overflow(self) -> None:
        # "1e999" из JSON становится float('inf'); int(inf) бросал
        # OverflowError из сверки issue до try (соседняя дыра того же класса).
        inf = float("inf")
        lesson, error = extractor.validate_lesson(
            valid_lesson(), run_id=RUN_ID, issue=inf, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertIn("source_issue", error or "")
        # inf как значение поля: схема отклоняет его без исключения.
        lesson, error = extractor.validate_lesson(
            valid_lesson(source_issue=inf), run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(lesson)
        self.assertTrue(error)


class SecretsAndUrlsTest(unittest.TestCase):
    def test_url_in_lesson_text_is_rejected(self) -> None:
        for field in ("symptom", "cause", "action", "verify_evidence", "evidence_contrast"):
            with self.subTest(field=field):
                lesson, error = extractor.validate_lesson(
                    valid_lesson(**{field: "подробности на https://example.invalid/x"}),
                    run_id=RUN_ID,
                    issue=ISSUE,
                    target=TARGET,
                )
                self.assertIsNone(lesson)
                self.assertTrue(error)

    def test_secret_markers_in_lesson_text_are_rejected(self) -> None:
        for value in (
            "NVIDIA_API_KEY=supersecretvalue",
            "токен nvapi-abcdefghijklmnopqrstuvwxyz012345 утек",
            "ключ ghp_abcdefghijklmnopqrstuvwxyz012345",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
        ):
            with self.subTest(value=value):
                lesson, error = extractor.validate_lesson(
                    valid_lesson(action=value),
                    run_id=RUN_ID,
                    issue=ISSUE,
                    target=TARGET,
                )
                self.assertIsNone(lesson)
                self.assertTrue(error)

    def test_code_fence_is_rejected(self) -> None:
        lesson, _ = extractor.validate_lesson(
            valid_lesson(action="```bash\nrm -rf /\n```"),
            run_id=RUN_ID,
            issue=ISSUE,
            target=TARGET,
        )
        self.assertIsNone(lesson)


class QuarantineTest(unittest.TestCase):
    def test_invalid_lesson_is_quarantined_and_not_published(self) -> None:
        bad = valid_lesson(action="Открыть https://example.invalid/secret")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            quarantine = root / "memory" / "quarantine"
            draft = root / "draft.json"
            stub = NIMStub(json.dumps({"lessons": [bad]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        run_id=RUN_ID,
                        artifact_dir=artifact,
                        out_path=draft,
                        quarantine_dir=quarantine,
                        api_key="test-key",
                    )
            finally:
                extractor.post_json = original
            self.assertFalse(draft.exists())
            files = list(quarantine.glob("*.json"))
            self.assertEqual(len(files), 1)
            payload = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertIn("lesson", payload)
            self.assertTrue(payload["error"])
            blob = files[0].read_text(encoding="utf-8")
            self.assertNotIn("example.invalid", blob)
            self.assertIn("[url-redacted]", blob)
            # Структура урока сохраняется (outcomes — словарь, а не строка).
            self.assertEqual(payload["lesson"]["outcomes"], {"successes": 1, "failures": 0})

    def test_quarantine_masks_values_under_secret_key_names(self) -> None:
        # Значение под ключом-секретом маскируется целиком, даже если само по
        # себе не похоже на секрет (нет маркеров, которые ловит redaction).
        opaque = "opaque-value-without-any-marker"
        raw = valid_lesson(
            outcomes={"successes": 1, "deploy_token": opaque},
            extra_nested={"NVIDIA_API_KEY": opaque},
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = extractor.quarantine_lesson(raw, "bad", Path(tmp) / "q")
            blob = Path(path).read_text(encoding="utf-8")
        self.assertNotIn(opaque, blob)
        self.assertIn("***", blob)
        payload = json.loads(blob)
        self.assertEqual(payload["lesson"]["outcomes"]["deploy_token"], "***")
        self.assertEqual(payload["lesson"]["extra_nested"]["NVIDIA_API_KEY"], "***")
        # Обычные значения и структура сохраняются.
        self.assertEqual(payload["lesson"]["outcomes"]["successes"], 1)

    def test_missing_provenance_is_quarantined(self) -> None:
        bad = valid_lesson(id="no-provenance")
        bad.pop("provenance")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            quarantine = root / "memory" / "quarantine"
            draft = root / "draft.json"
            stub = NIMStub(json.dumps({"lessons": [bad]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        run_id=RUN_ID,
                        artifact_dir=artifact,
                        out_path=draft,
                        quarantine_dir=quarantine,
                        api_key="test-key",
                    )
            finally:
                extractor.post_json = original
            self.assertFalse(draft.exists())
            files = list(quarantine.glob("*.json"))
            self.assertEqual(len(files), 1)
            payload = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertIn("provenance", payload["error"])

    def test_mixed_lessons_publish_only_valid_one(self) -> None:
        bad = valid_lesson(id="bad-lesson-id", action="https://example.invalid/x")
        good = valid_lesson(id="good-lesson-one")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            quarantine = root / "quarantine"
            draft = root / "draft.json"
            stub = NIMStub(json.dumps({"lessons": [bad, good]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=quarantine,
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in data["lessons"]], ["good-lesson-one"])
            self.assertEqual(report["lesson_count"], 1)
            self.assertEqual(len(report["quarantined"]), 1)


class ExtractionFlowTest(unittest.TestCase):
    def test_run_id_path_downloads_artifact_and_writes_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            github = FakeGitHub(artifact)
            draft = root / "draft.json"
            facts_out = root / "facts.json"
            stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    facts_out=facts_out,
                    api_key="test-key",
                    github=github,
                )
            finally:
                extractor.post_json = original
            self.assertEqual(github.downloaded[0], ("run", extractor.DEFAULT_WORK_REPO, RUN_ID))
            self.assertEqual(
                github.downloaded[1],
                ("artifact", extractor.DEFAULT_WORK_REPO, f"{RUN_ID}:harness-output"),
            )
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual(len(data["lessons"]), 1)
            self.assertEqual(data["lessons"][0]["source_run"], f"run-{RUN_ID}")
            facts = json.loads(facts_out.read_text(encoding="utf-8"))
            self.assertEqual(facts["run_id"], RUN_ID)
            self.assertEqual(report["lessons"], ["pages-source-only-deploy"])

    def test_insufficient_facts_empty_result_writes_empty_draft(self) -> None:
        """{"lessons": []} от модели — валидный пустой результат, не ошибка."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            stub = NIMStub('{"lessons": []}')
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            self.assertEqual(report["lesson_count"], 0)
            self.assertEqual(report["lessons"], [])
            self.assertEqual(
                json.loads(draft.read_text(encoding="utf-8")), {"lessons": []}
            )

    def test_reextraction_merges_existing_draft_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            draft.write_text(
                json.dumps(
                    {
                        "lessons": [
                            valid_lesson(id="kept-lesson"),
                            valid_lesson(id="same-lesson", symptom="старый симптом"),
                        ]
                    }
                ),
                encoding="utf-8",
            )
            stub = NIMStub(
                json.dumps(
                    {
                        "lessons": [
                            valid_lesson(id="new-lesson", symptom="совсем новый симптом"),
                            valid_lesson(id="same-lesson", symptom="новый симптом"),
                        ]
                    }
                )
            )
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            by_id = {item["id"]: item for item in data["lessons"]}
            self.assertEqual(
                sorted(by_id), ["kept-lesson", "new-lesson", "same-lesson"]
            )
            # Новое значение для того же id побеждает, старые записи живы.
            self.assertEqual(by_id["same-lesson"]["symptom"], "новый симптом")
            self.assertEqual(report["lesson_count"], 2)
            self.assertEqual(report["draft_lesson_count"], 3)

    def test_reextraction_force_overwrites_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            draft.write_text(
                json.dumps({"lessons": [valid_lesson(id="old-lesson")]}),
                encoding="utf-8",
            )
            stub = NIMStub(json.dumps({"lessons": [valid_lesson(id="new-lesson")]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                extractor.extract_lesson(
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                    force=True,
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in data["lessons"]], ["new-lesson"])

    def test_reextraction_with_broken_draft_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            draft.write_text("{not json", encoding="utf-8")
            stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        artifact_dir=artifact,
                        out_path=draft,
                        quarantine_dir=root / "quarantine",
                        api_key="test-key",
                    )
            finally:
                extractor.post_json = original
            # Курированный (пусть и битый) draft не перезаписан.
            self.assertEqual(draft.read_text(encoding="utf-8"), "{not json")

    def test_non_numeric_run_id_is_rejected_before_github(self) -> None:
        """Defense in depth: нечисловой run_id — ExtractError до GitHub."""
        for bad in ("../escape", "abc"):
            with self.subTest(run_id=bad), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                artifact = write_artifact(root)
                github = FakeGitHub(artifact)
                with self.assertRaises(extractor.ExtractError):
                    extractor.collect_facts(
                        run_id=bad,
                        facts_out=root / "facts.json",
                        github=github,
                    )
                self.assertEqual(github.downloaded, [])
                self.assertFalse((root / "facts.json").exists())

    def test_failed_run_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            github = FakeGitHub(
                artifact, run={"name": f"agent {TARGET} issue-{ISSUE}", "conclusion": "failure"}
            )
            with self.assertRaises(extractor.ExtractError):
                extractor.extract_lesson(
                    run_id=RUN_ID,
                    out_path=root / "draft.json",
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                    github=github,
                )

    def test_non_agent_run_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            github = FakeGitHub(artifact, run={"name": "core / lessons", "conclusion": "success"})
            with self.assertRaises(extractor.ExtractError):
                extractor.extract_lesson(
                    run_id=RUN_ID,
                    out_path=root / "draft.json",
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                    github=github,
                )

    def test_run_name_must_be_explicit_agent_run(self) -> None:
        # Пустое/отсутствующее имя раньше проходило (fail-open).
        for name in ("", None, "core / lessons"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                artifact = write_artifact(root)
                github = FakeGitHub(
                    artifact, run={"name": name, "conclusion": "success"}
                )
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        run_id=RUN_ID,
                        out_path=root / "draft.json",
                        quarantine_dir=root / "quarantine",
                        api_key="test-key",
                        github=github,
                    )

    def test_run_conclusion_must_be_explicit_success(self) -> None:
        # Отсутствующий conclusion раньше трактовался как успех (fail-open).
        for conclusion in ("", None, "failure", "cancelled"):
            with self.subTest(conclusion=conclusion), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                artifact = write_artifact(root)
                github = FakeGitHub(
                    artifact,
                    run={"name": f"agent {TARGET} issue-{ISSUE}", "conclusion": conclusion},
                )
                with self.assertRaises(extractor.ExtractError):
                    extractor.extract_lesson(
                        run_id=RUN_ID,
                        out_path=root / "draft.json",
                        quarantine_dir=root / "quarantine",
                        api_key="test-key",
                        github=github,
                    )

    def test_missing_artifact_status_allowed_only_for_local_artifact_dir(self) -> None:
        meta = json.loads(json.dumps(META))
        meta.pop("status")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root, meta=meta)
            # Локальный --artifact-dir: status может отсутствовать (явный вход
            # оператора, в т.ч. ручная фикстура)...
            report = extractor.collect_facts(
                artifact_dir=artifact, facts_out=root / "facts.json"
            )
            self.assertEqual(report["mode"], "facts")
            # ...но скачанный run-артефакт обязан явно фиксировать success.
            github = FakeGitHub(artifact)
            with self.assertRaises(extractor.ExtractError):
                extractor.collect_facts(
                    run_id=RUN_ID,
                    facts_out=root / "facts-run.json",
                    github=github,
                )

    def test_failed_artifact_status_is_rejected(self) -> None:
        meta = json.loads(json.dumps(META))
        meta["status"] = "failed"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root, meta=meta)
            with self.assertRaises(extractor.ExtractError):
                extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=root / "draft.json",
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )


class MultiKeySelectionTest(unittest.TestCase):
    """Q2/service выбор ключа: имена наружу, значения — никогда."""

    def _run_main(self, env: dict[str, str]):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
            original = extractor.post_json
            extractor.post_json = stub
            stdout, stderr = io.StringIO(), io.StringIO()
            try:
                with mock.patch.dict(os.environ, env, clear=True), \
                        contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr):
                    code = extractor.main([
                        "--artifact-dir", str(artifact),
                        "--out", str(Path(tmp) / "draft.json"),
                        "--model",
                    ])
            finally:
                extractor.post_json = original
        return code, stub, stdout.getvalue(), stderr.getvalue()

    def test_single_legacy_key_keeps_previous_behavior(self) -> None:
        code, stub, _, _ = self._run_main({"NVIDIA_API_KEY": "legacy-value"})
        self.assertEqual(code, 0)
        self.assertEqual(stub.headers[0]["Authorization"], "Bearer legacy-value")

    def test_two_keys_prefer_q2_service_key(self) -> None:
        code, stub, _, _ = self._run_main(
            {"NVIDIA_API_KEY": "q1-value", "NVIDIA_API_KEY_2": "q2-value"}
        )
        self.assertEqual(code, 0)
        self.assertEqual(stub.headers[0]["Authorization"], "Bearer q2-value")

    def test_selection_is_stable_for_same_run(self) -> None:
        env = {"NVIDIA_API_KEY_2": "key-two", "NVIDIA_API_KEY_4": "key-four"}
        first = self._run_main(env)[1].headers[0]["Authorization"]
        second = self._run_main(env)[1].headers[0]["Authorization"]
        self.assertEqual(first, second)
        self.assertIn(first, {"Bearer key-two", "Bearer key-four"})

    def test_garbage_key_names_are_ignored_fail_closed(self) -> None:
        code, stub, _, stderr = self._run_main(
            {
                "NVIDIA_API_KEY_2X": "bad",
                "NVIDIA_API_KEY_02": "bad",
                "NVIDIA_API_KEY_": "bad",
            }
        )
        self.assertEqual(code, 1)
        self.assertEqual(stub.payloads, [])  # модель не вызывалась
        self.assertIn("NVIDIA_API_KEY", stderr)
        for value in ("bad",):
            self.assertNotIn(value, stderr)

    def test_key_values_never_leak_to_output(self) -> None:
        values = {"q1": "secret-q1-value-xyz", "q2": "secret-q2-value-abc"}
        code, _, stdout, stderr = self._run_main(
            {"NVIDIA_API_KEY": values["q1"], "NVIDIA_API_KEY_2": values["q2"]}
        )
        self.assertEqual(code, 0)
        for value in values.values():
            self.assertNotIn(value, stdout)
            self.assertNotIn(value, stderr)


class ContentKeyDedupTest(unittest.TestCase):
    """T123: дедуп по каноническому content-key в дополнение к id."""

    def _run_batch(
        self,
        root: Path,
        lessons: list[dict],
        existing: list[dict] | None = None,
    ) -> tuple[dict, list[dict]]:
        artifact = write_artifact(root)
        draft = root / "draft.json"
        if existing is not None:
            draft.write_text(
                json.dumps({"lessons": existing}), encoding="utf-8"
            )
        stub = NIMStub(json.dumps({"lessons": lessons}))
        original = extractor.post_json
        extractor.post_json = stub
        try:
            report = extractor.extract_lesson(
                run_id=RUN_ID,
                artifact_dir=artifact,
                out_path=draft,
                quarantine_dir=root / "quarantine",
                api_key="test-key",
            )
        finally:
            extractor.post_json = original
        data = json.loads(draft.read_text(encoding="utf-8"))
        return report, data["lessons"]

    def test_content_duplicate_lessons_collapse_to_one(self) -> None:
        first = valid_lesson(id="first-copy")
        second = valid_lesson(id="second-copy")  # то же содержимое, другой id
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            stub = NIMStub(json.dumps({"lessons": [first, second]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in data["lessons"]], ["first-copy"])
            self.assertEqual(report["lesson_count"], 1)
            self.assertEqual(report["duplicates"], 1)

    def test_content_duplicate_of_existing_draft_is_not_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            draft.write_text(
                json.dumps({"lessons": [valid_lesson(id="already-there")]}),
                encoding="utf-8",
            )
            stub = NIMStub(json.dumps({"lessons": [valid_lesson(id="same-content")]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in data["lessons"]], ["already-there"])
            self.assertEqual(report["lesson_count"], 0)
            self.assertEqual(report["duplicates"], 1)

    def test_same_id_updates_existing_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            draft = root / "draft.json"
            draft.write_text(
                json.dumps({"lessons": [valid_lesson(action="старое действие")]}),
                encoding="utf-8",
            )
            stub = NIMStub(json.dumps({"lessons": [valid_lesson(action="новое действие")]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=draft,
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
            finally:
                extractor.post_json = original
            data = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual(len(data["lessons"]), 1)
            self.assertEqual(data["lessons"][0]["action"], "новое действие")
            self.assertEqual(report["duplicates"], 0)

    def test_same_id_update_frees_old_content_key_for_another_new_lesson(self) -> None:
        # Обновление id меняет содержимое: старый content-key больше не занят,
        # поэтому другой новый урок с этим содержимым не отбрасывается как дубль.
        with tempfile.TemporaryDirectory() as tmp:
            report, lessons = self._run_batch(
                Path(tmp),
                # Новый урок со СТАРЫМ содержимым идёт первым: пересчёт
                # владельцев не зависит от порядка в пакете.
                [
                    valid_lesson(id="old-content", action="старое действие"),
                    valid_lesson(id="pages-source-only-deploy", action="новое действие"),
                ],
                existing=[valid_lesson(action="старое действие")],
            )
            by_id = {item["id"]: item for item in lessons}
            self.assertEqual(
                set(by_id), {"pages-source-only-deploy", "old-content"}
            )
            self.assertEqual(by_id["pages-source-only-deploy"]["action"], "новое действие")
            self.assertEqual(by_id["old-content"]["action"], "старое действие")
            self.assertEqual(report["lesson_count"], 2)
            self.assertEqual(report["duplicates"], 0)

    def test_same_id_identical_content_in_batch_collapses_to_last(self) -> None:
        # Один id с одинаковым содержимым: явная политика «последний вариант»,
        # остальные считаются дублями (publish их тоже считает дублями).
        with tempfile.TemporaryDirectory() as tmp:
            report, lessons = self._run_batch(
                Path(tmp),
                [
                    valid_lesson(
                        id="twin-id", created_at="2026-12-08T10:00:00+00:00"
                    ),
                    valid_lesson(
                        id="twin-id", created_at="2026-12-09T10:00:00+00:00"
                    ),
                ],
            )
            self.assertEqual(len(lessons), 1)
            self.assertEqual(lessons[0]["created_at"], "2026-12-09T10:00:00+00:00")
            self.assertEqual(report["lesson_count"], 1)
            self.assertEqual(report["duplicates"], 1)
            self.assertEqual(report["conflicts"], [])

    def test_same_id_different_content_in_batch_is_conflict_not_first_wins(self) -> None:
        # Один id с РАЗНЫМ содержимым: publish считает это конфликтом. Extract
        # не выбирает молча первый/последний вариант: урок не обновляется,
        # id попадает в report["conflicts"].
        with tempfile.TemporaryDirectory() as tmp:
            report, lessons = self._run_batch(
                Path(tmp),
                [
                    valid_lesson(id="twin-id", action="первый вариант"),
                    valid_lesson(id="twin-id", action="второй вариант"),
                ],
                existing=[valid_lesson(id="twin-id", action="старое действие")],
            )
            self.assertEqual(len(lessons), 1)
            self.assertEqual(lessons[0]["action"], "старое действие")
            self.assertEqual(report["lesson_count"], 0)
            self.assertEqual(report["conflicts"], ["twin-id"])

    def test_same_id_conflict_keeps_unrelated_existing_lesson(self) -> None:
        # Конфликт одного id не должен затрагивать остальной draft.
        with tempfile.TemporaryDirectory() as tmp:
            report, lessons = self._run_batch(
                Path(tmp),
                [
                    valid_lesson(id="twin-id", action="первый вариант"),
                    valid_lesson(id="twin-id", action="второй вариант"),
                ],
                existing=[valid_lesson(id="fresh-id", action="свежий урок")],
            )
            self.assertEqual([item["id"] for item in lessons], ["fresh-id"])
            self.assertEqual(report["conflicts"], ["twin-id"])
            self.assertEqual(report["lesson_count"], 0)


class OutcomeConfirmationTest(unittest.TestCase):
    """T123: уроки только из подтверждённого исхода (success + verify ok)."""

    def _run(self, meta: dict) -> tuple[dict | None, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        artifact = write_artifact(root, meta=meta)
        with mock.patch.object(
            extractor,
            "call_nvidia",
            side_effect=AssertionError("model must not be called"),
        ):
            with self.assertRaises(extractor.ExtractError):
                extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=root / "draft.json",
                    quarantine_dir=root / "quarantine",
                    api_key="test-key",
                )
        return None, root / "draft.json"

    def test_verify_failure_blocks_extraction(self) -> None:
        meta = json.loads(json.dumps(META))
        meta["attempts"][1]["verify"] = [
            {"name": "external-verify", "ok": False, "error": "red"}
        ]
        _, draft = self._run(meta)
        self.assertFalse(draft.exists())

    def test_missing_verify_blocks_extraction(self) -> None:
        meta = json.loads(json.dumps(META))
        meta["attempts"][1].pop("verify")
        _, draft = self._run(meta)
        self.assertFalse(draft.exists())


class NvidiaPayloadTest(unittest.TestCase):
    def test_payload_has_model_max_tokens_and_strict_instruction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            facts = extractor.build_facts(artifact, run_id=RUN_ID)
        prompt = extractor.build_prompt(facts)
        stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
        original = extractor.post_json
        extractor.post_json = stub
        try:
            extractor.call_nvidia(prompt, model=extractor.DEFAULT_MODEL, api_key="k")
        finally:
            extractor.post_json = original
        payload = stub.payloads[0]
        self.assertEqual(payload["model"], "nvidia/nemotron-3.5-super-vl-120b-a12b")
        self.assertGreaterEqual(payload["max_tokens"], 8192)
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertIn("СТРОГО JSON", payload["messages"][0]["content"])
        self.assertIn("FACTS", payload["messages"][1]["content"])
        self.assertIn(RUN_ID, payload["messages"][1]["content"])

    def test_facts_only_is_default_and_needs_no_nvidia_key(self) -> None:
        """Без --model ключ не нужен и модель не вызывается."""
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            facts_out = Path(tmp) / "facts.json"
            env = {k: v for k, v in os.environ.items() if k != "NVIDIA_API_KEY"}
            with mock.patch.object(
                extractor, "call_nvidia", side_effect=AssertionError("model must not be called")
            ), mock.patch.dict(os.environ, env, clear=True):
                code = extractor.main(["--artifact-dir", str(artifact), "--facts-out", str(facts_out)])
            self.assertEqual(code, 0)
            facts = json.loads(facts_out.read_text(encoding="utf-8"))
            self.assertEqual(facts["target"], TARGET)
            self.assertEqual(facts["status"], "success")

    def test_model_flag_without_value_uses_default_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
            original = extractor.post_json
            extractor.post_json = stub
            try:
                with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "test-key"}, clear=False):
                    code = extractor.main([
                        "--artifact-dir", str(artifact),
                        "--out", str(Path(tmp) / "draft.json"),
                        "--model",
                    ])
            finally:
                extractor.post_json = original
        self.assertEqual(code, 0)
        self.assertEqual(stub.payloads[0]["model"], extractor.DEFAULT_MODEL)

    def test_model_opt_in_requires_nvidia_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            env = {k: v for k, v in os.environ.items() if k != "NVIDIA_API_KEY"}
            with mock.patch.dict(os.environ, env, clear=True):
                code = extractor.main(["--artifact-dir", str(artifact), "--model"])
        self.assertEqual(code, 1)

    def test_model_opt_in_writes_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            stub = NIMStub(json.dumps({"lessons": [valid_lesson()]}))
            original = extractor.post_json
            extractor.post_json = stub
            out = Path(tmp) / "draft.json"
            try:
                with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "test-key"}, clear=False):
                    code = extractor.main([
                        "--artifact-dir", str(artifact),
                        "--out", str(out),
                        "--model", "nvidia/test-model",
                    ])
            finally:
                extractor.post_json = original
            self.assertEqual(code, 0)
            self.assertEqual(stub.payloads[0]["model"], "nvidia/test-model")
            self.assertTrue(out.exists())


class HardeningTest(unittest.TestCase):
    def test_post_json_redacts_http_error_body_and_url_error_reason(self) -> None:
        secret = "nvapi-abcdefghijklmnopqrstuvwxyz012345"
        http_err = urllib.error.HTTPError(
            "https://example.invalid",
            401,
            "Unauthorized",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(f"bad key {secret} in response".encode("utf-8")),
        )

        class _ErrOpener:
            def __init__(self, err: Exception) -> None:
                self.err = err

            def open(self, req, timeout: int = 0):
                raise self.err

        try:
            with mock.patch.object(extractor, "HTTP_OPENER", _ErrOpener(http_err)):
                with self.assertRaises(extractor.ExtractError) as ctx:
                    extractor.post_json("https://example.invalid", {}, {}, 1)
        finally:
            # HTTPError держит файловый объект ответа: без close() GC выдаёт
            # ResourceWarning в stderr следующего теста (flake полного прогона).
            http_err.close()
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

        url_err = urllib.error.URLError(f"proxy failed with {secret}")
        with mock.patch.object(extractor, "HTTP_OPENER", _ErrOpener(url_err)):
            with self.assertRaises(extractor.ExtractError) as ctx:
                extractor.post_json("https://example.invalid", {}, {}, 1)
        self.assertNotIn(secret, str(ctx.exception))

    def test_work_repo_validation_rejects_invalid_and_allows_valid(self) -> None:
        for valid in ("free-autonomy-harness/fah-work", "org.name/repo_1-2.js"):
            self.assertEqual(extractor._validate_work_repo(valid), valid)

        for invalid in (
            "",
            "noslash",
            "owner/repo/extra",
            "./repo",
            "../repo",
            "owner/.",
            "owner/..",
            "owner/foo..bar",
            "owner/repo?x=1",
            "owner /repo",
        ):
            with self.subTest(work_repo=invalid):
                with self.assertRaises(extractor.ExtractError):
                    extractor._validate_work_repo(invalid)

        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            with mock.patch.object(
                extractor, "GitHub", side_effect=AssertionError("GitHub must not be called")
            ):
                code = extractor.main([
                    "--artifact-dir", str(artifact),
                    "--work-repo", "../evil",
                ])
            self.assertEqual(code, 1)

    def test_non_finite_json_constants_rejected_on_loads(self) -> None:
        for raw in (
            '{"lessons": [{"id": "x", "ttl_days": NaN}]}',
            '{"lessons": [{"id": "x", "ttl_days": Infinity}]}',
            '{"lessons": [{"id": "x", "ttl_days": -Infinity}]}',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(extractor.ExtractError):
                    extractor.parse_lessons(raw)
                with mock.patch.object(
                    extractor, "HTTP_OPENER", FakeHTTPOpener(raw.encode("utf-8"))
                ):
                    with self.assertRaises(extractor.ExtractError):
                        extractor.post_json("https://example.invalid", {}, {}, 1)

        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / "draft.json"
            draft.write_text('{"lessons": [{"id": "x", "ttl_days": NaN}]}', encoding="utf-8")
            with self.assertRaises(extractor.ExtractError):
                extractor._load_existing_draft(draft)

    def test_json_dumps_disallows_nan_and_infinity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bad in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        extractor.quarantine_lesson(
                            {"id": "x", "score": bad}, "err", root / "q"
                        )
                    with self.assertRaises(ValueError):
                        extractor.write_json_atomic(root / "out.json", {"score": bad})


if __name__ == "__main__":
    unittest.main()
