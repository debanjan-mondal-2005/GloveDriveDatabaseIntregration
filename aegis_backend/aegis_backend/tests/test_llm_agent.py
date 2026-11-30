"""Unit and mocked-LLM integration tests for Stage 3 Natural Language Agent."""

import asyncio
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import MagicMock

import uvicorn
import websockets

import app.main as m
from tools.esp_sim import SimulatedMainESP
from voice_agent.agent import handle_transcript
from voice_agent.client import RoverVoiceClient
from voice_agent.config import VoiceConfig
from voice_agent.llm_agent import (
    GeminiToolProvider,
    LLMRateLimitError,
    LLMUnavailableError,
    NaturalLanguageAgent,
    OllamaToolProvider,
    build_system_prompt,
)
from voice_agent.tts import NullTTSEngine


class TestStage3NaturalLanguageAgent(unittest.TestCase):
    def _cfg(self, **overrides) -> VoiceConfig:
        base = dict(
            api_url="http://127.0.0.1:8000",
            voice_secret=m.VOICE_SECRET,
            default_drive_s=2.0,
            gemini_api_key="test-key",
            gemini_model="gemini-flash-latest",
            ollama_enabled=False,
            ollama_url="http://127.0.0.1:11434",
            ollama_model="qwen2.5:3b",
        )
        base.update(overrides)
        return VoiceConfig(**base)

    def test_stop_keywords_always_bypass_llm(self):
        cfg = self._cfg()
        client = MagicMock(spec=RoverVoiceClient)
        client.stop.return_value = {"ok": True, "reason": "stopped", "spoken_reply": "Stopped."}

        gemini = MagicMock(spec=GeminiToolProvider)
        gemini.is_configured.return_value = True
        gemini.run_turn.side_effect = AssertionError("LLM must never be called on stop words!")

        ollama = MagicMock(spec=OllamaToolProvider)
        ollama.is_configured.return_value = True
        ollama.run_turn.side_effect = AssertionError("Ollama must never be called on stop words!")

        agent = NaturalLanguageAgent(cfg, client, gemini=gemini, ollama=ollama)
        tts = NullTTSEngine()

        for phrase in ("stop", "halt right there!", "emergency!", "please freeze now"):
            with self.subTest(phrase=phrase):
                out = handle_transcript(phrase, client, tts, cfg, llm=agent)
                self.assertEqual(out.action, "stop")

        self.assertEqual(client.stop.call_count, 4)
        self.assertEqual(tts.spoken, ["Stopped."] * 4)
        gemini.run_turn.assert_not_called()

    def test_gemini_tool_calling_preserves_thought_signature_and_strips_thought_text(self):
        captured_bodies = []

        def fake_post(url, body, headers, timeout_s):
            captured_bodies.append(json.loads(json.dumps(body)))
            if len(captured_bodies) == 1:
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"thought": True, "text": "internal chain of thought"},
                                    {
                                        "functionCall": {"name": "drive", "args": {"dir": "F", "seconds": 3}},
                                        "thoughtSignature": "sig-xyz-123",
                                    },
                                ],
                            }
                        }
                    ]
                }
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"thought": True, "text": "should not speak"},
                                {"text": "**Okay!** Moving forward for 3 seconds for you."},
                            ],
                        }
                    }
                ]
            }

        cfg = self._cfg()
        client = MagicMock(spec=RoverVoiceClient)
        client.drive.return_value = {"ok": True, "reason": "ok", "spoken_reply": "Okay, moving forward for 3 seconds."}

        gemini = GeminiToolProvider("test-key", "gemini-flash-latest", post_fn=fake_post)
        agent = NaturalLanguageAgent(cfg, client, gemini=gemini)
        tts = NullTTSEngine()

        out = handle_transcript("inch forward a few seconds please", client, tts, cfg, llm=agent)
        self.assertEqual(out["provider"], "gemini:gemini-flash-latest")
        client.drive.assert_called_once_with("F", 3.0)

        # Second Gemini call must preserve thoughtSignature on echoed model turn
        second_contents = captured_bodies[1]["contents"]
        self.assertEqual(second_contents[1]["parts"][1]["thoughtSignature"], "sig-xyz-123")
        self.assertEqual(second_contents[2]["parts"][0]["functionResponse"]["name"], "drive")

        # Markdown stripped & thoughts suppressed before TTS speaks
        self.assertEqual(tts.spoken[-1], "Okay! Moving forward for 3 seconds for you.")
        self.assertNotIn("should not speak", tts.spoken[-1])

    def test_rate_limit_apology_and_ollama_fallback(self):
        cfg_no_fb = self._cfg(ollama_enabled=False)
        client = MagicMock(spec=RoverVoiceClient)
        gemini = MagicMock(spec=GeminiToolProvider)
        gemini.is_configured.return_value = True
        gemini.run_turn.side_effect = LLMRateLimitError("HTTP 429 quota exceeded")

        agent = NaturalLanguageAgent(cfg_no_fb, client, gemini=gemini)
        tts = NullTTSEngine()
        out = handle_transcript("how are you today?", client, tts, cfg_no_fb, llm=agent)
        self.assertEqual(out["action"], "rate_limit")
        self.assertIn("rate limit", tts.spoken[-1].lower())

        # With Ollama enabled, seamlessly falls back to local Ollama tool calling
        ollama_calls = []

        def fake_ollama_post(url, body, headers, timeout_s):
            ollama_calls.append(body)
            if len(ollama_calls) == 1:
                return {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"function": {"name": "get_status", "arguments": {"topic": "gas"}}}
                        ],
                    }
                }
            return {
                "message": {
                    "role": "assistant",
                    "content": "My gas sensor says 420, so the air is SAFE.",
                }
            }

        cfg_fb = self._cfg(ollama_enabled=True)
        client.get_status.return_value = {"ok": True, "gas": {"gas_raw": 420, "level": "SAFE"}}
        ollama = OllamaToolProvider("http://127.0.0.1:11434", "qwen2.5:3b", post_fn=fake_ollama_post)
        agent_fb = NaturalLanguageAgent(cfg_fb, client, gemini=gemini, ollama=ollama)
        tts_fb = NullTTSEngine()

        out_fb = handle_transcript("is the air safe around us?", client, tts_fb, cfg_fb, llm=agent_fb)
        self.assertEqual(out_fb["provider"], "ollama")
        client.get_status.assert_called_once_with(topic="gas")
        self.assertEqual(tts_fb.spoken[-1], "My gas sensor says 420, so the air is SAFE.")

    def test_unconfigured_key_speaks_friendly_notice_without_crashing(self):
        cfg = self._cfg(gemini_api_key="", gemini_model="", ollama_enabled=False)
        client = MagicMock(spec=RoverVoiceClient)
        agent = NaturalLanguageAgent(cfg, client)
        tts = NullTTSEngine()

        out = handle_transcript("hello rover", client, tts, cfg, llm=agent)
        self.assertEqual(out["action"], "unconfigured")
        self.assertIn("GEMINI_API_KEY", tts.spoken[-1])

    def test_gemini_falls_back_across_models_and_restores_primary(self):
        called_urls = []

        def fake_post(url, body, headers, timeout_s):
            called_urls.append(url)
            if "primary-flash:" in url:
                raise LLMRateLimitError("HTTP 503: experiencing high demand")
            if "second-flash:" in url:
                raise LLMUnavailableError("TimeoutError: timed out")
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "All clear, ready to roll!"}],
                        }
                    }
                ]
            }

        cfg = self._cfg(
            gemini_model="primary-flash",
            gemini_fallback_models=("second-flash", "backup-flash"),
            ollama_enabled=False,
        )
        client = MagicMock(spec=RoverVoiceClient)
        gemini = GeminiToolProvider("test-key", "primary-flash", post_fn=fake_post)
        agent = NaturalLanguageAgent(cfg, client, gemini=gemini)
        tts = NullTTSEngine()

        out = handle_transcript("are you ready?", client, tts, cfg, llm=agent)
        self.assertEqual(out["action"], "llm")
        self.assertEqual(out["provider"], "gemini:backup-flash")
        self.assertEqual(gemini.model, "primary-flash")
        self.assertEqual(len(called_urls), 3)
        self.assertIn("primary-flash:generateContent", called_urls[0])
        self.assertIn("second-flash:generateContent", called_urls[1])
        self.assertIn("backup-flash:generateContent", called_urls[2])
        self.assertEqual(tts.spoken[-1], "All clear, ready to roll!")

    def test_llm_still_enforces_deterministic_backend_safety_over_live_ws(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        async def _run_e2e():
            config = uvicorn.Config(m.app, host="127.0.0.1", port=port, log_level="error")
            server = uvicorn.Server(config)
            server.install_signal_handlers = lambda: None
            srv_task = asyncio.create_task(server.serve())
            try:
                deadline = time.monotonic() + 10.0
                while not server.started and not srv_task.done() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertTrue(server.started)

                # Obstacle at 9 cm in front of car (< stop_cm=20)
                sim = SimulatedMainESP(speed_a=65, speed_b=65, stop_cm=20, distance_cm=9)
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws/main") as ws:
                    await ws.send(json.dumps(sim.telemetry_payload()))
                    for _ in range(50):
                        if m.status(m.devs["main"]) == "ONLINE" and m.devs["main"]["data"].get("distance_cm") == 9:
                            break
                        await asyncio.sleep(0.05)

                    cfg = self._cfg(api_url=f"http://127.0.0.1:{port}")
                    client = RoverVoiceClient(base_url=cfg.api_url, voice_secret=cfg.voice_secret)
                    tts = NullTTSEngine()

                    # Pretend LLM requests a huge 30s forward drive despite obstacle
                    seen_tool_res = []
                    calls = [0]

                    def fake_gemini(url, body, headers, timeout_s):
                        calls[0] += 1
                        if calls[0] == 1:
                            return {
                                "candidates": [{
                                    "content": {
                                        "role": "model",
                                        "parts": [{"functionCall": {"name": "drive", "args": {"dir": "F", "seconds": 30}}}],
                                    }
                                }]
                            }
                        tool_resp = body["contents"][-1]["parts"][0]["functionResponse"]["response"]["result"]
                        seen_tool_res.append(tool_resp)
                        return {
                            "candidates": [{
                                "content": {
                                    "role": "model",
                                    "parts": [{"text": tool_resp["spoken_reply"]}],
                                }
                            }]
                        }

                    gemini = GeminiToolProvider("test-key", "gemini-flash-latest", post_fn=fake_gemini)
                    agent = NaturalLanguageAgent(cfg, client, gemini=gemini)

                    await asyncio.to_thread(handle_transcript, "charge ahead for thirty seconds!", client, tts, cfg, llm=agent)
                    self.assertFalse(seen_tool_res[0]["ok"])
                    self.assertEqual(seen_tool_res[0]["reason"], "blocked")
                    self.assertIn("9 centimeters", tts.spoken[-1])
                    self.assertFalse(sim.drive_active)
            finally:
                server.should_exit = True
                try:
                    await asyncio.wait_for(srv_task, timeout=3.0)
                except asyncio.TimeoutError:
                    srv_task.cancel()

        orig_db_url = m.DB_URL
        orig_sess_db = m.SESSION_DB_PATH
        orig_active_sess = m.active_session
        m.DB_URL = ""
        m.active_session = None
        m.state["estop"] = False
        m.voice_state["last_drive_t"] = 0.0
        with tempfile.TemporaryDirectory() as tmp:
            m.SESSION_DB_PATH = Path(tmp) / "test_llm_sessions.db"
            try:
                asyncio.run(_run_e2e())
            finally:
                m.DB_URL = orig_db_url
                m.SESSION_DB_PATH = orig_sess_db
                m.active_session = orig_active_sess

    def test_llm_chains_sequence_and_requires_confirmation_for_settings(self):
        cfg = self._cfg()
        client = MagicMock(spec=RoverVoiceClient)
        client.drive_sequence.return_value = {
            "ok": True,
            "reason": "ok",
            "steps": [{"dir": "F", "seconds": 2.0}, {"dir": "R", "seconds": 2.0}],
            "spoken_reply": "Okay, moving forward for 2 seconds, then turning right for 2 seconds.",
        }
        client.get_status.return_value = {
            "ok": True,
            "distance": {"ok": True, "distance_cm": 52, "stop_cm": 20, "blocked": False},
            "spoken_reply": "The nearest obstacle is 52 centimeters in front of me, with safety stop set to 20 centimeters.",
        }
        client.propose_settings.return_value = {
            "ok": True,
            "applied": False,
            "needs_confirmation": True,
            "reason": "confirmation_required",
            "summary": "motor speed to 80 percent and ultrasonic safety distance to 35 centimeters",
            "changes": {"speed_a": 80, "speed_b": 80, "stop_cm": 35},
            "spoken_reply": "Please confirm: should I set motor speed to 80 percent and ultrasonic safety distance to 35 centimeters?",
        }
        client.apply_settings.return_value = {
            "ok": True,
            "applied": True,
            "needs_confirmation": False,
            "reason": "applied",
            "spoken_reply": "Done. I set motor speed to 80 percent and ultrasonic safety distance to 35 centimeters.",
        }

        mode = {"step": ""}
        llm_calls = [0]

        def fake_post(url, body, headers, timeout_s):
            llm_calls[0] += 1
            contents = body["contents"]
            last = contents[-1]
            # Second round after tool response
            if last.get("role") == "user" and "functionResponse" in (last["parts"][0] or {}):
                if mode["step"] == "propose_overclaim":
                    # Simulate misbehaving model claiming applied without asking -> backstop must catch it!
                    return {"candidates": [{"content": {"role": "model", "parts": [{"text": "Updated your settings."}]}}]}
                tr_msg = last["parts"][0]["functionResponse"]["response"]["result"].get("spoken_reply", "Okay.")
                return {"candidates": [{"content": {"role": "model", "parts": [{"text": tr_msg}]}}]}

            if mode["step"] == "seq":
                fc = {"name": "drive_sequence", "args": {"steps": [{"dir": "F", "seconds": 2}, {"dir": "R", "seconds": 2}]}}
            elif mode["step"] == "dist":
                fc = {"name": "get_status", "args": {"topic": "distance"}}
            else:
                fc = {"name": "propose_setting_change", "args": {"speed": 80, "stop_cm": 35}}
            return {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": fc}]}}]}

        gemini = GeminiToolProvider("test-key", "gemini-flash-latest", post_fn=fake_post)
        agent = NaturalLanguageAgent(cfg, client, gemini=gemini)
        tts = NullTTSEngine()

        # 1. Sequential drive
        mode["step"] = "seq"
        handle_transcript("move forward then right", client, tts, cfg, llm=agent)
        client.drive_sequence.assert_called_once_with([{"dir": "F", "seconds": 2.0}, {"dir": "R", "seconds": 2.0}])

        # 2. Obstacle distance query
        mode["step"] = "dist"
        handle_transcript("what is the obstacle distance", client, tts, cfg, llm=agent)
        client.get_status.assert_called_with(topic="distance")
        self.assertIn("52 centimeters", tts.spoken[-1])

        # 3. Settings change MUST ask confirmation first, then apply on "yes" WITHOUT invoking LLM again
        mode["step"] = "propose_overclaim"
        calls_before = llm_calls[0]
        handle_transcript("change motor speed to 80 and ultrasonic safety distance to 35", client, tts, cfg, llm=agent)
        self.assertGreater(llm_calls[0], calls_before)
        client.propose_settings.assert_called_once()
        client.apply_settings.assert_not_called()
        self.assertIn("confirm", tts.spoken[-1].lower())

        calls_at_confirm = llm_calls[0]
        out_yes = handle_transcript("yes, confirm please", client, tts, cfg, llm=agent)
        self.assertEqual(llm_calls[0], calls_at_confirm)  # confirmation executes deterministically
        self.assertEqual(out_yes["action"], "settings_applied")
        client.apply_settings.assert_called_once_with({"speed_a": 80, "speed_b": 80, "stop_cm": 35})
        self.assertIn("Done", tts.spoken[-1])

        # 4. Cancelling pending change keeps hardware untouched
        client.apply_settings.reset_mock()
        handle_transcript("change speed to 80", client, tts, cfg, llm=agent)
        out_no = handle_transcript("no, never mind", client, tts, cfg, llm=agent)
        self.assertEqual(out_no["action"], "settings_cancelled")
        client.apply_settings.assert_not_called()

        # 5. Unrelated follow-up discards pending change and executes the new request
        handle_transcript("change speed to 80", client, tts, cfg, llm=agent)
        mode["step"] = "dist"
        handle_transcript("how close is the obstacle?", client, tts, cfg, llm=agent)
        client.apply_settings.assert_not_called()
        self.assertIsNone(agent._pending_settings)

    def test_llm_database_tool_nodes_tool_and_playful_persona_prompt(self):
        prompt = build_system_prompt()
        self.assertIn("playful", prompt.lower())
        self.assertIn("teasing", prompt.lower())
        self.assertIn("telemetry_logs", prompt)
        self.assertIn("safety_alerts", prompt)
        self.assertIn("vehicle_sessions", prompt)
        self.assertIn("device_nodes", prompt)

        cfg = self._cfg()
        client = MagicMock(spec=RoverVoiceClient)
        client.get_status.return_value = {
            "ok": True,
            "connected_nodes": ["ESP32 Car"],
            "spoken_reply": "Connected ESPs right now: ESP32 Car; offline: ESP32 Glove and ESP32-CAM Vision.",
        }
        client.query_database.side_effect = [
            {
                "ok": True,
                "row_count": 1,
                "rows": [{"created_at": "2026-11-28 10:01:12", "temp_c": 27.3}],
            },
            {
                "ok": True,
                "row_count": 0,
                "rows": [],
            },
        ]

        turn_mode = {"kind": "db_hit"}

        def fake_post(url, body, headers, timeout_s):
            contents = body["contents"]
            last = contents[-1]
            if last.get("role") == "user" and "functionResponse" in (last["parts"][0] or {}):
                res = last["parts"][0]["functionResponse"]["response"]["result"]
                if "rows" in res:
                    if res["row_count"] == 0:
                        msg = "Checked the vault — zero records around 10 AM, looks like I was offline."
                    else:
                        r = res["rows"][0]
                        msg = f"At {r['created_at']}, I was chilling at {r['temp_c']} degrees Celsius."
                else:
                    msg = res["spoken_reply"]
                return {"candidates": [{"content": {"role": "model", "parts": [{"text": msg}]}}]}

            if turn_mode["kind"] == "nodes":
                fc = {"name": "get_status", "args": {"topic": "nodes"}}
            else:
                fc = {
                    "name": "query_database",
                    "args": {"sql": "SELECT created_at, temp_c FROM telemetry_logs LIMIT 1"},
                }
            return {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": fc}]}}]}

        gemini = GeminiToolProvider("test-key", "gemini-flash-latest", post_fn=fake_post)
        agent = NaturalLanguageAgent(cfg, client, gemini=gemini)
        tts = NullTTSEngine()

        # Found record
        handle_transcript("what was the temp at 10 am?", client, tts, cfg, llm=agent)
        self.assertIn("27.3", tts.spoken[-1])

        # Missing record
        handle_transcript("what was the temp at 10 am yesterday?", client, tts, cfg, llm=agent)
        self.assertIn("zero records", tts.spoken[-1].lower())

        # Connected ESP nodes check
        turn_mode["kind"] = "nodes"
        handle_transcript("which esp is connected now?", client, tts, cfg, llm=agent)
        client.get_status.assert_called_with(topic="nodes")
        self.assertIn("ESP32 Car", tts.spoken[-1])


if __name__ == "__main__":
    unittest.main()
