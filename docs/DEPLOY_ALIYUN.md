# Low-Cost GPU Cloud Deployment

This checklist targets an Ubuntu GPU instance on Alibaba Cloud or another
provider. Do not buy a long subscription until the pay-as-you-go smoke test has
passed.

## What GitHub Contains

The GitHub repository contains the application source, UI, integration source,
configuration templates, and restore scripts. The full inference stack also
needs the separately published GitHub Release bundle
`runtime-assets-2026-07-01 + patch1`:

- about 40 GB to download;
- about 100 GB after installation;
- model checkpoints, avatar point clouds, FLAME assets, FFmpeg, and the
  Apptainer image;
- Python virtual environments are rebuilt on the destination host.

Secrets, Cloudflare credentials, uploads, generated outputs, and the Booth
SQLite database are intentionally not in GitHub. If the old server cannot be
accessed, user accounts and conversation history cannot be recovered from this
repository.

## Recommended First Test

Use a short-lived pay-as-you-go or interruptible instance with:

- Ubuntu Linux;
- one NVIDIA GPU with at least 32 GB VRAM for sequential full-model inference;
- at least 8 vCPU and 32 GB RAM;
- at least 200 GB persistent disk;
- a public IP only for SSH and the reverse proxy/tunnel.

Keep the worker ports on `127.0.0.1`. Stop the instance after testing and use
the provider's compute-release/economical stop mode so that GPU billing stops.
Persistent disk and public IP charges may continue while stopped.

Do not choose an A10/RTX 4090 24 GB instance for the unmodified full chain:
the AvaMERG checkpoint alone was measured at about 31 GB. Choose at least
32 GB VRAM and run the stages sequentially, or 40-48 GB or more if all local
workers must remain resident. Do not select a fractional vGPU.

## 1. Prepare the Host

Install the NVIDIA driver, Git, curl, Python 3.10/3.9/3.8 with `venv` support,
CUDA 11.7 toolkit (`nvcc`), zstd, and Apptainer. Web, perception, EmotiVoice,
and GaussianAvatar use Python 3.10; DEEPTalk uses Python 3.9; AvaMERG uses
Python 3.8. Set `AVATAR_PYTHON310`, `AVATAR_PYTHON39`, and
`AVATAR_PYTHON38` when those commands have different paths. The exact driver
and package commands depend on the cloud image. Verify the host before
downloading the runtime assets:

```bash
nvidia-smi
apptainer --version
nvcc --version
df -h /opt
```

Create a stable application directory owned by the deployment user:

```bash
sudo install -d -o "$USER" -g "$USER" /opt/empaava
git clone https://github.com/1114531938/EmpaAva_System.git /opt/empaava
cd /opt/empaava
python3 scripts/preflight_migration.py --mode source
python3 scripts/preflight_migration.py --mode release
python3 scripts/preflight_migration.py --mode server
```

The server preflight requires at least 140 GB free by default. Override the
threshold only when a separate mounted asset volume supplies the missing space.

## 2. Configure Without Committing Secrets

```bash
cd /opt/empaava
cp config/runtime.env.example config/runtime.env
chmod 600 config/runtime.env
```

Edit `config/runtime.env`. Keep these path values consistent:

```text
AVATAR_SYSTEM_ROOT=/opt/empaava
PROJECT_ROOT=/opt/empaava
DEPB_ROOT=/opt/empaava/apps/booth
```

Add `OPENAI_API_KEY` only if the LLM path is required. Never commit this file.

Load the environment in each administrative shell:

```bash
set -a
source config/runtime.env
set +a
```

## 3. Restore Runtime Assets

Review `THIRD_PARTY_LICENSES.md` and the license files shipped with the
integrations first. If the terms permit the intended use, explicitly
acknowledge them and restore the checksummed release bundle:

```bash
AVATAR_ACCEPT_RUNTIME_LICENSES=1 bash scripts/download_runtime_assets.sh
```

The script downloads resumably, verifies SHA-256 checksums, extracts both the
base archive and patch, and checks the required paths. Environment rebuilding
is deliberately separate so a download problem does not consume extra GPU-host
time:

```bash
bash scripts/rebuild_runtime_venvs.sh
```

Run the full read-only checks afterward:

```bash
python3 scripts/preflight_migration.py --mode runtime
bash scripts/verify_runtime_imports.sh
```

## 4. Start Locally and Verify

On a 40-48 GB or larger GPU, start the Booth stack, which also starts the
workers by default:

```bash
bash scripts/avatar.sh booth
```

From a second SSH session, verify the UI and all worker health endpoints:

```bash
curl -fsS http://127.0.0.1:7862/
curl -fsS http://127.0.0.1:8788/health
curl -fsS http://127.0.0.1:8789/health
curl -fsS http://127.0.0.1:8790/health
curl -fsS http://127.0.0.1:8791/health
curl -fsS http://127.0.0.1:8792/health
```

On a 32 GB GPU, first stop any resident workers, then exercise the complete
chain sequentially. This runs every model without the concurrency OOM:

```bash
bash scripts/avatar.sh service booth stop || true
DEPB_AUTO_START_WORKERS=0 bash scripts/run_example.sh
```

Upload a short sample and verify that a final MP4 is produced before changing
DNS or the public tunnel.

After the manual test succeeds, install the supplied systemd template. Replace
`YOUR_USER` with the Linux account that owns `/opt/empaava`:

```bash
sudo install -d -m 700 /etc/empaava
sudo install -m 600 config/runtime.env /etc/empaava/runtime.env
sudo install -m 644 deploy/systemd/empaava-booth@.service \
  /etc/systemd/system/empaava-booth@.service
sudo systemctl daemon-reload
sudo systemctl enable --now empaava-booth@YOUR_USER.service
sudo systemctl status empaava-booth@YOUR_USER.service
```

The unit runs the runtime preflight before every start and keeps the UI and all
worker child processes in one systemd control group.

## 5. Restore Public Access

The existing `empaava.top` route uses Cloudflare Tunnel. Create or rotate a
tunnel token in the Cloudflare account and store it only in the host's service
configuration. Route `empaava.top/demo/` to the local Booth service on port
7862. Do not expose ports 8788-8792 publicly.

Switch or recreate the tunnel only after local inference succeeds. Confirm from
an external network that:

- `https://empaava.top/demo/` returns the Booth UI;
- a short end-to-end conversation finishes;
- the produced video plays;
- stopping the origin changes the site to a controlled maintenance response.

## 6. Persistent Data and Backups

Back up these paths before replacing or deleting a server:

```text
runtime/outputs/booth/booth.sqlite3
apps/booth/data/app.db
runtime/outputs/booth/uploads/
apps/booth/recordings/
apps/booth/exports/
runtime/outputs/booth/exports/
runtime/outputs/web_uploads/
runtime/outputs/<run_id>/
config/runtime.env
```

The environment file and tunnel token contain secrets; encrypt them and keep
them outside GitHub. The 100 GB runtime bundle can be restored from GitHub and
does not need an expensive second cloud copy unless faster recovery is needed.

## Cost-Control Gate

Before paying, record the console estimate for the GPU instance, disk, public
IP/bandwidth, and snapshots. Approve only a capped first test. After the test,
stop using a mode that releases compute capacity and verify in the billing
console that GPU compute charges have ended.
