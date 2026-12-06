"""scene_: frame programs run per frame on a braille / blocks canvas, packed into cells; errors and slow frames stop."""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tools.scene_tool_ import scene_  # noqa: E402
from micro_cc.tui_native import cells_, renderers_  # noqa: E402
from micro_cc.tui_native.cells_ import Grid  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow  # noqa: E402
from micro_cc.utils import scene_ as scenes  # noqa: E402

WAVE = """
def frame(c, t):
    c.background("#000000")
    for x in range(c.width):
        c.set(x, c.height / 2 + math.sin(x / 5 + t * 4) * c.height / 3, "#ffffff")
    c.text(0, 0, "hi", "#ff0000")
"""


class SceneTests(unittest.TestCase):
    def test_braille_packs_2x4_dots_one_color_a_cell(self):
        c = scenes.Canvas(2, 1, "braille")
        c.set(0, 0, "#ff0000")  # dot 1 of cell 0
        c.set(1, 3, "#00ff00")  # dot 8 of cell 0
        c.set(3, 0, (0, 0, 255))  # dot 4 of cell 1
        g = Grid(2, 1)
        c.to_grid(g, 0, 0)
        self.assertEqual(g.ch[0], [chr(0x2800 + 0x01 + 0x80), chr(0x2800 + 0x08)])

    def test_blocks_pack_two_colors_a_cell(self):
        c = scenes.Canvas(1, 1, "blocks")
        c.set(0, 0, "#ff0000")
        c.set(0, 1, "#0000ff")
        g = Grid(1, 1)
        c.to_grid(g, 0, 0)
        self.assertEqual(g.ch[0], ["▀"])

    def test_ascii_fills_by_brightness_and_outlines_edges(self):
        c = scenes.Canvas(5, 3, "ascii")
        c.px[:] = c.pack(255, 255, 255)  # evenly lit: the densest fill, no edges anywhere
        g = Grid(5, 3)
        c.to_grid(g, 0, 0)
        self.assertEqual(g.ch[1][2], scenes.RAMP[-1])
        c.clear()
        c.px[:, :4] = c.pack(255, 255, 255)  # a bright block beside the dark: its rim is an outline
        g = Grid(5, 3)
        c.to_grid(g, 0, 0)
        self.assertEqual(g.ch[1][1], "|")
        c.clear()
        c.px[:] = c.pack(20, 20, 25)  # a dim background stays blank: no clutter
        g = Grid(5, 3)
        c.to_grid(g, 0, 0)
        self.assertEqual(set(g.ch[1]), {" "})

    def test_dither_shades_with_dot_density(self):
        c = scenes.Canvas(2, 1, "dither")
        c.px[:, 0:2] = c.pack(250, 250, 250)  # bright: most dots on
        c.px[:, 2:4] = c.pack(60, 60, 60)     # dim: few dots on, but the color brought up to full strength
        g = Grid(2, 1)
        c.to_grid(g, 0, 0)
        dots = [bin(ord(ch) - 0x2800).count("1") for ch in g.ch[0]]
        self.assertGreater(dots[0], dots[1])
        self.assertGreater(dots[1], 0)

    def test_setup_runs_once_and_backdrop_stays_under(self):
        code = ("N = []\ndef setup(c):\n    N.append(1)\ndef frame(c, t):\n    c.set(0, 0, '#ffffff')\n"
                "    c.text(0, 0, 'ab', '#333333', under=True)\n    c.text(0, 1, 'X', '#ffffff')\n")
        frame = scenes.compile_frame(code)
        c = scenes.Canvas(4, 2, "braille")
        scenes.run_setup(frame, c)
        for t in (0.0, 0.1):
            scenes.run_frame(frame, c, t)
        self.assertEqual(frame.__globals__["N"], [1])  # setup ran once, frames don't rerun it
        g = Grid(4, 2)
        c.to_grid(g, 0, 0)
        self.assertEqual(g.ch[0][0], chr(0x2800 + 0x01))  # the pixel keeps its cell: the backdrop goes under
        self.assertEqual(g.ch[0][1], "b")                  # and fills the empty cell beside it
        self.assertEqual(g.ch[1][0], "X")                  # normal text still sits on top
        msg = {"type": "tool_call", "name": "scene_", "id": "slow1", "result": "Scene playing", "expanded": False,
               "input": {"code": "def setup(c):\n    while True:\n        pass\ndef frame(c, t):\n    pass\n", "rows": 4}}
        self.assertIn("setup took over 3 s", "".join(MessageRow(msg).render(40)))

    def test_sprite_draws_pixel_art_and_flips(self):
        c = scenes.Canvas(4, 1, "blocks")  # 4 x 2 pixels
        c.sprite(0, 0, "r..\n.R.", {"r": "#ff0000", "R": "#00ff00"})
        self.assertEqual((c.get(0, 0), c.get(1, 0), c.get(1, 1)), (0xFF0000, -1, 0x00FF00))
        c.clear()
        c.sprite(0, 0, "r..", {"r": "#ff0000"}, flip=True)
        self.assertEqual((c.get(0, 0), c.get(2, 0)), (-1, 0xFF0000))

    def test_3d_kit_depth_tests_and_lights(self):
        c = scenes.Canvas(40, 20, "blocks")
        c.camera((0, 0, -5), (0, 0, 0), fov=60)
        c.box((0, 0, 1), (1.6, 1.6, 0.2), "#ff0000")   # far
        c.box((0, 0, 0), (0.6, 0.6, 0.2), "#00ff00")   # near, in front of it
        mid = c.get(c.width // 2, c.height // 2)
        self.assertGreater((mid >> 8) & 255, 0)         # the near green box wins the depth test
        self.assertEqual(mid >> 16, 0)
        self.assertGreater(c.get(c.width // 2 - 4, c.height // 2) >> 16, 0)  # the red one shows around it
        x, y, depth = c.project((0, 0, 0))
        self.assertAlmostEqual(x, c.width / 2, delta=1)
        self.assertGreater(depth, 0)
        self.assertGreater(c.project((1, 0, 0))[0], x)  # +x is screen-right, +y is up
        self.assertLess(c.project((0, 1, 0))[1], y)

    def test_materials_texture_ascii_cells(self):
        c = scenes.Canvas(6, 2, "ascii")
        c.material(7, "zZN")
        c.rect(0, 0, 12, 8, (230, 230, 230), mat=7)
        g = Grid(6, 2)
        c.to_grid(g, 0, 0)
        self.assertTrue(set(g.ch[0]) <= set("zZN"))

    def test_one_scene_plays_and_each_frame_runs_once(self):
        code = "CALLS = []\ndef frame(c, t):\n    CALLS.append(t)\n    c.set(t * 50 % c.width, 0, '#ffffff')\n"
        a = {"type": "tool_call", "name": "scene_", "id": "pa", "result": "Scene playing", "expanded": False,
             "input": {"code": code, "rows": 4, "seconds": 60}}
        b = {**a, "id": "pb"}
        ra, rb = MessageRow(a), MessageRow(b)
        cells_.frame_no += 1
        ra.render(40)
        rb.render(40)  # the newer scene takes over
        self.assertFalse(renderers_.animating(a))
        self.assertTrue(renderers_.animating(b))
        self.assertIn("paused · click to play", "".join(ra.render(40)))
        calls = renderers_._SCENES[("pb", 38)]["frame"].__globals__["CALLS"]
        cells_.frame_no += 1
        before = len(calls)
        rb.render(40)
        rb.render(40)  # measure, then draw: same frame, one run
        self.assertEqual(len(calls), before + 1)
        self.assertTrue(renderers_.scene_click(a))  # click the paused one: it resumes, the other pauses
        self.assertTrue(renderers_.animating(a))
        self.assertFalse(renderers_.animating(b))
        self.assertIn("paused", "".join(rb.render(40)))

    def test_playing_scene_pauses_out_of_view_and_resumes(self):
        from micro_cc.tui_native.message_row_ import RichStatic
        from micro_cc.tui_native.scroll_view_ import ScrollView
        from micro_cc.tui_native.stack_ import VStack
        msg = {"type": "tool_call", "name": "scene_", "id": "pv", "result": "Scene playing", "expanded": False,
               "input": {"code": "def frame(c, t):\n    c.set(0, 0, '#ffffff')\n", "rows": 4, "seconds": 60}}
        stack = VStack()
        stack.add(RichStatic("\n".join(["filler"] * 30)))
        row = MessageRow(msg)
        stack.add(row)
        sv, grid = ScrollView(stack), Grid(40, 10)
        sv.draw(grid, (0, 0, 40, 10))  # the scene starts below the fold: it starts playing, then pauses unseen
        self.assertIsNone(renderers_._PLAYING["key"])
        self.assertFalse(renderers_.animating(msg))
        self.assertNotIn("frames ", "".join(row.render(40)))  # paused: no stats line
        sv.scroll_to(sv.max_scroll_top)
        sv.draw(grid, (0, 0, 40, 10))  # scrolled to it: it resumes
        self.assertEqual(renderers_._PLAYING["key"], "pv")
        self.assertTrue(renderers_.animating(msg))
        cells_.frame_no += 1
        self.assertRegex("".join(row.render(40)), r"frames \d+ · \d+/s")  # playing: stats line
        sv.scroll_to(0)
        sv.draw(grid, (0, 0, 40, 10))  # scrolled away again: paused, time kept
        self.assertIsNone(renderers_._PLAYING["key"])
        self.assertIn("pv", renderers_._PLAYING["paused"])

    def test_numpy_allowed_other_imports_refused(self):
        frame = scenes.compile_frame("def frame(c, t):\n    c.px[:] = c.pack(np.full(c.px.shape, 200), 0, 0)\n    assert (c.px >= 0).any()\n")
        scenes.run_frame(frame, scenes.Canvas(4, 2, "blocks"), 0.0)
        self.assertIn("can't import os", scene_("def frame(c, t):\n    import os\n"))

    def test_held_keys_and_keyboard_focus(self):
        c = scenes.Canvas(4, 2)
        c._now, c._recent = 1.0, {"left": 0.9}
        self.assertTrue(c.held("left"))
        self.assertFalse(c.held("right"))
        game = {"type": "tool_call", "name": "scene_", "id": "g1", "result": "Scene playing", "expanded": False,
                "input": {"code": "def frame(c, t):\n    c.text(0, 0, ','.join(c.pressed) or '-')\n", "rows": 4,
                          "seconds": 60, "interactive": True}}
        row = MessageRow(game)
        row.render(40)
        self.assertFalse(renderers_.scene_route_key("left"))  # not clicked yet: keys stay with the prompt
        self.assertIn("click the scene to play", "".join(row.render(40)))
        self.assertTrue(renderers_.scene_click(game))          # a click gives it the keyboard
        self.assertTrue(renderers_.scene_route_key("left"))
        cells_.frame_no += 1  # the screen drew a new frame
        self.assertIn("left", "".join(row.render(40)))         # and its next frame sees the key
        self.assertTrue(renderers_.scene_route_key("escape"))  # esc hands it back...
        self.assertFalse(renderers_.scene_route_key("a"))      # ...so keys go to the prompt again
        renderers_.scene_click(game)
        self.assertFalse(renderers_.scene_click({"name": "bash_"}))  # a click elsewhere takes it back too
        self.assertFalse(renderers_.scene_route_key("a"))

    def test_tool_runs_frames_and_reports_errors(self):
        self.assertIn("Scene playing", scene_(WAVE, rows=8))
        self.assertIn("define frame", scene_("x = 1"))
        out = scene_("def frame(c, t):\n    c.set(0, 0, '#fff')\n    1 / 0\n")
        self.assertTrue(out.startswith("Error: ZeroDivisionError") and "line 3" in out)
        self.assertTrue(scene_("import os\ndef frame(c, t):\n    pass\n").startswith("Error"))  # no imports
        self.assertIn("Nothing was drawn", scene_("def frame(c, t):\n    c.set(-5, -5, '#fff')\n"))
        self.assertTrue(scene_(WAVE, mode="video").startswith("Error"))

    def test_runaway_frame_is_interrupted(self):
        frame = scenes.compile_frame("def frame(c, t):\n    while True:\n        pass\n")
        t0 = time.perf_counter()
        with self.assertRaises(scenes._Slow):
            scenes.run_frame(frame, scenes.Canvas(10, 2), 0.0)
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_row_plays_then_stops_on_error(self):
        msg = {"type": "tool_call", "name": "scene_", "id": "sc1", "input": {"code": WAVE, "rows": 6, "seconds": 5},
               "result": "Scene playing", "expanded": False}
        row = MessageRow(msg)
        first = row.render(60)
        self.assertTrue(renderers_.animating(msg))
        time.sleep(0.15)
        cells_.frame_no += 1  # the screen drew a new frame
        self.assertNotEqual(row.render(60), first)  # the wave moved
        bad = {**msg, "id": "sc2", "input": {**msg["input"], "code": "def frame(c, t):\n    if t > 0.05:\n        raise ValueError('boom')\n    c.set(0, 0, '#fff')\n"}}
        row = MessageRow(bad)
        row.render(60)
        time.sleep(0.1)
        cells_.frame_no += 1  # the screen drew a new frame
        self.assertIn("scene stopped: ValueError: boom", "".join(row.render(60)))
        self.assertFalse(renderers_.animating(bad))


if __name__ == "__main__":
    unittest.main()
