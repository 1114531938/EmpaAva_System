#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="${AVATAR_SYSTEM_ROOT:-/workspace/EmpaAva_System}"
ENV_FILE="${AVATAR_ENV_FILE:-$ROOT/config/runtime.env}"

if [[ ! -f "$ROOT/README.md" || ! -f "$ROOT/scripts/avatar.sh" ]]; then
  echo "EmpaAva checkout not found at AVATAR_SYSTEM_ROOT=$ROOT" >&2
  exit 1
fi
ROOT="$(cd "$ROOT" && pwd -P)"

# A RunPod secret injected into the container must win over an empty or stale
# local env file. Keep it only in process memory.
INJECTED_OPENAI_API_KEY="${OPENAI_API_KEY:-}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi
if [[ -n "$INJECTED_OPENAI_API_KEY" ]]; then
  export OPENAI_API_KEY="$INJECTED_OPENAI_API_KEY"
fi
unset INJECTED_OPENAI_API_KEY

export AVATAR_SYSTEM_ROOT="$ROOT"
export PROJECT_ROOT="$ROOT"
export DEPB_ROOT="${DEPB_ROOT:-$ROOT/apps/booth}"
export AVATAR_EXECUTION_MODE="${AVATAR_EXECUTION_MODE:-direct}"

if [[ "$AVATAR_EXECUTION_MODE" != "direct" ]]; then
  echo "RunPod startup expects AVATAR_EXECUTION_MODE=direct" >&2
  exit 2
fi
if [[ -z "${OPENAI_API_KEY:-}" ]]; then
  echo "OPENAI_API_KEY is required for the complete EmpaAva chain" >&2
  exit 2
fi

python3 "$ROOT/scripts/preflight_migration.py" --root "$ROOT" --mode source
python3 "$ROOT/scripts/preflight_migration.py" --root "$ROOT" --mode runtime
bash "$ROOT/scripts/verify_runtime_imports.sh"

cd "$ROOT"
exec bash "$ROOT/scripts/avatar.sh" booth
