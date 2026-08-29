from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
TORCH_SITE_PACKAGES = os.environ.get(
    "QWEN_TTS_TORCH_SITE_PACKAGES",
    str(PROJECT_ROOT / "runtime/cache/venvs/perception/lib/python3.10/site-packages"),
)
if TORCH_SITE_PACKAGES and TORCH_SITE_PACKAGES not in sys.path:
    sys.path.append(TORCH_SITE_PACKAGES)
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

import soundfile as sf
import torch
from qwen_tts import Qwen3TTSModel

from avatar_system.character_profiles import emotion_instruction, get_character_profile


DEFAULT_MODEL = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"


class QwenTTSRuntime:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.lock = threading.Lock()
        self.model = None
        with self.lock:
            self._load_model_locked()

    def _load_model_locked(self):
        if self.model is not None:
            return self.model
        self.model = Qwen3TTSModel.from_pretrained(
            self.model_name,
            device_map="cuda:0",
            dtype=torch.float16,
            attn_implementation=os.environ.get("QWEN_TTS_ATTN", "sdpa"),
        )
        return self.model

    def status(self) -> dict:
        # Health must remain responsive while a synthesis request holds the model lock.
        loaded = self.model is not None
        return {
            "ok": True,
            "engine": "qwen3-tts",
            "model": self.model_name,
            "device": "cuda:0",
            "model_loaded": loaded,
            "busy": self.lock.locked(),
        }

    def unload(self) -> dict:
        with self.lock:
            was_loaded = self.model is not None
            self.model = None
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.ipc_collect()
        return {
            "ok": True,
            "engine": "qwen3-tts",
            "model_loaded": False,
            "released": was_loaded,
        }

    def synthesize(self, request: dict, output_wav: str) -> dict:
        text = str(request.get("text") or "").strip()
        if not text:
            raise ValueError("TTS request text is empty")

        avatar_id = str(request.get("avatar_id") or "306")
        language_code = "zh" if str(request.get("language") or "en").lower() == "zh" else "en"
        profile = get_character_profile(avatar_id)
        speaker_key = "qwen_speaker_zh" if language_code == "zh" else "qwen_speaker_en"
        speaker = str(request.get("speaker") or profile.get(speaker_key) or profile["qwen_speaker"])
        style = str(request.get("style") or request.get("emotion") or "warm")
        base_instruction = profile["voice_zh" if language_code == "zh" else "voice_en"]
        instruct = f"{base_instruction} {emotion_instruction(style, language_code)}".strip()
        language = "Chinese" if language_code == "zh" else "English"

        output_path = Path(output_wav).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            model = self._load_model_locked()
            wavs, sample_rate = model.generate_custom_voice(
                text=text,
                language=language,
                speaker=speaker,
                instruct=instruct,
            )
        if not wavs:
            raise RuntimeError("Qwen3-TTS returned no audio")
        sf.write(str(output_path), wavs[0], sample_rate)
        return {
            "ok": True,
            "engine": "qwen3-tts",
            "model": self.model_name,
            "avatar_id": avatar_id,
            "character": profile["name"],
            "speaker": speaker,
            "language": language_code,
            "dialect": profile["zh_dialect"] if language_code == "zh" else "Neutral American English",
            "sample_rate": int(sample_rate),
            "output_wav": str(output_path),
        }


def build_handler(runtime: QwenTTSRuntime):
    class Handler(BaseHTTPRequestHandler):
        server_version = "EmpaAvaQwenTTS/1.0"

        def log_message(self, format_string, *args):
            sys.stderr.write("[qwen3_tts] " + (format_string % args) + "\n")

        def send_payload(self, payload: dict, status: int = HTTPStatus.OK):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/") != "/health":
                self.send_payload({"ok": False, "error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_payload(runtime.status())

        def do_POST(self):
            endpoint = self.path.rstrip("/")
            if endpoint == "/unload":
                self.send_payload(runtime.unload())
                return
            if endpoint != "/synthesize":
                self.send_payload({"ok": False, "error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 2_000_000:
                    raise ValueError("invalid request size")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                output_wav = str(payload.pop("output_wav", "")).strip()
                if not output_wav:
                    raise ValueError("output_wav is required")
                result = runtime.synthesize(payload, output_wav)
            except Exception as exc:
                self.send_payload(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            self.send_payload(result)

    return Handler


def load_request(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("TTS request must be a JSON object")
    return data


def main():
    parser = argparse.ArgumentParser(description="Qwen3-TTS worker and one-shot synthesizer")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--model", default=os.environ.get("QWEN_TTS_MODEL", DEFAULT_MODEL))
    parser.add_argument("--request", default="")
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    runtime = QwenTTSRuntime(args.model)
    if args.request:
        if not args.output:
            parser.error("--output is required with --request")
        print(json.dumps(runtime.synthesize(load_request(args.request), args.output), ensure_ascii=False))
        return

    server = ThreadingHTTPServer((args.host, args.port), build_handler(runtime))
    print(
        json.dumps(
            {
                "event": "ready",
                "engine": "qwen3-tts",
                "model": args.model,
                "host": args.host,
                "port": args.port,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
