#!/usr/bin/env python3
"""Install-only Harness² JobBench preflight for `harness2_lab.sh check`.

Upstream `harness2-check --bench jb` hardcodes judge-aware preflight
(`harness2.cli.check` calls `check(adapter, judge=True)` on the pinned
upstream commit): for a non-Gemini JobBench judge it requires
`HARNESS2_JUDGE_BASE_URL` and `HARNESS2_JUDGE_API_KEY`. That is the right
gate for `mode=run`, but `mode=check` must verify only the installation
(runners, tasks, substrate, dependency pins/patches and venvs) and pass
without any judge credentials or model calls.

So this helper calls the same pinned upstream preflight with
`judge=False`. Judge-specific demands (judge model, JobBench judge venv
imports and judge endpoint/key) are skipped here and remain enforced for
`mode=run` by `harness2_lab.sh` plus upstream `harness2-check`.
"""
from __future__ import annotations

import sys


def _safe_text(text: str) -> str:
    """Текст, безопасный для печати: lone surrogates → \\udXXX escape."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def main() -> int:
    adapter = None
    ready = ""
    try:
        # Imported here, after the lab venv is activated and the pinned
        # upstream checkout is installed (`pip install -e '.[render]'`).
        from harness2.cli._common import make_adapter
        from harness2.preflight import check

        adapter = make_adapter("jb", None, "oc")
        if adapter is None:
            raise RuntimeError("make_adapter('jb', None, 'oc') returned None")
        # check() обязан вернуть список строк; всё остальное (None, строка,
        # словарь) не должно ни падать на итерации, ни выглядеть успехом.
        preflight_errors = check(adapter, judge=False)
        if not isinstance(preflight_errors, list):
            raise RuntimeError(
                f"preflight returned {type(preflight_errors).__name__}, expected list"
            )
        errors = [str(error) for error in preflight_errors]
        if not errors:
            ready = (
                f"Ready (install-only, judge not checked): {adapter.spec.name}/oc; "
                f"{len(adapter.tasks())} tasks. No model access; judge credentials "
                "are not required for mode=check."
            )
    except Exception as exc:  # noqa: BLE001 - preflight обязан fail-closed, не трейсбеком
        # Битый манифест/установка может бросить KeyError, TypeError,
        # AttributeError и т.п.: любой сбой установки = FAIL-строка и rc 1,
        # KeyboardInterrupt/SystemExit по-прежнему пробрасываются.
        errors = [str(exc) or type(exc).__name__]
    for error in errors:
        print(_safe_text(f"FAIL: {error}"))
    if errors:
        print(f"Setup incomplete: {len(errors)} issue(s). See docs/BENCHMARKS.md.")
        return 1
    print(_safe_text(ready))
    return 0


if __name__ == "__main__":
    sys.exit(main())
