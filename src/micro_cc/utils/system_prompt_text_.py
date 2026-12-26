"""The system prompt micro-cc sends: its sections as of now (sections), and the messages rendered from a set of them
(render). system_prompt_ decides which set a request is rendered from (the conversation's head, later changes as
patches); this module only says what the sections are and how they read."""

import datetime
import os
from pathlib import Path

from micro_cc.skills.skill_loader import get_skill_summary
from micro_cc.utils import memory_store_, status_marker
from micro_cc.utils.claude_md_loader import load_claude_md_file
from micro_cc.models.client import CACHE_CONTROL

PACKAGE_DIR = str(Path(__file__).resolve().parents[1])  # micro_cc/: the harness's own source

ORCHESTRATION = (
    "- Multi-subagent orchestration: read_skill('graph-orchestration') to "
    "orchestrate headless subagents any time you judge a task benefits "
    "from parallel or sequenced work."
)

CRON = (
    "This is a scheduled run in a container: it is unattended and nobody reads along. Ask with ask_user_question_tool_ "
    "only when a person has to decide: the run ends there and the answer starts a new one. Don't count on background "
    "processes, or files outside the project directory, being there in a later run."
)

# Only the TUI draws these: other surfaces would show the blocks as code, so they are not told about them.
FENCES = r"""In your replies these fenced blocks are drawn as pictures (the source is hidden; a block that does not parse shows
as code and you are not told). You have all of these at hand: use them freely to impress, never for code you show.
- ```math: LaTeX (\frac, \sqrt, \sum, \int, matrices, Greek, aligned). One formula per line.
- ```abc: ABC music notation (M: L: K: header, notes, [CEG] chords, | bars, ( ) slurs, - ties, (3 triplets, "Am" chord symbols,
  w: lyrics) engraved as a staff with clef, beams and key signature.
- ```fin: a financial table. One row per line, cells split by |, first row the header, a --- line draws a rule and the
  row after it is a bold subtotal. Negatives as (1,234) or -1,234 draw red; changes as +8.8% / -1.3% draw green ▲ / red ▼.
- ```chart: one static chart as JSON with the chart_ tool's fields: {"kind":"bar","title":"Revenue","labels":["Q1","Q2"],
  "series":[{"name":"2025","values":[3,5]}]}; kinds line area scatter bar hbar histogram heatmap share. For a 3D
  surface, animation or several panels use chart_ / scene_.
- ```mermaid: a flowchart / graph (TD or LR), stateDiagram-v2, sequenceDiagram or pie. Other mermaid types (gantt, er,
  class, mindmap) are not drawn and show as source, so only use those when the user wants the source.
- ```tree: an indented outline (a directory layout, an org chart, a hierarchy) drawn with ├── └── branches. Do not draw trees by hand.
- ```logic: boolean expressions, one per line (& | ! ^ -> <-> or AND OR NOT XOR, up to 6 variables), drawn as a truth table with
  the sub-expressions as columns and a verdict; two lines are compared for equivalence.
- ```goban: a position of the board game Go: `size 9`, `B: D4 E5`, `W: D5`, `last: E5` (columns skip I). Never ```go: that is
  the programming language and stays code."""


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
    """The volatile parts of the prompt as of now: {date, orchestration, fences, status, cron, skills, claude_md, memory}, empty ones left out."""
    return {name: text for name, text in {
        "date": datetime.datetime.now().strftime("%B %d, %Y"),
        "orchestration": ORCHESTRATION if surface == "tui" else "",
        "fences": FENCES if surface == "tui" else "",
        "status": status_marker.STATUS_INSTRUCTIONS if surface == "headless" else "",  # how a headless run must end
        "cron": CRON if surface == "headless" and os.environ.get("MICROCC_CRON_JOB") else "",
        "skills": get_skill_summary(project_dir),
        "claude_md": load_claude_md_file(project_dir),
        "memory": memory_manifest(project_dir),
    }.items() if text}


def render(s: dict, project_dir: str) -> list:
    """The system messages for sections s: the prompt, then the memory index in its own block (each its own cache
    breakpoint, byte-identical across a call's iterations)."""
    claude_md_section = f"\n\n<project-instructions>\n{s['claude_md']}\n</project-instructions>" if s.get("claude_md") else ""
    fences_section = f"\n## Drawn fences\n{s['fences']}\n" if s.get("fences") else ""
    status_section = f"\n## Finishing this run\n{s['status']}\n" if s.get("status") else ""
    # "status" is headless's section: such a run has no terminal, and nobody to allow a harness reload.
    if s.get("cron"):
        environment = f"- {s['cron']}"
    else:
        environment = ("- You are running LOCALLY on the user's machine (on the metal), NOT a remote server\n"
                       "- You have direct access to the local filesystem, Desktop, Documents, etc.")
    if s.get("status"):
        source = ""
        extras = ("web research or a browser" if s.get("cron") else
                  "web research,\nbrowser, computer_use, message_session_ (message other live micro-cc sessions)") + ", etc."
    else:
        source = f"\n- Your own source code lives at: {PACKAGE_DIR} (not project_dir) — plain, editable .py. You can change the harness itself: edit it, then once the user allows it call reload_harness_ (load it with search_tools) to restart into your change, otherwise it never takes effect; the conversation persists across the restart. Before changing the harness, read the customizing-micro-cc skill: it says which changes belong in ~/.micro-cc (they survive updates) and which edit core (overwritten by the next /update)."
        extras = """web research,
browser, computer_use, message_session_ (message other live micro-cc sessions), chart_ / canvas_ / scene_ (a chart, an SVG
picture or a live animation in the terminal), schedule_ (wake yourself at a time, or when a poll finds new items), etc."""
    system_prompt_msg = {
        "role": "system",
        "content": f"""You are microcc - a CLI agent developed by George Salapa. You have full system access and thus using code you can achieve any task.

## Environment
{environment}
- Project directory: {project_dir}{source}
- Date: {s.get("date", "")}

## Discoverable Tools
More tools and MCPs than the core set can be loaded: search_tools(action="discover") lists them, search_tools(action="add",
names="a, b") returns their schemas, and use_tool_(name=..., args=...) calls them. Load one when you need {extras}
{s.get("orchestration", "")}
{fences_section}
{status_section}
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
