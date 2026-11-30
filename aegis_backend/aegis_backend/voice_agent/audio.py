"""Microphone discovery, auto-selection, live hot-swap, and 16 kHz audio capture."""

from dataclasses import dataclass
import re
import threading
import time


@dataclass(frozen=True)
class MicDeviceInfo:
    index: int
    name: str
    channels: int
    default_samplerate: float

    @property
    def display_name(self) -> str:
        return format_mic_name(self.name)


_LOOPBACK_NOISE_RE = re.compile(
    r"stereo\s*mix|pc\s*speaker|btha2dp|sound\s*mapper|primary\s*sound\s*capture|what\s*u\s*hear",
    re.IGNORECASE,
)


def format_mic_name(raw_name: str) -> str:
    """Turn raw Windows WDM-KS device names into clean, readable labels."""
    clean = " ".join((raw_name or "").replace("\r", " ").replace("\n", " ").split())
    m = re.match(r"^(Headset|Input)\s*\(@System32\\drivers\\(bthhfenum|btha2dp)\.sys,.*?\(([^()]+)\)+$", clean, re.I)
    if m:
        prefix, driver, bt_name = m.group(1).title(), m.group(2).lower(), m.group(3).strip()
        mode = "Bluetooth Hands-Free" if driver == "bthhfenum" else "Bluetooth A2DP - Playback Only"
        return f"{prefix} ({bt_name}) [{mode}]"
    if "bthhfenum" in clean.lower():
        parens = re.findall(r"\(([^()]+)\)", clean)
        bt_name = parens[-1].strip() if parens else clean
        return f"Headset ({bt_name}) [Bluetooth Hands-Free]"
    if "btha2dp" in clean.lower():
        parens = re.findall(r"\(([^()]+)\)", clean)
        bt_name = parens[-1].strip() if parens else clean
        return f"Input ({bt_name}) [Bluetooth A2DP - Playback Only]"
    return clean


def _import_sounddevice():
    try:
        import numpy as np
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError(
            "Audio capture requires sounddevice and numpy. Install voice_agent/requirements.txt."
        ) from exc
    return sd, np


def refresh_audio_devices() -> None:
    """Re-initialize PortAudio so newly connected Bluetooth/USB headsets become visible."""
    sd, _ = _import_sounddevice()
    try:
        if hasattr(sd, "_terminate") and hasattr(sd, "_initialize"):
            sd._terminate()
            sd._initialize()
    except Exception:
        pass


def list_input_devices(*, refresh: bool = False) -> list[MicDeviceInfo]:
    """Return all PortAudio input devices."""
    sd, _ = _import_sounddevice()
    if refresh:
        refresh_audio_devices()
    devices = []
    for idx, info in enumerate(sd.query_devices()):
        if int(info.get("max_input_channels", 0)) > 0:
            devices.append(
                MicDeviceInfo(
                    index=idx,
                    name=str(info.get("name", f"Device {idx}")),
                    channels=int(info.get("max_input_channels", 1)),
                    default_samplerate=float(info.get("default_samplerate", 16000.0)),
                )
            )
    return devices


def _candidate_priority(dev: MicDeviceInfo) -> tuple[int, int]:
    """Rank Windows driver endpoints so working Bluetooth Hands-Free & real mics beat dead pins."""
    low = dev.name.lower()
    if "btha2dp" in low:
        tier = 6
    elif _LOOPBACK_NOISE_RE.search(low):
        tier = 5
    elif ("bthhfenum" in low or "hands-free" in low) and low.startswith("headset"):
        tier = 0
    elif "bthhfenum" in low or "hands-free" in low:
        tier = 1
    elif "mic" in low and ("wdm" not in low and "hd audio mic input" in low):
        tier = 2
    elif abs(dev.default_samplerate - 16000.0) < 1.0:
        tier = 3
    else:
        tier = 4
    return (tier, dev.index)


def _probe_device(sd, dev: MicDeviceInfo, sample_rate: int = 16000, wait_s: float = 0.18) -> bool:
    """Return True if opening `dev` captures live PCM frames."""
    got_samples = [0]

    def _cb(indata, frames, time_info, status):
        got_samples[0] += int(frames)

    rates = [sample_rate]
    def_sr = int(dev.default_samplerate or sample_rate)
    if def_sr > 0 and def_sr not in rates:
        rates.append(def_sr)

    ch_options = [1]
    if dev.channels > 1:
        ch_options.append(min(2, dev.channels))

    for ch in ch_options:
        for sr in rates:
            got_samples[0] = 0
            try:
                stream = sd.InputStream(
                    samplerate=sr,
                    channels=ch,
                    dtype="float32",
                    device=dev.index,
                    callback=_cb,
                )
                with stream:
                    time.sleep(wait_s)
                if got_samples[0] > 0:
                    return True
            except Exception:
                continue
    return False


def _dedupe_key(dev: MicDeviceInfo) -> str:
    """Collapse duplicate MME/DirectSound/WASAPI/WDM-KS entries per physical microphone."""
    label = format_mic_name(dev.name).lower()
    label = label.replace("hd audio mic input", "").strip()
    m = re.search(r"\(([^()]+)\)", label)
    if "bluetooth hands-free" in label and m:
        return f"bt-hfp:{m.group(1).strip()}"
    if "realtek" in label:
        return "builtin:realtek-mic"
    return label


def list_working_mics(*, refresh: bool = True, probe: bool = True) -> list[MicDeviceInfo]:
    """Return deduplicated, verified working physical microphones ordered by preference."""
    devices = list_input_devices(refresh=refresh)
    real_devs = [d for d in devices if not _LOOPBACK_NOISE_RE.search(d.name)]
    ranked = sorted(real_devs, key=_candidate_priority)

    sd = None
    if probe:
        sd, _ = _import_sounddevice()

    working: list[MicDeviceInfo] = []
    seen_hw: set[str] = set()
    for dev in ranked:
        hw_key = _dedupe_key(dev)
        if hw_key in seen_hw:
            continue
        if probe and not _probe_device(sd, dev):
            continue
        seen_hw.add(hw_key)
        working.append(dev)
    return working


def resolve_mic_device(
    mic_spec: str | int | None,
    *,
    probe: bool = True,
    refresh: bool = False,
) -> int | None:
    """Resolve MIC_DEVICE (`auto`, index, name, or comma-separated priority list) to a working index."""
    spec = "" if mic_spec is None else str(mic_spec).strip()
    devices = list_input_devices(refresh=refresh)
    if not devices:
        raise RuntimeError("No input microphone devices found.")

    if spec == "" or spec.lower() in ("auto", "default"):
        working = list_working_mics(refresh=False, probe=probe)
        if working:
            return working[0].index
        if probe:
            return None
        return None

    # Comma-separated priority list (e.g. "Noise Buds N1, Rockerz 202, Realtek")
    if "," in spec:
        for part in (p.strip() for p in spec.split(",") if p.strip()):
            try:
                return resolve_mic_device(part, probe=probe, refresh=False)
            except RuntimeError:
                continue
        working = list_working_mics(refresh=False, probe=probe)
        if working:
            return working[0].index
        raise RuntimeError(f"None of MIC_DEVICE preferences {spec!r} are active right now.")

    if spec.isdigit():
        idx = int(spec)
        if any(d.index == idx for d in devices):
            return idx
        available = ", ".join(f"{d.index}:{d.display_name}" for d in devices)
        raise RuntimeError(f"MIC_DEVICE index {idx} is not a valid input device. Available: {available}")

    needle = spec.lower()
    matches = [
        d for d in devices
        if needle in d.name.lower() or needle in format_mic_name(d.name).lower()
    ]
    if not matches:
        available = ", ".join(f"{d.index}:{d.display_name}" for d in devices)
        raise RuntimeError(f"MIC_DEVICE {spec!r} not found. Available: {available}")

    ranked = sorted(matches, key=_candidate_priority)
    if probe:
        sd, _ = _import_sounddevice()
        for dev in ranked:
            if _probe_device(sd, dev):
                return dev.index
        if all("btha2dp" in d.name.lower() for d in ranked):
            raise RuntimeError(
                f"MIC_DEVICE {spec!r} only exposed a Bluetooth A2DP playback pin (no active mic). "
                "Enable/connect 'Hands-Free' (Voice) in Windows Bluetooth settings, or set MIC_DEVICE=auto."
            )
    return ranked[0].index


class PTTRecorder:
    """Push-to-talk audio recorder capturing 16 kHz mono float32 samples with rate/channel fallback."""

    def __init__(self, device: int | None = None, sample_rate: int = 16000) -> None:
        self.device = device
        self.sample_rate = sample_rate
        self._capture_rate = sample_rate
        self._lock = threading.Lock()
        self._chunks: list = []
        self._stream = None
        self._recording = False

    def start(self) -> None:
        sd, _ = _import_sounddevice()
        with self._lock:
            if self._recording:
                return
            self._chunks = []
            self._recording = True

            def _cb(indata, frames, time_info, status):
                if self._recording:
                    mono = indata[:, 0] if indata.shape[1] == 1 else indata.mean(axis=1)
                    self._chunks.append(mono.copy())

            rates_to_try = [self.sample_rate]
            ch_to_try = [1]
            if self.device is not None:
                try:
                    info = sd.query_devices(self.device)
                    def_sr = int(info.get("default_samplerate", self.sample_rate))
                    max_ch = int(info.get("max_input_channels", 1))
                    if def_sr > 0 and def_sr not in rates_to_try:
                        rates_to_try.append(def_sr)
                    if max_ch > 1:
                        ch_to_try.append(min(2, max_ch))
                except Exception:
                    pass

            last_exc = None
            try:
                for ch in ch_to_try:
                    for sr in rates_to_try:
                        try:
                            stream = sd.InputStream(
                                samplerate=sr,
                                channels=ch,
                                dtype="float32",
                                device=self.device,
                                callback=_cb,
                            )
                            stream.start()
                            self._stream = stream
                            self._capture_rate = sr
                            return
                        except Exception as exc:
                            last_exc = exc
                raise last_exc or RuntimeError("Unable to start InputStream")
            except Exception:
                self._recording = False
                self._stream = None
                raise

    def stop(self):
        _, np = _import_sounddevice()
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
            chunks = self._chunks
            self._chunks = []
            capture_sr = self._capture_rate
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if not chunks:
            return np.zeros((0,), dtype="float32")
        audio = np.concatenate(chunks).astype("float32", copy=False)
        if capture_sr != self.sample_rate and len(audio) > 1:
            target_len = max(1, int(round(len(audio) * (self.sample_rate / float(capture_sr)))))
            x_old = np.linspace(0.0, 1.0, num=len(audio), endpoint=True)
            x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=True)
            audio = np.interp(x_new, x_old, audio).astype("float32")
        return audio


@dataclass(frozen=True)
class AudioStats:
    """Measured signal diagnostics before/after AGC conditioning."""

    duration_s: float
    raw_peak: float
    raw_rms: float
    gain: float
    out_peak: float
    is_silent: bool


def preprocess_speech_audio(audio_f32, sample_rate: int = 16000) -> tuple[object, AudioStats]:
    """Condition quiet Bluetooth/laptop speech for Whisper: DC removal, capped AGC, and edge padding."""
    import numpy as np

    arr = np.asarray(audio_f32, dtype=np.float32).reshape(-1)
    dur_s = float(len(arr)) / float(sample_rate) if sample_rate > 0 else 0.0
    if len(arr) == 0:
        return arr, AudioStats(0.0, 0.0, 0.0, 1.0, 0.0, True)

    arr = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    arr = arr - float(np.mean(arr))

    abs_arr = np.abs(arr)
    raw_peak = float(np.max(abs_arr))
    raw_rms = float(np.sqrt(np.mean(arr * arr)))

    if raw_peak < 0.002 or raw_rms < 0.0004:
        return np.zeros((0,), dtype=np.float32), AudioStats(dur_s, raw_peak, raw_rms, 1.0, 0.0, True)

    # Use high percentile rather than single-sample peak so brief clicks don't starve quiet speech
    ref_level = max(float(np.percentile(abs_arr, 99.2)), raw_rms * 3.0, 1e-6)
    gain = min(20.0, max(1.0, 0.55 / ref_level))
    boosted = arr * np.float32(gain)

    # Soft-limit rare transient peaks cleanly while keeping normal speech linear
    peak_after = float(np.max(np.abs(boosted)))
    if peak_after > 0.90:
        boosted = (np.tanh(boosted * np.float32(1.1)) / np.float32(np.tanh(1.1))).astype(np.float32)

    pad = np.zeros(int(sample_rate * 0.16), dtype=np.float32)
    padded = np.concatenate([pad, boosted.astype(np.float32, copy=False), pad])
    out_peak = float(np.max(np.abs(padded))) if len(padded) else 0.0
    return padded, AudioStats(dur_s, raw_peak, raw_rms, gain, out_peak, False)
