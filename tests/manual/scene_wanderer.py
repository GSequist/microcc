"""scene_ example: a lantern-bearer in 3D, ascii-shaded with a glyph alphabet per material (dummy screen /wanderer).

ascii mode. The figure is built from the 3D kit (cone robe, sphere head, flat-cone hat, swinging cylinder arms);
the ground is a dim glyph backdrop that warms in the lantern's reach. Arrows steer; idle, it walks a slow circle.
"""

ROBE, HAT, SKIN, LANTERN = 1, 2, 3, 4
S = {}


def setup(c):
    c.material(ROBE, ":;=zZsSN")
    c.material(HAT, "-=+oO0@")
    c.material(SKIN, ".:o")
    c.material(LANTERN, "+*%@")
    S.update(x=0.0, z=0.0, heading=0.0, t=0.0, step=0.0, steer=-9.0)


def h(i, j):
    return (math.sin(i * 12.9898 + j * 78.233) * 43758.5453) % 1.0


def frame(c, t):
    dt, S["t"] = min(0.1, t - S["t"]), t
    turn = (c.held("right") - c.held("left")) * 2.2 * dt
    go = c.held("up") - 0.6 * c.held("down")
    if turn or go:
        S["steer"] = t
    if t - S["steer"] > 3:  # idle: a slow circle
        turn, go = 0.45 * dt, 1
    S["heading"] += turn
    speed = 1.1 * go * dt
    S["x"] += math.sin(S["heading"]) * speed
    S["z"] += math.cos(S["heading"]) * speed
    S["step"] += abs(speed) * 5.5
    x, z, hd, ph = S["x"], S["z"], S["heading"], S["step"]
    c.camera((x - 3.2, 4.2, z - 6.0), (x, 1.0, z), fov=38)

    c.background("#050609")
    # the world: a dim glyph field anchored to the ground, warmer near the lantern
    lx, ly, _ = c.project((x + math.cos(hd) * 0.55, 0, z - math.sin(hd) * 0.55))
    for row in range(1, c.rows):
        for col in range(c.cols):
            wx, wy = col + int(x * 7), row + int(z * 3)
            if (wx + wy * 2) % 3 or h(wx, wy) < 0.45:
                continue
            glow = 1 / (1 + ((col * 2 - lx) ** 2 + ((row * 4 - ly) * 1.6) ** 2) / 1400)
            base = (38, 40, 62)
            col_ = tuple(int(b + glow * (w - b) * 0.85) for b, w in zip(base, (255, 176, 96)))
            c.text(col, row, "<>+=;~:"[int(h(wy, wx) * 7)], col_, under=True)

    # the figure, from the 3D kit: robe, arms, head, hat, lantern
    sh, ch = math.sin(hd), math.cos(hd)
    fwd, side = (sh, 0, ch), (ch, 0, -sh)

    def at(f, s, y):
        return (x + fwd[0] * f + side[0] * s, y, z + fwd[2] * f + side[2] * s)

    bob = abs(math.sin(ph)) * 0.05
    swing = math.sin(ph) * 0.35
    c.cylinder(at(0, 0, 0.05), at(0, 0, 1.45 + bob), 0.55, (150, 150, 168), seg=12, mat=ROBE, r2=0.2)
    c.cylinder(at(0, -0.28, 1.35 + bob), at(swing * 0.6, -0.42, 0.75 + bob), 0.09, (140, 140, 158), mat=ROBE)
    hand = at(-swing * 0.6 + 0.15, 0.45, 0.78 + bob)
    c.cylinder(at(0, 0.28, 1.35 + bob), hand, 0.09, (140, 140, 158), mat=ROBE)
    c.sphere(at(0.03, 0, 1.68 + bob), 0.2, (225, 196, 170), seg=8, mat=SKIN)
    c.cylinder(at(0, 0, 1.78 + bob), at(0, 0, 1.98 + bob), 0.72, (215, 212, 196), seg=16, mat=HAT, r2=0.06)
    lantern = (hand[0], hand[1] - 0.22 - abs(swing) * 0.05, hand[2])
    c.line(*c.project(hand)[:2], *c.project(lantern)[:2], (170, 160, 140))
    amb = c.ambient
    c.ambient = 1.0  # the lantern glows: no shading
    c.sphere(lantern, 0.13, (255, 210, 120), seg=6, mat=LANTERN)
    c.ambient = amb
    for k in range(5):  # sparks off the lantern
        a = t * 3 + k * 1.3
        sx, sy, _ = c.project((lantern[0] + math.cos(a) * 0.3, lantern[1] + 0.2 + (t * 0.7 + k * 0.2) % 0.8, lantern[2]))
        c.set(sx, sy, (255, 190, 90))
    c.text(1, 0, "wanderer", (200, 192, 170))
