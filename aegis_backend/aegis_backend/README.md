# Aegis Rover Command - FastAPI backend

1. Supabase: run your existing schema migration once (SQL editor). Tables used: telemetry_logs, safety_alerts, device_nodes, vision_snapshots.
2. Settings live in `config/.env` (database, hotspot, thresholds). Hotspot: Windows, 2.4 GHz, laptop = 192.168.137.1.
3. Double-click `run.bat`  ->  dashboard at http://localhost:8000
4. Firmware is in `firmware/` with the hotspot already filled in. Change `config/.env`, then `python tools/apply_wifi.py` re-patches all sketches.
   Still needed in glove_esp.ino: `mainMac` = the MAC the main ESP prints at boot.
5. Windows Firewall: allow port 8000 (admin prompt): netsh advfirewall firewall add rule name="Aegis" dir=in action=allow protocol=TCP localport=8000

ESP protocol: ws://192.168.137.1:8000/ws/<main|glove|cam>, JSON {"device","seq","uptime_ms","rssi","data":{...}}.
Manual dashboard controls only set servo angle/mode, motor speed config, and E-STOP (speed 0); Stage 1 voice driving uses the validated `/api/voice/drive` endpoint.

---

## Voice Drive (Stage 1)

### Hardware Checklist (run in this order)
- [ ] **Wheels OFF the ground** (prop the chassis on a stand or block before testing any drive command)
- [ ] Flash the updated `firmware/main_esp/main_esp.ino` to the Main ESP32 (review the diff first)
- [ ] Start the Windows 2.4 GHz Mobile Hotspot (`192.168.137.1`), then power on Main ESP32 (and optionally Glove ESP32)
- [ ] Verify Main ESP32 shows **ONLINE** in the dashboard and ultrasonic distance + motor speeds (`speedA`, `speedB` > 0) are set
- [ ] Keep E-STOP released (button says `E-STOP`, not `RELEASE E-STOP`), and keep your hand near the physical power switch / E-STOP button

### Install
From `...\aegis_backend\aegis_backend` (where `requirements.txt` and `app/` live), install the backend and voice agent dependencies into `..\.venv`:
```powershell
uv pip install --python ..\.venv\Scripts\python.exe -r requirements.txt -r voice_agent\requirements.txt
```
*(Or if `pip` is available in your venv: `..\.venv\Scripts\python.exe -m pip install -r requirements.txt -r voice_agent\requirements.txt`.)*

Settings live in `aegis_backend/config/.env` (all values can be edited there):
- `DEFAULT_DRIVE_S=2` — default duration when no time is spoken
- `MAX_DRIVE_S=10`, `MAX_DRIVE_REV_S=3`, `MAX_DRIVE_TURN_S=3` — safety duration clamps (forward vs blind reverse/turn)
- `VOICE_RATE_LIMIT_S=1.5` — minimum gap between voice drive commands
- `VOICE_SECRET=...` — shared local header secret (`X-Voice-Token`)
- `PTT_KEY=space` — push-to-talk key (hold to speak, release to send)
- `MIC_SWITCH_KEY=f9` — tap anytime while running to switch to the next working mic (no restart needed)
- `MIC_DEVICE=auto` — `auto` prefers an active Bluetooth Hands-Free headset and falls back to the laptop mic (or set an index, partial name, or comma priority list like `Noise Buds N1, Rockerz 202, Realtek`)
- `WHISPER_MODEL=base` — local `faster-whisper` model (`tiny`, `base`, `small`)

### Pick Your Microphone (`MIC_DEVICE`)
With `MIC_DEVICE=auto`, switching Bluetooth earbuds is automatic. You can also list or interactively choose working mics from `...\aegis_backend\aegis_backend`:
```powershell
..\.venv\Scripts\python.exe -m voice_agent.agent --list-mics
..\.venv\Scripts\python.exe -m voice_agent.agent --pick-mic
```
Or tap **F9** while `voice_agent.agent` is running to switch between working mics live.

### How to Run
1. **Terminal 1 — Start the FastAPI backend** (from `...\aegis_backend\aegis_backend`):
   ```powershell
   ..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
2. **Optional Terminal 2 — Run the ESP simulator without hardware**:
   ```powershell
   ..\.venv\Scripts\python.exe tools/esp_sim.py --host 127.0.0.1 --port 8000 --speed 60 --dist 100
   ```
3. **Terminal 3 — Start the standalone voice agent**:
   ```powershell
   ..\.venv\Scripts\python.exe -m voice_agent.agent
   ```
   Hold **Space**, say e.g. `"move forward for 3 seconds"` / `"turn left"` / `"stop"`, and release **Space**.
   *(To test without a microphone using keyboard typing: add `--text`.)*

### Run Automated Tests (No Hardware Needed)
From `...\aegis_backend\aegis_backend`:
```powershell
..\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Status Answers (Stage 2)

Ask the rover about its live state (rule-based, no LLM; replies **"not responding"** if a reading is missing, null, `dht_ok=false`, or telemetry is older than 5 seconds):
- **Obstacle distance**: `"what is the distance to the obstacle"`, `"how close is the obstacle"` (plus current ultrasonic safety stop threshold in cm)
- **Connected ESP nodes**: `"which esp is connected now"`, `"which devices are online"`
- **Motor speed**: `"what is the motor speed"`
- **Servo angle & mode**: `"what angle is the servo"`, `"servo mode"`
- **Temperature & humidity**: `"what is the temperature"`, `"what is the humidity"`, `"temperature and humidity"`
- **Gas & safety level**: `"what is the gas level"`, `"is the gas safe"` (`< 1500` SAFE, `1500–2499` WARNING, `>= 2500` DANGER)
- **Full summary**: `"status report"` / `"check all sensors"`

## Chained Movement & Confirmed Settings
- **Chained movements in one go**: `"move forward then right"` or `"move forward for 3 seconds then turn left for 2 seconds"` runs sequentially on the backend and aborts automatically if stopped or blocked by an obstacle.
- **Confirmed tuning (`motor speed`, `servo angle / sweep`, `ultrasonic safety distance`)**: Ask e.g. `"set motor speed to 80 and ultrasonic safety distance to 30 cm"` or `"set servo angle to 45 degrees"`. The rover validates the limits first (`speed` `0–100%`, `servo_angle` `0–180°`, `stop_cm` `5–100 cm`) and always asks for confirmation (`yes`/`confirm` to apply, `no`/`cancel` to abort) before updating the hardware.

### Simulate Sensor Faults & Gas Thresholds (No Hardware)
```powershell
# Warning gas + failed DHT11 sensor
..\.venv\Scripts\python.exe tools/esp_sim.py --host 127.0.0.1 --port 8000 --gas 1800 --no-dht
```

---

## Natural Language Agent (Stage 3)

Stage 3 replaces the rule-based parser with a friendly rover companion LLM that infers Stage 1/2 tools (`drive`, `stop_car`, `get_status`) and **speaks every reply aloud** (in both voice PTT mode and `--text` chat mode; pass `--silent` to mute).

### Setup (Free Options Only)
1. Get a free Google AI Studio key from [https://aistudio.google.com/](https://aistudio.google.com/) and check the exact Flash model ID shown in AI Studio (for example `gemini-3.5-flash-lite` or `gemini-2.5-flash`).
2. Add them to `config/.env`:
   ```dotenv
   WHISPER_MODEL=small.en        # accurate English STT (use base.en for lower CPU latency)
   TTS_ENGINE=elevenlabs         # female ElevenLabs voice (falls back to female Windows SAPI5 if key blank/unavailable)
   ELEVENLABS_API_KEY=your-elevenlabs-key
   ELEVENLABS_VOICE_ID=EXAVITQu4vr4xnSDxMaL
   GEMINI_API_KEY=your-google-ai-studio-key
   GEMINI_MODEL=gemini-3.5-flash-lite
   GEMINI_FALLBACK_MODELS=gemini-2.5-flash,gemini-flash-latest
   ```
3. *(Optional local fallback)* Install Ollama, pull a small tool-calling model (`ollama pull qwen2.5:3b`), and set `OLLAMA_ENABLED=true` in `config/.env`.

### Database Q&A & Persona
- **Read-only historical DB queries**: Ask questions like *"what was the temp at 10 am"*, *"how many critical gas alerts happened yesterday"*, or *"when did the car turn on last"*. The agent runs safe read-only `SELECT` queries (`POST /api/voice/db/query`) against `telemetry_logs`, `safety_alerts`, `device_nodes`, `vehicle_sessions`, and `vision_snapshots` (excluding auth tables & raw binary frames) and honestly tells you when no matching record exists.
- **Playful companion voice**: Stage 3 uses a playful, lightly teasing female rover personality backed by ElevenLabs female TTS (`Sarah` default) with automatic local female SAPI5 fallback (`Zira` / `Hazel`).

### Speech-to-Text Tuning & Diagnostics
- Quiet microphones (such as Bluetooth Hands-Free headsets) get automatic gain normalization (`preprocess_speech_audio`), rover-domain `initial_prompt`, and an automatic `vad_filter=False` retry if soft speech is trimmed by VAD.
- Watch the console `[STT] peak=... rms=... gain=... -> '...'` line to verify mic level (`gain=1.0x` on loud mics, up to `20.0x` on quiet headsets).

### Safety Invariants
- **Stop / halt / emergency** still bypass the LLM via instant keyword matching and immediately cancel any active multi-step sequence.
- The LLM only chooses `drive`, `drive_sequence`, `stop_car`, `get_status`, `query_database`, and `propose_setting_change` tools; `validate_voice_drive()`, `/api/voice/settings` confirmation gating, read-only SQL checks, and the ESP32 firmware safety checks stay strictly deterministic.
- Transient `503` high-demand / timeout / `429` errors automatically step through `GEMINI_FALLBACK_MODELS`, then fall back to Ollama (if enabled) or speak a short apology without crashing.
