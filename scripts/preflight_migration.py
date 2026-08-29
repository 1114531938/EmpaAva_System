#!/usr/bin/env python3
"""Read-only preflight checks for moving EmpaAva to a new GPU host."""

from __future__ import annotations

import argparse
import ctypes.util
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path


DEFAULT_ROOT = Path(__file__).resolve().parents[1]
RELEASE_BASE_URL = (
    "https://github.com/1114531938/EmpaAva_System/releases/download/runtime-assets-2026-07-01"
)

SOURCE_PATHS = (
    "README.md",
    "models/manifest.json",
    "config/runtime.env.example",
    "deploy/runpod/start-empaava.sh",
    "deploy/systemd/empaava-booth@.service",
    "docs/DEPLOY_RUNPOD.md",
    "scripts/avatar.sh",
    "scripts/diagnose_gaussian_frame.py",
    "scripts/download_runtime_assets.sh",
    "scripts/rebuild_runtime_venvs.sh",
    "scripts/verify_runtime_imports.sh",
    "integrations/deeptalk/requirements.runtime.txt",
    "integrations/perception/env/requirements_whisper_stage1.txt",
    "integrations/gaussian_avatar/requirements.runtime.txt",
    "apps/web/server.py",
    "apps/booth/server.py",
    "src/avatar_system/pipeline_config.yaml",
    "src/avatar_system/pipeline/config.py",
)

PORTABLE_RUNTIME_FILES = (
    "scripts/avatar.sh",
    "deploy/runpod/start-empaava.sh",
    "scripts/avatar_service.sh",
    "scripts/avatar_booth_service.sh",
    "apps/web/server.py",
    "apps/booth/server.py",
    "src/avatar_system/pipeline/config.py",
    "src/avatar_system/pipeline/shell_runner.py",
    "src/avatar_system/export_gaussian_video.py",
    "integrations/avamerg/json_to_emotivoice_input.py",
    "integrations/emotivoice/config/template.py",
    "integrations/perception/scripts/run_ser.py",
    "integrations/perception/scripts/run_perception.py",
)

RUNTIME_PATHS = (
    "runtime/containers/gaussianav_jammy",
    "runtime/cache/bin/ffmpeg",
    "runtime/cache/bin/ffprobe",
    "runtime/cache/xdg/whisper/small.pt",
    "runtime/cache/modelscope/models/iic/emotion2vec_plus_seed",
    "runtime/cache/modelscope/iic/emotion2vec_base_finetuned/emotion2vec_base.pt",
    "integrations/deeptalk/DEE/models/emo2vec/checkpoint/emotion2vec_base.pt",
    "integrations/avamerg/ckpt/pretrained_ckpt/imagebind_ckpt/huge/imagebind_huge.pth",
    "integrations/avamerg/ckpt/pretrained_ckpt/vicuna_ckpt/7b_v0",
    "integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/g_00140000",
    "integrations/emotivoice/outputs/prompt_tts_open_source_joint/ckpt/do_00140000",
    "integrations/emotivoice/outputs/style_encoder/ckpt/checkpoint_163431",
    "integrations/emotivoice/WangZeJun/simbert-base-chinese/model.safetensors",
    "integrations/deeptalk/DEE/checkpoint/DEE.pt",
    "integrations/deeptalk/DEEPTalk/checkpoint/DEEPTalk/DEEPTalk.pth",
    "integrations/deeptalk/DEEPTalk/checkpoint/TH-VQVAE/TH-VQVAE.pth",
    "integrations/deeptalk/FER/checkpoint/FER.pth",
    "integrations/gaussian_avatar/media/306/point_cloud.ply",
    "integrations/gaussian_avatar/media/306/flame_param.npz",
    "integrations/gaussian_avatar/flame_model/assets",
    "integrations/gaussian_avatar/flame_model/assets/flame/flame2023.pkl",
    "integrations/gaussian_avatar/flame_model/assets/flame/FLAME_masks.pkl",
    "integrations/gaussian_avatar/submodules/diff-gaussian-rasterization/cuda_rasterizer/rasterizer_impl.h",
    "integrations/gaussian_avatar/submodules/simple-knn",
    "integrations/vhap/asset/flame/flame2023.pkl",
    "integrations/vhap/asset/flame/FLAME_masks.pkl",
)

VENV_PATHS = (
    "runtime/cache/venvs/web/bin/python",
    "runtime/cache/venvs/perception/bin/python",
    "runtime/cache/venvs/deeptalk/bin/python",
    "integrations/avamerg/.avamerg38/bin/python",
    "integrations/emotivoice/.EmotiVoice/bin/python",
    "integrations/gaussian_avatar/.GSavatar_glibc/bin/python",
)


@dataclass
class Check:
    name: str
    status: str
    detail: str


def add(results: list[Check], name: str, passed: bool, detail: str, *, warning: bool = False) -> None:
    status = "PASS" if passed else ("WARN" if warning else "FAIL")
    results.append(Check(name, status, detail))


def check_source(root: Path, results: list[Check]) -> None:
    missing = [rel for rel in SOURCE_PATHS if not (root / rel).exists()]
    add(
        results,
        "source snapshot",
        not missing,
        "required source entrypoints are present" if not missing else "missing: " + ", ".join(missing),
    )

    manifest_path = root / "models" / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        bundle = manifest["bundles"][0]
        valid = (
            bundle.get("id") == "runtime-assets-2026-07-01"
            and "1114531938/EmpaAva_System" in bundle.get("source", "")
            and int(bundle.get("disk_gb_installed", 0)) >= 100
        )
        add(results, "runtime manifest", valid, f"bundle={bundle.get('id')}, installed={bundle.get('disk_gb_installed')} GB")
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        add(results, "runtime manifest", False, str(exc))

    legacy_hits: list[str] = []
    for rel in PORTABLE_RUNTIME_FILES:
        path = root / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "/scratch/e1554543" in text or "/home/svu" in text:
            legacy_hits.append(rel)
    add(
        results,
        "portable runtime paths",
        not legacy_hits,
        "no old Vanda paths in core runtime files" if not legacy_hits else "legacy paths in: " + ", ".join(legacy_hits),
    )

    download_script = (root / "scripts" / "download_runtime_assets.sh").read_text(
        encoding="utf-8", errors="replace"
    )
    add(
        results,
        "runtime license gate",
        "AVATAR_ACCEPT_RUNTIME_LICENSES" in download_script,
        "download requires explicit third-party-license acknowledgement",
    )
    download_wrapper = (root / "scripts" / "download_models.sh").read_text(
        encoding="utf-8", errors="replace"
    )
    add(
        results,
        "license acknowledgement propagation",
        "export AVATAR_ACCEPT_RUNTIME_LICENSES=1" in download_wrapper,
        "--accept-licenses is forwarded to the runtime downloader",
    )

    dependency_contracts = {
        "integrations/deeptalk/requirements.runtime.txt": (
            "torch==1.12.1+cu113",
            "pytorch3d==0.7.2",
            "huggingface-hub==0.23.3",
        ),
        "integrations/perception/env/requirements_whisper_stage1.txt": (
            "openai>=1.0,<2.0",
        ),
        "integrations/gaussian_avatar/requirements.runtime.txt": (
            "torch==2.0.1+cu117",
            "torchvision==0.15.2+cu117",
        ),
    }
    dependency_errors: list[str] = []
    for rel, required_specs in dependency_contracts.items():
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        missing_specs = [spec for spec in required_specs if spec not in text]
        if missing_specs:
            dependency_errors.append(f"{rel}: {', '.join(missing_specs)}")
    add(
        results,
        "GPU dependency contracts",
        not dependency_errors,
        "worker environments include the tested GPU and API dependency contracts"
        if not dependency_errors
        else "; ".join(dependency_errors),
    )

    direct_mode_contracts = {
        "config/runtime.env.example": ("AVATAR_EXECUTION_MODE=apptainer",),
        "scripts/avatar.sh": ("AVATAR_EXECUTION_MODE", "direct", "apptainer"),
        "scripts/download_runtime_assets.sh": (".empaava-venv-origin", "root=$ROOT"),
        "scripts/rebuild_runtime_venvs.sh": (".empaava-venv-origin", "requirements_sha256"),
        "scripts/verify_runtime_imports.sh": ("AVATAR_EXECUTION_MODE", "direct"),
        "deploy/runpod/start-empaava.sh": ("AVATAR_EXECUTION_MODE", "OPENAI_API_KEY"),
    }
    direct_mode_errors: list[str] = []
    for rel, required_markers in direct_mode_contracts.items():
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        missing_markers = [marker for marker in required_markers if marker not in text]
        if missing_markers:
            direct_mode_errors.append(f"{rel}: {', '.join(missing_markers)}")
    add(
        results,
        "RunPod direct-runtime contract",
        not direct_mode_errors,
        "container-native execution keeps all worker environments and requires the LLM secret"
        if not direct_mode_errors
        else "; ".join(direct_mode_errors),
    )


def check_server(root: Path, results: list[Check], min_free_gb: float) -> None:
    is_linux = platform.system() == "Linux"
    add(results, "Linux host", is_linux, platform.platform())

    execution_mode = os.environ.get("AVATAR_EXECUTION_MODE", "apptainer").strip().lower()
    add(
        results,
        "runtime execution mode",
        execution_mode in {"apptainer", "direct"},
        execution_mode or "empty",
    )

    python310 = os.environ.get("AVATAR_PYTHON310", os.environ.get("AVATAR_PYTHON3", "python3.10"))
    python39 = os.environ.get("AVATAR_PYTHON39", "python3.9")
    python38 = os.environ.get("AVATAR_PYTHON38", "python3.8")
    commands = [
        "bash",
        "git",
        "curl",
        python310,
        python39,
        python38,
        "zstd",
        "nvidia-smi",
        "nvcc",
        "ffmpeg",
        "ffprobe",
    ]
    if execution_mode == "apptainer":
        commands.append("apptainer")
    for command in commands:
        found = shutil.which(command)
        add(results, f"command: {command}", bool(found), found or "not found")

    if is_linux:
        egl_library = ctypes.util.find_library("EGL")
        add(
            results,
            "EGL runtime",
            bool(egl_library),
            egl_library or "libEGL was not found; install libegl1/libegl-mesa0/libgles2",
        )

    try:
        usage = shutil.disk_usage(root)
        free_gb = usage.free / (1024**3)
        add(
            results,
            "free disk",
            free_gb >= min_free_gb,
            f"{free_gb:.1f} GB free; pre-restore target is at least {min_free_gb:.0f} GB",
        )
    except OSError as exc:
        add(results, "free disk", False, str(exc))

    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            gpu_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            memory_mib = [int(line.rsplit(",", 1)[1].strip()) for line in gpu_lines]
            enough = bool(memory_mib) and max(memory_mib) >= 32 * 1024 - 256
            add(
                results,
                "GPU memory",
                enough,
                "; ".join(gpu_lines) or "no NVIDIA GPU reported (32 GB minimum required)",
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            add(results, "GPU memory", False, str(exc))


def check_release(results: list[Check]) -> None:
    checksum_url = f"{RELEASE_BASE_URL}/sha256sums.patch1.txt"
    try:
        with urllib.request.urlopen(checksum_url, timeout=30) as response:
            checksum_text = response.read().decode("utf-8")
    except (OSError, UnicodeError, urllib.error.URLError) as exc:
        add(results, "runtime release", False, f"cannot download checksum list: {exc}")
        return

    part_names: list[str] = []
    prefixes: set[str] = set()
    for line in checksum_text.splitlines():
        fields = line.split()
        if len(fields) != 2 or ".tar.zst.part-" not in fields[1]:
            continue
        name = fields[1]
        part_names.append(name)
        prefixes.add(name.split(".tar.zst.part-", 1)[0])

    expected = {
        "avatar-system-full-runtime-assets",
        "avatar-system-full-runtime-assets-patch1",
    }
    add(
        results,
        "runtime release",
        len(part_names) == 57 and prefixes == expected,
        f"{len(part_names)} checksummed archive parts; prefixes={', '.join(sorted(prefixes)) or 'none'}",
    )


def check_runtime(root: Path, results: list[Check]) -> None:
    missing_assets = [rel for rel in RUNTIME_PATHS if not (root / rel).exists()]
    add(
        results,
        "runtime assets",
        not missing_assets,
        "all required assets are present" if not missing_assets else f"{len(missing_assets)} required paths missing",
    )
    if missing_assets:
        results.append(Check("runtime asset details", "WARN", ", ".join(missing_assets)))

    flame_destinations = (
        root / "integrations/gaussian_avatar/flame_model/assets/flame/flame2023.pkl",
        root / "integrations/gaussian_avatar/flame_model/assets/flame/FLAME_masks.pkl",
    )
    legacy_flame_links = [
        str(path)
        for path in flame_destinations
        if path.is_symlink() and Path(os.readlink(path)).is_absolute()
    ]
    add(
        results,
        "portable FLAME links",
        not legacy_flame_links,
        "GaussianAvatar FLAME assets are real files or portable relative links"
        if not legacy_flame_links
        else "absolute links must be rebuilt: " + ", ".join(legacy_flame_links),
    )

    missing_venvs = [rel for rel in VENV_PATHS if not (root / rel).exists()]
    add(
        results,
        "Python environments",
        not missing_venvs,
        "all worker environments are present" if not missing_venvs else "missing: " + ", ".join(missing_venvs),
    )

    stale_venvs: list[str] = []
    for rel in VENV_PATHS:
        venv_dir = (root / rel).parent.parent
        marker = venv_dir / ".empaava-venv-origin"
        try:
            marker_lines = marker.read_text(encoding="utf-8").splitlines()
        except OSError:
            stale_venvs.append(str(venv_dir.relative_to(root)))
            continue
        if f"root={root}" not in marker_lines:
            stale_venvs.append(str(venv_dir.relative_to(root)))
    add(
        results,
        "relocatable Python environments",
        not stale_venvs,
        "all worker environments were rebuilt for this project root"
        if not stale_venvs
        else "rebuild moved or unmarked environments: " + ", ".join(stale_venvs),
    )

    booth_databases = (
        root / "runtime" / "outputs" / "booth" / "booth.sqlite3",
        root / "apps" / "booth" / "data" / "app.db",
    )
    existing_databases = [path for path in booth_databases if path.exists()]
    add(
        results,
        "historical Booth databases",
        bool(existing_databases),
        ", ".join(map(str, existing_databases))
        if existing_databases
        else "not present; accounts and conversation history will start empty",
        warning=True,
    )

    api_key_present = bool(os.environ.get("OPENAI_API_KEY", "").strip())
    add(
        results,
        "full-chain LLM credential",
        api_key_present,
        "OPENAI_API_KEY is set in the process environment"
        if api_key_present
        else "OPENAI_API_KEY is not set; the complete Perception/LLM stage cannot run",
        warning=True,
    )


def render(results: list[Check], json_output: bool) -> None:
    if json_output:
        print(json.dumps([asdict(item) for item in results], ensure_ascii=False, indent=2))
        return
    for item in results:
        print(f"[{item.status}] {item.name}: {item.detail}")
    passed = sum(item.status == "PASS" for item in results)
    warned = sum(item.status == "WARN" for item in results)
    failed = sum(item.status == "FAIL" for item in results)
    print(f"\nSummary: {passed} passed, {warned} warnings, {failed} failed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="EmpaAva repository root")
    parser.add_argument("--mode", choices=("source", "release", "server", "runtime", "all"), default="all")
    parser.add_argument("--min-free-gb", type=float, default=140.0)
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args()

    root = args.root.expanduser().resolve()
    results: list[Check] = []
    add(results, "project root", root.is_dir(), str(root))
    if not root.is_dir():
        render(results, args.json_output)
        return 1

    if args.mode in ("source", "all"):
        check_source(root, results)
    if args.mode in ("release", "all"):
        check_release(results)
    if args.mode in ("server", "all"):
        check_server(root, results, args.min_free_gb)
    if args.mode in ("runtime", "all"):
        check_runtime(root, results)

    render(results, args.json_output)
    return 1 if any(item.status == "FAIL" for item in results) else 0


if __name__ == "__main__":
    sys.exit(main())
