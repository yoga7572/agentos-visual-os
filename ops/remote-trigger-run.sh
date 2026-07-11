#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE_ID="${AGENTOS_TEMPLATE_ID:-deep-research}"
PROJECT_ROOT="${AGENTOS_PROJECT_ROOT:-$ROOT}"
PARAMETERS_JSON="${AGENTOS_PARAMETERS_JSON:-}"

if [[ "${AGENTOS_REMOTE_TRIGGER_APPROVED:-}" != "YES" ]]; then
  echo "Remote template execution requires AGENTOS_REMOTE_TRIGGER_APPROVED=YES in the reviewed trigger preset." >&2
  exit 3
fi
case "$TEMPLATE_ID" in
  deep-research|adversarial-review|loop-until-dry) ;;
  *)
    echo "Template is not allowlisted for RemoteTrigger: $TEMPLATE_ID" >&2
    exit 4
    ;;
esac
if [[ -z "$PARAMETERS_JSON" || ${#PARAMETERS_JSON} -gt 32768 ]]; then
  echo "AGENTOS_PARAMETERS_JSON must be a bounded non-empty JSON object." >&2
  exit 5
fi

exec "$ROOT/agentos" run "$TEMPLATE_ID" \
  --project "$PROJECT_ROOT" \
  --params-json "$PARAMETERS_JSON" \
  --approve-plan
