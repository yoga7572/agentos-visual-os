#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

ENV_FILE="${AGENTOS_ENV_FILE:-$HOME/.agentos/cockpit.env}"
if [[ -f "$ENV_FILE" ]]; then
  if [[ -L "$ENV_FILE" ]]; then
    echo "Refusing symlink runtime settings: $ENV_FILE" >&2
    exit 4
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" || "$line" == \#* ]] && continue
    key="${line%%=*}"
    value="${line#*=}"
    case "$key" in
      AGENTOS_PUBLIC_URL|AGENTOS_PUBLIC_ORIGINS|AGENTOS_TRUSTED_WRITE_NETWORKS|AGENTOS_NTFY_URL|AGENTOS_WIKI_ROOT|AGENTOS_WIKI_COLLECTION|AGENTOS_WIKI_STAGING_ROOT|AGENTOS_WIKI_GOAL_CONTEXT|AGENTOS_QMD_BIN|AGENTOS_DOCUMENT_SCAN_LIMIT|AGENTOS_DOCUMENT_INDEX_TIMEOUT_S|AGENTOS_DOCUMENT_INDEX_MAX_BYTES|AGENTOS_CLAUDE_BIN|AGENTOS_RECLAUDE_CA|AGENTOS_RECLAUDE_STATE|AGENTOS_CLAUDE_PROBE_TIMEOUT_S)
        export "$key=$value"
        ;;
      *)
        echo "Unknown runtime setting: $key" >&2
        exit 4
        ;;
    esac
  done < "$ENV_FILE"
fi

export PYTHONDONTWRITEBYTECODE=1
export AGENTOS_PLATFORM_ROOT="${AGENTOS_PLATFORM_ROOT:-$ROOT/var/platform}"
export AGENTOS_EXECUTOR_PORT="${AGENTOS_EXECUTOR_PORT:-6891}"
export AVOS_PORT="${AVOS_PORT:-6890}"
export AGENTOS_RUNS_ROOTS="${AGENTOS_RUNS_ROOTS:-${AGENTOS_ENGINE_ROOT:-$HOME/agentos-engine}:$AGENTOS_PLATFORM_ROOT}"
if [[ -z "${AGENTOS_QMD_BIN:-}" && -x "$ROOT/bin/qmd" ]]; then
  export AGENTOS_QMD_BIN="$ROOT/bin/qmd"
fi

"$ROOT/.venv/bin/python" -m uvicorn executor.main:app --host 127.0.0.1 --port "$AGENTOS_EXECUTOR_PORT" --timeout-graceful-shutdown 2 &
EXECUTOR_PID=$!
"$ROOT/.venv/bin/python" -m uvicorn server.main:app --host 127.0.0.1 --port "$AVOS_PORT" --timeout-graceful-shutdown 2 &
PANEL_PID=$!

cleanup() {
  kill "$EXECUTOR_PID" "$PANEL_PID" 2>/dev/null || true
  wait "$EXECUTOR_PID" "$PANEL_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "AgentOS cockpit: http://127.0.0.1:$AVOS_PORT"
echo "Executor sidecar: http://127.0.0.1:$AGENTOS_EXECUTOR_PORT/health"

while kill -0 "$EXECUTOR_PID" 2>/dev/null && kill -0 "$PANEL_PID" 2>/dev/null; do
  sleep 1
done
