"""Banner scenes: layers drawn behind the logo, stacked by settings `banner_season` ("warp+torus", "winter", ...).

A scene is fn(g, px, e): glyphs go on the Grid g, pixels into px (two rows per cell row, '#rrggbb' or None).
e = {width, rows, t, dt, hue, colors, bg, fg, logo, free, focus, state}: free is the rect right of the logo,
focus a pixel point there that scenes can share, state a dict kept for this layer across frames.
The banner draws px under the glyphs and keeps the logo and a one-cell halo around its text clear.
"""

import math
import random
import time
from typing import TypedDict

from micro_cc.tui_native import cells_
from micro_cc.tui_native.theme_ import _mix

TICK = 0.1  # seasons were tuned in 0.1 s steps: speeds below are per tick


class Season(TypedDict):
    shapes: list[str]  # each particle cycles through one shape's chars (a tumbling leaf)
    colors: list[str]  # "" = derived from theme fg/bg
    count: int
    fall: tuple[float, float]  # rows per tick, min/max
    sway: float  # horizontal swing amplitude, cols
    wind: float  # constant drift, cols per tick
    twinkle: bool  # fireflies: blink instead of a steady glyph


SEASONS: dict[str, Season] = {
    "winter": {"shapes": ["*", "·", "∗", "·", "+"], "colors": [""], "count": 26,
               "fall": (0.10, 0.28), "sway": 1.0, "wind": 0.02, "twinkle": False},
    "spring": {"shapes": ["✿", "❀", "·", "·"], "colors": ["#e8a3c0", "#f2c6d8", "#c99bd9", "#9bc0a4"], "count": 12,
               "fall": (0.05, 0.12), "sway": 2.0, "wind": 0.05, "twinkle": False},
    "summer": {"shapes": ["·", "•"], "colors": ["#f2d16b", "#e8c547", "#fff1a8"], "count": 10,
               "fall": (-0.03, 0.03), "sway": 3.0, "wind": 0.0, "twinkle": True},
    "autumn": {"shapes": ["❦❧", "❧❦", ",'`'", "❦"], "colors": ["#d9822b", "#c4502a", "#e0a33a", "#a0522d", "#cf6f3a"],
               "count": 14, "fall": (0.08, 0.20), "sway": 2.5, "wind": 0.08, "twinkle": False},
}
_MONTH_SEASON = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
                 6: "summer", 7: "summer", 8: "summer"}
ALIASES = {"cosmos": "warp+torus"}


def layers(setting) -> list[str]:
    """settings `banner_season` -> layer names: "auto" (season by month), "off", a name, "a+b", an alias or a list."""
    if setting == "off" or setting == []:
        return []
    if setting in (None, "", "auto"):
        return [_MONTH_SEASON.get(time.localtime().tm_mon, "autumn")]
    names = setting if isinstance(setting, list) else str(setting).split("+")
    return [n for name in names for n in ALIASES.get(name.strip(), name.strip()).split("+") if n]


_SHADES: dict[tuple[str, str, int, bool], str] = {}  # quantized light -> hex, so a scene creates a bounded set of styles


def shade(bg: str, color: str, light: float, white: bool = False) -> str:
    """color lit at light 0..1 over bg; white=True burns the top quarter toward white."""
    key = (bg, color, round(max(0.0, min(1.0, light)) * 15), white)
    if key not in _SHADES:
        lq = key[2] / 15
        out = _mix(bg, color, min(1.0, lq / 0.75))
        _SHADES[key] = _mix(out, "#ffffff", max(0.0, lq - 0.75) / 0.25 * 0.7) if white else out
    return _SHADES[key]


def particles(g, px, e, s: Season) -> None:
    """Falling (or hovering, twinkling) glyphs: snow, petals, fireflies, leaves."""
    w, h, st = e["width"], e["rows"], e["state"]

    def spawn(y=None):
        color = random.choice(s["colors"]) or _mix(e["bg"], e["fg"], random.uniform(0.45, 0.9))
        return {"x0": random.uniform(0, w), "y": random.uniform(-2, 0) if y is None else y,
                "vy": random.uniform(*s["fall"]), "sway": random.uniform(0.3, 1.0) * s["sway"],
                "freq": random.uniform(0.4, 1.2), "phase": random.uniform(0, 2 * math.pi),
                "shape": random.choice(s["shapes"]), "color": color}

    if st.get("size") != (w, h):
        st["size"], st["p"] = (w, h), [spawn(random.uniform(0, h)) for _ in range(s["count"])]
    steps, t = e["dt"] / TICK, e["t"]
    for i, p in enumerate(st["p"]):
        p["y"] += p["vy"] * steps
        p["x0"] = (p["x0"] + s["wind"] * steps) % w
        if s["twinkle"] and not 0 <= p["y"] < h:
            p["vy"] = -p["vy"]
        elif p["y"] >= h:
            st["p"][i] = p = spawn()
        color = p["color"]
        if s["twinkle"]:
            glow = math.sin(t * 2.2 + p["phase"])
            if glow <= 0:
                continue
            color = _mix(e["bg"], color, 0.3 + 0.7 * glow)
        x = int(p["x0"] + p["sway"] * math.sin(t * p["freq"] + p["phase"])) % max(1, w - 1)
        g.put(x, int(p["y"]), p["shape"][int(t * 1.5 + p["phase"]) % len(p["shape"])], cells_.style(fg=color))


def warp(g, px, e) -> None:
    """Starfield flying out of e["focus"] at you, with speed trails."""
    st, PW, PH = e["state"], e["width"], 2 * e["rows"]
    tints = [e["hue"]] + e["colors"]
    vx, vy = e["focus"]
    f = PH * 0.9

    def star(z):
        return [random.uniform(-1, 1), random.uniform(-1, 1), z, random.randrange(len(tints))]

    if "stars" not in st:
        st["stars"] = [star(random.uniform(0.05, 1)) for _ in range(170)]
    for s in st["stars"]:
        s[2] -= e["dt"] * 0.32
        x, y, z, tint = s
        hx, hy = vx + x / z * f * 1.8, vy + y / z * f
        if z <= 0.03 or not (0 <= hx < PW and 0 <= hy < PH):
            s[:] = star(1.0)
            continue
        tz = min(1.0, z + 0.05)  # tail: where the star was a moment ago
        tx, ty = vx + x / tz * f * 1.8, vy + y / tz * f
        steps = int(max(abs(hx - tx), abs(hy - ty))) + 1
        near = (1 - z) ** 1.6
        for k in range(steps + 1):
            a = k / steps
            cx, cy = int(tx + (hx - tx) * a), int(ty + (hy - ty) * a)
            if 0 <= cx < PW and 0 <= cy < PH:
                px[cy][cx] = shade(e["bg"], tints[tint % len(tints)], near * (0.25 + 0.75 * a), white=a > 0.8)


def torus(g, px, e) -> None:
    """donut.c, lit and z-buffered, spinning at e["focus"] in the banner hue; needs 24 free columns."""
    if e["free"][2] < 24:
        return
    PW, PH = e["width"], 2 * e["rows"]
    vx, vy = e["focus"]
    r1, r2, k2 = 1.0, 2.0, 5.0
    k1 = min(e["free"][2] * 0.9, PH * 0.82) * k2 * 3 / (8 * (r1 + r2))
    A, B = e["t"] * 0.9, e["t"] * 0.45
    cA, sA, cB, sB = math.cos(A), math.sin(A), math.cos(B), math.sin(B)
    zbuf = [[0.0] * PW for _ in range(PH)]
    for i in range(56):
        ct, st = math.cos(i * math.tau / 56), math.sin(i * math.tau / 56)
        cxr, cyr = r2 + r1 * ct, r1 * st
        for j in range(128):
            cp, sp = math.cos(j * math.tau / 128), math.sin(j * math.tau / 128)
            x = cxr * (cB * cp + sA * sB * sp) - cyr * cA * sB
            y = cxr * (sB * cp - sA * cB * sp) + cyr * cA * cB
            ooz = 1 / (k2 + cA * cxr * sp + cyr * sA)
            sx, sy = int(vx + k1 * ooz * x), int(vy - k1 * ooz * y)
            if 0 <= sx < PW and 0 <= sy < PH and ooz > zbuf[sy][sx]:
                zbuf[sy][sx] = ooz
                lum = cp * ct * sB - cA * ct * sp - sA * st + cB * (cA * st - ct * sA * sp)
                px[sy][sx] = shade(e["bg"], e["hue"], 0.12 + 0.88 * max(0.0, lum) / 1.42, white=True)


# name -> (scene, frames per second it wants)
SCENES = {
    **{name: ((lambda g, px, e, s=s: particles(g, px, e, s)), 10) for name, s in SEASONS.items()},
    "warp": (warp, 30),
    "torus": (torus, 30),
}
