"""Live scenes: a frame program the model writes, run every frame on a pixel canvas drawn as braille or blocks.

The Vercel tui model: no images. Maths per frame onto pixels, packed into cells, so it plays in any terminal.
"""

import builtins
import math
import random
import signal
import threading

import numpy as np

BRAILLE = 0x2800
DOTS = (0x01, 0x08, 0x02, 0x10, 0x04, 0x20, 0x40, 0x80)  # dot bit by (row, column) inside a 2 x 4 cell
MAX_CODE = 20_000
FRAME_BUDGET_S = 0.06  # a frame program slower than this, three times, stops the scene
_SAFE = {k: getattr(builtins, k) for k in (
    "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter", "float", "int", "isinstance", "len", "list",
    "map", "max", "min", "pow", "range", "reversed", "round", "set", "sorted", "str", "sum", "tuple", "zip",
    "ValueError", "ZeroDivisionError", "Exception", "slice", "iter", "next", "chr", "ord", "frozenset", "callable",
    "hash", "format", "repr", "object", "super", "property", "staticmethod", "classmethod", "type", "__build_class__",
    "IndexError", "KeyError", "TypeError", "StopIteration", "ArithmeticError", "AttributeError", "RuntimeError")}
_SAFE["print"] = lambda *a, **k: None  # print would write over the screen: scenes draw, they don't print


def _numpy_only_import(name, globals=None, locals=None, fromlist=(), level=0):
    """numpy imports its own helpers lazily, through the caller's builtins (the sandbox): let those through only."""
    if name.split(".")[0] in ("numpy", "math", "random") and level == 0:
        return builtins.__import__(name, globals, locals, fromlist, level)
    raise ImportError(f"scenes can't import {name}: math, random and np are already there")


_SAFE["__import__"] = _numpy_only_import


def _rgb(color) -> int:
    """'#rrggbb', (r, g, b) or 0xrrggbb -> 0xrrggbb; None / negative -> -1 (empty)."""
    if color is None:
        return -1
    if isinstance(color, (int, np.integer)):
        return int(color) & 0xFFFFFF if color >= 0 else -1
    if isinstance(color, str):
        return int(color.lstrip("#")[:6], 16)
    r, g, b = (max(0, min(255, int(v))) for v in color[:3])
    return (r << 16) | (g << 8) | b


BAYER = (np.array([[0, 4], [6, 2], [1, 5], [7, 3]], np.float32) + 0.5) / 8  # ordered-dither thresholds, one braille cell
RAMP = " .:;+ox%#@"  # ascii mode: a cell's fill by brightness, no directional glyphs (those mean edges)
GAMMA = 1.8           # darks fall away fast, so backgrounds stay quiet and lit things carry the glyphs
EDGE = 0.22           # brightness step between neighbouring cells that outlines a silhouette with | - / \
EDGE_LIT = 0.18       # only where something is lit enough to have a silhouette: dim texture never draws lines
HELD_S = 0.18  # a key counts as held this long after its last press (terminals repeat a held key)


class Canvas:
    """Pixels a frame draws on, packed into cells. braille: 2 x 4 dots a cell, one color a cell (sharp lines).
    blocks: 1 x 2 pixels a cell, any color each (fills, sprites). ascii: 2 x 4 pixels a cell become one
    character from RAMP by coverage and brightness, in their average color (the ascii-shader look).
    c.px is an int32 numpy array (height, width) of 0xrrggbb, -1 = empty: write it directly for speed."""

    def __init__(self, cols: int, rows: int, mode: str = "braille"):
        self.mode = mode if mode in ("braille", "blocks", "ascii", "dither") else "braille"
        self.cols, self.rows = cols, rows
        self.width = cols * (1 if self.mode == "blocks" else 2)
        self.height = rows * (2 if self.mode == "blocks" else 4)
        self.px = np.full((self.height, self.width), -1, np.int32)
        self.texts: list[tuple[int, int, str, int, bool, bool]] = []
        self.bg = -1
        self.pressed: list[str] = []  # keys pressed since the last frame (interactive scenes)
        self._recent: dict[str, float] = {}  # key -> when it was last pressed
        self._now = 0.0

    def held(self, key: str) -> bool:
        """True while key is down (it was pressed in the last HELD_S seconds; terminals repeat held keys)."""
        return self._now - self._recent.get(key, -1e9) < HELD_S

    def clear(self, color=None) -> None:
        self.px.fill(_rgb(color))
        self.texts = []

    def background(self, color) -> None:
        """Paint every cell's background, so the scene looks the same in any terminal theme."""
        self.bg = _rgb(color)

    @staticmethod
    def pack(r, g, b):
        """Channel arrays (or numbers) 0..255 -> 0xrrggbb int32: c.px[mask] = c.pack(r, g, b)[mask]."""
        r, g, b = (np.clip(np.asarray(v, np.float32), 0, 255).astype(np.int32) for v in (r, g, b))
        return (r << 16) | (g << 8) | b

    def set(self, x, y, color) -> None:
        x, y = int(x), int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            self.px[y, x] = _rgb(color)

    def get(self, x, y) -> int:
        x, y = int(x), int(y)
        return int(self.px[y, x]) if 0 <= x < self.width and 0 <= y < self.height else -1

    def line(self, x0, y0, x1, y1, color) -> None:
        c = _rgb(color)
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, w, h, px = dx + dy, self.width, self.height, self.px
        for _ in range(dx - dy + 1):
            if 0 <= x0 < w and 0 <= y0 < h:
                px[y0, x0] = c
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * err
            if e2 >= dy:
                err, x0 = err + dy, x0 + sx
            if e2 <= dx:
                err, y0 = err + dx, y0 + sy

    def rect(self, x, y, w, h, color) -> None:
        x0, y0 = max(0, int(x)), max(0, int(y))
        self.px[y0:max(y0, min(self.height, int(y + h))), x0:max(x0, min(self.width, int(x + w)))] = _rgb(color)

    def circle(self, cx, cy, r, color) -> None:
        y0, y1 = max(0, int(cy - r)), min(self.height, int(cy + r) + 1)
        if y1 <= y0:
            return
        ys, xs = np.ogrid[y0:y1, 0:self.width]
        inside = (xs + 0.5 - cx) ** 2 + (ys + 0.5 - cy) ** 2 <= r * r
        self.px[y0:y1][inside] = _rgb(color)

    def text(self, col, row, s, color="#ffffff", bold=False, under=False) -> None:
        """Real text in cell coordinates (col, row): over the pixels, or with under=True only in cells the pixels left
        empty (a quiet glyph backdrop that never covers the subject)."""
        self.texts.append((int(col), int(row), str(s), _rgb(color), bool(bold), bool(under)))

    def to_grid(self, g, x: int, y: int) -> None:
        """Pack the pixels into cells on Grid g at (x, y), then the text over them."""
        from micro_cc.tui_native import cells_
        R, C, px = self.rows, self.cols, self.px
        lit = px >= 0
        if self.mode == "blocks":
            top, bot = px[0::2], px[1::2]
            chars = np.where(top >= 0, "▀", np.where(bot >= 0, "▄", " "))
            fgs = np.where(top >= 0, top, bot)
            bgs = np.where((top >= 0) & (bot >= 0), bot, -1)
        else:
            cells = lit.reshape(R, 4, C, 2)
            if self.mode == "dither":  # each dot lights where its pixel beats an ordered threshold: shading in dots
                rgbs = [((np.where(lit, px, 0) >> s_) & 255).astype(np.float32) for s_ in (16, 8, 0)]
                lum = (0.299 * rgbs[0] + 0.587 * rgbs[1] + 0.114 * rgbs[2]) / 255
                on = lit & (lum ** 0.9 > np.tile(BAYER, (R, C)))
                cells_on = on.reshape(R, 4, C, 2)
                order = [cells_on[:, k >> 1, :, k & 1] for k in range(8)]
                bits = sum(o.astype(np.int32) * d for o, d in zip(order, DOTS))
                chars = np.where(bits > 0, np.vectorize(lambda b: chr(BRAILLE + b), otypes=[str])(bits), " ")
                n = np.maximum(cells.sum(axis=(1, 3)), 1)  # the cell's average color, brought up to full strength
                avg = [ch.reshape(R, 4, C, 2).sum(axis=(1, 3)) / n for ch in rgbs]
                peak = np.maximum(np.maximum(avg[0], avg[1]), np.maximum(avg[2], 1)) / 255
                fgs = np.where(bits > 0, self.pack(*(a / np.maximum(peak, 0.35) for a in avg)), -1)
            elif self.mode == "braille":
                order = [cells[:, k >> 1, :, k & 1] for k in range(8)]  # the dots in braille bit order
                bits = sum(o.astype(np.int32) * d for o, d in zip(order, DOTS))
                chars = np.where(bits > 0, np.vectorize(lambda b: chr(BRAILLE + b), otypes=[str])(bits), " ")
                first = np.argmax(np.stack(order), axis=0)  # the first lit dot colors the cell
                colors = px.reshape(R, 4, C, 2)
                fgs = np.where(bits > 0, colors[np.arange(R)[:, None], (first >> 1), np.arange(C)[None, :], (first & 1)], -1)
            else:  # ascii shader: fill by brightness, silhouettes outlined by edge direction
                n = cells.sum(axis=(1, 3))
                p = np.where(lit, px, 0).reshape(R, 4, C, 2)
                chan = [((p >> s_) & 255).sum(axis=(1, 3)) / np.maximum(n, 1) for s_ in (16, 8, 0)]
                lum = (0.299 * chan[0] + 0.587 * chan[1] + 0.114 * chan[2]) / 255 * (n / 8)
                tone = lum ** GAMMA
                chars = np.array(list(RAMP))[np.clip(np.rint(tone * (len(RAMP) - 1)), 0, len(RAMP) - 1).astype(np.int32)]
                q = np.pad(lum, 1, mode="edge")  # Sobel on cell brightness
                gx = (q[:-2, 2:] + 2 * q[1:-1, 2:] + q[2:, 2:]) - (q[:-2, :-2] + 2 * q[1:-1, :-2] + q[2:, :-2])
                gy = (q[2:, :-2] + 2 * q[2:, 1:-1] + q[2:, 2:]) - (q[:-2, :-2] + 2 * q[:-2, 1:-1] + q[:-2, 2:])
                ax, ay = np.abs(gx), np.abs(gy)
                bright = np.maximum(lum, np.max([q[:-2, 1:-1], q[2:, 1:-1], q[1:-1, :-2], q[1:-1, 2:]], axis=0))
                edge = (np.hypot(gx, gy) > EDGE * 4) & (bright > EDGE_LIT)
                direction = np.where(ax > 2 * ay, "|", np.where(ay > 2 * ax, "-", np.where(gx * gy > 0, "/", "\\")))
                chars = np.where(edge, direction, chars)
                lift = np.where(edge, 1.25, 1.0)[None]  # outlines a touch brighter than fills
                fgs = np.where((n > 0) & (chars != " "), self.pack(*(np.minimum(255, ch * l) for ch, l in zip(chan, lift.repeat(3, 0)))), -1)
            bgs = np.full((R, C), -1, np.int32)
        styles: dict[tuple[int, int], int] = {}
        back = self.bg
        fgs_free = lambda r, cc: 0 <= cc < C and int(fgs[r][cc]) < 0  # noqa: E731 - no pixel drew in this cell
        for row in range(R):
            yy = y + row
            if not g._has_row(yy):
                break
            row_c, row_s = g.ch[yy], g.st[yy]
            crow, frow, brow = chars[row], fgs[row], bgs[row]
            for col in range(min(C, g.width - x)):
                ch, fg, bg = crow[col], int(frow[col]), int(brow[col])
                if ch == " " and back < 0:
                    continue
                key = (fg, bg if bg >= 0 else back)
                sid = styles.get(key)
                if sid is None:
                    sid = styles[key] = cells_.style(fg="#%06x" % fg if fg >= 0 else None,
                                                     bg="#%06x" % key[1] if key[1] >= 0 else None)
                row_c[x + col], row_s[x + col] = ch, sid
        for col, row, s, color, bold, under in sorted(self.texts, key=lambda t_: not t_[5]):  # backdrop first
            if not 0 <= row < R:
                continue
            sid = cells_.style(fg="#%06x" % color if color >= 0 else None, bg="#%06x" % back if back >= 0 else None, bold=bold)
            if not under:
                g.put(x + col, y + row, s, sid, clip=(x, y, C, R))
                continue
            row_c, row_s = g.ch[y + row], g.st[y + row]
            for k, ch in enumerate(s):
                cx = x + col + k
                if x <= cx < x + min(C, g.width - x) and row_c[cx] == " " and fgs_free(row, col + k):
                    row_c[cx], row_s[cx] = ch, sid


def compile_frame(code: str):
    """The model's code -> its frame(c, t) function. Plain maths only: math, random and np (numpy), no imports."""
    if len(code) > MAX_CODE:
        raise ValueError(f"code is {len(code)} chars; keep it under {MAX_CODE}")
    env = {"__builtins__": _SAFE, "__name__": "scene", "math": math, "random": random, "np": np}
    exec(compile(code, "<scene>", "exec"), env)  # noqa: S102 - the model's own drawing code, no builtins beyond _SAFE
    frame = env.get("frame")
    if not callable(frame):
        raise ValueError("define frame(c, t): it draws one frame on canvas c at t seconds")
    frame.scene_setup = env.get("setup") if callable(env.get("setup")) else None  # optional setup(c), run once
    return frame


class _Slow(Exception):
    pass


SETUP_BUDGET_S = 3.0  # setup(c) builds the world once: generous, but a runaway is still stopped


def run_setup(frame, canvas: Canvas) -> None:
    """Run the program's setup(c) once, if it has one, with SETUP_BUDGET_S to build its world."""
    if frame.scene_setup is not None:
        _guarded(frame.scene_setup, (canvas,), SETUP_BUDGET_S)


def run_frame(frame, canvas: Canvas, t: float) -> None:
    """Draw one frame; on the main thread a frame over FRAME_BUDGET_S * 3 is interrupted (raises _Slow)."""
    canvas.clear()
    _guarded(frame, (canvas, t), FRAME_BUDGET_S * 3)


def _guarded(fn, args, seconds: float) -> None:
    """fn(*args), interrupted with _Slow after seconds when on the main thread (the TUI's)."""
    if threading.current_thread() is not threading.main_thread():
        fn(*args)
        return

    def stop(signum, stack):
        raise _Slow()

    prev = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        fn(*args)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
