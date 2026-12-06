"""scene_ example: Vercel tui's latency ridgeline as a frame program (used by the dummy screen's /scene)."""

RATE, RIDGES = 8, 34


def h(x, y):
    v = (x * 374761393 + y * 668265263) & 0xFFFFFFFF
    v = (v ^ (v >> 13)) * 1274126177 & 0xFFFFFFFF
    return (v ^ (v >> 16)) / 4294967296


def slow(i):
    since = i / RATE + 4.5 - 1.9
    off = (since - math.floor(since / 9) * 9 - 4.5) / 0.5
    return math.exp(-off * off)


def hist(i, u):
    center = 0.36 + 0.05 * math.sin(i * 0.23) + 0.05 * (h(i, 1) - 0.5)
    off = (u - center) / (0.085 + 0.03 * h(i, 2))
    body = (0.62 + 0.3 * h(i, 3)) * math.exp(-off * off)
    tail = 0.2 * math.exp(-(u - center) * 7) if u > center else 0
    noise = 0.085 * math.sin(u * 37 + h(i, 4) * 6.3) + 0.06 * math.sin(u * 71 + h(i, 5) * 6.3)
    late = (u - 0.8) / 0.045
    return max(0, body + tail + noise * math.exp(-((u - 0.47) / 0.3) ** 2) * (0.5 + body)) + slow(i) * math.exp(-late * late)


def frame(c, t):
    c.background("#0a0d12")
    W, H = c.width, c.height
    horizon = [H] * W
    newest = int(t * RATE)
    phase = t * RATE - newest
    front, back = H - 3, H * 0.17
    for ridge in range(RIDGES + 1):
        i = newest - ridge
        depth = (ridge + phase) / RIDGES
        if depth > 1:
            break
        far = (1 - 1 / (1 + 0.6 * depth)) / (1 - 1 / 1.6)
        base = front - (front - back) * far
        size = 1 / (1 + 0.7 * depth)
        half = W * 0.485 * size
        left, right = math.ceil(W / 2 - half), math.floor(W / 2 + half)
        arrive = min(1, (ridge + phase) / 1.2)
        tall = H * 0.3 * size * arrive * arrive * (3 - 2 * arrive) * min(1, (1 - depth) * 9)
        light = 1 - 0.8 * depth ** 0.8
        grey = int(235 * light)
        hot = slow(i) > 0.12
        last = -1
        for x in range(left, right + 1):
            u = (x - left) / max(1, right - left)
            y = round(base - hist(i, u) * tall)
            color = (255 * min(1, light + .15), 180 * min(1, light + .15), 84 * min(1, light + .15)) if hot and abs(u - 0.8) < 0.1 else (grey, grey, min(255, grey + 8))
            lo, hi = (y, y) if last < 0 else (min(y, last + (1 if y > last else -1)), max(y, last + (1 if y > last else -1)))
            for d in range(lo, hi + 1):
                if 0 <= d < horizon[x]:
                    c.set(x, d, color)
            if y < horizon[x]:
                horizon[x] = y
            last = y
    hotness = slow(newest)
    c.text(1, 0, "p50", "#7d838c"); c.text(5, 0, f"{36 + int(h(int(t * 5), 11) * 6 + hotness * 9)} ms", "#ffffff", True)
    c.text(22, 0, "p99", "#ffb454" if hotness > .2 else "#7d838c"); c.text(26, 0, f"{176 + int(h(int(t * 5), 12) * 18 + hotness * 790)} ms", "#ffb454" if hotness > .2 else "#ffffff", True)
