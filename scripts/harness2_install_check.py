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


def main() -> int:
    adapter = None
    try:
        # Imported here, after the lab venv is activated and the pinned
        # upstream checkout is installed (`pip install -e '.[render]'`).
        from harness2.cli._common import make_adapter
        from harness2.preflight import check

        adapter = make_adapter("jb", None, "oc")
        if adapter is None:
            raise RuntimeError("make_adapter('jb', None, 'oc') returned None")
        errors = check(adapter, judge=False)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        errors = [str(exc) or type(exc).__name__]
    for error in errors:
        print(f"FAIL: {error}")
    if errors:
        print(f"Setup incomplete: {len(errors)} issue(s). See docs/BENCHMARKS.md.")
        return 1
    print(
        f"Ready (install-only, judge not checked): {adapter.spec.name}/oc; "
        f"{len(adapter.tasks())} tasks. No model access; judge credentials "
        "are not required for mode=check."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
