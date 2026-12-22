"""Native-renderer command handlers (same commands as screen_cmds_.py)."""

import asyncio
import functools
import os

from micro_cc.cache import state_store
from micro_cc.claude_loop_ import GATEABLE_TOOLS
from micro_cc.utils.msg_store_ import (
    load_msgs,
    erase_msgs,
    erase_summary,
    erase_checkpoint,
)
from micro_cc.tools.browser_tool_ import close_browser
from micro_cc.utils.tokenization_simple import erase_token_stats
from micro_cc.models import catalog as model_catalog
from micro_cc.models.providers import active_provider, any_configured
from micro_cc.utils import hidden_prompts, command_registry, settings_store_, theme_store_
from micro_cc.tui_native.glyphs_ import glyph
from micro_cc.tui_native.option_panel_ import PanelItem
from micro_cc.tui_native import login_ui_


async def cmd_clear(app):
    # Finalize streaming row BEFORE clearing message_list to prevent stray row re-addition.
    app._finalize_streaming(flush=True)
    app.message_list.clear()
    app._msg_rows = []

    # /clear erases chat but not tracked_subagents (separate OS processes may still be running).
    # Reset UI view state only to avoid orphaning live processes.
    if app._subagent_viewing_target is not None:
        app._subagent_viewing_target = None
        app.main_split.left = app.messages_scroll
        app.prompt.placeholder = ""
    if app._bgproc_viewing:
        app._hide_bgproc_detail()

    erase_msgs(app._project_dir)
    erase_summary(app._project_dir)
    erase_checkpoint(app._project_dir)
    state_store.clear_todos(app._project_dir)
    import shutil
    await close_browser()
    for ss_folder in (".browser_screenshots", ".computer_screenshots"):
        ss_dir = os.path.join(app._project_dir, ss_folder)
        if os.path.isdir(ss_dir):
            shutil.rmtree(ss_dir)
    erase_token_stats(app._project_dir)
    app._flash_status("< all messages erased")
    app.prompt.clear()


def model_panel_items(provider: str, current_model: str | None, saved_effort: str | None) -> list:
    """One PanelItem per model the provider serves; ←/→ cycles its effort levels, starting at the saved/default one."""
    items = []
    for alias in model_catalog.models_for(provider, current_model):
        levels = model_catalog.effort_levels_for(alias)
        effort = model_catalog.resolve_effort(alias, saved_effort)
        items.append(PanelItem(alias, alias, choices=levels, choice=levels.index(effort) if effort in levels else 0))
    return items


async def cmd_model(app):
    items = model_panel_items(active_provider(), app._current_model, settings_store_.get_setting("reasoning_effort"))
    app._option_panel.open(items, on_select=app._on_model_picked, selected=app._current_model)


async def cmd_theme(app):
    items = [PanelItem(n, theme_store_.THEME_LABELS.get(n, n)) for n in theme_store_.PRESETS]
    app._option_panel.open(items, on_select=app._on_theme_picked)


async def cmd_copy(app):
    lines = []
    for msg in app._msg_rows:
        t = msg["type"]
        if t == "user":
            lines.append(f"{glyph('user_prompt')} {msg['content']}")
        elif t == "text":
            lines.append(msg["content"])
        elif t == "thinking":
            lines.append(f"[thinking] {msg['content']}")
        elif t == "tool_call":
            result = msg.get("result") or "..."
            lines.append(f"{glyph('tool')} {msg['name']} -> {result}")
        elif t == "error":
            lines.append(f"{glyph('error')} {msg['content']}")
    if app._streaming is not None:
        content = app._streaming.get_content()
        if content.strip():
            lines.append(content)
    text = "\n\n".join(lines)
    app.copy_to_clipboard(text)
    app.prompt.clear()


async def cmd_dangerous(app):
    """Menu 1: the presets, plus "Custom…" which leads to menu 2."""
    items = [PanelItem(k, p["label"], p["description"]) for k, p in settings_store_.GATE_PRESETS.items()]
    items.append(PanelItem("custom", "Custom…", "choose tool by tool"))
    app._option_panel.open(
        items,
        on_select=lambda it: _on_preset_picked(app, it.value),
        selected=settings_store_.current_preset(),
        title="When should Claude ask before acting?",
    )


def _on_preset_picked(app, key: str) -> None:
    if key == "custom":
        _open_tool_checklist(app)
    else:
        settings_store_.apply_preset(key)
        app._refresh_status()


def _open_tool_checklist(app) -> None:
    """Menu 2: per-tool ticks. Same panel widget; confirm() already closed menu 1."""
    app._option_panel.open(
        [PanelItem(name, name) for name in GATEABLE_TOOLS],
        on_select=lambda checked: _on_tools_checked(app, checked),
        multi=True,
        checked=settings_store_.gated_tools() & set(GATEABLE_TOOLS),
    )


def _on_tools_checked(app, checked: list) -> None:
    settings_store_.set_gated(it.value for it in checked)
    app._refresh_status()


SUBAGENT_CAP_CHOICES = (1, 2, 3, 4, 5, 6, 8, 10, 12, 16)


async def cmd_subagents(app):
    """Pick the concurrent-subagent cap (settings "max_subagents")."""
    current = settings_store_.max_subagents()
    default = settings_store_.DEFAULT_MAX_SUBAGENTS
    items = [
        PanelItem(str(n), f"{n} at once" + (" (default)" if n == default else "") + ("  <- current" if n == current else ""))
        for n in sorted(set(SUBAGENT_CAP_CHOICES) | {current})
    ]
    app._option_panel.open(items, on_select=app._on_subagents_picked, selected=str(current))


async def cmd_rewind(app):
    options = app.get_rewind_options(load_msgs(app._project_dir))
    # value carries the JSONL index so duplicate-label turns stay distinct.
    app._option_panel.open(
        [PanelItem(str(idx), f"{n:>3}. {label}") for n, (idx, label) in enumerate(options, 1)],
        on_select=app._on_rewind_picked,
        selected=str(options[-1][0]) if options else None,
    )


async def cmd_login(app):
    app._input_mode = "login"
    items = [PanelItem(pid, p["name"]) for pid, p in model_catalog.PROVIDERS.items()]
    items += [PanelItem(sid, sv["name"], "optional tool key") for sid, sv in model_catalog.SERVICES.items()]
    app._option_panel.open(items, on_select=lambda it: login_ui_.on_login_picked(app, it))


async def cmd_exit(app):
    app._running = False


async def cmd_update(app):
    from importlib.metadata import version as _pkg_version
    from micro_cc.tui_native.self_update_ import _is_source_checkout, check_and_update
    app.prompt.clear()
    if _is_source_checkout():
        app._flash_status("~ running from a source checkout: git pull, then /reload", seconds=5)
        return
    if not app._update_available:  # startup's check is stale in a long-open session: ask PyPI now
        app._flash_status("~ checking for updates…", seconds=10)
        latest = await check_and_update(app, _pkg_version("micro-cc"))
        if latest is None:
            app._flash_status("~ couldn't reach PyPI — check the connection and try /update again", seconds=5)
            return
        if not latest:
            app._flash_status(f"+ already on the latest version ({_pkg_version('micro-cc')})")
            return
    await _run_update(app)


def _pink() -> str:
    """Get accent color from active theme (function so /theme switch takes effect)."""
    from micro_cc.utils import theme_store_
    return theme_store_.get("accent")


def _log_update(python, latest, installed, rc, output):
    import os, time
    try:
        with open(os.path.expanduser("~/.micro-cc/update.log"), "a") as f:
            f.write(f"[{time.strftime('%FT%T')}] python={python} want={latest} got={installed or '?'} rc={rc}\n{output}\n")
    except OSError:
        pass


async def _run_update(app):
    """Install update and re-exec with fresh module imports."""
    import asyncio
    import sys
    from importlib.metadata import version as _pkg_version

    latest = app._update_available
    current_version = _pkg_version("micro-cc")

    from micro_cc.self_heal_ import install_cmd

    # The version check and pip hit different PyPI edges: right after a release pip can still not see the pinned
    # version ("No matching distribution found"), so retry for up to a minute while the index catches up.
    for attempt in range(7):
        proc = await asyncio.create_subprocess_exec(
            *install_cmd(f"micro-cc=={latest}"),  # pinned: an unpinned install can resolve a stale index and reinstall the old version
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        chunks = []

        async def _drain():
            async for line in proc.stdout:
                chunks.append(line)

        drain_task = asyncio.create_task(_drain())
        wait_task = asyncio.ensure_future(proc.wait())

        i = 0
        while True:
            frame = app._SPINNER[i % len(app._SPINNER)]
            note = f" (waiting for PyPI, try {attempt + 1})" if attempt else ""
            app.static_hintbar.update(f"[{_pink()}]{frame} updating micro-cc {current_version} -> {latest}…{note}[/{_pink()}]")
            app.request_render()
            i += 1
            try:
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=0.3)
                break
            except asyncio.TimeoutError:
                continue

        await drain_task
        output = b"".join(chunks).decode(errors="replace").strip()
        if proc.returncode == 0 or "No matching distribution" not in output or attempt == 6:
            break
        await asyncio.sleep(10)

    # Verify in a fresh interpreter: rc 0 can still mean the old version was reinstalled.
    installed = ""
    if proc.returncode == 0:
        chk = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "from importlib.metadata import version; print(version('micro-cc'))",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        installed = (await chk.communicate())[0].decode().strip()
    if proc.returncode != 0 or installed != latest:
        tail = "\n".join(output.splitlines()[-5:]) or f"installed {installed or '?'}, expected {latest}"
        _log_update(sys.executable, latest, installed, proc.returncode, output)
        app._flash_status(f"Update failed (see ~/.micro-cc/update.log):\n{tail}", seconds=10)
        app._static_hint_text()
        return

    from micro_cc.self_heal_ import evict_stock_office_libs
    err = await asyncio.to_thread(evict_stock_office_libs)
    if err:
        app._flash_status(f"Update installed, but removing stock python-pptx/openpyxl failed:\n{err}", seconds=10)
        app._static_hint_text()
        return

    app.static_hintbar.update(f"[{_pink()}]+ updated {current_version} -> {latest} — restarting…[/{_pink()}]")
    app.request_render()
    await asyncio.sleep(0.8)

    # Re-exec via `-m` to force fresh sys.path lookup; sys.argv[0] may be pre-update snapshot.
    from micro_cc.utils.self_reload_ import exec_relaunch

    exec_relaunch()


async def cmd_reload(app):
    """Re-exec to pick up source edits; /update installs from PyPI instead."""
    # Separate from auto-reload to force restart now rather than waiting for next idle.
    from micro_cc.tui_native import self_reload_ui_  # local: self_reload_ui_ imports this module
    app.prompt.clear()
    if app._input_mode != "idle":
        app._flash_status("~ busy — esc first", seconds=3)
        return
    # Use same blocker check as auto-reload to avoid restarting under live subagents or GUI.
    blocker = self_reload_ui_.self_reload_blocker(app)
    if blocker:
        app._flash_status(f"~ can't reload — {blocker} active", seconds=4)
        return
    await self_reload_ui_.restart_self(app)


async def cmd_resume(app):
    """Continue the run the transcript left unanswered, at most MAX_RESUMES times for the same tail."""
    from micro_cc.utils.msg_normalize_ import interrupted_run, window_base
    from micro_cc.utils.msg_store_ import MAX_RESUMES, load_msgs, note_resume
    app.prompt.clear()
    if app._input_mode != "idle" or app._turn_running():
        app._flash_status("~ busy — esc first", seconds=3)
        return
    msgs = load_msgs(app._project_dir)
    if not interrupted_run(msgs):
        app._flash_status("nothing to resume: the last run finished", seconds=3)
        return
    attempt = note_resume(app._project_dir, window_base(msgs) + len(msgs))
    if attempt > MAX_RESUMES:
        await app._mount_row({"type": "error", "content": f" resumed {MAX_RESUMES} times without progress — "
                              "send a new message instead (the same request may be what keeps killing the run)"})
        return
    app._input_mode = "query_active"
    app._current_query_task = app._safe_task(app.do_query(None), "do_query")


async def cmd_author(app):
    await app._mount_row({
        "type": "text",
        "content": "author: George Juraj Salapa — https://gsequist.github.io/",
    })
    app.prompt.clear()


async def cmd_hidden_prompt(app, extra: str = "", *, name: str):
    """Run a prompt-kind slash command as a hidden system-reminder turn."""
    app.prompt.clear()
    if app._turn_running():
        app._flash_status(f"~ busy — try {name} again once this finishes")
        return
    if not any_configured():
        await app._mount_row({"type": "error", "content": "No API endpoint configured — run /login"})
        return
    app._input_mode = "query_active"
    app._current_query_task = app._safe_task(app.do_query(hidden_prompts.build(name, extra)), name)  # tracked so Esc can cancel it


_SUBAGENT_TERMINAL_STATUSES = {"DONE", "FAILED", "PAUSED"}


def _pending_subagents(project_dir: str) -> list:
    from micro_cc.utils import subagent_tracker_
    data = subagent_tracker_.read_tracked(project_dir)
    return [
        target for target, entry in data["subagents"].items()
        if entry["status"] not in _SUBAGENT_TERMINAL_STATUSES
    ]


async def cmd_gui(app):
    app.prompt.clear()

    if getattr(app, "_gui_shutdown", None) is not None:
        app._flash_status(f"> already running at {app._gui_url}")
        return

    if app._turn_running():
        app._flash_status("~ busy — try /gui again once this finishes")
        return

    if not any_configured():
        await app._mount_row({"type": "error", "content": "No API endpoint configured — run /login"})
        return

    from micro_cc.webui.launch import serve
    from micro_cc.tui_native import pollers_

    # Port is per folder; a busy one is another live session's, so no kill-and-retry.
    try:
        url, shutdown = serve(app._project_dir, model=app._current_model, trim_budget=app._trim_budget)
    except OSError as e:
        await app._mount_row({"type": "error", "content": str(e)})
        return
    app._gui_url = url
    app._gui_shutdown = shutdown
    app._input_mode = "gui"
    app._safe_task(pollers_.gui_watchdog_loop(app), "gui watchdog")

    await app._mount_row({
        "type": "text",
        "content": (
            f"> **GUI running** — [{url}]({url})\n\n"
            "Copied to your clipboard — paste it into a browser if the link "
            "above isn't clickable (common when this terminal is attached "
            "through Docker/SSH, where OSC 8 hyperlinks and text selection "
            "don't reach the outer terminal). This terminal is read-only "
            "until you close it; press **esc** to stop the server and come "
            "back."
        ),
    })
    app.prompt.placeholder = "see browser — esc to stop the GUI"
    app._refresh_status()
    app.copy_to_clipboard(url)


async def stop_gui(app) -> bool:
    """Tear down GUI server off the event loop; safe to call twice."""
    shutdown = getattr(app, "_gui_shutdown", None)
    if shutdown is None:
        return False
    # Cleared first so a second Esc during the join is a no-op.
    app._gui_shutdown = None
    app._gui_url = None
    app.prompt.placeholder = "stopping GUI…"
    try:
        await asyncio.to_thread(shutdown)
    finally:
        app._input_mode = "idle"
        app.prompt.placeholder = ""
        app.set_focus(app.prompt)
    return True


async def cmd_keys(app):
    app._input_mode = "keys"
    app._keys_stage = "name"
    app._keys_pending_name = None
    app._keys_values = {}
    app.prompt.clear()
    app.prompt.placeholder = "Env var name to store (e.g. AZURE_CLIENT_SECRET) — blank to finish"
    app.set_focus(app.prompt)

def _mcp_notice(app, text: str) -> None:
    """Login prompt/outcome from the background login: inline row when idle, status flash mid-turn."""
    if app._input_mode == "query_active":
        app._flash_status(f"~ {text}", seconds=8)
    else:
        asyncio.get_running_loop().create_task(app._mount_row({"type": "mcp_auth", "content": text}))


async def _mcp_login(app, name: str) -> None:
    from micro_cc.tools import mcp_login_
    msg = await mcp_login_.start_login(app._project_dir, name, lambda t: _mcp_notice(app, t))
    await app._mount_row({"type": "mcp_auth", "content": msg})


async def _mcp_pick(app, title: str, only_logged_in: bool, act) -> None:
    """No name given: option panel of OAuth servers with their login status."""
    from micro_cc.tools import mcp_login_
    app._flash_status("~ checking MCP servers…")
    rows = [r for r in await mcp_login_.oauth_servers(app._project_dir) if r["has_token"] or not only_logged_in]
    if not rows:
        await app._mount_row({"type": "mcp_auth", "content": mcp_login_.format_list(rows)})
        return
    app._option_panel.open(
        [PanelItem(r["name"], r["name"], f"{r['status']} · {r['url']}") for r in rows],
        on_select=lambda it: asyncio.get_running_loop().create_task(act(app, it.value)),
        title=title,
    )


async def cmd_mcp_login(app, arg: str = ""):
    app.prompt.clear()
    if arg:
        await _mcp_login(app, arg)
    else:
        await _mcp_pick(app, "Log in to which MCP server?", False, _mcp_login)


async def _mcp_logout(app, name: str) -> None:
    from micro_cc.tools import mcp_login_
    await app._mount_row({"type": "mcp_auth", "content": await mcp_login_.logout(app._project_dir, name)})


async def cmd_mcp_logout(app, arg: str = ""):
    app.prompt.clear()
    if arg:
        await _mcp_logout(app, arg)
    else:
        await _mcp_pick(app, "Forget the login for which MCP server?", True, _mcp_logout)


async def _switch_project(app, path: str) -> None:
    """Relaunch micro-cc on another folder, unless something here or there stops it."""
    import fcntl
    from micro_cc.tui_native import self_reload_ui_  # local: self_reload_ui_ imports this module
    from micro_cc.utils.msg_store_ import _storage_path
    if path == app._project_dir:
        app._flash_status("~ already in this folder", seconds=3)
        return
    if not os.path.isdir(path):
        await app._mount_row({"type": "error", "content": f"no such folder: {path} — /new makes one"})
        return
    blocker = self_reload_ui_.self_reload_blocker(app)
    if blocker:
        app._flash_status(f"~ can't switch — {blocker} active", seconds=4)
        return
    lock = _storage_path(path) / "writer.lock"
    if lock.exists():  # the new process would refuse to start, dropping the user to the shell
        fd = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            await app._mount_row({"type": "error", "content": f"{path} is open in another micro-cc window — switch there"})
            return
        finally:
            os.close(fd)
    await self_reload_ui_.restart_self(app, reason=f"> opening {os.path.basename(path) or path}…", argv=[path])


async def cmd_projects(app, arg: str = ""):
    """/projects: pick a past micro-cc folder; /projects <path>: open that folder."""
    from micro_cc.utils.projects_ import ago, normalize_path, recent_projects
    app.prompt.clear()
    if app._input_mode != "idle":
        app._flash_status("~ busy — esc first", seconds=3)
        return
    if arg:
        try:
            path = normalize_path(arg)
        except ValueError as e:
            await app._mount_row({"type": "error", "content": str(e)})
            return
        await _switch_project(app, path)
        return
    rows = [r for r in recent_projects() if r["path"] != app._project_dir]
    if not rows:
        await app._mount_row({"type": "text", "content": "No other micro-cc folders yet. /new <name> makes one next to this folder."})
        return
    app._option_panel.open(
        [PanelItem(r["path"], os.path.basename(r["path"]) or r["path"], f"{ago(r['used'])} · {r['path']}") for r in rows],
        on_select=lambda it: asyncio.get_running_loop().create_task(_switch_project(app, it.value)),
        title=f"Open which project? (now: {os.path.basename(app._project_dir)})",
    )


async def cmd_new(app, arg: str = ""):
    """/new <name>: make a folder next to this project and open it; a path works too."""
    from micro_cc.utils.projects_ import normalize_path
    app.prompt.clear()
    if not arg:
        await app._mount_row({"type": "text", "content": f"Type /new and a name, e.g. /new q3-review — it makes that folder in "
                              f"{os.path.dirname(app._project_dir)} and opens it. A full path works too."})
        return
    if any(c in arg for c in "/\\:~"):
        try:
            path = normalize_path(arg)
        except ValueError as e:
            await app._mount_row({"type": "error", "content": str(e)})
            return
    else:
        path = os.path.join(os.path.dirname(app._project_dir), arg.strip())
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        await app._mount_row({"type": "error", "content": f"couldn't create {path}: {e}"})
        return
    await _switch_project(app, path)


async def cmd_open(app):
    from micro_cc.utils.projects_ import open_folder
    app.prompt.clear()
    await app._mount_row({"type": "text", "content": open_folder(app._project_dir)})


# Builtins taking an argument ("/mcp-login notion"); bare form also listed in SLASH_COMMANDS.
ARG_COMMANDS = {
    "/mcp-login": cmd_mcp_login,
    "/mcp-logout": cmd_mcp_logout,
    "/projects": cmd_projects,
    "/new": cmd_new,
}


PREFIX_COMMANDS = {name: functools.partial(cmd_hidden_prompt, name=name) for name in hidden_prompts.PROMPT_BODIES}


SLASH_COMMANDS = {
    "/clear": cmd_clear,
    "/copy": cmd_copy,
    "/model": cmd_model,
    "/theme": cmd_theme,
    "/dangerous": cmd_dangerous,
    "/subagents": cmd_subagents,
    "/rewind": cmd_rewind,
    "/login": cmd_login,
    "/keys": cmd_keys,
    "/exit": cmd_exit,
    "/quit": cmd_exit,
    "/update": cmd_update,
    "/reload": cmd_reload,
    "/author": cmd_author,
    "/resume": cmd_resume,
    "/gui": cmd_gui,
    "/open": cmd_open,
    **ARG_COMMANDS,
}

_registry_prompt_names = {c["name"] for c in command_registry.COMMANDS if c["kind"] == "prompt"}
_registry_other_names = {c["name"] for c in command_registry.COMMANDS if c["kind"] != "prompt"}
assert set(PREFIX_COMMANDS) == _registry_prompt_names, (
    f"PREFIX_COMMANDS out of sync with command_registry.py: "
    f"{set(PREFIX_COMMANDS) ^ _registry_prompt_names}"
)
assert _registry_other_names <= set(SLASH_COMMANDS), (
    f"SLASH_COMMANDS missing handlers for: {_registry_other_names - set(SLASH_COMMANDS)}"
)
