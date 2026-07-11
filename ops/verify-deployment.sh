#!/usr/bin/env bash
set -u

LABEL="com.lambsmall.agentos-cockpit"
DOMAIN="gui/$(id -u)"
LOG_ROOT="${AGENTOS_LOG_ROOT:-$HOME/.agentos/logs}"
failures=0

check() {
  local name="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf '%s=PASS\n' "$name"
  else
    printf '%s=FAIL\n' "$name"
    failures=$((failures + 1))
  fi
}

printf 'mode=read-only\n'
check launchagent_loaded launchctl print "$DOMAIN/$LABEL"
check bff_loopback curl --fail --silent --show-error --max-time 3 http://127.0.0.1:6890/api/overview
check sidecar_loopback curl --fail --silent --show-error --max-time 3 http://127.0.0.1:6891/health
check qmd_available qmd status
check tailscale_running tailscale status --json
check tailscale_serve_configured tailscale serve status --json

if [[ -f "$LOG_ROOT/cockpit.err.log" ]] && tail -n 200 "$LOG_ROOT/cockpit.err.log" | grep -Eqi 'Operation not permitted|permission denied|exit[^0-9]*126'; then
  printf 'launchd_tcc_or_exit126=FAIL\n'
  failures=$((failures + 1))
else
  printf 'launchd_tcc_or_exit126=NO_RECENT_MATCH\n'
fi

printf 'failures=%d\n' "$failures"
printf 'note=This script never loads launchd, applies Tailscale Serve, changes TCC, or sends ntfy notifications.\n'
exit "$failures"
