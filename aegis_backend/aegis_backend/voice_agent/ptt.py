"""Push-to-talk key listener supporting Windows/desktop hold-to-record."""

import threading
import time
from typing import Callable


def _normalize_key(key) -> str:
    if hasattr(key, "name") and key.name:
        return str(key.name).lower()
    char = getattr(key, "char", None)
    if char:
        return str(char).lower()
    return str(key).lower()


def run_ptt_loop(
    key_name: str,
    on_press_start: Callable[[], None],
    on_release_end: Callable[[], None],
    stop_event: threading.Event,
    max_hold_s: float = 15.0,
    hotkeys: dict[str, Callable[[], None]] | None = None,
) -> None:
    """Block listening for hold/release of `key_name` (and single-press hotkeys) until stop_event is set."""
    try:
        from pynput import keyboard
    except ImportError as exc:
        raise RuntimeError(
            "pynput is required for push-to-talk mode. Install voice_agent/requirements.txt or run with --text."
        ) from exc

    target = (key_name or "space").strip().lower()
    aliases = {target}
    if target == " ":
        aliases.add("space")

    normalized_hotkeys = {k.strip().lower(): fn for k, fn in (hotkeys or {}).items() if k and fn}

    lock = threading.Lock()
    state = {"holding": False, "started_t": 0.0, "down_hotkeys": set()}

    def _matches(k) -> bool:
        return _normalize_key(k) in aliases

    def _on_press(k):
        norm = _normalize_key(k)
        if norm in normalized_hotkeys and norm not in aliases:
            with lock:
                if norm in state["down_hotkeys"]:
                    return
                state["down_hotkeys"].add(norm)
            threading.Thread(target=normalized_hotkeys[norm], daemon=True).start()
            return
        if norm not in aliases:
            return
        with lock:
            if state["holding"]:
                return
            state["holding"] = True
            state["started_t"] = time.monotonic()
        on_press_start()

    def _on_release(k):
        norm = _normalize_key(k)
        if norm in normalized_hotkeys:
            with lock:
                state["down_hotkeys"].discard(norm)
        if norm not in aliases:
            return
        with lock:
            if not state["holding"]:
                return
            state["holding"] = False
        on_release_end()

    listener = keyboard.Listener(on_press=_on_press, on_release=_on_release)
    listener.start()
    try:
        while not stop_event.is_set() and listener.is_alive():
            time.sleep(0.05)
            with lock:
                timed_out = state["holding"] and (time.monotonic() - state["started_t"] >= max_hold_s)
                if timed_out:
                    state["holding"] = False
            if timed_out:
                print(f"\n[PTT] Max hold ({max_hold_s:.0f}s) reached; releasing automatically.")
                on_release_end()
    finally:
        listener.stop()
        listener.join(timeout=1.0)
