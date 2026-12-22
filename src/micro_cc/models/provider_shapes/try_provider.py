"""What goes out to a provider and what its replies become: python -m micro_cc.models.provider_shapes.try_provider mistral"""
import asyncio
import json
import os
import sys
from importlib import import_module
from types import SimpleNamespace as NS
from unittest import mock

from anthropic._models import construct_type as anthropic_object
from anthropic.types.beta import BetaMessage, BetaRawMessageStreamEvent
from openai._models import construct_type as openai_object
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.responses import Response as ResponsesReply
from openai.types.responses import ResponseStreamEvent

from micro_cc.models import catalog
from micro_cc.models.adapters import anthropic, chat, responses

# One file per provider, hyphens as underscores.
FILES = sorted(f[:-3] for f in os.listdir(os.path.dirname(__file__)) if f.endswith(".py") and f != "try_provider.py")

# OUR shape: what claude_loop_ hands every wire, whatever the provider (Anthropic-style transcript and tools).
HISTORY = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "Weather in Paris?"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "Need the tool.", "signature": "sig"},
        {"type": "tool_use", "id": "call_1", "name": "weather", "input": {"city": "Paris"}},
    ]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "18C"}]},
]
TOOLS = [{"name": "weather", "description": "Weather for a city",
          "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}]


def request_for(provider: str, model: str) -> dict:
    """The kwargs micro-cc would pass to the SDK for HISTORY; nothing is sent."""
    model_id, api = catalog.resolve(model, provider)
    wire = import_module(f"micro_cc.models.apis.{api.replace('-', '_')}")

    def create(**params):
        return params

    async def no_retry(send, **kw):
        return send()

    client = NS(chat=NS(completions=NS(create=create)), responses=NS(create=create), beta=NS(messages=NS(create=create)))
    with mock.patch.object(wire, "client_for", lambda *a: client), mock.patch.object(wire, "retry_call", no_retry), \
            mock.patch.object(wire, "ensure_package", lambda p: None, create=True):
        return asyncio.run(wire.call(provider, model, model_id, input=HISTORY, tools=TOOLS, stream=True,
                                     thinking=True, cache_key="mcc-abc"))


def blocks_from(case: dict, provider: str, model: str) -> list:
    """The blocks the provider's adapter builds from one reply ("response") or stream ("chunks")."""
    api = catalog.resolve(model, provider)[1]
    dialect = catalog.PROVIDERS[provider].get("compat", {}).get("reasoning") or "none"

    # Adapters read SDK objects, not dicts; construct_type is how the SDKs build them from JSON.
    async def stream():
        for d in case["chunks"]:
            if api == "openai-chat":
                yield openai_object(type_=ChatCompletionChunk, value=d)
            elif api == "openai-responses":
                yield openai_object(type_=ResponseStreamEvent, value=d)
            else:
                yield anthropic_object(type_=BetaRawMessageStreamEvent, value=d)

    async def last_response(events):
        async for event in events:
            if event["type"] == "response":
                return event["response"]

    if "chunks" in case:
        if api == "openai-chat":
            events = chat.stream_response(stream(), reasoning=dialect)
        elif api == "openai-responses":
            events = responses.stream_response(stream())
        else:
            events = anthropic.stream_response(stream())
        return asyncio.run(last_response(events)).content
    if api == "openai-chat":
        return chat.response(openai_object(type_=ChatCompletion, value=case["response"]), reasoning=dialect).content
    if api == "openai-responses":
        return responses.response(openai_object(type_=ResponsesReply, value=case["response"])).content
    return anthropic.response(anthropic_object(type_=BetaMessage, value=case["response"])).content


def filled(block) -> dict:
    """Only the fields a block has set, so ContentBlock and SDK blocks compare and print alike."""
    fields = ("type", "text", "thinking", "signature", "data", "name", "input", "id", "parse_error", "provider_data")
    return {f: getattr(block, f) for f in fields if getattr(block, f, None)}


if __name__ == "__main__":
    provider = sys.argv[1]
    shapes = import_module(f"micro_cc.models.provider_shapes.{provider.replace('-', '_')}")
    print(f"=== OURS IN\n{json.dumps(HISTORY, indent=1)}\ntools: {json.dumps(TOOLS)}")
    sent = request_for(provider, shapes.MODEL)
    match = "same as OUT" if sent == shapes.OUT else "DIFFERS from OUT"
    print(f"\n=== SENT TO {provider} ({match} in the file)\n{json.dumps(sent, indent=1)}")
    print(f"\n=== RECEIVED FROM {provider} -> OURS OUT   (cases from {provider.replace('-', '_')}.py)")
    for name, case in shapes.CASES.items():
        got = [filled(b) for b in blocks_from(case, provider, shapes.MODEL)]
        ok = got == [filled(b) for b in case["blocks"]]
        print(f"\n--- {name}: {'OK' if ok else 'WRONG'}")
        print("raw: ", json.dumps(case.get("response") or case["chunks"]))
        for b in got:
            print("ours:", b)
