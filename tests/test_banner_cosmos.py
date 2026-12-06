"""Banner cosmos scene: logo text untouched, the scene moves, a frame stays cheap."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_cosmos_")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tui_native import banner_fx_  # noqa: E402
from micro_cc.tui_native.cells_ import Grid  # noqa: E402
from micro_cc.utils import banner_, settings_store_  # noqa: E402


def text_of(lines, width):
    g = Grid(width, len(lines))
    g.blit((0, 0, width, len(lines)), lines)
    return [g.row_text(y) for y in range(len(lines))]


class CosmosTests(unittest.TestCase):
    def make(self, season):
        orig = settings_store_.get_setting
        settings_store_.get_setting = lambda k: season if k == "banner_season" else orig(k)
        try:
            b = banner_fx_.AnimatedBanner(*banner_.banner())
            b._start -= 100  # tagline fully typed, no cursor: both banners show the same text
            return b
        finally:
            settings_store_.get_setting = orig

    def test_logo_untouched_and_scene_moves(self):
        plain, cosmos = self.make("off"), self.make("cosmos")
        self.assertEqual(cosmos.frame_s, banner_fx_.COSMOS_FRAME_S)
        base = text_of(plain.render(140), 140)
        frames = []
        for _ in range(3):
            cosmos.step()
            frames.append(cosmos.render(140))
            time.sleep(0.02)
        for row_base, row_scene in zip(base, text_of(frames[-1], 140)):
            for a, b in zip(row_base, row_scene):
                if a != " ":
                    self.assertEqual(a, b)  # every logo/tagline glyph survives the scene
        self.assertNotEqual(frames[0], frames[-1])

    def test_frame_is_cheap(self):
        cosmos = self.make("cosmos")
        cosmos.render(140)
        t = time.perf_counter()
        for _ in range(10):
            cosmos.step()
            cosmos.render(140)
        self.assertLess((time.perf_counter() - t) / 10, 0.025)


if __name__ == "__main__":
    unittest.main()
