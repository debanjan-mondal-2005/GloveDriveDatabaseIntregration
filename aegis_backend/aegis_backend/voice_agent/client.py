"""HTTP client for communicating voice drive and status requests to the FastAPI backend."""

import json
import urllib.error
import urllib.parse
import urllib.request


class RoverVoiceClient:
    """Calls backend /api/voice/* endpoints with shared local token."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        voice_secret: str = "",
        drive_timeout_s: float = 3.0,
        stop_timeout_s: float = 1.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.voice_secret = voice_secret
        self.drive_timeout_s = drive_timeout_s
        self.stop_timeout_s = stop_timeout_s

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict | None,
        timeout_s: float,
    ) -> dict:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if self.voice_secret:
            headers["X-Voice-Token"] = self.voice_secret
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = f"HTTP {exc.code}"
            try:
                err_obj = json.loads(exc.read().decode("utf-8", errors="replace"))
                detail = err_obj.get("detail") or detail
            except Exception:
                pass
            if exc.code in (401, 403):
                return {
                    "ok": False,
                    "reason": "auth_rejected",
                    "spoken_reply": "My voice token was rejected by the control server.",
                    "detail": detail,
                }
            return {
                "ok": False,
                "reason": "server_error",
                "spoken_reply": "The control server returned an error.",
                "detail": detail,
            }
        except (urllib.error.URLError, TimeoutError, OSError):
            return {
                "ok": False,
                "reason": "backend_unreachable",
                "spoken_reply": "I can't reach my control server right now.",
            }

    def drive(self, dir_code: str, seconds: float | None) -> dict:
        return self._request_json(
            "POST",
            "/api/voice/drive",
            {"dir": dir_code, "seconds": seconds},
            timeout_s=self.drive_timeout_s,
        )

    def drive_sequence(self, steps: list[dict]) -> dict:
        return self._request_json(
            "POST",
            "/api/voice/drive_sequence",
            {"steps": steps},
            timeout_s=self.drive_timeout_s,
        )

    def stop(self) -> dict:
        return self._request_json(
            "POST",
            "/api/voice/stop",
            {},
            timeout_s=self.stop_timeout_s,
        )

    def get_status(self, topic: str = "all") -> dict:
        query = urllib.parse.urlencode({"topic": topic or "all"})
        return self._request_json(
            "GET",
            f"/api/voice/status?{query}",
            None,
            timeout_s=self.drive_timeout_s,
        )

    def propose_settings(
        self,
        *,
        speed: int | float | None = None,
        speed_a: int | float | None = None,
        speed_b: int | float | None = None,
        servo_angle: int | float | None = None,
        servo_mode: str | None = None,
        stop_cm: int | float | None = None,
    ) -> dict:
        payload = {"confirmed": False}
        for key, val in (
            ("speed", speed),
            ("speed_a", speed_a),
            ("speed_b", speed_b),
            ("servo_angle", servo_angle),
            ("servo_mode", servo_mode),
            ("stop_cm", stop_cm),
        ):
            if val is not None:
                payload[key] = val
        return self._request_json(
            "POST",
            "/api/voice/settings",
            payload,
            timeout_s=self.drive_timeout_s,
        )

    def apply_settings(self, payload: dict) -> dict:
        req_payload = {k: v for k, v in (payload or {}).items() if v is not None}
        req_payload["confirmed"] = True
        return self._request_json(
            "POST",
            "/api/voice/settings",
            req_payload,
            timeout_s=self.drive_timeout_s,
        )

    def query_database(self, sql: str) -> dict:
        return self._request_json(
            "POST",
            "/api/voice/db/query",
            {"sql": sql},
            timeout_s=max(self.drive_timeout_s, 5.0),
        )
