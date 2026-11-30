"""Unit tests for Stage 1 rule-based voice intent parser."""

import unittest

from voice_agent.intent_parser import classify_confirmation, parse_intent


class TestIntentParser(unittest.TestCase):
    def test_directions_with_default_duration(self):
        cases = [
            ("move forward", "F"),
            ("go ahead", "F"),
            ("move backward", "B"),
            ("go back", "B"),
            ("reverse", "B"),
            ("turn left", "L"),
            ("steer right", "R"),
        ]
        for phrase, expected_dir in cases:
            with self.subTest(phrase=phrase):
                intent = parse_intent(phrase, default_seconds=2.0)
                self.assertEqual(intent.action, "drive")
                self.assertEqual(intent.dir, expected_dir)
                self.assertEqual(intent.seconds, 2.0)
                self.assertFalse(intent.duration_specified)

    def test_digit_durations(self):
        self.assertEqual(parse_intent("move forward for 5 seconds").seconds, 5.0)
        self.assertEqual(parse_intent("reverse for 2.5 sec").seconds, 2.5)
        self.assertEqual(parse_intent("turn left 3s").seconds, 3.0)
        self.assertEqual(parse_intent("turn right for 1").seconds, 1.0)
        self.assertTrue(parse_intent("move forward for 4 seconds").duration_specified)

    def test_word_number_durations(self):
        self.assertEqual(parse_intent("move forward for five seconds").seconds, 5.0)
        self.assertEqual(parse_intent("reverse two seconds").seconds, 2.0)
        self.assertEqual(parse_intent("go forward for twelve seconds").seconds, 12.0)
        self.assertEqual(parse_intent("move forward for twenty-five seconds").seconds, 25.0)
        self.assertEqual(parse_intent("move forward for two and a half seconds").seconds, 2.5)
        self.assertEqual(parse_intent("turn left for half a second").seconds, 0.5)
        self.assertEqual(parse_intent("turn right for a second").seconds, 1.0)

    def test_stop_keywords_always_win(self):
        for phrase in ("stop", "halt", "emergency", "emergency stop!", "stop moving forward", "abort", "freeze"):
            with self.subTest(phrase=phrase):
                intent = parse_intent(phrase)
                self.assertEqual(intent.action, "stop")
                self.assertEqual(intent.dir, "S")

    def test_temporal_right_now_with_forward(self):
        intent = parse_intent("move forward right now")
        self.assertEqual(intent.action, "drive")
        self.assertEqual(intent.dir, "F")

        intent_r = parse_intent("turn right now")
        self.assertEqual(intent_r.action, "drive")
        self.assertEqual(intent_r.dir, "R")

    def test_unknown_and_invalid_phrases(self):
        for phrase in ("", "   ", "hello rover", "play some music", "five seconds", "turn left and right"):
            with self.subTest(phrase=phrase):
                intent = parse_intent(phrase)
                self.assertEqual(intent.action, "unknown")
                self.assertIn("didn't catch", intent.spoken_reply.lower())

        zero_dur = parse_intent("move forward for zero seconds")
        self.assertEqual(zero_dur.action, "invalid_duration")

    def test_stage2_status_intents_without_llm(self):
        cases = [
            ("what is the motor speed", "speed"),
            ("check speed a and b", "speed"),
            ("what angle is the servo", "servo"),
            ("servo mode", "servo"),
            ("what is the temperature", "temperature"),
            ("what is the humidity", "humidity"),
            ("tell me the temperature and humidity", "environment"),
            ("what is the gas level right now", "gas"),
            ("is the gas safe", "gas"),
            ("status report", "all"),
            ("check all sensors", "all"),
        ]
        for phrase, expected_topic in cases:
            with self.subTest(phrase=phrase):
                intent = parse_intent(phrase)
                self.assertEqual(intent.action, "status")
                self.assertEqual(intent.topic, expected_topic)

    def test_stop_still_beats_status_keywords(self):
        intent = parse_intent("stop checking sensor status")
        self.assertEqual(intent.action, "stop")
        self.assertEqual(intent.dir, "S")

    def test_distance_and_chained_drive_sequences(self):
        dist = parse_intent("what is the current distance to the obstacle?")
        self.assertEqual(dist.action, "status")
        self.assertEqual(dist.topic, "distance")

        nodes = parse_intent("which esp is connected now?")
        self.assertEqual(nodes.action, "status")
        self.assertEqual(nodes.topic, "nodes")

        seq = parse_intent("move forward then right", default_seconds=2.0)
        self.assertEqual(seq.action, "drive_sequence")
        self.assertEqual([(s.dir, s.seconds) for s in seq.steps], [("F", 2.0), ("R", 2.0)])

        seq_timed = parse_intent("go ahead for 3 seconds, turn left for 1.5s, and then reverse", default_seconds=2.0)
        self.assertEqual(seq_timed.action, "drive_sequence")
        self.assertEqual([(s.dir, s.seconds) for s in seq_timed.steps], [("F", 3.0), ("L", 1.5), ("B", 2.0)])

    def test_setting_change_intents_and_confirmations(self):
        s_spd = parse_intent("change motor speed to 80")
        self.assertEqual(s_spd.action, "propose_settings")
        self.assertEqual(s_spd.settings, {"speed": 80})

        s_combo = parse_intent("set servo angle to 45 degrees and ultrasonic safety distance to 30 cm")
        self.assertEqual(s_combo.action, "propose_settings")
        self.assertEqual(s_combo.settings, {"servo_angle": 45, "stop_cm": 30})

        s_sweep = parse_intent("switch servo to auto sweep")
        self.assertEqual(s_sweep.action, "propose_settings")
        self.assertEqual(s_sweep.settings, {"servo_mode": "sweep"})

        self.assertEqual(classify_confirmation("yes, go ahead"), "confirm")
        self.assertEqual(classify_confirmation("confirm please"), "confirm")
        self.assertEqual(classify_confirmation("no, cancel"), "cancel")
        self.assertEqual(classify_confirmation("actually set speed to 60"), "")


if __name__ == "__main__":
    unittest.main()
