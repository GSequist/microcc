"""scene_ example: an isometric village at night, ascii-shaded, walked with the arrow keys (dummy screen /village)."""

TW, TH = 36, 18  # an iso tile in pixels (2:1)
HOUSES = [(2, -4, 3, 2, 20), (6, -3, 2, 2, 15), (-4, 2, 3, 3, 24), (3, 3, 4, 2, 17), (-5, -5, 2, 2, 13), (9, 2, 2, 3, 21)]
TREES = [(0.5, -6), (-7, 0.5), (7, 7), (-1, 7), (10, -2), (-6, -2)]
LAMPS = [(1.5, 0.5), (5.5, 0.5), (-2.5, 0.5), (0.5, 4.5), (6.5, 4.5)]
S = {"u": 0.5, "v": 1.2, "t": 0.0, "idle": 0.0}


def h(i, j):
    return (math.sin(i * 12.9898 + j * 78.233) * 43758.5453) % 1.0


def face(c, o, a, b, shade):
    """Fill the parallelogram o + s*a + t*b (s, t in 0..1); shade(s, t, mask) -> (r, g, b) arrays for it."""
    xs_ = [o[0], o[0] + a[0], o[0] + b[0], o[0] + a[0] + b[0]]
    ys_ = [o[1], o[1] + a[1], o[1] + b[1], o[1] + a[1] + b[1]]
    x0, x1 = max(0, int(min(xs_))), min(c.width, int(max(xs_)) + 1)
    y0, y1 = max(0, int(min(ys_))), min(c.height, int(max(ys_)) + 1)
    if x1 <= x0 or y1 <= y0:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    det = a[0] * b[1] - a[1] * b[0]
    s = ((xx + 0.5 - o[0]) * b[1] - (yy + 0.5 - o[1]) * b[0]) / det
    t = ((yy + 0.5 - o[1]) * a[0] - (xx + 0.5 - o[0]) * a[1]) / det
    m = (s >= 0) & (s <= 1) & (t >= 0) & (t <= 1)
    if m.any():
        r, g, b_ = shade(s, t, yy.astype(int), xx.astype(int))
        c.px[y0:y1, x0:x1][m] = c.pack(r, g, b_)[m]


def frame(c, t):
    W, H = c.width, c.height
    dt, S["t"] = min(0.1, t - S["t"]), t
    step = 3.2 * dt
    du = dv = 0.0
    if c.held("up"):
        du, dv = du - step, dv - step
    if c.held("down"):
        du, dv = du + step, dv + step
    if c.held("left"):
        du, dv = du - step, dv + step
    if c.held("right"):
        du, dv = du + step, dv - step
    if du or dv:
        S["idle"] = t
    elif t - S["idle"] > 4:  # nobody steering: stroll around the square
        a = (t - S["idle"]) * 0.35
        du, dv = (0.5 + 2.6 * math.cos(a) - S["u"]) * 2 * dt, (1.2 + 2.6 * math.sin(a) - S["v"]) * 2 * dt
    nu, nv = S["u"] + du, S["v"] + dv
    if not any(hu - 0.3 < nu < hu + hw + 0.3 and hv - 0.3 < nv < hv + hd + 0.3 for hu, hv, hw, hd, _ in HOUSES):
        S["u"], S["v"] = nu, nv
    pu, pv = S["u"], S["v"]
    ox, oy = W / 2 - (pu - pv) * TW / 2, H * 0.58 - (pu + pv) * TH / 2  # the camera follows the walker

    def P(u, v):
        return ox + (u - v) * TW / 2, oy + (u + v) * TH / 2

    ys, xs = np.mgrid[0:H, 0:W].astype(np.float32)
    A, B = (xs - ox) / (TW / 2), (ys - oy) / (TH / 2)
    U, V = (A + B) / 2, (B - A) / 2  # the ground point under every pixel
    warm = np.zeros((H, W), np.float32)
    for k, (lu, lv) in enumerate(LAMPS):
        flick = 0.85 + 0.15 * math.sin(t * 9 + k * 2.1) * math.sin(t * 3.7 + k)
        warm += flick * 1.2 / (1 + ((U - lu) ** 2 + (V - lv) ** 2) * 2.6)
    warm += 0.9 / (1 + ((U - pu) ** 2 + (V - pv) ** 2) * 3.5)  # the walker's lantern
    moon = 0.22
    road = (np.abs(V - 0.5) < 0.9) | (np.abs(U - 0.5) < 0.9)
    cu, cv = (U * 3) % 1, (V * 3) % 1
    mortar = (np.minimum(cu, 1 - cu) < 0.09) | (np.minimum(cv, 1 - cv) < 0.09)
    stone = np.where(road, 1.0, 0.55) * np.where(mortar, 0.82, 1.0)  # subtle: fine texture turns to noise in ascii
    grass = ~road
    base_r = np.where(grass, 28, 70) * stone
    base_g = np.where(grass, 52, 72) * stone
    base_b = np.where(grass, 44, 96) * stone
    c.px[:] = c.pack(base_r * moon + warm * 230 * stone, base_g * moon + warm * 150 * stone,
                     base_b * moon + warm * 80 * stone + 10)

    things = [(hu + hw + hv + hd, "house", (hu, hv, hw, hd, hh)) for hu, hv, hw, hd, hh in HOUSES]
    things += [(tu + tv + 0.5, "tree", (tu, tv)) for tu, tv in TREES]
    things += [(lu + lv, "lamp", (lu, lv)) for lu, lv in LAMPS]
    things += [(pu + pv, "walker", (pu, pv))]
    for _, kind, d in sorted(things):  # painter's order: far first
        if kind == "house":
            hu, hv, hw, hd, hh = d
            glow = warm
            for side, (o, a) in enumerate(((P(hu, hv + hd), (P(hu + hw, hv + hd)[0] - P(hu, hv + hd)[0], P(hu + hw, hv + hd)[1] - P(hu, hv + hd)[1])),
                                           (P(hu + hw, hv + hd), (P(hu + hw, hv)[0] - P(hu + hw, hv + hd)[0], P(hu + hw, hv)[1] - P(hu + hw, hv + hd)[1])))):
                n = hw if side == 0 else hd

                def wall(s, tt, yy, xx, side=side, n=n, hu=hu, hv=hv):
                    lit = np.minimum(glow[yy, xx], 1.2)
                    tone = 0.62 if side == 0 else 1.0  # the moon lights the right-hand walls
                    r = 70 * tone + lit * 70  # quiet fill: the outline and the lit windows carry the house
                    g = 74 * tone + lit * 48
                    b = 105 * tone + lit * 24
                    ws, wt = (s * n * 2) % 1, tt
                    window = (np.abs(ws - 0.5) < 0.22) & (wt > 0.38) & (wt < 0.72)
                    on = np.vectorize(lambda i: h(i + hu * 7, hv + side) > 0.3)(np.floor(s * n * 2)) if False else \
                        (((np.floor(s * n * 2) * 7.3 + hu * 3.1 + hv * 1.7 + side) % 1.0) > 0.25)
                    flick = 0.8 + 0.2 * np.sin(t * 6 + np.floor(s * n * 2) * 1.9 + hu)
                    r = np.where(window & on, 255 * flick, np.where(window, 25, r))
                    g = np.where(window & on, 180 * flick, np.where(window, 25, g))
                    b = np.where(window & on, 80 * flick, np.where(window, 40, b))
                    door = (side == 0) & (np.abs(s - 0.5) < 0.12 / max(1, n / 3)) & (tt < 0.42)
                    r, g, b = np.where(door, 60, r), np.where(door, 38, g), np.where(door, 30, b)
                    edge = (s < 0.02) | (s > 0.98) | (tt > 0.97)
                    return np.where(edge, r * 1.6 + 30, r), np.where(edge, g * 1.6 + 30, g), np.where(edge, b * 1.6 + 30, b)
                face(c, o, a, (0, -hh), wall)
            ro = P(hu, hv)
            face(c, (ro[0], ro[1] - hh), (P(hu + hw, hv)[0] - ro[0], P(hu + hw, hv)[1] - ro[1]),
                 (P(hu, hv + hd)[0] - ro[0], P(hu, hv + hd)[1] - ro[1]),
                 lambda s, tt, yy, xx: (np.where((s < 0.05) | (s > 0.95) | (tt < 0.06) | (tt > 0.94), 175, 48),
                                        np.where((s < 0.05) | (s > 0.95) | (tt < 0.06) | (tt > 0.94), 170, 44),
                                        np.where((s < 0.05) | (s > 0.95) | (tt < 0.06) | (tt > 0.94), 200, 70)))
        elif kind == "tree":
            x, y = P(*d)
            c.rect(x - 1, y - 12, 3, 12, (90, 62, 40))
            for k in range(3):
                c.circle(x + (k - 1) * 4, y - 17 - (k % 2) * 4, 7, (40 + 25 * k, 110 + 30 * k, 60 + 15 * k))
        elif kind == "lamp":
            x, y = P(*d)
            c.rect(x, y - 22, 2, 22, (120, 120, 135))
            c.circle(x + 1, y - 24, 3.4, (255, 235, 170))
        else:
            x, y = P(*d)
            sway = math.sin(t * 8) if (du or dv) else 0
            c.rect(x - 4, y - 18, 9, 14, (200, 60, 70))  # cloak
            c.rect(x - 3 + sway * 2, y - 4, 3, 4, (60, 40, 40))
            c.rect(x + 1 - sway * 2, y - 4, 3, 4, (60, 40, 40))
            c.circle(x + 0.5, y - 22, 4, (240, 205, 175))
            c.circle(x + 8, y - 11 + sway, 2.6, (255, 230, 140))  # lantern
    for k in range(6):  # fireflies
        fx = (W * h(k, 1) + math.sin(t * 0.7 + k) * 20) % W
        fy = (H * h(k, 2) + math.cos(t * 0.9 + k * 2) * 10) % H
        if math.sin(t * 3 + k * 1.7) > 0.2:
            c.set(fx, fy, (255, 240, 140))
    c.background("#05060a")
    c.text(1, 0, "night village", "#e8d8b0", bold=True)
    c.text(16, 0, "arrows: walk  ·  esc: done", "#6a6f80")
