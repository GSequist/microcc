"""OpenAI Chat Completions output, including LiteLLM/Ollama/OpenRouter/generic reasoning.

The wire protocol is shared; only reasoning extraction varies by provider.
These functions consume streams in the caller's task without prefetch/retry.
"""

import json
import uuid
from typing import Literal

from micro_cc.models.types import ContentBlock, Response, ResponseStream, Usage

Reasoning = Literal["none", "litellm", "ollama", "openrouter", "read"]


_STOP = {"length": "max_tokens", "stop": "end_turn", "tool_calls": "tool_use"}


def _field(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _reasoning_text(obj, reasoning: Reasoning) -> str:
    if reasoning == "litellm":
        return getattr(obj, "reasoning_content", None) or ""
    if reasoning == "read":
        # DeepSeek/xAI use reasoning_content; Groq-style providers use reasoning.
        return getattr(obj, "reasoning_content", None) or _reasoning_text(obj, "openrouter")
    if reasoning in ("ollama", "openrouter"):
        # Same plain "reasoning" string field on both.
        text = getattr(obj, "reasoning", None)
        if text:
            return text
        try:
            return obj.model_dump().get("reasoning") or ""
        except Exception:
            return ""
    return ""


def _usage(raw) -> Usage:
    u = getattr(raw, "usage", None)
    if not u:
        return {}
    usage = {"input": getattr(u, "prompt_tokens", 0), "output": getattr(u, "completion_tokens", 0)}
    # Only when the server reports caching (LiteLLM, OpenRouter): an absent field must not read as a miss.
    cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", None)
    if cached is not None:
        usage["cache_read"] = cached
        usage["cache_write"] = getattr(u, "cache_creation_input_tokens", 0) or 0  # LiteLLM's Anthropic field
    return usage


def response(raw, *, reasoning: Reasoning = "none") -> Response:
    """Normalize a completion, preserving LiteLLM's signed thinking block."""
    msg = raw.choices[0].message
    blocks = []
    thinking_blocks = getattr(msg, "thinking_blocks", None) if reasoning == "litellm" else None
    if thinking_blocks:
        # Every signed block, in order: replaying only some of them breaks the chain of the rest.
        for tb in thinking_blocks:
            if _field(tb, "type") == "redacted_thinking":
                blocks.append(ContentBlock(type="redacted_thinking", data=_field(tb, "data") or ""))
            else:
                blocks.append(ContentBlock(type="thinking", thinking=_field(tb, "thinking") or "",
                                           signature=_field(tb, "signature") or ""))
    else:
        text = _reasoning_text(msg, reasoning)
        if text:
            blocks.append(ContentBlock(type="thinking", thinking=text))

    if msg.content:
        blocks.append(ContentBlock(type="text", text=msg.content))
    for tc in msg.tool_calls or []:
        parse_error = ""
        try:
            args = json.loads(tc.function.arguments)
        except (json.JSONDecodeError, TypeError) as e:
            args = {}
            parse_error = str(e)
        blocks.append(ContentBlock(
            type="tool_use", name=tc.function.name, input=args, parse_error=parse_error,
            id=tc.id or f"call_{uuid.uuid4().hex[:24]}",  # some servers omit ids; results pair on them
        ))
    finish = getattr(raw.choices[0], "finish_reason", None) or ""
    return Response(content=blocks, usage=_usage(raw), stop_reason=_STOP.get(finish, finish))


async def stream_response(raw_stream, *, reasoning: Reasoning = "none") -> ResponseStream:
    """Yield deltas as received, then one response with assembled tool calls."""
    text = ""
    thinking = ""
    signed = []  # LiteLLM: each complete signed thinking block, sent once after its deltas
    tool_calls = {}  # index -> {id, name, args}; insertion order is call order
    usage = {}
    finish = ""

    async for chunk in raw_stream:
        # include_usage may produce a choices=[] trailer on any chat backend.
        usage.update(_usage(chunk))
        if not chunk.choices:
            continue
        finish = getattr(chunk.choices[0], "finish_reason", None) or finish
        delta = chunk.choices[0].delta
        if delta.content:
            text += delta.content
            yield {"type": "text_delta", "text": delta.content}
        rc = _reasoning_text(delta, reasoning)
        if rc:
            thinking += rc
            yield {"type": "thinking_delta", "thinking": rc}
        if reasoning == "litellm":
            for tb in getattr(delta, "thinking_blocks", None) or []:
                if _field(tb, "signature"):
                    signed.append(ContentBlock(type="thinking", thinking=_field(tb, "thinking") or "",
                                               signature=_field(tb, "signature")))
                elif _field(tb, "type") == "redacted_thinking" and _field(tb, "data"):
                    signed.append(ContentBlock(type="redacted_thinking", data=_field(tb, "data")))
        for tc in delta.tool_calls or []:
            if tc.index not in tool_calls:
                tool_calls[tc.index] = {
                    "id": tc.id or "",
                    "name": tc.function.name if tc.function else "",
                    "args": "",
                }
                yield {"type": "tool_use_start", "name": tool_calls[tc.index]["name"]}
            if tc.function and tc.function.arguments:
                tool_calls[tc.index]["args"] += tc.function.arguments

    blocks = []
    if signed:
        # Replay needs each signed block's exact text, which also repeats the streamed deltas.
        if len(signed) == 1 and signed[0].type == "thinking" and not signed[0].thinking:
            signed[0].thinking = thinking
        blocks += signed
    elif thinking:
        blocks.append(ContentBlock(type="thinking", thinking=thinking))
    if text:
        blocks.append(ContentBlock(type="text", text=text))
    for tc in tool_calls.values():
        # Malformed streamed arguments never execute as a partial call with
        # invented input — but parse failure is flagged on the block
        # (parse_error) rather than raised: raising here used to propagate
        # out of this whole generator and kill the entire turn (claude_loop_'s
        # outer except-and-break) over one bad tool call. claude_loop_ instead
        # hands the model an is_error tool_result and continues, same
        # treatment as a hallucinated tool name.
        parse_error = ""
        args = {}
        if tc["args"]:
            try:
                args = json.loads(tc["args"])
            except json.JSONDecodeError as e:
                parse_error = str(e)
        blocks.append(ContentBlock(
            type="tool_use", name=tc["name"], input=args, parse_error=parse_error,
            id=tc["id"] or f"call_{uuid.uuid4().hex[:24]}",  # some servers omit ids; results pair on them
        ))
    result = Response(content=blocks, usage=usage, stop_reason=_STOP.get(finish, finish))
    yield {"type": "response", "response": result, "usage": usage}
