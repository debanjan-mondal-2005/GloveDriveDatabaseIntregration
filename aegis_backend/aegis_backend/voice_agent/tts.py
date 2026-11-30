"""Pluggable Text-to-Speech adapters: ElevenLabs female voice + Windows female SAPI5 fallback."""

from abc import ABC, abstractmethod
import io
import json
import queue
import threading
import urllib.error
import urllib.request

DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"  # Sarah (expressive female pre-made voice)
DEFAULT_ELEVENLABS_MODEL_ID = "eleven_flash_v2_5"


class TTSEngine(ABC):
    """Minimal TTS interface for cloud (ElevenLabs) and local female fallback engines."""

    @abstractmethod
    def speak(self, text: str) -> None:
        """Speak text aloud synchronously or queue until spoken."""

    def close(self) -> None:
        """Release underlying audio resources if any."""


class NullTTSEngine(TTSEngine):
    """Silent TTS adapter used in unit tests and --silent runs."""

    def __init__(self) -> None:
        self.spoken: list[str] = []

    def speak(self, text: str) -> None:
        if text:
            self.spoken.append(text)


def _select_sapi_female_voice(voice_obj) -> None:
    """Pick a female Windows SAPI5 voice (preferring Zira, then Hazel, then any Gender=Female)."""
    try:
        female_voices = voice_obj.GetVoices("Gender=Female")
        count = int(getattr(female_voices, "Count", 0))
        chosen = None
        for idx in range(count):
            cand = female_voices.Item(idx)
            desc = str(cand.GetDescription() or "").lower()
            if "zira" in desc:
                chosen = cand
                break
            if chosen is None:
                chosen = cand
        if chosen is not None:
            voice_obj.Voice = chosen
            return
        all_voices = voice_obj.GetVoices()
        for idx in range(int(getattr(all_voices, "Count", 0))):
            cand = all_voices.Item(idx)
            desc = str(cand.GetDescription() or "").lower()
            if any(name in desc for name in ("zira", "hazel", "female")):
                voice_obj.Voice = cand
                return
    except Exception:
        pass


def _decode_mp3_to_pcm(mp3_bytes: bytes) -> tuple[object, int]:
    """Decode ElevenLabs MP3 audio bytes in memory using PyAV (installed with faster-whisper)."""
    import av  # type: ignore
    import numpy as np

    with av.open(io.BytesIO(mp3_bytes), format="mp3") as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise RuntimeError("No audio stream in ElevenLabs MP3 response")
        sr = int(stream.codec_context.sample_rate or 44100)
        resampler = av.AudioResampler(format="flt", layout="mono", rate=sr)
        chunks = []
        for packet in container.demux(stream):
            for frame in packet.decode():
                for out_frame in resampler.resample(frame):
                    chunks.append(out_frame.to_ndarray().reshape(-1))
        for out_frame in resampler.resample(None):
            chunks.append(out_frame.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros((0,), dtype=np.float32), sr
    return np.concatenate(chunks).astype(np.float32, copy=False), sr


def _play_pcm(audio_f32, sample_rate: int) -> None:
    if len(audio_f32) == 0:
        return
    import numpy as np
    import sounddevice as sd

    # Pad brief leading/trailing silence so Windows WASAPI / Bluetooth buffers drain completely
    # before PortAudio closes the output stream (prevents clipping the last word).
    lead = np.zeros(int(sample_rate * 0.05), dtype=np.float32)
    tail = np.zeros(int(sample_rate * 0.35), dtype=np.float32)
    padded = np.concatenate([lead, np.asarray(audio_f32, dtype=np.float32).reshape(-1), tail])
    sd.play(padded, samplerate=sample_rate, blocking=True)
    sd.wait()


def _fetch_elevenlabs_mp3(
    text: str,
    api_key: str,
    voice_id: str,
    model_id: str,
    timeout_s: float = 12.0,
) -> bytes:
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=mp3_44100_128"
    payload = json.dumps(
        {
            "text": text,
            "model_id": model_id,
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.80,
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"ElevenLabs HTTP {exc.code}: {err_body}") from exc


class Pyttsx3Engine(TTSEngine):
    """Offline local speech engine on a dedicated COM thread (female SAPI5 voice by default)."""

    def __init__(
        self,
        rate: int = 185,
        prefer_gender: str = "female",
        *,
        echo_console: bool = True,
    ) -> None:
        self._rate = rate
        self._prefer_gender = (prefer_gender or "female").strip().lower()
        self._echo_console = echo_console
        self._queue: queue.Queue[tuple[str | None, threading.Event | None]] = queue.Queue()
        self._ready = threading.Event()
        self._init_error: str | None = None
        self._thread = threading.Thread(target=self._worker, name="aegis-tts", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def _init_backend(self):
        try:
            import comtypes.client  # type: ignore

            voice = comtypes.client.CreateObject("SAPI.SpVoice")
            if self._prefer_gender == "female":
                _select_sapi_female_voice(voice)
            sapi_rate = max(-10, min(10, round((self._rate - 170) / 15)))
            voice.Rate = sapi_rate
            return ("sapi", voice)
        except Exception:
            import pyttsx3

            engine = pyttsx3.init()
            if self._prefer_gender == "female":
                for v in engine.getProperty("voices") or []:
                    desc = f"{getattr(v, 'name', '')} {getattr(v, 'id', '')}".lower()
                    if any(tok in desc for tok in ("zira", "hazel", "female")):
                        engine.setProperty("voice", v.id)
                        break
            engine.setProperty("rate", self._rate)
            return ("pyttsx3", engine)

    def _worker(self) -> None:
        com = None
        backend = None
        try:
            try:
                import pythoncom  # type: ignore

                pythoncom.CoInitialize()
                com = pythoncom
            except ImportError:
                try:
                    import comtypes  # type: ignore

                    comtypes.CoInitialize()
                    com = comtypes
                except Exception:
                    pass
            backend = self._init_backend()
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"
        finally:
            self._ready.set()

        while True:
            text, done = self._queue.get()
            if text is None:
                if done is not None:
                    done.set()
                break
            try:
                if backend is not None:
                    kind, obj = backend
                    if kind == "sapi":
                        obj.Speak(text, 0)
                    else:
                        obj.say(text)
                        obj.runAndWait()
            except Exception as exc:
                print(f"[TTS] fallback stdout ({type(exc).__name__}): {text}")
            finally:
                if done is not None:
                    done.set()

        if com is not None:
            try:
                com.CoUninitialize()
            except Exception:
                pass

    def speak(self, text: str) -> None:
        msg = (text or "").strip()
        if not msg:
            return
        if self._echo_console:
            print(f"[CAR] {msg}")
        if self._init_error is not None or not self._thread.is_alive():
            return
        done = threading.Event()
        self._queue.put((msg, done))
        done.wait(timeout=20.0)

    def close(self) -> None:
        if self._thread.is_alive():
            done = threading.Event()
            self._queue.put((None, done))
            done.wait(timeout=1.5)


class ElevenLabsEngine(TTSEngine):
    """Female cloud TTS via ElevenLabs REST API with automatic female local SAPI5 fallback."""

    def __init__(
        self,
        api_key: str = "",
        voice_id: str = DEFAULT_ELEVENLABS_VOICE_ID,
        model_id: str = DEFAULT_ELEVENLABS_MODEL_ID,
        *,
        fallback: TTSEngine | None = None,
        fetch_fn=None,
        decode_fn=None,
        play_fn=None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.voice_id = (voice_id or DEFAULT_ELEVENLABS_VOICE_ID).strip()
        self.model_id = (model_id or DEFAULT_ELEVENLABS_MODEL_ID).strip()
        self._fallback = fallback if fallback is not None else Pyttsx3Engine(prefer_gender="female", echo_console=False)
        self._fetch = fetch_fn or _fetch_elevenlabs_mp3
        self._decode = decode_fn or _decode_mp3_to_pcm
        self._play = play_fn or _play_pcm
        self._warned_missing_key = False
        self._warned_error = False

    def speak(self, text: str) -> None:
        msg = (text or "").strip()
        if not msg:
            return
        print(f"[CAR] {msg}")

        if not self.api_key:
            if not self._warned_missing_key:
                self._warned_missing_key = True
                print("[TTS] ELEVENLABS_API_KEY not set in config/.env — using local female Windows voice fallback.")
            self._fallback.speak(msg)
            return

        try:
            audio_bytes = self._fetch(msg, self.api_key, self.voice_id, self.model_id)
            pcm, sr = self._decode(audio_bytes)
            self._play(pcm, sr)
        except Exception as exc:
            if not self._warned_error:
                self._warned_error = True
                print(f"[TTS] ElevenLabs unavailable ({exc}); falling back to female local voice.")
            self._fallback.speak(msg)

    def close(self) -> None:
        if self._fallback is not None:
            self._fallback.close()


def create_tts_engine(
    engine_name: str = "elevenlabs",
    silent: bool = False,
    *,
    elevenlabs_api_key: str = "",
    elevenlabs_voice_id: str = DEFAULT_ELEVENLABS_VOICE_ID,
    elevenlabs_model_id: str = DEFAULT_ELEVENLABS_MODEL_ID,
    prefer_gender: str = "female",
) -> TTSEngine:
    """Create the configured TTS adapter implementation."""
    norm = (engine_name or "elevenlabs").strip().lower()
    if silent or norm == "null":
        return NullTTSEngine()
    if norm == "elevenlabs":
        return ElevenLabsEngine(
            api_key=elevenlabs_api_key,
            voice_id=elevenlabs_voice_id,
            model_id=elevenlabs_model_id,
        )
    if norm in ("pyttsx3", "sapi"):
        return Pyttsx3Engine(prefer_gender=prefer_gender)
    raise ValueError(f"Unsupported TTS engine: {engine_name!r}. Supported: elevenlabs, pyttsx3")
