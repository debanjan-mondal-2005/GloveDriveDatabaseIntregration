"""Unit + async endpoint + live WS simulator tests for backend Stage 1 voice validator."""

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
from voice_agent.tts import NullTTSEngine


class _DummyWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


class _DummyReq:
    def __init__(self, headers: dict[str, str] | None = None, host: str = "127.0.0.1") -> None:
        self.headers = headers or {}
        self.cookies = {}
        self.query_params = {}
        self.client = type("Client", (), {"host": host})()


def _reset_backend_state(online: bool = True, estop: bool = False, speed_a: int = 60, speed_b: int = 60, dist: int = 80, stop_cm: int = 20):
    now = time.time()
    m.state["estop"] = estop
    m.voice_state["last_drive_t"] = 0.0
    m.voice_state["drive_id"] = 0
    m.alerts.clear()
    m.pending.clear()
    m.cool.clear()

    m.devs["main"].update(
        ws=_DummyWS() if online else None,
        last=now if online else 0.0,
        data_t=now if online else 0.0,
        data={
            "distance_cm": dist,
            "stop_cm": stop_cm,
            "blocked": dist <= stop_cm,
            "speedA": speed_a,
            "speedB": speed_b,
            "dir": "S",
            "glove_link": False,
            "drive_active": False,
        },
    )
    m.devs["glove"].update(ws=None, last=0.0, data={})


class TestVoiceValidator(unittest.TestCase):
    def setUp(self) -> None:
        _reset_backend_state()

    def test_offline_rejected(self):
        _reset_backend_state(online=False)
        res = m.validate_voice_drive("F", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "car_offline")

    def test_estop_rejected(self):
        _reset_backend_state(estop=True)
        res = m.validate_voice_drive("F", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "estop")

    def test_speed_zero_rejected(self):
        _reset_backend_state(speed_a=0, speed_b=60)
        res = m.validate_voice_drive("F", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "speed_zero")

        _reset_backend_state(speed_a=60, speed_b=0)
        res_b = m.validate_voice_drive("B", 2.0)
        self.assertFalse(res_b["ok"])
        self.assertEqual(res_b["reason"], "speed_zero")

    def test_forward_obstacle_rejected_and_mentions_distance(self):
        _reset_backend_state(dist=8, stop_cm=20)
        res = m.validate_voice_drive("F", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "blocked")
        self.assertIn("8 centimeters", res["spoken_reply"])

        # Blind reverse still validated when clear from rate limit (uses stricter clamp)
        res_b = m.validate_voice_drive("B", 2.0)
        self.assertTrue(res_b["ok"])

    def test_glove_active_blocks_voice_and_idle_glove_allows(self):
        m.devs["glove"].update(ws=_DummyWS(), last=time.time(), data={"command": "F"})
        res = m.validate_voice_drive("L", 2.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "glove_active")

        m.devs["glove"]["data"]["command"] = "S"
        res_idle = m.validate_voice_drive("L", 2.0)
        self.assertTrue(res_idle["ok"])

    def test_duration_defaults_and_clamps(self):
        res_default = m.validate_voice_drive("F", None)
        self.assertTrue(res_default["ok"])
        self.assertEqual(res_default["seconds"], m.DEFAULT_DRIVE_S)

        res_fwd_clamp = m.validate_voice_drive("F", 45.0)
        self.assertTrue(res_fwd_clamp["ok"])
        self.assertTrue(res_fwd_clamp["clamped"])
        self.assertEqual(res_fwd_clamp["seconds"], m.MAX_DRIVE_FWD_S)

        res_rev_clamp = m.validate_voice_drive("B", 9.0)
        self.assertTrue(res_rev_clamp["ok"])
        self.assertTrue(res_rev_clamp["clamped"])
        self.assertEqual(res_rev_clamp["seconds"], m.MAX_DRIVE_REV_S)

        res_turn_clamp = m.validate_voice_drive("L", 9.0)
        self.assertTrue(res_turn_clamp["ok"])
        self.assertTrue(res_turn_clamp["clamped"])
        self.assertEqual(res_turn_clamp["seconds"], m.MAX_DRIVE_TURN_S)

    def test_rate_limit(self):
        now = 1000.0
        m.voice_state["last_drive_t"] = now - 0.3
        res = m.validate_voice_drive("F", 2.0, now=now)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "rate_limit")

        res_later = m.validate_voice_drive("F", 2.0, now=now + m.VOICE_RATE_LIMIT_S + 0.1)
        self.assertTrue(res_later["ok"])

    def test_endpoints_auth_logging_and_stop_always_goes_through(self):
        headers = {"X-Voice-Token": m.VOICE_SECRET} if m.VOICE_SECRET else {}

        if m.VOICE_SECRET:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(m.api_voice_drive(m.VoiceDriveReq(dir="F", seconds=2), _DummyReq({})))
            self.assertEqual(ctx.exception.status_code, 403)

        # Valid drive sends command to main WS and logs source=VOICE alert
        out = asyncio.run(m.api_voice_drive(m.VoiceDriveReq(dir="F", seconds=5), _DummyReq(headers)))
        self.assertTrue(out["ok"])
        self.assertEqual(len(m.devs["main"]["ws"].sent), 1)
        sent_cmd = m.devs["main"]["ws"].sent[0]
        self.assertEqual(sent_cmd["cmd"], "drive")
        self.assertEqual(sent_cmd["dir"], "F")
        self.assertEqual(sent_cmd["ms"], 5000)

        # Refused drive logs too (no cooldown suppression)
        _reset_backend_state(dist=6, stop_cm=20)
        out_refused = asyncio.run(m.api_voice_drive(m.VoiceDriveReq(dir="F", seconds=2), _DummyReq(headers)))
        self.assertFalse(out_refused["ok"])
        self.assertTrue(any(row["source"] == "VOICE" and "REFUSED" in row["message"] for tbl, row in m.pending if tbl == "safety_alerts"))

        # Stop ALWAYS goes through even under E-STOP and rate limit
        m.state["estop"] = True
        m.voice_state["last_drive_t"] = time.time()
        out_stop = asyncio.run(m.api_voice_stop(_DummyReq(headers)))
        self.assertTrue(out_stop["ok"])
        self.assertEqual(out_stop["spoken_reply"], "Stopped.")
        self.assertEqual(m.devs["main"]["ws"].sent[-1], {"cmd": "drive", "dir": "S", "ms": 0, "id": 0})
        self.assertTrue(any(row["source"] == "VOICE" and row["command"] == "S" for tbl, row in m.pending if tbl == "safety_alerts"))

    def test_e2e_http_and_simulated_main_esp_over_websocket(self):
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

                sim = SimulatedMainESP(speed_a=60, speed_b=60, distance_cm=80)
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws/main") as ws:
                    await ws.send(json.dumps(sim.telemetry_payload()))
                    for _ in range(50):
                        if m.status(m.devs["main"]) == "ONLINE" and m.devs["main"]["data"].get("speedA"):
                            break
                        await asyncio.sleep(0.05)

                    cfg = VoiceConfig(api_url=f"http://127.0.0.1:{port}", voice_secret=m.VOICE_SECRET, default_drive_s=2.0)
                    client = RoverVoiceClient(base_url=cfg.api_url, voice_secret=cfg.voice_secret)
                    tts = NullTTSEngine()

                    # Voice agent processes "move forward for 1 seconds" -> reaches real HTTP endpoint -> pushes WS drive to sim
                    await asyncio.to_thread(handle_transcript, "move forward for 1 seconds", client, tts, cfg)
                    self.assertIn("Okay, moving forward for 1 second.", tts.spoken[-1])

                    drive_seen = False
                    end_t = time.monotonic() + 3.0
                    while time.monotonic() < end_t:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=0.25)
                            msg = json.loads(raw)
                            reply = sim.handle_message(msg)
                            if reply:
                                await ws.send(json.dumps(reply))
                            elif msg.get("cmd") == "drive":
                                drive_seen = True
                                break
                        except asyncio.TimeoutError:
                            await ws.send(json.dumps(sim.telemetry_payload()))

                    self.assertTrue(drive_seen, "Simulated ESP never received drive command over WebSocket")
                    self.assertTrue(sim.drive_active)
                    self.assertEqual(sim.drive_dir, "F")

                    # Stop via voice stops simulator cleanly
                    await asyncio.to_thread(handle_transcript, "emergency stop", client, tts, cfg)
                    self.assertEqual(tts.spoken[-1], "Stopped.")

                    end_t = time.monotonic() + 3.0
                    while time.monotonic() < end_t:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        msg = json.loads(raw)
                        sim.handle_message(msg)
                        if msg.get("cmd") == "drive" and msg.get("dir") == "S":
                            break

                    self.assertFalse(sim.drive_active)
                    self.assertEqual(sim.drive_end_reason, "stopped")
                    return sim.telemetry_payload()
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
            m.SESSION_DB_PATH = Path(tmp) / "test_sessions.db"
            try:
                _reset_backend_state(online=False)
                last_tel = asyncio.run(_run_e2e())
                self.assertEqual(last_tel["data"]["drive_end_reason"], "stopped")
            finally:
                m.DB_URL = orig_db_url
                m.SESSION_DB_PATH = orig_sess_db
                m.active_session = orig_active_sess

    def test_settings_validation_and_confirmation_requirement(self):
        headers = {"X-Voice-Token": m.VOICE_SECRET} if m.VOICE_SECRET else {}
        _reset_backend_state(speed_a=60, speed_b=60, dist=80, stop_cm=20)
        ws = m.devs["main"]["ws"]

        # Out-of-bounds values fail deterministically
        bad_spd = asyncio.run(m.api_voice_settings(m.VoiceSettingsReq(speed=120, confirmed=True), _DummyReq(headers)))
        self.assertFalse(bad_spd["ok"])
        self.assertEqual(bad_spd["reason"], "invalid_speed")
        self.assertEqual(ws.sent, [])

        bad_ang = asyncio.run(m.api_voice_settings(m.VoiceSettingsReq(servo_angle=190, confirmed=True), _DummyReq(headers)))
        self.assertFalse(bad_ang["ok"])
        self.assertEqual(bad_ang["reason"], "invalid_servo_angle")

        bad_stop = asyncio.run(m.api_voice_settings(m.VoiceSettingsReq(stop_cm=2, confirmed=True), _DummyReq(headers)))
        self.assertFalse(bad_stop["ok"])
        self.assertEqual(bad_stop["reason"], "invalid_stop_cm")

        # E-STOP prevents raising motor speed > 0
        m.state["estop"] = True
        estop_spd = asyncio.run(m.api_voice_settings(m.VoiceSettingsReq(speed=50, confirmed=True), _DummyReq(headers)))
        self.assertFalse(estop_spd["ok"])
        self.assertEqual(estop_spd["reason"], "estop")
        m.state["estop"] = False

        # confirmed=False validates & asks confirmation WITHOUT touching WS
        unconf = asyncio.run(
            m.api_voice_settings(
                m.VoiceSettingsReq(speed=80, servo_angle=45, stop_cm=30, confirmed=False),
                _DummyReq(headers),
            )
        )
        self.assertTrue(unconf["ok"])
        self.assertFalse(unconf["applied"])
        self.assertTrue(unconf["needs_confirmation"])
        self.assertEqual(ws.sent, [])
        self.assertIn("confirm", unconf["spoken_reply"].lower())

        # confirmed=True applies config & servo over WS and logs alert
        conf = asyncio.run(
            m.api_voice_settings(
                m.VoiceSettingsReq(speed=80, servo_angle=45, stop_cm=30, confirmed=True),
                _DummyReq(headers),
            )
        )
        self.assertTrue(conf["ok"])
        self.assertTrue(conf["applied"])
        self.assertEqual(ws.sent[0], {"cmd": "config", "speedA": 80, "speedB": 80, "stop_cm": 30})
        self.assertEqual(ws.sent[1], {"cmd": "servo", "angle": 45})
        self.assertTrue(any(row["source"] == "VOICE" and row["command"] == "CFG" for tbl, row in m.pending if tbl == "safety_alerts"))

    def test_readonly_sql_validation_and_db_query_endpoint(self):
        from datetime import datetime, timezone

        # Valid analytical & clock-window queries pass
        ok1, _, _ = m.validate_readonly_sql(
            "SELECT created_at, temp_c FROM telemetry_logs WHERE created_at >= NOW() - INTERVAL '1 day' ORDER BY ABS(EXTRACT(EPOCH FROM (created_at - NOW()))) LIMIT 1;"
        )
        self.assertTrue(ok1)

        ok2, _, _ = m.validate_readonly_sql(
            "WITH a AS (SELECT severity, message FROM safety_alerts WHERE message NOT ILIKE '%drop%') SELECT * FROM a LIMIT 5"
        )
        self.assertTrue(ok2)

        # Unsafe or private queries rejected
        bad_queries = [
            "",
            "DELETE FROM telemetry_logs",
            "SELECT temp_c FROM telemetry_logs; DROP TABLE telemetry_logs",
            "SELECT * FROM users",
            "SELECT * FROM auth_sessions",
            "SELECT * FROM vision_snapshots",
            "SELECT image_data FROM vision_snapshots",
            "SELECT * FROM telemetry_logs -- comment",
            "SELECT pg_sleep(5) FROM telemetry_logs",
        ]
        for sql in bad_queries:
            with self.subTest(sql=sql):
                ok_bad, _, _ = m.validate_readonly_sql(sql)
                self.assertFalse(ok_bad)

        # Endpoint executes read-only transaction cleanly with mocked asyncpg pool
        executed_sql = []

        class _FakeTx:
            def __init__(self, readonly=False):
                self.readonly = readonly

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeConn:
            def transaction(self, readonly=False):
                return _FakeTx(readonly=readonly)

            async def execute(self, q):
                executed_sql.append(("execute", q))

            async def fetch(self, q):
                executed_sql.append(("fetch", q))
                return [
                    {"created_at": datetime(2026, 11, 28, 4, 30, 0, tzinfo=timezone.utc), "temp_c": 26.4},
                ]

        class _FakeAcquire:
            async def __aenter__(self):
                return _FakeConn()

            async def __aexit__(self, *args):
                return False

        class _FakePool:
            def acquire(self):
                return _FakeAcquire()

        headers = {"X-Voice-Token": m.VOICE_SECRET} if m.VOICE_SECRET else {}
        orig_pool = m.db["pool"]
        orig_ready = m.db["schema_ready"]
        orig_url = m.DB_URL
        m.DB_URL = "postgresql://test/db"
        m.db["pool"] = _FakePool()
        m.db["schema_ready"] = True
        try:
            out = asyncio.run(
                m.api_voice_db_query(
                    m.VoiceDbQueryReq(sql="SELECT created_at, temp_c FROM telemetry_logs LIMIT 1"),
                    _DummyReq(headers),
                )
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["row_count"], 1)
            self.assertEqual(out["rows"][0]["temp_c"], 26.4)
            self.assertTrue(any(kind == "execute" and "TIME ZONE" in q for kind, q in executed_sql))

            rejected = asyncio.run(
                m.api_voice_db_query(
                    m.VoiceDbQueryReq(sql="SELECT * FROM users"),
                    _DummyReq(headers),
                )
            )
            self.assertFalse(rejected["ok"])
            self.assertEqual(rejected["reason"], "invalid_sql")
        finally:
            m.db["pool"] = orig_pool
            m.db["schema_ready"] = orig_ready
            m.DB_URL = orig_url

    def test_dashboard_agent_info_chat_reset_and_tts_endpoints(self):
        from unittest.mock import MagicMock, patch

        headers = {"X-Voice-Token": m.VOICE_SECRET} if m.VOICE_SECRET else {}
        _reset_backend_state()
        m._dashboard_agents.clear()

        info = asyncio.run(m.api_voice_agent_info(_DummyReq(headers)))
        self.assertTrue(info["ok"])
        self.assertIn("limits", info)
        self.assertIn("tts_engine", info)

        fake_agent = MagicMock()
        fake_agent.respond.return_value = {
            "action": "llm",
            "reply": "Confirm setting speed to 75 percent?",
            "provider": "gemini:test",
            "tool_results": [],
        }
        fake_agent._pending_settings = {"payload": {"speed": 75}, "summary": "motor speed to 75 percent"}
        fake_agent.history = [{"role": "user", "text": "set speed 75"}]
        m._dashboard_agents["local"] = fake_agent

        chat = asyncio.run(m.api_voice_agent_chat(m.VoiceAgentChatReq(text="set speed to 75"), _DummyReq(headers)))
        self.assertTrue(chat["ok"])
        self.assertEqual(chat["pending_settings"]["summary"], "motor speed to 75 percent")
        self.assertIn("75", chat["reply"])

        asyncio.run(m.api_voice_agent_reset(_DummyReq(headers)))
        self.assertEqual(fake_agent.history, [])
        fake_agent.clear_pending_settings.assert_called_once()
        m._dashboard_agents.clear()

        # TTS endpoint returns 503 fallback JSON when key missing, and MP3 bytes when key configured
        with patch("voice_agent.config.load_config") as mock_cfg:
            mock_cfg.return_value = VoiceConfig(elevenlabs_api_key="")
            tts_miss = asyncio.run(m.api_voice_tts(m.VoiceTtsReq(text="hello"), _DummyReq(headers)))
            self.assertEqual(tts_miss.status_code, 503)

            mock_cfg.return_value = VoiceConfig(elevenlabs_api_key="el-key", elevenlabs_voice_id="v1", elevenlabs_model_id="m1")
            with patch("voice_agent.tts._fetch_elevenlabs_mp3", return_value=b"ID3-MP3-BYTES"):
                tts_ok = asyncio.run(m.api_voice_tts(m.VoiceTtsReq(text="hello"), _DummyReq(headers)))
                self.assertEqual(tts_ok.status_code, 200)
                self.assertEqual(tts_ok.media_type, "audio/mpeg")
                self.assertEqual(tts_ok.body, b"ID3-MP3-BYTES")

    def test_raw1_parser_png_encoder_event_stream_and_cam_res_cmd(self):
        import io
        import struct
        import zlib
        from unittest.mock import patch

        def _make_raw1(w: int, h: int, fmt: int, px_bytes: bytes) -> bytes:
            hdr = struct.pack("<4sHHB3sI", b"RAW1", w, h, fmt, b"\x00\x00\x00", len(px_bytes))
            return hdr + px_bytes

        # 2x1 big-endian RGB565 frame: Red (0xF800), Blue (0x001F)
        px_be = struct.pack(">2H", 0xF800, 0x001F)
        # 2x1 little-endian RGB565 frame: Green (0x07E0), White (0xFFFF)
        px_le = struct.pack("<2H", 0x07E0, 0xFFFF)

        # Stream contains leading garbage + partial reads via read1
        stream_bytes = b"NOISE" + _make_raw1(2, 1, 2, px_be) + _make_raw1(2, 1, 1, px_le)

        class _ChunkedRead1:
            def __init__(self, data: bytes):
                self._buf = data
                self._pos = 0

            def read1(self, _n: int) -> bytes:
                if self._pos >= len(self._buf):
                    return b""
                chunk = self._buf[self._pos : self._pos + 7]
                self._pos += 7
                return chunk

        frames = list(m._iter_raw1_frames(_ChunkedRead1(stream_bytes)))
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0][:3], (2, 1, 2))
        self.assertEqual(frames[1][:3], (2, 1, 1))

        # Encode big-endian RGB565 -> PNG and verify exact IHDR/IDAT pixel RGB bytes
        png = m._rgb565_to_browser_image(frames[0][3], 2, 1, 2)
        self.assertEqual(m._image_mime(png), "image/png")
        idat_idx = png.find(b"IDAT")
        idat_len = struct.unpack("!I", png[idat_idx - 4 : idat_idx])[0]
        raw_scanline = zlib.decompress(png[idat_idx + 4 : idat_idx + 4 + idat_len])
        self.assertEqual(raw_scanline, b"\x00\xff\x00\x00\x00\x00\xff")

        # Encode little-endian RGB565 -> Green & White
        png_le = m._rgb565_to_browser_image(frames[1][3], 2, 1, 1)
        idat_idx2 = png_le.find(b"IDAT")
        idat_len2 = struct.unpack("!I", png_le[idat_idx2 - 4 : idat_idx2])[0]
        raw_scanline2 = zlib.decompress(png_le[idat_idx2 + 4 : idat_idx2 + 4 + idat_len2])
        self.assertEqual(raw_scanline2, b"\x00\x00\xff\x00\xff\xff\xff")

        # Parse & passthrough RAW1 fmt=3 (JPEG compressed frame, zero PNG re-encode)
        fake_jpg = b"\xff\xd8\xff\xe0" + (b"RAW1\x01\x00" * 16) + b"\xff\xd9"
        raw1_jpg_pkt = _make_raw1(160, 120, 3, fake_jpg)
        jpg_frames = list(m._iter_raw1_frames(_ChunkedRead1(b"junk" + raw1_jpg_pkt)))
        self.assertEqual(len(jpg_frames), 1)
        self.assertEqual(jpg_frames[0][:3], (160, 120, 3))
        passed_jpg = m._rgb565_to_browser_image(jpg_frames[0][3], 160, 120, 3)
        self.assertEqual(passed_jpg, fake_jpg)
        self.assertEqual(m._image_mime(passed_jpg), "image/jpeg")

        # _fetch_jpeg_from_url validates image magic and converts single RAW1 capture
        class _FakeResp:
            def __init__(self, data: bytes, ctype: str = "application/octet-stream"):
                self._data = data
                self.headers = {"Content-Type": ctype}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, *_args):
                d = self._data
                self._data = b""
                return d

        with patch("urllib.request.urlopen", return_value=_FakeResp(_make_raw1(2, 1, 2, px_be))):
            fetched = m._fetch_jpeg_from_url("http://192.168.1.99/capture")
            self.assertIsNotNone(fetched)
            self.assertEqual(m._image_mime(fetched), "image/png")

        with patch("urllib.request.urlopen", return_value=_FakeResp(b"<html>404</html>", "text/html")):
            self.assertIsNone(m._fetch_jpeg_from_url("http://192.168.1.99/capture"))

        # run_cmd("cam_res") forwards valid resolution and rejects invalid; _set_cam_frame updates cam_t & wakes waiters
        orig_cam = dict(m.devs["cam"])
        try:
            cam_ws = _DummyWS()
            m.devs["cam"].update(ws=cam_ws, last=time.time(), data={})
            asyncio.run(m.run_cmd({"cmd": "cam_res", "res": "qqvga"}))
            self.assertEqual(cam_ws.sent[-1], {"cmd": "cam_res", "res": "qqvga"})

            with self.assertRaises(HTTPException):
                asyncio.run(m.run_cmd({"cmd": "cam_res", "res": "4k"}))

            async def _check_waiter_wakeup():
                ev = asyncio.Event()
                m._cam_waiters.add(ev)
                try:
                    m._set_cam_frame(png)
                    await asyncio.wait_for(ev.wait(), timeout=1.0)
                finally:
                    m._cam_waiters.discard(ev)

            asyncio.run(_check_waiter_wakeup())
            snap = m.snapshot()
            self.assertTrue(snap["cam"])
            self.assertGreater(snap["cam_t"], 0)
        finally:
            m.devs["cam"].update(orig_cam)

    def test_e2e_chained_sequence_and_abort_on_stop(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        async def _run_seq_e2e():
            config = uvicorn.Config(m.app, host="127.0.0.1", port=port, log_level="error")
            server = uvicorn.Server(config)
            server.install_signal_handlers = lambda: None
            srv_task = asyncio.create_task(server.serve())
            try:
                deadline = time.monotonic() + 10.0
                while not server.started and not srv_task.done() and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                self.assertTrue(server.started)

                sim = SimulatedMainESP(speed_a=60, speed_b=60, distance_cm=100)
                received_cmds: list[dict] = []
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws/main") as ws:
                    await ws.send(json.dumps(sim.telemetry_payload()))
                    for _ in range(50):
                        if m.status(m.devs["main"]) == "ONLINE" and m.devs["main"]["data"].get("speedA"):
                            break
                        await asyncio.sleep(0.05)

                    stop_pump = asyncio.Event()

                    async def _sim_pump():
                        while not stop_pump.is_set():
                            sim.tick()
                            await ws.send(json.dumps(sim.telemetry_payload()))
                            try:
                                raw = await asyncio.wait_for(ws.recv(), timeout=0.05)
                                msg = json.loads(raw)
                                received_cmds.append(msg)
                                reply = sim.handle_message(msg)
                                if reply:
                                    await ws.send(json.dumps(reply))
                            except asyncio.TimeoutError:
                                pass

                    pump_task = asyncio.create_task(_sim_pump())
                    try:
                        cfg = VoiceConfig(api_url=f"http://127.0.0.1:{port}", voice_secret=m.VOICE_SECRET, default_drive_s=0.35)
                        client = RoverVoiceClient(base_url=cfg.api_url, voice_secret=cfg.voice_secret)
                        tts = NullTTSEngine()

                        # 1. Execute chained sequence: move forward then right in one go
                        await asyncio.to_thread(
                            handle_transcript,
                            "move forward for 0.3 seconds then turn right for 0.3 seconds",
                            client,
                            tts,
                            cfg,
                        )
                        self.assertIn("moving forward", tts.spoken[-1].lower())
                        self.assertIn("turning right", tts.spoken[-1].lower())

                        # Wait until both F and R steps have arrived on simulator
                        wait_end = time.monotonic() + 4.0
                        while time.monotonic() < wait_end:
                            dirs = [c.get("dir") for c in received_cmds if c.get("cmd") == "drive"]
                            if "F" in dirs and "R" in dirs:
                                break
                            await asyncio.sleep(0.05)

                        drive_dirs = [c.get("dir") for c in received_cmds if c.get("cmd") == "drive"]
                        self.assertEqual(drive_dirs[:2], ["F", "R"])

                        # 2. Confirm + apply settings live on simulator
                        await asyncio.to_thread(
                            handle_transcript,
                            "set motor speed to 80 and ultrasonic safety distance to 35 cm",
                            client,
                            tts,
                            cfg,
                        )
                        self.assertIn("confirm", tts.spoken[-1].lower())
                        self.assertEqual(sim.speed_a, 60)
                        await asyncio.to_thread(handle_transcript, "yes", client, tts, cfg)
                        for _ in range(20):
                            if sim.speed_a == 80 and sim.stop_cm == 35:
                                break
                            await asyncio.sleep(0.05)
                        self.assertEqual(sim.speed_a, 80)
                        self.assertEqual(sim.stop_cm, 35)

                        # 3. Stop mid-sequence prevents step 2 from ever firing
                        received_cmds.clear()
                        m.voice_state["last_drive_t"] = 0.0
                        await asyncio.to_thread(
                            handle_transcript,
                            "move forward for 2 seconds then turn left for 1 second",
                            client,
                            tts,
                            cfg,
                        )
                        await asyncio.sleep(0.15)
                        await asyncio.to_thread(handle_transcript, "stop", client, tts, cfg)
                        await asyncio.sleep(0.6)
                        aborted_dirs = [c.get("dir") for c in received_cmds if c.get("cmd") == "drive"]
                        self.assertIn("F", aborted_dirs)
                        self.assertIn("S", aborted_dirs)
                        self.assertNotIn("L", aborted_dirs)
                    finally:
                        stop_pump.set()
                        await pump_task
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
            m.SESSION_DB_PATH = Path(tmp) / "test_seq_sessions.db"
            try:
                _reset_backend_state(online=False)
                asyncio.run(_run_seq_e2e())
            finally:
                m.DB_URL = orig_db_url
                m.SESSION_DB_PATH = orig_sess_db
                m.active_session = orig_active_sess
                m._cancel_voice_sequence()


if __name__ == "__main__":
    unittest.main()
