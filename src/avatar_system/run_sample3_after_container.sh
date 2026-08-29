#!/usr/bin/env bash
set -euo pipefail

if [[ ! -x /usr/bin/python3.10 ]]; then
  echo "python3.10 was not found. Enter the gaussianav_jammy container first, then rerun this script." >&2
  exit 1
fi

if [[ -z "${OPENAI_API_KEY:-}" ]]; then
  echo "OPENAI_API_KEY is not set. Export it before running the agent." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${AVATAR_SYSTEM_ROOT:-$(cd "$SCRIPT_DIR/../.." && pwd)}"

export HF_HOME="$ROOT/runtime/cache/hf"
export XDG_CACHE_HOME="$ROOT/runtime/cache/xdg"
export MODELSCOPE_CACHE="$ROOT/runtime/cache/modelscope"
export OPENAI_BASE_URL="${OPENAI_BASE_URL:-https://openrouter.ai/api/v1}"
export LLM_MODEL="${LLM_MODEL:-liquid/lfm-2.5-1.2b-instruct:free}"

mkdir -p "$HF_HOME" "$XDG_CACHE_HOME" "$MODELSCOPE_CACHE"

export PYTHONPATH="$ROOT/src:${PYTHONPATH:-}"

cd "$ROOT"
/usr/bin/python3.10 -m avatar_system.pipeline.cli \
  --input_wav "$ROOT/integrations/perception/data/demo_wavs/sample3.wav" \
  --avatar_id 306 \
  --config "$ROOT/src/avatar_system/pipeline_config.yaml" \
  "$@"
