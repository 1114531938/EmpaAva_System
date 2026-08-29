# RunPod Community RTX A6000 Deployment

This is the selected low-cost deployment target for EmpaAva. It keeps every
Perception, LLM, TTS, DEEPTalk, AvaMERG, FLAME, Gaussian, and export stage. It
does not use mock mode or `--no_llm`.

RunPod Pods are already Docker containers. Use EmpaAva's `direct` execution
mode instead of trying to nest the original Apptainer image. The separate
Python virtual environments continue to isolate the worker dependency sets.

## Cost and Purchase Gate

Use the live RunPod console as the final authority. The public advertised
starting price for a Community RTX A6000 is USD 0.33/hour. At that rate, 744
hours costs USD 245.52. A 200 GB volume disk and 40 GB container disk add about
USD 24/month while the Pod remains running, for an estimated USD 269.52 per
31-day month before card exchange-rate effects.

References:

- <https://www.runpod.io/gpu-models/rtx-a6000>
- <https://docs.runpod.io/accounts-billing/billing>
- <https://docs.runpod.io/pods/storage/types>

Do not buy a three- or six-month savings plan for a one-month deployment.
RunPod credit is non-refundable. Fund only the small approved test amount
first, run the acceptance test below, then add the approved monthly balance.

## 1. Create the Test Pod

On the deployment page select:

- Cloud: Community Cloud;
- GPU: one RTX A6000 with exactly 48 GB VRAM;
- host memory: at least 48 GB;
- vCPU: at least 8;
- container disk: 40 GB;
- volume disk: 200 GB, mounted at `/workspace`;
- billing: on-demand;
- image: an Ubuntu 22.04 CUDA development/PyTorch template;
- Pod name: `empaava-a6000-fulltest`.

Confirm the exact host price and stock before clicking Deploy. GPU billing
starts when the Pod is created. Do not expose worker ports 8788-8792 publicly.
Use RunPod's SSH/Jupyter connection only during setup; public service traffic
will later go through Cloudflare Tunnel to local port 7862.

Community Cloud has variable reliability. Its local volume disk survives a
normal stop but is tied to the original physical host and is deleted with the
Pod. Keep the Pod running for the requested always-on month and back up the
small irreplaceable database/uploads separately. See:
<https://docs.runpod.io/pods/choose-a-pod>.

## 2. Prepare `/workspace`

Connect to the Pod, then keep all source, environments, models, caches, and
outputs on the persistent volume:

```bash
cd /workspace
git clone https://github.com/1114531938/EmpaAva_System.git
cd /workspace/EmpaAva_System

export AVATAR_SYSTEM_ROOT=/workspace/EmpaAva_System
export PROJECT_ROOT="$AVATAR_SYSTEM_ROOT"
export DEPB_ROOT="$AVATAR_SYSTEM_ROOT/apps/booth"
export AVATAR_EXECUTION_MODE=direct

cp config/runtime.env.example config/runtime.env
chmod 600 config/runtime.env
sed -i 's#^AVATAR_SYSTEM_ROOT=.*#AVATAR_SYSTEM_ROOT=/workspace/EmpaAva_System#' config/runtime.env
sed -i 's#^PROJECT_ROOT=.*#PROJECT_ROOT=/workspace/EmpaAva_System#' config/runtime.env
sed -i 's#^DEPB_ROOT=.*#DEPB_ROOT=/workspace/EmpaAva_System/apps/booth#' config/runtime.env
sed -i 's#^AVATAR_EXECUTION_MODE=.*#AVATAR_EXECUTION_MODE=direct#' config/runtime.env
```

Inject `OPENAI_API_KEY` as a RunPod environment secret. Do not put it in
`config/runtime.env`, shell history, Git, an image layer, or a support log.
Keep these non-secret values in `config/runtime.env`:

```text
OPENAI_BASE_URL=https://openrouter.ai/api/v1
LLM_MODEL=liquid/lfm-2.5-1.2b-instruct:free
```

Install the required system packages and Python 3.10, 3.9, and 3.8 interpreters
with `venv` support. The Pod also needs Git/Git LFS, curl, build tools, FFmpeg,
zstd, EGL/GLES libraries, `nvidia-smi`, and a CUDA 11.7-compatible `nvcc` for
the Gaussian extensions. Record the commands chosen for the actual RunPod
template rather than assuming a package layout before the live image is known.

Run the read-only host checks before downloading 100 GB of assets:

```bash
cd /workspace/EmpaAva_System
set -a; source config/runtime.env; set +a
python3 scripts/preflight_migration.py --mode source
python3 scripts/preflight_migration.py --mode release
python3 scripts/preflight_migration.py --mode server --min-free-gb 140
```

## 3. Restore the Complete Runtime

Review `THIRD_PARTY_LICENSES.md` and the integration licenses. If the intended
use is permitted, restore the checksummed GitHub Release bundle and rebuild all
worker environments at their new `/workspace` paths:

```bash
cd /workspace/EmpaAva_System
set -a; source config/runtime.env; set +a
AVATAR_ACCEPT_RUNTIME_LICENSES=1 bash scripts/download_runtime_assets.sh
AVATAR_REBUILD_VENVS_FORCE=1 bash scripts/rebuild_runtime_venvs.sh
python3 scripts/preflight_migration.py --mode runtime
bash scripts/verify_runtime_imports.sh
```

Do not treat a source/UI smoke test as completion. The runtime check must see
the model checkpoints, avatar 306 point cloud and FLAME assets, and all six
Python environments.

## 4. Diagnose the Previous Gaussian OOM Safely

The previous V100 test proved that the temporary camera matrix was identical
to the normal OrbitCamera matrix, so the 130 TB allocation request cannot be
attributed to a fabricated camera alone. Before invoking the CUDA rasterizer,
load the real model, motion, FLAME state, and micro-expression weights and
inspect every rasterizer input:

```bash
cd /workspace/EmpaAva_System
set -a; source config/runtime.env; set +a
export PYTHONPATH="$AVATAR_SYSTEM_ROOT/integrations/gaussian_avatar:$AVATAR_SYSTEM_ROOT/src"

integrations/gaussian_avatar/.GSavatar_glibc/bin/python \
  scripts/diagnose_gaussian_frame.py \
  --point-path integrations/gaussian_avatar/media/306/point_cloud.ply \
  --motion-path integrations/gaussian_avatar/media/306/flame_param_from_sample_dialog_02_deeptalk.npz \
  --frame 0 \
  --report runtime/outputs/gaussian-frame-diagnostic.json
```

Exit status 0 means coordinates, scales, opacity, rotations, spherical-harmonic
features, camera transforms, projected radii, and the estimated tile-reference
budget are finite and below the guard. Only then exercise one real rasterized
frame:

```bash
integrations/gaussian_avatar/.GSavatar_glibc/bin/python \
  scripts/diagnose_gaussian_frame.py \
  --point-path integrations/gaussian_avatar/media/306/point_cloud.ply \
  --motion-path integrations/gaussian_avatar/media/306/flame_param_from_sample_dialog_02_deeptalk.npz \
  --frame 0 \
  --report runtime/outputs/gaussian-frame-render.json \
  --render-output runtime/outputs/gaussian-frame-000.png
```

If the guard exits 2, preserve its JSON report and fix the reported real input;
do not bypass the guard or disable a model stage.

## 5. Full-Chain Acceptance Test

Run the actual configured pipeline without `--no_llm` and without mock mode:

```bash
cd /workspace/EmpaAva_System
set -a; source config/runtime.env; set +a
test -n "$OPENAI_API_KEY"

bash scripts/avatar.sh agent \
  integrations/perception/data/demo_wavs/sample_dialog_02.wav \
  306
```

Acceptance requires authoritative evidence for every stage:

1. speech transcription and acoustic emotion output;
2. a real OpenRouter LLM response plan;
3. EmotiVoice WAV output;
4. DEEPTalk motion output;
5. AvaMERG/FLAME merged motion;
6. a real Gaussian-rendered MP4 with readable video and audio streams;
7. a final manifest whose paths exist and whose status is complete.

Record GPU peak memory, wall-clock time, output checksums, and worker logs. A
health endpoint alone is not proof that the full chain passed.

## 6. Always-On Service and Domain Cutover

After the acceptance test succeeds, configure the Pod's startup command to run:

```bash
bash /workspace/EmpaAva_System/deploy/runpod/start-empaava.sh
```

Then create a new Cloudflare Tunnel token, inject it as a secret, and route
`https://empaava.top/demo/` to `http://127.0.0.1:7862`. Do not reuse an exposed
or historical tunnel token and do not publish the worker ports.

Before changing the production route, verify from an external network that a
new conversation completes and its MP4 plays. Keep a maintenance response ready
for host outages. Back up at least:

```text
runtime/outputs/booth/booth.sqlite3
apps/booth/data/app.db
runtime/outputs/booth/uploads/
apps/booth/recordings/
apps/booth/exports/
runtime/outputs/booth/exports/
config/runtime.env (without secrets)
```

Never terminate the Pod until these irreplaceable paths are backed up. Stopping
the Pod releases the GPU but retains the local volume at the higher stopped
volume rate; restarting can fail if that physical host's A6000 has been rented
to someone else.
