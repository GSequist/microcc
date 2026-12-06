"""canvas_ tool: SVG subset onto half-block pixels, text as glyphs, errors and warnings, the transcript row."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tools.canvas_tool_ import canvas_  # noqa: E402
from micro_cc.tools.search_tool_ import TOOL_CATALOG  # noqa: E402
from micro_cc.tui_native.cells_ import Grid  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow  # noqa: E402
from micro_cc.utils import svg_  # noqa: E402

SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50">
  <defs><linearGradient id="g"><stop offset="0" stop-color="#ff0000"/><stop offset="1" stop-color="#0000ff"/></linearGradient></defs>
  <rect width="100" height="20" fill="url(#g)"/>
  <circle cx="50" cy="35" r="10" fill="#00ff00"/>
  <path d="M0 50 C 30 30, 70 30, 100 50 Z" fill="none" stroke="#ffffff" stroke-width="2"/>
  <g transform="translate(10 40) rotate(45)"><rect x="-3" y="-3" width="6" height="6" fill="yellow"/></g>
  <text x="50" y="48" text-anchor="middle" fill="#ffffff">hi</text>
  <filter id="f"/>
</svg>"""


class CanvasTests(unittest.TestCase):
    def test_render_draws_shapes_gradient_and_text(self):
        r = svg_.render(SVG, 100, bg="#000000")
        self.assertEqual(r["rows"], 25)  # 100 x 50 at one pixel a column, two a row
        px = r["px"]
        left, right = px[5][2], px[5][97]
        self.assertGreater(int(left[1:3], 16), int(left[5:7], 16))  # gradient: red on the left
        self.assertGreater(int(right[5:7], 16), int(right[1:3], 16))  # blue on the right
        self.assertGreater(int(px[35][50][3:5], 16), 200)  # circle centre is green
        self.assertIsNone(px[22][5])  # empty area stays see-through
        self.assertEqual(r["texts"][0][2], "hi")
        self.assertIn("<filter> is not drawn", r["warnings"])

    def test_paint_sweeps_in(self):
        r = svg_.render(SVG, 100)
        early, full = Grid(100), Grid(100)
        svg_.paint(r, early, 0, 0, t=0.3)
        svg_.paint(r, full, 0, 0)
        count = lambda g: sum(c not in (" ", "") for row in g.ch for c in row)  # noqa: E731
        self.assertLess(count(early), count(full))
        self.assertIn("hi", "".join(full.row_text(y) for y in range(full.height)))

    def test_bad_input_and_tool(self):
        self.assertTrue(canvas_("<svg", project_dir="/").startswith("Error"))
        self.assertTrue(canvas_("<div/>", project_dir="/").startswith("Error"))
        self.assertTrue(canvas_(project_dir="/").startswith("Error"))  # neither svg nor path
        out = canvas_(SVG, title="t", project_dir="/")
        self.assertIn("25 rows", out)
        self.assertIn("filter", out)
        self.assertIn("canvas_", TOOL_CATALOG)
        svg_.render('<svg viewBox="0 0 10 10"><path d="M 1 1 L 5 z 3"/></svg>', 20)  # malformed path: no crash

    def setUp(self):
        from micro_cc.tui_native import detect_images_
        self._caps = detect_images_.detect_capabilities
        detect_images_.detect_capabilities = lambda: detect_images_.Capabilities(images=None, true_color=True, hyperlinks=False)

    def tearDown(self):
        from micro_cc.tui_native import detect_images_
        detect_images_.detect_capabilities = self._caps

    def test_gif_plays_its_frames_then_rests(self):
        import tempfile
        import time
        from PIL import Image
        from micro_cc.tui_native import renderers_
        d = tempfile.mkdtemp()
        frames = [Image.new("RGB", (40, 20), c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
        frames[0].save(f"{d}/a.gif", save_all=True, append_images=frames[1:], duration=100, loop=0)
        out = canvas_(path="a.gif", loops=2, project_dir=d)
        self.assertIn("3 frames", out)
        self.assertTrue(canvas_(path="nope.gif", project_dir=d).startswith("Error"))
        msg = {"type": "tool_call", "name": "canvas_", "id": "gif1", "input": {"path": "a.gif", "loops": 2},
               "result": out, "expanded": False}
        row = MessageRow(msg)
        first = row.render(60)
        self.assertTrue(renderers_.animating(msg))
        time.sleep(0.12)
        self.assertNotEqual(row.render(60), first)  # next frame
        born, length = renderers_._SHOWN["gif1"]
        self.assertAlmostEqual(length, 0.6, places=2)  # 3 frames x 0.1 s x 2 loops
        renderers_._SHOWN["gif1"] = (born - length - 1, length)
        self.assertEqual(row.render(60), first)  # rests on the first frame
        self.assertFalse(renderers_.animating(msg))

    def test_real_pixels_send_each_frame_once(self):
        """Image-capable terminal: a full-resolution picture; a frame goes over once, later only its placement."""
        from micro_cc.tui_native import detect_images_, renderers_
        detect_images_.detect_capabilities = lambda: detect_images_.Capabilities(images="kitty", true_color=True, hyperlinks=False)
        anim = SVG.replace('<circle cx="50" cy="35" r="10" fill="#00ff00"/>',
                           '<circle cx="50" cy="35" r="10" fill="#00ff00"><animate attributeName="cx" values="20;80;20" dur="1s" repeatCount="indefinite"/></circle>')
        self.assertIn("animated (1s a loop)", canvas_(anim, project_dir="/"))
        msg = {"type": "tool_call", "name": "canvas_", "id": "px1", "input": {"svg": anim, "loops": 1},
               "result": "Canvas shown", "expanded": False}
        first = renderers_.canvas_pixels(msg, 80)
        self.assertIn("a=T,f=100", first[1])  # rows always carry the whole frame...
        self.assertEqual(renderers_.canvas_pixels(msg, 80), first)  # ...and rendering twice is harmless
        from micro_cc.tui_native.cells_ import Grid, diff
        sent, g = {}, Grid(80, len(first))
        g.blit((0, 0, 80, len(first)), first)
        self.assertIn("a=T,f=100", diff(None, g, sent))  # the screen sends it once
        again = diff(None, g, sent)
        self.assertIn("a=p,", again)  # then only places it
        self.assertNotIn("f=100", again)
        born, length = renderers_._SHOWN["px1"]
        renderers_._SHOWN["px1"] = (born - 0.5, length)  # half a loop later: another frame, another image
        self.assertNotEqual(renderers_.canvas_pixels(msg, 80)[1], first[1])
        src = next(v for k, v in renderers_._CANVAS.items() if k[0] == "px1")
        self.assertEqual(len(src["durs"]), 15)  # 1 s sampled at 15 fps
        self.assertNotEqual(src["get"](0).tobytes(), src["get"](7).tobytes())  # the circle moved

    def test_cropping_a_scrolled_image_keeps_its_action(self):
        # regression: the crop rewrite dropped a=T (non-numeric), so a partly scrolled image was sent but never shown
        from micro_cc.tui_native.detect_images_ import crop_kitty_image_line, encode_kitty, register_kitty_image_metadata
        register_kitty_image_metadata(901, 100, 100)
        line = crop_kitty_image_line(encode_kitty("QUJD", 10, 10, 901), 3, 5)
        self.assertIn("a=T", line)
        self.assertIn("y=30", line)
        self.assertIn("r=5", line)

    def test_row_renders(self):
        msg = {"type": "tool_call", "name": "canvas_", "id": "cv1", "input": {"svg": SVG, "title": "pic"},
               "result": "Canvas shown to the user", "expanded": False}
        lines = MessageRow(msg).render(80)
        self.assertGreater(len(lines), 15)


if __name__ == "__main__":
    unittest.main()
