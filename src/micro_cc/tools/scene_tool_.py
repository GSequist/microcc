import time

from micro_cc.utils import scene_ as scenes


def scene_(code: str, rows: int = 16, mode: str = "braille", seconds: int = 20, title: str = "",
           interactive: bool = False) -> str:
    """Play a live animation or a small game for the user right in the terminal, in any terminal: you write a frame
    program, it runs every frame (about 30 fps) and is drawn with braille dots, block pixels or ascii characters.
    No images: maths per frame, like a demoscene. Use it for anything that moves or plays: simulations, physics,
    data flowing, fireworks, an ascii-shaded 3D scene, a game the user steers. For a still picture use canvas_.

    code defines frame(c, t): draw one frame on canvas c at t seconds (t grows from 0). Derive motion from t; keep
    game state in module globals. math, random and np (numpy) are there; no imports.
      c.width, c.height       pixels across / down (braille and ascii: 2 x 4 a cell; blocks: 1 x 2 a cell)
      c.set(x, y, color)  c.get(x, y)  c.line(x0, y0, x1, y1, color)  c.rect(x, y, w, h, color)
      c.circle(cx, cy, r, color)  c.clear(color=None)
      c.px                    the pixels as an int32 numpy array [height, width] of 0xrrggbb, -1 = empty: for
                              per-pixel work write it whole, e.g. c.px[:] = c.pack(r, g, b) with r, g, b arrays
                              from np.mgrid (shaders, raymarching, iso tiles); a pure-Python loop per pixel is too slow
      c.pack(r, g, b)         channel arrays 0..255 -> packed colors for c.px
      c.background(color)     paint every cell, so it looks right in light and dark terminals
      c.text(col, row, s, color, bold=False)   crisp text in cell coordinates, over the pixels
      c.pressed, c.held(key)  interactive=True only: keys pressed since the last frame, and whether a key is down
                              (names like "up", "down", "left", "right", "space", "enter", "w", "a", "s", "d");
                              the user clicks the scene to give it the keys, esc gives them back
    Modes: dither = the richest picture: render a normal lit scene into the pixels and every braille dot lights by
    its pixel's brightness (ordered dither), colored per cell: shading at 2 x 4 dots a cell, best for lit 3D, iso
    worlds, landscapes, anything painterly. braille = sharp lines, one color per cell (the first dot set wins: draw
    near things first). blocks = any color per pixel: fills, gradients, sprites. ascii = an ascii shader: you render a normal lit picture into the
    pixels, it fills each cell by brightness (" .:;+ox%#@", dark falls to blank) and outlines silhouettes with
    | - / \\ where brightness jumps. Light it like a stage, or it turns to noise: keep the background near black,
    large surfaces dim and smooth, the main subject and a few highlights (windows, lamps, eyes) bright, and skip
    fine high-contrast texture (grids, noise, stripes all become clutter). Keep a frame under ~20 ms.

    Example (a sine wave scrolling under a title):
        def frame(c, t):
            c.background("#0b0d12")
            for x in range(c.width):
                y = c.height / 2 + math.sin(x / 9 + t * 3) * c.height / 3
                c.set(x, y, (120, 200, 255))
            c.text(1, 0, "signal", "#ffffff", bold=True)

    Args:
        code: Python source defining frame(c, t).
        rows: terminal rows tall (4-60).
        mode: "dither" (lit scenes), "braille" (sharp lines), "blocks" (color fills) or "ascii" (ascii-shaded).
        seconds: how long it plays (1-120, or up to 900 when interactive); then it rests on the last frame.
        title: short heading shown above it.
        interactive: the scene takes the keyboard while it plays (esc gives it back): for games.
    """
    if mode not in ("braille", "blocks", "ascii", "dither"):
        return 'Error: mode is "braille", "blocks", "ascii" or "dither"'
    try:
        frame = scenes.compile_frame(code)
        canvas = scenes.Canvas(100, max(4, min(60, rows)), mode)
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
    slow = " Too slow for smooth motion: draw fewer pixels per frame, or write c.px with numpy." if ms > 40 else ""
    blank = "" if (canvas.px >= 0).any() or canvas.texts else \
        " Nothing was drawn at t=7.9 — check your coordinates (0..c.width, 0..c.height)."
    keys = " It has the keyboard while it plays; esc gives it back." if interactive else ""
    return f"Scene playing for the user: {seconds}s, {mode}, {rows} rows, about {ms:.0f} ms a frame.{slow}{blank}{keys}"


def _tb_line(e: Exception):
    tb, line = e.__traceback__, None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<scene>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return line
