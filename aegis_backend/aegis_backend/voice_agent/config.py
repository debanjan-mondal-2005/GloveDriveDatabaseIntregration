"""Configuration loader for voice_agent reading shared config/.env."""

from dataclasses import dataclass
import os
from pathlib import Path
import re


@dataclass(frozen=True)
class VoiceConfig:
    """Runtime settings for the standalone Stage 1 voice agent."""

    api_url: str = "http://127.0.0.1:8000"
    voice_secret: str = ""
    default_drive_s: float = 2.0
    max_drive_s: float = 10.0
    max_drive_rev_s: float = 3.0
    max_drive_turn_s: float = 3.0
    ptt_key: str = "space"
    mic_switch_key: str = "f9"
    mic_device: str = "auto"
    whisper_model: str = "small.en"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    tts_engine: str = "elevenlabs"
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = "EXAVITQu4vr4xnSDxMaL"
    elevenlabs_model_id: str = "eleven_flash_v2_5"
    tts_gender: str = "female"
    gemini_api_key: str = ""
    gemini_model: str = ""
    gemini_fallback_models: tuple[str, ...] = ()
    ollama_enabled: bool = False
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:3b"


def _float_env(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def default_env_path() -> Path:
    return Path(__file__).resolve().parent.parent / "config" / ".env"


def save_env_setting(key: str, value: str, env_path: Path | None = None) -> Path:
    """Update or append a single KEY=value line in config/.env."""
    path = env_path or default_env_path()
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    new_line = f"{key}={value}"
    replaced = False
    for idx, line in enumerate(lines):
        if pattern.match(line):
            lines[idx] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load_config(env_path: Path | None = None) -> VoiceConfig:
    """Load voice settings from config/.env without mutating system env unnecessarily."""
    resolved = env_path or default_env_path()
    if resolved.exists():
        try:
            from dotenv import load_dotenv

            load_dotenv(resolved, override=False)
        except ImportError:
            pass

    max_fwd = _float_env("MAX_DRIVE_S", 10.0)
    raw_mic = os.getenv("MIC_DEVICE")
    ollama_flag = (os.getenv("OLLAMA_ENABLED") or "false").strip().lower() in ("1", "true", "yes", "on")
    raw_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS") or ""
    fallbacks = tuple(p.strip() for p in raw_fallbacks.split(",") if p.strip())
    return VoiceConfig(
        api_url=(os.getenv("VOICE_API_URL") or "http://127.0.0.1:8000").strip().rstrip("/"),
        voice_secret=(os.getenv("VOICE_SECRET") or "").strip(),
        default_drive_s=_float_env("DEFAULT_DRIVE_S", 2.0),
        max_drive_s=max_fwd,
        max_drive_rev_s=min(_float_env("MAX_DRIVE_REV_S", 3.0), max_fwd),
        max_drive_turn_s=min(_float_env("MAX_DRIVE_TURN_S", 3.0), max_fwd),
        ptt_key=(os.getenv("PTT_KEY") or "space").strip().lower(),
        mic_switch_key=(os.getenv("MIC_SWITCH_KEY") or "f9").strip().lower(),
        mic_device=(raw_mic if raw_mic is not None else "auto").strip() or "auto",
        whisper_model=(os.getenv("WHISPER_MODEL") or "small.en").strip(),
        whisper_device=(os.getenv("WHISPER_DEVICE") or "cpu").strip(),
        whisper_compute_type=(os.getenv("WHISPER_COMPUTE_TYPE") or "int8").strip(),
        tts_engine=(os.getenv("TTS_ENGINE") or "elevenlabs").strip().lower(),
        elevenlabs_api_key=(os.getenv("ELEVENLABS_API_KEY") or "").strip(),
        elevenlabs_voice_id=(os.getenv("ELEVENLABS_VOICE_ID") or "EXAVITQu4vr4xnSDxMaL").strip(),
        elevenlabs_model_id=(os.getenv("ELEVENLABS_MODEL_ID") or "eleven_flash_v2_5").strip(),
        tts_gender=(os.getenv("TTS_GENDER") or "female").strip().lower(),
        gemini_api_key=(os.getenv("GEMINI_API_KEY") or "").strip(),
        gemini_model=(os.getenv("GEMINI_MODEL") or "").strip(),
        gemini_fallback_models=fallbacks,
        ollama_enabled=ollama_flag,
        ollama_url=(os.getenv("OLLAMA_URL") or "http://127.0.0.1:11434").strip().rstrip("/"),
        ollama_model=(os.getenv("OLLAMA_MODEL") or "qwen2.5:3b").strip(),
    )
