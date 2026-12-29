"""Thinking replay across providers: every wire's transcript survives storage, reload and a provider switch.

Each wire gets a fake server that signs and verifies like the real API, independently of the harness code:
  anthropic-messages  a thinking signature binds model, the prefix before the block (system, tools, messages,
                      thinking excluded) and the previous thinking block; any edit is a 400 (Foundry's
                      "content before this block differs"), an unknown signature is a 400
  openai-chat         LiteLLM forwards thinking_blocks to Anthropic: same check over the chat payload
  openai-responses    reasoning items replay only to the model that made them, encrypted_content intact
All three 400 on unpaired tool calls/results. The real claude_loop, model_call, wires, adapters, normalize/store
and load_msgs run; only the SDK clients are fake. Run: env/bin/python -m pytest tests/test_thinking_replay.py
"""

import hashlib
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from micro_cc import claude_loop_ as loop_mod
from micro_cc.models import ContentBlock, client as client_mod
from micro_cc.models.apis import anthropic_messages, openai_chat, openai_responses
from micro_cc.models.client import drop_foreign_thinking, stamp_thinking
from micro_cc.tools import search_tool_
from micro_cc.models.schema import function_to_schema
from micro_cc.utils import msg_store_
from test_use_tool_dispatcher import LoopCase

IMAGE_B64 = "iVBORw0KGgo" + "A" * 64


def snap():
    """Screenshot of the screen."""
    return {"type": "image", "data": IMAGE_B64, "text": "screenshot"}


def get_weather(city: str):
    """Current weather for a city.

    Args:
        city: city name.
    """
    return f"{city} 21c"


TOOLS = {
    "snap": {"func": snap, "schema": function_to_schema(snap), "search_text": "snap screenshot"},
    "get_weather": {"func": get_weather, "schema": function_to_schema(get_weather), "search_text": "weather"},
}

# provider -> (model id, wire); same model on anthropic/foundry/claude-code: separate accounts, separate keys
PROVIDERS = {
    "anthropic": ("claude-opus-5-5", "anthropic-messages"),
    "foundry": ("claude-opus-5-5", "anthropic-messages"),
    "claude-code": ("claude-opus-5-5", "anthropic-messages"),
    "bedrock": ("anthropic.claude-opus-5-5", "anthropic-messages"),
    "litellm": ("bedrock.anthropic.claude-opus-5-5", "openai-chat"),
    "openrouter": ("moonshot/kimi-k3", "openai-chat"),
    "openai": ("gpt-6", "openai-responses"),
}


class Fake400(Exception):
    status_code = 400


def _digest(parts: list) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def _next_step(results: list) -> str:
    """What the scripted model does next, from the tool results it was just given."""
    last = results[-1] if results else ""
    if "screenshot" in last or "image" in last:
        return "weather"
    if "21c" in last:
        return "final"
    return "snap"


class Server:
    """Signs thinking it emits; refuses any replayed block whose binding no longer holds."""

    def __init__(self, provider):
        self.provider = provider
        self.model = PROVIDERS[provider][0]
        self.registry = {}  # signature -> (model, prefix digest, previous signature)
        self.accepted = 0   # replayed blocks that passed
        self.rejected = 0   # 400s raised
        self.minted = []    # blocks signed, per call
        self.accepted_per_call = []
        self.calls = 0

    def begin(self):
        self.calls += 1
        assert self.calls < 500, "scripted model is looping"
        self.minted.append(0)
        self.accepted_per_call.append(0)

    def mint(self, prefix: list, prev: str) -> str:
        self.minted[-1] += 1
        sig = f"sig-{self.provider}-{len(self.registry)}-{os.urandom(4).hex()}"
        self.registry[sig] = (self.model, _digest(prefix), prev)
        return sig

    def verify(self, sig: str, model: str, prefix: list, prev: str, where: str) -> bool:
        """True when replayed as signed; False when another model's (the API drops it); 400 otherwise."""
        if sig not in self.registry:
            self.rejected += 1
            raise Fake400(f"{where}: Invalid `signature` in `thinking` block.")
        minted_model, minted_prefix, minted_prev = self.registry[sig]
        if minted_model != model:
            return False
        if minted_prefix != _digest(prefix) or minted_prev != prev:
            self.rejected += 1
            raise Fake400(f"{where}: Invalid `signature` in `thinking` block. The block is bound to a different "
                          "conversation: content before this block differs from when it was created.")
        self.accepted += 1
        self.accepted_per_call[-1] += 1
        return True

    def script(self, step: str, tool_name) -> list:
        """(kind, payload) blocks for this step; interleaved and empty-text thinking on purpose."""
        if step == "snap":
            return [("thinking", "plan: look first"), ("text", "Looking."), ("thinking", ""),
                    ("tool_use", (tool_name, {"name": "snap", "args": {}}))]
        if step == "weather":
            return [("thinking", "it is a map of Vienna"), ("tool_use", (tool_name, {"name": "get_weather", "args": {"city": "Vienna"}}))]
        if self.calls % 2:
            return [("thinking", "summarise"), ("text", "Vienna, 21c.")]
        return [("thinking", "first"), ("text", "Vienna"), ("thinking", "then"), ("text", ", 21c.")]


class AnthropicServer(Server):
    def _canon(self, role, block) -> str:
        if isinstance(block, str):
            block = {"type": "text", "text": block}
        t = block.get("type")
        if t in ("thinking", "redacted_thinking"):
            return ""
        if t == "text":
            return f"{role}:text:{block['text'].strip()}" if block["text"].strip() else ""
        if t == "tool_result":
            c = block.get("content")
            c = [c] if isinstance(c, str) else c
            return f"{role}:result:{block['tool_use_id']}:" + "|".join(self._canon("tool", b) for b in c)
        return f"{role}:" + json.dumps({k: v for k, v in block.items() if k != "cache_control"}, sort_keys=True)

    async def create(self, **params):
        self.begin()
        model = params["model"]
        tools = sorted(json.dumps(t, sort_keys=True) for t in params.get("tools", []))
        prefix = [json.dumps([b["text"] for b in params.get("system", [])])] + tools
        prev, open_calls = "", set()
        for i, m in enumerate(params["messages"]):
            content = m["content"] if isinstance(m["content"], list) else [m["content"]]
            for j, b in enumerate(content):
                if isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"):
                    assert set(b) <= {"type", "thinking", "signature", "data", "cache_control"}, b
                    sig = b.get("signature") or b.get("data")
                    if self.verify(sig, model, prefix, prev, f"messages.{i}.content.{j}"):
                        prev = sig
                    continue
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    open_calls.add(b["id"])
                    # Our invariant, not the API's: history calls name tools the request declares (OAuth renames).
                    assert b["name"] in {t["name"] for t in params.get("tools", [])}, b["name"]
                if isinstance(b, dict) and b.get("type") == "tool_result" and b["tool_use_id"] not in open_calls:
                    self.rejected += 1
                    raise Fake400(f"messages.{i}: tool_result without tool_use {b['tool_use_id']}")
                piece = self._canon(m["role"], b)
                if piece:
                    prefix.append(piece)
        results = []  # tool results since the last assistant turn (a reminder row may follow them)
        for m in reversed(params["messages"]):
            if m["role"] == "assistant":
                break
            if isinstance(m["content"], list):
                results += [json.dumps(b.get("content")) for b in m["content"] if b.get("type") == "tool_result"]
        names = [t["name"] for t in params.get("tools", [])]
        tool_name = "use_tool_" if "use_tool_" in names else "mcp__use_tool_"
        out = []
        for kind, payload in self.script(_next_step(results), tool_name):
            if kind == "thinking":
                sig = self.mint(prefix, prev)
                prev = sig
                out.append(("thinking", payload, sig))
                if self.calls % 3 == 0:  # a redacted block after it, signed in the chain like any other
                    data = self.mint(prefix, prev)
                    prev = data
                    out.append(("redacted_thinking", data))
            elif kind == "text":
                prefix.append(self._canon("assistant", {"type": "text", "text": payload}))
                out.append(("text", payload))
            else:
                block = {"type": "tool_use", "id": f"toolu_{os.urandom(6).hex()}", "name": payload[0], "input": payload[1]}
                prefix.append(self._canon("assistant", block))
                out.append(("tool_use", block))
        return self._events(out)

    async def _events(self, out):
        yield NS(type="message_start", message=NS(usage=NS(input_tokens=10, cache_read_input_tokens=0, cache_creation_input_tokens=0)))
        for item in out:
            kind = item[0]
            if kind == "thinking":
                yield NS(type="content_block_start", content_block=NS(type="thinking", thinking="", signature=""))
                if item[1]:
                    yield NS(type="content_block_delta", delta=NS(type="thinking_delta", thinking=item[1]))
                yield NS(type="content_block_delta", delta=NS(type="signature_delta", signature=item[2]))
            elif kind == "redacted_thinking":
                yield NS(type="content_block_start", content_block=NS(type="redacted_thinking", data=item[1]))
            elif kind == "text":
                yield NS(type="content_block_start", content_block=NS(type="text", text=""))
                yield NS(type="content_block_delta", delta=NS(type="text_delta", text=item[1]))
            else:
                b = item[1]
                yield NS(type="content_block_start", content_block=NS(type="tool_use", id=b["id"], name=b["name"]))
                yield NS(type="content_block_delta", delta=NS(type="input_json_delta", partial_json=json.dumps(b["input"])))
            yield NS(type="content_block_stop")
        stop = "tool_use" if out[-1][0] == "tool_use" else "end_turn"
        yield NS(type="message_delta", usage=NS(output_tokens=5), delta=NS(stop_reason=stop, stop_details=None))
        yield NS(type="message_stop")

    @property
    def beta(self):
        return NS(messages=NS(create=self.create))


class ChatServer(Server):
    """LiteLLM (signed thinking_blocks, Anthropic's check over the chat payload) or OpenRouter (plain reasoning)."""

    async def create(self, **params):
        self.begin()
        model, signed = params["model"], self.provider == "litellm"
        prefix = [json.dumps(sorted(json.dumps(t, sort_keys=True) for t in params.get("tools", [])))]
        prev, open_calls = "", set()
        for i, m in enumerate(params["messages"]):
            for j, b in enumerate(m.get("thinking_blocks") or []):
                assert signed, "thinking_blocks sent to a non-LiteLLM backend"
                sig = b.get("signature") or b.get("data")
                if self.verify(sig, model, prefix, prev, f"messages.{i}.thinking_blocks.{j}"):
                    prev = sig
            if m["role"] == "tool" and m["tool_call_id"] not in open_calls:
                self.rejected += 1
                raise Fake400(f"messages.{i}: tool message without tool call {m['tool_call_id']}")
            for tc in m.get("tool_calls") or []:
                open_calls.add(tc["id"])
            prefix.append(self._canon(m))
        results = []
        for m in reversed(params["messages"]):
            if m["role"] == "assistant":
                break
            if m["role"] == "tool":
                c = m["content"]  # the last tool message carries the cache breakpoint as a text-part list
                results.append(c if isinstance(c, str) else "".join(p.get("text", "") for p in c))
        out = self.script(_next_step(results[::-1]), "use_tool_")
        return self._chunks(out, prefix, prev, signed)

    @staticmethod
    def _canon(m) -> str:
        content = m.get("content")
        if isinstance(content, list):
            content = [{k: v for k, v in p.items() if k != "cache_control"} for p in content]
            if len(content) == 1 and content[0].get("type") == "text":
                content = content[0]["text"]
        if isinstance(content, str):
            content = content.strip()
        return json.dumps([m["role"], content, m.get("tool_calls"), m.get("tool_call_id")], sort_keys=True)

    async def _chunks(self, out, prefix, prev, signed):
        def chunk(**kw):
            delta = NS(content=kw.get("content"), reasoning_content=kw.get("rc"), reasoning=kw.get("rc"),
                       thinking_blocks=kw.get("tbs"), tool_calls=kw.get("tcs"))
            return NS(choices=[NS(delta=delta, finish_reason=kw.get("finish"))], usage=None)

        text, calls, thinking = [], [], []
        for kind, payload in out:
            if kind == "thinking":
                thinking.append(payload)
            elif kind == "text":
                text.append(payload)
            else:
                calls.append(payload)
        reasoning = " ".join(t for t in thinking if t)
        if reasoning:
            yield chunk(rc=reasoning)
        if signed and thinking:
            # Chat has one assistant message: LiteLLM returns its thinking blocks together, then the text.
            blocks = []
            for t in thinking:
                sig = self.mint(prefix, prev)
                prev = sig
                blocks.append({"type": "thinking", "thinking": t, "signature": sig})
            yield chunk(tbs=blocks)
        if text:
            yield chunk(content="".join(text))
        for k, (name, args) in enumerate(calls):
            fn = NS(name=name, arguments=json.dumps(args))
            yield chunk(tcs=[NS(index=k, id=f"call_{os.urandom(6).hex()}", function=fn)])
        yield chunk(finish="tool_calls" if calls else "stop")

    @property
    def chat(self):
        return NS(completions=NS(create=self.create))


class ResponsesServer(Server):
    async def create(self, **params):
        self.begin()
        items = params["input"]
        open_calls = set()
        for i, it in enumerate(items):
            if it.get("type") == "reasoning":
                minted = self.registry.get(it.get("encrypted_content"))
                if not minted or minted[0] != params["model"] or not it["id"].startswith("rs_"):
                    self.rejected += 1
                    raise Fake400(f"input[{i}]: The encrypted content for item {it.get('id')} could not be verified.")
                nxt = items[i + 1] if i + 1 < len(items) else {}
                if nxt.get("type") == "reasoning" or not nxt:
                    self.rejected += 1
                    raise Fake400(f"Item '{it['id']}' of type 'reasoning' was provided without its required following item.")
                self.accepted += 1
            if it.get("type") == "function_call":
                open_calls.add(it["call_id"])
            if it.get("type") == "function_call_output" and it["call_id"] not in open_calls:
                self.rejected += 1
                raise Fake400(f"No tool call found for function call output with call_id {it['call_id']}.")
        results = []
        for it in reversed(items):
            if it.get("type") == "function_call" or it.get("role") == "assistant":
                break
            if it.get("type") == "function_call_output":
                results.append(it["output"] if isinstance(it["output"], str) else json.dumps(it["output"]))
        return self._events(self.script(_next_step(results[::-1]), "use_tool_"))

    async def _events(self, out):
        for kind, payload in out:
            if kind == "thinking":
                rid = f"rs_{os.urandom(6).hex()}"
                enc = self.mint([], "")
                summary = [NS(text=payload)] if payload else []
                yield NS(type="response.output_item.done", item=NS(type="reasoning", id=rid, summary=summary, encrypted_content=enc))
            elif kind == "text":
                yield NS(type="response.output_item.done", item=NS(type="message", content=[NS(type="output_text", text=payload)]))
            else:
                yield NS(type="response.output_item.done", item=NS(type="function_call", name=payload[0],
                                                                   arguments=json.dumps(payload[1]), call_id=f"call_{os.urandom(6).hex()}"))
        yield NS(type="response.completed", response=NS(incomplete_details=None, usage=NS(input_tokens=10, output_tokens=5)))

    @property
    def responses(self):
        return NS(create=self.create)


SERVER_FOR_WIRE = {"anthropic-messages": AnthropicServer, "openai-chat": ChatServer, "openai-responses": ResponsesServer}


class ReplayCase(LoopCase):
    """The real loop over fake servers; HOME is a temp dir so history lands there, not in ~/.micro-cc."""

    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.servers = {p: SERVER_FOR_WIRE[wire](p) for p, (_m, wire) in PROVIDERS.items()}
        self.provider = "anthropic"
        self.status_every = 0  # >0: a background-process reminder appears on every n-th model call
        self.status_calls = 0

        def status():
            self.status_calls += 1
            return f"pid 42 running ({self.status_calls})" if self.status_every and self.status_calls % self.status_every == 0 else ""

        for cm in (
            patch.dict(os.environ, {"HOME": home.name}),
            patch.dict(search_tool_.TOOL_CATALOG, TOOLS),
            patch.object(loop_mod, "active_provider", lambda: self.provider),
            patch("micro_cc.models.catalog.resolve", lambda alias, p: PROVIDERS[p]),
            patch.object(client_mod, "_alias", lambda m, p: "sonnet-5.5"),
            patch.object(anthropic_messages, "client_for", lambda p, *a, **k: self.servers[p]),
            patch.object(anthropic_messages, "ensure_package", lambda p: None),
            patch.object(openai_chat, "client_for", lambda p, *a, **k: self.servers[p]),
            patch.object(openai_responses, "client_for", lambda p, *a, **k: self.servers[p]),
            patch("micro_cc.tools.bash_tool.format_background_status", status),
            patch("micro_cc.utils.self_reload_.changed_files", lambda: []),
            patch("micro_cc.tools.file_tools_.format_external_changes", lambda: ""),
        ):
            cm.start()
            self.addCleanup(cm.stop)

    async def turn(self, provider, msgs, query="what is on screen, and the weather there?"):
        self.provider = provider
        events = await self.run_loop(client_mod.model_call, msgs, query=query)
        errors = [e["message"] for e in events if e["type"] == "error"]
        self.assertEqual(errors, [], f"{provider}: {errors}")
        self.assertEqual(events[-2]["type"], "final_text", provider)
        return msgs

    def reload(self):
        return msg_store_.load_msgs(self.tmp.name)


class SwitchMatrixTests(ReplayCase):
    async def test_every_provider_pair_round_trip(self):
        """A, restart, B, restart, A, A again in memory: no 400 anywhere, and A gets its own reasoning back."""
        for a, b in itertools.permutations(PROVIDERS, 2):
            with self.subTest(a=a, b=b):
                self.fresh()
                msgs = await self.turn(a, [])
                msgs = await self.turn(b, self.reload())
                before = self.servers[a].accepted
                msgs = await self.turn(a, self.reload())
                msgs = await self.turn(a, msgs)
                for s in self.servers.values():
                    self.assertEqual(s.rejected, 0, f"{s.provider} refused a request")
                if PROVIDERS[a][1] != "openai-chat" or a == "litellm":
                    # Blocks signed before the screenshot survive the restarts; in-memory turns replay everything.
                    self.assertGreater(self.servers[a].accepted, before, f"{a} lost all its reasoning")

    def fresh(self):
        """A new conversation (own project dir) and fresh servers."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.servers.update({p: SERVER_FOR_WIRE[wire](p) for p, (_m, wire) in PROVIDERS.items()})

    async def test_reminders_kept_in_history_do_not_break_replay(self):
        """A reminder the model saw stays in the transcript, so thinking signed after it keeps verifying."""
        self.status_every = 2
        for provider in ("anthropic", "litellm", "openai"):
            msgs = await self.turn(provider, [])
            msgs = await self.turn(provider, msgs)
            msgs = await self.turn(provider, self.reload())
            self.assertEqual(self.servers[provider].rejected, 0, provider)
            self.assertTrue(any(m.get("_ephemeral") for m in msgs))

    async def test_in_memory_turn_replays_every_block(self):
        """Without a restart nothing is edited: each call replays every block signed before it."""
        await self.turn("anthropic", [])
        server = self.servers["anthropic"]
        expected = [sum(server.minted[:k]) for k in range(len(server.minted))]
        self.assertEqual(server.accepted_per_call, expected)

    async def test_screenshot_placeholder_drops_only_blocks_signed_after_it(self):
        """After a restart the screenshot is a placeholder: blocks signed before it replay, later ones don't."""
        msgs = await self.turn("foundry", [])
        server = self.servers["foundry"]
        before_image = server.minted[0]  # the opening call, before snap's result existed
        await self.turn("foundry", self.reload())
        self.assertEqual(server.rejected, 0)
        self.assertEqual(server.accepted_per_call[3], before_image)
        from micro_cc.utils.msg_normalize_ import IMAGE_NOTE
        self.assertTrue(any(IMAGE_NOTE in json.dumps(m.get("content")) for m in self.reload()))


class RejectionTests(ReplayCase):
    async def test_unpredicted_refusal_resends_without_thinking_once(self):
        msgs = await self.turn("anthropic", [])
        server = self.servers["anthropic"]
        server.registry.clear()  # every stored signature now unknown: a cause the guard cannot see
        msgs = await self.turn("anthropic", msgs)
        self.assertEqual(server.rejected, 1)  # one refusal, then the blocks are marked and never resent
        self.assertGreater(server.accepted, 0)  # blocks minted after the strip replay within the turn
        self.assertTrue(any(b.get("rejected") for m in msgs if isinstance(m.get("content"), list) for b in m["content"]))

    async def test_responses_unknown_reasoning_is_resent_without_it(self):
        msgs = await self.turn("openai", [])
        self.servers["openai"].registry.clear()
        await self.turn("openai", msgs)
        self.assertEqual(self.servers["openai"].rejected, 1)


class AdapterShapeTests(unittest.IsolatedAsyncioTestCase):
    async def test_anthropic_stream_keeps_every_block_in_order(self):
        from micro_cc.models.adapters.anthropic import stream_response
        server = AnthropicServer("anthropic")
        out = [("thinking", "a", "S1"), ("text", "t1"), ("thinking", "", "S2"), ("redacted_thinking", "R1"),
               ("tool_use", {"id": "toolu_1", "name": "bash_", "input": {"c": 1}})]
        events = [e async for e in stream_response(server._events(out))]
        blocks = events[-1]["response"].content
        self.assertEqual([(b.type, b.thinking, b.signature, b.data, b.text) for b in blocks], [
            ("thinking", "a", "S1", "", ""), ("text", "", "", "", "t1"), ("thinking", "", "S2", "", ""),
            ("redacted_thinking", "", "", "R1", ""), ("tool_use", "", "", "", "")])

    async def test_litellm_keeps_every_signed_block(self):
        from micro_cc.models.adapters.chat import response
        tbs = [{"type": "thinking", "thinking": "a", "signature": "S1"}, {"type": "redacted_thinking", "data": "R"},
               {"type": "thinking", "thinking": "b", "signature": "S2"}]
        raw = NS(choices=[NS(message=NS(thinking_blocks=tbs, content="x", tool_calls=None), finish_reason="stop")], usage=None)
        blocks = response(raw, reasoning="litellm").content
        self.assertEqual([(b.type, b.signature or b.data) for b in blocks],
                         [("thinking", "S1"), ("redacted_thinking", "R"), ("thinking", "S2"), ("text", "")])

    def test_oauth_history_uses_the_names_the_model_emitted(self):
        self.assertEqual(anthropic_messages._stealth_name("bash_"), "Bash")
        self.assertEqual(anthropic_messages._stealth_name("use_tool_"), "mcp__use_tool_")


class GuardTests(unittest.TestCase):
    """drop_foreign_thinking against stamp_thinking, without a loop."""

    def reply(self, msgs, *blocks):
        blocks = [dict(b) for b in blocks]
        stamp_thinking(blocks, msgs, self.origin(msgs))
        msgs.append({"role": "assistant", "content": blocks})
        return blocks

    def origin(self, msgs):
        return client_mod._origin("anthropic", PROVIDERS["anthropic"][0], msgs)

    def kept(self, msgs):
        return [b.get("signature") for m in drop_foreign_thinking(msgs, self.origin(msgs))
                if isinstance(m.get("content"), list) for b in m["content"] if b.get("type") == "thinking"]

    def test_unchanged_history_keeps_all_and_edit_drops_from_there(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        self.reply(msgs, {"type": "thinking", "thinking": "1", "signature": "A"}, {"type": "tool_use", "id": "t1", "name": "x", "input": {}})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r1"}]})
        self.reply(msgs, {"type": "thinking", "thinking": "2", "signature": "B"}, {"type": "text", "text": "done"})
        self.assertEqual(self.kept(msgs), ["A", "B"])
        msgs[3]["content"][0]["content"] = "r1 (truncated)"  # an edit after A, before B
        self.assertEqual(self.kept(msgs), ["A"])

    def test_block_signed_after_a_drop_stays_valid(self):
        msgs = [{"role": "user", "content": [{"type": "image", "source": {"data": "IMG"}}, {"type": "text", "text": "q"}]}]
        self.reply(msgs, {"type": "thinking", "thinking": "1", "signature": "A"}, {"type": "text", "text": "a"})
        msgs[0]["content"][0] = {"type": "text", "text": "[image omitted from history]"}  # reload
        msgs.append({"role": "user", "content": "next"})
        self.reply(msgs, {"type": "thinking", "thinking": "2", "signature": "B"}, {"type": "text", "text": "b"})
        self.assertEqual(self.kept(msgs), ["B"])  # A gone for good, B signed without it: chain consistent

    def test_whitespace_and_cache_markers_are_not_edits(self):
        msgs = [{"role": "user", "content": "\nq\n   "}]
        self.reply(msgs, {"type": "thinking", "thinking": "1", "signature": "A"}, {"type": "text", "text": "a"})
        msgs[0] = {"role": "user", "content": [{"type": "text", "text": "q", "cache_control": {"type": "ephemeral"}}]}
        self.assertEqual(self.kept(msgs), ["A"])

    def test_tools_change_drops_everything(self):
        msgs = [{"role": "user", "content": "q"}]
        blocks = [{"type": "thinking", "thinking": "1", "signature": "A"}]
        v1 = client_mod._origin("anthropic", PROVIDERS["anthropic"][0], msgs, [{"name": "x", "description": "v1"}])
        stamp_thinking(blocks, msgs, v1)
        msgs.append({"role": "assistant", "content": blocks + [{"type": "text", "text": "a"}]})
        other = client_mod._origin("anthropic", PROVIDERS["anthropic"][0], msgs, [{"name": "x", "description": "v2"}])
        self.assertEqual([b for m in drop_foreign_thinking(msgs, other) if isinstance(m["content"], list)
                          for b in m["content"] if b["type"] == "thinking"], [])


if __name__ == "__main__":
    unittest.main()
