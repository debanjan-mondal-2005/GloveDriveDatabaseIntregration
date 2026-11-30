"""Standalone voice agent process (Stage 1/2 tools + Stage 3 Natural Language LLM agent)."""

import argparse
import sys
import threading
import weakref

from .audio import (
    PTTRecorder,
    list_input_devices,
    list_working_mics,
    resolve_mic_device,
)
from .client import RoverVoiceClient
from .config import VoiceConfig, load_config, save_env_setting
from .intent_parser import ParsedIntent, classify_confirmation, is_stop_command, parse_intent
from .llm_agent import NaturalLanguageAgent
from .ptt import run_ptt_loop
from .stt import WhisperTranscriber
from .tools import (
    apply_settings as tool_apply_settings,
    drive as tool_drive,
    drive_sequence as tool_drive_sequence,
    get_status as tool_get_status,
    propose_settings as tool_propose_settings,
    stop_car as tool_stop_car,
)
from .tts import TTSEngine, create_tts_engine

_RULE_PENDING_BY_CLIENT: weakref.WeakKeyDictionary[object, dict] = weakref.WeakKeyDictionary()


def _get_pending_box(client: RoverVoiceClient, explicit: dict | None) -> dict:
    if explicit is not None:
        return explicit
    try:
        box = _RULE_PENDING_BY_CLIENT.get(client)
        if box is None:
            box = {"settings": None}
            _RULE_PENDING_BY_CLIENT[client] = box
        return box
    except TypeError:
        return {"settings": None}


def handle_transcript(
    text: str,
    client: RoverVoiceClient,
    tts: TTSEngine,
    cfg: VoiceConfig,
    llm: NaturalLanguageAgent | None = None,
    pending_state: dict | None = None,
):
    """Route stop keywords first; handle Stage 3 LLM or Stage 1/2 rule mode with confirmation."""
    pending_box = _get_pending_box(client, pending_state)

    # Safety Rule 3: instant keyword stop always bypasses any LLM and external network wait.
    if is_stop_command(text):
        pending_box["settings"] = None
        if llm is not None and hasattr(llm, "clear_pending_settings"):
            llm.clear_pending_settings()
        res = tool_stop_car(client=client)
        reply = res.get("spoken_reply") or "Stopped."
        tts.speak(reply)
        return ParsedIntent(
            action="stop",
            dir="S",
            seconds=0.0,
            duration_specified=False,
            spoken_reply=reply,
            raw_text=text,
        )

    if llm is not None:
        out = llm.respond(text)
        for tr in out.get("tool_results") or []:
            print(f"[TOOL] {tr['name']}({tr['args']}) -> ok={tr['result'].get('ok')}")
        if out.get("detail"):
            print(f"[LLM] {out['detail']}")
        reply = out.get("reply") or "I didn't catch that."
        tts.speak(reply)
        return out

    if pending_box.get("settings") is not None:
        decision = classify_confirmation(text)
        if decision == "confirm":
            payload = dict(pending_box["settings"])
            pending_box["settings"] = None
            res = tool_apply_settings(payload, client=client)
            print(f"[TOOL] apply_settings({payload}) -> ok={res.get('ok')}")
            reply = res.get("spoken_reply") or "Done."
            tts.speak(reply)
            return ParsedIntent(
                action="apply_settings",
                dir="",
                seconds=0.0,
                duration_specified=False,
                spoken_reply=reply,
                raw_text=text,
                settings=payload,
            )
        if decision == "cancel":
            pending_box["settings"] = None
            reply = "Okay, I cancelled those changes and kept your current settings."
            tts.speak(reply)
            return ParsedIntent(
                action="cancel_settings",
                dir="",
                seconds=0.0,
                duration_specified=False,
                spoken_reply=reply,
                raw_text=text,
            )
        pending_box["settings"] = None

    intent = parse_intent(text, default_seconds=cfg.default_drive_s)
    print(f"[INTENT] action={intent.action} dir={intent.dir or '-'} topic={intent.topic or '-'} seconds={intent.seconds:g}")

    if intent.action == "status":
        res = tool_get_status(intent.topic or "all", client=client)
        reply = res.get("spoken_reply") or "Sensors are not responding right now."
        tts.speak(reply)
        return intent

    if intent.action == "propose_settings":
        args = dict(intent.settings or {})
        res = tool_propose_settings(**args, client=client)
        if res.get("ok") and res.get("needs_confirmation"):
            changes = res.get("changes") or {}
            clean_changes = {k: v for k, v in changes.items() if v is not None}
            pending_box["settings"] = clean_changes or args
        reply = res.get("spoken_reply") or "I couldn't validate those settings."
        tts.speak(reply)
        return intent

    if intent.action == "drive_sequence":
        steps_payload = [{"dir": s.dir, "seconds": s.seconds} for s in intent.steps]
        res = tool_drive_sequence(steps_payload, client=client)
        reply = res.get("spoken_reply") or "Okay."
        tts.speak(reply)
        return intent

    if intent.action in ("unknown", "invalid_duration"):
        tts.speak(intent.spoken_reply or "I didn't catch that.")
        return intent

    res = tool_drive(intent.dir, intent.seconds, client=client)
    reply = res.get("spoken_reply") or "Okay."
    tts.speak(reply)
    return intent


def _mic_label_for(idx: int | None) -> str:
    if idx is None:
        return "system default"
    matches = [d for d in list_input_devices() if d.index == idx]
    return f"[{idx}] {matches[0].display_name}" if matches else f"[{idx}]"


def _print_mics(show_all: bool = False) -> int:
    if show_all:
        devices = list_input_devices(refresh=True)
        if not devices:
            print("No input microphones detected.")
            return 1
        print("All raw PortAudio input devices:")
        for dev in devices:
            print(f"  [{dev.index}] {dev.display_name} (channels={dev.channels}, rate={int(dev.default_samplerate)} Hz)")
        return 0

    working = list_working_mics(refresh=True, probe=True)
    if not working:
        print("No working microphones detected. Run with --all to inspect raw drivers.")
        return 1
    print("Ready microphones (auto prefers Bluetooth Hands-Free, falls back to laptop mic):")
    for num, dev in enumerate(working, start=1):
        print(f"  {num}. [{dev.index}] {dev.display_name}")
    print("Tip: Set MIC_DEVICE=auto in config/.env, use --pick-mic to choose interactively, or press F9 while running to switch mics.")
    return 0


def _interactive_pick_mic() -> str:
    """Show a clean numbered menu of only working microphones and optionally save to config/.env."""
    working = list_working_mics(refresh=True, probe=True)
    if not working:
        raise RuntimeError("No working microphones detected right now.")

    print("\n=== Select Microphone ===")
    print("  0. Auto (prefer Bluetooth headset when connected, else laptop mic)")
    for i, dev in enumerate(working, start=1):
        print(f"  {i}. {dev.display_name}  [device {dev.index}]")

    while True:
        choice = input(f"\nEnter choice [0-{len(working)}] (default 0): ").strip()
        if choice == "":
            idx_num = 0
            break
        if choice.isdigit() and 0 <= int(choice) <= len(working):
            idx_num = int(choice)
            break
        print("Invalid choice, try again.")

    if idx_num == 0:
        selected_spec = "auto"
        print("[MIC] Using AUTO mode.")
    else:
        chosen = working[idx_num - 1]
        selected_spec = str(chosen.index)
        print(f"[MIC] Selected {chosen.display_name} (index {chosen.index}).")

    save_ans = input("Save to config/.env? [Y/n]: ").strip().lower()
    if save_ans in ("", "y", "yes"):
        save_env_setting("MIC_DEVICE", selected_spec)
        print(f"[MIC] Saved MIC_DEVICE={selected_spec} to config/.env")
    return selected_spec


def _run_text_mode(
    client: RoverVoiceClient,
    tts: TTSEngine,
    cfg: VoiceConfig,
    llm: NaturalLanguageAgent | None,
) -> int:
    mode_lbl = f"LLM ({cfg.gemini_model or 'unconfigured'})" if llm is not None else "Rule-based"
    print(f"Voice Agent (--text + spoken output | {mode_lbl}). Ask naturally or chat, type 'stop' anytime, 'quit' to exit.")
    tts.speak("Aegis rover ready.")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line.lower() in ("quit", "exit"):
            return 0
        handle_transcript(line, client, tts, cfg, llm=llm)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Aegis Rover Voice Companion Agent (Stage 3)")
    parser.add_argument("--list-mics", action="store_true", help="List ready microphones and exit")
    parser.add_argument("--all", action="store_true", help="With --list-mics, show all raw PortAudio devices")
    parser.add_argument("--pick-mic", action="store_true", help="Interactively choose a working mic on startup")
    parser.add_argument("--mic", type=str, default=None, help="Override MIC_DEVICE (e.g. auto, 17, 'Rockerz')")
    parser.add_argument("--text", action="store_true", help="Chat by keyboard while rover still speaks aloud")
    parser.add_argument("--say", type=str, default=None, help="Process one utterance/text command and exit")
    parser.add_argument("--rules", action="store_true", help="Use Stage 1/2 rule parser instead of Stage 3 LLM")
    parser.add_argument("--silent", action="store_true", help="Print replies without speaking audio")
    args = parser.parse_args(argv)

    if args.list_mics:
        return _print_mics(show_all=args.all)

    cfg = load_config()
    client = RoverVoiceClient(base_url=cfg.api_url, voice_secret=cfg.voice_secret)
    tts = create_tts_engine(
        cfg.tts_engine,
        silent=args.silent,
        elevenlabs_api_key=cfg.elevenlabs_api_key,
        elevenlabs_voice_id=cfg.elevenlabs_voice_id,
        elevenlabs_model_id=cfg.elevenlabs_model_id,
        prefer_gender=cfg.tts_gender,
    )
    llm = None if args.rules else NaturalLanguageAgent(cfg, client)

    try:
        if args.say is not None:
            handle_transcript(args.say, client, tts, cfg, llm=llm)
            return 0

        if args.text:
            return _run_text_mode(client, tts, cfg, llm)

        mic_spec = args.mic.strip() if args.mic else (_interactive_pick_mic() if args.pick_mic else cfg.mic_device)
        mic_idx = resolve_mic_device(mic_spec, refresh=True)
        mic_label = _mic_label_for(mic_idx)

        print(
            f"[AGENT] Loading faster-whisper '{cfg.whisper_model}' "
            f"(device={cfg.whisper_device}, compute={cfg.whisper_compute_type})..."
        )
        stt = WhisperTranscriber(
            model_size=cfg.whisper_model,
            device=cfg.whisper_device,
            compute_type=cfg.whisper_compute_type,
        )
        recorder = PTTRecorder(device=mic_idx, sample_rate=16000)
        stop_event = threading.Event()
        process_lock = threading.Lock()
        mic_lock = threading.Lock()

        def _switch_to_next_mic(speak_confirm: bool = True) -> bool:
            """Refresh PortAudio devices and cycle to the next working microphone live."""
            with mic_lock:
                working = list_working_mics(refresh=True, probe=True)
                if not working:
                    print("\n[MIC] No working microphones found.")
                    if speak_confirm:
                        tts.speak("No working microphone found.")
                    return False
                cur_pos = next((i for i, d in enumerate(working) if d.index == recorder.device), -1)
                next_dev = working[(cur_pos + 1) % len(working)]
                recorder.device = next_dev.index
                short_name = next_dev.display_name.split("[")[0].strip()
                print(f"\n[MIC] Switched to [{next_dev.index}] {next_dev.display_name}")
                if speak_confirm:
                    tts.speak(f"Microphone set to {short_name}.")
                return True

        def _on_press() -> None:
            try:
                recorder.start()
                print("\n[PTT] Listening — speak now...", end="", flush=True)
            except Exception as first_err:
                print(f"\n[AUDIO] Current mic unavailable ({first_err}); scanning working mics...")
                if _switch_to_next_mic(speak_confirm=False):
                    try:
                        recorder.start()
                        print("[PTT] Listening on fallback mic — speak now...", end="", flush=True)
                        return
                    except Exception:
                        pass
                tts.speak("I can't open the microphone.")

        def _on_release() -> None:
            audio = recorder.stop()
            dur_s = len(audio) / 16000.0
            if dur_s < 0.2:
                print(" (ignored short tap)")
                return
            print(f" transcribing {dur_s:.1f}s...")
            with process_lock:
                text, stats = stt.transcribe_with_stats(audio)
                print(
                    f"[STT] peak={stats.raw_peak:.4f} rms={stats.raw_rms:.4f} gain={stats.gain:.1f}x -> {text!r}"
                )
                if not text:
                    tts.speak("I didn't hear that clearly, please try again.")
                    return
                handle_transcript(text, client, tts, cfg, llm=llm)

        brain_desc = (
            f"Gemini({cfg.gemini_model or 'unset'})"
            + (" + Ollama fallback" if cfg.ollama_enabled else "")
            if llm is not None
            else "Rule-based"
        )
        print(f"[AGENT] Ready! Hold [{cfg.ptt_key.upper()}] to speak | Press [{cfg.mic_switch_key.upper()}] anytime to switch mic | Ctrl+C quits.")
        print(f"[AGENT] Backend={cfg.api_url}  Brain={brain_desc}  Mic={mic_label}  TTS={cfg.tts_engine}")
        tts.speak("Aegis rover ready.")
        hotkeys = {cfg.mic_switch_key: lambda: _switch_to_next_mic(speak_confirm=True)}
        try:
            run_ptt_loop(cfg.ptt_key, _on_press, _on_release, stop_event, hotkeys=hotkeys)
        except KeyboardInterrupt:
            stop_event.set()
            print("\n[AGENT] Exiting.")
        return 0
    finally:
        tts.close()


if __name__ == "__main__":
    sys.exit(main())
