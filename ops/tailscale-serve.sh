#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-check}"
PANEL_PORT="${AVOS_PORT:-6890}"
EXECUTOR_PORT="${AGENTOS_EXECUTOR_PORT:-6891}"

if ! command -v tailscale >/dev/null 2>&1; then
  echo "tailscale is not installed. Install and sign in on the Mac and phone first." >&2
  exit 2
fi

if [[ "$MODE" == "check" ]]; then
  tailscale status
  echo
  echo "No Serve configuration was changed."
  echo "After reviewing ~/.agentos/cockpit.env, run with AGENTOS_REMOTE_APPROVED=YES:"
  echo "  AGENTOS_REMOTE_APPROVED=YES $0 apply"
  exit 0
fi

if [[ "$MODE" != "apply" || "${AGENTOS_REMOTE_APPROVED:-}" != "YES" ]]; then
  echo "Refusing to change Tailscale Serve without the explicit apply mode and AGENTOS_REMOTE_APPROVED=YES." >&2
  exit 3
fi

if [[ -z "${AGENTOS_PUBLIC_URL:-}" || -z "${AGENTOS_PUBLIC_ORIGINS:-}" ]]; then
  echo "AGENTOS_PUBLIC_URL and AGENTOS_PUBLIC_ORIGINS must be configured first." >&2
  exit 4
fi

# Tailscale authenticates the tailnet. /executor stays a separate sidecar path;
# neither Python service binds a LAN or public interface.
tailscale serve --bg --set-path=/executor "http://127.0.0.1:${EXECUTOR_PORT}"
tailscale serve --bg "http://127.0.0.1:${PANEL_PORT}"
tailscale serve status
