"""Command registry shared by TUI and GUI; gui=False marks TUI-only commands."""

COMMANDS = [
    {"name": "/model", "hint": "switch model", "kind": "ui"},
    {"name": "/theme", "hint": "switch color theme (or edit ~/.micro-cc/theme.json)", "kind": "ui"},
    {"name": "/dangerous", "hint": "which tools need approval", "kind": "ui"},
    {"name": "/subagents", "hint": "max headless subagents running at once (default 4)", "kind": "ui", "gui": False},
    {"name": "/rewind", "hint": "undo back to an earlier turn", "kind": "ui"},
    {"name": "/clear", "hint": "erase this project's conversation", "kind": "action"},
    {"name": "/resume", "hint": "continue a run that died before its final reply (crash, kill, quit)", "kind": "action", "gui": False},
    {"name": "/copy", "hint": "copy transcript to clipboard", "kind": "ui"},
    {"name": "/projects", "hint": "switch to another micro-cc folder (or /projects <path>)", "kind": "action", "takes_args": True, "gui": False},
    {"name": "/new", "hint": "make a new project folder next to this one and open it", "kind": "action", "takes_args": True, "gui": False},
    {"name": "/open", "hint": "show this project's folder in Finder / Explorer", "kind": "action", "gui": False},
    {"name": "/setup", "hint": "configure settings + statusline", "kind": "prompt", "takes_args": True},
    {"name": "/new-skill", "hint": "create a new skill", "kind": "prompt", "takes_args": True},
    {"name": "/new-mcp", "hint": "register a new MCP server", "kind": "prompt", "takes_args": True},
    {"name": "/skills", "hint": "list skills you have + how to add more", "kind": "prompt", "takes_args": True},
    {"name": "/mcp", "hint": "list MCP servers you have + how to add more", "kind": "prompt", "takes_args": True},
    {"name": "/mcp-login", "hint": "log in to an OAuth MCP server (no name = list them)", "kind": "action", "takes_args": True},
    {"name": "/mcp-logout", "hint": "forget an OAuth MCP server's stored login", "kind": "action", "takes_args": True},
    {
        "name": "/headless",
        "hint": "run a single prompt headlessly (microcc-headless, the -p mode) — cron-friendly, no manifest",
        "kind": "prompt",
        "takes_args": True,
    },
    {
        "name": "/doctor",
        "hint": "diagnose a broken/fragile install (pipx, uv, Homebrew-managed python…) and hand you the fix commands",
        "kind": "prompt",
        "takes_args": True,
    },
    {
        "name": "/optimize",
        "hint": "detect your OS + terminal, install/configure the best one (images, colors, Shift+Enter) and relaunch",
        "kind": "prompt",
        "takes_args": True,
        "gui": False,
    },
    {"name": "/author", "hint": "credit", "kind": "action"},
    {"name": "/login", "hint": "endpoint + API key", "kind": "tui"},
    {
        "name": "/keys",
        "hint": (
            "store project-scoped secrets — typed values never reach the model, "
            "written straight to {project_dir}/.env, auto-sourced into every "
            "bash_ call; no vaulting beyond that"
        ),
        "kind": "tui",
    },
    {"name": "/exit", "hint": "quit", "kind": "action", "gui": False},
    {"name": "/update", "hint": "install latest micro-cc", "kind": "action", "gui": False},
    {
        "name": "/reload",
        "hint": "restart to pick up edits to micro-cc's own source (no PyPI install)",
        "kind": "action",
        "gui": False,
    },
    {"name": "/gui", "hint": "open this session in the browser", "kind": "action", "gui": False},
]
