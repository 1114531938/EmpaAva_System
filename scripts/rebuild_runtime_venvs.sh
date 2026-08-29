#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${AVATAR_SYSTEM_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
FORCE="${AVATAR_REBUILD_VENVS_FORCE:-0}"
PLAN_ONLY="${AVATAR_VENV_PLAN_ONLY:-0}"
MARKER_NAME=".empaava-venv-origin"

if [[ ! -f "$ROOT/README.md" || ! -f "$ROOT/scripts/avatar.sh" ]]; then
  echo "Refusing to rebuild: AVATAR_SYSTEM_ROOT is not an EmpaAva checkout: $ROOT" >&2
  exit 1
fi
ROOT="$(cd "$ROOT" && pwd -P)"

venv_exists() {
  [[ -x "$1/bin/python" ]]
}

is_true() {
  [[ "$1" == "1" || "$1" == "true" || "$1" == "yes" ]]
}

make_venv() {
  local name="$1"
  local python_bin="$2"
  local venv_dir="$3"
  local req_file="$4"

  if ! command -v "$python_bin" >/dev/null 2>&1; then
    echo "Missing Python interpreter for $name: $python_bin" >&2
    exit 1
  fi
  if [[ ! -f "$ROOT/$req_file" ]]; then
    echo "Missing requirements file for $name: $req_file" >&2
    exit 1
  fi

  case "$venv_dir" in
    "$ROOT/runtime/cache/venvs/"*|\
    "$ROOT/integrations/avamerg/.avamerg38"|\
    "$ROOT/integrations/emotivoice/.EmotiVoice"|\
    "$ROOT/integrations/gaussian_avatar/.GSavatar_glibc") ;;
    *)
      echo "Refusing to replace unexpected venv path: $venv_dir" >&2
      exit 1
      ;;
  esac
  if [[ -L "$venv_dir" ]]; then
    echo "Refusing to replace symlinked venv path: $venv_dir" >&2
    exit 1
  fi

  local python_path requirements_sha expected_signature marker_path
  python_path="$(command -v "$python_bin")"
  requirements_sha="$(sha256sum "$ROOT/$req_file" | awk '{print $1}')"
  expected_signature="$(printf 'root=%s\npython=%s\nrequirements=%s\nrequirements_sha256=%s\n' \
    "$ROOT" "$python_path" "$req_file" "$requirements_sha")"
  marker_path="$venv_dir/$MARKER_NAME"

  if venv_exists "$venv_dir" && ! is_true "$FORCE"; then
    if [[ -f "$marker_path" && "$(cat "$marker_path")" == "$expected_signature" ]]; then
      echo "Using current $name venv: $venv_dir"
      return
    fi
    echo "Rebuilding moved or stale $name venv: $venv_dir"
  fi

  if is_true "$PLAN_ONLY"; then
    echo "[plan] $name: $python_bin -> $venv_dir using $req_file"
    return
  fi

  echo "Creating $name venv: $venv_dir"
  rm -rf -- "$venv_dir"
  mkdir -p "$(dirname "$venv_dir")"
  "$python_bin" -m venv "$venv_dir"
  "$venv_dir/bin/python" -m pip install -U pip setuptools wheel
  "$venv_dir/bin/python" -m pip install -r "$ROOT/$req_file"
  printf '%s\n' "$expected_signature" >"$marker_path"
}

PYTHON310="${AVATAR_PYTHON310:-${AVATAR_PYTHON3:-python3.10}}"
PYTHON39="${AVATAR_PYTHON39:-python3.9}"
PYTHON38="${AVATAR_PYTHON38:-python3.8}"

make_venv "web" "$PYTHON310" \
  "$ROOT/runtime/cache/venvs/web" \
  "apps/web/requirements.txt"

make_venv "perception" "$PYTHON310" \
  "$ROOT/runtime/cache/venvs/perception" \
  "integrations/perception/env/requirements_whisper_stage1.txt"

make_venv "deeptalk" "$PYTHON39" \
  "$ROOT/runtime/cache/venvs/deeptalk" \
  "integrations/deeptalk/requirements.runtime.txt"

make_venv "avamerg" "$PYTHON38" \
  "$ROOT/integrations/avamerg/.avamerg38" \
  "integrations/avamerg/requirements.txt"

make_venv "emotivoice" "$PYTHON310" \
  "$ROOT/integrations/emotivoice/.EmotiVoice" \
  "integrations/emotivoice/requirements.txt"

make_venv "gaussian_avatar" "$PYTHON310" \
  "$ROOT/integrations/gaussian_avatar/.GSavatar_glibc" \
  "integrations/gaussian_avatar/requirements.runtime.txt"

if is_true "$PLAN_ONLY"; then
  echo "Runtime Python environment plan is valid; no environments were changed."
else
  echo "Runtime Python environments are ready."
fi
