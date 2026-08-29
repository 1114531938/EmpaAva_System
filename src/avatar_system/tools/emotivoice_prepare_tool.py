from __future__ import annotations

import json
import os

from avatar_system.character_profiles import get_character_profile


class EmotiVoicePrepareTool:
    """Prepare a Qwen3-TTS request while retaining the legacy stage name."""

    def __init__(self, config: dict):
        self.config = config

    def run(self, state):
        paths = self.config["paths"]
        input_dir = paths["qwen_tts_input_dir"]
        os.makedirs(input_dir, exist_ok=True)

        profile = get_character_profile(state.avatar_id)
        language = "zh" if str(state.response_language).lower() == "zh" else "en"
        speaker_key = "qwen_speaker_zh" if language == "zh" else "qwen_speaker_en"
        speaker = profile.get(speaker_key) or profile["qwen_speaker"]
        out_json = os.path.join(input_dir, f"{state.base_name}_qwen3_tts.json")
        request = {
            "schema": 1,
            "engine": "qwen3-tts",
            "model": self.config.get("tts", {}).get(
                "model", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
            ),
            "avatar_id": str(state.avatar_id),
            "character": profile["name"],
            "gender": profile["gender"],
            "speaker": speaker,
            "language": language,
            "dialect": profile["zh_dialect"] if language == "zh" else "Neutral American English",
            "style": str(state.reply_style or "warm"),
            "text": str(state.reply_text or "").strip(),
        }
        if not request["text"]:
            raise ValueError("Reply text is empty before Qwen3-TTS synthesis")

        with open(out_json, "w", encoding="utf-8") as handle:
            json.dump(request, handle, ensure_ascii=False, indent=2)

        # Keep the old state field for compatibility with manifests and resume logic.
        state.emotivoice_txt = out_json
        state.extra.setdefault("qwen3_tts", {}).update(request)
        state.extra["qwen3_tts"]["request_json"] = out_json
