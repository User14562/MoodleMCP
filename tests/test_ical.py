"""Calendar export must preserve UTF-8 across physical line folds."""

import unittest

from moodle_mcp.core import _build_ical, _ical_fold


class CalendarFoldTests(unittest.TestCase):
    def test_multibyte_character_at_fold(self):
        for char in ("ä", "界", "📚"):
            size = len(char.encode())
            for boundary in (75, 75 + 74):
                for available in range(1, size + 1):
                    with self.subTest(char=char, boundary=boundary, available=available):
                        prefix = "x" * (boundary - available)
                        line = prefix + char + "end"
                        parts = _ical_fold(line)
                        self.assertTrue(all(len(p.encode()) <= 75 for p in parts))
                        self.assertTrue(all(p.startswith(" ") for p in parts[1:]))
                        self.assertEqual(parts[0] + "".join(p[1:] for p in parts[1:]), line)
                        self.assertEqual(parts[-1], " end" if available == size else " " + char + "end")

    def test_calendar_summary_ending_in_multibyte_text(self):
        name = "a" * 66 + "ä" + "📚" * 40
        calendar = _build_ical([{"id": 1, "timestart": 123456, "name": name}])
        self.assertIn("SUMMARY:" + name + "\r\n", calendar.replace("\r\n ", ""))
        self.assertTrue(all(len(line.encode()) <= 75 for line in calendar.split("\r\n")))
