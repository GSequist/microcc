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
    children: list[str]  # storage dirs of subagents this run started


class Child(TypedDict):
    name: str
    status: str
    start: float
    end: float | None
    summary: str
    last_tool: str


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
BAR_EIGHTHS = "▏▎▍▌▋▊▉█"
BAR_CELLS = 10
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
        run["steps"].append(Step(id=str(row.get("id", "")), name=str(row.get("name", "?")),
                                 args=" ".join(str(first).split()), start=ts, end=None, output="", error=False))
    elif kind == "tool_result":
        output = str(row.get("output", ""))
        for step in reversed(run["steps"]):
            if step["id"] == row.get("id") and step["end"] is None:
                step["end"] = ts
                step["output"] = " ".join(output.split())
                step["error"] = output.startswith(("Error", "Blocked", "x FAILED", "x REFUSED"))
                break
        hit = STARTED_RE.search(output)
        if hit:
            run["children"].append(hit.group(2))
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


def _child(storage: str) -> Child:
    """A subagent's state from its own events file: its newest run."""
    run: Run | None = None
    for row in _read_new(Path(storage) / "headless_events.jsonl", 0)[0]:
        run = _fold(run, row)
    name = Path(storage).name.rsplit("_", 1)[0]
    if run is None:
        return Child(name=name, status="STARTING", start=time.time(), end=None, summary="", last_tool="")
    last = run["steps"][-1] if run["steps"] else None
    return Child(name=name, status=run["status"] or "RUNNING", start=run["start"], end=run["end"],
                 summary=run["summary"], last_tool=f"{last['name']} {last['args']}" if last else "")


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


def _draw(grid: cells_.Grid, title: str, run: Run | None, children: list[Child], phase: str,
          scroll: int, follow: bool, now: float, hue: str) -> int:
    """Paint one frame; returns the scroll offset actually used (clamped)."""
    fg, dim_c = theme_store_.get("fg"), theme_store_.get("banner_dim")
    accent = theme_store_.get("accent")
    status_color = {"DONE": theme_store_.get("ok"), "FAILED": theme_store_.get("error"),
                    "PAUSED": theme_store_.get("paused"), "NEEDS_INPUT": theme_store_.get("warn"),
                    "RUNNING": theme_store_.get("running"), "STARTING": theme_store_.get("queued")}
    plain, dim, bold = cells_.style(fg=fg), cells_.style(fg=dim_c), cells_.style(fg=fg, bold=True)
    frame = cells_.style(fg=theme_store_.get("table_border"))
    spin = SPINNER[int(now / TICK_S) % len(SPINNER)]

    grid.fill((0, 0, grid.width, grid.height), cells_.style(bg=theme_store_.get("bg")))
    inner = grid.box((0, 0, grid.width, grid.height), frame, title=title,
                     title_sid=cells_.style(fg=accent, bold=True))
    x, y, w, h = inner
    x, w = x + 1, w - 2  # one column of air inside the frame

    mark = banner_.small()  # the splash wordmark in three rows, colored as the splash: letters hue, punctuation dim
    keys = "q quit · ↑↓ scroll · f follow"
    if w >= max(len(r) for r in mark) and h >= 16:
        letter, dot = cells_.style(fg=hue), cells_.style(fg=hue, bold=True)
        for i, row in enumerate(mark):
            for col, ch in enumerate(row):
                if ch != " ":
                    grid.put(x + col, y + i, ch, dot if ch == "·" else (letter if ch.isalnum() else dim))
        y += len(mark)
        h -= len(mark)
        grid.put(x, y, banner_.TAGLINE[:max(0, w - len(keys) - 2)], cells_.style(fg=dim_c, italic=True))
    grid.put(x + w - len(keys), y, keys, cells_.style(fg=accent))
    y, h = y + 2, h - 2

    if run is None:
        grid.put(x, y + 1, f"{spin} waiting for a headless run to start here", dim)
        return 0

    status = run["status"] or ("RUNNING" if _pid_alive(run["pid"]) else "GONE")
    color = status_color.get(status, theme_store_.get("warn"))
    elapsed = (run["end"] or now) - run["start"]
    mark = spin if run["status"] is None and status == "RUNNING" else "●"
    at = grid.put(x, y, f"{mark} {status}", cells_.style(fg=color, bold=True))
    meta = f"   {_clock(elapsed)}   {run['model']}   turns {run['turns']}   pid {run['pid']}"
    if run["resume"]:
        meta += "   resumed"
    grid.put(at, y, meta, dim, clip=(x, y, w, 1))
    prompt = " ".join(run["prompt"].split()) or "(resumed tail)"
    grid.put(x, y + 1, prompt[:w], plain)
    grid.put(x, y + 2, "─" * w, frame)

    # Bottom block: question, result, subagents, phase line. Built first so the steps get what is left.
    bottom: list[tuple[str, int]] = []
    if run["question"] and run["status"] is None:
        bottom.append((f"? {run['question']}", cells_.style(fg=theme_store_.get("warn"), bold=True)))
    if children:
        bottom.append(("subagents", dim))
        for c in children:
            c_elapsed = _clock((c["end"] or now) - c["start"])
            c_mark = spin if c["status"] in ("RUNNING", "STARTING") else "●"
            detail = c["summary"] or c["last_tool"]
            bottom.append((f"  {c_mark} {c['name']:<18} {c['status']:<8} {c_elapsed}  {detail}",
                           cells_.style(fg=status_color.get(c["status"], theme_store_.get("warn")))))
    if run["status"] is not None:
        bottom.append(("─" * w, frame))
        bottom.append((f"{run['status']} — {run['summary']}", cells_.style(fg=color, bold=True)))
        for line in [l for l in run["body"].replace("**", "").replace("`", "").splitlines() if l.strip()][:6]:
            bottom.append((f"  {line}", plain))
    bottom.append((phase, dim))

    rows_for_steps = max(1, h - 3 - len(bottom))
    steps = run["steps"]
    longest = max([((s["end"] or now) - s["start"]) for s in steps] or [1.0]) or 1.0
    total = len(steps) * 2  # a step takes two rows: the call, then its result
    top = max(0, total - rows_for_steps) if follow else max(0, min(scroll, total - rows_for_steps))
    top += top % 2  # start on a call row, never on the result line under it
    lines: list[tuple[str, int, int, Step | None]] = []  # (text, style, indent, step for the bar)
    for i, s in enumerate(steps):
        running = s["end"] is None
        glyph, g_color = (spin, theme_store_.get("running")) if running else \
            (("✗", theme_store_.get("error")) if s["error"] else ("✓", theme_store_.get("ok")))
        lines.append((f"+{_clock(s['start'] - run['start'])}  {glyph}", cells_.style(fg=g_color), 0, s))
        lines.append((s["output"] or ("…" if running else ""), dim, 13, None))
    for row, (text, sid, indent, step) in enumerate(lines[top:top + rows_for_steps]):
        yy = y + 3 + row
        if step is None:
            grid.put(x + indent, yy, text[:max(0, w - indent)], sid)
            continue
        at = grid.put(x, yy, text, sid)
        at = grid.put(at + 1, yy, step["name"], bold)
        dur = (step["end"] or now) - step["start"]
        eighths = max(1, int(dur / longest * BAR_CELLS * 8))
        bar = "█" * (eighths // 8) + (BAR_EIGHTHS[eighths % 8 - 1] if eighths % 8 else "")
        right = f"{dur:5.1f}s "
        tail = len(right) + BAR_CELLS
        grid.put(at + 1, yy, step["args"][:max(0, x + w - tail - at - 2)], dim)
        grid.put(x + w - tail, yy, right, dim)
        grid.put(x + w - BAR_CELLS, yy, bar, cells_.style(fg=accent if step["end"] is None else dim_c))

    hint = "q quit"
    base = y + h - len(bottom)
    for i, (text, sid) in enumerate(bottom):
        room = w - len(hint) - 2 if i == len(bottom) - 1 else w  # the last row shares its line with the hint
        grid.put(x, base + i, text[:max(0, room)], sid)
    grid.put(x + w - len(hint), y + h - 1, hint, dim)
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
        dirs = list(dict.fromkeys((run["children"] if run else []) + [str(_storage_path(pd)) for pd in tracked]))
        phase = ""
        try:
            activity = json.loads((storage / "activity.json").read_text())
            tools = ", ".join(dict.fromkeys(activity.get("tools") or []))
            phase = f"· {activity.get('phase', '')}{': ' + tools if tools else ''}  {_clock(time.time() - activity.get('since', time.time()))}"
        except (OSError, ValueError):
            pass
        return [_child(d) for d in dirs], phase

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
    out.write("\x1b[?1049h\x1b[?25l\x1b[2J")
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
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()


if __name__ == "__main__":
    watch_()
