"""Unit and E2E tests for Stage 2 status answers (freshness, dht_ok, gas thresholds, get_status tool)."""

import asyncio
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest

from fastapi import HTTPException
import uvicorn
import websockets

import app.main as m
from tools.esp_sim import SimulatedMainESP
from voice_agent.agent import handle_transcript
from voice_agent.client import RoverVoiceClient
from voice_agent.config import VoiceConfig
from voice_agent.tools import get_status
from voice_agent.tts import NullTTSEngine


class _FakeReq:
    def __init__(self, headers: dict[str, str] | None = None, host: str = "127.0.0.1") -> None:
        self.headers = headers or {}
        self.cookies = {}
        self.query_params = {}
        self.client = type("Client", (), {"host": host})()


def _set_main_telemetry(
    *,
    online: bool = True,
    age_s: float = 0.2,
    speed_a=65,
    speed_b=65,
    servo=90,
    servo_mode="sweep",
    temp_c=26.4,
    hum_pct=52.0,
    dht_ok=True,
    gas_raw=420,
    distance_cm=None,
    stop_cm=None,
    blocked=None,
    now_t: float = 2000.0,
) -> float:
    ts = now_t - age_s
    data = {}
    if speed_a is not None:
        data["speedA"] = speed_a
    if speed_b is not None:
        data["speedB"] = speed_b
    if servo is not None:
        data["servo"] = servo
    if servo_mode is not None:
        data["servo_mode"] = servo_mode
    if temp_c is not None:
        data["temp_c"] = temp_c
    if hum_pct is not None:
        data["hum_pct"] = hum_pct
    if dht_ok is not None:
        data["dht_ok"] = dht_ok
    if gas_raw is not None:
        data["gas_raw"] = gas_raw
    if distance_cm is not None:
        data["distance_cm"] = distance_cm
    if stop_cm is not None:
        data["stop_cm"] = stop_cm
    if blocked is not None:
        data["blocked"] = blocked

    m.devs["main"].update(
        ws=object() if online else None,
        last=ts if online else 0.0,
        data_t=ts if online else 0.0,
        data=data,
    )
    return now_t


class TestStage2Status(unittest.TestCase):
    def setUp(self) -> None:
        m.state["estop"] = False
        _set_main_telemetry()

    def test_valid_sensor_and_actuator_answers(self):
        now_t = _set_main_telemetry(
            speed_a=70,
            speed_b=55,
            servo=45,
            servo_mode="manual",
            temp_c=28.3,
            hum_pct=61.5,
            dht_ok=True,
            gas_raw=600,
        )

        spd = m.build_voice_status("speed", now=now_t)
        self.assertTrue(spd["ok"])
        self.assertIn("70 percent", spd["spoken_reply"])
        self.assertIn("55 percent", spd["spoken_reply"])

        srv = m.build_voice_status("servo", now=now_t)
        self.assertTrue(srv["ok"])
        self.assertIn("45 degrees", srv["spoken_reply"])
        self.assertIn("manual mode", srv["spoken_reply"])

        tmp = m.build_voice_status("temperature", now=now_t)
        self.assertTrue(tmp["ok"])
        self.assertIn("28.3", tmp["spoken_reply"])

        hum = m.build_voice_status("humidity", now=now_t)
        self.assertTrue(hum["ok"])
        self.assertIn("61.5", hum["spoken_reply"])

        gas = m.build_voice_status("gas", now=now_t)
        self.assertTrue(gas["ok"])
        self.assertEqual(gas["gas"]["level"], "SAFE")
        self.assertIn("600", gas["spoken_reply"])
        self.assertIn("SAFE", gas["spoken_reply"])

        all_st = m.build_voice_status("all", now=now_t)
        self.assertTrue(all_st["ok"])
        self.assertIn("SAFE", all_st["spoken_reply"])

    def test_distance_status_variants(self):
        # Obstacle clearly detected
        now_t = _set_main_telemetry(distance_cm=42, stop_cm=20, blocked=False)
        d1 = m.build_voice_status("distance", now=now_t)
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["distance"]["distance_cm"], 42)
        self.assertEqual(d1["distance"]["stop_cm"], 20)
        self.assertIn("42 centimeters", d1["spoken_reply"])
        self.assertIn("20 centimeters", d1["spoken_reply"])

        # Obstacle within safety stop threshold -> mentions blocked
        now_t2 = _set_main_telemetry(distance_cm=12, stop_cm=20, blocked=True)
        d2 = m.build_voice_status("distance", now=now_t2)
        self.assertTrue(d2["ok"])
        self.assertIn("12 centimeters", d2["spoken_reply"])
        self.assertIn("blocked", d2["spoken_reply"].lower())

        # Out-of-range (999) reports clear range
        now_t3 = _set_main_telemetry(distance_cm=999, stop_cm=25, blocked=False)
        d3 = m.build_voice_status("distance", now=now_t3)
        self.assertTrue(d3["ok"])
        self.assertIn("no obstacle", d3["spoken_reply"].lower())
        self.assertIn("25 centimeters", d3["spoken_reply"])

        # Missing or stale -> not responding
        now_t4 = _set_main_telemetry(distance_cm=None)
        d4 = m.build_voice_status("distance", now=now_t4)
        self.assertFalse(d4["ok"])
        self.assertIn("not responding", d4["spoken_reply"].lower())

    def test_connected_esps_status_and_esp_now_glove_note(self):
        orig_glove = dict(m.devs["glove"])
        orig_cam = dict(m.devs["cam"])
        try:
            now_t = time.time()
            _set_main_telemetry(online=True, age_s=0.1, now_t=now_t)
            m.devs["main"]["data"]["glove_link"] = True
            m.devs["glove"].update(ws=None, last=0.0, ip=None)
            m.devs["cam"].update(ws=object(), last=now_t, ip="192.168.1.40")

            res = m.build_voice_status("nodes", now=now_t)
            self.assertTrue(res["ok"])
            self.assertEqual(res["connected_nodes"], ["ESP32 Car", "ESP32-CAM Vision"])
            self.assertIn("ESP32 Car", res["spoken_reply"])
            self.assertIn("ESP32-CAM Vision", res["spoken_reply"])
            self.assertIn("ESP-NOW", res["spoken_reply"])

            m.devs["main"].update(ws=None, last=0.0)
            m.devs["cam"].update(ws=None, last=0.0)
            res_none = m.build_voice_status("nodes", now=now_t)
            self.assertTrue(res_none["ok"])
            self.assertEqual(res_none["connected_nodes"], [])
            self.assertIn("offline", res_none["spoken_reply"].lower())
        finally:
            m.devs["glove"].update(orig_glove)
            m.devs["cam"].update(orig_cam)

    def test_zero_values_are_valid_not_treated_as_missing(self):
        now_t = _set_main_telemetry(speed_a=0, speed_b=0, servo=0, servo_mode="manual", gas_raw=0)
        spd = m.build_voice_status("speed", now=now_t)
        self.assertTrue(spd["ok"])
        self.assertIn("0 percent", spd["spoken_reply"])

        srv = m.build_voice_status("servo", now=now_t)
        self.assertTrue(srv["ok"])
        self.assertIn("0 degrees", srv["spoken_reply"])

        gas = m.build_voice_status("gas", now=now_t)
        self.assertTrue(gas["ok"])
        self.assertEqual(gas["gas"]["level"], "SAFE")

    def test_gas_thresholds_safe_warning_danger(self):
        cases = [
            (0, "SAFE"),
            (1499, "SAFE"),
            (1500, "WARNING"),
            (2499, "WARNING"),
            (2500, "DANGER"),
            (4095, "DANGER"),
        ]
        for raw, expected in cases:
            with self.subTest(gas_raw=raw):
                now_t = _set_main_telemetry(gas_raw=raw)
                res = m.build_voice_status("gas", now=now_t)
                self.assertEqual(res["gas"]["level"], expected)
                self.assertIn(expected, res["spoken_reply"])
                self.assertIn(str(raw), res["spoken_reply"])

    def test_dht_ok_false_reports_not_responding_even_with_cached_values(self):
        # main_esp keeps last temperature/humidity when dht_ok turns false
        now_t = _set_main_telemetry(temp_c=27.5, hum_pct=58.0, dht_ok=False, gas_raw=300)

        tmp = m.build_voice_status("temperature", now=now_t)
        self.assertFalse(tmp["ok"])
        self.assertIn("not responding", tmp["spoken_reply"].lower())
        self.assertNotIn("27.5", tmp["spoken_reply"])

        hum = m.build_voice_status("humidity", now=now_t)
        self.assertFalse(hum["ok"])
        self.assertIn("not responding", hum["spoken_reply"].lower())
        self.assertNotIn("58", hum["spoken_reply"])

        # Motors and gas remain healthy
        self.assertTrue(m.build_voice_status("gas", now=now_t)["ok"])
        self.assertIn("not responding", m.build_voice_status("all", now=now_t)["spoken_reply"].lower())

    def test_null_or_missing_fields_report_not_responding(self):
        now_t = _set_main_telemetry(
            speed_a=None,
            speed_b=60,
            servo=None,
            servo_mode=None,
            temp_c=None,
            hum_pct=None,
            gas_raw=None,
        )
        for topic in ("speed", "servo", "temperature", "humidity", "gas"):
            with self.subTest(topic=topic):
                res = m.build_voice_status(topic, now=now_t)
                self.assertFalse(res["ok"])
                self.assertIn("not responding", res["spoken_reply"].lower())

    def test_stale_telemetry_older_than_5s_reports_not_responding(self):
        now_t = _set_main_telemetry(age_s=5.1)
        for topic in ("all", "speed", "servo", "temperature", "humidity", "gas"):
            with self.subTest(topic=topic):
                res = m.build_voice_status(topic, now=now_t)
                self.assertFalse(res["ok"])
                self.assertFalse(res["fresh"])
                self.assertIn("not responding", res["spoken_reply"].lower())

        # Pong refreshing d["last"] without fresh telemetry data still enforces data_t staleness
        m.devs["main"]["last"] = now_t
        res_pong_only = m.build_voice_status("gas", now=now_t)
        self.assertFalse(res_pong_only["ok"])
        self.assertIn("not responding", res_pong_only["spoken_reply"].lower())

        # Within 5s boundary succeeds
        now_fresh = _set_main_telemetry(age_s=4.9)
        self.assertTrue(m.build_voice_status("gas", now=now_fresh)["ok"])

    def test_offline_reports_not_responding(self):
        now_t = _set_main_telemetry(online=False, age_s=0.1)
        res = m.build_voice_status("all", now=now_t)
        self.assertFalse(res["ok"])
        self.assertFalse(res["online"])
        self.assertIn("not responding", res["spoken_reply"].lower())

    def test_status_endpoint_auth_and_e2e_get_status_tool(self):
        if m.VOICE_SECRET:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(m.api_voice_status(_FakeReq({}), topic="all"))
            self.assertEqual(ctx.exception.status_code, 403)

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
                self.assertTrue(server.started, "Uvicorn test server failed to start")

                sim = SimulatedMainESP(speed_a=75, speed_b=75, distance_cm=90)
                sim.servo = 120
                sim.servo_mode = "manual"
                sim.temp_c = 29.2
                sim.hum_pct = 48.0
                sim.dht_ok = True
                sim.gas_raw = 1850

                async with websockets.connect(f"ws://127.0.0.1:{port}/ws/main") as ws:
                    await ws.send(json.dumps(sim.telemetry_payload()))
                    for _ in range(50):
                        if m.devs["main"]["data"].get("gas_raw") == 1850:
                            break
                        await asyncio.sleep(0.05)

                    cfg = VoiceConfig(api_url=f"http://127.0.0.1:{port}", voice_secret=m.VOICE_SECRET)
                    client = RoverVoiceClient(base_url=cfg.api_url, voice_secret=cfg.voice_secret)
                    tts = NullTTSEngine()

                    # Direct get_status tool call
                    direct = await asyncio.to_thread(get_status, "gas", client=client)
                    self.assertTrue(direct["ok"])
                    self.assertEqual(direct["gas"]["level"], "WARNING")
                    self.assertIn("1850", direct["spoken_reply"])

                    # Rule-based voice transcript status queries
                    await asyncio.to_thread(handle_transcript, "what is the temperature", client, tts, cfg)
                    self.assertIn("29.2", tts.spoken[-1])

                    await asyncio.to_thread(handle_transcript, "what is the servo angle", client, tts, cfg)
                    self.assertIn("120 degrees", tts.spoken[-1])
                    self.assertIn("manual mode", tts.spoken[-1])

                    await asyncio.to_thread(handle_transcript, "what is the distance to the obstacle", client, tts, cfg)
                    self.assertIn("90 centimeters", tts.spoken[-1])
                    self.assertIn("20 centimeters", tts.spoken[-1])

                    # Simulate DHT11 wiring fault -> should report not responding instead of 29.2 / 48
                    sim.dht_ok = False
                    await ws.send(json.dumps(sim.telemetry_payload()))
                    for _ in range(40):
                        if m.devs["main"]["data"].get("dht_ok") is False:
                            break
                        await asyncio.sleep(0.05)

                    await asyncio.to_thread(handle_transcript, "what is the humidity", client, tts, cfg)
                    self.assertIn("not responding", tts.spoken[-1].lower())
                    self.assertNotIn("48", tts.spoken[-1])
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
        with tempfile.TemporaryDirectory() as tmp:
            m.SESSION_DB_PATH = Path(tmp) / "test_status_sessions.db"
            try:
                asyncio.run(_run_e2e())
            finally:
                m.DB_URL = orig_db_url
                m.SESSION_DB_PATH = orig_sess_db
                m.active_session = orig_active_sess


if __name__ == "__main__":
    unittest.main()
