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


def frames(b, n=3):
    out = []
    for _ in range(n):
        b.step()
        out.append(b.render(W))
        time.sleep(0.02)
    return out


class SceneTests(ModsCase):
    def test_setting_parses_to_layers(self):
        self.assertEqual(banner_scenes_.layers("off"), [])
        self.assertEqual(banner_scenes_.layers("warp+torus"), ["warp", "torus"])
        self.assertEqual(banner_scenes_.layers("winter+torus"), ["winter", "torus"])
        self.assertEqual(banner_scenes_.layers(["spring", "hop"]), ["spring", "hop"])
        self.assertEqual(len(banner_scenes_.layers("auto")), 1)

    def test_every_stack_keeps_the_logo_and_moves(self):
        base = text_of(make("off").render(W))
        for setting in ("winter", "summer", "warp+torus", "hop", "autumn+hop"):
            shots = frames(make(setting))
            for row_base, row_scene in zip(base, text_of(shots[-1])):
                for a, b in zip(row_base, row_scene):
                    if a != " ":
                        self.assertEqual(a, b, setting)  # every logo/tagline glyph survives
            self.assertNotEqual(shots[0], shots[-1], setting)
        self.assertAlmostEqual(make("hop").frame_s, 1 / 30)
        self.assertAlmostEqual(make("winter").frame_s, 0.1)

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
        b = make("warp+torus+hop")
        b.render(W)
        t = time.perf_counter()
        for _ in range(10):
            b.step()
            b.render(W)
        self.assertLess((time.perf_counter() - t) / 10, 0.025)


if __name__ == "__main__":
    unittest.main()
