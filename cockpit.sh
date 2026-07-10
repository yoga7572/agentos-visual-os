#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

export PYTHONDONTWRITEBYTECODE=1
export AGENTOS_PLATFORM_ROOT="${AGENTOS_PLATFORM_ROOT:-$ROOT/var/platform}"
export AGENTOS_EXECUTOR_PORT="${AGENTOS_EXECUTOR_PORT:-6891}"
export AVOS_PORT="${AVOS_PORT:-6890}"
export AGENTOS_RUNS_ROOTS="${AGENTOS_RUNS_ROOTS:-$HOME/agentos-engine:$AGENTOS_PLATFORM_ROOT}"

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
