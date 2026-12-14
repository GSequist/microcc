"""ABC fences engraved as braille notation: parsing, geometry checked on the dot raster, wrapping, lyrics, fuzz, limits."""
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_fence_music_")
os.environ.pop("MICRO_CC_POSTGRES_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.utils import fence_, fence_music_ as fm, theme_store_  # noqa: E402

COLORS = tuple(theme_store_.get(k) for k in fence_._THEME_KEYS)
THR = 105


def engrave(code, width=100):
    parsed = fm.parse(code)
    out = fm.engrave(parsed[0], parsed[1], width, COLORS)
    return out[0], out[1]


def lit(arr, x0, x1, y0, y1):
    """Fraction of dots lit in a box (dot coordinates, ends exclusive)."""
    box = arr[max(0, int(y0)):max(0, int(y1)), max(0, int(x0)):max(0, int(x1))]
    return float((box >= THR).mean()) if box.size else 0.0


def rx(S):
    return 0.62 * S


def col_lit(arr, x0, x1, y0, y1):
    """The best lit fraction of any single column in a box: a one-dot stem is 1 of 2-3 columns wide."""
    box = arr[max(0, int(y0)):max(0, int(y1)), max(0, int(x0)):max(1, int(x1) + 1)]
    return float((box >= THR).mean(axis=0).max()) if box.size else 0.0


def rows_full(arr, x0, x1, y0, y1):
    """How many rows in a band are lit across (nearly) the whole x range: the thickness of a beam, two beams counting twice."""
    box = (arr[max(0, int(y0)):max(0, int(y1)), int(x0):int(x1)] >= THR)
    return int((box.mean(axis=1) > 0.8).sum())


class ParseTests(unittest.TestCase):
    def parse(self, code):
        return fm.parse(code)

    def test_header_and_events(self):
        head, tune = self.parse("X:1\nT:Title\nC:Someone\nM:3/4\nL:1/8\nK:G\nGABc d2 | e4 |")
        self.assertEqual(head, ["Title", "Someone"])
        line = tune[0]
        self.assertEqual(line["meter"], "3/4")
        self.assertEqual(line["key"], 1)
        kinds = [e["kind"] for e in line["evs"]]
        self.assertEqual(kinds, ["note"] * 5 + ["bar"] + ["note"] + ["bar"])
        self.assertEqual([e["dur"] for e in line["evs"] if e["kind"] == "note"], [1 / 8] * 4 + [2 / 8, 4 / 8])

    def test_durations_and_default_unit(self):
        _, tune = self.parse("M:4/4\nL:1/4\nK:C\nC C2 C/2 C3/2 C/ C//")
        self.assertEqual([e["dur"] for e in tune[0]["evs"]], [0.25, 0.5, 0.125, 0.375, 0.125, 0.0625])
        _, tune = self.parse("M:4/4\nK:C\nC")  # no L: an eighth in 4/4
        self.assertEqual(tune[0]["evs"][0]["dur"], 1 / 8)
        _, tune = self.parse("M:2/4\nK:C\nC")  # a meter under three quarters defaults to a sixteenth
        self.assertEqual(tune[0]["evs"][0]["dur"], 1 / 16)

    def test_pitches(self):
        pitch = lambda note: fm._abc_pitch(*fm._NOTE.fullmatch(note).groups())  # noqa: E731
        self.assertEqual(pitch("C")[0], 28)
        self.assertEqual(pitch("c")[0], 35)
        self.assertEqual((pitch("c'")[0], pitch("C,")[0], pitch("E")[0], pitch("f")[0]), (42, 21, 30, 38))
        self.assertEqual(pitch("^F")[1], "s")
        self.assertEqual((pitch("__B")[1], pitch("=A")[1], pitch("^^C")[1], pitch("C")[1]), ("ff", "n", "ss", ""))
        self.assertEqual(pitch("c" + "'" * 40)[0], 35 + 21)  # octave marks are clamped

    def test_key_signatures(self):
        keys = {"C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7, "F": -1, "Bb": -2, "Eb": -3, "Ab": -4, "Db": -5,
                "Am": 0, "Em": 1, "Dm": -1, "Bm": 2, "Gdor": -1, "Amix": 2, "Cmaj": 0, "none": 0, "": 0, "H": 0}
        for k, n in keys.items():
            self.assertEqual(self.parse(f"K:{k}\nC")[1][0]["key"], n, k)

    def test_chords_rests_bars_symbols(self):
        _, tune = self.parse('L:1/4\nK:C\n"Am"[CEG]2 z Z x |: c :| !f! d')
        evs = tune[0]["evs"]
        self.assertEqual(evs[0]["steps"], [28, 30, 32])
        self.assertEqual((evs[0]["chord"], evs[0]["dur"]), ("Am", 0.5))
        self.assertEqual([e["kind"] for e in evs[1:4]], ["rest"] * 3)
        self.assertEqual([evs[1]["bar"], evs[2]["bar"], evs[3]["bar"]], ["z", "Z", "x"])
        self.assertEqual(evs[2]["dur"], 1.0)
        self.assertEqual([e["bar"] for e in evs if e["kind"] == "bar"], ["|:", ":|"])
        self.assertEqual(evs[-1]["steps"], [36])  # lower-case d is D5

    def test_slurs_ties_tuplets_grace_and_broken_rhythm(self):
        _, tune = self.parse("L:1/8\nK:C\n(cde) f-f (3gab {a}c c>d")
        line = tune[0]
        self.assertEqual(line["slurs"], [(0, 2)])
        self.assertEqual([e["tie"] for e in line["evs"]][3:5], [True, False])
        self.assertEqual(line["tuplets"], [(5, 7, 3)])
        notes = [e for e in line["evs"] if e["kind"] == "note"]
        self.assertEqual(len(notes), 11)  # the grace note is not one of them
        self.assertEqual([e["dur"] for e in notes[-2:]], [1 / 8 * 1.5, 1 / 8 * 0.5])
        _, tune = self.parse("K:C\nL:1/8\n{g}c")  # a grace note is skipped, not drawn as a real note
        self.assertEqual(len(tune[0]["evs"]), 1)

    def test_unbalanced_slurs_are_ignored(self):
        _, tune = self.parse("K:C\n(c d e) ) ( f")
        self.assertEqual(tune[0]["slurs"], [(0, 2)])

    def test_lyrics(self):
        self.assertEqual(fm._syllables("Le-be-wohl, Wie-sen-grund."), ["Le-", "be-", "wohl,", "Wie-", "sen-", "grund."])
        self.assertEqual(fm._syllables("a _ b * | c"), ["a", "", "b", "", "c"])
        self.assertEqual(fm._syllables("one~word two"), ["one word", "two"])

    def test_not_music_is_none(self):
        for src in ("", "T:only a title", "K:C", "| |", "%comment", "w: la la", "hijk lmn", "X:1\nM:4/4"):
            self.assertIsNone(fm.parse(src), src)


class EngraveTests(unittest.TestCase):
    S = 6

    def test_staff_lines_are_five_full_rows_spaced_a_staff_space_apart(self):
        _, dbg = engrave("K:C\nL:1/4\nc d e f")
        d = dbg[0]
        top, S = d["top"], d["S"]
        for i in range(5):
            self.assertGreater(lit(d["staff"], 0, d["staff"].shape[1] - 3, top + i * S, top + i * S + 1), 0.99, i)
        for between in (1, 2, 3, 4):
            self.assertEqual(lit(d["staff"], 0, d["staff"].shape[1], top + (between - 1) * S + 2, top + (between - 1) * S + 4), 0.0)

    def test_pitch_spacing_is_half_a_space_per_step(self):
        _, dbg = engrave("K:C\nL:1/4\nE G B d f")
        ys = [m["y"] for m in dbg[0]["marks"]]
        self.assertEqual([round(a - b, 1) for a, b in zip(ys, ys[1:])], [self.S] * 4)
        top = dbg[0]["top"]
        self.assertEqual([round(y - top, 1) for y in ys], [4 * self.S, 3 * self.S, 2 * self.S, self.S, 0])  # the five lines, bottom to top
        _, dbg = engrave("K:C\nL:1/4\nF A c e")
        top = dbg[0]["top"]
        self.assertEqual([round(m["y"] - top, 1) for m in dbg[0]["marks"]], [3.5 * self.S, 2.5 * self.S, 1.5 * self.S, 0.5 * self.S])  # the spaces

    def test_noteheads_are_filled_hollow_or_a_ring(self):
        S = self.S
        for code, filled in (("L:1/4\nK:C\nc", True), ("L:1/4\nK:C\nc2", False), ("L:1/4\nK:C\nc4", False)):
            _, dbg = engrave(code)
            d = dbg[0]
            m = d["marks"][0]
            core = lit(d["ink"], m["x"] - 1.2, m["x"] + 1.2, m["y"] - 1.0, m["y"] + 1.0)
            ring = lit(d["ink"], m["x"] - rx(S) - 1, m["x"] + rx(S) + 1, m["y"] - 0.5 * S - 1, m["y"] + 0.5 * S + 1)
            self.assertGreater(ring, 0.25, code)
            if filled:
                self.assertGreater(core, 0.95, code)
            elif code.endswith("c4"):
                self.assertLess(core, 0.9)  # the whole note is a ring with a counter-ring, not a solid disc
            else:
                self.assertEqual(core, 0.0, code)  # a hollow head is open in the middle

    def test_stems_point_away_from_the_middle_line_and_have_length(self):
        S = self.S
        _, dbg = engrave("K:C\nL:1/4\nE f")
        d = dbg[0]
        low, high = d["marks"]
        up_x = low["x"] + rx(S) - 0.6
        self.assertGreater(col_lit(d["ink"], up_x - 1.5, up_x + 1.5, low["y"] - 3.4 * S, low["y"] - 1.5 * S), 0.9)  # E: stem up
        self.assertEqual(lit(d["ink"], up_x - 1, up_x + 1.5, low["y"] + 1.5 * S, low["y"] + 3.4 * S), 0.0)
        dn_x = high["x"] - rx(S) + 0.6
        self.assertGreater(col_lit(d["ink"], dn_x - 1.5, dn_x + 1.5, high["y"] + 1.5 * S, high["y"] + 3.4 * S), 0.9)  # f: stem down
        _, dbg = engrave("K:C\nL:1/4\nc4")
        m = dbg[0]["marks"][0]  # a whole note has no stem
        self.assertEqual(lit(dbg[0]["ink"], m["x"] + rx(S) - 2, m["x"] + rx(S) + 2, m["y"] - 3 * S, m["y"] - 1.2 * S), 0.0)

    def test_middle_c_and_high_notes_get_ledger_lines(self):
        S = self.S
        _, dbg = engrave("K:C\nL:1/4\nC")
        d, m = dbg[0], dbg[0]["marks"][0]
        self.assertGreater(lit(d["ink"], m["x"] - rx(S) - 1.5, m["x"] + rx(S) + 1.5, int(m["y"]), int(m["y"]) + 1), 0.9)
        _, dbg = engrave("K:C\nL:1/4\nc'")  # C6: ledger lines at A5 and C6
        d, m = dbg[0], dbg[0]["marks"][0]
        top = d["top"]
        self.assertGreater(lit(d["ink"], m["x"] - rx(S) - 1.5, m["x"] + rx(S) + 1.5, int(top - S), int(top - S) + 1), 0.9)
        _, dbg = engrave("K:C\nL:1/4\nc")  # C5 is a space: no ledger line
        d, m = dbg[0], dbg[0]["marks"][0]
        self.assertEqual(lit(d["ink"], m["x"] - rx(S) - 3, m["x"] - rx(S) - 1.5, m["y"] + 0.2 * S, m["y"] + 1.2 * S), 0.0)

    def test_accidentals_sit_left_of_the_head(self):
        S = self.S
        _, plain = engrave("M:none\nK:C\nL:1/4\nF")  # no time signature in the way
        mp = plain[0]["marks"][0]
        clef_end = 18  # the clef ends before this: what lies between it and the head is the accidental
        for acc in ("^F", "_F", "=F", "^^F", "__F"):
            _, dbg = engrave(f"M:none\nK:C\nL:1/4\n{acc}")
            d, m = dbg[0], dbg[0]["marks"][0]
            self.assertGreater(lit(d["ink"], clef_end, m["x"] - rx(S) - 0.2 * S, m["y"] - 1.4 * S, m["y"] + 1.4 * S), 0.04, acc)
            self.assertGreater(m["x"], mp["x"] + 0.9 * S, acc)  # it made room for itself
        self.assertEqual(lit(plain[0]["ink"], clef_end, mp["x"] - rx(S) - 0.2 * S, mp["y"] - 1.4 * S, mp["y"] + 1.4 * S), 0.0)

    def test_dotted_notes_have_a_dot(self):
        S = self.S
        _, dbg = engrave("K:C\nL:1/4\nc3/2")
        d, m = dbg[0], dbg[0]["marks"][0]
        self.assertGreater(lit(d["ink"], m["x"] + rx(S) + 0.2 * S, m["x"] + rx(S) + 0.9 * S, m["y"] - 0.9 * S, m["y"] + 0.4 * S), 0.1)
        _, dbg = engrave("K:C\nL:1/4\nc")
        d, m = dbg[0], dbg[0]["marks"][0]
        self.assertEqual(lit(d["ink"], m["x"] + rx(S) + 0.2 * S, m["x"] + rx(S) + 0.9 * S, m["y"] - 0.9 * S, m["y"] + 0.4 * S), 0.0)

    def test_eighths_in_one_beat_are_beamed_and_others_flagged(self):
        S = self.S
        _, dbg = engrave("M:4/4\nL:1/8\nK:C\nE F")  # one beat: a beam joins the stem tips
        d = dbg[0]
        a, b = d["marks"]
        xa, xb = a["x"] + rx(S) - 0.6, b["x"] + rx(S) - 0.6
        tips = (a["y"] - 3.5 * S, b["y"] - 3.5 * S)
        self.assertGreaterEqual(rows_full(d["ink"], xa + 3, xb - 3, min(tips) - 4, max(tips) + 2), 2)  # the beam, 3 dots thick
        _, dbg = engrave("M:4/4\nL:1/8\nK:C\nE z F")  # a rest between them: each has its own flag, nothing joins them
        d = dbg[0]
        a = d["marks"][0]
        xa = a["x"] + rx(S) - 0.6
        self.assertGreater(lit(d["ink"], xa + 1, xa + 1.0 * S, a["y"] - 3.5 * S - 1, a["y"] - 2.0 * S), 0.04)
        _, dbg = engrave("M:4/4\nL:1/8\nK:C\nE F G A")  # two beats: two beamed pairs, none across the beat
        marks = dbg[0]["marks"]
        xb, xc = marks[1]["x"] + rx(S) - 0.6, marks[2]["x"] + rx(S) - 0.6
        tips = [m["y"] - 3.5 * S for m in marks]
        self.assertEqual(rows_full(dbg[0]["ink"], xb + 2, xc - 2, min(tips) - 4, max(tips) + 2), 0)  # nothing joins the two beats

    def test_compound_meter_beams_by_dotted_quarter(self):
        S = self.S
        _, dbg = engrave("M:6/8\nL:1/8\nK:C\nE F G A B c")  # three eighths a beat: one beam over three stems
        m = dbg[0]["marks"]
        tip_y = min(mm["y"] for mm in m[:3]) - 3.5 * S
        self.assertGreater(lit(dbg[0]["ink"], m[0]["x"] + rx(S) - 0.5, m[2]["x"] + rx(S) - 0.5, tip_y - 6, tip_y + 3 + 2 * S), 0.12)

    def test_sixteenths_get_a_second_beam(self):
        S = self.S
        thickness = {}
        for unit in ("1/8", "1/16"):
            _, dbg = engrave(f"M:4/4\nL:{unit}\nK:C\nE F")
            d = dbg[0]
            a, b = d["marks"]
            xa, xb = a["x"] + rx(S) - 0.6, b["x"] + rx(S) - 0.6
            tips = (a["y"] - 3.5 * S, b["y"] - 3.5 * S)
            thickness[unit] = rows_full(d["ink"], xa + 3, xb - 3, min(tips) - 4, max(tips) + 1 + 0.9 * S)
        self.assertGreaterEqual(thickness["1/16"], thickness["1/8"] + 2)  # two beams, the second inside the first

    def test_slurs_and_ties_curve_under_or_over(self):
        S = self.S
        _, with_slur = engrave("K:C\nL:1/4\n(E G) c")
        _, without = engrave("K:C\nL:1/4\nE G c")
        self.assertGreater(int((with_slur[0]["ink"] >= THR).sum()), int((without[0]["ink"] >= THR).sum()) + 20)
        _, tied = engrave("K:C\nL:1/2\nE-E")
        _, untied = engrave("K:C\nL:1/2\nE E")
        self.assertGreater(int((tied[0]["ink"] >= THR).sum()), int((untied[0]["ink"] >= THR).sum()) + 10)
        a, b = tied[0]["marks"]
        self.assertGreater(lit(tied[0]["ink"], a["x"], b["x"], a["y"] + 0.8 * S, a["y"] + 2.4 * S), 0.02)  # stems up: the tie is below
        _, over = engrave("K:C\nL:1/2\nf-f")
        a, b = over[0]["marks"]
        self.assertGreater(lit(over[0]["ink"], a["x"], b["x"], a["y"] - 2.4 * S, a["y"] - 0.8 * S), 0.02)  # stems down: above

    def test_tuplet_number_sits_above_the_group(self):
        S = self.S
        _, dbg = engrave("K:C\nL:1/8\n(3efg")
        d = dbg[0]
        top_mark = min(m["y"] for m in d["marks"])
        self.assertGreater(lit(d["ink"], d["marks"][0]["x"], d["marks"][2]["x"], top_mark - 3.0 * S, top_mark - 0.9 * S), 0.04)

    def test_rests(self):
        S = self.S
        def run(arr, y0, y1):  # the longest horizontal run of lit dots in a band, right of the clef and time signature
            best = 0
            for row in arr[int(y0):int(y1), int(5.5 * S):]:
                cur = 0
                for v in row:
                    cur = cur + 1 if v >= THR else 0
                    best = max(best, cur)
            return best

        for code, y0, y1, other in (("z4", 1.0, 1.5, (1.55, 2.0)), ("z2", 1.5, 2.0, (1.0, 1.45))):  # whole hangs from the fourth line, half sits on the middle line
            _, dbg = engrave(f"K:C\nL:1/4\n{code}")
            d = dbg[0]
            top = d["top"]
            self.assertGreaterEqual(run(d["ink"], top + y0 * S + 1, top + y1 * S - 1), 1.0 * S, code)
            self.assertLess(run(d["ink"], top + other[0] * S, top + other[1] * S), 0.5 * S, code)
        for code in ("z", "z/2", "z/4"):
            _, dbg = engrave(f"K:C\nL:1/4\n{code}")
            top = dbg[0]["top"]
            self.assertGreater(lit(dbg[0]["ink"], 5.5 * self.S, dbg[0]["ink"].shape[1], top + 1.0 * S, top + 3.6 * S), 0.01, code)
        _, dbg = engrave("K:C\nL:1/4\nx c")
        self.assertEqual(len(dbg[0]["marks"]), 1)  # an invisible rest draws nothing

    def test_barlines(self):
        S = self.S
        _, dbg = engrave("K:C\nL:1/4\nc | d || e |] f :| g |:")
        d = dbg[0]
        top = d["top"]
        cols = [x for x in range(d["ink"].shape[1]) if lit(d["ink"], x, x + 1, top, top + 4 * S) > 0.95]
        self.assertGreaterEqual(len(cols), 5)  # at least the single, double (2) and final (2 + thick) lines
        thick = [x for x in cols if lit(d["ink"], x + 1, x + 2, top, top + 4 * S) > 0.95]
        self.assertTrue(thick)

    def test_clef_key_and_time_signature_once_where_they_belong(self):
        S = self.S
        _, dbg = engrave("M:4/4\nL:1/4\nK:D\n" + " | ".join(["c d e f"] * 12), width=60)
        self.assertGreater(len(dbg), 1)
        for d in dbg:
            self.assertGreater(lit(d["ink"], 1, 17, d["top"] - 2 * S, d["top"] + 6 * S), 0.04)  # the clef starts every system
            self.assertGreater(lit(d["ink"], 3.4 * S, 3.4 * S + 2 * 0.95 * S + 1, d["top"] - 1.5 * S, d["top"] + 4.5 * S), 0.04)  # F# and C#
        x_sig = 3.4 * S + 1.9 * S + 0.8 * S
        self.assertGreater(lit(dbg[0]["ink"], x_sig, x_sig + 9.6, dbg[0]["top"], dbg[0]["top"] + 4 * S), 0.08)  # the 4 4
        self.assertGreater(dbg[0]["marks"][0]["x"], dbg[1]["marks"][0]["x"])  # only the first system makes room for it
        _, none = engrave("K:C\nL:1/4\nc")
        _, sharp = engrave("K:D\nL:1/4\nc")
        self.assertAlmostEqual(sharp[0]["marks"][0]["x"] - none[0]["marks"][0]["x"], 2 * 0.95 * S + 0.6 * S, places=3)  # room for two sharps

    def test_flats_sit_on_the_right_lines(self):
        S = self.S
        _, dbg = engrave("K:Bb\nL:1/4\nc")  # B flat on the middle line, E flat in the top space
        d = dbg[0]
        top = d["top"]
        self.assertGreater(lit(d["ink"], 3.4 * S, 3.4 * S + 0.95 * S, top + 1.7 * S, top + 2.3 * S), 0.05)
        self.assertGreater(lit(d["ink"], 3.4 * S + 0.95 * S, 3.4 * S + 1.9 * S, top + 0.2 * S, top + 0.8 * S), 0.04)


class LayoutTests(unittest.TestCase):
    def test_wraps_at_bars_and_keeps_every_note(self):
        code = "K:C\nL:1/4\n" + " | ".join(["C D E F"] * 20)
        for width in (50, 70, 100, 160):
            lines, dbg = engrave(code, width)
            self.assertEqual(sum(len(d["marks"]) for d in dbg), 80, width)
            self.assertTrue(all(t.cell_len <= width for t in lines), width)
            if width <= 70:
                self.assertGreater(len(dbg), 3)

    def test_leftover_after_a_flush_is_flushed_again_when_it_still_overflows(self):
        # a short bar, then a long run with no barline: the leftover plus the next note overflows twice over
        for width in (50, 60, 80):
            lines, dbg = engrave("K:C\nL:1/4\nc d | " + "c " * 16, width)
            self.assertEqual(sum(len(d["marks"]) for d in dbg), 18, width)
            self.assertTrue(all(t.cell_len <= width for t in lines), width)

    def test_staff_scale_follows_the_width(self):
        self.assertEqual([engrave("K:C\nL:1/4\nc", w)[1][0]["S"] for w in (100, 80, 79, 56, 55, 44)], [6, 6, 5, 5, 4, 4])

    def test_lines_are_braille_text(self):
        lines, _ = engrave("T:T\nK:C\nL:1/4\nc d")
        text = "\n".join(t.plain for t in lines)
        self.assertEqual(lines[0].plain, "T")
        self.assertRegex(text, "[⠀-⣿]")
        self.assertTrue(all(ch == " " or "⠀" <= ch <= "⣿" or ch.isalnum() or ch in ".,-:!" for ch in text.replace("\n", "")))

    def test_staff_is_dim_and_notation_is_not(self):
        lines, _ = engrave("K:C\nL:1/4\nc")
        styles = {str(s.style) for t in lines for s in t.spans}
        self.assertIn(COLORS[6], styles)
        self.assertIn(COLORS[0], styles)

    def test_chord_symbols_above_and_lyrics_below_line_up_with_their_note(self):
        lines, dbg = engrave('K:C\nL:1/4\n"Am"A B C\nw: la-li do')
        marks = dbg[0]["marks"]
        text = [t.plain for t in lines]
        chord = next(ln for ln in text if "Am" in ln)
        self.assertLess(text.index(chord), 3)
        self.assertLessEqual(abs((chord.index("Am") - 2) - int((marks[0]["x"] - 0.62 * 6 - 1) // 2)), 1)
        lyric = next(ln for ln in text if "la-" in ln)
        self.assertLessEqual(abs((lyric.index("la-") - 2) - int((marks[0]["x"] - 0.62 * 6) // 2)), 1)
        self.assertLessEqual(abs((lyric.index("li") - 2) - int((marks[1]["x"] - 0.62 * 6) // 2)), 1)
        self.assertLessEqual(abs((lyric.index("do") - 2) - int((marks[2]["x"] - 0.62 * 6) // 2)), 1)
        self.assertGreater(text.index(lyric), len(text) - 3)

    def test_long_syllables_widen_their_note(self):
        _, narrow = engrave("K:C\nL:1/4\nC D")
        _, wide = engrave("K:C\nL:1/4\nC D\nw: extraordinarily long")
        self.assertGreater(wide[0]["marks"][1]["x"] - wide[0]["marks"][0]["x"], narrow[0]["marks"][1]["x"] - narrow[0]["marks"][0]["x"])

    def test_two_verses(self):
        lines, _ = engrave("K:C\nL:1/4\nc d e f\nw: one two three four\nw: uno dos tres cuatro")
        text = "\n".join(t.plain for t in lines)
        for word in ("one", "four", "uno", "cuatro"):
            self.assertIn(word, text)

    def test_longer_notes_take_more_room(self):
        _, dbg = engrave("K:C\nL:1/4\nc/2 c c2 c4 c")
        xs = [m["x"] for m in dbg[0]["marks"]]
        gaps = [b - a for a, b in zip(xs, xs[1:])]
        self.assertEqual(gaps, sorted(gaps))

    def test_two_music_lines_and_one_meter_signature(self):
        lines, dbg = engrave("M:3/4\nL:1/4\nK:C\nc d e |\nf g a |")
        self.assertEqual(len(dbg), 2)

    def test_the_arietta_from_the_video(self):
        lines, dbg = engrave("X:1\nT:Op. 111\nM:9/16\nL:1/16\nK:C\n(c2G) | G6 (d2G) | G6 |]\nw: Le-be-wohl, Wie-sen-grund.", 90)
        self.assertEqual(len(dbg), 1)
        self.assertEqual(len(dbg[0]["marks"]), 6)
        text = "\n".join(t.plain for t in lines)
        self.assertIn("Op. 111", text)
        self.assertIn("grund.", text)
        # the first pair is beamed (eighth + sixteenth in one dotted-quarter beat) and slurred
        a, b = dbg[0]["marks"][:2]
        self.assertGreater(lit(dbg[0]["ink"], a["x"] + 3, b["x"] + 3, min(a["y"], b["y"]) - 3.6 * 6, min(a["y"], b["y"]) - 2.0 * 6), 0.2)


class RobustnessTests(unittest.TestCase):
    def test_fuzz_never_raises(self):
        rng = random.Random(21)
        alphabet = list("ABCDEFGabcdefgzZx^_=,'[]()|:/<>-0123456789 {}") + ["\n", '"Am"', "w:", "K:", "M:", "L:", "T:", "%", "!f!", "[|", "|]", "::", "(3", "K:Bb\n"]
        for _ in range(600):
            src = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 70)))
            out = fence_music_music(src, rng.choice((30, 50, 80, 160)))
            self.assertTrue(out is None or all(isinstance(t.plain, str) for t in out), src)

    def test_extreme_input_is_bounded(self):
        self.assertIsNone(fence_.fence_lines("abc", "K:C\n" + "c" * 9000, 80))
        for src in ("K:C\n" + "c'" * 30, "K:C\n" + "C," * 30, "K:C\nL:1/4\nc" + "'" * 500, "K:C\n[" + "c" * 200 + "]", "K:C\nc999999999999"):
            out = fence_music_music(src, 100)
            self.assertTrue(out is None or all(t.cell_len <= 100 for t in out), src[:30])
        t0 = time.monotonic()
        fence_.fence_lines("abc", "M:4/4\nL:1/8\nK:G\n" + "\n".join(["c d e f | g a b c' |"] * 30), 100)
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_does_not_fit_means_none(self):
        self.assertIsNone(fence_.fence_lines("abc", "K:C\nL:1/4\nc", 6))
        self.assertIsNotNone(fence_.fence_lines("abc", "K:C\nL:1/4\nc", 40))

    def test_through_the_fence_and_cached(self):
        code = "K:C\nL:1/4\nc d e f"
        a = fence_.fence_lines("abc", code, 90)
        self.assertTrue(a)
        self.assertIs(a, fence_.fence_lines("abc", code, 90))
        self.assertIsNot(a, fence_.fence_lines("abc", code, 70))
        self.assertTrue(all(t.cell_len <= 90 for t in a))

    def test_deterministic(self):
        code = "M:6/8\nL:1/8\nK:Eb\n(GAB) c2 d | e3-e3 |]\nw: a b c d e f"
        a, _ = engrave(code)
        b, _ = engrave(code)
        self.assertEqual([t.plain for t in a], [t.plain for t in b])


def fence_music_music(src, width):
    return fm.music(src, width, COLORS)


if __name__ == "__main__":
    unittest.main()
