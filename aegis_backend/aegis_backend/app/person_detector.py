"""Lightweight CPU YOLOv8n-pose ONNX person detector using PyAV, NumPy, and ONNX Runtime."""

from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path
from typing import Any

try:
    import av
except ImportError:  # pragma: no cover - optional in stripped environments
    av = None  # type: ignore[assignment]

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

try:
    import onnxruntime as ort
except ImportError:  # pragma: no cover
    ort = None  # type: ignore[assignment]


DEFAULT_MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "yolov8n-pose.onnx"
DEFAULT_INPUT_SIZE = 320
COCO_KEYPOINT_EDGES = (
    (0, 1), (0, 2), (1, 3), (2, 4),
    (5, 6), (5, 7), (7, 9), (6, 8), (8, 10),
    (5, 11), (6, 12), (11, 12),
    (11, 13), (13, 15), (12, 14), (14, 16),
)


def _nms_boxes(boxes: "np.ndarray", scores: "np.ndarray", iou_thresh: float) -> list[int]:
    """Run greedy NMS on [N, 4] (x1, y1, x2, y2) boxes sorted by score descending."""
    if len(scores) == 0:
        return []
    order = scores.argsort()[::-1]
    areas = np.maximum(0.0, boxes[:, 2] - boxes[:, 0]) * np.maximum(0.0, boxes[:, 3] - boxes[:, 1])
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 1e-9, inter / union, 0.0)
        order = rest[iou <= iou_thresh]
    return keep


def preprocess_frame_bytes(
    frame_bytes: bytes, input_size: int = DEFAULT_INPUT_SIZE
) -> tuple["np.ndarray", tuple[int, int, int, int]]:
    """Decode encoded JPEG/PNG/BMP frame bytes and letterbox to [1, 3, S, S] float32 RGB."""
    if av is None or np is None:
        raise RuntimeError("PyAV and NumPy are required for frame decoding")
    if not frame_bytes:
        raise ValueError("Empty frame bytes")

    with av.open(io.BytesIO(frame_bytes)) as container:
        frame = next(container.decode(video=0))
        orig_w = int(frame.width)
        orig_h = int(frame.height)
        if orig_w <= 0 or orig_h <= 0:
            raise ValueError("Invalid frame dimensions")

        scale = min(input_size / orig_w, input_size / orig_h)
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))
        pad_x = (input_size - new_w) // 2
        pad_y = (input_size - new_h) // 2

        resized = frame.reformat(width=new_w, height=new_h, format="rgb24").to_ndarray()

    canvas = np.full((input_size, input_size, 3), 114, dtype=np.uint8)
    canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = resized
    blob = np.ascontiguousarray(canvas.transpose(2, 0, 1), dtype=np.float32) * (1.0 / 255.0)
    return blob[np.newaxis, ...], (new_w, new_h, pad_x, pad_y)


def parse_yolov8_pose_output(
    raw_output: "np.ndarray",
    letterbox_meta: tuple[int, int, int, int],
    *,
    conf_thresh: float = 0.45,
    iou_thresh: float = 0.45,
    max_detections: int = 8,
) -> list[dict[str, Any]]:
    """Parse Ultralytics YOLOv8n-pose ONNX output [1, 56, N] into normalized person boxes & keypoints."""
    if np is None or raw_output is None:
        return []

    arr = np.asarray(raw_output, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[0]
    if arr.ndim != 2:
        return []
    # Expect (56, N) from Ultralytics export, or (N, 56) if already transposed
    if arr.shape[0] in (5, 56) and arr.shape[1] not in (5, 56):
        preds = arr.T
    elif arr.shape[1] >= 5:
        preds = arr
    else:
        return []

    if preds.shape[1] < 5:
        return []

    scores = preds[:, 4]
    mask = scores >= float(conf_thresh)
    if not np.any(mask):
        return []

    sel = preds[mask]
    sel_scores = scores[mask]
    new_w, new_h, pad_x, pad_y = letterbox_meta
    inv_w = 1.0 / max(1, new_w)
    inv_h = 1.0 / max(1, new_h)

    cx, cy, bw, bh = sel[:, 0], sel[:, 1], sel[:, 2], sel[:, 3]
    x1 = np.clip((cx - bw * 0.5 - pad_x) * inv_w, 0.0, 1.0)
    y1 = np.clip((cy - bh * 0.5 - pad_y) * inv_h, 0.0, 1.0)
    x2 = np.clip((cx + bw * 0.5 - pad_x) * inv_w, 0.0, 1.0)
    y2 = np.clip((cy + bh * 0.5 - pad_y) * inv_h, 0.0, 1.0)

    valid = (x2 - x1 > 1e-3) & (y2 - y1 > 1e-3)
    if not np.any(valid):
        return []

    sel = sel[valid]
    sel_scores = sel_scores[valid]
    boxes = np.stack([x1[valid], y1[valid], x2[valid], y2[valid]], axis=1)

    keep = _nms_boxes(boxes, sel_scores, iou_thresh)[:max_detections]
    has_kpts = sel.shape[1] >= 56

    detections: list[dict[str, Any]] = []
    for idx in keep:
        b = boxes[idx]
        item: dict[str, Any] = {
            "x1": round(float(b[0]), 4),
            "y1": round(float(b[1]), 4),
            "x2": round(float(b[2]), 4),
            "y2": round(float(b[3]), 4),
            "confidence": round(float(sel_scores[idx]), 4),
        }
        if has_kpts:
            kpts_raw = sel[idx, 5:56].reshape(17, 3)
            kpts = []
            for kx, ky, kv in kpts_raw:
                nx = round(float(np.clip((kx - pad_x) * inv_w, 0.0, 1.0)), 4)
                ny = round(float(np.clip((ky - pad_y) * inv_h, 0.0, 1.0)), 4)
                kpts.append([nx, ny, round(float(kv), 3)])
            item["keypoints"] = kpts
        detections.append(item)
    return detections


class PersonDetector:
    """Thread-safe wrapper around ONNX Runtime CPU inference for YOLOv8n-pose person detection."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        conf_thresh: float | None = None,
        iou_thresh: float = 0.45,
        threads: int = 2,
    ) -> None:
        env_path = os.getenv("PERSON_MODEL_PATH", "").strip()
        self.model_path = Path(model_path or env_path or DEFAULT_MODEL_PATH)
        env_conf = os.getenv("PERSON_CONF_THRESH", "").strip()
        self.conf_thresh = float(conf_thresh if conf_thresh is not None else (env_conf or 0.45))
        self.iou_thresh = float(iou_thresh)
        self.threads = max(1, int(threads))

        self._lock = threading.Lock()
        self._session = None
        self._input_name = "images"
        self._input_size = DEFAULT_INPUT_SIZE
        self.load_error: str | None = None

    @property
    def is_loaded(self) -> bool:
        return self._session is not None

    def ensure_loaded(self) -> bool:
        """Lazily load the ONNX model on CPU if available; returns True when ready."""
        if self._session is not None:
            return True
        with self._lock:
            if self._session is not None:
                return True
            if ort is None or np is None or av is None:
                self.load_error = "Missing onnxruntime, numpy, or av dependency"
                return False
            if not self.model_path.exists():
                self.load_error = f"Model file not found: {self.model_path}"
                return False
            try:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self.threads
                opts.inter_op_num_threads = 1
                session = ort.InferenceSession(
                    str(self.model_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                inp = session.get_inputs()[0]
                self._input_name = inp.name
                if len(inp.shape) >= 4 and isinstance(inp.shape[2], int) and inp.shape[2] > 0:
                    self._input_size = int(inp.shape[2])
                self._session = session
                self.load_error = None
                return True
            except Exception as exc:  # pragma: no cover - defensive runtime guard
                self.load_error = f"{type(exc).__name__}: {exc}"
                return False

    def detect(self, frame_bytes: bytes) -> dict[str, Any]:
        """Run YOLOv8n-pose detection on one frame and return structured detection metadata."""
        if not self.ensure_loaded():
            return {
                "ok": False,
                "model_loaded": False,
                "error": self.load_error or "Model not loaded",
                "person_detected": False,
                "person_count": 0,
                "confidence": 0.0,
                "detections": [],
                "inference_ms": 0.0,
            }

        t0 = time.perf_counter()
        blob, letterbox_meta = preprocess_frame_bytes(frame_bytes, input_size=self._input_size)
        outputs = self._session.run(None, {self._input_name: blob})
        detections = parse_yolov8_pose_output(
            outputs[0],
            letterbox_meta,
            conf_thresh=self.conf_thresh,
            iou_thresh=self.iou_thresh,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        max_conf = detections[0]["confidence"] if detections else 0.0
        return {
            "ok": True,
            "model_loaded": True,
            "error": None,
            "person_detected": len(detections) > 0,
            "person_count": len(detections),
            "confidence": round(float(max_conf), 4),
            "detections": detections,
            "inference_ms": elapsed_ms,
        }
