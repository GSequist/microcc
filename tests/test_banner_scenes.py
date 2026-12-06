"""Banner scene layers: setting parsing, logo untouched under any stack, scenes move, mod scenes, frames stay cheap."""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_mods import ModsCase  # noqa: E402  (puts src/ on the path and isolates HOME)
from micro_cc import mods_  # noqa: E402
from micro_cc.tui_native import banner_fx_, banner_scenes_  # noqa: E402
from micro_cc.tui_native.cells_ import Grid  # noqa: E402
from micro_cc.utils import banner_, settings_store_  # noqa: E402

W = 140


def text_of(lines):
    g = Grid(W, len(lines))
    g.blit((0, 0, W, len(lines)), lines)
    return [g.row_text(y) for y in range(len(lines))]


def make(setting):
    orig = settings_store_.get_setting
    settings_store_.get_setting = lambda k: setting if k == "banner_season" else orig(k)
    try:
        b = banner_fx_.AnimatedBanner(*banner_.banner())
        b._start -= 100  # tagline fully typed, no cursor: every banner shows the same text
        return b
    finally:
        settings_store_.get_setting = orig


def frames(b, n=3, gap=0.02):
    out = []
    for _ in range(n):
        b.step()
        out.append(b.render(W))
        time.sleep(gap)
    return out


class SceneTests(ModsCase):
    def test_setting_parses_to_layers(self):
        self.assertEqual(banner_scenes_.layers("off"), [])
        self.assertEqual(banner_scenes_.layers("winter+hop"), [("winter", None), ("hop", 2)])  # hop plays twice by default
        self.assertEqual(banner_scenes_.layers("hop:always+spring"), [("hop", None), ("spring", None)])
        self.assertEqual(banner_scenes_.layers(["hop:5"]), [("hop", 5)])
        self.assertIn(banner_scenes_.layers("hop+auto")[1][0], banner_scenes_.SEASONS)  # auto works inside a stack
        self.assertEqual(len(banner_scenes_.layers("auto")), 1)

    def test_every_stack_keeps_the_logo_and_moves(self):
        base = text_of(make("off").render(W))
        import random
        for setting in ("winter", "summer", "spring"):
            random.seed(1)  # particle spawns are random: fix them so the test sees the same sky every run
            shots = frames(make(setting), n=6, gap=0.2)
            for shot in shots:
                for row_base, row_scene in zip(base, text_of(shot)):
                    for a, b in zip(row_base, row_scene):
                        if a != " ":
                            self.assertEqual(a, b, setting)  # every logo/tagline glyph survives
            self.assertGreater(len({tuple(shot) for shot in shots}), 1, setting)  # something moved within a second
        self.assertAlmostEqual(make("hop").frame_s, 1 / 20)
        self.assertAlmostEqual(make("winter").frame_s, 0.1)

    def test_hop_lifts_the_real_m(self):
        base = text_of(make("off").render(W))
        b = make("hop")
        b._start = time.monotonic() - 1.0  # resting
        self.assertEqual(text_of(frames(b, 1)[0])[3:8], base[3:8])
        b._start = time.monotonic() - 2.24  # mid-air: the m is 3 rows up, every other letter where it was
        rows = text_of(frames(b, 1)[0])
        self.assertTrue(rows[0].startswith("88,dPYba,,adPYba,"))
        self.assertEqual([rows[r][:18].strip() for r in (5, 6, 7)], ["", "", ""])  # its old place is empty
        self.assertEqual(rows[4][:18], base[7][:18])
        for r in range(3, 8):
            self.assertEqual(rows[r][18:].rstrip(), base[r][18:].rstrip())

    def test_hop_plays_its_count_then_the_banner_rests(self):
        b = make("hop")
        b._start = time.monotonic() - 3.2 * 2 - 0.5  # both hops are over
        base = text_of(make("off").render(W))
        for _ in range(3):
            shot = frames(b, 1)[0]
        self.assertEqual(text_of(shot)[3:8], base[3:8])
        self.assertFalse(b.step())  # nothing moves any more: no repaints
        b = make("hop:always")
        b._start = time.monotonic() - 3.2 * 7 - 2.24  # eighth hop, mid-air
        self.assertTrue(text_of(frames(b, 1)[0])[0].startswith("88,dPYba"))
        self.assertTrue(b.step())

    def test_mod_scene_layers_in(self):
        self._w("mods/sky/mod.py", "def register(on):\n    @on('banner_scene', name='bar')\n"
                "    def draw(api, e, nxt):\n        x0 = e['free'][0]\n"
                "        for x in range(x0, x0 + 6):\n            e['px'][0][x] = '#ff0000'\n"
                "        e['grid'].put(x0, e['rows'] - 1, 'MOD')\n")
        mods_.load()
        shot = frames(make("bar"), 1)[0]
        rows = text_of(shot)
        self.assertIn("MOD", rows[-1])
        self.assertIn("▀", rows[0])
        self.assertAlmostEqual(make("bar").frame_s, 1 / banner_fx_.MOD_SCENE_FPS)
        with self.assertRaises(ValueError):
            mods_._check("banner_scene", {})  # needs name=

    def test_frame_is_cheap(self):
        b = make("winter+hop")
        b.render(W)
        t = time.perf_counter()
        for _ in range(10):
            b.step()
            b.render(W)
        self.assertLess((time.perf_counter() - t) / 10, 0.025)


if __name__ == "__main__":
    unittest.main()
