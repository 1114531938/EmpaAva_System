from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import torch

ROOT = Path(__file__).resolve().parent
MERG_CODE = ROOT / "merg_code"
sys.path.insert(0, str(MERG_CODE))
sys.path.insert(0, str(ROOT))

from run_task1_infer import (  # noqa: E402
    attach_batch_to_args,
    build_args,
    build_single_batch,
    load_json,
    normalize_output,
    save_json,
    to_jsonable,
    try_infer,
)
from model import load_model  # noqa: E402


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


class AvaMERGEngine:
    def __init__(self, save_path: str | None = None, log_path: str | None = None) -> None:
        self.lock = threading.Lock()
        self.cfg = build_args(save_path=save_path, log_path=log_path)
        self.agent = load_model(self.cfg)
        self.device = str(getattr(self.agent, "device", "unknown"))
        self.dtype = str(getattr(self.agent, "inference_dtype", "unknown"))

    def _set_modality_config(
        self,
        audio_dir: Path,
        video_dir: Path,
        audio_enabled: bool,
        video_enabled: bool,
    ) -> None:
        values = {
            "audio_path": str(audio_dir),
            "video_path": str(video_dir),
            "audio_enabled": audio_enabled,
            "video_enabled": video_enabled,
        }
        targets = [self.cfg, self.agent.args]
        model = getattr(self.agent, "model", None)
        if model is not None and isinstance(getattr(model, "args", None), dict):
            targets.append(model.args)
        module = getattr(getattr(self.agent, "ds_engine", None), "module", None)
        if module is not None and isinstance(getattr(module, "args", None), dict):
            targets.append(module.args)
        for target in targets:
            target.update(values)

    @staticmethod
    def _stage_current_turn(
        batch: dict[str, Any],
        source_path: str | None,
        target_dir: Path,
        extension: str,
    ) -> bool:
        if not source_path or not Path(source_path).is_file():
            return False
        dia_ids = batch.get("dia_ids") or []
        conversations = batch.get("conversations") or []
        staged = False
        for index, dia_id in enumerate(dia_ids):
            conversation = conversations[index] if index < len(conversations) else {}
            history = conversation.get("dialogue_history") if isinstance(conversation, dict) else []
            utterance_index = len(history) if isinstance(history, list) else 0
            if utterance_index < 1:
                continue
            target = target_dir / f"dia{dia_id}utt{utterance_index}{extension}"
            shutil.copy2(source_path, target)
            staged = True
        return staged

    def infer_file(
        self,
        input_json: str,
        out_json: str,
        audio_path: str | None = None,
        video_path: str | None = None,
    ) -> dict[str, Any]:
        sample = load_json(input_json)
        batch = build_single_batch(sample)

        with self.lock:
            with tempfile.TemporaryDirectory(prefix="empaava-avamerg-") as temp_root:
                modality_root = Path(temp_root)
                audio_dir = modality_root / "audio"
                video_dir = modality_root / "video"
                audio_dir.mkdir()
                video_dir.mkdir()
                audio_enabled = self._stage_current_turn(
                    batch, audio_path, audio_dir, ".wav"
                )
                video_enabled = self._stage_current_turn(
                    batch, video_path, video_dir, ".mp4"
                )
                self._set_modality_config(
                    audio_dir,
                    video_dir,
                    audio_enabled=audio_enabled,
                    video_enabled=video_enabled,
                )
                attach_batch_to_args(self.cfg, batch)
                # Keep agent.args pointed at the same mutable config, but update defensively.
                attach_batch_to_args(self.agent.args, batch)
                with torch.no_grad():
                    ret = try_infer(self.agent, batch)

        normalized = normalize_output(ret)
        inference_succeeded = bool(normalized.get("used_method")) and not normalized.get("error")
        out = {
            "input_json": str(Path(input_json).resolve()),
            "batch_preview": to_jsonable(batch),
            "modalities": {
                "audio_staged": audio_enabled,
                "video_staged": video_enabled,
                "audio_used": audio_enabled and inference_succeeded,
                "video_used": video_enabled and inference_succeeded,
            },
            "inference_succeeded": inference_succeeded,
        }
        out.update(normalized)
        save_json(out, out_json)
        return out


class AvaMERGRequestHandler(BaseHTTPRequestHandler):
    engine: AvaMERGEngine

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write("[avamerg_worker] " + format % args + "\n")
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
                "device": self.engine.device,
                "dtype": self.engine.dtype,
            },
        )

    def do_POST(self) -> None:
        if self.path != "/infer":
            _json_response(self, 404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            input_json = str(payload["input_json"])
            out_json = str(payload["out_json"])
            result = self.engine.infer_file(
                input_json,
                out_json,
                audio_path=payload.get("audio_path"),
                video_path=payload.get("video_path"),
            )
            _json_response(self, 200, {"ok": True, "out_json": out_json, "result": result})
        except Exception as exc:
            _json_response(self, 500, {"ok": False, "error": str(exc)})


def main() -> None:
    parser = argparse.ArgumentParser(description="Long-lived AvaMERG Task1 worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8789)
    parser.add_argument("--save_path", default=None)
    parser.add_argument("--log_path", default=None)
    args = parser.parse_args()

    torch.set_num_threads(1)
    print("[avamerg_worker] loading AvaMERG model...", flush=True)
    AvaMERGRequestHandler.engine = AvaMERGEngine(
        save_path=args.save_path,
        log_path=args.log_path,
    )
    print(
        f"[avamerg_worker] ready on http://{args.host}:{args.port} "
        f"device={AvaMERGRequestHandler.engine.device} "
        f"dtype={AvaMERGRequestHandler.engine.dtype}",
        flush=True,
    )
    server = ThreadingHTTPServer((args.host, args.port), AvaMERGRequestHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
