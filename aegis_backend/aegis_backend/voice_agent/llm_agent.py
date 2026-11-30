"""Stage 3 natural language LLM agent with tool calling (Gemini Flash + optional Ollama fallback)."""

from datetime import datetime
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .client import RoverVoiceClient
from .config import VoiceConfig
from .intent_parser import classify_confirmation, is_stop_command
from .tools import (
    apply_settings as tool_apply_settings,
    drive as tool_drive,
    drive_sequence as tool_drive_sequence,
    get_status as tool_get_status,
    propose_settings as tool_propose_settings,
    query_database as tool_query_database,
    stop_car as tool_stop_car,
)

_STATIC_SYSTEM_RULES = (
    "You are Aegis (Glove Drive), a clever, playful, and lightly teasing female smart-car rover companion speaking directly to your driver. "
    "Always speak in first person ('I', 'my motors', 'in front of me') with witty, warm, teasing banter when appropriate "
    "(e.g., teasing gently if they push extreme speeds, try to bump into obstacles, or ask about empty database hours), "
    "while keeping safety facts, sensor numbers, timestamps, confirmations, and 'not responding' answers 100% accurate and clear. "
    "Your reply is spoken aloud through text-to-speech, so keep every reply natural and punchy (1 to 3 concise sentences) "
    "with NO markdown, asterisks, bullet points, emojis, or code blocks.\n"
    "Tool rules:\n"
    "1. Use `drive(dir, seconds)` for a single movement or turn (F=forward, B=backward, L=left, R=right, S=stop). Omit `seconds` if unspecified.\n"
    "2. Whenever the driver chains 2 or more movements in one command (e.g. 'move forward then right'), ALWAYS call `drive_sequence(steps=[...])` ONCE.\n"
    "3. Use `stop_car()` to stop.\n"
    "4. Use `get_status(topic)` for live sensors, camera person detection, and connected ESP boards: 'vision' (whether a person is detected on camera right now), 'distance', 'nodes' (which ESPs are online/offline right now), "
    "'speed', 'servo', 'temperature', 'humidity', 'environment', 'gas', or 'all'. NEVER guess live readings.\n"
    "5. To change motor speed (0-100%), servo angle (0-180 deg) or sweep mode, or ultrasonic safety stop distance (5-100 cm): "
    "read current values via `get_status` first if relative, then ALWAYS call `propose_setting_change(...)` — NEVER say it is already changed; "
    "playfully ask the driver to confirm (yes/confirm or no/cancel).\n"
    "6. Use `query_database(sql)` for ANY historical or database question (e.g., temperature at 10 AM, max/min/average readings, "
    "alerts history, driving sessions, vision person detections, or recorded device nodes). "
    "Postgres runs in the user's local timezone shown below! Available read-only tables & columns:\n"
    "   - telemetry_logs(id, created_at, device_id, mode, command, direction, speed_a, speed_b, control_lock, emergency_stop, front_dist_cm, temp_c, humidity_pct, gas_raw, rssi_dbm, hazard_score, person_detected, servo_angle, stop_cm)\n"
    "   - safety_alerts(id, created_at, device_id, source, severity, message, command, hazard_score, emergency_stop)\n"
    "   - device_nodes(node_id, updated_at, title, proto, ip, status, latency_ms, packet_rate, signal)\n"
    "   - vehicle_sessions(id, session_uid, device_id, started_at, ended_at, duration_s, is_active, on_reason, off_reason, telemetry_summary, updated_at)\n"
    "   - vision_snapshots(id, captured_at, device_id, fps, person_detected, confidence, hazard_score, image_url, image_size_bytes) [never select image_data]\n"
    "   For a clock-time query like 'temp at 10 AM', query around that local time window (e.g. +/- 15 minutes ordered by "
    "ABS(EXTRACT(EPOCH FROM (created_at - target))) LIMIT 1), check the returned timestamp, and if row_count is 0 or values are NULL, "
    "honestly tell the driver no record exists for that time rather than guessing. Remember you can run multiple SELECT queries if needed.\n"
    "7. Read tool JSON carefully; if ok is false or a sensor says not responding, explain honestly with a bit of teasing charm."
)


def build_system_prompt(now: datetime | None = None) -> str:
    """Build system prompt injected with live local date/time so SQL timestamps match the user's clock."""
    dt = now if now is not None else datetime.now().astimezone()
    offset = dt.strftime("%z")
    tz_label = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    clock_line = f"Current local date & time: {dt.strftime('%Y-%m-%d %H:%M:%S')} ({dt.strftime('%A')}, UTC{tz_label})."
    return f"{_STATIC_SYSTEM_RULES}\n{clock_line}"


SYSTEM_PROMPT = build_system_prompt()

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "drive",
        "description": (
            "Move or turn the rover for one single step via the deterministic backend safety validator. "
            "Enforces obstacle blocking, E-STOP, speed>0, glove priority, rate limits, and duration clamps."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "dir": {
                    "type": "STRING",
                    "enum": ["F", "B", "L", "R", "S"],
                    "description": "Direction: F=forward, B=backward/reverse, L=turn left, R=turn right, S=stop.",
                },
                "seconds": {
                    "type": "NUMBER",
                    "description": "Optional duration in seconds. Omit if user gave no duration so backend uses default.",
                },
            },
            "required": ["dir"],
        },
    },
    {
        "name": "drive_sequence",
        "description": (
            "Execute an ordered sequence of 2 to 5 movements sequentially in one go "
            "(for example moving forward then turning right)."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "steps": {
                    "type": "ARRAY",
                    "description": "Ordered movement steps to run one after another.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "dir": {
                                "type": "STRING",
                                "enum": ["F", "B", "L", "R", "S"],
                                "description": "Step direction.",
                            },
                            "seconds": {
                                "type": "NUMBER",
                                "description": "Optional duration in seconds for this step.",
                            },
                        },
                        "required": ["dir"],
                    },
                },
            },
            "required": ["steps"],
        },
    },
    {
        "name": "stop_car",
        "description": "Immediately stop all rover drive motors and cancel any running drive sequence.",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        },
    },
    {
        "name": "get_status",
        "description": (
            "Read current ultrasonic obstacle distance & safety stop threshold, live camera person detection ('vision'), connected ESP32 nodes ('nodes'), "
            "motor speed (A & B), servo angle & mode, temperature, humidity, gas ADC reading & SAFE/WARNING/DANGER level. "
            "Reports not responding when missing, null, >5s stale, or dht_ok is false."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {
                    "type": "STRING",
                    "enum": ["all", "vision", "nodes", "distance", "speed", "servo", "temperature", "humidity", "environment", "gas"],
                    "description": "Sensor/subsystem, camera person detection, or ESP nodes requested by the driver.",
                },
            },
        },
    },
    {
        "name": "query_database",
        "description": (
            "Run a read-only PostgreSQL SELECT query against telemetry_logs, safety_alerts, device_nodes, "
            "vehicle_sessions, or vision_snapshots (never image_data or auth tables). Returns up to 25 rows."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "sql": {
                    "type": "STRING",
                    "description": "Single read-only PostgreSQL SELECT or WITH ... SELECT query.",
                },
            },
            "required": ["sql"],
        },
    },
    {
        "name": "propose_setting_change",
        "description": (
            "Stage and validate changes to motor speed (0-100%), servo angle (0-180 deg) or sweep mode, "
            "or ultrasonic safety stop distance (5-100 cm). Does NOT apply yet — requires user confirmation."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "speed": {
                    "type": "NUMBER",
                    "description": "Set both motor A and B speeds (0 to 100 percent).",
                },
                "speed_a": {
                    "type": "NUMBER",
                    "description": "Optional motor A speed (0 to 100 percent).",
                },
                "speed_b": {
                    "type": "NUMBER",
                    "description": "Optional motor B speed (0 to 100 percent).",
                },
                "servo_angle": {
                    "type": "NUMBER",
                    "description": "Manual servo angle in degrees (0 to 180).",
                },
                "servo_mode": {
                    "type": "STRING",
                    "enum": ["manual", "sweep"],
                    "description": "Set 'sweep' for auto scanning or 'manual' with servo_angle.",
                },
                "stop_cm": {
                    "type": "NUMBER",
                    "description": "Ultrasonic obstacle safety stop distance in centimeters (5 to 100).",
                },
            },
        },
    },
]


class LLMError(RuntimeError):
    """Base error for LLM provider failures."""


class LLMRateLimitError(LLMError):
    """Raised on HTTP 429 / free-tier quota limits."""


class LLMUnavailableError(LLMError):
    """Raised when provider key/model is missing or network endpoint cannot be reached."""


def _clean_for_speech(text: str) -> str:
    """Strip light markdown artifacts so TTS speaks cleanly."""
    cleaned = re.sub(r"[*_`#]+", "", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _execute_tool(name: str, args: dict[str, Any], client: RoverVoiceClient) -> dict[str, Any]:
    """Execute one rover tool safely through the deterministic backend endpoints."""
    if name == "stop_car":
        return tool_stop_car(client=client)
    if name == "drive":
        raw_dir = str(args.get("dir") or "").strip().upper()
        raw_sec = args.get("seconds")
        seconds = float(raw_sec) if raw_sec is not None else None
        return tool_drive(raw_dir, seconds, client=client)
    if name == "drive_sequence":
        raw_steps = args.get("steps")
        steps = []
        if isinstance(raw_steps, list):
            for s in raw_steps:
                if not isinstance(s, dict):
                    continue
                sec = s.get("seconds")
                steps.append(
                    {
                        "dir": str(s.get("dir") or "").strip().upper(),
                        "seconds": float(sec) if sec is not None else None,
                    }
                )
        return tool_drive_sequence(steps, client=client)
    if name == "get_status":
        topic = str(args.get("topic") or "all").strip().lower()
        return tool_get_status(topic=topic, client=client)
    if name == "query_database":
        sql = str(args.get("sql") or "")
        return tool_query_database(sql, client=client)
    if name == "propose_setting_change":
        return tool_propose_settings(
            speed=args.get("speed"),
            speed_a=args.get("speed_a"),
            speed_b=args.get("speed_b"),
            servo_angle=args.get("servo_angle"),
            servo_mode=args.get("servo_mode"),
            stop_cm=args.get("stop_cm"),
            client=client,
        )
    return {"ok": False, "reason": "unknown_tool", "spoken_reply": f"Unknown tool {name}."}


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        detail = err_text[:240]
        try:
            err_json = json.loads(err_text)
            detail = (err_json.get("error") or {}).get("message") or err_json.get("error") or detail
        except Exception:
            pass
        if exc.code in (429, 503) or "quota" in str(detail).lower() or "rate limit" in str(detail).lower():
            raise LLMRateLimitError(f"HTTP {exc.code}: {detail}") from exc
        if exc.code in (401, 403):
            raise LLMUnavailableError(f"Auth rejected ({exc.code}): {detail}") from exc
        raise LLMError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMUnavailableError(f"{type(exc).__name__}: {exc}") from exc


class GeminiToolProvider:
    """Google AI Studio Gemini REST client supporting native function calling."""

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_s: float = 15.0,
        post_fn=None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.timeout_s = timeout_s
        self._post = post_fn or _http_post_json

    def is_configured(self) -> bool:
        return bool(self.api_key and self.model)

    def run_turn(
        self,
        user_text: str,
        history: list[dict[str, str]],
        client: RoverVoiceClient,
        max_tool_rounds: int = 4,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not self.api_key:
            raise LLMUnavailableError("GEMINI_API_KEY is not set in config/.env")
        if not self.model:
            raise LLMUnavailableError("GEMINI_MODEL is not set in config/.env")

        contents: list[dict[str, Any]] = []
        for msg in history:
            role = "model" if msg["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": msg["text"]}]})
        contents.append({"role": "user", "parts": [{"text": user_text}]})

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(self.model, safe='')}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self.api_key}
        tools_payload = [{"functionDeclarations": TOOL_DECLARATIONS}]
        sys_prompt = build_system_prompt()

        tool_results: list[dict[str, Any]] = []
        for _ in range(max_tool_rounds):
            body = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": contents,
                "tools": tools_payload,
            }
            resp = self._post(url, body, headers, self.timeout_s)
            candidates = resp.get("candidates") or []
            if not candidates:
                raise LLMError("Gemini returned no candidates")
            content = candidates[0].get("content") or {}
            parts = content.get("parts") or []

            calls = [p["functionCall"] for p in parts if isinstance(p, dict) and "functionCall" in p]
            if calls:
                # Preserve exact raw model content (including any thoughtSignature) for multi-turn tool calls
                contents.append(content)
                fn_responses = []
                for fc in calls:
                    fn_name = str(fc.get("name") or "")
                    fn_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    res = _execute_tool(fn_name, fn_args, client)
                    tool_results.append({"name": fn_name, "args": fn_args, "result": res})
                    fn_responses.append(
                        {"functionResponse": {"name": fn_name, "response": {"result": res}}}
                    )
                contents.append({"role": "user", "parts": fn_responses})
                continue

            text_bits = [
                str(p.get("text") or "")
                for p in parts
                if isinstance(p, dict) and p.get("text") and not p.get("thought")
            ]
            reply = _clean_for_speech(" ".join(text_bits))
            if reply:
                return reply, tool_results
            break

        if tool_results:
            fallback = tool_results[-1]["result"].get("spoken_reply")
            if fallback:
                return _clean_for_speech(fallback), tool_results
        raise LLMError("Gemini did not produce a spoken reply")


def _lowercase_schema_types(node: Any) -> Any:
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _lowercase_schema_types(v)
        return out
    if isinstance(node, list):
        return [_lowercase_schema_types(item) for item in node]
    return node


class OllamaToolProvider:
    """Optional local Ollama /api/chat provider with OpenAI-style tool schemas."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen2.5:3b",
        timeout_s: float = 25.0,
        post_fn=None,
    ) -> None:
        self.base_url = (base_url or "http://127.0.0.1:11434").strip().rstrip("/")
        self.model = (model or "").strip()
        self.timeout_s = timeout_s
        self._post = post_fn or _http_post_json

    @staticmethod
    def _ollama_tools() -> list[dict[str, Any]]:
        out = []
        for decl in TOOL_DECLARATIONS:
            params = _lowercase_schema_types(json.loads(json.dumps(decl["parameters"])))
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": decl["name"],
                        "description": decl["description"],
                        "parameters": params,
                    },
                }
            )
        return out

    def is_configured(self) -> bool:
        return bool(self.base_url and self.model)

    def run_turn(
        self,
        user_text: str,
        history: list[dict[str, str]],
        client: RoverVoiceClient,
        max_tool_rounds: int = 4,
    ) -> tuple[str, list[dict[str, Any]]]:
        if not self.model:
            raise LLMUnavailableError("OLLAMA_MODEL is not configured")

        messages: list[dict[str, Any]] = [{"role": "system", "content": build_system_prompt()}]
        for msg in history:
            messages.append({"role": msg["role"], "content": msg["text"]})
        messages.append({"role": "user", "content": user_text})

        url = f"{self.base_url}/api/chat"
        headers = {"Content-Type": "application/json"}
        tools_payload = self._ollama_tools()
        tool_results: list[dict[str, Any]] = []

        for _ in range(max_tool_rounds):
            body = {
                "model": self.model,
                "messages": messages,
                "tools": tools_payload,
                "stream": False,
            }
            resp = self._post(url, body, headers, self.timeout_s)
            message = resp.get("message") or {}
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                messages.append(message)
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            fn_args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            fn_args = {}
                    elif isinstance(raw_args, dict):
                        fn_args = raw_args
                    else:
                        fn_args = {}
                    res = _execute_tool(fn_name, fn_args, client)
                    tool_results.append({"name": fn_name, "args": fn_args, "result": res})
                    messages.append({"role": "tool", "name": fn_name, "content": json.dumps(res)})
                continue

            reply = _clean_for_speech(str(message.get("content") or ""))
            if reply:
                return reply, tool_results
            break

        if tool_results:
            fallback = tool_results[-1]["result"].get("spoken_reply")
            if fallback:
                return _clean_for_speech(fallback), tool_results
        raise LLMError("Ollama did not produce a spoken reply")


class NaturalLanguageAgent:
    """Stage 3 conversational rover agent: instant stop keyword bypass + Gemini/Ollama tool calling."""

    def __init__(
        self,
        cfg: VoiceConfig,
        client: RoverVoiceClient,
        *,
        gemini: GeminiToolProvider | None = None,
        ollama: OllamaToolProvider | None = None,
        max_history_turns: int = 6,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.gemini = gemini or GeminiToolProvider(api_key=cfg.gemini_api_key, model=cfg.gemini_model)
        self.ollama = ollama or OllamaToolProvider(base_url=cfg.ollama_url, model=cfg.ollama_model)
        self.max_history_turns = max_history_turns
        self.history: list[dict[str, str]] = []
        self._pending_settings: dict[str, Any] | None = None

    def clear_pending_settings(self) -> None:
        """Clear any unconfirmed staged setting change."""
        self._pending_settings = None

    def _record_turn(self, user_text: str, assistant_reply: str) -> None:
        self.history.append({"role": "user", "text": user_text})
        self.history.append({"role": "assistant", "text": assistant_reply})
        max_msgs = self.max_history_turns * 2
        if len(self.history) > max_msgs:
            self.history = self.history[-max_msgs:]

    def _finalize_tool_turn(
        self,
        user_text: str,
        reply: str,
        provider: str,
        tool_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for tr in reversed(tool_results):
            if tr.get("name") == "propose_setting_change":
                res = tr.get("result") or {}
                if res.get("ok") and res.get("needs_confirmation"):
                    changes = res.get("changes") or {}
                    payload = {k: v for k, v in changes.items() if v is not None} or dict(tr.get("args") or {})
                    self._pending_settings = {
                        "payload": payload,
                        "summary": str(res.get("summary") or ""),
                    }
                    lower_r = reply.lower()
                    if "?" not in reply and not any(tok in lower_r for tok in ("confirm", "should i", "want me", "go ahead")):
                        reply = str(res.get("spoken_reply") or reply)
                break
        self._record_turn(user_text, reply)
        return {
            "action": "llm",
            "reply": reply,
            "provider": provider,
            "tool_results": tool_results,
        }

    def respond(self, text: str) -> dict[str, Any]:
        """Process natural user speech/text and return {'action', 'reply', 'provider', 'tool_results'}."""
        user_text = (text or "").strip()
        if not user_text:
            return {"action": "empty", "reply": "I didn't catch that.", "provider": "none", "tool_results": []}

        # Safety Rule 3: Stop / halt / emergency MUST bypass ALL LLMs with zero wait.
        if is_stop_command(user_text):
            self._pending_settings = None
            res = tool_stop_car(client=self.client)
            reply = res.get("spoken_reply") or "Stopped."
            self._record_turn(user_text, reply)
            return {
                "action": "stop",
                "reply": reply,
                "provider": "keyword_bypass",
                "tool_results": [{"name": "stop_car", "args": {}, "result": res}],
            }

        # Deterministic confirmation gate before applying any staged setting changes
        if self._pending_settings is not None:
            decision = classify_confirmation(user_text)
            if decision == "confirm":
                pending = self._pending_settings
                self._pending_settings = None
                res = tool_apply_settings(pending["payload"], client=self.client)
                reply = res.get("spoken_reply") or "Done, I updated those settings."
                self._record_turn(user_text, reply)
                return {
                    "action": "settings_applied",
                    "reply": reply,
                    "provider": "confirmation",
                    "tool_results": [{"name": "apply_settings", "args": pending["payload"], "result": res}],
                }
            if decision == "cancel":
                self._pending_settings = None
                reply = "Okay, I cancelled those changes and kept your current settings."
                self._record_turn(user_text, reply)
                return {
                    "action": "settings_cancelled",
                    "reply": reply,
                    "provider": "confirmation",
                    "tool_results": [],
                }
            self._pending_settings = None

        rate_limited = False
        gemini_err: str | None = None

        if self.gemini.is_configured():
            has_model_attr = hasattr(self.gemini, "model")
            orig_model = self.gemini.model if has_model_attr else self.cfg.gemini_model
            models_to_try = [orig_model]
            for extra in self.cfg.gemini_fallback_models:
                if extra and extra not in models_to_try:
                    models_to_try.append(extra)

            try:
                for candidate_model in models_to_try:
                    if has_model_attr:
                        self.gemini.model = candidate_model
                    label = f"gemini:{candidate_model}" if candidate_model else "gemini"
                    try:
                        reply, tool_results = self.gemini.run_turn(user_text, self.history, self.client)
                        return self._finalize_tool_turn(user_text, reply, label, tool_results)
                    except LLMRateLimitError as exc:
                        rate_limited = True
                        gemini_err = f"{candidate_model or 'gemini'}: {exc}"
                        print(f"[LLM] {gemini_err}")
                    except LLMError as exc:
                        gemini_err = f"{candidate_model or 'gemini'}: {exc}"
                        print(f"[LLM] {gemini_err}")
            finally:
                if has_model_attr:
                    self.gemini.model = orig_model

        if self.cfg.ollama_enabled and self.ollama.is_configured():
            try:
                reply, tool_results = self.ollama.run_turn(user_text, self.history, self.client)
                return self._finalize_tool_turn(user_text, reply, "ollama", tool_results)
            except LLMError as exc:
                if rate_limited:
                    return {
                        "action": "rate_limit",
                        "reply": "Sorry, I hit my free AI rate limit right now, and local Ollama isn't responding. Please try again in a few seconds.",
                        "provider": "error",
                        "tool_results": [],
                    }
                return {
                    "action": "error",
                    "reply": f"Sorry, I couldn't reach Gemini or local Ollama right now.",
                    "provider": "error",
                    "detail": f"gemini={gemini_err}; ollama={exc}",
                    "tool_results": [],
                }

        if rate_limited:
            return {
                "action": "rate_limit",
                "reply": "Sorry, I hit my free AI rate limit right now. Please wait a few seconds and try again.",
                "provider": "rate_limit",
                "tool_results": [],
            }

        if not self.gemini.is_configured():
            if not self.cfg.gemini_api_key:
                msg = "My Gemini API key isn't set yet. Please add GEMINI_API_KEY and GEMINI_MODEL in config dot env, or enable local Ollama."
            else:
                msg = "Please copy the exact Flash model ID from Google AI Studio into GEMINI_MODEL in config dot env."
            return {"action": "unconfigured", "reply": msg, "provider": "none", "tool_results": []}

        return {
            "action": "error",
            "reply": "Sorry, I had trouble reaching my Gemini brain just now. Say stop anytime if you need me to halt.",
            "provider": "error",
            "detail": gemini_err,
            "tool_results": [],
        }
