import asyncio
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import av
import numpy as np
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import main as m
from app.person_detector import PersonDetector, parse_yolov8_pose_output, preprocess_frame_bytes
from voice_agent.intent_parser import parse_intent


def _make_sample_jpeg(w: int = 160, h: int = 120) -> bytes:
    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mjpeg") as container:
        stream = container.add_stream("mjpeg")
        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuvj420p"
        arr = np.zeros((h, w, 3), dtype=np.uint8)
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
        for pkt in stream.encode(frame):
            container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)
    return buf.getvalue()


class TestPersonDetection(unittest.TestCase):
    def setUp(self):
        self._orig_vision = dict(m.vision_state)
        self._orig_cool = dict(m.cool)
        m.pending.clear()
        m.alerts.clear()
        m.vision_events.clear()
        m.cool.clear()

    def tearDown(self):
        m.vision_state.clear()
        m.vision_state.update(self._orig_vision)
        m.cool.clear()
        m.cool.update(self._orig_cool)
        m.pending.clear()
        m.alerts.clear()
        m.vision_events.clear()

    def test_parse_yolov8_pose_output_letterbox_nms_and_keypoints(self):
        # Simulate 160x120 input letterboxed into 320x320 -> new_w=320, new_h=240, pad_x=0, pad_y=40
        raw = np.zeros((1, 56, 2100), dtype=np.float32)

        # Detection 0 (strongest): centered at (160, 160) size (80, 120) -> normalized x=[0.375..0.625], y=[(120-40)/240=0.25 .. (220-40)/240=0.75]
        raw[0, 0, 10] = 160.0
        raw[0, 1, 10] = 160.0
        raw[0, 2, 10] = 80.0
        raw[0, 3, 10] = 120.0
        raw[0, 4, 10] = 0.91
        raw[0, 5, 10] = 160.0  # nose x
        raw[0, 6, 10] = 100.0  # nose y -> (100-40)/240 = 0.25
        raw[0, 7, 10] = 0.95   # nose vis

        # Overlapping lower-confidence box (should be suppressed by NMS)
        raw[0, 0, 11] = 162.0
        raw[0, 1, 11] = 162.0
        raw[0, 2, 11] = 78.0
        raw[0, 3, 11] = 118.0
        raw[0, 4, 11] = 0.72

        # Distinct second person on the left
        raw[0, 0, 50] = 48.0
        raw[0, 1, 50] = 160.0
        raw[0, 2, 50] = 32.0
        raw[0, 3, 50] = 96.0
        raw[0, 4, 50] = 0.64

        dets = parse_yolov8_pose_output(
            raw,
            (320, 240, 0, 40),
            conf_thresh=0.45,
            iou_thresh=0.45,
        )
        self.assertEqual(len(dets), 2)
        self.assertAlmostEqual(dets[0]["confidence"], 0.91, places=2)
        self.assertAlmostEqual(dets[0]["x1"], 0.375, places=3)
        self.assertAlmostEqual(dets[0]["x2"], 0.625, places=3)
        self.assertAlmostEqual(dets[0]["y1"], 0.25, places=3)
        self.assertAlmostEqual(dets[0]["y2"], 0.75, places=3)
        self.assertEqual(len(dets[0]["keypoints"]), 17)
        self.assertAlmostEqual(dets[0]["keypoints"][0][0], 0.5, places=3)
        self.assertAlmostEqual(dets[0]["keypoints"][0][1], 0.25, places=3)
        self.assertAlmostEqual(dets[1]["confidence"], 0.64, places=2)

    def test_real_onnx_model_loads_and_runs_on_jpeg_and_png(self):
        det = PersonDetector()
        self.assertTrue(det.ensure_loaded(), msg=det.load_error)

        jpg = _make_sample_jpeg(160, 120)
        blob, meta = preprocess_frame_bytes(jpg, 320)
        self.assertEqual(blob.shape, (1, 3, 320, 320))
        self.assertEqual(meta, (320, 240, 0, 40))

        res = det.detect(jpg)
        self.assertTrue(res["ok"])
        self.assertTrue(res["model_loaded"])
        self.assertFalse(res["person_detected"])
        self.assertGreaterEqual(res["inference_ms"], 0.0)

        # Also test PNG output from _rgb565_to_browser_image
        png = m._rgb565_to_browser_image(b"\x00\x00" * (160 * 120), 160, 120, 2)
        res_png = det.detect(png)
        self.assertTrue(res_png["ok"])
        self.assertFalse(res_png["person_detected"])

        missing = PersonDetector(model_path=ROOT / "models" / "does_not_exist.onnx")
        miss_res = missing.detect(jpg)
        self.assertFalse(miss_res["ok"])
        self.assertFalse(miss_res["model_loaded"])

    def test_person_detected_syncs_database_queues_alert_and_telemetry(self):
        orig_wake = m._db_wake
        orig_wake_loop = m._db_wake_loop
        orig_cam = dict(m.devs["cam"])
        orig_main = dict(m.devs["main"])
        async def _check():
            m._db_wake = asyncio.Event()
            m._db_wake_loop = asyncio.get_running_loop()
            m.devs["cam"].update(ws=object(), last=time.time(), data={"fps": 22})
            m.devs["main"].update(ws=object(), last=time.time(), data={"distance_cm": 999, "gas_raw": 300})
            sample_jpg = _make_sample_jpeg(160, 120)
            now_t = time.time()

            res_detected = {
                "ok": True,
                "model_loaded": True,
                "error": None,
                "person_detected": True,
                "person_count": 1,
                "confidence": 0.8842,
                "detections": [{"x1": 0.2, "y1": 0.1, "x2": 0.6, "y2": 0.9, "confidence": 0.8842, "keypoints": []}],
                "inference_ms": 14.2,
            }
            m._apply_vision_detection(res_detected, sample_jpg, now_t=now_t)

            # Telemetry, snapshot, DB wake, vision_snapshots & safety_alerts must all reflect detection immediately
            self.assertTrue(m._db_wake.is_set())
            self.assertTrue(m.telemetry()["person_detected"])
            snap = m.snapshot()
            self.assertTrue(snap["vision"]["person_detected"])
            self.assertEqual(snap["vision"]["person_count"], 1)
            self.assertAlmostEqual(snap["vision"]["confidence"], 0.8842, places=4)
            self.assertEqual(snap["vision"]["events_synced"], 1)

            vision_rows = [row for tbl, row in m.pending if tbl == "vision_snapshots"]
            alert_rows = [row for tbl, row in m.pending if tbl == "safety_alerts" and row.get("source") == "VISION"]
            self.assertEqual(len(vision_rows), 1)
            self.assertTrue(vision_rows[0]["person_detected"])
            self.assertEqual(vision_rows[0]["confidence"], 0.8842)
            self.assertEqual(vision_rows[0]["image_data"], sample_jpg)
            self.assertEqual(vision_rows[0]["image_size_bytes"], len(sample_jpg))
            self.assertEqual(vision_rows[0]["fps"], 22)
            self.assertEqual(len(alert_rows), 1)

            # Re-running immediately within sync interval does not spam duplicate vision_snapshots rows
            m._db_wake.clear()
            m._apply_vision_detection(res_detected, sample_jpg, now_t=now_t + 0.5)
            vision_rows = [row for tbl, row in m.pending if tbl == "vision_snapshots"]
            self.assertEqual(len(vision_rows), 1)

            # Running after PERSON_SYNC_INTERVAL_S enqueues the next detected frame and wakes DB writer
            m._apply_vision_detection(res_detected, sample_jpg, now_t=now_t + m.PERSON_SYNC_INTERVAL_S + 0.1)
            vision_rows = [row for tbl, row in m.pending if tbl == "vision_snapshots"]
            self.assertEqual(len(vision_rows), 2)
            self.assertTrue(m._db_wake.is_set())

            # Transition back to no-person logs lightweight clear row without image bytes
            res_clear = {
                "ok": True,
                "model_loaded": True,
                "error": None,
                "person_detected": False,
                "person_count": 0,
                "confidence": 0.0,
                "detections": [],
                "inference_ms": 13.0,
            }
            m._apply_vision_detection(res_clear, sample_jpg, now_t=now_t + m.PERSON_SYNC_INTERVAL_S + 0.4)
            self.assertFalse(m.telemetry()["person_detected"])
            vision_rows = [row for tbl, row in m.pending if tbl == "vision_snapshots"]
            self.assertEqual(len(vision_rows), 3)
            self.assertFalse(vision_rows[-1]["person_detected"])
            self.assertIsNone(vision_rows[-1]["image_data"])

        try:
            asyncio.run(_check())
        finally:
            m._db_wake = orig_wake
            m._db_wake_loop = orig_wake_loop
            m.devs["cam"].update(orig_cam)
            m.devs["main"].update(orig_main)

    def test_vision_endpoints_and_voice_status_topic(self):
        parsed = parse_intent("is there a person in front of the camera")
        self.assertEqual(parsed.action, "status")
        self.assertEqual(parsed.topic, "vision")

        orig_state = dict(m.state)
        try:
            m.state["jpg"] = _make_sample_jpeg(160, 120)
            m._apply_vision_detection(
                {
                    "ok": True,
                    "model_loaded": True,
                    "error": None,
                    "person_detected": True,
                    "person_count": 2,
                    "confidence": 0.83,
                    "detections": [],
                    "inference_ms": 15.0,
                },
                m.state["jpg"],
            )
            vs = m.build_voice_status("vision")
            self.assertTrue(vs["ok"])
            self.assertIn("2 people", vs["spoken_reply"].lower())

            m.app.dependency_overrides[m.require_auth] = lambda: {"user_uid": "test", "email": "test@example.com"}
            client = TestClient(m.app)
            try:
                r1 = client.get("/api/vision/status")
                self.assertEqual(r1.status_code, 200)
                self.assertTrue(r1.json()["person_detected"])

                r2 = client.get("/api/vision/snapshots")
                self.assertEqual(r2.status_code, 200)
                body = r2.json()
                self.assertGreaterEqual(len(body["snapshots"]), 1)
                self.assertTrue(body["snapshots"][0]["person_detected"])
            finally:
                m.app.dependency_overrides.pop(m.require_auth, None)
        finally:
            m.state.update(orig_state)


if __name__ == "__main__":
    unittest.main()
