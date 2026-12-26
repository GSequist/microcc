"""Writes down what a run thinks and does while it happens, into cron_trace: watch.py draws it live and any time later."""

import json
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TypedDict

import psycopg

from micro_cc.utils.msg_store_ import _get_storage_dir

from cron import db

EVERY_S = 0.3            # how often new steps are stored
TEXT_CHARS = 20_000      # of a thought or a call's arguments
OUTPUT_CHARS = 4_000     # of a result; the main agent's whole ones are in its transcript
_STARTED = re.compile(r"STARTED — (\S+) running detached as pid \d+ \(log: (.+?)/headless\.log\)")  # what a spawn returns
_WATCH = re.compile(r"Watch started: (\S+) — (.*?)\. Matching output")   # plain watches are in no file, only in the stream
_UNWATCH = re.compile(r"Watch (\S+) stopped")
_WATCH_OVER = re.compile(r"^\[monitor: (.+?)\] (?:stream ended|timed out after|reached its time limit|stopped automatically)", re.M)
_LOOP_EVENTS = ("text_delta", "thinking_delta", "tool_use_start", "tool_call", "final_text")  # the agent's loop is still going


class Source(TypedDict):
    path: Path
    offset: int
    agent: str           # "" is the main agent, else the subagent's name
    parent: str | None   # the call that started the subagent
    row: int             # lines read so far
    last: float          # time of the last line


class Draft(TypedDict):
    """A step as it grows; stored again whenever it changed."""
    key: str
    agent: str
    parent: str | None
    kind: str            # told | think | say | call | next (the call it is writing right now)
    name: str
    text: str
    output: str
    error: bool
    began: float         # time.time() of this machine
    ended: float | None
    changed: bool


def note_background(found: dict[str, db.Background], filed: dict[str, int | None], turns: int, storage: Path) -> None:
    """Add what micro-cc's records show; mark done only on proof. headless removes a record both when it reports the work as
    finished and when it kills it on the way out: only the first is followed by more of the agent's loop (turns). filed:
    key -> None while recorded, else the turns at which the record went."""
    def read(name: str) -> dict:
        try:
            return json.loads((storage / name).read_text())
        except (OSError, ValueError):
            return {}

    here: set[str] = set()
    for folder, sub in (read("tracked_subagents.json").get("subagents") or {}).items():
        status, summary = sub.get("status"), str(sub.get("summary") or "")
        cut = status == "FAILED" and (not sub.get("closed") or summary.startswith("stopped by"))
        read_by_boss = bool(sub.get("notified")) and status != "RUNNING" and not cut
        here.add(key := f"subagent {folder}")
        found[key] = db.Background(kind="subagent", what=Path(folder).name, done=read_by_boss)
    for pid, job in (read("bgprocs.json").get("jobs") or {}).items():
        here.add(key := f"job {pid} {job.get('started_at')}")
        found[key] = db.Background(kind="job", what=str(job.get("command"))[:300], done=False)
    monitors = read("monitors.json")
    for kind, records in (("watch", monitors.get("watches")), ("poll", monitors.get("polls"))):
        for rec_id, record in (records or {}).items():
            what = str(record.get("description") or record.get("command") or rec_id)[:300]
            here.add(key := f"{kind} {rec_id}")
            found[key] = db.Background(kind=kind, what=what, done=False)
    for key in here:
        filed[key] = None
    for key in filed.keys() - here:
        if filed[key] is None:
            filed[key] = turns
        elif turns > filed[key]:
            found[key]["done"] = True


def reap_orphans() -> None:
    """In the container we are pid 1, so a `cmd &` job ends up our child: unreaped it stays a zombie, which headless takes for
    running and waits for. Ours to wait for (headless, a gather) share our session; bash_ jobs have their own."""
    ours = os.getsid(0)
    for stat_file in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, parent, _, session = stat_file.read_text().rsplit(")", 1)[1].split()[:4]
            if state == "Z" and int(parent) == os.getpid() and int(session) != ours:
                os.waitpid(int(stat_file.parent.name), os.WNOHANG)
        except (OSError, ValueError):
            pass


def _failed(output: str) -> bool:
    return re.match(r"Error|Tool error|Blocked|x FAILED|x REFUSED|\[Exit code: -?[1-9]", output) is not None


def fold_event(steps: dict[str, Draft], event: dict, state: dict) -> None:
    """One line of the main agent's stream (--output-format stream-json) into steps. state: {"open": key of the step whose text
    is coming in, "n": counter}."""
    kind, at = event.get("type"), float(event.get("ts") or time.time())

    def close(error: bool = False) -> None:
        step = steps.get(state.get("open") or "")
        if step:
            step.update(ended=at, changed=True, error=error)
        state["open"] = None

    def begin(kind: str, key: str, name: str = "", text: str = "") -> Draft:
        steps[key] = Draft(key=key, agent="", parent=None, kind=kind, name=name, text=text[:TEXT_CHARS], output="", error=False,
                           began=at, ended=None, changed=True)
        return steps[key]

    if kind in ("thinking_delta", "text_delta"):
        want = "think" if kind == "thinking_delta" else "say"
        if not state.get("open") or steps[state["open"]]["kind"] != want:
            close()
            state["n"] = state.get("n", 0) + 1
            state["open"] = begin(want, f"{want}{state['n']}")["key"]
        step = steps[state["open"]]
        if len(step["text"]) < TEXT_CHARS:
            step.update(text=(step["text"] + str(event.get("content") or ""))[:TEXT_CHARS], changed=True)
    elif kind == "run_start":
        begin("told", "told", text=str(event.get("prompt") or ""))["ended"] = at
    elif kind == "tool_use_start":  # its arguments are being written; one row, reused
        close()
        begin("next", "next", name=str(event.get("name") or ""))
    elif kind == "tool_call":
        close()
        if "next" in steps and steps["next"]["ended"] is None:
            steps["next"].update(ended=at, changed=True)
        begin("call", str(event.get("id")), str(event.get("name") or "?"), json.dumps(event.get("input"), ensure_ascii=False))
    elif kind == "tool_result":
        step = steps.get(str(event.get("id")))
        if step:
            output = str(event.get("output") or "")
            step.update(output=output[:OUTPUT_CHARS], error=_failed(output), ended=at, changed=True)
    elif kind == "turn_reset":  # the partial reply was thrown away
        close(error=True)
    elif kind in ("turn_boundary", "final_text", "run_end", "done"):
        close()


def fold_message(steps: dict[str, Draft], message: dict, source: Source) -> None:
    """One line of a subagent's transcript into steps. It has whole messages, so its thoughts come when they are finished."""
    try:
        at = datetime.fromisoformat(message["ts"]).timestamp()
    except (KeyError, ValueError):
        at = source["last"] or time.time()
    content = message.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
    for i, b in enumerate(blocks):
        kind = {"thinking": "think", "tool_use": "call", "text": "told" if message.get("role") == "user" else "say"}.get(b.get("type"))
        if b.get("type") == "tool_result":
            step = steps.get(f"{source['agent']}/{b.get('tool_use_id')}")
            if step:
                inner = b.get("content")
                output = inner if isinstance(inner, str) else "\n".join(p.get("text", "") for p in inner or [] if isinstance(p, dict))
                step.update(output=output[:OUTPUT_CHARS], error=_failed(output), ended=at, changed=True)
        elif kind:
            text = json.dumps(b.get("input"), ensure_ascii=False) if kind == "call" else b.get("thinking") or b.get("text") or ""
            if not text.strip():
                continue
            key = f"{source['agent']}/{b['id'] if kind == 'call' else (source['row'], i)}"
            written = kind in ("think", "say") and source["last"]  # it began when the message before it was stored
            steps[key] = Draft(key=key, agent=source["agent"], parent=source["parent"], kind=kind, name=b.get("name") or "", text=text[:TEXT_CHARS],
                               output="", error=False, began=written or at, ended=None if kind == "call" else at, changed=True)
    source["last"] = at


def _new_lines(source: Source) -> Iterator[dict]:
    """What was appended since the last call; a half-written last line waits."""
    try:
        with open(source["path"], "rb") as f:
            f.seek(source["offset"])
            data = f.read()
    except OSError:
        return
    end = data.rfind(b"\n") + 1
    source["offset"] += end
    for line in data[:end].splitlines():
        source["row"] += 1
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


@contextmanager
def recorded(url: str, job: str, item_key: str, worker: str, stream: Path,
             project_dir: str, carried: list[db.Background]) -> Iterator[dict[str, db.Background]]:
    """While the block runs, a thread follows headless's stream and its subagents' transcripts and stores their steps. It never
    holds the run up: while Postgres is away it keeps the steps and stores them later."""
    stop = threading.Event()
    found: dict[str, db.Background] = {}  # background work seen so far, stored as it changes: a dead machine leaves the list
    storage = _get_storage_dir(project_dir)

    def follow() -> None:
        saved: dict[str, db.Background] = {}
        filed: dict[str, int | None] = {}
        turns = 0
        history = storage / "messages.jsonl"  # where a watch that ended by itself is told to the model
        said = Source(path=history, offset=history.stat().st_size if history.exists() else 0, agent="", parent=None, row=0, last=0.0)
        steps: dict[str, Draft] = {}
        state: dict = {}
        sources = {"": Source(path=stream, offset=0, agent="", parent=None, row=0, last=0.0)}
        conn: db.Conn | None = None
        while True:
            last = stop.is_set()  # read once more after headless has ended
            for source in list(sources.values()):
                for row in _new_lines(source):
                    if source["agent"]:
                        fold_message(steps, row, source)
                        continue
                    fold_event(steps, row, state)
                    turns += row.get("type") in _LOOP_EVENTS
                    if row.get("type") == "tool_result" and row.get("name") == "monitor_":
                        output = str(row.get("output") or "")
                        if started := _WATCH.match(output):
                            found[f"watch {started[1]}"] = db.Background(kind="watch", what=started[2][:300], done=False)
                        for watch_id in _UNWATCH.match(output).groups() if _UNWATCH.match(output) else ():
                            if f"watch {watch_id}" in found:
                                found[f"watch {watch_id}"]["done"] = True
                    for name, folder in _STARTED.findall(str(row.get("output") or "")) if row.get("type") == "tool_result" else ():
                        if folder not in sources and any(s["agent"] == name for s in sources.values()):
                            name = f"{name}#{len(sources)}"
                        known = sources.setdefault(folder, Source(path=Path(folder, "messages.jsonl"), offset=0, agent=name, parent=None, row=0, last=0.0))
                        known["parent"] = str(row.get("id"))
            for row in _new_lines(said):
                content = row.get("content")
                if row.get("role") != "user":
                    continue
                for text in [content] if isinstance(content, str) else [b.get("text", "") for b in content or [] if isinstance(b, dict)]:
                    for ended in _WATCH_OVER.findall(str(text)):
                        for b in found.values():
                            if b["kind"] == "watch" and b["what"] == ended:
                                b["done"] = True
            if os.getpid() == 1:
                reap_orphans()
            note_background(found, filed, turns, storage)
            if found != saved:
                try:
                    conn = conn or db.connect(url)
                    db.set_background(conn, job, item_key, worker, db.merged(carried, [b for b in found.values() if not b["done"]]))
                    saved = {k: db.Background(**v) for k, v in found.items()}
                except psycopg.OperationalError:
                    pass
                except psycopg.Error as e:
                    print(f"background of {job}:{item_key} not stored: {e}", flush=True)
                    saved = {k: db.Background(**v) for k, v in found.items()}
            changed = [s for s in steps.values() if s["changed"]]
            if changed:
                try:
                    conn = conn or db.connect(url)
                    with conn.transaction():
                        now = time.time()  # one for all, like Postgres's now() in a transaction: their order stays
                        for s in changed:
                            db.record_step(conn, job, item_key, worker, s, now)
                    for s in changed:
                        s["changed"] = False
                    for key in [k for k, s in steps.items() if s["ended"] and k != state.get("open") and k != "next"]:
                        del steps[key]
                except psycopg.OperationalError:
                    pass  # they stay marked as changed
                except psycopg.Error as e:  # a step Postgres won't take: the trace is not worth a run
                    print(f"trace of {job}:{item_key}: {len(changed)} steps not stored: {e}", flush=True)
                    for s in changed:
                        s["changed"] = False
            if last:
                break
            stop.wait(EVERY_S)
        if conn:
            conn.close()

    thread = threading.Thread(target=follow, daemon=True)
    thread.start()
    try:
        yield found
    finally:
        stop.set()
        thread.join(timeout=15)
