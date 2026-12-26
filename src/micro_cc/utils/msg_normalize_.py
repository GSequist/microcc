import datetime
import re
import json
import os
import time

from micro_cc.utils.system_prompt_ import HEAD_KEY, PATCH_KEY
from micro_cc.utils.tool_safety_ import is_read_only

DISPATCHER = "use_tool_"  # the wrapper tool: use_tool_(name, args) calls a tool loaded with search_tools
WINDOW_KEY = "_row"  # in memory on msgs[0] only: its absolute row number (load_msgs starts at the checkpoint)
EPOCH_KEY = "_epoch"  # in memory on msgs[0]: the rewind count of the project when load_msgs read this list (never stored)
INJECTED_HEAD_KEY = "_head_injected"
# Stands in for a stored row that is not a valid message, so a list of rows keeps one entry per row number.
UNREADABLE_ROW = {"role": "user", "content": "[a stored history row here could not be read]"}  # in memory on msgs[0]: its system head came from the checkpoint, never stored
REPLY_THINKING_KEY = "_thinking"  # a final reply's thinking blocks; client.drop_foreign_thinking turns them back into content

# Row metadata kept through store/load (wires read only role and content): system prompt versioning, reply thinking,
# and _ephemeral (a harness nudge, not the user: no cache breakpoint on it, never the request the gate judges).
MODEL_ERROR_KEY = "_model_error"  # on headless's STATUS: FAILED row after a failed call; --resume drops it
_SYSTEM_KEYS = (HEAD_KEY, PATCH_KEY, REPLY_THINKING_KEY, MODEL_ERROR_KEY, "_ephemeral")


def log_dropped_message(source: str, project_dir: str, count: int) -> None:
    """Append a line to ~/.micro-cc/dropped_messages.log (print is a no-op in the TUI)."""
    try:
        log_path = os.path.expanduser("~/.micro-cc/dropped_messages.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{source}] dropped {count} malformed message(s) — {project_dir}\n")
    except OSError:
        pass


# What a stored image becomes: images never reach disk, so after a restart the model is told how to see it again.
IMAGE_NOTE = "[An image was here and is no longer in context; if it came from a file, read_ it again to see it.]"


def _strip_image_content(content):
    """Replace image blocks with a text placeholder, recursing into tool_result; images never reach disk."""
    if not isinstance(content, list):
        return content
    out = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
        elif block.get("type") == "image":
            out.append({"type": "text", "text": IMAGE_NOTE})
        elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            out.append({**block, "content": _strip_image_content(block["content"])})
        else:
            out.append(block)
    return out


def normalize_message(msg: dict) -> dict:
    """JSON-safe {role, ts, content}: keeps thinking blocks (thinking, signature, id), replaces images with a placeholder."""
    normalized = {
        "role": msg.get("role"),
        "ts": msg.get("ts") or datetime.datetime.now().isoformat(),  # a rewrite keeps the original time
    }

    content = msg.get("content")

    if isinstance(content, str):
        normalized["content"] = content

    elif isinstance(content, list):
        normalized["content"] = []
        for item in content:
            if hasattr(item, "type"):
                if item.type == "thinking":
                    normalized["content"].append({
                        "type": "thinking",
                        "thinking": item.thinking,
                        "signature": item.signature,
                        # id: the OpenAI Responses reasoning item id, needed to replay it; empty for Anthropic, which uses signature.
                        "id": item.id,
                    })
                elif item.type == "tool_use":
                    normalized["content"].append({
                        "type": "tool_use",
                        "id": item.id,
                        "name": item.name,
                        "input": item.input
                    })
                elif item.type == "text":
                    normalized["content"].append({
                        "type": "text",
                        "text": item.text
                    })
                elif item.type == "tool_result":
                    normalized["content"].append({
                        "type": "tool_result",
                        "tool_use_id": item.tool_use_id,
                        "content": _strip_image_content(item.content),
                    })
            elif isinstance(item, dict):
                if item.get("type") == "image":
                    normalized["content"].append({"type": "text", "text": IMAGE_NOTE})
                elif item.get("type") == "tool_result" and isinstance(item.get("content"), list):
                    normalized["content"].append({**item, "content": _strip_image_content(item["content"])})
                else:
                    normalized["content"].append(item)

        if len(normalized["content"]) == 1 and normalized["content"][0].get("type") == "text":
            normalized["content"] = normalized["content"][0]["text"]

    for key in _SYSTEM_KEYS:
        if key in msg and not (key == HEAD_KEY and msg.get(INJECTED_HEAD_KEY)):
            normalized[key] = msg[key]
    return storable(normalized)


_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def storable(value):
    """value with every NUL and unpaired surrogate replaced by U+FFFD: JSON carries both, Postgres jsonb refuses them
    (binary tool output, undecodable bytes), and the local file and the Postgres copy must hold the same rows."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value) if _UNSTORABLE.search(value) else value
    if isinstance(value, dict):
        return {k: storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [storable(v) for v in value]
    return value


_VALID_ROLES = {"user", "assistant"}


def window_base(msgs: list) -> int:
    """Absolute row number of msgs[0]: 0 for a whole transcript, the checkpoint's row for a loaded window."""
    return msgs[0].get(WINDOW_KEY, 0) if msgs else 0


_SEARCH_SNIPPET_RADIUS = 160  # chars of context kept on each side of a match


def flatten_content_for_search(content) -> str:
    """Text of a message's content (text, thinking, tool_use input, tool_result) without image bytes."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "thinking":
            parts.append(block.get("thinking", ""))
        elif btype == "tool_use":
            parts.append(f"{block.get('name', '')} {json.dumps(block.get('input', {}))}")
        elif btype == "tool_result":
            inner = block.get("content", "")
            parts.append(inner if isinstance(inner, str) else flatten_content_for_search(inner))
    return "\n".join(p for p in parts if p)


def snippet(text: str, query: str) -> str:
    """A window of text around the first case-insensitive hit of query."""
    low = text.lower()
    i = low.find(query.lower())
    if i == -1:
        return text[: _SEARCH_SNIPPET_RADIUS * 2]
    start = max(0, i - _SEARCH_SNIPPET_RADIUS)
    end = min(len(text), i + len(query) + _SEARCH_SNIPPET_RADIUS)
    return ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")



def interrupted_run(msgs: list) -> bool:
    """True when the transcript ends on a user turn the model never answered: a run died before its final reply."""
    last = msgs[-1] if msgs else None
    return isinstance(last, dict) and last.get("role") == "user" and PATCH_KEY not in last


def is_valid_message(msg) -> bool:
    """True if a stored row can reach the API: a dict, role user/assistant, non-empty str or list of typed dict blocks."""
    if not isinstance(msg, dict):
        return False
    if msg.get("role") not in _VALID_ROLES:
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return len(content) > 0
    if isinstance(content, list):
        return len(content) > 0 and all(isinstance(b, dict) and "type" in b for b in content)
    return False


def reconstruct_message(normalized: dict) -> dict:
    """Reconstruct API-compatible message from stored format; wires read only role and content."""
    msg = {
        "role": normalized["role"],
        "content": normalized.get("content", "")
    }
    for key in _SYSTEM_KEYS:
        if key in normalized:
            msg[key] = normalized[key]
    return msg


def resolve_call(block) -> tuple[str, dict]:
    """(name, args) of the tool a tool_use really calls: use_tool_'s inner call, else the block itself. Dict or object."""
    get = block.get if isinstance(block, dict) else lambda k: getattr(block, k, None)
    name, args = get("name"), get("input") or {}
    if name != DISPATCHER:
        return name, args
    inner = args.get("name") if isinstance(args, dict) else None
    inner_args = args.get("args") if isinstance(args, dict) else None
    if isinstance(inner, str) and inner and isinstance(inner_args, dict):
        return inner, inner_args
    return DISPATCHER, {}


REPAIR_RESULT_TEXT = (
    "Interrupted: no result recorded. The run ended (process killed, crashed, or the turn "
    "was interrupted) before this tool finished."
)
_OLD_REPAIR_PREFIX = "No result recorded — the run ended"  # the wording rows written before 0.2.138 carry

_READ_ONLY_NOTE = "It is read-only: call it again if you still need the result."
_MAY_HAVE_RUN_NOTE = (
    "It may have partly run. Check the current state (re-read the file or "
    "inbox it touched) before repeating it, and do not assume it succeeded or failed."
)
_ARGS_SHOWN = 120
ASKED_TEXT = "Asked. No answer yet; it arrives in a later message."  # result of a question the run stopped on


def interrupted_text(block, started: bool = True) -> str:
    """Result text for a call that has no result: what it was and how to treat it. started=False: it never ran.
    The one wording for every path: a cancelled turn, a killed headless run, a crash repaired at load."""
    name, args = resolve_call(block)
    if not started:
        return f"Not run: the turn ended before {name or 'this tool'} started."
    if not name:
        return REPAIR_RESULT_TEXT
    try:
        shown = json.dumps(args, ensure_ascii=False)
    except (TypeError, ValueError):
        shown = str(args)
    if len(shown) > _ARGS_SHOWN:
        shown = shown[:_ARGS_SHOWN] + "…"
    note = _READ_ONLY_NOTE if is_read_only(name, args if isinstance(args, dict) else {}) else _MAY_HAVE_RUN_NOTE
    return f"{REPAIR_RESULT_TEXT} Call: {name}({shown}). {note}"


def cut_short_calls(msgs: list) -> list:
    """Inner names of the calls the repair answered at the tail of msgs (a run cut short), else []."""
    if len(msgs) < 2:
        return []
    last, prev = msgs[-1], msgs[-2]
    last_content, prev_content = last.get("content"), prev.get("content")
    if last.get("role") != "user" or prev.get("role") != "assistant":
        return []
    if not isinstance(last_content, list) or not isinstance(prev_content, list):
        return []
    if not all(isinstance(b, dict) and b.get("type") == "tool_result" for b in last_content):
        return []
    cut = {
        b.get("tool_use_id") for b in last_content
        if isinstance(b.get("content"), str) and b["content"].startswith((REPAIR_RESULT_TEXT, _OLD_REPAIR_PREFIX))
    }
    return [
        resolve_call(b)[0] for b in prev_content
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") in cut
    ]


DROPPED_RESULT_TEXT = "[a duplicate or orphaned tool result was dropped here]"
DROPPED_CALL_TEXT = "[a duplicate tool call was dropped here]"


def repair_dangling_tool_use(msgs: list, inflight: dict | None = None, project_dir: str = "") -> list:
    """Pair every tool call with exactly one result, in the first user row after it. Load-time only; never adds a row
    mid-history or removes one (rows are numbered): a row emptied by dropping becomes a placeholder text.
    - a call id seen before (a duplicated row) is dropped
    - the first result per call found in the user rows after it is kept, moved to the first of them; every other
      tool_result (duplicate, or answering no call of the row before) is dropped
    - a call with no result gets one: at the tail a new user row, else merged into the next user row, else (followed
      by an assistant row) the call turns into text. inflight is the sidecar of the batch a crash cut off
      ({id: {started, result?}}): a call it shows finished gets its real result, started is "interrupted", missing never ran."""
    is_result = lambda b: isinstance(b, dict) and b.get("type") == "tool_result"
    repaired = []
    seen_calls = set()
    dropped = 0
    i = 0
    while i < len(msgs):
        msg = msgs[i]
        content = msg.get("content")
        if msg.get("role") == "user" and isinstance(content, list) and any(is_result(b) for b in content):
            # A user row not after a call row (the window's first row, or after a text reply): its results answer nothing.
            kept = [b for b in content if not is_result(b)]
            dropped += len(content) - len(kept) if i else 0  # row 0 of a window: its call is before the window
            repaired.append({**msg, "content": kept or DROPPED_RESULT_TEXT})
            i += 1
            continue
        if msg.get("role") != "assistant" or not isinstance(content, list):
            repaired.append(msg)
            i += 1
            continue

        uses = {}  # id → call, in order
        kept = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                if b.get("id") in seen_calls or b.get("id") in uses:
                    dropped += 1
                    continue
                uses[b.get("id")] = b
            kept.append(b)
        seen_calls.update(uses)
        repaired.append({**msg, "content": kept or DROPPED_CALL_TEXT} if len(kept) != len(content) else msg)

        # The user rows after this call row: take the first result per call, strip every result from them.
        found = {}
        run = []
        j = i + 1
        while j < len(msgs) and msgs[j].get("role") == "user":
            row, row_content = msgs[j], msgs[j].get("content")
            if isinstance(row_content, list) and any(is_result(b) for b in row_content):
                for b in row_content:
                    if is_result(b) and b.get("tool_use_id") in uses and b.get("tool_use_id") not in found:
                        found[b.get("tool_use_id")] = b
                    elif is_result(b):
                        dropped += 1
                row = {**row, "content": [b for b in row_content if not is_result(b)]}
            run.append(row)
            j += 1

        missing = [tid for tid in uses if tid not in found]
        # The sidecar belongs to this row only if it recorded one of its calls.
        batch = inflight if inflight and any(tid in inflight for tid in missing) else None
        results = []
        for tid in uses:
            rec = batch.get(tid) if batch else None
            if tid in found:
                results.append(found[tid])
            elif rec and "result" in rec:
                results.append({"type": "tool_result", "tool_use_id": tid, "content": rec["result"]})
            else:
                # Without a sidecar it is unknown whether the call started, so assume it may have.
                started = rec is not None or batch is None
                results.append({"type": "tool_result", "tool_use_id": tid,
                                "content": interrupted_text(uses[tid], started), "is_error": True})

        for k, row in enumerate(run):
            row_content = row.get("content")
            if k == 0 and results:
                rest = row_content if isinstance(row_content, list) else [{"type": "text", "text": row_content or ""}]
                row = {**row, "content": results + rest}
            elif isinstance(row_content, list) and not row_content:
                row = {**row, "content": DROPPED_RESULT_TEXT}
            repaired.append(row)
        if results and not run:
            if j == len(msgs):
                repaired.append({"role": "user", "ts": msg.get("ts") or datetime.datetime.now().isoformat(),
                                 "content": results})
            else:
                # Followed by another assistant row: no row may be inserted, so the calls become text saying what happened.
                said = {r["tool_use_id"]: r["content"] for r in results}
                repaired[-1] = {**repaired[-1], "content": [
                    {"type": "text", "text": said[b["id"]]} if isinstance(b, dict) and b.get("id") in said else b
                    for b in repaired[-1]["content"]
                ]}
        i = j
    if dropped:
        log_dropped_message("repair_tool_pairs", project_dir, dropped)
    return repaired
