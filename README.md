# fah-shell

Python/bash-оболочка рекурсии и анализа вокруг Free Autonomy Harness. Это не
веб-приложение и не копия `fah-core`: dispatch, publish, guard и очередь задач
остаются в core. Задачи и надзор — в `harness-core` (`target:fah-shell`).

## Сейчас в репозитории

- `scripts/harness2_lab.sh` — воспроизводимый Harness² JobBench lab;
- `scripts/harness2_install_check.py` — install-only preflight для `check`
  (тот же pinned upstream preflight с `judge=False`, без judge credentials);
- `scripts/harness2_report.py` — machine-readable отчёт с redaction секретов;
- `scripts/ab_report.py` — агрегаты по режимам памяти, парные сравнения и
  baseline-проверки;
- `scripts/probe_budget.py` — подсчёт экспериментальных probe-прогонов и их
  стоимости;
- `.github/workflows/harness2-lab.yml` — ручной setup/check/demo/run
  (offline/seed inputs; model secret только у run);
- `tests/` — offline unit tests и проверки durable-путей/workflow.

Следующий аддитивный этап #231: MetaEvo/publishing-memory. Удаление
соответствующего кода из core выполняется отдельными PR только после merge и
успешного smoke в `fah-shell`.

## Проверки без модельных вызовов

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
bash -n scripts/harness2_lab.sh
bash scripts/harness2_lab.sh path
```

`setup` и `check` работают с pinned upstream
`google-research/harness2@6868817518876de8fd170c6a8354daca273b6191` и не вызывают
модель. В workflow model secret передаётся только отдельному step `mode=run`;
setup/check выполняются без credentials. Upstream `harness2-check --bench jb`
всегда проверяет судью (`judge=True`) и для не-Gemini судьи требует ключ,
поэтому `check` запускает тот же pinned preflight с `judge=False`
(`scripts/harness2_install_check.py`): runners/tasks/pins/patches/venv
проверяются без judge credentials.

Source/venv/dependencies живут в durable `.harness-state/harness2-lab/upstream`.
Результаты — отдельно в `.harness-state/harness2-lab/runs/<run-id>/**`: CI cache
не содержит результатов, а исторические runs не удаляются.

```bash
bash scripts/harness2_lab.sh setup
bash scripts/harness2_lab.sh check
```

## Модельный run

`run` требует `NVIDIA_API_KEY`, использует k=1, один домен и строго integer
`max_tasks` в диапазоне 1..3. Для не-Gemini `HARNESS2_JUDGE_MODEL` также нужны
`HARNESS2_JUDGE_BASE_URL` (по умолчанию lab подставляет NVIDIA endpoint) и ключ
судьи (`HARNESS2_JUDGE_API_KEY` либо fallback на `NVIDIA_API_KEY`); без них run
завершается до модельных вызовов, а полный judge-aware `harness2-check`
сохраняется только в этом режиме. В GitHub Actions нужен явный
`confirm=run-harness2`. Для bootstrap и CI этот режим не запускается и не нужен.

```bash
HARNESS2_RUN_ID=local-example \
HARNESS2_DOMAIN=bookkeeping_accounting_and_auditing_clerks \
HARNESS2_MAX_TASKS=1 \
bash scripts/harness2_lab.sh run
```

`HARNESS2_RUN_ID` — безопасный плоский идентификатор (только буквы, цифры,
`.`, `_`, `-`); локально генерируется уникальный id автоматически. Каждый run
использует отдельный runs root, поэтому report сканирует только текущий run и
не может выдать старый cached score за текущий результат.

Машинный результат текущего run:

```text
.harness-state/harness2-lab/runs/<run-id>/jb/sanitized/harness2-report.json
```

Raw stdout solver/judge никогда не печатается в workflow log: вывод сначала
перенаправляется в приватный временный каталог, затем `solver.log`, `judge.log`,
`report.txt` и JSON санитизируются. При ошибке sanitization шаг закрывается
fail-closed, а artifact содержит только явно sanitized-файлы.

`status=success` требует нулевой exit code solver, judge и upstream report и
хотя бы один graded row текущего run. Любой nonzero exit code запрещает success
независимо от старых результатов.

## Offline, seed, demo и манифест (M1)

`HARNESS2_OFFLINE` принимает строго `0|1` (иначе rc 2). В режиме `1` запрещены
`git clone/fetch`, `pip install`, `npm`, `uv` и `harness2-setup`: скрипт только
проверяет готовый снапшот (`$UPSTREAM_DIR/.git`, pinned commit,
`checkout --detach`, `.venv/bin/python`, `import harness2`, для
setup/check/run ещё install-check). Холодный или неполный снапшот → rc 5 с
рецептом прогрева; `setup` в offline работает как verify-only.

`HARNESS2_SEED=<int>` передаётся одинаково в `harness2`, `harness2-judge` и
`harness2-report` (`--seed`); без переменной seed не передаётся.
`HARNESS2_EXPECTED_DATASET_REVISION` (mode=run) сверяется с revision из
`dependencies/job-bench-eval/dataset/main/.harness2-download.json` до любых
модельных вызовов; несовпадение → rc 6.

`mode=demo` запускает `harness2-demo --output <run>/demo --k 2` без JobBench
setup и без model secret; `demo.log`/`demo.json` публикуются только
sanitized, rc ≠ 0 при `failed > 0`.

```bash
HARNESS2_OFFLINE=1 bash scripts/harness2_lab.sh setup
HARNESS2_SEED=7 HARNESS2_OFFLINE=1 bash scripts/harness2_lab.sh run
bash scripts/harness2_lab.sh demo
```

Каждый run пишет metadata-only `runs/<run-id>/lab-manifest.json`: schema,
run_id, bench, domain, max_tasks, seed, k, mode, offline, upstream_commit,
dataset_revision, solver/improver/judge_model, judge_base_url_host, lab_dir —
без ключей и полных URL. `harness2_report.py` выдаёт schema v2 с секциями
`lab` и `tasks` (per-task rows); сохранённые v1-отчёты читаются через
`--read FILE` и нормализуются без потери полей.

## A/B-анализ

Standalone-инструменты анализируют уже собранные A/B-прогоны. Это только чтение
и отчётность: пакетные запуски, dispatch и очередь в `fah-shell` не переносятся.
Сами A/B-инструменты используют Python 3.11+ и стандартную библиотеку;
`requirements.txt` нужен только полному repo test suite.

### Формат артефактов

Каталог `--artifacts` содержит по одному подкаталогу на прогон:

```text
artifacts/
  pair1-baseline/
    meta.json       # status, route, model, attempts, issue_body
    memory.json     # enabled, shadow, playbook, lesson_ids, filtered
    usage.json      # api_calls, input_tokens, output_tokens, estimated_cost
    prompt.txt      # опционально; нужен для baseline prompt-проверки
```

Допустимы также `usage*.json` во вложенных каталогах: стоимость и токены
суммируются по всем таким файлам.

### Отчёт A/B

```bash
python3 scripts/ab_report.py \
  --artifacts /path/to/artifacts \
  --pairs /path/to/pairs.json \
  --outcomes /path/to/outcomes.json \
  --report /path/to/ab-report.json \
  --markdown /path/to/ab-report.md
```

`--pairs` — JSON-объект `run -> pair_id`. Если файл не передан, пары
определяются fallback-конвенцией `pair<N>-...`. `outcomes.json` — JSON-объект
`run -> {merged, reverted, iterations}`; неизвестные исходы не считаются
ложными.

JSON-отчёт сохраняет верхнеуровневый контракт `rows`, `by_mode`, `by_pair`,
`baseline_check`; Markdown содержит сводную таблицу, таблицу пар и результат
baseline-проверки. Перед записью и печатью строки проходят redaction типовых
токенов, query-параметров и значений secret/token/key-переменных окружения.

### Бюджет probe-прогонов

```bash
python3 scripts/probe_budget.py \
  --artifacts /path/to/artifacts \
  --budget 50 \
  --report /path/to/probe-budget.json
```

Пробами считаются только режимы `playbook` и `retrieved`; `baseline` и `shadow`
в бюджет не входят. Если `--budget` не задан, инструмент читает
`HARNESS_PROBE_BUDGET` из variable выбранного GitHub-репозитория (`--repo`, по
умолчанию `free-autonomy-harness/harness-core`). Для этого нужен read-токен в
`GH_TOKEN` или `GITHUB_TOKEN`.

Коды возврата `probe_budget.py`:

- `0` — в пределах бюджета;
- `1` — бюджет превышен, новые пробы запускать нельзя;
- `2` — ошибка аргументов, артефактов, конфигурации или чтения variable.
