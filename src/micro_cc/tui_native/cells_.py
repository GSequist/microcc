"""Cell grid: draw text and boxes at (x, y) inside rects, take ANSI lines in, diff frames out to the tty."""

import re

from rich.cells import get_character_cell_size

# Rect = (x, y, w, h). Style = int id into _STYLES; 0 is the terminal default.
BOLD, DIM, ITALIC, UNDERLINE, BLINK, INVERSE, HIDDEN, STRIKE = 1, 2, 4, 8, 16, 32, 64, 128
_ATTR_ON = {1: BOLD, 2: DIM, 3: ITALIC, 4: UNDERLINE, 5: BLINK, 7: INVERSE, 8: HIDDEN, 9: STRIKE}
_ATTR_OFF = {22: BOLD | DIM, 23: ITALIC, 24: UNDERLINE, 25: BLINK, 27: INVERSE, 28: HIDDEN, 29: STRIKE}
_ATTR_SGR = ((BOLD, "1"), (DIM, "2"), (ITALIC, "3"), (UNDERLINE, "4"), (BLINK, "5"), (INVERSE, "7"), (HIDDEN, "8"), (STRIKE, "9"))

CURSOR_MARKER = "\x1b_pi:c\x07"  # focused component's caret; blit records its cell, to_lines puts it back
RESET = "\x1b[0m"

# key = (fg, bg, attrs, link): fg/bg are SGR params ("" = default, "31", "38;2;r;g;b", ...).
_STYLES: list[tuple[str, str, int, str]] = [("", "", 0, "")]
_IDS: dict[tuple[str, str, int, str], int] = {_STYLES[0]: 0}
_SGR: list[str] = [RESET]


def _intern(key: tuple[str, str, int, str]) -> int:
    sid = _IDS.get(key)
    if sid is None:
        fg, bg, attrs, _link = key
        params = ["0"] + [code for bit, code in _ATTR_SGR if attrs & bit] + [p for p in (fg, bg) if p]
        sid = len(_STYLES)
        _STYLES.append(key)
        _IDS[key] = sid
        _SGR.append(f"\x1b[{';'.join(params)}m")
    return sid


STYLE_LIMIT = 60_000  # pictures and video add colors fast; past this the table is reset between frames


def reset_styles_if_full() -> bool:
    """Drop every interned style once the table is large; True if it did. Only safe between frames, and the
    caller must repaint from scratch, since ids held by older grids now mean other styles."""
    if len(_STYLES) < STYLE_LIMIT:
        return False
    del _STYLES[1:], _SGR[1:]
    _IDS.clear()
    _IDS[_STYLES[0]] = 0
    _PARSED.clear()
    return True


def _color(value, base: int) -> str:
    """'#rrggbb' or 0-255 -> SGR params; base 38 = fg, 48 = bg."""
    if value is None or value == "":
        return ""
    if isinstance(value, int):
        return f"{base};5;{value}"
    return f"{base};2;{int(value[1:3], 16)};{int(value[3:5], 16)};{int(value[5:7], 16)}"


def style(fg=None, bg=None, bold=False, dim=False, italic=False, underline=False,
          inverse=False, strike=False, link: str = "") -> int:
    """Style id for drawing; fg/bg as '#rrggbb' or a 0-255 palette index."""
    attrs = (bold and BOLD) | (dim and DIM) | (italic and ITALIC) | (underline and UNDERLINE) \
        | (inverse and INVERSE) | (strike and STRIKE)
    return _intern((_color(fg, 38), _color(bg, 48), attrs, link))


def restyle(sid: int, add: int = 0, remove: int = 0, fg=None, bg=None) -> int:
    """sid with attrs added/removed and fg/bg optionally swapped."""
    f, b, attrs, link = _STYLES[sid]
    return _intern((_color(fg, 38) if fg is not None else f, _color(bg, 48) if bg is not None else b,
                    (attrs | add) & ~remove, link))


def _scan_escape(s: str, i: int) -> int:
    """Index just past the escape sequence at s[i]; i + 1 if it is malformed."""
    n = len(s)
    kind = s[i + 1] if i + 1 < n else ""
    if kind == "[":  # CSI: params then one final byte in @..~
        j = i + 2
        while j < n and not ("@" <= s[j] <= "~"):
            j += 1
        return j + 1 if j < n else n
    if kind in "]_P^":  # OSC / APC / DCS / PM: up to BEL or ST
        bel, st = s.find("\x07", i + 2), s.find("\x1b\\", i + 2)
        if bel == -1 and st == -1:
            return n
        return bel + 1 if st == -1 or (bel != -1 and bel < st) else st + 2
    return i + 2 if kind else n


def _sgr_apply(params: str, fg: str, bg: str, attrs: int) -> tuple[str, str, int]:
    parts = params.split(";") if params else ["0"]
    k = 0
    while k < len(parts):
        p = int(parts[k]) if parts[k].isdigit() else 0
        if p == 0:
            fg, bg, attrs = "", "", 0
        elif p in _ATTR_ON:
            attrs |= _ATTR_ON[p]
        elif p in _ATTR_OFF:
            attrs &= ~_ATTR_OFF[p]
        elif 30 <= p <= 37 or 90 <= p <= 97:
            fg = str(p)
        elif 40 <= p <= 47 or 100 <= p <= 107:
            bg = str(p)
        elif p == 39:
            fg = ""
        elif p == 49:
            bg = ""
        elif p in (38, 48) and k + 1 < len(parts):
            n = 3 if parts[k + 1] == "5" else 5
            value = ";".join(parts[k:k + n])
            k += n - 1
            if p == 38:
                fg = value
            else:
                bg = value
        k += 1
    return fg, bg, attrs


_PARSED: dict[str, tuple[list[str], list[int], int | None]] = {}


def parse(line: str) -> tuple[list[str], list[int], int | None]:
    """ANSI line -> (cells, styles, caret column). A wide char's second cell is ""; raw escapes ride on the next cell."""
    hit = _PARSED.get(line)
    if hit is not None:
        return hit
    chars: list[str] = []
    styles: list[int] = []
    caret = None
    fg = bg = link = ""
    attrs = sid = 0
    raw = ""
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c == "\x1b":
            j = _scan_escape(line, i)
            seq = line[i:j]
            i = j
            if seq.startswith("\x1b[") and seq.endswith("m"):
                fg, bg, attrs = _sgr_apply(seq[2:-1], fg, bg, attrs)
                sid = _intern((fg, bg, attrs, link))
            elif seq.startswith("\x1b]8;"):
                body = seq[4:].rstrip("\x07").removesuffix("\x1b\\")
                link = body.split(";", 1)[1] if ";" in body else ""
                sid = _intern((fg, bg, attrs, link))
            elif seq == CURSOR_MARKER:
                caret = len(chars)
            elif seq.startswith("\x1b]133;"):
                pass  # shell-integration prompt marks: no place on a cell
            elif seq[1:2] in ("_", "]", "P"):
                raw += seq  # kitty image, OSC: kept verbatim, written where its cell is
            continue  # other CSI (cursor moves, erase) has no place in a cell
        i += 1
        if c < " ":
            continue
        w = 1 if c < "̀" else get_character_cell_size(c)
        if w == 0:
            if chars:
                chars[-1] += c  # combining mark joins the previous cell
            continue
        chars.append(raw + c if raw else c)
        styles.append(sid)
        raw = ""
        if w == 2:
            chars.append("")
            styles.append(sid)
    if raw:
        chars.append(raw + " ")
        styles.append(sid)
    out = (chars, styles, caret)
    if len(_PARSED) > 4000:
        _PARSED.clear()
    _PARSED[line] = out
    return out


def split(rect, axis: str, sizes: list[int], gap: int = 0) -> list[tuple[int, int, int, int]]:
    """Cut rect along "rows" or "cols"; positive sizes are fixed, negative are flex weights for what is left."""
    x, y, w, h = rect
    total = h if axis == "rows" else w
    room = max(0, total - gap * (len(sizes) - 1) - sum(s for s in sizes if s > 0))
    weight = sum(-s for s in sizes if s < 0)
    out, at, flex_used, flex_seen = [], 0, 0, 0
    for s in sizes:
        if s >= 0:
            size = min(s, max(0, total - at))
        else:
            flex_seen += -s
            size = room * flex_seen // weight - flex_used  # cumulative: rounding never loses a cell
            flex_used += size
        out.append((x, y + at, w, size) if axis == "rows" else (x + at, y, size, h))
        at += size + gap
    return out


def inset(rect, dx: int, dy: int | None = None) -> tuple[int, int, int, int]:
    dy = dx if dy is None else dy
    x, y, w, h = rect
    return x + dx, y + dy, max(0, w - 2 * dx), max(0, h - 2 * dy)


_V_EIGHTHS = "▁▂▃▄▅▆▇█"  # index + 1 eighths of a cell, from the bottom
_H_EIGHTHS = "▏▎▍▌▋▊▉"  # index + 1 eighths of a cell, from the left

_BORDERS = {
    "light": "┌┐└┘─│", "heavy": "┏┓┗┛━┃", "double": "╔╗╚╝═║", "round": "╭╮╰╯─│",
}


class Grid:
    """width x height cells; height=None grows downward as rows are written (for components inside line layouts)."""

    def __init__(self, width: int, height: int | None = None):
        self.width = max(0, width)
        self.grows = height is None
        self.ch: list[list[str]] = [[" "] * self.width for _ in range(height or 0)]
        self.st: list[list[int]] = [[0] * self.width for _ in range(height or 0)]
        self.caret: tuple[int, int] | None = None  # (x, y) of the focused caret
        self.images: set[int] = set()  # kitty image ids placed this frame

    @property
    def height(self) -> int:
        return len(self.ch)

    def _has_row(self, y: int) -> bool:
        if y < 0:
            return False
        while self.grows and y >= len(self.ch):
            self.ch.append([" "] * self.width)
            self.st.append([0] * self.width)
        return y < len(self.ch)

    def put(self, x: int, y: int, text: str, sid: int = 0, clip=None) -> int:
        """Write plain text at (x, y), clipped to clip rect (default the grid); returns the column after it."""
        cx, cy, cw, ch = clip if clip else (0, 0, self.width, 1 << 30)
        if not (cy <= y < cy + ch) or not self._has_row(y):
            return x + len(text)
        lo, hi = max(0, cx), min(self.width, cx + cw)
        row_c, row_s = self.ch[y], self.st[y]
        for c in text:
            w = 1 if c < "\u0300" else get_character_cell_size(c)
            if w == 0:
                continue
            if x >= hi:
                return x + w
            if x >= lo and x + w <= hi:
                if row_c[x] == "" and x > 0:
                    row_c[x - 1] = " "  # overwrote the right half of a wide char
                end = x + w
                if end < self.width and row_c[end] == "":
                    row_c[end] = " "  # overwrote the left half of a wide char
                row_c[x], row_s[x] = c, sid
                if w == 2:
                    row_c[x + 1], row_s[x + 1] = "", sid
            x += w
        return x

    def fill(self, rect, sid: int = 0, char: str = " ") -> None:
        x, y, w, h = rect
        x0, x1 = max(0, x), min(self.width, x + w)
        for yy in range(max(0, y), y + h):
            if not self._has_row(yy):
                return
            self.ch[yy][x0:x1] = [char] * (x1 - x0)
            self.st[yy][x0:x1] = [sid] * (x1 - x0)

    def box(self, rect, sid: int = 0, title: str = "", title_sid: int | None = None, border: str = "round") -> tuple[int, int, int, int]:
        """Draw a border around rect; returns the inner rect."""
        x, y, w, h = rect
        if w < 2 or h < 2:
            return inset(rect, 0)
        tl, tr, bl, br, hz, vt = _BORDERS[border]
        self.put(x, y, tl + hz * (w - 2) + tr, sid)
        for yy in range(y + 1, y + h - 1):
            self.put(x, yy, vt, sid)
            self.put(x + w - 1, yy, vt, sid)
        self.put(x, y + h - 1, bl + hz * (w - 2) + br, sid)
        if title:
            self.put(x + 2, y, f" {title} ", sid if title_sid is None else title_sid, clip=(x + 1, y, w - 2, 1))
        return inset(rect, 1)

    def blit(self, rect, lines: list[str], clear: bool = True) -> None:
        """Place ANSI lines into rect, clipped (clear blanks each written row of the rect first).

        The bridge that lets any render(width) component draw on the grid."""
        x, y, w, h = rect
        xa, xb = max(0, x), min(self.width, x + w)
        if xb <= xa:
            return
        for i, line in enumerate(lines[:max(0, h)]):
            yy = y + i
            if not self._has_row(yy):
                return
            chars, styles, caret = parse(line)
            if caret is not None:
                self.caret = (x + caret, yy)
            if "\x1b_G" in line:
                self.images.update(kitty_ids(line))
            row_c, row_s = self.ch[yy], self.st[yy]
            if clear:
                row_c[xa:xb] = [" "] * (xb - xa)
                row_s[xa:xb] = [0] * (xb - xa)
            take, skip = min(len(chars), xb - x), xa - x
            if take > skip:
                row_c[xa:x + take] = chars[skip:take]
                row_s[xa:x + take] = styles[skip:take]
                if take < len(chars) and chars[take] == "":
                    row_c[x + take - 1] = " "  # a wide char cut in half by the rect edge
                if row_c[xa] == "":
                    row_c[xa] = " "
            if xb < self.width and row_c[xb] == "":
                row_c[xb] = " "  # left half of a wide char under us was overwritten
            if xa > 0 and row_c[xa - 1] and get_character_cell_size(row_c[xa - 1][-1]) == 2:
                row_c[xa - 1] = " "  # its right half was overwritten

    def paste(self, src: "Grid", rect) -> None:
        """Copy src's cells into rect, clipped to both (src's top-left at the rect's top-left)."""
        x, y, w, h = rect
        x0, x1 = max(0, x), min(self.width, x + w, x + src.width)
        if x1 <= x0:
            return
        for i in range(min(h, src.height)):
            if not self._has_row(y + i):
                return
            self.ch[y + i][x0:x1] = src.ch[i][x0 - x:x1 - x]
            self.st[y + i][x0:x1] = src.st[i][x0 - x:x1 - x]
        if src.caret and 0 <= src.caret[0] < w and 0 <= src.caret[1] < h:
            self.caret = (x + src.caret[0], y + src.caret[1])

    def pixels(self, x: int, y: int, buf: list[list[str | None]], under: bool = False) -> None:
        """Half-block pixels: buf rows are '#rrggbb' or None, two per cell row (▀ fg = top, bg = bottom).
        under=True only fills blank cells, so text and glyphs drawn earlier stay on top."""
        for r in range(len(buf) // 2):
            if not self._has_row(y + r):
                return
            top, bot, row_c, row_s = buf[2 * r], buf[2 * r + 1], self.ch[y + r], self.st[y + r]
            for c in range(min(len(top), self.width - x)):
                if under and (row_c[x + c] != " " or row_s[x + c]):
                    continue
                if top[c] and bot[c]:
                    row_c[x + c], row_s[x + c] = "▀", style(fg=top[c], bg=bot[c])
                elif top[c]:
                    row_c[x + c], row_s[x + c] = "▀", style(fg=top[c])
                elif bot[c]:
                    row_c[x + c], row_s[x + c] = "▄", style(fg=bot[c])

    def paint(self, x: int, y: int, w: int, add: int = 0, remove: int = 0, fg=None, bg=None) -> None:
        """Restyle cells in place (selection, search hits, highlights) without touching their text."""
        if not (0 <= y < len(self.st)):
            return
        row = self.st[y]
        for xx in range(max(0, x), min(self.width, x + w)):
            row[xx] = restyle(row[xx], add, remove, fg, bg)

    def row_text(self, y: int) -> str:
        """Plain text of row y, escapes dropped."""
        if not (0 <= y < len(self.ch)):
            return ""
        return "".join(_visible(c) if "\x1b" in c else c for c in self.ch[y])

    def to_svg(self, cell_w: int = 8, cell_h: int = 16) -> str:
        """The grid as SVG for a browser: pixels and blocks as rects, braille as dots, text in a monospace font.
        The terminal's default color becomes currentColor, so the page's theme colors it."""
        def hexof(params: str) -> str:
            p = params.split(";")
            return "#%02x%02x%02x" % tuple(int(v) for v in p[2:5]) if len(p) == 5 and p[1] == "2" else "currentColor"

        out = []
        for y in range(len(self.ch)):
            Y, x = y * cell_h, 0
            while x < self.width:
                c, sid = self.ch[y][x], self.st[y][x]
                fg_p, bg_p, attrs, _ = _STYLES[sid]
                fg, X = hexof(fg_p) if fg_p else "currentColor", x * cell_w
                op = ' opacity="0.55"' if attrs & DIM else ""
                if bg_p:
                    out.append(f'<rect x="{X}" y="{Y}" width="{cell_w}" height="{cell_h}" fill="{hexof(bg_p)}"/>')
                if c in ("", " "):
                    x += 1
                    continue
                c = _visible(c) if "\x1b" in c else c
                if c in _V_EIGHTHS:  # bottom-up block: ▁..█, and ▀ the top half
                    h = cell_h * _V_EIGHTHS.index(c) // 8
                    out.append(f'<rect x="{X}" y="{Y + cell_h - h}" width="{cell_w}" height="{h}" fill="{fg}"{op}/>')
                elif c == "▀":
                    out.append(f'<rect x="{X}" y="{Y}" width="{cell_w}" height="{cell_h // 2}" fill="{fg}"{op}/>')
                elif c in _H_EIGHTHS:  # left-to-right block: ▏..▉
                    out.append(f'<rect x="{X}" y="{Y}" width="{cell_w * (_H_EIGHTHS.index(c) + 1) // 8}" height="{cell_h}" fill="{fg}"{op}/>')
                elif "\u2800" < c <= "\u28ff":
                    bits = ord(c) - 0x2800
                    for dx, col in enumerate(((1, 2, 4, 64), (8, 16, 32, 128))):
                        for dy, bit in enumerate(col):
                            if bits & bit:
                                out.append(f'<circle cx="{X + cell_w * (dx * 2 + 1) / 4}" cy="{Y + cell_h * (dy * 2 + 1) / 8}" r="{cell_w / 6:.1f}" fill="{fg}"{op}/>')
                else:  # a run of text in one style
                    run = x
                    while run < self.width and self.st[y][run] == sid and self.ch[y][run] not in ("", "▀", "▄") \
                            and self.ch[y][run] not in _V_EIGHTHS + _H_EIGHTHS and not ("\u2800" < self.ch[y][run] <= "\u28ff"):
                        run += 1
                    for k in range(x + 1, run):  # the run's other cells keep their own backgrounds
                        bk = _STYLES[self.st[y][k]][1]
                        if bk:
                            out.append(f'<rect x="{k * cell_w}" y="{Y}" width="{cell_w}" height="{cell_h}" fill="{hexof(bk)}"/>')
                    body = "".join(self.ch[y][x:run]).rstrip()
                    body = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    weight = ' font-weight="bold"' if attrs & BOLD else ""
                    out.append(f'<text x="{X}" y="{Y + cell_h * 0.78:.1f}" fill="{fg}"{op}{weight} xml:space="preserve">{body}</text>')
                    x = max(run, x + 1)
                    continue
                x += 1
        w, h = self.width * cell_w, len(self.ch) * cell_h
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
                f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="{cell_h * 0.8:.0f}" shape-rendering="crispEdges">'
                + "".join(out) + "</svg>")

    def to_lines(self) -> list[str]:
        """Serialize back to ANSI lines (trailing blanks trimmed) for components that live in line layouts."""
        out = []
        for y in range(len(self.ch)):
            row_c, row_s = self.ch[y], self.st[y]
            end = len(row_c)
            while end > 0 and row_c[end - 1] == " " and row_s[end - 1] == 0:
                end -= 1
            parts, cur, link = [], 0, ""
            for x in range(end):
                c, s = row_c[x], row_s[x]
                if self.caret == (x, y):
                    parts.append(CURSOR_MARKER)
                if c == "":
                    continue
                if s != cur:
                    parts.append(_SGR[s])
                    cur = s
                    if _STYLES[s][3] != link:
                        link = _STYLES[s][3]
                        parts.append(f"\x1b]8;;{link}\x07")
                parts.append(c)
            if self.caret == (end, y):
                parts.append(CURSOR_MARKER)
            if cur:
                parts.append(RESET)
            if link:
                parts.append("\x1b]8;;\x07")
            out.append("".join(parts))
        return out


_KITTY_CTRL = re.compile(r"\x1b_G([^;\x1b]*)")
_KITTY_ID = re.compile(r"(?:^|,)i=(\d+)")


def kitty_ids(line: str) -> set[int]:
    return {int(m.group(1)) for ctrl in _KITTY_CTRL.findall(line) for m in [_KITTY_ID.search(ctrl)] if m}


def _visible(cell: str) -> str:
    """A cell's character without the raw escapes riding on it."""
    i = 0
    while i < len(cell) and cell[i] == "\x1b":
        i = _scan_escape(cell, i)
    return cell[i:]


_KITTY_CTRL_ALL = re.compile(r"\x1b_G([^;\x1b]*)")


def _resend_as_placement(cell: str, sent: dict) -> str:
    """A cell carrying a kitty image transmit (a=T): if the terminal already holds exactly this image under its id,
    send only a placement (tiny) instead of the whole payload again. sent: id -> hash of the cell last transmitted."""
    if "a=T" not in cell:
        return cell
    first = _KITTY_CTRL_ALL.search(cell[cell.find("a=T") - 3:])
    params = dict(kv.split("=", 1) for kv in first.group(1).split(",") if "=" in kv) if first else {}
    iid = params.get("i")
    if not iid:
        return cell
    key = hash(cell)
    if sent.get(iid) != key:
        sent[iid] = key  # goes out whole this time
        return cell
    place = ",".join(f"{k}={params[k]}" for k in ("c", "r", "x", "y", "w", "h", "z") if k in params)
    return f"\x1b_Ga=d,d=i,i={iid},q=2\x1b\\\x1b_Ga=p,i={iid},{place},C=1,q=2\x1b\\" + _visible(cell)


def diff(prev: "Grid | None", cur: Grid, sent: dict | None = None) -> str:
    """Bytes that turn prev's screen into cur's: only the changed span of each changed row; full repaint without prev.
    sent tracks kitty images the terminal already holds, so a repeat costs a placement, not the payload."""
    full = prev is None or prev.width != cur.width or prev.height != cur.height
    out = ["\x1b[2J"] if full else []
    sid, link = -1, ""
    width = cur.width
    for y in range(cur.height):
        row_c, row_s = cur.ch[y], cur.st[y]
        if full:
            x0, x1 = 0, width
            while x1 > 0 and row_c[x1 - 1] == " " and row_s[x1 - 1] == 0:
                x1 -= 1  # the clear already blanked the tail
            if x1 == 0:
                continue
        else:
            prev_c, prev_s = prev.ch[y], prev.st[y]
            if row_c == prev_c and row_s == prev_s:
                continue
            x0 = 0
            while row_c[x0] == prev_c[x0] and row_s[x0] == prev_s[x0]:
                x0 += 1
            x1 = width
            while row_c[x1 - 1] == prev_c[x1 - 1] and row_s[x1 - 1] == prev_s[x1 - 1]:
                x1 -= 1
            while x0 > 0 and (row_c[x0] == "" or prev_c[x0] == ""):
                x0 -= 1  # start on the left half of a wide char
            while x1 < width and (row_c[x1] == "" or prev_c[x1] == ""):
                x1 += 1
        out.append(f"\x1b[{y + 1};{x0 + 1}H")
        for x in range(x0, x1):
            c = row_c[x]
            if c == "":
                continue
            s = row_s[x]
            if s != sid:
                out.append(_SGR[s])
                sid = s
                if _STYLES[s][3] != link:
                    link = _STYLES[s][3]
                    out.append(f"\x1b]8;;{link}\x07")
            if sent is not None and "\x1b_G" in c:
                c = _resend_as_placement(c, sent)
            out.append(c)
            if len(c) > 2 and "\x1b" in c:
                out.append(f"\x1b[{y + 1};{x + 2}H")  # an image escape may move the cursor: re-anchor
    if link:
        out.append("\x1b]8;;\x07")
    out.append(RESET)
    return "".join(out)
