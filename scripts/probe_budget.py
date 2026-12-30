#!/usr/bin/env python3
"""P-H2.6: бюджет probe-прогонов пакета A/B (гейт отчётности, не ядро dispatch).

Вход — тот же каталог артефактов, что у `ab_report`: один подкаталог на
прогон с `meta.json` (+ опционально `memory.json`/`usage*.json`). Пробой
считается ТОЛЬКО прогон экспериментального режима (`derive_mode` из
`ab_report` даёт `playbook`, `retrieved` или `full`); baseline/shadow прогоны
пробами не являются и в бюджет не попадают. Стоимость — сумма
`estimated_cost` из `usage*.json` прогонов (`scripts/usage.aggregate`),
новых источников стоимости скрипт не вводит.

Бюджет — максимум проб на пакет A/B (не на issue):
- `--budget N` — явное значение;
- иначе repo variable `HARNESS_PROBE_BUDGET` в `--repo` (по умолчанию
  fah-core), читается через GH_TOKEN/GITHUB_TOKEN.

Fail-closed: нет ни `--budget`, ни читаемой переменной (нет токена,
переменной нет, она не число) — явная ошибка и exit 2. Скрипт никогда не
подразумевает «бюджет 0» и не «бесконечный бюджет».

Коды выхода: 0 — в бюджете; 1 — превышен (новые пробы не запускать);
2 — ошибка конфигурации/входа (аргументы argparse, каталог, бюджет).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ab_report import derive_mode, load_json  # noqa: E402
from scripts.ab_support import (  # noqa: E402
    GitHub,
    GitHubError,
    HarnessError,
    redact_obj,
    redact_text,
)
from scripts import key_select  # noqa: E402
from scripts.usage import aggregate, number  # noqa: E402

#: Режимы, прогон в которых — проба (экспериментальная часть пакета A/B).
#: full = playbook+lessons в одном prompt (обе memory-секции).
EXPERIMENT_MODES = ("playbook", "retrieved", "full")

#: Repo variable с бюджетом проб (число probe-прогонов на пакет).
BUDGET_VARIABLE = "HARNESS_PROBE_BUDGET"

#: Где по умолчанию лежит переменная (repo variables живут в core).
DEFAULT_REPO = key_select.canonical_repo("core")

#: Допустимый формат GitHub-репозитория `owner/repo` (без path traversal `..`).
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


class BudgetError(Exception):
    """Конфигурационная ошибка бюджета: fail-closed, exit 2."""


def validate_repo(repo: str) -> str:
    """Проверить формат `owner/repo` и отсутствие `..` (fail-closed)."""
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or ".." in repo:
        raise BudgetError(
            f"invalid --repo {repo!r}: expected 'owner/repo' matching "
            f"{REPO_RE.pattern} without '..'"
        )
    return repo


def parse_budget(raw: str, source: str) -> int:
    value = str(raw).strip()
    try:
        budget = int(value)
    except ValueError:
        raise BudgetError(
            f"budget from {source} is not an integer: {raw!r}"
        ) from None
    if budget < 0:
        raise BudgetError(f"budget from {source} is negative: {raw!r}")
    return budget


def budget_from_variable(repo: str, token: str | None = None) -> tuple[int, str]:
    """Бюджет из repo variable; любая неудача — BudgetError (fail-closed)."""
    repo = validate_repo(repo)
    gh = GitHub(token)
    if not gh.token:
        raise BudgetError(
            f"no budget: --budget is not given and GH_TOKEN/GITHUB_TOKEN is not "
            f"set, so repo variable {BUDGET_VARIABLE} in {repo} cannot be read "
            "(fail-closed: refusing to assume 0 or infinity)"
        )
    source = f"variable {BUDGET_VARIABLE} in {repo}"
    try:
        value = gh.get_variable(repo, BUDGET_VARIABLE)
    except (GitHubError, HarnessError) as exc:
        # GitHubError — HTTP-ответ (4xx/5xx), HarnessError — сеть/битый JSON/
        # неожиданный ответ: всё это ошибки конфигурации, не «over budget».
        raise BudgetError(
            f"configuration error: cannot read {source}: {exc}"
        ) from exc
    if value is None:
        raise BudgetError(
            f"{source} is not set: set the variable (UI или "
            f"`gh api -X PATCH /repos/{repo}/actions/variables/"
            f"{BUDGET_VARIABLE}`) or pass --budget"
        )
    return parse_budget(value, source), source


def scan_runs(artifact_dir: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Разобрать подкаталоги прогонов: список проб + счётчики для отчёта."""
    probes: list[dict[str, Any]] = []
    stats = {"runs": 0, "runs_without_meta": 0, "non_probe_runs": 0}
    for run_dir in sorted(
        p for p in artifact_dir.iterdir()
        if p.is_dir() and not p.is_symlink()
    ):
        if not load_json(run_dir / "meta.json"):
            stats["runs_without_meta"] += 1
            continue
        stats["runs"] += 1
        mode = derive_mode(load_json(run_dir / "memory.json"))
        if mode not in EXPERIMENT_MODES:
            stats["non_probe_runs"] += 1
            continue
        total_cost = aggregate(run_dir)["totals"]["estimated_cost_usd"]
        if total_cost is None:
            raise BudgetError(
                f"cost overflow or unknown total cost in run {run_dir.name!r}"
            )
        probes.append(
            {
                "run": run_dir.name,
                "mode": mode,
                "cost_usd": round(total_cost, 4),
            }
        )
    return probes, stats


def build_report(artifact_dir: Path) -> dict[str, Any]:
    probes, stats = scan_runs(artifact_dir)
    # Сумма конечных стоимостей прогонов может переполнить float
    # (1e308 + 1e308 = inf): литерал Infinity в --report — не JSON по RFC 8259
    # (json.dumps с allow_nan=False откажет). Арифметика fsum+isfinite — как в
    # ab_report.finite_cost_total/ab_benchmark._mode_metrics; здесь fail-closed,
    # как scan_runs выше: ошибка данных (2), а не отчёт с бесконечной стоимостью.
    try:
        total_cost = math.fsum(number(p["cost_usd"]) for p in probes)
    except OverflowError as exc:
        raise BudgetError(
            f"probe cost sum overflowed float range ({exc})"
        ) from exc
    if not math.isfinite(total_cost):
        raise BudgetError(
            f"probe cost sum overflowed float range ({total_cost!r})"
        )
    total_cost = round(total_cost, 4)
    report = {
        "probe_modes": list(EXPERIMENT_MODES),
        "stats": stats,
        "probes": probes,
        "probe_count": len(probes),
        "probe_cost_usd": total_cost,
    }
    return redact_obj(report)


def render_markdown(report: dict[str, Any]) -> str:
    report = redact_obj(report)
    stats = report["stats"]
    lines = [
        "# Бюджет probe-прогонов (пакет A/B)",
        "",
        f"Проба — прогон экспериментального режима "
        f"({', '.join(report['probe_modes'])}); baseline/shadow в бюджет не входят.",
        "",
        "| прогон | режим | cost, $ |",
        "|---|---|---|",
    ]
    for probe in report["probes"]:
        lines.append(f"| {probe['run']} | {probe['mode']} | {probe['cost_usd']} |")
    if not report["probes"]:
        lines.append("| — | — | — |")
    lines += [
        "",
        f"проб: {report['probe_count']}, стоимость: "
        f"${number(report['probe_cost_usd']):.4f}, "
        f"бюджет: {report['budget']}, остаток: {report['remaining']}",
        f"прогонов всего: {stats['runs']} (без meta.json: "
        f"{stats['runs_without_meta']}, не-проб: {stats['non_probe_runs']})",
        f"источник бюджета: {report['budget_source']}",
    ]
    if report["over_budget"]:
        lines += [
            "",
            "БЮДЖЕТ ПРЕВЫШЕН: новые пробы не запускать — разобрать пакет "
            "с оператором и зафиксировать вывод в плане.",
        ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", required=True, type=Path,
                        help="каталог: подкаталог на прогон с meta.json/memory.json")
    parser.add_argument("--budget", default=None,
                        help="максимум проб на пакет; иначе читается переменная "
                             f"{BUDGET_VARIABLE}")
    parser.add_argument("--repo", default=DEFAULT_REPO,
                        help="repo для чтения переменной " + BUDGET_VARIABLE)
    parser.add_argument("--report", type=Path, default=None,
                        help="куда записать JSON-отчёт")
    args = parser.parse_args(argv)

    if not args.artifacts.is_dir():
        print(f"error: {redact_text(args.artifacts)} is not a directory",
              file=sys.stderr)
        return 2
    try:
        validate_repo(args.repo)
        if args.budget is not None:
            budget, source = parse_budget(args.budget, "--budget"), "--budget"
        else:
            budget, source = budget_from_variable(args.repo)
    except BudgetError as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        return 2

    try:
        report = build_report(args.artifacts)
    except (BudgetError, OSError, HarnessError, ValueError) as exc:
        # Ошибка чтения артефактов/окружения — fail-closed (2), не «over budget».
        print(f"error: cannot read artifacts in {redact_text(args.artifacts)}: "
              f"{redact_text(exc)}", file=sys.stderr)
        return 2
    report["budget"] = budget
    report["budget_source"] = source
    report["remaining"] = budget - report["probe_count"]
    report["over_budget"] = report["remaining"] < 0
    report = redact_obj(report)

    if args.report:
        try:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(
                json.dumps(report, indent=2, ensure_ascii=False,
                           allow_nan=False) + "\n",
                encoding="utf-8",
            )
        except (OSError, ValueError) as exc:
            # OSError — сбой записи; ValueError — json.dumps(allow_nan=False)
            # на не-конечной метрике (inf/nan не JSON по RFC 8259). Оба случая
            # — exit 2 без traceback, как и обещает контракт скрипта.
            print(f"error: cannot write report (strict JSON) "
                  f"{redact_text(args.report)}: {redact_text(exc)}",
                  file=sys.stderr)
            return 2
    print(render_markdown(report), end="")
    return 1 if report["over_budget"] else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BudgetError as exc:
        print(f"error: {redact_text(exc)}", file=sys.stderr)
        raise SystemExit(2)
    except Exception as exc:  # noqa: BLE001 — fail-closed: crash ≠ «over budget» (1)
        import traceback

        print(redact_text(traceback.format_exc()), file=sys.stderr, end="")
        print(f"error: unexpected failure ({type(exc).__name__}): "
              f"{redact_text(exc)}", file=sys.stderr)
        raise SystemExit(2)
