"""Fences drawn on a character grid: mermaid (flowchart, state, sequence, pie), tree, logic, goban. None = does not parse."""

import itertools
import re
import textwrap
from typing import TypedDict

from rich.cells import cell_len
from rich.text import Text

from micro_cc.utils import chart_

Cells = dict[tuple[int, int], tuple[str, str]]  # (row, col) -> (char, rich style)


def cells_lines(cells: Cells, total: int, indent: int = 2) -> list[Text]:
    """A sparse canvas as Text lines from its top row down; trailing blanks trimmed."""
    if not cells:
        return []
    out = []
    for r in range(min(r for r, _ in cells), max(r for r, _ in cells) + 1):
        runs: list[list[str]] = []
        for c in range(total):
            ch, st = cells.get((r, c), (" ", ""))
            if runs and runs[-1][1] == st:
                runs[-1][0] += ch
            else:
                runs.append([ch, st])
        while runs and not runs[-1][0].strip() and not runs[-1][1]:
            runs.pop()
        line = Text(" " * indent, no_wrap=True)
        for seg, st in runs:
            line.append(seg, style=st or None)
        out.append(line)
    return out


def _put(cells: Cells, row: int, col: int, text: str, style: str = "") -> None:
    for k, ch in enumerate(text):
        cells[(row, col + k)] = (ch, style)


# --- mermaid: flowchart and state diagram -----------------------------------------------------------------------


class _Node(TypedDict):
    text: str
    shape: str  # key of _SHAPES, or "dot"


class _Edge(TypedDict):
    a: str
    b: str
    text: str
    style: str  # solid | dotted | thick | none
    ah: str     # head at a: "" | ">" | "o" | "x"
    bh: str


# top-left, horizontal, top-right, left side, right side, bottom-left, bottom-right, padding
_SHAPES = {
    "rect": ("┌", "─", "┐", "│", "│", "└", "┘", 1), "round": ("╭", "─", "╮", "│", "│", "╰", "╯", 1),
    "stadium": ("╭", "─", "╮", "(", ")", "╰", "╯", 2), "circle": ("╭", "─", "╮", "(", ")", "╰", "╯", 2),
    "sub": ("╓", "─", "╖", "║", "║", "╙", "╜", 1), "cyl": ("╔", "═", "╗", "║", "║", "╚", "╝", 1),
    "hex": ("╱", "─", "╲", "<", ">", "╲", "╱", 1), "diamond": (" ╱", "─", "╲ ", "<", ">", " ╲", "╱ ", 1),
}
_OPENERS = [("((", "))", "circle"), ("([", "])", "stadium"), ("[[", "]]", "sub"), ("[(", ")]", "cyl"), ("{{", "}}", "hex"),
            ("[/", "/]", "rect"), ("[\\", "\\]", "rect"), ("[/", "\\]", "rect"), ("[\\", "/]", "rect"),
            ("(", ")", "round"), ("[", "]", "rect"), ("{", "}", "diamond"), (">", "]", "rect")]
_LINK_MID = re.compile(r"(?P<lh><)?(?P<body>--|==|-\.)\s+(?P<t>.+?)\s+(?:-{2,}|={2,}|\.-)(?P<rh>[>xo])?(?=\s|$)")
_LINK = re.compile(r"(?P<lh><)?(?P<body>-{2,}|={2,}|-\.+-?|~{3,})(?P<rh>>|[xo](?=\s|\||$))?(?:\|(?P<t>[^|]*)\|)?")
_ID = re.compile(r"\w+")
_SKIP_FLOW = re.compile(r"(subgraph\b.*|end|direction\b.*|classDef\b.*|class\s.*|style\s.*|linkStyle\b.*|click\s.*|acc(Title|Descr)\b.*)$")
_NSEG = {1: "│", 2: "─", 3: "└", 4: "│", 5: "│", 6: "┌", 7: "├", 8: "─", 9: "┘", 10: "─", 11: "┴", 12: "┐", 13: "┤", 14: "┬", 15: "┼"}
_HEAVY = {1: "┃", 2: "━", 3: "┗", 4: "┃", 5: "┃", 6: "┏", 7: "┣", 8: "━", 9: "┛", 10: "━", 11: "┻", 12: "┓", 13: "┫", 14: "┳", 15: "╋"}


def _clean(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text).replace("#quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return text.strip().strip("`").strip()


def _node(s: str, pos: int, nodes: dict[str, _Node]) -> tuple[str, int]:
    """Parse `id`, `id[text]`, `id{text}` ... at pos into nodes; returns the position after it."""
    m = _ID.match(s, pos)
    if not m:
        raise ValueError(f"node expected at {s[pos:pos + 12]!r}")
    nid, pos = m.group(), m.end()
    cls = re.compile(r":::\w+").match(s, pos)
    pos = cls.end() if cls else pos
    text = shape = None
    for op, cl, kind in _OPENERS:
        if not s.startswith(op, pos):
            continue
        p = pos + len(op)
        if s.startswith('"', p):
            q = s.find('"', p + 1)
            if q < 0:
                raise ValueError("unclosed quote")
            text, p = s[p + 1:q], q + 1
            while s.startswith(" ", p):
                p += 1
            if not s.startswith(cl, p):
                raise ValueError("unclosed node")
            pos = p + len(cl)
        else:
            q = s.find(cl, p)
            if q < 0:
                raise ValueError("unclosed node")
            text, pos = s[p:q], q + len(cl)
        shape = kind
        break
    if nid not in nodes:
        nodes[nid] = {"text": nid, "shape": "rect"}
    if text is not None:
        nodes[nid] = {"text": _clean(text) or nid, "shape": shape}
    return nid, pos


def _flow_line(s: str, nodes: dict[str, _Node], edges: list[_Edge]) -> None:
    """One flowchart statement: `A --> B & C -- text --> D[label]`."""
    pos, prev, link, pending = 0, None, None, False
    while True:
        pos = re.compile(r"\s*").match(s, pos).end()
        if pos >= len(s):
            if pending:
                raise ValueError("a link needs a node after it")
            break
        group = []
        while True:
            nid, pos = _node(s, pos, nodes)
            group.append(nid)
            pos = re.compile(r"\s*").match(s, pos).end()
            if s.startswith("&", pos):
                pos = re.compile(r"\s*").match(s, pos + 1).end()
                continue
            break
        if prev is not None:
            edges += [{"a": a, "b": b, **link} for a in prev for b in group]
        prev, pending = group, False
        if pos >= len(s):
            break
        m = _LINK_MID.match(s, pos) or _LINK.match(s, pos)
        if not m:
            raise ValueError(f"link expected at {s[pos:pos + 12]!r}")
        body = m.group("body")
        link = {"text": _clean(m.group("t") or ""), "style": "thick" if "=" in body else "dotted" if "." in body else "none" if "~" in body else "solid",
                "ah": ">" if m.group("lh") else "", "bh": m.group("rh") or ""}
        pos, pending = m.end(), True


def _state_lines(lines: list[str], nodes: dict[str, _Node], edges: list[_Edge]) -> None:
    """A state diagram as flowchart nodes and edges: [*] becomes a start dot or an end dot."""
    in_note = False
    for s in lines:
        if in_note:
            in_note = not re.match(r"end\s+note", s, re.I)
            continue
        if re.match(r"note\b", s, re.I):
            in_note = ":" not in s
            continue
        if re.match(r"(direction\b.*|\}|--|state\s+\w+\s*\{|state\s+\".*\"\s+as\s+\w+\s*\{)$", s):
            continue
        m = re.match(r'state\s+"(.+?)"\s+as\s+(\w+)$', s)
        if m:
            nodes[m.group(2)] = {"text": m.group(1), "shape": "round"}
            continue
        m = re.match(r"state\s+(\w+)\s*<<(\w+)>>$", s)
        if m:
            nodes[m.group(1)] = {"text": "?" if m.group(2) == "choice" else "━━━", "shape": "diamond" if m.group(2) == "choice" else "dot"}
            continue
        m = re.match(r"(\[\*\]|\w+)\s*-->\s*(\[\*\]|\w+)\s*(?::\s*(.*))?$", s)
        if m:
            a, b = m.group(1), m.group(2)
            for nid in (a, b):
                if nid != "[*]":
                    nodes.setdefault(nid, {"text": nid, "shape": "round"})
            a = "__start" if a == "[*]" else a
            b = "__end" if b == "[*]" else b
            if a == "__start":
                nodes[a] = {"text": "●", "shape": "dot"}
            if b == "__end":
                nodes[b] = {"text": "◉", "shape": "dot"}
            edges.append({"a": a, "b": b, "text": _clean(m.group(3) or ""), "style": "solid", "ah": "", "bh": ">"})
            continue
        m = re.match(r"(\w+)\s*:\s*(.+)$", s)
        if m:
            n = nodes.setdefault(m.group(1), {"text": m.group(1), "shape": "round"})
            n["text"] += "\n" + _clean(m.group(2))
            continue
        m = re.match(r"state\s+(\w+)$", s)
        if m:
            nodes.setdefault(m.group(1), {"text": m.group(1), "shape": "round"})
            continue
        raise ValueError(f"state line not understood: {s[:30]!r}")


def _flow_layout(nodes: dict[str, _Node], edges: list[_Edge], vertical: bool, wrap: int, colors: tuple,
                 width: int = 100) -> tuple[Cells, int, dict[str, tuple[int, int, int, int]]] | None:
    """Layered layout: ranks by longest path, barycentre ordering, orthogonal edges routed through channels between ranks.
    Returns the canvas, its width and each node's (row, col, height, width)."""
    fg, info, _ok, _err, _warn, accent, dim = colors[:7]
    ids = list(nodes)
    if not ids or len(ids) > 60 or len(edges) > 150:
        return None
    nodes = {k: dict(v) for k, v in nodes.items()}
    blocks: dict[str, list[str]] = {}
    for nid, n in nodes.items():
        loops = [e["text"] for e in edges if e["a"] == nid == e["b"]]
        if loops and n["shape"] != "dot":  # a self-loop is not drawn as a line: the node says so, with its label
            n["text"] += " ↺" + "".join(f" {t}" for t in dict.fromkeys(filter(None, loops)))
        if n["shape"] == "dot":
            blocks[nid] = [n["text"][:1] or "●"]
            continue
        tl, h, tr, vl, vr, bl, br, pad = _SHAPES[n["shape"]]
        text = [w for para in n["text"].split("\n") for w in (textwrap.wrap(para, wrap) or [""])]
        W = max(cell_len(x) for x in text) + 2 * pad + 2 * len(tl)
        blocks[nid] = [tl + h * (W - len(tl) - len(tr)) + tr] + [vl + x.center(W - 2) + vr for x in text] + [bl + h * (W - len(bl) - len(br)) + br]
    size = {k: (len(b), cell_len(b[0])) for k, b in blocks.items()}  # (height, width)

    adj: dict[str, list[str]] = {i: [] for i in ids}
    for e in edges:
        if e["a"] != e["b"]:
            adj[e["a"]].append(e["b"])
    state: dict[str, int] = {}
    back: set[tuple[str, str]] = set()
    for root in ids:  # depth-first: an edge into a node still on the stack closes a cycle and is laid out reversed
        if root in state:
            continue
        state[root] = 1
        stack = [(root, iter(adj[root]))]
        while stack:
            node, it = stack[-1]
            for nxt in it:
                if state.get(nxt) == 1:
                    back.add((node, nxt))
                elif nxt not in state:
                    state[nxt] = 1
                    stack.append((nxt, iter(adj[nxt])))
                    break
            else:
                state[node] = 2
                stack.pop()
    lay: dict[tuple[str, str, bool], dict] = {}  # (upper, lower, laid out reversed) -> merged edge
    for e in edges:
        a, b = e["a"], e["b"]
        if a == b:
            continue
        rev = (a, b) in back
        u, v = (b, a) if rev else (a, b)
        hu, hv = (e["bh"], e["ah"]) if rev else (e["ah"], e["bh"])
        d = lay.setdefault((u, v, rev), {"text": [], "style": e["style"], "hu": "", "hv": ""})
        if e["text"] and e["text"] not in d["text"]:
            d["text"].append(e["text"])
        d["hu"], d["hv"] = d["hu"] or hu, d["hv"] or hv
    preds: dict[str, list[str]] = {i: [] for i in ids}
    succs: dict[str, list[str]] = {i: [] for i in ids}
    for u, v, _rev in lay:
        succs[u].append(v)
        preds[v].append(u)
    rank: dict[str, int] = {}
    indeg = {i: len(preds[i]) for i in ids}
    queue = [i for i in ids if indeg[i] == 0]
    for i in queue:
        rank[i] = 0
    k = 0
    while k < len(queue):
        x, k = queue[k], k + 1
        for y in succs[x]:
            rank[y] = max(rank.get(y, 0), rank[x] + 1)
            indeg[y] -= 1
            if indeg[y] == 0:
                queue.append(y)
    for i in ids:  # a source sits just above its nearest child instead of stranded at the top
        if not preds[i] and succs[i]:
            rank[i] = min(rank[y] for y in succs[i]) - 1
    layer_of = dict(rank)
    chains: dict[tuple[str, str, bool], list[str]] = {}
    dummies = 0
    for key in lay:
        u, v, _rev = key
        chain = [u]
        for r in range(rank[u] + 1, rank[v]):
            dummies += 1
            layer_of[f"~{dummies}"] = r
            chain.append(f"~{dummies}")
        chains[key] = chain + [v]
    if len(layer_of) > 400:
        return None
    R = max(layer_of.values()) + 1
    layers: list[list[str]] = [[] for _ in range(R)]
    for x in list(ids) + [f"~{k}" for k in range(1, dummies + 1)]:
        layers[layer_of[x]].append(x)
    up: dict[str, list[str]] = {x: [] for x in layer_of}
    down: dict[str, list[str]] = {x: [] for x in layer_of}
    for chain in chains.values():
        for p, q in zip(chain, chain[1:]):
            down[p].append(q)
            up[q].append(p)

    def crossings() -> int:
        pos = {x: i for layer in layers for i, x in enumerate(layer)}
        n = 0
        for r in range(R - 1):
            es = [(pos[p], pos[q]) for p in layers[r] for q in down[p]]
            n += sum(1 for (a1, b1), (a2, b2) in itertools.combinations(es, 2) if (a1 - a2) * (b1 - b2) < 0)
        return n

    best, best_n = [list(la) for la in layers], crossings()
    for it in range(8):
        downward = it % 2 == 0
        for r in (range(1, R) if downward else range(R - 2, -1, -1)):
            ref, rlayer = (up, layers[r - 1]) if downward else (down, layers[r + 1])
            at = {x: i for i, x in enumerate(rlayer)}
            cur = {x: i for i, x in enumerate(layers[r])}
            layers[r].sort(key=lambda x: sum(at[y] for y in ref[x]) / len(ref[x]) if ref[x] else cur[x])
        n = crossings()
        if n < best_n:
            best, best_n = [list(la) for la in layers], n
    layers = best

    ext = {x: (size[x][1] if vertical else size[x][0]) if x in size else 1 for x in layer_of}
    along = {x: (size[x][0] if vertical else size[x][1]) for x in size}
    gap = 3 if vertical else 1
    pos: dict[str, int] = {}
    for layer in layers:
        p = 0
        for x in layer:
            pos[x], p = p, p + ext[x] + gap
    for it in range(10):  # pull each node toward the middle of its neighbours without breaking order or spacing
        downward = it % 2 == 0
        for r in (range(1, R) if downward else range(R - 2, -1, -1)):
            ref = up if downward else down
            p = 0
            for x in layers[r]:
                want = round(sum(pos[y] + (ext[y] - 1) // 2 for y in ref[x]) / len(ref[x])) - (ext[x] - 1) // 2 if ref[x] else pos[x]
                pos[x] = max(want, p)
                p = pos[x] + ext[x] + gap
    lo = min(pos.values())
    pos = {x: p - lo for x, p in pos.items()}
    ctr = {x: pos[x] + (ext[x] - 1) // 2 for x in pos}
    thick = [max([along[x] for x in layer if x in along] or [1]) for layer in layers]

    def port(x: str, rev: bool) -> int:
        """Where an edge meets node x across the flow: the middle, or one cell over for a reversed edge so both can show."""
        return ctr[x] + (1 if rev and x in along and ext[x] >= (5 if vertical else 3) else 0)

    segs: list[list[tuple[str, str, bool]]] = [[] for _ in range(R)]
    for (u, v, rev), chain in chains.items():
        for p, q in zip(chain, chain[1:]):
            segs[layer_of[p]].append((p, q, rev))
    track_of: dict[tuple[str, str, bool], int] = {}
    ntrack = [0] * R
    for r in range(R - 1):  # a channel's cross runs get tracks; runs from one port or into one port may share
        placed: list[list[tuple[int, int, str, str, int, int]]] = []
        # a reversed edge runs beside its forward twin: outermost track when it turns right, innermost when left, so they nest instead of crossing
        run = [(-1 if rv and port(q, rv) > port(p, rv) else 1 if rv else 0, min(port(p, rv), port(q, rv)), max(port(p, rv), port(q, rv)), p, q, port(p, rv), port(q, rv), rv)
               for p, q, rv in segs[r] if port(p, rv) != port(q, rv)]
        for _prio, lo_, hi_, p, q, vp, vq, rv in sorted(run):
            for k, tr in enumerate(placed):
                if all(hi_ < l2 or lo_ > h2 or (p, vp) == (p2, vp2) or (q, vq) == (q2, vq2) for l2, h2, p2, q2, vp2, vq2 in tr):
                    tr.append((lo_, hi_, p, q, vp, vq))
                    track_of[(p, q, rv)] = k
                    break
            else:
                placed.append([(lo_, hi_, p, q, vp, vq)])
                track_of[(p, q, rv)] = len(placed) - 1
        ntrack[r] = len(placed)
    labels: dict[tuple[str, str, bool], str] = {}
    cut: dict[tuple[str, str, bool], str] = {}  # labels shortened on the picture, kept whole in the footnote
    for k, d in lay.items():
        joined = " / ".join(d["text"])
        if joined:
            labels[k] = joined if len(joined) <= 26 else joined[:25] + "…"
            if len(joined) > 26:
                cut[k] = joined
    nlab, maxlab = [0] * R, [0] * R
    for (u, v, _rev), text in labels.items():
        nlab[layer_of[u]] += 1
        maxlab[layer_of[u]] = max(maxlab[layer_of[u]], len(text))
    stub = [max(1, nlab[r]) if vertical else (maxlab[r] + 2 if nlab[r] else 1) for r in range(R)]
    u0 = [0] * R
    for r in range(R - 1):
        u0[r + 1] = u0[r] + thick[r] + stub[r] + ntrack[r] + 1
    au = {x: u0[layer_of[x]] + (thick[layer_of[x]] - along[x]) // 2 for x in along}
    ae = {x: au[x] + along[x] - 1 for x in along}

    cells: Cells = {}
    rc = (lambda u, v: (u, v)) if vertical else (lambda u, v: (v, u))  # noqa: E731
    for x, b in blocks.items():
        r0, c0 = rc(au[x], pos[x])
        for i, row in enumerate(b):
            for j, ch in enumerate(row):
                inside = 0 < i < len(b) - 1 and 1 <= j < len(row) - 1
                cells[(r0 + i, c0 + j)] = (ch, f"bold {fg}" if inside or nodes[x]["shape"] == "dot" else fg)
    nodecells = set(cells)
    stores: dict[str, dict[tuple[int, int], int]] = {"light": {}, "heavy": {}, "dot": {}}

    def walk(store: dict, pts: list[tuple[int, int]]) -> None:
        for (u1, v1), (u2, v2) in zip(pts, pts[1:]):
            n = max(abs(u2 - u1), abs(v2 - v1))
            du, dv = (u2 > u1) - (u2 < u1), (v2 > v1) - (v2 < v1)
            line = [rc(u1 + du * k, v1 + dv * k) for k in range(n + 1)]
            for (r1, c1), (r2, c2) in zip(line, line[1:]):
                bit, opp = {(1, 0): (4, 1), (-1, 0): (1, 4), (0, 1): (2, 8), (0, -1): (8, 2)}[(r2 - r1, c2 - c1)]
                store[(r1, c1)] = store.get((r1, c1), 0) | bit
                store[(r2, c2)] = store.get((r2, c2), 0) | opp

    heads: dict[tuple[int, int], str] = {}
    fwd, bwd = ("▼", "▲") if vertical else ("▶", "◀")
    for key, chain in chains.items():
        d, rev = lay[key], key[2]
        first = last = None
        for p, q in zip(chain, chain[1:]):
            r = layer_of[p]
            vp, vq = port(p, rev), port(q, rev)
            a_u = ae[p] + 1 if p in along else u0[r]
            b_u = au[q] - 1 if q in along else u0[r + 1]
            if vp == vq:
                pts = [(a_u, vp), (b_u, vq)]
            else:
                tu = u0[r] + thick[r] + stub[r] + track_of[(p, q, rev)]
                pts = [(a_u, vp), (tu, vp), (tu, vq), (b_u, vq)]
            if d["style"] != "none":
                walk(stores["heavy"] if d["style"] == "thick" else stores["dot"] if d["style"] == "dotted" else stores["light"], pts)
            first = first or (a_u, vp)
            last = (b_u, vq)
        if d["style"] != "none":
            if d["hv"]:
                heads[rc(*last)] = {">": fwd, "o": "o", "x": "x"}[d["hv"]]
            if d["hu"]:
                heads[rc(*first)] = {">": bwd, "o": "o", "x": "x"}[d["hu"]]
    for pt in set(stores["light"]) | set(stores["heavy"]) | set(stores["dot"]):
        if pt in nodecells:
            continue
        li, he, do = stores["light"].get(pt, 0), stores["heavy"].get(pt, 0), stores["dot"].get(pt, 0)
        if he and not li and not do:
            ch = _HEAVY[he]
        elif do and not li and not he and do in (1, 4, 5):
            ch = "┆"
        elif do and not li and not he and do in (2, 8, 10):
            ch = "┄"
        else:
            ch = _NSEG[li | he | do]
        cells[pt] = (ch, dim)
    for pt, ch in heads.items():
        if pt not in nodecells:
            cells[pt] = (ch, accent)
    taken = set(cells)
    unplaced: list[str] = []
    for key, text in labels.items():  # a label sits beside the first stretch of its edge, on the side the edge turns to
        chain, rev = chains[key], key[2]
        p, r = chain[0], layer_of[key[0]]
        vp, goes = port(p, rev), port(chain[1], rev) - port(p, rev)
        go_left = goes < 0 or (goes == 0 and not rev and (key[0], key[1], True) in lay)  # a straight edge beside its reversed twin takes the left
        if vertical:
            rights, lefts = (vp + 2, vp + 3), (vp - 1 - len(text), vp - 2 - len(text))
            spots = [(u0[r] + thick[r] + k, c) for k in range(stub[r] + ntrack[r]) for c in (lefts + rights if go_left else rights + lefts)]
        else:
            spots = [(vp + dv, ae[p] + c) for dv in ((1, -1) if goes > 0 else (-1, 1)) for c in (2, 3)]
        for row, col in spots:
            span = {(row, col + i) for i in range(len(text))}
            if not (span | {(row, col - 1), (row, col + len(text))}) & taken:
                _put(cells, row, col, text, info)
                taken |= span
                break
        else:  # no free spot beside the edge: say it under the picture instead of losing it
            a, b = (key[1], key[0]) if key[2] else (key[0], key[1])
            unplaced.append(f"{nodes[a]['text'].splitlines()[0]} → {nodes[b]['text'].splitlines()[0]}: {text}")
    for key, full in cut.items():
        a, b = (key[1], key[0]) if key[2] else (key[0], key[1])
        unplaced.append(f"{nodes[a]['text'].splitlines()[0]} → {nodes[b]['text'].splitlines()[0]}: {full}")
    rects = {x: (*rc(au[x], pos[x]), len(b), cell_len(b[0])) for x, b in blocks.items()}
    if unplaced:
        bottom = max(r for r, _ in cells)
        notes = [ln for note in unplaced for ln in textwrap.wrap(note, max(24, width - 4), subsequent_indent="  ")]
        for i, note in enumerate(notes):
            _put(cells, bottom + 2 + i, 0, note, dim)
    mn = min(c for _, c in cells)  # a label may have gone left of the first column: shift everything right to make room
    cells = {(r, c - mn): v for (r, c), v in cells.items()}
    return cells, max(c for _, c in cells) + 1, {x: (r, c - mn, h, w) for x, (r, c, h, w) in rects.items()}


def _flow(nodes: dict[str, _Node], edges: list[_Edge], vertical: bool, width: int, colors: tuple) -> list[Text] | None:
    """The first layout that fits: declared direction first, then the other, then with narrower labels."""
    for wrap in (22, 12):
        for vert in (vertical, not vertical):
            out = _flow_layout(nodes, edges, vert, wrap, colors, width)
            if out and out[1] + 2 <= width and len(out[0]) < 4000:
                return cells_lines(out[0], out[1])
    return None


# --- mermaid: sequence diagram and pie --------------------------------------------------------------------------

_MSG = re.compile(r"(\w+)\s*(<<-->>|<<->>|-->>|->>|-->|->|--x|-x|--\)|-\))\s*[+-]?(\w+)\s*:\s*(.*)$")
_NOTE = re.compile(r"note\s+(left of|right of|over)\s+(\w+)(?:\s*,\s*(\w+))?\s*:\s*(.*)$", re.I)
_BLOCK = re.compile(r"(loop|alt|opt|par|critical|break|rect)\b\s*(.*)$", re.I)
_ELSE = re.compile(r"(else|and|option)\b\s*(.*)$", re.I)


def _sequence(lines: list[str], width: int, colors: tuple) -> list[Text] | None:
    fg, _info, _ok, _err, _warn, accent, dim = colors[:7]
    names: dict[str, str] = {}
    items: list[tuple] = []
    title, numbered, depth, maxdepth = "", False, 0, 0
    for s in lines:
        if m := re.match(r"(?:participant|actor)\s+(\w+)(?:\s+as\s+(.+))?$", s, re.I):
            names.setdefault(m.group(1), (m.group(2) or m.group(1)).strip())
        elif s.lower() == "autonumber":
            numbered = True
        elif m := re.match(r"title\s*:?\s*(.+)$", s, re.I):
            title = m.group(1).strip()
        elif re.match(r"(activate|deactivate)\s+\w+$", s, re.I):
            continue
        elif m := _NOTE.match(s):
            for i in (m.group(2), m.group(3)):
                if i:
                    names.setdefault(i, i)
            items.append(("note", m.group(1).lower(), m.group(2), m.group(3) or m.group(2), _clean(m.group(4))))
        elif m := _BLOCK.match(s):
            depth += 1
            maxdepth = max(maxdepth, depth)
            items.append(("open", m.group(1).lower(), _clean(m.group(2)), depth))
        elif m := _ELSE.match(s):
            items.append(("else", m.group(1).lower(), _clean(m.group(2)), depth))
        elif s.lower() == "end":
            if depth == 0:
                raise ValueError("end without a block")
            items.append(("close", "", "", depth))
            depth -= 1
        elif m := _MSG.match(s):
            names.setdefault(m.group(1), m.group(1))
            names.setdefault(m.group(3), m.group(3))
            items.append(("msg", m.group(1), m.group(3), _clean(m.group(4)), m.group(2)))
        else:
            raise ValueError(f"sequence line not understood: {s[:30]!r}")
    ids = list(names)
    if not ids or len(ids) > 12 or len(items) > 300 or depth != 0:
        return None
    idx = {i: k for k, i in enumerate(ids)}
    n = len(ids)
    boxw = [cell_len(names[i]) + 4 for i in ids]
    gaps = [(boxw[k] + boxw[k + 1]) // 2 + 3 for k in range(n - 1)]
    lm, rm = max(boxw[0] // 2, 1) + 3 + 2 * maxdepth, max(boxw[-1] // 2, 1) + 3 + 2 * maxdepth
    count = 0  # autonumber
    texts = []
    for it in items:
        if it[0] == "msg":
            count += 1
            texts.append((f"{count}. " if numbered else "") + it[3])
        elif it[0] == "note":
            texts.append(it[4])
        else:
            texts.append("")
    needs = []
    for it, text in zip(items, texts):
        L = max([cell_len(x) for x in text.split("\n")] + [0])
        if it[0] == "msg":
            a, b = sorted((idx[it[1]], idx[it[2]]))
            if a == b:
                if a < n - 1:
                    gaps[a] = max(gaps[a], L + 7)
                else:
                    rm = max(rm, L + 8)
            else:
                needs.append((a, b, L + 4))
        elif it[0] == "note":
            a, b = sorted((idx[it[2]], idx[it[3]]))
            if it[1] == "over" and a != b:
                needs.append((a, b, L + 4))
            elif it[1] == "left of":
                if a == 0:
                    lm = max(lm, L + 8 + 2 * maxdepth)
                else:
                    gaps[a - 1] = max(gaps[a - 1], L + 8)
            elif it[1] == "right of":
                if a == n - 1:
                    rm = max(rm, L + 8 + 2 * maxdepth)
                else:
                    gaps[a] = max(gaps[a], L + 8)
            else:
                half = (L + 4) // 2 + 2
                lm, rm = (max(lm, half) if a == 0 else lm), (max(rm, half) if a == n - 1 else rm)
                for g in (a - 1, a):
                    if 0 <= g < n - 1:
                        gaps[g] = max(gaps[g], half + 1)
    for a, b, L in sorted(needs, key=lambda t: t[1] - t[0]):
        span = sum(gaps[a:b])
        if span < L:
            gaps[b - 1] += L - span
    xs = [lm]
    for g in gaps:
        xs.append(xs[-1] + g)
    total = xs[-1] + rm
    if total + 2 > width:
        return None
    cells: Cells = {}
    for k, i in enumerate(ids):
        w = boxw[k]
        x0 = xs[k] - w // 2
        _put(cells, 0, x0, "╭" + "─" * (w - 2) + "╮", fg)
        _put(cells, 1, x0, "│ " + names[i] + " │", f"bold {fg}")
        _put(cells, 2, x0, "╰" + "─" * (w - 2) + "╯", fg)
    y, frames, stack, note = 3, [], [], colors[4]
    left = lambda d: 1 + 2 * (d - 1)  # noqa: E731
    right = lambda d: total - 2 - 2 * (d - 1)  # noqa: E731
    for it, text in zip(items, texts):
        kind = it[0]
        if kind == "msg":
            a, b, arrow = xs[idx[it[1]]], xs[idx[it[2]]], it[4]
            dashed = arrow.startswith("--") or arrow.startswith("<<--")
            line = "┄" if dashed else "─"
            head = "✕" if arrow.endswith("x") else "▷" if arrow.endswith(")") else "▶" if arrow.endswith(">>") else line
            if a == b:
                _put(cells, y, a, "├" + line * 2 + "┐", dim)
                _put(cells, y + 1, a + 3, "│ " + text, fg)
                _put(cells, y + 2, a, "├" + ("◀" if head != line else line) + line + "┘", dim)
                y += 3
                continue
            if text:
                _put(cells, y, (a + b) // 2 - cell_len(text) // 2 + 1, text, fg)
                y += 1
            lo, hi = min(a, b), max(a, b)
            for x in range(lo + 1, hi):
                cells[(y, x)] = (line, dim)
            if a < b:
                cells[(y, a)] = ("├", dim)
                cells[(y, b - 1)] = (head if head != line else line, accent)
            else:
                cells[(y, a)] = ("┤", dim)
                cells[(y, b + 1)] = ({"▶": "◀", "▷": "◁"}.get(head, head), accent)
            y += 1
        elif kind == "note":
            lines_ = text.split("\n")
            w = max(cell_len(x) for x in lines_) + 4
            a, b = xs[idx[it[2]]], xs[idx[it[3]]]
            if it[1] == "left of":
                x0 = a - w - 2
            elif it[1] == "right of":
                x0 = a + 3
            else:
                w = max(w, b - a + 5)
                x0 = (a + b) // 2 - w // 2
            _put(cells, y, x0, "╭" + "─" * (w - 2) + "╮", note)
            for i, x in enumerate(lines_):
                _put(cells, y + 1 + i, x0, "│ " + x.ljust(w - 4) + " │", note)
            _put(cells, y + 1 + len(lines_), x0, "╰" + "─" * (w - 2) + "╯", note)
            y += len(lines_) + 2
        elif kind == "open":
            d = it[3]
            stack.append((y, d))
            label = f" {it[1]} {it[2]} ".rstrip() + " "
            _put(cells, y, left(d), "╭─" + label + "─" * max(0, right(d) - left(d) - 2 - cell_len(label)) + "╮", accent)
            y += 1
        elif kind == "else":
            d = it[3]
            label = f" {it[1]} {it[2]} ".rstrip() + " "
            _put(cells, y, left(d), "├╌" + label + "╌" * max(0, right(d) - left(d) - 2 - cell_len(label)) + "┤", accent)
            y += 1
        else:
            d = it[3]
            _put(cells, y, left(d), "╰" + "─" * (right(d) - left(d) - 1) + "╯", accent)
            top, _ = stack.pop()
            frames.append((top, y, d))
            y += 1
    for top, bot, d in frames:
        for r in range(top + 1, bot):
            cells.setdefault((r, left(d)), ("│", accent))
            cells.setdefault((r, right(d)), ("│", accent))
    for x in xs:
        for r in range(3, y):
            cells.setdefault((r, x), ("┆", dim))
    out = cells_lines(cells, total)
    return ([Text("  " + title, style=f"bold {fg}", no_wrap=True), Text("")] if title else []) + out


def _pie(lines: list[str], head: str, width: int, colors: tuple) -> list[Text] | None:
    title = re.sub(r"(?i)^pie\b\s*(showData\s*)?(title\s+)?", "", head).strip()
    labels, values = [], []
    for s in lines:
        if m := re.match(r"title\s+(.+)$", s, re.I):
            title = m.group(1).strip()
        elif m := re.match(r'"(.+?)"\s*:\s*(-?[\d.]+)$', s):
            labels.append(m.group(1))
            values.append(float(m.group(2)))
        else:
            raise ValueError(f"pie line not understood: {s[:30]!r}")
    spec = {"kind": "share", "title": title, "labels": labels, "series": [{"name": title or "share", "values": values}]}
    if not labels or chart_.validate(spec):
        return None
    palette = [colors[k] for k in (5, 1, 2, 4, 7, 8)]
    return chart_.draw(spec, min(width - 2, 100), palette, colors[9])


def mermaid(code: str, width: int, colors: tuple) -> list[Text] | None:
    """Flowchart / graph, stateDiagram, sequenceDiagram and pie; any other mermaid type shows as source."""
    src = re.sub(r"\A\s*---\n.*?\n---\s*\n", "", code.strip() + "\n", flags=re.S)
    lines = [ln.strip() for ln in src.splitlines() if ln.strip() and not ln.strip().startswith("%%")]
    if not lines or len(src) > 20000:
        return None
    head, body = lines[0], lines[1:]
    kind = head.split()[0].lower()
    if kind in ("graph", "flowchart", "statediagram", "statediagram-v2"):
        nodes: dict[str, _Node] = {}
        edges: list[_Edge] = []
        direction = (head.split() + ["TD"])[1].upper() if kind in ("graph", "flowchart") else "TD"
        for s in body:
            if kind.startswith("state") and (m := re.match(r"direction\s+(\w+)", s)):
                direction = m.group(1).upper()
        if kind.startswith("state"):
            _state_lines(body, nodes, edges)
        else:
            for s in body:
                if _SKIP_FLOW.match(s):
                    continue
                for part in re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', s):
                    if part.strip():
                        _flow_line(part.strip(), nodes, edges)
        return _flow(nodes, edges, direction in ("TD", "TB", "BT"), width, colors)
    if kind == "sequencediagram":
        return _sequence(body, width, colors)
    if kind == "pie":
        return _pie(body, head, width, colors)
    return None


# --- tree -------------------------------------------------------------------------------------------------------


def tree(code: str, width: int, colors: tuple) -> list[Text] | None:
    """An indented outline (or an already drawn tree) as ├── └── branches."""
    fg, info, _ok, _err, _warn, _accent, dim = colors[:7]
    rows: list[tuple[int, str]] = []  # (indent, text)
    for raw in code.expandtabs(4).splitlines():
        if not raw.strip():
            continue
        lead = re.match(r"[│├└─┬┼|`\s]*", raw).group()
        drawn = re.search(r"[│├└|`]", lead) is not None  # a tree that is already drawn: its text starts after the glyphs
        text = raw[len(lead):].strip() if drawn else re.sub(r"^[-*+]\s+", "", raw.strip())
        rows.append((len(lead) if drawn else len(raw) - len(raw.lstrip(" ")), text))
    if not rows or len(rows) > 500:
        return None
    depth: list[int] = []
    stack: list[int] = []
    for ind, _ in rows:
        while stack and stack[-1] >= ind:
            stack.pop()
        depth.append(len(stack))
        stack.append(ind)
    out: list[Text] = []
    flags: dict[int, bool] = {}  # is the latest node at each depth the last of its siblings
    for i, ((_, text), d) in enumerate(zip(rows, depth)):
        nxt = next((j for j in range(i + 1, len(rows)) if depth[j] <= d), None)
        flags[d] = nxt is None or depth[nxt] < d
        prefix = "".join("    " if flags[k] else "│   " for k in range(1, d)) + (("└── " if flags[d] else "├── ") if d else "")
        m = re.search(r"\s+(#|//)\s.*$", text)
        body, note = (text[:m.start()], text[m.start():]) if m else (text, "")
        line = Text("  ", no_wrap=True)
        line.append(prefix, style=dim)
        line.append(body, style=f"bold {info}" if body.endswith("/") else fg)
        if note:
            line.append(note, style=dim)
        out.append(line)
    return out


# --- logic ------------------------------------------------------------------------------------------------------

_LOGIC_TOK = re.compile(r"\s*(<->|<=>|↔|⇔|->|=>|→|⇒|&&|&|∧|\*|\|\||\||∨|\+|!|~|¬|\^|⊕|⊻|⊼|⊽|\(|\)|[A-Za-z_]\w*|[01])")
_LOGIC_OPS = {"<->": "iff", "<=>": "iff", "↔": "iff", "⇔": "iff", "iff": "iff", "->": "imp", "=>": "imp", "→": "imp", "⇒": "imp",
              "implies": "imp", "&&": "and", "&": "and", "∧": "and", "*": "and", "and": "and", "||": "or", "|": "or", "∨": "or",
              "+": "or", "or": "or", "!": "not", "~": "not", "¬": "not", "not": "not", "^": "xor", "⊕": "xor", "⊻": "xor", "xor": "xor",
              "⊼": "nand", "nand": "nand", "⊽": "nor", "nor": "nor", "xnor": "xnor"}
_LOGIC_SYM = {"iff": "↔", "imp": "→", "and": "∧", "or": "∨", "xor": "⊕", "nand": "⊼", "nor": "⊽", "xnor": "⊙"}
_LOGIC_PREC = {"iff": 1, "imp": 2, "or": 3, "nor": 3, "xor": 4, "xnor": 4, "and": 5, "nand": 5}
_LOGIC_FN = {"iff": lambda a, b: a == b, "imp": lambda a, b: (not a) or b, "and": lambda a, b: a and b, "or": lambda a, b: a or b,
             "xor": lambda a, b: a != b, "nand": lambda a, b: not (a and b), "nor": lambda a, b: not (a or b), "xnor": lambda a, b: a == b}


def _logic_parse(src: str) -> tuple:
    """An expression as nested tuples: ("var", name) | ("const", bool) | ("not", x) | (op, a, b)."""
    toks, pos = [], 0
    while pos < len(src.rstrip()):
        m = _LOGIC_TOK.match(src, pos)
        if not m:
            raise ValueError(f"unexpected {src[pos:pos + 8]!r}")
        toks.append(m.group(1))
        pos = m.end()
    i = 0

    def peek() -> str:
        return _LOGIC_OPS.get(toks[i].lower(), toks[i]) if i < len(toks) else ""

    def binary(level: int):
        nonlocal i
        if level == 6:
            return unary()
        names = {1: ("iff",), 2: ("imp",), 3: ("or", "nor"), 4: ("xor", "xnor"), 5: ("and", "nand")}[level]
        left = binary(level + 1)
        while peek() in names:
            op = peek()
            i += 1
            right = binary(level) if op == "imp" else binary(level + 1)
            left = (op, left, right)
        return left

    def unary():
        nonlocal i
        t = peek()
        if i >= len(toks):
            raise ValueError("expression ends early")
        if t == "not":
            i += 1
            return ("not", unary())
        if t == "(":
            i += 1
            e = binary(1)
            if peek() != ")":
                raise ValueError("missing )")
            i += 1
            return e
        raw = toks[i]
        if t in _LOGIC_PREC or t == ")":
            raise ValueError(f"operand expected, got {raw!r}")
        i += 1
        return ("const", raw == "1") if raw in "01" else ("var", raw)

    e = binary(1)
    if i != len(toks):
        raise ValueError("trailing tokens")
    return e


def _logic_fmt(e: tuple, parent: int = 0, side: str = "") -> str:
    if e[0] == "var":
        return e[1]
    if e[0] == "const":
        return "1" if e[1] else "0"
    if e[0] == "not":
        return "¬" + _logic_fmt(e[1], 6)
    prec = _LOGIC_PREC[e[0]]
    s = f"{_logic_fmt(e[1], prec, 'l')} {_LOGIC_SYM[e[0]]} {_logic_fmt(e[2], prec, 'r')}"
    return f"({s})" if parent and (prec < parent or (prec == parent and not (e[0] in ("and", "or", "xor", "iff") or (e[0] == "imp" and side == "r")))) else s


def _logic_eval(e: tuple, env: dict[str, bool]) -> bool:
    if e[0] == "var":
        return env[e[1]]
    if e[0] == "const":
        return e[1]
    if e[0] == "not":
        return not _logic_eval(e[1], env)
    return _LOGIC_FN[e[0]](_logic_eval(e[1], env), _logic_eval(e[2], env))


def logic(code: str, width: int, colors: tuple) -> list[Text] | None:
    """Truth table of one or more boolean expressions, with the sub-expressions of a single one as steps."""
    fg, info, ok, err, _warn, _accent, dim = colors[:7]
    srcs = [ln.strip() for ln in code.strip().splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not srcs or len(srcs) > 6 or any(len(s) > 300 for s in srcs):
        return None
    exprs = [_logic_parse(s) for s in srcs]
    names: list[str] = []

    def collect(e: tuple) -> None:
        if e[0] == "var" and e[1] not in names:
            names.append(e[1])
        for sub in e[1:]:
            if isinstance(sub, tuple):
                collect(sub)

    for e in exprs:
        collect(e)
    if not names or len(names) > 6:
        return None
    steps: list[tuple] = []
    if len(exprs) == 1:
        def walk(e: tuple) -> None:
            for sub in e[1:]:
                if isinstance(sub, tuple):
                    walk(sub)
            if e[0] not in ("var", "const") and e != exprs[0] and e not in steps:
                steps.append(e)
        walk(exprs[0])
    outs = steps + exprs
    heads = names + [_logic_fmt(e) for e in outs]
    rows = []
    for bits in itertools.product((False, True), repeat=len(names)):
        env = dict(zip(names, bits))
        rows.append(list(bits) + [_logic_eval(e, env) for e in outs])
    w = [max(len(h), 1) + 2 for h in heads]
    if 2 + sum(w) + len(w) + 1 > width and steps:
        steps, outs = [], exprs
        heads = names + [_logic_fmt(e) for e in outs]
        rows = [r[:len(names)] + r[len(r) - len(exprs):] for r in rows]
        w = [max(len(h), 1) + 2 for h in heads]
    k = len(names)
    top = "┌" + "".join("─" * w[i] + ("╥" if i == k - 1 else "┬" if i < len(w) - 1 else "┐") for i in range(len(w)))
    mid = "├" + "".join("─" * w[i] + ("╫" if i == k - 1 else "┼" if i < len(w) - 1 else "┤") for i in range(len(w)))
    bot = "└" + "".join("─" * w[i] + ("╨" if i == k - 1 else "┴" if i < len(w) - 1 else "┘") for i in range(len(w)))
    out = [Text("  " + top, style=dim, no_wrap=True)]
    head = Text("  │", style=dim, no_wrap=True)
    for i, h in enumerate(heads):
        head.append(h.center(w[i]), style=f"bold {info if i < k else fg}")
        head.append("║" if i == k - 1 else "│", style=dim)
    out += [head, Text("  " + mid, style=dim, no_wrap=True)]
    for r in rows:
        line = Text("  │", style=dim, no_wrap=True)
        for i, v in enumerate(r):
            line.append(("1" if v else "0").center(w[i]), style=f"bold {ok}" if v else dim)
            line.append("║" if i == k - 1 else "│", style=dim)
        out.append(line)
    out.append(Text("  " + bot, style=dim, no_wrap=True))
    finals = [[r[len(r) - len(exprs) + j] for r in rows] for j in range(len(exprs))]
    if len(exprs) == 1:
        n = sum(finals[0])
        verdict = ("tautology: true on every row", ok) if n == len(rows) else ("contradiction: false on every row", err) if n == 0 else (f"satisfiable: true on {n} of {len(rows)} rows", fg)
    elif len(exprs) == 2:
        diff = sum(a != b for a, b in zip(*finals))
        verdict = ("equivalent: the columns match on every row", ok) if not diff else (f"not equivalent: they differ on {diff} of {len(rows)} rows", err)
    else:
        verdict = None
    if verdict:
        out.append(Text("  " + verdict[0], style=verdict[1], no_wrap=True))
    return out


# --- goban ------------------------------------------------------------------------------------------------------

_GO_COLS = "ABCDEFGHJKLMNOPQRSTUVWXYZ"  # no I
_HOSHI = {9: {(3, 3), (3, 7), (7, 3), (7, 7), (5, 5)}, 13: {(4, 4), (4, 10), (10, 4), (10, 10), (7, 7)},
          19: set(itertools.product((4, 10, 16), repeat=2))}


def goban(code: str, width: int, colors: tuple) -> list[Text] | None:
    """A Go position from stone lists (`size 9`, `B: D4 E5`, `W: D5`, `last: E5`) or a diagram of . X O rows."""
    dim = colors[6]
    size, black, white, last, rows = 0, set(), set(), None, []
    coord = re.compile(r"([A-HJ-Za-hj-z])(\d{1,2})$")

    def point(tok: str) -> tuple[int, int]:
        m = coord.match(tok)
        if not m:
            raise ValueError(f"bad point {tok!r}")
        return _GO_COLS.index(m.group(1).upper()), int(m.group(2))

    for ln in code.strip().splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if m := re.match(r"(?i)size\s*[:=]?\s*(\d{1,2})$", s) or re.match(r"(\d{1,2})\s*[x×]\s*\1$", s):
            size = int(m.group(1))
        elif m := re.match(r"(?i)(black|white|b|w)\s*[:=]\s*(.*)$", s):
            pts = {point(t) for t in re.split(r"[\s,]+", m.group(2).strip()) if t}
            (black if m.group(1).lower() in ("black", "b") else white).update(pts)
        elif m := re.match(r"(?i)last\s*[:=]?\s*(\S+)$", s):
            last = point(m.group(1))
        elif re.fullmatch(r"[.+·\-xXoO●○BW*\s]+", s):
            rows.append(re.sub(r"\s+", "", s))
        else:
            raise ValueError(f"not understood: {s[:20]!r}")
    if rows:
        if black or white or last:
            return None
        size = len(rows)
        if any(len(r) != size for r in rows):
            return None
        for i, r in enumerate(rows):
            for j, ch in enumerate(r):
                if ch in "xX●B":
                    black.add((j, size - i))
                elif ch in "oO○W":
                    white.add((j, size - i))
    if not (size or black or white or rows):
        return None
    if not size:
        mx = max([c + 1 for c, _ in black | white] + [r for _, r in black | white] + [1])
        size = next((s for s in (9, 13, 19) if mx <= s), mx)
    if not 3 <= size <= 25 or black & white:
        return None
    if any(not (0 <= c < size and 1 <= r <= size) for c, r in black | white | ({last} if last else set())):
        return None
    wood, grid_c = "#d6ae66", "#6b4a1e"
    lab = 3
    cells: Cells = {}
    for i in range(size):
        _put(cells, 0, lab + 1 + 2 * i, _GO_COLS[i], dim)
        _put(cells, size + 1, lab + 1 + 2 * i, _GO_COLS[i], dim)
    for r in range(size):
        n = size - r
        _put(cells, r + 1, 0, str(n).rjust(2), dim)
        _put(cells, r + 1, lab + 2 * size + 1, str(n), dim)
        for c in range(2 * size + 1):
            cells[(r + 1, lab + c)] = (" ", f"on {wood}")
        for j in range(size):
            top, bottom, lft, rgt = r == 0, r == size - 1, j == 0, j == size - 1
            if top or bottom:
                ch = ("┌┬┐" if top else "└┴┘")[0 if lft else 2 if rgt else 1]
            elif lft or rgt:
                ch = "├" if lft else "┤"
            elif (j + 1, n) in _HOSHI.get(size, ()):
                ch = "╋"
            else:
                ch = "┼"
            st = f"{grid_c} on {wood}"
            if (j, n) in black:
                ch, st = ("◉" if last == (j, n) else "●"), f"bold #111111 on {wood}"
            elif (j, n) in white:
                ch, st = ("◎" if last == (j, n) else "○"), f"bold #fbf8ee on {wood}"
            cells[(r + 1, lab + 1 + 2 * j)] = (ch, st)
            if j < size - 1:
                cells[(r + 1, lab + 2 + 2 * j)] = ("─", f"{grid_c} on {wood}")
    total = lab + 2 * size + 4
    return cells_lines(cells, total, indent=2)
