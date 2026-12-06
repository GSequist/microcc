"""scene_ example: a live service map — requests flow as light, arrows pick a service, space sends a traffic spike.

braille mode, interactive (the dummy screen's /services). Idle, the selection tours the services on its own.
"""

# name, column, row (as fractions of the stage), base requests/s
NODES = [("browser", 0.07, 0.5, 900), ("cdn", 0.22, 0.22, 600), ("gateway", 0.24, 0.62, 880),
         ("auth", 0.45, 0.2, 300), ("orders", 0.47, 0.55, 520), ("search", 0.46, 0.86, 340),
         ("postgres", 0.7, 0.42, 610), ("redis", 0.7, 0.74, 980), ("queue", 0.68, 0.12, 120)]
EDGES = [(0, 1), (0, 2), (2, 3), (2, 4), (2, 5), (4, 6), (4, 7), (5, 7), (4, 8), (3, 6)]
DIM, LINE, LIT, HOT, TEXT = (30, 34, 48), (70, 78, 104), (120, 200, 255), (255, 120, 90), (205, 210, 225)
S = {}


def setup(c):
    S.update(sel=4, last_key=-9.0, spike=-99.0, packets=[], t=0.0, tour=0.0)
    for k in range(60):
        S["packets"].append([random.randrange(len(EDGES)), random.random(), random.uniform(0.25, 0.6)])


def neighbours(i):
    return [b if a == i else a for a, b in EDGES if i in (a, b)]


def frame(c, t):
    dt, S["t"] = min(0.1, t - S["t"]), t
    W, H, stage_w = c.width, c.height, c.width * 0.74  # the right quarter is the detail panel
    pos = [(x * stage_w + 6, 6 + y * (H - 14)) for _, x, y, _ in NODES]
    for key in c.pressed:  # arrows hop to the nearest service that way
        if key == "space":
            S["spike"] = t
        dirs = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}
        if key in dirs:
            S["last_key"] = t
            dx, dy = dirs[key]
            x0, y0 = pos[S["sel"]]
            best = min((i for i in range(len(NODES)) if i != S["sel"] and ((pos[i][0] - x0) * dx + (pos[i][1] - y0) * dy) > 4),
                       key=lambda i: math.hypot(pos[i][0] - x0, pos[i][1] - y0) + 3 * abs((pos[i][0] - x0) * dy + (pos[i][1] - y0) * dx),
                       default=S["sel"])
            S["sel"] = best
    if t - S["last_key"] > 6 and t - S["tour"] > 2.5:  # nobody steering: tour the services
        S["sel"], S["tour"] = (S["sel"] + 1) % len(NODES), t
    sel, spike = S["sel"], max(0.0, 1 - (t - S["spike"]) / 4)
    near = set(neighbours(sel)) | {sel}

    c.background("#07080c")
    for row in range(1, c.rows, 2):  # the quiet backdrop: a faint dot lattice
        for col in range(0, int(stage_w / 2), 4):
            c.text(col, row, "·", DIM, under=True)
    for e, (a, b) in enumerate(EDGES):  # connections: thin lines, brighter when they touch the selection
        (x0, y0), (x1, y1) = pos[a], pos[b]
        c.line(x0, y0, x1, y1, LIT if (a == sel or b == sel) else LINE)
    for p in S["packets"]:  # requests: the light that moves, faster and hotter during a spike
        e, f, speed = p
        p[1] = (f + dt * speed * (1 + 2.5 * spike)) % 1.0
        if p[1] < f:
            p[0] = random.randrange(len(EDGES))
        a, b = EDGES[p[0]]
        (x0, y0), (x1, y1) = pos[a], pos[b]
        x, y = x0 + (x1 - x0) * p[1], y0 + (y1 - y0) * p[1]
        hot = spike > 0 and random.random() < spike * 0.6
        color = HOT if hot else ((255, 255, 255) if (a in near and b in near) else LIT)
        c.set(x, y, color)
        c.set(x + 1, y, color)
    for i, (name, _, _, base) in enumerate(NODES):  # services: a small ring and a name
        x, y = pos[i]
        ring = 5 + (1.2 * math.sin(t * 6) if i == sel else 0)
        color = (255, 255, 255) if i == sel else (LIT if i in near else LINE)
        for k in range(24):
            a = k * math.tau / 24
            c.set(x + math.cos(a) * ring, y + math.sin(a) * ring * 0.55, color)
        c.text(int(x / 2) + 4, int(y / 4), name, color if i in near else TEXT, bold=i == sel)

    # the panel: live numbers for the selection
    name, _, _, base = NODES[sel]
    load = 1 + 2.5 * spike
    rps = base * load * (0.95 + 0.1 * math.sin(t * 1.3 + sel))
    p95 = (28 + sel * 9) * (1 + 3 * spike ** 2) * (0.9 + 0.2 * math.sin(t * 2 + sel))
    err = 0.1 + 4.5 * spike ** 3
    x0 = int(stage_w / 2) + 2
    c.text(x0, 1, name, (255, 255, 255), bold=True)
    for k, (label, value, warn) in enumerate((("req/s", f"{rps:,.0f}", False), ("p95", f"{p95:.0f} ms", p95 > 120),
                                             ("errors", f"{err:.1f}%", err > 1), ("talks to", ", ".join(NODES[j][0] for j in neighbours(sel)), False))):
        c.text(x0, 3 + k * 2, label, (110, 116, 140))
        c.text(x0 + 9, 3 + k * 2, value, HOT if warn else TEXT, bold=warn)
    hist = [(28 + sel * 9) * (1 + 3 * max(0.0, 1 - (t - k * 0.25 - S["spike"]) / 4) ** 2) for k in range(24)]
    top = max(max(hist), 250)  # a fixed floor: normal latency sits low, a spike towers
    for k, v in enumerate(reversed(hist)):  # a tiny p95 sparkline under the numbers
        c.text(x0 + k, 12, "▁▂▃▄▅▆▇█"[min(7, int(v / top * 7.99))], HOT if v > 120 else LIT)
    c.text(x0, c.rows - 2, "arrows: pick  space: spike", (90, 96, 120))
