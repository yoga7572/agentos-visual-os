#!/usr/bin/env bash
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_ROOT="${AGENTOS_RUNTIME_ROOT:-$HOME/Library/Application Support/agentOS/cockpit}"
ENGINE_SOURCE="${AGENTOS_ENGINE_SOURCE:-$HOME/agentos-engine}"
PLATFORM_SOURCE="${AGENTOS_PLATFORM_SOURCE:-$ROOT/var/platform}"
PLATFORM_TARGET="${AGENTOS_PLATFORM_TARGET:-$HOME/.agentos/platform}"
MIGRATION_RECEIPT="${AGENTOS_PLATFORM_MIGRATION_RECEIPT:-$HOME/.agentos/platform-migration-receipt.json}"

if [[ "${1:-}" != "--stage" || "${AGENTOS_STAGE_APPROVED:-}" != "YES" ]]; then
  echo "This stages a launchd-safe runtime outside Desktop; it does not load a LaunchAgent." >&2
  echo "Review the script, then run: AGENTOS_STAGE_APPROVED=YES $0 --stage" >&2
  exit 3
fi

if [[ -L "$PLATFORM_SOURCE" || -L "$PLATFORM_TARGET" ]]; then
  echo "Platform state roots cannot be symlinks." >&2
  exit 5
fi
for state_root in "$PLATFORM_SOURCE" "$PLATFORM_TARGET"; do
  if [[ -d "$state_root" && -n "$(find "$state_root" -type l -print -quit)" ]]; then
    echo "Platform state contains a symlink and cannot be staged safely: $state_root" >&2
    exit 5
  fi
done

mkdir -p "$RUNTIME_ROOT" "$HOME/.agentos/logs"
migration_status="initialized-empty"
if [[ -d "$PLATFORM_SOURCE" && -n "$(find "$PLATFORM_SOURCE" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
  if [[ ! -d "$PLATFORM_TARGET" || -z "$(find "$PLATFORM_TARGET" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]]; then
    mkdir -p "$PLATFORM_TARGET"
    rsync -a "$PLATFORM_SOURCE/" "$PLATFORM_TARGET/"
    migration_status="copied-source-to-launchd-root"
  else
    state_diff="$(rsync -rcni --delete "$PLATFORM_SOURCE/" "$PLATFORM_TARGET/")"
    if [[ -n "$state_diff" ]]; then
      echo "Platform state roots differ; refusing to overwrite or merge either history." >&2
      echo "Source: $PLATFORM_SOURCE" >&2
      echo "Target: $PLATFORM_TARGET" >&2
      exit 6
    fi
    migration_status="already-identical"
  fi
elif [[ -d "$PLATFORM_TARGET" && -n "$(find "$PLATFORM_TARGET" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
  migration_status="preserved-existing-launchd-root"
else
  mkdir -p "$PLATFORM_TARGET"
fi

goal_count=0
if [[ -d "$PLATFORM_TARGET/goals" ]]; then
  for goal_dir in "$PLATFORM_TARGET"/goals/g-*; do
    [[ -d "$goal_dir" ]] && goal_count=$((goal_count + 1))
  done
fi
mkdir -p "$(dirname "$MIGRATION_RECEIPT")"
printf '{\n  "schema_version": "agentos.platform-migration.v1",\n  "source": "%s",\n  "target": "%s",\n  "status": "%s",\n  "goal_count": %d\n}\n' \
  "$PLATFORM_SOURCE" "$PLATFORM_TARGET" "$migration_status" "$goal_count" > "$MIGRATION_RECEIPT"

for path in executor server web ops; do
  rsync -a --exclude '__pycache__' "$ROOT/$path/" "$RUNTIME_ROOT/$path/"
done
if [[ ! -f "$ENGINE_SOURCE/plan-compile.js" ]]; then
  echo "AgentOS engine source is unavailable: $ENGINE_SOURCE" >&2
  exit 4
fi
mkdir -p "$RUNTIME_ROOT/engine"
rsync -a --exclude '.git' --exclude 'node_modules' --exclude 'var' "$ENGINE_SOURCE/" "$RUNTIME_ROOT/engine/"
for file in cockpit.sh run.sh requirements.txt approvals.yml; do
  cp "$ROOT/$file" "$RUNTIME_ROOT/$file"
done
chmod +x "$RUNTIME_ROOT/cockpit.sh" "$RUNTIME_ROOT/run.sh"

QMD_BIN="$(command -v qmd || true)"
NODE_BIN="$(command -v node || true)"
if [[ -n "$QMD_BIN" && -n "$NODE_BIN" ]]; then
  mkdir -p "$RUNTIME_ROOT/bin"
  printf '#!/usr/bin/env bash\nexec %q %q "$@"\n' "$NODE_BIN" "$QMD_BIN" > "$RUNTIME_ROOT/bin/qmd"
  chmod +x "$RUNTIME_ROOT/bin/qmd"
else
  echo "QMD/node not found; Wiki and project vector search will stay unavailable in launchd." >&2
fi

if [[ ! -x "$RUNTIME_ROOT/.venv/bin/python" ]]; then
  python3 -m venv "$RUNTIME_ROOT/.venv"
fi
"$RUNTIME_ROOT/.venv/bin/python" -m pip install -r "$RUNTIME_ROOT/requirements.txt"

echo "Runtime staged at: $RUNTIME_ROOT"
echo "The plan compiler was staged outside Desktop at: $RUNTIME_ROOT/engine"
echo "A launchd-safe QMD wrapper was staged when local node/qmd were available."
echo "Platform state migration: $migration_status ($goal_count goals)"
echo "Platform state target: $PLATFORM_TARGET"
echo "Migration receipt: $MIGRATION_RECEIPT"
echo "No LaunchAgent was installed or loaded. Review ops/com.lambsmall.agentos-cockpit.plist next."
