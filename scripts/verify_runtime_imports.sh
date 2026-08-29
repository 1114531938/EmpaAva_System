#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${AVATAR_SYSTEM_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
CONTAINER="${AVATAR_CONTAINER:-$ROOT/runtime/containers/gaussianav_jammy}"
failures=0

if [[ ! -f "$ROOT/README.md" || ! -f "$ROOT/scripts/avatar.sh" ]]; then
  echo "Invalid AVATAR_SYSTEM_ROOT: $ROOT" >&2
  exit 1
fi
ROOT="$(cd "$ROOT" && pwd -P)"

check_host() {
  local name="$1"
  local python_bin="$2"
  local imports="$3"
  if [[ ! -x "$python_bin" ]]; then
    echo "[FAIL] $name: Python is missing: $python_bin" >&2
    failures=$((failures + 1))
    return
  fi
  if "$python_bin" -c "$imports"; then
    echo "[PASS] $name imports"
  else
    echo "[FAIL] $name imports" >&2
    failures=$((failures + 1))
  fi
}

check_runtime() {
  local name="$1"
  local python_bin="$2"
  local imports="$3"
  if [[ "${AVATAR_EXECUTION_MODE:-apptainer}" == "direct" ]]; then
    check_host "$name direct runtime" "$python_bin" "$imports"
    return
  fi
  if [[ "${AVATAR_EXECUTION_MODE:-apptainer}" != "apptainer" ]]; then
    echo "[FAIL] $name: AVATAR_EXECUTION_MODE must be apptainer or direct" >&2
    failures=$((failures + 1))
    return
  fi
  local -a flags=(--nv)
  if [[ -n "${APPTAINER_FLAGS:-}" ]]; then
    read -r -a flags <<<"$APPTAINER_FLAGS"
  fi
  if [[ ! -e "$CONTAINER" ]]; then
    echo "[FAIL] $name: Apptainer image is missing: $CONTAINER" >&2
    failures=$((failures + 1))
    return
  fi
  if apptainer exec "${flags[@]}" -B "$ROOT:$ROOT" "$CONTAINER" \
      "$python_bin" -c "$imports"; then
    echo "[PASS] $name container imports"
  else
    echo "[FAIL] $name container imports" >&2
    failures=$((failures + 1))
  fi
}

check_host \
  "web" \
  "$ROOT/runtime/cache/venvs/web/bin/python" \
  "import fastapi, multipart, uvicorn"

check_host \
  "deeptalk" \
  "$ROOT/runtime/cache/venvs/deeptalk/bin/python" \
  "import librosa, pytorch3d, torch; assert torch.cuda.is_available(), 'CUDA unavailable'"

check_runtime \
  "perception" \
  "$ROOT/runtime/cache/venvs/perception/bin/python" \
  "import funasr, modelscope, torch, whisper; assert torch.cuda.is_available(), 'CUDA unavailable'"

check_runtime \
  "avamerg" \
  "$ROOT/integrations/avamerg/.avamerg38/bin/python" \
  "import deepspeed, torch, transformers; assert torch.cuda.is_available(), 'CUDA unavailable'"

check_runtime \
  "emotivoice" \
  "$ROOT/integrations/emotivoice/.EmotiVoice/bin/python" \
  "import librosa, torch, torchaudio, transformers; assert torch.cuda.is_available(), 'CUDA unavailable'"

check_runtime \
  "gaussian_avatar" \
  "$ROOT/integrations/gaussian_avatar/.GSavatar_glibc/bin/python" \
  "import diff_gaussian_rasterization, nvdiffrast, simple_knn, torch, torchvision; assert torch.cuda.is_available(), 'CUDA unavailable'"

if [[ "$failures" -ne 0 ]]; then
  echo "Runtime import verification failed: $failures component(s)" >&2
  exit 1
fi

echo "All runtime Python environments can import their GPU dependencies."
