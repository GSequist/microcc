import asyncio
import datetime
import os
import time
from functools import partial

from dotenv import load_dotenv

from micro_cc.execute_tool import execute_tool_call
from micro_cc.models import model_call
from micro_cc.models.client import thinking_origin
from micro_cc.utils import system_prompt_
from micro_cc.models.catalog import DEFAULT_MODEL, DEFAULT_TRIM_BUDGET
from micro_cc.utils import settings_store_
from micro_cc.utils.tool_limits import cap_for, DEFAULT_TOOL_RESULT_CAP, MAX_TOOL_RESULTS_PER_MESSAGE
from micro_cc.utils.tool_result_storage import persist_and_preview
from micro_cc.models.schema import function_to_schema
from micro_cc.skills.skill_loader import get_skill_summary
from micro_cc.tools.bash_tool import bash_
from micro_cc.tools.monitor_ import monitor_
from micro_cc.tools.file_tools_ import read_, write_, edit_, glob_, grep_
from micro_cc.tools.search_tool_ import search_tools, list_mcps
from micro_cc.tools.use_tool_ import use_tool_, check_wrapper_shape, inner_block
from micro_cc.utils.msg_normalize_ import DISPATCHER, interrupted_text, resolve_call, window_base
from micro_cc.tools.todo_tools_ import todo_tool_
from micro_cc.tools.memory_tool_ import memory_
from micro_cc.tools.search_history_tool_ import search_history_
from micro_cc.utils import memory_store_
from micro_cc.tools.skill_tools_ import read_skill, list_skills
from micro_cc.tools.ask_user_tool import ask_user_question_tool_, validate_ask_questions
from micro_cc.tools.search_tool_ import (
    get_tool_func,
    get_effective_mcp_catalog,
    find_tool_schema,
    parse_names,
    schema_text,
    MCP_RESOLVED,
    TOOL_CATALOG,
)
from micro_cc.tools.mcp_client_ import resolve_mcp_tools, call_mcp_tool
from micro_cc.tools.memory_review_ import review_memory
from micro_cc.utils.msg_store_ import load_summary, load_checkpoint, compact_checkpoint, store_msgs, inflight_path
from micro_cc.utils.tokenization_simple import token_cutter, token_stats, save_token_stats, detect_cache_miss, record_prompt_segments
from micro_cc.utils.claude_md_loader import load_claude_md_file
from micro_cc.models.providers import active_provider
from micro_cc.utils.tool_safety_ import READ_ONLY_TOOLS, read_only_by_input
from micro_cc.utils.gate_check_ import needs_approval
import json


load_dotenv(os.path.expanduser("~/.micro-cc/.env"))
load_dotenv()

_LISTENING_PAUSE_CLEAR_TIMEOUT=600
GATEABLE_TOOLS = [
    "bash_", "write_", "edit_", "read_", "glob_", "grep_",
    "computer", "browser",
]
# Denial is a normal tool_result, so the turn continues and Claude can adapt.
DENIED_MSG = (
    "The user declined this action, so it was NOT run (no files changed, no command executed). "
    "Don't retry it as-is. In plain, non-technical language, say what you were trying to do and "
    "ask how they'd like to proceed, or offer a safer alternative."
)
LISTENING_PAUSE_MSG = "Not run: the user sent a message before this ran. Read it first, then redo this call if it's still needed."
DENIED_SKIP_MSG = "Not run: the user declined an earlier action in this same step."
ASK_USER = "ask_user_question_tool_"

def _result_text(result, name: str) -> str:
    """Plain text of a tool result (an image keeps its caption), capped for name; uncapped tools at the default cap."""
    if isinstance(result, dict):
        text = str(result.get("text") or "[image]") if result.get("type") == "image" else str(result.get("output", ""))
    else:
        text = str(result or "")
    return text[:int(min(cap_for(name), DEFAULT_TOOL_RESULT_CAP))]  # cap_for is inf for uncapped tools like read_


def _unanswered_results(calls: list) -> list:
    """tool_result blocks for a turn cut short: real results where a call finished, error text for the rest."""
    out = []
    for c in calls:
        if c["error"]:
            out.append({"type": "tool_result", "tool_use_id": c["id"], "content": c["error"], "is_error": True})
        elif c["done"]:
            out.append({"type": "tool_result", "tool_use_id": c["id"], "content": _result_text(c["result"], c["name"])})
        else:
            out.append({"type": "tool_result", "tool_use_id": c["id"], "content": interrupted_text(c["tb"], c["started"]),
                        "is_error": True})
    return out


_CONCURRENCY_SAFE_TOOLS = set(READ_ONLY_TOOLS)  # Write tools serialize; reads parallel


def _is_concurrency_safe(name: str, tool_input: dict) -> bool:
    return name in _CONCURRENCY_SAFE_TOOLS or read_only_by_input(name, tool_input)


_EMPTY_NUDGE = (  # Injected when a turn ends with no text and no tool call
    "<system-reminder>\nYour last turn {why} and produced no text and no tool "
    "call, so it was discarded. Do not re-plan from scratch in thinking. Emit the "
    "next concrete tool call now, or, if the task is done, give your final answer.\n"
    "</system-reminder>"
)
REPROMPT_LIMIT = 3  # Consecutive empty turns re-prompted before the turn fails
TRUNCATED_CALL_MSG = (  # Output cap hit mid-call: args may parse yet be silently incomplete
    "Error: not run. Your output hit the token limit while writing this call, so its arguments "
    "may be cut off. Re-issue it; split a large write_ into smaller write_/edit_ calls."
)


async def _compact_then_review(project_dir: str, msgs: list, as_of_index: int, model: str) -> None:
    """Fold the backlog into the checkpoint; a real fold then lets the model review long-term memory."""
    new_summary = await compact_checkpoint(project_dir, msgs, as_of_index, model)
    if new_summary:
        await review_memory(new_summary, model, project_dir)


def _partition_tool_batches(calls: list) -> list:
    """Consecutive read-only calls form one parallel batch; a mutating or MCP call is a batch of its own."""
    batches = []  # [(safe, [call, ...]), ...]
    for c in calls:
        safe = not c["mcp"] and _is_concurrency_safe(c["name"], c["args"])
        if safe and batches and batches[-1][0]:
            batches[-1][1].append(c)
        else:
            batches.append((safe, [c]))
    return [batch for _, batch in batches]

def _loaded_names(msgs) -> set:
    """Extract loaded tool/MCP names from search_tools add calls."""
    loaded = set()
    for msg in msgs:
        content = msg.get("content")
        if msg.get("role") != "assistant" or not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name, args = resolve_call(block)
                if name == "search_tools" and args.get("action") == "add":
                    loaded.update(parse_names(args.get("names")))
    return loaded


def _arg_error(schema: dict, args: dict) -> str | None:
    """Validate args against schema; return error message or None."""
    from jsonschema import validators  # lazy: ~25ms at startup, only needed on a tool call
    from jsonschema.exceptions import best_match

    input_schema = schema.get("input_schema") or {}
    try:
        cls = validators.validator_for(input_schema)
        cls.check_schema(input_schema)
    except Exception:
        return None
    err = best_match(cls(input_schema).iter_errors(args))
    if err is None:
        return None
    where = "/".join(str(p) for p in err.absolute_path)
    return err.message + (f" (at {where})" if where else "")


async def claude_loop(
    query,
    msgs,
    *,
    project_dir,
    model=DEFAULT_MODEL,
    max_tokens=DEFAULT_TRIM_BUDGET,
    dangerous_tools=None,
    surface="headless",
    encoded_image=None,
    paused=None,
):
    """Execute agent loop: call model, execute tools, append results to msgs."""

    # None = read settings live, so "Yes, always" or /dangerous mid-turn applies at once; a set pins it (headless, tests).
    def gated():
        return settings_store_.gated_tools() if dangerous_tools is None else dangerous_tools

    provider = active_provider()  # pinned for the whole turn

    skills_summary = get_skill_summary(project_dir)
    claude_md_content = load_claude_md_file(project_dir)
    mcp_catalog = get_effective_mcp_catalog(project_dir)
    package_dir = os.path.dirname(os.path.abspath(__file__))

    # The running tool batch on disk: what started and what finished survives a kill -9 (load_msgs reads it back).
    sidecar = inflight_path(project_dir)
    default_tools = [
        bash_,
        read_, write_, edit_, glob_, grep_,
        search_tools,
        use_tool_,
        todo_tool_,
        memory_,
        search_history_,
        read_skill, list_skills, list_mcps,
        ask_user_question_tool_,
        monitor_,
    ]
    tool_schemas = []
    for tool in default_tools:
        tool_schemas.append(function_to_schema(tool))

    tools = {}
    for tool in default_tools:
        if isinstance(tool, partial):
            tools[tool.func.__name__] = tool
        else:
            tools[tool.__name__] = tool

    core_schemas = {schema["name"]: schema for schema in tool_schemas}
    mcp_routing = {}
    resolved_mcp_names = set()

    def _register_mcp(server_name, routing):
        mcp_routing.update(routing)
        resolved_mcp_names.add(server_name)

    yield {"type": "status", "message": "", "msgs": msgs}

    orchestration_line = (
        "- Multi-subagent orchestration: read_skill('graph-orchestration') to "
        "orchestrate headless subagents any time you judge a task benefits "
        "from parallel or sequenced work."
    ) if surface == "tui" else ""

    def _build_memory_manifest() -> str | None:
        """Index memory keys across global and project scopes."""
        parts = []
        global_items = memory_store_.list_memories()
        if global_items:
            parts.append(
                "Global (all projects):\n"
                + "\n".join(f"- {it['key']} — {it['description']}" for it in global_items)
            )
        project_items = memory_store_.list_memories(project_dir=project_dir)
        if project_items:
            parts.append(
                "Project (this project_dir only):\n"
                + "\n".join(f"- {it['key']} — {it['description']}" for it in project_items)
            )
        return "\n\n".join(parts) if parts else None

    # Volatile parts of the system prompt; the head is rendered from the conversation's first set (system_prompt_).
    sections = {name: text for name, text in {
        "date": datetime.datetime.now().strftime("%B %d, %Y"),
        "orchestration": orchestration_line,
        "skills": skills_summary,
        "claude_md": claude_md_content,
        "memory": _build_memory_manifest(),
    }.items() if text}

    def _system_msgs(s: dict) -> list:
        claude_md_section = f"\n\n<project-instructions>\n{s['claude_md']}\n</project-instructions>" if s.get("claude_md") else ""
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
micro-cc sessions), etc.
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
            # cache breakpoint: tools + this prompt, byte-identical across iterations of this call
            "cache_control": {"type": "ephemeral"},
        }
        if not s.get("memory"):
            return [system_prompt_msg]
        # Own system block with its own cache breakpoint.
        memory_manifest_msg = {
            "role": "system",
            "content": f"## Long-term Memory\nKey+description index for both scopes — call memory_(action=\"get\", key=..., scope=...) to expand an entry.\n\n{s['memory']}",
            "cache_control": {"type": "ephemeral"},
        }
        return [system_prompt_msg, memory_manifest_msg]

    images = [encoded_image] if isinstance(encoded_image, str) else (encoded_image or [])
    if query is None:
        # Resume: the transcript already ends on the user turn the model owes an answer to.
        system_prompt_.sync(msgs, sections, msgs[-1])
    elif images:
        note = "image" if len(images) == 1 else f"{len(images)} images"
        content = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": img},
            }
            for img in images
        ] + [
            {"type": "text", "text": f"\n[{note.capitalize()} attached above — you can see {'it' if len(images) == 1 else 'them'} directly, no need to read_ {'it' if len(images) == 1 else 'them'} again]\n\n{query}\n"},
        ]
    else:
        content = f"""
{query}\n
        """
    if query is not None:
        query_msg = {"role": "user", "content": content}
        system_prompt_.sync(msgs, sections, query_msg)  # a changed section becomes a hidden patch before the query
        msgs.append(query_msg)
    # The query is durable before any model call: a crash mid-call leaves it for /resume.
    store_msgs(project_dir, msgs)
    # A sidecar left by a crash was folded into msgs by load_msgs's repair and is now stored: it is spent.
    sidecar.unlink(missing_ok=True)
    _last_shown_manifest = sections.get("memory")
    reprompts = 0  # consecutive empty turns

    while True:
        base = window_base(msgs)  # msgs is the transcript from absolute row `base` on (see load_msgs)
        checkpoint = load_checkpoint(project_dir)
        if checkpoint and not base <= checkpoint["as_of_index"] <= base + len(msgs):  # /rewind case
            checkpoint = None

        asyncio.create_task(_compact_then_review(project_dir, msgs, base + len(msgs), model))  # fire-and-forget

        status_sections = []  # Volatile status in ONE _ephemeral user message

        from micro_cc.tools.file_tools_ import format_external_changes
        file_changes = format_external_changes()
        if file_changes:
            status_sections.append(f"<file-changes>\n{file_changes}\n</file-changes>")

        from micro_cc.tools.bash_tool import format_background_status
        proc_info = format_background_status()
        if proc_info:
            status_sections.append(f"<process-status>\n{proc_info}\n</process-status>")

        if not checkpoint:  # Old-format summary only
            conversation_summary = load_summary(project_dir)
            if conversation_summary:
                status_sections.append(f"<conversation-summary>\n{conversation_summary}\n</conversation-summary>")

        from micro_cc.utils import self_reload_
        self_reload_.refresh_changes()  # don't wait for the TUI poll: an edit made a moment ago must show now
        reload_files = self_reload_.changed_files()
        if reload_files and not self_reload_.reload_requested():
            shown = ", ".join(os.path.basename(f) for f in reload_files[:8]) + (" …" if len(reload_files) > 8 else "")
            status_sections.append(
                "<reload-pending>\nHarness source or mods changed on disk (" + shown + ") but the running process still "
                "has the old code. Once the user allows it (ask if unsure), call reload_harness_ (search_tools add) "
                "to restart into the change; the conversation is kept.\n</reload-pending>"
            )

        current_manifest = _build_memory_manifest()  # Mid-turn edits surfaced as delta
        if current_manifest is not None and current_manifest != _last_shown_manifest:
            status_sections.append(
                "<memory-manifest-update>\nMemory changed since this turn started "
                f"(still call memory_(action=\"get\", ...) to expand an entry):\n\n{current_manifest}\n</memory-manifest-update>"
            )
            _last_shown_manifest = current_manifest

        status_msgs = []
        if status_sections:
            status_msgs.append({
                "role": "user",
                "content": "<system-reminder>\n" + "\n\n".join(status_sections) + "\n</system-reminder>",
                "_ephemeral": True,
            })

        if checkpoint:
            trimmed_rest = token_cutter(
                msgs, max_tokens,
                start_index=checkpoint["as_of_index"] - base,
                checkpoint_summary=checkpoint["content"],
                folded_tokens=checkpoint["folded_tokens"],
            )
        else:
            trimmed_rest = token_cutter(msgs, max_tokens)
        system_msgs = _system_msgs(system_prompt_.head(msgs, trimmed_rest))
        trimmed_loop_msgs = system_msgs + trimmed_rest + status_msgs  # Cache: system, memory, transcript, ephemeral

        record_prompt_segments(
            tool_schemas,
            system_msgs,
        )

        pending = None
        try:
            stream = await model_call(
                input=trimmed_loop_msgs,
                model=model,
                provider=provider,
                tools=tool_schemas,
                thinking=True,
                reasoning_effort=settings_store_.get_setting("reasoning_effort"),
                stream=True,
            )

            if stream is None:
                yield {"type": "error", "message": "model call failed after retries"}
                break

            response = None
            api_usage = {}
            async for event in stream:
                if event["type"] == "stream_reset":  # Re-sent mid-turn: nothing streamed so far counts
                    response, api_usage = None, {}
                    yield {"type": "turn_reset", "message": f"stream dropped ({event['error']}) — partial turn discarded, re-sending"}
                elif event["type"] == "text_delta":
                    yield {"type": "text_delta", "content": event["text"]}
                elif event["type"] == "thinking_delta":
                    yield {"type": "thinking_delta", "content": event["thinking"]}
                elif event["type"] == "tool_use_start":  # args still streaming; lets the UI name the call early
                    yield {"type": "tool_use_start", "name": event["name"]}
                elif event["type"] == "response":
                    response = event["response"]
                    api_usage = event.get("usage", {})

            cache_miss = None  # Detect before token_stats overwritten
            if api_usage.get("input"):
                cache_miss = detect_cache_miss(api_usage, model)
                token_stats["input"] = api_usage["input"]
                token_stats["total_input"] += api_usage["input"]
            if api_usage.get("output"):
                token_stats["output"] += api_usage["output"]
            if api_usage:
                save_token_stats(project_dir)
            if cache_miss:
                yield {"type": "cache_invalidate", **cache_miss}

            if response is None:
                yield {"type": "error", "message": "model call failed after retries"}
                break

            thinking_block = next(
                (block for block in response.content if block.type == "thinking"), None
            )
            text_block = next(
                (block for block in response.content if block.type == "text"), None
            )
            tool_use_blocks = [
                block for block in response.content if block.type == "tool_use"
            ]
            stored_thinking = {
                "type": "thinking",
                "thinking": thinking_block.thinking,
                "signature": thinking_block.signature,
                # OpenAI Responses can't replay reasoning without the block id.
                "id": thinking_block.id,
                "origin": thinking_origin(model, provider, system_msgs),
            } if thinking_block else None

            if tool_use_blocks:
                # One record per call, in the order the model emitted them: every verdict on a call lives on it.
                calls = []
                for tb in tool_use_blocks:
                    name, args = resolve_call(tb)  # use_tool_'s inner call; the transcript keeps the literal block
                    calls.append({
                        "tb": tb,           # the ContentBlock as the model sent it
                        "id": tb.id,
                        "name": name,
                        "args": args,
                        "mcp": False,       # routed to an MCP server
                        "error": None,      # is_error text: answered without running (bad args, unknown tool, ...)
                        "run": True,        # False: answered without executing (denied, ask_user)
                        "started": False,   # execution began
                        "done": False,      # result is final
                        "result": None,     # tool output (str, or a dict for images), a denial, or the user's answer
                    })

                content_blocks = []
                if stored_thinking:
                    content_blocks.append(stored_thinking)
                if text_block:
                    content_blocks.append({"type": "text", "text": text_block.text})
                for tb in tool_use_blocks:
                    content_blocks.append(
                        {"type": "tool_use", "id": tb.id, "name": tb.name, "input": tb.input}
                    )
                # Write-ahead: the call is on disk before any tool runs; the finally below always answers it.
                msgs.append({"role": "assistant", "content": content_blocks})
                store_msgs(project_dir, msgs)
                pending = calls
                visible_loaded = _loaded_names(trimmed_loop_msgs)

                ## listening pause
                if paused is not None and paused() == "typing":
                    yield {"type": "listening", "on": True}    # UI lights the borders only while the loop really waits
                    t0 = time.monotonic()
                    while paused() == "typing" and time.monotonic() - t0 < _LISTENING_PAUSE_CLEAR_TIMEOUT:
                        await asyncio.sleep(0.2)
                    yield {"type": "listening", "on": False}

                # Verdicts before anything runs: each failed check answers its call with an error.
                truncated = response.stop_reason == "max_tokens"
                for c in calls:
                    tb, inner, inner_args = c["tb"], c["name"], c["args"]
                    if tb.parse_error:
                        c["error"] = (f"Error: arguments for tool '{tb.name}' were not valid JSON "
                                      f"({tb.parse_error}). Retry the call with valid JSON input.")
                        continue
                    if truncated:
                        c["error"] = TRUNCATED_CALL_MSG
                        continue
                    reason = check_wrapper_shape(tb)
                    if reason:
                        c["error"] = f"Error: {reason}"
                        continue

                    # Register on demand: a fresh process starts with empty mcp_routing.
                    if inner not in tools and inner not in mcp_routing:
                        if inner in TOOL_CATALOG:
                            tools[inner] = get_tool_func(inner)
                        else:
                            for server in visible_loaded:
                                if server in mcp_catalog and server not in resolved_mcp_names:
                                    mcp_tools, routing, failures = await resolve_mcp_tools([mcp_catalog[server]], project_dir)
                                    for failure in failures:
                                        yield {"type": "error", "message": failure}
                                    if not failures:
                                        MCP_RESOLVED[server] = {"tools": mcp_tools, "routing": routing}
                                        _register_mcp(server, routing)
                                if inner in mcp_routing:
                                    break

                    if tb.name == DISPATCHER:  # a direct call has no schema contract to enforce
                        schema = core_schemas.get(inner) or find_tool_schema(inner)
                        invalid = _arg_error(schema, inner_args) if schema is not None else None
                        if invalid:
                            c["error"] = f"Error: invalid args for '{inner}': {invalid}. Schema:\n{schema_text(schema)}"
                            continue
                    if inner not in tools and inner not in mcp_routing:
                        c["error"] = (f"Error: tool '{inner}' does not exist. Use search_tools "
                                      "to discover available tools, add it, then call it via use_tool_.")
                        continue
                    c["mcp"] = inner in mcp_routing
                    if inner == ASK_USER:  # malformed questions would crash the UI
                        reason = validate_ask_questions(inner_args.get("questions"))
                        if reason:
                            c["error"] = f"Error: invalid input — {reason}"

                # Questions and approvals, in order; the UI fills `answered` / `approval` before resuming us.
                denied = False
                for c in calls:
                    if c["error"] or c["name"] not in tools:
                        continue

                    yield {"type": "tool_call", "name": c["name"], "input": c["args"], "id": c["id"]}

                    ## gate also if listening
                    if paused is not None and paused() == "sent":
                        c["result"], c["run"], c["done"] = LISTENING_PAUSE_MSG, False, True
                        continue  # a held call skips the question and approval gates below

                    ## gates
                    if c["name"] == ASK_USER:
                        answered = {"answered": None}
                        yield {"type": "question_asked", "id": c["id"], "name": c["name"], "input": c["args"], "answered": answered}
                        if not answered["answered"]:
                            yield {"type": "cancelled"}
                            return
                        c["result"], c["run"], c["done"] = answered["answered"], False, True

                    if c["name"] in gated():
                        # One deny skips the batch's remaining gated calls: the user is redirecting.
                        if denied:
                            c["result"], c["run"], c["done"] = DENIED_SKIP_MSG, False, True
                            continue
                        # Auto-gate (live settings only): rules + the session's model may wave it through.
                        if dangerous_tools is None and settings_store_.get_setting("auto_gate") and not await needs_approval(
                            c["name"], c["args"], project_dir, msgs, model, provider
                        ):
                            continue
                        approval = {"approved": None}
                        yield {"type": "approval_request", "id": c["id"], "name": c["name"], "input": c["args"], "approval": approval}
                        if not approval["approved"]:  # True or "always" runs; the UI persists "always"
                            c["result"], c["run"], c["done"], denied = DENIED_MSG, False, True, True


                def _note(rec):
                    try:
                        with open(sidecar, "a") as f:
                            f.write(json.dumps(rec) + "\n")
                    except OSError:
                        pass  # disk full: the sidecar is a crash record, the tool still runs and its result is stored

                async def _run_and_record(c):
                    c["started"] = True
                    _note({"id": c["id"], "started": True})
                    try:
                        if c["mcp"]:
                            route = mcp_routing[c["name"]]
                            c["result"] = await call_mcp_tool(
                                route["url"], route.get("tool", c["name"]), c["args"],
                                headers=route.get("headers"), entry=route.get("entry"), project_dir=project_dir,
                            )
                        else:
                            c["result"] = await execute_tool_call(inner_block(c["tb"]), tools, project_dir, model)
                    except Exception as e:
                        c["result"] = f"Tool error ({c['name']}): {type(e).__name__}: {e}"
                    c["done"] = True
                    _note({"id": c["id"], "result": _result_text(c["result"], c["name"])})  # text only, capped

                # Reads in a row run in parallel; a mutating tool runs alone.
                for batch in _partition_tool_batches([c for c in calls if not c["error"] and c["run"]]):
                    await asyncio.gather(*(_run_and_record(c) for c in batch))

                # One tool_result block per call, in call order.
                tool_result_blocks = []
                persisted = set()  # ids whose content already moved to a side file
                for c in calls:
                    if c["error"]:
                        tool_result_blocks.append({"type": "tool_result", "tool_use_id": c["id"], "content": c["error"], "is_error": True})
                        continue
                    result, inner_name, inner_args = c["result"], c["name"], c["args"]

                    if inner_name == "search_tools" and inner_args.get("action") == "add":
                        for t_name in parse_names(inner_args.get("names")):
                            if t_name in TOOL_CATALOG:
                                tools.setdefault(t_name, get_tool_func(t_name))
                            elif t_name in MCP_RESOLVED and t_name not in resolved_mcp_names:
                                _register_mcp(t_name, MCP_RESOLVED[t_name]["routing"])

                    # Keyed on result shape, not tool name: images go in as real tool_result image blocks.
                    is_image_result = isinstance(result, dict) and result.get("type") == "image"
                    is_display_image_result = isinstance(result, dict) and result.get("display_image") is not None

                    if is_image_result:
                        yield_output = str(result.get("text") or "[image attached]")[:500]
                        yield_image_data = result["data"]
                    elif is_display_image_result:
                        yield_output, yield_image_data = str(result.get("output", ""))[:500], result["display_image"]
                    else:
                        yield_output, yield_image_data = str(result)[:500], None

                    yield {
                        "type": "tool_result",
                        "name": inner_name,
                        "output": yield_output,  # Truncated for display
                        "image_data": yield_image_data,
                        "id": c["id"],
                    }

                    if is_image_result:
                        tool_result_blocks.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": c["id"],
                                "content": ([{"type": "text", "text": result["text"]}] if result.get("text") else []) + [
                                    {
                                        "type": "image",
                                        "source": {"type": "base64", "media_type": "image/jpeg", "data": result["data"]},
                                    }
                                ],
                            }
                        )
                        continue

                    # display_image is UI-only: the API gets the 'output' text, never the base64.
                    if is_display_image_result:
                        content = str(result.get("output", ""))
                    elif isinstance(result, dict):
                        content = str(result)
                    else:
                        content = result or ""

                    cap = cap_for(inner_name)
                    if len(content) > cap:
                        content = persist_and_preview(content, c["id"], project_dir, cap)
                        persisted.add(c["id"])
                    tool_result_blocks.append({"type": "tool_result", "tool_use_id": c["id"], "content": content})

                # Per-turn cap: persist the largest text results first until under budget.
                total_chars = sum(len(b["content"]) for b in tool_result_blocks)
                if total_chars > MAX_TOOL_RESULTS_PER_MESSAGE:
                    pairs = sorted(zip(tool_result_blocks, calls), key=lambda bc: len(bc[0]["content"]), reverse=True)
                    for block, c in pairs:
                        if total_chars <= MAX_TOOL_RESULTS_PER_MESSAGE:
                            break
                        if c["error"] or c["id"] in persisted or not isinstance(block["content"], str):
                            continue
                        old_len = len(block["content"])
                        block["content"] = persist_and_preview(block["content"], c["id"], project_dir, cap_for(c["name"]))
                        persisted.add(c["id"])
                        total_chars += len(block["content"]) - old_len

                msgs.append({"role": "user", "content": tool_result_blocks})
                pending = None
                # Results are durable before the next model call, not after it.
                store_msgs(project_dir, msgs)

                ## listening pause
                if paused is not None and paused() == "typing":
                    yield {"type": "listening", "on": True}    # UI lights the borders only while the loop really waits
                    t0 = time.monotonic()
                    while paused() == "typing" and time.monotonic() - t0 < _LISTENING_PAUSE_CLEAR_TIMEOUT:
                        await asyncio.sleep(0.2)
                    yield {"type": "listening", "on": False}

                reprompts = 0
                # The one safe point to splice plain user messages between tool rounds.
                yield {"type": "turn_boundary"}

            if not tool_use_blocks and text_block:
                final = {"role": "assistant", "content": text_block.text}
                if stored_thinking:
                    # Text stays a string (finished-turn shape every reader expects); thinking rides beside it.
                    final["_thinking"] = [stored_thinking]
                msgs.append(final)
                store_msgs(project_dir, msgs)  # the loop owns durability; callers' later stores are no-ops
                yield {"type": "final_text"}
                break

            if not tool_use_blocks and not text_block:
                # 'refusal' is a normal response with zero content blocks: report it.
                if response.stop_reason == "refusal":
                    category = getattr(response.stop_details, "category", None)
                    yield {
                        "type": "error",
                        "message": "Claude declined to continue with this request"
                        + (f" (flagged: {category})." if category else "."),
                    }
                    break
                # Empty turn (e.g. all reasoning, cut at max_tokens): drop it and re-prompt.
                reprompts += 1
                capped = response.stop_reason == "max_tokens"
                if reprompts > REPROMPT_LIMIT:
                    yield {"type": "error", "message": f"model returned {reprompts} empty turns in a row"
                           + (" (output cap hit while thinking)" if capped else "")}
                    break
                why = "hit the output-token cap while still thinking" if capped else "ended"
                msgs.append({"role": "user", "content": _EMPTY_NUDGE.format(why=why), "_ephemeral": True})
                yield {"type": "turn_reset", "message": f"empty turn{' (output cap hit while thinking)' if capped else ''} — model re-prompted"}
                continue

        except asyncio.CancelledError:
            break
        except Exception as e:
            yield {
                "type": "error",
                "message": f"{type(e).__name__}: {e}",
            }
            break
        finally:
            if pending:
                msgs.append({"role": "user", "content": _unanswered_results(pending)})
                store_msgs(project_dir, msgs)
            # After the store: until the results row is on disk the sidecar is the only record of the batch.
            sidecar.unlink(missing_ok=True)

    yield {"type": "done"}
