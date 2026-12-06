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
        self.mat = np.zeros((self.height, self.width), np.uint8)  # material id per pixel (ascii glyph alphabets)
        self.z = np.full((self.height, self.width), np.inf, np.float32)  # depth, for the 3D kit
        self.materials: dict[int, str] = {}
        self.texts: list[tuple[int, int, str, int, bool, bool]] = []
        self.bg = -1
        self.cam = None
        self.light = np.array([-0.45, 0.75, -0.5], np.float32) / np.linalg.norm([-0.45, 0.75, -0.5])
        self.ambient = 0.28
        self.pressed: list[str] = []  # keys pressed since the last frame (interactive scenes)
        self._recent: dict[str, float] = {}  # key -> when it was last pressed
        self._now = 0.0

    def held(self, key: str) -> bool:
        """True while key is down (it was pressed in the last HELD_S seconds; terminals repeat held keys)."""
        return self._now - self._recent.get(key, -1e9) < HELD_S

    def clear(self, color=None) -> None:
        self.px.fill(_rgb(color))
        self.mat.fill(0)
        self.z.fill(np.inf)
        self.texts = []

    def material(self, mid: int, glyphs: str) -> None:
        """ascii mode: cells painted with material mid (1-255) pick their character from glyphs, dim to bright,
        instead of the default ramp: the robe in "zZsSN", the road in "<>+=", the water in "~≈"."""
        self.materials[int(mid)] = str(glyphs)

    def background(self, color) -> None:
        """Paint every cell's background, so the scene looks the same in any terminal theme."""
        self.bg = _rgb(color)

    @staticmethod
    def pack(r, g, b):
        """Channel arrays (or numbers) 0..255 -> 0xrrggbb int32: c.px[mask] = c.pack(r, g, b)[mask]."""
        r, g, b = (np.clip(np.asarray(v, np.float32), 0, 255).astype(np.int32) for v in (r, g, b))
        return (r << 16) | (g << 8) | b

    def set(self, x, y, color, mat=0) -> None:
        x, y = int(x), int(y)
        if 0 <= x < self.width and 0 <= y < self.height:
            self.px[y, x] = _rgb(color)
            self.mat[y, x] = mat

    def get(self, x, y) -> int:
        x, y = int(x), int(y)
        return int(self.px[y, x]) if 0 <= x < self.width and 0 <= y < self.height else -1

    def line(self, x0, y0, x1, y1, color, mat=0) -> None:
        c = _rgb(color)
        x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err, w, h, px = dx + dy, self.width, self.height, self.px
        for _ in range(dx - dy + 1):
            if 0 <= x0 < w and 0 <= y0 < h:
                px[y0, x0] = c
                self.mat[y0, x0] = mat
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * err
            if e2 >= dy:
                err, x0 = err + dy, x0 + sx
            if e2 <= dx:
                err, y0 = err + dx, y0 + sy

    def rect(self, x, y, w, h, color, mat=0) -> None:
        x0, y0 = max(0, int(x)), max(0, int(y))
        area = (slice(y0, max(y0, min(self.height, int(y + h)))), slice(x0, max(x0, min(self.width, int(x + w)))))
        self.px[area] = _rgb(color)
        self.mat[area] = mat

    def circle(self, cx, cy, r, color, mat=0) -> None:
        y0, y1 = max(0, int(cy - r)), min(self.height, int(cy + r) + 1)
        if y1 <= y0:
            return
        ys, xs = np.ogrid[y0:y1, 0:self.width]
        inside = (xs + 0.5 - cx) ** 2 + (ys + 0.5 - cy) ** 2 <= r * r
        self.px[y0:y1][inside] = _rgb(color)
        self.mat[y0:y1][inside] = mat

    def sprite(self, x, y, art: str, palette: dict, scale: int = 1, flip: bool = False, mat=0) -> None:
        """Pixel art from text: each character of art is a pixel colored by palette[char]; characters not in
        palette (".", " ") are see-through. scale > 1 makes each one a square; flip mirrors it (walking left)."""
        for j, line in enumerate(art.strip("\n").split("\n")):
            for i, ch in enumerate(line[::-1] if flip else line):
                if ch in palette:
                    self.rect(x + i * scale, y + j * scale, scale, scale, palette[ch], mat)

    # --- the 3D kit: a camera, lit triangles with depth, and a few solids -----------------------------------------
    def camera(self, eye, target=(0, 0, 0), fov: float = 50, up=(0, 1, 0)) -> None:
        """Look from eye at target (world units, y up), with a vertical field of view in degrees."""
        eye, target = np.asarray(eye, np.float32), np.asarray(target, np.float32)
        f = target - eye
        f /= np.linalg.norm(f) or 1
        r = np.cross(np.asarray(up, np.float32), f)  # screen-right: +x is right when looking down +z
        r /= np.linalg.norm(r) or 1
        self.cam = (eye, r, np.cross(f, r), f, (self.height / 2) / math.tan(math.radians(fov) / 2))

    def project(self, p):
        """World point -> (x, y, depth) in pixels; depth <= 0 is behind the camera."""
        eye, r, u, f, focal = self.cam
        d = np.asarray(p, np.float32) - eye
        z = float(d @ f)
        if z <= 1e-3:
            return 0.0, 0.0, z
        return self.width / 2 + float(d @ r) / z * focal, self.height / 2 - float(d @ u) / z * focal, z

    def tri(self, a, b, c_, color, mat=0) -> None:
        """One lit triangle (world coordinates), depth-tested: the building block of every solid."""
        if self.cam is None:
            self.camera((0, 1.5, -6))
        a, b, c_ = (np.asarray(v, np.float32) for v in (a, b, c_))
        n = np.cross(b - a, c_ - a)
        length = float(np.linalg.norm(n))
        if length == 0:
            return
        n /= length
        if float(n @ (self.cam[0] - a)) < 0:
            n = -n  # light the side we see
        lit = self.ambient + (1 - self.ambient) * max(0.0, float(n @ self.light))
        col = _rgb(color)
        shade = self.pack(((col >> 16) & 255) * lit, ((col >> 8) & 255) * lit, (col & 255) * lit)
        (x0, y0, z0), (x1, y1, z1), (x2, y2, z2) = self.project(a), self.project(b), self.project(c_)
        if min(z0, z1, z2) <= 1e-3:
            return
        bx0, bx1 = max(0, int(min(x0, x1, x2))), min(self.width, int(max(x0, x1, x2)) + 1)
        by0, by1 = max(0, int(min(y0, y1, y2))), min(self.height, int(max(y0, y1, y2)) + 1)
        if bx1 <= bx0 or by1 <= by0:
            return
        area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
        if abs(area) < 1e-6:
            return
        ys, xs = np.mgrid[by0:by1, bx0:bx1].astype(np.float32) + 0.5
        w1 = ((xs - x0) * (y2 - y0) - (x2 - x0) * (ys - y0)) / area
        w2 = ((x1 - x0) * (ys - y0) - (xs - x0) * (y1 - y0)) / area
        w0 = 1 - w1 - w2
        inside = (w0 >= 0) & (w1 >= 0) & (w2 >= 0)
        depth = w0 * z0 + w1 * z1 + w2 * z2
        zb = self.z[by0:by1, bx0:bx1]
        win = inside & (depth < zb)
        if win.any():
            zb[win] = depth[win]
            self.px[by0:by1, bx0:bx1][win] = shade
            self.mat[by0:by1, bx0:bx1][win] = mat

    def mesh(self, verts, faces, color, at=(0, 0, 0), rot=(0, 0, 0), scale=1.0, mat=0) -> None:
        """Triangles faces (index triples) over verts, scaled, rotated (x, y, z radians) and moved to at."""
        rx, ry, rz = rot
        cx, sx, cy, sy, cz, sz = math.cos(rx), math.sin(rx), math.cos(ry), math.sin(ry), math.cos(rz), math.sin(rz)
        R = (np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]]) @ np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
             @ np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]]))
        V = (np.asarray(verts, np.float32) * scale) @ R.T.astype(np.float32) + np.asarray(at, np.float32)
        for i, j, k in faces:
            self.tri(V[i], V[j], V[k], color, mat)

    def box(self, at, size, color, rot=(0, 0, 0), mat=0) -> None:
        """A box centred at at, size (w, h, d)."""
        v = [(x * size[0] / 2, y * size[1] / 2, z * size[2] / 2) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
        f = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1), (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4),
             (1, 5, 7), (1, 7, 3)]
        self.mesh(v, f, color, at, rot, 1.0, mat)

    def sphere(self, at, r, color, seg: int = 8, mat=0) -> None:
        v = [(r * math.sin(math.pi * i / seg) * math.cos(math.tau * j / seg), r * math.cos(math.pi * i / seg),
              r * math.sin(math.pi * i / seg) * math.sin(math.tau * j / seg)) for i in range(seg + 1) for j in range(seg)]
        f = [t for i in range(seg) for j in range(seg) for t in
             (((i * seg + j), (i + 1) * seg + j, (i + 1) * seg + (j + 1) % seg),
              ((i * seg + j), (i + 1) * seg + (j + 1) % seg, i * seg + (j + 1) % seg))]
        self.mesh(v, f, color, at, (0, 0, 0), 1.0, mat)

    def cylinder(self, a, b, r, color, seg: int = 10, mat=0, r2=None) -> None:
        """A tube from point a to point b, radius r (r2 at b: a tapered limb; r2=0 is a cone)."""
        a, b = np.asarray(a, np.float32), np.asarray(b, np.float32)
        axis = b - a
        k = axis / (np.linalg.norm(axis) or 1)
        side = np.cross(k, [0, 1, 0] if abs(k[1]) < 0.9 else [1, 0, 0])
        side /= np.linalg.norm(side)
        up = np.cross(k, side)
        r2 = r if r2 is None else r2
        ring = [(math.cos(math.tau * j / seg), math.sin(math.tau * j / seg)) for j in range(seg)]
        v = [a + (side * x + up * y) * r for x, y in ring] + [b + (side * x + up * y) * r2 for x, y in ring] + [a, b]
        f = [t for j in range(seg) for t in ((j, seg + j, seg + (j + 1) % seg), (j, seg + (j + 1) % seg, (j + 1) % seg),
                                              (2 * seg, j, (j + 1) % seg), (2 * seg + 1, seg + (j + 1) % seg, seg + j))]
        self.mesh(v, f, color, (0, 0, 0), (0, 0, 0), 1.0, mat)

    def cone(self, base, tip, r, color, seg: int = 10, mat=0) -> None:
        self.cylinder(base, tip, r, color, seg, mat, r2=0.0)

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
                if self.materials:  # a material's own alphabet textures its cells, dim to bright
                    owner = np.where(lit, self.mat, 0).reshape(R, 4, C, 2).max(axis=(1, 3))
                    for mid, glyphs in self.materials.items():
                        here = (owner == mid) & (lum > 0.03)
                        if here.any() and glyphs:
                            pick = np.clip(np.rint(np.sqrt(tone) * (len(glyphs) - 1)), 0, len(glyphs) - 1).astype(np.int32)
                            chars = np.where(here, np.array(list(glyphs))[pick], chars)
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
