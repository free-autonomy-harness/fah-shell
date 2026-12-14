#!/usr/bin/env bash
# P3.4: воспроизводимый Harness² JobBench lab (offline, НЕ миграция harness).
# Требования: bash, git, python3.12, node/npm. Секреты только через env.
#
# DURABLE LAB (контракт хранения данных):
#   Корень лаборатории: `.harness-state/harness2-lab` внутри репозитория —
#   НЕ в /tmp: /tmp эфемерный, между прогонами clone/venv/артефакты теряются.
#   Переопределение корня: HARNESS2_LAB_DIR=<путь> — абсолютный либо
#   относительный к корню репозитория (`~` разворачивается).
#   Путь приводится к абсолютному ДО любого `cd`.
#
#   Кэшируемая часть: `.harness-state/harness2-lab/upstream` (pinned source,
#   .venv и dependencies). Результаты находятся отдельно в
#   `.harness-state/harness2-lab/runs/<run-id>/**` и НЕ входят в CI cache.
#   Каждый run получает отдельный коррень; существующие исторические runs
#   не удаляются. Локальный run-id по умолчанию уникален; CI передаёт
#   `<github.run_id>-<github.run_attempt>`. HARNESS2_RUN_ID позволяет задать
#   безопасный override (только буквы/цифры/._-; без путей).
#
#   В GitHub Actions runner эфемерный: source/dependencies сохраняются через
#   actions/cache, а только sanitized-файлы текущего run выгружаются через
#   actions/upload-artifact. Каталог lab игнорируется git (.gitignore).
#
# Режимы:
#   setup — checkout/venv/uv + JobBench setup (кэш dependencies, без credentials)
#   check — install-only preflight: runners/tasks/pins/patches/venv без judge
#           (upstream harness2-check всегда judge=True, поэтому здесь тот же
#           pinned preflight с judge=False; credentials не нужны)
#   path  — показать разрешённые durable-пути (без сети и клонов)
#   run   — k=1, один домен, 1..3 задачи + judge + report (нужны NVIDIA_API_KEY
#           и, для не-Gemini судьи, HARNESS2_JUDGE_BASE_URL + judge key);
#           после прогона пишет runs/<run-id>/jb/sanitized/harness2-report.json
#           (status/score/wall_s/...) и НЕ проходит молча: любой nonzero rc
#           запрещает status=success.
set -euo pipefail
set +x

# Снимаем secret с окружения до первого внешнего subprocess и держим его
# только в неэкспортированных shell-переменных. setup и install-only check
# credentials не получают; в mode=run judge-ключ экспортируется только после
# gate-проверки ниже и только для judge-aware `harness2-check`/модельных
# команд, а NVIDIA_API_KEY — после check, для solver/judge/report.
NVIDIA_API_KEY_VALUE="${NVIDIA_API_KEY:-}"
JUDGE_API_KEY_VALUE="${HARNESS2_JUDGE_API_KEY:-$NVIDIA_API_KEY_VALUE}"
export -n NVIDIA_API_KEY_VALUE JUDGE_API_KEY_VALUE
unset NVIDIA_API_KEY HARNESS2_JUDGE_API_KEY

MODE="${1:-check}"
DOMAIN="${HARNESS2_DOMAIN:-bookkeeping_accounting_and_auditing_clerks}"
MAX_TASKS="${HARNESS2_MAX_TASKS-1}"
LAB_DIR="${HARNESS2_LAB_DIR:-.harness-state/harness2-lab}"
RUN_ID="${HARNESS2_RUN_ID-local-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
COMMIT="6868817518876de8fd170c6a8354daca273b6191"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

case "$MODE" in
  setup|check|path|run) ;;
  *)
    echo "unknown mode: $MODE (expected setup|check|path|run)" >&2
    exit 2
    ;;
esac

# --- durable path resolution (до любого cd) ------------------------------
case "$LAB_DIR" in
  "~") LAB_DIR="$HOME" ;;
  "~/"*) LAB_DIR="$HOME/${LAB_DIR#\~/}" ;;
esac
case "$LAB_DIR" in
  /*) ;;
  *) LAB_DIR="$REPO_ROOT/$LAB_DIR" ;;
esac

# Run-id используется как один компонент пути: принимаем только безопасный
# плоский идентификатор и никогда не разрешаем '..' или разделители пути.
if [[ ! "$RUN_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || [[ "$RUN_ID" == *".."* ]]; then
  echo "invalid HARNESS2_RUN_ID: expected [A-Za-z0-9][A-Za-z0-9._-]{0,127} without '..'" >&2
  exit 2
fi

# max_tasks — строгий целый диапазон 1..3. Одинаковый контракт для CI и
# локального запуска; произвольная строка не должна доходить до upstream.
if [[ ! "$MAX_TASKS" =~ ^[0-9]{1,2}$ ]]; then
  echo "HARNESS2_MAX_TASKS must be an integer in 1..3" >&2
  exit 2
fi
MAX_TASKS_VALUE=$((10#$MAX_TASKS))
if (( MAX_TASKS_VALUE < 1 || MAX_TASKS_VALUE > 3 )); then
  echo "HARNESS2_MAX_TASKS must be an integer in 1..3" >&2
  exit 2
fi
MAX_TASKS="$MAX_TASKS_VALUE"

UPSTREAM_DIR="$LAB_DIR/upstream"
RUNS_BASE="$LAB_DIR/runs/$RUN_ID"
RUNS_DIR="$RUNS_BASE/jb"
RAW_DIR="$RUNS_BASE/.raw"
SANITIZED_DIR="$RUNS_DIR/sanitized"

if [ "$MODE" = "path" ]; then
  echo "LAB_DIR=$LAB_DIR"
  echo "UPSTREAM_DIR=$UPSTREAM_DIR"
  echo "RUN_ID=$RUN_ID"
  echo "RUNS_BASE=$RUNS_BASE"
  echo "RUNS_DIR=$RUNS_DIR"
  echo "SANITIZED_DIR=$SANITIZED_DIR"
  exit 0
fi

# Не смешиваем текущий run с историей и не удаляем чужие результаты.
if [ "$MODE" = "run" ] && [ -e "$RUNS_BASE" ] && [ -n "$(ls -A "$RUNS_BASE" 2>/dev/null)" ]; then
  echo "harness2-lab: run root already exists: $RUNS_BASE (choose another HARNESS2_RUN_ID)" >&2
  exit 4
fi

mkdir -p "$(dirname "$UPSTREAM_DIR")"
if [ -d "$UPSTREAM_DIR" ] && [ ! -d "$UPSTREAM_DIR/.git" ] && [ -n "$(ls -A "$UPSTREAM_DIR" 2>/dev/null)" ]; then
  echo "harness2-lab: $UPSTREAM_DIR already exists and is not a git clone — remove it or set HARNESS2_LAB_DIR" >&2
  exit 4
fi
if [ ! -d "$UPSTREAM_DIR/.git" ]; then
  git clone --filter=blob:none https://github.com/google-research/harness2 "$UPSTREAM_DIR"
fi
git -C "$UPSTREAM_DIR" fetch --depth 1 origin "$COMMIT"
git -C "$UPSTREAM_DIR" checkout --detach "$COMMIT"
cd "$UPSTREAM_DIR"

# Upstream трактует HARNESS2_RUNS_DIR как корень и добавляет /jb сам.
# Экспортируем его до setup/check, поэтому результаты никогда не попадают в
# кэшируемый upstream и всегда относятся к текущему run-id.
export HARNESS2_RUNS_DIR="$RUNS_BASE"

if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
. .venv/bin/activate
python -m pip install --quiet --upgrade pip uv
python -m pip install --quiet -e '.[render]'

# setup идемпотентен и кэшируется в dependencies/ — не качаем всё заново.
harness2-setup jb

if [ "$MODE" = "setup" ]; then
  echo "setup complete: $UPSTREAM_DIR"
  exit 0
fi

: "${HARNESS2_SOLVER_MODEL:=nvidia/z-ai/glm-5.3-flash}"
: "${HARNESS2_IMPROVER_MODEL:=$HARNESS2_SOLVER_MODEL}"
: "${HARNESS2_JUDGE_BASE_URL:=https://integrate.api.nvidia.com/v1}"
: "${HARNESS2_JUDGE_MODEL:=z-ai/glm-5.3-flash}"
export HARNESS2_SOLVER_MODEL HARNESS2_IMPROVER_MODEL
export HARNESS2_JUDGE_BASE_URL HARNESS2_JUDGE_MODEL

if [ "$MODE" = "check" ]; then
  # Upstream `harness2-check` всегда вызывает preflight с judge=True
  # (harness2.cli.check на pinned COMMIT) и для не-Gemini JobBench-судьи
  # требует HARNESS2_JUDGE_API_KEY. Для install-only check используем тот же
  # pinned preflight с judge=False: runners, tasks, substrate, pins/patches
  # и venv проверяются, judge credentials не требуются и не передаются.
  python "$REPO_ROOT/scripts/harness2_install_check.py"
  echo "check complete (без модельных вызовов и без judge credentials)"
  exit 0
fi

# mode=run: требование judge env сохраняется. Для не-Gemini судьи
# HARNESS2_JUDGE_BASE_URL и ключ судьи нужны до любых модельных вызовов;
# BASE_URL здесь уже имеет lab-default (NVIDIA endpoint), ключ берётся из
# HARNESS2_JUDGE_API_KEY либо fallback на NVIDIA_API_KEY (см. начало скрипта).
case "$HARNESS2_JUDGE_MODEL" in
  gemini*) ;;
  *)
    if [ -z "$HARNESS2_JUDGE_BASE_URL" ] || [ -z "$JUDGE_API_KEY_VALUE" ]; then
      echo "A non-Gemini JobBench judge requires HARNESS2_JUDGE_BASE_URL and HARNESS2_JUDGE_API_KEY (mode=run)" >&2
      exit 3
    fi
    ;;
esac
if [ -z "$NVIDIA_API_KEY_VALUE" ]; then
  echo "NVIDIA_API_KEY is required for run" >&2
  exit 3
fi

# Полный judge-aware upstream check для run. Judge-ключ нужен ему для
# presence-проверки не-Gemini судьи (`harness2-check` не вызывает модель);
# solver-ключ под именем NVIDIA_API_KEY до конца check не экспортируется.
export HARNESS2_JUDGE_API_KEY="$JUDGE_API_KEY_VALUE"
harness2-check --bench jb

export NVIDIA_API_KEY="$NVIDIA_API_KEY_VALUE"

# Raw stdout/stderr сначала пишутся только во временный private-каталог.
# В stdout workflow они не попадают. После sanitization готовые файлы
# публикуются в sanitized/ и только они загружаются как artifact.
mkdir -p "$RAW_DIR" "$SANITIZED_DIR"
trap 'rm -rf -- "$RAW_DIR"' EXIT

sanitize_copy() {
  local src="$1"
  local dst="$2"
  # Final upload path появляется только после успешной sanitization через
  # atomic rename. Partial/raw staging никогда не совпадает с upload path.
  local staged="${dst}.staging"
  rm -f -- "$staged"
  if ! cp -- "$src" "$staged"; then
    rm -f -- "$staged"
    echo "harness2-lab: cannot stage sanitized artifact: $dst" >&2
    return 1
  fi
  if ! python3 "$REPO_ROOT/scripts/harness2_report.py" --redact-file "$staged"; then
    rm -f -- "$staged"
    echo "harness2-lab: sanitization failed: $dst" >&2
    return 1
  fi
  if ! mv -f -- "$staged" "$dst"; then
    rm -f -- "$staged"
    echo "harness2-lab: cannot publish sanitized artifact: $dst" >&2
    return 1
  fi
}

# run: не падаем молча на judge/report — машинный отчёт нужен и при провале.
set +e
harness2 --bench jb --k 1 --mode parallel \
  --only-domains "$DOMAIN" --max-tasks "$MAX_TASKS" \
  > "$RAW_DIR/solver.raw.log" 2>&1
run_rc=$?
harness2-judge --bench jb --k 1 --mode parallel \
  > "$RAW_DIR/judge.raw.log" 2>&1
judge_rc=$?
harness2-report --bench jb --k 1 --mode parallel \
  > "$RAW_DIR/report.raw.txt" 2>&1
report_rc=$?
set -e

sanitize_copy "$RAW_DIR/solver.raw.log" "$SANITIZED_DIR/solver.log"
sanitize_copy "$RAW_DIR/judge.raw.log" "$SANITIZED_DIR/judge.log"
sanitize_copy "$RAW_DIR/report.raw.txt" "$SANITIZED_DIR/report.txt"

# Репортер видит только текущий isolated runs root и получает rc всех трёх
# upstream-команд. Nonzero rc принудительно меняет status на error даже при
# наличии старого/кэшированного graded score.
set +e
python3 "$REPO_ROOT/scripts/harness2_report.py" \
  --root "$RUNS_DIR" \
  --out "$RAW_DIR/harness2-report.json" \
  --run-rc "$run_rc" \
  --judge-rc "$judge_rc" \
  --report-rc "$report_rc" \
  > "$RAW_DIR/report-generator.raw.log" 2>&1
generator_rc=$?
set -e
if [ "$generator_rc" -ne 0 ]; then
  echo "harness2-lab: report generation failed" >&2
  exit 1
fi
sanitize_copy "$RAW_DIR/harness2-report.json" "$SANITIZED_DIR/harness2-report.json"

# Печатается только уже sanitized JSON.
cat "$SANITIZED_DIR/harness2-report.json"
status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$SANITIZED_DIR/harness2-report.json")"
graded="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["graded"])' "$SANITIZED_DIR/harness2-report.json")"

if [ "$run_rc" -ne 0 ] || [ "$judge_rc" -ne 0 ] || [ "$report_rc" -ne 0 ]; then
  echo "harness2-lab: command failure (run_rc=$run_rc judge_rc=$judge_rc report_rc=$report_rc); refusing success" >&2
  exit 1
fi
if [ "$status" != "success" ] || [ "$graded" -lt 1 ]; then
  echo "harness2-lab: status=$status graded=$graded (run_rc=$run_rc judge_rc=$judge_rc report_rc=$report_rc)" >&2
  exit 1
fi
