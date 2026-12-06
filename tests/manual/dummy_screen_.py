"""Dummy screen: the real MicroTui with fake data. No network, HOME is a temp dir.

    source env/bin/activate
    python tests/manual/dummy_screen_.py

Slash commands run for real (/model /login /theme /rewind /dangerous /subagents, ctrl+b for bgprocs).
Dummy-only: /ask /ask-multi /ask-free /approve /approve-long /chart /surface /canvas /gif /scene /village /services /wanderer /turn /endpoint /ambient. Plain text gets a canned reply.
"""

import asyncio
import math
import os
import sys
import tempfile
from pathlib import Path

_HOME = tempfile.mkdtemp(prefix="microcc-dummy-")
os.environ["HOME"] = _HOME  # before any micro_cc import: settings, .env and message store land here
os.environ["ANTHROPIC_API_KEY"] = "dummy"

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from micro_cc.start_live_tui_ import MicroTui  # noqa: E402
from micro_cc import mods_  # noqa: E402
from micro_cc.tools import bash_tool, monitor_watch_  # noqa: E402
from micro_cc.tui_native import etype_handler_  # noqa: E402
from micro_cc.tui_native import screen_cmds_ as sc  # noqa: E402
from micro_cc.tui_native.alt_screen_ import ENTER_ALT_SCREEN, EXIT_ALT_SCREEN  # noqa: E402
from micro_cc.tui_native.keys_ import parse_key  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow  # noqa: E402
from micro_cc.utils import command_registry  # noqa: E402
from micro_cc.utils.msg_store_ import store_msgs  # noqa: E402

INTRO = (
    "**Dummy screen.** Nothing here touches your settings or the network.\n\n"
    "- `/model` `/login` `/theme` `/rewind` `/dangerous` `/subagents` work for real\n"
    "- `/ask` `/ask-multi` `/ask-free` `/approve` `/approve-long` open the question and approval panels\n"
    "- `/endpoint` cycles Anthropic / LiteLLM / Ollama so `/model` shows each list, `/ambient` toggles the status lines\n"
    "- `ctrl+b` opens the background processes, `@` and `/` open the live panels, ctrl+c or `/exit` quits"
)

MESSAGES = [
    {"type": "text", "content": INTRO},
    {"type": "user", "content": "explain how the scroll view follows the bottom"},
    {"type": "text", "content": "# heading\n\nSome **bold** and `inline code`, then a fence:\n\n```python\ndef f(x):\n    return x + 1\n```"},
    {"type": "thinking", "content": "weighing whether ScrollView or VStack owns this..."},
    {"type": "tool_call", "name": "bash_", "input": {"command": "git status"}, "result": "\x1b[32mM src/foo.py\x1b[0m\n\x1b[31mD src/bar.py\x1b[0m", "expanded": True},
    {"type": "tool_call", "name": "bash_", "input": {"command": "ls -la"}, "result": "total 12\ndrwxr-xr-x  a  b  c", "expanded": False},
    {"type": "error", "content": "No API endpoint configured — run /login"},
    {"type": "approval", "name": "bash_", "input": {"command": "rm -rf build/"}, "expanded": False},
    {"type": "user_queued", "content": "second question, queued mid-turn"},
]

ASK = [{"header": "db", "question": "Which database should the new service use for the event log?",
        "options": [{"label": "Postgres", "description": "Already in the stack, transactional, boring. Needs a migration for the new table and an index on (user_id, ts)."},
                    {"label": "SQLite", "description": "Zero ops, single file. Fine until two writers show up."},
                    {"label": "DuckDB", "description": "Great for the analytics queries, awkward for concurrent inserts."}]}]
ASK_MULTI = [{"header": "env", "question": "Which environments should this deploy to?", "multiSelect": True,
              "options": [{"label": "dev", "description": "auto-deploys on merge"}, {"label": "staging"}, {"label": "prod", "description": "needs approval"}]}]
ASK_FREE = [{"header": "name", "question": "What should the new branch be called?", "options": []}]
CHART = {"kind": "bar", "title": "Deploys per region", "labels": ["fra", "iad", "sfo", "hnd", "syd", "gru"],
         "series": [{"name": "ok", "values": [42, 61, 35, 28, 17, 22]}, {"name": "failed", "values": [3, 7, 2, 5, 1, 4]}]}
SURFACE = {"kind": "surface", "title": "p95 latency, hour x region", "height": 16,
           "series": [{"name": f"region {j}", "values": [60 + 40 * math.sin(i / 5) * math.cos(j / 4) + 30 * math.exp(-((i - 22) ** 2 + (j - 9) ** 2) / 25)
                                                        for i in range(36)]} for j in range(20)]}
CANVAS = {"title": "Dusk", "svg": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 160">
  <defs>
    <linearGradient id="sky" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#1b1446"/><stop offset="0.6" stop-color="#c2477a"/><stop offset="1" stop-color="#f6a65a"/>
    </linearGradient>
    <radialGradient id="sun"><stop offset="0" stop-color="#fff6c9"/><stop offset="1" stop-color="#f7b733"/></radialGradient>
  </defs>
  <rect width="320" height="160" fill="url(#sky)"/>
  <circle cx="210" cy="92" r="34" fill="url(#sun)"/>
  <path d="M0 120 L60 70 L95 98 L140 52 L190 110 L240 80 L320 125 L320 160 L0 160 Z" fill="#2b1d3f"/>
  <path d="M0 140 Q 80 105 160 135 T 320 130 L320 160 L0 160 Z" fill="#160f24"/>
  <g transform="translate(60 40) rotate(-12)"><ellipse cx="0" cy="0" rx="22" ry="7" fill="#ffffff" opacity="0.5"/></g>
  <path d="M250 40 a 10 10 0 1 1 20 0 a 10 10 0 1 1 -20 0" fill="none" stroke="#ffe9a8" stroke-width="2"/>
  <polyline points="20,30 30,25 40,32 50,24" fill="none" stroke="#ffffff" stroke-width="1.5"/>
  <text x="160" y="152" text-anchor="middle" fill="#ffd9a0" font-weight="bold">dusk over micro-cc</text>
</svg>"""}
ENDPOINTS = {"Anthropic": {"ANTHROPIC_API_KEY": "dummy"}, "LiteLLM": {"LITELLM_BASE_URL": "x", "LITELLM_API_KEY": "x"}, "Ollama": {"OLLAMA_BASE_URL": "x"}}
_ENDPOINT_VARS = {k for env in ENDPOINTS.values() for k in env} | {"MICROCC_PROVIDER"}

PROCS = [{"pid": 4821, "age": 312, "command": "npm run dev -- --host 0.0.0.0 --port 5173", "cwd": "/Users/george/dev/site"},
         {"pid": 5110, "age": 41, "command": "python -m http.server 8000", "cwd": None}]
WATCHES = [{"watch_id": "w1", "age": 90, "description": "tail the build log for ERROR", "command": "tail -f build.log | grep ERROR"}]
bash_tool.list_background_processes = lambda: PROCS
monitor_watch_.list_watches = lambda: WATCHES


def set_ambient(app, on: bool) -> None:
    app.working.update("⠋ Working…" if on else "")
    app.subagent_status.update("⚙ headless-worker-1: RUNNING (3 pending)\n⚙ headless-worker-2: DONE" if on else "")
    app.bgproc_status.update("◇ PID 4821: npm run dev  (312s)" if on else "")
    app.memory_flash.update("[italic]✎ memory reviewed — + prefers short docstrings; ~ updated picker notes[/italic]" if on else "")
    app._ambient = on


def add_commands(app) -> None:
    async def ask(qs):
        app.prompt.clear()
        answered = {"answered": None}
        await etype_handler_.handle_question_asked(app, {"answered": answered, "input": {"questions": qs}}, app.message_list, {}, {})
        app._input_mode = "idle"
        app._flash_status(f"answered: {answered['answered']}", seconds=6)

    async def approve(name, inp):
        app.prompt.clear()
        approval = {"approved": None}
        event = {"approval": approval, "id": os.urandom(3).hex(), "name": name, "input": inp}
        await etype_handler_.handle_approval_request(app, event, app.message_list, {}, {})
        app._input_mode = "idle"
        app._flash_status(f"approved: {approval['approved']}", seconds=6)

    async def chart(spec):
        app.prompt.clear()
        await app._mount_row({"type": "tool_call", "name": "chart_", "id": os.urandom(3).hex(), "input": spec, "result": "Chart shown."})

    async def canvas():
        app.prompt.clear()
        await app._mount_row({"type": "tool_call", "name": "canvas_", "id": os.urandom(3).hex(), "input": CANVAS, "result": "Canvas shown."})

    async def turn(_a):
        """A scripted model turn through the real event handlers: think, bash, think, bash, think, answer."""
        app.prompt.clear()
        await app._mount_row({"type": "user", "content": "why does the build fail?"})
        if app._loop_msgs is None:
            app._loop_msgs = []  # no real loop here; the handlers persist this list
        rows: dict = {}

        async def ev(event):
            try:
                await etype_handler_.ETYPES[event["type"]](app, event, app.message_list, rows, {})
            except BaseException:
                import traceback
                if os.environ.get("TURN_DEBUG"):
                    open(os.environ["TURN_DEBUG"], "a").write(traceback.format_exc())
                raise
            app.request_render()
            try:
                await asyncio.sleep(0.05)
            except BaseException:
                import traceback
                open(os.environ.get("TURN_DEBUG", os.devnull), "a").write("sleep interrupted:\n" + "".join(traceback.format_stack()))
                raise
            if os.environ.get("TURN_DEBUG"):
                with open(os.environ["TURN_DEBUG"], "a") as f:
                    f.write(f"after {event['type']}: " + " | ".join(
                        f"{type(e.component).__name__}:{getattr(e.component, '_mode', '') or getattr(e.component, '_msg', {}).get('type', '')}"
                        f"/{len(e.component.render(100))}" for e in app.message_list.entries[-4:]) + "\n")

        async def think(text):
            for word in text.split(" "):
                await ev({"type": "thinking_delta", "content": word + " "})

        for k, (thought, cmd, out) in enumerate([
            ("First I should look at what changed recently in the build config.", "git log --oneline -3", "a1 bump deps\nb2 tweak ci"),
            ("The deps bump is suspicious, let me check the lockfile diff.", "git diff b2 -- uv.lock", "- rich 14.0\n+ rich 15.0"),
        ]):
            await think(thought)
            await ev({"type": "tool_use_start", "name": "bash_"})
            if os.environ.get("TURN_APPROVE"):  # gated bash: the approval panel waits for enter
                app._input_mode = "query_active"
                await ev({"type": "approval_request", "id": f"t{k}", "name": "bash_", "input": {"command": cmd}, "approval": {}})
            await ev({"type": "tool_call", "id": f"t{k}", "name": "bash_", "input": {"command": cmd}})
            await ev({"type": "tool_result", "id": f"t{k}", "name": "bash_", "output": out})
            await ev({"type": "turn_boundary"})
        await think("rich 15 changed the console API, that matches the traceback.")
        for word in "The build broke when rich went to 15: pin it to 14 or port the Console call.".split(" "):
            await ev({"type": "text_delta", "content": word + " "})
        await ev({"type": "final_text", "content": ""})
        await ev({"type": "done"})

    async def gif(_a):
        """canvas_ with a picture: $DUMMY_GIF, else a little generated animation."""
        from micro_cc.tools.canvas_tool_ import canvas_
        app.prompt.clear()
        path = os.environ.get("DUMMY_GIF")
        if not path:
            from PIL import Image, ImageDraw
            path = os.path.join(_HOME, "orbit.gif")
            frames = []
            for k in range(24):
                im = Image.new("RGB", (160, 80), (16, 16, 32))
                d = ImageDraw.Draw(im)
                a = k / 24 * math.tau
                d.ellipse((70, 30, 90, 50), fill=(255, 200, 80))
                d.ellipse((76 + 50 * math.cos(a), 36 + 22 * math.sin(a), 84 + 50 * math.cos(a), 44 + 22 * math.sin(a)), fill=(110, 180, 255))
                frames.append(im)
            frames[0].save(path, save_all=True, append_images=frames[1:], duration=60, loop=0)
        inp = {"path": path, "title": os.path.basename(path)}
        await app._mount_row({"type": "tool_call", "name": "canvas_", "id": os.urandom(3).hex(), "input": inp,
                              "result": canvas_(**inp, project_dir=_HOME)})

    async def scene(_a):
        """scene_ playing the ridgeline frame program (tests/manual/scene_ridgeline.py), on cells."""
        from micro_cc.tools.scene_tool_ import scene_
        app.prompt.clear()
        inp = {"code": (REPO / "tests" / "manual" / "scene_ridgeline.py").read_text(), "rows": 20, "mode": "braille",
               "seconds": 30, "title": "latency ridgeline"}
        await app._mount_row({"type": "tool_call", "name": "scene_", "id": os.urandom(3).hex(), "input": inp,
                              "result": scene_(**inp)})

    async def village(_a):
        """scene_ game: the ascii night village (tests/manual/scene_village.py), arrows walk, esc hands keys back."""
        from micro_cc.tools.scene_tool_ import scene_
        app.prompt.clear()
        inp = {"code": (REPO / "tests" / "manual" / "scene_village.py").read_text(), "rows": 30, "mode": "braille",
               "seconds": 600, "interactive": True}
        await app._mount_row({"type": "tool_call", "name": "scene_", "id": os.urandom(3).hex(), "input": inp,
                              "result": scene_(**inp)})

    async def services(_a):
        """scene_, productive: a live service map (tests/manual/scene_services.py); arrows pick, space spikes."""
        from micro_cc.tools.scene_tool_ import scene_
        app.prompt.clear()
        inp = {"code": (REPO / "tests" / "manual" / "scene_services.py").read_text(), "rows": 24, "mode": "braille",
               "seconds": 600, "interactive": True, "title": "service map"}
        await app._mount_row({"type": "tool_call", "name": "scene_", "id": os.urandom(3).hex(), "input": inp,
                              "result": scene_(**inp)})

    async def wanderer(_a):
        """scene_ with the 3D kit and materials: a lantern-bearer, ascii-shaded (tests/manual/scene_wanderer.py)."""
        from micro_cc.tools.scene_tool_ import scene_
        app.prompt.clear()
        inp = {"code": (REPO / "tests" / "manual" / "scene_wanderer.py").read_text(), "rows": 34, "mode": "ascii",
               "seconds": 600, "interactive": True}
        await app._mount_row({"type": "tool_call", "name": "scene_", "id": os.urandom(3).hex(), "input": inp,
                              "result": scene_(**inp)})

    async def endpoint(_app):
        names = list(ENDPOINTS)
        current = next((n for n in names if all(os.environ.get(k) for k in ENDPOINTS[n])), None)
        nxt = names[(names.index(current) + 1) % len(names)] if current in names else names[0]
        for k in _ENDPOINT_VARS:
            os.environ.pop(k, None)
        os.environ.update(ENDPOINTS[nxt])
        app._flash_status(f"endpoint: {nxt}")

    async def ambient(_app):
        set_ambient(app, not app._ambient)

    def disabled(_app):
        async def run(_a):
            app._flash_status("disabled in the dummy screen")
        return run

    extra = {
        "/ask": ("question panel, described options", lambda a: ask(ASK)),
        "/ask-multi": ("question panel, multi-select", lambda a: ask(ASK_MULTI)),
        "/ask-free": ("question, freeform answer", lambda a: ask(ASK_FREE)),
        "/approve": ("approval panel, short input", lambda a: approve("bash_", {"command": "git push origin main"})),
        "/approve-long": ("approval panel, long input", lambda a: approve("write_", {"file_path": "/Users/george/dev/micro-cc/src/micro_cc/tui_native/option_panel_.py", "content": "x = 1\n" * 80})),
        "/chart": ("bar chart row, animates in", lambda a: chart(CHART)),
        "/surface": ("3D surface chart row, rises and spins", lambda a: chart(SURFACE)),
        "/canvas": ("canvas_ SVG drawing row, sweeps in", lambda a: canvas()),
        "/scene": ("scene_: a live frame program (the ridgeline), drawn in braille", scene),
        "/wanderer": ("scene_: a 3D lantern-bearer in ascii with glyph materials", wanderer),
        "/services": ("scene_: live service map, arrows pick a service, space sends a spike", services),
        "/village": ("scene_ game: ascii night village, arrows walk", village),
        "/gif": ("canvas_ playing a gif ($DUMMY_GIF or a generated one)", gif),
        "/turn": ("scripted turn: think, bash, think, bash, think, answer", turn),
        "/endpoint": ("cycle Anthropic / LiteLLM / Ollama", endpoint),
        "/ambient": ("toggle working / subagent / bgproc lines", ambient),
    }
    for name, (hint, fn) in extra.items():
        sc.SLASH_COMMANDS[name] = fn
        command_registry.COMMANDS.append({"name": name, "hint": hint, "kind": "ui"})
    for name in ("/update", "/reload", "/gui", "/clear", "/author", "/copy"):
        sc.SLASH_COMMANDS[name] = disabled(name)

    original = app._on_prompt_submitted

    async def submit(text, *args, **kwargs):
        query = text.strip()
        head = query.split()[0] if query else ""
        if app._input_mode == "idle" and query and (head in sc.PREFIX_COMMANDS or not query.startswith("/")):
            app.prompt.clear()
            await app._mount_row({"type": "user", "content": query})
            await app._mount_row({"type": "text", "content": "*(dummy reply — no model is called here)*"})
            return
        if app._input_mode == "idle" and head.startswith("/") and head not in sc.SLASH_COMMANDS and not mods_.has("command", name=head[1:]):
            app.prompt.clear()
            app._flash_status(f"unknown command {head}")
            return
        await original(text, *args, **kwargs)

    app._on_prompt_submitted = submit


def build() -> MicroTui:
    store_msgs(str(REPO), [
        m for i in range(1, 61) for m in (
            {"role": "user", "content": f"turn {i}: " + ("refactor the pickers so they share one renderer and keep the filter " * 3)[: 30 + (i * 7) % 70]},
            {"role": "assistant", "content": f"done {i}"},
        )
    ])
    app = MicroTui(str(REPO), messages=[])
    for msg in MESSAGES:
        app.message_list.add(MessageRow(msg))
    app._msg_rows = list(MESSAGES)
    app._project_files = [str(p.relative_to(REPO)) for p in sorted((REPO / "src").rglob("*.py"))][:400]
    app.statusbar.update("⏣ dummy | ◈ sonnet-5")
    set_ambient(app, True)
    add_commands(app)
    return app


async def amain() -> None:
    app = build()
    loop = asyncio.get_running_loop()
    app._running = True
    app._static_hint_text()
    app.set_focus(app.prompt)

    def on_input(data: str) -> None:
        if parse_key(data) == "ctrl+c":
            app._running = False
        else:
            app._on_terminal_input(data)

    sys.stdout.write(ENTER_ALT_SCREEN)
    sys.stdout.flush()
    app.terminal.start(on_input, app._on_terminal_resize)
    loop.add_reader(sys.stdin.fileno(), app._on_stdin_readable)
    render = asyncio.create_task(app._render_loop())
    banner = asyncio.create_task(app._banner_fx_loop())  # tagline typing and scene layers
    app.request_render()
    try:
        while app._running:
            await asyncio.sleep(0.1)
    finally:
        render.cancel()
        banner.cancel()
        loop.remove_reader(sys.stdin.fileno())
        app.terminal.stop()
        sys.stdout.write(EXIT_ALT_SCREEN)
        sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(amain())
