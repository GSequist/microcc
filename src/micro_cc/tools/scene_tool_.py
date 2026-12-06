import time

from micro_cc.utils import scene_ as scenes


def scene_(code: str, rows: int = 16, mode: str = "braille", seconds: int = 20, title: str = "",
           interactive: bool = False) -> str:
    """Play a live animation or a small game for the user right in the terminal, in any terminal: you write a frame
    program, it runs every frame (about 30 fps) and is drawn with braille dots, block pixels or characters. No images:
    maths per frame, like a demoscene. For anything that moves or plays: simulations, physics, data flowing, a
    character the user steers, and live explorers the user drives (a service map with traffic flowing, picking a
    node with the arrows to see its numbers; a timeline to scrub; a graph to walk). For a still picture use canvas_.

    code defines frame(c, t), drawing one frame on canvas c at t seconds; optionally setup(c), run once first (up
    to 3 s) to build the world. Keep state in module globals. math, random and np (numpy) are there; no imports.
      c.width, c.height       pixels across / down (braille, dither, ascii: 2 x 4 a cell; blocks: 1 x 2); c.cols, c.rows
      c.set(x, y, color)  c.line(x0, y0, x1, y1, color)  c.rect(x, y, w, h, color)  c.circle(cx, cy, r, color)
      c.px, c.pack(r, g, b)   the pixels as an int32 numpy array [height, width] (0xrrggbb, -1 empty) for per-pixel work
      c.text(col, row, s, color, bold=False, under=False)   characters in cell coordinates; under=True only fills cells
                              the pixels left empty: a backdrop that never covers the subject
      c.background(color)     paint every cell, so it looks right in light and dark terminals
      c.pressed, c.held(key)  interactive=True: keys since the last frame / whether a key is down ("up", "down",
                              "left", "right", "space", "enter", letters); the user clicks the scene to give it the keys
      c.sprite(x, y, art, palette, scale=1, flip=False)   pixel art from text: art = "..rr..\n.rRRr." with
                              palette {"r": "#c03040", "R": "#ff6070"}; other characters are see-through; swap art
                              strings over time for a walk cycle; flip to face left. Also icons, markers, logos.
      3D kit                  c.camera(eye, target, fov=50) then c.box(at, size, color, rot=(rx, ry, rz)),
                              c.sphere(at, r, color), c.cylinder(a, b, r, color, r2=None) (r2: taper; 0 = cone),
                              c.cone(base, tip, r, color), c.tri(a, b, c, color), c.mesh(verts, faces, color, at, rot):
                              world units, y up, depth-tested, lit by c.light (direction) with c.ambient (0..1; set 1
                              for things that glow). c.project(p) -> (x, y, depth) to place 2D marks on 3D points.
                              Build figures from parts (cone robe, sphere head, cylinder limbs you rotate with t), or
                              3D bars, buildings, a floor plan, a molecule.
      c.material(id, glyphs)  ascii mode: give drawing calls mat=id (all of the above accept it) and those cells pick
                              characters from glyphs, dim to bright: robe "zZsSN", hat "-=oO@", road "<>+=", water
                              "~=≈", fire "+*%@". This woven, per-material glyph texture is the ascii-game look.

    Art direction for games and characters (this is what makes it beautiful): minimal. The world is quiet: a near
    black background with a sparse, very dim glyph texture (c.text(..., under=True), e.g. ". ' + : ~" every 2-3 cells,
    anchored to the world so it slides as things move), scenery as thin single-color lines (c.line) and a few
    single glyphs (a window "▪", a lamp "*"). The bang is what moves: the player, creatures, sparks, particles, drawn
    bright and dense in pixels with small animation (swinging legs, a bobbing head, a lantern with orbiting sparks).
    Two or three dim colors for the world, one or two vivid ones for what matters. No large filled surfaces, no
    busy textures. braille suits line-drawn worlds; for a lit 3D figure use ascii with materials: build it with the
    3D kit, give each part a glyph alphabet, and set it on a dim glyph field (c.text(..., under=True)) that warms
    near its light.
    Modes: braille = sharp dots and lines, one color per cell (first dot set wins: draw what matters first). dither
    = a lit picture shaded by dot density (landscapes, lit 3D). blocks = any color per pixel (fills, sprites, pixel
    art). ascii = an ascii shader of a lit picture: fills by brightness, outlines edges. Keep frames under ~20 ms;
    put one-time work in setup.

    Example (a sine wave scrolling under a title):
        def frame(c, t):
            c.background("#0b0d12")
            for x in range(c.width):
                y = c.height / 2 + math.sin(x / 9 + t * 3) * c.height / 3
                c.set(x, y, (120, 200, 255))
            c.text(1, 0, "signal", "#ffffff", bold=True)

    Args:
        code: Python source defining frame(c, t), and optionally setup(c).
        rows: terminal rows tall (4-60).
        mode: "braille" (dots and lines), "dither" (lit scenes), "blocks" (color pixels) or "ascii" (ascii shader).
        seconds: how long it plays (1-120, or up to 900 when interactive); then it rests on the last frame.
        title: short heading shown above it.
        interactive: the user can click it to steer it with the keyboard (esc gives the keys back): for games or interactive charts/diagrams/other.
    """
    if mode not in ("braille", "blocks", "ascii", "dither"):
        return 'Error: mode is "braille", "blocks", "ascii" or "dither"'
    try:
        frame = scenes.compile_frame(code)
        canvas = scenes.Canvas(100, max(4, min(60, rows)), mode)
        t0 = time.perf_counter()
        scenes.run_setup(frame, canvas)
        setup_ms = (time.perf_counter() - t0) * 1000
        took = []
        for t, keys in ((0.0, []), (1.3, ["right"]), (7.9, ["space"])):
            canvas.pressed, canvas._now = keys, t
            canvas._recent = {k: t for k in keys}
            t0 = time.perf_counter()
            scenes.run_frame(frame, canvas, t)
            took.append(time.perf_counter() - t0)
    except Exception as e:
        line = getattr(e, "lineno", None) or _tb_line(e)
        return f"Error: {type(e).__name__}: {e}" + (f" (line {line})" if line else "") + " — fix the code and call again."
    ms = max(took) * 1000
    slow = (" Too slow for smooth motion: move one-time work into setup(c), draw fewer pixels, or write c.px with "
            "numpy." if ms > 40 else "")
    slow += f" setup took {setup_ms:.0f} ms (limit 3000)." if frame.scene_setup is not None else ""
    blank = "" if (canvas.px >= 0).any() or canvas.texts else \
        " Nothing was drawn at t=7.9 — check your coordinates (0..c.width, 0..c.height)."
    keys = " The user clicks it to play; esc or a click elsewhere gives the keys back." if interactive else ""
    return f"Scene playing for the user: {seconds}s, {mode}, {rows} rows, about {ms:.0f} ms a frame.{slow}{blank}{keys}"


def _tb_line(e: Exception):
    tb, line = e.__traceback__, None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<scene>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return line
