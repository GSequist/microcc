"""Terminal charts drawn on a cell grid: braille line/area/scatter, block bars, heatmap, share, and a shaded 3D surface.

paint() draws onto a Grid and takes t (0..1 draw-in progress) and angle (surface spin), so a caller can animate it;
draw() is the static form as rich Text lines for the canvas and the web UI.
"""

import math

from rich.text import Text

from micro_cc.tui_native import cells_
from micro_cc.tui_native.cells_ import Grid

KINDS = ("line", "area", "scatter", "bar", "hbar", "histogram", "heatmap", "share", "surface")
_BRAILLE = ((1, 2, 4, 64), (8, 16, 32, 128))  # bit for dot (dx, dy) inside a 2x4 cell
_V = " ▁▂▃▄▅▆▇█"
_H = " ▏▎▍▌▋▊▉█"
_MAX_POINTS = 200_000
_MAX_SURFACE = 80  # rows/columns of a surface grid: every quad is shaded each frame
REST_ANGLE = 0.6  # surface yaw when not spinning


def theme_palette() -> tuple[list[str], str]:
    """Series colors and background from the active theme."""
    from micro_cc.utils import theme_store_
    return [theme_store_.get(k) for k in ("accent", "info", "ok", "warn", "paused", "running")], theme_store_.get("bg")


def fmt(v: float) -> str:
    if v == int(v) and abs(v) < 1e15:
        return f"{int(v):,}"
    return f"{v:,.0f}" if abs(v) >= 1000 else f"{v:,.4g}"


def validate(spec: dict) -> str | None:
    """Error string if `spec` can't be drawn, else None."""
    kind, series, labels = spec.get("kind"), spec.get("series"), spec.get("labels")
    if kind not in KINDS:
        return f"kind must be one of {', '.join(KINDS)}"
    if not isinstance(series, list) or not series:
        return "series must be a non-empty list of {name, values}"
    total = 0
    for i, s in enumerate(series):
        vals = s.get("values") if isinstance(s, dict) else None
        if not isinstance(s, dict) or not isinstance(s.get("name"), str) or not isinstance(vals, list) or not vals:
            return f"series[{i}] needs a string name and a non-empty values list"
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in vals):
            return f"series[{i}].values must be finite numbers"
        total += len(vals)
        if kind == "scatter" and len(s.get("x") or []) != len(vals):
            return f"series[{i}] needs x with the same length as values for scatter"
        if kind in ("bar", "hbar", "share") and min(vals) < 0:
            return f"{kind} values must be >= 0"
        if kind in ("bar", "hbar", "share", "heatmap", "line", "area") and labels is not None and len(labels) != len(vals):
            return f"labels ({len(labels)}) must match series[{i}].values ({len(vals)})"
        if kind in ("bar", "hbar", "share") and labels is None:
            return f"{kind} needs labels (one per value)"
        if kind in ("bar", "hbar", "heatmap", "surface") and len(vals) != len(series[0]["values"]):
            return "all series must have the same number of values"
    if kind == "histogram" and len(series[0]["values"]) < 2:
        return "histogram needs at least 2 values"
    if kind == "surface" and (len(series) < 2 or len(series[0]["values"]) < 2):
        return "surface needs at least 2 series (rows) of at least 2 values (columns)"
    if kind == "surface" and max(len(series), len(series[0]["values"])) > _MAX_SURFACE:
        return f"surface grid is capped at {_MAX_SURFACE}x{_MAX_SURFACE}; downsample first"
    if total > _MAX_POINTS:
        return f"too many points ({total} > {_MAX_POINTS}); aggregate first"
    return None


def stats(s: dict, labels: list | None) -> dict:
    v = s["values"]
    i = v.index(max(v))
    return {"name": s["name"], "max": max(v), "at": labels[i] if labels and len(labels) == len(v) else None,
            "last": v[-1], "min": min(v), "mean": sum(v) / len(v), "n": len(v)}


def _nice(lo: float, hi: float, n: int = 4) -> tuple[float, float, float]:
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return math.floor(lo / step) * step, math.ceil(hi / step) * step, step


def _mix(a: str, b: str, t: float) -> str:
    """#rrggbb from a (t=0) to b (t=1)."""
    return "#" + "".join(f"{round(int(a[i:i + 2], 16) + t * (int(b[i:i + 2], 16) - int(a[i:i + 2], 16))):02x}" for i in (1, 3, 5))


def _xlabels(g: Grid, x: int, y: int, items: list[tuple[int, str]], pw: int) -> None:
    """One axis row with each label centred on its column; overlapping labels are skipped."""
    end, dim = -2, cells_.style(dim=True)
    for col, text in sorted(items):
        text = text[:pw]
        start = max(0, min(col - len(text) // 2, pw - len(text)))
        if start <= end + 1:
            continue
        g.put(x + start, y, text, dim)
        end = start + len(text) - 1


def _axes(g: Grid, x: int, y: int, ticks: dict[int, str], h: int, pw: int, xlabels: list[tuple[int, str]]) -> int:
    """y-axis labels and rule left of a plot of h rows, x axis and its labels under it; returns rows used."""
    lw, dim = max((len(t) for t in ticks.values()), default=0), cells_.style(dim=True)
    for i in range(h):
        g.put(x, y + i, ticks.get(i, "").rjust(lw) + " │", dim)
    g.put(x, y + h, " " * lw + " └" + "─" * pw, dim)
    if xlabels:
        _xlabels(g, x + lw + 2, y + h + 1, xlabels, pw)
    return h + 1 + bool(xlabels)


def paint(spec: dict, g: Grid, x: int, y: int, width: int, palette: list[str], bg: str,
          t: float = 1.0, angle: float = REST_ANGLE) -> int:
    """Draw a validated spec onto g at (x, y), width columns wide; returns rows used. t: 0..1 draw-in, angle: surface yaw."""
    kind, W = spec["kind"], max(24, width)
    H = max(4, min(30, int(spec.get("height") or 10)))
    C = [cells_.style(fg=c) for c in palette]
    dim, bold = cells_.style(dim=True), cells_.style(bold=True)
    labels, series = spec.get("labels"), spec["series"]
    y0 = y
    if spec.get("title"):
        g.put(x, y, spec["title"][:W], bold)
        y += 1

    if kind not in ("hbar", "heatmap", "share", "surface"):  # one stats row per series
        rows = [stats(s, labels) for s in (series[:1] if kind == "histogram" else series)]
        cols = {k: max(len(fmt(r[k])) for r in rows) for k in ("max", "last", "min", "mean")}
        nw = max(len(r["name"]) for r in rows)
        clip = (x, y, W, len(rows))
        for i, r in enumerate(rows):
            c = C[i % len(C)]
            cx = g.put(x, y, "n " if kind == "histogram" else "● ", c, clip)
            cx = g.put(cx, y, r["name"].ljust(nw), bold, clip)
            cx = g.put(g.put(cx, y, "  max ", dim, clip), y, fmt(r["max"]).rjust(cols["max"]), c, clip)
            if r["at"] is not None:
                cx = g.put(cx, y, f" at {r['at']}", dim, clip)
            for key in ("last", "min", "mean"):
                cx = g.put(g.put(cx, y, f"  {key} ", dim, clip), y, fmt(r[key]).rjust(cols[key]), c, clip)
            y += 1

    if kind in ("line", "area", "scatter"):
        groups = [[s] for s in series] if spec.get("split") else [series]
        for grp in groups:
            vals = [v for s in grp for v in s["values"]]
            lo, hi = min(vals), max(vals)
            if kind == "area" or (lo >= 0 and lo < hi * 0.5):
                lo = 0
            ylo, yhi, step = _nice(lo, hi)
            ticks, tick = {}, ylo
            while tick <= yhi + step / 2:
                ticks[min(int((yhi - tick) / (yhi - ylo) * (4 * H - 1)) // 4, H - 1)] = fmt(tick)
                tick += step
            pw = W - max(len(v) for v in ticks.values()) - 2
            px = x + max(len(v) for v in ticks.values()) + 2
            bits, owner = [[0] * pw for _ in range(H)], [[0] * pw for _ in range(H)]
            reveal = t * 2 * pw  # the draw-in sweeps left to right

            def dot(c, r, k):
                if 0 <= c < 2 * pw and 0 <= r < 4 * H and c <= reveal:
                    bits[r // 4][c // 2] |= _BRAILLE[c % 2][r % 4]
                    owner[r // 4][c // 2] = k

            xs = [v for s in grp for v in s.get("x", [])]
            xlo, xhi = (min(xs), max(xs)) if xs else (0, 1)
            for s in grp:
                k, n = series.index(s), len(s["values"])
                pts = [((round(((s["x"][i] - xlo) / ((xhi - xlo) or 1)) * (2 * pw - 1)) if kind == "scatter"
                         else round(i * (2 * pw - 1) / max(n - 1, 1))),
                        round((yhi - v) / (yhi - ylo) * (4 * H - 1))) for i, v in enumerate(s["values"])]
                if kind == "scatter":
                    for c, r in pts:
                        dot(c, r, k)
                    continue
                top = {}
                for (c0, r0), (c1, r1) in zip(pts, pts[1:] or pts):  # Bresenham between consecutive points
                    dx, dy, sx, sy = abs(c1 - c0), -abs(r1 - r0), 1 if c0 < c1 else -1, 1 if r0 < r1 else -1
                    err, c, r = dx + dy, c0, r0
                    while True:
                        dot(c, r, k)
                        top[c] = min(top.get(c, r), r)
                        if c == c1 and r == r1:
                            break
                        e2 = 2 * err
                        if e2 >= dy:
                            err, c = err + dy, c + sx
                        if e2 <= dx:
                            err, r = err + dx, r + sy
                if kind == "area":
                    for c, r0 in top.items():
                        for r in range(r0 + 1, 4 * H):
                            if c % 2 == 0 and r % 2 == 0:
                                dot(c, r, k)
            for i in range(H):
                for j in range(pw):
                    if bits[i][j]:
                        g.put(px + j, y + i, chr(0x2800 + bits[i][j]), C[owner[i][j] % len(C)])
                    elif i in ticks:
                        g.put(px + j, y + i, "┈", dim)
            if kind == "scatter":
                xl = [(round(j / 4 * (pw - 1)), fmt(xlo + (xhi - xlo) * j / 4)) for j in range(5)]
            else:
                n = len(grp[0]["values"])
                pos = labels if labels and len(labels) == n else [str(i) for i in range(n)]
                m = min(n, max(2, pw // (max(len(p) for p in pos[:200]) + 3)))
                xl = [(round(round(j * (n - 1) / max(m - 1, 1)) * (pw - 1) / max(n - 1, 1)), pos[round(j * (n - 1) / max(m - 1, 1))]) for j in range(m)]
            y += _axes(g, x, y, ticks, H, pw, xl)

    elif kind in ("bar", "histogram"):
        if kind == "bar":
            cats, sets = [str(v) for v in labels], [s["values"] for s in series]
        else:
            v = series[0]["values"]
            nb = spec.get("bins") or max(5, min(40, math.ceil(math.sqrt(len(v)))))
            lo, hi = min(v), max(v)
            bw_ = (hi - lo) / nb or 1
            counts = [0] * nb
            for val in v:
                counts[min(int((val - lo) / bw_), nb - 1)] += 1
            cats, sets = [fmt(lo + i * bw_) for i in range(nb)], [counts]
        n, k = min(len(cats), max(1, (W - 6) // 2)), len(sets)
        yhi = _nice(0, max(max(v[:n]) for v in sets), 5)[1]
        ticks = {}
        for tick in (0, yhi / 2, yhi):
            ticks[min(H - round(tick / yhi * H), H - 1)] = fmt(tick)
        lw = max(len(v) for v in ticks.values())
        pw, px = W - lw - 2, x + lw + 2
        cw = pw // n
        bw = max(1, (cw - 1) // k)
        off = max(0, (cw - bw * k) // 2)
        for c in range(n):
            for j in range(k):
                e = round(sets[j][c] * t / yhi * H * 8) or (1 if sets[j][c] * t > 0 else 0)  # bars rise during the draw-in
                for r in range(H):
                    level = max(0, min(8, e - (H - 1 - r) * 8))
                    if level:
                        g.put(px + c * cw + off + j * bw, y + r, _V[level] * bw, C[j % len(C)])
        y += _axes(g, x, y, ticks, H, pw, [(c * cw + cw // 2, cats[c]) for c in range(n)])

    elif kind == "hbar":
        names = [str(v) for v in labels]
        lw = min(max(len(v) for v in names), W // 3)
        vw = max(len(fmt(v)) for s in series for v in s["values"])
        bw = max(4, W - lw - vw - 2)
        mx = max(max(s["values"]) for s in series) or 1
        if len(series) > 1:
            cx = x
            for i, s in enumerate(series):
                cx = g.put(cx, y, f"● {s['name']}  ", C[i % len(C)])
            y += 1
        for i, name in enumerate(names[:40]):
            for j, s in enumerate(series):
                e = round(s["values"][i] * t / mx * bw * 8)
                bar = "█" * (e // 8) + (_H[e % 8] if e % 8 else "")
                g.put(x, y, name[:lw].ljust(lw) if j == 0 else "", dim)
                cx = g.put(x + lw + 1, y, bar, C[j % len(C)])
                g.put(cx + 1, y, fmt(s["values"][i]), dim)
                y += 1
        if len(names) > 40:
            g.put(x, y, f"… +{len(names) - 40} more", cells_.style(dim=True, italic=True))
            y += 1

    elif kind == "heatmap":
        rw = min(16, max(len(s["name"]) for s in series))
        n = len(series[0]["values"])
        m = min(n, W - rw - 1)
        rows = [[sum(s["values"][i * n // m:(i + 1) * n // m]) / len(s["values"][i * n // m:(i + 1) * n // m]) for i in range(m)] for s in series]
        cw = max(1, min(4, (W - rw - 1) // m))
        lo, hi = min(min(r) for r in rows), max(max(r) for r in rows)
        shade = lambda v: _mix(bg, palette[0], (v - lo) / ((hi - lo) or 1))  # noqa: E731
        for s, r in zip(series, rows):
            g.put(x, y, s["name"][:rw].ljust(rw), dim)
            for i, v in enumerate(r[:math.ceil(t * m)]):  # columns sweep in
                g.put(x + rw + 1 + i * cw, y, "█" * cw, cells_.style(fg=shade(v)))
            y += 1
        pos = labels if labels else [str(i) for i in range(n)]
        _xlabels(g, x + rw + 1, y, [(i * cw + cw // 2, str(pos[i * n // m])) for i in range(m)], m * cw)
        cx = g.put(x, y + 1, f"{fmt(lo)} ", dim)
        for i in range(8):
            cx = g.put(cx, y + 1, "█", cells_.style(fg=shade(lo + (hi - lo) * i / 7)))
        g.put(cx, y + 1, f" {fmt(hi)}", dim)
        y += 2

    elif kind == "share":
        vals, names = series[0]["values"], [str(v) for v in labels]
        total = sum(vals) or 1
        widths = [int(v / total * W) for v in vals]
        for i in sorted(range(len(vals)), key=lambda i: vals[i] / total * W - widths[i], reverse=True)[:W - sum(widths)]:
            widths[i] += 1
        cx, end = x, x + round(t * W)  # the bar fills left to right
        for i, w in enumerate(widths):
            cx = g.put(cx, y, "█" * max(0, min(w, end - cx)), C[i % len(C)])
        y += 1
        nw, vw = max(map(len, names)), max(len(fmt(v)) for v in vals)
        for i, v in enumerate(vals):
            cx = g.put(x, y, "■ ", C[i % len(C)])
            cx = g.put(g.put(cx, y, names[i].ljust(nw) + "  "), y, fmt(v).rjust(vw), dim)
            g.put(cx, y, f"  {v / total:5.1%}", dim)
            y += 1

    else:
        y += _surface(spec, g, x, y, W, H, palette, bg, t, angle)
    return y - y0


def _surface(spec: dict, g: Grid, x: int, y: int, W: int, H: int, palette: list[str], bg: str, t: float, angle: float) -> int:
    """Shaded 3D surface on half-block pixels (2 per cell, fg top / bg bottom); rises from flat as t goes 0 -> 1."""
    Z = [s["values"] for s in spec["series"]]
    ny, nx = len(Z), len(Z[0])
    lo, hi = min(map(min, Z)), max(map(max, Z))
    span = (hi - lo) or 1
    PW, PH = W, 2 * H
    pitch = 0.62  # camera looks down this far (rad)
    sp, cp, sa, ca = math.sin(pitch), math.cos(pitch), math.sin(angle), math.cos(angle)
    lift = 0.75  # half-height of the surface in footprint units
    # Fixed scale: the footprint diagonal fits at every yaw, so the spin never zooms; wide terminals stretch x a little.
    scale = min((PW - 2) / 2.84, (PH - 2) / (2 * (1.42 * sp + lift * cp)))
    xscale = min((PW - 2) / 2.84, scale * 2.2)
    cx, cy = PW / 2, PH / 2
    stops = [palette[1 % len(palette)], palette[0], palette[3 % len(palette)]]  # low -> mid -> high

    world, screen = [], []
    for j in range(ny):
        wrow, srow = [], []
        for i in range(nx):
            u, v = i / (nx - 1) * 2 - 1, j / (ny - 1) * 2 - 1
            h = (Z[j][i] - lo) / span
            w = (h - 0.5) * 2 * lift * t
            x1, y1 = u * ca - v * sa, u * sa + v * ca
            wrow.append((x1, y1, w, h))
            srow.append((cx + x1 * xscale, cy - (w * cp + y1 * sp) * scale, y1 * cp - w * sp))
        world.append(wrow)
        screen.append(srow)

    lx, ly, lz = -0.45, -0.55, 0.70  # light from the viewer's upper left
    colors: dict[tuple[int, int], str] = {}  # quantized (height, light) -> hex; bounds the styles a spin creates

    def color(h: float, light: float) -> str:
        key = (round(h * 23), round(light * 11))
        if key not in colors:
            hq, lq = key[0] / 23, key[1] / 11
            base = _mix(stops[0], stops[1], hq * 2) if hq < 0.5 else _mix(stops[1], stops[2], hq * 2 - 1)
            colors[key] = _mix(bg, base, 0.2 + 0.8 * lq)
        return colors[key]

    quads = []
    for j in range(ny - 1):
        for i in range(nx - 1):
            a, b, c, d = world[j][i], world[j][i + 1], world[j + 1][i + 1], world[j + 1][i]
            e1 = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
            e2 = (d[0] - b[0], d[1] - b[1], d[2] - b[2])
            nxv, nyv, nzv = e1[1] * e2[2] - e1[2] * e2[1], e1[2] * e2[0] - e1[0] * e2[2], e1[0] * e2[1] - e1[1] * e2[0]
            norm = math.sqrt(nxv * nxv + nyv * nyv + nzv * nzv) or 1
            if nzv < 0:
                nxv, nyv, nzv = -nxv, -nyv, -nzv
            light = max(0.0, (nxv * lx + nyv * ly + nzv * lz) / norm)
            corners = [screen[j][i], screen[j][i + 1], screen[j + 1][i + 1], screen[j + 1][i]]
            quads.append((sum(p[2] for p in corners), corners, color((a[3] + b[3] + c[3] + d[3]) / 4, light)))
    quads.sort(key=lambda q: -q[0])  # painter's algorithm: far quads first

    buf = [[None] * PW for _ in range(PH)]
    edge_px = (scale + xscale) / max(nx, ny)  # quad size on screen; grid lines only when quads are roomy
    for _, (p0, p1, p2, p3), col in quads:
        for A, B, Cc in ((p0, p1, p2), (p0, p2, p3)):
            area = (B[0] - A[0]) * (Cc[1] - A[1]) - (B[1] - A[1]) * (Cc[0] - A[0])
            if area == 0:
                continue
            for py in range(max(0, int(min(A[1], B[1], Cc[1]))), min(PH, int(max(A[1], B[1], Cc[1])) + 1)):
                fy = py + 0.5
                for px in range(max(0, int(min(A[0], B[0], Cc[0]))), min(PW, int(max(A[0], B[0], Cc[0])) + 1)):
                    fx = px + 0.5
                    w0 = (B[0] - A[0]) * (fy - A[1]) - (B[1] - A[1]) * (fx - A[0])
                    w1 = (Cc[0] - B[0]) * (fy - B[1]) - (Cc[1] - B[1]) * (fx - B[0])
                    w2 = (A[0] - Cc[0]) * (fy - Cc[1]) - (A[1] - Cc[1]) * (fx - Cc[0])
                    if (w0 >= 0 and w1 >= 0 and w2 >= 0) or (w0 <= 0 and w1 <= 0 and w2 <= 0):
                        buf[py][px] = col
        if edge_px >= 3:
            line = _mix(col, bg, 0.45)
            for A, B in ((p0, p1), (p0, p3)):
                steps = int(max(abs(B[0] - A[0]), abs(B[1] - A[1]))) + 1
                for s in range(steps + 1):
                    px, py = int(A[0] + (B[0] - A[0]) * s / steps), int(A[1] + (B[1] - A[1]) * s / steps)
                    if 0 <= px < PW and 0 <= py < PH:
                        buf[py][px] = line

    for r in range(H):
        top, bot = buf[2 * r], buf[2 * r + 1]
        for c in range(PW):
            if top[c] and bot[c]:
                g.put(x + c, y + r, "▀", cells_.style(fg=top[c], bg=bot[c]))
            elif top[c]:
                g.put(x + c, y + r, "▀", cells_.style(fg=top[c]))
            elif bot[c]:
                g.put(x + c, y + r, "▄", cells_.style(fg=bot[c]))
    dim = cells_.style(dim=True)
    cx = g.put(x, y + H, f"{spec['series'][0]['name']} … {spec['series'][-1]['name']}   {fmt(lo)} ", dim)
    for i in range(12):
        cx = g.put(cx, y + H, "█", cells_.style(fg=color(i / 11, 1.0)))
    g.put(cx, y + H, f" {fmt(hi)}", dim)
    return H + 1


def draw(spec: dict, width: int, palette: list[str], bg: str) -> list[Text]:
    """Static chart as rich Text lines (canvas shapes, web UI); palette/bg are '#rrggbb' strings."""
    g = Grid(max(24, width))
    paint(spec, g, 0, 0, g.width, palette, bg)
    return [Text.from_ansi(line, no_wrap=True) for line in g.to_lines()]
