"""Unit tests for SimulatedMainESP covering all Stage 1 drive & safety rules."""

import unittest

from tools.esp_sim import SimulatedMainESP


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestSimulatedMainESP(unittest.TestCase):
    def test_drive_completes_on_timer(self):
        clk = _FakeClock()
        esp = SimulatedMainESP(speed_a=65, speed_b=65, distance_cm=80, clock_fn=clk)
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 2000, "id": 7})

        tel = esp.telemetry_payload()["data"]
        self.assertTrue(tel["drive_active"])
        self.assertEqual(tel["drive_dir"], "F")
        self.assertEqual(tel["drive_id"], 7)
        self.assertEqual(tel["drive_remaining_ms"], 2000)
        self.assertGreater(esp.motor_pwm_a, 0)

        clk.advance(2.1)
        esp.tick()
        tel = esp.telemetry_payload()["data"]
        self.assertFalse(tel["drive_active"])
        self.assertEqual(tel["drive_dir"], "S")
        self.assertEqual(tel["drive_remaining_ms"], 0)
        self.assertEqual(tel["drive_end_reason"], "done")
        self.assertEqual(esp.dir_state, "S")
        self.assertEqual(esp.motor_pwm_a, 0)

    def test_ms_clamped_to_10000_on_esp(self):
        clk = _FakeClock()
        esp = SimulatedMainESP(speed_a=60, speed_b=60, distance_cm=80, clock_fn=clk)
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 25000, "id": 2})

        self.assertLessEqual(esp.telemetry_payload()["data"]["drive_remaining_ms"], 10000)
        clk.advance(10.05)
        esp.tick()
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "done")

    def test_refuses_when_speed_zero(self):
        esp = SimulatedMainESP(speed_a=0, speed_b=60, distance_cm=80)
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 2000, "id": 3})
        tel = esp.telemetry_payload()["data"]
        self.assertFalse(tel["drive_active"])
        self.assertEqual(tel["drive_end_reason"], "refused_speed0")
        self.assertEqual(esp.motor_pwm_a, 0)

    def test_forward_refused_if_blocked_but_reverse_allowed(self):
        esp = SimulatedMainESP(speed_a=60, speed_b=60, stop_cm=20, distance_cm=12)
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 2000, "id": 4})
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "blocked")

        esp.handle_message({"cmd": "drive", "dir": "B", "ms": 1500, "id": 5})
        self.assertTrue(esp.drive_active)
        self.assertEqual(esp.drive_dir, "B")

    def test_obstacle_during_forward_ends_drive_and_does_not_auto_resume(self):
        clk = _FakeClock()
        esp = SimulatedMainESP(speed_a=60, speed_b=60, stop_cm=20, distance_cm=80, clock_fn=clk)
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 5000, "id": 6})
        self.assertTrue(esp.drive_active)

        clk.advance(0.5)
        esp.set_distance(10)
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "blocked")
        self.assertEqual(esp.dir_state, "S")
        self.assertEqual(esp.motor_pwm_a, 0)

        # Path clears -> MUST NOT auto-resume
        esp.set_distance(90)
        esp.tick()
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.dir_state, "S")
        self.assertEqual(esp.motor_pwm_a, 0)

    def test_glove_override_wins_and_idle_glove_does_not(self):
        esp = SimulatedMainESP(speed_a=60, speed_b=60, distance_cm=80)
        esp.set_glove("S", linked=True)  # flat hand idle packet
        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 5000, "id": 8})
        self.assertTrue(esp.drive_active)

        # Idle 'S' while voice active must not cancel voice drive
        esp.set_glove("S", linked=True)
        esp.tick()
        self.assertTrue(esp.drive_active)

        # Hand tilts right -> cancels voice drive and takes over
        esp.set_glove("R", linked=True)
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "override")
        self.assertEqual(esp.dir_state, "R")

    def test_stop_and_ws_disconnect_end_drive(self):
        esp = SimulatedMainESP(speed_a=60, speed_b=60, distance_cm=80)
        esp.handle_message({"cmd": "drive", "dir": "L", "ms": 2000, "id": 9})
        self.assertTrue(esp.drive_active)
        esp.handle_message({"cmd": "drive", "dir": "S", "ms": 0, "id": 9})
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "stopped")

        esp.handle_message({"cmd": "drive", "dir": "F", "ms": 2000, "id": 10})
        self.assertTrue(esp.drive_active)
        esp.on_ws_disconnect()
        self.assertFalse(esp.drive_active)
        self.assertEqual(esp.drive_end_reason, "disconnect")
        self.assertEqual(esp.motor_pwm_a, 0)


if __name__ == "__main__":
    unittest.main()
