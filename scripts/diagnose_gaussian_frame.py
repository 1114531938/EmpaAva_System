#!/usr/bin/env python3
"""Load the real GaussianAvatar frame and reject pathological rasterizer inputs.

This command runs inside the GaussianAvatar CUDA environment.  By default it
does not invoke the CUDA rasterizer: it loads the complete point model, FLAME
motion, and optional micro-expression module, then reports the geometry and an
estimated tile-reference budget.  Pass --render-output only after the report is
safe to exercise the real renderer for one frame.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
from PIL import Image


PROJECT_ROOT = Path(__file__).resolve().parents[1]
GAUSSIAN_ROOT = PROJECT_ROOT / "integrations" / "gaussian_avatar"
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(GAUSSIAN_ROOT))
sys.path.insert(0, str(SRC_ROOT))

from avatar_system.export_gaussian_video import (  # noqa: E402
    prepare_camera_from_three,
    prepare_camera_from_three_payload,
)
from gaussian_renderer import FlameGaussianModel, GaussianModel, render  # noqa: E402


@dataclass
class PipelineConfig:
    debug: bool = False
    compute_cov3D_python: bool = False
    convert_SHs_python: bool = False


def _numpy_stats(value: np.ndarray) -> dict:
    array = np.asarray(value)
    result = {"shape": list(array.shape), "dtype": str(array.dtype)}
    if not np.issubdtype(array.dtype, np.number) or array.size == 0:
        return result
    finite = np.isfinite(array)
    result["finite"] = bool(finite.all())
    result["nonfinite_count"] = int(array.size - int(finite.sum()))
    if finite.any():
        finite_values = array[finite]
        result["min"] = float(finite_values.min())
        result["max"] = float(finite_values.max())
        result["max_abs"] = float(np.abs(finite_values).max())
    return result


def _motion_stats(path: Path) -> dict:
    with np.load(path, allow_pickle=False) as motion:
        return {key: _numpy_stats(motion[key]) for key in motion.files}


def _tensor_stats(value: torch.Tensor) -> dict:
    detached = value.detach()
    finite = torch.isfinite(detached)
    result = {
        "shape": list(detached.shape),
        "dtype": str(detached.dtype),
        "finite": bool(finite.all().item()),
        "nonfinite_count": int((~finite).sum().item()),
    }
    if bool(finite.any().item()):
        finite_values = detached[finite]
        result.update(
            min=float(finite_values.min().item()),
            max=float(finite_values.max().item()),
            max_abs=float(finite_values.abs().max().item()),
        )
    return result


def _quantiles(value: torch.Tensor) -> dict:
    if value.numel() == 0:
        return {}
    levels = torch.tensor([0.0, 0.5, 0.9, 0.99, 0.999, 1.0], device=value.device)
    quantiles = torch.quantile(value.float(), levels).tolist()
    return {
        label: float(number)
        for label, number in zip(("min", "p50", "p90", "p99", "p999", "max"), quantiles)
    }


def _default_camera(width: int, height: int):
    return prepare_camera_from_three_payload(
        width,
        height,
        {
            "position": [0.0, 0.0, 1.0],
            "target": [0.0, 0.0, 0.0],
            "up": [0.0, 1.0, 0.0],
            "center_offset": [0.0, 0.0, 0.0],
            "fov": 20.0,
            "near": 0.01,
            "far": 10.0,
        },
    )


def diagnose_geometry(gaussians, camera, width: int, height: int, max_tile_refs: int) -> dict:
    xyz = gaussians.get_xyz.detach()
    scaling = gaussians.get_scaling.detach()
    opacity = gaussians.get_opacity.detach()
    rotation = gaussians.get_rotation.detach()
    features = gaussians.get_features.detach()
    point_count = int(xyz.shape[0])
    if point_count == 0:
        raise RuntimeError("Gaussian model contains no points")

    ones = torch.ones((point_count, 1), dtype=xyz.dtype, device=xyz.device)
    homogeneous = torch.cat([xyz, ones], dim=1)
    camera_space = homogeneous @ camera.world_view_transform
    clip_space = homogeneous @ camera.full_proj_transform
    depth = camera_space[:, 2]
    clip_w = clip_space[:, 3]
    finite_geometry = torch.isfinite(xyz).all(dim=1) & torch.isfinite(scaling).all(dim=1)
    finite_attributes = (
        torch.isfinite(opacity).reshape(point_count, -1).all(dim=1)
        & torch.isfinite(rotation).reshape(point_count, -1).all(dim=1)
        & torch.isfinite(features).reshape(point_count, -1).all(dim=1)
    )
    finite_projection = torch.isfinite(camera_space).all(dim=1) & torch.isfinite(clip_space).all(dim=1)
    visible = (
        finite_geometry
        & finite_attributes
        & finite_projection
        & (depth > float(camera.znear))
        & (depth < float(camera.zfar))
        & (clip_w.abs() > 1e-8)
    )

    visible_count = int(visible.sum().item())
    focal_pixels = height / (2.0 * math.tan(float(camera.FoVy) / 2.0))
    radius_pixels = torch.empty(0, dtype=xyz.dtype, device=xyz.device)
    estimated_tile_refs = 0
    if visible_count:
        scale_max = scaling[visible].amax(dim=1)
        radius_pixels = 3.0 * focal_pixels * scale_max / depth[visible]
        tiles_x = math.ceil(width / 16)
        tiles_y = math.ceil(height / 16)
        span = torch.ceil(radius_pixels * 2.0 / 16.0) + 1.0
        span_x = span.clamp(min=1.0, max=float(tiles_x))
        span_y = span.clamp(min=1.0, max=float(tiles_y))
        estimated_tile_refs = int((span_x.double() * span_y.double()).sum().item())

    reasons = []
    if not bool(finite_geometry.all().item()):
        reasons.append("non-finite Gaussian coordinates or scales")
    if not bool(finite_attributes.all().item()):
        reasons.append("non-finite Gaussian opacity, rotation, or spherical-harmonic features")
    if not bool(finite_projection.all().item()):
        reasons.append("non-finite camera-space or clip-space coordinates")
    if visible_count == 0:
        reasons.append("no Gaussian centers fall between the camera clipping planes")
    if radius_pixels.numel() and not bool(torch.isfinite(radius_pixels).all().item()):
        reasons.append("non-finite projected Gaussian radius")
    if estimated_tile_refs > max_tile_refs:
        reasons.append(
            f"estimated tile references {estimated_tile_refs:,} exceed safety limit {max_tile_refs:,}"
        )

    return {
        "safe": not reasons,
        "reasons": reasons,
        "point_count": point_count,
        "visible_count": visible_count,
        "visible_fraction": visible_count / point_count,
        "estimated_tile_refs": estimated_tile_refs,
        "max_tile_refs": max_tile_refs,
        "xyz": _tensor_stats(xyz),
        "scaling": _tensor_stats(scaling),
        "opacity": _tensor_stats(opacity),
        "rotation": _tensor_stats(rotation),
        "features": _tensor_stats(features),
        "camera_depth": _quantiles(depth[torch.isfinite(depth)]),
        "projected_radius_pixels": _quantiles(radius_pixels[torch.isfinite(radius_pixels)]),
        "camera": {
            "position": [float(v) for v in camera.position],
            "target": [float(v) for v in camera.target],
            "near": float(camera.znear),
            "far": float(camera.zfar),
            "fov_x_radians": float(camera.FoVx),
            "fov_y_radians": float(camera.FoVy),
            "world_view_finite": bool(torch.isfinite(camera.world_view_transform).all().item()),
            "full_projection_finite": bool(torch.isfinite(camera.full_proj_transform).all().item()),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--point-path", required=True, type=Path)
    parser.add_argument("--motion-path", required=True, type=Path)
    parser.add_argument("--camera-json", type=Path)
    parser.add_argument("--frame", type=int, default=0)
    parser.add_argument("--width", type=int, default=550)
    parser.add_argument("--height", type=int, default=802)
    parser.add_argument("--sh-degree", type=int, default=3)
    parser.add_argument("--max-tile-refs", type=int, default=50_000_000)
    parser.add_argument("--disable-micro-expression", action="store_true")
    parser.add_argument("--render-output", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    point_path = args.point_path.resolve()
    motion_path = args.motion_path.resolve()
    if not point_path.is_file():
        raise FileNotFoundError(f"point cloud not found: {point_path}")
    if not motion_path.is_file():
        raise FileNotFoundError(f"motion file not found: {motion_path}")
    if args.width <= 0 or args.height <= 0:
        raise ValueError("width and height must be positive")
    if args.max_tile_refs <= 0:
        raise ValueError("max-tile-refs must be positive")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is required for the complete GaussianAvatar model diagnostic")

    report = {
        "point_path": str(point_path),
        "motion_path": str(motion_path),
        "motion": _motion_stats(motion_path),
        "frame_requested": args.frame,
        "micro_expression_enabled": not args.disable_micro_expression,
    }

    model_class = FlameGaussianModel if (point_path.parent / "flame_param.npz").is_file() else GaussianModel
    with torch.no_grad():
        gaussians = model_class(args.sh_degree)
        gaussians.load_ply(
            point_path,
            has_target=False,
            motion_path=motion_path,
            load_micro_expression=not args.disable_micro_expression,
        )
        frame_count = int(getattr(gaussians, "num_timesteps", 1) or 1)
        frame = max(0, min(args.frame, frame_count - 1))
        if gaussians.binding is not None:
            gaussians.select_mesh_by_timestep(frame)
        camera = (
            prepare_camera_from_three(args.width, args.height, args.camera_json.resolve())
            if args.camera_json
            else _default_camera(args.width, args.height)
        )

        gaussians.begin_render()
        try:
            geometry = diagnose_geometry(
                gaussians,
                camera,
                args.width,
                args.height,
                args.max_tile_refs,
            )
        finally:
            gaussians.end_render()

        report.update(
            frame=frame,
            frame_count=frame_count,
            geometry=geometry,
            cuda_peak_bytes_before_rasterizer=int(torch.cuda.max_memory_allocated()),
        )

        if args.render_output:
            if not geometry["safe"]:
                report["render_skipped"] = True
            else:
                output = args.render_output.resolve()
                output.parent.mkdir(parents=True, exist_ok=True)
                background = torch.tensor([0.04, 0.05, 0.07], dtype=torch.float32, device="cuda")
                image = render(camera, gaussians, PipelineConfig(), background)["render"]
                image_np = (
                    image.permute(1, 2, 0)
                    .contiguous()
                    .mul(255)
                    .add_(0.5)
                    .clamp_(0, 255)
                    .to("cpu", torch.uint8)
                    .numpy()
                )
                Image.fromarray(image_np).save(output)
                report["render_output"] = str(output)
                report["cuda_peak_bytes_after_rasterizer"] = int(torch.cuda.max_memory_allocated())

    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    print(rendered)
    if args.report:
        report_path = args.report.resolve()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered + "\n", encoding="utf-8")
    return 0 if report["geometry"]["safe"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
