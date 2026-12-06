"""SVG on the cell grid: a practical subset rasterized with PIL at SS x, scaled down onto half-block pixels.

Shapes: rect circle ellipse line polyline polygon path (M L H V C S Q T A Z, absolute and relative); g and use-free
nesting with transform (translate scale rotate matrix skewX skewY); fill, stroke, stroke-width, opacity,
fill-opacity, stroke-opacity, fill-rule, style="..."; linearGradient / radialGradient fills. <text> becomes real
terminal glyphs at its cell, so labels stay sharp. An unset fill draws in the terminal's text color.
"""

import math
import re
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageChops, ImageDraw

SS = 4  # supersampling factor
MAX_ROWS = 60
MAX_ELEMENTS = 5000
MAX_SVG = 300_000  # chars
_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_NAMED = {
    "black": "#000000", "white": "#ffffff", "red": "#ff0000", "green": "#008000", "blue": "#0000ff", "yellow": "#ffff00",
    "cyan": "#00ffff", "magenta": "#ff00ff", "gray": "#808080", "grey": "#808080", "silver": "#c0c0c0", "orange": "#ffa500",
    "purple": "#800080", "pink": "#ffc0cb", "brown": "#a52a2a", "gold": "#ffd700", "navy": "#000080", "teal": "#008080",
    "lime": "#00ff00", "maroon": "#800000", "olive": "#808000", "coral": "#ff7f50", "salmon": "#fa8072", "tomato": "#ff6347",
    "crimson": "#dc143c", "indigo": "#4b0082", "violet": "#ee82ee", "orchid": "#da70d6", "skyblue": "#87ceeb",
    "steelblue": "#4682b4", "royalblue": "#4169e1", "slategray": "#708090", "darkgray": "#a9a9a9", "lightgray": "#d3d3d3",
    "darkgreen": "#006400", "forestgreen": "#228b22", "seagreen": "#2e8b57", "khaki": "#f0e68c", "beige": "#f5f5dc",
    "chocolate": "#d2691e", "sienna": "#a0522d", "tan": "#d2b48c", "turquoise": "#40e0d0", "lavender": "#e6e6fa",
}


def _rgb(value: str, fg: str):
    """CSS color -> (r, g, b) or None for none/transparent; 'url(#id)' is returned as the id string."""
    v = (value or "").strip()
    if not v or v in ("none", "transparent"):
        return None
    if v.startswith("url("):
        return v[v.find("#") + 1:v.rfind(")")].strip()
    if v == "currentColor":
        v = fg
    v = _NAMED.get(v.lower(), v)
    if v.startswith("#") and len(v) == 4:
        v = "#" + "".join(c * 2 for c in v[1:])
    if v.startswith("#") and len(v) >= 7:
        return int(v[1:3], 16), int(v[3:5], 16), int(v[5:7], 16)
    if v.startswith("rgb"):
        n = [float(x) for x in _NUM.findall(v)[:3]]
        return tuple(int(x * 2.55) if "%" in v else int(x) for x in n) if len(n) == 3 else None
    return None


def _transform(s: str):
    """SVG transform list -> affine (a, b, c, d, e, f)."""
    m = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    for name, args in re.findall(r"(\w+)\s*\(([^)]*)\)", s or ""):
        n = [float(x) for x in _NUM.findall(args)]
        if name == "translate" and n:
            t = (1, 0, 0, 1, n[0], n[1] if len(n) > 1 else 0)
        elif name == "scale" and n:
            t = (n[0], 0, 0, n[1] if len(n) > 1 else n[0], 0, 0)
        elif name == "rotate" and n:
            a = math.radians(n[0])
            t = (math.cos(a), math.sin(a), -math.sin(a), math.cos(a), 0, 0)
            if len(n) == 3:
                t = _mul(_mul((1, 0, 0, 1, n[1], n[2]), t), (1, 0, 0, 1, -n[1], -n[2]))
        elif name == "skewX" and n:
            t = (1, 0, math.tan(math.radians(n[0])), 1, 0, 0)
        elif name == "skewY" and n:
            t = (1, math.tan(math.radians(n[0])), 0, 1, 0, 0)
        elif name == "matrix" and len(n) == 6:
            t = tuple(n)
        else:
            continue
        m = _mul(m, t)
    return m


def _mul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + c * B, b * A + d * B, a * C + c * D, b * C + d * D, a * E + c * F + e, b * E + d * F + f)


def _arc(x0, y0, rx, ry, phi, large, sweep, x1, y1) -> list[tuple[float, float]]:
    """Endpoint arc -> points (SVG implementation notes F.6)."""
    if rx == 0 or ry == 0:
        return [(x1, y1)]
    rx, ry, p = abs(rx), abs(ry), math.radians(phi)
    cp, sp = math.cos(p), math.sin(p)
    dx, dy = (x0 - x1) / 2, (y0 - y1) / 2
    xp, yp = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = xp * xp / (rx * rx) + yp * yp / (ry * ry)
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx * rx * ry * ry - rx * rx * yp * yp - ry * ry * xp * xp
    co = math.sqrt(max(0.0, num / (rx * rx * yp * yp + ry * ry * xp * xp))) * (-1 if large == sweep else 1)
    cxp, cyp = co * rx * yp / ry, -co * ry * xp / rx
    cx, cy = cp * cxp - sp * cyp + (x0 + x1) / 2, sp * cxp + cp * cyp + (y0 + y1) / 2

    def ang(ux, uy, vx, vy):
        return math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)

    t1 = ang(1, 0, (xp - cxp) / rx, (yp - cyp) / ry)
    dt = ang((xp - cxp) / rx, (yp - cyp) / ry, (-xp - cxp) / rx, (-yp - cyp) / ry)
    if not sweep and dt > 0:
        dt -= math.tau
    elif sweep and dt < 0:
        dt += math.tau
    n = max(4, int(abs(dt) / (math.pi / 16)))
    return [(cx + rx * math.cos(t1 + dt * k / n) * cp - ry * math.sin(t1 + dt * k / n) * sp,
             cy + rx * math.cos(t1 + dt * k / n) * sp + ry * math.sin(t1 + dt * k / n) * cp) for k in range(1, n + 1)]


def _path(d: str) -> list[tuple[list[tuple[float, float]], bool]]:
    """Path data -> [(points, closed)] with curves flattened."""
    tokens = re.findall(r"[MmLlHhVvCcSsQqTtAaZz]|" + _NUM.pattern, d or "")
    arity = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7}
    subs, pts = [], []
    x = y = sx = sy = 0.0
    cmd, prev_ctrl, prev_cmd, i = "", None, "", 0

    def curve(p0, c1, c2, p3, n=16):
        return [((1 - t) ** 3 * p0[0] + 3 * (1 - t) ** 2 * t * c1[0] + 3 * (1 - t) * t * t * c2[0] + t ** 3 * p3[0],
                 (1 - t) ** 3 * p0[1] + 3 * (1 - t) ** 2 * t * c1[1] + 3 * (1 - t) * t * t * c2[1] + t ** 3 * p3[1])
                for t in (k / n for k in range(1, n + 1))]

    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
            if cmd in "Zz":
                if pts:
                    subs.append((pts, True))
                x, y, pts, prev_ctrl, prev_cmd = sx, sy, [], None, cmd
                continue
        c = cmd.upper()
        k = arity.get(c, 0)
        n = tokens[i:i + k]
        if not k or len(n) < k or any(v.isalpha() for v in n):
            break  # malformed: draw what we have
        n = [float(v) for v in n]
        i += k
        ox, oy = (x, y) if cmd.islower() else (0.0, 0.0)
        ctrl = None
        if c == "M":
            if pts:
                subs.append((pts, False))
            x, y = ox + n[0], oy + n[1]
            sx, sy, pts = x, y, [(x, y)]
            cmd = "l" if cmd == "m" else "L"  # more pairs after M are lines
        elif c == "L":
            x, y = ox + n[0], oy + n[1]
            pts.append((x, y))
        elif c == "H":
            x = ox + n[0]
            pts.append((x, y))
        elif c == "V":
            y = oy + n[0]
            pts.append((x, y))
        elif c in "CS":
            if c == "C":
                c1, c2, end = (ox + n[0], oy + n[1]), (ox + n[2], oy + n[3]), (ox + n[4], oy + n[5])
            else:
                c1 = (2 * x - prev_ctrl[0], 2 * y - prev_ctrl[1]) if prev_ctrl and prev_cmd in "CcSs" else (x, y)
                c2, end = (ox + n[0], oy + n[1]), (ox + n[2], oy + n[3])
            pts += curve((x, y), c1, c2, end)
            ctrl, (x, y) = c2, end
        elif c in "QT":
            if c == "Q":
                q, end = (ox + n[0], oy + n[1]), (ox + n[2], oy + n[3])
            else:
                q = (2 * x - prev_ctrl[0], 2 * y - prev_ctrl[1]) if prev_ctrl and prev_cmd in "QqTt" else (x, y)
                end = (ox + n[0], oy + n[1])
            pts += curve((x, y), (x + 2 / 3 * (q[0] - x), y + 2 / 3 * (q[1] - y)),
                         (end[0] + 2 / 3 * (q[0] - end[0]), end[1] + 2 / 3 * (q[1] - end[1])), end)
            ctrl, (x, y) = q, end
        else:  # A
            end = (ox + n[5], oy + n[6])
            pts += _arc(x, y, n[0], n[1], n[2], int(n[3]), int(n[4]), *end)
            x, y = end
        prev_ctrl, prev_cmd = ctrl, cmd
    if pts:
        subs.append((pts, False))
    return subs


def _num(el, key, default=0.0) -> float:
    m = _NUM.match((el.get(key) or "").strip())
    return float(m.group()) if m else default


def _ellipse(cx, cy, rx, ry, n=64):
    return [(cx + rx * math.cos(k * math.tau / n), cy + ry * math.sin(k * math.tau / n)) for k in range(n)]


def _shape(el, tag) -> list[tuple[list[tuple[float, float]], bool]]:
    """Element geometry in user units as [(points, closed)]."""
    if tag == "rect":
        x, y, w, h = _num(el, "x"), _num(el, "y"), _num(el, "width"), _num(el, "height")
        rx = min(_num(el, "rx", _num(el, "ry")), w / 2)
        ry = min(_num(el, "ry", rx), h / 2)
        if rx <= 0:
            return [([(x, y), (x + w, y), (x + w, y + h), (x, y + h)], True)]
        pts = []
        for cx, cy, a0 in ((x + w - rx, y + ry, -90), (x + w - rx, y + h - ry, 0), (x + rx, y + h - ry, 90), (x + rx, y + ry, 180)):
            pts += [(cx + rx * math.cos(math.radians(a0 + k * 10)), cy + ry * math.sin(math.radians(a0 + k * 10))) for k in range(10)]
        return [(pts, True)]
    if tag == "circle":
        r = _num(el, "r")
        return [(_ellipse(_num(el, "cx"), _num(el, "cy"), r, r), True)]
    if tag == "ellipse":
        return [(_ellipse(_num(el, "cx"), _num(el, "cy"), _num(el, "rx"), _num(el, "ry")), True)]
    if tag == "line":
        return [([(_num(el, "x1"), _num(el, "y1")), (_num(el, "x2"), _num(el, "y2"))], False)]
    if tag in ("polyline", "polygon"):
        n = [float(v) for v in _NUM.findall(el.get("points") or "")]
        return [(list(zip(n[0::2], n[1::2])), tag == "polygon")]
    if tag == "path":
        return _path(el.get("d") or "")
    return []


def parse(svg: str) -> dict:
    """{root, view: (vx, vy, vw, vh), dur: seconds one loop of its <animate>s takes (0 = still)}."""
    if len(svg) > MAX_SVG:
        raise ValueError(f"svg is {len(svg)} chars; keep it under {MAX_SVG}")
    try:
        root = ET.fromstring(svg.strip())
    except ET.ParseError as e:
        raise ValueError(f"svg does not parse: {e}") from None
    if _tag(root) != "svg":
        raise ValueError("root element must be <svg>")
    vb = [float(v) for v in _NUM.findall(root.get("viewBox") or "")]
    vw, vh = (vb[2], vb[3]) if len(vb) == 4 else (_num(root, "width", 100), _num(root, "height", 100))
    if vw <= 0 or vh <= 0:
        raise ValueError("viewBox / width / height must be positive")
    durs = [_dur(el.get("dur")) for el in root.iter() if _tag(el) in _ANIM]
    return {"root": root, "view": ((vb[0], vb[1]) if len(vb) == 4 else (0.0, 0.0)) + (vw, vh),
            "dur": min(MAX_LOOP_S, max(durs, default=0.0))}


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


_ANIM = ("animate", "animateTransform", "set")
MAX_LOOP_S = 12.0
ANIM_FPS = 15


def _dur(v) -> float:
    m = _NUM.match((v or "").strip())
    if not m:
        return 0.0
    return float(m.group()) / (1000 if (v or "").strip().endswith("ms") else 1)


def _mix_value(a: str, b: str, f: float) -> str:
    """Interpolate two attribute values: numbers (or number lists) and colors; otherwise a step at the midpoint."""
    if a.strip().startswith("#") and b.strip().startswith("#"):
        ca, cb = _rgb(a, "#000000"), _rgb(b, "#000000")
        if isinstance(ca, tuple) and isinstance(cb, tuple):
            return "#%02x%02x%02x" % tuple(round(x + (y - x) * f) for x, y in zip(ca, cb))
    na, nb = _NUM.findall(a), _NUM.findall(b)
    if na and len(na) == len(nb):  # a is the template: path commands, commas, units and functions stay as written
        mixed = iter(f"{float(x) + (float(y) - float(x)) * f:g}" for x, y in zip(na, nb))
        return _NUM.sub(lambda _m: next(mixed), a)
    return b if f >= 0.5 else a


def _animated(el, t: float):
    """(attribute overrides, extra transform) from el's <animate>/<animateTransform>/<set> children at time t."""
    over, extra = {}, ""
    for a in el:
        kind = _tag(a)
        if kind not in _ANIM:
            continue
        dur = _dur(a.get("dur")) or 1.0
        rep = a.get("repeatCount", "1")
        total = float("inf") if rep == "indefinite" else dur * (float(rep) if _NUM.fullmatch(rep.strip() or "x") else 1.0)
        begin = _dur(a.get("begin"))
        tt = t - begin
        if tt < 0:
            continue
        if tt >= total:
            if a.get("fill") != "freeze":
                continue
            p = 1.0
        else:
            p = (tt % dur) / dur
        if kind == "set":
            value = a.get("to", "")
        else:
            vals = [v for v in (a.get("values") or "").split(";") if v.strip()] or [v for v in (a.get("from"), a.get("to")) if v]
            if not vals:
                continue
            if len(vals) == 1:
                value = vals[0]
            else:
                seg = min(len(vals) - 2, int(p * (len(vals) - 1)))
                value = _mix_value(vals[seg], vals[seg + 1], p * (len(vals) - 1) - seg)
        if kind == "animateTransform":
            step = f"{a.get('type', 'translate')}({value})"
            extra = (extra + " " + step) if a.get("additive") == "sum" or extra else step
            if a.get("additive") != "sum":
                over["transform"] = ""  # replaces the element's own transform
        else:
            over[a.get("attributeName", "")] = value
    return over, extra


def rasterize(doc: dict, W: int, H: int, fg: str, t: float = 0.0, ss: int = SS):
    """The document at time t fitted into W x H pixels: (RGBA image W x H, texts, warnings).
    texts: [(x_px, y_px baseline, text, (r, g, b), bold, size_px, anchor)] in the same W x H space."""
    root, (vx, vy, vw, vh) = doc["root"], doc["view"]
    scale = min(W / vw, H / vh) * ss
    base_m = (scale, 0.0, 0.0, scale, -vx * scale, -vy * scale)
    SW, SH = W * ss, H * ss
    img = Image.new("RGBA", (SW, SH), (0, 0, 0, 0))
    fg_rgb, warnings, texts, grads, seen = _rgb(fg, fg), set(), [], {}, [0]

    for el in root.iter():  # gradients first, wherever they are defined
        tag = _tag(el)
        if tag in ("linearGradient", "radialGradient") and el.get("id"):
            stops = []
            for s in el:
                if _tag(s) == "stop":
                    st = dict(kv.split(":", 1) for kv in (s.get("style") or "").split(";") if ":" in kv)
                    off = s.get("offset", "0")
                    stops.append((float(off[:-1]) / 100 if off.endswith("%") else float(off or 0),
                                  _rgb(st.get("stop-color", s.get("stop-color", "black")).strip(), fg) or (0, 0, 0),
                                  float(st.get("stop-opacity", s.get("stop-opacity", 1)))))
            grads[el.get("id")] = (tag, el, sorted(stops))

    def paint_mask(mask: Image.Image, box, paint, alpha: float):
        x0, y0 = box[0], box[1]
        if isinstance(paint, str):  # gradient
            g = grads.get(paint)
            if not g or not g[2]:
                warnings.add(f"unknown gradient #{paint}")
                return
            kind, gel, stops = g
            w, h = mask.size
            ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
            u, v = xs / max(1, w - 1), ys / max(1, h - 1)  # objectBoundingBox units
            frac = lambda k, d: (float(gel.get(k)[:-1]) / 100 if str(gel.get(k, "")).endswith("%") else float(gel.get(k, d)))  # noqa: E731
            if kind == "linearGradient":
                x1, y1, x2, y2 = frac("x1", 0), frac("y1", 0), frac("x2", 1), frac("y2", 0)
                dx, dy = x2 - x1, y2 - y1
                tt = ((u - x1) * dx + (v - y1) * dy) / max(1e-9, dx * dx + dy * dy)
            else:
                cx, cy, r = frac("cx", 0.5), frac("cy", 0.5), frac("r", 0.5)
                tt = np.sqrt((u - cx) ** 2 + (v - cy) ** 2) / max(1e-9, r)
            tt = np.clip(tt, 0, 1)
            offs = [s[0] for s in stops]
            chans = [np.interp(tt, offs, [s[1][k] for s in stops]) for k in range(3)]
            op = np.interp(tt, offs, [s[2] for s in stops])
            layer = np.dstack(chans + [np.asarray(mask, np.float32) * op * alpha]).astype(np.uint8)
            img.alpha_composite(Image.fromarray(layer, "RGBA"), (x0, y0))
        else:
            layer = Image.new("RGBA", mask.size, paint + (0,))
            layer.putalpha(mask.point(lambda m: int(m * alpha)))
            img.alpha_composite(layer, (x0, y0))

    def walk(el, m, inherited):
        tag = _tag(el)
        if tag in ("defs", "linearGradient", "radialGradient", "style", "title", "desc", "metadata", "clipPath",
                   "mask", "symbol") + _ANIM:
            return
        seen[0] += 1
        if seen[0] > MAX_ELEMENTS:
            warnings.add(f"stopped after {MAX_ELEMENTS} elements")
            return
        over, extra = _animated(el, t)
        if over or extra:  # a stand-in element carrying this frame's attribute values
            shown = ET.Element(el.tag, {**el.attrib, **over})
            shown.text = el.text
            shown.extend(list(el))
            el = shown
        style = dict(inherited)
        for k in ("fill", "stroke", "stroke-width", "opacity", "fill-opacity", "stroke-opacity", "fill-rule",
                  "font-size", "font-weight", "text-anchor"):
            if el.get(k) is not None:
                style[k] = el.get(k)
        for kv in (el.get("style") or "").split(";"):
            if ":" in kv:
                k, v = kv.split(":", 1)
                style[k.strip()] = v.strip()
        own_opacity = float(style.pop("opacity", 1) or 1)
        style["_op"] = inherited.get("_op", 1.0) * own_opacity
        m = _mul(m, _transform((el.get("transform", "") + " " + extra).strip()))
        if tag in ("svg", "g", "a"):
            for child in el:
                walk(child, m, style)
            return
        if tag == "text":
            x, y = _num(el, "x"), _num(el, "y")
            body = "".join(el.itertext()).strip()
            color = _rgb(style.get("fill", fg), fg)
            size_m = _NUM.match(str(style.get("font-size", "16")).strip())
            texts.append(((m[0] * x + m[2] * y + m[4]) / ss, (m[1] * x + m[3] * y + m[5]) / ss, body,
                          color if isinstance(color, tuple) else fg_rgb,
                          str(style.get("font-weight", "")) in ("bold", "700", "800", "900"),
                          float(size_m.group() if size_m else 16) * scale / ss, style.get("text-anchor", "start")))
            return
        subs = _shape(el, tag)
        if not subs:
            warnings.add(f"<{tag}> is not drawn")
            return
        dev = [([(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]) for x, y in pts], closed) for pts, closed in subs]
        allp = [p for pts, _ in dev for p in pts]
        if not allp:
            return
        sw_m = _NUM.match(str(style.get("stroke-width", "1")).strip())
        sw = float(sw_m.group()) if sw_m else 1.0
        sw_px = max(1, round(sw * math.sqrt(abs(m[0] * m[3] - m[1] * m[2]))))
        pad = sw_px + 2
        x0, y0 = max(0, int(min(p[0] for p in allp)) - pad), max(0, int(min(p[1] for p in allp)) - pad)
        x1, y1 = min(SW, int(max(p[0] for p in allp)) + pad + 1), min(SH, int(max(p[1] for p in allp)) + pad + 1)
        if x1 <= x0 or y1 <= y0:
            return
        local = [([(px - x0, py - y0) for px, py in pts], closed) for pts, closed in dev]
        fill = _rgb(style.get("fill", "currentColor"), fg) if tag not in ("line", "polyline") or "fill" in style else None
        if fill is not None:
            mask = Image.new("L", (x1 - x0, y1 - y0), 0)
            evenodd = style.get("fill-rule") == "evenodd"
            for pts, _ in local:
                if len(pts) >= 3:
                    one = Image.new("L", mask.size, 0)
                    ImageDraw.Draw(one).polygon(pts, fill=255)
                    mask = ImageChops.logical_xor(mask.convert("1"), one.convert("1")).convert("L") if evenodd else ImageChops.lighter(mask, one)
            paint_mask(mask, (x0, y0), fill, style["_op"] * float(style.get("fill-opacity", 1) or 1))
        stroke = _rgb(style.get("stroke", "none"), fg)
        if stroke is not None:
            mask = Image.new("L", (x1 - x0, y1 - y0), 0)
            draw = ImageDraw.Draw(mask)
            for pts, closed in local:
                line = pts + [pts[0]] if closed and len(pts) > 2 else pts
                if len(line) >= 2:
                    draw.line(line, fill=255, width=sw_px, joint="curve")
            paint_mask(mask, (x0, y0), stroke, style["_op"] * float(style.get("stroke-opacity", 1) or 1))

    walk(root, base_m, {"fill": "currentColor"})
    out = img.resize((W, H), Image.BOX) if ss > 1 else img
    return out, texts, sorted(warnings)


def render(svg: str, cols: int, rows: int = 0, bg: str = "#000000", fg: str = "#ffffff", t: float = 0.0,
           doc: dict | None = None) -> dict:
    """Half-block form: {px: rows of '#rrggbb'|None (2 per cell row), texts: [(col, row, text, '#rrggbb', bold)],
    rows, warnings, dur}. Text lands on cells, one character a pixel wide."""
    doc = doc or parse(svg)
    vw, vh = doc["view"][2], doc["view"][3]
    PW = max(8, cols)
    rows = max(2, min(MAX_ROWS, rows or math.ceil(PW * vh / vw / 2)))
    PH = 2 * rows
    img, texts, warnings = rasterize(doc, PW, PH, fg, t)
    small = np.asarray(img, dtype=np.float32)
    bgc = np.array(_rgb(bg, fg) or (0, 0, 0), np.float32)
    a = small[..., 3:4] / 255.0
    rgb = (small[..., :3] * a + bgc * (1 - a)) // 8 * 8 + 4  # 32 levels a channel: bounds the styles a picture adds
    show = small[..., 3] > 24
    px = [["#%02x%02x%02x" % tuple(int(min(255, c)) for c in rgb[y, x]) if show[y, x] else None for x in range(PW)] for y in range(PH)]
    cells = []
    for x, y, body, color, bold, _size, anchor in texts:
        col = int(x) - (len(body) // 2 if anchor == "middle" else len(body) if anchor == "end" else 0)
        cells.append((col, int(y / 2 - 0.5), body, "#%02x%02x%02x" % color, bold))
    return {"px": px, "texts": cells, "rows": rows, "warnings": warnings, "dur": doc["dur"]}


_FONTS = ("/System/Library/Fonts/SFNSMono.ttf", "/System/Library/Fonts/Menlo.ttc",
          "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "DejaVuSansMono.ttf")


def _font(size: float, bold: bool):
    from PIL import ImageFont
    for path in _FONTS:
        try:
            return ImageFont.truetype(path, max(6, round(size)), index=1 if bold and path.endswith(".ttc") else 0)
        except OSError:
            continue
    return ImageFont.load_default(size=max(6, round(size)))


def picture(doc: dict, W: int, H: int, fg: str, t: float = 0.0) -> Image.Image:
    """Full-resolution form for terminals that show images: the document at time t as W x H RGBA, text in a real font."""
    img, texts, _ = rasterize(doc, W, H, fg, t, ss=2)
    draw = ImageDraw.Draw(img)
    for x, y, body, color, bold, size, anchor in texts:
        draw.text((x, y), body, fill=color + (255,), font=_font(size, bold), anchor={"middle": "ms", "end": "rs"}.get(anchor, "ls"))
    return img


MAX_FRAMES = 400


def file_frames(path: str, W: int, H: int, resample=Image.LANCZOS) -> tuple[list[Image.Image], list[float]]:
    """A picture file letterboxed into W x H RGBA (top-centred); a gif gives every frame (at most MAX_FRAMES) and its timing."""
    from PIL import ImageSequence
    with Image.open(path) as im:
        w, h = im.size
        fit = min(W / w, H / h)
        size = (max(1, round(w * fit)), max(1, round(h * fit)))
        n = getattr(im, "n_frames", 1)
        keep = set(range(0, n, max(1, math.ceil(n / MAX_FRAMES))))
        frames, durations = [], []
        for i, fr in enumerate(ImageSequence.Iterator(im)):
            if i not in keep:
                continue
            canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            canvas.paste(fr.convert("RGBA").resize(size, resample), ((W - size[0]) // 2, 0))
            frames.append(canvas)
            durations.append(max(0.02, (fr.info.get("duration") or 100) / 1000) * (n / len(keep)))
    return frames, durations


def file_size(path: str) -> tuple[int, int]:
    with Image.open(path) as im:
        return im.size


def file_aspect(path: str) -> float:
    w, h = file_size(path)
    return h / w


def image(path: str, cols: int, rows: int = 0) -> dict:
    """Half-block form of a picture file: {frames: [uint8 RGBA arrays PH x PW], durations: [s], rows, texts: []}."""
    PW = max(8, cols)
    rows = max(2, min(MAX_ROWS, rows or math.ceil(PW * file_aspect(path) / 2)))
    frames, durations = file_frames(path, PW, 2 * rows, Image.BOX)
    return {"frames": [np.asarray(f, dtype=np.uint8) for f in frames], "durations": durations, "rows": rows, "texts": []}


def frame_px(arr) -> list[list[str | None]]:
    """One RGBA frame as px rows: 16 levels a channel (video adds colors fast), see-through below alpha 24."""
    q = (arr[..., :3] // 16 * 16 + 8).astype(np.uint8)
    show = arr[..., 3] > 24
    h, w = show.shape
    return [["#%02x%02x%02x" % tuple(q[y, x]) if show[y, x] else None for x in range(w)] for y in range(h)]


def paint(result: dict, g, x: int, y: int, t: float = 1.0, frame: int = 0) -> int:
    """Put a render() / image() result on Grid g at (x, y); t 0..1 sweeps it in, frame picks a gif frame. Rows used."""
    from micro_cc.tui_native import cells_
    px = frame_px(result["frames"][frame % len(result["frames"])]) if "frames" in result else result["px"]
    shown = round(t * len(px[0])) if px else 0
    g.pixels(x, y, [row[:shown] for row in px])
    for col, row, body, color, bold in result["texts"]:
        if not (0 <= row < result["rows"]):
            continue
        for k, ch in enumerate(body[:max(0, shown - col)]):  # each glyph sits on the picture's color under it
            c = col + k
            under = (px[2 * row + 1][c] or px[2 * row][c]) if 0 <= c < len(px[0]) else None
            g.put(x + c, y + row, ch, cells_.style(fg=color, bg=under, bold=bold))
    return result["rows"]
