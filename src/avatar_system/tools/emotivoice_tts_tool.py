from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request


class EmotiVoiceTTSTool:
    """Synthesize with Qwen3-TTS while retaining the legacy class import."""

    def __init__(self, config: dict):
        self.config = config

    @staticmethod
    def _log_path(state) -> str:
        return os.path.join(state.log_dir, "qwen3_tts.log")

    def _log(self, state, message: str) -> None:
        log_path = self._log_path(state)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(message + "\n")

    def _load_request(self, state) -> dict:
        with open(state.emotivoice_txt, "r", encoding="utf-8") as handle:
            request = json.load(handle)
        if not isinstance(request, dict):
            raise ValueError("Qwen3-TTS request must be a JSON object")
        return request

    def _try_worker(self, state, out_wav: str) -> bool:
        worker_cfg = self.config.get("tts_worker", {})
        if not bool(worker_cfg.get("enabled", False)):
            return False

        url = str(worker_cfg.get("url", "http://127.0.0.1:8788")).rstrip("/")
        timeout = float(worker_cfg.get("timeout", 180))
        startup_timeout = float(worker_cfg.get("startup_timeout", 180))

        def healthcheck() -> dict | None:
            try:
                with urllib.request.urlopen(f"{url}/health", timeout=3) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if result.get("ok") and result.get("engine") == "qwen3-tts":
                    return result
            except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
                pass
            return None

        health = healthcheck()
        if health is None:
            self._log(state, "[qwen3_tts_worker] starting service after AvaMERG released the GPU")
            try:
                started = subprocess.run(
                    ["sudo", "-n", "systemctl", "start", "empaava-qwen-tts.service"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=45,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._log(state, f"[qwen3_tts_worker] service start failed: {type(exc).__name__}: {exc}")
                return False
            if started.returncode != 0:
                self._log(state, f"[qwen3_tts_worker] service start returned {started.returncode}: {started.stdout}")
                return False
            deadline = time.monotonic() + startup_timeout
            while time.monotonic() < deadline:
                health = healthcheck()
                if health is not None:
                    break
                time.sleep(2)
        if health is None:
            self._log(state, "[qwen3_tts_worker] did not become ready; using one-shot fallback")
            return False
        self._log(state, f"[qwen3_tts_worker] ready: {json.dumps(health, ensure_ascii=False)}")

        payload = self._load_request(state)
        payload["output_wav"] = out_wav
        request = urllib.request.Request(
            f"{url}/synthesize",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            self._log(state, f"[qwen3_tts_worker] synthesis failed; using one-shot fallback: {exc}")
            return False

        if not result.get("ok") or not os.path.exists(out_wav):
            self._log(state, f"[qwen3_tts_worker] invalid synthesis result: {result}")
            return False
        self._log(state, f"[qwen3_tts_worker] {json.dumps(result, ensure_ascii=False)}")
        state.extra.setdefault("qwen3_tts", {}).update(result)
        return True

    def _run_one_shot(self, state, out_wav: str) -> None:
        paths = self.config["paths"]
        python = os.path.join(paths["qwen_tts_venv"], "bin", "python")
        script = os.path.join(paths["qwen_tts_root"], "qwen_tts_worker.py")
        if not os.path.exists(python):
            raise FileNotFoundError(f"Qwen3-TTS python not found: {python}")
        if not os.path.exists(script):
            raise FileNotFoundError(f"Qwen3-TTS runtime not found: {script}")

        env = os.environ.copy()
        env["QWEN_TTS_MODEL"] = str(
            self.config.get("tts", {}).get("model", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice")
        )
        env["QWEN_TTS_TORCH_SITE_PACKAGES"] = str(paths["qwen_tts_torch_site_packages"])
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = paths["project_src"] + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
        command = [python, script, "--request", state.emotivoice_txt, "--output", out_wav]
        completed = subprocess.run(
            command,
            cwd=paths["qwen_tts_root"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=float(self.config.get("tts", {}).get("one_shot_timeout", 600)),
            check=False,
        )
        self._log(state, completed.stdout)
        if completed.returncode != 0:
            raise RuntimeError(f"Qwen3-TTS one-shot synthesis failed with exit code {completed.returncode}")
        if not os.path.exists(out_wav):
            raise FileNotFoundError(f"Qwen3-TTS did not create output: {out_wav}")

    def run(self, state):
        run_output_dir = os.path.join(state.run_dir, "outputs")
        os.makedirs(run_output_dir, exist_ok=True)
        run_wav_path = os.path.join(run_output_dir, "reply.wav")

        if not self._try_worker(state, run_wav_path):
            self._run_one_shot(state, run_wav_path)

        state.reply_wav = run_wav_path
