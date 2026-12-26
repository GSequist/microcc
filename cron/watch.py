"""python -m cron.watch [job] [item]: what needs a person, any run as a graph of what the agent thought, called and got back,
and every call made to the job's systems, live or later. Reads Postgres, so it runs anywhere that can reach it, also when no run does."""

import argparse
import codecs
import json
import os
import re
import select
import shutil
import sys
import termios
import textwrap
import time
import tty
from datetime import datetime, timedelta, timezone
from typing import Literal, TypedDict

import psycopg

from cron import db
from cron.jit import facts
from micro_cc.tui_native import alt_screen_, cells_
from micro_cc.utils import theme_store_

TICK_S = 0.2
LIST_LIMIT = 500        # items on a page of the list
ATTEMPT_LIMIT = 200     # runs of one item loaded at once; ← past the oldest loads earlier ones
STEP_LIMIT = 3000       # steps loaded at once; ↑ past the first loads earlier ones
CALL_LIMIT = 1000       # calls on a page
LANE_LABEL = 9
GAP = 9                 # columns for a stretch with no run, however long it was
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
KEYS = re.compile(r"\x1b\[[\d;:?]*[ -/]*[@-~]|\x1bO.|.", re.S)  # escape sequences whole, else one character
NO_TABLES = "This database has no cron tables yet: the first pass of run.py creates them."


class Node(TypedDict):
    """A step of a run in its graph."""
    id: str                              # worker and key
    worker: str                          # the run
    agent: str                           # "" is the main agent
    parent: str | None                   # id of the call that started this subagent
    kind: Literal["told", "think", "say", "call", "next", "system", "end"]  # system: a call to a system that no step accounts for
    title: str
    text: str
    output: str
    error: bool
    began: datetime
    ended: datetime | None               # None while it goes on
    cut: bool                            # its run ended in the middle of it
    effects: list[db.Effect]             # what reached the job's systems during this call
    lead: int | None                     # index of the thought that made this call
    sources: dict[str, int]              # value in it -> index of the step that first had it
    new: list[str]                       # values in a call that no earlier step had


class Span(TypedDict):
    start: datetime
    end: datetime
    x: int                               # columns on the time axis
    width: int
    idle: bool                           # nobody was running: drawn at a fixed width


class Ledger(TypedDict):
    """The calls screen: what it is narrowed to and where the cursor is."""
    job: str | None
    item: str | None
    only: db.Only
    text: str
    selected: int
    pages: list[int]     # for each older page on the way here, the seq it begins before


class Story(TypedDict):
    item: db.Run
    attempts: list[db.Attempt]
    effects: list[db.Effect]
    waits: list[db.Wait]
    nodes: list[Node]                    # of the loaded runs, by the time they began
    first: int                           # runs before the loaded ones
    total: int                           # runs in all
    upto: int | None                     # attempt id the loaded runs end at; None = the newest


def _line(text: str) -> str:
    """Text from outside as one line, without the control characters that would steer the terminal."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text).split())


def _length(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m" if s < 86400 else f"{s // 86400}d {s % 86400 // 3600}h"


def _verdict(e: db.Effect) -> tuple[str, str, str]:
    """A system call as (glyph, color, words)."""
    if e["status"] is None:
        return "?" if e["writes"] else "r", "warn", e["error"] or ("no answer yet" if e["ended_at"] is None else "no answer")
    if e["status"] >= 400:
        return "✗", "error", e["error"] or str(e["status"])
    return ("W", "ok", str(e["status"])) if e["writes"] else ("r", "info", str(e["status"]))


def _call(e: db.Effect) -> str:
    return f"{e['method']} /{e['route']}{e['path']} → {_verdict(e)[2]}"


def _look_of(n: Node) -> tuple[str, str]:
    """A step's (glyph, color)."""
    if n["error"] or any(_verdict(e)[1] == "error" for e in n["effects"]):
        return "✗", "error"
    if any(e["writes"] for e in n["effects"]):
        return "▲", "ok"
    return {"told": ("▷", "queued"), "think": ("◇", "heading"), "say": ("◆", "fg"), "call": ("■", "accent"), "next": ("□", "accent"),
            "system": ("■", "info"), "end": ("●", "running")}[n["kind"]]


_facts: dict[tuple[str, int], set[str]] = {}  # (step and field, length) -> its values: a step only grows, so its length tells it apart


def _values(name: str, text: str) -> set[str]:
    """The ids, amounts and dates in a text. Whole numbers of three digits are left out: HTTP codes would link everything."""
    if (name, len(text)) not in _facts:
        _facts[name, len(text)] = {f for f in facts(text) if not (f.isdigit() and len(f) <= 3)}
    return _facts[name, len(text)]


def graph_of(steps: list[db.Step], effects: list[db.Effect], attempts: list[db.Attempt]) -> list[Node]:
    """The steps of all an item's runs as one graph. A step is linked to the earlier step that first had a value it uses (an id, an
    amount, a date), so a call can be followed back to where its numbers came from. By comparison, not by a model."""
    over = {a["worker"]: a["ended_at"] for a in attempts}
    nodes: list[Node] = []
    for s in steps:
        if s["kind"] == "next" and (s["ended_at"] or over.get(s["worker"])):
            continue
        title = " ".join(s["text"].split())
        if s["kind"] == "call":
            try:  # the start of long arguments is no JSON any more: shown as it is
                args = json.loads(s["text"])
                first = args.get("command") or args.get("file_path") or next((v for v in args.values() if isinstance(v, str)), "")
            except (ValueError, AttributeError):
                first = s["text"]
            title = f"{s['name'].rstrip('_')}  {first}"
        nodes.append(Node(id=f"{s['worker']}/{s['key']}", worker=s["worker"], agent=s["agent"], parent=f"{s['worker']}/{s['parent']}" if s["parent"] else None,
                          kind=s["kind"], title=f"writing a {s['name'].rstrip('_')} call" if s["kind"] == "next" else title, text=s["text"], output=s["output"],
                          error=s["error"], began=s["started_at"], ended=s["ended_at"] or over.get(s["worker"]),
                          cut=s["ended_at"] is None and over.get(s["worker"]) is not None, effects=[], lead=None, sources={}, new=[]))
    by_id = {n["id"]: n for n in nodes}
    for n in nodes:
        if n["parent"] in by_id:
            by_id[n["parent"]]["title"] = f"starts {n['agent']}"
    calls: dict[str, list[Node]] = {}
    for n in nodes:
        if n["kind"] == "call":
            calls.setdefault(n["worker"], []).append(n)
    slack = timedelta(seconds=0.5)
    for e in effects:  # to the call that was running then; of several, the one whose arguments name its path
        during = [n for n in calls.get(e["worker"], []) if n["began"] - slack <= e["started_at"] and (n["ended"] is None or e["started_at"] <= n["ended"] + slack)]
        if during:
            max(during, key=lambda n: (e["path"] in n["text"], e["path"].rsplit("/", 1)[-1] in n["text"], n["agent"] != "", n["began"]))["effects"].append(e)
        else:
            nodes.append(Node(id=e["id"], worker=e["worker"], agent="", parent=None, kind="system", title="", text="", output="", error=False,
                              began=e["started_at"], ended=e["ended_at"], cut=False, effects=[e], lead=None, sources={}, new=[]))
    for a in attempts:
        if a["ended_at"]:
            words = {"done": "done", "failed": "failed", "waiting": "asks", "pending": f"cut off ({a['reason']}), another run goes on"}[a["state"]]
            nodes.append(Node(id=f"{a['worker']}/end", worker=a["worker"], agent="", parent=None, kind="end", title=f"{words}: {_line(a['summary'] or '')}",
                              text=a["summary"] or "", output="\n".join(a["doubts"] or []), error=a["state"] == "failed" or bool(a["doubts"]),
                              began=a["ended_at"], ended=a["ended_at"], cut=False, effects=[], lead=None, sources={}, new=[]))
    order = {a["worker"]: i for i, a in enumerate(attempts)}
    nodes.sort(key=lambda n: (order.get(n["worker"], -1), n["began"], n["kind"] == "end"))

    # In the order things became known: a step reads when it begins, its result is there when it ends.
    known: dict[str, int] = {}
    moments = sorted([(order.get(n["worker"], -1), n["began"], 1, i) for i, n in enumerate(nodes)]
                     + [(order.get(n["worker"], -1), n["ended"], 0, i) for i, n in enumerate(nodes) if n["ended"] and n["output"] and n["kind"] == "call"])
    thought: dict[tuple[str, str], int] = {}
    for _, _, reads, i in moments:
        n = nodes[i]
        if not reads:
            for f in _values(n["id"] + "/out", n["output"]):
                known.setdefault(f, i)
            continue
        if n["kind"] == "end":
            continue
        if n["kind"] == "call":
            n["lead"] = thought.get((n["worker"], n["agent"]))
        elif n["kind"] in ("think", "say"):
            thought[n["worker"], n["agent"]] = i
        for f in sorted(_values(n["id"], n["text"])):
            if f in known:
                n["sources"][f] = known[f]
            else:
                known[f] = i
                if n["kind"] == "call":
                    n["new"].append(f)
    return nodes


def spans_of(attempts: list[db.Attempt], now: datetime, width: int) -> list[Span]:
    """The time axis: runs share the width by how long they took, a stretch without one gets GAP columns, so an item that
    worked ten minutes and waited two days still shows its ten minutes. What doesn't fit drops off on the left."""
    busy: list[tuple[datetime, datetime]] = []
    for a in attempts:
        end = max(a["ended_at"] or now, a["started_at"])
        if busy and (a["started_at"] - busy[-1][1]).total_seconds() < 5:
            busy[-1] = (busy[-1][0], max(end, busy[-1][1]))
        else:
            busy.append((a["started_at"], end))
    tail = bool(busy) and attempts[-1]["ended_at"] is not None  # room after the last run, for the answer that is still to come
    busy = busy[-max(1, (width - GAP * tail) // (GAP + 4)):]
    free = width - GAP * (len(busy) - 1 + tail) - 4 * len(busy)
    total = sum((b - a).total_seconds() for a, b in busy) or 1.0
    out, x = [], 0
    for i, (a, b) in enumerate(busy):
        if i:
            out.append(Span(start=busy[i - 1][1], end=a, x=x, width=GAP, idle=True))
            x += GAP
        w = 4 + int(free * (b - a).total_seconds() / total)
        out.append(Span(start=a, end=b, x=x, width=w, idle=False))
        x += w
    if tail:
        out.append(Span(start=busy[-1][1], end=max(now, busy[-1][1]), x=x, width=GAP, idle=True))
    return out


def column(spans: list[Span], t: datetime) -> int | None:
    """Where t is on the axis; None when it is before what is shown."""
    for s in spans:
        if s["start"] <= t <= s["end"]:
            share = (t - s["start"]).total_seconds() / ((s["end"] - s["start"]).total_seconds() or 1)
            return s["x"] + min(s["width"] - 1, int(share * s["width"]))
    return spans[-1]["x"] + spans[-1]["width"] - 1 if spans and t > spans[-1]["end"] else None


def _look(run: db.Run) -> tuple[str, str]:
    """An item's state in words, and its color."""
    if run["state"] == "done" and run["doubts"]:
        return ("IN DOUBT" if not run["checked_by"] else "CHECKED"), ("error" if not run["checked_by"] else "ok")
    return {"done": ("DONE", "ok"), "failed": ("FAILED", "error"), "waiting": ("ASKS YOU", "warn"), "running": ("RUNNING", "running"),
            "pending": ("QUEUED", "queued")}[run["state"]]


def draw_list(grid: cells_.Grid, title: str, since: str, tallies: list[db.Tally], pulse: db.Pulse, page: db.Page,
              doing: dict[tuple[str, str], db.Step], search: str, selected: int, now: datetime) -> None:
    """A page of the items: those that need a person first, however old, then what else happened lately."""
    color = lambda token, bold=False: cells_.style(fg=theme_store_.get(token), bold=bold)
    dim, plain, w = color("banner_dim"), color("fg"), grid.width - 2
    keys = "↑↓ enter open · c calls · / find · x checked · q quit"
    at = grid.put(1, 0, f"{title} ", color("accent", True))
    grid.put(at, 0, "─" * max(0, 1 + w - at - len(keys) - 1), color("table_border"))
    grid.put(1 + w - len(keys), 0, keys, color("accent"))

    count = {t["state"]: t["items"] for t in tallies}
    at = grid.put(1, 1, f"last {since}: ", dim)
    for state, token in (("done", "ok"), ("failed", "error"), ("waiting", "warn"), ("running", "running"), ("pending", "queued")):
        at = grid.put(at, 1, f"{count.get(state, 0):,} ", color(token, True))
        at = grid.put(at, 1, f"{'queued' if state == 'pending' else state}   ", dim)
    last, due = pulse["last_start"], pulse["due_since"]
    late = due is not None and (now - due).total_seconds() > 3600 and (last is None or (now - last).total_seconds() > 3600)
    words = "no run yet" if last is None else f"last run started {_length((now - last).total_seconds())} ago"
    grid.put(1, 2, f"NOTHING IS PICKING UP WORK: {words}, an item has been due for {_length((now - due).total_seconds())}. Is your scheduler running?"[:w] if late else words,
             color("error", True) if late else dim)

    totals, seen = page["totals"], page["seen"]

    def heading(name: str, sections: tuple[str, ...]) -> str:
        total, before = sum(totals.get(s, 0) for s in sections), sum(seen.get(s, 0) for s in sections)
        here = sum(s in sections for s, _ in page["rows"])
        return f"{name} ({total:,})" if not before and here == total else f"{name} {before + 1:,}–{before + here:,} of {total:,}"

    rows: list[db.Run | str] = []
    if search:
        rows.append(heading(f"found for “{search}”", ("found",)) if totals.get("found") else f"nothing found for “{search}”")
        rows += [r for _, r in page["rows"]]
    else:
        opened = [r for s, r in page["rows"] if s == "open"]
        others = [r for s, r in page["rows"] if s != "open"]
        if not totals.get("open"):
            rows.append("nothing needs you")
        elif opened:
            rows += [heading("needs you", ("open",)), *opened]
        if others or not page["next"]:
            rows += [heading("lately", ("running", "rest")), *others]
    if page["next"]:
        rows.append("↓ more")
    items = [i for i, r in enumerate(rows) if not isinstance(r, str)]
    here = items[selected] if items else 0
    room = max(1, grid.height - 4)
    top = max(0, min(here - room // 2, len(rows) - room))
    for y, (i, r) in enumerate(list(enumerate(rows))[top:top + room], start=4):
        if r == "↓ more":
            grid.put(1, y, r, dim)
            continue
        if isinstance(r, str):
            at = grid.put(1, y, f"{r} ", color("ok" if r == "nothing needs you" else "fg", True))
            grid.put(at, y, "─" * max(0, 1 + w - at), color("table_border"))
            continue
        words, token = _look(r)
        grid.put(0, y, "▌" if i == here else " ", color("accent", True))
        grid.put(1, y, f"{words:<9}", color(token, True))
        grid.put(11, y, f"{r['job']}/{r['item_key']}"[:28], color("fg", i == here))
        grid.put(40, y, f"{_length((now - r['updated_at']).total_seconds()):>7}", dim)
        if words == "RUNNING" and (s := doing.get((r["job"], r["item_key"]))):  # what it is doing this moment
            does = {"think": "thinks", "say": "says", "told": "starts", "next": f"writes a {s['name'].rstrip('_')} call"}.get(s["kind"], s["name"].rstrip("_"))
            space = max(0, w - 49 - len(does) - 4)
            text = _line(s["text"][-1000:] if s["ended_at"] is None else s["text"])
            at = grid.put(49, y, f"{SPINNER[int(time.time() / TICK_S) % len(SPINNER)]} {does}  ", color("running", True))
            grid.put(at, y, text[-space:] if s["ended_at"] is None and s["kind"] in ("think", "say") else text[:space], plain)
            continue
        said = [] if words == "IN DOUBT" else [r["summary"] or r["prompt"]]
        grid.put(49, y, _line("; ".join(said + (r["doubts"] or [] if words in ("IN DOUBT", "FAILED") else [])))[:max(0, w - 48)], plain)


def draw_calls(grid: cells_.Grid, ledger: Ledger, since: str, kinds: list[db.Endpoint], rows: list[db.Effect], runs: list[str],
               totals: db.Totals, now: datetime) -> None:
    """Every call to the job's systems, as the proxy saw it: counted by kind on top, then one line each, newest first."""
    color = lambda token, bold=False: cells_.style(fg=theme_store_.get(token), bold=bold)
    dim, plain, border, w = color("banner_dim"), color("fg"), color("table_border"), grid.width - 2
    keys = "↑↓ enter the step that made it · f all/writes/problems · / find · esc back"
    title = f"calls · {ledger['job'] or 'all jobs'}{' / ' + ledger['item'] if ledger['item'] else ''}"
    at = grid.put(1, 0, f"{title} ", color("accent", True))
    keys = keys if at + len(keys) < w else "↑↓ enter f / esc"
    grid.put(at, 0, "─" * max(0, 1 + w - at - len(keys) - 1), border)
    grid.put(1 + w - len(keys), 0, keys, color("accent"))

    at = grid.put(1, 1, "all its runs: " if ledger["item"] else f"last {since}: ", dim)
    for number, word, token in ((totals["all"], "calls", "fg"), (totals["writes"], "writes", "ok"),
                                (totals["refused"], "refused", "error"), (totals["unanswered"], "no answer", "warn")):
        at = grid.put(at, 1, f"{number:,} ", color(token if number else "banner_dim", True))
        at = grid.put(at, 1, f"{word}   ", dim)
    at = grid.put(at, 1, f"showing {ledger['only']}", color("accent", ledger["only"] != "all"))
    if ledger["text"]:
        grid.put(at, 1, f" with “{_line(ledger['text'])}”", color("accent", True))

    y = 3
    room_kinds = max(3, grid.height // 4)
    for k in kinds[:room_kinds]:
        grid.put(1, y, f"{k['calls']:>6,}×", plain)
        at = grid.put(10, y, f"{k['method']:<6} /{k['route']}{_line(k['shape'])}"[:max(10, w - 44)], color("fg", k["writes"]))
        at = max(at + 2, w - 32)
        for number, word, token in ((k["ok"], "ok", "ok" if k["writes"] else "info"), (k["refused"], "refused", "error"),
                                    (k["unanswered"], "no answer", "warn")):
            if number:
                at = grid.put(at, y, f"{number:,} {word}  ", color(token, token != "info"))
        y += 1
    if len(kinds) > room_kinds:
        grid.put(10, y, f"and {len(kinds) - room_kinds} more kinds{'+' if len(kinds) == 50 else ''}", dim)
        y += 1
    grid.put(1, y, "─" * w, border)
    y += 1
    if not rows:
        grid.put(1, y, "no such calls" if ledger["text"] or ledger["only"] != "all" else "no calls through the proxy yet", dim)
        return

    sent: set[tuple] = set()  # a write that went through, to tell when the same content went again
    again: set[str] = set()
    for e in reversed(rows):
        if e["body_hash"] and e["method"] == "POST" and e["writes"] and e["status"] is not None and e["status"] < 400:
            mark = (e["job"], e["item_key"], e["route"], e["path"], e["body_hash"])
            if mark in sent:
                again.add(e["id"])
            sent.add(mark)
    room = max(1, grid.height - y - 1)
    here = max(0, min(ledger["selected"], len(rows) - 1))
    top = max(0, min(here - room // 2, len(rows) - room))
    for line, (i, e) in enumerate(list(enumerate(rows))[top:top + room], start=y):
        glyph, token, words = _verdict(e)
        grid.put(0, line, "▌" if i == here else " ", color("accent", True))
        grid.put(1, line, f"{e['started_at'].astimezone():%d %b %H:%M:%S}", dim)
        grid.put(17, line, glyph, color(token, glyph != "r"))
        x = 19
        if not ledger["item"]:
            grid.put(x, line, f"{e['job']}/{e['item_key']}"[:22], color("fg", i == here))
            x += 24
        elif e["worker"] in runs:
            grid.put(x, line, f"run {runs.index(e['worker']) + 1}", dim)
            x += 8
        tail = words if e["status"] is None or e["status"] >= 400 else f"{words}  {(e['ended_at'] - e['started_at']).total_seconds():.1f}s" if e["ended_at"] else words
        tail += "  same content again" if e["id"] in again else ""
        space = max(10, w - x - min(len(tail), 34) - 2)
        grid.put(x, line, f"{e['method']:<6} /{e['route']}{_line(e['path'])}"[:space], color("fg", i == here))
        grid.put(x + space + 1, line, _line(tail)[:max(0, w - x - space)], color("warn" if e["id"] in again else token, token in ("error", "warn")))
    before, matching = len(ledger["pages"]) * CALL_LIMIT, totals[ledger["only"]]
    if before or matching > len(rows):
        grid.put(1, grid.height - 1, f"{before + 1:,}–{before + len(rows):,} of {matching:,}, newest first{' · ↓ older' if before + len(rows) < matching else ''}", dim)


def draw_item(grid: cells_.Grid, story: Story, chosen: int | None, cursor: str | None, now: datetime) -> list[Node]:
    """One item: its lanes over time, its claim against the calls the proxy saw, and one run (chosen, or the newest) as a graph
    beside the step at the cursor (or the newest). Returns the run's steps, in the order they are drawn."""
    run, every, attempts = story["item"], story["nodes"], story["attempts"]
    color = lambda token, bold=False: cells_.style(fg=theme_store_.get(token), bold=bold)
    dim, plain, border, w = color("banner_dim"), color("fg"), color("table_border"), grid.width - 2
    spin = SPINNER[int(time.time() / TICK_S) % len(SPINNER)]
    number = len(attempts) - 1 if chosen is None else chosen
    attempt = attempts[number] if attempts else None
    shown = [i for i, n in enumerate(every) if attempt and n["worker"] == attempt["worker"]]
    at_row = next((r for r, i in enumerate(shown) if every[i]["id"] == cursor), None)
    here = every[shown[at_row if at_row is not None else -1]] if shown else None
    live = attempt is not None and attempt["ended_at"] is None
    following = at_row is None and number == len(attempts) - 1 and story["upto"] is None
    then = now if following else (here["ended"] or now) if at_row is not None else attempt["ended_at"] or now

    keys = "↑↓ step · ←→ run · w where from · enter read · l live · c calls · a answer · x checked · esc back"
    at = grid.put(1, 0, f"{run['job']} / {run['item_key']} ", color("accent", True))
    keys = keys if at + len(keys) < w else "↑↓ ←→ w enter l c a x esc"
    grid.put(at, 0, "─" * max(0, 1 + w - at - len(keys) - 1), border)
    grid.put(1 + w - len(keys), 0, keys, color("accent"))

    # The item as it stood: from its row when live, else from its attempts and questions up to then.
    begun = [a for a in attempts if a["started_at"] <= then]
    ended = [a for a in begun if a["ended_at"] and a["ended_at"] <= then]
    asked = [q for q in story["waits"] if q["created_at"] <= then and not (q["answered_at"] and q["answered_at"] <= then)
             and not (q["consumed_at"] and q["consumed_at"] <= then)]
    view = run
    if not following and begun:
        last = ended[-1] if ended else None
        state = "running" if begun[-1] not in ended else last["state"]
        view = {**run, "state": "pending" if state == "waiting" and not asked else state, "doubts": last["doubts"] if last else None, "checked_by": None}
    words, token = _look(view)
    since = begun[-1]["ended_at"] if begun and begun[-1] in ended else begun[-1]["started_at"] if begun else run["created_at"]
    at = grid.put(1, 1, f"{spin if words == 'RUNNING' and following else '●'} {words}", color(token, True))
    at = grid.put(at, 1, f"  for {_length((then - since).total_seconds())}", dim)
    if attempts:
        at = grid.put(at, 1, f"   run {story['first'] + number + 1:,} of {story['total']:,}", plain)
        at = grid.put(at, 1, f", {'from the request' if attempt['mode'] == 'prompt' else 'after an answer' if attempt['mode'] == 'answer' else 'continues the last'}", dim)
    if view["checked_by"]:
        at = grid.put(at, 1, f"   checked by {_line(view['checked_by'])}", dim)
    grid.put(at, 1, "   LIVE" if following and live else f"   {then.astimezone():%a %d %b %H:%M:%S %Z}", color("running" if following and live else "banner_dim", following and live))
    grid.put(1, 2, _line(run["prompt"])[:w], plain)

    # Lanes: all runs on one time axis.
    x0, width = 1 + LANE_LABEL, max(12, w - LANE_LABEL)
    spans = spans_of(attempts, now, width)
    for name, y in (("agent", 5), ("systems", 6), ("people", 7)):
        grid.put(1, y, name, color("fg", True))
    free_from = 0
    for s in spans:
        if s["idle"]:
            if s["start"] <= then:
                label = f"· {_length((min(s['end'], then) - s['start']).total_seconds())} ·"
                grid.put(x0 + s["x"] + max(0, (GAP - len(label)) // 2), 5, label[:GAP], dim)
        elif s["x"] >= free_from:
            label = f"{s['start'].astimezone():%a %d %H:%M}"
            if s["x"] + len(label) <= width:
                grid.put(x0 + s["x"], 4, label, color("accent", True) if attempt and s["start"] <= attempt["started_at"] <= s["end"] else dim)
                free_from = s["x"] + len(label) + 1
    for a in begun:
        first, stop = column(spans, a["started_at"]), min(a["ended_at"] or now, then)
        if first is not None:
            grid.put(x0 + first, 5, "─" * (column(spans, stop) - first + 1), border)
    for n in every:
        x = column(spans, n["began"])
        if x is not None and n["began"] <= then and n["kind"] == "call":
            stop = column(spans, min(n["ended"] or then, then))
            grid.put(x0 + x, 5, "█" * (max(x, stop or x) - x + 1), color("error" if n["error"] else "accent"))
    rank = {"r": 0, "W": 1, "?": 2, "✗": 3}  # of several in one column, the one that matters
    drawn: dict[int, int] = {}
    for e in story["effects"]:
        x, (glyph, token, _) = column(spans, e["started_at"]), _verdict(e)
        if x is not None and e["started_at"] <= then and rank[glyph] >= drawn.get(x, -1):
            grid.put(x0 + x, 6, glyph, color(token, glyph != "r"))
            drawn[x] = rank[glyph]
    for q in story["waits"]:
        for t, glyph, token in ((q["created_at"], "?", "warn"), (q["answered_at"], "!", "ok")):
            if t and t <= then and (x := column(spans, t)) is not None:
                grid.put(x0 + x, 7, glyph, color(token, True))
    for a in ended:  # after the blocks: how each run ended
        if (x := column(spans, a["ended_at"])) is not None:
            glyph, token = {"done": ("✓", "ok"), "failed": ("✗", "error"), "waiting": ("?", "warn")}.get(a["state"], ("↻", "paused"))
            grid.put(x0 + x, 5, glyph, color(token, True))
    if not following and here and (x := column(spans, here["began"])) is not None:
        grid.put(x0 + x, 8, "▲", color("warn", True))

    # The claim against the calls.
    y = 9
    if ended:
        grid.put(1, y, "agent says    ", dim)
        grid.put(15, y, _line(ended[-1]["summary"] or "nothing")[:max(0, w - 14)], plain)
        doubts = view["doubts"] or []
        writes = [e for e in story["effects"] if e["writes"] and e["started_at"] <= then]
        worked = sum(e["status"] is not None and e["status"] < 400 for e in writes)
        grid.put(1, y + 1, "systems say   ", dim)
        if not doubts:
            grid.put(15, y + 1, f"{worked} of {len(writes)} writes went through" if writes else "nothing was written", plain)
        for d in doubts[:3]:
            y += 1
            grid.put(15, y, f"✗ {_line(d)}"[:max(0, w - 14)], color("error", True))
        y += 1 if doubts else 2
    if asked:
        grid.put(1, y, f"waiting for   {_line(asked[-1]['question'].get('text') or json.dumps(asked[-1]['question']))}"[:w], color("warn", True))
        y += 1
    if not here:
        grid.put(1, y + 1, "the next pass of run.py takes it" if not attempts else f"{spin} starting" if live else "no steps were recorded for this run", dim)
        return []

    # The graph on the left, the step on the right; in a narrow terminal below it.
    beside = w >= 100
    gw = w * 11 // 20 if beside else w
    top, bottom = y + 1, grid.height - 1 if beside else y + 1 + (grid.height - y) * 3 // 5
    grid.put(1, top, "─" * w, border)
    room = max(1, bottom - top - 1)
    row_here = at_row if at_row is not None else len(shown) - 1
    first_row = max(0, len(shown) - room) if at_row is None else max(0, min(row_here - room // 2, len(shown) - room))
    place = {i: r for r, i in enumerate(shown)}
    me = shown[row_here]
    came, uses = sorted({place[i] for i in here["sources"].values() if i in place and i != me}), [r for r, i in enumerate(shown) if me in every[i]["sources"].values()]
    chain, todo = {me}, [me]  # everything the step rests on
    while todo:
        n = every[todo.pop()]
        for i in {*n["sources"].values(), *([n["lead"]] if n["lead"] is not None else [])} - chain:
            chain.add(i)
            todo.append(i)
    agents = list(dict.fromkeys(every[i]["agent"] for i in shown))
    alive = {a: (min(r for r, i in enumerate(shown) if every[i]["agent"] == a), max(r for r, i in enumerate(shown) if every[i]["agent"] == a)) for a in agents}
    alive[""] = (0, len(shown) - 1)
    cols = {a: c * 2 for c, a in enumerate(["", *[a for a in agents if a]][:6])}
    clip = (1, 0, gw, grid.height)
    for r in range(first_row, min(len(shown), first_row + room)):
        n, line = every[shown[r]], top + 1 + r - first_row
        lit = at_row is None or shown[r] in chain or r in uses
        if came and came[0] <= r <= row_here:  # where its values came from
            grid.put(1, line, "╰▶" if r == row_here else "╭─" if r == came[0] else "├─" if r in came else "│", color("info", True))
        if uses and row_here <= r <= uses[-1]:  # what used its values
            grid.put(3, line, "╭─" if r == row_here else "╰▶" if r == uses[-1] else "├▶" if r in uses else "│", color("queued", True))
        grid.put(6, line, f"{_length((n['began'] - attempt['started_at']).total_seconds()):>6}", dim)
        glyph, token = _look_of(n)
        mine = cols.get(n["agent"], 10)
        for a, c in cols.items():
            if alive[a][0] <= r <= alive[a][1]:
                grid.put(14 + c, line, "│", border)
        if n["agent"] and r == alive[n["agent"]][0]:
            grid.put(14, line, "├" + "─" * (mine - 1), border)
        running = n["ended"] is None and live
        grid.put(14 + mine, line, spin if running else glyph, color(token if lit else "table_border", True))
        took = f" {(n['ended'] - n['began']).total_seconds():.1f}s" if n["ended"] and n["ended"] > n["began"] else ""
        x = 15 + max(cols.values()) + 1
        if r == row_here:
            grid.put(5, line, "▌", color("accent", True))
        if n["effects"]:
            worst = max(n["effects"], key=lambda e: rank[_verdict(e)[0]])
            more = f" +{len(n['effects']) - 1}" if len(n["effects"]) > 1 else ""
            x = grid.put(x, line, f"{_line(_call(worst))}{more}  ", color(_verdict(worst)[1] if lit else "table_border", True), clip)
        who = f"{n['agent']}: " if n["agent"] else ""
        text = _line(n["title"][-400:] if running and n["kind"] in ("think", "say") else n["title"])
        space = max(0, gw - x - len(took) - len(who))
        text = text[-space:] if running and n["kind"] in ("think", "say") else text[:space]  # a thought in progress shows its end
        grid.put(x, line, who + text, color("fg" if lit else "table_border", r == row_here), clip)
        grid.put(1 + gw - len(took), line, took, dim)

    # The step itself.
    px, pw, py = (gw + 3, w - gw - 3, top + 1) if beside else (1, w, bottom + 1)
    pane = grid.height - py - 1
    out: list[tuple[str, int]] = []
    wrap = lambda text, limit: [p for part in re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", " ", text).splitlines() for p in textwrap.wrap(part, max(10, pw)) or [""]][:limit]
    kind = {"told": "was told", "think": "thought", "say": "said", "call": "called", "next": "is writing", "system": "reached a system outside any call", "end": "ended"}[here["kind"]]
    out.append((f"{here['agent'] or 'agent'} {kind}{', cut off here' if here['cut'] else ''}", color(_look_of(here)[1], True)))
    for e in here["effects"]:
        out.append((_call(e), color(_verdict(e)[1], True)))
    by_source: dict[int, list[str]] = {}
    for f, i in here["sources"].items():
        if i != me:
            by_source.setdefault(i, []).append(f)
    for i, found in sorted(by_source.items(), reverse=True)[:5]:
        n = every[i]
        run_no = next((k for k, a in enumerate(attempts) if a["worker"] == n["worker"]), number)
        origin = f"run {story['first'] + run_no + 1:,}, " if run_no != number else ""
        values = f"{', '.join(found[:4])}{'…' if len(found) > 4 else ''}"
        if n["kind"] in ("think", "say") and here["kind"] == "call":  # worked out, or made up
            out.append((f"! {values}  first came up in its own thinking, no result had it", color("warn", True)))
        else:
            out.append((f"← {values}  from {origin}{'the request' if n['kind'] == 'told' else _line(n['title'])}", color("info")))
    if here["new"]:
        out.append((f"! not seen in any step before: {', '.join(here['new'][:6])}", color("warn")))
    for r in uses[:4]:
        out.append((f"→ used by  {_line(every[shown[r]]['title'])}", color("queued")))
    out.append(("", plain))
    body = here["text"]
    if here["kind"] == "call":
        try:
            args = json.loads(body)
            body = args["command"] if set(args) <= {"command", "description", "timeout"} and "command" in args else "\n".join(f"{k}: {v}" for k, v in args.items())
        except (ValueError, AttributeError, KeyError, TypeError):
            pass
    lines = wrap(body, 2000)
    if here["ended"] is None and here["kind"] in ("think", "say"):
        lines = lines[-max(1, pane - len(out)):]  # what is being thought now
        lines[-1:] = [f"{lines[-1]}▌"] if lines else ["▌"]
    elif here["output"]:
        lines = lines[:max(3, (pane - len(out)) // 2)]
    out += [(p, plain) for p in lines]
    if here["output"]:
        out.append(("── in doubt" if here["kind"] == "end" else "── came back", border))
        out += [(p, color("error") if here["error"] else dim) for p in wrap(here["output"], pane)]
    for r, (text, style) in enumerate(out[:pane]):
        grid.put(px, py + r, text[:pw], style)
        if beside:
            grid.put(gw + 1, py + r, "│", border)
    return [every[i] for i in shown]


def watch() -> None:
    parser = argparse.ArgumentParser(prog="python -m cron.watch", description="What needs a person, and any item's whole story.")
    parser.add_argument("job", nargs="?", help="one job; default all")
    parser.add_argument("item", nargs="?", help="open this item")
    parser.add_argument("--as", dest="by", default="", help="your name: needed to answer a question or mark a result as checked")
    parser.add_argument("--since", type=int, default=7, metavar="DAYS", help="how far back the list goes; what needs you is always in it (default 7)")
    parser.add_argument("--calls", nargs="?", const="all", choices=["all", "writes", "problems"],
                        help="start on the calls made to the job's systems (the job's, or the item's)")
    parser.add_argument("--once", action="store_true", help="print one screen as text and exit")
    parser.add_argument("--run", type=int, metavar="N", help="with an item: its Nth run instead of the newest")
    parser.add_argument("--width", type=int, default=0, help="--once: columns")
    parser.add_argument("--height", type=int, default=0, help="--once: lines")
    args = parser.parse_args()
    url = os.environ.get("MICRO_CC_POSTGRES_URL")
    if not url:
        sys.exit("MICRO_CC_POSTGRES_URL must be set: the database your runs use")
    conn = db.connect(url)
    title, period = args.job or "all jobs", f"{args.since} day{'s' * (args.since != 1)}"

    steps: dict[int, db.Step] = {}  # of the open item, added to as they come

    def load(job: str, key: str, upto: int | None = None, worker: str = "") -> Story | None:
        """upto: end the loaded runs at this attempt id. worker: make sure that run is among them."""
        run = db.item(conn, job, key)
        if run is None:
            return None
        ids = db.attempt_ids(conn, job, key)
        if worker and worker in (workers := [i[1] for i in ids]):
            at = workers.index(worker)
            upto = None if at >= len(ids) - ATTEMPT_LIMIT else ids[at][0]
        attempts, effects, waits = db.history(conn, job, key, ATTEMPT_LIMIT, upto)
        last = next((i for i, (n, _) in enumerate(ids) if attempts and n == attempts[-1]["id"]), len(ids) - 1)
        newest = max((s["updated_at"] for s in steps.values()), default=None)  # and a little more: commits don't come in the order of their times
        steps.update({s["id"]: s for s in db.steps(conn, job, key, newest and newest - timedelta(seconds=3), STEP_LIMIT)})
        mine = {a["worker"] for a in attempts}
        nodes = graph_of([steps[i] for i in sorted(steps) if steps[i]["worker"] in mine], effects, attempts)
        return Story(item=run, attempts=attempts, effects=effects, waits=waits, nodes=nodes, first=max(0, last + 1 - len(attempts)),
                     total=len(ids), upto=upto)

    def have(job: str, key: str, story: Story, chosen: int | None) -> Story:
        """The chosen run's steps, also when they are older than the item's newest ones."""
        if not story["attempts"]:
            return story
        worker = story["attempts"][-1 if chosen is None else chosen]["worker"]
        if any(s["worker"] == worker for s in steps.values()):
            return story
        found = db.run_steps(conn, job, key, worker, None, STEP_LIMIT)
        steps.update({s["id"]: s for s in found})
        return load(job, key, story["upto"]) if found else story

    def load_list(search: str, start: db.Start | None) -> tuple[list[db.Tally], db.Pulse, db.Page, dict[tuple[str, str], db.Step]]:
        since_s = args.since * 86400
        return (db.tallies(conn, args.job, since_s), db.pulse(conn, args.job), db.item_page(conn, args.job, since_s, search, start, LIST_LIMIT),
                {(s["job"], s["item_key"]): s for s in db.doing_now(conn, args.job)})

    def load_calls(ledger: Ledger) -> tuple[list[db.Endpoint], list[db.Effect], list[str], db.Totals]:
        since_s, job, key = args.since * 86400, ledger["job"], ledger["item"]
        return (db.endpoints(conn, job, key, since_s, ledger["text"]),
                db.calls(conn, job, key, since_s, ledger["only"], ledger["text"], CALL_LIMIT, ledger["pages"][-1] if ledger["pages"] else None),
                [w for _, w in db.attempt_ids(conn, job, key)] if key else [],
                db.call_totals(conn, job, key, since_s, ledger["text"]))

    try:
        story = load(args.job, args.item) if args.item else None
        listed = load_list("", None)
        ledger = Ledger(job=args.job, item=args.item, only=args.calls, text="", selected=0, pages=[]) if args.calls else None
        called = load_calls(ledger) if ledger else None
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        sys.exit(NO_TABLES)
    if args.item and story is None:
        sys.exit(f"{args.job} has no item {args.item}")
    if args.run and not (story and 1 <= args.run <= story["total"]):
        sys.exit(f"--run {args.run}: name an item and one of its runs{f', 1 to {story["total"]}' if story else ''}")
    run_at: int | None = None
    if args.run:
        story = load(args.job, args.item, worker=db.attempt_ids(conn, args.job, args.item)[args.run - 1][1])
        run_at = args.run - 1 - story["first"]
        story = have(args.job, args.item, story, run_at)

    if args.once:
        size = shutil.get_terminal_size(fallback=(120, 40))
        grid = cells_.Grid(args.width or size.columns, args.height or size.lines)
        if ledger:
            draw_calls(grid, ledger, period, *called, datetime.now(timezone.utc))
        elif story:
            draw_item(grid, story, run_at, None, datetime.now(timezone.utc))
        else:
            draw_list(grid, title, period, *listed, "", 0, datetime.now(timezone.utc))
        print("\n".join(grid.to_lines() if sys.stdout.isatty() else [grid.row_text(y).rstrip() for y in range(grid.height)]))
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("cron.watch needs a terminal (docker run -it); --once prints one screen")

    selected, search = 0, ""                       # the list
    chosen: int | None = run_at                   # the run of the open item, among the loaded ones; None = the newest
    pages: list[db.Start] = []                    # where each later page of the list begins, up to the one shown
    cursor: str | None = None                      # id of the step looked at; None = the newest, so the screen follows the run
    drawn: list[Node] = []                         # the run's steps as they are on the screen
    page: tuple[str, list[str], int] | None = None # a text being read: title, its lines, first one shown
    typing: tuple[str, str] | None = None          # what for (find | answer | approval), what was typed
    asked: db.Wait | None = None                   # the question being answered
    note = ""                                      # last line of the screen
    loaded, took = time.monotonic(), 0.0           # when we last read Postgres, and how long that needed
    fd, out, decode = sys.stdin.fileno(), sys.stdout, codecs.getincrementaldecoder("utf-8")("ignore").decode
    keyed: list[str] = []                          # pressed, not handled yet
    saved = termios.tcgetattr(fd)
    out.write(alt_screen_._enter() + "\x1b[?25l")
    tty.setcbreak(fd)
    prev: cells_.Grid | None = None
    try:
        while True:
            now = datetime.now(timezone.utc)
            items = [r for _, r in listed[2]["rows"]]
            selected = max(0, min(selected, len(items) - 1))
            size = shutil.get_terminal_size(fallback=(120, 40))
            if cells_.reset_styles_if_full():
                prev = None
            grid = cells_.Grid(max(40, size.columns), max(16, size.lines))
            if page:
                grid.put(1, 0, _line(page[0])[:grid.width - 22], cells_.style(fg=theme_store_.get("accent"), bold=True))
                grid.put(grid.width - 19, 0, "↑↓ scroll · esc back", cells_.style(fg=theme_store_.get("accent")))
                for y, text in enumerate(page[1][page[2]:page[2] + grid.height - 3], start=2):
                    grid.put(1, y, text, cells_.style(fg=theme_store_.get("fg")))
            elif ledger:
                draw_calls(grid, ledger, period, *called, now)
            elif story:
                drawn = draw_item(grid, story, chosen, cursor, now)
            else:
                draw_list(grid, title, period, *listed, search, selected, now)
            if typing or note:
                label = {"find": "find: ", "answer": "answer: ", "approval": "y or n, then a remark if you like: "}[typing[0]] if typing else ""
                shown = f"{label}{typing[1][-(grid.width - len(label) - 4):]}█" if typing else note
                grid.put(0, grid.height - 1, " " * grid.width)
                grid.put(1, grid.height - 1, shown, cells_.style(fg=theme_store_.get("warn"), bold=True))
            out.write(alt_screen_.BEGIN_SYNCHRONIZED_OUTPUT + cells_.diff(prev, grid) + alt_screen_.END_SYNCHRONIZED_OUTPUT)
            out.flush()
            prev = grid

            if select.select([fd], [], [], 0 if keyed else TICK_S)[0]:
                raw = os.read(fd, 65536)
                if not raw:  # the terminal is gone
                    break
                keyed += KEYS.findall(decode(raw))  # a held arrow key sends several in one read
            key = keyed.pop(0) if keyed else ""
            while typing and key.isprintable() and keyed and keyed[0].isprintable():  # pasted text at once
                key += keyed.pop(0)
            csi_u = re.fullmatch(r"\x1b\[(\d+)(?:;(\d+))?(?::\d+)?u", key)  # keys as Kitty and others send them
            if csi_u:
                code, mods = int(csi_u.group(1)), int(csi_u.group(2) or 1) - 1
                key = "\x03" if mods & 4 and code in (99, 67) else chr(code)
            step = {"\x1b[A": -1, "\x1bOA": -1, "k": -1, "\x1b[B": 1, "\x1bOB": 1, "j": 1, "\x1b[5~": -15, "\x1b[6~": 15}.get(key, 0)
            fresh = False  # read Postgres again at once
            try:
                if key == "\x03":
                    break
                if key:
                    note = ""
                if typing:
                    kind, text = typing
                    if key == "\x1b":
                        typing = None
                    elif key in ("\x7f", "\b"):
                        typing = (kind, text[:-1])
                    elif key and not key.startswith("\x1b"):
                        typing = (kind, text + "".join(c for c in key if c.isprintable()))
                    if typing and key.endswith(("\r", "\n")):
                        kind, text = kind, typing[1].strip()
                        if kind == "find" and ledger:
                            ledger, typing, fresh = {**ledger, "text": text, "selected": 0, "pages": []}, None, True
                        elif kind == "find":
                            search, selected, typing, fresh, pages = text, 0, None, True, []
                        elif kind == "approval" and text[:1].lower() not in ("y", "n"):
                            note, typing = "start with y or n: nothing was sent", None
                        elif text:
                            word, _, rest = text.partition(" ")
                            value = {"approved": word[0].lower() == "y", "text": rest.strip()} if kind == "approval" else {"text": text}
                            said = db.answer(conn, str(asked["id"]), value, args.by)
                            note = {"delivered": "sent: the next pass goes on with it", "duplicate": "somebody has answered already",
                                    "closed": "too late: the question is closed", "not_found": "the question is gone"}[said]
                            typing, chosen, cursor, fresh = None, None, None, True
                elif page:
                    if key in ("\x1b", "q"):
                        page = None
                    elif step:
                        page = (page[0], page[1], max(0, min(page[2] + step, len(page[1]) - grid.height + 3)))
                elif ledger:
                    rows = called[1]
                    if key in ("\x1b", "q"):
                        ledger, fresh = None, True
                    elif step:
                        if step > 0 and rows and ledger["selected"] >= len(rows) - 1 and len(ledger["pages"]) * CALL_LIMIT + len(rows) < called[3][ledger["only"]]:
                            ledger, fresh = {**ledger, "pages": [*ledger["pages"], rows[-1]["seq"]], "selected": 0}, True
                        elif step < 0 and ledger["selected"] == 0 and ledger["pages"]:
                            ledger, fresh = {**ledger, "pages": ledger["pages"][:-1], "selected": CALL_LIMIT - 1}, True
                        else:
                            ledger["selected"] = max(0, min(ledger["selected"] + step, len(rows) - 1))
                    elif key == "f":
                        ledger, fresh = {**ledger, "only": {"all": "writes", "writes": "problems", "problems": "all"}[ledger["only"]], "selected": 0, "pages": []}, True
                    elif key == "/":
                        typing = ("find", "")
                    elif key in ("\r", "\n") and rows:  # to the step that made the call
                        e = rows[min(ledger["selected"], len(rows) - 1)]
                        steps.clear()
                        _facts.clear()
                        story, ledger = load(e["job"], e["item_key"], worker=e["worker"]), None
                        chosen = next((i for i, a in enumerate(story["attempts"]) if a["worker"] == e["worker"]), None)
                        story = have(e["job"], e["item_key"], story, chosen)
                        node = next((n for n in story["nodes"] if any(made["id"] == e["id"] for made in n["effects"])), None)
                        cursor = node["id"] if node else None
                elif key == "c":
                    ledger = Ledger(job=story["item"]["job"] if story else args.job, item=story["item"]["item_key"] if story else None,
                                    only="all", text="", selected=0, pages=[])
                    fresh = True
                elif key in ("a", "x") and not args.by:
                    note = "start with --as YOURNAME, so that the record says who it was"
                elif key == "x":
                    run = story["item"] if story else items[selected] if items else None
                    if run and db.check_item(conn, run["job"], run["item_key"], args.by):
                        note, fresh = f"{run['item_key']} checked by {args.by}", True
                    elif run:
                        note = "only a failed result or one in doubt can be checked off"
                elif story:
                    spot = next((i for i, n in enumerate(drawn) if n["id"] == cursor), len(drawn) - 1)
                    if key in ("\x1b", "q"):
                        story, chosen, cursor, fresh = None, None, None, True
                        steps.clear()
                        _facts.clear()
                    elif key in ("\x1b[D", "\x1bOD", "h", "\x1b[C", "\x1bOC"):  # left and right: the run before and after
                        n, job, item_key = len(story["attempts"]), story["item"]["job"], story["item"]["item_key"]
                        to = (n - 1 if chosen is None else chosen) + (1 if key[-1] == "C" else -1)
                        if to < 0 and story["first"]:  # earlier runs: load those that end where these begin
                            story = load(job, item_key, story["attempts"][0]["id"])
                            chosen = max(0, len(story["attempts"]) - 2)
                        elif to >= n and story["upto"] is not None:  # later ones again, around the run shown
                            ids = db.attempt_ids(conn, job, item_key)
                            at = story["first"] + n  # the run wanted, counted from 0
                            end = at + ATTEMPT_LIMIT - 2  # the last run of the window that has it second
                            story = load(job, item_key, ids[end][0] if end < len(ids) - 1 else None)
                            chosen = max(0, at - story["first"])
                        else:
                            chosen = max(0, to) if to < n - 1 or story["upto"] is not None else None
                        story, cursor = have(job, item_key, story, chosen), None
                    elif step < 0 and drawn and spot <= 0:  # earlier steps of this run, when it has more than were loaded
                        first = min((s for s in steps.values() if s["worker"] == drawn[0]["worker"]), key=lambda s: s["id"])
                        older = db.run_steps(conn, story["item"]["job"], story["item"]["item_key"], first["worker"], first["id"], STEP_LIMIT)
                        steps.update({s["id"]: s for s in older})
                        cursor, fresh, note = drawn[0]["id"], bool(older), "" if older else "the first step"
                    elif step and drawn:
                        spot += step
                        cursor = drawn[max(0, spot)]["id"] if spot < len(drawn) else None  # past the last one: follow again
                    elif key in ("\x1b[F", "\x1bOF", "\x1b[4~", "G", "l"):
                        if key == "l" and story["upto"] is not None:
                            story = load(story["item"]["job"], story["item"]["item_key"])
                        chosen, cursor = None if key == "l" else chosen, None
                    elif key in ("\x1b[H", "\x1bOH", "\x1b[1~", "g") and drawn:
                        cursor = drawn[0]["id"]
                    elif key == "w" and drawn:  # back along the graph: the last step it took a value from, else the thought behind it
                        every, n = story["nodes"], drawn[spot]
                        back = [i for i in n["sources"].values() if every[i]["id"] != n["id"]] or ([n["lead"]] if n["lead"] is not None else [])
                        if back:
                            origin = every[max(back)]
                            cursor = origin["id"]
                            chosen = next((i for i, a in enumerate(story["attempts"]) if a["worker"] == origin["worker"]), chosen)
                        else:
                            note = "it uses no value from an earlier step"
                    elif key == "a":
                        asked = db.open_question(conn, story["item"]["job"], story["item"]["item_key"])
                        note = "" if asked else "no open question"
                        typing = ("approval" if asked["kind"] == "approval" else "answer", "") if asked else None
                    elif key in ("\r", "\n") and drawn:
                        n = drawn[spot]
                        result = db.whole_result(conn, story["item"]["project_dir"], n["id"].rsplit("/", 1)[-1]) if n["kind"] == "call" and not n["agent"] else None
                        text = "\n\n── came back ──\n\n".join(filter(None, [n["text"], result or n["output"]])) or n["title"]
                        lines = [re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", part) for raw_line in text.expandtabs(4).splitlines()
                                 for part in textwrap.wrap(raw_line, grid.width - 3, replace_whitespace=False, drop_whitespace=False) or [""]]
                        page = (n["title"], lines, 0)
                elif key == "q" or key == "\x1b" and not search:
                    break
                elif key == "\x1b":
                    search, pages, selected, fresh = "", [], 0, True
                elif key == "/":
                    typing = ("find", "")
                elif step:
                    if step > 0 and selected >= len(items) - 1 and listed[2]["next"]:
                        pages, selected, fresh = [*pages, listed[2]["next"]], 0, True
                    elif step < 0 and selected == 0 and pages:
                        pages, selected, fresh = pages[:-1], LIST_LIMIT - 1, True
                    else:
                        selected += step
                elif key in ("\r", "\n") and items:
                    run, chosen, cursor = items[selected], None, None
                    story = load(run["job"], run["item_key"])

                busy = story["item"]["state"] == "running" if story else bool(listed[3])
                if fresh or time.monotonic() - loaded > max(0.4 if busy else 2, 4 * took):  # a run of thousands of steps is read less often, so keys stay quick
                    began = time.monotonic()
                    if ledger:
                        called = load_calls(ledger)
                    elif story:
                        job, item_key = story["item"]["job"], story["item"]["item_key"]
                        worker = "" if chosen is None else story["attempts"][chosen]["worker"]
                        story = load(job, item_key, story["upto"])
                        if worker:  # a new run slides the loaded ones: stay on the same run
                            if all(a["worker"] != worker for a in story["attempts"]):
                                story = load(job, item_key, worker=worker)
                            chosen = next((i for i, a in enumerate(story["attempts"]) if a["worker"] == worker), None)
                            story = have(job, item_key, story, chosen)
                    else:
                        listed = load_list(search, pages[-1] if pages else None)
                    loaded = time.monotonic()
                    took = loaded - began
            except psycopg.OperationalError as e:
                note, loaded = f"Postgres can't be reached, trying again ({type(e).__name__})", time.monotonic()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h" + alt_screen_._exit())
        out.flush()


if __name__ == "__main__":
    watch()
