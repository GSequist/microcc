"""One-time release note per version, shown until the first message (TUI and GUI)."""

from importlib.metadata import version

from micro_cc.utils import settings_store_

# Key = the version the next publish ships: run `./publish.sh --next`. Versions without an entry show nothing.
NOTES = {
    "0.2.166": [
        "Headless --tools a,b: the run gets only the tools you name, handy for small local models",
        "Headless no longer hangs on exit after using a local (stdio) MCP server",
    ],
    "0.2.165": [
        "Headless --resume now sends a failed model call again, with the same history",
        "A failed model call is sent 3 times, not 9, and each failed attempt is logged as a model_call_failed event",
        "Headless refuses an unknown --model instead of quietly running another one; --no-thinking is new (not recommended)",
        "An MCP server that fails to connect no longer marks a finished headless run as failed",
        "Headless and scheduled runs get a shorter system prompt without terminal-only instructions",
    ],
    "0.2.163": [
        "/update now sees a release the moment it is published: PyPI answers inconsistently for about 30 s after an upload, so the check asks several times and takes the newest",
    ],
    "0.2.162": [
        "/update checks PyPI's package index the way pip does, so a release you just published is seen on the first /update instead of only the second",
    ],
    "0.2.161": [
        "Fixed the startup banner vanishing when the terminal is narrowed: it now collapses to the small wordmark and then the name",
    ],
    "0.2.160": [
        "The startup banner shrinks with your terminal: full wordmark, then a small one, then just the name",
    ],
    "0.2.159": [
        "Images you attach or Claude reads stay visible to it on your next message, instead of dropping to a placeholder",
        "Long tool runs with many parallel steps keep hitting the prompt cache on Claude (direct, Bedrock, Vertex, Foundry, LiteLLM)",
        "Claude and other cache-capable models via OpenRouter now use the prompt cache, pinned to your conversation",
    ],
    "0.2.158": [
        "Opening microcc in your home folder, a system folder or a new folder shows an arrow-key picker: pick a recent project, browse your folders or make a new project folder (Windows shows C:\\ paths)",
        "Claude now draws formulas, financial tables, charts, flowcharts, trees, truth tables, sheet music and Go boards as pictures in its replies",
        "Background process updates show as a one-line card; click it to expand",
        "The cache-miss warning stays on screen long enough to read",
    ],
    "0.2.154": [
        "Cheaper long sessions: Claude's prompt cache now lives 1 hour instead of 5 minutes, so coming back after a "
        "coffee or a long read re-reads your conversation from cache (a fraction of the price) instead of paying for all of it again",
        "OpenAI, Azure and GPT via LiteLLM cache for 12 hours, pinned to your conversation, and a cache miss on them is now flagged like Claude's",
        "Claude via LiteLLM/Bedrock now caches every tool step, not just the system prompt, so long tool runs cost far less",
        "When the cache does miss, the warning says why (e.g. system changed) straight from Anthropic or Foundry",
    ],
    "0.2.151": [
        "Typing microcc in your home folder now offers your recent projects; Enter still continues there",
        "/projects switches folder, /new <name> makes a project folder, /open shows it in Finder or Explorer",
        "Windows: run microcc straight from PowerShell (open a new window once), and paste C:\\ paths as they are",
    ],
    "0.2.150": [
        "The banner now plays the logo hop over the season by default; /customize or ask to change it (banner_season)",
    ],
    "0.2.149": [
        "A playing scene pauses while it's scrolled out of view and carries on when you scroll back; each scene shows its frame count and rate",
    ],
    "0.2.148": [
        "Ask for a live animation or a small game: scenes are programs drawn in braille, dither or ascii every frame, in any terminal; interactive ones play when you click them",
        "Pictures in the terminal: ask for a drawing (SVG, can animate) or show an image or gif, all drawn in the terminal's own characters",
        "Charts animate in, and there's a rotating 3D surface chart",
        "Smoother screen: the TUI now draws on a cell grid and only rewrites what changed",
        "Fixed: thinking could vanish mid-turn while a tool waited for approval, and memory review had stopped running",
    ],
    "0.2.145": [
        "Your own tools: drop a Python file in ~/.micro-cc/tools/ and each function in it becomes a tool the model can add and call, edits apply live",
    ],
    "0.2.144": [
        "Web search works without a key now: results come keyless, and /login -> Web search adds a SerpAPI key for Google results",
        "Logging into a provider no longer wipes other keys saved in ~/.micro-cc/.env",
    ],
    "0.2.139": [
        "/optimize checks your OS and terminal, then installs and configures the best one (images, colors, Shift+Enter): Ghostty on macOS, WezTerm on WSL/Windows",
        "Removed /message-session: just ask to message another session and the model does it",
    ],
    "0.2.136": [
        "Ask for a chart: line, area, scatter, bar, histogram, heatmap and more, drawn right in the terminal",
        "Paste an image into the input with ctrl+v or Cmd+V (TUI)",
        "Questions from the model now always offer an Other option so you can type your own answer",
        "Removed the unused /graph and /optimize commands; subagent orchestration works without them",
    ],
    "0.2.135": [
        "OAuth MCP servers now re-login reliably when a token is rejected, even one that looked unexpired",
        "/mcp-login lists your OAuth MCP servers with their login status and logs you in; /mcp-logout forgets a login",
    ],
    "0.2.133": [
        "Memory review after compaction now checks facts against your full conversation history before saving, and notes where each one came from",
    ],
    "0.2.132": [
        "/keys now replaces a key you enter again (e.g. a fresh GRAPH_API_KEY) instead of appending a stale duplicate to .env",
        "Coming back from /gui on a long conversation no longer leaves a garbled status line: the screen fully redraws on return",
        "GUI server errors and warnings go to ~/.micro-cc/gui.log instead of spilling into the terminal",
        "Pressing esc to leave /gui no longer freezes the terminal while the server shuts down",
    ],
    "0.2.131": [
        "Decks on your own template: drop in a .pptx/.potx and microcc fills its layouts with real titles, text and native charts",
        "The browser tool can drive your own running Chrome (with your logins) once remote debugging is on",
    ],
    "0.2.130": [
        "Thinking now shows when you reopen or rewind a conversation, and is kept for the model on the same provider",
        "LiteLLM: thinking is now sent back to the model correctly, for both Claude and GPT",
    ],
    "0.2.129": [
        "Ask \"keep checking my emails\" (or files, or any API): microcc checks quietly and only wakes on new items",
        "Your computer stays awake while microcc has work running, on macOS, Linux and Windows (WSL)",
    ],
    "0.2.112": [
        "Auto gate: a model check can allow gated calls it judges safe (turn on in /dangerous)",
        "Approval prompts now explain each call in plain language and show a risk badge",
        "Deleting files, sudo, uploads, system settings and git push always ask, even in Auto",
    ],
}


def pending() -> dict | None:
    """Note for the installed version if the user hasn't seen it yet."""
    v = version("micro-cc")
    lines = NOTES.get(v)
    if not lines or settings_store_.get_setting("seen_version") == v:
        return None
    return {"version": v, "lines": lines}


def mark_seen() -> None:
    settings_store_.edit_setting("seen_version", version("micro-cc"))
