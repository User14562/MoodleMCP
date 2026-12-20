import unittest

from moodle_mcp.core import _ical_fold


def _unfold(parts):
    return "".join(
        part[1:] if index else part for index, part in enumerate(parts)
    )


class IcalFoldTests(unittest.TestCase):
    def test_fold_keeps_multibyte_char_after_lead_byte_at_first_boundary(self):
        line = "a" * 74 + "ä" + "b" * 10

        parts = _ical_fold(line)

        self.assertEqual(parts, ["a" * 74, " ä" + "b" * 10])
        self.assertEqual(_unfold(parts), line)
        self.assertTrue(all(len(part.encode("utf-8")) <= 75 for part in parts))

    def test_fold_keeps_multibyte_char_after_lead_byte_at_continuation_boundary(self):
        line = "a" * 75 + "b" * 73 + "ä" + "c" * 5

        parts = _ical_fold(line)

        self.assertEqual(parts[0], "a" * 75)
        self.assertEqual(parts[1], " " + "b" * 73)
        self.assertEqual(parts[2], " ä" + "c" * 5)
        self.assertEqual(_unfold(parts), line)
        self.assertTrue(all(len(part.encode("utf-8")) <= 75 for part in parts))

    def test_fold_handles_mixed_multibyte_text_across_lines(self):
        line = "é" * 60 + "中文文本" * 10

        parts = _ical_fold(line)

        self.assertEqual(_unfold(parts), line)
        self.assertTrue(all(len(part.encode("utf-8")) <= 75 for part in parts))


if __name__ == "__main__":
    unittest.main()
