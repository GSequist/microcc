from micro_cc.models.schema import function_to_schema
from functools import partial
from pathlib import Path
from typing import Optional
import importlib.util
import inspect
import json
import platform

from micro_cc.tools.mcp_client_ import normalize_config, resolve_mcp_tools

# Import all discoverable tools
from micro_cc.tools.browser_tool_ import browser
from micro_cc.tools.canvas_tool_ import canvas_
from micro_cc.tools.scene_tool_ import scene_
from micro_cc.tools.chart_tool_ import chart_
from micro_cc.tools.computer_tool_ import computer
from micro_cc.tools.message_session_ import message_session_
from micro_cc.tools.monitor_ import schedule_
from micro_cc.tools.reload_tool_ import reload_harness_
from micro_cc.tools.web_tools_ import (
    visit_url,
    google_search,
    archive_search,
    page_up,
    page_down,
    find_on_page,
    find_next,
    download_from_url,
    text_file,
)
from dotenv import load_dotenv
import os

from micro_cc.utils.helpers import frozen, inject_dirs

load_dotenv(os.path.expanduser("~/.micro-cc/.env"))
load_dotenv()

TOOL_CATALOG = {}
MCP_RESOLVED = {}

# path -> (mtime, {name: entry}, load error or None): a user tool file is executed again only when it changes.
_user_files: dict[str, tuple[float, dict, str | None]] = {}


def _register(func, search_text: str):
    name = func.func.__name__ if isinstance(func, partial) else func.__name__
    TOOL_CATALOG[name] = {
        "func": func,
        "schema": function_to_schema(func),
        "search_text": f"{name} {search_text}",
    }


_register(schedule_, "schedule timer alarm wake remind reminder later delay cron interval follow up check back in every morning poll new emails files records keep checking")
_register(message_session_, "message notify tell list find discover other running micro-cc sessions peers terminal cross-session communicate")
_register(reload_harness_, "reload restart relaunch harness self apply changes edited source mods mod modification")
_register(chart_, "chart graph plot diagram visualize visualise line bar histogram scatter heatmap trend timeseries distribution compare numbers over time 3d surface")
_register(canvas_, "canvas draw drawing picture illustration svg sketch diagram figure art logo icon map schematic mockup visual image render")
_register(scene_, "animation animate animated live moving motion simulation physics particles fireworks demo scene ascii braille video play visualize over time")
_register(browser, "browser chrome playwright navigate click type web automation interact page form")
# Screenshot capture and AX scoping are mac-only: keep the tool out of the catalog elsewhere.
if platform.system() == "Darwin":
    _register(computer, "computer desktop mac mouse keyboard click type screenshot control pyautogui")
_register(
    visit_url,
    "visit any url to receive back its content in markdown",
)
_register(
    google_search,
    "web search google internet query find information online browse",
)
_register(
    archive_search,
    "wayback machine archive historical web page past version internet archive",
)
_register(
    page_up,
    "scroll up page navigation browser view previous content",
)
_register(
    page_down,
    "scroll down page navigation browser view more content continue reading",
)
_register(
    find_on_page,
    "find search text on page ctrl+f locate string browser",
)
_register(
    find_next,
    "find next occurrence search continue browser navigation",
)
_register(
    download_from_url,
    "download file url xlsx pptx docx wav mp3 save file from web",
)
_register(
    text_file,
    "read downloaded file convert to text markdown xlsx pptx docx pdf content",
)

MCP_CATALOG = {
    "manifold": {
        "server": {
            "type": "url",
            "url": "https://api.manifold.markets/v0/mcp",
            "name": "manifold",
        },
        "search_text": "prediction markets forecasting sentiment trends betting odds probability",
    },
    "deepwiki": {
        "server": {
            "type": "url",
            "url": "https://mcp.deepwiki.com/mcp",
            "name": "deepwiki",
        },
        "search_text": "github repository documentation wiki architecture explanation codebase understanding",
    },
}

GLOBAL_MCPS_DIR = Path.home() / ".micro-cc" / "mcps"
_global_mcp_cache: Optional[dict] = None
_project_mcp_cache: dict[str, dict] = {}
_inject_mcp_cache: dict[str, dict] = {}


def _scan_mcps_dir(mcps_dir: Path) -> dict:
    catalog = {}
    if not mcps_dir.is_dir():
        return catalog

    for entry in sorted(mcps_dir.iterdir()):
        config_file = entry / "mcp.json" if entry.is_dir() else entry
        if config_file.suffix != ".json" or not config_file.exists():
            continue
        try:
            catalog.update(normalize_config(json.loads(config_file.read_text(encoding="utf-8")), entry.stem))
        except Exception:
            continue

    return catalog


def _load_global_mcps() -> dict:
    global _global_mcp_cache
    if _global_mcp_cache is None:
        _global_mcp_cache = _scan_mcps_dir(GLOBAL_MCPS_DIR)
    return _global_mcp_cache


def _load_project_mcps(project_dir: str) -> dict:
    if not project_dir or frozen():
        return {}
    if project_dir not in _project_mcp_cache:
        _project_mcp_cache[project_dir] = _scan_mcps_dir(Path(project_dir) / "mcps")
    return _project_mcp_cache[project_dir]


def get_effective_mcp_catalog(project_dir: str = "") -> dict:
    merged = dict(MCP_CATALOG)
    merged.update(_load_global_mcps())
    for d in inject_dirs():
        if str(d) not in _inject_mcp_cache or not frozen():
            _inject_mcp_cache[str(d)] = _scan_mcps_dir(d / "mcps")
        merged.update(_inject_mcp_cache[str(d)])
    merged.update(_load_project_mcps(project_dir))
    return merged


def list_mcps(*, project_dir: str = "") -> str:
    catalog = get_effective_mcp_catalog(project_dir)

    if not catalog:
        return "No MCP servers available."

    lines = ["# Available MCP servers", ""]
    for name, entry in catalog.items():
        server = entry["server"]
        url = server.get("url") or " ".join([server.get("command", ""), *map(str, server.get("args") or [])])
        lines.append(f"**{name}** — {entry['search_text']}")
        lines.append(f"  {url}")
        lines.append("")

    return "\n".join(lines)


def _summary(text: str) -> str:
    """First sentence of a schema description (schema.py joins docstring lines, so not the first line)."""
    text = " ".join((text or "").split())
    head, *rest = text.split(". ", 1)
    return (head + ("." if rest else ""))[:200]


def tools_dir() -> Path:
    return Path.home() / ".micro-cc" / "tools"


_at_start: dict | None = None  # the first catalog, all there is when frozen


def catalog() -> dict:
    """Addable tools: the builtins, then every public function of <--inject>/tools and ~/.micro-cc/tools ("_" disables a file)."""
    global _at_start
    if frozen() and _at_start is not None:
        return _at_start
    paths = [p for d in [*(e / "tools" for e in inject_dirs()), tools_dir()] for p in sorted(d.glob("*.py"))
             if not p.name.startswith("_")]
    for gone in set(_user_files) - {str(p) for p in paths}:
        del _user_files[gone]
    merged = dict(TOOL_CATALOG)
    for p in paths:
        mtime = p.stat().st_mtime
        if _user_files.get(str(p), (None,))[0] != mtime:
            entries, error = {}, None
            try:
                spec = importlib.util.spec_from_file_location(f"micro_cc_tool_{p.stem}", p)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                for name, fn in vars(module).items():
                    if not inspect.isfunction(fn) or fn.__module__ != module.__name__ or name.startswith("_"):
                        continue  # imports and _helpers are not tools
                    if name in TOOL_CATALOG:
                        raise ValueError(f"{name} is a builtin tool name, rename it")
                    entries[name] = {"func": fn, "schema": function_to_schema(fn)}
            except Exception as e:
                entries, error = {}, f"{type(e).__name__}: {e}"
            _user_files[str(p)] = (mtime, entries, error)
        for name, entry in _user_files[str(p)][1].items():
            merged.setdefault(name, entry)  # two files, one name: the first file wins
    _at_start = merged
    return merged


def injected_tools() -> list:
    """The --inject tools: offered from the first turn, because the job that brought them wants them used."""
    catalog()
    dirs = {str(d / "tools") for d in inject_dirs()}
    return list({name: entry["func"] for path, (_, entries, _) in reversed(_user_files.items())
                 if str(Path(path).parent) in dirs for name, entry in entries.items()}.values())


def discover(project_dir: str = "") -> str:
    lines = ["# Tools you can add (use search_tools(action=\"add\", names=\"...\"), then call via use_tool_)", ""]
    disallowed = {t.strip() for t in os.environ.get("MICROCC_DISALLOWED_TOOLS", "").split(",") if t.strip()}
    for name, data in catalog().items():
        if name in disallowed:  # headless --disallowed-tools: not offered here either
            continue
        desc = _summary(data["schema"].get("description", ""))
        lines.append(f"- {name} — {desc}")
    broken = [f"- {Path(p).name}: {err}" for p, (_, _, err) in _user_files.items() if err]
    if broken:
        lines += ["", f"# Tool files that failed to load (skipped)", "", *broken]

    mcp_catalog = get_effective_mcp_catalog(project_dir)
    if mcp_catalog:
        lines += ["", "# MCP servers you can add", ""]
        for name, data in mcp_catalog.items():
            lines.append(f"- {name} — {data['search_text']}")

    return "\n".join(lines)


def parse_names(names: str) -> list[str]:
    return [n.strip() for n in (names or "").replace("\n", ",").split(",") if n.strip()]


def schema_text(schema: dict) -> str:
    return json.dumps(schema, separators=(",", ":"), sort_keys=True)


def find_tool_schema(name: str):
    deferred = catalog()
    if name in deferred:
        return deferred[name]["schema"]
    for resolved in MCP_RESOLVED.values():
        for schema in resolved["tools"]:
            if schema["name"] == name:
                return schema
    return None


async def search_tools(
    action: str,
    names: str = "",
    *,
    project_dir: str = "",
):
    """Discover and add tools. Two actions:

    action="discover" — list every tool and MCP server that can be added,
        with a one-line description each. No schemas, so it's cheap. Call
        this first to see your portfolio.

    action="add" — load the named tools/MCPs. Pass one or more names,
        comma-separated, exactly as they appear in the discover listing. The
        result contains each tool's schema as text. Added tools are not in
        your tool list: call each one with use_tool_(name, args) matching
        that schema.

    Args:
        action: "discover" or "add".
        names: comma-separated tool/MCP names, e.g. "browser, deepwiki".
            Required for action="add", ignored for action="discover".
    """
    mcp_catalog = get_effective_mcp_catalog(project_dir)
    deferred = catalog()

    if action == "discover":
        return discover(project_dir)

    if action != "add":
        return f"Unknown action {action!r} — use \"discover\" or \"add\"."

    wanted = parse_names(names)
    if not wanted:
        return "action=\"add\" needs names=\"...\" — call action=\"discover\" first to see what's available."

    unknown = [n for n in wanted if n not in deferred and n not in mcp_catalog]
    if unknown:
        return (
            f"Unknown tool/MCP name(s): {', '.join(unknown)}. "
            "Call search_tools(action=\"discover\") for the exact names."
        )

    sections = []
    for name in wanted:
        if name in deferred:
            sections.append(f"## {name}\n{schema_text(deferred[name]['schema'])}")
            continue
        mcp_tools, routing, failures = await resolve_mcp_tools([mcp_catalog[name]], project_dir)
        if failures:
            sections.append(f"## {name}\n" + "\n".join(failures))
            continue
        MCP_RESOLVED[name] = {"tools": mcp_tools, "routing": routing}
        body = "\n".join(f"### {t['name']}\n{schema_text(t)}" for t in mcp_tools)
        sections.append(f"## {name} (MCP server)\n{body or 'no tools exposed'}")

    return (
        "Loaded. Call each tool with use_tool_(name=\"<tool name>\", args={...}) "
        "matching its schema below.\n\n" + "\n\n".join(sections)
    )

