# fah-shell

Python/bash-оболочка рекурсии и анализа вокруг Free Autonomy Harness. Это не
веб-приложение и не копия `fah-core`: dispatch, publish, guard и очередь задач
остаются в core. Задачи и надзор — в `harness-core` (`target:fah-shell`).

## Сейчас в репозитории

- `scripts/harness2_lab.sh` — воспроизводимый Harness² JobBench lab;
- `scripts/harness2_report.py` — machine-readable отчёт с redaction секретов;
- `.github/workflows/harness2-lab.yml` — ручной setup/check/run;
- `tests/` — offline unit tests и проверки durable-путей/workflow.

Следующие аддитивные этапы #231: A/B-анализ и MetaEvo/publishing-memory.
Удаление соответствующего кода из core выполняется отдельными PR только после
merge и успешного smoke в `fah-shell`.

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
setup/check выполняются без credentials.

Source/venv/dependencies живут в durable `.harness-state/harness2-lab/upstream`.
Результаты — отдельно в `.harness-state/harness2-lab/runs/<run-id>/**`: CI cache
не содержит результатов, а исторические runs не удаляются.

```bash
bash scripts/harness2_lab.sh setup
bash scripts/harness2_lab.sh check
```

## Модельный run

`run` требует `NVIDIA_API_KEY`, использует k=1, один домен и строго integer
`max_tasks` в диапазоне 1..3. В GitHub Actions нужен явный
`confirm=run-harness2`. Для bootstrap и CI этот режим не запускается и не
нужен.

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
перенаправляется в приватный временный каталог, затем `solver.log`,
`judge.log`, `report.txt` и JSON санитизируются. При ошибке sanitization шаг
закрывается fail-closed, а artifact содержит только явно sanitized-файлы.

`status=success` требует нулевой exit code solver, judge и upstream report и
хотя бы один graded row текущего run. Любой nonzero exit code запрещает
success независимо от старых результатов.
