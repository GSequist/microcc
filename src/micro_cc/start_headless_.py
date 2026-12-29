import argparse
import asyncio
import datetime
import json
import os
import select
import signal
import subprocess
import sys
import time

from micro_cc.claude_loop_ import claude_loop
from micro_cc.utils.msg_normalize_ import ASKED_TEXT, MODEL_ERROR_KEY, interrupted_run, interrupted_text, resolve_call, window_base
from micro_cc.utils.msg_store_ import MAX_RESUMES, claim_writer, load_msgs, note_resume, release_writer, replace_tail, store_msgs, _get_storage_dir
from micro_cc.models.catalog import DEFAULT_MODEL, effective_trim_budget, stale_model_notice, usable_model
from micro_cc.models.providers import active_provider, any_configured
from micro_cc.utils import status_marker
from micro_cc.models.client import on_model_call
from micro_cc.utils.helpers import frozen, hide_process_env
from micro_cc.utils.inbox_store_ import peek_mail, ack_mail
from micro_cc.utils.settings_store_ import get_setting


NO_SUBAGENTS_HINT = "Subagent spawning is disabled for this run (--no-subagents): do all the work yourself."


def _build_prompt(prompt: str, files: list, no_subagents: bool = False) -> str:
    parts = []
    if files:
        resolved = [os.path.abspath(os.path.expanduser(f)) for f in files]
        parts.append("Files to work on:\n" + "\n".join(f"- {f}" for f in resolved))
    parts.append(prompt)
    if no_subagents:
        parts.append(NO_SUBAGENTS_HINT)
    return "\n\n".join(parts)


def _fold_mail(msgs: list, project_dir: str) -> None:
    """Append pending inbox mail to msgs, flush and ack."""
    mail = peek_mail(project_dir)
    if not mail:
        return
    for item in mail:
        tag = f"#{item['id'][:12]}"
        header = f"[incoming from {item['from']} {tag}]"
        if not any(
            m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].startswith(header)
            for m in msgs
        ):
            msgs.append({"role": "user", "content": f"{header}\n{item['text']}"})
    store_msgs(project_dir, msgs)
    ack_mail(project_dir, [item["id"] for item in mail])


WRAP_UP_LOOPS = 5  # extra turn_boundary rounds granted after max_loops, one reminder each


def _wrap_up_reminder(max_loops: int, loops_left: int) -> dict:
    """Emit a wrap-up reminder when approaching loop limit."""
    return {
        "role": "user",
        "content": (
            f"<system-reminder>\nLoop limit reached ({max_loops} tool-call rounds). "
            "Wrap up now: finish or checkpoint your current work and give a final "
            f"answer. {loops_left} round(s) left before this run is cut off regardless.\n"
            "</system-reminder>"
        ),
    }


# Set in a registered subagent's env (its dir) or a --no-subagents run's; bash_ children inherit it, so their spawns are refused.
_SUBAGENT_ENV = "MICROCC_SUBAGENT_DIR"
_NO_SUBAGENTS = "--no-subagents"


def _nested_refusal(project_dir: str) -> str | None:
    """Refusal when a subagent or a --no-subagents run tries to spawn a subagent."""
    marker = os.environ.get(_SUBAGENT_ENV)
    if marker == _NO_SUBAGENTS:
        return "subagent spawning is disabled for this run (--no-subagents) — do the work directly."
    if marker and marker != project_dir:
        return (
            "subagents cannot spawn subagents — orchestration is one level deep. Do this "
            "part yourself, or finish and say in your final reply what still needs its own agent."
        )
    return None


def _register(caller_project_dir: str, project_dir: str) -> str | None:
    """Register with tracker; return refusal message or None."""
    from micro_cc.utils.subagent_tracker_ import add_tracked, NameInUse, CapReached
    from micro_cc.utils.settings_store_ import max_subagents
    refusal = _nested_refusal(project_dir)
    if refusal:
        return refusal
    try:
        add_tracked(caller_project_dir, project_dir, max_running=max_subagents())
    except (NameInUse, CapReached) as e:
        return str(e)
    except OSError:
        pass
    os.environ[_SUBAGENT_ENV] = project_dir
    return None


def _finalize_killed(msgs: list, sig_name: str, in_flight: list) -> str:
    """End transcript after SIGTERM/SIGINT/SIGHUP with valid STATUS: FAILED line."""
    tail = msgs[-1] if msgs else None
    dangling = []
    if tail is not None and tail.get("role") == "assistant" and isinstance(tail.get("content"), list):
        dangling = [b for b in tail["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
    if dangling:  # the loop's finally answers its open calls; this covers a stop that came before it ran
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b["id"], "content": interrupted_text(b), "is_error": True}
            for b in dangling
        ]})
    if in_flight:
        where = f"while running {', '.join(dict.fromkeys(in_flight))}"
    else:
        where = "while waiting on the model"
    summary = f"stopped by {sig_name} {where}"
    finished = tail is not None and tail.get("role") == "assistant" and isinstance(tail.get("content"), str)
    if not finished:
        msgs.append({"role": "assistant", "content": f"STATUS: FAILED — {summary}"})
    return summary


def _answer_call(project_dir: str, msgs: list, call_id: str, answer: str) -> list | None:
    """msgs with answer as the result of the question the last run stopped on; None when that call isn't waiting."""
    for i in range(len(msgs) - 1, max(len(msgs) - 4, -1), -1):
        content = msgs[i].get("content")
        if msgs[i].get("role") == "assistant" and isinstance(content, list) and any(
                b.get("type") == "tool_use" and b.get("id") == call_id and resolve_call(b)[0] == "ask_user_question_tool_"
                for b in content):
            break
    else:
        return None
    after = msgs[i + 1:]
    if not after or after[0].get("role") != "user" or not isinstance(after[0].get("content"), list):
        return None
    results, tail = after[0], after[1:]
    old = next((r.get("content") for r in results["content"] if r.get("tool_use_id") == call_id), None)
    if old == answer and not tail:  # the same answer again, after a run that died before the model replied
        return msgs
    paused = len(tail) == 1 and str(tail[0].get("content")).startswith("STATUS: PAUSED")
    if not (isinstance(old, str) and (old == ASKED_TEXT or old.startswith("Not run:")) and (paused or not tail)):
        return None
    blocks = [{"type": "tool_result", "tool_use_id": call_id, "content": answer} if r.get("tool_use_id") == call_id else r
              for r in results["content"]]
    return replace_tail(project_dir, msgs, i + 1, [{**results, "content": blocks}])


async def _stop_background_work() -> None:
    """Stop background processes, watches, and asyncio tasks after kill signal."""
    from micro_cc.tools.bash_tool import kill_background_processes
    from micro_cc.tools.monitor_watch_ import kill_all as kill_watches
    kill_background_processes()
    kill_watches()
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=5)


def _write_activity(project_dir: str, phase: str, tools: list | None = None) -> None:
    """Log current phase and tools for monitor diagnostics."""
    try:
        path = _get_storage_dir(project_dir) / "activity.json"
        tmp = path.with_name(f"activity.json.tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"phase": phase, "tools": tools or [], "since": time.time(), "pid": os.getpid()}))
        tmp.replace(path)
    except OSError:
        pass


EVENTS_MAX_BYTES = 20_000_000  # headless_events.jsonl rotates to .1 past this, at run start
_FIELD_CAP = 4000  # chars kept per event string field (tool output, args)


def _log_event(project_dir: str, run_id: str, event: dict, stream: bool = False) -> None:
    """One JSON line per run event in <storage>/headless_events.jsonl; also stdout under --output-format stream-json."""
    row = {"ts": round(time.time(), 3), "run": run_id, "pid": os.getpid()}
    for k, v in event.items():
        if k == "msgs":
            continue  # the loop's status event carries the whole transcript list
        if isinstance(v, str) and len(v) > _FIELD_CAP:
            v = v[:_FIELD_CAP] + f"… [{len(v)} chars]"
        row[k] = v
    line = json.dumps(row, ensure_ascii=False, default=str)
    if stream:
        print(line, flush=True)
    if event.get("type") in ("text_delta", "thinking_delta"):
        return  # stream-only: the file keeps whole steps, not tokens
    try:
        with open(_get_storage_dir(project_dir) / "headless_events.jsonl", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _summarize_question(question: dict) -> str:
    questions = question.get("input", {}).get("questions") or []
    if questions:
        return questions[0].get("question", "needs input")[:150]
    return "needs input"


async def _drain_background_tasks() -> None:
    """Wait for fire-and-forget asyncio tasks to finish before process exits."""
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


WAKE_POLL_S = 3.0  # same cadence as the TUI subagent tick
WAIT_TIMEOUT_S = 4 * 3600  # idle cap: max wait for the next subagent checkpoint/watch event/mail


async def _next_wake(
    project_dir: str, cache: dict, wake_buf: list, wake_ev: asyncio.Event, deadline: float, subagents: bool = True,
) -> str | None:
    """Block for the next subagent checkpoint, watch event, inbox mail or background-process notice (watch events
    only if not subagents); None when nothing is pending. Raises TimeoutError at the deadline."""
    from micro_cc.tools.monitor_ import poll_checkpoints, checkpoint_turn, CHECKPOINT_STATUSES
    from micro_cc.tools.monitor_watch_ import list_watches
    from micro_cc.tools.bash_tool import format_background_status, list_background_processes, wake_turn
    from micro_cc.utils.subagent_tracker_ import mark_notified, prune
    while True:
        wake_ev.clear()
        rows = poll_checkpoints(project_dir, cache) if subagents else []
        woken = [r for r in rows if r["wake"]]
        # Notifications lead so the turn renders as a card; watch lines and mail follow as text.
        parts = [checkpoint_turn(woken)] if woken else []
        parts, wake_buf[:] = parts + wake_buf, []
        bg = format_background_status()  # a `cmd &` that finished or looks stuck; each notice shows once
        if bg:
            parts.append(wake_turn(bg))
        mail = peek_mail(project_dir) if subagents else []
        parts += [f"[incoming from {m['from']} #{m['id'][:12]}]\n{m['text']}" for m in mail]
        if parts:
            ack_mail(project_dir, [m["id"] for m in mail])
            for r in woken:
                mark_notified(project_dir, r["target"])
            prune(project_dir)
            return "\n\n".join(parts)
        running = [r for r in rows if r["status"] not in CHECKPOINT_STATUSES]
        if not running and not [w for w in list_watches() if not w["persistent"]] and not list_background_processes():
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            await asyncio.wait_for(wake_ev.wait(), min(WAKE_POLL_S, left))
        except asyncio.TimeoutError:
            pass


async def _abandon_pending(project_dir: str) -> list[str]:
    """On wait timeout or kill: SIGTERM running subagents, kill `cmd &` jobs, drop their records; returns what was pending."""
    from micro_cc.tools.monitor_watch_ import list_watches
    from micro_cc.tools.bash_tool import kill_background_processes, list_background_processes
    from micro_cc.utils.subagent_tracker_ import read_tracked, update_status, mark_notified, prune
    cut = [f"PID {p['pid']} ({p['command'][:60]})" for p in list_background_processes()]
    kill_background_processes()
    for pd, e in read_tracked(project_dir)["subagents"].items():
        if e.get("status") != "RUNNING":
            continue
        if e.get("pid"):
            try:
                os.kill(e["pid"], signal.SIGTERM)  # a live headless child ends its own transcript on it
            except (ProcessLookupError, PermissionError):
                pass
        update_status(project_dir, pd, "FAILED")
        mark_notified(project_dir, pd)
        cut.append(os.path.basename(pd.rstrip("/")) or pd)
    prune(project_dir)
    return cut + [f"watch {w['watch_id']}" for w in list_watches() if not w["persistent"]]


def _end_wake(orchestrator: bool, project_dir: str, wake_buf: list) -> None:
    """Unhook the watch callback; undelivered events go to our own inbox for the next run."""
    if not orchestrator:
        return
    from micro_cc.tools import monitor_watch_
    from micro_cc.utils.inbox_store_ import write_mail
    monitor_watch_.set_wake_callback(None)
    for content in wake_buf:
        write_mail(project_dir, project_dir, content)
    wake_buf.clear()


async def run_headless(
    project_dir, prompt, model=DEFAULT_MODEL, max_loops=None, verbose=False,
    *, kill_state: dict | None = None, registered: bool = False, wait_timeout: float = WAIT_TIMEOUT_S,
    no_subagents: bool = False, stream: bool = False, run_id: str | None = None, answer_call: str | None = None,
):
    """Run prompt to completion (prompt None = resume the unanswered tail); a top-level run then stays up for
    subagent checkpoints, watch events and mail. Every step is logged to headless_events.jsonl."""
    run_id = run_id or f"{int(time.time())}-{os.getpid()}"  # a caller's id (--run-id) ties events to its own record
    started = time.monotonic()
    result = {"status": "FAILED", "summary": "micro-cc crashed (traceback in headless_events.jsonl)", "body": "",
              "outcome": "failed", "reason": "crashed", "decided_by": "harness"}
    listening = on_model_call.set(lambda event: _log_event(project_dir, run_id, event, stream))
    try:
        result = await _run_headless(project_dir, prompt, model, max_loops, verbose, kill_state, registered,
                                     wait_timeout, no_subagents, run_id, stream, answer_call)
    finally:
        on_model_call.reset(listening)
        # An app calling run_headless ticket after ticket in one process must not keep one lock per project; the
        # Postgres copy (when on) is sent the last rows first, before a container is wiped.
        release_writer(project_dir)
        caller = os.environ.get("MICROCC_CALLER_PROJECT_DIR")
        if caller and caller != project_dir:  # a subagent: its boss is woken by this, not by reading its transcript
            from micro_cc.utils.subagent_tracker_ import close_tracked
            try:
                close_tracked(caller, project_dir, result["status"], result["summary"])
            except OSError as e:
                print(f"[headless] could not record the outcome for {caller}: {e}", file=sys.stderr, flush=True)
    _log_event(project_dir, run_id, {"type": "run_end", **result, "seconds": round(time.monotonic() - started, 1)}, stream)
    return result


async def _run_headless(project_dir, prompt, model, max_loops, verbose, kill_state, registered, wait_timeout,
                        no_subagents, run_id, stream, answer_call=None):
    from micro_cc.tools import mcp_client_, monitor_watch_
    max_tokens = effective_trim_budget(model)
    caller_project_dir = os.environ.get("MICROCC_CALLER_PROJECT_DIR")
    if not registered and caller_project_dir and caller_project_dir != project_dir:
        refusal = _register(caller_project_dir, project_dir)
        if refusal:  # refused before the project dir exists
            return {"status": "FAILED", "summary": refusal, "body": "", **_why("stopped", "refused")}
    os.makedirs(project_dir, exist_ok=True)
    holder = claim_writer(project_dir)
    if holder is not None:  # a TUI or another headless run owns this history
        who = f"micro-cc pid {holder}" if holder > 0 else "another micro-cc (another machine, or pid unknown)"
        return {"status": "FAILED", "summary": f"{project_dir} is busy: {who} is writing its history", "body": "",
                **_why("stopped", "busy")}
    from micro_cc.tools.bash_tool import adopt_background
    adopt_background(project_dir)  # a crashed earlier run's bash_ jobs are killed and noted for the model
    events = _get_storage_dir(project_dir) / "headless_events.jsonl"
    if events.exists() and events.stat().st_size > EVENTS_MAX_BYTES:
        events.replace(events.with_name("headless_events.jsonl.1"))
    if no_subagents and not os.environ.get(_SUBAGENT_ENV):
        os.environ[_SUBAGENT_ENV] = _NO_SUBAGENTS  # a subagent's own marker already refuses spawns
    msgs = load_msgs(project_dir)
    if answer_call:  # the prompt is that question's result, and the run goes on from it
        answered = _answer_call(project_dir, msgs, answer_call, prompt)
        if answered is None:
            return {"status": "FAILED", "summary": f"no question {answer_call} is waiting for an answer here", "body": "",
                    **_why("stopped", "no_pending_question")}
        msgs, prompt = answered, None
    _log_event(project_dir, run_id, {"type": "run_start", "model": model, "resume": prompt is None, "rows": len(msgs),
                                     "interrupted": interrupted_run(msgs), "prompt": prompt or ""}, stream)
    if prompt is None and not answer_call:  # --resume: continue the run the transcript left unanswered
        # A failed model call: drop our own STATUS row (the model never saw it) and send the same history again.
        failed_call = len(msgs) > 1 and MODEL_ERROR_KEY in msgs[-1] and msgs[-2].get("role") == "user"
        if not failed_call and not interrupted_run(msgs):
            return {"status": "DONE", "summary": "nothing to resume: the last run finished", "body": "",
                    **_why("done", "nothing_to_resume")}
        attempt = note_resume(project_dir, window_base(msgs) + len(msgs) - failed_call)
        if attempt > MAX_RESUMES:
            return {"status": "FAILED", "summary": f"resumed {MAX_RESUMES} times without progress; send a new prompt instead",
                    "body": "", **_why("failed", "resume_limit")}
        if failed_call:
            msgs = replace_tail(project_dir, msgs, len(msgs) - 1, [])
    _fold_mail(msgs, project_dir)  # pick up anything sent before this run started
    final_content = None
    error_msg = None
    paused_question = None
    loop_count = 0
    wrap_count = 0
    wrapping = False
    loop_limit_hit = False
    in_flight = []  # tool names called since the last turn_boundary — for a kill summary
    _write_activity(project_dir, "model")

    # Only a top-level run orchestrates; a subagent ends at its final reply so its STATUS is the real result.
    orchestrator = not registered and os.environ.get(_SUBAGENT_ENV) != project_dir
    # Watch events land here, like the TUI's _on_monitor_event; delivered after the current turn.
    wake_buf: list = []
    wake_ev = asyncio.Event()

    def _on_wake(content: str) -> None:
        wake_buf.append(content)
        wake_ev.set()

    if orchestrator:
        monitor_watch_.set_wake_callback(_on_wake)
    poll_cache: dict = {}
    query = prompt
    loop_gen = None
    waiting = False  # in _next_wake, for the kill path
    cut = []  # still pending when the run gave up or was killed while waiting
    try:
        while True:
            loop_gen = claude_loop(
                query=query,
                msgs=msgs,
                project_dir=project_dir,
                model=model,
                max_tokens=max_tokens,
                dangerous_tools=set(),
            )
            async for event in loop_gen:
                etype = event.get("type")
                _log_event(project_dir, run_id, event, stream)

                if etype == "tool_call":
                    in_flight.append(event.get("name", "?"))
                    _write_activity(project_dir, "tools", in_flight)
                if etype == "turn_boundary":
                    in_flight = []
                    _write_activity(project_dir, "model")
                    _fold_mail(msgs, project_dir)
                elif etype == "question_asked":
                    paused_question = {"id": event["id"], "name": event["name"], "input": event["input"]}
                elif etype == "parked":  # a tool hook wants a person's approval for one call
                    paused_question = {"name": "park", "input": {"text": event["question"], "key": event["key"]}}
                elif etype == "final_text":
                    final_content = msgs[-1]["content"]
                elif etype == "error" and not event.get("recoverable"):
                    error_msg = event.get("message", "unknown error")

                if verbose and etype == "tool_call":
                    print(f"* {event['name']} {json.dumps(event['input'])[:200]}", file=sys.stderr, flush=True)
                elif verbose and etype == "tool_result":
                    print(f"  -> {event['output'][:200]}", file=sys.stderr, flush=True)
                elif verbose and etype == "turn_reset":
                    print(f"* {event['message']}", file=sys.stderr, flush=True)

                if etype in ("tool_call", "tool_result", "final_text", "done", "error"):
                    store_msgs(project_dir, msgs)

                if etype == "turn_boundary":
                    loop_count += 1
                    if wrapping:
                        wrap_count += 1
                        if wrap_count >= WRAP_UP_LOOPS:
                            loop_limit_hit = True
                            await loop_gen.aclose()
                            break
                        msgs.append(_wrap_up_reminder(max_loops, WRAP_UP_LOOPS - wrap_count))
                    elif max_loops is not None and loop_count >= max_loops:
                        wrapping = True
                        msgs.append(_wrap_up_reminder(max_loops, WRAP_UP_LOOPS))
            if not orchestrator or loop_limit_hit or paused_question is not None or error_msg:
                break
            waiting = True
            try:
                query = await _next_wake(project_dir, poll_cache, wake_buf, wake_ev, time.monotonic() + wait_timeout,
                                         subagents=not no_subagents)
            except TimeoutError:
                cut = await _abandon_pending(project_dir)
                break
            waiting = False
            if query is None:
                break
            if verbose:
                print(f"* woken: {query.splitlines()[0][:200]}", file=sys.stderr, flush=True)
            final_content = None
    except asyncio.CancelledError:
        if not (kill_state and kill_state.get("signal")):
            _end_wake(orchestrator, project_dir, wake_buf)
            raise
        try:
            await loop_gen.aclose()
        except BaseException:
            pass
    _end_wake(orchestrator, project_dir, wake_buf)

    if kill_state and kill_state.get("signal"):
        task = asyncio.current_task()
        while task is not None and task.cancelling():
            task.uncancel()  # the stop was handled; later awaits must not see it
        if waiting:
            cut = await _abandon_pending(project_dir)
            summary = f"stopped by {kill_state['signal']} while waiting on {', '.join(cut) or 'wakeups'}"
            msgs.append({"role": "assistant", "content": f"STATUS: FAILED — {summary}"})
        else:
            summary = _finalize_killed(msgs, kill_state["signal"], in_flight)
        store_msgs(project_dir, msgs)
        await _stop_background_work()
        return {"status": "FAILED", "summary": summary, "body": "", **_why("stopped", "killed")}

    for w in monitor_watch_.list_watches():
        await monitor_watch_.stop_watch(w["watch_id"])  # persistent ones would block the drain below
    # Backstop: a `cmd &` still alive (a subagent's, or a server) would hang the drain below on its output pipe.
    from micro_cc.tools.bash_tool import kill_background_processes
    kill_background_processes()
    for slot in mcp_client_._stdio.values():
        slot["stop"].set()  # its task holds the server open until told: the drain would wait forever

    try:
        await _drain_background_tasks()
    except asyncio.CancelledError:
        # Killed after the run itself finished: its result is already on disk,
        # so stop waiting on stragglers and report that result normally.
        if not (kill_state and kill_state.get("signal")):
            raise
        asyncio.current_task().uncancel()
        await _stop_background_work()

    if cut:
        summary = f"gave up after {wait_timeout:.0f}s with no wakeup, waiting on {', '.join(cut)}"
        msgs.append({"role": "assistant", "content": f"STATUS: FAILED — {summary}"})
        store_msgs(project_dir, msgs)
        return {"status": "FAILED", "summary": summary, "body": "", **_why("stopped", "wait_timeout")}

    if loop_limit_hit:
        summary = f"max loops ({max_loops}) reached, {WRAP_UP_LOOPS} wrap-up round(s) exhausted"
        msgs.append({"role": "assistant", "content": f"STATUS: PAUSED — {summary}"})
        store_msgs(project_dir, msgs)
        return {"status": "PAUSED", "summary": summary, "body": "", **_why("stopped", "loop_limit")}

    if paused_question is not None:
        parked = paused_question["name"] == "park"
        summary = paused_question["input"]["text"][:150] if parked else _summarize_question(paused_question)
        msgs.append({"role": "assistant", "content": f"STATUS: PAUSED — {summary}"})
        store_msgs(project_dir, msgs)
        return {"status": "PAUSED", "summary": summary, "body": json.dumps(paused_question),
                **_why("needs_input", "parked" if parked else "question"), "question": paused_question["input"] if parked else {**paused_question["input"], "call_id": paused_question["id"]}}

    if error_msg:
        msgs.append({"role": "assistant", "content": f"STATUS: FAILED — {error_msg}", MODEL_ERROR_KEY: True})
        store_msgs(project_dir, msgs)
        return {"status": "FAILED", "summary": error_msg, "body": "", **_why("failed", "model_error")}

    if isinstance(final_content, str) and final_content.strip():
        status, summary, body = status_marker.parse(final_content)
        outcome = {"DONE": "done", "NEEDS_INPUT": "needs_input", "FAILED": "failed"}.get(status, "unknown")
        last = list(status_marker._STATUS_RE.finditer(final_content))
        quiet = bool(last) and last[-1].group(1).upper() == "DONE_QUIET"  # done, and nobody needs to hear about it
        reason = "nothing_to_report" if quiet else "model_reported" if outcome != "unknown" else "no_status_line"
        return {"status": status, "summary": summary, "body": body, **_why(outcome, reason, "model")}

    return {"status": "FAILED", "summary": "no final response", "body": "", **_why("failed", "no_final_response")}


def _why(outcome: str, reason: str, decided_by: str = "harness") -> dict[str, str]:
    """The typed half of a run result: what happened, why, and whether the harness or the model decided it."""
    return {"outcome": outcome, "reason": reason, "decided_by": decided_by}


def _inject_problem() -> str | None:
    """Why the --inject folders can't be used: one is missing, or a tool or hook in them fails to load."""
    from micro_cc.tools import search_tool_
    from micro_cc.utils import tool_hooks_
    from micro_cc.utils.helpers import inject_dirs
    for d in inject_dirs():
        if not d.is_dir():
            return f"--inject {d} is not a folder"
    search_tool_.catalog()
    search_tool_.get_effective_mcp_catalog()
    dirs = {str(d / "tools") for d in inject_dirs()}
    for path, (_, _, error) in search_tool_._user_files.items():
        if error and os.path.dirname(path) in dirs:
            return f"tool {path} failed to load: {error}"
    try:
        tool_hooks_._hooks()
    except Exception as e:
        return f"tool hook failed to load: {e}"
    return None


def print_result(result):
    symbol = status_marker.SYMBOL[result["status"]]
    print(f"{symbol} {result['status']} — {result['summary']}")
    if result["body"]:
        print(f"\n{result['body']}")


# --- detached spawn --
# Parent spawns foreground process to register, detached child runs actual work
_VERDICT_FD_ENV = "MICROCC_HEADLESS_VERDICT_FD"
SPAWN_VERDICT_TIMEOUT = 90  # child imports + registers; generous for a starved host


def _headless_log_path(project_dir: str) -> str:
    return str(_get_storage_dir(project_dir) / "headless.log")


def _read_verdict(fd: int, timeout: float) -> str | None:
    """Read first line from fd with timeout, or None."""
    buf = b""
    deadline = time.monotonic() + timeout
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            return None
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk
    line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    return line or None


def _log_tail(path: str, n: int = 15) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            return "\n".join(f.read().decode("utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def _spawn_detached(args, raw_prompt: str, project_dir: str) -> int:
    """Spawn detached child; return 0=started, 2=refused, 1=failed, 3=no-verdict."""
    name = os.path.basename(project_dir.rstrip("/")) or project_dir
    as_json = args.output_format == "json"

    def _emit(status: str, summary: str, **extra) -> None:
        if as_json:
            print(json.dumps({"status": status, "summary": summary, "project_dir": project_dir, "log": log_path, **extra}))
        else:
            print(f"{summary}")

    log_path = None
    refusal = _nested_refusal(project_dir)
    if refusal:  # refused before any project or storage dir exists, so nothing is left behind
        _emit("REFUSED", f"x REFUSED — {name}: {refusal}")
        return 2
    os.makedirs(project_dir, exist_ok=True)
    log_path = _headless_log_path(project_dir)
    argv = [sys.executable, "-m", "micro_cc.start_headless_", project_dir]
    if args.model:  # else the child reads the same settings
        argv += ["--model", args.model]
    if args.max_loops is not None:
        argv += ["--max-loops", str(args.max_loops)]
    if args.wait_timeout is not None:
        argv += ["--wait-timeout", str(args.wait_timeout)]
    if args.no_subagents:
        argv.append("--no-subagents")
    for f in args.files:
        argv += ["-f", os.path.abspath(os.path.expanduser(f))]
    if args.verbose:
        argv.append("--verbose")
    if args.resume:
        argv.append("--resume")
    if args.answer_call:
        argv += ["--answer-call", args.answer_call]
    if os.environ.get("MICROCC_RUN_ID"):  # the caller's run: cron finds what is still running of it by this
        argv += ["--run-id", f"{os.environ['MICROCC_RUN_ID']}/sub-{int(time.time())}-{os.getpid()}"]

    r, w = os.pipe()
    with open(log_path, "a") as log:
        log.write(f"\n=== {datetime.datetime.now().isoformat(timespec='seconds')} spawn ===\n")
        log.flush()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, _VERDICT_FD_ENV: str(w)},
            pass_fds=(w,),
            start_new_session=True,
        )
    os.close(w)
    try:
        proc.stdin.write(raw_prompt.encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        pass  # child died before reading — the verdict read below reports it

    verdict = _read_verdict(r, SPAWN_VERDICT_TIMEOUT)
    os.close(r)

    if verdict and verdict.startswith("OK "):
        pid = int(verdict.split()[1])
        _emit(
            "STARTED",
            f"> STARTED — {name} running detached as pid {pid} (log: {log_path}). You'll be "
            f"woken at its checkpoint (DONE/FAILED/PAUSED/NEEDS_INPUT); stop it with `kill {pid}`.",
            pid=pid,
        )
        return 0
    if verdict and verdict.startswith("REFUSED "):
        _emit("REFUSED", f"x REFUSED — {name}: {verdict[len('REFUSED '):]}")
        return 2
    if proc.poll() is None:
        _emit(
            "UNCONFIRMED",
            f"? UNCONFIRMED — {name} (pid {proc.pid}) did not confirm registration within "
            f"{SPAWN_VERDICT_TIMEOUT}s (host overloaded?). It was left running; check it with "
            f"monitor_ check or its log ({log_path}) before spawning it again.",
            pid=proc.pid,
        )
        return 3
    _emit("FAILED", f"x FAILED — {name} exited before starting (code {proc.returncode}). Log tail:\n{_log_tail(log_path)}")
    return 1


def _send_verdict(fd: int, line: str) -> None:
    try:
        os.write(fd, (line.replace("\n", " ") + "\n").encode("utf-8"))
    except OSError:
        pass  # parent gone (timed out and exited) — the run itself still proceeds
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


async def _run_cli(project_dir, prompt, model, max_loops, verbose, registered, wait_timeout, no_subagents=False, stream=False,
                   run_id=None, answer_call=None):
    """Run headless with CLI signal handling (graceful on first, exit on second)."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    kill_state: dict = {}

    def _on_signal(sig: signal.Signals) -> None:
        if kill_state:
            os._exit(128 + sig.value)
        kill_state["signal"] = sig.name
        task.cancel()

    # SIGHUP: cron/ssh/terminal hang-up ends the run the same graceful way.
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, _on_signal, sig)
    try:
        return await run_headless(
            project_dir, prompt, model=model, max_loops=max_loops, verbose=verbose,
            kill_state=kill_state, registered=registered, wait_timeout=wait_timeout, no_subagents=no_subagents,
            stream=stream, run_id=run_id, answer_call=answer_call,
        )
    finally:
        if os.path.isdir(project_dir):  # a refused run created nothing; don't make its storage dir here
            (_get_storage_dir(project_dir) / "activity.json").unlink(missing_ok=True)  # live-only diagnostics


def start_headless_():
    parser = argparse.ArgumentParser(
        description="Run a single prompt headlessly, no TUI/GUI — the "
        "microcc equivalent of `claude -p`. Point it at a project_dir and "
        "a prompt; it picks up that dir's existing conversation history, "
        "runs to completion (waiting on any subagents it spawns), prints the outcome, "
        "and exits with a real status code. Invoke it from cron whenever, no manifest "
        "required. When spawned by a micro-cc session's bash_ (a subagent), it instead "
        "registers, detaches, and returns at once with STARTED or REFUSED. Subagents "
        "cannot spawn subagents.",
    )
    parser.add_argument("project_dir", help="Directory scoping this run's conversation history")
    parser.add_argument("prompt", nargs="?", help="Prompt text; reads stdin if omitted")
    parser.add_argument("-f", "--file", action="append", default=[], dest="files",
                         help="File to point the prompt at (repeatable)")
    parser.add_argument("--model", default=None,
                         help="Exact alias/slug for the current backend. Omit to reuse "
                         "whatever's actually configured (~/.micro-cc/settings.json's "
                         "\"model\" — set at /login for every backend, including a "
                         "free-text OpenRouter/Ollama model) instead of the Anthropic "
                         "registry default.")
    parser.add_argument("--max-loops", type=int, default=None,
                         help="Cap tool-call rounds before pausing with STATUS: PAUSED instead "
                         "of running unattended forever — relaunch the same project_dir to "
                         "pick the conversation back up. Omit for unlimited (default).")
    parser.add_argument("--wait-timeout", type=float, default=None,
                         help="Top-level runs only: max seconds to wait for the NEXT subagent "
                         f"checkpoint, watch event or mail after a final reply (default {WAIT_TIMEOUT_S}); "
                         "resets on every wakeup. Past it, running subagents are stopped and the run "
                         "ends FAILED.")
    parser.add_argument("--output-format", choices=["text", "json", "stream-json"], default="text",
                         help="stream-json: one JSON line per loop event on stdout as it happens, then the result line")
    parser.add_argument("--resume", action="store_true",
                         help="Continue the run this project_dir's history left unanswered (crash, kill -9, failed model call). "
                         "No prompt. Exits DONE when there is nothing to resume; gives up after "
                         f"{MAX_RESUMES} resumes of the same tail.")
    parser.add_argument("--answer-call", default=None, metavar="ID",
                         help="The prompt answers the question a PAUSED run asked (question.call_id in its result): it becomes "
                         "that call's result and the run goes on. Refused if the call isn't waiting.")
    parser.add_argument("--verbose", action="store_true",
                         help="Stream tool calls/results to stderr as they happen")
    parser.add_argument("--no-subagents", action="store_true",
                         help="Single pass: refuse any microcc-headless spawn from this run (watches still work).")
    parser.add_argument("--skills", default=None,
                         help="Comma-separated skill names: only these are listed and readable (subagents inherit it). "
                         "Omit for every installed skill.")
    parser.add_argument("--disallowed-tools", default=None,
                         help="Comma-separated tool names never offered and refused if called (subagents inherit it), "
                         "e.g. memory_,search_history_. To stop subagent spawns use --no-subagents.")
    parser.add_argument("--tools", default=None,
                        help="Comma-separated tool names: only these are offered and accepted (subagents inherit it). "
                        "A listed tool is offered from the first turn, discoverable ones too. MCP servers in mcps/ keep working.")
    parser.add_argument("--inject", action="append", default=[], metavar="DIR",
                         help="Folder with this run's own tools/ hooks/ skills/ mcps/ and CLAUDE.md, on top of ~/.micro-cc "
                         "(repeatable; subagents inherit it). Its tools are offered from the first turn.")
    parser.add_argument("--no-thinking", action="store_true",
                         help="Not recommended: the model can't reason before it acts. Only for small tasks on a small "
                         "local model. Some APIs think regardless.")
    parser.add_argument("--run-id", default=None,
                         help="Caller's id for this run (a cron run row): stamped on every event and on the result.")
    parser.add_argument("--foreground", action="store_true",
                         help="Subagent spawns only: run in this process and block until done "
                         "instead of detaching (the old `&`-less behavior).")
    args = parser.parse_args()
    hide_process_env()
    # Env, not globals: the loop reads these per turn, and bash_-spawned subagents inherit the same limits.
    if args.skills is not None:
        os.environ["MICROCC_SKILLS"] = args.skills
    if args.no_thinking:
        os.environ["MICROCC_NO_THINKING"] = "1"
    if args.disallowed_tools is not None:
        os.environ["MICROCC_DISALLOWED_TOOLS"] = args.disallowed_tools
    if args.tools is not None:
        os.environ["MICROCC_TOOLS"] = args.tools
    if args.inject:
        os.environ["MICROCC_INJECT"] = os.pathsep.join(os.path.abspath(os.path.expanduser(d)) for d in args.inject)
    if args.run_id and "/sub-" not in args.run_id:
        os.environ["MICROCC_RUN_ID"] = args.run_id
    if args.inject or frozen():  # frozen: this load is the one that counts, before the model runs
        problem = _inject_problem()
        if problem:  # a job without its tools or policy hooks must not run
            result = {"status": "FAILED", "summary": problem, "body": "", **_why("failed", "bad_inject")}
            print(json.dumps({**result, "run_id": args.run_id, "project_dir": args.project_dir})
                  if args.output_format != "text" else f"x FAILED — {problem}")
            sys.exit(1)

    # Child of a detached spawn: take the verdict fd out of the environment so
    # this run's own bash_ children never inherit it.
    verdict_fd = os.environ.pop(_VERDICT_FD_ENV, None)

    if not any_configured():
        if verdict_fd is not None:
            _send_verdict(int(verdict_fd), "REFUSED no API endpoint configured — run `microcc` once and use /login")
        print("No API endpoint configured — run `microcc` once and use /login", file=sys.stderr)
        sys.exit(1)

    model = args.model or get_setting("model") or DEFAULT_MODEL
    if usable_model(model, active_provider())[1]:
        if args.model:  # named for this run: don't quietly bill another one
            problem = f"unknown model {args.model!r} for provider {active_provider()}"
            if verdict_fd is not None:
                _send_verdict(int(verdict_fd), f"REFUSED {problem}")
            result = {"status": "FAILED", "summary": problem, "body": "", **_why("failed", "bad_model")}
            print(json.dumps({**result, "run_id": args.run_id, "project_dir": args.project_dir})
                  if args.output_format != "text" else f"x FAILED — {problem}")
            sys.exit(1)
        if model != DEFAULT_MODEL:
            print(stale_model_notice(model), file=sys.stderr, flush=True)
        model = DEFAULT_MODEL

    if args.resume and args.prompt is not None:
        print("Error: --resume continues the unanswered run; it takes no prompt", file=sys.stderr)
        sys.exit(1)
    if args.resume and args.answer_call:
        print("Error: --answer-call takes the answer as its prompt; it can't be used with --resume", file=sys.stderr)
        sys.exit(1)
    raw_prompt = args.prompt if args.prompt is not None else ("" if args.resume else sys.stdin.read())
    if not args.resume and (not raw_prompt or not raw_prompt.strip()):
        if verdict_fd is not None:
            _send_verdict(int(verdict_fd), "REFUSED empty prompt")
        print("Error: prompt must be provided as an argument or via stdin", file=sys.stderr)
        sys.exit(1)

    project_dir = os.path.abspath(os.path.expanduser(args.project_dir))
    caller_project_dir = os.environ.get("MICROCC_CALLER_PROJECT_DIR")
    is_subagent = bool(caller_project_dir) and caller_project_dir != project_dir

    registered = False
    if verdict_fd is not None:
        refusal = _register(caller_project_dir, project_dir) if is_subagent else None
        _send_verdict(int(verdict_fd), f"REFUSED {refusal}" if refusal else f"OK {os.getpid()}")
        if refusal:
            print(f"x REFUSED — {refusal}")
            sys.exit(2)
        registered = True
        print(f"[headless] pid {os.getpid()} running {project_dir} (model {model})", flush=True)
    elif is_subagent and not args.foreground:
        sys.exit(_spawn_detached(args, raw_prompt.strip(), project_dir))

    prompt = None if args.resume else _build_prompt(raw_prompt.strip(), args.files, args.no_subagents and not args.answer_call)
    wait_timeout = WAIT_TIMEOUT_S if args.wait_timeout is None else args.wait_timeout
    try:
        result = asyncio.run(_run_cli(
            project_dir, prompt, model, args.max_loops, args.verbose, registered, wait_timeout, args.no_subagents,
            stream=args.output_format == "stream-json", run_id=args.run_id, answer_call=args.answer_call,
        ))
    except Exception as e:  # a harness bug: leave its traceback where the run's other events are
        import traceback
        _log_event(project_dir, "crash", {"type": "crash", "error": f"{type(e).__name__}: {e}",
                                          "traceback": traceback.format_exc()})
        if args.output_format in ("json", "stream-json"):  # a caller parsing stdout still gets one result line
            print(json.dumps({"status": "FAILED", "summary": f"micro-cc crashed: {type(e).__name__}: {e}", "body": "",
                              **_why("failed", "crashed"), "run_id": args.run_id, "project_dir": project_dir}))
        raise

    if args.output_format in ("json", "stream-json"):
        print(json.dumps({**result, "run_id": args.run_id, "project_dir": project_dir}))
    else:
        print_result(result)

    sys.exit(0 if result["status"] == "DONE" else 1)


if __name__ == "__main__":
    start_headless_()
