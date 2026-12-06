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
from micro_cc.utils import chart_, status_marker, subagent_notice_, theme_store_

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
            (f"{glyph('subagent')} ", "dim"), (status_marker.SYMBOL.get(n["status"], "?"), color),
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
    notice = subagent_notice_.parse(msg["content"])
    return _notice(notice, msg) if notice else _user_line(msg["content"])


def _user_queued(msg, r):
    notice = subagent_notice_.parse(msg["content"])
    return _notice(notice, msg, queued=True) if notice else _user_line(msg["content"], queued=True)


def _text(msg, r):
    return render_md(msg["content"])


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
    """True while this chart row is mid draw-in or spin, so its row must re-render every frame."""
    entry = _SHOWN.get(msg.get("id") or id(msg)) if msg.get("name") in ("chart_", "canvas_", "scene_") else None
    return entry is not None and time.monotonic() - entry[0] < entry[1]


def any_animating() -> bool:
    now = time.monotonic()
    return any(now - born < length for born, length in _SHOWN.values())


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


_CANVAS: dict = {}  # (canvas key, cols, real pixels) -> what the row shows; animation frames reuse it
PIXEL_BUDGET = 900_000  # pixels a real-image frame may carry (about 1270 x 710)


def _canvas_source(msg: dict, cols: int, pixels: bool) -> dict:
    """What a canvas_ row shows at cols: {rows, durs, get(k)}. get(k) is a PIL image with real pixels, else
    (svg_.render/image result, frame index) for half-blocks. Animated SVG frames are sampled once and kept."""
    from micro_cc.utils import svg_
    from micro_cc.tui_native.detect_images_ import get_cell_dimensions
    inp, ck = msg["input"], (msg.get("id") or id(msg), cols, pixels)
    if ck in _CANVAS:
        return _CANVAS[ck]
    if len(_CANVAS) > 32:
        _CANVAS.clear()
    shown = re.match(r"Showing (.+) to the user:", str(msg.get("result") or ""))
    hint, bg, fg = int(inp.get("rows") or 0), theme_store_.get("bg"), theme_store_.get("fg")
    doc = None if shown else svg_.parse(inp["svg"])
    if pixels:
        cell = get_cell_dimensions()
        aspect = svg_.file_aspect(shown.group(1)) if shown else doc["view"][3] / doc["view"][2]
        rows = hint or max(2, min(svg_.MAX_ROWS, -(-round(cols * cell.w * aspect) // round(cell.h))))
        # The terminal scales the image onto c x r cells: send no more pixels than the cells show, the source has,
        # or PIXEL_BUDGET allows (frames are sent whole the first time round).
        W, H = round(cols * cell.w), round(rows * cell.h)
        if shown:
            sw, sh = svg_.file_size(shown.group(1))
            W, H = min(W, sw), min(H, sh)
        fit = min(1.0, (PIXEL_BUDGET / (W * H)) ** 0.5)
        W, H = max(16, round(W * fit)), max(8, round(H * fit))
    memo: dict = {}
    if shown and pixels:
        frames, durs = svg_.file_frames(shown.group(1), W, H)
        get = frames.__getitem__
    elif shown:
        r = svg_.image(shown.group(1), cols, hint)
        rows, durs = r["rows"], r["durations"]
        get = lambda k: (r, k)  # noqa: E731
    else:
        n = max(1, min(4 * svg_.ANIM_FPS, round(doc["dur"] * svg_.ANIM_FPS)))
        durs = [doc["dur"] / n] * n if doc["dur"] else [0.0]

        def get(k):
            if k not in memo:
                at = k * doc["dur"] / n
                memo[k] = svg_.picture(doc, W, H, fg, at) if pixels else (svg_.render("", cols, hint, bg, fg, at, doc=doc), 0)
            return memo[k]
        if not pixels:
            rows = get(0)[0]["rows"]
    src = _CANVAS[ck] = {"rows": rows, "durs": durs, "get": get, "ids": [], "b64": {}}
    if pixels:
        from micro_cc.tui_native.detect_images_ import allocate_image_id, register_kitty_image_metadata
        src["ids"] = [allocate_image_id() for _ in durs]
        for iid in src["ids"]:
            register_kitty_image_metadata(iid, W, H)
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


def canvas_pixels(msg: dict, width: int) -> list[str] | None:
    """A canvas_ row as a real image for terminals that show them (kitty graphics); None means draw it on cells.
    The row always carries the full frame; the screen diff sends it once and only re-places it after."""
    from micro_cc.tui_native.detect_images_ import detect_capabilities, encode_kitty
    if detect_capabilities().images != "kitty":
        return None
    cols = max(16, width - 2)
    try:
        src = _canvas_source(msg, cols, pixels=True)
    except Exception:
        return None
    frame, _ = _frame_now(msg.get("id") or id(msg), src["durs"], int(msg["input"].get("loops") or 3))
    iid, rows = src["ids"][frame], src["rows"]
    if frame not in src["b64"]:  # encode once; the screen diff sends it once and only places it after
        import base64
        import io
        buf = io.BytesIO()
        src["get"](frame).save(buf, "PNG")
        src["b64"][frame] = base64.b64encode(buf.getvalue()).decode("ascii")
    seq = encode_kitty(src["b64"][frame], cols, rows, iid)
    title = [f"\x1b[1m{msg['input']['title']}\x1b[0m"] if msg["input"].get("title") else []
    return [""] + title + [seq] + [""] * (rows - 1) + [""]


_SCENES: dict = {}  # (scene key, cols) -> {frame, canvas, lines, error, strikes}


def scene_lines(msg: dict, width: int) -> list[str]:
    """A scene_ row: run the model's frame program for this moment and pack it into cells (any terminal)."""
    from micro_cc.utils import scene_
    inp, key = msg["input"], msg.get("id") or id(msg)
    cols, rows = max(16, width - 2), max(4, min(40, int(inp.get("rows") or 16)))
    sk = (key, cols)
    st = _SCENES.get(sk)
    if st is None:
        if len(_SCENES) > 16:
            _SCENES.clear()
        st = _SCENES[sk] = {"canvas": scene_.Canvas(cols, rows, inp.get("mode") or "braille"), "lines": [],
                            "error": "", "strikes": 0}
        try:
            st["frame"] = scene_.compile_frame(inp["code"])
        except Exception as e:
            st["frame"], st["error"] = None, f"{type(e).__name__}: {e}"
    seconds = max(1, min(120, int(inp.get("seconds") or 20)))
    born, _ = _SHOWN.setdefault(key, (time.monotonic(), seconds))
    t = min(time.monotonic() - born, seconds)
    if st["frame"] and not st["error"]:
        try:
            scene_.run_frame(st["frame"], st["canvas"], t)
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
    return [""] + st["lines"] + note + [""]


class _Canvas:
    """A canvas_ row on cells (terminals without images): sweeps in like a chart, an animation plays its loops."""

    def __init__(self, msg: dict):
        self.msg = msg

    def __rich_console__(self, console, options):
        from micro_cc.utils import svg_
        cols, inp = max(16, options.max_width - 2), self.msg["input"]
        src = _canvas_source(self.msg, cols, pixels=False)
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
