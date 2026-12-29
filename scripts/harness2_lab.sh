#!/usr/bin/env bash
# P3.4: воспроизводимый Harness² lab (offline-friendly, НЕ миграция harness).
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
#   Каждый run получает отдельный корень; существующие исторические runs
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
#   path  — показать разрешённые durable-пути (без сети, клонов и mkdir)
#   run   — k=1 (единая константа K для solver/judge/report), один домен,
#           1..3 задачи + judge + report (нужны NVIDIA_API_KEY
#           и, для не-Gemini судьи, HARNESS2_JUDGE_BASE_URL + judge key);
#           после прогона пишет runs/<run-id>/jb/sanitized/harness2-report.json
#           (status/score/wall_s/...) и НЕ проходит молча: любой nonzero rc
#           запрещает status=success. Перед прогоном пишет metadata-only
#           runs/<run-id>/lab-manifest.json (без ключей и полных URL).
#   demo  — `harness2-demo --output <run>/demo --k 2` без JobBench setup и без
#           model secret; результат sanitized в demo/sanitized/demo.{log,json};
#           rc != 0, если upstream сообщил failed > 0.
#
# OFFLINE (M1):
#   HARNESS2_OFFLINE строго 0|1 (иначе rc 2, в любом режиме, включая path).
#   HARNESS2_OFFLINE=1 запрещает git clone/fetch, pip install, npm, uv и
#   harness2-setup: скрипт только проверяет готовый снапшот
#   ($UPSTREAM_DIR/.git, pinned commit, checkout --detach, .venv/bin/python,
#   import harness2; для setup/check/run ещё install-check). Холодный или
#   неполный снапшот → rc 5 с рецептом прогрева. setup в offline = verify-only.
#
# MEMORY MODE (AB, #195 slice 2):
#   HARNESS2_MEMORY_MODE=baseline|retrieved — явный различитель режимов
#   памяти поверх этого lab (baseline=без памяти, retrieved=с памятью, по
#   конвенции ab_report.derive_mode). Пустое значение допустимо для обычных
#   lab-прогонов вне A/B. Lab значение валидирует (иначе rc 2 до любых
#   команд) и пишет в lab-manifest.json; переменная наследуется дочерними
#   harness2-командами. Честное ограничение: pinned upstream harness2 в
#   этом репо уроков в solver не инжектит — инъекция памяти остаётся
#   ответственностью вызывающего harness/upstream, lab только фиксирует
#   и пробрасывает режим.
#
# SEED / DATASET (M1):
#   HARNESS2_SEED=<int> передаётся ОДИНАКОВО в harness2, harness2-judge и
#   harness2-report (--seed); без переменной seed не передаётся.
#   HARNESS2_EXPECTED_DATASET_REVISION (mode=run) сверяется с revision из
#   dependencies/job-bench-eval/dataset/main/.harness2-download.json ДО любых
#   модельных вызовов; несовпадение → rc 6.
set -euo pipefail
set +x

MODE="${1:-check}"
DOMAIN="${HARNESS2_DOMAIN:-bookkeeping_accounting_and_auditing_clerks}"
MAX_TASKS="${HARNESS2_MAX_TASKS-1}"
# k (upstream scale, не число ключей и не параллелизм): R=4k task-executor
# rollouts и P=3k improver sessions на задачу. k входит в namespace
# summary/library upstream, поэтому solver, judge, report и манифест обязаны
# видеть одно и то же значение. Константа 1: lab-run — ограниченный smoke-run
# (1..3 задачи), а входного параметра k (env/workflow input) нет; --workers и
# количество Q-ключей управляют другими осями и не могут задавать k.
K=1
LAB_DIR="${HARNESS2_LAB_DIR:-.harness-state/harness2-lab}"
COMMIT="6868817518876de8fd170c6a8354daca273b6191"

# REPO_ROOT без внешних команд: ключи ещё в окружении, и до их снятия не
# должно быть ни одного лишнего subprocess.
_script_path="${BASH_SOURCE[0]}"
_script_dir="${_script_path%/*}"
if [ "$_script_dir" = "$_script_path" ]; then _script_dir="."; fi
REPO_ROOT="$(cd "$_script_dir/.." && pwd)"
unset _script_path _script_dir

# Multi-key (MULTI_KEY_SUPPORT.md): solver-ключ выбирает единый helper
# scripts/key_select.py по очереди Q2/service (lessons/assembler/bench).
# Helper печатает только ИМЯ секрета; значение остаётся в неэкспортированной
# переменной и никогда не логируется. Один legacy-ключ NVIDIA_API_KEY =
# прежнее поведение.
SOLVER_KEY_NAME=""
if ! SOLVER_KEY_NAME="$(python3 "$REPO_ROOT/scripts/key_select.py" select \
      --provider nvidia --queue service \
      --discriminator "${FAH_KEY_DISCRIMINATOR:-0}" \
      --config "$REPO_ROOT/fah.config.yml")"; then
  SOLVER_KEY_NAME=""
fi
SOLVER_KEY_VALUE=""
if [ -n "$SOLVER_KEY_NAME" ]; then
  SOLVER_KEY_VALUE="${!SOLVER_KEY_NAME:-}"
fi

# Сразу после выбора снимаем все сырые ключи с окружения и держим значения
# только в неэкспортированных shell-переменных. setup и install-only check
# credentials не получают; в mode=run judge-ключ экспортируется только после
# gate-проверки ниже и только для judge-aware `harness2-check`/модельных
# команд, а ключ solver'а (NVIDIA_API_KEY) — после check, для solver/judge/report.
#
# Judge-ключ: явный HARNESS2_JUDGE_API_KEY приоритетен всегда. Fallback на
# solver-ключ (Q2 NVIDIA) допустим ТОЛЬКО когда judge ходит на NVIDIA
# integrate endpoint (lab-default https://integrate.api.nvidia.com/v1). Для
# любого другого judge host (api.openai.com и т.п.) solver-ключ — чужой
# секрет: без явного HARNESS2_JUDGE_API_KEY judge-гейт обязан упасть, а не
# пройти на ключе solver'а.
_judge_base_url="${HARNESS2_JUDGE_BASE_URL:-https://integrate.api.nvidia.com/v1}"
# Host считаем parameter expansion без subshell/внешних команд: до снятия
# сырых ключей не должно быть лишних дочерних процессов с env.
_judge_host="${_judge_base_url#*://}"
_judge_host="${_judge_host%%/*}"
_judge_host="${_judge_host%%\?*}"
_judge_host="${_judge_host%%#*}"
_judge_host="${_judge_host##*@}"
if [ -n "${HARNESS2_JUDGE_API_KEY:-}" ]; then
  JUDGE_KEY_VALUE="$HARNESS2_JUDGE_API_KEY"
elif [ "$_judge_host" = "integrate.api.nvidia.com" ]; then
  JUDGE_KEY_VALUE="$SOLVER_KEY_VALUE"
else
  JUDGE_KEY_VALUE=""
fi
unset _judge_base_url _judge_host
export -n SOLVER_KEY_VALUE JUDGE_KEY_VALUE
for _raw_key_name in "${!NVIDIA_API_KEY@}" "${!SUBQ_API_KEY@}"; do
  unset "$_raw_key_name"
done
unset _raw_key_name HARNESS2_JUDGE_API_KEY

RUN_ID="${HARNESS2_RUN_ID-local-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
OFFLINE="${HARNESS2_OFFLINE:-0}"
MEMORY_MODE="${HARNESS2_MEMORY_MODE:-}"
SEED="${HARNESS2_SEED:-}"
EXPECTED_DATASET_REVISION="${HARNESS2_EXPECTED_DATASET_REVISION:-}"

case "$MODE" in
  setup|check|path|run|demo) ;;
  *)
    echo "unknown mode: $MODE (expected setup|check|path|run|demo)" >&2
    exit 2
    ;;
esac

# Offline — строго 0|1: произвольная строка не должна молча включать сеть.
case "$OFFLINE" in
  0|1) ;;
  *)
    echo "HARNESS2_OFFLINE must be 0 or 1" >&2
    exit 2
    ;;
esac

# Memory mode — строго baseline|retrieved (или пусто вне A/B): неизвестный
# режим не должен молча превращаться в один из двух A/B-режимов.
case "$MEMORY_MODE" in
  ""|baseline|retrieved) ;;
  *)
    echo "HARNESS2_MEMORY_MODE must be baseline or retrieved" >&2
    exit 2
    ;;
esac

# Seed входит в namespace upstream: пробрасываем его явно и одинаково.
if [ -n "$SEED" ] && [[ ! "$SEED" =~ ^-?[0-9]{1,12}$ ]]; then
  echo "HARNESS2_SEED must be an integer" >&2
  exit 2
fi
SEED_ARGS=()
if [ -n "$SEED" ]; then
  SEED_ARGS=(--seed "$SEED")
fi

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
MANIFEST="$RUNS_BASE/lab-manifest.json"

# ------------------------------------------------------------------ helpers
url_host() {
  # Только host[:port]: userinfo, путь и query в манифест не попадают.
  local url="$1"
  url="${url#*://}"
  url="${url%%/*}"
  url="${url%%\?*}"
  url="${url%%#*}"
  url="${url##*@}"
  printf '%s\n' "$url"
}

read_dataset_revision() {
  local record="$UPSTREAM_DIR/dependencies/job-bench-eval/dataset/main/.harness2-download.json"
  python3 - "$record" <<'PY'
import json, sys

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        payload = json.load(fh)
    value = payload.get("revision") if isinstance(payload, dict) else None
except (OSError, ValueError, AttributeError):
    value = None
print(value if isinstance(value, str) else "")
PY
}

# Наши stdlib-хелперы запускаются с минимальным env: PATH/HOME/LANG плюс
# только те значения, которые обязаны быть отредактированы. Полный CI-env
# (чужие токены, proxy-переменные) им не нужен.
min_env() {
  local -a extra=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    extra+=("$1")
    shift
  done
  if [ "$#" -gt 0 ]; then shift; fi
  # ${extra[@]+...} — совместимость с bash < 4.4 при set -u и пустом массиве.
  env -i PATH="$PATH" HOME="${HOME:-/tmp}" LANG="${LANG:-C.UTF-8}" \
    ${extra[@]+"${extra[@]}"} "$@"
}

sanitize_copy() {
  local src="$1"
  local dst="$2"
  # Final upload path появляется только после успешной sanitization через
  # atomic rename. Partial/raw staging никогда не совпадает с upload path.
  local staged="${dst}.staging"
  mkdir -p "$(dirname "$dst")"
  rm -f -- "$staged"
  if ! cp -- "$src" "$staged"; then
    rm -f -- "$staged"
    echo "harness2-lab: cannot stage sanitized artifact: $dst" >&2
    return 1
  fi
  if ! min_env NVIDIA_API_KEY="$SOLVER_KEY_VALUE" \
       HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE" -- \
       python3 "$REPO_ROOT/scripts/harness2_report.py" --redact-file "$staged"; then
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

offline_not_ready() {
  local detail="$1"
  echo "harness2-lab: offline snapshot is not ready: $detail" >&2
  echo "HARNESS2_OFFLINE=1 forbids git clone/fetch, pip install, npm, uv and harness2-setup." >&2
  echo "Warm the snapshot once online and re-run offline:" >&2
  echo "  HARNESS2_OFFLINE=0 bash scripts/harness2_lab.sh setup" >&2
  echo "Expected: $UPSTREAM_DIR/.git at commit $COMMIT, .venv/bin/python importing harness2." >&2
  exit 5
}

apply_model_defaults() {
  # Те же defaults, что использует online-ветка. Нужны ДО любого upstream
  # preflight: pinned preflight вызывает config.validate_models даже с
  # judge=False, а тот требует HARNESS2_SOLVER_MODEL.
  : "${HARNESS2_SOLVER_MODEL:=nvidia/nemotron-3.5-super-vl-120b-a12b}"
  : "${HARNESS2_IMPROVER_MODEL:=$HARNESS2_SOLVER_MODEL}"
  : "${HARNESS2_JUDGE_BASE_URL:=https://integrate.api.nvidia.com/v1}"
  : "${HARNESS2_JUDGE_MODEL:=nvidia/nemotron-3.5-super-vl-120b-a12b}"
  export HARNESS2_SOLVER_MODEL HARNESS2_IMPROVER_MODEL
  export HARNESS2_JUDGE_BASE_URL HARNESS2_JUDGE_MODEL
}

verify_offline_snapshot() {
  # Только локальные проверки: ничего не клонирует, не качает и не ставит.
  local mode="$1"
  local venv_python
  if [ ! -d "$UPSTREAM_DIR/.git" ]; then
    offline_not_ready "missing upstream git snapshot at $UPSTREAM_DIR"
  fi
  cd "$UPSTREAM_DIR"
  if ! git cat-file -e "$COMMIT^{commit}" 2>/dev/null; then
    offline_not_ready "pinned commit $COMMIT is not in the local clone"
  fi
  if ! git checkout --detach "$COMMIT" >/dev/null 2>&1; then
    offline_not_ready "cannot checkout pinned commit $COMMIT"
  fi
  venv_python="$UPSTREAM_DIR/.venv/bin/python"
  if [ ! -x "$venv_python" ]; then
    offline_not_ready "missing executable .venv/bin/python"
  fi
  if ! "$venv_python" -c 'import harness2' >/dev/null 2>&1; then
    offline_not_ready "harness2 is not importable from the lab venv"
  fi
  if [ -f .venv/bin/activate ]; then
    . .venv/bin/activate
  else
    export PATH="$UPSTREAM_DIR/.venv/bin:$PATH"
  fi
  if [ "$mode" != "demo" ]; then
    # Offline verify не должен зависеть от внешнего модельного env.
    apply_model_defaults
    if ! "$venv_python" "$REPO_ROOT/scripts/harness2_install_check.py"; then
      offline_not_ready "install check failed"
    fi
  fi
}

write_manifest() {
  # Metadata-only: никаких ключей и полных URL. Публикуется через ту же
  # fail-closed redaction, что и остальные artifacts.
  mkdir -p "$RUNS_BASE"
  H2_RUN_ID="$RUN_ID" \
  H2_DOMAIN="$DOMAIN" \
  H2_MAX_TASKS="$MAX_TASKS" \
  H2_K="$K" \
  H2_SEED="$SEED" \
  H2_OFFLINE="$OFFLINE" \
  H2_MEMORY_MODE="$MEMORY_MODE" \
  H2_COMMIT="$COMMIT" \
  H2_DATASET_REVISION="$DATASET_REVISION" \
  H2_SOLVER="$HARNESS2_SOLVER_MODEL" \
  H2_IMPROVER="$HARNESS2_IMPROVER_MODEL" \
  H2_JUDGE="$HARNESS2_JUDGE_MODEL" \
  H2_JUDGE_HOST="$(url_host "${HARNESS2_JUDGE_BASE_URL:-}")" \
  H2_LAB_DIR="$LAB_DIR" \
  python3 - "$MANIFEST" <<'PY'
import json
import os
import sys

seed = os.environ.get("H2_SEED", "")
manifest = {
    "schema": "harness2-lab-manifest/v1",
    "run_id": os.environ["H2_RUN_ID"],
    "bench": "jb",
    "domain": os.environ["H2_DOMAIN"],
    "max_tasks": int(os.environ["H2_MAX_TASKS"]),
    "seed": int(seed) if seed else None,
    "k": int(os.environ["H2_K"]),
    "mode": "run",
    "offline": os.environ["H2_OFFLINE"] == "1",
    "memory_mode": os.environ.get("H2_MEMORY_MODE") or None,
    "upstream_commit": os.environ["H2_COMMIT"],
    "dataset_revision": os.environ.get("H2_DATASET_REVISION") or None,
    "solver_model": os.environ["H2_SOLVER"],
    "improver_model": os.environ["H2_IMPROVER"],
    "judge_model": os.environ["H2_JUDGE"],
    "judge_base_url_host": os.environ["H2_JUDGE_HOST"],
    "lab_dir": os.environ["H2_LAB_DIR"],
}
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
PY
  python3 "$REPO_ROOT/scripts/harness2_report.py" --redact-file "$MANIFEST"
}

run_demo() {
  local demo_dir="$RUNS_BASE/demo"
  local demo_san="$demo_dir/sanitized"
  local demo_rc summary completed failed
  mkdir -p "$RAW_DIR" "$demo_san"
  trap 'rm -rf -- "$RAW_DIR"' EXIT
  # demo не требует JobBench setup и model secret: только локальные editors.
  set +e
  harness2-demo --output "$demo_dir" --k 2 > "$RAW_DIR/demo.raw.log" 2>&1
  demo_rc=$?
  set -e
  sanitize_copy "$RAW_DIR/demo.raw.log" "$demo_san/demo.log"
  if [ ! -f "$demo_dir/demo.json" ]; then
    echo "harness2-lab: demo did not produce demo.json (rc=$demo_rc)" >&2
    exit 1
  fi
  sanitize_copy "$demo_dir/demo.json" "$demo_san/demo.json"
  summary="$(python3 - "$demo_san/demo.json" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
    print(f'{int(data.get("done", 0))} {int(data["failed"])}')
except (OSError, ValueError, KeyError, TypeError) as exc:
    print(f"invalid demo.json: {exc}", file=sys.stderr)
    raise SystemExit(2)
PY
)" || { echo "harness2-lab: cannot read demo results" >&2; exit 1; }
  completed="${summary%% *}"
  failed="${summary##* }"
  echo "demo: $completed completed, $failed failed (rc=$demo_rc)"
  if [ "$demo_rc" -ne 0 ] || [ "$failed" -gt 0 ]; then
    echo "harness2-lab: demo failed (rc=$demo_rc failed=$failed); refusing success" >&2
    exit 1
  fi
  exit 0
}

# --- path: только печать, без mkdir/clone/venv ---------------------------
if [ "$MODE" = "path" ]; then
  echo "LAB_DIR=$LAB_DIR"
  echo "UPSTREAM_DIR=$UPSTREAM_DIR"
  echo "RUN_ID=$RUN_ID"
  echo "RUNS_BASE=$RUNS_BASE"
  echo "RUNS_DIR=$RUNS_DIR"
  echo "SANITIZED_DIR=$SANITIZED_DIR"
  echo "OFFLINE=$OFFLINE"
  echo "MEMORY_MODE=$MEMORY_MODE"
  echo "SEED=$SEED"
  echo "MANIFEST=$MANIFEST"
  exit 0
fi

# Не смешиваем текущий run с историей и не удаляем чужие результаты.
if { [ "$MODE" = "run" ] || [ "$MODE" = "demo" ]; } && [ -e "$RUNS_BASE" ] && [ -n "$(ls -A "$RUNS_BASE" 2>/dev/null)" ]; then
  echo "harness2-lab: run root already exists: $RUNS_BASE (choose another HARNESS2_RUN_ID)" >&2
  exit 4
fi

# --- acquisition (online) или верификация (offline) ----------------------
if [ "$OFFLINE" = "1" ]; then
  verify_offline_snapshot "$MODE"
else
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
fi

# Upstream трактует HARNESS2_RUNS_DIR как корень и добавляет /jb сам.
# Экспортируем его до setup/check, поэтому результаты никогда не попадают в
# кэшируемый upstream и всегда относятся к текущему run-id.
export HARNESS2_RUNS_DIR="$RUNS_BASE"

if [ "$OFFLINE" = "1" ]; then
  # В offline снапшот уже проверен (включая install-check для setup/check/run).
  case "$MODE" in
    setup)
      echo "offline: setup is verify-only; snapshot ready: $UPSTREAM_DIR"
      exit 0
      ;;
    check)
      echo "check complete (offline verify; без модельных вызовов и без judge credentials)"
      exit 0
      ;;
  esac
else
  if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
  fi
  . .venv/bin/activate
  python -m pip install --quiet --upgrade pip uv
  python -m pip install --quiet -e '.[render]'

  # demo не требует JobBench setup: только upstream package и локальные editors.
  if [ "$MODE" != "demo" ]; then
    # setup идемпотентен и кэшируется в dependencies/ — не качаем всё заново.
    harness2-setup jb
  fi

  if [ "$MODE" = "setup" ]; then
    echo "setup complete: $UPSTREAM_DIR"
    exit 0
  fi
fi

# demo: без model defaults, без judge/solver gates и без JobBench setup.
if [ "$MODE" = "demo" ]; then
  run_demo
fi

apply_model_defaults

if [ "$MODE" = "check" ]; then
  # Upstream `harness2-check` всегда вызывает preflight с judge=True
  # (harness2.cli.check на pinned COMMIT) и для не-Gemini JobBench-судьи
  # требует HARNESS2_JUDGE_API_KEY. Для install-only check используем тот же
  # pinned preflight с judge=False: runners, tasks, substrate, pins/patches
  # и venv проверяются, judge credentials не требуются и не передаются.
  # Вывод check тоже идёт через sanitizer: в лог workflow попадает только
  # отредактированный текст.
  mkdir -p "$RAW_DIR" "$SANITIZED_DIR"
  trap 'rm -rf -- "$RAW_DIR"' EXIT
  set +e
  python "$REPO_ROOT/scripts/harness2_install_check.py" \
    > "$RAW_DIR/check.raw.log" 2>&1
  check_rc=$?
  set -e
  sanitize_copy "$RAW_DIR/check.raw.log" "$SANITIZED_DIR/check.log"
  cat "$SANITIZED_DIR/check.log"
  if [ "$check_rc" -ne 0 ]; then
    echo "harness2-lab: install-only check failed (rc=$check_rc)" >&2
    exit "$check_rc"
  fi
  echo "check complete (без модельных вызовов и без judge credentials)"
  exit 0
fi

# run-only: сверка dataset revision до любых модельных вызовов. Ожидание из
# HARNESS2_EXPECTED_DATASET_REVISION, факт — из download-записи setup.
DATASET_REVISION="$(read_dataset_revision)"
if [ -n "$EXPECTED_DATASET_REVISION" ] && [ "$DATASET_REVISION" != "$EXPECTED_DATASET_REVISION" ]; then
  echo "harness2-lab: dataset revision mismatch: expected $EXPECTED_DATASET_REVISION, found ${DATASET_REVISION:-<missing>}" >&2
  echo "Re-download the JobBench dataset or unset HARNESS2_EXPECTED_DATASET_REVISION." >&2
  exit 6
fi

# mode=run: требование judge env сохраняется. Для не-Gemini судьи
# HARNESS2_JUDGE_BASE_URL и ключ судьи нужны до любых модельных вызовов;
# BASE_URL здесь уже имеет lab-default (NVIDIA endpoint). Ключ берётся из
# HARNESS2_JUDGE_API_KEY; fallback на NVIDIA_API_KEY допустим только для
# NVIDIA integrate host (см. начало скрипта), иначе JUDGE_KEY_VALUE пуст и
# gate ниже падает.
case "$HARNESS2_JUDGE_MODEL" in
  gemini*) ;;
  *)
    if [ -z "$HARNESS2_JUDGE_BASE_URL" ] || [ -z "$JUDGE_KEY_VALUE" ]; then
      echo "A non-Gemini JobBench judge requires HARNESS2_JUDGE_BASE_URL and HARNESS2_JUDGE_API_KEY (mode=run)" >&2
      exit 3
    fi
    ;;
esac
if [ -z "$SOLVER_KEY_VALUE" ]; then
  echo "NVIDIA_API_KEY is required for run" >&2
  exit 3
fi

# Metadata-only манифест текущего run публикуется до модельных команд, чтобы
# провал прогона оставлял воспроизводимую запись условий.
write_manifest

# --- private raw output (check/run) --------------------------------------
# Raw stdout/stderr сначала пишутся только во временный private-каталог.
# В stdout workflow они не попадают. После sanitization готовые файлы
# публикуются в sanitized/ и только они загружаются как artifact.
# Каталоги создаются только после сверки dataset revision: провал сверки
# не должен оставлять следов в runs/<run-id>/.
mkdir -p "$RAW_DIR" "$SANITIZED_DIR"
cleanup_raw() { rm -rf -- "$RAW_DIR"; }
trap cleanup_raw EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Полный judge-aware upstream check для run. Judge-ключ нужен ему для
# presence-проверки не-Gemini судьи (`harness2-check` не вызывает модель);
# solver-ключ под именем NVIDIA_API_KEY до конца check не экспортируется.
export HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE"
set +e
harness2-check --bench jb > "$RAW_DIR/check.raw.log" 2>&1
check_rc=$?
set -e
unset HARNESS2_JUDGE_API_KEY
sanitize_copy "$RAW_DIR/check.raw.log" "$SANITIZED_DIR/check.log"
cat "$SANITIZED_DIR/check.log"
if [ "$check_rc" -ne 0 ]; then
  echo "harness2-lab: harness2-check failed (rc=$check_rc)" >&2
  exit 1
fi

# run: не падаем молча на judge/report — машинный отчёт нужен и при провале.
# Каждая команда получает только свои credentials: solver — solver-ключ,
# judge — judge-ключ, upstream report не вызывает моделей.
set +e
export NVIDIA_API_KEY="$SOLVER_KEY_VALUE"
harness2 --bench jb --k "$K" --mode parallel \
  --only-domains "$DOMAIN" --max-tasks "$MAX_TASKS" \
  "${SEED_ARGS[@]}" \
  > "$RAW_DIR/solver.raw.log" 2>&1
run_rc=$?
unset NVIDIA_API_KEY
export HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE"
harness2-judge --bench jb --k "$K" --mode parallel \
  "${SEED_ARGS[@]}" \
  > "$RAW_DIR/judge.raw.log" 2>&1
judge_rc=$?
unset HARNESS2_JUDGE_API_KEY
harness2-report --bench jb --k "$K" --mode parallel \
  "${SEED_ARGS[@]}" \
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
min_env NVIDIA_API_KEY="$SOLVER_KEY_VALUE" \
  HARNESS2_JUDGE_API_KEY="$JUDGE_KEY_VALUE" -- \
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
status="$(min_env -- python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$SANITIZED_DIR/harness2-report.json")"
graded="$(min_env -- python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["graded"])' "$SANITIZED_DIR/harness2-report.json")"

if [ "$run_rc" -ne 0 ] || [ "$judge_rc" -ne 0 ] || [ "$report_rc" -ne 0 ]; then
  echo "harness2-lab: command failure (run_rc=$run_rc judge_rc=$judge_rc report_rc=$report_rc); refusing success" >&2
  exit 1
fi
if [ "$status" != "success" ] || [ "$graded" -lt 1 ]; then
  echo "harness2-lab: status=$status graded=$graded (run_rc=$run_rc judge_rc=$judge_rc report_rc=$report_rc)" >&2
  exit 1
fi
