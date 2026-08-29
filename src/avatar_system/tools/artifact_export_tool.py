from __future__ import annotations

import json
import os
import shutil
import shlex
import urllib.error
import urllib.request

from avatar_system.pipeline.config import project_path
from avatar_system.pipeline.shell_runner import build_apptainer_exec_command, run_bash_in_container


class ArtifactExportTool:
    def __init__(self, config: dict):
        self.config = config

    @staticmethod
    def _append_log(log_path: str, message: str) -> None:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write(message.rstrip() + "\n")

    @staticmethod
    def _call_gaussian_worker(url: str, timeout: float, payload: dict) -> tuple[dict | None, str | None]:
        request = urllib.request.Request(
            url.rstrip("/") + "/export_video",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
            if not result.get("ok"):
                return None, str(result.get("error") or "Gaussian worker returned an unknown error")
            return result, None
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("error")
            except Exception:
                detail = None
            return None, f"HTTP {exc.code}: {detail or exc.reason}"
        except Exception as exc:
            return None, str(exc)

    def run(self, state, export_video: bool = True):
        p = self.config["paths"]
        runtime = self.config.get("runtime", {})

        artifact_dir = os.path.join(state.run_dir, "artifacts")
        os.makedirs(artifact_dir, exist_ok=True)
        state.artifact_dir = artifact_dir

        if state.reply_wav and os.path.exists(state.reply_wav):
            out_wav = os.path.join(artifact_dir, "reply.wav")
            shutil.copy2(state.reply_wav, out_wav)
            state.artifact_reply_wav = out_wav

        if state.flame_motion_npz and os.path.exists(state.flame_motion_npz):
            out_npz = os.path.join(artifact_dir, "flame_motion.npz")
            shutil.copy2(state.flame_motion_npz, out_npz)
            state.artifact_flame_motion_npz = out_npz

        if not export_video:
            return
        if not state.point_cloud_path or not state.flame_motion_npz or not state.reply_wav:
            state.video_export_error = "Missing point cloud, motion npz, or reply wav; skipped video export."
            return

        gaussian_root = p["gaussian_root"]
        container_image = p["gaussian_container_image"]
        gaussian_python = os.path.join(p["gaussian_venv"], "bin/python")
        exporter_py = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "export_gaussian_video.py")
        )
        out_video = os.path.join(artifact_dir, "final_video.mp4")
        enhanced_audio = os.path.join(artifact_dir, "reply_enhanced.wav")
        frames_dir = os.path.join(artifact_dir, "frames")
        ffmpeg = runtime.get(
            "ffmpeg",
            "/usr/bin/ffmpeg",
        )
        audio_filter = runtime.get(
            "audio_filter",
            "highpass=f=70,lowpass=f=7600,alimiter=limit=0.891:attack=5:release=50:level=false,aresample=48000",
        )
        q = shlex.quote
        background_image = getattr(state, "background_image", None)
        background_arg = f" --background_image {q(background_image)}" if background_image and os.path.exists(background_image) else ""
        worker_config = self.config.get("gaussian_worker", {})
        if bool(worker_config.get("enabled", False)):
            worker_url = str(worker_config.get("url", "http://127.0.0.1:8792"))
            worker_payload = {
                "point_path": state.point_cloud_path,
                "motion_path": state.flame_motion_npz,
                "audio_path": state.reply_wav,
                "out_video": out_video,
                "frames_dir": frames_dir,
                "enhanced_audio_out": enhanced_audio,
                "audio_filter": audio_filter,
                "fps": int(runtime.get("video_fps", 25)),
                "width": int(runtime.get("video_width", 550)),
                "height": int(runtime.get("video_height", 802)),
                "ffmpeg": ffmpeg,
                "background_image": background_image if background_image and os.path.exists(background_image) else None,
                "sync_mode": "preserve_motion",
            }
            log_path = os.path.join(state.log_dir, "artifact_export.log")
            state.video_export_command = f"POST {worker_url.rstrip('/')}/export_video (resident Gaussian worker)"
            result, worker_error = self._call_gaussian_worker(
                worker_url,
                float(worker_config.get("timeout", 600)),
                worker_payload,
            )
            if result is not None and os.path.exists(out_video):
                self._append_log(
                    log_path,
                    "Gaussian resident worker completed: "
                    f"frames={result.get('frame_count')} elapsed_seconds={result.get('elapsed_seconds')} "
                    f"cached_models={result.get('cached_models')}",
                )
                state.output_video = out_video
                if os.path.exists(enhanced_audio):
                    state.artifact_enhanced_reply_wav = enhanced_audio
                if not bool(runtime.get("export_white_model_video", True)):
                    return
            else:
                self._append_log(
                    log_path,
                    f"Gaussian resident worker unavailable; falling back to one-shot exporter: {worker_error}",
                )

        base_cmd = f"""
        cd {q(gaussian_root)}
        {q(gaussian_python)} {q(exporter_py)} \
          --gaussian_root {q(gaussian_root)} \
          --point_path {q(state.point_cloud_path)} \
          --motion_path {q(state.flame_motion_npz)} \
          --audio_path {q(state.reply_wav)} \
          --out_video {q(out_video)} \
          --frames_dir {q(frames_dir)} \
          --enhanced_audio_out {q(enhanced_audio)} \
          --audio_filter {q(audio_filter)} \
          --render_mode gaussian \
          --fps {q(str(runtime.get("video_fps", 25)))} \
          --width {q(str(runtime.get("video_width", 550)))} \
          --height {q(str(runtime.get("video_height", 802)))} \
          --ffmpeg {q(ffmpeg)}{background_arg}
        """
        state.video_export_command = build_apptainer_exec_command(base_cmd, container_image)

        return_code, _, stderr = run_bash_in_container(
            base_cmd,
            container_image,
            os.path.join(state.log_dir, "artifact_export.log"),
            check=False,
        )
        if return_code != 0:
            state.video_export_error = stderr
            return

        if os.path.exists(out_video):
            state.output_video = out_video
        else:
            state.video_export_error = f"Video export command finished but output was not found: {out_video}"
            return
        if os.path.exists(enhanced_audio):
            state.artifact_enhanced_reply_wav = enhanced_audio

        white_video = os.path.join(artifact_dir, "white_model.mp4")
        if bool(runtime.get("export_white_model_video", True)):
            white_frames_dir = os.path.join(artifact_dir, "white_frames")
            white_cmd = f"""
            cd {q(gaussian_root)}
            {q(gaussian_python)} {q(exporter_py)} \
              --gaussian_root {q(gaussian_root)} \
              --point_path {q(state.point_cloud_path)} \
              --motion_path {q(state.flame_motion_npz)} \
              --audio_path {q(enhanced_audio if os.path.exists(enhanced_audio) else state.reply_wav)} \
              --out_video {q(white_video)} \
              --frames_dir {q(white_frames_dir)} \
              --audio_filter '' \
              --render_mode white_mesh \
              --fps {q(str(runtime.get("video_fps", 25)))} \
              --width {q(str(runtime.get("video_width", 550)))} \
              --height {q(str(runtime.get("video_height", 802)))} \
              --ffmpeg {q(ffmpeg)}
            """
            state.video_export_command += "\n\n" + build_apptainer_exec_command(white_cmd, container_image)
            white_return_code, _, white_stderr = run_bash_in_container(
                white_cmd,
                container_image,
                os.path.join(state.log_dir, "artifact_export.log"),
                check=False,
            )
            if white_return_code == 0 and os.path.exists(white_video):
                state.output_white_model_video = white_video
            elif white_return_code != 0:
                state.video_export_error = f"White model export failed, final_video is still available:\n{white_stderr}"
