"""Anthropic Messages output (direct API and Foundry)."""

import json

from micro_cc.models.types import ContentBlock, Response, ResponseStream


def response(raw) -> Response:
    """Normalize usage while retaining SDK content blocks and their extra fields.

    Content blocks already implement the application's attribute interface;
    keeping them also preserves signed/redacted thinking without a lossy copy.
    """
    usage = {}
    u = getattr(raw, "usage", None)
    if u:
        usage = {
            "input": (getattr(u, "input_tokens", 0)
                      + getattr(u, "cache_read_input_tokens", 0)
                      + getattr(u, "cache_creation_input_tokens", 0)),
            "output": getattr(u, "output_tokens", 0),
            "cache_read": getattr(u, "cache_read_input_tokens", 0),
            "cache_write": getattr(u, "cache_creation_input_tokens", 0),
        }
    miss = getattr(getattr(raw, "diagnostics", None), "cache_miss_reason", None)
    return Response(
        content=raw.content,
        usage=usage,
        stop_reason=getattr(raw, "stop_reason", "") or "",
        stop_details=getattr(raw, "stop_details", None),
        id=getattr(raw, "id", "") or "",
        response_id=getattr(raw, "id", "") or "",
        cache_miss_reason=getattr(miss, "type", "") or "",
    )


def _finish(b: dict) -> ContentBlock | None:
    """The stored form of one streamed block; None for blocks that are empty or not replayed."""
    if b["type"] == "tool_use":
        # Unparseable streamed JSON is flagged, never raised: the loop answers it with an is_error result.
        args, parse_error = {}, b.get("cut", "")
        if b["input_json"].strip():
            try:
                args = json.loads(b["input_json"])
            except json.JSONDecodeError as e:
                parse_error = str(e)
            if not isinstance(args, dict):
                args, parse_error = {}, "the arguments were not a JSON object"
        return ContentBlock(type="tool_use", name=b["name"], input=args, id=b["id"], parse_error=parse_error)
    if b["type"] == "thinking" and (b["thinking"] or b["signature"]):
        return ContentBlock(type="thinking", thinking=b["thinking"], signature=b["signature"])
    if b["type"] == "redacted_thinking":
        return ContentBlock(type="redacted_thinking", data=b["data"])
    if b["type"] == "text" and b["text"]:
        return ContentBlock(type="text", text=b["text"])
    return None


async def stream_response(raw_stream, unstealth=None) -> ResponseStream:
    """Iterate Anthropic SDK stream, yield standardized deltas + final Response.

    Blocks come back in stream order, every thinking/redacted_thinking block kept whole with its own
    signature (empty text included): replay must match what the model produced, or later blocks 400.
    unstealth: optional str->str for OAuth tool-name mapping."""
    cur = None  # the open content block
    content = []  # finished blocks, in stream order
    finished = False
    usage = {}
    stop_reason = ""
    stop_details = None
    message_id, miss_reason = "", ""

    async for event in raw_stream:
        if event.type == "message_start":
            message_id = getattr(event.message, "id", "") or ""
            # thinking blocks the API dropped (drop_block)
            dropped = getattr(event.message, "input_transformations", None) or (getattr(event.message, "model_extra", None) or {}).get("input_transformations")
            if dropped:
                print(f"\n[thinking] msg={message_id} dropped={len(dropped)} first={dropped[0]}", flush=True)
            # Only when the request sent diagnostics: names where it diverged from the previous request.
            miss = getattr(getattr(event.message, "diagnostics", None), "cache_miss_reason", None)
            miss_reason = getattr(miss, "type", "") or ""
            u = getattr(event.message, "usage", None)
            if u:
                # input_tokens is only the uncached part; the context sent is the sum of all three.
                usage["input"] = (
                    getattr(u, "input_tokens", 0)
                    + getattr(u, "cache_read_input_tokens", 0)
                    + getattr(u, "cache_creation_input_tokens", 0)
                )
                usage["cache_read"] = getattr(u, "cache_read_input_tokens", 0)
                usage["cache_write"] = getattr(u, "cache_creation_input_tokens", 0)

        elif event.type == "content_block_start":
            cb = event.content_block
            if cb.type == "tool_use":
                name = unstealth(cb.name) if unstealth else cb.name
                cur = {"type": "tool_use", "id": cb.id, "name": name, "input_json": ""}
                yield {"type": "tool_use_start", "id": cb.id, "name": name}
            elif cb.type == "thinking":
                cur = {"type": "thinking", "thinking": getattr(cb, "thinking", "") or "",
                       "signature": getattr(cb, "signature", "") or ""}
            elif cb.type == "redacted_thinking":
                cur = {"type": "redacted_thinking", "data": getattr(cb, "data", "") or ""}
            elif cb.type == "text":
                cur = {"type": "text", "text": getattr(cb, "text", "") or ""}
            else:
                cur = {"type": cb.type}  # server-side block we don't replay

        elif event.type == "content_block_delta" and cur:
            d = event.delta
            if d.type == "text_delta":
                cur["text"] = cur.get("text", "") + d.text
                yield {"type": "text_delta", "text": d.text}
            elif d.type == "thinking_delta":
                cur["thinking"] = cur.get("thinking", "") + (d.thinking or "")  # redacted blocks can carry empty ones
                yield {"type": "thinking_delta", "thinking": d.thinking or ""}
            elif d.type == "signature_delta":
                cur["signature"] = cur.get("signature", "") + (d.signature or "")
            elif d.type == "input_json_delta":
                cur["input_json"] = cur.get("input_json", "") + d.partial_json
                if cur["type"] == "tool_use":
                    yield {"type": "tool_use_delta", "id": cur["id"], "delta": d.partial_json}
            elif d.type == "citations_delta":
                yield {"type": "citation_delta", "citation": d.citation}

        elif event.type == "content_block_stop" and cur:
            block, cur = _finish(cur), None
            if block:
                content.append(block)
                yield {"type": "block_end", "block": block}

        elif event.type == "message_delta":
            u = getattr(event, "usage", None)
            if u:
                usage["output"] = getattr(u, "output_tokens", 0)
            stop_reason = getattr(event.delta, "stop_reason", None) or stop_reason
            stop_details = getattr(event.delta, "stop_details", None) or stop_details

        elif event.type == "message_stop":
            finished = True

    if not finished:  # transient for retry.py: a cut reply must not pass as a complete one
        raise ConnectionError("the stream ended before message_stop")
    if cur:  # seen on very long calls: message_stop with the call still open
        block = _finish({**cur, "cut": "the call was cut off before its arguments were complete"})
        if block:
            content.append(block)
            yield {"type": "block_end", "block": block}

    yield {
        "type": "response",
        "response": Response(content=content, usage=usage, stop_reason=stop_reason, stop_details=stop_details,
                             id=message_id, cache_miss_reason=miss_reason,
                             response_id=message_id),
        "usage": usage,
    }
