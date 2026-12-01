"""Aegis Rover Command - FastAPI backend.
ESPs  -> ws://<laptop>:8000/ws/<main|glove|cam>      (same JSON protocol as before)
Browser-> http://localhost:8000  (dashboard)  +  ws://localhost:8000/ws/dashboard
Data   -> Supabase tables telemetry_logs, safety_alerts, device_nodes, vision_snapshots (batched, retried)."""
import asyncio, base64, contextlib, hashlib, hmac, html, json, math, os, re, secrets, sqlite3, struct, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid, zlib
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .person_detector import PersonDetector

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / "config" / ".env", override=True)
E = os.getenv
START_TIME = time.time()
DB_URL = E("DATABASE_URL", "")
UNIT = E("UNIT_ID", "GLOVEDRIVE-ESP32-01")
CAMERA_STREAM_URL = E("CAMERA_STREAM_URL", "")
CAM_RGB565_ENDIAN = E("CAM_RGB565_ENDIAN", "auto").strip().lower()
GOOGLE_CLIENT_ID = E("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_GEOLOCATION_API_KEY = (
    E("GOOGLE_GEOLOCATION_API_KEY", "").strip()
    or E("VITE_GOOGLE_MAPS_API_KEY", "").strip()
)
LOCATION_STALE_S = float(E("LOCATION_STALE_S", 90))
LOCATION_MIN_INTERVAL_S = float(E("LOCATION_MIN_INTERVAL_S", 12))
RESEND_API_KEY = E("RESEND_API_KEY", "").strip()
EMAIL_FROM = E("EMAIL_FROM", "").strip()
AUTH_SESSION_TTL_S = int(E("AUTH_SESSION_TTL_S", 7 * 24 * 3600))
OTP_TTL_S = 600
OTP_RESEND_COOLDOWN_S = 30
AUTH_COOKIE_NAME = "aegis_session"
GAS_WARN, GAS_DANGER = int(E("GAS_WARN_RAW", 1500)), int(E("GAS_DANGER_RAW", 2500))
RSSI_MIN, SILENT_S = int(E("RSSI_MIN_DBM", -80)), float(E("SILENT_AFTER_S", 3))
LOG_S, CAM_S = float(E("DB_LOG_INTERVAL_S", 1)), float(E("CAM_POLL_INTERVAL_S", 1))
COOLDOWN_S = float(E("ALERT_COOLDOWN_S", 30))
DEFAULT_DRIVE_S = float(E("DEFAULT_DRIVE_S", 2))
MAX_DRIVE_FWD_S = float(E("MAX_DRIVE_S", E("MAX_DRIVE_FWD_S", 10)))
MAX_DRIVE_REV_S = min(float(E("MAX_DRIVE_REV_S", 3)), MAX_DRIVE_FWD_S)
MAX_DRIVE_TURN_S = min(float(E("MAX_DRIVE_TURN_S", 3)), MAX_DRIVE_FWD_S)
VOICE_RATE_LIMIT_S = float(E("VOICE_RATE_LIMIT_S", 1.5))
VOICE_STATUS_STALE_S = float(E("VOICE_STATUS_STALE_S", 5.0))
VOICE_MAX_SEQ_STEPS = 5
VOICE_SEQ_STEP_GAP_S = float(E("VOICE_SEQ_STEP_GAP_S", 0.2))
VOICE_GAS_WARN_RAW = 1500
VOICE_GAS_DANGER_RAW = 2500
VOICE_SECRET = E("VOICE_SECRET", "").strip()
PERSON_CONF_THRESH = float(E("PERSON_CONF_THRESH", 0.45))
PERSON_DETECT_INTERVAL_S = float(E("PERSON_DETECT_INTERVAL_S", 0.12))
PERSON_SYNC_INTERVAL_S = float(E("PERSON_SYNC_INTERVAL_S", 2.0))
VISION_IDLE_LOG_INTERVAL_S = float(E("VISION_IDLE_LOG_INTERVAL_S", 10.0))
VISION_STALE_S = float(E("VISION_STALE_S", 3.0))
NODES = {"glove": ("ESP32 Glove", "ESP-NOW + WS"), "main": ("ESP32 Car", "WebSocket"),
         "cam": ("ESP32-CAM Vision", "HTTP + WS")}
DIRS = {"F": "FORWARD", "B": "REVERSE", "L": "STEER_L", "R": "STEER_R", "S": "IDLE"}
TABLES = {"telemetry_logs", "safety_alerts", "vision_snapshots"}

devs = {k: dict(ws=None, ip=None, last=0.0, data_t=0.0, seq=None, lost=0, rssi=None, rtt=None, data={},
                arr=deque(maxlen=200), conns=0, pings={}, n=0) for k in NODES}
hist = deque(maxlen=600)          # in-memory points for the analytics charts
alerts = deque(maxlen=60)
pending = deque(maxlen=20000)     # (table, row) waiting for Supabase
db = {"pool": None, "ok": False, "records": 0, "schema_ready": False}
cool, state = {}, {"estop": False, "prev": (60, 60), "jpg": None, "jpg_t": 0, "cam_t": 0, "alert_seq": 0}
vision_state = {
    "person_detected": False,
    "person_count": 0,
    "confidence": 0.0,
    "detections": [],
    "updated_at": 0.0,
    "inference_ms": 0.0,
    "model_loaded": False,
    "model_name": "yolov8n-pose.onnx",
    "last_sync_at": 0.0,
    "last_clear_sync_at": 0.0,
    "last_db_committed_at": 0.0,
    "events_synced": 0,
    "db_synced_count": 0,
    "error": None,
}
vision_events = deque(maxlen=30)
person_detector = PersonDetector(conf_thresh=PERSON_CONF_THRESH)
_cam_waiters: set[asyncio.Event] = set()
_vision_wake: asyncio.Event | None = None
_vision_wake_loop: asyncio.AbstractEventLoop | None = None
_db_wake: asyncio.Event | None = None
_db_wake_loop: asyncio.AbstractEventLoop | None = None
voice_state = {"last_drive_t": 0.0, "drive_id": 0, "seq_id": 0, "seq_task": None}
_MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")
location_state = {
    "lat": None,
    "lng": None,
    "accuracy_m": None,
    "ap_count": 0,
    "updated_at": None,
    "last_scan_at": None,
    "last_api_t": 0.0,
    "resolving": False,
    "error": None,
}
SESSION_DB_PATH = None
session_sync_queue = deque(maxlen=500)
active_session = None
_pg_lock = None
app = FastAPI(title="Aegis Rover Command")


@app.exception_handler(HTTPException)
async def _http_exc_handler(request: Request, exc: HTTPException):
    resp = JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    if exc.status_code == 401:
        resp.delete_cookie(AUTH_COOKIE_NAME, path="/")
    return resp

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve static assets (css/, js/) from the static directory
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/css", StaticFiles(directory=str(STATIC_DIR / "css")), name="css")
app.mount("/js",  StaticFiles(directory=str(STATIC_DIR / "js")),  name="js")


def status(d):
    if d["ws"] is None: return "OFFLINE"
    return "ONLINE" if time.time() - d["last"] <= SILENT_S else "SILENT"


def rate(d):
    now = time.time()
    return round(sum(1 for t in d["arr"] if now - t <= 5) / 5, 1)


def _signal_loop_event(ev: asyncio.Event | None, ev_loop: asyncio.AbstractEventLoop | None) -> None:
    if ev is None:
        return
    try:
        cur = asyncio.get_running_loop()
    except RuntimeError:
        cur = None
    if ev_loop is not None and not ev_loop.is_closed():
        if cur is ev_loop:
            ev.set()
        else:
            with contextlib.suppress(RuntimeError):
                ev_loop.call_soon_threadsafe(ev.set)
    elif cur is not None:
        with contextlib.suppress(RuntimeError):
            ev.set()


def _wake_db_writer() -> None:
    _signal_loop_event(_db_wake, _db_wake_loop)


def _is_person_detected_now(now: float | None = None) -> bool:
    now_t = time.time() if now is None else float(now)
    upd = float(vision_state.get("updated_at") or 0.0)
    return bool(vision_state.get("person_detected") and upd > 0.0 and (now_t - upd) <= VISION_STALE_S)


def _public_vision_state(now: float | None = None) -> dict:
    now_t = time.time() if now is None else float(now)
    upd = float(vision_state.get("updated_at") or 0.0)
    fresh = upd > 0.0 and (now_t - upd) <= VISION_STALE_S
    return {
        "person_detected": bool(vision_state.get("person_detected")) if fresh else False,
        "person_count": int(vision_state.get("person_count") or 0) if fresh else 0,
        "confidence": round(float(vision_state.get("confidence") or 0.0), 4) if fresh else 0.0,
        "detections": list(vision_state.get("detections") or []) if fresh else [],
        "inference_ms": round(float(vision_state.get("inference_ms") or 0.0), 2),
        "model_loaded": bool(vision_state.get("model_loaded")),
        "model_name": str(vision_state.get("model_name") or "yolov8n-pose.onnx"),
        "updated_at": upd,
        "last_sync_at": float(vision_state.get("last_sync_at") or 0.0),
        "last_db_committed_at": float(vision_state.get("last_db_committed_at") or 0.0),
        "events_synced": int(vision_state.get("events_synced") or 0),
        "db_synced_count": int(vision_state.get("db_synced_count") or 0),
        "error": vision_state.get("error"),
    }


def alert(key, severity, source, message, command=None, hz=None, cooldown: bool = True):
    if cooldown and time.time() - cool.get(key, 0) < COOLDOWN_S: return
    if cooldown:
        cool[key] = time.time()
    state["alert_seq"] += 1
    row = dict(device_id=UNIT, source=source, severity=severity, message=message, command=command,
               hazard_score=hz, emergency_stop=state["estop"])
    now_t = time.time()
    alerts.appendleft({**row, "id": state["alert_seq"], "acked": False, "t": now_t})
    pending.append(("safety_alerts", row))
    _wake_db_writer()
    if active_session is not None:
        s_alerts = active_session["summary"].setdefault("alerts", [])
        if len(s_alerts) < 60:
            s_alerts.append({"t": now_t, "severity": severity, "source": source, "message": message})


def hazard():
    m = devs["main"]["data"]
    if not m: return 0
    gas = min(100, int(m.get("gas_raw", 0) * 100 / 4095))
    dist = m.get("distance_cm", 999)
    near = max(0, min(100, int((80 - dist) * 100 / 80))) if dist < 999 else 0
    return max(gas, near)


def telemetry():
    m, g = devs["main"]["data"], devs["glove"]["data"]
    lock = "HUB_ESTOP" if state["estop"] else ("VOICE_DRIVE" if m.get("drive_active") else "GLOVE_ESPNOW")
    return dict(device_id=UNIT, mode="LIVE", command=DIRS.get(g.get("command", "S"), "IDLE"),
                control_lock=lock,
                direction=DIRS.get(m.get("dir", "S"), "IDLE"),
                speed_a=int(m.get("speedA", 0)),          # motor-A PWM 0-100%
                speed_b=int(m.get("speedB", 0)),          # motor-B PWM 0-100%
                servo_angle=int(m.get("servo", 90) if m.get("servo") is not None else 90),
                stop_cm=int(m.get("stop_cm", 20) if m.get("stop_cm") is not None else 20),
                front_dist_cm=min(int(m.get("distance_cm", 999)), 999),
                temp_c=float(m.get("temp_c") or 0), humidity_pct=float(m.get("hum_pct") or 0),
                gas_raw=int(m.get("gas_raw", 0)), rssi_dbm=int(devs["main"]["rssi"] or 0),
                hazard_score=hazard(), person_detected=_is_person_detected_now(), emergency_stop=state["estop"])


# ---------------- persistent vehicle session tracking ----------------
def _local_tz():
    return datetime.now().astimezone().tzinfo


def _fmt_dt_local(ts: float | None) -> str:
    if ts is None:
        return "--"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_local_tz()).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_time_local(ts: float | None) -> str:
    if ts is None:
        return "--"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_local_tz()).strftime("%H:%M:%S")


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds or 0)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def _resolve_session_db_path() -> Path:
    global SESSION_DB_PATH
    if SESSION_DB_PATH is not None:
        return SESSION_DB_PATH
    for p in (
        Path.home() / ".aegis_rover" / "sessions.db",
        Path(tempfile.gettempdir()) / "aegis_rover_sessions.db",
    ):
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8"):
                pass
            SESSION_DB_PATH = p
            return p
        except OSError:
            continue
    SESSION_DB_PATH = Path(tempfile.gettempdir()) / "aegis_rover_sessions.db"
    return SESSION_DB_PATH


@contextlib.contextmanager
def _sqlite_conn():
    db_file = _resolve_session_db_path()
    conn = sqlite3.connect(str(db_file), timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _init_sqlite():
    try:
        with _sqlite_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vehicle_sessions (
                    session_uid TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    duration_s REAL NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    on_reason TEXT,
                    off_reason TEXT,
                    telemetry_summary TEXT NOT NULL DEFAULT '{}',
                    telemetry_samples TEXT NOT NULL DEFAULT '[]',
                    updated_at REAL NOT NULL,
                    synced INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_local_sessions_started ON vehicle_sessions (started_at DESC)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_uid TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    password_hash TEXT,
                    auth_provider TEXT NOT NULL DEFAULT 'email',
                    google_sub TEXT UNIQUE,
                    avatar_url TEXT,
                    email_verified INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "is_active" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS email_otps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    otp_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    consumed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_uid TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                )
            """)
            # Finalize any active sessions left open from an unclean shutdown
            now = time.time()
            conn.execute("""
                UPDATE vehicle_sessions
                SET is_active = 0,
                    ended_at = COALESCE(ended_at, updated_at, started_at),
                    duration_s = MAX(0, COALESCE(ended_at, updated_at, started_at) - started_at),
                    off_reason = COALESCE(off_reason, 'Server Restarted'),
                    updated_at = ?,
                    synced = 0
                WHERE is_active = 1
            """, (now,))
            conn.commit()
    except Exception as e:
        print("[session-sqlite-init]", type(e).__name__, e)


# ---------------- authentication, OTP & session management ----------------
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 210_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def _verify_password(password: str, stored: str | None) -> bool:
    if not stored or "$" not in stored:
        return False
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected_hex = parts
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 210_000)
    return hmac.compare_digest(dk.hex(), expected_hex)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hash_otp(email: str, otp: str) -> str:
    return hashlib.sha256(f"{_norm_email(email)}:{otp.strip()}".encode("utf-8")).hexdigest()


def _public_user(u: dict) -> dict:
    return {
        "user_uid": u["user_uid"],
        "email": u["email"],
        "name": u["name"],
        "auth_provider": u.get("auth_provider", "email"),
        "avatar_url": u.get("avatar_url"),
        "email_verified": bool(u.get("email_verified")),
        "is_active": bool(u.get("is_active", True)),
    }


async def _get_pg_pool():
    """Return initialized asyncpg pool (creating + migrating schema on demand if DB_URL is set)."""
    global _pg_lock
    if not DB_URL:
        return None
    if db["pool"] is not None and db["schema_ready"]:
        return db["pool"]
    if _pg_lock is None:
        _pg_lock = asyncio.Lock()
    async with _pg_lock:
        if db["pool"] is None:
            db["pool"] = await asyncpg.create_pool(
                DB_URL, ssl="require", min_size=1, max_size=3, statement_cache_size=0
            )
        if not db["schema_ready"]:
            async with db["pool"].acquire() as c:
                await _ensure_db_schema(c)
        return db["pool"]


def _purge_local_user(user_uid: str | None = None, email: str | None = None, token_hash: str | None = None):
    try:
        with _sqlite_conn() as conn:
            if token_hash:
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
            if user_uid:
                conn.execute("DELETE FROM auth_sessions WHERE user_uid = ?", (user_uid,))
                conn.execute("DELETE FROM users WHERE user_uid = ?", (user_uid,))
            if email:
                em = _norm_email(email)
                rows = conn.execute("SELECT user_uid FROM users WHERE email = ?", (em,)).fetchall()
                for r in rows:
                    conn.execute("DELETE FROM auth_sessions WHERE user_uid = ?", (r["user_uid"],))
                conn.execute("DELETE FROM users WHERE email = ?", (em,))
            conn.commit()
    except Exception:
        pass


def _pg_row_to_user(row) -> dict:
    return {
        "user_uid": row["user_uid"],
        "email": row["email"],
        "name": row["name"],
        "password_hash": row["password_hash"],
        "auth_provider": row["auth_provider"],
        "google_sub": row["google_sub"],
        "avatar_url": row["avatar_url"],
        "email_verified": bool(row["email_verified"]),
        "is_active": bool(row["is_active"]) if "is_active" in row else True,
        "created_at": row["created_at"].timestamp() if isinstance(row["created_at"], datetime) else time.time(),
        "updated_at": row["updated_at"].timestamp() if isinstance(row["updated_at"], datetime) else time.time(),
    }


async def _auth_get_user(email: str | None = None, user_uid: str | None = None, google_sub: str | None = None) -> dict | None:
    em = _norm_email(email) if email else None
    # When Supabase is configured, ALWAYS verify user directly in Supabase (never trust stale SQLite)
    if DB_URL:
        try:
            pool = await _get_pg_pool()
            async with pool.acquire() as c:
                row = None
                if user_uid:
                    row = await c.fetchrow("SELECT * FROM public.users WHERE user_uid = $1", user_uid)
                elif google_sub:
                    row = await c.fetchrow("SELECT * FROM public.users WHERE google_sub = $1", google_sub)
                elif em:
                    row = await c.fetchrow("SELECT * FROM public.users WHERE email = $1", em)
                if not row:
                    _purge_local_user(user_uid=user_uid, email=em)
                    return None
                u = _pg_row_to_user(row)
                if not u.get("is_active", True):
                    _purge_local_user(user_uid=u["user_uid"], email=u["email"])
                    return None
                await _auth_save_user(u, sync_pg=False)
                return u
        except Exception as e:
            print("[auth-pg-read]", type(e).__name__, e)
            # Fail closed when Supabase cannot verify
            raise HTTPException(503, "Authentication database unavailable")

    try:
        with _sqlite_conn() as conn:
            row = None
            if user_uid:
                row = conn.execute("SELECT * FROM users WHERE user_uid = ?", (user_uid,)).fetchone()
            elif google_sub:
                row = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
            elif em:
                row = conn.execute("SELECT * FROM users WHERE email = ?", (em,)).fetchone()
            if row:
                u = dict(row)
                if not u.get("is_active", 1):
                    return None
                return u
    except Exception:
        pass
    return None


async def _auth_save_user(u: dict, sync_pg: bool = True):
    now = time.time()
    u.setdefault("created_at", now)
    u.setdefault("is_active", True)
    u["updated_at"] = now
    if sync_pg and DB_URL:
        pool = await _get_pg_pool()
        async with pool.acquire() as c:
            await c.execute("""
                INSERT INTO public.users (user_uid, email, name, password_hash, auth_provider, google_sub, avatar_url, email_verified, is_active, created_at, updated_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,NOW(),NOW())
                ON CONFLICT (user_uid) DO UPDATE SET
                    email = EXCLUDED.email,
                    name = EXCLUDED.name,
                    password_hash = COALESCE(EXCLUDED.password_hash, public.users.password_hash),
                    auth_provider = EXCLUDED.auth_provider,
                    google_sub = COALESCE(EXCLUDED.google_sub, public.users.google_sub),
                    avatar_url = COALESCE(EXCLUDED.avatar_url, public.users.avatar_url),
                    email_verified = EXCLUDED.email_verified,
                    is_active = EXCLUDED.is_active,
                    updated_at = NOW()
            """,
                u["user_uid"], _norm_email(u["email"]), u["name"], u.get("password_hash"),
                u.get("auth_provider", "email"), u.get("google_sub"), u.get("avatar_url"),
                bool(u.get("email_verified")), bool(u.get("is_active", True)),
            )
    with _sqlite_conn() as conn:
        conn.execute("""
            INSERT INTO users (user_uid, email, name, password_hash, auth_provider, google_sub, avatar_url, email_verified, is_active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_uid) DO UPDATE SET
                email = excluded.email,
                name = excluded.name,
                password_hash = COALESCE(excluded.password_hash, users.password_hash),
                auth_provider = excluded.auth_provider,
                google_sub = COALESCE(excluded.google_sub, users.google_sub),
                avatar_url = COALESCE(excluded.avatar_url, users.avatar_url),
                email_verified = excluded.email_verified,
                is_active = excluded.is_active,
                updated_at = excluded.updated_at
        """, (
            u["user_uid"], _norm_email(u["email"]), u["name"], u.get("password_hash"),
            u.get("auth_provider", "email"), u.get("google_sub"), u.get("avatar_url"),
            1 if u.get("email_verified") else 0, 1 if u.get("is_active", True) else 0,
            float(u["created_at"]), float(u["updated_at"]),
        ))
        conn.commit()


def _post_resend_email_sync(payload_dict: dict, not_configured_msg: str):
    if not RESEND_API_KEY or not EMAIL_FROM:
        raise HTTPException(500, not_configured_msg)
    payload = json.dumps(payload_dict).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "AegisRoverCommand/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 400:
                raise HTTPException(502, "Failed to send email via Resend")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            err_json = json.loads(e.read().decode("utf-8", errors="replace"))
            detail = err_json.get("message") or err_json.get("name") or ""
        except Exception:
            pass
        raise HTTPException(502, f"Resend email delivery failed ({e.code}){': ' + detail if detail else ''}")
    except Exception as e:
        raise HTTPException(502, f"Could not reach email service: {type(e).__name__}")


def _send_resend_email_sync(to_email: str, name: str, otp: str):
    safe_name = html.escape(name or "Operator")
    html_body = f"""
    <div style="font-family:Inter,Segoe UI,Arial,sans-serif;background:#060911;color:#f8fafc;padding:28px;border-radius:12px;max-width:480px;margin:auto;border:1px solid #1e293b;">
      <div style="color:#00f0ff;font-size:12px;letter-spacing:2px;font-weight:700;margin-bottom:6px;">GLOVE DRIVE // AEGIS ROVER COMMAND</div>
      <h2 style="margin:0 0 12px 0;font-size:20px;color:#ffffff;">Email Verification Code</h2>
      <p style="color:#94a3b8;font-size:14px;line-height:1.6;">Hi {safe_name},<br>Use the 6-digit verification code below to activate your telemetry dashboard account. This code expires in 10 minutes.</p>
      <div style="margin:22px 0;padding:16px;text-align:center;background:#0a0f1d;border:1px solid rgba(0,240,255,0.35);border-radius:10px;font-family:monospace;font-size:32px;letter-spacing:8px;font-weight:700;color:#00f0ff;">
        {otp}
      </div>
      <p style="color:#64748b;font-size:12px;margin:0;">If you did not request this code, you can safely ignore this email.</p>
    </div>
    """
    _post_resend_email_sync(
        {
            "from": EMAIL_FROM,
            "to": [to_email],
            "subject": f"Your Aegis Rover verification code: {otp}",
            "html": html_body,
        },
        "Email OTP service is not configured on the server",
    )


def _send_report_email_sync(to_email: str, pdf_bytes: bytes, filename: str, scoped: dict, analysis: dict):
    safe_date = html.escape(scoped.get("date") or "--")
    safe_unit = html.escape(scoped.get("device_id") or UNIT)
    safe_dur = html.escape(scoped.get("total_duration_text") or "00m 00s")
    safe_scope = html.escape(analysis.get("scope_label") or "Full Daily Report")
    safe_conclusion = html.escape(analysis.get("conclusion") or "")
    findings_html = "".join(
        f'<li style="margin-bottom:6px;color:#cbd5e1;">{html.escape(f)}</li>'
        for f in (analysis.get("findings") or [])[:5]
    )
    html_body = f"""
    <div style="font-family:Inter,Segoe UI,Arial,sans-serif;background:#060911;color:#f8fafc;padding:28px;border-radius:12px;max-width:560px;margin:auto;border:1px solid #1e293b;">
      <div style="color:#00f0ff;font-size:12px;letter-spacing:2px;font-weight:700;margin-bottom:6px;">GLOVE DRIVE // AEGIS ROVER COMMAND</div>
      <h2 style="margin:0 0 10px 0;font-size:20px;color:#ffffff;">Vehicle Telemetry &amp; Analysis Report</h2>
      <p style="color:#94a3b8;font-size:13px;line-height:1.6;margin:0 0 16px 0;">
        Attached is the requested PDF report (<strong style="color:#f8fafc;">{html.escape(filename)}</strong>) generated from recorded vehicle database sessions.
      </p>
      <div style="background:#0a0f1d;border:1px solid rgba(0,240,255,0.28);border-radius:10px;padding:14px 16px;margin-bottom:16px;font-size:13px;line-height:1.7;">
        <div><span style="color:#64748b;">Report Date:</span> <strong style="color:#00f0ff;">{safe_date}</strong></div>
        <div><span style="color:#64748b;">Report Scope:</span> <strong style="color:#f8fafc;">{safe_scope}</strong></div>
        <div><span style="color:#64748b;">Vehicle Unit:</span> <span style="color:#e2e8f0;">{safe_unit}</span></div>
        <div><span style="color:#64748b;">Cycles / Active Time:</span> <span style="color:#10b981;">{scoped.get("on_count", 0)} ON / {scoped.get("off_count", 0)} OFF &bull; {safe_dur}</span></div>
      </div>
      <div style="margin-bottom:14px;">
        <div style="font-size:12px;font-weight:700;color:#00f0ff;letter-spacing:1px;margin-bottom:8px;">KEY ANALYSIS</div>
        <ul style="margin:0;padding-left:18px;font-size:13px;line-height:1.5;">{findings_html}</ul>
      </div>
      <p style="font-size:12px;color:#94a3b8;line-height:1.5;border-top:1px solid #1e293b;padding-top:12px;margin:0;">
        <strong style="color:#e2e8f0;">Conclusion:</strong> {safe_conclusion}
      </p>
    </div>
    """
    _post_resend_email_sync(
        {
            "from": EMAIL_FROM,
            "to": [to_email],
            "subject": f"Aegis Rover Report ({safe_date}) - {safe_unit}",
            "html": html_body,
            "attachments": [
                {
                    "filename": filename,
                    "content": base64.b64encode(pdf_bytes).decode("ascii"),
                }
            ],
        },
        "Email delivery service (Resend) is not configured on the server",
    )


async def _issue_and_send_otp(email: str, name: str, enforce_cooldown: bool = True):
    em = _norm_email(email)
    now = time.time()
    with _sqlite_conn() as conn:
        if enforce_cooldown:
            last = conn.execute(
                "SELECT created_at FROM email_otps WHERE email = ? ORDER BY created_at DESC LIMIT 1",
                (em,),
            ).fetchone()
            if last and (now - float(last["created_at"])) < OTP_RESEND_COOLDOWN_S:
                wait_s = int(OTP_RESEND_COOLDOWN_S - (now - float(last["created_at"]))) + 1
                raise HTTPException(429, f"Please wait {wait_s}s before requesting a new code")

        otp = f"{secrets.randbelow(1_000_000):06d}"
        otp_h = _hash_otp(em, otp)
        exp = now + OTP_TTL_S
        # Send email BEFORE invalidating/persisting so transient failures stay clean
        await asyncio.to_thread(_send_resend_email_sync, em, name, otp)
        conn.execute("UPDATE email_otps SET consumed = 1 WHERE email = ? AND consumed = 0", (em,))
        conn.execute(
            "INSERT INTO email_otps (email, otp_hash, expires_at, attempts, consumed, created_at) VALUES (?, ?, ?, 0, 0, ?)",
            (em, otp_h, exp, now),
        )
        conn.commit()
    if DB_URL:
        try:
            pool = await _get_pg_pool()
            async with pool.acquire() as c:
                await c.execute("UPDATE public.email_otps SET consumed = TRUE WHERE email = $1 AND consumed = FALSE", em)
                await c.execute(
                    "INSERT INTO public.email_otps (email, otp_hash, expires_at, attempts, consumed, created_at) VALUES ($1,$2,$3,0,FALSE,NOW())",
                    em, otp_h, datetime.fromtimestamp(exp, tz=timezone.utc),
                )
        except Exception:
            pass


async def _verify_email_otp(email: str, otp: str) -> bool:
    em = _norm_email(email)
    code = (otp or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(400, "Enter a valid 6-digit verification code")
    now = time.time()
    otp_h = _hash_otp(em, code)
    with _sqlite_conn() as conn:
        row = conn.execute(
            "SELECT * FROM email_otps WHERE email = ? AND consumed = 0 ORDER BY created_at DESC LIMIT 1",
            (em,),
        ).fetchone()
        if not row:
            raise HTTPException(400, "No active verification code found. Please request a new code.")
        if float(row["expires_at"]) < now:
            conn.execute("UPDATE email_otps SET consumed = 1 WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(400, "Verification code expired. Please request a new code.")
        if int(row["attempts"]) >= 5:
            conn.execute("UPDATE email_otps SET consumed = 1 WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(429, "Too many invalid attempts. Please request a new verification code.")
        if not hmac.compare_digest(row["otp_hash"], otp_h):
            conn.execute("UPDATE email_otps SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
            conn.commit()
            raise HTTPException(400, "Invalid verification code")
        conn.execute("UPDATE email_otps SET consumed = 1 WHERE id = ?", (row["id"],))
        conn.commit()
    if DB_URL:
        try:
            pool = await _get_pg_pool()
            async with pool.acquire() as c:
                await c.execute("UPDATE public.email_otps SET consumed = TRUE WHERE email = $1 AND consumed = FALSE", em)
        except Exception:
            pass
    return True


async def _create_auth_session(user_uid: str) -> tuple[str, float]:
    token = secrets.token_urlsafe(32)
    t_hash = _hash_token(token)
    now = time.time()
    exp = now + AUTH_SESSION_TTL_S
    if DB_URL:
        pool = await _get_pg_pool()
        async with pool.acquire() as c:
            await c.execute(
                "INSERT INTO public.auth_sessions (token_hash, user_uid, expires_at, revoked, created_at) VALUES ($1,$2,$3,FALSE,NOW())",
                t_hash, user_uid, datetime.fromtimestamp(exp, tz=timezone.utc),
            )
    with _sqlite_conn() as conn:
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, user_uid, expires_at, revoked, created_at) VALUES (?, ?, ?, 0, ?)",
            (t_hash, user_uid, exp, now),
        )
        conn.commit()
    return token, exp


async def _validate_session_token(token: str | None) -> tuple[dict, float] | None:
    if not token:
        return None
    t_hash = _hash_token(token)
    now = time.time()

    # Authoritative check against Supabase whenever DB_URL is configured
    if DB_URL:
        try:
            pool = await _get_pg_pool()
            async with pool.acquire() as c:
                r = await c.fetchrow("""
                    SELECT s.token_hash, s.user_uid, s.expires_at, s.revoked,
                           u.email, u.name, u.password_hash, u.auth_provider, u.google_sub,
                           u.avatar_url, u.email_verified, COALESCE(u.is_active, TRUE) AS is_active,
                           u.created_at, u.updated_at
                    FROM public.auth_sessions s
                    INNER JOIN public.users u ON u.user_uid = s.user_uid
                    WHERE s.token_hash = $1
                """, t_hash)
                if not r:
                    _purge_local_user(token_hash=t_hash)
                    return None
                exp_ts = r["expires_at"].timestamp() if isinstance(r["expires_at"], datetime) else float(r["expires_at"])
                if r["revoked"] or exp_ts <= now or not r["email_verified"] or not r["is_active"]:
                    if exp_ts <= now and not r["revoked"]:
                        await c.execute("UPDATE public.auth_sessions SET revoked = TRUE WHERE token_hash = $1", t_hash)
                    _purge_local_user(token_hash=t_hash)
                    if not r["is_active"]:
                        _purge_local_user(user_uid=r["user_uid"])
                    return None
                user = _pg_row_to_user(r)
                return user, exp_ts
        except Exception as e:
            print("[auth-pg-validate]", type(e).__name__, e)
            # Fail closed: never trust local cache if Supabase cannot confirm user is still active
            return None

    # Local-only fallback when no DATABASE_URL is configured
    row = None
    with _sqlite_conn() as conn:
        r = conn.execute("SELECT * FROM auth_sessions WHERE token_hash = ?", (t_hash,)).fetchone()
        if r:
            row = dict(r)
    if not row or row.get("revoked"):
        return None
    exp = float(row["expires_at"])
    if exp <= now:
        _purge_local_user(token_hash=t_hash)
        return None
    user = await _auth_get_user(user_uid=row["user_uid"])
    if not user or not user.get("email_verified") or not user.get("is_active", 1):
        _purge_local_user(token_hash=t_hash)
        return None
    return user, exp


async def _revoke_session_token(token: str | None):
    if not token:
        return
    t_hash = _hash_token(token)
    _purge_local_user(token_hash=t_hash)
    if DB_URL:
        try:
            pool = await _get_pg_pool()
            async with pool.acquire() as c:
                await c.execute("UPDATE public.auth_sessions SET revoked = TRUE WHERE token_hash = $1", t_hash)
        except Exception:
            pass


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    cookie_tok = request.cookies.get(AUTH_COOKIE_NAME)
    if cookie_tok:
        return cookie_tok.strip()
    q_tok = request.query_params.get("token")
    if q_tok:
        return q_tok.strip()
    return None


async def require_auth(request: Request) -> dict:
    tok = _extract_token(request)
    res = await _validate_session_token(tok)
    if not res:
        raise HTTPException(401, "Authentication required or session expired")
    user, exp = res
    return {"user": user, "expires_at": exp, "token": tok}


def _verify_google_id_token_sync(credential: str) -> dict:
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(500, "Google Sign-In is not configured on the server")
    url = "https://oauth2.googleapis.com/tokeninfo?" + urllib.parse.urlencode({"id_token": credential})
    req = urllib.request.Request(url, headers={"User-Agent": "AegisRoverCommand/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            info = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise HTTPException(401, "Invalid or expired Google credential")
    except Exception as e:
        raise HTTPException(502, f"Unable to verify Google token: {type(e).__name__}")

    if info.get("aud") != GOOGLE_CLIENT_ID:
        raise HTTPException(401, "Google token audience mismatch")
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(401, "Invalid Google token issuer")
    if str(info.get("email_verified", "")).lower() != "true":
        raise HTTPException(401, "Google account email is not verified")
    try:
        if int(info.get("exp", 0)) <= int(time.time()):
            raise HTTPException(401, "Google token expired")
    except ValueError:
        raise HTTPException(401, "Malformed Google token expiry")
    if not info.get("email") or not info.get("sub"):
        raise HTTPException(401, "Incomplete Google profile claims")
    return info


def _auth_session_response(user: dict, token: str, exp: float) -> JSONResponse:
    resp = JSONResponse({
        "ok": True,
        "token": token,
        "expires_at": exp,
        "user": _public_user(user),
    })
    resp.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=AUTH_SESSION_TTL_S,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return resp


def _save_session_sqlite(sess: dict, synced: int = 0):
    try:
        with _sqlite_conn() as conn:
            conn.execute("""
                INSERT INTO vehicle_sessions (
                    session_uid, device_id, started_at, ended_at, duration_s,
                    is_active, on_reason, off_reason, telemetry_summary, telemetry_samples, updated_at, synced
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_uid) DO UPDATE SET
                    ended_at = excluded.ended_at,
                    duration_s = excluded.duration_s,
                    is_active = excluded.is_active,
                    off_reason = excluded.off_reason,
                    telemetry_summary = excluded.telemetry_summary,
                    telemetry_samples = excluded.telemetry_samples,
                    updated_at = excluded.updated_at,
                    synced = excluded.synced
            """, (
                sess["session_uid"],
                sess["device_id"],
                float(sess["started_at"]),
                float(sess["ended_at"]) if sess.get("ended_at") is not None else None,
                float(sess.get("duration_s", 0.0)),
                1 if sess.get("is_active") else 0,
                sess.get("on_reason") or "ESP32 Car Connected",
                sess.get("off_reason"),
                json.dumps(sess.get("summary") or {}),
                json.dumps(sess.get("samples") or []),
                time.time(),
                synced,
            ))
            conn.commit()
    except Exception as e:
        print("[session-sqlite]", type(e).__name__, e)


def _new_stat():
    return {"min": None, "max": None, "sum": 0.0, "count": 0, "last": None}


def _update_stat(st: dict, val):
    if val is None:
        return
    try:
        v = float(val)
    except (TypeError, ValueError):
        return
    st["min"] = v if st["min"] is None else min(st["min"], v)
    st["max"] = v if st["max"] is None else max(st["max"], v)
    st["sum"] += v
    st["count"] += 1
    st["last"] = v


def _stat_avg(st: dict, digits: int = 1):
    if not st or not st.get("count"):
        return None
    return round(st["sum"] / st["count"], digits)


def _start_session(now: float, reason: str = "ESP32 Car Connected"):
    global active_session
    if active_session is not None:
        return active_session
    uid = uuid.uuid4().hex[:12]
    active_session = {
        "session_uid": uid,
        "device_id": UNIT,
        "started_at": now,
        "ended_at": now,
        "duration_s": 0.0,
        "is_active": True,
        "on_reason": reason,
        "off_reason": None,
        "last_sample_t": 0.0,
        "last_persist_t": now,
        "prev_blocked": False,
        "prev_estop": bool(state["estop"]),
        "summary": {
            "sample_count": 0,
            "temp_c": _new_stat(),
            "humidity_pct": _new_stat(),
            "gas_raw": _new_stat(),
            "hazard_score": _new_stat(),
            "speed_a": _new_stat(),
            "speed_b": _new_stat(),
            "servo_angle": _new_stat(),
            "front_dist_cm": _new_stat(),
            "stop_cm": _new_stat(),
            "rssi_dbm": _new_stat(),
            "directions": {},
            "commands": {},
            "servo_modes": {},
            "gas_states": {},
            "blocked_events": 0,
            "estop_events": 1 if state["estop"] else 0,
            "glove_link_hits": 0,
            "alerts": [],
        },
        "samples": [],
    }
    _save_session_sqlite(active_session, synced=0)
    session_sync_queue.append(uid)
    return active_session


def _make_sample(now: float) -> dict:
    tel = telemetry()
    m = devs["main"]["data"]
    return {
        "t": round(now, 1),
        "dir": tel["direction"],
        "cmd": tel["command"],
        "speed_a": tel["speed_a"],
        "speed_b": tel["speed_b"],
        "servo": tel["servo_angle"],
        "servo_mode": str(m.get("servo_mode") or "sweep"),
        "dist_cm": tel["front_dist_cm"],
        "stop_cm": tel["stop_cm"],
        "blocked": bool(m.get("blocked")),
        "temp_c": round(tel["temp_c"], 1) if tel["temp_c"] > 0 else None,
        "hum_pct": round(tel["humidity_pct"], 1) if tel["humidity_pct"] > 0 else None,
        "gas_raw": tel["gas_raw"],
        "gas_state": str(m.get("gas_state") or "Normal"),
        "rssi": tel["rssi_dbm"],
        "hazard": tel["hazard_score"],
        "estop": bool(state["estop"]),
    }


def _record_session_sample(now: float):
    global active_session
    if active_session is None:
        _start_session(now, "ESP32 Car Connected")
    s = active_session
    tel = telemetry()
    m = devs["main"]["data"]
    sm = s["summary"]

    s["ended_at"] = now
    s["duration_s"] = round(max(0.0, now - s["started_at"]), 1)
    sm["sample_count"] += 1

    if m.get("dht_ok", True) and tel["temp_c"] > 0:
        _update_stat(sm["temp_c"], tel["temp_c"])
    if m.get("dht_ok", True) and tel["humidity_pct"] > 0:
        _update_stat(sm["humidity_pct"], tel["humidity_pct"])
    _update_stat(sm["gas_raw"], tel["gas_raw"])
    _update_stat(sm["hazard_score"], tel["hazard_score"])
    _update_stat(sm["speed_a"], tel["speed_a"])
    _update_stat(sm["speed_b"], tel["speed_b"])
    if m.get("servo") is not None:
        _update_stat(sm["servo_angle"], m.get("servo"))
    if tel["front_dist_cm"] < 999:
        _update_stat(sm["front_dist_cm"], tel["front_dist_cm"])
    if m.get("stop_cm") is not None:
        _update_stat(sm["stop_cm"], m.get("stop_cm"))
    if devs["main"]["rssi"] is not None:
        _update_stat(sm["rssi_dbm"], devs["main"]["rssi"])

    d_lbl = tel["direction"]
    c_lbl = tel["command"]
    sm["directions"][d_lbl] = sm["directions"].get(d_lbl, 0) + 1
    sm["commands"][c_lbl] = sm["commands"].get(c_lbl, 0) + 1
    s_mode = str(m.get("servo_mode") or "sweep")
    sm["servo_modes"][s_mode] = sm["servo_modes"].get(s_mode, 0) + 1
    g_state = str(m.get("gas_state") or "Normal")
    sm["gas_states"][g_state] = sm["gas_states"].get(g_state, 0) + 1

    if m.get("glove_link"):
        sm["glove_link_hits"] += 1
    is_blk = bool(m.get("blocked"))
    if is_blk and not s["prev_blocked"]:
        sm["blocked_events"] += 1
    s["prev_blocked"] = is_blk

    is_est = bool(state["estop"])
    if is_est and not s["prev_estop"]:
        sm["estop_events"] += 1
    s["prev_estop"] = is_est

    # Capture timeline sample once per >= 1.0s (bounded to 400 points via downsampling)
    if now - s["last_sample_t"] >= 1.0:
        s["last_sample_t"] = now
        s["samples"].append(_make_sample(now))
        if len(s["samples"]) > 400:
            s["samples"] = s["samples"][::2]

    if now - s["last_persist_t"] >= 5.0:
        s["last_persist_t"] = now
        _save_session_sqlite(s, synced=0)
        if s["session_uid"] not in session_sync_queue:
            session_sync_queue.append(s["session_uid"])


def _end_session(now: float, reason: str = "ESP32 Car Disconnected"):
    global active_session
    if active_session is None:
        return None
    s = active_session
    # Capture closing sample without double-counting summary stats
    if devs["main"]["data"] and (not s["samples"] or s["last_sample_t"] < devs["main"]["last"]):
        s["samples"].append(_make_sample(now))
    active_session = None
    s["ended_at"] = max(now, s["started_at"])
    s["duration_s"] = round(max(0.0, s["ended_at"] - s["started_at"]), 1)
    s["is_active"] = False
    s["off_reason"] = reason
    _save_session_sqlite(s, synced=0)
    if s["session_uid"] not in session_sync_queue:
        session_sync_queue.append(s["session_uid"])
    return s


def _normalize_wifi_aps(raw_aps: list) -> list[dict]:
    """Validate, deduplicate, and sort Wi-Fi AP scan entries strongest-first."""
    by_mac: dict[str, dict] = {}
    for item in raw_aps:
        if not isinstance(item, dict):
            continue
        mac = str(item.get("bssid") or item.get("macAddress") or "").strip().lower()
        if not _MAC_RE.match(mac) or mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
            continue
        try:
            rssi = int(item.get("rssi") if item.get("rssi") is not None else item.get("signalStrength"))
        except (TypeError, ValueError):
            continue
        if rssi > 0 or rssi < -120:
            continue
        entry = {"macAddress": mac, "signalStrength": rssi}
        ch = item.get("ch") if item.get("ch") is not None else item.get("channel")
        try:
            ch_i = int(ch)
            if 1 <= ch_i <= 165:
                entry["channel"] = ch_i
        except (TypeError, ValueError):
            pass
        prev = by_mac.get(mac)
        if prev is None or rssi > prev["signalStrength"]:
            by_mac[mac] = entry
    ordered = sorted(by_mac.values(), key=lambda x: x["signalStrength"], reverse=True)
    return ordered[:15]


def _sanitize_geo_err(msg: str) -> str:
    return re.sub(r"(key=)[^&\s]+", r"\1***", str(msg or "Geolocation lookup failed"))[:160]


def _google_geolocate_sync(wifi_aps: list[dict]) -> dict:
    if not GOOGLE_GEOLOCATION_API_KEY:
        raise RuntimeError("Google Geolocation API key not configured on backend")
    url = "https://www.googleapis.com/geolocation/v1/geolocate?" + urllib.parse.urlencode(
        {"key": GOOGLE_GEOLOCATION_API_KEY}
    )
    body = json.dumps({"considerIp": False, "wifiAccessPoints": wifi_aps}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code}"
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            err_msg = (err_body.get("error") or {}).get("message")
            if err_msg:
                detail = f"HTTP {e.code}: {err_msg}"
        except Exception:
            pass
        raise RuntimeError(_sanitize_geo_err(detail))
    except Exception as e:
        raise RuntimeError(_sanitize_geo_err(f"Geolocation request error ({type(e).__name__})"))

    loc = data.get("location") or {}
    lat = loc.get("lat")
    lng = loc.get("lng")
    acc = data.get("accuracy")
    if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
        raise RuntimeError("Invalid coordinates returned by Google Geolocation API")
    if not (-90 <= float(lat) <= 90 and -180 <= float(lng) <= 180):
        raise RuntimeError("Out-of-range coordinates returned by Google Geolocation API")
    acc_val = float(acc) if isinstance(acc, (int, float)) and float(acc) > 0 else 100.0
    return {"lat": float(lat), "lng": float(lng), "accuracy": acc_val}


async def _resolve_wifi_location(raw_aps: list):
    now = time.time()
    location_state["last_scan_at"] = now
    aps = _normalize_wifi_aps(raw_aps)
    if len(aps) < 2:
        location_state["error"] = "Need at least 2 nearby Wi-Fi networks to estimate location"
        return
    if not GOOGLE_GEOLOCATION_API_KEY:
        location_state["error"] = "Google Geolocation API key missing in server .env"
        return
    if location_state["resolving"] or (now - location_state["last_api_t"] < LOCATION_MIN_INTERVAL_S):
        return

    location_state["resolving"] = True
    location_state["last_api_t"] = now
    try:
        res = await asyncio.to_thread(_google_geolocate_sync, aps)
        location_state["lat"] = round(res["lat"], 7)
        location_state["lng"] = round(res["lng"], 7)
        location_state["accuracy_m"] = round(res["accuracy"], 1)
        location_state["ap_count"] = len(aps)
        location_state["updated_at"] = time.time()
        location_state["error"] = None
    except Exception as exc:
        location_state["error"] = _sanitize_geo_err(str(exc))
    finally:
        location_state["resolving"] = False


def _public_location() -> dict:
    now = time.time()
    upd = location_state["updated_at"]
    car_status = status(devs["main"])
    has_fix = location_state["lat"] is not None and location_state["lng"] is not None and upd is not None
    age_s = round(max(0.0, now - upd), 1) if has_fix else None
    stale = bool(has_fix and (age_s > LOCATION_STALE_S or (car_status == "OFFLINE" and age_s > 35.0)))
    acc = location_state["accuracy_m"]
    inaccurate = bool(has_fix and acc is not None and acc > 500.0)
    quality = ("high" if acc <= 120 else ("medium" if acc <= 500 else "low")) if (has_fix and acc is not None) else None
    if has_fix:
        loc_status = "stale" if stale else ("inaccurate" if inaccurate else "ok")
    else:
        loc_status = "error" if location_state["error"] else "unavailable"
    return {
        "status": loc_status,
        "source": "Wi-Fi Estimated",
        "lat": location_state["lat"],
        "lng": location_state["lng"],
        "accuracy_m": acc,
        "accuracy_quality": quality,
        "inaccurate": inaccurate,
        "stale": stale,
        "ap_count": location_state["ap_count"],
        "updated_at": upd,
        "age_s": age_s,
        "last_scan_at": location_state["last_scan_at"],
        "configured": bool(GOOGLE_GEOLOCATION_API_KEY),
        "error": location_state["error"],
    }


def on_message(name, text):
    d, now = devs[name], time.time()
    try: msg = json.loads(text)
    except ValueError: return
    d["last"] = now
    if msg.get("type") == "pong":
        t0 = d["pings"].pop(msg.get("n"), None)
        if t0: d["rtt"] = round((time.perf_counter() - t0) * 1000, 1)
        return
    if msg.get("type") == "wifi_scan" and name == "main":
        aps = msg.get("aps")
        if isinstance(aps, list):
            try:
                asyncio.get_running_loop().create_task(_resolve_wifi_location(aps))
            except RuntimeError:
                pass
        return
    s = msg.get("seq")
    if isinstance(s, int):
        if d["seq"] is not None and s > d["seq"] + 1: d["lost"] += s - d["seq"] - 1
        d["seq"] = s
    d["arr"].append(now)
    d["rssi"] = msg.get("rssi", d["rssi"])
    if isinstance(msg.get("data"), dict):
        d["data"] = msg["data"]
        d["data_t"] = now
    if name == "main":
        m = d["data"]
        if m.get("gas_state") == "DANGER": alert("gas", "CRITICAL", "GAS", f"Gas DANGER (raw {m.get('gas_raw')})", hz=hazard())
        elif m.get("gas_state") == "Warning": alert("gas", "ELEVATED", "GAS", f"Gas warning (raw {m.get('gas_raw')})", hz=hazard())
        if m.get("blocked"): alert("blocked", "ELEVATED", "SONAR", f"Obstacle at {m.get('distance_cm')} cm, forward blocked")
        hist.append(dict(t=now, gas=m.get("gas_raw"), temp=m.get("temp_c"), dist=min(m.get("distance_cm", 999), 400),
                         hum=m.get("hum_pct")))
        _record_session_sample(now)
    if d["rssi"] is not None and d["rssi"] < RSSI_MIN: alert("rssi-" + name, "ELEVATED", "LINK", f"{name} signal weak ({d['rssi']} dBm)")


@app.websocket("/ws/{name}")
async def ws_endpoint(ws: WebSocket, name: str):
    await ws.accept()
    if name == "dashboard":
        tok = ws.cookies.get(AUTH_COOKIE_NAME) or ws.query_params.get("token")
        if not await _validate_session_token(tok):
            try:
                await ws.send_text(json.dumps({"error": "Authentication required", "code": 401}))
            except Exception:
                pass
            return await ws.close(code=1008)
        return await dashboard(ws, tok)
    if name not in devs: return await ws.close()
    d = devs[name]
    old_ws = d.get("ws")
    if old_ws is not None and old_ws is not ws:
        with contextlib.suppress(Exception):
            await old_ws.close(code=1000)
    d.update(ws=ws, ip=ws.client.host if ws.client else None, last=time.time(), data_t=0.0, seq=None)
    d["conns"] += 1
    if name == "main":
        _start_session(time.time(), "ESP32 Car Connected")

    async def pinger():
        try:
            while d["ws"] is ws:
                await asyncio.sleep(2)
                if d["ws"] is not ws:
                    break
                d["n"] += 1; d["pings"][d["n"]] = time.perf_counter()
                await ws.send_text(json.dumps({"cmd": "ping", "n": d["n"]}))
        except Exception: pass
    task = asyncio.create_task(pinger())
    try:
        while d["ws"] is ws:
            msg = await ws.receive_text()
            if d["ws"] is not ws:
                break
            on_message(name, msg)
    except Exception: pass
    finally:
        task.cancel()
        if d["ws"] is ws:
            d["ws"] = None
            if name == "main":
                _end_session(time.time(), "ESP32 Car Disconnected")


async def send(name, payload):
    d = devs.get(name)
    if not d or d["ws"] is None: raise HTTPException(409, f"{name} is not connected")
    await d["ws"].send_text(json.dumps(payload))


async def run_cmd(msg):
    c = msg.get("cmd")
    if c == "servo": await send("main", {"cmd": "servo", **{k: msg[k] for k in ("angle", "mode") if k in msg}})
    elif c == "config": await send("main", {"cmd": "config", **{k: msg[k] for k in ("speedA", "speedB", "stop_cm") if k in msg}})
    elif c == "cam_res":
        res = str(msg.get("res") or "hqvga").strip().lower()
        if res not in ("hqvga", "qqvga", "qvga"):
            raise HTTPException(400, "invalid cam_res")
        await send("cam", {"cmd": "cam_res", "res": res})
    elif c == "estop":
        m = devs["main"]["data"]
        if msg.get("on", True) and not state["estop"]:
            _cancel_voice_sequence()
            state.update(estop=True, prev=(m.get("speedA", 60) or 60, m.get("speedB", 60) or 60))
            with contextlib.suppress(HTTPException):
                await send("main", {"cmd": "drive", "dir": "S", "ms": 0, "id": 0})
            await send("main", {"cmd": "config", "speedA": 0, "speedB": 0})
            alert("estop", "CRITICAL", "E-STOP", "Emergency stop engaged (motor speed set to 0)", command="ESTOP")
        elif not msg.get("on", True) and state["estop"]:
            state["estop"] = False
            await send("main", {"cmd": "config", "speedA": state["prev"][0], "speedB": state["prev"][1]})
            cool.pop("estop", None)
    else: raise HTTPException(400, "unknown command")      # the cloud can never drive the motors


def snapshot():
    return dict(t=time.time(), estop=state["estop"],
                db=dict(ok=db["ok"], queue=len(pending), records=db["records"], hist_count=len(hist)),
                tel=telemetry(),
                vision=_public_vision_state(),
                location=_public_location(),
                nodes=[dict(id=k, title=NODES[k][0], proto=NODES[k][1], ip=d["ip"], status=status(d), rate=rate(d),
                            rtt=d["rtt"], rssi=d["rssi"], lost=d["lost"], conns=d["conns"], data=d["data"])
                       for k, d in devs.items()],
                alerts=[{**a} for a in list(alerts)[:30]], cam=bool(state["jpg"]), cam_t=state.get("cam_t", 0))


async def dashboard(ws, tok: str | None = None):
    closed = {"flag": False}

    async def _reject_and_close():
        if closed["flag"]:
            return
        closed["flag"] = True
        try:
            await ws.send_text(json.dumps({"error": "Account deleted or session expired", "code": 401}))
        except Exception:
            pass
        try:
            await ws.close(code=1008)
        except Exception:
            pass

    async def sender():
        ticks = 0
        while True:
            ticks += 1
            if ticks % 8 == 0:
                if not await _validate_session_token(tok):
                    await _reject_and_close()
                    return
            await ws.send_text(json.dumps(snapshot()))
            await asyncio.sleep(0.25)

    task = asyncio.create_task(sender())
    try:
        while True:
            raw = await ws.receive_text()
            if not await _validate_session_token(tok):
                await _reject_and_close()
                break
            try:
                await run_cmd(json.loads(raw))
            except HTTPException as e:
                await ws.send_text(json.dumps({"error": e.detail}))
    except Exception:
        pass
    finally:
        task.cancel()


class Cmd(BaseModel):
    payload: dict


class SignupReq(BaseModel):
    name: str
    email: str
    password: str


class VerifyOtpReq(BaseModel):
    email: str
    otp: str


class ResendOtpReq(BaseModel):
    email: str


class LoginReq(BaseModel):
    email: str
    password: str


class GoogleAuthReq(BaseModel):
    credential: str


class SendReportReq(BaseModel):
    recipient_email: str
    date: str | None = None
    session_uid: str | None = None


@app.get("/api/auth/config")
def api_auth_config():
    return {
        "google_client_id": GOOGLE_CLIENT_ID,
        "google_enabled": bool(GOOGLE_CLIENT_ID),
        "email_otp_enabled": bool(RESEND_API_KEY and EMAIL_FROM),
        "otp_ttl_s": OTP_TTL_S,
        "session_ttl_s": AUTH_SESSION_TTL_S,
    }


@app.get("/api/auth/me")
async def api_auth_me(auth: dict = Depends(require_auth)):
    return {
        "authenticated": True,
        "user": _public_user(auth["user"]),
        "expires_at": auth["expires_at"],
    }


@app.post("/api/auth/signup")
async def api_auth_signup(req: SignupReq):
    name = (req.name or "").strip()
    em = _norm_email(req.email)
    pw = req.password or ""
    if len(name) < 2:
        raise HTTPException(400, "Please enter your full name (at least 2 characters)")
    if not _EMAIL_RE.match(em):
        raise HTTPException(400, "Please enter a valid email address")
    if len(pw) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")

    existing = await _auth_get_user(email=em)
    if existing and existing.get("email_verified"):
        raise HTTPException(409, "An account with this email already exists. Please sign in.")

    user_uid = existing["user_uid"] if existing else uuid.uuid4().hex[:16]
    user = {
        "user_uid": user_uid,
        "email": em,
        "name": name[:80],
        "password_hash": _hash_password(pw),
        "auth_provider": "email",
        "google_sub": existing.get("google_sub") if existing else None,
        "avatar_url": existing.get("avatar_url") if existing else None,
        "email_verified": False,
        "created_at": existing.get("created_at", time.time()) if existing else time.time(),
    }
    await _issue_and_send_otp(em, user["name"], enforce_cooldown=False)
    await _auth_save_user(user)
    return {
        "ok": True,
        "requires_otp": True,
        "email": em,
        "message": f"Verification code sent to {em}",
    }


@app.post("/api/auth/verify-otp")
async def api_auth_verify_otp(req: VerifyOtpReq):
    em = _norm_email(req.email)
    user = await _auth_get_user(email=em)
    if not user:
        raise HTTPException(404, "Account not found. Please sign up first.")
    await _verify_email_otp(em, req.otp)
    user["email_verified"] = True
    await _auth_save_user(user)
    token, exp = await _create_auth_session(user["user_uid"])
    return _auth_session_response(user, token, exp)


@app.post("/api/auth/resend-otp")
async def api_auth_resend_otp(req: ResendOtpReq):
    em = _norm_email(req.email)
    if not _EMAIL_RE.match(em):
        raise HTTPException(400, "Invalid email address")
    user = await _auth_get_user(email=em)
    if not user:
        raise HTTPException(404, "Account not found")
    if user.get("email_verified"):
        raise HTTPException(400, "Email is already verified. Please sign in.")
    await _issue_and_send_otp(em, user["name"], enforce_cooldown=True)
    return {"ok": True, "message": f"New verification code sent to {em}"}


@app.post("/api/auth/login")
async def api_auth_login(req: LoginReq):
    em = _norm_email(req.email)
    pw = req.password or ""
    if not _EMAIL_RE.match(em) or not pw:
        raise HTTPException(400, "Email and password are required")
    user = await _auth_get_user(email=em)
    if not user:
        raise HTTPException(401, "Invalid email or password")
    if not user.get("password_hash"):
        raise HTTPException(400, "This account uses Google Sign-In. Click Continue with Google.")
    if not _verify_password(pw, user.get("password_hash")):
        raise HTTPException(401, "Invalid email or password")
    if not user.get("email_verified"):
        try:
            await _issue_and_send_otp(em, user["name"], enforce_cooldown=True)
            msg = "Email not verified yet. A verification code has been sent to your email."
        except HTTPException as e:
            msg = e.detail if e.status_code == 429 else "Email not verified yet. Please verify with your OTP code."
        return JSONResponse(
            status_code=403,
            content={"detail": msg, "requires_otp": True, "email": em},
        )
    token, exp = await _create_auth_session(user["user_uid"])
    return _auth_session_response(user, token, exp)


@app.post("/api/auth/google")
async def api_auth_google(req: GoogleAuthReq):
    cred = (req.credential or "").strip()
    if not cred:
        raise HTTPException(400, "Missing Google credential token")
    info = await asyncio.to_thread(_verify_google_id_token_sync, cred)
    em = _norm_email(info["email"])
    sub = str(info["sub"])
    name = (info.get("name") or em.split("@")[0])[:80]
    avatar = info.get("picture")

    user = await _auth_get_user(google_sub=sub) or await _auth_get_user(email=em)
    if user:
        user["name"] = user.get("name") or name
        user["google_sub"] = sub
        user["avatar_url"] = avatar or user.get("avatar_url")
        user["email_verified"] = True
        if not user.get("password_hash"):
            user["auth_provider"] = "google"
    else:
        user = {
            "user_uid": uuid.uuid4().hex[:16],
            "email": em,
            "name": name,
            "password_hash": None,
            "auth_provider": "google",
            "google_sub": sub,
            "avatar_url": avatar,
            "email_verified": True,
            "created_at": time.time(),
        }
    await _auth_save_user(user)
    token, exp = await _create_auth_session(user["user_uid"])
    return _auth_session_response(user, token, exp)


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request):
    tok = _extract_token(request)
    await _revoke_session_token(tok)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(AUTH_COOKIE_NAME, path="/")
    return resp


@app.post("/api/command")
async def api_command(c: Cmd, _auth: dict = Depends(require_auth)):
    await run_cmd(c.payload); return {"sent": True}


class VoiceDriveReq(BaseModel):
    dir: str
    seconds: float | None = None


class VoiceDriveStepReq(BaseModel):
    dir: str
    seconds: float | None = None


class VoiceDriveSeqReq(BaseModel):
    steps: list[VoiceDriveStepReq]


class VoiceSettingsReq(BaseModel):
    speed: float | None = None
    speed_a: float | None = None
    speed_b: float | None = None
    servo_angle: float | None = None
    servo_mode: str | None = None
    stop_cm: float | None = None
    confirmed: bool = False


_VOICE_DIR_ALIASES = {
    "F": "F", "FORWARD": "F", "FWD": "F",
    "B": "B", "BACKWARD": "B", "REVERSE": "B", "BACK": "B",
    "L": "L", "LEFT": "L", "STEER_L": "L",
    "R": "R", "RIGHT": "R", "STEER_R": "R",
    "S": "S", "STOP": "S", "HALT": "S",
}
_VOICE_DIR_PHRASES = {
    "F": "moving forward",
    "B": "moving backward",
    "L": "turning left",
    "R": "turning right",
}


async def _check_voice_caller(request: Request):
    """Authorize local voice agent via X-Voice-Token, active user session, or loopback if unconfigured."""
    tok = request.headers.get("X-Voice-Token", "").strip()
    if VOICE_SECRET:
        if tok and hmac.compare_digest(tok, VOICE_SECRET):
            return
    elif request.client and request.client.host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return

    user_tok = _extract_token(request)
    if user_tok and await _validate_session_token(user_tok):
        return
    raise HTTPException(403, "Invalid or missing voice token")


def _cancel_voice_sequence() -> None:
    """Cancel any in-flight multi-step voice drive sequence immediately."""
    voice_state["seq_id"] += 1
    task = voice_state.get("seq_task")
    if task is not None and not task.done():
        task.cancel()
    voice_state["seq_task"] = None


def clamp_voice_seconds(dir_code: str, seconds: float | None) -> tuple[float, bool]:
    """Apply DEFAULT_DRIVE_S when omitted and enforce directional MAX_DRIVE_S bounds."""
    if dir_code == "S":
        return 0.0, False
    req_s = DEFAULT_DRIVE_S if seconds is None else float(seconds)
    limits = {
        "F": max(0.2, MAX_DRIVE_FWD_S),
        "B": max(0.2, MAX_DRIVE_REV_S),
        "L": max(0.2, MAX_DRIVE_TURN_S),
        "R": max(0.2, MAX_DRIVE_TURN_S),
    }
    max_s = limits[dir_code]
    clamped = round(min(req_s, max_s), 2)
    return clamped, (req_s > max_s)


def validate_voice_drive(
    dir_code: str,
    seconds: float | None = None,
    now: float | None = None,
    *,
    check_rate_limit: bool = True,
) -> dict:
    """Pure deterministic safety validator for voice drive requests."""
    d = _VOICE_DIR_ALIASES.get((dir_code or "").strip().upper(), "")
    if d not in ("F", "B", "L", "R", "S"):
        return {
            "ok": False, "reason": "invalid_dir", "dir": "", "seconds": 0.0, "clamped": False,
            "spoken_reply": "I didn't understand which direction to move.",
        }

    if d == "S":
        return {
            "ok": True, "reason": "stopped", "dir": "S", "seconds": 0.0, "clamped": False,
            "spoken_reply": "Stopped.",
        }

    if seconds is not None:
        try:
            sec_val = float(seconds)
        except (TypeError, ValueError):
            sec_val = -1.0
        if not math.isfinite(sec_val) or sec_val <= 0:
            return {
                "ok": False, "reason": "invalid_duration", "dir": d, "seconds": 0.0, "clamped": False,
                "spoken_reply": "Please give me a positive duration in seconds.",
            }

    main_node = devs["main"]
    if status(main_node) != "ONLINE":
        return {
            "ok": False, "reason": "car_offline", "dir": d, "seconds": 0.0, "clamped": False,
            "spoken_reply": "The rover isn't connected right now, so I can't drive.",
        }

    if state["estop"]:
        return {
            "ok": False, "reason": "estop", "dir": d, "seconds": 0.0, "clamped": False,
            "spoken_reply": "Emergency stop is active. Please release E-stop first.",
        }

    main_data = main_node.get("data") or {}
    glove_node = devs["glove"]
    glove_online = status(glove_node) == "ONLINE"
    glove_cmd = str((glove_node.get("data") or {}).get("command") or "S").upper()
    main_dir = str(main_data.get("dir") or "S").upper()
    if (glove_online and glove_cmd != "S") or (bool(main_data.get("glove_link")) and main_dir != "S" and not bool(main_data.get("drive_active"))):
        return {
            "ok": False, "reason": "glove_active", "dir": d, "seconds": 0.0, "clamped": False,
            "spoken_reply": "The glove controller is active right now, so hand control takes priority.",
        }

    spd_a = main_data.get("speedA")
    spd_b = main_data.get("speedB")
    if spd_a is None or spd_b is None or int(spd_a) <= 0 or int(spd_b) <= 0:
        return {
            "ok": False, "reason": "speed_zero", "dir": d, "seconds": 0.0, "clamped": False,
            "spoken_reply": "My motor speed is set to zero. Please increase motor speed first.",
        }

    if d == "F":
        dist = main_data.get("distance_cm")
        stop_cm = int(main_data.get("stop_cm") if main_data.get("stop_cm") is not None else 20)
        if dist is None:
            return {
                "ok": False, "reason": "blocked", "dir": d, "seconds": 0.0, "clamped": False,
                "spoken_reply": "I can't go forward because my front ultrasonic sensor isn't responding.",
            }
        dist_i = int(dist)
        if bool(main_data.get("blocked")) or dist_i <= stop_cm:
            return {
                "ok": False, "reason": "blocked", "dir": d, "seconds": 0.0, "clamped": False,
                "spoken_reply": f"I can't go forward, something is {dist_i} centimeters in front of me.",
            }

    if check_rate_limit:
        now_t = time.time() if now is None else float(now)
        if now_t - voice_state["last_drive_t"] < VOICE_RATE_LIMIT_S:
            return {
                "ok": False, "reason": "rate_limit", "dir": d, "seconds": 0.0, "clamped": False,
                "spoken_reply": "Hold on just a moment before the next drive command.",
            }

    clamped_s, was_clamped = clamp_voice_seconds(d, seconds)
    sec_str = f"{clamped_s:g}"
    unit = "second" if clamped_s == 1 else "seconds"
    phrase = _VOICE_DIR_PHRASES[d]
    if was_clamped:
        spoken = f"Okay, {phrase} for {sec_str} {unit}, which is my safety limit."
    else:
        spoken = f"Okay, {phrase} for {sec_str} {unit}."

    return {
        "ok": True,
        "reason": "ok",
        "dir": d,
        "seconds": clamped_s,
        "clamped": was_clamped,
        "spoken_reply": spoken,
    }


def _join_english_list(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def validate_voice_sequence(steps: list[dict], now: float | None = None) -> dict:
    """Validate and clamp a multi-step chained drive sequence upfront."""
    if not steps:
        return {
            "ok": False,
            "reason": "invalid_sequence",
            "steps": [],
            "spoken_reply": "Please tell me the directions you want me to follow.",
        }
    if len(steps) > VOICE_MAX_SEQ_STEPS:
        return {
            "ok": False,
            "reason": "too_many_steps",
            "steps": [],
            "spoken_reply": f"I can chain at most {VOICE_MAX_SEQ_STEPS} movements in one sequence.",
        }

    # First check step 0 against full rover state & rate limit
    first_raw = steps[0] or {}
    first_res = validate_voice_drive(
        str(first_raw.get("dir") or ""),
        first_raw.get("seconds"),
        now=now,
        check_rate_limit=True,
    )
    if not first_res["ok"]:
        return {
            "ok": False,
            "reason": first_res["reason"],
            "steps": [],
            "spoken_reply": first_res["spoken_reply"],
        }

    validated: list[dict] = [
        {
            "dir": first_res["dir"],
            "seconds": first_res["seconds"],
            "ms": int(round(first_res["seconds"] * 1000)),
            "clamped": first_res["clamped"],
        }
    ]
    for raw_step in steps[1:]:
        step = raw_step or {}
        d = _VOICE_DIR_ALIASES.get(str(step.get("dir") or "").strip().upper(), "")
        if d not in ("F", "B", "L", "R", "S"):
            return {
                "ok": False,
                "reason": "invalid_dir",
                "steps": [],
                "spoken_reply": "I didn't understand one of the directions in that sequence.",
            }
        if d == "S":
            validated.append({"dir": "S", "seconds": 0.0, "ms": 0, "clamped": False})
            continue
        sec_in = step.get("seconds")
        if sec_in is not None:
            try:
                sec_val = float(sec_in)
            except (TypeError, ValueError):
                sec_val = -1.0
            if not math.isfinite(sec_val) or sec_val <= 0:
                return {
                    "ok": False,
                    "reason": "invalid_duration",
                    "steps": [],
                    "spoken_reply": "Please give a positive duration in seconds for every step.",
                }
        clamped_s, was_clamped = clamp_voice_seconds(d, sec_in)
        validated.append(
            {
                "dir": d,
                "seconds": clamped_s,
                "ms": int(round(clamped_s * 1000)),
                "clamped": was_clamped,
            }
        )

    step_phrases = []
    for item in validated:
        if item["dir"] == "S":
            step_phrases.append("stopping")
        else:
            unit = "second" if item["seconds"] == 1 else "seconds"
            suffix = " (safety limit)" if item["clamped"] else ""
            step_phrases.append(f"{_VOICE_DIR_PHRASES[item['dir']]} for {item['seconds']:g} {unit}{suffix}")

    if len(step_phrases) == 1:
        spoken = f"Okay, {step_phrases[0]}."
    else:
        spoken = "Okay, " + ", then ".join(step_phrases) + "."

    return {
        "ok": True,
        "reason": "ok",
        "steps": validated,
        "spoken_reply": spoken,
    }


def _parse_bounded_int(raw, label: str, lo: int, hi: int, unit: str) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, f"{label} must be a whole number between {lo} and {hi} {unit}."
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None, f"{label} must be between {lo} and {hi} {unit}."
    if not math.isfinite(num) or abs(num - round(num)) > 1e-6:
        return None, f"{label} must be a whole number between {lo} and {hi} {unit}."
    iv = int(round(num))
    if iv < lo or iv > hi:
        return None, f"{label} must be between {lo} and {hi} {unit}."
    return iv, None


def validate_voice_settings(
    *,
    speed: float | None = None,
    speed_a: float | None = None,
    speed_b: float | None = None,
    servo_angle: float | None = None,
    servo_mode: str | None = None,
    stop_cm: float | None = None,
) -> dict:
    """Validate requested speed/servo/ultrasonic settings and prepare hardware payloads."""
    eff_a_in = speed_a if speed_a is not None else speed
    eff_b_in = speed_b if speed_b is not None else speed

    val_a, err_a = _parse_bounded_int(eff_a_in, "Motor speed", 0, 100, "percent")
    if err_a:
        return {"ok": False, "reason": "invalid_speed", "spoken_reply": err_a}
    val_b, err_b = _parse_bounded_int(eff_b_in, "Motor speed", 0, 100, "percent")
    if err_b:
        return {"ok": False, "reason": "invalid_speed", "spoken_reply": err_b}
    val_angle, err_ang = _parse_bounded_int(servo_angle, "Servo angle", 0, 180, "degrees")
    if err_ang:
        return {"ok": False, "reason": "invalid_servo_angle", "spoken_reply": err_ang}
    val_stop_cm, err_stop = _parse_bounded_int(stop_cm, "Ultrasonic safety distance", 5, 100, "centimeters")
    if err_stop:
        return {"ok": False, "reason": "invalid_stop_cm", "spoken_reply": err_stop}

    norm_mode: str | None = None
    if servo_mode is not None:
        raw_mode = str(servo_mode).strip().lower()
        if raw_mode in ("sweep", "auto"):
            norm_mode = "sweep"
        elif raw_mode == "manual":
            norm_mode = "manual"
        else:
            return {
                "ok": False,
                "reason": "invalid_servo_mode",
                "spoken_reply": "Servo mode can only be manual or auto sweep.",
            }
    if val_angle is not None:
        if norm_mode == "sweep":
            return {
                "ok": False,
                "reason": "invalid_servo_mode",
                "spoken_reply": "Choose either a servo angle or auto sweep mode, not both.",
            }
        norm_mode = "manual"
    elif norm_mode == "manual":
        return {
            "ok": False,
            "reason": "invalid_servo_angle",
            "spoken_reply": "Tell me what angle between 0 and 180 degrees you want for the servo.",
        }

    config_payload: dict[str, int | str] = {}
    if val_a is not None:
        config_payload["speedA"] = val_a
    if val_b is not None:
        config_payload["speedB"] = val_b
    if val_stop_cm is not None:
        config_payload["stop_cm"] = val_stop_cm

    servo_payload: dict[str, int | str] | None = None
    if val_angle is not None:
        servo_payload = {"cmd": "servo", "angle": val_angle}
    elif norm_mode == "sweep":
        servo_payload = {"cmd": "servo", "mode": "sweep"}

    if not config_payload and servo_payload is None:
        return {
            "ok": False,
            "reason": "no_changes",
            "spoken_reply": "Tell me what you want to change: motor speed, servo angle, or ultrasonic safety distance.",
        }

    if status(devs["main"]) != "ONLINE":
        return {
            "ok": False,
            "reason": "car_offline",
            "spoken_reply": "The rover isn't connected right now, so I can't change its settings.",
        }

    if state["estop"] and ((val_a is not None and val_a > 0) or (val_b is not None and val_b > 0)):
        return {
            "ok": False,
            "reason": "estop",
            "spoken_reply": "Emergency stop is active. Please release E-stop before raising motor speed.",
        }

    phrases = []
    if val_a is not None and val_b is not None:
        if val_a == val_b:
            phrases.append(f"motor speed to {val_a} percent")
        else:
            phrases.append(f"motor A speed to {val_a} percent and motor B speed to {val_b} percent")
    elif val_a is not None:
        phrases.append(f"motor A speed to {val_a} percent")
    elif val_b is not None:
        phrases.append(f"motor B speed to {val_b} percent")

    if val_angle is not None:
        phrases.append(f"servo angle to {val_angle} degrees")
    elif norm_mode == "sweep":
        phrases.append("servo mode to auto sweep")

    if val_stop_cm is not None:
        phrases.append(f"ultrasonic safety distance to {val_stop_cm} centimeters")

    summary = _join_english_list(phrases)
    changes = {
        "speed_a": val_a,
        "speed_b": val_b,
        "servo_angle": val_angle,
        "servo_mode": norm_mode,
        "stop_cm": val_stop_cm,
    }
    return {
        "ok": True,
        "reason": "ok",
        "summary": summary,
        "changes": changes,
        "config_payload": ({"cmd": "config", **config_payload} if config_payload else None),
        "servo_payload": servo_payload,
        "spoken_reply": f"Please confirm: should I set {summary}?",
    }


def _log_voice_alert(dir_code: str, seconds: float, ok: bool, reason: str, severity: str | None = None):
    """Record every voice command and its validation outcome in safety_alerts."""
    sev = severity or ("INFO" if ok else ("CRITICAL" if reason == "estop" else "ELEVATED"))
    outcome = "OK" if ok else "REFUSED"
    msg = f"Voice {dir_code or '?'} ({seconds:g}s): {outcome} [{reason}]"
    alert(f"voice-{time.time_ns()}", sev, "VOICE", msg, command=dir_code or "?", hz=hazard(), cooldown=False)


async def _execute_voice_sequence(seq_id: int, steps: list[dict], first_drive_id: int) -> None:
    """Run remaining steps of an authorized multi-step voice sequence, aborting immediately on safety/stop."""
    try:
        cur_drive_id = first_drive_id
        for idx, step in enumerate(steps):
            step_dir = step["dir"]
            step_s = float(step["seconds"])
            if step_dir != "S":
                deadline = time.monotonic() + step_s + 0.05
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    if voice_state["seq_id"] != seq_id:
                        return
                    if status(devs["main"]) != "ONLINE" or state["estop"]:
                        _log_voice_alert(step_dir, step_s, False, "seq_abort_offline_or_estop")
                        return
                    main_data = devs["main"].get("data") or {}
                    if int(main_data.get("drive_id") or 0) == cur_drive_id and not bool(main_data.get("drive_active")):
                        end_reason = str(main_data.get("drive_end_reason") or "")
                        if end_reason == "done":
                            break
                        if end_reason in ("blocked", "override", "stopped", "disconnect", "refused_speed0"):
                            _log_voice_alert(step_dir, step_s, False, f"seq_abort_{end_reason}")
                            return
                    glove_node = devs["glove"]
                    glove_cmd = str((glove_node.get("data") or {}).get("command") or "S").upper()
                    if status(glove_node) == "ONLINE" and glove_cmd != "S":
                        _log_voice_alert(step_dir, step_s, False, "seq_abort_glove_active")
                        return
                    if step_dir == "F":
                        dist = main_data.get("distance_cm")
                        stop_cm = int(main_data.get("stop_cm") if main_data.get("stop_cm") is not None else 20)
                        if bool(main_data.get("blocked")) or (dist is not None and int(dist) <= stop_cm):
                            _log_voice_alert("F", step_s, False, "seq_abort_blocked")
                            with contextlib.suppress(HTTPException):
                                await send("main", {"cmd": "drive", "dir": "S", "ms": 0, "id": 0})
                            return

            if idx + 1 >= len(steps):
                return

            # Brief settle pause between steps so motors stop cleanly before turning/reversing
            gap_ticks = max(1, int(round(VOICE_SEQ_STEP_GAP_S / 0.05)))
            for _ in range(gap_ticks):
                await asyncio.sleep(0.05)
                if voice_state["seq_id"] != seq_id:
                    return

            next_step = steps[idx + 1]
            if next_step["dir"] == "S":
                with contextlib.suppress(HTTPException):
                    await send("main", {"cmd": "drive", "dir": "S", "ms": 0, "id": 0})
                return

            check = validate_voice_drive(next_step["dir"], next_step["seconds"], check_rate_limit=False)
            if not check["ok"]:
                _log_voice_alert(next_step["dir"], next_step["seconds"], False, f"seq_step_{check['reason']}")
                return

            voice_state["last_drive_t"] = time.time()
            voice_state["drive_id"] = (voice_state["drive_id"] % 65000) + 1
            cur_drive_id = voice_state["drive_id"]
            try:
                await send(
                    "main",
                    {"cmd": "drive", "dir": next_step["dir"], "ms": next_step["ms"], "id": cur_drive_id},
                )
            except HTTPException:
                _log_voice_alert(next_step["dir"], next_step["seconds"], False, "seq_car_offline")
                return
            _log_voice_alert(next_step["dir"], next_step["seconds"], True, "seq_step_ok")
    except asyncio.CancelledError:
        return
    finally:
        if voice_state["seq_id"] == seq_id:
            voice_state["seq_task"] = None


@app.post("/api/voice/drive")
async def api_voice_drive(req: VoiceDriveReq, request: Request):
    await _check_voice_caller(request)
    res = validate_voice_drive(req.dir, req.seconds)
    if res["dir"] == "S":
        return await api_voice_stop(request)

    if not res["ok"]:
        _log_voice_alert(res["dir"], float(req.seconds or 0), False, res["reason"])
        return {
            "ok": False,
            "reason": res["reason"],
            "spoken_reply": res["spoken_reply"],
            "dir": res["dir"],
            "seconds": res["seconds"],
            "clamped": res["clamped"],
        }

    _cancel_voice_sequence()
    voice_state["last_drive_t"] = time.time()
    voice_state["drive_id"] = (voice_state["drive_id"] % 65000) + 1
    ms = int(round(res["seconds"] * 1000))
    try:
        await send("main", {"cmd": "drive", "dir": res["dir"], "ms": ms, "id": voice_state["drive_id"]})
    except HTTPException:
        _log_voice_alert(res["dir"], res["seconds"], False, "car_offline")
        return {
            "ok": False,
            "reason": "car_offline",
            "spoken_reply": "The rover disconnected before I could start moving.",
            "dir": res["dir"],
            "seconds": 0.0,
            "clamped": res["clamped"],
        }

    _log_voice_alert(res["dir"], res["seconds"], True, res["reason"])
    return {
        "ok": True,
        "reason": res["reason"],
        "spoken_reply": res["spoken_reply"],
        "dir": res["dir"],
        "seconds": res["seconds"],
        "clamped": res["clamped"],
        "drive_id": voice_state["drive_id"],
    }


@app.post("/api/voice/drive_sequence")
async def api_voice_drive_sequence(req: VoiceDriveSeqReq, request: Request):
    await _check_voice_caller(request)
    raw_steps = [{"dir": s.dir, "seconds": s.seconds} for s in req.steps]
    res = validate_voice_sequence(raw_steps)
    if not res["ok"]:
        _log_voice_alert("SEQ", 0.0, False, res["reason"])
        return {
            "ok": False,
            "reason": res["reason"],
            "spoken_reply": res["spoken_reply"],
            "steps": [],
        }

    _cancel_voice_sequence()
    steps = res["steps"]
    first = steps[0]
    voice_state["last_drive_t"] = time.time()
    voice_state["drive_id"] = (voice_state["drive_id"] % 65000) + 1
    first_drive_id = voice_state["drive_id"]
    if first["dir"] == "S":
        return await api_voice_stop(request)

    try:
        await send("main", {"cmd": "drive", "dir": first["dir"], "ms": first["ms"], "id": first_drive_id})
    except HTTPException:
        _log_voice_alert("SEQ", first["seconds"], False, "car_offline")
        return {
            "ok": False,
            "reason": "car_offline",
            "spoken_reply": "The rover disconnected before I could start the sequence.",
            "steps": [],
        }

    seq_id = voice_state["seq_id"]
    _log_voice_alert(first["dir"], first["seconds"], True, f"seq_start_{len(steps)}")
    if len(steps) > 1:
        voice_state["seq_task"] = asyncio.create_task(
            _execute_voice_sequence(seq_id, steps, first_drive_id)
        )

    return {
        "ok": True,
        "reason": "ok",
        "sequence_id": seq_id,
        "steps": steps,
        "spoken_reply": res["spoken_reply"],
    }


@app.post("/api/voice/stop")
async def api_voice_stop(request: Request):
    await _check_voice_caller(request)
    _cancel_voice_sequence()
    car_reached = False
    try:
        await send("main", {"cmd": "drive", "dir": "S", "ms": 0, "id": 0})
        car_reached = True
    except HTTPException:
        car_reached = False
    _log_voice_alert("S", 0.0, True, "stopped" if car_reached else "stopped_offline", severity="INFO")
    return {
        "ok": True,
        "reason": "stopped" if car_reached else "stopped_offline",
        "spoken_reply": "Stopped.",
    }


@app.post("/api/voice/settings")
async def api_voice_settings(req: VoiceSettingsReq, request: Request):
    await _check_voice_caller(request)
    res = validate_voice_settings(
        speed=req.speed,
        speed_a=req.speed_a,
        speed_b=req.speed_b,
        servo_angle=req.servo_angle,
        servo_mode=req.servo_mode,
        stop_cm=req.stop_cm,
    )
    if not res["ok"]:
        _log_voice_alert("CFG", 0.0, False, res["reason"])
        return {
            "ok": False,
            "applied": False,
            "needs_confirmation": False,
            "reason": res["reason"],
            "spoken_reply": res["spoken_reply"],
        }

    if not req.confirmed:
        return {
            "ok": True,
            "applied": False,
            "needs_confirmation": True,
            "reason": "confirmation_required",
            "summary": res["summary"],
            "changes": res["changes"],
            "spoken_reply": res["spoken_reply"],
        }

    try:
        if res["config_payload"] is not None:
            await send("main", res["config_payload"])
        if res["servo_payload"] is not None:
            await send("main", res["servo_payload"])
    except HTTPException:
        _log_voice_alert("CFG", 0.0, False, "car_offline")
        return {
            "ok": False,
            "applied": False,
            "needs_confirmation": False,
            "reason": "car_offline",
            "spoken_reply": "The rover disconnected before I could apply those settings.",
        }

    alert(
        f"voice-cfg-{time.time_ns()}",
        "INFO",
        "VOICE",
        f"Voice settings updated: {res['summary']}",
        command="CFG",
        hz=hazard(),
        cooldown=False,
    )
    return {
        "ok": True,
        "applied": True,
        "needs_confirmation": False,
        "reason": "applied",
        "summary": res["summary"],
        "changes": res["changes"],
        "spoken_reply": f"Done. I set {res['summary']}.",
    }


def classify_gas_level(gas_raw: int | None) -> str | None:
    """Classify raw MQ ADC reading into SAFE / WARNING / DANGER using warn>=1500, danger>=2500."""
    if gas_raw is None or gas_raw < 0 or gas_raw > 4095:
        return None
    if gas_raw >= VOICE_GAS_DANGER_RAW:
        return "DANGER"
    if gas_raw >= VOICE_GAS_WARN_RAW:
        return "WARNING"
    return "SAFE"


def _valid_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _valid_int(val) -> int | None:
    num = _valid_float(val)
    return int(round(num)) if num is not None else None


def build_voice_status(topic: str = "all", now: float | None = None) -> dict:
    """Build Stage 2 deterministic sensor/actuator/node status with strict 5s freshness & dht_ok checks."""
    norm_topic = (topic or "all").strip().lower()
    if norm_topic in ("esp", "esps", "node", "devices", "boards"):
        norm_topic = "nodes"
    elif norm_topic in ("person", "people", "human", "humans", "camera", "detection", "anyone"):
        norm_topic = "vision"
    if norm_topic not in ("all", "speed", "servo", "temperature", "humidity", "environment", "gas", "distance", "nodes", "vision"):
        norm_topic = "all"

    now_t = time.time() if now is None else float(now)
    main_node = devs["main"]
    data = main_node.get("data") or {}
    ws_connected = main_node.get("ws") is not None
    raw_ts = main_node.get("data_t")
    ts = float(raw_ts) if (raw_ts is not None and float(raw_ts) > 0) else float(main_node.get("last") or 0.0)
    age_s = round(max(0.0, now_t - ts), 2) if ts > 0 else None
    fresh = bool(ws_connected and data and ts > 0 and (now_t - ts) <= VOICE_STATUS_STALE_S)

    glove_espnow = bool(fresh and data.get("glove_link"))
    node_map: dict[str, dict] = {}
    online_titles: list[str] = []
    silent_titles: list[str] = []
    offline_titles: list[str] = []
    for nid, (title, proto) in NODES.items():
        nd = devs[nid]
        st = status(nd)
        entry = {
            "node_id": nid,
            "title": title,
            "proto": proto,
            "status": st,
            "online": st == "ONLINE",
            "ip": nd.get("ip"),
            "rssi": nd.get("rssi"),
            "rtt": nd.get("rtt"),
        }
        if nid == "glove":
            entry["esp_now_linked"] = glove_espnow
        node_map[nid] = entry
        if st == "ONLINE":
            online_titles.append(title)
        elif st == "SILENT":
            silent_titles.append(title)
        else:
            offline_titles.append(title)

    spd_a = _valid_int(data.get("speedA")) if fresh else None
    spd_b = _valid_int(data.get("speedB")) if fresh else None
    speed_ok = spd_a is not None and spd_b is not None

    srv_angle = _valid_int(data.get("servo")) if fresh else None
    raw_mode = data.get("servo_mode") if fresh else None
    srv_mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None
    servo_ok = srv_angle is not None and 0 <= srv_angle <= 180 and srv_mode is not None

    dht_ok = bool(fresh and data.get("dht_ok") is True)
    temp_raw = _valid_float(data.get("temp_c")) if dht_ok else None
    hum_raw = _valid_float(data.get("hum_pct")) if dht_ok else None
    temp_c = round(temp_raw, 1) if temp_raw is not None else None
    hum_pct = round(hum_raw, 1) if hum_raw is not None else None
    temp_ok = temp_c is not None
    hum_ok = hum_pct is not None

    gas_raw = _valid_int(data.get("gas_raw")) if fresh else None
    gas_level = classify_gas_level(gas_raw) if gas_raw is not None else None
    gas_ok = gas_raw is not None and gas_level is not None

    dist_raw = _valid_int(data.get("distance_cm")) if fresh else None
    stop_cm_val = _valid_int(data.get("stop_cm")) if fresh else None
    dist_blocked = bool(data.get("blocked")) if fresh else None
    dist_ok = dist_raw is not None and dist_raw >= 0

    speed_text = (
        (
            f"Motor A and B are both set to {spd_a} percent."
            if spd_a == spd_b
            else f"Motor A is at {spd_a} percent and Motor B is at {spd_b} percent."
        )
        if speed_ok
        else "The motor speed telemetry is not responding."
    )
    servo_text = (
        f"The servo is at {srv_angle} degrees in {srv_mode} mode."
        if servo_ok
        else "The servo sensor is not responding."
    )
    temp_text = (
        f"The temperature is {temp_c:g} degrees Celsius."
        if temp_ok
        else "The temperature sensor is not responding."
    )
    hum_text = (
        f"Humidity is {hum_pct:g} percent."
        if hum_ok
        else "The humidity sensor is not responding."
    )
    gas_text = (
        f"The gas reading is {gas_raw}, which is {gas_level}."
        if gas_ok
        else "The gas sensor is not responding."
    )
    if not dist_ok:
        dist_text = "The ultrasonic distance sensor is not responding."
    elif dist_raw >= 999:
        thresh = f", and my ultrasonic safety stop distance is set to {stop_cm_val} centimeters" if stop_cm_val is not None else ""
        dist_text = f"No obstacle detected in range{thresh}."
    else:
        is_blk = bool(dist_blocked or (stop_cm_val is not None and dist_raw <= stop_cm_val))
        blk_note = " (forward movement is blocked)" if is_blk else ""
        thresh = f", with safety stop set to {stop_cm_val} centimeters" if stop_cm_val is not None else ""
        dist_text = f"The nearest obstacle is {dist_raw} centimeters in front of me{blk_note}{thresh}."

    if not online_titles and not silent_titles:
        nodes_text = "No ESP32 boards are connected right now. All three are offline."
    else:
        node_bits = []
        if online_titles:
            node_bits.append(f"Connected ESPs right now: {_join_english_list(online_titles)}")
        if silent_titles:
            node_bits.append(f"silent: {_join_english_list(silent_titles)}")
        if offline_titles:
            node_bits.append(f"offline: {_join_english_list(offline_titles)}")
        nodes_text = "; ".join(node_bits) + "."
        if glove_espnow and not node_map["glove"]["online"]:
            nodes_text += " ESP32 Glove is actively linked over ESP-NOW through the main car."

    if norm_topic == "speed":
        spoken = speed_text
        topic_ok = speed_ok
    elif norm_topic == "servo":
        spoken = servo_text
        topic_ok = servo_ok
    elif norm_topic == "temperature":
        spoken = temp_text
        topic_ok = temp_ok
    elif norm_topic == "humidity":
        spoken = hum_text
        topic_ok = hum_ok
    elif norm_topic == "environment":
        if temp_ok and hum_ok:
            spoken = f"The temperature is {temp_c:g} degrees Celsius and humidity is {hum_pct:g} percent."
        elif not temp_ok and not hum_ok:
            spoken = "The temperature and humidity sensors are not responding."
        else:
            spoken = f"{temp_text} {hum_text}"
        topic_ok = temp_ok and hum_ok
    elif norm_topic == "gas":
        spoken = gas_text
        topic_ok = gas_ok
    elif norm_topic == "distance":
        spoken = dist_text
        topic_ok = dist_ok
    elif norm_topic == "nodes":
        spoken = nodes_text
        topic_ok = True
    elif norm_topic == "vision":
        vis = _public_vision_state(now=now_t)
        cam_fresh = bool(state.get("jpg") and vis["updated_at"] > 0 and (now_t - vis["updated_at"]) <= VISION_STALE_S)
        if not vis["model_loaded"]:
            spoken = "My person detection model is not loaded right now."
            topic_ok = False
        elif not cam_fresh:
            spoken = "The camera vision stream is not responding right now."
            topic_ok = False
        elif vis["person_detected"]:
            conf_pct = int(round(vis["confidence"] * 100))
            cnt = vis["person_count"]
            noun = "one person" if cnt == 1 else f"{cnt} people"
            spoken = f"I see {noun} on camera right now with {conf_pct} percent confidence, and I synced it to the database."
            topic_ok = True
        else:
            spoken = "No person is detected on camera right now."
            topic_ok = True
    else:
        if not fresh:
            spoken = "My sensors are not responding right now because rover telemetry is offline or older than 5 seconds."
            topic_ok = False
        else:
            parts = [
                (f"motors at {spd_a}% and {spd_b}%" if spd_a != spd_b else f"both motors at {spd_a}%")
                if speed_ok
                else "motor speeds are not responding",
                f"servo at {srv_angle} degrees in {srv_mode} mode" if servo_ok else "servo is not responding",
                f"temperature {temp_c:g} degrees Celsius" if temp_ok else "temperature sensor is not responding",
                f"humidity {hum_pct:g} percent" if hum_ok else "humidity sensor is not responding",
                f"gas {gas_raw} ({gas_level})" if gas_ok else "gas sensor is not responding",
            ]
            if dist_ok:
                dist_part = "no obstacle in range" if dist_raw >= 999 else f"obstacle {dist_raw} cm ahead"
                if stop_cm_val is not None:
                    dist_part += f" (safety stop {stop_cm_val} cm)"
                parts.append(dist_part)
            spoken = f"{parts[0].capitalize()}, " + ", ".join(parts[1:-1]) + f", and {parts[-1]}."
            topic_ok = speed_ok and servo_ok and temp_ok and hum_ok and gas_ok

    return {
        "ok": topic_ok,
        "online": ws_connected,
        "fresh": fresh,
        "age_s": age_s,
        "topic": norm_topic,
        "estop": bool(state["estop"]),
        "speed": {"ok": speed_ok, "speedA": spd_a, "speedB": spd_b},
        "servo": {"ok": servo_ok, "angle": srv_angle, "mode": srv_mode},
        "temperature": {"ok": temp_ok, "temp_c": temp_c, "dht_ok": dht_ok},
        "humidity": {"ok": hum_ok, "hum_pct": hum_pct, "dht_ok": dht_ok},
        "gas": {"ok": gas_ok, "gas_raw": gas_raw, "level": gas_level},
        "distance": {
            "ok": dist_ok,
            "distance_cm": dist_raw,
            "stop_cm": stop_cm_val,
            "blocked": dist_blocked,
        },
        "vision": _public_vision_state(now=now_t),
        "nodes": node_map,
        "connected_nodes": online_titles,
        "spoken_reply": spoken,
    }


@app.get("/api/voice/status")
async def api_voice_status(request: Request, topic: str = Query(default="all")):
    await _check_voice_caller(request)
    return build_voice_status(topic=topic)


class VoiceDbQueryReq(BaseModel):
    sql: str


_DB_ALLOWED_TABLES = frozenset(
    {"telemetry_logs", "safety_alerts", "device_nodes", "vision_snapshots", "vehicle_sessions"}
)
_DB_BLOCKED_IDENT_RE = re.compile(
    r"\b(users|email_otps|auth_sessions|pg_catalog|information_schema|pg_[a-z0-9_]+|image_data)\b",
    re.IGNORECASE,
)
_DB_FORBIDDEN_KW_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|replace|grant|revoke|"
    r"execute|call|copy|set|do|lock|vacuum|analyze|into|merge|upsert|"
    r"pg_sleep|pg_read_file|pg_ls_dir|lo_import|lo_export|dblink|current_setting|txid_current)\b",
    re.IGNORECASE,
)
VOICE_DB_MAX_ROWS = 25


def validate_readonly_sql(sql: str) -> tuple[bool, str, str]:
    """Validate that an analytical SQL query is a single read-only SELECT on allowed telemetry tables."""
    raw = (sql or "").strip()
    if not raw:
        return False, "", "Empty SQL query."
    if raw.endswith(";"):
        raw = raw[:-1].strip()
    if not raw:
        return False, "", "Empty SQL query."
    if "--" in raw or "/*" in raw or "*/" in raw:
        return False, "", "SQL comments are not allowed."

    stripped_strings = re.sub(r"'(?:''|[^'])*'", "''", raw)
    if ";" in stripped_strings:
        return False, "", "Only a single SELECT statement is allowed."
    if not re.match(r"^(?:select|with)\b", stripped_strings, re.IGNORECASE):
        return False, "", "Only SELECT (or WITH ... SELECT) queries are permitted."
    if re.match(r"^with\b", stripped_strings, re.IGNORECASE) and not re.search(r"\bselect\b", stripped_strings, re.IGNORECASE):
        return False, "", "WITH query must contain SELECT."
    if _DB_FORBIDDEN_KW_RE.search(stripped_strings):
        return False, "", "Write, DDL, and system-control keywords are not permitted."
    if _DB_BLOCKED_IDENT_RE.search(stripped_strings):
        return False, "", "That table or column is restricted."

    # Check both allowed-table presence AND forbid SELECT * on vision_snapshots (avoids image_data bytea)
    lower_no_str = stripped_strings.lower()
    if not any(re.search(rf"\b{tbl}\b", lower_no_str) for tbl in _DB_ALLOWED_TABLES):
        return False, "", "Query must reference one of the rover telemetry/alert/session/node/vision tables."
    if re.search(r"\bvision_snapshots\b", lower_no_str) and re.search(r"\bselect\s+\*", lower_no_str):
        return False, "", "Select explicit columns instead of SELECT * on vision_snapshots."
    return True, raw, ""


def _serialize_db_value(val):
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return round(val, 3) if math.isfinite(val) else None
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        return dt.astimezone(_local_tz()).strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, (bytes, bytearray, memoryview)):
        return f"<binary {len(val)} bytes>"
    if isinstance(val, (dict, list)):
        return val
    try:
        num = float(val)
        return round(num, 3) if math.isfinite(num) else None
    except (TypeError, ValueError):
        return str(val)


@app.post("/api/voice/db/query")
async def api_voice_db_query(req: VoiceDbQueryReq, request: Request):
    await _check_voice_caller(request)
    ok, norm_sql, err = validate_readonly_sql(req.sql)
    if not ok:
        return {
            "ok": False,
            "reason": "invalid_sql",
            "error": err,
            "row_count": 0,
            "rows": [],
            "spoken_reply": err,
        }

    try:
        pool = await _get_pg_pool()
    except Exception as exc:
        return {
            "ok": False,
            "reason": "db_unavailable",
            "error": f"{type(exc).__name__}: {exc}",
            "row_count": 0,
            "rows": [],
            "spoken_reply": "My cloud database isn't reachable right now.",
        }

    if pool is None:
        return {
            "ok": False,
            "reason": "db_unconfigured",
            "error": "DATABASE_URL is not configured.",
            "row_count": 0,
            "rows": [],
            "spoken_reply": "Database connection isn't configured right now.",
        }

    raw_off = datetime.now().astimezone().strftime("%z") or "+0000"
    tz_sql = f"{raw_off[:3]}:{raw_off[3:]}" if len(raw_off) == 5 else "+00:00"
    try:
        async with pool.acquire() as c:
            async with c.transaction(readonly=True):
                if re.fullmatch(r"[+-]\d{2}:\d{2}", tz_sql):
                    await c.execute(f"SET LOCAL TIME ZONE '{tz_sql}'")
                await c.execute("SET LOCAL statement_timeout = '3000'")
                records = await c.fetch(norm_sql)
    except Exception as exc:
        return {
            "ok": False,
            "reason": "sql_error",
            "error": f"{type(exc).__name__}: {exc}",
            "row_count": 0,
            "rows": [],
            "spoken_reply": "I hit a snag running that database lookup.",
        }

    out_rows = [
        {k: _serialize_db_value(v) for k, v in dict(r).items()}
        for r in records[:VOICE_DB_MAX_ROWS]
    ]
    return {
        "ok": True,
        "reason": "ok",
        "row_count": len(out_rows),
        "total_fetched": len(records),
        "truncated": len(records) > VOICE_DB_MAX_ROWS,
        "rows": out_rows,
    }


class VoiceAgentChatReq(BaseModel):
    text: str


class VoiceTtsReq(BaseModel):
    text: str


class _DashboardAgentClient:
    """In-process RoverVoiceClient bridge executing on the live FastAPI event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _call_coro(self, coro, timeout_s: float = 10.0) -> dict:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout_s)

    @staticmethod
    def _internal_req():
        hdrs = {"X-Voice-Token": VOICE_SECRET} if VOICE_SECRET else {}
        return type(
            "_InternalReq",
            (),
            {
                "headers": hdrs,
                "cookies": {},
                "query_params": {},
                "client": type("_C", (), {"host": "127.0.0.1"})(),
            },
        )()

    def drive(self, dir_code: str, seconds: float | None = None) -> dict:
        return self._call_coro(
            api_voice_drive(VoiceDriveReq(dir=dir_code, seconds=seconds), self._internal_req())
        )

    def drive_sequence(self, steps: list[dict]) -> dict:
        step_reqs = [VoiceDriveStepReq(dir=str(s.get("dir") or ""), seconds=s.get("seconds")) for s in steps]
        return self._call_coro(
            api_voice_drive_sequence(VoiceDriveSeqReq(steps=step_reqs), self._internal_req())
        )

    def stop(self) -> dict:
        return self._call_coro(api_voice_stop(self._internal_req()))

    def get_status(self, topic: str = "all") -> dict:
        return build_voice_status(topic=topic)

    def propose_settings(self, **kwargs) -> dict:
        req = VoiceSettingsReq(**{k: v for k, v in kwargs.items() if v is not None}, confirmed=False)
        return self._call_coro(api_voice_settings(req, self._internal_req()))

    def apply_settings(self, payload: dict) -> dict:
        clean = {k: v for k, v in (payload or {}).items() if v is not None and k != "confirmed"}
        req = VoiceSettingsReq(**clean, confirmed=True)
        return self._call_coro(api_voice_settings(req, self._internal_req()))

    def query_database(self, sql: str) -> dict:
        return self._call_coro(
            api_voice_db_query(VoiceDbQueryReq(sql=sql), self._internal_req()),
            timeout_s=12.0,
        )


_dashboard_agents: dict[str, object] = {}


def _get_dashboard_agent(session_key: str, loop: asyncio.AbstractEventLoop):
    from voice_agent.config import load_config
    from voice_agent.llm_agent import NaturalLanguageAgent

    agent = _dashboard_agents.get(session_key)
    if agent is None:
        if len(_dashboard_agents) >= 16:
            _dashboard_agents.pop(next(iter(_dashboard_agents)))
        cfg = load_config()
        agent = NaturalLanguageAgent(cfg, _DashboardAgentClient(loop))
        _dashboard_agents[session_key] = agent
    else:
        agent.client._loop = loop
    return agent


def _agent_session_key(request: Request) -> str:
    tok = _extract_token(request) or ""
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16] if tok else "local"


@app.get("/api/voice/agent/info")
async def api_voice_agent_info(request: Request):
    await _check_voice_caller(request)
    from voice_agent.config import load_config

    cfg = load_config()
    return {
        "ok": True,
        "gemini_configured": bool(cfg.gemini_api_key and cfg.gemini_model),
        "gemini_model": cfg.gemini_model,
        "gemini_fallback_models": list(cfg.gemini_fallback_models),
        "ollama_enabled": cfg.ollama_enabled,
        "tts_engine": cfg.tts_engine,
        "elevenlabs_configured": bool(cfg.elevenlabs_api_key),
        "elevenlabs_voice_id": cfg.elevenlabs_voice_id,
        "tts_gender": cfg.tts_gender,
        "whisper_model": cfg.whisper_model,
        "db_configured": bool(DB_URL),
        "db_ok": bool(db["ok"]),
        "limits": {
            "default_drive_s": DEFAULT_DRIVE_S,
            "max_fwd_s": MAX_DRIVE_FWD_S,
            "max_rev_s": MAX_DRIVE_REV_S,
            "max_turn_s": MAX_DRIVE_TURN_S,
        },
    }


@app.post("/api/voice/agent/chat")
async def api_voice_agent_chat(req: VoiceAgentChatReq, request: Request):
    await _check_voice_caller(request)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "Message text is required.")
    loop = asyncio.get_running_loop()
    agent = _get_dashboard_agent(_agent_session_key(request), loop)
    out = await asyncio.to_thread(agent.respond, text)
    pending_cfg = getattr(agent, "_pending_settings", None)
    return {
        "ok": out.get("action") not in ("error", "rate_limit", "unconfigured"),
        "action": out.get("action"),
        "reply": out.get("reply"),
        "provider": out.get("provider"),
        "detail": out.get("detail"),
        "tool_results": out.get("tool_results") or [],
        "pending_settings": pending_cfg,
    }


@app.post("/api/voice/agent/reset")
async def api_voice_agent_reset(request: Request):
    await _check_voice_caller(request)
    key = _agent_session_key(request)
    agent = _dashboard_agents.get(key)
    if agent is not None:
        agent.history.clear()
        agent.clear_pending_settings()
    return {"ok": True}


@app.post("/api/voice/tts")
async def api_voice_tts(req: VoiceTtsReq, request: Request):
    await _check_voice_caller(request)
    msg = (req.text or "").strip()
    if not msg:
        raise HTTPException(400, "TTS text is required.")
    from voice_agent.config import load_config
    from voice_agent.tts import _fetch_elevenlabs_mp3

    cfg = load_config()
    if not cfg.elevenlabs_api_key:
        return JSONResponse(
            {"ok": False, "fallback": "browser", "reason": "ELEVENLABS_API_KEY is not set."},
            status_code=503,
        )
    try:
        mp3_bytes = await asyncio.to_thread(
            _fetch_elevenlabs_mp3,
            msg[:800],
            cfg.elevenlabs_api_key,
            cfg.elevenlabs_voice_id,
            cfg.elevenlabs_model_id,
        )
        return Response(content=mp3_bytes, media_type="audio/mpeg")
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "fallback": "browser", "reason": str(exc)},
            status_code=503,
        )


@app.get("/api/health")
def api_health():
    return {
        "status": "ok",
        "unit_id": UNIT,
        "db_ok": db["ok"],
        "uptime_s": round(time.time() - START_TIME, 1),
        "nodes_online": sum(1 for d in devs.values() if status(d) == "ONLINE"),
    }


@app.get("/api/status")
def api_status(_auth: dict = Depends(require_auth)): return snapshot()


@app.get("/api/history")
def api_history(_auth: dict = Depends(require_auth)): return list(hist)


# ---------------- session queries & PDF report builder ----------------
def _parse_date_bounds(date_str: str | None) -> tuple[str, float, float]:
    tz = _local_tz()
    if date_str:
        try:
            d = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(400, "Invalid date format, expected YYYY-MM-DD")
    else:
        d = datetime.now(tz).date()
    start_dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    end_dt = start_dt + timedelta(days=1)
    return d.isoformat(), start_dt.timestamp(), end_dt.timestamp()


def _serialize_session(raw: dict, include_samples: bool = False) -> dict:
    started = float(raw["started_at"])
    is_act = bool(raw.get("is_active"))
    ended = time.time() if is_act else float(raw.get("ended_at") or started)
    dur = max(0.0, ended - started)
    sm = raw.get("summary") or {}
    out = {
        "session_uid": raw["session_uid"],
        "device_id": raw.get("device_id") or UNIT,
        "started_at": started,
        "ended_at": None if is_act else ended,
        "started_local": _fmt_dt_local(started),
        "ended_local": "ACTIVE NOW" if is_act else _fmt_dt_local(ended),
        "started_time": _fmt_time_local(started),
        "ended_time": "LIVE" if is_act else _fmt_time_local(ended),
        "duration_s": round(dur, 1),
        "duration_text": _fmt_duration(dur),
        "is_active": is_act,
        "on_reason": raw.get("on_reason") or "ESP32 Car Connected",
        "off_reason": raw.get("off_reason") or ("Online" if is_act else "Disconnected"),
        "summary": sm,
    }
    if include_samples:
        out["samples"] = raw.get("samples") or []
    return out


def _row_to_raw_session(r) -> dict:
    sm = r["telemetry_summary"]
    sp = r["telemetry_samples"]
    if isinstance(sm, str):
        sm = json.loads(sm or "{}")
    if isinstance(sp, str):
        sp = json.loads(sp or "[]")
    started = r["started_at"]
    ended = r["ended_at"]
    if isinstance(started, datetime):
        started = started.timestamp()
    if isinstance(ended, datetime):
        ended = ended.timestamp()
    return {
        "session_uid": r["session_uid"],
        "device_id": r["device_id"],
        "started_at": float(started),
        "ended_at": float(ended) if ended is not None else None,
        "duration_s": float(r["duration_s"] or 0),
        "is_active": bool(r["is_active"]),
        "on_reason": r["on_reason"],
        "off_reason": r["off_reason"],
        "summary": sm or {},
        "samples": sp or [],
    }


async def _fetch_sessions_merged(start_ts: float | None = None, end_ts: float | None = None) -> list[dict]:
    merged: dict[str, dict] = {}
    # 1. Local SQLite (offline-safe & fast)
    try:
        with _sqlite_conn() as conn:
            if start_ts is not None and end_ts is not None:
                rows = conn.execute(
                    "SELECT * FROM vehicle_sessions WHERE started_at < ? AND COALESCE(ended_at, started_at) >= ? ORDER BY started_at DESC",
                    (end_ts, start_ts),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM vehicle_sessions ORDER BY started_at DESC LIMIT 200").fetchall()
            for r in rows:
                raw = _row_to_raw_session(r)
                merged[raw["session_uid"]] = raw
    except Exception as e:
        print("[session-read-sqlite]", type(e).__name__, e)

    # 2. Supabase Postgres (if connected)
    if db["pool"] is not None and db["schema_ready"]:
        try:
            async with db["pool"].acquire() as c:
                if start_ts is not None and end_ts is not None:
                    s_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
                    e_dt = datetime.fromtimestamp(end_ts, tz=timezone.utc)
                    rows = await c.fetch(
                        """SELECT session_uid, device_id, started_at, ended_at, duration_s, is_active,
                                  on_reason, off_reason, telemetry_summary, telemetry_samples
                           FROM public.vehicle_sessions
                           WHERE started_at < $1 AND COALESCE(ended_at, started_at) >= $2
                           ORDER BY started_at DESC""",
                        e_dt, s_dt,
                    )
                else:
                    rows = await c.fetch(
                        """SELECT session_uid, device_id, started_at, ended_at, duration_s, is_active,
                                  on_reason, off_reason, telemetry_summary, telemetry_samples
                           FROM public.vehicle_sessions ORDER BY started_at DESC LIMIT 200"""
                    )
                for r in rows:
                    raw = _row_to_raw_session(r)
                    uid = raw["session_uid"]
                    # Prefer finalized/newer sample set over stale row
                    if uid not in merged or (not raw["is_active"] and merged[uid]["is_active"]):
                        merged[uid] = raw
        except Exception as e:
            print("[session-read-pg]", type(e).__name__, e)

    # 3. Overlay live in-memory active session so UI & reports are up-to-the-second
    if active_session is not None:
        uid = active_session["session_uid"]
        s_at = active_session["started_at"]
        if start_ts is None or (s_at < end_ts and time.time() >= start_ts):
            merged[uid] = {
                "session_uid": uid,
                "device_id": active_session["device_id"],
                "started_at": s_at,
                "ended_at": time.time(),
                "duration_s": round(max(0.0, time.time() - s_at), 1),
                "is_active": True,
                "on_reason": active_session.get("on_reason"),
                "off_reason": None,
                "summary": active_session["summary"],
                "samples": active_session["samples"],
            }

    items = list(merged.values())
    items.sort(key=lambda x: x["started_at"], reverse=True)
    return items


async def _get_daily_sessions_payload(date_str: str | None, include_samples: bool = False) -> dict:
    norm_date, start_ts, end_ts = _parse_date_bounds(date_str)
    raw_list = await _fetch_sessions_merged(start_ts, end_ts)
    sessions = [_serialize_session(r, include_samples=include_samples) for r in raw_list]

    total_dur = 0.0
    off_count = 0
    first_on = None
    last_off = None
    active_now = False
    for r in raw_list:
        s = float(r["started_at"])
        is_act = bool(r["is_active"])
        e = time.time() if is_act else float(r.get("ended_at") or s)
        # Clip contribution to the selected calendar date
        c_start = max(s, start_ts)
        c_end = min(e, end_ts)
        if c_end > c_start:
            total_dur += (c_end - c_start)
        if first_on is None or s < first_on:
            first_on = s
        if is_act:
            active_now = True
        else:
            off_count += 1
            if last_off is None or e > last_off:
                last_off = e

    return {
        "date": norm_date,
        "device_id": UNIT,
        "on_count": len(sessions),
        "off_count": off_count,
        "total_duration_s": round(total_dur, 1),
        "total_duration_text": _fmt_duration(total_dur),
        "first_on_local": _fmt_time_local(first_on) if first_on else "--",
        "last_off_local": "ACTIVE NOW" if active_now else (_fmt_time_local(last_off) if last_off else "--"),
        "active_now": active_now,
        "sessions": sessions,
    }


async def _get_single_session(session_uid: str) -> dict | None:
    if active_session is not None and active_session["session_uid"] == session_uid:
        return _serialize_session(
            {**active_session, "ended_at": time.time()}, include_samples=True
        )
    try:
        with _sqlite_conn() as conn:
            row = conn.execute("SELECT * FROM vehicle_sessions WHERE session_uid = ?", (session_uid,)).fetchone()
            if row:
                return _serialize_session(_row_to_raw_session(row), include_samples=True)
    except Exception:
        pass
    if db["pool"] is not None and db["schema_ready"]:
        try:
            async with db["pool"].acquire() as c:
                row = await c.fetchrow(
                    """SELECT session_uid, device_id, started_at, ended_at, duration_s, is_active,
                              on_reason, off_reason, telemetry_summary, telemetry_samples
                       FROM public.vehicle_sessions WHERE session_uid = $1""",
                    session_uid,
                )
                if row:
                    return _serialize_session(_row_to_raw_session(row), include_samples=True)
        except Exception:
            pass
    return None


# ---------------- Pure-Python PDF 1.4 Report Builder (zero external deps) ----------------
def _pdf_clean(text: object) -> str:
    s = str(text if text is not None else "--")
    s = (
        s.replace("°", " deg")
         .replace("≤", "<=")
         .replace("≥", ">=")
         .replace("—", "-")
         .replace("–", "-")
         .replace("•", "*")
         .replace("→", "->")
    )
    return "".join(ch if 32 <= ord(ch) <= 126 else "?" for ch in s)


def _pdf_esc(text: object) -> str:
    return _pdf_clean(text).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _fmt_stat_triplet(st: dict | None, unit: str = "", digits: int = 1) -> str:
    if not st or not st.get("count"):
        return "No readings"
    mn, av, mx = st.get("min"), _stat_avg(st, digits), st.get("max")
    if digits == 0:
        f = lambda v: f"{int(round(v))}"
    else:
        f = lambda v: f"{v:.{digits}f}"
    u = f" {unit}" if unit else ""
    return f"Min {f(mn)}{u} | Avg {f(av)}{u} | Max {f(mx)}{u}"


class PDFReportBuilder:
    """Minimal, self-contained A4 PDF 1.4 vector report writer."""
    W = 595.28
    H = 841.89
    ML = 36.0
    MR = 36.0
    MT = 40.0
    MB = 44.0

    def __init__(self, doc_title: str, subtitle: str):
        self.doc_title = _pdf_clean(doc_title)
        self.subtitle = _pdf_clean(subtitle)
        self.pages: list[list[str]] = []
        self.y = self.MT
        self.generated_str = _fmt_dt_local(time.time())
        self.new_page(first=True)

    @property
    def cw(self) -> float:
        return self.W - self.ML - self.MR

    def _py(self, y_top: float) -> float:
        return self.H - y_top

    def new_page(self, first: bool = False):
        self.pages.append([])
        if first:
            self.y = self.MT
        else:
            # Slim continuation header (well-spaced left & right)
            self._rect(0, 0, self.W, 28, fill=(0.059, 0.09, 0.165))
            self._text(self.ML, 18, self.doc_title[:48], size=8.5, bold=True, color=(1, 1, 1))
            self._text(self.W - self.MR - 165, 18, self.subtitle[:32], size=7.8, color=(0.58, 0.64, 0.72))
            self.y = 44.0

    def ensure_space(self, needed: float):
        if self.y + needed > self.H - self.MB:
            self.new_page(first=False)

    def _cmd(self, s: str):
        self.pages[-1].append(s)

    def _rect(self, x: float, y_top: float, w: float, h: float, fill=None, stroke=None, lw: float = 0.6):
        yb = self._py(y_top + h)
        parts = ["q"]
        if fill is not None:
            parts.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg")
        if stroke is not None:
            parts.append(f"{lw:.2f} w {stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG")
        parts.append(f"{x:.2f} {yb:.2f} {w:.2f} {h:.2f} re")
        if fill is not None and stroke is not None:
            parts.append("B")
        elif fill is not None:
            parts.append("f")
        else:
            parts.append("S")
        parts.append("Q")
        self._cmd(" ".join(parts))

    def _line(self, x1: float, y1_top: float, x2: float, y2_top: float, color=(0.8, 0.84, 0.89), lw: float = 0.6):
        self._cmd(
            f"q {lw:.2f} w {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG "
            f"{x1:.2f} {self._py(y1_top):.2f} m {x2:.2f} {self._py(y2_top):.2f} l S Q"
        )

    def _text(self, x: float, y_top: float, txt: object, size: float = 9.5, bold: bool = False,
              mono: bool = False, color=(0.12, 0.16, 0.23)):
        font = "/F3" if mono else ("/F2" if bold else "/F1")
        yb = self._py(y_top)
        self._cmd(
            f"BT {font} {size:.1f} Tf {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg "
            f"1 0 0 1 {x:.2f} {yb:.2f} Tm ({_pdf_esc(txt)}) Tj ET"
        )

    def draw_banner(self, title: str, subtitle: str, right_meta: list[str]):
        self._rect(0, 0, self.W, 78, fill=(0.059, 0.09, 0.165))
        self._rect(0, 75, self.W, 3, fill=(0.024, 0.714, 0.831))
        # Right metadata box occupies x=[394..559], leaving x=[36..384] strictly for title/subtitle
        self._rect(self.W - self.MR - 168, 12, 168, 52, fill=(0.094, 0.141, 0.235), stroke=(0.18, 0.27, 0.39), lw=0.6)
        self._text(self.ML, 30, _pdf_clean(title)[:40], size=12.5, bold=True, color=(1, 1, 1))
        self._text(self.ML, 49, _pdf_clean(subtitle)[:58], size=8.6, color=(0.58, 0.76, 0.86))
        ry = 25
        for line in right_meta[:3]:
            self._text(self.W - self.MR - 160, ry, _pdf_clean(line)[:29], size=7.6, mono=True, color=(0.82, 0.88, 0.94))
            ry += 14
        self.y = 94.0

    def draw_kpi_row(self, cards: list[tuple[str, str, str]]):
        self.ensure_space(56)
        n = len(cards)
        gap = 8.0
        cw = (self.cw - gap * (n - 1)) / n
        for i, (lbl, val, sub) in enumerate(cards):
            x = self.ML + i * (cw + gap)
            self._rect(x, self.y, cw, 46, fill=(0.969, 0.980, 0.988), stroke=(0.82, 0.86, 0.90), lw=0.7)
            self._rect(x, self.y, 3, 46, fill=(0.024, 0.714, 0.831))
            self._text(x + 8, self.y + 13, _pdf_clean(lbl)[:20], size=6.8, bold=True, color=(0.39, 0.45, 0.55))
            self._text(x + 8, self.y + 28, _pdf_clean(val)[:19], size=9.2, bold=True, color=(0.06, 0.09, 0.17))
            self._text(x + 8, self.y + 40, _pdf_clean(sub)[:24], size=6.8, color=(0.45, 0.50, 0.58))
        self.y += 58.0

    def draw_section(self, title: str):
        self.ensure_space(28)
        self._rect(self.ML, self.y + 2, 3.5, 13, fill=(0.024, 0.714, 0.831))
        self._text(self.ML + 9, self.y + 12, _pdf_clean(title)[:74], size=10.5, bold=True, color=(0.06, 0.09, 0.17))
        self.y += 18.0
        self._line(self.ML, self.y, self.W - self.MR, self.y, color=(0.84, 0.87, 0.91), lw=0.7)
        self.y += 8.0

    def draw_kv_grid(self, items: list[tuple[str, str]], cols: int = 2):
        col_w = self.cw / cols
        row_h = 16.0
        label_offset = 94.0
        for idx in range(0, len(items), cols):
            self.ensure_space(row_h + 4)
            if (idx // cols) % 2 == 0:
                self._rect(self.ML, self.y, self.cw, row_h, fill=(0.975, 0.982, 0.990))
            for c in range(cols):
                if idx + c >= len(items):
                    break
                k, v = items[idx + c]
                x = self.ML + c * col_w + 5
                self._text(x, self.y + 11, f"{_pdf_clean(k)[:18]}:", size=7.8, bold=True, color=(0.35, 0.42, 0.52))
                max_chars = int((col_w - label_offset - 8) / 4.4)
                val_s = _pdf_clean(v)[:max(12, max_chars)]
                self._text(x + label_offset, self.y + 11, val_s, size=7.8, color=(0.09, 0.13, 0.20))
            self.y += row_h
        self.y += 8.0

    def draw_table(self, headers: list[str], rows: list[list[str]], col_widths: list[float], mono_rows: bool = False):
        hdr_h = 18.0
        row_h = 15.0

        def _draw_hdr():
            self._rect(self.ML, self.y, sum(col_widths), hdr_h, fill=(0.118, 0.161, 0.231))
            cx = self.ML + 4
            for h_txt, w in zip(headers, col_widths):
                max_c = max(3, int((w - 6) / 4.6))
                self._text(cx, self.y + 12.5, _pdf_clean(h_txt)[:max_c], size=7.6, bold=True, color=(1, 1, 1))
                cx += w
            self.y += hdr_h

        self.ensure_space(hdr_h + row_h + 6)
        _draw_hdr()
        if not rows:
            self._rect(self.ML, self.y, sum(col_widths), row_h, fill=(0.98, 0.985, 0.99), stroke=(0.88, 0.90, 0.93))
            self._text(self.ML + 8, self.y + 11, "No records available.", size=8.0, color=(0.45, 0.5, 0.58))
            self.y += row_h + 8
            return

        for r_i, row in enumerate(rows):
            if self.y + row_h > self.H - self.MB:
                self.new_page(first=False)
                _draw_hdr()
            bg = (0.97, 0.98, 0.99) if r_i % 2 == 1 else (1.0, 1.0, 1.0)
            self._rect(self.ML, self.y, sum(col_widths), row_h, fill=bg, stroke=(0.90, 0.92, 0.95), lw=0.4)
            cx = self.ML + 4
            for cell, w in zip(row, col_widths):
                max_c = max(3, int((w - 6) / (4.4 if mono_rows else 4.2)))
                self._text(cx, self.y + 10.8, _pdf_clean(cell)[:max_c], size=7.3, mono=mono_rows, color=(0.12, 0.16, 0.23))
                cx += w
            self.y += row_h
        self.y += 10.0

    def draw_text_block(self, paragraphs: list[str], box_fill=None, accent=None):
        clean_lines: list[tuple[str, bool]] = []
        for idx, para in enumerate(paragraphs):
            txt = _pdf_clean(para)
            words = txt.split(" ")
            cur = ""
            first_line = True
            for w in words:
                cand = f"{cur} {w}".strip() if cur else w
                if len(cand) > 92 and cur:
                    clean_lines.append((cur, first_line))
                    first_line = False
                    cur = w
                else:
                    cur = cand
            if cur:
                clean_lines.append((cur, first_line))
            if idx < len(paragraphs) - 1:
                clean_lines.append(("", False))
        line_h = 12.5
        need_h = max(24.0, len(clean_lines) * line_h + 14.0)
        if need_h <= (self.H - self.MT - self.MB - 20):
            self.ensure_space(need_h + 6)
        if box_fill is not None and len(clean_lines) * line_h + 14 <= (self.H - self.y - self.MB):
            bx_h = len(clean_lines) * line_h + 14.0
            self._rect(self.ML, self.y, self.cw, bx_h, fill=box_fill, stroke=(0.82, 0.87, 0.92), lw=0.6)
            if accent is not None:
                self._rect(self.ML, self.y, 3.5, bx_h, fill=accent)
            self.y += 12.0
            for ln, _ in clean_lines:
                if ln:
                    self._text(self.ML + 10, self.y, ln, size=8.4, color=(0.12, 0.16, 0.23))
                self.y += line_h
            self.y += 8.0
        else:
            for ln, _ in clean_lines:
                self.ensure_space(line_h + 4)
                if ln:
                    self._text(self.ML + 6, self.y + 9, ln, size=8.4, color=(0.12, 0.16, 0.23))
                self.y += line_h
            self.y += 6.0

    def draw_bar_chart(self, title: str, bars: list[tuple[str, float, str, tuple[float, float, float]]], max_val: float | None = None):
        row_h = 18.0
        chart_h = 26.0 + max(1, len(bars)) * row_h + 10.0
        self.ensure_space(chart_h + 8)
        self._rect(self.ML, self.y, self.cw, chart_h, fill=(0.978, 0.985, 0.994), stroke=(0.84, 0.88, 0.92), lw=0.6)
        self._text(self.ML + 10, self.y + 15, _pdf_clean(title)[:68], size=8.6, bold=True, color=(0.06, 0.09, 0.17))
        if not bars:
            self._text(self.ML + 12, self.y + 34, "No recorded categorical data for this period.", size=8.0, color=(0.45, 0.50, 0.58))
            self.y += chart_h + 8.0
            return
        top_max = max_val if (max_val and max_val > 0) else max((float(b[1]) for b in bars), default=1.0)
        if top_max <= 0:
            top_max = 1.0
        lbl_w = 88.0
        val_w = 78.0
        bar_x = self.ML + lbl_w + 10.0
        bar_max_w = max(60.0, self.cw - lbl_w - val_w - 24.0)
        cy = self.y + 26.0
        for label, val, val_text, rgb in bars:
            frac = max(0.0, min(1.0, float(val) / top_max))
            self._text(self.ML + 10, cy + 10.5, _pdf_clean(label)[:16], size=7.8, bold=True, mono=True, color=(0.20, 0.26, 0.36))
            self._rect(bar_x, cy + 2.5, bar_max_w, 10.0, fill=(0.90, 0.93, 0.96))
            if frac > 0:
                self._rect(bar_x, cy + 2.5, max(2.5, bar_max_w * frac), 10.0, fill=rgb)
            self._text(bar_x + bar_max_w + 8.0, cy + 10.5, _pdf_clean(val_text)[:18], size=7.6, mono=True, color=(0.12, 0.16, 0.23))
            cy += row_h
        self.y += chart_h + 8.0

    def draw_line_chart(self, title: str, series_list: list[tuple[str, list[tuple[float, float]], tuple[float, float, float]]], x_labels: tuple[str, str, str], y_unit_label: str = "0% - 100% Scale"):
        chart_h = 152.0
        self.ensure_space(chart_h + 8)
        self._rect(self.ML, self.y, self.cw, chart_h, fill=(0.978, 0.985, 0.994), stroke=(0.84, 0.88, 0.92), lw=0.6)
        self._text(self.ML + 10, self.y + 14, _pdf_clean(title)[:56], size=8.6, bold=True, color=(0.06, 0.09, 0.17))
        self._text(self.W - self.MR - 115, self.y + 14, _pdf_clean(y_unit_label)[:24], size=7.2, mono=True, color=(0.45, 0.50, 0.58))

        gx = self.ML + 36.0
        gy_top = self.y + 26.0
        gw = self.cw - 48.0
        gh = 84.0
        gy_bot = gy_top + gh

        self._rect(gx, gy_top, gw, gh, fill=(1.0, 1.0, 1.0), stroke=(0.82, 0.86, 0.91), lw=0.6)
        for frac, lbl in ((0.0, "0%"), (0.25, "25%"), (0.5, "50%"), (0.75, "75%"), (1.0, "100%")):
            yy = gy_bot - frac * gh
            self._line(gx, yy, gx + gw, yy, color=(0.91, 0.93, 0.96), lw=0.5)
            self._text(self.ML + 8, yy + 3, lbl, size=6.8, mono=True, color=(0.45, 0.50, 0.58))

        has_any = any(len(pts) >= 2 for _, pts, _ in series_list)
        if not has_any:
            self._text(gx + 16, gy_top + gh * 0.5 + 3, "Insufficient timestamped telemetry samples (<2 points) to plot trend curves.", size=8.0, color=(0.45, 0.50, 0.58))
        else:
            for _, pts, rgb in series_list:
                if len(pts) < 2:
                    continue
                cmds = [f"q 1.25 w {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG"]
                for i, (px_n, py_n) in enumerate(pts):
                    px = gx + max(0.0, min(1.0, px_n)) * gw
                    py = gy_bot - max(0.0, min(1.0, py_n)) * gh
                    op = "m" if i == 0 else "l"
                    cmds.append(f"{px:.2f} {self._py(py):.2f} {op}")
                cmds.append("S Q")
                self._cmd(" ".join(cmds))

        # X-axis timestamps & Legend
        self._text(gx, gy_bot + 11, _pdf_clean(x_labels[0])[:12], size=6.8, mono=True, color=(0.40, 0.46, 0.55))
        self._text(gx + gw * 0.44, gy_bot + 11, _pdf_clean(x_labels[1])[:12], size=6.8, mono=True, color=(0.40, 0.46, 0.55))
        self._text(gx + gw - 42, gy_bot + 11, _pdf_clean(x_labels[2])[:12], size=6.8, mono=True, color=(0.40, 0.46, 0.55))

        lx = gx
        ly = gy_bot + 24
        for s_lbl, _, rgb in series_list:
            self._rect(lx, ly - 6, 8, 5, fill=rgb)
            self._text(lx + 11, ly - 1, _pdf_clean(s_lbl)[:24], size=7.2, bold=True, color=(0.15, 0.20, 0.28))
            lx += max(95.0, min(145.0, len(s_lbl) * 4.5 + 24.0))

        self.y += chart_h + 8.0

    def build(self) -> bytes:
        total = len(self.pages)
        for idx, page_cmds in enumerate(self.pages, start=1):
            y_ft = self.H - 22.0
            self._cmd(
                f"q 0.5 w 0.85 0.88 0.92 RG {self.ML:.2f} {self._py(y_ft - 10):.2f} m "
                f"{self.W - self.MR:.2f} {self._py(y_ft - 10):.2f} l S Q"
            )
            ft_l = f"Aegis Rover Command (GloveDrive)  |  Generated: {self.generated_str}"
            ft_r = f"Page {idx} of {total}"
            page_cmds.append(
                f"BT /F1 7.5 Tf 0.45 0.50 0.58 rg 1 0 0 1 {self.ML:.2f} {self._py(y_ft):.2f} Tm ({_pdf_esc(ft_l)}) Tj ET"
            )
            page_cmds.append(
                f"BT /F1 7.5 Tf 0.45 0.50 0.58 rg 1 0 0 1 {self.W - self.MR - 52:.2f} {self._py(y_ft):.2f} Tm ({_pdf_esc(ft_r)}) Tj ET"
            )

        objs: list[bytes] = []
        # 1: Catalog, 2: Pages, 3-5: Standard Type1 Fonts
        page_obj_nums = [6 + i * 2 for i in range(total)]
        kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
        objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {total} >>".encode("ascii"))
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")

        for i, cmds in enumerate(self.pages):
            p_num = 6 + i * 2
            c_num = p_num + 1
            stream = "\n".join(cmds).encode("latin-1", "replace")
            objs.append(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.W:.2f} {self.H:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents {c_num} 0 R >>".encode("ascii")
            )
            objs.append(
                f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
            )

        buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for idx, obj in enumerate(objs, start=1):
            offsets.append(len(buf))
            buf.extend(f"{idx} 0 obj\n".encode("ascii"))
            buf.extend(obj)
            buf.extend(b"\nendobj\n")

        xref_pos = len(buf)
        buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets[1:]:
            buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        buf.extend(
            f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(buf)


def _session_kv_pairs(sess: dict) -> list[tuple[str, str]]:
    sm = sess.get("summary") or {}
    dirs = ", ".join(f"{k}({v})" for k, v in (sm.get("directions") or {}).items()) or "None"
    cmds = ", ".join(f"{k}({v})" for k, v in (sm.get("commands") or {}).items()) or "None"
    s_modes = ", ".join(f"{k}({v})" for k, v in (sm.get("servo_modes") or {}).items()) or "None"
    g_states = ", ".join(f"{k}({v})" for k, v in (sm.get("gas_states") or {}).items()) or "Normal"
    return [
        ("Session ID", sess.get("session_uid", "--")),
        ("Vehicle Unit", sess.get("device_id", UNIT)),
        ("Car ON (Start)", sess.get("started_local", "--")),
        ("Car OFF (End)", sess.get("ended_local", "--")),
        ("Total Duration", sess.get("duration_text", "--")),
        ("ON / OFF Events", f"{sess.get('on_reason', '--')} / {sess.get('off_reason', '--')}"),
        ("Motor A Speed", _fmt_stat_triplet(sm.get("speed_a"), "%", 0)),
        ("Motor B Speed", _fmt_stat_triplet(sm.get("speed_b"), "%", 0)),
        ("Servo Angle", _fmt_stat_triplet(sm.get("servo_angle"), "deg", 0)),
        ("Servo Modes", s_modes),
        ("Ultrasonic Dist", _fmt_stat_triplet(sm.get("front_dist_cm"), "cm", 0)),
        ("Stop Threshold", _fmt_stat_triplet(sm.get("stop_cm"), "cm", 0)),
        ("Temperature", _fmt_stat_triplet(sm.get("temp_c"), "C", 1)),
        ("Humidity", _fmt_stat_triplet(sm.get("humidity_pct"), "%", 1)),
        ("MQ Gas ADC", _fmt_stat_triplet(sm.get("gas_raw"), "ADC", 0)),
        ("Gas States", g_states),
        ("Wi-Fi RSSI", _fmt_stat_triplet(sm.get("rssi_dbm"), "dBm", 0)),
        ("Hazard Score", _fmt_stat_triplet(sm.get("hazard_score"), "/100", 0)),
        ("Obstacle Blocks", f"{sm.get('blocked_events', 0)} events | E-Stop: {sm.get('estop_events', 0)}"),
        ("Telemetry Samples", f"{sm.get('sample_count', 0)} packets logged"),
        ("Directions Used", dirs),
        ("Glove Commands", cmds),
    ]


def _sample_rows_for_pdf(samples: list[dict], max_rows: int = 80) -> list[list[str]]:
    if not samples:
        return []
    if len(samples) > max_rows:
        step = len(samples) / max_rows
        chosen = [samples[int(i * step)] for i in range(max_rows - 1)] + [samples[-1]]
    else:
        chosen = samples
    rows = []
    for sp in chosen:
        dist_v = sp.get("dist_cm")
        dist_s = f"{dist_v}cm" if dist_v is not None and dist_v < 999 else "--"
        t_s = f"{sp['temp_c']:.1f}C" if sp.get("temp_c") is not None else "--"
        h_s = f"{sp['hum_pct']:.0f}%" if sp.get("hum_pct") is not None else "--"
        rows.append([
            _fmt_time_local(sp.get("t")),
            sp.get("dir", "--")[:7],
            f"{sp.get('speed_a', 0)}/{sp.get('speed_b', 0)}%",
            f"{sp.get('servo', '--')}d",
            f"{dist_s}/{sp.get('stop_cm', '--')}",
            t_s,
            h_s,
            str(sp.get("gas_raw", "--")),
            str(sp.get("rssi", "--")),
            str(sp.get("hazard", "--")),
        ])
    return rows


def _build_daily_pdf(daily: dict) -> bytes:
    date_str = daily["date"]
    pdf = PDFReportBuilder(
        "AEGIS ROVER COMMAND - DAILY VEHICLE REPORT",
        f"Date: {date_str} | Unit: {daily['device_id']}",
    )
    pdf.draw_banner(
        "AEGIS ROVER - DAILY VEHICLE SESSION REPORT",
        f"Car ON/OFF Activity, Duration & Full Telemetry Summary  ({date_str})",
        [f"Unit: {daily['device_id']}", f"Date: {date_str}", f"Generated: {_fmt_time_local(time.time())}"],
    )
    pdf.draw_kpi_row([
        ("CAR ON / OFF CYCLES", f"{daily['on_count']} ON / {daily['off_count']} OFF", "Recorded power cycles"),
        ("TOTAL ACTIVE TIME", daily["total_duration_text"], f"{daily['total_duration_s']} s total"),
        ("FIRST ON -> LAST OFF", f"{daily['first_on_local']} - {daily['last_off_local']}", "Daily active window"),
        ("CURRENT STATUS", "ONLINE (LIVE)" if daily["active_now"] else "OFFLINE", f"{len(daily['sessions'])} session(s)"),
    ])

    sessions_chrono = list(reversed(daily["sessions"]))
    pdf.draw_section(f"Session Timeline Overview ({len(sessions_chrono)} Sessions)")
    overview_rows = []
    for idx, s in enumerate(sessions_chrono, start=1):
        sm = s.get("summary") or {}
        sp_a = _stat_avg(sm.get("speed_a"), 0)
        sp_b = _stat_avg(sm.get("speed_b"), 0)
        srv = sm.get("servo_angle") or {}
        dst = sm.get("front_dist_cm") or {}
        gas = sm.get("gas_raw") or {}
        overview_rows.append([
            str(idx),
            "LIVE" if s["is_active"] else "DONE",
            s["started_time"],
            s["ended_time"],
            s["duration_text"],
            f"{int(sp_a) if sp_a is not None else 0}/{int(sp_b) if sp_b is not None else 0}%",
            f"{int(srv['min'])}-{int(srv['max'])}d" if srv.get("count") else "--",
            f"{int(dst['min'])}cm" if dst.get("count") else "--",
            f"{int(gas['max'])}" if gas.get("count") else "--",
        ])
    pdf.draw_table(
        ["#", "Stat", "Car ON", "Car OFF", "Duration", "Avg Spd", "Servo", "MinDist", "MaxGas"],
        overview_rows,
        [24, 38, 60, 60, 66, 62, 66, 66, 81],
        mono_rows=True,
    )

    for idx, s in enumerate(sessions_chrono, start=1):
        pdf.draw_section(f"Session #{idx} ({s['session_uid']}) - {s['started_local']} to {s['ended_local']}")
        pdf.draw_kv_grid(_session_kv_pairs(s), cols=2)
        s_alerts = (s.get("summary") or {}).get("alerts") or []
        if s_alerts:
            pdf.draw_table(
                ["Time", "Severity", "Source", "Alert Message"],
                [[_fmt_time_local(a.get("t")), a.get("severity", ""), a.get("source", ""), a.get("message", "")] for a in s_alerts[:15]],
                [65, 65, 65, 328],
            )
        sample_rows = _sample_rows_for_pdf(s.get("samples") or [], max_rows=30)
        if sample_rows:
            pdf.draw_table(
                ["Time", "Dir", "Spd A/B", "Srv", "Dist/Stop", "Temp", "Hum", "Gas", "RSSI", "Haz"],
                sample_rows,
                [56, 54, 58, 42, 70, 48, 42, 52, 50, 51],
                mono_rows=True,
            )

    return pdf.build()


def _build_session_pdf(sess: dict) -> bytes:
    sm = sess.get("summary") or {}
    pdf = PDFReportBuilder(
        f"VEHICLE SESSION REPORT - {sess['session_uid']}",
        f"Unit: {sess['device_id']} | {sess['started_local']}",
    )
    pdf.draw_banner(
        "AEGIS ROVER - SESSION TELEMETRY REPORT",
        f"Session ID: {sess['session_uid']}  |  Car ON: {sess['started_local']}",
        [f"Unit: {sess['device_id']}", f"Duration: {sess['duration_text']}", f"Status: {'ACTIVE' if sess['is_active'] else 'COMPLETED'}"],
    )
    sp_a = _stat_avg(sm.get("speed_a"), 0)
    sp_b = _stat_avg(sm.get("speed_b"), 0)
    hz_mx = (sm.get("hazard_score") or {}).get("max")
    pdf.draw_kpi_row([
        ("CAR ON TIMESTAMP", sess["started_time"], sess["started_local"][:10]),
        ("CAR OFF TIMESTAMP", sess["ended_time"], sess.get("off_reason") or "Active"),
        ("SESSION DURATION", sess["duration_text"], f"{sess['duration_s']} s"),
        ("AVG SPEED / PEAK HAZ", f"{int(sp_a or 0)}% / {int(sp_b or 0)}%", f"Peak Hazard: {int(hz_mx) if hz_mx is not None else 0}/100"),
    ])

    pdf.draw_section("Session Summary, Actuators & Sensor Metrics")
    pdf.draw_kv_grid(_session_kv_pairs(sess), cols=2)

    s_alerts = sm.get("alerts") or []
    if s_alerts:
        pdf.draw_section(f"Safety Alerts Recorded ({len(s_alerts)})")
        pdf.draw_table(
            ["Time", "Severity", "Source", "Alert Message"],
            [[_fmt_time_local(a.get("t")), a.get("severity", ""), a.get("source", ""), a.get("message", "")] for a in s_alerts],
            [65, 65, 65, 328],
        )

    samples = sess.get("samples") or []
    pdf.draw_section(f"Telemetry Timeline ({len(samples)} Samples Captured)")
    pdf.draw_table(
        ["Time", "Dir", "Spd A/B", "Srv", "Dist/Stop", "Temp", "Hum", "Gas", "RSSI", "Haz"],
        _sample_rows_for_pdf(samples, max_rows=140),
        [56, 54, 58, 42, 70, 48, 42, 52, 50, 51],
        mono_rows=True,
    )
    return pdf.build()


def _merge_stat_dicts(dicts: list[dict]) -> dict:
    out = _new_stat()
    for st in dicts:
        if not isinstance(st, dict) or not st.get("count"):
            continue
        out["count"] += int(st["count"])
        out["sum"] += float(st.get("sum") or 0.0)
        mn = st.get("min")
        mx = st.get("max")
        if mn is not None:
            out["min"] = mn if out["min"] is None else min(out["min"], mn)
        if mx is not None:
            out["max"] = mx if out["max"] is None else max(out["max"], mx)
        if st.get("last") is not None:
            out["last"] = st["last"]
    return out


def _analyze_report_data(daily: dict, session_uid: str | None = None) -> tuple[dict, dict]:
    all_sessions = daily.get("sessions") or []
    if session_uid:
        sessions = [s for s in all_sessions if s.get("session_uid") == session_uid]
        scope_label = f"Session {session_uid}"
    else:
        sessions = all_sessions
        scope_label = f"Full Daily Report ({len(all_sessions)} Sessions)"

    if not sessions:
        return {**daily, "sessions": [], "on_count": 0, "off_count": 0, "total_duration_s": 0.0, "total_duration_text": "00m 00s", "first_on_local": "--", "last_off_local": "--", "active_now": False}, {
            "has_data": False,
            "scope_label": scope_label,
            "findings": [],
            "conclusion": "No recorded telemetry sessions matched the selected date.",
        }

    # Chronological order oldest -> newest for consistent trends & window calc
    sessions_chrono = list(reversed(sessions))
    if session_uid:
        s0 = sessions_chrono[0]
        scoped = {
            **daily,
            "sessions": sessions,
            "on_count": 1,
            "off_count": 0 if s0.get("is_active") else 1,
            "total_duration_s": s0.get("duration_s", 0.0),
            "total_duration_text": s0.get("duration_text", "00m 00s"),
            "first_on_local": s0.get("started_time", "--"),
            "last_off_local": "ACTIVE NOW" if s0.get("is_active") else s0.get("ended_time", "--"),
            "active_now": bool(s0.get("is_active")),
        }
    else:
        scoped = daily

    summaries = [s.get("summary") or {} for s in sessions_chrono]
    m_speed_a = _merge_stat_dicts([sm.get("speed_a") for sm in summaries])
    m_speed_b = _merge_stat_dicts([sm.get("speed_b") for sm in summaries])
    m_servo = _merge_stat_dicts([sm.get("servo_angle") for sm in summaries])
    m_dist = _merge_stat_dicts([sm.get("front_dist_cm") for sm in summaries])
    m_temp = _merge_stat_dicts([sm.get("temp_c") for sm in summaries])
    m_hum = _merge_stat_dicts([sm.get("humidity_pct") for sm in summaries])
    m_gas = _merge_stat_dicts([sm.get("gas_raw") for sm in summaries])
    m_rssi = _merge_stat_dicts([sm.get("rssi_dbm") for sm in summaries])
    m_haz = _merge_stat_dicts([sm.get("hazard_score") for sm in summaries])

    total_samples = sum(int(sm.get("sample_count") or 0) for sm in summaries)
    blocked_total = sum(int(sm.get("blocked_events") or 0) for sm in summaries)
    estop_total = sum(int(sm.get("estop_events") or 0) for sm in summaries)
    glove_hits = sum(int(sm.get("glove_link_hits") or 0) for sm in summaries)

    dir_counts: dict[str, int] = {}
    gas_state_counts: dict[str, int] = {}
    all_alerts: list[dict] = []
    merged_samples: list[dict] = []
    for s in sessions_chrono:
        sm = s.get("summary") or {}
        for k, v in (sm.get("directions") or {}).items():
            dir_counts[k] = dir_counts.get(k, 0) + int(v or 0)
        for k, v in (sm.get("gas_states") or {}).items():
            gas_state_counts[k] = gas_state_counts.get(k, 0) + int(v or 0)
        for a in (sm.get("alerts") or []):
            all_alerts.append(a)
        for sp in (s.get("samples") or []):
            merged_samples.append(sp)

    merged_samples.sort(key=lambda sp: float(sp.get("t") or 0.0))
    all_alerts.sort(key=lambda a: float(a.get("t") or 0.0))

    sev_counts = {"CRITICAL": 0, "ELEVATED": 0, "INFO": 0}
    for a in all_alerts:
        sv = str(a.get("severity") or "INFO").upper()
        sev_counts[sv] = sev_counts.get(sv, 0) + 1

    dir_total = sum(dir_counts.values())
    active_moves = sum(cnt for d, cnt in dir_counts.items() if d not in ("STOP", "IDLE", "NONE", "UNKNOWN"))
    active_pct = round((active_moves / dir_total) * 100.0, 1) if dir_total else 0.0
    dominant_dir = max(dir_counts.items(), key=lambda kv: kv[1])[0] if dir_counts else "N/A"

    avg_a = _stat_avg(m_speed_a, 1)
    avg_b = _stat_avg(m_speed_b, 1)
    avg_temp = _stat_avg(m_temp, 1)
    avg_hum = _stat_avg(m_hum, 1)
    avg_gas = _stat_avg(m_gas, 0)
    avg_dist = _stat_avg(m_dist, 1)
    avg_rssi = _stat_avg(m_rssi, 0)
    avg_haz = _stat_avg(m_haz, 1)

    # Derive real engineering findings strictly from recorded data
    findings = []
    findings.append(
        f"Power & Uptime: {scoped['on_count']} ON cycle(s) logged on {scoped['date']} for a total active time of "
        f"{scoped['total_duration_text']} ({total_samples} telemetry sample packets recorded)."
    )
    if dir_total > 0:
        findings.append(
            f"Motion Profile: Active driving vectors accounted for {active_pct}% of {dir_total} packets; "
            f"most frequent vector was {dominant_dir} ({dir_counts.get(dominant_dir, 0)} packets). "
            f"Average motor power limits were A={avg_a if avg_a is not None else '--'}%, B={avg_b if avg_b is not None else '--'}%."
        )
    if m_temp["count"] or m_gas["count"]:
        gas_peak = int(round(m_gas["max"])) if m_gas.get("max") is not None else "--"
        danger_n = gas_state_counts.get("DANGER", 0)
        warn_n = gas_state_counts.get("Warning", 0)
        findings.append(
            f"Environment & Air Quality: Temp averaged {avg_temp if avg_temp is not None else '--'} deg C "
            f"(max {m_temp['max']:.1f} deg C), humidity {avg_hum if avg_hum is not None else '--'}%. "
            f"MQ Gas peaked at {gas_peak} ADC (Warning={warn_n}, DANGER={danger_n} packets)."
            if m_temp["count"]
            else f"Air Quality: MQ Gas averaged {int(avg_gas) if avg_gas is not None else '--'} ADC "
                 f"(peak {gas_peak} ADC; Warning={warn_n}, DANGER={danger_n} packets)."
        )
    dist_txt = f"{int(round(m_dist['min']))} cm (avg {avg_dist} cm)" if m_dist["count"] else "not recorded"
    findings.append(
        f"Safety & Obstacles: Ultrasonic minimum clearance was {dist_txt}; "
        f"collision interlock blocked forward motion {blocked_total} time(s), E-STOP engaged {estop_total} time(s), "
        f"total alerts={len(all_alerts)} (CRITICAL={sev_counts['CRITICAL']}, ELEVATED={sev_counts['ELEVATED']})."
    )
    if m_rssi["count"]:
        rssi_q = "Strong" if avg_rssi >= -65 else ("Moderate" if avg_rssi >= -76 else "Weak")
        findings.append(
            f"RF Link & Control: Wi-Fi signal averaged {int(round(avg_rssi))} dBm ({rssi_q}, min {int(round(m_rssi['min']))} dBm); "
            f"ESP-NOW glove link was active during {glove_hits}/{max(1, total_samples)} sampled ticks."
        )

    # Concise factual conclusion
    if sev_counts["CRITICAL"] > 0 or gas_state_counts.get("DANGER", 0) > 0:
        posture = "Attention Required (critical hazard or E-STOP alert recorded)"
    elif blocked_total > 0 or sev_counts["ELEVATED"] > 0:
        posture = "Nominal with Safety Interlocks Triggered (obstacle/caution events handled)"
    else:
        posture = "Clean & Safe Operation (no critical hazards recorded)"

    peak_haz = int(round(m_haz["max"])) if m_haz.get("max") is not None else 0
    conclusion = (
        f"Overall status for {scoped['date']} ({scope_label}): {posture}. "
        f"Total runtime was {scoped['total_duration_text']} across {scoped['on_count']} session(s) with peak hazard score {peak_haz}/100."
    )

    # Build chart-ready normalized time-series & bars from real samples
    trend_samples = merged_samples
    if len(trend_samples) > 60:
        step = len(trend_samples) / 60
        trend_samples = [trend_samples[int(i * step)] for i in range(59)] + [trend_samples[-1]]

    return scoped, {
        "has_data": True,
        "scope_label": scope_label,
        "session_uid": session_uid,
        "total_samples": total_samples,
        "blocked_events": blocked_total,
        "estop_events": estop_total,
        "glove_link_hits": glove_hits,
        "total_alerts": len(all_alerts),
        "severity_counts": sev_counts,
        "direction_counts": dir_counts,
        "active_drive_pct": active_pct,
        "dominant_direction": dominant_dir,
        "gas_state_counts": gas_state_counts,
        "metrics": {
            "speed_a_avg": avg_a,
            "speed_b_avg": avg_b,
            "temp_c": _fmt_stat_triplet(m_temp, "C", 1),
            "humidity_pct": _fmt_stat_triplet(m_hum, "%", 1),
            "gas_raw": _fmt_stat_triplet(m_gas, "ADC", 0),
            "front_dist_cm": _fmt_stat_triplet(m_dist, "cm", 0),
            "rssi_dbm": _fmt_stat_triplet(m_rssi, "dBm", 0),
            "hazard_score": _fmt_stat_triplet(m_haz, "/100", 0),
            "hazard_avg": avg_haz,
            "gas_peak": int(round(m_gas["max"])) if m_gas.get("max") is not None else None,
            "dist_min": int(round(m_dist["min"])) if m_dist.get("min") is not None else None,
        },
        "findings": findings,
        "conclusion": conclusion,
        "alerts": all_alerts,
        "trend_samples": trend_samples,
        "sessions_chrono": sessions_chrono,
    }


def _build_analysis_report_pdf(scoped: dict, analysis: dict) -> bytes:
    date_str = scoped["date"]
    pdf = PDFReportBuilder(
        "AEGIS ROVER COMMAND - TELEMETRY & ANALYSIS REPORT",
        f"Date: {date_str} | {analysis['scope_label']}",
    )
    pdf.draw_banner(
        "AEGIS ROVER - TELEMETRY & ANALYSIS REPORT",
        f"{analysis['scope_label']}  |  Unit: {scoped['device_id']}",
        [f"Unit: {scoped['device_id']}", f"Date: {date_str}", f"Generated: {_fmt_time_local(time.time())}"],
    )
    m = analysis["metrics"]
    pdf.draw_kpi_row([
        ("CAR ON / OFF CYCLES", f"{scoped['on_count']} ON / {scoped['off_count']} OFF", "Selected DB scope"),
        ("TOTAL ACTIVE TIME", scoped["total_duration_text"], f"{analysis['total_samples']} telemetry pts"),
        ("AVG MOTOR / DRIVE", f"{int(round(m['speed_a_avg'] or 0))}% / {int(round(m['speed_b_avg'] or 0))}%", f"Active drive: {analysis['active_drive_pct']}%"),
        ("SAFETY / PEAK HAZ", f"{analysis['total_alerts']} Alerts", f"Blocks: {analysis['blocked_events']} | Peak Haz: {m['hazard_score']}"),
    ])

    # 1. Visualizations derived strictly from recorded DB data
    pdf.draw_section("Telemetry Analysis & Data Visualizations")
    dir_counts = analysis["direction_counts"]
    dir_total = max(1, sum(dir_counts.values()))
    dir_palette = {
        "FORWARD": (0.024, 0.714, 0.831),
        "BACKWARD": (0.937, 0.267, 0.267),
        "LEFT": (0.231, 0.510, 0.965),
        "RIGHT": (0.545, 0.361, 0.965),
        "STOP": (0.392, 0.455, 0.545),
        "IDLE": (0.392, 0.455, 0.545),
    }
    dir_bars = [
        (lbl, float(cnt), f"{cnt} ({(cnt / dir_total) * 100:.1f}%)", dir_palette.get(lbl, (0.063, 0.725, 0.506)))
        for lbl, cnt in sorted(dir_counts.items(), key=lambda kv: kv[1], reverse=True)
    ]
    pdf.draw_bar_chart("Drive Vector Distribution (Recorded Direction Packets)", dir_bars, max_val=float(max((b[1] for b in dir_bars), default=1.0)))

    sess_chrono = analysis.get("sessions_chrono") or []
    if len(sess_chrono) >= 2:
        dur_bars = [
            (
                f"#{idx} {s['started_time'][:8]}",
                float(s.get("duration_s") or 0.0),
                f"{s.get('duration_text', '0s')} ({(s.get('summary') or {}).get('sample_count', 0)} pts)",
                (0.063, 0.725, 0.506) if s.get("is_active") else (0.024, 0.714, 0.831),
            )
            for idx, s in enumerate(sess_chrono[:10], start=1)
        ]
        pdf.draw_bar_chart("Session Duration Comparison Across Power Cycles", dur_bars)

    t_samples = analysis.get("trend_samples") or []
    if len(t_samples) >= 2:
        t0 = float(t_samples[0].get("t") or 0.0)
        t1 = float(t_samples[-1].get("t") or t0)
        span = max(1e-3, t1 - t0)
        spd_pts, haz_pts, gas_pts, dst_pts = [], [], [], []
        for idx, sp in enumerate(t_samples):
            xn = ((float(sp.get("t") or t0) - t0) / span) if t1 > t0 else (idx / max(1, len(t_samples) - 1))
            spd_avg = ((float(sp.get("speed_a") or 0) + float(sp.get("speed_b") or 0)) / 2.0) / 100.0
            haz_n = float(sp.get("hazard") or 0) / 100.0
            gas_n = float(sp.get("gas_raw") or 0) / 4095.0
            d_raw = sp.get("dist_cm")
            dst_n = (min(float(d_raw), 200.0) / 200.0) if (d_raw is not None and float(d_raw) < 999) else 1.0
            spd_pts.append((xn, spd_avg))
            haz_pts.append((xn, haz_n))
            gas_pts.append((xn, gas_n))
            dst_pts.append((xn, dst_n))
        mid_t = _fmt_time_local(t_samples[len(t_samples) // 2].get("t"))
        x_lbls = (_fmt_time_local(t0), mid_t, _fmt_time_local(t1))
        pdf.draw_line_chart(
            f"Recorded Telemetry Trend ({len(t_samples)} Sampled Points)",
            [
                ("Motor Avg (%)", spd_pts, (0.024, 0.714, 0.831)),
                ("Hazard (/100)", haz_pts, (0.937, 0.267, 0.267)),
                ("Gas (ADC/4095)", gas_pts, (0.961, 0.620, 0.043)),
                ("Sonar (cm/200)", dst_pts, (0.063, 0.725, 0.506)),
            ],
            x_lbls,
        )
    else:
        pdf.draw_line_chart("Recorded Telemetry Trend", [], ("--", "--", "--"))

    # 2. Analytical Aggregates & Insights
    pdf.draw_section("Aggregated Sensor & Operational Metrics")
    pdf.draw_kv_grid([
        ("Operational Window", f"{scoped['first_on_local']} -> {scoped['last_off_local']}"),
        ("Dominant Direction", f"{analysis['dominant_direction']} ({analysis['active_drive_pct']}% moving)"),
        ("Temperature (DHT11)", m["temp_c"]),
        ("Humidity (DHT11)", m["humidity_pct"]),
        ("MQ Gas ADC", m["gas_raw"]),
        ("Ultrasonic Clearance", m["front_dist_cm"]),
        ("Wi-Fi Signal RSSI", m["rssi_dbm"]),
        ("Hazard Score", m["hazard_score"]),
        ("Safety Events", f"Blocked: {analysis['blocked_events']} | E-STOP: {analysis['estop_events']}"),
        ("Alert Severity", f"CRIT={analysis['severity_counts']['CRITICAL']} ELEV={analysis['severity_counts']['ELEVATED']} INFO={analysis['severity_counts']['INFO']}"),
    ], cols=2)

    pdf.draw_section("Detailed Findings & Conclusion")
    pdf.draw_text_block(
        [f"* {f}" for f in analysis["findings"]] + [f"CONCLUSION: {analysis['conclusion']}"],
        box_fill=(0.969, 0.980, 0.988),
        accent=(0.024, 0.714, 0.831),
    )

    # 3. Existing Database Report Data (Sessions, Alerts, Telemetry Samples)
    pdf.draw_section(f"Existing Session Timeline Data ({len(sess_chrono)} Session(s))")
    overview_rows = []
    for idx, s in enumerate(sess_chrono, start=1):
        sm = s.get("summary") or {}
        sp_a = _stat_avg(sm.get("speed_a"), 0)
        sp_b = _stat_avg(sm.get("speed_b"), 0)
        srv = sm.get("servo_angle") or {}
        dst = sm.get("front_dist_cm") or {}
        gas = sm.get("gas_raw") or {}
        overview_rows.append([
            str(idx),
            "LIVE" if s["is_active"] else "DONE",
            s["started_time"],
            s["ended_time"],
            s["duration_text"],
            f"{int(sp_a) if sp_a is not None else 0}/{int(sp_b) if sp_b is not None else 0}%",
            f"{int(srv['min'])}-{int(srv['max'])}d" if srv.get("count") else "--",
            f"{int(dst['min'])}cm" if dst.get("count") else "--",
            f"{int(gas['max'])}" if gas.get("count") else "--",
        ])
    pdf.draw_table(
        ["#", "Stat", "Car ON", "Car OFF", "Duration", "Avg Spd", "Servo", "MinDist", "MaxGas"],
        overview_rows,
        [24, 38, 60, 60, 66, 62, 66, 66, 81],
        mono_rows=True,
    )

    for idx, s in enumerate(sess_chrono, start=1):
        pdf.draw_section(f"Session #{idx} ({s['session_uid']}) - {s['started_local']} to {s['ended_local']}")
        pdf.draw_kv_grid(_session_kv_pairs(s), cols=2)
        s_alerts = (s.get("summary") or {}).get("alerts") or []
        if s_alerts:
            pdf.draw_table(
                ["Time", "Severity", "Source", "Alert Message"],
                [[_fmt_time_local(a.get("t")), a.get("severity", ""), a.get("source", ""), a.get("message", "")] for a in s_alerts[:15]],
                [65, 65, 65, 328],
            )
        sample_rows = _sample_rows_for_pdf(s.get("samples") or [], max_rows=35)
        if sample_rows:
            pdf.draw_table(
                ["Time", "Dir", "Spd A/B", "Srv", "Dist/Stop", "Temp", "Hum", "Gas", "RSSI", "Haz"],
                sample_rows,
                [56, 54, 58, 42, 70, 48, 42, 52, 50, 51],
                mono_rows=True,
            )

    return pdf.build()


@app.get("/api/reports/preview")
async def api_report_preview(
    date: str | None = Query(default=None),
    session_uid: str | None = Query(default=None),
    _auth: dict = Depends(require_auth),
):
    daily = await _get_daily_sessions_payload(date, include_samples=True)
    suid = (session_uid or "").strip() or None
    scoped, analysis = _analyze_report_data(daily, session_uid=suid)
    compact_sessions = [
        {
            "session_uid": s["session_uid"],
            "started_local": s["started_local"],
            "ended_local": s["ended_local"],
            "started_time": s["started_time"],
            "ended_time": s["ended_time"],
            "duration_s": s["duration_s"],
            "duration_text": s["duration_text"],
            "is_active": s["is_active"],
            "sample_count": (s.get("summary") or {}).get("sample_count", 0),
        }
        for s in daily.get("sessions", [])
    ]
    return {
        "date": daily["date"],
        "device_id": daily["device_id"],
        "has_data": analysis["has_data"],
        "selected_session_uid": suid,
        "scope_label": analysis["scope_label"],
        "on_count": scoped["on_count"],
        "off_count": scoped["off_count"],
        "total_duration_s": scoped["total_duration_s"],
        "total_duration_text": scoped["total_duration_text"],
        "first_on_local": scoped["first_on_local"],
        "last_off_local": scoped["last_off_local"],
        "active_now": scoped["active_now"],
        "available_sessions": compact_sessions,
        "analysis": {
            "total_samples": analysis.get("total_samples", 0),
            "blocked_events": analysis.get("blocked_events", 0),
            "estop_events": analysis.get("estop_events", 0),
            "total_alerts": analysis.get("total_alerts", 0),
            "severity_counts": analysis.get("severity_counts", {}),
            "direction_counts": analysis.get("direction_counts", {}),
            "active_drive_pct": analysis.get("active_drive_pct", 0.0),
            "dominant_direction": analysis.get("dominant_direction", "--"),
            "metrics": analysis.get("metrics", {}),
            "findings": analysis.get("findings", []),
            "conclusion": analysis.get("conclusion", ""),
        },
        "email_configured": bool(RESEND_API_KEY and EMAIL_FROM),
    }


@app.get("/api/reports/analysis.pdf")
async def api_report_analysis_pdf(
    date: str | None = Query(default=None),
    session_uid: str | None = Query(default=None),
    _auth: dict = Depends(require_auth),
):
    daily = await _get_daily_sessions_payload(date, include_samples=True)
    suid = (session_uid or "").strip() or None
    scoped, analysis = _analyze_report_data(daily, session_uid=suid)
    if not analysis.get("has_data"):
        raise HTTPException(404, f"No saved report data found in database for {daily['date']}")
    pdf_bytes = _build_analysis_report_pdf(scoped, analysis)
    suffix = f"_{suid}" if suid else ""
    fname = f"aegis_analysis_report_{daily['date']}{suffix}.pdf"
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
    )


@app.post("/api/reports/send")
async def api_report_send(req: SendReportReq, _auth: dict = Depends(require_auth)):
    to_email = _norm_email(req.recipient_email)
    if not _EMAIL_RE.match(to_email):
        raise HTTPException(400, "Please enter a valid recipient email address")
    daily = await _get_daily_sessions_payload(req.date, include_samples=True)
    suid = (req.session_uid or "").strip() or None
    scoped, analysis = _analyze_report_data(daily, session_uid=suid)
    if not analysis.get("has_data"):
        raise HTTPException(404, f"No saved report data found in database for {daily['date']}")
    pdf_bytes = _build_analysis_report_pdf(scoped, analysis)
    suffix = f"_{suid}" if suid else ""
    fname = f"aegis_analysis_report_{daily['date']}{suffix}.pdf"
    await asyncio.to_thread(_send_report_email_sync, to_email, pdf_bytes, fname, scoped, analysis)
    return {
        "sent": True,
        "recipient": to_email,
        "date": daily["date"],
        "session_uid": suid,
        "filename": fname,
        "size_bytes": len(pdf_bytes),
        "sessions_count": len(scoped["sessions"]),
        "message": f"Report PDF ({fname}) sent to {to_email}",
    }


@app.get("/api/sessions")
async def api_sessions(date: str | None = Query(default=None), _auth: dict = Depends(require_auth)):
    return await _get_daily_sessions_payload(date, include_samples=False)


@app.get("/api/sessions/report.pdf")
async def api_sessions_daily_pdf(date: str | None = Query(default=None), _auth: dict = Depends(require_auth)):
    daily = await _get_daily_sessions_payload(date, include_samples=True)
    pdf_bytes = _build_daily_pdf(daily)
    fname = f"aegis_daily_report_{daily['date']}.pdf"
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
    )


@app.get("/api/sessions/{session_uid}")
async def api_session_detail(session_uid: str, _auth: dict = Depends(require_auth)):
    sess = await _get_single_session(session_uid)
    if not sess:
        raise HTTPException(404, "session not found")
    return sess


@app.get("/api/sessions/{session_uid}/report.pdf")
async def api_session_pdf(session_uid: str, _auth: dict = Depends(require_auth)):
    sess = await _get_single_session(session_uid)
    if not sess:
        raise HTTPException(404, "session not found")
    pdf_bytes = _build_session_pdf(sess)
    date_part = (sess.get("started_local") or "report")[:10]
    fname = f"aegis_session_{session_uid}_{date_part}.pdf"
    return Response(
        pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
    )


@app.post("/api/alerts/{alert_id}/ack")
def api_ack_alert(alert_id: int, _auth: dict = Depends(require_auth)):
    for a in alerts:
        if a.get("id") == alert_id:
            a["acked"] = True
            return {"acked": True, "id": alert_id}
    raise HTTPException(404, "alert not found")


def _image_mime(data: bytes | None) -> str:
    """Detect browser MIME type from encoded frame magic bytes."""
    if not data:
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if data.startswith(b"BM"):
        return "image/bmp"
    return "image/jpeg"


def _is_valid_image_bytes(data: bytes | None) -> bool:
    return bool(
        data
        and (
            data.startswith(b"\xff\xd8")
            or data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith(b"GIF87a")
            or data.startswith(b"GIF89a")
            or data.startswith(b"BM")
        )
    )


def _set_cam_frame(frame_bytes: bytes) -> None:
    """Publish latest encoded camera frame and immediately wake streaming and detector tasks."""
    now_t = time.time()
    state["jpg"] = frame_bytes
    state["jpg_t"] = now_t
    state["cam_t"] = now_t
    for ev in list(_cam_waiters):
        ev.set()
    _signal_loop_event(_vision_wake, _vision_wake_loop)


def _apply_vision_detection(res: dict, frame_bytes: bytes, now_t: float | None = None) -> None:
    """Update live vision state and enqueue DB sync immediately when a person is detected."""
    t = time.time() if now_t is None else float(now_t)
    was_detected = bool(vision_state.get("person_detected"))
    detected = bool(res.get("person_detected"))
    conf = round(float(res.get("confidence") or 0.0), 4) if detected else 0.0
    count = int(res.get("person_count") or 0) if detected else 0
    fps_val = int((devs["cam"].get("data") or {}).get("fps") or 0)
    hz_val = hazard()

    vision_state["model_loaded"] = bool(res.get("model_loaded", vision_state.get("model_loaded")))
    vision_state["error"] = res.get("error")
    vision_state["inference_ms"] = round(float(res.get("inference_ms") or 0.0), 2)
    vision_state["updated_at"] = t
    vision_state["person_detected"] = detected
    vision_state["person_count"] = count
    vision_state["confidence"] = conf
    vision_state["detections"] = list(res.get("detections") or []) if detected else []

    if detected:
        should_sync = (not was_detected) or (
            t - float(vision_state.get("last_sync_at") or 0.0) >= PERSON_SYNC_INTERVAL_S
        )
        if should_sync:
            snap_row = dict(
                device_id=UNIT,
                fps=fps_val,
                person_detected=True,
                confidence=conf,
                hazard_score=hz_val,
                image_data=frame_bytes,
                image_size_bytes=len(frame_bytes),
            )
            pending.append(("vision_snapshots", snap_row))
            vision_state["last_sync_at"] = t
            vision_state["events_synced"] = int(vision_state.get("events_synced") or 0) + 1
            vision_events.appendleft({
                "captured_at": _fmt_dt_local(t),
                "device_id": UNIT,
                "fps": fps_val,
                "person_detected": True,
                "person_count": count,
                "confidence": conf,
                "hazard_score": hz_val,
                "image_size_bytes": len(frame_bytes),
            })
            conf_pct = int(round(conf * 100))
            noun = "Person" if count == 1 else f"{count} people"
            alert(
                "person-detected",
                "ELEVATED",
                "VISION",
                f"{noun} detected on camera ({conf_pct}% confidence)",
                hz=hz_val,
            )
            _wake_db_writer()
    else:
        should_log_idle = was_detected or (
            devs["cam"]["ws"] is not None
            and (t - float(vision_state.get("last_clear_sync_at") or 0.0) >= VISION_IDLE_LOG_INTERVAL_S)
        )
        if should_log_idle:
            vision_state["last_clear_sync_at"] = t
            pending.append((
                "vision_snapshots",
                dict(
                    device_id=UNIT,
                    fps=fps_val,
                    person_detected=False,
                    confidence=0.0,
                    hazard_score=hz_val,
                    image_data=None,
                    image_size_bytes=0,
                ),
            ))


@app.get("/api/cam-status")
@app.get("/api/camera/status")
def api_cam_status(_auth: dict = Depends(require_auth)):
    """Camera health check: whether a frame is available and how old it is."""
    cam_node = devs["cam"]
    return {
        "frame_available": bool(state["jpg"]),
        "frame_age_s": round(time.time() - state.get("jpg_t", 0), 1) if state["jpg"] else None,
        "cam_node_status": status(cam_node),
        "cam_ip": cam_node.get("ip"),
        "cam_data": cam_node.get("data", {}),
        "upstream_configured": bool(CAMERA_STREAM_URL),
        "vision": _public_vision_state(),
    }


@app.get("/api/vision/status")
def api_vision_status(_auth: dict = Depends(require_auth)):
    """Live YOLOv8n-pose person detection state and database sync counters."""
    return _public_vision_state()


@app.get("/api/vision/snapshots")
async def api_vision_snapshots(limit: int = Query(default=20, ge=1, le=50), _auth: dict = Depends(require_auth)):
    """Return recent person-detection snapshots synced to Supabase (or in-memory buffer if offline)."""
    if db["pool"] is not None:
        try:
            async with db["pool"].acquire() as c:
                rows = await c.fetch(
                    """
                    SELECT id, captured_at, device_id, fps, person_detected, confidence, hazard_score, image_size_bytes
                    FROM public.vision_snapshots
                    WHERE person_detected = TRUE
                    ORDER BY captured_at DESC
                    LIMIT $1
                    """,
                    int(limit),
                )
            return {
                "source": "supabase",
                "vision": _public_vision_state(),
                "snapshots": [{k: _serialize_db_value(v) for k, v in dict(r).items()} for r in rows],
            }
        except Exception as exc:
            print("[vision-api]", type(exc).__name__, exc)
    return {
        "source": "memory",
        "vision": _public_vision_state(),
        "snapshots": list(vision_events)[:limit],
    }


@app.get("/api/vision/snapshots/{snap_id}/image")
async def api_vision_snapshot_image(snap_id: int, _auth: dict = Depends(require_auth)):
    """Return stored image_data bytes for one person-detection snapshot from Supabase."""
    if db["pool"] is None:
        raise HTTPException(503, "Database not connected")
    row = await db["pool"].fetchrow(
        "SELECT image_data FROM public.vision_snapshots WHERE id = $1",
        int(snap_id),
    )
    if not row or not row["image_data"]:
        raise HTTPException(404, "Snapshot image not found")
    raw = bytes(row["image_data"])
    return Response(raw, media_type=_image_mime(raw), headers={"Cache-Control": "no-store"})


@app.get("/api/camera/stream")
async def api_camera_stream(_auth: dict = Depends(require_auth)):
    """Event-driven multipart MJPEG/PNG stream relay buffered by backend (never exposes camera IP)."""
    if not state["jpg"] and status(devs["cam"]) != "ONLINE" and not CAMERA_STREAM_URL:
        raise HTTPException(503, "camera stream unavailable")

    async def frame_generator():
        ev = asyncio.Event()
        _cam_waiters.add(ev)
        last_t = 0.0
        idle_waits = 0
        try:
            while True:
                frame = state["jpg"]
                frame_t = state.get("jpg_t", 0)
                if frame and frame_t != last_t:
                    last_t = frame_t
                    idle_waits = 0
                    mime = _image_mime(frame)
                    header = (
                        f"--frame\r\nContent-Type: {mime}\r\nContent-Length: {len(frame)}\r\n\r\n"
                    ).encode("ascii")
                    yield header + frame + b"\r\n"
                ev.clear()
                if state.get("jpg_t", 0) != last_t:
                    continue
                try:
                    await asyncio.wait_for(ev.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    idle_waits += 1
                    if idle_waits >= 5:  # ~10s with no new frames -> close cleanly
                        break
        finally:
            _cam_waiters.discard(ev)

    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/latest.jpg")
def latest(_auth: dict = Depends(require_auth)):
    if not state["jpg"]:
        raise HTTPException(404, "no frame yet")
    frame = state["jpg"]
    return Response(frame, media_type=_image_mime(frame), headers={"Cache-Control": "no-store"})


@app.get("/")
def index():
    return FileResponse(
        Path(__file__).parent / "static" / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


# ---------------- background tasks ----------------
async def logger():
    while True:
        await asyncio.sleep(LOG_S)
        if status(devs["main"]) == "ONLINE": pending.append(("telemetry_logs", telemetry()))


async def watchdog():
    last = {}
    while True:
        await asyncio.sleep(1)
        for k, d in devs.items():
            s = status(d)
            if s != "ONLINE" and last.get(k) == "ONLINE":
                alert("down-" + k, "ELEVATED", "LINK", f"{NODES[k][0]} is {s}")
                if k == "main":
                    _end_session(time.time(), f"Signal Timeout ({s})")
            elif k == "main" and s == "ONLINE" and active_session is None:
                _start_session(time.time(), "ESP32 Car Online")
            last[k] = s


_RGB565_LUT: tuple[bytes, ...] | None = None


def _get_rgb565_lut() -> tuple[bytes, ...]:
    global _RGB565_LUT
    if _RGB565_LUT is None:
        _RGB565_LUT = tuple(
            bytes(
                (
                    (((v >> 11) & 0x1F) << 3) | (((v >> 11) & 0x1F) >> 2),
                    (((v >> 5) & 0x3F) << 2) | (((v >> 5) & 0x3F) >> 4),
                    ((v & 0x1F) << 3) | ((v & 0x1F) >> 2),
                )
            )
            for v in range(65536)
        )
    return _RGB565_LUT


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _rgb565_to_browser_image(raw_px: bytes, width: int, height: int, fmt: int = 2) -> bytes:
    """Convert a RAW1 frame (RGB565 or embedded JPEG fmt=3) into browser-ready image bytes."""
    if width <= 0 or height <= 0:
        raise ValueError("Invalid frame dimensions")
    if fmt == 3:
        if _is_valid_image_bytes(raw_px):
            return raw_px
        raise ValueError("Invalid RAW1 JPEG payload")
    expected = width * height * 2
    if len(raw_px) < expected:
        raise ValueError(f"Short RGB565 payload: {len(raw_px)} < {expected}")

    if CAM_RGB565_ENDIAN == "little":
        endian = "<"
    elif CAM_RGB565_ENDIAN == "big":
        endian = ">"
    else:
        endian = "<" if fmt == 1 else ">"

    lut = _get_rgb565_lut()
    pixels = struct.unpack(f"{endian}{width * height}H", raw_px[:expected])
    rgb = b"".join(map(lut.__getitem__, pixels))
    stride = width * 3
    mv = memoryview(rgb)
    scanlines = b"".join(b"\x00" + mv[r * stride : (r + 1) * stride] for r in range(height))
    idat = zlib.compress(scanlines, level=0)
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _iter_raw1_frames(resp):
    """Yield (width, height, fmt, raw_bytes) tuples from a RAW1 HTTP byte stream using read1."""
    read_fn = getattr(resp, "read1", None) or resp.read
    buf = bytearray()
    while True:
        chunk = read_fn(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            idx = buf.find(b"RAW1")
            if idx == -1:
                if len(buf) > 3:
                    del buf[:-3]
                break
            if idx > 0:
                del buf[:idx]
            if len(buf) < 16:
                break
            _magic, w, h, fmt, pad, byte_len = struct.unpack("<4sHHB3sI", buf[:16])
            valid_raw = fmt in (1, 2) and byte_len == w * h * 2
            valid_jpg = (
                fmt == 3
                and pad == b"\x00\x00\x00"
                and 64 <= byte_len <= max(4096, min(w * h * 3 + 4096, 524288))
            )
            if w == 0 or h == 0 or w > 1600 or h > 1200 or not (valid_raw or valid_jpg):
                del buf[:1]
                continue
            if fmt == 3 and len(buf) >= 18 and buf[16:18] != b"\xff\xd8":
                del buf[:1]
                continue
            total_len = 16 + byte_len
            if len(buf) < total_len:
                break
            raw_px = bytes(buf[16:total_len])
            del buf[:total_len]
            yield w, h, fmt, raw_px


def _stream_raw1_to_state(url: str, loop: asyncio.AbstractEventLoop, expected_ip: str | None = None) -> bool:
    """Continuously pull RAW1 frames from :81/raw and push browser images into backend state."""
    got_any = False
    n = 0
    with urllib.request.urlopen(url, timeout=5) as resp:
        try:
            raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
            sock = getattr(raw_sock, "_sock", None)
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 131072)
        except Exception:
            pass
        for w, h, fmt, raw_px in _iter_raw1_frames(resp):
            if expected_ip and (devs["cam"]["ws"] is None or devs["cam"].get("ip") != expected_ip):
                break
            img_bytes = _rgb565_to_browser_image(raw_px, w, h, fmt)
            got_any = True
            loop.call_soon_threadsafe(_set_cam_frame, img_bytes)
    return got_any


def _fetch_jpeg_from_url(url: str) -> bytes | None:
    """Fetch one validated frame from /capture (JPEG/BMP/PNG/RAW1) or MJPEG /stream."""
    with urllib.request.urlopen(url, timeout=3) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "multipart/x-mixed-replace" not in ctype:
            raw = r.read()
            if raw.startswith(b"RAW1"):
                for w, h, fmt, px in _iter_raw1_frames(type("_Mem", (), {"read": lambda _s, _n=65536, d=[raw]: d.pop(0) if d else b""})()):
                    return _rgb565_to_browser_image(px, w, h, fmt)
                return None
            return raw if _is_valid_image_bytes(raw) else None
        buf = bytearray()
        for _ in range(64):
            chunk = r.read(4096)
            if not chunk:
                break
            buf.extend(chunk)
            start = buf.find(b"\xff\xd8")
            if start != -1:
                end = buf.find(b"\xff\xd9", start + 2)
                if end != -1:
                    frame = bytes(buf[start : end + 2])
                    return frame if _is_valid_image_bytes(frame) else None
            if len(buf) > 512 * 1024:
                break
    return None


async def cam_loop():
    raw_mode_detected = False
    n = 0
    while True:
        ip = devs["cam"]["ip"]
        cam_online = bool(ip and devs["cam"]["ws"] is not None)
        cam_data = devs["cam"].get("data") or {}

        if cam_online and (raw_mode_detected or cam_data.get("stream") == "raw1"):
            raw_port = int(cam_data.get("raw_port") or 81)
            raw_path = str(cam_data.get("raw_path") or "/raw")
            if not raw_path.startswith("/"):
                raw_path = "/" + raw_path
            raw_url = f"http://{ip}:{raw_port}{raw_path}"
            loop = asyncio.get_running_loop()
            try:
                await asyncio.to_thread(_stream_raw1_to_state, raw_url, loop, ip)
            except Exception:
                pass
            await asyncio.sleep(0.2)
            continue

        if CAMERA_STREAM_URL and CAMERA_STREAM_URL.rstrip("/").endswith("/raw"):
            loop = asyncio.get_running_loop()
            try:
                await asyncio.to_thread(_stream_raw1_to_state, CAMERA_STREAM_URL, loop, None)
            except Exception:
                pass
            await asyncio.sleep(0.5)
            continue

        await asyncio.sleep(CAM_S)
        if cam_online:
            src_url = f"http://{ip}/capture"
        elif CAMERA_STREAM_URL:
            src_url = CAMERA_STREAM_URL
        else:
            raw_mode_detected = False
            continue

        got_frame = False
        try:
            img = await asyncio.to_thread(_fetch_jpeg_from_url, src_url)
            if img:
                _set_cam_frame(img)
                got_frame = True
        except Exception:
            img = None

        # Auto-detect :81/raw when legacy /capture endpoint is absent or fails
        if not got_frame and cam_online and src_url.endswith("/capture"):
            raw_url = f"http://{ip}:81/raw"
            loop = asyncio.get_running_loop()
            try:
                if await asyncio.to_thread(_stream_raw1_to_state, raw_url, loop, ip):
                    raw_mode_detected = True
            except Exception:
                pass
            continue

        if got_frame:
            n += 1


async def vision_detector_loop():
    """Run YOLOv8n-pose person detection asynchronously on the latest camera frame without blocking FPS."""
    global _vision_wake, _vision_wake_loop
    wake = asyncio.Event()
    _vision_wake = wake
    _vision_wake_loop = asyncio.get_running_loop()
    last_frame_t = 0.0
    last_run_mono = 0.0
    loaded = await asyncio.to_thread(person_detector.ensure_loaded)
    vision_state["model_loaded"] = loaded
    vision_state["error"] = person_detector.load_error

    while True:
        try:
            wake.clear()
            frame = state.get("jpg")
            frame_t = float(state.get("jpg_t") or 0.0)
            if frame and frame_t != last_frame_t:
                gap = time.monotonic() - last_run_mono
                if gap < PERSON_DETECT_INTERVAL_S:
                    await asyncio.sleep(PERSON_DETECT_INTERVAL_S - gap)
                    frame = state.get("jpg")
                    frame_t = float(state.get("jpg_t") or 0.0)
                if frame and frame_t != last_frame_t:
                    last_frame_t = frame_t
                    last_run_mono = time.monotonic()
                    res = await asyncio.to_thread(person_detector.detect, frame)
                    _apply_vision_detection(res, frame)
                    continue
            await asyncio.wait_for(wake.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            vision_state["error"] = f"{type(exc).__name__}: {exc}"
            print("[vision]", type(exc).__name__, exc)
            await asyncio.sleep(0.5)


async def _ensure_db_schema(c):
    if db["schema_ready"]:
        return
    await c.execute("""
        ALTER TABLE public.telemetry_logs
            ADD COLUMN IF NOT EXISTS servo_angle INT DEFAULT 90,
            ADD COLUMN IF NOT EXISTS stop_cm INT DEFAULT 20;
    """)
    await c.execute("""
        CREATE TABLE IF NOT EXISTS public.vision_snapshots (
            id               BIGSERIAL PRIMARY KEY,
            captured_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            device_id        TEXT        NOT NULL,
            fps              INT,
            person_detected  BOOLEAN     NOT NULL DEFAULT FALSE,
            confidence       FLOAT       DEFAULT 0.0,
            hazard_score     INT         DEFAULT 0,
            image_data       BYTEA,
            image_url        TEXT,
            image_size_bytes INT
        );
    """)
    await c.execute("CREATE INDEX IF NOT EXISTS idx_vision_device_time ON public.vision_snapshots (device_id, captured_at DESC);")
    await c.execute("""
        CREATE TABLE IF NOT EXISTS public.vehicle_sessions (
            id                BIGSERIAL PRIMARY KEY,
            session_uid       TEXT             UNIQUE NOT NULL,
            device_id         TEXT             NOT NULL,
            started_at        TIMESTAMPTZ      NOT NULL,
            ended_at          TIMESTAMPTZ,
            duration_s        DOUBLE PRECISION NOT NULL DEFAULT 0,
            is_active         BOOLEAN          NOT NULL DEFAULT TRUE,
            on_reason         TEXT             DEFAULT 'ESP32 Car Connected',
            off_reason        TEXT,
            telemetry_summary JSONB            NOT NULL DEFAULT '{}'::jsonb,
            telemetry_samples JSONB            NOT NULL DEFAULT '[]'::jsonb,
            updated_at        TIMESTAMPTZ      NOT NULL DEFAULT NOW()
        );
    """)
    await c.execute("CREATE INDEX IF NOT EXISTS idx_sessions_device_started ON public.vehicle_sessions (device_id, started_at DESC);")
    await c.execute("""
        CREATE TABLE IF NOT EXISTS public.users (
            id              BIGSERIAL PRIMARY KEY,
            user_uid        TEXT        UNIQUE NOT NULL,
            email           TEXT        UNIQUE NOT NULL,
            name            TEXT        NOT NULL,
            password_hash   TEXT,
            auth_provider   TEXT        NOT NULL DEFAULT 'email',
            google_sub      TEXT        UNIQUE,
            avatar_url      TEXT,
            email_verified  BOOLEAN     NOT NULL DEFAULT FALSE,
            is_active       BOOLEAN     NOT NULL DEFAULT TRUE,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    await c.execute("ALTER TABLE public.users ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;")
    await c.execute("""
        CREATE TABLE IF NOT EXISTS public.email_otps (
            id              BIGSERIAL PRIMARY KEY,
            email           TEXT        NOT NULL,
            otp_hash        TEXT        NOT NULL,
            expires_at      TIMESTAMPTZ NOT NULL,
            attempts        INT         NOT NULL DEFAULT 0,
            consumed        BOOLEAN     NOT NULL DEFAULT FALSE,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    await c.execute("CREATE INDEX IF NOT EXISTS idx_email_otps_email ON public.email_otps (email, created_at DESC);")
    await c.execute("""
        CREATE TABLE IF NOT EXISTS public.auth_sessions (
            id              BIGSERIAL PRIMARY KEY,
            token_hash      TEXT        UNIQUE NOT NULL,
            user_uid        TEXT        NOT NULL,
            expires_at      TIMESTAMPTZ NOT NULL,
            revoked         BOOLEAN     NOT NULL DEFAULT FALSE,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    await c.execute("CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON public.auth_sessions (user_uid, expires_at DESC);")
    # Finalize any old active sessions left open in Supabase from a prior crash
    await c.execute("""
        UPDATE public.vehicle_sessions
        SET is_active = FALSE,
            ended_at = COALESCE(ended_at, updated_at, started_at),
            duration_s = GREATEST(0, EXTRACT(EPOCH FROM (COALESCE(ended_at, updated_at, started_at) - started_at))),
            off_reason = COALESCE(off_reason, 'Server Restarted'),
            updated_at = NOW()
        WHERE is_active = TRUE;
    """)
    db["schema_ready"] = True


async def _sync_sessions_to_pg(c):
    # Pick up queued UIDs + any unsynced rows from SQLite
    uids = []
    while session_sync_queue:
        u = session_sync_queue.popleft()
        if u not in uids:
            uids.append(u)
    try:
        with _sqlite_conn() as conn:
            unsynced = conn.execute("SELECT session_uid FROM vehicle_sessions WHERE synced = 0 LIMIT 25").fetchall()
            for r in unsynced:
                if r["session_uid"] not in uids:
                    uids.append(r["session_uid"])
            for uid in uids:
                row = conn.execute("SELECT * FROM vehicle_sessions WHERE session_uid = ?", (uid,)).fetchone()
                if not row:
                    continue
                s_dt = datetime.fromtimestamp(float(row["started_at"]), tz=timezone.utc)
                e_dt = datetime.fromtimestamp(float(row["ended_at"]), tz=timezone.utc) if row["ended_at"] is not None else None
                await c.execute("""
                    INSERT INTO public.vehicle_sessions (
                        session_uid, device_id, started_at, ended_at, duration_s,
                        is_active, on_reason, off_reason, telemetry_summary, telemetry_samples, updated_at
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,NOW())
                    ON CONFLICT (session_uid) DO UPDATE SET
                        ended_at = EXCLUDED.ended_at,
                        duration_s = EXCLUDED.duration_s,
                        is_active = EXCLUDED.is_active,
                        off_reason = EXCLUDED.off_reason,
                        telemetry_summary = EXCLUDED.telemetry_summary,
                        telemetry_samples = EXCLUDED.telemetry_samples,
                        updated_at = NOW()
                """,
                    row["session_uid"], row["device_id"], s_dt, e_dt, float(row["duration_s"] or 0),
                    bool(row["is_active"]), row["on_reason"], row["off_reason"],
                    row["telemetry_summary"] or "{}", row["telemetry_samples"] or "[]"
                )
                if not row["is_active"]:
                    conn.execute("UPDATE vehicle_sessions SET synced = 1 WHERE session_uid = ?", (uid,))
            conn.commit()
    except Exception as e:
        print("[session-sync-pg]", type(e).__name__, e)


async def db_writer():
    global _db_wake, _db_wake_loop
    wake = asyncio.Event()
    _db_wake = wake
    _db_wake_loop = asyncio.get_running_loop()
    last_nodes = 0
    last_count = 0
    while True:
        try:
            await asyncio.wait_for(wake.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        wake.clear()
        if not DB_URL: continue
        try:
            if db["pool"] is None:
                db["pool"] = await asyncpg.create_pool(DB_URL, ssl="require", min_size=1, max_size=2, statement_cache_size=0)
            async with db["pool"].acquire() as c:
                await _ensure_db_schema(c)
                batch = [pending.popleft() for _ in range(min(300, len(pending)))]
                person_rows = sum(1 for t, row in batch if t == "vision_snapshots" and row.get("person_detected"))
                try:
                    groups = {}
                    for t, row in batch:
                        if t in TABLES: groups.setdefault((t, tuple(row)), []).append(tuple(row.values()))
                    for (t, cols), rows in groups.items():
                        ph = ",".join(f"${i + 1}" for i in range(len(cols)))
                        await c.executemany(f"INSERT INTO public.{t} ({','.join(cols)}) VALUES ({ph})", rows)
                except Exception:
                    pending.extendleft(reversed(batch)); raise
                if person_rows > 0:
                    vision_state["last_db_committed_at"] = time.time()
                    vision_state["db_synced_count"] = int(vision_state.get("db_synced_count") or 0) + person_rows
                await _sync_sessions_to_pg(c)
                if time.time() - last_nodes > 5:
                    last_nodes = time.time()
                    for k, d in devs.items():
                        await c.execute("""INSERT INTO public.device_nodes (node_id,updated_at,title,proto,ip,status,latency_ms,packet_rate,signal)
                            VALUES ($1,NOW(),$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (node_id) DO UPDATE SET updated_at=NOW(),
                            ip=EXCLUDED.ip,status=EXCLUDED.status,latency_ms=EXCLUDED.latency_ms,packet_rate=EXCLUDED.packet_rate,signal=EXCLUDED.signal""",
                            k, NODES[k][0], NODES[k][1], d["ip"] or "-", status(d), int(d["rtt"] or 0), int(rate(d)), f"{d['rssi']} dBm")
                if time.time() - last_count > 10:
                    last_count = time.time()
                    try:
                        db["records"] = await c.fetchval("SELECT COUNT(*) FROM public.telemetry_logs") or 0
                    except Exception:
                        pass
            db["ok"] = True
        except Exception as e:
            db["ok"] = False; print("[db]", type(e).__name__, e)
            await asyncio.sleep(5)


@app.on_event("startup")
async def startup():
    global _vision_wake, _vision_wake_loop, _db_wake, _db_wake_loop
    loop = asyncio.get_running_loop()
    _vision_wake = asyncio.Event()
    _vision_wake_loop = loop
    _db_wake = asyncio.Event()
    _db_wake_loop = loop
    _init_sqlite()
    for f in (logger, watchdog, cam_loop, vision_detector_loop, db_writer): asyncio.create_task(f())
    print("[aegis] dashboard: http://localhost:8000   ESPs -> ws://<this-laptop-ip>:8000/ws/<id>")


@app.on_event("shutdown")
async def shutdown():
    _end_session(time.time(), "Server Shutdown")
