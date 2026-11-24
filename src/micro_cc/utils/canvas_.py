"""ASCII canvas: shapes on a grid that scales to the width it is drawn at; box glyphs, shade blocks, braille dots, charts."""

import math
from typing import List, Literal, NotRequired, TypedDict

from rich.text import Text

from micro_cc.utils import chart_


class Shape(TypedDict):
    type: Literal["box", "text", "line", "fill", "dots", "table", "chart"]
    x: NotRequired[float]  # left edge / start point, canvas units
    y: NotRequired[float]  # top edge / start point
    w: NotRequired[float]  # box, fill, chart
    h: NotRequired[float]  # box, fill
    x2: NotRequired[float]  # line end
    y2: NotRequired[float]
    text: NotRequired[str]  # text body ("\n" for more lines); box title
    color: NotRequired[int]  # palette slot 0-5
    bold: NotRequired[bool]
    dim: NotRequired[bool]
    border: NotRequired[Literal["light", "heavy", "double", "round"]]  # box, default light
    shade: NotRequired[Literal["light", "medium", "dark", "full"]]  # fill, default medium
    arrow: NotRequired[bool]  # line: arrowhead at (x2, y2)
    align: NotRequired[Literal["left", "center", "right"]]  # text, relative to x
    rows: NotRequired[List[List[str]]]  # table, first row is the header
    points: NotRequired[List[List[float]]]  # dots: [[x, y], ...]
    chart: NotRequired[dict]  # a chart_ spec: kind, series, labels, ...


class Canvas(TypedDict):
    w: float  # design width: 1 unit = 1 column when drawn at full size
    h: float  # design height: 1 unit = 1 row at full size
    shapes: List[Shape]  # drawn in order, later ones on top


KINDS = ("box", "text", "line", "fill", "dots", "table", "chart")
_NEEDS = {
    "box": ("x", "y", "w", "h"), "fill": ("x", "y", "w", "h"), "text": ("x", "y"), "line": ("x", "y", "x2", "y2"),
    "dots": (), "table": ("x", "y"), "chart": ("x", "y", "w"),
}
_BORDERS = {"light": "─│┌┐└┘", "heavy": "━┃┏┓┗┛", "double": "═║╔╗╚╝", "round": "─│╭╮╰╯"}
_SHADES = {"light": "░", "medium": "▒", "dark": "▓", "full": "█"}
_MAX_SIZE, _MAX_SHAPES, _MAX_DOTS, _MAX_ROWS = 400, 400, 20_000, 60


def validate(spec: dict) -> str | None:
    """Error string if `spec` can't be drawn, else None."""
    if not isinstance(spec, dict):
        return "canvas must be an object {w, h, shapes}"
    for key in ("w", "h"):
        v = spec.get(key)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 < v <= _MAX_SIZE:
            return f"canvas.{key} must be a number in (0, {_MAX_SIZE}]"
    shapes = spec.get("shapes")
    if not isinstance(shapes, list) or not shapes:
        return "canvas.shapes must be a non-empty list"
    if len(shapes) > _MAX_SHAPES:
        return f"too many shapes ({len(shapes)} > {_MAX_SHAPES})"
    dots = 0
    for i, s in enumerate(shapes):
        kind = s.get("type") if isinstance(s, dict) else None
        if kind not in KINDS:
            return f"shapes[{i}].type must be one of {', '.join(KINDS)}"
        for key in _NEEDS[kind] + tuple(k for k in ("x", "y", "w", "h", "x2", "y2") if k in s):
            v = s.get(key)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                return f"shapes[{i}] ({kind}) needs a finite number {key}"
        if kind in ("box", "fill") and (s["w"] <= 0 or s["h"] <= 0):
            return f"shapes[{i}] ({kind}) needs w and h > 0"
        if "color" in s and (not isinstance(s["color"], int) or isinstance(s["color"], bool)):
            return f"shapes[{i}].color must be a palette slot 0-5"
        if kind == "text" and not isinstance(s.get("text"), str):
            return f"shapes[{i}] (text) needs a string text"
        if kind == "table":
            rows = s.get("rows")
            if not isinstance(rows, list) or not rows or not all(
                    isinstance(r, list) and all(isinstance(c, str) for c in r) for r in rows):
                return f"shapes[{i}] (table) needs rows: a non-empty list of lists of strings"
        if kind == "dots":
            pts = s.get("points")
            if not isinstance(pts, list) or not all(
                    isinstance(p, list) and len(p) == 2 and all(
                        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in p)
                    for p in pts):
                return f"shapes[{i}] (dots) needs points: a list of [x, y] numbers"
            dots += len(pts)
        if kind == "chart":
            err = chart_.validate(s.get("chart") if isinstance(s.get("chart"), dict) else {})
            if err:
                return f"shapes[{i}].chart: {err}"
    if dots > _MAX_DOTS:
        return f"too many dots ({dots} > {_MAX_DOTS})"
    return None


def draw(spec: Canvas, width: int, palette: list[str], bg: str) -> list[Text]:
    """Lines for an already-validated canvas, scaled down (never up) to `width` columns; palette/bg are '#rrggbb'."""
    s = min(1.0, max(8, width) / spec["w"])
    cols = max(1, round(spec["w"] * s))
    rows = _MAX_ROWS  # text, tables and charts don't shrink, so they may run past h * s; blank rows are trimmed below
    chars = [[" "] * cols for _ in range(rows)]
    styles = [[""] * cols for _ in range(rows)]
    braille = [[0] * cols for _ in range(rows)]  # dot bits per cell, shown where no glyph was put
    braille_style = [[""] * cols for _ in range(rows)]

    def put(r: int, c: int, ch: str, style: str) -> None:
        if 0 <= r < rows and 0 <= c < cols:
            chars[r][c], styles[r][c] = ch, style

    def dot(px: float, py: float, style: str) -> None:
        """One braille dot at sub-cell position (px in half-columns, py in quarter-rows)."""
        c, r = int(px) // 2, int(py) // 4
        if 0 <= r < rows and 0 <= c < cols and px >= 0 and py >= 0:
            braille[r][c] |= chart_._BRAILLE[int(px) % 2][int(py) % 4]
            braille_style[r][c] = style

    for shape in spec["shapes"]:
        kind = shape["type"]
        color = palette[shape["color"] % len(palette)] if "color" in shape and palette else ""
        style = " ".join(p for p in ("bold" if shape.get("bold") else "", "dim" if shape.get("dim") else "", color) if p)
        x0, y0 = round(shape.get("x", 0) * s), round(shape.get("y", 0) * s)

        if kind == "box":
            x1 = max(x0 + 1, round((shape["x"] + shape["w"]) * s) - 1)
            y1 = max(y0 + 1, round((shape["y"] + shape["h"]) * s) - 1)
            hz, vt, tl, tr, bl, br = _BORDERS[shape.get("border", "light")]
            for c in range(x0 + 1, x1):
                put(y0, c, hz, style)
                put(y1, c, hz, style)
            for r in range(y0 + 1, y1):
                put(r, x0, vt, style)
                put(r, x1, vt, style)
            put(y0, x0, tl, style); put(y0, x1, tr, style); put(y1, x0, bl, style); put(y1, x1, br, style)
            title = f" {shape['text']} " if shape.get("text") else ""
            for k, ch in enumerate(title[:max(0, x1 - x0 - 3)]):
                put(y0, x0 + 2 + k, ch, f"bold {color}".strip())

        elif kind == "fill":
            x1, y1 = round((shape["x"] + shape["w"]) * s), round((shape["y"] + shape["h"]) * s)
            ch = _SHADES[shape.get("shade", "medium")]
            for r in range(y0, max(y0 + 1, y1)):
                for c in range(x0, max(x0 + 1, x1)):
                    put(r, c, ch, style)

        elif kind == "text":
            for i, line in enumerate(shape["text"].split("\n")):
                align = shape.get("align", "left")
                start = x0 - len(line) // 2 if align == "center" else x0 - len(line) + 1 if align == "right" else x0
                for k, ch in enumerate(line):
                    put(y0 + i, start + k, ch, style)

        elif kind == "line":
            x1, y1 = round(shape["x2"] * s), round(shape["y2"] * s)
            if y0 == y1:  # horizontal: box glyphs
                for c in range(min(x0, x1), max(x0, x1) + 1):
                    put(y0, c, "─", style)
                if shape.get("arrow"):
                    put(y1, x1, "▶" if x1 >= x0 else "◀", style)
            elif x0 == x1:  # vertical
                for r in range(min(y0, y1), max(y0, y1) + 1):
                    put(r, x0, "│", style)
                if shape.get("arrow"):
                    put(y1, x1, "▼" if y1 >= y0 else "▲", style)
            else:  # diagonal: braille at 2x4 sub-cell resolution
                ax, ay = shape["x"] * s * 2, shape["y"] * s * 4
                bx, by = shape["x2"] * s * 2, shape["y2"] * s * 4
                steps = max(1, math.ceil(max(abs(bx - ax), abs(by - ay))))
                for k in range(steps + 1):
                    dot(ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps, style)
                if shape.get("arrow"):
                    put(y1, x1, "●", style)

        elif kind == "dots":
            for px, py in shape["points"]:
                dot(px * s * 2, py * s * 4, style)

        elif kind == "table":  # text does not scale: columns size to their content
            widths = [max(len(r[i]) if i < len(r) else 0 for r in shape["rows"]) for i in range(max(map(len, shape["rows"])))]
            lines = [" │ ".join((r[i] if i < len(r) else "").ljust(w) for i, w in enumerate(widths)) for r in shape["rows"]]
            lines.insert(1, "─┼─".join("─" * w for w in widths))
            for i, line in enumerate(lines):
                row_style = f"bold {color}".strip() if i == 0 else ("dim" if i == 1 else style)
                for k, ch in enumerate(line):
                    put(y0 + i, x0 + k, ch, row_style)

        elif kind == "chart":  # chart_ lines copied in cell by cell, with their own styles
            chart_w = max(24, round((shape["x"] + shape["w"]) * s) - x0)
            for i, line in enumerate(chart_.draw(shape["chart"], chart_w, palette, bg)):
                plain = line.plain
                cell_styles = [str(line.style or "")] * len(plain)
                for span in line.spans:
                    for k in range(span.start, min(span.end, len(plain))):
                        cell_styles[k] = f"{cell_styles[k]} {span.style}".strip()
                for k, ch in enumerate(plain):
                    put(y0 + i, x0 + k, ch, cell_styles[k])

    out = []
    for r in range(rows):
        t = Text(no_wrap=True, overflow="crop")
        run, run_style = "", None
        for c in range(cols):
            ch, st = chars[r][c], styles[r][c]
            if ch == " " and braille[r][c]:
                ch, st = chr(0x2800 + braille[r][c]), braille_style[r][c]
            if st != run_style and run:
                t.append(run, run_style or None)
                run = ""
            run, run_style = run + ch, st
        if run:
            t.append(run, run_style or None)
        out.append(t)
    while out and not out[-1].plain.strip():
        out.pop()
    return out
