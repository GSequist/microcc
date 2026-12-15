"""Background pollers for MicroTui (bgproc, memory review, schedule, subagents); module functions taking the app."""

import asyncio
import os

from rich.markup import escape as _markup_escape

from micro_cc import mods_
from micro_cc.tui_native.glyphs_ import glyph
from micro_cc.utils import theme_store_
from micro_cc.utils.msg_store_ import load_memory_review_recap


def poll_bgprocs_tick(app) -> None:
    """Re-render bg process and watch pills, skipping pids shown as tracked subagents."""
    from micro_cc.tools.bash_tool import list_background_processes
    from micro_cc.tools.monitor_ import list_monitors, CHECKPOINT_STATUSES
    from micro_cc.tools import monitor_schedule_ as sched
    from micro_cc.utils import subagent_tracker_, keep_awake_

    tracked = subagent_tracker_.read_tracked(app._project_dir)["subagents"]
    subagent_pids = {
        entry["pid"] for entry in tracked.values() if entry.get("pid") is not None
    }
    procs = [
        p for p in list_background_processes() if p["pid"] not in subagent_pids
    ]
    watches = list_monitors()
    # Keep the machine awake while anything can still wake us; the turn holds its own.
    background = bool(watches or sched.load_schedules(app._project_dir)
                      or any(e.get("status") not in CHECKPOINT_STATUSES for e in tracked.values()))
    keep_awake_.hold("background", background)
    err = keep_awake_.status()["error"] if background else None
    if err and not getattr(app, "_keep_awake_warned", False):
        app._keep_awake_warned = True  # once per session
        app._flash_status(_markup_escape(f"! can't keep this computer awake ({err}); "
                                         "disable sleep in system settings while microcc works"), seconds=12)
    if app._bgproc_viewing:
        app._refresh_bgproc_detail(procs, watches)

    if not procs and not watches:
        app.bgproc_status.update("")
        app.request_render()
        return

    # A stalled process (output stopped, likely at an interactive prompt) gets its own glyph/color.
    lines = [
        f"[{theme_store_.get('warn')}]{glyph('stalled')} {p['pid']} · {p['age']}s · stalled[/{theme_store_.get('warn')}]" if p.get("stalled")
        else f"{glyph('bgproc')} {p['pid']} · {p['age']}s"
        for p in procs
    ]
    lines += [f"{glyph('watch')} {w['watch_id']} · {w['age']}s" for w in watches]
    if lines:
        lines[0] += "  [dim]· ctrl+b to view[/dim]"
    app.bgproc_status.update("\n".join(app._cap_lines(lines)))
    app.request_render()

def poll_memory_review_tick(app) -> None:
    """Flash the latest memory-review recap when a new one lands (the review runs detached)."""
    recap = load_memory_review_recap(app._project_dir)
    if recap is None or recap["ts"] == app._last_memory_review_ts:
        return
    app._last_memory_review_ts = recap["ts"]
    # Escape: the model's recap is untrusted Rich markup; a stray "[" raises MarkupError in render.
    app._flash_memory_review(f"[italic]* memory reviewed — {_markup_escape(recap['recap'])}[/italic]")

async def poll_subagents_tick(app, *, cold_start: bool = False) -> None:
    """Poll subagents every 3s, display status, fire wakeups on checkpoint."""
    from micro_cc.utils import subagent_tracker_
    from micro_cc.tools.monitor_ import poll_checkpoints, format_status_glyph, _DONE_STATUSES

    rows = poll_checkpoints(app._project_dir, app._subagent_poll_cache)
    app._tracked_subagents = [r["target"] for r in rows]

    # Viewed subagent: reload its transcript when messages.jsonl changed.
    target = app._subagent_viewing_target
    if target is not None:
        from micro_cc.utils.msg_store_ import _get_storage_dir
        try:
            st = (_get_storage_dir(target) / "messages.jsonl").stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig != getattr(app, "_subagent_view_sig", None):
            app._subagent_view_sig = sig
            app.enter_subagent_view(target, refresh=True)

    if not rows:
        app._subagent_snapshot = []
        app.subagent_status.update("")
        app.request_render()
        return

    display_lines = []
    snapshot = []
    for r in rows:
        target, entry, info, status = r["target"], r["entry"], r["info"], r["status"]
        if status in _DONE_STATUSES and entry["notified"]:
            # Already notified: hide from the status line, prune() reaps it.
            continue

        name = (
            info["name"]
            if info is not None
            else (os.path.basename(target.rstrip("/")) or target)
        )
        pending = info["pending"] if info is not None else 0
        # tokens only refresh on a real change; .get because the synthetic died-info has no tokens.
        tokens = info.get("tokens") if info is not None else None
        snapshot.append({"target": target, "name": name, "status": status, "pending": pending,
                         "tokens": tokens, "pid": entry.get("pid"),
                         "viewing": target == app._subagent_viewing_target})
        # Leading glyph marks which target is currently swapped into the message area.
        viewing_glyph = ">" if target == app._subagent_viewing_target else " "
        display_lines.append(f"{viewing_glyph} {format_status_glyph(name, status, pending, tokens)}")

    app._subagent_snapshot = snapshot
    mods_.bump()  # pane renders reading api.subagents() are cached per generation
    # Viewing decoration composed here; format_status_glyph stays UI-agnostic.
    if display_lines:
        boss_glyph = ">" if app._subagent_viewing_target is None else " "
        # Only on-screen hint for shift+tab.
        all_lines = [f"{glyph('subagent')} {boss_glyph} boss  [dim]· shift+tab to view[/dim]"] + [f"{glyph('subagent')} {line}" for line in display_lines]
        app.subagent_status.update("\n".join(app._cap_lines(all_lines)))
    else:
        app.subagent_status.update("")
    app.request_render()

    woken = [r for r in rows if r["wake"]]
    if woken:
        await wake_for_subagents(app, woken, cold_start=cold_start)
        for r in woken:
            subagent_tracker_.mark_notified(app._project_dir, r["target"])

    # Reap every tick; prune only drops entries already notified, so it can't race mark_notified.
    subagent_tracker_.prune(app._project_dir)

async def wake_for_subagents(app, rows: list, *, cold_start: bool = False) -> None:
    """Wake boss once for every subagent checkpoint it hasn't seen, like an incoming message."""
    from micro_cc.tools.monitor_ import checkpoint_turn

    await app._inject_incoming_turn(checkpoint_turn(rows, cold_start=cold_start))

async def subagent_poll_loop(app) -> None:
    while True:
        await asyncio.sleep(3.0)
        await poll_subagents_tick(app)

async def bgproc_poll_loop(app) -> None:
    """Every 3s: wake Claude for background news while idle, then refresh the pills. Never dies: one failing tick
    (a bad tracker file, a render error) used to end the task and with it every later wake of the session."""
    import traceback
    from datetime import datetime
    from micro_cc.tools.bash_tool import format_background_status, wake_turn

    def log(what: str) -> None:
        try:
            with open(os.path.expanduser("~/.micro-cc/task_crash.log"), "a") as f:
                f.write(f"[{datetime.now().isoformat()}] bgproc poll {what} in {app._project_dir}\n{traceback.format_exc()}\n")
        except OSError:
            pass

    while True:
        await asyncio.sleep(3.0)
        # Idle: a finished or stuck job wakes Claude. Mid-turn the loop's own <process-status> reminder carries it.
        try:
            if not app._turn_running():
                news = format_background_status()
                if news:
                    await app._inject_incoming_turn(wake_turn(news))
        except Exception:
            log("wake")
        try:
            poll_bgprocs_tick(app)
        except Exception:
            log("pills")

async def memory_review_poll_loop(app) -> None:
    while True:
        await asyncio.sleep(3.0)
        poll_memory_review_tick(app)

# --- scheduled prompts (tools/monitor_schedule_) -------------------------
def ensure_schedule_tick(app) -> None:
    """Start the schedule tick if not already running (idempotent)."""
    if app._schedule_poll_timer is not None and not app._schedule_poll_timer.done():
        return
    app._schedule_poll_timer = asyncio.create_task(schedule_poll_loop(app))

async def schedule_poll_loop(app) -> None:
    # 5s is well under the 1-minute cron floor.
    while True:
        await asyncio.sleep(5.0)
        poll_schedule_tick(app)

def poll_schedule_tick(app) -> None:
    """Fire every due schedule; a bad spec must not kill the tick task."""
    from micro_cc.tools import monitor_schedule_runtime as _schedule_rt

    try:
        _schedule_rt.tick(app._project_dir)
    except Exception as e:
        app._show_error_row(f"schedule tick crashed: {type(e).__name__}: {e}")


# --- /gui watchdog -------------------------------------------------------
GUI_TICK_S = 5.0
GUI_AWAY_S = 90.0        # > Chrome's once-a-minute timer cap for hidden tabs, so a backgrounded tab still counts
GUI_HANDBACK_S = 600.0   # this long with no tab and nothing in flight: the terminal takes the session back


async def gui_watchdog_loop(app) -> None:
    """Hand the session back to the TUI when the browser is gone (tab closed, Esc forgotten).
    Counts its own ticks, so time asleep never counts — waking the laptop can't trigger it."""
    from micro_cc.webui import session as gui_session

    away = 0.0
    while app._input_mode == "gui" and app._gui_shutdown is not None:
        await asyncio.sleep(GUI_TICK_S)
        idle = gui_session.browser_away(GUI_AWAY_S) and not gui_session.busy()
        away = away + GUI_TICK_S if idle else 0.0
        if away >= GUI_HANDBACK_S and app._input_mode == "gui" and app._gui_shutdown is not None:
            await app._resume_after_gui()  # flashes its own line; ours replaces it with the reason
            app._flash_status("< no browser for 10 min — GUI stopped, terminal is live again", seconds=10)
            return
