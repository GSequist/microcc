"""microcc-watch: a read-only live view of a headless run (its events file, activity and subagents), never writes."""

import argparse
import json
import os
import re
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path
from typing import TypedDict

from micro_cc.tui_native import cells_
from micro_cc.tui_native import alt_screen_
from micro_cc.tui_native.alt_screen_ import BEGIN_SYNCHRONIZED_OUTPUT, END_SYNCHRONIZED_OUTPUT
from micro_cc.utils import banner_, theme_store_
from micro_cc.utils.msg_store_ import _storage_path


class Step(TypedDict):
    id: str
    name: str
    args: str            # one-line summary of the call's input
    start: float
    end: float | None    # None while running
    output: str          # first line of the result
    error: bool


class Run(TypedDict):
    run_id: str
    pid: int
    model: str
    prompt: str
    resume: bool
    start: float
    end: float | None
    turns: int
    steps: list[Step]
    question: str | None
    status: str | None   # run_end status: DONE, FAILED, PAUSED, NEEDS_INPUT, UNKNOWN
    summary: str
    body: str
    children: list["Spawn"]  # subagents this run started


class Spawn(TypedDict):
    storage: str         # the subagent's ~/.micro-cc/projects/<name>_<hash> dir
    at: float            # when the parent's spawn call returned


class Child(TypedDict):
    name: str
    status: str
    spawned_at: float
    start: float
    end: float | None
    summary: str
    steps: list[Step]


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
STARTED_RE = re.compile(r"STARTED — (\S+) running detached as pid \d+ \(log: (.+?)/headless\.log\)")
TICK_S = 0.1


def _read_new(path: Path, offset: int) -> tuple[list[dict], int]:
    """Rows appended to an events file since offset; a rotated (shorter) file is read from the start."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], 0
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1  # a half-written last line waits for the next read
    rows = []
    for line in data[:end].splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows, offset + end


def _fold(run: Run | None, row: dict) -> Run | None:
    """Apply one event row to the run it belongs to; a run_start begins a new run."""
    kind = row.get("type")
    if kind == "run_start":
        return Run(run_id=row["run"], pid=int(row.get("pid", 0)), model=str(row.get("model", "")),
                   prompt=str(row.get("prompt", "")), resume=bool(row.get("resume")), start=float(row["ts"]), end=None,
                   turns=0, steps=[], question=None, status=None, summary="", body="", children=[])
    if run is None or row.get("run") != run["run_id"]:
        return run
    ts = float(row["ts"])
    if kind == "tool_call":
        args = row.get("input") or {}
        first = args.get("command") or args.get("file_path") or args.get("path") or args.get("query") \
            or next((v for v in args.values() if isinstance(v, str)), "") if isinstance(args, dict) else str(args)
        args_line = re.sub(r"^cd\s+\S+\s*(&&|;)\s*", "", " ".join(str(first).split()))  # the project dir is implied
        run["steps"].append(Step(id=str(row.get("id", "")), name=str(row.get("name", "?")),
                                 args=args_line, start=ts, end=None, output="", error=False))
    elif kind == "tool_result":
        output = str(row.get("output", ""))
        for step in reversed(run["steps"]):
            if step["id"] == row.get("id") and step["end"] is None:
                step["end"] = ts
                step["output"] = " ".join(output.split())
                step["error"] = output.startswith(("Error", "Blocked", "x FAILED", "x REFUSED")) \
                    or re.match(r"\[Exit code: -?[1-9]", output) is not None
                break
        hit = STARTED_RE.search(output)
        if hit:
            run["children"].append(Spawn(storage=hit.group(2), at=ts))
    elif kind == "turn_boundary":
        run["turns"] += 1
    elif kind == "question_asked":
        questions = (row.get("input") or {}).get("questions") or [{}]
        run["question"] = str(questions[0].get("question", "needs input"))
    elif kind == "run_end":
        run["end"] = ts
        run["status"] = str(row.get("status", "UNKNOWN"))
        run["summary"] = str(row.get("summary", ""))
        run["body"] = str(row.get("body", ""))
    return run


def _child(spawn: Spawn) -> Child:
    """A subagent's state from its own events file: its newest run."""
    run: Run | None = None
    for row in _read_new(Path(spawn["storage"]) / "headless_events.jsonl", 0)[0]:
        run = _fold(run, row)
    name = Path(spawn["storage"]).name.rsplit("_", 1)[0]
    if run is None:
        return Child(name=name, status="STARTING", spawned_at=spawn["at"], start=spawn["at"], end=None, summary="",
                     steps=[])
    return Child(name=name, status=run["status"] or "RUNNING", spawned_at=spawn["at"], start=run["start"],
                 end=run["end"], summary=run["summary"], steps=run["steps"])


def _clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}" if seconds >= 3600 \
        else f"{seconds // 60:02d}:{seconds % 60:02d}"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, ValueError):
        return False
    except PermissionError:
        return True


TICK_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
LANE_LABEL = 16  # columns for a lane's name and status before its time axis


def _lane(grid: cells_.Grid, x0: int, y: int, width: int, t0: float, scale: float, start: float, end: float,
          steps: list[Step], colors: dict[str, int], styles: dict[str, int], spin: str) -> None:
    """One swimlane: a dim line while the agent thinks, a block per tool call in that tool's color."""
    col = lambda t: x0 + min(width - 1, max(0, int((t - t0) * scale)))
    grid.put(col(start), y, "─" * (col(end) - col(start) + 1), styles["idle"])
    for st in steps:
        a, b = col(st["start"]), col(st["end"] or end)
        sid = styles["error"] if st["error"] else (styles["live"] if st["end"] is None else colors[st["name"]])
        grid.put(a, y, "█" * max(1, b - a + 1), sid)
        if st["end"] is None:
            grid.put(b + 1 if b + 1 < x0 + width else b, y, spin, styles["live"])


def _draw(grid: cells_.Grid, title: str, run: Run | None, children: list[Child], phase: str,
          scroll: int, follow: bool, now: float, hue: str) -> int:
    """Paint one frame: wordmark, status, the run's timeline graph, recent calls, result; returns the scroll used."""
    fg, dim_c, accent = theme_store_.get("fg"), theme_store_.get("banner_dim"), theme_store_.get("accent")
    status_color = {"DONE": theme_store_.get("ok"), "FAILED": theme_store_.get("error"),
                    "PAUSED": theme_store_.get("paused"), "NEEDS_INPUT": theme_store_.get("warn"),
                    "RUNNING": theme_store_.get("running"), "STARTING": theme_store_.get("queued"),
                    "GONE": theme_store_.get("warn")}
    plain, dim, bold = cells_.style(fg=fg), cells_.style(fg=dim_c), cells_.style(fg=fg, bold=True)
    frame = cells_.style(fg=theme_store_.get("table_border"))
    spin = SPINNER[int(now / TICK_S) % len(SPINNER)]

    # No cell backgrounds: the terminal's default colors are set to the theme on entry, as the TUI does.
    x, y, w, h = 1, 0, grid.width - 2, grid.height
    keys = "q quit · ↑↓ scroll · f follow"
    mark = banner_.SMALL  # letters in the hue, punctuation dim, the · bold: as the splash colors them
    if w >= max(len(r) for r in mark) and h >= 20:
        letter, dot = cells_.style(fg=hue), cells_.style(fg=hue, bold=True)
        for i, row in enumerate(mark):
            for c, ch in enumerate(row):
                if ch != " ":
                    grid.put(x + c, y + i, ch, dot if ch == "·" else (letter if ch.isalnum() else dim))
        y, h = y + len(mark), h - len(mark)
    at = grid.put(x, y, "─ ", frame)
    at = grid.put(at, y, title, cells_.style(fg=accent, bold=True))
    grid.put(at + 1, y, "─" * max(0, x + w - at - len(keys) - 3), frame)
    grid.put(x + w - len(keys), y, keys, cells_.style(fg=accent))
    y, h = y + 2, h - 2

    if run is None:
        grid.put(x, y, f"{spin} waiting for a headless run to start here", dim)
        return 0

    # Status line and prompt.
    status = run["status"] or ("RUNNING" if _pid_alive(run["pid"]) else "GONE")
    color = status_color.get(status, theme_store_.get("warn"))
    t_end = run["end"] or now
    for c in children:
        t_end = max(t_end, c["end"] or now if c["status"] in ("RUNNING", "STARTING") else c["end"] or t_end)
    at = grid.put(x, y, f"{spin if run['status'] is None and status == 'RUNNING' else '●'} {status}",
                  cells_.style(fg=color, bold=True))
    calls = len(run["steps"]) + sum(len(c["steps"]) for c in children)
    meta = (f"   {_clock((run['end'] or now) - run['start'])}   {run['model']}   turns {run['turns']}   "
            f"calls {calls}   subagents {len(children)}{'   resumed' if run['resume'] else ''}")
    grid.put(at, y, meta[:max(0, x + w - at)], dim)
    grid.put(x, y + 1, (" ".join(run["prompt"].split()) or "(resumed tail)")[:w], plain)
    y, h = y + 3, h - 3

    # Timeline: one lane for the run, one per subagent, on a shared time axis.
    palette = theme_store_.get("banner_colors")
    colors: dict[str, int] = {}
    for st in run["steps"] + [st for c in children for st in c["steps"]]:
        if st["name"] not in colors:
            colors[st["name"]] = cells_.style(fg=palette[len(colors) % len(palette)])
    styles = {"idle": frame, "error": cells_.style(fg=theme_store_.get("error")),
              "live": cells_.style(fg=theme_store_.get("running"), bold=True)}
    t0, span = run["start"], max(1.0, t_end - run["start"])
    x0, aw = x + LANE_LABEL, max(10, w - LANE_LABEL - 1)
    scale = (aw - 1) / span
    tick = next((t for t in TICK_STEPS if span / t <= aw / 9), TICK_STEPS[-1])
    grid.put(x, y, "timeline", dim)
    for k in range(0, int(span // tick) + 1):
        label = f"{k * tick // 60}m" if tick >= 60 else f"{k * tick}s"
        cx = x0 + int(k * tick * scale)
        if cx + len(label) <= x0 + aw:
            grid.put(cx, y, "╷", frame)
            grid.put(cx + 1, y, label, dim)
    y += 1
    lanes = [("main", run["status"] or status, t0, t_end if run["end"] is None else run["end"], run["steps"], None)]
    lanes += [(c["name"], c["status"], c["start"], c["end"] or now, c["steps"], c["spawned_at"]) for c in children]
    for i, (name, lane_status, a, b, steps, spawned) in enumerate(lanes):
        lc = status_color.get(lane_status, theme_store_.get("warn"))
        live = lane_status in ("RUNNING", "STARTING")
        grid.put(x, y + i, f"{spin if live else '●'} ", cells_.style(fg=lc, bold=True))
        grid.put(x + 2, y + i, name[:LANE_LABEL - 3], bold if i == 0 else plain)
        _lane(grid, x0, y + i, aw, t0, scale, a, b, steps, colors, styles, spin)
        if spawned is not None:  # the spawn: down from the main lane to where the subagent's lane begins
            sx = x0 + min(aw - 1, max(0, int((spawned - t0) * scale)))
            for r in range(1, i):
                if grid.ch[y + r][sx] == " ":
                    grid.put(sx, y + r, "│", frame)
            grid.put(sx, y + i, "╰", frame)
        if spawned is not None and not live:  # its result reached the parent here
            grid.put(x0 + min(aw - 1, max(0, int((b - t0) * scale))), y, "◆", cells_.style(fg=lc, bold=True))
    y += len(lanes)

    # Activity: calls started per column, as a bar chart under the axis.
    buckets = [0] * aw
    for st in run["steps"] + [st for c in children for st in c["steps"]]:
        buckets[min(aw - 1, max(0, int((st["start"] - t0) * scale)))] += 1
    peak = max(buckets) or 1
    grid.put(x, y, "activity", dim)
    for i, n in enumerate(buckets):
        if n:
            grid.put(x0 + i, y, "▁▂▃▄▅▆▇█"[min(7, n * 8 // peak - (1 if n * 8 % peak == 0 else 0))],
                     cells_.style(fg=hue))
    y += 1

    # Legend: each tool's color, calls and time.
    at = x0
    for name, sid in colors.items():
        mine = [st for st in run["steps"] + [st for c in children for st in c["steps"]] if st["name"] == name]
        secs = sum((st["end"] or now) - st["start"] for st in mine)
        item = f"{name} {len(mine)} · {secs:.0f}s"
        if at + len(item) + 4 > x + w:
            break
        grid.put(at, y, "■", sid)
        at = grid.put(at + 2, y, item, dim) + 3
    y, h = y + 2, h - (y + 2 - (grid.height - h))

    # Bottom block: an open question, the result.
    bottom: list[tuple[str, int]] = []
    if run["question"] and run["status"] is None:
        bottom.append((f"? {run['question']}", cells_.style(fg=theme_store_.get("warn"), bold=True)))
    if run["status"] is not None:
        bottom.append((f"{run['status']} — {run['summary']}", cells_.style(fg=color, bold=True)))
        for line in [l for l in run["body"].replace("**", "").replace("`", "").splitlines() if l.strip()][:4]:
            bottom.append((f"  {line}", plain))
    bottom.append((phase, dim))

    # Recent calls, one row each, all lanes merged by time.
    merged = sorted([("main", st) for st in run["steps"]] + [(c["name"], st) for c in children for st in c["steps"]],
                    key=lambda e: e[1]["start"])
    rows = max(0, grid.height - y - len(bottom) - 2)
    if rows:
        grid.put(x, y, "─" * w, frame)
        grid.put(x + 1, y, " calls ", dim)
        y += 1
    top = max(0, len(merged) - rows) if follow else max(0, min(scroll, len(merged) - rows))
    for r, (lane, st) in enumerate(merged[top:top + rows]):
        running = st["end"] is None
        glyph, g_sid = (spin, styles["live"]) if running else (("✗", styles["error"]) if st["error"]
                                                                else ("✓", cells_.style(fg=theme_store_.get("ok"))))
        at = grid.put(x, y + r, f"+{_clock(st['start'] - t0)} ", dim)
        at = grid.put(at, y + r, glyph, g_sid)
        at = grid.put(at + 1, y + r, "■", colors[st["name"]])
        at = grid.put(at + 1, y + r, st["name"], bold)
        if lane != "main":
            at = grid.put(at + 1, y + r, f"({lane})", dim)
        dur = f"{(st['end'] or now) - st['start']:5.1f}s"
        room = max(0, x + w - at - len(dur) - 2)
        detail = st["args"] + (f"  → {st['output']}" if st["output"] else "")
        grid.put(at + 1, y + r, detail[:room], dim)
        grid.put(x + w - len(dur), y + r, dur, dim)

    base = grid.height - len(bottom)
    for i, (text, sid) in enumerate(bottom):
        grid.put(x, base + i, text[:w], sid)
    return top


def watch_() -> None:
    parser = argparse.ArgumentParser(description="Watch a microcc-headless run live (read-only).")
    parser.add_argument("project_dir", help="The project_dir the headless run was started with")
    parser.add_argument("--once", action="store_true", help="Print one frame as text and exit (no TTY needed)")
    parser.add_argument("--width", type=int, default=0, help="--once: frame width (default: terminal)")
    parser.add_argument("--height", type=int, default=0, help="--once: frame height (default: terminal)")
    args = parser.parse_args()

    project_dir = os.path.abspath(os.path.expanduser(args.project_dir))
    storage = _storage_path(project_dir)  # never created here: the viewer writes nothing
    events = storage / "headless_events.jsonl"
    title = os.path.basename(project_dir.rstrip("/")) or project_dir
    run: Run | None = None
    offset = 0
    scroll, follow = 0, True
    hue = banner_.banner_color()  # one per viewer, as the TUI picks one per start

    def refresh() -> tuple[list[Child], str]:
        nonlocal run, offset
        rows, offset = _read_new(events, offset)
        for row in rows:
            run = _fold(run, row)
        tracked: dict[str, dict] = {}
        try:
            tracked = json.loads((storage / "tracked_subagents.json").read_text()).get("subagents", {})
        except (OSError, ValueError):
            pass
        spawns = {sp["storage"]: sp for sp in (run["children"] if run else [])}
        for pd, entry in tracked.items():  # a subagent the tracker knows before its STARTED line was read
            spawns.setdefault(str(_storage_path(pd)), Spawn(storage=str(_storage_path(pd)),
                                                            at=float(entry.get("started_at") or time.time())))
        phase = ""
        try:
            activity = json.loads((storage / "activity.json").read_text())
            tools = ", ".join(dict.fromkeys(activity.get("tools") or []))
            phase = f"· {activity.get('phase', '')}{': ' + tools if tools else ''}  {_clock(time.time() - activity.get('since', time.time()))}"
        except (OSError, ValueError):
            pass
        return [_child(sp) for sp in spawns.values()], phase

    if args.once:
        size = shutil.get_terminal_size(fallback=(100, 30))
        children, phase = refresh()
        grid = cells_.Grid(args.width or size.columns, args.height or size.lines)
        _draw(grid, title, run, children, phase, 0, True, time.time(), hue)
        sys.stdout.write("\n".join(grid.to_lines()) + cells_.RESET + "\n")
        return

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("microcc-watch needs a terminal; use --once to print a single frame")
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    out = sys.stdout
    out.write(alt_screen_._enter() + "\x1b[?25l")  # alt screen with the theme's bg/fg as the terminal default
    tty.setcbreak(fd)
    prev: cells_.Grid | None = None
    try:
        while True:
            children, phase = refresh()
            size = shutil.get_terminal_size(fallback=(100, 30))
            if cells_.reset_styles_if_full():
                prev = None
            grid = cells_.Grid(max(20, size.columns), max(8, size.lines))
            scroll = _draw(grid, title, run, children, phase, scroll, follow, time.time(), hue)
            out.write(BEGIN_SYNCHRONIZED_OUTPUT + cells_.diff(prev, grid) + END_SYNCHRONIZED_OUTPUT)
            out.flush()
            prev = grid
            if not select.select([fd], [], [], TICK_S)[0]:
                continue
            raw = os.read(fd, 64).decode("utf-8", errors="ignore")
            csi_u = re.fullmatch(r"\x1b\[(\d+)(?:;(\d+))?(?::\d+)?u", raw)
            if csi_u:
                code, mods = int(csi_u.group(1)), int(csi_u.group(2) or 1) - 1
                key = "\x03" if mods & 4 and code in (99, 67) else ("\x1b" if code == 27 else chr(code))
            else:
                key = raw
            if key in ("q", "Q", "\x03", "\x1b", "\x04"):
                break
            if key in ("\x1b[A", "\x1bOA", "k"):
                follow, scroll = False, max(0, scroll - 1)
            elif key in ("\x1b[B", "\x1bOB", "j"):
                follow, scroll = False, scroll + 1
            elif key == "\x1b[5~":
                follow, scroll = False, max(0, scroll - 10)
            elif key == "\x1b[6~":
                follow, scroll = False, scroll + 10
            elif key in ("f", "G", "\x1b[F", "\x1b[4~"):
                follow = True
            elif key in ("g", "\x1b[H", "\x1b[1~"):
                follow, scroll = False, 0
    except KeyboardInterrupt:  # ctrl-c delivered as a signal: leave cleanly too
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h" + alt_screen_._exit())
        out.flush()


if __name__ == "__main__":
    watch_()
