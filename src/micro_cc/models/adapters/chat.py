"""OpenAI Chat Completions output, including LiteLLM/Ollama/OpenRouter/generic reasoning.

The wire protocol is shared; only reasoning extraction varies by provider.
These functions consume streams in the caller's task without prefetch/retry.
"""

import json
import uuid
from typing import Literal

from micro_cc.models.types import ContentBlock, Response, ResponseStream, Usage

Reasoning = Literal["none", "litellm", "ollama", "openrouter", "read", "gemini", "mistral"]


_STOP = {"length": "max_tokens", "stop": "end_turn", "tool_calls": "tool_use"}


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
            if tb.get("type") == "redacted_thinking":
                blocks.append(ContentBlock(type="redacted_thinking", data=tb.get("data") or ""))
            else:
                blocks.append(ContentBlock(type="thinking", thinking=tb.get("thinking") or "",
                                           signature=tb.get("signature") or ""))
    else:
        text = _reasoning_text(msg, reasoning)
        if text:
            blocks.append(ContentBlock(type="thinking", thinking=text))

    if isinstance(msg.content, list):
        for chunk in msg.content:
            if chunk["type"] == "thinking":
                thinking_chunks = ""
                for tchunk in chunk["thinking"]:
                    thinking_chunks += tchunk["text"]
                blocks.append(ContentBlock(type="thinking", thinking=thinking_chunks or ""))
            if chunk["type"] == "text":
                blocks.append(ContentBlock(type="text", text=chunk["text"] or ""))

    elif isinstance(msg.content, str) and msg.content:  # "" comes with tool calls
        blocks.append(ContentBlock(type="text", text=msg.content))

    for tc in msg.tool_calls or []:
        parse_error = ""
        try:
            args = tc.function.arguments
            if not isinstance(args, dict):  # Mistral's schema also allows a JSON object
                args = json.loads(args)
        except (json.JSONDecodeError, TypeError) as e:
            args = {}
            parse_error = str(e)
        if not isinstance(args, dict):
            args, parse_error = {}, "the arguments were not a JSON object"
        # Gemini: thought signature on the first call of a step, under extra_content.google; must be replayed.
        google = ((getattr(tc, "model_extra", None) or {}).get("extra_content") or {}).get("google") or {}
        blocks.append(ContentBlock(
            type="tool_use", name=tc.function.name, input=args, parse_error=parse_error,
            id=tc.id or f"call_{uuid.uuid4().hex[:24]}",  # some servers omit ids; results pair on them
            provider_data={"google": google} if google.get("thought_signature") else {},
        ))
    finish = getattr(raw.choices[0], "finish_reason", None) or ""
    return Response(content=blocks, usage=_usage(raw), stop_reason=_STOP.get(finish, finish),
                    response_id=getattr(raw, "id", "") or "")


async def stream_response(raw_stream, *, reasoning: Reasoning = "none") -> ResponseStream:
    """Yield deltas as received, then one response with assembled tool calls."""
    text = ""
    thinking = ""
    signed = []  # LiteLLM: each complete signed thinking block, sent once after its deltas
    tool_calls = {}  # index -> {id, name, args}; insertion order is call order
    usage = {}
    finish = ""
    response_id = ""

    async for chunk in raw_stream:
        # include_usage may produce a choices=[] trailer on any chat backend.
        usage.update(_usage(chunk))
        response_id = getattr(chunk, "id", "") or response_id
        if not chunk.choices:
            continue
        finish = getattr(chunk.choices[0], "finish_reason", None) or finish
        delta = chunk.choices[0].delta
        if delta.content:
            if isinstance(delta.content, list):
                for dc in delta.content:
                    if dc["type"] == "thinking":
                        for t in dc["thinking"]:
                            thinking += t["text"]
                            yield {"type": "thinking_delta", "thinking": t["text"]}
                    if dc["type"] == "text":
                        text += dc["text"]
                        yield {"type": "text_delta", "text": dc["text"]}
            else:
                text += delta.content
                yield {"type": "text_delta", "text": delta.content}
        rc = _reasoning_text(delta, reasoning)
        if rc:
            thinking += rc
            yield {"type": "thinking_delta", "thinking": rc}
        if reasoning == "litellm":
            for tb in getattr(delta, "thinking_blocks", None) or []:
                if tb.get("signature"):
                    signed.append(ContentBlock(type="thinking", thinking=tb.get("thinking") or "",
                                               signature=tb.get("signature")))
                elif tb.get("type") == "redacted_thinking" and tb.get("data"):
                    signed.append(ContentBlock(type="redacted_thinking", data=tb.get("data")))
        for tc in delta.tool_calls or []:
            # OpenAI streams one call over many chunks, each with its index: that is the slot.
            key = tc.index
            if key is None:
                # Gemini sends each call whole and has no index: open the next free slot.
                key = len(tool_calls)
            if key not in tool_calls:
                tool_calls[key] = {"id": tc.id or f"call_{uuid.uuid4().hex[:24]}",  # some servers omit ids; results pair on them
                                   "name": tc.function.name if tc.function else "", "args": "", "google": {}}
                yield {"type": "tool_use_start", "id": tool_calls[key]["id"], "name": tool_calls[key]["name"]}
            google = ((getattr(tc, "model_extra", None) or {}).get("extra_content") or {}).get("google") or {}
            if google.get("thought_signature"):
                tool_calls[key]["google"] = google
            if tc.function and tc.function.arguments:
                piece = tc.function.arguments
                if isinstance(piece, dict):
                    piece = json.dumps(piece)
                tool_calls[key]["args"] += piece
                yield {"type": "tool_use_delta", "id": tool_calls[key]["id"], "delta": piece}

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
            if not isinstance(args, dict):
                args, parse_error = {}, "the arguments were not a JSON object"
        blocks.append(ContentBlock(
            type="tool_use", name=tc["name"], input=args, parse_error=parse_error,
            id=tc["id"],
            provider_data={"google": tc["google"]} if tc["google"] else {},
        ))
    for block in blocks:  # this wire doesn't mark where a block ends
        yield {"type": "block_end", "block": block}
    result = Response(content=blocks, usage=usage, stop_reason=_STOP.get(finish, finish), response_id=response_id)
    yield {"type": "response", "response": result, "usage": usage}
