"""Live scenes: a frame program the model writes, run every frame on a pixel canvas drawn as braille or blocks.

The Vercel tui model: no images. Maths per frame onto pixels, packed into cells, so it plays in any terminal.
"""

import builtins
import math
import random
import signal
import threading

BRAILLE = 0x2800
DOTS = (0x01, 0x08, 0x02, 0x10, 0x04, 0x20, 0x40, 0x80)  # dot bit by (row, column) inside a 2 x 4 cell
MAX_CODE = 20_000
FRAME_BUDGET_S = 0.06  # a frame program slower than this, three times, stops the scene
_SAFE = {k: getattr(builtins, k) for k in (
    "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "int", "isinstance", "len", "list",
    "map", "max", "min", "pow", "range", "reversed", "round", "set", "sorted", "str", "sum", "tuple", "zip",
    "ValueError", "ZeroDivisionError", "Exception")}


def _rgb(color) -> int:
    """'#rrggbb', (r, g, b) or 0xrrggbb -> 0xrrggbb; None / negative -> -1 (empty)."""
    if color is None:
        return -1
    if isinstance(color, int):
        return color & 0xFFFFFF if color >= 0 else -1
    if isinstance(color, str):
        return int(color.lstrip("#")[:6], 16)
    r, g, b = (max(0, min(255, int(v))) for v in color[:3])
    return (r << 16) | (g << 8) | b


class Canvas:
    """Pixels a frame draws on. braille: 2 x 4 dots a cell, one color a cell (sharp lines, curves, charts).
    blocks: 1 x 2 pixels a cell, any color each (fills, gradients, sprites). Colors: '#rrggbb', (r, g, b) or
    0xrrggbb; empty pixels show the background."""

    def __init__(self, cols: int, rows: int, mode: str = "braille"):
        self.mode = mode if mode in ("braille", "blocks") else "braille"
        self.cols, self.rows = cols, rows
        self.width = cols * (2 if self.mode == "braille" else 1)
        self.height = rows * (4 if self.mode == "braille" else 2)
        self.px = [-1] * (self.width * self.height)
        self.texts: list[tuple[int, int, str, int, bool]] = []
        self.bg = -1

    def clear(self, color=None) -> None:
        self.px = [_rgb(color)] * (self.width * self.height)
        self.texts = []

    def background(self, color) -> None:
        """Paint every cell's background, so the scene looks the same in any terminal theme."""
        self.bg = _rgb(color)

    def set(self, x, y, color) -> None:
        x, y = int(x), int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            self.px[y * self.width + x] = _rgb(color)

    def get(self, x, y) -> int:
        x, y = int(x), int(y)
        return self.px[y * self.width + x] if 0 <= x < self.width and 0 <= y < self.height else -1

    def line(self, x0, y0, x1, y1, color) -> None:
        c = _rgb(color)
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, w, h, px = dx + dy, self.width, self.height, self.px
        for _ in range(dx - dy + 1):
            if 0 <= x0 < w and 0 <= y0 < h:
                px[y0 * w + x0] = c
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * err
            if e2 >= dy:
                err, x0 = err + dy, x0 + sx
            if e2 <= dx:
                err, y0 = err + dx, y0 + sy

    def rect(self, x, y, w, h, color) -> None:
        c = _rgb(color)
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(self.width, int(x + w)), min(self.height, int(y + h))
        for yy in range(y0, y1):
            self.px[yy * self.width + x0:yy * self.width + max(x0, x1)] = [c] * max(0, x1 - x0)

    def circle(self, cx, cy, r, color) -> None:
        for yy in range(max(0, int(cy - r)), min(self.height, int(cy + r) + 1)):
            half = math.sqrt(max(0.0, r * r - (yy + 0.5 - cy) ** 2))
            self.rect(cx - half + 0.5, yy, half * 2, 1, color)

    def text(self, col, row, s, color="#ffffff", bold=False) -> None:
        """Real text in cell coordinates (col, row), on top of the pixels."""
        self.texts.append((int(col), int(row), str(s), _rgb(color), bool(bold)))

    def to_grid(self, g, x: int, y: int) -> None:
        """Pack the pixels into cells on Grid g at (x, y): braille dots or half blocks, then the text."""
        from micro_cc.tui_native import cells_
        hexes: dict[int, str] = {}

        def hx(c):
            if c not in hexes:
                hexes[c] = "#%06x" % c
            return hexes[c]

        bg = hx(self.bg) if self.bg >= 0 else None
        w, px = self.width, self.px
        for row in range(self.rows):
            for col in range(self.cols):
                if self.mode == "braille":
                    dots, color, base = 0, -1, row * 4 * w + col * 2
                    for k in range(8):
                        v = px[base + (k >> 1) * w + (k & 1)]
                        if v >= 0:
                            dots |= DOTS[k]
                            if color < 0:
                                color = v
                    if dots:
                        g.put(x + col, y + row, chr(BRAILLE + dots), cells_.style(fg=hx(color), bg=bg))
                    elif bg:
                        g.put(x + col, y + row, " ", cells_.style(bg=bg))
                else:
                    top, bot = px[row * 2 * w + col], px[(row * 2 + 1) * w + col]
                    if top >= 0 and bot >= 0:
                        g.put(x + col, y + row, "▀", cells_.style(fg=hx(top), bg=hx(bot)))
                    elif top >= 0:
                        g.put(x + col, y + row, "▀", cells_.style(fg=hx(top), bg=bg))
                    elif bot >= 0:
                        g.put(x + col, y + row, "▄", cells_.style(fg=hx(bot), bg=bg))
                    elif bg:
                        g.put(x + col, y + row, " ", cells_.style(bg=bg))
        for col, row, s, color, bold in self.texts:
            if 0 <= row < self.rows:
                g.put(x + col, y + row, s, cells_.style(fg=hx(color) if color >= 0 else None, bg=bg, bold=bold),
                      clip=(x, y, self.cols, self.rows))


def compile_frame(code: str):
    """The model's code -> its frame(c, t) function. Plain maths only: math and random, no imports."""
    if len(code) > MAX_CODE:
        raise ValueError(f"code is {len(code)} chars; keep it under {MAX_CODE}")
    env = {"__builtins__": _SAFE, "math": math, "random": random}
    exec(compile(code, "<scene>", "exec"), env)  # noqa: S102 - the model's own drawing code, no builtins beyond _SAFE
    frame = env.get("frame")
    if not callable(frame):
        raise ValueError("define frame(c, t): it draws one frame on canvas c at t seconds")
    return frame


class _Slow(Exception):
    pass


def run_frame(frame, canvas: Canvas, t: float) -> None:
    """Draw one frame; on the main thread a frame over FRAME_BUDGET_S * 3 is interrupted (raises _Slow)."""
    canvas.clear()
    if threading.current_thread() is not threading.main_thread():
        frame(canvas, t)
        return

    def stop(signum, stack):
        raise _Slow()

    prev = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, FRAME_BUDGET_S * 3)
    try:
        frame(canvas, t)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
