import time

from micro_cc.utils import scene_ as scenes


def scene_(code: str, rows: int = 16, mode: str = "braille", seconds: int = 20, title: str = "") -> str:
    """Play a live animation for the user right in the terminal, in any terminal: you write a frame program, it runs
    every frame (about 30 fps) for `seconds` and is drawn with braille dots or block pixels. No images: maths per
    frame, like a demoscene. Use it for anything that moves: simulations, physics, data flowing, a ridgeline of
    latency, fireworks, an explanation that unfolds. For a still picture use canvas_ instead.

    code defines frame(c, t): draw one frame on canvas c at t seconds (t grows from 0). Derive everything from t
    (positions, phases, colors), keep state in module globals only if you must. math and random are there; no imports.
      c.width, c.height     pixels across / down (braille: 2 x 4 a cell; blocks: 1 x 2 a cell)
      c.set(x, y, color)    c.get(x, y)    c.line(x0, y0, x1, y1, color)
      c.rect(x, y, w, h, color)    c.circle(cx, cy, r, color)    c.clear(color=None)
      c.background(color)   paint every cell, so it looks right in light and dark terminals
      c.text(col, row, s, color, bold=False)   crisp text in cell coordinates, over the pixels
    Colors: '#rrggbb', (r, g, b) or 0xrrggbb. braille gives one color per cell (the first dot set wins): sharp
    lines and curves, so draw near things first or keep a per-column horizon. blocks give any color per pixel:
    fills, gradients, sprites. Keep a frame under ~20 ms: tens of thousands of set() calls at most.

    Example (a sine wave scrolling under a title):
        def frame(c, t):
            c.background("#0b0d12")
            for x in range(c.width):
                y = c.height / 2 + math.sin(x / 9 + t * 3) * c.height / 3
                c.set(x, y, (120, 200, 255))
            c.text(1, 0, "signal", "#ffffff", bold=True)

    Args:
        code: Python source defining frame(c, t).
        rows: terminal rows tall (4-40).
        mode: "braille" (sharp lines) or "blocks" (color fills).
        seconds: how long it plays (1-120); then it rests on the last frame.
        title: short heading shown above it.
    """
    if mode not in ("braille", "blocks"):
        return 'Error: mode is "braille" or "blocks"'
    try:
        frame = scenes.compile_frame(code)
        canvas = scenes.Canvas(100, max(4, min(40, rows)), mode)
        took = []
        for t in (0.0, 1.3, 7.9):
            t0 = time.perf_counter()
            scenes.run_frame(frame, canvas, t)
            took.append(time.perf_counter() - t0)
    except Exception as e:
        line = getattr(e, "lineno", None) or _tb_line(e)
        return f"Error: {type(e).__name__}: {e}" + (f" (line {line})" if line else "") + " — fix the code and call again."
    ms = max(took) * 1000
    slow = " Too slow for smooth motion: draw fewer pixels per frame." if ms > 40 else ""
    lit = sum(v >= 0 for v in canvas.px)
    blank = " Nothing was drawn at t=7.9 — check your coordinates (0..c.width, 0..c.height)." if not lit and not canvas.texts else ""
    return f"Scene playing for the user: {seconds}s, {mode}, {rows} rows, about {ms:.0f} ms a frame.{slow}{blank}"


def _tb_line(e: Exception):
    tb, line = e.__traceback__, None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == "<scene>":
            line = tb.tb_lineno
        tb = tb.tb_next
    return line
