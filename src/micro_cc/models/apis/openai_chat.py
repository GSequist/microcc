"""OpenAI Chat Completions wire: LiteLLM, OpenRouter, Ollama and any compatible proxy.

`compat.reasoning` names the dialect: how thinking is requested, replayed and read back.
  litellm     Anthropic thinking params via extra_body, signed thinking_blocks replayed
  openrouter  unified `reasoning` param, plain `reasoning` text replayed
  ollama      `think` flag plus options.num_ctx from env, thinking never replayed
  gemini      top-level reasoning_effort; tool-call thought signatures (extra_content.google) replayed
  mistral     top-level reasoning_effort; reply content is a list of typed chunks (thinking, text) when reasoning is on
  read        nothing requested or replayed; reasoning_content/reasoning shown if returned
`compat.cache_control` sends Anthropic cache breakpoints (LiteLLM -> Bedrock; OpenRouter -> Claude, Gemini, Qwen).
`compat.omit_max_tokens` lets the provider pick the output cap for models the catalog doesn't know.

Shape being sent out:

"""

import json
import os

from openai import AsyncOpenAI

from micro_cc.models.adapters import chat
from micro_cc.models.catalog import (
    PROVIDERS, anthropic_beta_headers, max_output_for, resolve_effort, supports_thinking,
    wants_summarized_display,
)
from micro_cc.models.client import CACHE_CONTROL, cached_client
from micro_cc.models.providers import credentials
from micro_cc.models.retry import first_event_timeout, retry_call
from micro_cc.models.schema import block_text, tools_to_chat

FALLBACK_MAX_TOKENS = 64000  # unknown models: caps a runaway reasoning turn at ~half the old waste, still fits big writes
IMAGE_PLACEHOLDER = "[image attached — see following message]"


def _image_part(source: dict) -> dict:
    media = source.get("media_type", "image/jpeg")
    return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{source.get('data', '')}"}}


def _file_part(block: dict, dialect) -> dict:
    """A PDF where the host takes files (LiteLLM, OpenRouter); elsewhere a note, so the model knows it hasn't seen it."""
    source, name = block.get("source") or {}, block.get("title") or "document"
    if dialect not in ("litellm", "openrouter") or source.get("type") != "base64":
        return {"type": "text", "text": f"[{name}: this document can't be shown to you; extract its text with a tool]"}
    return {"type": "file", "file": {
        "filename": name if name.lower().endswith(".pdf") else f"{name}.pdf",
        "file_data": f"data:{source.get('media_type', 'application/pdf')};base64,{source.get('data', '')}"}}


def _assistant(content: list, dialect) -> dict:
    text, calls, thinking = [], [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text.append(block["text"])
        elif block.get("type") == "tool_use":
            call = {"id": block["id"], "type": "function",
                    "function": {"name": block["name"], "arguments": json.dumps(block["input"])}}
            # Gemini 400s on a step whose first call lacks its thought signature; other chat wires never see it.
            google = (block.get("provider_data") or {}).get("google")
            if dialect == "gemini" and google:
                call["extra_content"] = {"google": google}
            calls.append(call)
        elif block.get("type") in ("thinking", "redacted_thinking"):
            thinking.append(block)
    m = {"role": "assistant", "content": "\n".join(text) if text else None}
    if calls:
        m["tool_calls"] = calls
    signed = [b for b in thinking if b.get("signature") or b.get("data")]
    if signed and dialect == "litellm":
        # LiteLLM forwards these to Anthropic: every signed block, in order, byte-exact; unsigned ones would 400.
        m["thinking_blocks"] = [
            {"type": "redacted_thinking", "data": b["data"]} if b.get("type") == "redacted_thinking" else
            {"type": "thinking", "thinking": b.get("thinking", ""), "signature": b["signature"]}
            for b in signed
        ]
    elif thinking and dialect == "openrouter" and thinking[-1].get("thinking"):
        # Best-effort replay in the same field OpenRouter returns it in; unsigned, so never load-bearing.
        m["reasoning"] = thinking[-1]["thinking"]
    return m


def _user(content: list, dialect=None) -> list:
    """Tool results become `tool` messages; text/images follow as one user message."""
    results, parts = [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "tool_result":
            tr = block.get("content", "")
            if isinstance(tr, list):
                # `tool` messages don't take images everywhere; the image rides in the next user message.
                files = [i for i in tr if i.get("type") == "document" and block_text(i) is None]
                text = "\n".join([*(t for i in tr if (t := block_text(i)) is not None),
                                  *(f"[{i.get('title') or 'document'} attached — see following message]" for i in files)])
                # Stored history has images replaced by text: only point at a following image when one exists.
                if any(i.get("type") == "image" for i in tr):
                    text = f"{text}\n{IMAGE_PLACEHOLDER}" if text else IMAGE_PLACEHOLDER
                results.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": text})
                parts += [_image_part(i.get("source", {})) for i in tr if i.get("type") == "image"]
                parts += [_file_part(i, dialect) for i in files]
            else:
                results.append({"role": "tool", "tool_call_id": block["tool_use_id"], "content": tr})
        elif (text := block_text(block)) is not None:
            parts.append({"type": "text", "text": text})
        elif btype == "image":
            parts.append(_image_part(block.get("source", {})))
        elif btype == "document":
            parts.append(_file_part(block, dialect))
    if len(parts) == 1 and parts[0]["type"] == "text":
        return results + [{"role": "user", "content": parts[0]["text"]}]
    return results + ([{"role": "user", "content": parts}] if parts else [])


def to_chat(anthropic_msgs: list, dialect=None, cache_control=False) -> list:
    """Anthropic-format transcript -> Chat Completions messages."""
    out = []
    for msg in anthropic_msgs:
        role = msg.get("role")
        content = msg.get("content", "")
        if role == "system":
            if cache_control and msg.get("cache_control") and isinstance(content, str):
                out.append({"role": "system", "content": [{"type": "text", "text": content, "cache_control": msg["cache_control"]}]})
            else:
                out.append({"role": "system", "content": content})
        elif role == "assistant" and isinstance(content, list):
            out.append(_assistant(content, dialect))
        elif role == "user" and isinstance(content, list):
            items = _user(content, dialect)
            results = [i for i in items if i["role"] == "tool"]
            # Parallel results stored as separate messages: an attachment of the first may not come between `tool` messages.
            at = len(out)
            while results and at and out[at - 1]["role"] == "user":
                at -= 1
            out[at:at] = results
            out += items[len(results):]
        else:
            out.append({"role": role, "content": content})
    return out


def _tag_cache_breakpoints(messages: list) -> None:
    """Two rolling breakpoints, each on the last message with content (in a tool loop a `tool` message, whose text-part
    list LiteLLM turns into an Anthropic/Bedrock cache point): one in the whole list, one before the latest assistant
    turn, which is where the previous call's tail was (past the 20-block lookback after a wide tool round).
    Replaces, never mutates, dicts."""
    last_reply = max((i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=0)
    for end in (len(messages), last_reply):
        for i in range(end - 1, -1, -1):
            m = dict(messages[i])
            content = m.get("content")
            if isinstance(content, list) and content and isinstance(content[-1], dict) and content[-1].get("cache_control"):
                break  # already tagged by the other pass
            if isinstance(content, str) and content:
                m["content"] = [{"type": "text", "text": content, "cache_control": CACHE_CONTROL}]
            elif isinstance(content, list) and content and isinstance(content[-1], dict):
                m["content"] = [*content[:-1], {**content[-1], "cache_control": CACHE_CONTROL}]
            else:
                continue  # an assistant turn that is only tool_calls has no content to mark
            messages[i] = m
            break


def _build_messages(input, encoded_image, pdf, dialect, cache_control) -> list:
    if pdf:
        return [{"role": "user", "content": f"[PDF document attached]\n\n{input}"}]
    if encoded_image:
        imgs = [encoded_image] if isinstance(encoded_image, str) else encoded_image
        parts = [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img}"}} for img in imgs]
        return [{"role": "user", "content": [*parts, {"type": "text", "text": input}]}]
    if isinstance(input, str):
        return [{"role": "user", "content": input}]
    messages = to_chat(input, dialect, cache_control)
    if cache_control:
        _tag_cache_breakpoints(messages)
    return messages


def client_for(provider: str, alias: str, timeout=480):
    p = PROVIDERS.get(provider, {})
    base_url, api_key = credentials(provider)
    headers = dict(p.get("headers") or {})  # e.g. OpenRouter app attribution
    sdk_key = api_key
    key_header = p.get("compat", {}).get("api_key_header")
    if key_header:
        # Google Cloud takes the key only in its own header and blocks a key seen as Bearer, so the SDK's Bearer gets a placeholder.
        headers[key_header] = api_key
        sdk_key = "unused"
    key = ("openai", provider, timeout, base_url, api_key)
    return cached_client(key, lambda: AsyncOpenAI(base_url=base_url, api_key=sdk_key, timeout=timeout, max_retries=0,
                                                  default_headers=headers or None))


async def call(provider, alias, model_id, *, input, encoded_image=None, tools=None, stream=False,
               thinking=False, reasoning_effort=None, max_tokens=None, client_timeout=480, pdf=None, retries=3,
               cache_key=None, diagnostics=None, count_only=False):
    if count_only:
        return None  # no counting endpoint on this wire: the caller keeps its estimate
    p = PROVIDERS.get(provider, {})
    c = p.get("compat", {})
    dialect = c.get("reasoning")
    client = client_for(provider, alias, client_timeout)

    # local_window (local Ollama): the window and output cap come from env; hosted providers serve the model's own.
    if c.get("local_window"):
        max_tokens = max_tokens or int(os.getenv("OLLAMA_MAX_OUTPUT") or 4096)
    max_tokens = max_tokens or max_output_for(alias) or (None if c.get("omit_max_tokens") else FALLBACK_MAX_TOKENS)
    params = {
        "model": model_id,
        "stream": stream,
        "messages": _build_messages(input, encoded_image, pdf, dialect, c.get("cache_control")),
    }
    if max_tokens:
        params["max_tokens"] = max_tokens
    if stream:
        params["stream_options"] = {"include_usage": True}

    # Non-standard params must ride in extra_body; the SDK rejects unknown top-level kwargs.
    extra = {}
    if c.get("local_window"):
        extra["options"] = {"num_ctx": int(os.getenv("OLLAMA_NUM_CTX") or 32768)}

    # How each dialect asks for thinking; replay is in _assistant, reading it back in adapters/chat.py.
    if thinking and (dialect == "ollama" or supports_thinking(alias)):
        effort = resolve_effort(alias, reasoning_effort)
        if dialect == "litellm":
            extra["thinking"] = {"type": "adaptive"}
            if effort:
                extra["output_config"] = {"effort": effort}
            if wants_summarized_display(alias):
                extra["thinking"]["display"] = "summarized"
        elif dialect == "openrouter":
            extra["reasoning"] = {"effort": effort or "high"}
        elif dialect == "ollama":
            extra["think"] = True
        elif dialect in ("gemini", "mistral") and effort:
            extra["reasoning_effort"] = effort

    if dialect == "ollama" and not thinking and os.getenv("MICROCC_NO_THINKING"):
        extra["reasoning_effort"] = "none"  # its thinking models think unless told not to
    if c.get("betas"):
        # Bedrock takes anthropic-beta as a body field; server-side fallback is direct-API only.
        betas = anthropic_beta_headers(alias, server_fallback=False)
        if betas:
            extra["anthropic_beta"] = betas
    if c.get("session_id") and cache_key:
        extra["session_id"] = cache_key  # sticky routing: the conversation stays on the provider holding its cache
    if c.get("prompt_cache_key") and cache_key:
        extra["prompt_cache_key"] = cache_key  # Mistral's name for the same hint
    if extra:
        params["extra_body"] = extra

    chat_tools = tools_to_chat(tools) if tools else None
    if chat_tools:
        params["tools"] = chat_tools
        params["tool_choice"] = "auto"

    reasoning = dialect or "none"
    return await retry_call(
        lambda: client.chat.completions.create(**params),
        stream=stream,
        decode=lambda raw: chat.response(raw, reasoning=reasoning),
        decode_stream=lambda raw: chat.stream_response(raw, reasoning=reasoning),
        timeout=first_event_timeout(p.get("first_event_timeout", 180)),
        retries=retries,
        label=f"{provider} model_call",
    )
