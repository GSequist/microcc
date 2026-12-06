"""scene_ example: a minimal night village — a quiet glyph world, the walker and the creatures carry the light.

braille mode, interactive (the dummy screen's /village). Arrows walk; idle, the walker strolls on its own.
"""

TW, TH = 24, 12  # an iso tile in pixels (2:1)
HOUSES = [(2, -4, 3, 2, 22), (6, -3, 2, 2, 16), (-4, 2, 3, 3, 26), (3, 3, 4, 2, 18), (-5, -5, 2, 2, 14), (9, 2, 2, 3, 22)]
LAMPS = [(1.5, 0.5), (5.5, 0.5), (-2.5, 0.5), (0.5, 4.5), (6.5, 4.5)]
DIM, LINE, WARM = (34, 38, 54), (88, 96, 128), (255, 180, 84)
S = {}


def setup(c):
    S.update(u=0.5, v=1.2, t=0.0, idle=0.0, cat=0.0, walk=0.0)


def h(i, j):
    return (math.sin(i * 12.9898 + j * 78.233) * 43758.5453) % 1.0


def frame(c, t):
    W, H = c.width, c.height
    dt, S["t"] = min(0.1, t - S["t"]), t
    du = dv = 0.0
    step = 3.0 * dt
    for key, (a, b) in (("up", (-1, -1)), ("down", (1, 1)), ("left", (-1, 1)), ("right", (1, -1))):
        if c.held(key):
            du, dv = du + a * step, dv + b * step
    if du or dv:
        S["idle"] = t
    elif t - S["idle"] > 4:  # nobody steering: stroll around the square
        a = (t - S["idle"]) * 0.35
        du, dv = (0.5 + 2.6 * math.cos(a) - S["u"]) * 2 * dt, (1.2 + 2.6 * math.sin(a) - S["v"]) * 2 * dt
    nu, nv = S["u"] + du, S["v"] + dv
    if not any(hu - 0.3 < nu < hu + hw + 0.3 and hv - 0.3 < nv < hv + hd + 0.3 for hu, hv, hw, hd, _ in HOUSES):
        S["u"], S["v"] = nu, nv
    moving = abs(du) + abs(dv) > 1e-4
    S["walk"] += dt * (9 if moving else 0)
    pu, pv = S["u"], S["v"]
    ox, oy = W / 2 - (pu - pv) * TW / 2, H * 0.6 - (pu + pv) * TH / 2  # the camera follows the walker

    def P(u, v):
        return ox + (u - v) * TW / 2, oy + (u + v) * TH / 2

    c.background("#06070b")
    # 1. the world: a sparse, dim glyph grid anchored to the ground, so it slides as you walk
    sx, sy = int(ox / 2) % 3, int(oy / 4) % 2
    for row in range(sy, c.rows, 2):
        for col in range(sx, c.cols, 3):
            wc, wr = col - int(ox / 2), row - int(oy / 4)
            g = ".'+:~"[int(h(wc // 3, wr // 2) * 5)]
            near = 1 / (1 + ((col * 2 - W / 2) ** 2 + ((row * 4 - H * 0.6) * 2) ** 2) / 900)  # the lantern's reach
            c.text(col, row, g, tuple(int(d + near * (w - d) * 0.5) for d, w in zip(DIM, WARM)), under=True)

    # 2. scenery: thin lines and single glyphs — houses, lamps
    for hu, hv, hw, hd, hh in sorted(HOUSES, key=lambda x: x[0] + x[1]):
        a, b, cc, d = P(hu, hv), P(hu + hw, hv), P(hu + hw, hv + hd), P(hu, hv + hd)
        for (x0, y0), (x1, y1) in ((d, cc), (cc, b)):  # the two front walls' ground lines
            c.line(x0, y0, x1, y1, LINE)
        for x, y in (d, cc, b):  # front corners
            c.line(x, y, x, y - hh, LINE)
        for (x0, y0), (x1, y1) in ((a, b), (b, cc), (cc, d), (d, a)):  # the roof
            c.line(x0, y0 - hh, x1, y1 - hh, LINE)
        for k in range(hw):  # one warm window per tile of the long wall, a few dark
            if h(hu * 3 + k, hv) > 0.3:
                wx, wy = P(hu + k + 0.5, hv + hd)
                lit = 0.75 + 0.25 * math.sin(t * 5 + k + hu)
                c.text(int(wx / 2), int((wy - hh * 0.55) / 4), "▪", tuple(int(w * lit) for w in WARM))
    for k, (lu, lv) in enumerate(LAMPS):
        x, y = P(lu, lv)
        c.line(x, y, x, y - 16, LINE)
        c.text(int(x / 2), int((y - 17) / 4), "*", (255, 226, 160), bold=True)

    # 3. the bang: the walker, the cat, the fireflies — the only bright, dense things on screen
    x, y = P(pu, pv)
    swing = math.sin(S["walk"]) * 2 if moving else 0
    c.circle(x, y - 15, 2.6, (255, 222, 196))  # head
    for k in range(9):  # cloak, widening to the hem
        c.line(x - 1 - k * 0.35, y - 12 + k, x + 1 + k * 0.35, y - 12 + k, (232, 70, 80))
    c.line(x - 1, y - 3, x - 1 - swing, y, (250, 200, 190))  # legs
    c.line(x + 1, y - 3, x + 1 + swing, y, (250, 200, 190))
    lx, ly = x + 6, y - 8 + swing * 0.3
    c.circle(lx, ly, 1.6, (255, 236, 150))  # lantern
    for k in range(6):  # sparks circling it
        a = t * 2.2 + k * math.tau / 6
        c.set(lx + math.cos(a) * 5, ly + math.sin(a) * 3, (255, 200, 110))
    cat = (t * 0.25) % 1  # a cat trotting round the square
    cu, cv = 0.5 + 3.5 * math.cos(cat * math.tau), 1.2 + 3.5 * math.sin(cat * math.tau)
    cx, cy = P(cu, cv)
    hop = abs(math.sin(t * 10)) * 1.5
    c.rect(cx - 3, cy - 4 - hop, 6, 2, (240, 240, 250))
    c.circle(cx + 3, cy - 5 - hop, 1.5, (240, 240, 250))
    c.line(cx - 3, cy - 4 - hop, cx - 6, cy - 8 - hop + math.sin(t * 6), (240, 240, 250))
    for k in range(7):  # fireflies drifting and blinking
        fx = (W * h(k, 1) + math.sin(t * 0.6 + k) * 30) % W
        fy = (H * h(k, 2) + math.cos(t * 0.8 + k * 2) * 12) % H
        if math.sin(t * 2.5 + k * 1.7) > 0:
            c.set(fx, fy, (190, 255, 140))
    c.text(1, 0, "night village", (200, 190, 160))
