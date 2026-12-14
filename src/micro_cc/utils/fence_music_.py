"""ABC music notation engraved as vector shapes on a braille canvas (2 x 4 dots a cell): staff, clef, beamed notes, slurs."""

import math
import re
from typing import TypedDict

import numpy as np
from rich.text import Text

from micro_cc.utils import svg_

_ABC = re.compile(r"""
 "(?P<chord>[^"]*)"
|!(?P<deco>[^!]*)!
|\{(?P<grace>[^}]*)\}
|\((?P<tp>[2-9])(?::\d+)?(?::\d+)?
|(?P<bar>\|\]|\[\||\|\||\|:|:\||::|\|)
|\[(?P<cn>[^\]\[]*)\](?P<cl>\d*/*\d*)(?P<ct>-)?
|(?P<n>(?:\^\^|\^|__|_|=)?[A-Ga-gzZx][',]*)(?P<l>\d*/*\d*)(?P<t>-)?
|(?P<brk>[<>])
|(?P<open>\()
|(?P<close>\))
|(?P<skip>.)""", re.X)
_NOTE = re.compile(r"(\^\^|\^|__|_|=)?([A-Ga-gzZx])([',]*)")
_FIFTHS = {"C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7, "F": -1, "Bb": -2, "Eb": -3, "Ab": -4,
           "Db": -5, "Gb": -6, "Cb": -7}
_MODE = {"": 0, "maj": 0, "ion": 0, "mix": -1, "dor": -2, "m": -3, "min": -3, "aeo": -3, "phr": -4, "lyd": 1, "loc": -5}
_SHARP_STEPS, _FLAT_STEPS = (38, 35, 39, 36, 33, 37, 34), (34, 37, 33, 36, 32, 35, 31)  # F C G D A E B / B E A D G C F in the treble clef
_ACC = {"^": "s", "^^": "ss", "_": "f", "__": "ff", "=": "n", "": ""}
_CLEF = ("M 0.8,7.2 C 0.8,8.1 1.9,8.2 1.9,7.4 C 1.9,6.8 1.4,6.6 1.4,5.9 L 1.9,1.5 C 2.0,0.6 1.9,0.1 1.55,0.1 "
         "C 1.1,0.1 0.55,1.2 0.8,2.3 C 1.0,3.3 2.6,3.8 2.6,4.9 C 2.6,6.0 1.4,6.2 0.9,5.6 C 0.4,5.1 0.6,4.2 1.3,4.0 C 1.9,3.8 2.2,4.3 1.95,4.7")
_DIGITS = {  # strokes in a 6 x 8 box
    "0": '<ellipse cx="3" cy="4" rx="2.3" ry="3.5"/>', "1": '<path d="M1.3,1.8 L3.3,0.3 L3.3,7.7 M1.4,7.7 L5.2,7.7"/>',
    "2": '<path d="M0.8,2.2 C0.8,0.2 5.2,0 5.2,2.4 C5.2,4.2 1.2,5.8 0.8,7.6 L5.4,7.6"/>',
    "3": '<path d="M0.9,1.2 C2,-0.2 5,0 5,2.1 C5,3.5 3.6,3.9 2.6,3.9 C3.8,3.9 5.3,4.5 5.3,6 C5.3,8.2 1.5,8.4 0.6,6.8"/>',
    "4": '<path d="M4.3,7.8 L4.3,0 L0.4,5.4 L5.5,5.4"/>',
    "5": '<path d="M4.9,0.3 L1.5,0.3 L1.1,3.6 C3.9,2.6 5.5,4 5.3,5.6 C5.1,8 1.5,8.2 0.6,6.6"/>',
    "6": '<path d="M4.5,0.7 C2.1,0.4 0.7,3 0.7,5.4 C0.7,8.2 5.1,8.2 5.1,5.6 C5.1,3.2 1.7,3.2 0.8,5"/>',
    "7": '<path d="M0.7,0.5 L5.3,0.5 L2.3,7.9"/>',
    "8": '<ellipse cx="3" cy="2.1" rx="1.9" ry="1.7"/><ellipse cx="3" cy="5.9" rx="2.3" ry="2.1"/>',
    "9": '<path d="M1.5,7.3 C3.9,7.6 5.3,5 5.3,2.6 C5.3,-0.2 0.9,-0.2 0.9,2.4 C0.9,4.8 4.3,4.8 5.2,3"/>',
    "C": '<path d="M5.2,1.4 C1.2,-0.8 0,3 0.3,4.2 C0.6,6.6 3.6,8.9 5.3,6.4"/>',
}


class _Ev(TypedDict):
    kind: str          # "note" | "rest" | "bar"
    steps: list[int]   # diatonic steps, C4 = 28, one per chord note
    accs: list[str]    # "" | s ss f ff n
    dur: float         # in whole notes
    chord: str         # chord symbol above
    bar: str           # "|", "||", "|]", "|:", ":|" or "::"; for a rest its letter z, Z or x
    lyric: list[str]   # one syllable per verse
    tie: bool          # tied to the next note
    i: int             # index in its music line


class _At(TypedDict):
    x: float    # left edge in dots
    w: float    # dots the event takes
    cx: float   # notehead / rest centre
    up: bool    # stem direction
    tip: float  # far end of the stem


class _Line(TypedDict):
    evs: list[_Ev]
    lyrics: list[str]
    key: int                       # sharps (+) or flats (-)
    meter: str
    slurs: list[tuple[int, int]]   # event indexes of a slur's first and last note
    tuplets: list[tuple[int, int, int]]  # first event, last event, the number


def _abc_len(s: str) -> float:
    m = re.fullmatch(r"(\d*)(/*)(\d*)", s)
    num = min(int(m.group(1)), 64) if m.group(1) else 1
    den = min(int(m.group(3)), 64) if m.group(3) else 2 ** min(len(m.group(2)), 6) if m.group(2) else 1
    return num / max(1, den)


def _abc_pitch(acc: str, letter: str, ticks: str) -> tuple[int, str]:
    octave = (5 if letter.islower() else 4) + min(ticks.count("'"), 3) - min(ticks.count(","), 3)
    return 7 * octave + "CDEFGAB".index(letter.upper()), _ACC[acc or ""]


def parse(code: str) -> tuple[list[str], list[_Line]] | None:
    """(header lines [title, composer...], music lines) of an ABC tune, or None when it holds no notes."""
    meter, unit, fifths, head = "4/4", 0.0, 0, []
    tune: list[_Line] = []
    for raw in code.strip().splitlines():
        s = raw.strip()
        if not s or s.startswith("%"):
            continue
        f = re.match(r"^([A-Za-z]):\s*(.*)$", s)
        if f:
            k, v = f.group(1), f.group(2)
            if k == "M":
                meter = {"C": "4/4", "C|": "2/2"}.get(v.strip(), v.strip())
            elif k == "L" and re.fullmatch(r"\d+/\d+", v.strip()):
                unit = int(v.split("/")[0]) / max(1, int(v.split("/")[1]))
            elif k == "K":
                m = re.match(r"([A-G][#b]?)\s*([A-Za-z]*)", v.strip())
                if m and m.group(1) in _FIFTHS:
                    mode = re.sub(r"[^a-z]", "", m.group(2).lower()[:3])
                    fifths = max(-7, min(7, _FIFTHS[m.group(1)] + _MODE.get(mode, 0)))
                else:
                    fifths = 0
            elif k == "T" and not head:
                head.append(v)
            elif k == "C":
                head.append(v)
            elif k == "w" and tune:
                tune[-1]["lyrics"].append(v)
            continue
        mm = re.fullmatch(r"(\d+)/(\d+)", meter)
        u = unit or (1 / 16 if mm and int(mm.group(1)) / max(1, int(mm.group(2))) < 0.75 else 1 / 8)
        evs: list[_Ev] = []
        slurs: list[tuple[int, int]] = []
        tuplets: list[tuple[int, int, int]] = []
        open_slurs: list[int] = []
        pend, chord, tp = 1.0, "", None  # tp: [first event, notes left, number]

        def add(kind, steps, accs, dur, bar="", tie=False):
            nonlocal pend, chord, tp
            evs.append(_Ev(kind=kind, steps=steps, accs=accs, dur=dur, chord=chord, bar=bar, lyric=[], tie=tie, i=len(evs)))
            pend, chord = 1.0, ""
            if tp and kind != "bar":
                tp[1] -= 1
                if tp[1] == 0:
                    tuplets.append((tp[0], len(evs) - 1, tp[2]))
                    tp = None

        for m in _ABC.finditer(s):
            if m.group("chord") is not None:
                chord = m.group("chord")
            elif m.group("tp"):
                tp = [len(evs), int(m.group("tp")), int(m.group("tp"))]
            elif m.group("bar"):
                add("bar", [], [], 0, bar=m.group("bar"))
            elif m.group("cn") is not None:
                notes = [n for n in _NOTE.findall(m.group("cn")) if n[1] not in "zZx"]
                if notes:
                    ps = [_abc_pitch(*n) for n in notes]
                    add("note", [p[0] for p in ps], [p[1] for p in ps], u * _abc_len(m.group("cl")) * pend, tie=bool(m.group("ct")))
            elif m.group("n"):
                n = _NOTE.fullmatch(m.group("n"))
                dur = u * _abc_len(m.group("l")) * pend
                if n.group(2) in "zZx":
                    add("rest", [], [], dur * (4 if n.group(2) == "Z" else 1), bar=n.group(2))
                else:
                    p = _abc_pitch(*n.groups())
                    add("note", [p[0]], [p[1]], dur, tie=bool(m.group("t")))
            elif m.group("brk") and evs and evs[-1]["kind"] != "bar":
                evs[-1]["dur"] *= 1.5 if m.group("brk") == ">" else 0.5
                pend = 0.5 if m.group("brk") == ">" else 1.5
            elif m.group("open"):
                open_slurs.append(len(evs))
            elif m.group("close") and open_slurs:
                a = open_slurs.pop()
                b = len(evs) - 1
                first = next((k for k in range(a, len(evs)) if evs[k]["kind"] == "note"), None)
                last = next((k for k in range(b, -1, -1) if evs[k]["kind"] == "note"), None)
                if first is not None and last is not None and first < last:
                    slurs.append((first, last))
        if any(e["kind"] != "bar" for e in evs):
            tune.append(_Line(evs=evs, lyrics=[], key=fifths, meter=meter, slurs=slurs, tuplets=tuplets))
    if not tune or sum(len(t["evs"]) for t in tune) > 2000:
        return None
    return head, tune


def _syllables(line: str) -> list[str]:
    """Lyric syllables of a w: line in order; "" for a note that is held (_) or skipped (*)."""
    out: list[str] = []
    for tok in line.split():
        if tok in ("_", "*"):
            out.append("")
        elif tok != "|":
            out += [p for p in re.split(r"(?<=-)", tok.replace("~", " ")) if p]
    return out


def _digits(text: str, x: float, y: float, S: float, ink: list[str], h: float = 2.0) -> float:
    """Draw the characters of text (0-9, C) as strokes, h staff spaces tall with the top at y; returns the width used."""
    k = S * h / 8
    for ch in text:
        body = _DIGITS.get(ch, "")
        ink.append(f'<g transform="translate({x:.2f},{y:.2f}) scale({k:.3f})" fill="none" stroke="#000" stroke-width="{1.5 / k:.2f}">{body}</g>')
        x += 6.4 * k
    return len(text) * 6.4 * k


def _accidental(kind: str, x: float, y: float, S: float, ink: list[str]) -> None:
    """An accidental centred at (x, y)."""
    sw = max(1.0, S * 0.17)
    g = f'<g transform="translate({x:.2f},{y:.2f}) scale({S})" fill="none" stroke="#000" stroke-width="{sw / S:.3f}">'
    if kind == "s":
        g += '<path d="M-0.22,-1.25 L-0.22,1.0 M0.22,-1.0 L0.22,1.25"/><path d="M-0.5,-0.02 L0.5,-0.42 M-0.5,0.58 L0.5,0.18" stroke-width="{:.3f}"/>'.format(sw * 1.8 / S)
    elif kind == "f":
        g += '<path d="M-0.2,-1.6 L-0.2,0.6 M-0.2,0.6 C0.65,0.2 0.7,-0.65 -0.2,-0.35"/>'
    elif kind == "n":
        g += '<path d="M-0.25,-1.3 L-0.25,0.55 M0.25,-0.55 L0.25,1.3"/><path d="M-0.25,-0.4 L0.25,-0.6 M-0.25,0.6 L0.25,0.4" stroke-width="{:.3f}"/>'.format(sw * 1.5 / S)
    elif kind == "ss":
        g += f'<path d="M-0.4,-0.4 L0.4,0.4 M0.4,-0.4 L-0.4,0.4" stroke-width="{sw * 1.7 / S:.3f}"/>'
    else:  # ff: two flats
        g += '<path d="M-0.55,-1.6 L-0.55,0.6 M-0.55,0.6 C0.2,0.2 0.25,-0.65 -0.55,-0.35 M0.15,-1.6 L0.15,0.6 M0.15,0.6 C0.9,0.2 0.95,-0.65 0.15,-0.35"/>'
    ink.append(g + "</g>")


def _dots(alpha: np.ndarray, thr: int = 105) -> np.ndarray:
    """Braille bit mask per cell of an alpha image (H a multiple of 4, W of 2)."""
    m = alpha >= thr
    out = np.zeros((m.shape[0] // 4, m.shape[1] // 2), dtype=np.int32)
    for dy, dx, w in ((0, 0, 1), (1, 0, 2), (2, 0, 4), (0, 1, 8), (1, 1, 16), (2, 1, 32), (3, 0, 64), (3, 1, 128)):
        out += m[dy::4, dx::2] * w
    return out


def _width(e: _Ev, S: float) -> float:
    """Dots an event takes."""
    if e["kind"] == "bar":
        return 1.7 * S
    accw = 1.25 * S * max((len(a) for a in e["accs"]), default=0) if any(e["accs"]) else 0
    quarters = max(e["dur"], 1 / 64) * 4
    w = max(1.9 * S, 2.5 * S * quarters ** 0.55) + accw
    lyr = max((len(s) for s in e["lyric"]), default=0)
    return min(w if not lyr else max(w, accw + 2 * (lyr + 1) + 2), 14 * S)


def engrave(head: list[str], tune: list[_Line], width: int, colors: tuple) -> tuple[list[Text], list[dict]] | None:
    """The tune as Text lines (braille notation, text lyrics and chord symbols) and, per system, what was drawn."""
    fg, info, _ok, _err, _warn, accent, dim = colors[:7]
    S = 6 if width >= 80 else 5 if width >= 56 else 4
    for line in tune:
        notes = [e for e in line["evs"] if e["kind"] == "note"]
        for v, text in enumerate(line["lyrics"][:3]):  # one verse per w: line, one syllable a note
            for n, syl in zip(notes, _syllables(text)):
                n["lyric"] += [""] * (v - len(n["lyric"])) + [syl]
    out: list[Text] = [Text(h, style=f"bold {fg}" if k == 0 else dim, no_wrap=True) for k, h in enumerate(head)]
    out += [Text("")] if head else []
    debug: list[dict] = []
    shown_meter = False
    avail = 2 * (width - 3) - 2  # dots for the notation: the indent and the rounding column come off the width
    for line in tune:
        mm = re.fullmatch(r"(\d+)/(\d+)", line["meter"])
        sig = [mm.group(1), mm.group(2)] if mm else []
        key = line["key"]
        key_w = abs(key) * 0.95 * S + (0.6 * S if key else 0)
        sig_w = 1.6 * S * max(map(len, sig)) + 0.9 * S if sig and not shown_meter else 0
        pre = 3.4 * S + key_w
        systems: list[list[_Ev]] = []
        cur: list[_Ev] = []
        cw = 0.0
        for e in line["evs"]:
            w = _width(e, S)
            while cur and pre + (sig_w if not systems else 0) + cw + w > avail:  # flush at the last bar until the event fits
                cut = max((k for k, x in enumerate(cur) if x["kind"] == "bar"), default=-1) + 1
                systems.append(cur[:cut] if cut else cur)
                cur = cur[cut:] if cut else []
                cw = sum(_width(x, S) for x in cur)
            cur.append(e)
            cw += w
        if cur:
            systems.append(cur)
        for si, evs in enumerate(systems):
            use_sig = bool(sig_w) and si == 0
            x0 = pre + (sig_w if use_sig else 0)
            total = x0 + sum(_width(e, S) for e in evs) + 2
            if total > avail + 2:
                return None
            try:
                sysout, info_ = _system(evs, line, S, key, sig if use_sig else [], x0, total, colors)
            except ValueError:  # too tall, or more shapes than the rasterizer takes
                return None
            out += sysout + [Text("")]
            debug.append(info_)
            shown_meter = shown_meter or use_sig
    while out and not out[-1].plain:
        out.pop()
    return out, debug


def _system(evs: list[_Ev], line: _Line, S: float, key: int, sig: list[str], x0: float, total: float, colors: tuple) -> tuple[list[Text], dict]:
    fg, info, _ok, _err, _warn, accent, dim = colors[:7]
    ink: list[str] = []
    ys: list[float] = [0.0, 4 * S]
    top = 0.0
    sy = lambda step: top + (38 - step) * S / 2  # noqa: E731  y of a diatonic step on the treble staff (F5 = the top line)
    rx, ry = 0.62 * S, 0.5 * S
    marks: list[dict] = []
    at: dict[int, _At] = {}
    x = x0
    for e in evs:
        w = _width(e, S)
        at[e["i"]] = _At(x=x, w=w, cx=x, up=True, tip=1e9)
        x += w
    # beaming: runs of short notes inside one beat of the meter
    mm = re.fullmatch(r"(\d+)/(\d+)", line["meter"])
    num, den = (int(mm.group(1)), int(mm.group(2))) if mm else (4, 4)
    beat = 3 / den if den >= 8 and num % 3 == 0 else 1 / den
    groups: list[list[_Ev]] = []
    t, run, run_t = 0.0, [], 0.0  # time in the bar; the current run of short notes and when it began
    for e in evs:
        if e["kind"] == "bar":
            t, run = 0.0, []
            continue
        base = 2 ** math.floor(math.log2(max(e["dur"], 1 / 64)))
        if e["kind"] == "note" and base <= 0.125:
            if run and int(t / beat + 1e-6) != int(run_t / beat + 1e-6):
                run = []
            if not run:
                groups.append(run)
                run_t = t
            run.append(e)
        else:
            run = []
        t += e["dur"]
    beamed = {id(e): g for g in groups if len(g) > 1 for e in g}

    def head_y(e: _Ev) -> list[float]:
        return [sy(s) for s in e["steps"]]

    def up_of(e: _Ev) -> bool:
        g = beamed.get(id(e))
        ss = [s for x in (g or [e]) for s in x["steps"]]
        return sum(ss) / len(ss) < 34

    def ext(*vals: float) -> None:
        ys.extend(vals)

    stem_x: dict[int, float] = {}
    for e in evs:
        if e["kind"] == "bar":
            bx = at[e["i"]]["x"] + 0.85 * S
            bx = math.floor(bx) + 0.5
            thick = e["bar"] in ("|]", "[|", "|:", ":|", "::")
            if e["bar"] in ("||", "|]", "[|"):
                ink.append(f'<line x1="{bx - 3:.2f}" y1="{top:.1f}" x2="{bx - 3:.2f}" y2="{top + 4 * S:.1f}" stroke="#000" stroke-width="1"/>')
            ink.append(f'<line x1="{bx:.2f}" y1="{top:.1f}" x2="{bx:.2f}" y2="{top + 4 * S:.1f}" stroke="#000" stroke-width="{2.2 if thick else 1}"/>')
            for side, on in ((-1, e["bar"] in (":|", "::")), (1, e["bar"] in ("|:", "::"))):
                if on:
                    for yy in (1.5, 2.5):
                        ink.append(f'<circle cx="{bx + side * (0.55 * S + 1):.2f}" cy="{top + yy * S:.2f}" r="{max(1.0, 0.15 * S):.2f}"/>')
            continue
        cx = at[e["i"]]["x"] + (1.25 * S * max((len(a) for a in e["accs"]), default=0) if any(e["accs"]) else 0) + rx + 1
        base = 2 ** math.floor(math.log2(max(e["dur"], 1 / 64)))
        if e["kind"] == "rest":
            if e["bar"] == "x":
                continue
            ink.append(_rest(base, cx, top, S, e["bar"] == "Z"))
            at[e["i"]]["cx"] = cx
            continue
        at[e["i"]]["cx"] = cx
        hys = head_y(e)
        ext(min(hys) - ry, max(hys) + ry)
        hollow = base >= 0.5
        whole = base >= 1
        for step, yy, acc in zip(e["steps"], hys, e["accs"]):
            if step < 30 - 0:  # ledger lines below the staff
                for lstep in range(28, step - 1, -2):
                    ly = math.floor(sy(lstep)) + 0.5
                    ink.append(f'<line x1="{cx - rx - 2:.2f}" y1="{ly:.2f}" x2="{cx + rx + 2:.2f}" y2="{ly:.2f}" stroke="#000" stroke-width="1"/>')
            if step > 38:  # above
                for lstep in range(40, step + 1, 2):
                    ly = math.floor(sy(lstep)) + 0.5
                    ink.append(f'<line x1="{cx - rx - 2:.2f}" y1="{ly:.2f}" x2="{cx + rx + 2:.2f}" y2="{ly:.2f}" stroke="#000" stroke-width="1"/>')
            if whole:
                ink.append(f'<ellipse cx="{cx:.2f}" cy="{yy:.2f}" rx="{rx * 1.18:.2f}" ry="{ry:.2f}" fill="none" stroke="#000" stroke-width="{max(1.0, 0.2 * S):.2f}"/>'
                           f'<ellipse cx="{cx:.2f}" cy="{yy:.2f}" rx="{rx * 0.5:.2f}" ry="{ry * 0.78:.2f}" transform="rotate(-60 {cx:.2f} {yy:.2f})" fill="none" stroke="#000" stroke-width="{max(1.0, 0.17 * S):.2f}"/>')
            elif hollow:
                ink.append(f'<ellipse cx="{cx:.2f}" cy="{yy:.2f}" rx="{rx:.2f}" ry="{ry * 0.92:.2f}" transform="rotate(-22 {cx:.2f} {yy:.2f})" fill="none" stroke="#000" stroke-width="{max(1.0, 0.2 * S):.2f}"/>')
            else:
                ink.append(f'<ellipse cx="{cx:.2f}" cy="{yy:.2f}" rx="{rx:.2f}" ry="{ry:.2f}" transform="rotate(-22 {cx:.2f} {yy:.2f})"/>')
            if acc:
                _accidental(acc, cx - rx - 0.85 * S, yy, S, ink)
                ext(yy - 1.4 * S, yy + 1.4 * S)
            if e["dur"] > base * 1.2:
                dy = yy - S / 2 if step % 2 == 0 else yy
                ink.append(f'<circle cx="{cx + rx + 0.45 * S:.2f}" cy="{dy:.2f}" r="{max(1.0, 0.16 * S):.2f}"/>')
            marks.append({"x": cx, "y": yy, "step": step, "dur": e["dur"]})
    # stems, beams and flags
    for e in evs:
        if e["kind"] != "note":
            continue
        base = 2 ** math.floor(math.log2(max(e["dur"], 1 / 64)))
        if base >= 1:
            continue
        up = up_of(e)
        cx = at[e["i"]]["cx"]
        sx = math.floor(cx + rx - 0.6 if up else cx - rx + 0.6) + 0.5
        stem_x[e["i"]] = sx
        at[e["i"]]["up"] = up
    for g in [g for g in groups if len(g) > 1]:
        up = up_of(g[0])
        tips = [(min(head_y(e)) - 3.5 * S) if up else (max(head_y(e)) + 3.5 * S) for e in g]
        x1, x2 = stem_x[g[0]["i"]], stem_x[g[-1]["i"]]
        slope = max(-0.28, min(0.28, (tips[-1] - tips[0]) / max(1.0, x2 - x1)))
        k_in = max(range(len(g)), key=lambda k: tips[k] if up else -tips[k])  # the stem that is already shortest anchors the beam
        x_in, tip_in = stem_x[g[k_in]["i"]], tips[k_in]
        y_at = lambda xx, off=0.0: tip_in + off + slope * (xx - x_in)  # noqa: E731
        miss = max((y_at(stem_x[e["i"]]) - (min(head_y(e)) - 2.6 * S)) if up else ((max(head_y(e)) + 2.6 * S) - y_at(stem_x[e["i"]])) for e in g)
        off = max(0.0, miss) * (1 if up else -1)  # a short stem pushes the whole beam outward
        T = max(2.0, 0.5 * S)
        for e in g:
            sx = stem_x[e["i"]]
            tip = y_at(sx, off)
            y_head = min(head_y(e)) if up else max(head_y(e))
            ink.append(f'<line x1="{sx:.2f}" y1="{y_head:.2f}" x2="{sx:.2f}" y2="{tip:.2f}" stroke="#000" stroke-width="1"/>')
            ext(tip, tip + (T if not up else -T))
            at[e["i"]]["tip"] = tip
        sgn = 1 if up else -1
        runs, runn = [], []
        for e in g:  # sixteenths get a second beam between neighbours
            if max(e["dur"], 1 / 64) <= 1 / 16 + 1e-9:
                runn.append(e)
            else:
                runs.append(runn)
                runn = []
        runs.append(runn)
        for lvl, members in [(0, [g])] + [(1, [r]) for r in runs if r]:
            for mem in members:
                if lvl == 0:
                    a, b = stem_x[mem[0]["i"]], stem_x[mem[-1]["i"]]
                    o = 0.0
                elif len(mem) > 1:
                    a, b = stem_x[mem[0]["i"]], stem_x[mem[-1]["i"]]
                    o = sgn * 0.82 * S  # the second beam sits inside the first, toward the heads
                else:
                    k = g.index(mem[0])
                    nb = g[k + 1] if k + 1 < len(g) else g[k - 1]
                    a = stem_x[mem[0]["i"]]
                    b = a + (1 if nb is g[min(k + 1, len(g) - 1)] and k + 1 < len(g) else -1) * 0.9 * S
                    a, b = min(a, b), max(a, b)
                    o = sgn * 0.82 * S  # the second beam sits inside the first, toward the heads
                ya, yb = y_at(a, off) + o, y_at(b, off) + o
                ink.append(f'<polygon points="{a - 0.5:.2f},{ya:.2f} {b + 0.5:.2f},{yb:.2f} {b + 0.5:.2f},{yb + (T if not up else -T):.2f} {a - 0.5:.2f},{ya + (T if not up else -T):.2f}"/>')
    for e in evs:
        if e["kind"] != "note" or id(e) in beamed:
            continue
        base = 2 ** math.floor(math.log2(max(e["dur"], 1 / 64)))
        if base >= 1:
            continue
        up, sx = at[e["i"]]["up"], stem_x[e["i"]]
        hys = head_y(e)
        y_head = min(hys) if up else max(hys)
        tip = y_head - 3.5 * S if up else y_head + 3.5 * S
        tip = min(tip, sy(34)) if up else max(tip, sy(34))  # a stem reaches at least the middle line
        ink.append(f'<line x1="{sx:.2f}" y1="{y_head:.2f}" x2="{sx:.2f}" y2="{tip:.2f}" stroke="#000" stroke-width="1"/>')
        ext(tip)
        at[e["i"]]["tip"] = tip
        flags = 0 if base >= 0.25 else 1 if base >= 0.125 else 2
        for k in range(flags):
            d = (0.95 * S * k) * (1 if up else -1)
            y0 = tip + (d if up else d)
            ink.append(f'<path d="M{sx + 0.5:.2f},{y0 + (0 if up else 0):.2f} C{sx + 0.1 * S:.2f},{y0 + (0.9 * S if up else -0.9 * S):.2f} {sx + 1.15 * S:.2f},{y0 + (1.05 * S if up else -1.05 * S):.2f} {sx + 0.85 * S:.2f},{y0 + (2.2 * S if up else -2.2 * S):.2f}" '
                       f'fill="none" stroke="#000" stroke-width="{max(1.2, 0.22 * S):.2f}"/>')
            ext(y0 + (2.3 * S if up else -2.3 * S))
    # slurs and ties
    by_i = {e["i"]: e for e in evs}
    spans = [(a, b) for a, b in line["slurs"] if a in by_i and b in by_i]
    for a, b in ((e["i"], nxt["i"]) for e, nxt in zip(evs, evs[1:]) if e["kind"] == "note" and e["tie"] and nxt["kind"] == "note"):
        spans.append((a, b))
    for a, b in spans:
        span = [e for e in evs if a <= e["i"] <= b and e["kind"] == "note"]
        ups = sum(1 for e in span if at[e["i"]]["up"])
        below = ups >= len(span) / 2  # stems up: the curve goes under the heads
        ea, eb = by_i[a], by_i[b]
        x1, x2 = at[a]["cx"], at[b]["cx"]
        sgn = 1 if below else -1
        end = lambda e: (max(head_y(e)) + ry + 0.5 * S) if below else (min(head_y(e)) - ry - 0.5 * S)  # noqa: E731
        y1, y2 = end(ea), end(eb)
        L = math.hypot(x2 - x1, y2 - y1) or 1.0
        nx, ny = -(y2 - y1) / L, (x2 - x1) / L  # the normal on the bowing side
        if ny * sgn < 0:
            nx, ny = -nx, -ny
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        h = min(0.15 * L + 0.45 * S, 1.5 * S)
        for e in span:  # bow far enough to clear every head under it
            t = (at[e["i"]]["cx"] - x1) / max(1.0, x2 - x1)
            if 0.1 < t < 0.9:
                py = end(e)
                dist = (at[e["i"]]["cx"] - mx) * nx + (py - my) * ny
                h = max(h, min(2.2 * S, (dist + 0.4 * S) / (4 * t * (1 - t))))
        thick = max(2.2, 0.38 * S)
        ink.append(f'<path d="M{x1:.2f},{y1:.2f} Q{mx + nx * 2 * h:.2f},{my + ny * 2 * h:.2f} {x2:.2f},{y2:.2f} '
                   f'Q{mx + nx * (2 * h - 2 * thick):.2f},{my + ny * (2 * h - 2 * thick):.2f} {x1:.2f},{y1:.2f} Z"/>')
        ext(y1, y2, my + ny * (h + 1))
    # tuplet numbers
    for a, b, n in line["tuplets"]:
        grp = [e for e in evs if a <= e["i"] <= b and e["kind"] == "note"]
        if not grp:
            continue
        xc = (at[grp[0]["i"]]["cx"] + at[grp[-1]["i"]]["cx"]) / 2
        y = min(min(min(head_y(e)), at[e["i"]]["tip"]) for e in grp) - 1.9 * S
        w = len(str(n)) * 6.4 * S * 1.2 / 8
        _digits(str(n), xc - w / 2, y, S, ink, h=1.2)
        ext(y)
    # clef, key signature, time signature
    ink.append(f'<g transform="translate(1,{top - 2 * S:.2f}) scale({S})" fill="none" stroke="#000" stroke-width="{max(1.5, 0.27 * S) / S:.3f}"><path d="{_CLEF}"/></g>')
    ext(top - 2 * S, top + 6.4 * S)
    steps_k = (_SHARP_STEPS if key > 0 else _FLAT_STEPS)[:abs(key)]
    for k, st in enumerate(steps_k):
        _accidental("s" if key > 0 else "f", 3.4 * S + k * 0.95 * S + 0.4 * S, sy(st), S, ink)
        ext(sy(st) - 1.4 * S, sy(st) + 1.4 * S)
    if sig:
        sx = 3.4 * S + abs(key) * 0.95 * S + (0.6 * S if key else 0) + 0.2 * S
        _digits(sig[0], sx, top + 0.0 * S, S, ink, h=2.0)
        _digits(sig[1], sx, top + 2.0 * S, S, ink, h=2.0)
    # canvas: rows are 4 dots tall; shift so nothing is cut off
    lo = min(ys) - 3
    hi = max(ys) + 3
    shift = -math.floor(lo)
    H = int(math.ceil((hi - lo) / 4) * 4)
    if H > 4 * 48:
        raise ValueError("notation too tall")
    W = int(math.ceil(total / 2) * 2) + 2
    staff = "".join(f'<line x1="0" y1="{top + i * S + 0.5:.2f}" x2="{W}" y2="{top + i * S + 0.5:.2f}" stroke="#000" stroke-width="1"/>' for i in range(5))
    def render(body: str) -> np.ndarray:
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}"><g transform="translate(0,{shift})" fill="#000" stroke="none">{body}</g></svg>'
        img, _, _ = svg_.rasterize(svg_.parse(svg), W, H, "#000000", 0.0, 8)
        return np.asarray(img)[..., 3]
    ink_a, staff_a = render("".join(ink)), render(staff)
    ink_b, staff_b = _dots(ink_a), _dots(staff_a)
    rows: list[Text] = []
    cols = ink_b.shape[1]
    for r in range(ink_b.shape[0]):
        line_t = Text("  ", no_wrap=True)
        run, style = "", None
        for c in range(cols):
            bi, bs = int(ink_b[r, c]), int(staff_b[r, c])
            if bi:
                ch, st = chr(0x2800 + (bi | bs)), fg
            elif bs:
                ch, st = chr(0x2800 + bs), dim
            else:
                ch, st = " ", None
            if st == style:
                run += ch
            else:
                if run:
                    line_t.append(run, style=style)
                run, style = ch, st
        if run.strip():
            line_t.append(run, style=style)
        rows.append(line_t)
    # text above (chord symbols) and below (lyrics) in cells
    above = Text("  ", no_wrap=True)
    pad = 0
    chords = [(int(at[e["i"]]["x"] // 2), e["chord"]) for e in evs if e["kind"] != "bar" and e["chord"]]
    for col, text in chords:
        if col >= pad:
            above.append(" " * (col - pad))
            above.append(text, style=f"bold {accent}")
            pad = col + len(text)
    below: list[Text] = []
    nverses = max((len(e["lyric"]) for e in evs if e["kind"] == "note"), default=0)
    for v in range(nverses):
        lt = Text("  ", no_wrap=True)
        pad = 0
        for e in evs:
            if e["kind"] == "note" and v < len(e["lyric"]) and e["lyric"][v]:
                col = int((at[e["i"]]["cx"] - rx) // 2)
                if col >= pad:
                    lt.append(" " * (col - pad))
                    lt.append(e["lyric"][v], style=info)
                    pad = col + len(e["lyric"][v])
        below.append(lt)
    lines_out = ([above] if chords else []) + rows + below
    return lines_out, {"S": S, "top": top + shift, "ink": ink_a, "staff": staff_a, "marks": [{**m, "y": m["y"] + shift} for m in marks], "rx": rx, "ry": ry}


def _rest(base: float, cx: float, top: float, S: float, long: bool) -> str:
    """A rest as an SVG fragment."""
    if base >= 1:
        return f'<rect x="{cx - 0.6 * S:.2f}" y="{top + S:.2f}" width="{1.2 * S:.2f}" height="{0.5 * S:.2f}"/>'
    if base >= 0.5:
        return f'<rect x="{cx - 0.6 * S:.2f}" y="{top + 1.5 * S:.2f}" width="{1.2 * S:.2f}" height="{0.5 * S:.2f}"/>'
    if base >= 0.25:
        return (f'<g transform="translate({cx:.2f},{top + 1.0 * S:.2f}) scale({S})" fill="none" stroke="#000" stroke-width="{max(1.3, 0.24 * S) / S:.3f}">'
                '<path d="M-0.3,0.1 L0.35,0.8 L-0.3,1.5 C0.45,1.8 0.0,2.1 0.1,2.55 C-0.55,2.25 -0.45,1.95 0.15,1.9"/></g>')
    n = 1 if base >= 0.125 else 2
    parts = ""
    for k in range(n):
        y = top + (1.3 + 0.9 * k) * S
        parts += (f'<circle cx="{cx - 0.25 * S:.2f}" cy="{y:.2f}" r="{max(1.2, 0.2 * S):.2f}"/>'
                  f'<path d="M{cx - 0.25 * S:.2f},{y:.2f} C{cx + 0.1 * S:.2f},{y:.2f} {cx + 0.3 * S:.2f},{y - 0.1 * S:.2f} {cx + 0.45 * S:.2f},{y - 0.4 * S:.2f}" fill="none" stroke="#000" stroke-width="{max(1.1, 0.19 * S):.2f}"/>')
    parts += f'<path d="M{cx + 0.45 * S:.2f},{top + 1.3 * S - 0.4 * S:.2f} L{cx - 0.2 * S:.2f},{top + (1.3 + 0.9 * (n - 1) + 1.4) * S:.2f}" fill="none" stroke="#000" stroke-width="{max(1.1, 0.19 * S):.2f}"/>'
    return parts


def music(code: str, width: int, colors: tuple) -> list[Text] | None:
    """An ABC tune as braille notation; None when it holds no notes or does not fit."""
    if len(code) > 8000:
        return None
    parsed = parse(code)
    if parsed is None:
        return None
    out = engrave(parsed[0], parsed[1], width, colors)
    return None if out is None else out[0]
