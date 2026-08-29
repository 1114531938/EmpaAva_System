from __future__ import annotations

import json
import os
import shlex
import ssl
import urllib.error
import urllib.request
import subprocess

from avatar_system.character_profiles import get_character_profile
from avatar_system.pipeline.shell_runner import run_bash_in_container


def _https_context():
    try:
        import certifi
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())

def _find_first_value(obj, keys):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, (str, int, float)):
                return str(v)
        for v in obj.values():
            found = _find_first_value(v, keys)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_first_value(item, keys)
            if found is not None:
                return found
    return None


def _latest_user_utterance(batch) -> str:
    if not isinstance(batch, dict):
        return ""
    conversations = batch.get("conversations")
    if not isinstance(conversations, list) or not conversations:
        return ""
    history = conversations[0].get("dialogue_history") if isinstance(conversations[0], dict) else None
    if not isinstance(history, list):
        return ""
    for item in reversed(history):
        if not isinstance(item, dict):
            continue
        text = str(item.get("utterance") or item.get("text") or "").strip()
        if text:
            return text
    return ""


def _load_conversation_context(path: str | None) -> list[dict[str, str]]:
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    turns = data.get("turns") if isinstance(data, dict) else None
    if not isinstance(turns, list):
        return []
    cleaned: list[dict[str, str]] = []
    for turn in turns[-6:]:
        if not isinstance(turn, dict):
            continue
        user = str(turn.get("user") or "").strip()
        assistant = str(turn.get("assistant") or "").strip()
        if user or assistant:
            cleaned.append({"user": user, "assistant": assistant})
    return cleaned


def _response_language(config: dict | None = None, state=None) -> str:
    state_value = getattr(state, "response_language", "") if state is not None else ""
    config = config or {}
    value = state_value or config.get("response_language") or config.get("perception", {}).get("language") or "en"
    return "zh" if str(value).strip().lower() in {"zh", "zh-cn", "chinese", "中文"} else "en"


def _utterance_is_unclear(utterance: str) -> bool:
    compact = "".join(str(utterance or "").split())
    if len(compact) < 2:
        return True
    has_kana_or_hangul = any(
        "\u3040" <= char <= "\u30ff" or "\uac00" <= char <= "\ud7af"
        for char in compact
    )
    return has_kana_or_hangul and len(compact) <= 12


def _fallback_reply_from_batch(batch, language: str = "zh", avatar_id: str | None = None) -> str:
    utterance = _latest_user_utterance(batch)
    language = "zh" if language == "zh" else "en"
    profile = get_character_profile(avatar_id)
    if not utterance or _utterance_is_unclear(utterance):
        if language == "zh":
            return "抱歉，我刚才没有听清。可以再说一遍吗？"
        return "I'm sorry, I couldn't make out what you said clearly. Could you say that once more?"
    limit = 80 if language == "zh" else 90
    if len(utterance) > limit:
        utterance = utterance[: limit - 3].rstrip() + "..."
    if language == "zh":
        dialect = profile.get("zh_dialect_code")
        if dialect == "cantonese":
            return f"你头先讲到「{utterance}」，听落呢件事真系令你好唔舒服。依家最困扰你嘅系边一部分？"
        if dialect == "sichuan":
            return f"你刚才说到“{utterance}”，听起这件事确实让你心头有点不好受。现在最恼火的是哪一部分嘛？"
        if dialect == "shanghai":
            return f"侬刚才讲到“{utterance}”，听起来这桩事体确实让侬蛮难受。现在最困扰侬的是哪一部分？"
        return f"你说到“{utterance}”，听起来这事儿确实挺压在心里的。眼下最让你难受的是哪一块？"
    return f'You mentioned "{utterance}", and it sounds like this is weighing on you. What part feels hardest right now?'


def _english_fallback_reply_from_batch(batch) -> str:
    return _fallback_reply_from_batch(batch, "en")


def _llm_reply_from_batch(
    batch,
    config: dict | None = None,
    conversation_context_path: str | None = None,
    language: str = "en",
) -> tuple[str, str]:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return "", "OPENAI_API_KEY is not configured"

    utterance = _latest_user_utterance(batch)
    if not utterance:
        return "", "No user utterance found for LLM reply"

    config = config or {}
    model = (
        os.environ.get("TASK1_LLM_MODEL")
        or os.environ.get("LLM_MODEL")
        or str(config.get("task1_llm_model") or "nvidia/nemotron-3-super-120b-a12b:free")
    )
    base_url = (
        os.environ.get("OPENAI_BASE_URL")
        or str(config.get("openai_base_url") or "https://api.openai.com/v1")
    ).rstrip("/")

    emotion = ""
    context = ""
    try:
        conv = batch.get("conversations", [{}])[0]
        coe = conv.get("coe", {}) if isinstance(conv, dict) else {}
        emotion = str(coe.get("speaker_emotion") or "")
        context = str(coe.get("scene") or coe.get("video_summary") or "")
    except (AttributeError, IndexError, TypeError):
        pass

    context_turns = _load_conversation_context(conversation_context_path)
    language = "zh" if language == "zh" else "en"
    profile = get_character_profile(config.get("avatar_id"))
    identity_name = profile["name"]
    if language == "zh":
        system_prompt = (
            f"你的身份是 {identity_name}，是男性数字人角色。绝对不要使用 Alex 或其他姓名，也不要临时改变身份。"
            f"角色性格：{profile['personality_zh']}中文交流风格：{profile['reply_zh']}"
            "你正在进行一场自然的视频通话。必须紧扣用户刚才说的具体事情，"
            "只在有依据时点出可能的感受，并给出真诚、贴合语境的回应；如有帮助，最多问一个具体而温和的问题。"
            "有历史对话时要自然承接，不要像每轮重新开始。避免套话，尤其不要机械使用“我听到你……”或“慢慢来”。"
            "日常话题就正常交流，不要强行心理咨询化。使用两到三句适合口语播报的简洁中文。"
            f"只输出用户最终会听到的{profile['zh_dialect']}中文回复，绝对不要输出分析、计划、提示词复述或写作说明。"
            "不要提到语音识别、字幕、内部模型，也不要说自己是 AI。"
        )
        reply_instruction = (
            f"请以 {identity_name} 的身份写出下一句{profile['zh_dialect']}口语回复，必须具体回应这句话。"
        )
    else:
        system_prompt = (
            f"Your identity is {identity_name}, a male digital-human character. Never call yourself Alex or adopt any other name. "
            f"Your character style is: {profile['personality_en']} Stay recognizably in this character on every turn. "
            "You are in a natural video call. "
            "Respond to the concrete situation in the user's actual words. Name a likely feeling only when the words support it, "
            "validate it without exaggerating, and, when useful, ask at most one specific gentle question. "
            "Continue prior dialogue naturally instead of restarting each turn. Avoid stock therapy phrases, especially "
            "'I hear the ...' and 'take it one step at a time'. For everyday topics, converse normally rather than forcing therapy. "
            "Use two or three concise, spoken English sentences. Reply only in English. "
            "Output only the final words the user should hear—never analysis, planning, prompt restatement, or writing notes. "
            "Do not mention ASR, subtitles, internal models, or that you are an AI."
        )
        reply_instruction = (
            f"Write {identity_name}'s next spoken reply in English. Be specific to this utterance and stay in character."
        )

    messages = [
        {
            "role": "system",
            "content": system_prompt,
        }
    ]
    for turn in context_turns:
        if turn.get("user"):
            messages.append({"role": "user", "content": turn["user"]})
        if turn.get("assistant"):
            messages.append({"role": "assistant", "content": turn["assistant"]})

    user = (
        f"User said: {utterance}\n"
        f"Detected emotion: {emotion or 'unknown'}\n"
        f"Visual/context notes: {context or 'none'}\n"
        f"Selected response language: {language}\n"
        f"{reply_instruction}"
    )
    messages.append({"role": "user", "content": user})
    payload = json.dumps(
        {
            "model": model,
            "messages": messages,
            "temperature": float(config.get("task1_llm_temperature", 0.65)),
            "max_tokens": int(config.get("task1_llm_max_tokens", 360)),
            "reasoning": {"effort": "none", "exclude": True},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "http://localhost",
            "X-Title": "EmpaAva_System",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=float(config.get("task1_llm_timeout", 45)),
            context=_https_context(),
        ) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        return "", f"HTTP {exc.code} from {base_url}: {detail}"
    except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        return "", f"{type(exc).__name__}: {exc}"

    try:
        text = str(result["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError) as exc:
        return "", f"Malformed LLM response: {type(exc).__name__}"
    if not text or text.lower() == "none":
        return "", "LLM response did not include message content"
    normalized = text.lstrip().lower()
    meta_prefixes = (
        "we need to respond",
        "we need respond",
        "the user says:",
        "the user said:",
        "system prompt",
        "analysis:",
        "我们需要回应",
        "用户说：",
        "系统提示",
        "分析：",
    )
    if normalized.startswith(meta_prefixes):
        return "", "LLM returned internal planning instead of a user-facing reply"
    if language == "en" and _looks_chinese(text):
        return "", "LLM response did not follow the selected English language"
    if language == "zh" and not _looks_chinese(text):
        return "", "LLM response did not follow the selected Chinese language"
    return " ".join(text.split()), ""


def _should_prefer_llm_reply(config: dict | None = None) -> bool:
    if not os.environ.get("OPENAI_API_KEY"):
        return False
    value = os.environ.get("TASK1_REPLY_MODE") or str((config or {}).get("task1_reply_mode") or "llm")
    return value.strip().lower() not in {"avamerg", "model", "local", "off", "0", "false"}


def _looks_chinese(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in str(text or ""))


class Task1Tool:
    def __init__(self, config: dict):
        self.config = config

    def _cuda_available(self) -> bool:
        try:
            proc = subprocess.run(
                ["nvidia-smi"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0

    def _release_tts_vram(self, state) -> None:
        """Yield all Qwen CUDA memory to AvaMERG; TTS starts it again later."""
        worker_cfg = self.config.get("tts_worker", {})
        if not bool(worker_cfg.get("enabled", False)):
            return
        log_path = os.path.join(state.log_dir, "task1.log")
        try:
            stopped = subprocess.run(
                ["sudo", "-n", "systemctl", "stop", "empaava-qwen-tts.service"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=45,
                check=False,
            )
            if stopped.returncode == 0:
                message = "[qwen3_tts] stopped worker before AvaMERG to release the CUDA context"
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(message + "\n")
                return
        except (OSError, subprocess.TimeoutExpired) as exc:
            stopped = None

        # Fallback for installations where the pipeline user cannot manage systemd.
        url = str(worker_cfg.get("url", "http://127.0.0.1:8788")).rstrip("/")
        request = urllib.request.Request(f"{url}/unload", data=b"{}", method="POST")
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            message = f"[qwen3_tts] yielded GPU memory before AvaMERG: {result}"
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            systemd_detail = stopped.stdout.strip() if stopped is not None else "systemd call failed"
            message = (
                f"[qwen3_tts] GPU-memory yield unavailable; continuing: {type(exc).__name__}: {exc}; "
                f"systemd={systemd_detail}"
            )
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(message + "\n")

    def _write_fallback_reply(self, state, out_json: str, reason: str) -> None:
        with open(state.task1_input_json, "r", encoding="utf-8") as f:
            batch = json.load(f)

        language = _response_language(self.config, state)
        reply_text = _fallback_reply_from_batch(batch, language, self.config.get("avatar_id"))
        payload = {
            "input_json": state.task1_input_json,
            "batch_preview": batch,
            "used_method": "fallback",
            "fallback_reason": reason,
            "raw_result": {
                "reply_text": reply_text,
                "generated_text": reply_text,
            },
            "reply_text": reply_text,
            "response_language": language,
            "response_emotion": batch.get("response_emotion", "warm") if isinstance(batch, dict) else "warm",
        }
        os.makedirs(os.path.dirname(out_json), exist_ok=True)
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        log_path = os.path.join(state.log_dir, "task1.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[task1_fallback] {reason}; wrote {out_json}\n")

    def _load_reply_state(self, state, out_json: str) -> None:
        if not os.path.exists(out_json):
            raise FileNotFoundError(f"Task1 output not found: {out_json}")

        with open(out_json, "r", encoding="utf-8") as f:
            data = json.load(f)

        preferred_text = _find_first_value(
            data,
            keys={"tts_text", "subtitle_text", "spoken_text", "english_tts_text"},
        )
        reply_text = _find_first_value(
            data,
            keys={"reply_text", "response", "reply", "generated_text", "replyText"},
        )
        reply_style = _find_first_value(
            data,
            keys={"response_emotion", "style", "emotion", "reply_style"},
        )

        batch = data.get("batch_preview")
        if not isinstance(batch, dict):
            try:
                with open(state.task1_input_json, "r", encoding="utf-8") as f:
                    batch = json.load(f)
            except (OSError, json.JSONDecodeError):
                batch = {}

        llm_reply = ""
        llm_error = ""
        language = _response_language(self.config, state)
        utterance = _latest_user_utterance(batch)
        if _utterance_is_unclear(utterance):
            llm_error = "User utterance was too unclear for a grounded reply"
        elif _should_prefer_llm_reply(self.config):
            llm_reply, llm_error = _llm_reply_from_batch(
                batch,
                self.config,
                getattr(state, "conversation_context_json", None),
                language,
            )

        if llm_reply:
            reply_text = llm_reply
        elif language == "en" and preferred_text and not _looks_chinese(preferred_text) and not llm_error:
            reply_text = preferred_text
        else:
            reply_text = _fallback_reply_from_batch(batch, language, self.config.get("avatar_id"))

        if reply_text:
            data["reply_text"] = reply_text
            data["tts_text"] = reply_text
            data["response_language"] = language
            if llm_reply:
                data["llm_reply_used"] = True
            elif llm_error:
                data["llm_reply_used"] = False
                data["llm_error"] = llm_error
            raw_result = data.get("raw_result")
            if isinstance(raw_result, dict):
                raw_result["reply_text"] = reply_text
                raw_result["generated_text"] = reply_text
            with open(out_json, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)

        if llm_error:
            log_path = os.path.join(state.log_dir, "task1.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[task1_llm] {llm_error}\n")

        state.task1_reply_json = out_json
        state.reply_text = reply_text
        state.reply_style = reply_style

    def _try_worker(self, state, out_json: str) -> bool:
        worker_cfg = self.config.get("avamerg_worker", {})
        if not bool(worker_cfg.get("enabled", False)):
            return False

        url = str(worker_cfg.get("url", "http://127.0.0.1:8789")).rstrip("/")
        timeout = float(worker_cfg.get("timeout", 240))
        log_path = os.path.join(state.log_dir, "task1.log")

        def _log(message: str) -> None:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(message + "\n")

        try:
            with urllib.request.urlopen(f"{url}/health", timeout=2) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            if not health.get("ok"):
                _log(f"[avamerg_worker] unhealthy response: {health}")
                return False
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            _log(f"[avamerg_worker] unavailable, falling back to subprocess: {exc}")
            return False

        payload = json.dumps(
            {
                "input_json": state.task1_input_json,
                "out_json": out_json,
                "audio_path": (
                    os.path.abspath(state.input_wav)
                    if getattr(state, "input_wav", None) and os.path.isfile(state.input_wav)
                    else None
                ),
                "video_path": (
                    os.path.abspath(state.input_video)
                    if getattr(state, "input_video", None) and os.path.isfile(state.input_video)
                    else None
                ),
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{url}/infer",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            _log(f"[avamerg_worker] infer failed, falling back to subprocess: {exc}")
            return False

        if not result.get("ok"):
            _log(f"[avamerg_worker] infer returned error, falling back: {result}")
            return False
        if not os.path.exists(out_json):
            _log(f"[avamerg_worker] output missing after infer, falling back: {out_json}")
            return False

        try:
            with open(out_json, "r", encoding="utf-8") as f:
                worker_output = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            _log(f"[avamerg_worker] output unreadable after infer: {exc}")
            return False
        if not worker_output.get("inference_succeeded"):
            _log(
                "[avamerg_worker] model inference did not succeed; "
                f"modalities={worker_output.get('modalities')} error={worker_output.get('error')}"
            )

        _log(f"[avamerg_worker] inferred via worker: {json.dumps(result, ensure_ascii=False)[:4000]}")
        return True

    def run(self, state):
        p = self.config["paths"]
        root = p["avamerg_root"]
        venv = p["avamerg_venv"]
        container_image = p["gaussian_container_image"]
        out_dir = os.path.join(state.run_dir, "task1")
        py = os.path.join(venv, "bin/python")

        if not os.path.lexists(py):
            raise FileNotFoundError(f"AvaMERG python not found: {py}")

        os.makedirs(out_dir, exist_ok=True)
        out_json = os.path.join(out_dir, f"{state.base_name}_task1_reply.json")

        if not bool(self.config.get("resident_workers", {}).get("enabled", False)):
            self._release_tts_vram(state)

        if self._try_worker(state, out_json):
            self._load_reply_state(state, out_json)
            return

        if not self._cuda_available():
            self._write_fallback_reply(state, out_json, "CUDA/GPU is unavailable, skipping AvaMERG 7B inference")
            self._load_reply_state(state, out_json)
            return

        q = shlex.quote
        cmd = f"""
        export PYTHONPATH={q(os.path.join(root, "merg_code"))}:{q(root)}:$PYTHONPATH
        cd {q(root)}
        {q(py)} run_task1_infer.py \
          --input_json {q(state.task1_input_json)} \
          --out_json {q(out_json)}
        """
        run_bash_in_container(cmd, container_image, os.path.join(state.log_dir, "task1.log"))

        self._load_reply_state(state, out_json)
