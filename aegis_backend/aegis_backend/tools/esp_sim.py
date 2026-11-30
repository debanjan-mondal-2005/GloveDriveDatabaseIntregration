"""Fake Main ESP32 simulator supporting WebSocket telemetry, glove override, and Stage 1 voice drive.

Run standalone against a local backend for hardware-free testing:
    python tools/esp_sim.py --host 127.0.0.1 --port 8000 --speed 60 --dist 80
"""

import argparse
import asyncio
import json
import sys
import time
from typing import Callable

VOICE_DRIVE_MAX_MS = 10000


class SimulatedMainESP:
    """Deterministic software twin of firmware/main_esp/main_esp.ino."""

    def __init__(
        self,
        *,
        speed_a: int = 60,
        speed_b: int = 60,
        stop_cm: int = 20,
        distance_cm: int = 100,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock_fn or time.monotonic
        self._boot_t = self._clock()
        self.seq = 0
        self.rssi = -52

        self.speed_a = int(speed_a)
        self.speed_b = int(speed_b)
        self.stop_cm = max(5, min(100, int(stop_cm)))
        self.distance_cm = int(distance_cm)
        self.near_count = 2 if self.distance_cm <= self.stop_cm else 0
        self.blocked = self.near_count >= 2
        self._prev_blocked = self.blocked

        self.dir_state = "S"
        self.motor_pwm_a = 0
        self.motor_pwm_b = 0

        self.servo = 90
        self.servo_mode = "sweep"
        self.temp_c: float | None = 25.4
        self.hum_pct: float | None = 54.0
        self.dht_ok = True
        self.gas_raw = 420

        self.glove_link = False
        self.glove_cmd = "S"
        self.glove_packets = 0
        self._prev_glove_cmd = "\0"
        self._glove_non_stop_seen = False

        self.ws_connected = True

        self.drive_active = False
        self.drive_dir = "S"
        self.drive_end_s = 0.0
        self.drive_id = 0
        self.drive_end_reason = ""

    @staticmethod
    def _gas_state(gas_raw: int) -> str:
        if gas_raw >= 2500:
            return "DANGER"
        if gas_raw >= 1500:
            return "Warning"
        return "Normal"

    def _apply_motors(self) -> None:
        if self.dir_state == "F" and self.blocked:
            self._stop_motors()
            return
        if self.dir_state not in ("F", "B", "L", "R"):
            self._stop_motors()
            return
        self.motor_pwm_a = int(round(self.speed_a * 255 / 100))
        self.motor_pwm_b = int(round(self.speed_b * 255 / 100))

    def _stop_motors(self) -> None:
        self.motor_pwm_a = 0
        self.motor_pwm_b = 0

    def _end_voice_drive(self, reason: str, stop_car: bool = True) -> None:
        self.drive_active = False
        self.drive_dir = "S"
        self.drive_end_s = 0.0
        self.drive_end_reason = reason
        if stop_car:
            self.dir_state = "S"
            self._stop_motors()

    def _process_command(self, cmd: str) -> None:
        self.dir_state = cmd if cmd in ("F", "B", "L", "R") else "S"
        self._apply_motors()

    def set_distance(self, distance_cm: int, *, immediate: bool = True) -> None:
        """Update simulated ultrasonic distance; optional immediate=True triggers obstacle debounce right away."""
        self.distance_cm = int(distance_cm)
        if self.distance_cm <= self.stop_cm:
            self.near_count = 2 if immediate else min(self.near_count + 1, 5)
        else:
            self.near_count = 0
        self.blocked = self.near_count >= 2

        if self.drive_active and self.drive_dir == "F" and (self.blocked or self.distance_cm <= self.stop_cm):
            self._end_voice_drive("blocked", stop_car=True)

        if self.blocked != self._prev_blocked:
            self._prev_blocked = self.blocked
            self._apply_motors()

    def set_glove(self, cmd: str, *, linked: bool = True) -> None:
        """Simulate receiving an ESP-NOW packet (or link drop if linked=False)."""
        c = (cmd or "S").upper()
        if c not in ("F", "B", "L", "R", "S"):
            c = "S"
        self.glove_link = linked
        if linked:
            self.glove_cmd = c
            self.glove_packets += 1
            if c != "S":
                self._glove_non_stop_seen = True
        self._glove_loop()

    def on_ws_connect(self) -> None:
        self.ws_connected = True

    def on_ws_disconnect(self) -> None:
        self.ws_connected = False
        if self.drive_active:
            self._end_voice_drive("disconnect", stop_car=True)

    def _voice_drive_loop(self) -> None:
        if not self.drive_active:
            return
        if not self.ws_connected:
            self._end_voice_drive("disconnect", stop_car=True)
            return
        if self.speed_a <= 0 or self.speed_b <= 0:
            self._end_voice_drive("refused_speed0", stop_car=True)
            return
        if self.drive_dir == "F" and (self.blocked or self.distance_cm <= self.stop_cm):
            self._end_voice_drive("blocked", stop_car=True)
            return
        if self._clock() >= self.drive_end_s:
            self._end_voice_drive("done", stop_car=True)
            return
        if self.dir_state != self.drive_dir:
            self.dir_state = self.drive_dir
            self._apply_motors()

    def _glove_loop(self) -> None:
        cmd = self.glove_cmd if self.glove_link else "S"
        non_stop = self._glove_non_stop_seen
        self._glove_non_stop_seen = False

        if self.drive_active and (cmd != "S" or non_stop):
            self._end_voice_drive("override", stop_car=(cmd == "S"))
            if cmd != "S":
                self._prev_glove_cmd = "\0"

        if not self.drive_active and cmd != self._prev_glove_cmd:
            self._process_command(cmd)
            self._prev_glove_cmd = cmd

    def tick(self) -> None:
        """Advance sensor, voice drive timer, and glove loops (matches main_esp loop order)."""
        self._voice_drive_loop()
        self._glove_loop()

    def handle_message(self, payload: str | dict) -> dict | None:
        """Process a JSON command from the laptop hub, matching main_esp.ino handleHubMessage."""
        doc = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(doc, dict):
            return None
        cmd = str(doc.get("cmd") or "")

        if cmd == "ping":
            return {"type": "pong", "n": int(doc.get("n", 0))}

        if cmd == "servo":
            if isinstance(doc.get("angle"), (int, float)):
                self.servo = max(0, min(180, int(doc["angle"])))
                self.servo_mode = "manual"
            elif doc.get("mode") == "sweep":
                self.servo_mode = "sweep"
            return None

        if cmd == "config":
            changed = False
            if doc.get("speedA") is not None:
                self.speed_a = max(0, min(100, int(doc["speedA"])))
                changed = True
            if doc.get("speedB") is not None:
                self.speed_b = max(0, min(100, int(doc["speedB"])))
                changed = True
            if doc.get("stop_cm") is not None:
                self.stop_cm = max(5, min(100, int(doc["stop_cm"])))
                changed = True
            if changed:
                self.set_distance(self.distance_cm, immediate=True)
                if self.drive_active and (self.speed_a <= 0 or self.speed_b <= 0):
                    self._end_voice_drive("stopped", stop_car=True)
                else:
                    self._apply_motors()
            return None

        if cmd == "drive":
            d = str(doc.get("dir") or "S").upper()[:1]
            if d not in ("F", "B", "L", "R", "S"):
                d = "S"
            raw_ms = int(doc.get("ms") or 0)
            clamped_ms = max(0, min(VOICE_DRIVE_MAX_MS, raw_ms))
            drive_id = int(doc.get("id") or 0)
            self.drive_id = drive_id

            if d == "S":
                self._end_voice_drive("stopped", stop_car=True)
                return None

            if self.glove_link and self.glove_cmd != "S":
                self._end_voice_drive("override", stop_car=False)
                return None

            if self.speed_a <= 0 or self.speed_b <= 0:
                self._end_voice_drive("refused_speed0", stop_car=True)
                return None

            if d == "F" and (self.blocked or self.distance_cm <= self.stop_cm):
                self._end_voice_drive("blocked", stop_car=True)
                return None

            if clamped_ms <= 0:
                self._end_voice_drive("done", stop_car=True)
                return None

            self.drive_active = True
            self.drive_dir = d
            self.drive_end_s = self._clock() + (clamped_ms / 1000.0)
            self.drive_end_reason = ""
            self.dir_state = d
            self._apply_motors()
            return None

        return None

    def telemetry_payload(self) -> dict:
        """Build JSON telemetry matching main_esp.ino sendTelemetry()."""
        now = self._clock()
        rem_ms = max(0, int(round((self.drive_end_s - now) * 1000))) if self.drive_active else 0
        seq = self.seq
        self.seq += 1
        return {
            "device": "main",
            "seq": seq,
            "uptime_ms": max(0, int(round((now - self._boot_t) * 1000))),
            "rssi": self.rssi,
            "data": {
                "distance_cm": self.distance_cm,
                "temp_c": self.temp_c if self.dht_ok else None,
                "hum_pct": self.hum_pct if self.dht_ok else None,
                "dht_ok": self.dht_ok,
                "gas_raw": self.gas_raw,
                "gas_state": self._gas_state(self.gas_raw),
                "blocked": self.blocked,
                "dir": self.dir_state,
                "servo": self.servo,
                "servo_mode": self.servo_mode,
                "speedA": self.speed_a,
                "speedB": self.speed_b,
                "stop_cm": self.stop_cm,
                "glove_link": self.glove_link,
                "glove_packets": self.glove_packets,
                "drive_active": self.drive_active,
                "drive_dir": self.drive_dir if self.drive_active else "S",
                "drive_remaining_ms": rem_ms,
                "drive_id": self.drive_id,
                "drive_end_reason": self.drive_end_reason,
                "heap": 195000,
            },
        }


async def run_simulator(
    host: str,
    port: int,
    speed: int,
    dist_cm: int,
    *,
    gas: int = 420,
    temp_c: float = 25.4,
    hum_pct: float = 54.0,
    dht_ok: bool = True,
    servo: int = 90,
    servo_mode: str = "sweep",
) -> None:
    """Connect SimulatedMainESP to ws://<host>:<port>/ws/main until interrupted."""
    import websockets

    uri = f"ws://{host}:{port}/ws/main"
    sim = SimulatedMainESP(speed_a=speed, speed_b=speed, distance_cm=dist_cm)
    sim.gas_raw = int(gas)
    sim.temp_c = float(temp_c)
    sim.hum_pct = float(hum_pct)
    sim.dht_ok = bool(dht_ok)
    sim.servo = max(0, min(180, int(servo)))
    sim.servo_mode = servo_mode
    print(
        f"[SIM] Connecting to {uri} (speed={speed}%, dist={dist_cm}cm, "
        f"gas={sim.gas_raw}, dht_ok={sim.dht_ok}, servo={sim.servo}deg/{sim.servo_mode})..."
    )

    while True:
        try:
            async with websockets.connect(uri) as ws:
                sim.on_ws_connect()
                print("[SIM] Connected as 'main'. Telemetry streaming at 5 Hz. Ctrl+C to quit.")

                async def _recv_loop():
                    async for raw in ws:
                        reply = sim.handle_message(raw)
                        if reply is not None:
                            await ws.send(json.dumps(reply))
                        else:
                            print(
                                f"[SIM] CMD -> dir={sim.dir_state} active={sim.drive_active} "
                                f"id={sim.drive_id} reason={sim.drive_end_reason!r}"
                            )

                async def _send_loop():
                    prev_reason = sim.drive_end_reason
                    while True:
                        sim.tick()
                        if sim.drive_end_reason != prev_reason and sim.drive_end_reason:
                            print(f"[SIM] Drive ended: id={sim.drive_id} reason={sim.drive_end_reason}")
                        prev_reason = sim.drive_end_reason
                        await ws.send(json.dumps(sim.telemetry_payload()))
                        await asyncio.sleep(0.2)

                recv_t = asyncio.create_task(_recv_loop())
                send_t = asyncio.create_task(_send_loop())
                try:
                    done, pending = await asyncio.wait(
                        {recv_t, send_t},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for t in pending:
                        t.cancel()
                    for t in done:
                        exc = t.exception()
                        if exc:
                            raise exc
                finally:
                    sim.on_ws_disconnect()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            sim.on_ws_disconnect()
            print(f"[SIM] Disconnected ({type(exc).__name__}: {exc}); retrying in 2s...")
            await asyncio.sleep(2.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulated Main ESP32 client for Stage 1 & 2")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--speed", type=int, default=60)
    parser.add_argument("--dist", type=int, default=100)
    parser.add_argument("--gas", type=int, default=420, help="Initial gas_raw ADC (0-4095)")
    parser.add_argument("--temp", type=float, default=25.4, help="Initial DHT temperature C")
    parser.add_argument("--hum", type=float, default=54.0, help="Initial DHT humidity pct")
    parser.add_argument("--no-dht", action="store_true", help="Simulate dht_ok=false")
    parser.add_argument("--servo", type=int, default=90, help="Initial servo angle (0-180)")
    parser.add_argument("--servo-mode", choices=("sweep", "manual"), default="sweep")
    args = parser.parse_args(argv)
    try:
        asyncio.run(
            run_simulator(
                args.host,
                args.port,
                args.speed,
                args.dist,
                gas=args.gas,
                temp_c=args.temp,
                hum_pct=args.hum,
                dht_ok=not args.no_dht,
                servo=args.servo,
                servo_mode=args.servo_mode,
            )
        )
    except KeyboardInterrupt:
        print("\n[SIM] Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
