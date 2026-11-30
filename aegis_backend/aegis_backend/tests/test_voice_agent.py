"""Unit tests for voice_agent HTTP client, mic resolution, audio AGC, STT, and transcript handling."""

import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from voice_agent.agent import handle_transcript
from voice_agent.audio import (
    MicDeviceInfo,
    format_mic_name,
    list_working_mics,
    preprocess_speech_audio,
    resolve_mic_device,
)
from voice_agent.client import RoverVoiceClient
from voice_agent.config import VoiceConfig
from voice_agent.stt import WhisperTranscriber
from voice_agent.tts import ElevenLabsEngine, NullTTSEngine, _play_pcm, _select_sapi_female_voice, create_tts_engine


class TestVoiceAgentFlow(unittest.TestCase):
    def test_unreachable_backend_speaks_friendly_error(self):
        # Closed local port -> connection refused cleanly handled
        client = RoverVoiceClient(base_url="http://127.0.0.1:9", voice_secret="x", drive_timeout_s=0.3, stop_timeout_s=0.3)
        tts = NullTTSEngine()
        cfg = VoiceConfig(default_drive_s=2.0)

        handle_transcript("move forward for 3 seconds", client, tts, cfg)
        self.assertEqual(len(tts.spoken), 1)
        self.assertIn("control server", tts.spoken[0].lower())

    def test_unknown_phrase_never_calls_backend(self):
        client = RoverVoiceClient(base_url="http://127.0.0.1:9", voice_secret="x")
        tts = NullTTSEngine()
        cfg = VoiceConfig(default_drive_s=2.0)

        handle_transcript("tell me a joke", client, tts, cfg)
        self.assertEqual(tts.spoken, ["I didn't catch that."])

    def test_stop_phrase_speaks_feedback_even_if_server_down(self):
        client = RoverVoiceClient(base_url="http://127.0.0.1:9", voice_secret="x", stop_timeout_s=0.3)
        tts = NullTTSEngine()
        cfg = VoiceConfig(default_drive_s=2.0)

        intent = handle_transcript("emergency stop", client, tts, cfg)
        self.assertEqual(intent.action, "stop")
        self.assertEqual(len(tts.spoken), 1)

    def test_resolve_mic_prefers_working_rockerz_headset_pin(self):
        fake_devs = [
            MicDeviceInfo(2, "Headset (Rockerz 202)", 1, 44100.0),
            MicDeviceInfo(19, "Input (@System32\\drivers\\btha2dp.sys,(Rockerz 202))", 2, 48000.0),
            MicDeviceInfo(22, "Input (@System32\\drivers\\bthhfenum.sys,Hands-Free,(Rockerz 202))", 1, 16000.0),
            MicDeviceInfo(23, "Headset (@System32\\drivers\\bthhfenum.sys,Hands-Free,(Rockerz 202))", 1, 16000.0),
        ]
        with (
            patch("voice_agent.audio.list_input_devices", return_value=fake_devs),
            patch("voice_agent.audio._import_sounddevice", return_value=(object(), object())),
            patch("voice_agent.audio._probe_device", side_effect=lambda _sd, d: d.index == 23),
        ):
            self.assertEqual(resolve_mic_device("Rockerz 202"), 23)
            self.assertEqual(resolve_mic_device("23"), 23)

    def test_resolve_mic_rejects_dead_a2dp_only_bluetooth_pin(self):
        fake_devs = [
            MicDeviceInfo(16, "Input (@System32\\drivers\\btha2dp.sys,#1;%1%0;(Noise Buds N1))", 2, 48000.0),
        ]
        with (
            patch("voice_agent.audio.list_input_devices", return_value=fake_devs),
            patch("voice_agent.audio._import_sounddevice", return_value=(object(), object())),
            patch("voice_agent.audio._probe_device", return_value=False),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                resolve_mic_device("Noise Buds N1")
            self.assertIn("Hands-Free", str(ctx.exception))

    def test_auto_mic_prefers_bluetooth_handsfree_and_falls_back_to_laptop_mic(self):
        devs = [
            MicDeviceInfo(0, "Microsoft Sound Mapper - Input", 2, 44100.0),
            MicDeviceInfo(1, "Microphone (Realtek(R) Audio)", 2, 44100.0),
            MicDeviceInfo(17, "Headset (@System32\\drivers\\bthhfenum.sys,#2;%1 Hands-Free%0\r\n;(Noise Buds N1))", 1, 16000.0),
            MicDeviceInfo(20, "Input (@System32\\drivers\\btha2dp.sys,#1;%1%0\r\n;(Noise Buds N1))", 2, 48000.0),
            MicDeviceInfo(25, "Microphone (Realtek HD Audio Mic input)", 2, 44100.0),
            MicDeviceInfo(26, "Stereo Mix (Realtek HD Audio Stereo input)", 2, 48000.0),
        ]
        # When Bluetooth Hands-Free (17) is live, auto chooses 17 first and keeps Realtek (25) second
        with (
            patch("voice_agent.audio.list_input_devices", return_value=devs),
            patch("voice_agent.audio._import_sounddevice", return_value=(object(), object())),
            patch("voice_agent.audio._probe_device", side_effect=lambda _sd, d: d.index in (17, 25, 26)),
        ):
            working = list_working_mics(refresh=False, probe=True)
            self.assertEqual([d.index for d in working], [17, 25])
            self.assertEqual(resolve_mic_device("auto"), 17)
            self.assertIn("Bluetooth Hands-Free", format_mic_name(working[0].name))

        # When Bluetooth headset disconnects, auto falls back cleanly to laptop mic (25)
        with (
            patch("voice_agent.audio.list_input_devices", return_value=devs),
            patch("voice_agent.audio._import_sounddevice", return_value=(object(), object())),
            patch("voice_agent.audio._probe_device", side_effect=lambda _sd, d: d.index == 25),
        ):
            self.assertEqual(resolve_mic_device("auto"), 25)

    def test_preprocess_speech_audio_boosts_quiet_signal_and_rejects_silence(self):
        # True silence / floor noise rejected immediately
        silent = np.zeros(8000, dtype=np.float32)
        proc_silent, stats_silent = preprocess_speech_audio(silent, sample_rate=16000)
        self.assertTrue(stats_silent.is_silent)
        self.assertEqual(len(proc_silent), 0)

        tiny_noise = np.full(8000, 0.0002, dtype=np.float32)
        proc_tiny, stats_tiny = preprocess_speech_audio(tiny_noise, sample_rate=16000)
        self.assertTrue(stats_tiny.is_silent)
        self.assertEqual(len(proc_tiny), 0)

        # Simulated quiet Bluetooth HFP speech (~ -35 dBFS peak ~ 0.015) gets capped AGC + padding
        t = np.linspace(0.0, 1.0, 16000, endpoint=False, dtype=np.float32)
        quiet = (0.015 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        proc_quiet, stats_quiet = preprocess_speech_audio(quiet, sample_rate=16000)
        self.assertFalse(stats_quiet.is_silent)
        self.assertGreater(stats_quiet.gain, 10.0)
        self.assertLessEqual(stats_quiet.gain, 20.0)
        self.assertGreater(stats_quiet.out_peak, 0.20)
        self.assertLessEqual(stats_quiet.out_peak, 0.99)
        self.assertGreater(len(proc_quiet), len(quiet))

        # Loud signal doesn't attenuate and doesn't hard clip
        loud = (0.8 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
        proc_loud, stats_loud = preprocess_speech_audio(loud, sample_rate=16000)
        self.assertEqual(stats_loud.gain, 1.0)
        self.assertLessEqual(stats_loud.out_peak, 0.99)
        self.assertGreater(len(proc_loud), len(loud))

    def test_whisper_transcriber_retries_without_vad_and_filters_hallucinations(self):
        decode_calls = []
        fake_outputs = []

        class FakeWhisperModel:
            def __init__(self, model_size, device="cpu", compute_type="int8", cpu_threads=4):
                self.init_args = (model_size, device, compute_type, cpu_threads)

            def transcribe(self, audio, **kwargs):
                decode_calls.append(kwargs)
                return fake_outputs.pop(0), None

        fake_fw = SimpleNamespace(WhisperModel=FakeWhisperModel)
        with patch.dict(sys.modules, {"faster_whisper": fake_fw}):
            stt = WhisperTranscriber(model_size="small.en")
            self.assertEqual(stt._model.init_args[0], "small.en")

            # Audible soft utterance: VAD=True yields empty, retries with VAD=False and succeeds
            t = np.linspace(0.0, 0.6, 9600, endpoint=False, dtype=np.float32)
            soft_speech = (0.015 * np.sin(2.0 * np.pi * 300.0 * t)).astype(np.float32)
            fake_outputs.extend([
                [],
                [SimpleNamespace(text="move forward 3 seconds")],
            ])
            text, stats = stt.transcribe_with_stats(soft_speech)
            self.assertEqual(text, "move forward 3 seconds")
            self.assertFalse(stats.is_silent)
            self.assertEqual(len(decode_calls), 2)
            self.assertTrue(decode_calls[0]["vad_filter"])
            self.assertFalse(decode_calls[1]["vad_filter"])

            # Ultra-quiet border signal (< 0.0025 RMS) hallucinating "Thank you." is dropped
            decode_calls.clear()
            barely_there = np.zeros(8000, dtype=np.float32)
            barely_there[:400] = 0.007  # peak >= 0.002, rms ~ 0.00156 (< 0.0025, >= 0.0015)
            fake_outputs.extend([[SimpleNamespace(text="Thank you.")]])
            hallucinated, _ = stt.transcribe_with_stats(barely_there)
            self.assertEqual(hallucinated, "")

    def test_elevenlabs_tts_playback_and_female_local_fallback(self):
        fetched = []
        played = []
        fallback = NullTTSEngine()

        eng_ok = ElevenLabsEngine(
            api_key="el-test-key",
            voice_id="EXAVITQu4vr4xnSDxMaL",
            model_id="eleven_flash_v2_5",
            fallback=fallback,
            fetch_fn=lambda txt, k, v, m: (fetched.append((txt, k, v, m)) or b"fake-mp3"),
            decode_fn=lambda data: (np.zeros(400, dtype=np.float32), 44100),
            play_fn=lambda arr, sr: played.append((len(arr), sr)),
        )
        eng_ok.speak("Hey driver!")
        self.assertEqual(fetched, [("Hey driver!", "el-test-key", "EXAVITQu4vr4xnSDxMaL", "eleven_flash_v2_5")])
        self.assertEqual(played, [(400, 44100)])
        self.assertEqual(fallback.spoken, [])

        # Missing API key falls back gracefully without raising
        fb_nokey = NullTTSEngine()
        eng_nokey = ElevenLabsEngine(api_key="", fallback=fb_nokey)
        eng_nokey.speak("Still speaking with a female fallback voice!")
        self.assertEqual(fb_nokey.spoken, ["Still speaking with a female fallback voice!"])

        # ElevenLabs HTTP failure falls back cleanly too
        fb_err = NullTTSEngine()
        eng_err = ElevenLabsEngine(
            api_key="el-test-key",
            fallback=fb_err,
            fetch_fn=lambda *_a: (_ for _ in ()).throw(RuntimeError("HTTP 429 quota exceeded")),
        )
        eng_err.speak("Rate limit hit.")
        self.assertEqual(fb_err.spoken, ["Rate limit hit."])

        # Factory builds ElevenLabsEngine by default and female SAPI selector picks Zira over David
        created = create_tts_engine("elevenlabs", silent=False, elevenlabs_api_key="abc")
        self.assertIsInstance(created, ElevenLabsEngine)
        created.close()

        class _FakeVoiceItem:
            def __init__(self, desc):
                self._desc = desc

            def GetDescription(self):
                return self._desc

        class _FakeVoices:
            def __init__(self, items):
                self._items = items
                self.Count = len(items)

            def Item(self, idx):
                return self._items[idx]

        class _FakeSapi:
            def __init__(self):
                self.Voice = None

            def GetVoices(self, query=""):
                return _FakeVoices([_FakeVoiceItem("Microsoft Hazel Desktop"), _FakeVoiceItem("Microsoft Zira Desktop")])

        sapi = _FakeSapi()
        _select_sapi_female_voice(sapi)
        self.assertIn("Zira", sapi.Voice.GetDescription())

        # _play_pcm pads leading & trailing silence so final syllables are not clipped
        sd_calls = []
        fake_sd = SimpleNamespace(
            play=lambda arr, samplerate=44100, blocking=True: sd_calls.append((len(arr), samplerate, blocking)),
            wait=lambda: sd_calls.append(("waited",)),
        )
        with patch.dict(sys.modules, {"sounddevice": fake_sd}):
            _play_pcm(np.ones(1000, dtype=np.float32), 16000)
        self.assertGreater(sd_calls[0][0], 1000 + int(16000 * 0.35))
        self.assertEqual(sd_calls[-1], ("waited",))


if __name__ == "__main__":
    unittest.main()
