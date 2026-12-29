"""Single entry point for conversational, background, and vision calls."""

import asyncio
import hashlib
import json
import sys
import weakref
from importlib import import_module

from micro_cc.models.retry import ThinkingRejected, on_model_call
from micro_cc.models.types import Response, ResponseStream

# Wire protocol -> module under models/apis. Only the selected SDK gets imported.
_APIS = {
    "anthropic-messages": "anthropic_messages",
    "openai-chat": "openai_chat",
    "openai-responses": "openai_responses",
}


# loop -> {key: SDK client}; an httpx pool is bound to the loop that opened it.
_CLIENTS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def cached_client(key: tuple, build):
    """Reuse one SDK client (and its warm connections) per key on the running loop."""
    per_loop = _CLIENTS.setdefault(asyncio.get_running_loop(), {})
    if key not in per_loop:
        per_loop[key] = build()
    return per_loop[key]


THINKING_TYPES = ("thinking", "redacted_thinking")

# Prompt cache lifetime on every Anthropic-shaped breakpoint (direct, Bedrock, Vertex, Foundry, LiteLLM):
# pauses of 5-60 min between user turns are common in a CLI, and each one past 5m rewrote the whole context.
CACHE_TTL = "1h"
CACHE_CONTROL = {"type": "ephemeral", "ttl": CACHE_TTL}


def _system_hash(msgs, tools=None) -> str:
    """Short hash of the system messages and tool schemas; signed thinking is rejected once either changes."""
    text = "\n".join(
        m["content"] for m in msgs
        if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str)
    )
    text += json.dumps(tools or [], sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _alias(model: str | None, provider: str) -> str:
    """The requested alias, or the provider default when none is given or the catalog dropped it."""
    from micro_cc.models import catalog, providers

    return catalog.usable_model(model, provider)[0] if model else providers.default_model(provider)


def _origin(provider: str, model_id: str, msgs, tools=None) -> str:
    return f"{provider}/{model_id}/{_system_hash(msgs, tools)}"


def _canon(role: str, block) -> str:
    """A block as the API's prefix check compares it: no thinking, no cache markers, text trimmed, images by digest."""
    if isinstance(block, str):
        block = {"type": "text", "text": block}
    if not isinstance(block, dict) or block.get("type") in THINKING_TYPES:
        return ""
    btype = block.get("type")
    if btype == "text":
        text = (block.get("text") or "").strip()
        return f"{role}|text|{text}" if text else ""
    if btype in ("image", "document"):
        src = block.get("source") or {}
        data = src.get("data") or src.get("url") or ""
        return f"{role}|{btype}|{hashlib.sha256(str(data).encode()).hexdigest()}"
    if btype == "tool_result":
        inner = block.get("content")
        inner = [inner] if isinstance(inner, str) else inner or []
        parts = [_canon("tool", b) for b in inner]
        return f"{role}|tool_result|{block.get('tool_use_id')}|{bool(block.get('is_error'))}|" + "\x1f".join(p for p in parts if p)
    clean = {k: v for k, v in block.items() if k != "cache_control"}
    return f"{role}|" + json.dumps(clean, sort_keys=True, default=str)


def _fingerprint(block: dict) -> str:
    key = block.get("signature") or block.get("data") or block.get("id") or block.get("thinking") or ""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _walk(msgs: list, origin: str):
    """(msgs to send, running prefix hash, fingerprint of the last thinking block kept).

    A thinking block is kept only if the API would accept it as-is: same origin (provider, model, system, tools),
    not rejected before, the content before it unchanged since it was signed (an image now a placeholder, a cut,
    a reminder no longer sent all change it), and the block before it in the chain is the one it was signed after.
    Removal is deterministic, so a later block signed after a removal stays valid."""
    out, h, last = [], hashlib.sha256(), ""
    for msg in msgs:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        role, content = msg.get("role", "user"), msg.get("content")
        reply = msg.get("_thinking")
        if reply is not None:
            msg = {k: v for k, v in msg.items() if k != "_thinking"}
            reply = [b for b in reply if isinstance(b, dict)]
            # A full ordered reply (text between thinking) replays whole; else thinking goes before the string text.
            full = any(b.get("type") == "text" for b in reply)
            if full:
                blocks = reply
            else:
                blocks = [*reply, *([{"type": "text", "text": content}] if isinstance(content, str) else content or [])]
        else:
            blocks = content if isinstance(content, list) else [content]
        kept, changed = [], False
        for b in blocks:
            if isinstance(b, dict) and b.get("type") in THINKING_TYPES:
                ok = (b.get("origin") == origin and not b.get("rejected")
                      and b.get("prefix") == h.hexdigest()[:16] and b.get("prev", "") == last)
                if ok:
                    last = _fingerprint(b)
                    kept.append(b)
                else:
                    changed = True
                continue
            piece = _canon(role, b)
            if piece:
                h.update(piece.encode() + b"\x00")
            kept.append(b)
        if reply is not None:
            has_thinking = any(b.get("type") in THINKING_TYPES for b in kept)
            out.append({**msg, "content": kept} if (has_thinking or full) else msg)
        elif changed:
            out.append({**msg, "content": kept})
        else:
            out.append(msg)
    return out, h, last


def drop_foreign_thinking(msgs: list, origin: str) -> list:
    """msgs with every thinking block the API would refuse removed (see _walk); input never mutated."""
    return _walk(msgs, origin)[0]


def thinking_origin(model: str | None, provider: str | None, msgs: list, tools=None) -> str:
    """'provider/model_id/hash' of the call that produced a reply; its thinking replays only to the same origin."""
    from micro_cc.models import catalog, providers

    provider = provider or providers.active_provider()
    model_id, _api = catalog.resolve(_alias(model, provider), provider)
    return _origin(provider, model_id, msgs, tools)


def stamp_thinking(blocks: list, input_msgs: list, origin: str) -> None:
    """Stamp the thinking dicts of a reply (its blocks in model order) with origin, prefix and prev for replay."""
    _sent, h, last = _walk(input_msgs, origin)  # the same walk model_call sent, so prev is what the model saw
    for b in blocks:
        if b.get("type") in THINKING_TYPES:
            b.update(origin=origin, prefix=h.hexdigest()[:16], prev=last)
            last = _fingerprint(b)
        else:
            piece = _canon("assistant", b)
            if piece:
                h.update(piece.encode() + b"\x00")


async def prewarm(model: str | None = None) -> None:
    """Import the active provider's SDK and open its connection so the first message skips both."""
    try:
        from micro_cc.models import catalog, providers

        provider = providers.active_provider()
        alias = _alias(model, provider)
        _model_id, api = catalog.resolve(alias, provider)
        module = await asyncio.to_thread(import_module, f"micro_cc.models.apis.{_APIS[api]}")
        client = module.client_for(provider, alias)
        # Unauthenticated HEAD: opens DNS/TCP/TLS into the pool, bills nothing.
        await asyncio.wait_for(client._client.head(str(client.base_url)), timeout=10)
    except Exception:
        pass


async def model_call(
    input: list[dict] | str,
    model: str | None = None,
    *,
    provider: str | None = None,
    encoded_image: str | list[str] | None = None,
    tools: list[dict] | None = None,
    stream: bool = False,
    thinking: bool = False,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    client_timeout: int = 480,
    pdf: str | None = None,
    retries: int = 3,
    cache_key: str | None = None,
    diagnostics: dict | None = None,
    count_only: bool = False,
) -> Response | ResponseStream | int | None:
    """Call `model` on `provider` (default: the active one) with the application's message format.

    Non-stream calls return Response; streams yield deltas then a final response event.
    None means the request retries were exhausted. An explicit provider pins routing for a
    turn; unknown providers fail instead of silently billing another one.
    cache_key routes a conversation to one OpenAI cache; diagnostics ({"previous_message_id": id or None})
    asks Anthropic why the cache missed. Providers that don't take them ignore them.
    count_only returns the exact input size of this request (system, tools, messages) instead of sending it;
    None where the provider can't count or the count failed: keep the estimate.
    Raises ContextOverflowError when the input doesn't fit the model's window.
    """
    from micro_cc.models import catalog, providers

    provider = provider or providers.active_provider()
    if provider not in catalog.PROVIDERS:
        raise ValueError(f"Unknown model provider: {provider!r}")
    alias = _alias(model, provider)
    model_id, api = catalog.resolve(alias, provider)
    module = import_module(f"micro_cc.models.apis.{_APIS[api]}")
    origin = _origin(provider, model_id, input, tools) if isinstance(input, list) else ""

    def send(msgs):
        return module.call(
            provider, alias, model_id,
            input=drop_foreign_thinking(msgs, origin) if origin else msgs,
            encoded_image=encoded_image,
            tools=tools,
            stream=stream,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            client_timeout=client_timeout,
            pdf=pdf,
            retries=retries,
            cache_key=cache_key,
            diagnostics=diagnostics,
            count_only=count_only,
        )

    if count_only:
        try:
            return await send(input)
        except Exception as e:
            print(f"\n[{provider} model_call]: token count failed: {e}", file=sys.stderr, flush=True)
            return None

    try:
        result = await send(input)
    except ThinkingRejected as e:
        if not origin:
            raise
        # The API refused replayed thinking the guard did not predict. Mark every block of this origin rejected
        # (the caller's dicts, so stamp_thinking and later calls agree) and send none of it: removing all is valid.
        print(f"\n[{provider} model_call]: replayed thinking refused, resending without it: {e}", file=sys.stderr, flush=True)
        for msg in input:
            content = msg.get("content") if isinstance(msg, dict) else None
            for b in [*(content if isinstance(content, list) else []), *(msg.get("_thinking") or [] if isinstance(msg, dict) else [])]:
                if isinstance(b, dict) and b.get("type") in THINKING_TYPES and b.get("origin") == origin:
                    b["rejected"] = True
        result = await send(input)

    listener = on_model_call.get()
    if listener is None or result is None:
        return result

    def report(response) -> None:
        listener({"type": "model_call", "response_id": response.response_id, "provider": provider, "model": model_id,
                  **{k: response.usage.get(k, 0) for k in ("input", "output", "cache_read", "cache_write")}})

    if not stream:
        report(result)
        return result

    async def reported():
        try:
            async for event in result:
                if event["type"] == "response":
                    report(event["response"])
                yield event
        finally:
            await result.aclose()

    return reported()
