#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

export PYTHONDONTWRITEBYTECODE=1
exec "$ROOT/.venv/bin/python" -m uvicorn server.main:app --host 127.0.0.1 --port "${AVOS_PORT:-6890}"
