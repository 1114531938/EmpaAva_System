from __future__ import annotations

import argparse
import gc
import json
import os
import subprocess
import sys
import threading
import time
import wave
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"
TOOLS_ROOT = PROJECT_ROOT / "tools" / "avatar_agent"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(SRC_ROOT))
sys.path.insert(0, str(TOOLS_ROOT))

from avatar_system.export_gaussian_video import (  # noqa: E402
    composite_gaussian_over_background,
    load_cover_background,
    prepare_camera,
    prepare_camera_from_three,
    prepare_camera_from_three_payload,
)
from gaussian_renderer import FlameGaussianModel, GaussianModel, render  # noqa: E402


@dataclass
class PipelineConfig:
    debug: bool = False
    compute_cov3D_python: bool = False
    convert_SHs_python: bool = False


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class GaussianRenderEngine:
    def __init__(self, sh_degree: int = 3) -> None:
        self.sh_degree = sh_degree
        self.lock = threading.Lock()
        self.cache_limit = max(1, int(os.environ.get("GAUSSIAN_RENDER_CACHE_MODELS", "4")))
        self.cache: OrderedDict[str, Any] = OrderedDict()
        self.pipeline = PipelineConfig()
        self.background = torch.tensor([0.04, 0.05, 0.07], dtype=torch.float32, device="cuda")

    @staticmethod
    def _apply_motion(gaussians: Any, motion: Path) -> None:
        if not isinstance(gaussians, FlameGaussianModel):
            return
        motion_params = np.load(str(motion))
        motion_params = {
            key: torch.from_numpy(value).cuda()
            for key, value in motion_params.items()
            if value.dtype == np.float32
        }
        required = {
            "translation",
            "rotation",
            "neck_pose",
            "jaw_pose",
            "eyes_pose",
            "expr",
            "dynamic_offset",
        }
        missing = sorted(required.difference(motion_params))
        if missing:
            raise ValueError(f"motion_path is missing required arrays: {', '.join(missing)}")
        static_params = gaussians.flame_param
        gaussians.flame_param = {
            "shape": static_params["shape"],
            "static_offset": static_params["static_offset"],
            **{key: motion_params[key] for key in required},
        }
        gaussians.num_timesteps = int(gaussians.flame_param["expr"].shape[0])
        gaussians._micro_expression_reference_features = None

    def _load_gaussians(self, point_path: str, motion_path: str):
        point = Path(point_path).resolve()
        motion = Path(motion_path).resolve()
        if not point.exists():
            raise FileNotFoundError(f"point_path not found: {point}")
        if not motion.exists():
            raise FileNotFoundError(f"motion_path not found: {motion}")

        key = str(point)
        if key in self.cache:
            gaussians = self.cache.pop(key)
            self._apply_motion(gaussians, motion)
            self.cache[key] = gaussians
            return gaussians

        if (point.parent / "flame_param.npz").exists():
            gaussians = FlameGaussianModel(self.sh_degree)
        else:
            gaussians = GaussianModel(self.sh_degree)
        print(f"[gaussian_render_worker] loading point={point} motion={motion}", flush=True)
        gaussians.load_ply(point, has_target=False, motion_path=motion)
        self.cache[key] = gaussians
        while len(self.cache) > self.cache_limit:
            evicted_key, evicted_model = self.cache.popitem(last=False)
            print(f"[gaussian_render_worker] evicting point={evicted_key}", flush=True)
            del evicted_model
            gc.collect()
            torch.cuda.empty_cache()
        return gaussians

    @staticmethod
    def _resolve_ffmpeg(ffmpeg: str) -> str:
        candidate = Path(ffmpeg)
        if candidate.exists():
            return str(candidate)
        fallback = PROJECT_ROOT / "runtime" / "cache" / "bin" / "ffmpeg"
        if fallback.exists():
            return str(fallback)
        return ffmpeg

    def export_video(
        self,
        *,
        point_path: str,
        motion_path: str,
        audio_path: str,
        out_video: str,
        frames_dir: str,
        enhanced_audio_out: str | None,
        audio_filter: str,
        fps: int,
        width: int,
        height: int,
        ffmpeg: str,
        background_image: str | None,
        camera_json: str | None,
        sync_mode: str = "preserve_motion",
    ) -> dict[str, Any]:
        started = time.monotonic()
        audio = Path(audio_path).resolve()
        output = Path(out_video).resolve()
        frames = Path(frames_dir).resolve()
        enhanced = Path(enhanced_audio_out).resolve() if enhanced_audio_out else output.parent / "reply_enhanced.wav"
        if not audio.exists():
            raise FileNotFoundError(f"audio_path not found: {audio}")
        if sync_mode not in {"preserve_motion", "stretch_video"}:
            raise ValueError(f"unsupported sync_mode: {sync_mode}")
        if fps <= 0 or width <= 0 or height <= 0:
            raise ValueError(f"invalid video settings: fps={fps}, size={width}x{height}")

        ffmpeg = self._resolve_ffmpeg(ffmpeg)
        output.parent.mkdir(parents=True, exist_ok=True)
        frames.mkdir(parents=True, exist_ok=True)
        for stale_frame in frames.glob("*.png"):
            stale_frame.unlink()

        mux_audio = audio
        if audio_filter.strip():
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(audio),
                    "-af",
                    audio_filter,
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    str(enhanced),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            mux_audio = enhanced

        with self.lock, torch.no_grad():
            gaussians = self._load_gaussians(point_path, motion_path)
            background_black = torch.zeros(3, dtype=torch.float32, device="cuda")
            background_white = torch.ones(3, dtype=torch.float32, device="cuda")
            background_tensor = None
            if background_image:
                background_path = Path(background_image).resolve()
                if not background_path.exists():
                    raise FileNotFoundError(f"background_image not found: {background_path}")
                background_tensor = load_cover_background(background_path, width, height)
            if camera_json:
                camera = prepare_camera_from_three(width, height, Path(camera_json).resolve())
            else:
                camera = prepare_camera(width, height, output.parent / "export_camera.json")

            num_frames = int(getattr(gaussians, "num_timesteps", 1) or 1)
            print(f"[gaussian_render_worker] rendering {num_frames} frames to {frames}", flush=True)
            for frame_idx in range(num_frames):
                if gaussians.binding is not None:
                    gaussians.select_mesh_by_timestep(frame_idx)
                if background_tensor is not None:
                    image_black = render(camera, gaussians, self.pipeline, background_black)["render"]
                    image_white = render(camera, gaussians, self.pipeline, background_white)["render"]
                    image = composite_gaussian_over_background(image_black, image_white, background_tensor)
                else:
                    image = render(camera, gaussians, self.pipeline, self.background)["render"]
                image_np = (
                    image.permute(1, 2, 0)
                    .contiguous()
                    .mul(255)
                    .add_(0.5)
                    .clamp_(0, 255)
                    .to("cpu", torch.uint8)
                    .numpy()
                )
                Image.fromarray(image_np).save(frames / f"{frame_idx:05d}.png")
                if frame_idx == 0 or (frame_idx + 1) % 25 == 0 or frame_idx + 1 == num_frames:
                    print(f"[gaussian_render_worker] rendered {frame_idx + 1}/{num_frames}", flush=True)

        effective_fps = float(fps)
        if sync_mode == "stretch_video":
            with wave.open(str(mux_audio), "rb") as wav:
                audio_duration = wav.getnframes() / float(wav.getframerate())
            if audio_duration > 0:
                effective_fps = num_frames / audio_duration

        silent_video = output.with_suffix(".silent.mp4")
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-framerate",
                f"{effective_fps:.6f}",
                "-i",
                str(frames / "%05d.png"),
                "-pix_fmt",
                "yuv420p",
                str(silent_video),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        muxing_video = output.with_suffix(".muxing.mp4")
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(silent_video),
                "-i",
                str(mux_audio),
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
                str(muxing_video),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        os.replace(muxing_video, output)
        silent_video.unlink(missing_ok=True)
        for frame_path in frames.glob("*.png"):
            frame_path.unlink()
        try:
            frames.rmdir()
        except OSError:
            pass
        return {
            "output_video": str(output),
            "enhanced_audio": str(enhanced) if enhanced.exists() else None,
            "frame_count": num_frames,
            "effective_fps": effective_fps,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "cached_models": len(self.cache),
        }

    def render_frame(
        self,
        *,
        point_path: str,
        motion_path: str,
        camera_json: str,
        output_image: str,
        frame: int,
        width: int,
        height: int,
    ) -> dict[str, Any]:
        with self.lock:
            gaussians = self._load_gaussians(point_path, motion_path)
            num_frames = int(getattr(gaussians, "num_timesteps", 1) or 1)
            frame_idx = max(0, min(int(frame), num_frames - 1))
            if gaussians.binding is not None:
                gaussians.select_mesh_by_timestep(frame_idx)
            cam = prepare_camera_from_three(width, height, Path(camera_json).resolve())
            with torch.no_grad():
                image = render(cam, gaussians, self.pipeline, self.background)["render"]
            image_np = (
                image.permute(1, 2, 0)
                .contiguous()
                .mul(255)
                .add_(0.5)
                .clamp_(0, 255)
                .to("cpu", torch.uint8)
                .numpy()
            )

        out_path = Path(output_image).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(image_np).save(out_path)
        return {
            "output_image": str(out_path),
            "frame": frame_idx,
            "frame_count": num_frames,
            "width": width,
            "height": height,
        }

    def render_frame_bytes(
        self,
        *,
        point_path: str,
        motion_path: str,
        camera_payload: dict[str, Any],
        frame: int,
        width: int,
        height: int,
        image_format: str = "jpeg",
        quality: int = 88,
    ) -> tuple[bytes, dict[str, Any]]:
        with self.lock:
            gaussians = self._load_gaussians(point_path, motion_path)
            num_frames = int(getattr(gaussians, "num_timesteps", 1) or 1)
            frame_idx = max(0, min(int(frame), num_frames - 1))
            if gaussians.binding is not None:
                gaussians.select_mesh_by_timestep(frame_idx)
            cam = prepare_camera_from_three_payload(width, height, camera_payload)
            with torch.no_grad():
                image = render(cam, gaussians, self.pipeline, self.background)["render"]
            image_np = (
                image.permute(1, 2, 0)
                .contiguous()
                .mul(255)
                .add_(0.5)
                .clamp_(0, 255)
                .to("cpu", torch.uint8)
                .numpy()
            )

        fmt = str(image_format or "jpeg").lower()
        if fmt in {"jpg", "jpeg"}:
            pil_format = "JPEG"
            mime = "image/jpeg"
            save_kwargs = {"quality": max(40, min(int(quality), 95)), "optimize": False}
        elif fmt == "webp":
            pil_format = "WEBP"
            mime = "image/webp"
            save_kwargs = {"quality": max(40, min(int(quality), 95)), "method": 4}
        else:
            pil_format = "PNG"
            mime = "image/png"
            save_kwargs = {"compress_level": 1}

        image_pil = Image.fromarray(image_np)
        if pil_format == "JPEG":
            image_pil = image_pil.convert("RGB")

        import io

        buffer = io.BytesIO()
        image_pil.save(buffer, format=pil_format, **save_kwargs)
        return buffer.getvalue(), {
            "frame": frame_idx,
            "frame_count": num_frames,
            "width": width,
            "height": height,
            "mime": mime,
            "image_format": fmt,
        }

    def export_motion_positions(
        self,
        *,
        point_path: str,
        motion_path: str,
        output_path: str,
        frame_stride: int = 1,
        max_frames: int = 360,
    ) -> dict[str, Any]:
        with self.lock:
            gaussians = self._load_gaussians(point_path, motion_path)
            num_frames = int(getattr(gaussians, "num_timesteps", 1) or 1)
            frame_stride = max(1, int(frame_stride))
            export_frames = list(range(0, min(num_frames, int(max_frames)), frame_stride))
            if not export_frames:
                export_frames = [0]
            out_path = Path(output_path).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
            point_count = None
            with tmp_path.open("wb") as f:
                for frame_idx in export_frames:
                    if gaussians.binding is not None:
                        gaussians.select_mesh_by_timestep(frame_idx)
                    with torch.no_grad():
                        xyz = gaussians.get_xyz.detach()
                        scaling = torch.log(gaussians.get_scaling.detach().clamp_min(1e-8))
                        rotation = gaussians.get_rotation.detach()
                        attrs = torch.cat([xyz, scaling, rotation], dim=1).to("cpu", torch.float16).numpy()
                    if point_count is None:
                        point_count = int(attrs.shape[0])
                    attrs.tofile(f)
            tmp_path.replace(out_path)
        return {
            "output_path": str(out_path),
            "dtype": "float16",
            "point_count": int(point_count or 0),
            "values_per_point": 10,
            "source_frame_count": num_frames,
            "frame_count": len(export_frames),
            "frame_stride": frame_stride,
            "first_frame": export_frames[0],
            "last_frame": export_frames[-1],
            "bytes": out_path.stat().st_size,
        }


class GaussianRenderRequestHandler(BaseHTTPRequestHandler):
    engine: GaussianRenderEngine

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write("[gaussian_render_worker] " + format % args + "\n")
        sys.stdout.flush()

    def do_GET(self) -> None:
        if self.path != "/health":
            _json_response(self, 404, {"ok": False, "error": "not found"})
            return
        _json_response(
            self,
            200,
            {
                "ok": True,
                "device": "cuda" if torch.cuda.is_available() else "cpu",
                "cached_models": len(self.engine.cache),
                "cache_limit": self.engine.cache_limit,
            },
        )

    def do_POST(self) -> None:
        if self.path not in {"/render_frame", "/render_frame_bytes", "/export_motion_positions", "/export_video"}:
            _json_response(self, 404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/render_frame":
                result = self.engine.render_frame(
                    point_path=str(payload["point_path"]),
                    motion_path=str(payload["motion_path"]),
                    camera_json=str(payload["camera_json"]),
                    output_image=str(payload["output_image"]),
                    frame=int(payload.get("frame", 0)),
                    width=int(payload.get("width", 550)),
                    height=int(payload.get("height", 802)),
                )
                _json_response(self, 200, {"ok": True, **result})
            elif self.path == "/render_frame_bytes":
                image_bytes, meta = self.engine.render_frame_bytes(
                    point_path=str(payload["point_path"]),
                    motion_path=str(payload["motion_path"]),
                    camera_payload=dict(payload["camera"]),
                    frame=int(payload.get("frame", 0)),
                    width=int(payload.get("width", 550)),
                    height=int(payload.get("height", 802)),
                    image_format=str(payload.get("image_format", "jpeg")),
                    quality=int(payload.get("quality", 88)),
                )
                self.send_response(200)
                self.send_header("Content-Type", meta["mime"])
                self.send_header("Content-Length", str(len(image_bytes)))
                self.send_header("X-Frame", str(meta["frame"]))
                self.send_header("X-Frame-Count", str(meta["frame_count"]))
                self.send_header("X-Image-Format", str(meta["image_format"]))
                self.end_headers()
                self.wfile.write(image_bytes)
            elif self.path == "/export_motion_positions":
                result = self.engine.export_motion_positions(
                    point_path=str(payload["point_path"]),
                    motion_path=str(payload["motion_path"]),
                    output_path=str(payload["output_path"]),
                    frame_stride=int(payload.get("frame_stride", 1)),
                    max_frames=int(payload.get("max_frames", 360)),
                )
                _json_response(self, 200, {"ok": True, **result})
            else:
                result = self.engine.export_video(
                    point_path=str(payload["point_path"]),
                    motion_path=str(payload["motion_path"]),
                    audio_path=str(payload["audio_path"]),
                    out_video=str(payload["out_video"]),
                    frames_dir=str(payload["frames_dir"]),
                    enhanced_audio_out=(
                        str(payload["enhanced_audio_out"])
                        if payload.get("enhanced_audio_out")
                        else None
                    ),
                    audio_filter=str(payload.get("audio_filter", "")),
                    fps=int(payload.get("fps", 25)),
                    width=int(payload.get("width", 550)),
                    height=int(payload.get("height", 802)),
                    ffmpeg=str(payload.get("ffmpeg", "ffmpeg")),
                    background_image=(
                        str(payload["background_image"])
                        if payload.get("background_image")
                        else None
                    ),
                    camera_json=(
                        str(payload["camera_json"])
                        if payload.get("camera_json")
                        else None
                    ),
                    sync_mode=str(payload.get("sync_mode", "preserve_motion")),
                )
                _json_response(self, 200, {"ok": True, **result})
        except Exception as exc:
            _json_response(self, 500, {"ok": False, "error": str(exc)})


def main() -> None:
    parser = argparse.ArgumentParser(description="Long-lived Gaussian frame render worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8792)
    parser.add_argument("--sh_degree", type=int, default=3)
    args = parser.parse_args()

    torch.set_num_threads(1)
    print("[gaussian_render_worker] starting...", flush=True)
    GaussianRenderRequestHandler.engine = GaussianRenderEngine(sh_degree=args.sh_degree)
    print(
        f"[gaussian_render_worker] ready on http://{args.host}:{args.port} "
        f"device={'cuda' if torch.cuda.is_available() else 'cpu'}",
        flush=True,
    )
    server = ThreadingHTTPServer((args.host, args.port), GaussianRenderRequestHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
