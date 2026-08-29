# Reproduction Setup on a New Server

This document is the migration checklist for running `EmpaAva_System` on a
new experiment server after cloning from GitHub.

Important: GitHub contains the source code, UI assets, scripts, and docs. It
does not directly commit local virtual environments, Apptainer containers,
downloaded model checkpoints, avatar point clouds, runtime cache, secrets,
uploads, or generated outputs. Large non-rebuildable runtime assets are
published as GitHub Release artifacts; Python virtual environments are rebuilt
from the repository requirements files.

## Runtime Asset Release

The full Booth and worker chain needs a separate runtime asset bundle. On a new
server, restore it after cloning:

```bash
cd "$AVATAR_SYSTEM_ROOT"
python3 scripts/preflight_migration.py --mode source
# Review THIRD_PARTY_LICENSES.md before acknowledging the mixed model licenses.
AVATAR_ACCEPT_RUNTIME_LICENSES=1 bash scripts/download_runtime_assets.sh
```

By default the script downloads GitHub Release assets from:

```text
repo: 1114531938/EmpaAva_System
tag:  runtime-assets-2026-07-01
```

Override these if a newer Release is published:

```bash
export AVATAR_RUNTIME_REPO=1114531938/EmpaAva_System
export AVATAR_RUNTIME_RELEASE_TAG=runtime-assets-2026-07-01
AVATAR_ACCEPT_RUNTIME_LICENSES=1 bash scripts/download_runtime_assets.sh
```

The release is hosted in `EmpaAva_System`, but its split archives retain the
legacy `avatar-system-full-runtime-assets` filename. The downloader detects all
archive prefixes from the signed checksum list instead of guessing the name.
To verify only the small release metadata without downloading the archives:

```bash
AVATAR_ACCEPT_RUNTIME_LICENSES=1 AVATAR_RUNTIME_VERIFY_RELEASE_ONLY=1 \
  bash scripts/download_runtime_assets.sh
```

The restore script verifies `sha256sums.txt`, extracts the split `tar.zst`
archive into the repository root, and checks the required model/container/avatar
paths for the 7862 Booth stack and workers 8788-8792. It does not rebuild Python
environments by default, keeping the long download and build phases separate.

The July 1 runtime Release currently has a base archive plus
`avatar-system-full-runtime-assets-patch1`. The download script uses
`sha256sums.patch1.txt` by default so both archives are restored in order. To
force an older checksum file:

```bash
AVATAR_ACCEPT_RUNTIME_LICENSES=1 AVATAR_RUNTIME_SHA_FILE=sha256sums.txt \
  bash scripts/download_runtime_assets.sh
```

To combine asset restoration and venv creation explicitly:

```bash
AVATAR_ACCEPT_RUNTIME_LICENSES=1 AVATAR_RUNTIME_REBUILD_VENVS=1 \
  bash scripts/download_runtime_assets.sh
```

To rebuild environments later:

```bash
bash scripts/rebuild_runtime_venvs.sh
```

To publish the runtime bundle from the original server:

```bash
cd /opt/empaava
export GH_TOKEN=...   # GitHub token with repo contents/release permission
bash scripts/publish_runtime_assets.sh
```

Without `GH_TOKEN` or `GITHUB_TOKEN`, the publish script still creates local
split artifacts under `runtime/release_assets/runtime-assets-2026-07-01/`.
The publish script intentionally excludes Python virtual environment directories
because they are machine-specific and can be recreated with
`scripts/rebuild_runtime_venvs.sh`.

If the repository filesystem has a small quota, write temporary publish files to
local scratch space:

```bash
AVATAR_RUNTIME_OUT_DIR=/tmp/avatar_runtime_release/runtime-assets-2026-07-01 \
  bash scripts/publish_runtime_assets.sh
```

## 1. Verify the GitHub Source Snapshot

On the original server, the repository remote is:

```bash
git remote -v
# origin https://github.com/1114531938/EmpaAva_System.git
```

Before moving to another server, the source tree should be clean after commit
and push:

```bash
cd /opt/empaava
git fetch origin --prune
git status --short --branch
git log --oneline --decorate --left-right --cherry-pick main...origin/main
```

Expected after a successful push:

```text
## main...origin/main
```

No `M`, `??`, ahead, or behind lines should remain. The command below should
print nothing:

```bash
git ls-files -o --exclude-standard
```

Ignored files are not uploaded. Check them explicitly when reproducing the full
runtime:

```bash
git status --porcelain=v1 --ignored=matching
```

## 2. Clone on the New Server

Choose a stable installation directory first. The examples below use
`/opt/empaava`:

```bash
export AVATAR_SYSTEM_ROOT=/opt/empaava
git clone https://github.com/1114531938/EmpaAva_System.git "$AVATAR_SYSTEM_ROOT"
cd "$AVATAR_SYSTEM_ROOT"
```

If the new server uses a different path, set these variables in every shell or
service that starts the system:

```bash
export AVATAR_SYSTEM_ROOT=/your/path/EmpaAva_System
export PROJECT_ROOT="$AVATAR_SYSTEM_ROOT"
```

Then create a local runtime env file:

```bash
cp config/runtime.env.example config/runtime.env
chmod 600 config/runtime.env
```

Edit at least these values if the path or API provider differs:

```text
AVATAR_SYSTEM_ROOT=/your/path/EmpaAva_System
PROJECT_ROOT=/your/path/EmpaAva_System
DEPB_ROOT=/your/path/EmpaAva_System/apps/booth
OPENAI_API_KEY=
OPENAI_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=liquid/lfm-2.5-1.2b-instruct:free
```

Load the file before starting services:

```bash
set -a
source config/runtime.env
set +a
```

## 3. System Packages

Install these outside Python. The runtime builder requires Python 3.10 for the
main services, Python 3.9 for DEEPTalk, and Python 3.8 for AvaMERG, all with
`venv` support. Override their command paths when necessary:

```bash
# Ubuntu example
sudo apt-get update
sudo apt-get install -y \
  git curl build-essential ffmpeg zstd python3-venv python3-dev \
  libegl1 libegl-mesa0 libgles2
```

For the full GPU pipeline, the server also needs:

```text
NVIDIA driver compatible with the host GPU
CUDA runtime compatible with the Python wheels and container
Apptainer/Singularity with GPU support
```

The startup script defaults to:

```text
AVATAR_CONTAINER=$AVATAR_SYSTEM_ROOT/runtime/containers/gaussianav_jammy
AVATAR_FFMPEG=$AVATAR_SYSTEM_ROOT/runtime/cache/bin/ffmpeg
AVATAR_FFPROBE=$AVATAR_SYSTEM_ROOT/runtime/cache/bin/ffprobe
```

If you use system FFmpeg instead of the cached binaries:

```bash
export AVATAR_FFMPEG=/usr/bin/ffmpeg
export AVATAR_FFPROBE=/usr/bin/ffprobe
export DEPB_FFMPEG=/usr/bin/ffmpeg
```

## 4. Python Environments

The current scripts expect component-specific environments at these paths:

```text
runtime/cache/venvs/web
runtime/cache/venvs/perception
runtime/cache/venvs/deeptalk
integrations/avamerg/.avamerg38
integrations/emotivoice/.EmotiVoice
integrations/gaussian_avatar/.GSavatar_glibc
```

Create or repair all runtime Python environments with:

```bash
bash scripts/rebuild_runtime_venvs.sh
```

The script uses Python 3.10 for web, perception, EmotiVoice, and GaussianAvatar,
Python 3.9 for DEEPTalk, and Python 3.8 for AvaMERG. Override interpreters when
needed:

```bash
AVATAR_PYTHON310=/usr/bin/python3.10 \
AVATAR_PYTHON39=/usr/bin/python3.9 \
AVATAR_PYTHON38=/usr/bin/python3.8 \
  bash scripts/rebuild_runtime_venvs.sh
```

To recreate existing environments from scratch:

```bash
AVATAR_REBUILD_VENVS_FORCE=1 bash scripts/rebuild_runtime_venvs.sh
```

Before starting services, verify that host and container environments can
actually import their CUDA dependencies:

```bash
bash scripts/verify_runtime_imports.sh
```

If binary CUDA packages fail, recreate each environment with the exact PyTorch
and CUDA wheel versions supported by the new server.

## 5. Runtime Directories

Create the local runtime directories:

```bash
mkdir -p \
  runtime/cache/hf \
  runtime/cache/modelscope \
  runtime/cache/xdg \
  runtime/cache/nltk_data \
  runtime/cache/bin \
  runtime/containers \
  runtime/data \
  runtime/outputs \
  runtime/tmp
```

Recommended cache variables:

```bash
export HF_HOME="$AVATAR_SYSTEM_ROOT/runtime/cache/hf"
export MODELSCOPE_CACHE="$AVATAR_SYSTEM_ROOT/runtime/cache/modelscope"
export XDG_CACHE_HOME="$AVATAR_SYSTEM_ROOT/runtime/cache/xdg"
export NLTK_DATA="$AVATAR_SYSTEM_ROOT/runtime/cache/nltk_data"
```

## 6. Required External Assets

Restore these ignored assets from backup or download them again. The full
pipeline will not run from a plain GitHub clone without them.

### 6.1 Apptainer Container

Current expected path:

```text
runtime/containers/gaussianav_jammy
```

Current local size observed: about `10G`.

The script runs containerized workers with:

```bash
apptainer exec --nv \
  -B "$AVATAR_SYSTEM_ROOT:$AVATAR_SYSTEM_ROOT" \
  "$AVATAR_SYSTEM_ROOT/runtime/containers/gaussianav_jammy" \
  bash -lc "..."
```

The launcher binds the current project root automatically. Add other mounts
only when assets live outside the repository:

```bash
export APPTAINER_FLAGS="--nv -B /your/path:/your/path"
```

### 6.2 FFmpeg

Current expected paths:

```text
runtime/cache/bin/ffmpeg
runtime/cache/bin/ffprobe
```

You can instead set `AVATAR_FFMPEG`, `AVATAR_FFPROBE`, and `DEPB_FFMPEG` to
system binaries.

### 6.3 Perception Models

Whisper small:

```text
runtime/cache/xdg/whisper/small.pt
```

Current local size observed: about `462M`.

ModelScope emotion2vec plus seed:

```text
runtime/cache/modelscope/models/iic/emotion2vec_plus_seed/
```

Current local size observed: about `1.1G`.

DEEPTalk also uses a finetuned emotion2vec checkpoint:

```text
integrations/deeptalk/DEE/models/emo2vec/checkpoint/emotion2vec_base.pt
```

Current local size observed: about `1.1G`.

### 6.4 AvaMERG Checkpoints

Current expected directory:

```text
integrations/avamerg/ckpt/
```

Current local size observed: about `18G`.

Important files include:

```text
integrations/avamerg/ckpt/pretrained_ckpt/imagebind_ckpt/huge/imagebind_huge.pth
integrations/avamerg/ckpt/pretrained_ckpt/vicuna_ckpt/7b_v0/
```

### 6.5 EmotiVoice Assets

Current expected checkpoint directory:

```text
integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/
```

Current local size observed: about `1.4G`.

Important files:

```text
integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/g_00140000
integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/do_00140000
```

The worker is started with:

```text
--logdir prompt_tts_open_source_joint --config_folder config/joint --checkpoint g_00140000
```

SimBERT assets:

```text
integrations/emotivoice/WangZeJun/simbert-base-chinese/
```

### 6.6 DEEPTalk Checkpoints

Current expected paths:

```text
integrations/deeptalk/DEE/checkpoint/DEE.pt
integrations/deeptalk/DEEPTalk/checkpoint/DEEPTalk/DEEPTalk.pth
integrations/deeptalk/DEEPTalk/checkpoint/TH-VQVAE/TH-VQVAE.pth
integrations/deeptalk/FER/checkpoint/FER.pth
```

Current local sizes observed:

```text
DEE.pt        about 642M
DEEPTalk.pth  about 1.1G
TH-VQVAE.pth about 12M
FER.pth      about 5.4M
```

On the old server these were symlinks to files outside the repository. The
runtime release restores real files at the expected paths on a new server.

### 6.7 Gaussian Avatar Media

Current expected directory:

```text
integrations/gaussian_avatar/media/
```

Current local size observed: about `69M`.

Each runnable avatar needs at least:

```text
integrations/gaussian_avatar/media/<avatar_id>/point_cloud.ply
integrations/gaussian_avatar/media/<avatar_id>/flame_param.npz
```

Observed local avatar IDs include:

```text
306
1001
2001
2001_2
2002
2003
```

The default pipeline avatar is `306`.

Gaussian FLAME assets:

```text
integrations/gaussian_avatar/flame_model/assets/
```

Current local size observed: about `53M`.

### 6.8 VHAP Assets

Current expected directory:

```text
integrations/vhap/asset/
```

Current local size observed: about `102M`.

Important FLAME files:

```text
integrations/vhap/asset/flame/flame2023.pkl
integrations/vhap/asset/flame/FLAME_masks.pkl
integrations/vhap/asset/flame/landmark_embedding_with_eyes.npy
integrations/vhap/asset/flame/tex_mean_painted.png
integrations/vhap/asset/flame/uv_masks.npz
```

## 7. Path Configuration

Primary config file:

```text
src/avatar_system/pipeline_config.yaml
```

Most paths are written as `${PROJECT_ROOT}/...`. The config loader resolves
`PROJECT_ROOT` from the runtime environment. Make sure this points to the new
clone directory.

Key defaults:

```text
paths.perception_root       ${PROJECT_ROOT}/integrations/perception
paths.avamerg_root          ${PROJECT_ROOT}/integrations/avamerg
paths.emotivoice_root       ${PROJECT_ROOT}/integrations/emotivoice
paths.deeptalk_root         ${PROJECT_ROOT}/integrations/deeptalk/DEEPTalk
paths.gaussian_root         ${PROJECT_ROOT}/integrations/gaussian_avatar
paths.gaussian_container_image ${PROJECT_ROOT}/runtime/containers/gaussianav_jammy
runtime.run_root            ${PROJECT_ROOT}/runtime/outputs
```

If you move the repository, do not edit many files by hand first. Prefer:

```bash
export AVATAR_SYSTEM_ROOT=/new/path/EmpaAva_System
export PROJECT_ROOT="$AVATAR_SYSTEM_ROOT"
```

Then only adjust `config/runtime.env` for persistent service use.

## 8. Service Ports

Default ports:

```text
7861  Main FastAPI studio UI
7862  Booth / 3DEPB UI
8788  EmotiVoice TTS worker
8789  AvaMERG worker
8790  DEEPTalk worker
8791  Perception worker
8792  Gaussian render worker
```

Keep worker ports bound to `127.0.0.1` unless you intentionally expose them
behind a firewall or reverse proxy.

## 9. Start and Verify

Check the script entrypoints:

```bash
bash scripts/avatar.sh --help
```

Start the full Booth stack. By default it auto-starts workers:

```bash
bash scripts/avatar.sh booth
```

This resident-worker mode requires more than 32 GB VRAM in the current model
set. AvaMERG alone uses about 31 GB. On a 32 GB GPU, use the sequential full
pipeline instead; it executes the same stages without keeping all workers in
memory at once:

```bash
bash scripts/avatar.sh service booth stop || true
DEPB_AUTO_START_WORKERS=0 bash scripts/run_example.sh
```

Or start workers manually:

```bash
export DEPB_AUTO_START_WORKERS=0
bash scripts/avatar.sh worker tts
bash scripts/avatar.sh worker avamerg
bash scripts/avatar.sh worker deeptalk
bash scripts/avatar.sh worker perception
bash scripts/avatar.sh worker gaussian
bash scripts/avatar.sh booth
```

Health checks:

```bash
curl -fsS http://127.0.0.1:7862/
curl -fsS http://127.0.0.1:8788/health
curl -fsS http://127.0.0.1:8789/health
curl -fsS http://127.0.0.1:8790/health
curl -fsS http://127.0.0.1:8791/health
curl -fsS http://127.0.0.1:8792/health
```

Run a CLI smoke test:

```bash
PYTHONPATH=src "$AVATAR_SYSTEM_ROOT/runtime/cache/venvs/deeptalk/bin/python" -m avatar_system.pipeline.cli \
  --input_wav "$AVATAR_SYSTEM_ROOT/integrations/perception/data/demo_wavs/sample_dialog_02.wav" \
  --avatar_id 306 \
  --tts_speaker_id 6224 \
  --background study \
  --config "$AVATAR_SYSTEM_ROOT/src/avatar_system/pipeline_config.yaml"
```

The sample WAV above is an ignored local demo asset. If it is not restored on
the new server, replace `--input_wav` with any valid local WAV file.

Successful runs write:

```text
runtime/outputs/<run_id>/state.json
runtime/outputs/<run_id>/manifest.json
runtime/outputs/<run_id>/artifacts/manifest.json
runtime/outputs/<run_id>/artifacts/final_video.mp4
```

## 10. Troubleshooting

If a worker cannot find Python:

```bash
ls -l runtime/cache/venvs/web/bin/python
ls -l runtime/cache/venvs/perception/bin/python
ls -l runtime/cache/venvs/deeptalk/bin/python
ls -l integrations/avamerg/.avamerg38/bin/python
ls -l integrations/emotivoice/.EmotiVoice/bin/python
ls -l integrations/gaussian_avatar/.GSavatar_glibc/bin/python
```

If DEEPTalk fails to load checkpoints:

```bash
ls -lhL \
  integrations/deeptalk/DEE/checkpoint/DEE.pt \
  integrations/deeptalk/DEEPTalk/checkpoint/DEEPTalk/DEEPTalk.pth \
  integrations/deeptalk/DEEPTalk/checkpoint/TH-VQVAE/TH-VQVAE.pth \
  integrations/deeptalk/FER/checkpoint/FER.pth
```

If Gaussian rendering fails for the default avatar:

```bash
ls -lh \
  integrations/gaussian_avatar/media/306/point_cloud.ply \
  integrations/gaussian_avatar/media/306/flame_param.npz
```

If TTS fails to find the checkpoint:

```bash
ls -lh integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/g_00140000
```

If perception downloads models again, confirm cache paths:

```bash
echo "$XDG_CACHE_HOME"
echo "$MODELSCOPE_CACHE"
ls -lh runtime/cache/xdg/whisper/small.pt
ls -lh runtime/cache/modelscope/models/iic/emotion2vec_plus_seed/model.pt
```

If the container needs an asset outside the project path, add that bind:

```bash
export APPTAINER_FLAGS="--nv -B /external/assets:/external/assets"
```

The project root itself is bound automatically by the launchers.
