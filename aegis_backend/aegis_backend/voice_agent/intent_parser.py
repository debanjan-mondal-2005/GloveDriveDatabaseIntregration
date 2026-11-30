"""Rule-based Stage 1 intent parser (no LLM, instant keyword stop matching)."""

from dataclasses import dataclass
import re

STOP_KEYWORDS = frozenset({"stop", "halt", "emergency", "abort", "brake", "freeze", "cancel"})

_DIRECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("F", re.compile(r"\b(forwards?|ahead|straight|advance)\b")),
    ("B", re.compile(r"\b(backwards?|reverse|back\s*up|backup|back|retreat)\b")),
    ("L", re.compile(r"\bleft\b")),
    ("R", re.compile(r"\bright\b")),
]

_TEMPORAL_NOISE_RE = re.compile(r"\bright\s+(?:now|away|here)\b")

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_DIGIT_TOKEN_RE = re.compile(
    r"(?:for\s+)?(-?\d+(?:\.\d+)?|\.\d+)\s*(?:seconds?|secs?|s\b)|"
    r"\bfor\s+(-?\d+(?:\.\d+)?|\.\d+)\b"
)
_UNIT_WORDS = "|".join(_UNITS)
_TENS_WORDS = "|".join(_TENS)
_WORD_NUM_INNER = (
    rf"(?:(?:{_TENS_WORDS})(?:[\s-]+(?:{_UNIT_WORDS}))?"
    rf"|{_UNIT_WORDS}|half(?:\s+an?)?|an?)"
    rf"(?:\s+and\s+a\s+half|\s+point\s+(?:{_UNIT_WORDS}))?"
)
_WORD_DURATION_RE = re.compile(
    rf"(?:\bfor\s+)?({_WORD_NUM_INNER})\s+(?:seconds?|secs?)\b|"
    rf"\bfor\s+({_WORD_NUM_INNER})\b"
)
_STOP_RE = re.compile(r"\b(" + "|".join(sorted(STOP_KEYWORDS)) + r")\b")

_STATUS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("nodes", re.compile(r"\b(which\s+(?:esp|esps|node|nodes|device|devices|board|boards)|connected\s+(?:esp|esps|node|nodes|devices)|esps?\s+connected|who\s+is\s+connected)\b")),
    ("vision", re.compile(r"\b(person|people|human|humans|someone|anyone|camera\s+see|see\s+(?:anyone|someone|a\s+person)|person\s+detected)\b")),
    ("distance", re.compile(r"\b(obstacles?|distances?|ultrasonic|sonar|how\s+close|how\s+far|in\s+front\s+of\s+(?:me|you|the\s+car|the\s+rover))\b")),
    ("speed", re.compile(r"\b(motor\s+speeds?|motors?\s+speed|speeds?|how\s+fast|speed\s*[ab])\b")),
    ("servo", re.compile(r"\b(servos?|gimbals?|servo\s+angle|servo\s+mode|sensor\s+angle|what\s+angle)\b")),
    ("temperature", re.compile(r"\b(temperatures?|temps?|how\s+hot|how\s+warm|how\s+cold)\b")),
    ("humidity", re.compile(r"\b(humidity|humid|moisture)\b")),
    ("gas", re.compile(r"\b(gas|air\s+quality|smoke|fumes|safe|warning|danger)\b")),
    ("all", re.compile(r"\b(status|sensor\s+status|all\s+sensors|sensors|telemetry|diagnostics|readout|how\s+are\s+you)\b")),
]

_CONFIRM_RE = re.compile(
    r"^(?:(?:yes|yeah|yep|yup|sure|ok|okay)\s+)?"
    r"(?:yes|yeah|yep|yup|sure|ok|okay|confirm|confirmed|affirmative|"
    r"go\s+ahead|apply(?:\s+it)?|do\s+it|change\s+it|please\s+do)"
    r"(?:\s+(?:please|thanks|thank\s+you))?$"
)
_CANCEL_RE = re.compile(
    r"^(?:(?:no|nope|nah)\s+)?"
    r"(?:no|nope|nah|cancel(?:\s+it)?|never\s*mind|nevermind|forget\s+it|"
    r"don'?t(?:\s+do\s+it)?|abort)"
    r"(?:\s+(?:please|thanks|thank\s+you))?$"
)
_SEQ_SPLIT_RE = re.compile(r"\s*(?:,|\band\s+then\b|\bthen\b|\bafter\s+(?:that|which)\b|\bnext\b)\s*")
_SETTING_VERB_RE = re.compile(
    r"\b(set|change|adjust|update|make|put|switch|turn|increase|decrease|lower|raise|modify)\b"
)
_SWEEP_SETTING_RE = re.compile(
    r"\b(?:servo|gimbal|turret)\b.*?\b(?:sweep|auto(?:\s*sweep)?|scan)\b|"
    r"\bauto\s+sweep\b"
)
_SERVO_ANGLE_SET_RE = re.compile(
    r"\b(?:servo|gimbal|turret)(?:\s+(?:angle|position|to|at))*\s+(?:to\s+)?(-?\d+(?:\.\d+)?)\s*(?:degrees?|deg)?\b"
)
_STOP_CM_SET_RE = re.compile(
    r"\b(?:ultrasonic|safety|stop(?:ping)?|obstacle)\s+(?:(?:safety|stop)\s+)?(?:distance|range|threshold|limit)"
    r"(?:\s+(?:to|at))?\s+(-?\d+(?:\.\d+)?)\s*(?:cm|centimeters?|centimetres?)?\b|"
    r"\bstop\s*cm\s+(?:to\s+)?(-?\d+(?:\.\d+)?)\b"
)
_SPEED_SET_RE = re.compile(
    r"\b(?:motor\s+(?:speeds?)|motors?\s+speed|speed)\s*(?:([ab])\s*)?"
    r"(?:(?:to|at)\s+)?(-?\d+(?:\.\d+)?)\s*(?:percent|%)?\b"
)


@dataclass(frozen=True)
class DriveStep:
    """One validated segment of a multi-step drive intent."""

    dir: str
    seconds: float
    duration_specified: bool


@dataclass(frozen=True)
class ParsedIntent:
    """Structured voice command output produced without calling any LLM."""

    action: str  # "drive" | "drive_sequence" | "stop" | "status" | "propose_settings" | "unknown" | "invalid_duration"
    dir: str  # "F" | "B" | "L" | "R" | "S" | ""
    seconds: float
    duration_specified: bool
    spoken_reply: str
    raw_text: str
    topic: str = ""  # "all" | "distance" | "speed" | "servo" | "temperature" | "humidity" | "environment" | "gas" | ""
    steps: tuple[DriveStep, ...] = ()
    settings: dict[str, object] | None = None


def classify_confirmation(text: str) -> str:
    """Return 'confirm', 'cancel', or '' for pure confirmation/decline phrases."""
    norm = re.sub(r"[^\w\s']+", " ", (text or "").lower()).strip()
    norm = re.sub(r"\s+", " ", norm)
    if not norm:
        return ""
    if _CONFIRM_RE.match(norm):
        return "confirm"
    if _CANCEL_RE.match(norm):
        return "cancel"
    return ""


def _num_val(raw_num: str) -> int | float:
    val = float(raw_num)
    return int(val) if val.is_integer() else val


def parse_setting_intent(norm: str) -> dict[str, object] | None:
    """Extract speed / servo / ultrasonic safety distance change parameters from normalized text."""
    if not norm or not (_SETTING_VERB_RE.search(norm) or " to " in f" {norm} "):
        return None
    settings: dict[str, object] = {}

    m_stop = _STOP_CM_SET_RE.search(norm)
    if m_stop:
        raw_s = m_stop.group(1) if m_stop.group(1) is not None else m_stop.group(2)
        settings["stop_cm"] = _num_val(raw_s)

    for m_spd in _SPEED_SET_RE.finditer(norm):
        chan = (m_spd.group(1) or "").lower()
        val = _num_val(m_spd.group(2))
        if chan == "a":
            settings["speed_a"] = val
        elif chan == "b":
            settings["speed_b"] = val
        else:
            settings["speed"] = val

    if _SWEEP_SETTING_RE.search(norm):
        settings["servo_mode"] = "sweep"
    else:
        m_ang = _SERVO_ANGLE_SET_RE.search(norm)
        if m_ang:
            settings["servo_angle"] = _num_val(m_ang.group(1))

    return settings or None


def _parse_number_words(phrase: str) -> float | None:
    """Convert English number phrases (e.g., 'twenty five', 'two and a half') to float."""
    tokens = re.sub(r"[-]+", " ", phrase.strip().lower()).split()
    if not tokens:
        return None

    has_half = False
    if len(tokens) >= 3 and tokens[-3:] == ["and", "a", "half"]:
        has_half = True
        tokens = tokens[:-3]

    frac = 0.0
    if "point" in tokens:
        idx = tokens.index("point")
        after = tokens[idx + 1 :]
        tokens = tokens[:idx]
        if len(after) == 1 and after[0] in _UNITS and _UNITS[after[0]] < 10:
            frac = _UNITS[after[0]] / 10.0
        else:
            return None

    if tokens in (["half"], ["half", "a"], ["half", "an"]):
        return 0.5
    if tokens in (["a"], ["an"]):
        val = 1.0
    elif len(tokens) == 1:
        tok = tokens[0]
        if tok in _UNITS:
            val = float(_UNITS[tok])
        elif tok in _TENS:
            val = float(_TENS[tok])
        else:
            return None
    elif len(tokens) == 2 and tokens[0] in _TENS and tokens[1] in _UNITS and _UNITS[tokens[1]] < 10:
        val = float(_TENS[tokens[0]] + _UNITS[tokens[1]])
    else:
        return None

    return val + frac + (0.5 if has_half else 0.0)


def _extract_duration(text: str) -> float | None:
    """Return parsed duration in seconds when explicitly stated, else None."""
    m = _DIGIT_TOKEN_RE.search(text)
    if m:
        num_str = m.group(1) if m.group(1) is not None else m.group(2)
        try:
            return float(num_str)
        except ValueError:
            return None

    wm = _WORD_DURATION_RE.search(text)
    if wm:
        word_str = wm.group(1) if wm.group(1) is not None else wm.group(2)
        return _parse_number_words(word_str)
    return None


def _match_status_topic(norm: str) -> str | None:
    """Detect Stage 2 status questions deterministically without any LLM."""
    matched = [name for name, pat in _STATUS_PATTERNS if pat.search(norm)]
    if not matched:
        return None
    if "all" in matched:
        return "all"
    if set(matched) == {"temperature", "humidity"}:
        return "environment"
    if len(matched) == 1:
        return matched[0]
    return "all"


def is_stop_command(text: str) -> bool:
    """Instant keyword stop check (never calls any LLM or remote service)."""
    norm = re.sub(r"[^\w\s.-]+", " ", (text or "").lower()).strip()
    return bool(norm and _STOP_RE.search(norm))


def _parse_drive_clause(clause: str, raw: str, default_seconds: float) -> ParsedIntent:
    """Parse one single-direction drive clause."""
    dirs_found = [code for code, pattern in _DIRECTION_PATTERNS if pattern.search(clause)]
    parse_text = clause
    if len(dirs_found) > 1 and _TEMPORAL_NOISE_RE.search(clause):
        parse_text = _TEMPORAL_NOISE_RE.sub(" ", clause)
        dirs_found = [code for code, pattern in _DIRECTION_PATTERNS if pattern.search(parse_text)]

    if len(dirs_found) != 1:
        return ParsedIntent(
            action="unknown",
            dir="",
            seconds=0.0,
            duration_specified=False,
            spoken_reply="I didn't catch that.",
            raw_text=raw,
        )

    dir_code = dirs_found[0]
    dur = _extract_duration(parse_text)
    if dur is not None:
        if dur <= 0:
            return ParsedIntent(
                action="invalid_duration",
                dir=dir_code,
                seconds=dur,
                duration_specified=True,
                spoken_reply="Please tell me a duration greater than zero seconds.",
                raw_text=raw,
            )
        return ParsedIntent(
            action="drive",
            dir=dir_code,
            seconds=float(dur),
            duration_specified=True,
            spoken_reply="",
            raw_text=raw,
        )

    return ParsedIntent(
        action="drive",
        dir=dir_code,
        seconds=float(default_seconds),
        duration_specified=False,
        spoken_reply="",
        raw_text=raw,
    )


def parse_intent(text: str, default_seconds: float = 2.0) -> ParsedIntent:
    """Parse Stage 1 drive / sequence / stop, Stage 2 status, or confirmed settings intents."""
    raw = text or ""
    seq_norm = re.sub(r"[^\w\s.,-]+", " ", raw.lower()).strip()
    seq_norm = re.sub(r"\s+", " ", seq_norm)
    norm = re.sub(r"\s+", " ", seq_norm.replace(",", " ")).strip()

    # Safety Rule 3: stop / halt / emergency always match immediately before anything else
    if is_stop_command(norm):
        return ParsedIntent(
            action="stop",
            dir="S",
            seconds=0.0,
            duration_specified=False,
            spoken_reply="Stopped.",
            raw_text=raw,
        )

    # Check setting changes before status queries so "change safety distance to 30" doesn't hit status("distance")
    setting_args = parse_setting_intent(norm)
    if setting_args is not None:
        return ParsedIntent(
            action="propose_settings",
            dir="",
            seconds=0.0,
            duration_specified=False,
            spoken_reply="",
            raw_text=raw,
            settings=setting_args,
        )

    status_topic = _match_status_topic(norm) if norm else None
    if status_topic is not None:
        return ParsedIntent(
            action="status",
            dir="",
            seconds=0.0,
            duration_specified=False,
            spoken_reply="",
            raw_text=raw,
            topic=status_topic,
        )

    clauses = [c.strip() for c in _SEQ_SPLIT_RE.split(seq_norm) if c.strip()]
    if len(clauses) >= 2:
        steps: list[DriveStep] = []
        for clause in clauses:
            sub = _parse_drive_clause(clause, raw, default_seconds)
            if sub.action == "invalid_duration":
                return sub
            if sub.action != "drive":
                steps = []
                break
            steps.append(
                DriveStep(
                    dir=sub.dir,
                    seconds=sub.seconds,
                    duration_specified=sub.duration_specified,
                )
            )
        if len(steps) >= 2:
            return ParsedIntent(
                action="drive_sequence",
                dir=steps[0].dir,
                seconds=sum(s.seconds for s in steps),
                duration_specified=any(s.duration_specified for s in steps),
                spoken_reply="",
                raw_text=raw,
                steps=tuple(steps),
            )

    return _parse_drive_clause(norm, raw, default_seconds)
