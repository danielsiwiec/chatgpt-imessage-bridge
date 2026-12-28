from datetime import datetime
import unittest

from bridge.reader.display import clean_text, stamp


class DisplayTests(unittest.TestCase):
    def test_redact_before_clipping(self):
        for value in ("Your login code is 1-2-3", "password reset", "https://example.test/?token=example"):
            self.assertEqual(clean_text("x" * 2000 + " " + value), "[sensitive message hidden]")
        self.assertEqual(clean_text("x" * 1501), "x" * 1500 + "…")

    def test_clean_control_characters_and_preserve_joined_emoji(self):
        self.assertEqual(clean_text(" 👩‍💻\r\nok\u202e\u0000 "), "👩‍💻\nok")
        self.assertEqual(clean_text("\ufffc"), "[no displayable text]")

    def test_apple_timestamp_scales(self):
        for scale in (1, 1000, 10**6, 10**9):
            timestamp = datetime.fromisoformat(stamp(700_000_000 * scale))
            self.assertEqual(timestamp.timestamp(), 1_678_307_200)
        for raw in (True, -1, "1", 0):
            with self.assertRaises(ValueError):
                stamp(raw)
