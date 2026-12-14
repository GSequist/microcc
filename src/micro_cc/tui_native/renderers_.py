"""Builtin message renderers; mods wrap them via render(component="message")."""

import copy
import re
import time
from types import SimpleNamespace

from rich.console import Group
from rich.text import Text

from micro_cc.tui_native import cells_
from micro_cc.tui_native.cells_ import Grid
from micro_cc.tui_native.diff_viewer_ import build_diff_lines
from micro_cc.tui_native.glyphs_ import glyph
from micro_cc.tui_native.md_render_ import render_md
from micro_cc import mods_
from micro_cc.utils import chart_, process_notice_, status_marker, subagent_notice_, theme_store_

_MAX_EXPANDED_LINES = 40


def ansi_plain(raw: str) -> str:
    return Text.from_ansi(raw).plain


def cap_lines(text: str, max_lines: int = _MAX_EXPANDED_LINES) -> str:
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines]) + f"\n… truncated, {len(lines)} lines total"


def cap_diff_lines(diff_lines: list, max_lines: int = _MAX_EXPANDED_LINES) -> list:
    if len(diff_lines) <= max_lines:
        return diff_lines
    note = Text(f"… truncated, {len(diff_lines)} lines total", style="dim italic")
    return diff_lines[:max_lines] + [note]


def helpers() -> SimpleNamespace:
    return SimpleNamespace(
        glyph=glyph, color=theme_store_.get, render_md=render_md, diff_lines=build_diff_lines,
        cap_lines=cap_lines, cap_diff_lines=cap_diff_lines, ansi_plain=ansi_plain,
        Text=Text, Group=Group,
    )


# --- builtin renderers ---------------------------------------------------

def _user_line(content, queued=False):
    if queued:
        return Text(f"{glyph('queued')} {content}", style=f"dim italic {theme_store_.get('queued')}")
    return Text.assemble((f"{glyph('user_prompt')} ", theme_store_.get("accent")), (content, theme_store_.get("fg")))


def _notice(notice, msg, queued=False):
    """Subagent notification turn as a compact card: one status line per child, click to show results; trailing text below."""
    notes = notice["notes"]
    expandable = any(n["result"] for n in notes)
    hint = glyph("hint_collapse") if msg.get("expanded") else glyph("hint_expand")
    parts = []
    for i, n in enumerate(notes):
        color = status_marker.color(n["status"])
        line = Text.assemble(
            (f"{glyph(notice.get('glyph', 'subagent'))} ", "dim"), (status_marker.SYMBOL.get(n["status"], "?"), color),
            (f" {n['name']}", "bold"), (f" — {n['summary']}", "dim" if queued else theme_store_.get("fg")),
            *([(f"   ({hint})", "dim italic")] if expandable and i == 0 else []),
        )
        parts.append(line)
        if msg.get("expanded") and n["result"]:
            parts.append(render_md(cap_lines(n["result"])))
            meta = " · ".join(x for x in (n["usage"], n["transcript"]) if x)
            parts += [Text(meta, style="dim italic")] if meta else []
    if msg.get("expanded") and expandable:
        parts.append(Text(glyph("rule") * 40, style="dim"))
    if queued:
        parts.insert(0, Text(glyph("queued"), style=f"dim italic {theme_store_.get('queued')}"))
    if notice["text"]:
        parts.append(Text(notice["text"], style=f"dim italic {theme_store_.get('queued')}") if queued else _user_line(notice["text"]))
    return Group(*parts) if msg.get("expanded") else Text("\n").join(parts)


def _user(msg, r):
    notice = subagent_notice_.parse(msg["content"]) or process_notice_.parse(msg["content"])
    return _notice(notice, msg) if notice else _user_line(msg["content"])


def _user_queued(msg, r):
    notice = subagent_notice_.parse(msg["content"]) or process_notice_.parse(msg["content"])
    return _notice(notice, msg, queued=True) if notice else _user_line(msg["content"], queued=True)


def _text(msg, r):
    return render_md(msg["content"], fences=True)


def _thinking(msg, r):
    return Group(Text(glyph("thinking"), style="dim italic"), render_md(msg["content"], dim=True))


def _error(msg, r):
    return Text(f"{glyph('error')} {msg['content']}", style=f"italic {theme_store_.get('error')}")


def _mcp_auth(msg, r):
    return Text(msg["content"], style=theme_store_.get("warn"))


def _tool_call(msg, r, ansi_result=False):
    name = msg["name"]
    inp = msg.get("input", {})
    result = msg.get("result")
    if result is None:
        return Text(f"{glyph('tool_pending')} {name} ", style=f"italic {theme_store_.get('warn')}")
    if msg.get("expanded"):
        _cap = 4000
        shown_inp = cap_lines(str(inp))[:_cap]
        result_str = str(result)
        capped_result = cap_lines(result_str)
        tail_note = Text(
            f"… truncated, {len(result_str)} chars total", style="dim italic"
        ) if len(capped_result) > _cap else None
        capped_result = capped_result[:_cap]
        if ansi_result:
            result_body = Text.from_ansi(capped_result)
        else:
            result_body = render_md(f"```\n{ansi_plain(capped_result)}\n```")
        return Group(
            Text.assemble((f"{glyph('tool')} {name}", "dim"), (f"   {glyph('hint_collapse')}", "dim italic")),
            Text("input", style="dim italic"),
            render_md(f"```\n{shown_inp}\n```"),
            Text("result", style="dim italic"),
            result_body,
            *([tail_note] if tail_note else []),
            Text(glyph("rule") * 40, style="dim"),
        )
    plain_result = ansi_plain(str(result))
    first_line = plain_result.splitlines()[0] if plain_result else plain_result
    truncated = len(first_line) > 40 or "\n" in plain_result
    preview = first_line[:40] + ("…" if truncated else "")
    return Text(f"{glyph('tool')} {name} -> {preview} ({glyph('hint_expand')})", style="dim")


DRAW_IN_S = 0.9    # bars rise, lines sweep in and a surface lifts when a chart first shows
SPIN_S = 10.0      # then a surface turns this long and comes to rest
SPIN_RAD_S = 0.55  # surface yaw speed
_SHOWN: dict = {}  # chart key -> (first drawn at, seconds it animates)


def animating(msg: dict) -> bool:
    """True while this row is mid draw-in, spin or play, so it must re-render every frame (only one scene plays)."""
    key = msg.get("id") or id(msg)
    entry = _SHOWN.get(key) if msg.get("name") in ("chart_", "canvas_", "scene_") else None
    if entry is None or (key in _PLAYING["scenes"] and key != _PLAYING["key"]):
        return False
    return time.monotonic() - entry[0] < entry[1]


def any_animating() -> bool:
    now, playing, scenes = time.monotonic(), _PLAYING["key"], _PLAYING["scenes"]
    return any(now - born < length for key, (born, length) in _SHOWN.items() if key not in scenes or key == playing)


_PLAYING: dict = {"key": None, "paused": {}, "scenes": set(), "away": None}  # the one scene that plays; paused key -> its t; away = scrolled out while playing
_STALE: set = set()  # scene rows whose cached picture is out of date (just paused or resumed)


def stale(msg: dict) -> bool:
    """True once after a scene row was paused or resumed, so its row redraws its note."""
    key = msg.get("id") or id(msg)
    if key in _STALE:
        _STALE.discard(key)
        return True
    return False


def _play(key, now: float) -> None:
    """Make key the playing scene: the one playing now pauses where it is (its picture stays)."""
    cur = _PLAYING["key"]
    if cur is not None and cur != key and cur in _SHOWN:
        born, length = _SHOWN[cur]
        if now - born < length:
            _PLAYING["paused"][cur] = now - born
        _STALE.add(cur)
        if _FOCUS["key"] == cur:
            _FOCUS["key"] = None
    _PLAYING["key"] = key
    if key in _PLAYING["paused"]:
        _SHOWN[key] = (now - _PLAYING["paused"].pop(key), _SHOWN[key][1])  # carry on from where it stopped
    _STALE.add(key)


def scenes_in_view(entries: list, offsets: list[int], sizes: list[int], top: int, end: int) -> None:
    """Scroll view calls this every frame: the playing scene pauses when scrolled out of view and resumes on return."""
    on = set()
    for e, off, size in zip(entries, offsets, sizes):
        msg = getattr(e.component, "_msg", None)
        if msg and msg.get("name") == "scene_" and off < end and off + size > top:
            on.add(msg.get("id") or id(msg))
    cur, now = _PLAYING["key"], time.monotonic()
    if cur is not None and cur in _SHOWN and cur not in on:
        born, length = _SHOWN[cur]
        if now - born < length:  # a finished scene has nothing to pause
            _PLAYING["paused"][cur] = now - born
            _PLAYING["key"], _PLAYING["away"] = None, cur
            _STALE.add(cur)
            if _FOCUS["key"] == cur:
                _FOCUS["key"] = None
    elif cur is None and _PLAYING["away"] in on:
        _play(_PLAYING["away"], now)  # carries on from where it stopped
        _PLAYING["away"] = None


class _Chart:
    """Draws on a cell grid at the row's width; the first frames animate (see DRAW_IN_S / SPIN_S)."""

    def __init__(self, spec: dict, key):
        self.spec, self.key = spec, key

    def __rich_console__(self, console, options):
        palette, bg = chart_.theme_palette()
        born, _ = _SHOWN.setdefault(self.key, (time.monotonic(), SPIN_S if self.spec["kind"] == "surface" else DRAW_IN_S))
        age = time.monotonic() - born
        t = 1 - (1 - min(1.0, age / DRAW_IN_S)) ** 3  # ease out
        angle = chart_.REST_ANGLE + SPIN_RAD_S * (min(age, SPIN_S) - SPIN_S)  # lands exactly on the rest angle
        g = Grid(max(24, options.max_width - 2))
        chart_.paint(self.spec, g, 0, 0, g.width, palette, bg, t=t, angle=angle)
        for line in g.to_lines():
            yield Text.from_ansi(line, no_wrap=True)


def _tool_call_chart(msg, r):
    result = msg.get("result")
    if result is None or str(result).startswith("Error"):
        return _tool_call(msg, r)
    return Group(Text(""), _Chart(msg["input"], msg.get("id") or id(msg)), Text(""))


_CANVAS: dict = {}  # (canvas key, cols) -> what the row shows; animation frames reuse it


def _canvas_source(msg: dict, cols: int) -> dict:
    """What a canvas_ row shows at cols: {rows, durs, get(k) -> (svg_.render/image result, frame index)}.
    Animated SVG frames are sampled once and kept."""
    from micro_cc.utils import svg_
    inp, ck = msg["input"], (msg.get("id") or id(msg), cols)
    if ck in _CANVAS:
        return _CANVAS[ck]
    if len(_CANVAS) > 32:
        _CANVAS.clear()
    shown = re.match(r"Showing (.+) to the user:", str(msg.get("result") or ""))
    hint, bg, fg = int(inp.get("rows") or 0), theme_store_.get("bg"), theme_store_.get("fg")
    if shown:
        r = svg_.image(shown.group(1), cols, hint)
        rows, durs = r["rows"], r["durations"]
        get = lambda k: (r, k)  # noqa: E731
    else:
        doc, memo = svg_.parse(inp["svg"]), {}
        n = max(1, min(4 * svg_.ANIM_FPS, round(doc["dur"] * svg_.ANIM_FPS)))
        durs = [doc["dur"] / n] * n if doc["dur"] else [0.0]

        def get(k):
            if k not in memo:
                memo[k] = (svg_.render("", cols, hint, bg, fg, k * doc["dur"] / n, doc=doc), 0)
            return memo[k]
        rows = get(0)[0]["rows"]
    src = _CANVAS[ck] = {"rows": rows, "durs": durs, "get": get}
    return src


def _frame_now(key, durs: list[float], loops: int) -> tuple[int, float]:
    """(frame showing now, draw-in progress 0..1) for a canvas row; its first call starts the clock."""
    loop = sum(durs) if len(durs) > 1 else 0.0
    plays = loop * max(1, loops)
    born, _ = _SHOWN.setdefault(key, (time.monotonic(), plays or DRAW_IN_S))  # an animation plays, a still sweeps in
    age, frame = time.monotonic() - born, 0
    if plays and age < plays:  # walk the frames' own timings
        at = age % loop
        for frame, d in enumerate(durs):
            at -= d
            if at < 0:
                break
    return frame, 1.0 if plays else 1 - (1 - min(1.0, age / DRAW_IN_S)) ** 3


_SCENES: dict = {}  # (scene key, cols) -> {frame, canvas, lines, error, strikes}
_FOCUS: dict = {"key": None, "keys": []}  # the interactive scene holding the keyboard, and keys it hasn't seen


def scene_click(msg: dict | None) -> bool:
    """A click on a scene plays it (resumes a paused one, replays a finished one); an interactive one also gets
    the keyboard. A click anywhere else takes the keyboard back."""
    key = (msg.get("id") or id(msg)) if msg and msg.get("name") == "scene_" else None
    if key is None or key not in _SHOWN:
        _FOCUS["key"] = None
        return False
    now = time.monotonic()
    born, length = _SHOWN[key]
    if key != _PLAYING["key"] or now - born >= length:
        if key not in _PLAYING["paused"] and now - born >= length:
            _SHOWN[key] = (now, length)  # it had finished: play it again
        _play(key, now)
    _FOCUS["key"], _FOCUS["keys"] = (key, []) if (msg.get("input") or {}).get("interactive") else (None, [])
    return True


def scene_route_key(key_id: str) -> bool:
    """The interactive scene that was clicked gets the keys while it plays; esc (or the scene ending) gives them back."""
    key = _FOCUS["key"]
    entry = _SHOWN.get(key) if key is not None else None
    if entry is None or time.monotonic() - entry[0] >= entry[1]:
        _FOCUS["key"] = None
        return False
    if key_id in ("escape", "ctrl+c"):
        _FOCUS["key"] = None
        return key_id == "escape"
    _FOCUS["keys"].append((time.monotonic(), key_id))
    return True



def scene_lines(msg: dict, width: int) -> list[str]:
    """A scene_ row: run the model's frame program for this moment and pack it into cells (any terminal)."""
    from micro_cc.utils import scene_
    inp, key = msg["input"], msg.get("id") or id(msg)
    cols, rows = max(16, width - 2), max(4, min(60, int(inp.get("rows") or 16)))
    sk = (key, cols)
    st = _SCENES.get(sk)
    if st is None:
        if len(_SCENES) > 16:
            _SCENES.clear()
        st = _SCENES[sk] = {"canvas": scene_.Canvas(cols, rows, inp.get("mode") or "braille"), "lines": [],
                            "error": "", "strikes": 0, "frames": 0}
        try:
            st["frame"] = scene_.compile_frame(inp["code"])
            scene_.run_setup(st["frame"], st["canvas"])  # the program builds its world once, before frame one
        except Exception as e:
            slow = type(e).__name__ == "_Slow"
            st["frame"], st["error"] = None, ("setup took over 3 s" if slow else f"{type(e).__name__}: {e}")
    interactive = bool(inp.get("interactive"))
    seconds = max(1, min(900 if interactive else 120, int(inp.get("seconds") or 20)))
    now = time.monotonic()
    if key not in _SHOWN:  # a new scene starts playing; the one playing before pauses
        _SHOWN[key] = (now, seconds)
        _PLAYING["scenes"].add(key)
        _play(key, now)
    born, _ = _SHOWN[key]
    t = min(now - born, seconds)
    if key != _PLAYING["key"]:  # paused: keep the last picture, run nothing
        note = "scene stopped: " + st["error"] if st["error"] else ("paused · click to play" if t < seconds else "click to replay")
        return [""] + st["lines"] + [f"\x1b[2;3m{note}\x1b[0m"] + [""]
    canvas = st["canvas"]
    canvas._now = t
    if _FOCUS["key"] == key:  # hand this frame the keys pressed since the last one
        canvas.pressed = [k for _, k in _FOCUS["keys"]]
        for at, k in _FOCUS["keys"]:
            canvas._recent[k] = t - (now - at)
        _FOCUS["keys"] = []
    else:
        canvas.pressed = []
    if st["frame"] and not st["error"]:
        try:
            scene_.run_frame(st["frame"], st["canvas"], t)
            st["frames"] += 1
            g = Grid(cols)
            if inp.get("title"):
                g.put(0, 0, inp["title"], cells_.style(bold=True))
            st["canvas"].to_grid(g, 0, 1 if inp.get("title") else 0)
            st["lines"] = g.to_lines()
        except Exception as e:  # a slow frame keeps the last picture; three of them, or any error, stop the scene
            slow = type(e).__name__ == "_Slow"
            st["strikes"] += slow
            if not slow or st["strikes"] >= 3:
                st["error"] = "frames too slow" if slow else f"{type(e).__name__}: {e}"
        if st["error"]:
            _SHOWN[key] = (born, 0.0)  # stop asking for frames
    note = [f"\x1b[2;3mscene stopped: {st['error']}\x1b[0m"] if st["error"] else []
    if not note and interactive and t < seconds:
        note = ["\x1b[2;3mplaying: keys go to the scene · esc or a click elsewhere to stop\x1b[0m" if _FOCUS["key"] == key
                else "\x1b[2;3mclick the scene to play\x1b[0m"]
    rate = st["frames"] / max(t, 0.001)
    stats = [f"\x1b[2;3mframes {st['frames']} · {rate:.0f}/s\x1b[0m"]
    return [""] + st["lines"] + note + stats + [""]


class _Canvas:
    """A canvas_ row on cells: sweeps in like a chart, an animation plays its loops."""

    def __init__(self, msg: dict):
        self.msg = msg

    def __rich_console__(self, console, options):
        from micro_cc.utils import svg_
        cols, inp = max(16, options.max_width - 2), self.msg["input"]
        src = _canvas_source(self.msg, cols)
        frame, t = _frame_now(self.msg.get("id") or id(self.msg), src["durs"], int(inp.get("loops") or 3))
        result, index = src["get"](frame)
        g = Grid(cols)
        if inp.get("title"):
            g.put(0, 0, inp["title"], cells_.style(bold=True))
        svg_.paint(result, g, 0, 1 if inp.get("title") else 0, t=t, frame=index)
        for line in g.to_lines():
            yield Text.from_ansi(line, no_wrap=True)


def _tool_call_canvas(msg, r):
    result = msg.get("result")
    if result is None or str(result).startswith("Error"):
        return _tool_call(msg, r)
    return Group(Text(""), _Canvas(msg), Text(""))


def _tool_call_bash(msg, r):
    return _tool_call(msg, r, ansi_result=True)


def _tool_call_edit(msg, r):
    if msg.get("result") is None or not msg.get("expanded"):
        return _tool_call(msg, r)
    inp = msg.get("input", {})
    fp = inp.get("file_path", "")
    old = inp.get("old_string", "")
    new = inp.get("new_string", "")
    parts = [Text.assemble((f"{glyph('tool')} {msg['name']}", "dim"), (f"   {glyph('hint_collapse')}", "dim italic"))]
    if fp:
        parts.append(Text(fp, style="dim"))
    if old or new:
        parts.append(Group(*cap_diff_lines(build_diff_lines(old, new, fp))))
    parts.append(Text(glyph("rule") * 40, style="dim"))
    return Group(*parts)


def _approval_frame(msg, body):
    name = msg["name"]
    hint = glyph("hint_collapse") if msg.get("expanded") else glyph("hint_view_full")
    warn = theme_store_.get("warn")
    header = Text.assemble(
        (f"{glyph('approval')} ", warn), (name, warn),
        (f"   {glyph('approval_keys')} · {hint}", "dim"),
    )
    return Group(header, body, Text(glyph("rule") * 40, style="dim"))


def _approval_bash(msg, r):
    inp = msg.get("input", {})
    code = inp.get("command", str(inp))
    if msg.get("expanded"):
        body = render_md(f"```bash\n{cap_lines(code)}\n```")
    else:
        first_line = code.splitlines()[0] if code else code
        preview = first_line[:80] + ("…" if len(first_line) > 80 or "\n" in code else "")
        body = Text(preview, style="dim")
    return _approval_frame(msg, body)


def _approval_edit(msg, r):
    inp = msg.get("input", {})
    fp = inp.get("file_path", "")
    old = inp.get("old_string", "")
    new = inp.get("new_string", "")
    if msg.get("expanded"):
        parts = []
        if fp:
            parts.append(Text(fp, style="dim"))
        if old or new:
            parts.append(Group(*cap_diff_lines(build_diff_lines(old, new, fp))))
        body = Group(*parts) if parts else Text(str(inp))
    else:
        body = Text(fp or str(inp)[:80], style="dim")
    return _approval_frame(msg, body)


def _approval_write(msg, r):
    inp = msg.get("input", {})
    fp = inp.get("file_path", "")
    content = inp.get("content", "")
    if msg.get("expanded"):
        parts = []
        if fp:
            parts.append(Text(fp, style="dim"))
        if content:
            preview = content[:500] + ("…" if len(content) > 500 else "")
            parts.append(render_md(f"```\n{cap_lines(preview)}\n```"))
        body = Group(*parts) if parts else Text(str(inp))
    else:
        label = f"{fp} ({len(content)} chars)" if fp else str(inp)[:80]
        body = Text(label, style="dim")
    return _approval_frame(msg, body)


def _approval(msg, r):
    inp = msg.get("input", {})
    if msg.get("expanded"):
        body = render_md(f"```\n{cap_lines(str(inp))}\n```")
    else:
        body = Text(str(inp)[:80] + "…", style="dim")
    return _approval_frame(msg, body)


BUILTIN = {
    "user": _user,
    "user_queued": _user_queued,
    "text": _text,
    "thinking": _thinking,
    "tool_call": _tool_call,
    "tool_call:bash_": _tool_call_bash,
    "tool_call:edit_": _tool_call_edit,
    "tool_call:chart_": _tool_call_chart,
    "tool_call:canvas_": _tool_call_canvas,
    "error": _error,
    "mcp_auth": _mcp_auth,
    "approval": _approval,
    "approval:bash_": _approval_bash,
    "approval:edit_": _approval_edit,
    "approval:write_": _approval_write,
}

# --- dispatch ------------------------------------------------------------

_helpers: SimpleNamespace | None = None


def _keys(msg) -> list[str]:
    t = msg.get("type")
    name = msg.get("name")
    return [f"{t}:{name}", t] if name and t in ("tool_call", "approval") else [t]


def _builtin(e):
    for k in _keys(e["msg"]):
        fn = BUILTIN.get(k)
        if fn is not None:
            return fn(e["msg"], e["r"])
    return Text("")


def render_msg(msg: dict):
    """Rich renderable for a message: mod chain around the builtin renderer."""
    global _helpers
    if _helpers is None:
        _helpers = helpers()
    t = msg.get("type")
    tool = msg.get("name") if t in ("tool_call", "approval") else None
    if mods_.has("render", component="message", type=t, tool=tool):
        msg = copy.deepcopy(msg)  # a mod editing e["msg"] in place must not touch the stored row
    out = mods_.dispatch("render", {"msg": msg, "r": _helpers}, _builtin, component="message", type=t, tool=tool)
    return Text("") if out is None else out
