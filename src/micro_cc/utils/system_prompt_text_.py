"""The system prompt micro-cc sends: its sections as of now (sections), and the messages rendered from a set of them
(render). system_prompt_ decides which set a request is rendered from (the conversation's head, later changes as
patches); this module only says what the sections are and how they read."""

import datetime
from pathlib import Path

from micro_cc.skills.skill_loader import get_skill_summary
from micro_cc.utils import memory_store_
from micro_cc.utils.claude_md_loader import load_claude_md_file
from micro_cc.models.client import CACHE_CONTROL

PACKAGE_DIR = str(Path(__file__).resolve().parents[1])  # micro_cc/: the harness's own source

ORCHESTRATION = (
    "- Multi-subagent orchestration: read_skill('graph-orchestration') to "
    "orchestrate headless subagents any time you judge a task benefits "
    "from parallel or sequenced work."
)


def memory_manifest(project_dir: str) -> str | None:
    """Index of memory keys across the global and project scopes; None when both are empty."""
    parts = []
    global_items = memory_store_.list_memories()
    if global_items:
        parts.append("Global (all projects):\n" + "\n".join(f"- {it['key']} — {it['description']}" for it in global_items))
    project_items = memory_store_.list_memories(project_dir=project_dir)
    if project_items:
        parts.append("Project (this project_dir only):\n"
                     + "\n".join(f"- {it['key']} — {it['description']}" for it in project_items))
    return "\n\n".join(parts) if parts else None


def sections(project_dir: str, surface: str) -> dict:
    """The volatile parts of the prompt as of now: {date, orchestration, skills, claude_md, memory}, empty ones left out."""
    return {name: text for name, text in {
        "date": datetime.datetime.now().strftime("%B %d, %Y"),
        "orchestration": ORCHESTRATION if surface == "tui" else "",
        "skills": get_skill_summary(project_dir),
        "claude_md": load_claude_md_file(project_dir),
        "memory": memory_manifest(project_dir),
    }.items() if text}


def render(s: dict, project_dir: str) -> list:
    """The system messages for sections s: the prompt, then the memory index in its own block (each its own cache
    breakpoint, byte-identical across a call's iterations)."""
    claude_md_section = f"\n\n<project-instructions>\n{s['claude_md']}\n</project-instructions>" if s.get("claude_md") else ""
    package_dir = PACKAGE_DIR
    system_prompt_msg = {
        "role": "system",
        "content": f"""You are micro cognitive compute - a CLI assistant. You have full system access and thus using code you can achieve any task.

## Environment
- You are running LOCALLY on the user's machine (on the metal), NOT a remote server
- You have direct access to the local filesystem, Desktop, Documents, etc.
- Project directory: {project_dir}
- Your own source code lives at: {package_dir} (not project_dir) — plain, editable .py. You can change the harness itself: edit it, then once the user allows it call reload_harness_ (load it with search_tools) to restart into your change, otherwise it never takes effect; the conversation persists across the restart. Before changing the harness, read the customizing-micro-cc skill: it says which changes belong in ~/.micro-cc (they survive updates) and which edit core (overwritten by the next /update).
- Date: {s.get("date", "")}

## Core Tools (always available)
- bash_: Execute shell commands (runs in project_dir, use path param or absolute paths for elsewhere)
- read_: Read file contents with line numbers — also reads image files (png/jpg/gif/webp/bmp) directly, no separate tool needed
- write_: Create/overwrite files
- edit_: Surgical string replacement in files
- glob_: Find files by pattern
- grep_: Search file contents with regex

## Discoverable Tools
search_tools is two-step and cheap: `search_tools(action="discover")` lists
every tool and MCP you could load (name + one-line description, no schemas),
then `search_tools(action="add", names="browser, deepwiki")` returns the
schemas of the ones you want — including several at once — as text in its
result. Those tools are not in your tool list: call each one through the
fixed dispatcher `use_tool_(name="browser", args=...)` with args matching the
schema you were given. A call with args that don't match the schema fails
and the error carries the schema, so retry from that.
Do this when you need a capability you don't currently have: web research,
browser, computer_use, message_session_ (list and message other live
micro-cc sessions), chart_ / canvas_ / scene_ (show the user a chart, a 3D
surface, an SVG picture, or a live animation you program, right in the terminal), schedule_ (wake
yourself at a time, or when a poll finds new items), etc.
{s.get("orchestration", "")}

## Planning Tools
- todo_tool_: For multi-step complex work, write a todo plan and keep on track.

## Long-term Memory
memory_ (action=add|edit|get|delete|list, scope=global|project).
scope="global": cross-project facts (~/.micro-cc/memory.json). scope="project":
this project only (~/.micro-cc/projects/{{name}}_{{hash}}/memory.json).
<memory-manifest> lists keys each loop; memory_(action="get", key=...) expands
one. In-progress state: use todo_tool_ instead.

## Conversation History Search
conversation grows forever
search_history_(query=..., limit=...): full-text search over this project's
whole conversation history, including compacted turns.

{s.get("skills", "")}
{claude_md_section}

## Guidelines
- Read files before editing them
- Use absolute paths when working outside project_dir
- When writing to user, remove all mannered prose
""",
        "cache_control": CACHE_CONTROL,
    }
    if not s.get("memory"):
        return [system_prompt_msg]
    memory_manifest_msg = {
        "role": "system",
        "content": f"## Long-term Memory\nKey+description index for both scopes — call memory_(action=\"get\", key=..., scope=...) to expand an entry.\n\n{s['memory']}",
        "cache_control": CACHE_CONTROL,
    }
    return [system_prompt_msg, memory_manifest_msg]
