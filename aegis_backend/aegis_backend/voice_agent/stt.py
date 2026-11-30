"""Upgraded local speech-to-text adapter using faster-whisper with AGC & domain biasing."""

import os
import re

from .audio import AudioStats, preprocess_speech_audio

DEFAULT_INITIAL_PROMPT = (
    "Hey rover, move forward then turn right, go back, reverse, turn left, "
    "stop, halt, emergency stop, what is the obstacle distance, which ESP is connected right now, "
    "motor speed, servo angle, auto sweep, what was the temperature at 10 AM in the database, "
    "set motor speed to 80, change servo angle to 90, set ultrasonic safety distance to 30 centimeters, "
    "temperature, humidity, is the gas safe, status report, yes confirm, no cancel."
)

_HALLUCINATION_RE = re.compile(
    r"^(thank\s*you|thanks\s+for\s+watching|you|bye|goodbye|silence|\.+|\s*)$",
    re.IGNORECASE,
)


class WhisperTranscriber:
    """Wraps faster-whisper with quiet-mic AGC, beam search, rover prompt, and soft-speech VAD retry."""

    def __init__(
        self,
        model_size: str = "small.en",
        device: str = "cpu",
        compute_type: str = "int8",
        beam_size: int = 5,
        initial_prompt: str = DEFAULT_INITIAL_PROMPT,
    ) -> None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError(
                "faster-whisper is not installed. Run pip install -r voice_agent/requirements.txt."
            ) from exc
        self.model_size = model_size
        self.beam_size = beam_size
        self.initial_prompt = initial_prompt
        self.last_stats: AudioStats | None = None
        threads = max(2, min(6, os.cpu_count() or 4))
        self._model = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=threads,
        )

    def _decode(self, audio_proc, *, use_vad: bool) -> str:
        kwargs = dict(
            language="en",
            beam_size=self.beam_size,
            best_of=max(2, self.beam_size),
            temperature=(0.0, 0.2),
            condition_on_previous_text=False,
            initial_prompt=self.initial_prompt,
            no_speech_threshold=0.5,
            log_prob_threshold=-1.0,
            compression_ratio_threshold=2.2,
            vad_filter=use_vad,
        )
        if use_vad:
            kwargs["vad_parameters"] = {
                "threshold": 0.30,
                "min_speech_duration_ms": 100,
                "min_silence_duration_ms": 350,
                "speech_pad_ms": 250,
            }
        segments, _ = self._model.transcribe(audio_proc, **kwargs)
        return " ".join(seg.text.strip() for seg in segments if seg.text).strip()

    def transcribe_with_stats(self, audio_f32) -> tuple[str, AudioStats]:
        """Condition audio, run beam-search Whisper (retrying without VAD on soft speech), return text+stats."""
        proc, stats = preprocess_speech_audio(audio_f32, sample_rate=16000)
        self.last_stats = stats
        if stats.is_silent or len(proc) == 0:
            return "", stats

        text = self._decode(proc, use_vad=True)
        # If Silero VAD clipped a soft headset utterance while signal clearly contains energy, decode directly
        if not text and stats.raw_rms >= 0.0015:
            text = self._decode(proc, use_vad=False)

        if text and stats.raw_rms < 0.0025 and _HALLUCINATION_RE.match(text.strip(" .,!?\t\n")):
            return "", stats
        return text, stats

    def transcribe(self, audio_f32) -> str:
        """Transcribe a 16 kHz mono float32 numpy array into plain text."""
        text, _ = self.transcribe_with_stats(audio_f32)
        return text
