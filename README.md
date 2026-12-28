# fah-shell

Python/bash-оболочка рекурсии и анализа вокруг Free Autonomy Harness. Это не
веб-приложение и не копия `fah-core`: dispatch, publish, guard и очередь задач
остаются в core. Задачи и надзор — в `fah-core` (`target:fah-shell`).

## Сейчас в репозитории

- `scripts/harness2_lab.sh` — воспроизводимый Harness² JobBench lab;
- `scripts/harness2_install_check.py` — install-only preflight для `check`
  (тот же pinned upstream preflight с `judge=False`, без judge credentials);
- `scripts/harness2_report.py` — machine-readable отчёт с redaction секретов;
- `scripts/ab_report.py` — агрегаты по режимам памяти, парные сравнения,
  baseline-проверки и agreement Harness² meta-review (кандидаты vs assembler);
- `scripts/ab_quality.py` — stdlib quality-хелперы A/B (#208/#301) с
  трёхзначной логикой (значение или `None` = unknown);
- `scripts/meta_review_report.py` — pure-reader отчёт по
  `meta-review-result.json` (схема `harness2-review-report/v1`: кандидаты,
  assembler, agreement, degraded, сравнение кандидатов с итогом; `harness2:
  null` → `disabled/absent`, битый/противоречивый блок → fail-closed exit 2);
- `scripts/candidate_report.py` — pure-reader отчёт по двум кандидатам и
  assembler'у Harness² (`harness2-candidate-report/v1`: кандидаты, `DECISION`,
  fallback-ранжирование и redaction секретов; без сети и исполнения патчей);
- `scripts/ab_benchmark.py` + `benchmarks/ab_subset.json` — benchmark-контур
  для A/B (#195, slices 1–2: фиксированное подмножество, пины model/seed/base SHA,
  per-task quality-отчёт, исполнение плана через `harness2_lab.sh run` и
  честный `memory_injection`/`effect_comparable` в сравнении);
- `scripts/harness_bench.py` — JobBench-адаптер slice 1 (#195): манифест
  `benchmarks/jobbench-v1/tasks.json` → ноги `baseline`/`retrieved` →
  `bench_report.json`/`bench_report.md` (офлайн-фикстуры или `check`/`run`);
- `scripts/usage.py` — агрегатор `usage*.json` прогонов в отчёт по маршрутам
  и стоимости (`--dir`, `--json`);
- `scripts/key_select.py` + `fah.config.yml` — единый выбор ключа провайдера
  (Q2 `service` = чётные `NVIDIA_API_KEY_2..N`, в workflow allowlist 2..16,
  выбор динамический (`key_select.py`); Q1 `issue` = base/нечётные;
  SubQ; наружу только имя ключа, значения не печатаются) и декларативный
  конфиг (owner/repos A-39, `providers.<name>.secret`/`queue`/`limit`);
- `scripts/probe_budget.py` — подсчёт экспериментальных probe-прогонов и их
  стоимости;
- `scripts/structured_memory.py` — схема и retrieval опубликованных уроков
  (read-only; снапшот — versioned JSON, без embeddings и online learning);
- `scripts/extract_lesson.py` — facts-only по умолчанию; модель (NVIDIA NIM)
  вызывается только по явному opt-in флагу `--model`;
- `scripts/publish_lessons.py` — доверенный offline-публикатор: валидация →
  карантин невалидных → канонический дедуп/конфликты по id → GC снапшота по
  retention → versioned snapshot + `EXPERIENCE.md`;
- `scripts/shell_support.py` — минимальные redaction/GitHub/zip-хелперы для
  memory-инструментов (реэкспорт из `ab_support`, без дублирования);
- `.github/workflows/harness2-lab.yml` — ручной setup/check/demo/run/bench
  (offline/seed inputs; `confirm=run-harness2` для run и `confirm=bench-ab`
  для bench; Q2-ключ из `NVIDIA_API_KEY_2..16` через `scripts/key_select.py`
  только у run/bench);
- `.github/workflows/memory-facts.yml` — ручной stage B: facts-only выжимка
  прогона по `run_id`/`work_repo` (модель — только отдельный opt-in шаг с
  Q2-ключом);
- `.github/workflows/memory-publish.yml` — stage C: публикация черновика в
  snapshot целевого work-репо через PR (ручной `workflow_dispatch` или
  `repository_dispatch` `lessons-extract-ready` от fah-work; без авто-merge и
  без записи в основную ветку);
- `tests/` — offline unit tests и проверки durable-путей/workflow.

Отдельный аддитивный этап #231: MetaEvo/publishing-memory добавлен в этот
репозиторий. Удаление соответствующего кода из core выполняется отдельными
PR только после merge и успешного smoke в `fah-shell`.

## Проверки без модельных вызовов

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
bash -n scripts/harness2_lab.sh
bash scripts/harness2_lab.sh path
```

`setup` и `check` работают с pinned upstream
`google-research/harness2@6868817518876de8fd170c6a8354daca273b6191` и не вызывают
модель. В workflow model secret передаётся только отдельным step'ам
`mode=run`/`mode=bench` (Q2-ключ выбирает `scripts/key_select.py` из
`NVIDIA_API_KEY_2..16` по `fah.config.yml`); setup/check выполняются без
credentials. Upstream `harness2-check --bench jb`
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

`run` требует `NVIDIA_API_KEY` (в workflow Q2-ключ `NVIDIA_API_KEY_2..16`
выбирает `scripts/key_select.py`; локально — `key_select.py` по `fah.config.yml`
с fallback на legacy `NVIDIA_API_KEY`), использует k=1, один домен и строго integer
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
run_id, bench, domain, max_tasks, seed, k, mode, offline, memory_mode,
upstream_commit,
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
ложными. `--batch-report` принимает `ab_batch_report.json` из core
(features/quality по issue и `run_id`), `--arms` — JSON `run -> [features]`
(приоритетнее батч-отчёта). Без них фичи arm'а выводятся из `memory.json`;
агрегат `by_features` группирует прогоны по набору фич.

JSON-отчёт сохраняет верхнеуровневый контракт `rows`, `by_mode`,
`by_features`, `by_pair`, `baseline_check`; Markdown содержит сводную таблицу,
таблицу по фичам arm'а, таблицу пар и результат baseline-проверки. Перед
записью и печатью строки проходят redaction типовых токенов, query-параметров
и значений secret/token/key-переменных окружения.

### Сравнение retrieved vs baseline (ab_compare)

```bash
python3 scripts/ab_compare.py \
  /path/to/ab_batch_report.json \
  --format json \
  --min-pairs 50 \
  --out /path/to/ab-compare.json
```

Вход — один или несколько `ab_batch_report.json` (файлы или каталоги;
каталоги обходятся рекурсивно): отчёт производит core (`ab-batch`), в
`fah-shell` он приходит скачанным JSON. Offline-агрегатор сравнивает руки
`retrieved` и `baseline` только по сравнимым парам (обе дошли до
`success`); вердикт выдаётся при не меньшем `--min-pairs` (по умолчанию 50)
сравнимых парах, иначе `insufficient_data`. `--format` принимает `json|md`,
`--out` пишет результат в файл вместо stdout. Ничего не запускает и не
меняет: только читает отчёты и печатает JSON/Markdown; exit `0` — успешно,
`2` — вход не найден или непригоден.

### Benchmark для A/B (#195, slices 1–2)

`scripts/ab_benchmark.py` — benchmark-контур из `fah-core#195`:
детерминированный subset loader, адаптер с фиксированным подмножеством
задач, per-task отчёт и (slice 2) исполнение плана через существующий
JobBench lab. Тело #195 предпочитает внешний SWE-bench Lite, но он целиком
не тянется (инфраструктура и датасеты), поэтому офлайн-исполнение —
локальные фикстуры поверх fallback-адаптера, живое исполнение — lab,
а SWE-bench Lite/HumanEval+/MBPP+/LiveCodeBench принимаются loader-ом как
backend пина фиксированного подмножества. Зафиксированное
подмножество — `benchmarks/ab_subset.json`: пины model/seed/base SHA и список
задач в манифесте (`subset_sha256` считается от канонического содержимого,
порядок задач — порядок объявления; дубли запрещены).

```bash
# проверить пин подмножества (манифест без сети и модели)
python3 scripts/ab_benchmark.py check --subset benchmarks/ab_subset.json

# детерминированный план вызовов существующего JobBench lab (без запуска):
# offline=1, один seed/модель, чанки по 1..3 задач на домен, timeout_s на вызов
python3 scripts/ab_benchmark.py plan --subset benchmarks/ab_subset.json

# живое исполнение плана через scripts/harness2_lab.sh run (slice 2;
# нужны ключи lab в окружении, offline=1 по умолчанию):
python3 scripts/ab_benchmark.py run-lab \
  --subset benchmarks/ab_subset.json \
  --report /tmp/ab-benchmark-report.json \
  --markdown /tmp/ab-benchmark-report.md --strict

# офлайн-прогон FixtureRunner по локальным фикстурам (пример, НЕ живые
# результаты) с JSON+Markdown отчётом
python3 scripts/ab_benchmark.py run \
  --subset benchmarks/ab_subset.json \
  --fixtures benchmarks/ab_fixture_results.example.json \
  --report /tmp/ab-benchmark-report.json \
  --markdown /tmp/ab-benchmark-report.md
```

Per-task результат фиксирует pass/fail, patch (`patch_ref`/`patch_size`),
verify, retry (`attempts`/`pr_iterations`/`retry_count`), merge
(`merged`/`merge_sha`) и `log_ref`. Отчёт `fah-shell-ab-benchmark-report/v1`
показывает quality-метрики по режимам `baseline`/`retrieved` (pass rate,
retry rate, verify success, реальный merge rate, размер патча) и сравнение
по задачам (regressions/improvements, `comparable` только при совпадающих
пинах и полных парах). Поля строк и агрегатов повторяют контракт
`ab_report.py` (`rows`/`by_mode`/`by_pair`/`baseline_check`, unknown =
`None`), поэтому benchmark-строки читаются теми же потребителями полей.
`cost_usd` неизвестной стоимости остаётся `None` (не 0.0), а
`total_cost_usd` агрегата известен только при полном покрытии
(`known_cost_usd_total`/`cost_usd_unknown`); `retry_count > attempts`
отвергается как несогласованные данные.

Честность A/B. `comparison.comparable` по-прежнему значит только «пины
совпали и у каждой задачи есть обе ноги»; возможность измерить эффект
памяти он не подразумевает. Runner объявляет capability
`memory_injection: bool | None` (инжектятся ли retrieved-уроки в solver), и
отчёт несёт `comparison.memory_injection`, `comparison.effect_comparable`
(= `comparable` и `memory_injection is True`) и `comparison.effect_reason`
при `false`/`null`. `JobBenchLabRunner` объявляет `false`: lab только
валидирует и пробрасывает `HARNESS2_MEMORY_MODE`, upstream solver уроков не
получает. Fixture-runner по умолчанию `null` (unknown): записанные
результаты инъекцию не доказывают; вызывающий может объявить `true`/`false`
явно. Поэтому per-leg quality-метрики валидны всегда, а дельту
baseline/retrieved нельзя атрибутировать памяти, пока `effect_comparable`
не станет `true` после реальной инъекции.

#### Исполнение lab (slice 2): режимы, парсинг, таймауты

`JobBenchLabRunner.run_task(task, mode, subset)` находит в плане полного
subset чанк, содержащий задачу, и исполняет его существим вызовом
`bash scripts/harness2_lab.sh run` с env плана (`HARNESS2_OFFLINE`,
`HARNESS2_SEED`, `HARNESS2_DOMAIN`, `HARNESS2_MAX_TASKS=размер чанка`,
модели) плюс свежими `HARNESS2_RUN_ID`/`HARNESS2_LAB_DIR`.
`run_plan(subset, tasks)` исполняет все чанки по обоим режимам (порядок
задача × baseline/retrieved); внутри одного инстанса чанк кэшируется на
режим (`use_cache=False` отключает), поэтому `run_benchmark` не гоняет
один lab-вызов по разу на задачу чанка.

Режимы памяти. Существующий lab режимов baseline/retrieved не различал,
поэтому slice 2 закладывает явный параметр `HARNESS2_MEMORY_MODE`:
`baseline` — память выключена, `retrieved` — память включена (конвенция
`ab_report.derive_mode`: baseline = `enabled=false, playbook=false`,
retrieved = `enabled=true`). Lab значение строго валидирует
(неизвестное — rc 2 до любых команд, включая `path`), пишет в
`lab-manifest.json` (`memory_mode`) и пробрасывает дочерним командам;
план публикует манифест режимов (`memory_modes`). Честное ограничение:
pinned upstream harness2 уроков в solver через этот env не инжектит —
инъекция памяти остаётся ответственностью вызывающего harness/upstream,
а lab только фиксирует и пробрасывает режим. Поэтому `JobBenchLabRunner`
объявляет `memory_injection=false`, а отчёт — `effect_comparable=false`:
`baseline` и `retrieved` прогоны lab сами по себе не являются научным
A/B-доказательством эффекта памяти (per-leg метрики при этом валидны).

Ограничение выбора задач. Lab выбирает задачи только доменом и числом
(`--only-domains`/`--max-tasks`), task_id-селектора у него нет. Runner
поэтому исполняет весь чанк и извлекает нужную задачу из per-task
`tasks[]` в `harness2-report.json`; если задачи в отчёте нет (например,
subset — не первые задачи домена в lab-порядке) — `BenchmarkError`,
а не выдуманный результат.

Маппинг lab-отчёта в per-task схему среза 1: `passed` — только при
rc=0, `status=success`, `graded>=1` и `score==1.0`; `verify_passed` —
то же условие (отдельного verify-suite в lab-отчёте нет, есть только
judge-оценки); `attempts=k` из lab-отчёта (у smoke-run `k=1`),
`retry_count=k-1` (при `k=1` — прежняя семантика: `0` для passed,
unknown для failed); нет `k` в отчёте → оба `None` (unknown, не 1 и не 0);
`patch_*`/`merged`/`pr_iterations` —
`None` (lab-отчёт их не содержит); `wall_time_s` проставляется только
для однозадачного чанка (иначе это время чанка, не задачи);
`log_ref` — путь к sanitized `harness2-report.json` (или `lab-run:<id>`,
если отчёт пришёл только в stdout); `model`/`seed` берутся из
lab-манифеста, если есть, иначе из пина (env runner выставляет сам);
`base_sha` — effective пин задачи (lab такого поля не имеет, а его
`upstream_commit` пином subset не считается и в пин не подмешивается).
Lab с ненулевым rc, но с разбираемым отчётом, даёт failed-результат
(падение lab — данные прогона, `retry_reason` содержит rc/status/lab
ошибку); расхождения model/seed из lab сохраняются и ловятся отчётом
как `pinning_ok=false`, а не затираются.

Таймауты и fail-closed. Каждый вызов плана несёт `timeout_s`
(по умолчанию 3600; `--timeout-s` у `plan`/`run-lab` или параметр
конструктора `JobBenchLabRunner(timeout_s=...)` переопределяет план);
по таймауту убивается вся группа процесса lab. `BenchmarkError`
(fail-closed, без имитации результата) — при отсутствии lab-скрипта,
пустом плане, задаче вне subset/плана, недопустимом режиме, таймауте,
нечитаемом/отсутствующем lab-отчёте и отсутствии задачи в отчёте.
По умолчанию runner ставит `HARNESS2_OFFLINE=1` (`offline=False` /
`run-lab --online` — явный opt-in в сеть/setup lab).

Per-task `base_sha` override сохранён: если задача задаёт свой
`base_sha`, проверка пинов в отчёте сверяет строку именно с effective
пином этой задачи (override или глобальный пин subset), а регистр SHA
канонизируется к lower-case везде (loader, нормализация, сверка).
Глобальный пин в манифесте при этом остаётся пином по умолчанию.

Осталось за #195: инъекция памяти в upstream/harness для настоящего A/B на
lab-солвере (после неё `effect_comparable` станет `true`), один реальный
baseline/retrieved прогон владельцем и (при готовой инфраструктуре) замена
fallback-подмножества на фиксированное подмножество SWE-bench Lite.
Исполняемый dispatch-путь живого прогона — `fah-shell / harness2-lab`,
mode `bench` + confirm `bench-ab`: он гоняет
`ab_benchmark.py run-lab --strict` на `benchmarks/ab_subset.json`,
грузит artifact `ab-benchmark-report` (JSON+Markdown) и держит Q2-ключ
(выбранный `scripts/key_select.py` из `NVIDIA_API_KEY_2..16`, только имя
секрета) в model-step (`ref` только `main`).

### Бюджет probe-прогонов

```bash
python3 scripts/probe_budget.py \
  --artifacts /path/to/artifacts \
  --budget 50 \
  --report /path/to/probe-budget.json
```

Пробами считаются только режимы `playbook`, `retrieved` и `full`;
`baseline` и `shadow` в бюджет не входят. Если `--budget` не задан, инструмент
читает `HARNESS_PROBE_BUDGET` из variable выбранного GitHub-репозитория (`--repo`,
по умолчанию `free-autonomy-harness/fah-core`). Для этого нужен read-токен в
`GH_TOKEN` или `GITHUB_TOKEN`.

Коды возврата `probe_budget.py`:

- `0` — в пределах бюджета;
- `1` — бюджет превышен, новые пробы запускать нельзя;
- `2` — ошибка аргументов, артефактов, конфигурации или чтения variable.

## Память уроков (#231, stage 3)

Пайплайн уроков самодостаточен, работает только с локальными файлами и артефактами
и **ничего не публикует сам**: публикация снапшота — задача доверенного
operator-процесса, не агента и не CI по расписанию.

```bash
# 1) facts-only (по умолчанию): детерминированная выжимка артефакта прогона,
#    без модели и без NVIDIA_API_KEY; пишет facts.json
python3 scripts/extract_lesson.py --artifact-dir /path/to/harness-output
python3 scripts/extract_lesson.py --run-id 12345 --work-repo owner/repo   # нужен GH_TOKEN

# 2) opt-in извлечение уроков моделью (NVIDIA NIM): facts → модель → валидация
#    → draft.json; без флага --model модель не вызывается никогда
python3 scripts/extract_lesson.py --artifact-dir /path/to/harness-output --model

# 3) публикация оператором: валидация → карантин → snapshot + EXPERIENCE.md
python3 scripts/publish_lessons.py publish --draft draft.json \
  --snapshot memory/published.json --quarantine memory/quarantine
python3 scripts/publish_lessons.py facts --run-id 12345 --work-repo owner/repo \
  --out facts.json
```

Гарантии и ограничения:

- факты берутся только из артефакта прогона (`meta.json`, verify, usage,
  summary); модель их формулирует, но не выдумывает;
- ответ модели должен быть строгим JSON `{"lessons": [...]}`; каждый урок
  проходит `structured_memory.validate_lesson(strict=True)`; невалидные уроки
  уходят в карантин и не попадают в снапшот;
- секреты и URL в тексте урока отклоняются схемой; карантин дополнительно
  редактируется (env-секреты, высоконадёжные маркеры, URL, `KEY=value`);
- `facts`-режимы пишут только redacted JSON; сырой артефакт скачивается во
  временный каталог и удаляется по завершении;
- retrieval (`structured_memory.retrieve`) отдаёт максимум 3 урока, без сети,
  с TTL/outcomes/supersedes-фильтрами; уроки помечены как untrusted data;
- на publish-пути обязателен `evidence_contrast` (P-H2.4); retrieval старых
  уроков без этого поля не ломается;
- дедуп по id канонический: сравниваются нормализованные записи (strip
  текстовых полей, `status`, `created_at` в aware UTC ISO, порядок ключей).
  Совпавший id с идентичным содержимым — `duplicates`; id с другим
  содержимым (или битый legacy-урок/дубль id в снапшоте) не перезаписывается
  и попадает в `conflicts` отчёта с подсказкой `supersedes_hints` (новый id +
  `supersedes: X`; старый останется для аудита и уйдёт из retrieval только
  после публикации замены, а GC может удалить его после retention >180 дней,
  если keep-правила не защитят). Второй id автоматически не создаётся;
- GC снапшота при публикации: удаляются только уроки, загруженные из
  исходного снапшота, и только retired по `eligible_lessons(now)`
  (superseded/expired/outcome_blocked/invalid) при возрасте строго > 180
  дней (UTC; ровно 180 и меньше — keep). Keep-правила: подтверждённые
  outcomes (`successes < 1`/`reverted`/`negative`, не-dict или
  `successes: "many"` — keep без падения), битый/naive/будущий `created_at`,
  дубли id в снапшоте, fixpoint по supersedes-цепочкам (заместитель, который
  сам удаляется, не уносит замещаемого). Если в снапшоте нет ни одного
  схемно-валидного урока, GC пропускается целиком (`no_valid_lessons`), а не
  «удаляет всё». Floor «последний урок» (`--last-lesson-floor` / env
  `HARNESS_LAST_LESSON_FLOOR=1`, выключается `--no-last-lesson-floor` даже
  при env=1) по умолчанию **выключен**: включать ли его
  всегда — решает владелец. При включении GC не оставляет снапшот без
  единого valid урока: последний удалённый valid-урок возвращается с причиной
  `last_lesson_floor`. Это гарантия снапшота, а не выдачи retrieval:
  восстановленный урок может быть отфильтрован retrieval по TTL или
  `supersedes` (в т.ч. от legacy-записи, не проходящей схему). Каждый id
  попадает максимум в одну причину
  `kept_by_reason`; при срабатывании нескольких keep-правил приоритет:
  `gc_error` > `no_valid_lessons` > `last_lesson_floor` > `duplicate_id` >
  `outcome_blocked` > `invalid_created_at` > `future_created_at` >
  `retention` > `superseded_by_removed`. Отчёт: `gc.removed`,
  `gc.kept_by_reason`, `conflicts`, `supersedes_hints`; `noop =` нет
  добавлений и нет GC-удалений (карантин и конфликты сами по себе `noop` не
  сбрасывают);
- публикация снапшота — ручной доверенный `fah-shell / memory-publish`
  (stage C, ниже): PR только создаётся, автоматически не принимается и в
  основную ветку целевого репозитория напрямую не пишется.

Изменения memory-контура в этом репозитории попадают в `main` только через PR:
native CI и независимое `meta-review` на exact head SHA, затем trusted merge по
тому же SHA. Вердикт для предыдущего head на новый head не переносится: после
`reject` нужен новый head и свежее ревью ровно на нём.

### Stage B: manual facts workflow

`.github/workflows/memory-facts.yml` — только `workflow_dispatch`, это не
публикация и не seed:

- inputs: `run_id` (число), `work_repo` (по умолчанию
  `free-autonomy-harness/fah-work`), `use_model=false` по умолчанию,
  `model` (по умолчанию `nvidia/nemotron-3.5-super-vl-120b-a12b`); в shell-скрипты
  inputs идут только через `env` (в `if:` допускаются выражения GitHub
  Actions), валидация — fail-closed до любого API-вызова;
- обычный путь — facts-only: `extract_lesson.py` без `--model`, модель не
  вызывается и `NVIDIA_API_KEY` шагу не виден; `permissions: contents: read`,
  checkout без persisted credentials, запись в отслеживаемые пути не делается;
- доступ к артефакту `harness-output` чужого репо — read-only App token
  существующего pattern (`actions/create-github-app-token@v2`,
  `permission-actions: read`, как в facts-пути `core/lessons`): новые secret-
  имена не вводятся, без `APP_ID`/`APP_PRIVATE_KEY` шаг упадёт fail-closed;
- явный opt-in (`use_model=true`) — отдельный шаг: только там видны
  Q2-ключи `NVIDIA_API_KEY_2..16` (без Q1 `NVIDIA_API_KEY`); выбор через
  `scripts/key_select.py select --provider nvidia --queue service` по
  `fah.config.yml`, без живого Q2-ключа шаг падает fail-closed до вызова
  CLI/модели; draft и карантин остаются в `memory-stage-out/` runner'а и в
  artifacts не загружаются;
- в artifacts (`actions/upload-artifact`, 30 дней) попадают только redacted
  `facts.json`, `report.json` и `model-report.json` из `memory-stage-out/` —
  без сырого артефакта прогона, без draft и без карантина.

### Stage C: memory-publish workflow

`.github/workflows/memory-publish.yml` — `workflow_dispatch` (оператор) и
`repository_dispatch` `lessons-extract-ready` (авто-цепочка от fah-work),
это доверенная публикация черновика в целевой work-репо:

- inputs (`workflow_dispatch`): `work_repo` (по умолчанию
  `free-autonomy-harness/fah-work`), `draft_source` (`local` = `memory/draft.json`
  этого репо, `artifact` = скачать `draft.json` из artifact lessons-extract),
  `artifact_run_id` (число, для `artifact`), `artifact_name` (напр.
  `lessons-extract-<agent_run_id>`), `source_repo` (по умолчанию
  `<owner>/fah-work`; allowlist ровно `<owner>/fah-work`);
  `repository_dispatch` берёт `artifact_run_id`/`artifact_name`/`work_repo`
  из `client_payload` и работает в режиме `artifact`;
  значения идут в шаги только через `env`, валидация — fail-closed до любого
  API-вызова: формат `owner/repo` и allowlist ровно `<owner>/fah-work`
  (case-insensitive); downstream использует канонические outputs
  `repo=<owner-lower>/fah-work` и `name=fah-work`; `permissions:
  contents: read`, параллельные запуски не отменяются
  (`fah-shell-memory-publish`, `cancel-in-progress: false`);
- job `publish` объявляет `environment: memory-publish` и выполняется только
  на `main` (`if: github.ref == 'refs/heads/main'`). Это guard от
  случайного запуска и defense-in-depth, **не граница безопасности**:
  `workflow_dispatch` запускает workflow-файл из выбранного ref, поэтому
  настоящая граница — настройки environment (deployment branch policy
  только `main`, required reviewers, environment secrets
  `APP_ID`/`APP_PRIVATE_KEY`) и branch protection/`CODEOWNERS` на
  `.github/workflows/`. Их настраивает владелец в UI/API; пока environment
  не настроен, GitHub создаст его при первом запуске без защиты;
- запись — App token существующего pattern (`APP_ID`/`APP_PRIVATE_KEY`,
  `actions/create-github-app-token@v2`), scoped ровно на канонический
  `<owner>/fah-work` (output `name` шага Resolve) и ровно на
  `contents: write` + `pull-requests: write` (+ `actions: read` только в
  artifact-режиме); без секретов шаг создания
  токена упадёт fail-closed;
- целевой репозиторий чекаутится этим токеном в `work-checkout`
  (`persist-credentials: false`), свой репозиторий — без persisted
  credentials; публикатор валидирует bundled-схемой этого репозитория
  (`scripts/structured_memory.py` рядом с `publish_lessons.py`): модель не
  вызывается, ключ модели шагу не виден;
- публикация: `memory/draft.json` (в этом репозитории; мигрированный из
  fah-core черновик — 2 урока без `evidence_contrast`, поэтому publish до
  operator evidence уходит в карантин) или `artifact-draft/draft.json` из
  artifact `lessons-extract` в `artifact`-режиме (скачивание с
  `permission-actions: read`) → валидация → карантин невалидных →
  канонический дедуп/конфликты → GC снапшота по retention (>180 дней,
  keep-правила и fixpoint; см. раздел памяти) → versioned snapshot
  `work-checkout/memory/published.json` + регенерация
  `work-checkout/memory/EXPERIENCE.md`; при пустом/без изменений результате
  — noop без PR. GC-only прогон (0 добавлений, но удаления есть) тоже
  записывает снапшот и открывает PR: удаления не теряются;
- итог — только PR (`gh pr create` в `work_repo`, base `main`, новая ветка
  `harness/memory-publish-*`): авто-merge нет, прямой записи в основную
  ветку нет; оператор смотрит дифф перед принятием вручную; шаг Open PR
  строгий (`set -euo pipefail`) — битый `report.json` или ошибка
  `gh pr create` валят шаг, безопасный fallback (`|| echo 0`) есть только
  у `TOTAL`;
- в artifacts (`actions/upload-artifact`, 30 дней) попадают только
  `report.json` и `quarantine/` из runner'а — без draft и без сырого
  целевого checkout'а.

Job `publish` запускается только с `refs/heads/main` (`if: github.ref ==
'refs/heads/main'`, полный ref, не `ref_name`) и объявляет
`environment: memory-publish`. Это defense-in-depth от случайного запуска,
а не граница безопасности: `workflow_dispatch` исполняет workflow-файл
выбранного ref, поэтому кто может пушить в ветку, может запустить оттуда
изменённую копию без guard'а (`repository_dispatch` приходит на default
branch). Настоящая граница — настройки environment
`memory-publish` (deployment branch policy только `main`, required
reviewers, environment secrets `APP_ID`/`APP_PRIVATE_KEY`) и/или branch
protection + `CODEOWNERS` на `.github/workflows/`. Их задаёт только
владелец в GitHub UI/API; код лишь объявляет environment, и тест проверяет
только декларацию. Пока настройки не сделаны, GitHub создаст environment
при первом запуске без защиты, и guard остаётся speed bump'ом.
