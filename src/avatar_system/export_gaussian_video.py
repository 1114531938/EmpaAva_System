from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from PIL import Image

SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

try:
    from avatar_system.pipeline.config import project_path
except ModuleNotFoundError:
    project_path = None


@dataclass
class PipelineConfig:
    debug: bool = False
    compute_cov3D_python: bool = False
    convert_SHs_python: bool = False


def prepare_camera(width: int, height: int, camera_json: Path):
    from utils.viewer_utils import OrbitCamera

    cam = OrbitCamera(
        width,
        height,
        r=1,
        fovy=20,
        convention="opencv",
        save_path=str(camera_json),
    )

    @dataclass
    class Cam:
        FoVx = float(np.radians(cam.fovx))
        FoVy = float(np.radians(cam.fovy))
        image_height = cam.image_height
        image_width = cam.image_width
        world_view_transform = torch.tensor(cam.world_view_transform).float().cuda().T
        full_proj_transform = torch.tensor(cam.full_proj_transform).float().cuda().T
        camera_center = torch.tensor(cam.pose[:3, 3]).cuda()

    return Cam


def _normalize(v: np.ndarray, fallback: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(v))
    if norm < 1e-8:
        return fallback.astype(np.float32)
    return (v / norm).astype(np.float32)


def _payload_vec3(payload: dict, key: str, default=None) -> np.ndarray:
    value = payload.get(key, default)
    if value is None:
        raise ValueError(f"camera payload is missing {key!r}")
    vector = np.asarray(value, dtype=np.float32)
    if vector.shape != (3,) or not np.isfinite(vector).all():
        raise ValueError(f"camera payload {key!r} must contain three finite numbers")
    return vector


def _payload_float(payload: dict, key: str, default: float) -> float:
    value = float(payload.get(key, default))
    if not np.isfinite(value):
        raise ValueError(f"camera payload {key!r} must be finite")
    return value


def prepare_camera_from_three_payload(width: int, height: int, payload: dict):
    from utils.viewer_utils import projection_from_intrinsics

    if width <= 0 or height <= 0:
        raise ValueError(f"camera image dimensions must be positive, got {width}x{height}")

    center_offset = _payload_vec3(payload, "center_offset", [0, 0, 0])
    if "export_target" in payload and "direction" in payload:
        # Normalized browser schema. export_target is already in the original PLY
        # coordinate system and base_radius preserves the viewer's fitted distance.
        target = _payload_vec3(payload, "export_target")
        direction_raw = _payload_vec3(payload, "direction")
        direction_norm = float(np.linalg.norm(direction_raw))
        if direction_norm < 1e-8:
            raise ValueError("camera payload 'direction' must be non-zero")
        direction = (direction_raw / direction_norm).astype(np.float32)
        base_radius = _payload_float(payload, "base_radius", 1.0)
        if base_radius <= 0:
            raise ValueError("camera payload 'base_radius' must be positive")
        radius_norm = _payload_float(payload, "radius_norm", 1.0)
        radius_norm = float(np.clip(radius_norm, 0.55, 2.5))
        position = target + direction * base_radius * radius_norm
    else:
        # Legacy/current payloads use coordinates from a browser geometry that was
        # centered for display. Translate both endpoints back to the original PLY.
        position = _payload_vec3(payload, "position")
        target = _payload_vec3(payload, "target", [0, 0, 0])
        position = position + center_offset
        target = target + center_offset

    up = _payload_vec3(payload, "up", [0, 1, 0])
    fovy = _payload_float(payload, "fov", 20.0)
    znear = _payload_float(payload, "near", 0.01)
    zfar = _payload_float(payload, "far", 10.0)
    if not 1.0 <= fovy <= 120.0:
        raise ValueError(f"camera fov must be between 1 and 120 degrees, got {fovy}")
    if znear <= 0 or zfar <= znear:
        raise ValueError(f"camera clipping planes are invalid: near={znear}, far={zfar}")

    view_direction = target - position
    view_norm = float(np.linalg.norm(view_direction))
    if view_norm < 1e-8:
        raise ValueError("camera position and target must differ")
    z_axis = (view_direction / view_norm).astype(np.float32)
    x_raw = np.cross(z_axis, up)
    x_norm = float(np.linalg.norm(x_raw))
    if x_norm < 1e-8:
        raise ValueError("camera up vector must not be parallel to its view direction")
    x_axis = (x_raw / x_norm).astype(np.float32)
    y_axis = _normalize(np.cross(z_axis, x_axis), np.array([0, -1, 0], dtype=np.float32))

    c2w = np.eye(4, dtype=np.float32)
    c2w[:3, 0] = x_axis
    c2w[:3, 1] = y_axis
    c2w[:3, 2] = z_axis
    c2w[:3, 3] = position
    world_view_transform = np.linalg.inv(c2w).astype(np.float32)

    focal = height / (2 * np.tan(np.radians(fovy) / 2))
    fovx = 2 * np.arctan(width / (2 * focal))
    intrinsics = np.array([focal, focal, width // 2, height // 2], dtype=np.float32)
    projection = projection_from_intrinsics(
        intrinsics[None],
        (height, width),
        near=znear,
        far=zfar,
        z_sign=1,
    )[0].astype(np.float32)
    full_proj_transform = projection @ world_view_transform

    class Cam:
        pass

    cam = Cam()
    cam.FoVx = float(fovx)
    cam.FoVy = float(np.radians(fovy))
    cam.image_height = height
    cam.image_width = width
    cam.world_view_transform = torch.tensor(world_view_transform).float().cuda().T
    cam.full_proj_transform = torch.tensor(full_proj_transform).float().cuda().T
    cam.camera_center = torch.tensor(position).float().cuda()
    cam.position = position
    cam.target = target
    cam.znear = znear
    cam.zfar = zfar
    return cam


def prepare_camera_from_three(width: int, height: int, camera_json: Path):
    with camera_json.open("r", encoding="utf-8") as f:
        payload = json.load(f)
    return prepare_camera_from_three_payload(width, height, payload)


def load_cover_background(path: Path, width: int, height: int, device: str = "cuda") -> torch.Tensor:
    image = Image.open(path).convert("RGB")
    scale = max(width / image.width, height / image.height)
    next_size = (max(width, int(round(image.width * scale))), max(height, int(round(image.height * scale))))
    resampling = getattr(Image, "Resampling", Image)
    image = image.resize(next_size, resampling.LANCZOS)
    left = (image.width - width) // 2
    top = (image.height - height) // 2
    image = image.crop((left, top, left + width, top + height))
    array = np.asarray(image, dtype=np.float32) / 255.0
    return torch.from_numpy(array).to(device=device).permute(2, 0, 1).contiguous()


def composite_gaussian_over_background(image_black: torch.Tensor, image_white: torch.Tensor, background_chw: torch.Tensor) -> torch.Tensor:
    background_delta = (image_white - image_black).clamp(0.0, 1.0)
    alpha = (1.0 - background_delta.mean(dim=0, keepdim=True)).clamp(0.0, 1.0)
    safe_alpha = alpha.clamp(min=1.0 / 255.0)
    foreground = (image_black / safe_alpha).clamp(0.0, 1.0)
    return (foreground * alpha + background_chw * (1.0 - alpha)).clamp(0.0, 1.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export GaussianAvatar motion to mp4")
    parser.add_argument("--gaussian_root", required=True)
    parser.add_argument("--point_path", required=True)
    parser.add_argument("--motion_path", required=True)
    parser.add_argument("--audio_path", required=True)
    parser.add_argument("--out_video", required=True)
    parser.add_argument("--frames_dir", required=True)
    parser.add_argument("--enhanced_audio_out", default=None)
    parser.add_argument(
        "--audio_filter",
        default="highpass=f=70,lowpass=f=7600,alimiter=limit=0.891:attack=5:release=50:level=false,aresample=48000",
        help="ffmpeg audio filter used for the muxed voice; use an empty string to disable.",
    )
    parser.add_argument(
        "--render_mode",
        choices=["gaussian", "white_mesh", "overlay"],
        default="gaussian",
        help="gaussian is the final avatar; white_mesh is a clean white FLAME mesh; overlay blends mesh over gaussian.",
    )
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--width", type=int, default=550)
    parser.add_argument("--height", type=int, default=802)
    parser.add_argument("--sh_degree", type=int, default=3)
    parser.add_argument(
        "--disable_micro_expression",
        action="store_true",
        help="Render the base Gaussian avatar even when adjacent micro-expression weights exist.",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--keep_frames", action="store_true")
    parser.add_argument(
        "--camera_json",
        default=None,
        help="Optional Three.js camera JSON with position/target/up/fov/center_offset.",
    )
    parser.add_argument(
        "--background_image",
        default=None,
        help="Optional image to composite behind the Gaussian render using black/white background alpha reconstruction.",
    )
    parser.add_argument(
        "--no_sync_to_audio",
        action="store_true",
        help="Deprecated alias for --sync_mode preserve_motion.",
    )
    parser.add_argument(
        "--sync_mode",
        choices=["preserve_motion", "stretch_video"],
        default="preserve_motion",
        help="preserve_motion keeps the DEEPTalk fps and pads audio tail; stretch_video changes fps to exact audio duration.",
    )
    args = parser.parse_args()

    gaussian_root = Path(args.gaussian_root).resolve()
    sys.path.insert(0, str(gaussian_root))
    os.chdir(gaussian_root)

    from gaussian_renderer import FlameGaussianModel, GaussianModel, render
    from mesh_renderer import NVDiffRenderer

    point_path = Path(args.point_path).resolve()
    motion_path = Path(args.motion_path).resolve()
    audio_path = Path(args.audio_path).resolve()
    out_video = Path(args.out_video).resolve()
    frames_dir = Path(args.frames_dir).resolve()
    enhanced_audio_out = Path(args.enhanced_audio_out).resolve() if args.enhanced_audio_out else None

    if not point_path.exists():
        raise FileNotFoundError(f"point_path not found: {point_path}")
    if not motion_path.exists():
        raise FileNotFoundError(f"motion_path not found: {motion_path}")
    if not audio_path.exists():
        raise FileNotFoundError(f"audio_path not found: {audio_path}")

    out_video.parent.mkdir(parents=True, exist_ok=True)
    frames_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg = args.ffmpeg
    fallback_ffmpeg = (
        project_path("runtime", "cache", "bin", "ffmpeg")
        if project_path is not None
        else Path(__file__).resolve().parents[2] / "runtime" / "cache" / "bin" / "ffmpeg"
    )
    if not Path(ffmpeg).exists() and fallback_ffmpeg.exists():
        ffmpeg = str(fallback_ffmpeg)

    mux_audio_path = audio_path
    if args.audio_filter.strip():
        if enhanced_audio_out is None:
            enhanced_audio_out = out_video.parent / "reply_enhanced.wav"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(audio_path),
                "-af",
                args.audio_filter,
                "-ar",
                "48000",
                "-ac",
                "2",
                str(enhanced_audio_out),
            ],
            check=True,
        )
        mux_audio_path = enhanced_audio_out

    with torch.no_grad():
        if (point_path.parent / "flame_param.npz").exists():
            gaussians = FlameGaussianModel(args.sh_degree)
        else:
            gaussians = GaussianModel(args.sh_degree)

        gaussians.load_ply(
            point_path,
            has_target=False,
            motion_path=motion_path,
            load_micro_expression=not args.disable_micro_expression,
        )
        background = torch.tensor([0.04, 0.05, 0.07], dtype=torch.float32, device="cuda")
        background_black = torch.zeros(3, dtype=torch.float32, device="cuda")
        background_white = torch.ones(3, dtype=torch.float32, device="cuda")
        background_image = None
        if args.background_image:
            background_path = Path(args.background_image).resolve()
            if not background_path.exists():
                raise FileNotFoundError(f"background_image not found: {background_path}")
            background_image = load_cover_background(background_path, args.width, args.height)
        if args.camera_json:
            cam = prepare_camera_from_three(args.width, args.height, Path(args.camera_json).resolve())
        else:
            cam = prepare_camera(args.width, args.height, out_video.parent / "export_camera.json")
        pipeline = PipelineConfig()
        mesh_renderer = None
        if args.render_mode in {"white_mesh", "overlay"}:
            mesh_renderer = NVDiffRenderer(use_opengl=False, lighting_type="front")
        mesh_color = None

        num_frames = int(getattr(gaussians, "num_timesteps", 1) or 1)
        print(f"Rendering {num_frames} frames to {frames_dir}", flush=True)
        for frame_idx in range(num_frames):
            if gaussians.binding is not None:
                gaussians.select_mesh_by_timestep(frame_idx)
            image_hwc = None
            if args.render_mode in {"gaussian", "overlay"}:
                if background_image is not None and args.render_mode == "gaussian":
                    image_black = render(cam, gaussians, pipeline, background_black)["render"]
                    image_white = render(cam, gaussians, pipeline, background_white)["render"]
                    image = composite_gaussian_over_background(image_black, image_white, background_image)
                else:
                    image = render(cam, gaussians, pipeline, background)["render"]
                image_hwc = image.permute(1, 2, 0).contiguous()
            if args.render_mode in {"white_mesh", "overlay"}:
                if gaussians.binding is None:
                    raise RuntimeError("white_mesh/overlay requires a FlameGaussianModel with mesh binding")
                if mesh_color is None:
                    mesh_color = torch.ones(
                        (1, gaussians.faces.shape[0], 3),
                        dtype=torch.float32,
                        device="cuda",
                    )
                mesh_out = mesh_renderer.render_from_camera(
                    gaussians.verts,
                    gaussians.faces,
                    cam,
                    background_color=[1.0, 1.0, 1.0],
                    face_colors=mesh_color,
                )
                rgba_mesh = mesh_out["rgba"].squeeze(0)
                rgb_mesh = rgba_mesh[:, :, :3]
                alpha_mesh = rgba_mesh[:, :, 3:]
                if args.render_mode == "white_mesh":
                    image_hwc = rgb_mesh
                else:
                    image_hwc = rgb_mesh * alpha_mesh * 0.45 + image_hwc * (1 - alpha_mesh * 0.45)
            image_np = (
                image_hwc.mul(255)
                .add_(0.5)
                .clamp_(0, 255)
                .to("cpu", torch.uint8)
                .numpy()
            )
            Image.fromarray(image_np).save(frames_dir / f"{frame_idx:05d}.png")
            if frame_idx == 0 or (frame_idx + 1) % 10 == 0 or frame_idx + 1 == num_frames:
                print(f"Rendered frame {frame_idx + 1}/{num_frames}", flush=True)

    effective_fps = float(args.fps)
    sync_mode = "preserve_motion" if args.no_sync_to_audio else args.sync_mode
    if sync_mode == "stretch_video":
        with wave.open(str(mux_audio_path), "rb") as wav:
            audio_duration = wav.getnframes() / float(wav.getframerate())
        if audio_duration > 0:
            effective_fps = num_frames / audio_duration

    tmp_video = out_video.with_suffix(".silent.mp4")
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-framerate",
            f"{effective_fps:.6f}",
            "-i",
            str(frames_dir / "%05d.png"),
            "-pix_fmt",
            "yuv420p",
            str(tmp_video),
        ],
        check=True,
    )
    print(f"Wrote silent video: {tmp_video}", flush=True)
    mux_tmp_video = out_video.with_suffix(".muxing.mp4")
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(tmp_video),
            "-i",
            str(mux_audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            "-movflags",
            "+faststart",
            str(mux_tmp_video),
        ],
        check=True,
    )
    os.replace(mux_tmp_video, out_video)
    print(f"Wrote muxed video: {out_video}", flush=True)
    tmp_video.unlink(missing_ok=True)

    if not args.keep_frames:
        for frame in frames_dir.glob("*.png"):
            frame.unlink()
        try:
            frames_dir.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    main()
