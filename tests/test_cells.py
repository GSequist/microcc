"""Cell grid: ANSI round trip, wide chars, clipping, rect split, frame diff."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tui_native import cells_  # noqa: E402
from micro_cc.tui_native.cells_ import CURSOR_MARKER, Grid, diff, split  # noqa: E402


class TestCells(unittest.TestCase):
    def test_ansi_round_trip_keeps_styles_links_and_caret(self):
        line = f"\x1b[1;38;2;74;138;104mesc\x1b[0m a\x1b]8;;http://x\x07ln\x1b]8;;\x07{CURSOR_MARKER}z"
        g = Grid(20)
        g.blit((0, 0, 20, 1), [line])
        self.assertEqual(g.row_text(0).rstrip(), "esc alnz")
        self.assertEqual(g.caret, (7, 0))
        back = Grid(20)
        back.blit((0, 0, 20, 1), g.to_lines())
        self.assertEqual((back.ch, back.st, back.caret), (g.ch, g.st, g.caret))

    def test_wide_chars_take_two_cells_and_never_split(self):
        g = Grid(6, 1)
        g.put(0, 0, "日本x")
        self.assertEqual(g.ch[0], ["日", "", "本", "", "x", " "])
        g.put(1, 0, "Z")  # right half of 日: the left half turns blank
        self.assertEqual(g.row_text(0), " Z本x ")
        g.blit((0, 0, 3, 1), ["ab日"])  # 日 would straddle the rect edge
        self.assertEqual(g.row_text(0)[:4], "ab  ")

    def test_put_and_blit_clip_to_rect(self):
        g = Grid(10, 2)
        g.fill((0, 0, 10, 2), char=".")
        g.put(2, 0, "abcdef", clip=(0, 0, 5, 1))
        g.blit((6, 1, 3, 1), ["xyzw"])
        self.assertEqual([g.row_text(0), g.row_text(1)], ["..abc.....", "......xyz."])

    def test_paste_clips_to_rect(self):
        src = Grid(6, 3)
        src.fill((0, 0, 6, 3), char="#")
        g = Grid(8, 4)
        g.paste(src, (5, 2, 2, 5))
        self.assertEqual([g.row_text(y) for y in range(4)], ["        ", "        ", "     ## ", "     ## "])

    def test_svg_keeps_every_background_under_a_text_run(self):
        g = Grid(4, 1)
        g.put(0, 0, "abcd", cells_.style(fg="#ffffff", bg="#102030"))
        self.assertEqual(g.to_svg().count('fill="#102030"'), 4)

    def test_split_fixed_and_flex(self):
        self.assertEqual(split((0, 0, 10, 4), "cols", [3, -1, -1], gap=1), [(0, 0, 3, 4), (4, 0, 2, 4), (7, 0, 3, 4)])
        self.assertEqual(sum(r[3] for r in split((0, 0, 1, 7), "rows", [-1, -1, -1])), 7)

    def test_diff_writes_only_the_changed_span(self):
        a, b = Grid(20, 3), Grid(20, 3)
        for g in (a, b):
            g.put(0, 0, "same line")
            g.put(0, 2, "tail stays")
        b.put(5, 1, "new", cells_.style(bold=True))
        out = diff(a, b)
        self.assertIn("\x1b[2;6H", out)
        self.assertNotIn("same", out)
        self.assertNotIn("tail", out)
        self.assertIn("\x1b[2J", diff(None, b))

    def test_kitty_escape_rides_on_its_cell(self):
        seq = "\x1b_Ga=T,i=77,q=2;AAAA\x1b\\"
        g = Grid(10, 1)
        g.blit((0, 0, 10, 1), [seq + "hi"])
        self.assertEqual(g.images, {77})
        self.assertTrue(g.to_lines()[0].startswith(seq))
        self.assertEqual(g.row_text(0).rstrip(), "hi")


if __name__ == "__main__":
    unittest.main()
