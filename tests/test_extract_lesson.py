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
import shutil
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

    def __call__(self, url, payload, headers, timeout):
        self.payloads.append(payload)
        return {"choices": [{"message": {"content": self.content}}]}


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
        self.assertEqual(payload["model"], "minimaxai/minimax-m3.1-flash")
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


class PostJsonErrorsTest(unittest.TestCase):
    """post_json: транспортные и JSON-ошибки → ExtractError, успех → dict."""

    class _Response(io.BytesIO):
        def __init__(self, payload: bytes, read_sizes: list[int]) -> None:
            super().__init__(payload)
            self.read_sizes = read_sizes

        def read(self, size=-1):
            self.read_sizes.append(size)
            return super().read(size)

    class _Opener:
        def __init__(self, payload: bytes = b"", error: Exception | None = None) -> None:
            self.payload = payload
            self.error = error
            self.read_sizes: list[int] = []
            self.requests = []

        def open(self, request, timeout=None):
            self.requests.append((request, timeout))
            if self.error is not None:
                raise self.error
            return PostJsonErrorsTest._Response(self.payload, self.read_sizes)

    def _call(self, opener):
        with mock.patch.object(extractor, "HTTP_OPENER", opener):
            return extractor.post_json(
                "https://nim.invalid/v1", {"a": 1}, {"X-Test": "y"}, timeout=5
            )

    def test_success_returns_dict_and_limits_read(self) -> None:
        opener = self._Opener(payload=b'{"choices": []}')
        self.assertEqual(self._call(opener), {"choices": []})
        self.assertEqual(opener.read_sizes, [4_000_000])
        request, timeout = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(timeout, 5)
        self.assertEqual(request.get_header("X-test"), "y")
        self.assertEqual(json.loads(request.data), {"a": 1})

    def test_http_error_becomes_extract_error(self) -> None:
        error = urllib.error.HTTPError(
            "https://nim.invalid/v1", 500, "Server Error", {}, io.BytesIO(b"boom")
        )
        with self.assertRaisesRegex(extractor.ExtractError, "NVIDIA API 500: boom"):
            self._call(self._Opener(error=error))

    def test_url_error_becomes_extract_error(self) -> None:
        error = urllib.error.URLError(OSError("dns down"))
        with self.assertRaisesRegex(extractor.ExtractError, "unavailable"):
            self._call(self._Opener(error=error))

    def test_invalid_json_becomes_extract_error(self) -> None:
        with self.assertRaisesRegex(extractor.ExtractError, "invalid JSON"):
            self._call(self._Opener(payload=b"{nope"))

    def test_non_object_payload_becomes_extract_error(self) -> None:
        with self.assertRaisesRegex(extractor.ExtractError, "non-object"):
            self._call(self._Opener(payload=b"[1, 2]"))


class CallNvidiaGapsTest(unittest.TestCase):
    def test_empty_key_is_rejected_before_network(self) -> None:
        with mock.patch.object(
            extractor, "post_json", side_effect=AssertionError("network must not happen")
        ):
            with self.assertRaisesRegex(extractor.ExtractError, "NVIDIA_API_KEY"):
                extractor.call_nvidia("p", model="m", api_key="")

    def test_url_headers_payload_and_timeout(self) -> None:
        calls = []

        def fake_post(url, payload, headers, timeout):
            calls.append((url, payload, headers, timeout))
            return {"choices": [{"message": {"content": " answer "}}]}

        with mock.patch.object(extractor, "post_json", fake_post):
            self.assertEqual(
                extractor.call_nvidia("prompt", model="m1", api_key="k1", timeout=7),
                "answer",
            )
        url, payload, headers, timeout = calls[0]
        self.assertEqual(url, extractor.NVIDIA_URL)
        self.assertEqual(timeout, 7)
        self.assertEqual(headers["Authorization"], "Bearer k1")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Accept"], "application/json")
        self.assertTrue(headers["User-Agent"])
        self.assertEqual(payload["model"], "m1")
        self.assertEqual(payload["max_tokens"], extractor.MAX_TOKENS)
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "prompt"})

    def test_malformed_choices_raise_extract_error(self) -> None:
        for data in (
            {"choices": [None]},
            {"choices": [{}]},
            {"choices": [{"message": None}]},
            {"choices": [{"message": {"content": "   "}}]},
        ):
            with self.subTest(data=data), mock.patch.object(
                extractor, "post_json", return_value=data
            ):
                with self.assertRaises(extractor.ExtractError):
                    extractor.call_nvidia("p", model="m", api_key="k")

    @unittest.expectedFailure
    def test_empty_or_missing_choices_is_extract_error(self) -> None:
        """БАГ: choices == [] (или поля нет) → IndexError вместо ExtractError."""
        for data in ({}, {"choices": []}):
            with self.subTest(data=data), mock.patch.object(
                extractor, "post_json", return_value=data
            ):
                with self.assertRaises(extractor.ExtractError):
                    extractor.call_nvidia("p", model="m", api_key="k")


class ParseLessonsGapsTest(unittest.TestCase):
    def test_scalar_and_non_object_items_rejected(self) -> None:
        for raw in ("42", '"text"', "true", "null", '{"lessons": [1]}', "[null]"):
            with self.subTest(raw=raw), self.assertRaises(extractor.ExtractError):
                extractor.parse_lessons(raw)

    def test_bare_list_of_objects_is_accepted(self) -> None:
        self.assertEqual(
            extractor.parse_lessons('[{"id": "x"}]'), [{"id": "x"}]
        )


class LoadFactsRequiresInputTest(unittest.TestCase):
    def test_missing_run_and_artifact_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(extractor.ExtractError):
                extractor._load_facts(
                    run_id=None,
                    artifact_dir=None,
                    work_repo="o/r",
                    facts_out=None,
                    github=None,
                )
            with self.assertRaises(extractor.ExtractError):
                extractor.collect_facts(facts_out=Path(tmp) / "facts.json")

    def test_run_id_without_gh_token_uses_empty_token_and_fails_closed(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            extractor, "GitHub"
        ) as gh_cls:
            gh_cls.return_value.get_workflow_run.side_effect = extractor.HarnessError(
                "no access"
            )
            with self.assertRaisesRegex(extractor.ExtractError, "GitHub API error"):
                extractor._load_facts(
                    run_id="42",
                    artifact_dir=None,
                    work_repo="o/r",
                    facts_out=None,
                    github=None,
                )
        gh_cls.assert_called_once_with("")


class GithubErrorToExtractErrorTest(unittest.TestCase):
    def test_run_lookup_harness_error_becomes_extract_error(self) -> None:
        gh = FakeGitHub(Path("/nonexistent"))
        gh.get_workflow_run = mock.Mock(
            side_effect=extractor.HarnessError("api down")
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(extractor.ExtractError, "GitHub API error"):
                extractor.collect_facts(
                    run_id=RUN_ID, facts_out=Path(tmp) / "facts.json", github=gh
                )

    def test_artifact_download_error_cleans_tempdir(self) -> None:
        created = []

        class FakeTemporaryDirectory:
            def __init__(self, *args, **kwargs):
                self.name = tempfile.mkdtemp(prefix="fake-lesson-")
                self.cleaned = False
                created.append(self)

            def cleanup(self):
                self.cleaned = True
                shutil.rmtree(self.name, ignore_errors=True)

        gh = FakeGitHub(Path("/nonexistent"))
        gh.get_workflow_run = mock.Mock(
            return_value={"name": "agent x", "conclusion": "success"}
        )
        gh.download_artifact_named = mock.Mock(
            side_effect=extractor.HarnessError("bad zip")
        )
        with mock.patch.object(
            extractor.tempfile, "TemporaryDirectory", FakeTemporaryDirectory
        ):
            with self.assertRaisesRegex(extractor.ExtractError, "cannot download artifact"):
                extractor.collect_facts(run_id=RUN_ID, github=gh)
        self.assertTrue(created[0].cleaned)


class BuildFactsGapsTest(unittest.TestCase):
    def test_meta_invalid_json_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "harness-output"
            artifact.mkdir()
            (artifact / "meta.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(extractor.ExtractError):
                extractor.build_facts(artifact)

    def test_meta_non_object_is_extract_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp), meta=["not", "a", "dict"])
            with self.assertRaisesRegex(extractor.ExtractError, "must be an object"):
                extractor.build_facts(artifact)

    def test_usage_rows_skip_broken_and_non_dict_and_redact(self) -> None:
        secret = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "usage-broken.json").write_text("{nope", encoding="utf-8")
            (artifact / "usage-list.json").write_text("[1, 2]", encoding="utf-8")
            (artifact / "usage-secret.json").write_text(
                json.dumps({"model": "m", "failure": f"auth {secret}"}),
                encoding="utf-8",
            )
            facts = extractor.build_facts(artifact)
        rows = {row["file"]: row for row in facts["usage"]}
        self.assertNotIn("usage-broken.json", rows)
        self.assertNotIn("usage-list.json", rows)
        self.assertNotIn(secret, rows["usage-secret.json"]["failure"])

    def test_usage_rows_are_capped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            for i in range(extractor.MAX_USAGE_ROWS + 5):
                (artifact / f"usage-cap-{i:02d}.json").write_text(
                    json.dumps({"api_calls": i}), encoding="utf-8"
                )
            facts = extractor.build_facts(artifact)
        self.assertEqual(len(facts["usage"]), extractor.MAX_USAGE_ROWS)

    def test_summary_falls_back_to_state_and_truncates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "route-minimax-answer.md").write_text("   ", encoding="utf-8")
            long_summary = "summary " * 1000
            (artifact / "harness-state.json").write_text(
                json.dumps({"summary": long_summary}), encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
        self.assertTrue(facts["final_summary"].startswith("summary"))
        self.assertEqual(len(facts["final_summary"]), extractor.MAX_SUMMARY_CHARS + 1)
        self.assertTrue(facts["final_summary"].endswith("…"))

    def test_answer_file_wins_over_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            (artifact / "harness-state.json").write_text(
                json.dumps({"summary": "state summary"}), encoding="utf-8"
            )
            facts = extractor.build_facts(artifact)
        self.assertIn(ANSWER[:20], facts["final_summary"])


class WallSecondsTest(unittest.TestCase):
    def test_run_dates_take_precedence(self) -> None:
        run = {
            "run_started_at": "2026-12-08T09:00:00Z",
            "updated_at": "2026-12-08T10:05:30Z",
        }
        self.assertEqual(extractor._wall_seconds(run, [{"duration_s": 1.0}]), 3930.0)

    def test_invalid_run_dates_fall_back_to_attempts(self) -> None:
        run = {"run_started_at": "bad", "updated_at": "2026-12-08T10:05:30Z"}
        self.assertEqual(
            extractor._wall_seconds(run, [{"duration_s": 1.5}, {"duration_s": 2}]),
            3.5,
        )

    def test_missing_run_or_durations(self) -> None:
        self.assertEqual(extractor._wall_seconds(None, [{"duration_s": 2.5}]), 2.5)
        self.assertIsNone(extractor._wall_seconds(None, [{"duration_s": "n/a"}, {}]))
        self.assertIsNone(extractor._wall_seconds({}, []))

    @unittest.expectedFailure
    def test_mixed_naive_and_aware_dates_fall_back(self) -> None:
        """БАГ: naive started + aware updated → TypeError (ловится только ValueError)."""
        run = {
            "run_started_at": "2026-12-08T09:00:00",
            "updated_at": "2026-12-08T10:05:30Z",
        }
        self.assertEqual(extractor._wall_seconds(run, [{"duration_s": 5.0}]), 5.0)


class VerifyRowsGapsTest(unittest.TestCase):
    def test_bad_attempts_and_checks_are_skipped_and_error_truncated(self) -> None:
        secret = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
        meta = json.loads(json.dumps(META))
        meta["attempts"] = [
            {"verify": "not-a-list"},
            {"verify": [None, "x", {
                "name": "t",
                "ok": False,
                "duration_s": 1,
                "error": secret + " " + "e" * 400,
            }]},
        ]
        rows = extractor._verify_rows(meta)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "t")
        self.assertFalse(rows[0]["ok"])
        self.assertEqual(rows[0]["duration_s"], 1)
        self.assertNotIn(secret, rows[0]["error"])
        self.assertEqual(len(rows[0]["error"]), extractor.MAX_ERROR_CHARS + 1)
        self.assertTrue(rows[0]["error"].endswith("…"))

    def test_rows_without_error_have_none(self) -> None:
        meta = {"attempts": [{"verify": [{"name": "ok", "ok": True}]}]}
        self.assertEqual(
            extractor._verify_rows(meta),
            [{"name": "ok", "ok": True, "duration_s": None, "error": None}],
        )


class CoerceIntsTest(unittest.TestCase):
    def test_string_ints_are_coerced(self) -> None:
        out = extractor._coerce_ints(
            {
                "source_issue": "13",
                "ttl_days": " 180 ",
                "outcomes": {"successes": "2", "failures": "0"},
            }
        )
        self.assertEqual(out["source_issue"], 13)
        self.assertEqual(out["ttl_days"], 180)
        self.assertEqual(out["outcomes"], {"successes": 2, "failures": 0})

    def test_negative_string_is_coerced(self) -> None:
        self.assertEqual(extractor._coerce_ints({"ttl_days": "-5"})["ttl_days"], -5)

    def test_non_numeric_and_bool_are_left_unchanged(self) -> None:
        out = extractor._coerce_ints(
            {"source_issue": "13x", "ttl_days": True, "outcomes": {"successes": "many"}}
        )
        self.assertEqual(out["source_issue"], "13x")
        self.assertIs(out["ttl_days"], True)
        self.assertEqual(out["outcomes"], {"successes": "many"})

    def test_input_is_not_mutated(self) -> None:
        raw = {"source_issue": "1", "outcomes": {"successes": "1"}}
        extractor._coerce_ints(raw)
        self.assertEqual(raw, {"source_issue": "1", "outcomes": {"successes": "1"}})


class ValidationGapsTest(unittest.TestCase):
    def test_created_at_overflow_is_reported_not_raised(self) -> None:
        lesson_obj, error = extractor.validate_lesson(
            valid_lesson(created_at="0001-01-01T00:00:00+23:59")
        )
        self.assertIsNone(lesson_obj)
        self.assertIn("created_at", error or "")

    def test_source_issue_absent_is_allowed(self) -> None:
        raw = valid_lesson()
        raw.pop("source_issue")
        lesson_obj, error = extractor.validate_lesson(
            raw, run_id=RUN_ID, issue=None, target=TARGET
        )
        self.assertIsNone(error)
        self.assertIsNotNone(lesson_obj)
        # issue задан, но в уроке поля нет: сверять нечего.
        lesson_obj, error = extractor.validate_lesson(
            raw, run_id=RUN_ID, issue=ISSUE, target=TARGET
        )
        self.assertIsNone(error)
        self.assertIsNotNone(lesson_obj)


class QuarantineGapsTest(unittest.TestCase):
    def test_collision_gets_suffix_and_name_is_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "q"
            first = extractor.quarantine_lesson(
                {"id": "bad/id with spaces"}, "err one", directory
            )
            second = extractor.quarantine_lesson(
                {"id": "bad/id with spaces"}, "err two", directory
            )
            self.assertEqual(Path(first).name, "bad_id_with_spaces.json")
            self.assertEqual(Path(second).name, "bad_id_with_spaces-1.json")
            payload = json.loads(Path(second).read_text(encoding="utf-8"))
            self.assertEqual(payload["error"], "err two")

    def test_non_dict_and_empty_id_fall_back_to_unnamed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "q"
            first = extractor.quarantine_lesson([], "err", directory)  # type: ignore[arg-type]
            second = extractor.quarantine_lesson({"id": ""}, "err", directory)
            self.assertEqual(Path(first).name, "unnamed.json")
            self.assertEqual(Path(second).name, "unnamed-1.json")

    def test_content_is_sanitized_but_structure_preserved(self) -> None:
        secret = "nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"
        with tempfile.TemporaryDirectory() as tmp:
            path = extractor.quarantine_lesson(
                {
                    "id": "leaky",
                    "action": f"see https://x.invalid and {secret}",
                    "outcomes": {"successes": 1},
                },
                "bad https://e.invalid",
                Path(tmp) / "q",
            )
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        blob = json.dumps(payload)
        self.assertNotIn("https://", blob)
        self.assertIn("[url-redacted]", payload["lesson"]["action"])
        self.assertNotIn(secret, blob)
        self.assertEqual(payload["lesson"]["outcomes"], {"successes": 1})


class LessonCapTest(unittest.TestCase):
    def test_only_max_lessons_are_processed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = write_artifact(root)
            lessons = [
                valid_lesson(id=f"cap-lesson-{i}")
                for i in range(extractor.MAX_LESSONS + 1)
            ]
            stub = NIMStub(json.dumps({"lessons": lessons}))
            with mock.patch.object(extractor, "post_json", stub):
                report = extractor.extract_lesson(
                    run_id=RUN_ID,
                    artifact_dir=artifact,
                    out_path=root / "draft.json",
                    quarantine_dir=root / "q",
                    api_key="k",
                )
            self.assertEqual(report["lesson_count"], extractor.MAX_LESSONS)
            draft = json.loads((root / "draft.json").read_text(encoding="utf-8"))
            self.assertEqual(len(draft["lessons"]), extractor.MAX_LESSONS)


class MainGapsTest(unittest.TestCase):
    def test_whitespace_model_is_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(
                io.StringIO()
            ):
                extractor.main(["--artifact-dir", str(artifact), "--model", "   "])
            self.assertEqual(ctx.exception.code, 2)

    def test_facts_only_default_output_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = write_artifact(Path(tmp))
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(
                    extractor,
                    "call_nvidia",
                    side_effect=AssertionError("model must not be called"),
                ), contextlib.redirect_stdout(io.StringIO()):
                    code = extractor.main(["--artifact-dir", str(artifact)])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "facts.json").exists())


if __name__ == "__main__":
    unittest.main()
