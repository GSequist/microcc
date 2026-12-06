"""Banner scenes: layers drawn behind the logo, stacked by settings `banner_season` ("warp+torus", "winter", ...).

A scene is fn(g, px, e): glyphs go on the Grid g, pixels into px (two rows per cell row, '#rrggbb' or None).
e = {width, rows, t, dt, hue, colors, bg, fg, text, logo, free, times, state}: text is the banner's own text as a Grid
(a scene may move it, as hop does), logo its bounding rect, free the rect right of it, times how often to play
(None = forever), state a dict kept for this layer across frames: set state["done"] when finished. The banner lays text over glyphs over px, with a one-cell halo around text kept clear.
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


def layers(setting) -> list[tuple[str, int | None]]:
    """settings `banner_season` -> [(layer, times)]: "auto" (season by month), "off", a name, "a+b" or a list.
    "hop:3" plays a layer 3 times, "hop:always" forever; without it a layer plays its default (SCENES) count."""
    if setting == "off" or setting == []:
        return []
    season = _MONTH_SEASON.get(time.localtime().tm_mon, "autumn")
    names = [season] if setting in (None, "", "auto") else setting if isinstance(setting, list) else str(setting).split("+")
    out = []
    for raw in names:
        name, _, times = raw.strip().partition(":")
        name = season if name == "auto" else name
        if name:
            default = SCENES[name][2] if name in SCENES else None
            out.append((name, None if times == "always" else int(times) if times.isdigit() else default))
    return out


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


def hop(g, px, e) -> None:
    """The logo's own m hops: crouch, stretch, leap into the empty rows above it, land, rest; sparkles at the top."""
    text, st, t, dt = e["text"], e["state"], e["t"], e["dt"]
    if "m" not in st:  # find the m: the big rows starting with "88", up to the first column blank in all of them
        rows = [r for r in range(text.height) if text.row_text(r).startswith("88")]
        cut = next((c for c in range(2, text.width) if rows and all(text.ch[r][c] == " " for r in rows)), 0)
        room = 0
        while rows and rows[0] - room - 1 >= 0 and not text.row_text(rows[0] - room - 1)[:cut].strip():
            room += 1
        st.update(m=(rows[0], len(rows), cut, min(3, room)) if rows and cut else None, sparks=[], peak=-1)
    if not st["m"]:
        st["done"] = True  # a banner without the logo: nothing to hop
        return
    top, h, w, room = st["m"]
    block = [(text.ch[top + i][:w], text.st[top + i][:w]) for i in range(h)]
    period = 3.2
    n, p = int(t / period), t % period
    if e["times"] is not None and n >= e["times"]:  # played out: the m rests where it belongs
        p = 0.0
        st["done"] = not st["sparks"]
    order, lift = list(range(h)), 0
    if 1.6 <= p < 1.75 or 2.62 <= p < 2.77:  # crouch before take-off, squash on landing: the middle row folds away
        order = [i for i in range(h) if i != h // 2]
    elif 1.75 <= p < 1.85:  # take-off stretch: the shoulders pull up a row
        order = [0] + list(range(h))
    elif 1.85 <= p < 2.62:  # airborne on a parabola into the free rows above
        q = (p - 1.85) / 0.77
        lift = round(room * 4 * q * (1 - q))
        if lift == room and st["peak"] != n:
            st["peak"] = n
            st["sparks"] += [[w / 2, top - room - 0.5, math.cos(a) * 9, math.sin(a) * 2.5, 0.0]
                             for a in (i * math.tau / 7 for i in range(7))]
    for i in range(h):
        text.ch[top + i][:w], text.st[top + i][:w] = [" "] * w, [0] * w
    bottom = top + h - 1 - lift
    for k, src in enumerate(order):
        y = bottom - (len(order) - 1 - k)
        if y >= 0:
            text.ch[y][:w], text.st[y][:w] = list(block[src][0]), list(block[src][1])

    alive = []
    for sp in st["sparks"]:
        sp[4] += dt
        if sp[4] < 0.9:
            sp[0], sp[1] = sp[0] + sp[2] * dt, sp[1] + sp[3] * dt
            fade = 1 - sp[4] / 0.9
            g.put(int(sp[0]), int(sp[1]), "✦" if fade > 0.5 else "·",
                  cells_.style(fg=_mix(e["bg"], random.choice([e["hue"]] + e["colors"]), fade)))
            alive.append(sp)
    st["sparks"] = alive


# name -> (scene, frames per second it wants, times it plays by default: None = forever)
SCENES = {
    **{name: ((lambda g, px, e, s=s: particles(g, px, e, s)), 10, None) for name, s in SEASONS.items()},
    "hop": (hop, 20, 2),
}
