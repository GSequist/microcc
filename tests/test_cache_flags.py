"""Prompt-cache flags per wire: 1h breakpoints, LiteLLM tool-message breakpoint, OpenAI/Azure/LiteLLM explicit 12h TTL and
cache key, Anthropic/Foundry cache diagnostics, cache usage from every adapter."""

import json
import os
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from micro_cc.models import catalog  # noqa: E402
from micro_cc.models.apis import anthropic_messages, openai_chat, openai_responses  # noqa: E402
from micro_cc.models.adapters import chat as chat_adapter, responses as responses_adapter  # noqa: E402
from micro_cc.models.client import CACHE_CONTROL  # noqa: E402

ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}
SYS = [{"role": "system", "content": "prompt", "cache_control": CACHE_CONTROL}]


def packaged(provider: str):
    """The shipped catalog's provider entry: the remote/user layers on this machine must not decide the test."""
    with open(catalog.PACKAGED_PATH) as f:
        entry = json.load(f)["providers"][provider]
    return patch.dict(catalog.PROVIDERS, {provider: {**catalog.PROVIDERS.get(provider, {}), "compat": entry.get("compat", {})}})


TOOL_TURN = [
    {"role": "user", "content": "list files"},
    {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "bash_", "input": {"cmd": "ls"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "a.txt"}]},
]


class Capture:
    """Fake SDK client: records the request params and returns `reply`."""

    def __init__(self, reply):
        self.reply, self.params = reply, None

    async def create(self, **params):
        self.params = params
        return self.reply

    @property
    def beta(self):
        return NS(messages=NS(create=self.create))

    @property
    def responses(self):
        return NS(create=self.create)

    @property
    def chat(self):
        return NS(completions=NS(create=self.create))


class BreakpointTests(unittest.TestCase):
    def test_system_prompt_blocks_are_one_hour(self):
        from micro_cc.utils import system_prompt_text_  # lazy: test_memory_review points HOME elsewhere at import
        msgs = system_prompt_text_.render({"memory": "- k — d"}, "/tmp/p")
        self.assertEqual([m["cache_control"] for m in msgs], [ONE_HOUR, ONE_HOUR])

    def test_anthropic_breakpoints_on_the_tail_and_the_previous_calls_tail(self):
        reminder = {"role": "user", "content": "<system-reminder>x</system-reminder>", "_ephemeral": True}
        system, messages = anthropic_messages._build_messages(SYS + TOOL_TURN + [reminder], None, None)
        self.assertEqual(system[0]["cache_control"], ONE_HOUR)
        self.assertEqual(messages[-1]["content"][-1]["cache_control"], ONE_HOUR)
        self.assertEqual(messages[0]["content"][-1]["cache_control"], ONE_HOUR)  # the row before the latest reply
        self.assertNotIn("cache_control", str(messages[1:-1]))

    def test_anthropic_wide_tool_round_resends_the_previous_tail_byte_identical(self):
        """A 12-call parallel round adds >20 blocks: the old tail must carry the same breakpoint it was written with."""
        first = SYS + [{"role": "user", "content": "read all"}]
        calls = [{"type": "tool_use", "id": f"toolu_{i}", "name": "read_", "input": {"path": f"f{i}"}} for i in range(12)]
        results = [{"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": f"body {i}"} for i in range(12)]
        second = first + [{"role": "assistant", "content": calls}, {"role": "user", "content": results}]
        _s, m1 = anthropic_messages._build_messages(first, None, None)
        _s, m2 = anthropic_messages._build_messages(second, None, None)
        self.assertEqual(json.dumps(m2[0]), json.dumps(m1[-1]))
        self.assertEqual(m2[-1]["content"][-1]["cache_control"], ONE_HOUR)

    def test_litellm_breakpoints_on_the_tool_message_and_the_previous_tail(self):
        messages = openai_chat._build_messages(SYS + TOOL_TURN, None, None, "litellm", True)
        self.assertEqual(messages[-1]["role"], "tool")
        self.assertEqual(messages[-1]["content"], [{"type": "text", "text": "a.txt", "cache_control": ONE_HOUR}])
        self.assertEqual(messages[0]["content"][0]["cache_control"], ONE_HOUR)
        self.assertEqual(messages[1]["content"], [{"type": "text", "text": "list files", "cache_control": ONE_HOUR}])
        self.assertEqual(str(messages).count("cache_control"), 3)

    def test_openrouter_ships_breakpoints_and_a_sticky_session(self):
        with packaged("openrouter"):
            self.assertTrue(catalog.PROVIDERS["openrouter"]["compat"].get("cache_control"))

    def test_chat_without_cache_control_sends_plain_messages(self):
        messages = openai_chat._build_messages(SYS + TOOL_TURN, None, None, "openrouter", False)
        self.assertNotIn("cache_control", str(messages))

    def test_responses_breakpoints_stay_within_the_lookup_window(self):
        rows = [{"role": "user", "content": f"q{i}"} for i in range(80)]
        _instructions, items = openai_responses.to_responses(SYS + rows, explicit_cache=True)
        tagged = openai_responses._add_cache_breakpoints(items)
        self.assertEqual(sum("prompt_cache_breakpoint" in str(m) for m in tagged), 50)
        self.assertIn("prompt_cache_breakpoint", str(tagged[0]))  # the system item keeps its own


class ResponsesParamsTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, provider):
        fake = Capture(NS(output=[], usage=NS(input_tokens=100, output_tokens=5,
                                              input_tokens_details=NS(cached_tokens=90, cache_write_tokens=10))))
        with packaged(provider), patch.object(openai_responses, "client_for", lambda *a, **k: fake):
            resp = await openai_responses.call(provider, "gpt-6.1-sol", "gpt-6.1-sol", input=SYS + TOOL_TURN,
                                               cache_key="mcc-abc", retries=1)
        return fake.params, resp

    async def test_openai_and_litellm_use_twelve_hours_and_the_key(self):
        for provider in ("openai", "litellm"):
            params, resp = await self.call(provider)
            self.assertEqual(params["prompt_cache_options"], {"mode": "explicit", "ttl": "12h"}, provider)
            self.assertEqual(params["prompt_cache_key"], "mcc-abc", provider)
            self.assertEqual(resp.usage, {"input": 100, "output": 5, "cache_read": 90, "cache_write": 10})

    async def test_azure_uses_twelve_hours_too(self):
        params, _resp = await self.call("azure")
        self.assertEqual(params["prompt_cache_options"], {"mode": "explicit", "ttl": "12h"})

    async def test_a_boolean_flag_from_an_old_user_catalog_omits_the_ttl(self):
        fake = Capture(NS(output=[], usage=None))
        with patch.dict(catalog.PROVIDERS, {"openai": {**catalog.PROVIDERS["openai"], "compat": {"explicit_cache": True}}}), \
                patch.object(openai_responses, "client_for", lambda *a, **k: fake):
            await openai_responses.call("openai", "gpt-6.1-sol", "gpt-6.1-sol", input=SYS + TOOL_TURN, retries=1)
        params = fake.params
        self.assertEqual(params["prompt_cache_options"], {"mode": "explicit"})


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, provider):
        reply = NS(content=[], usage=None, stop_reason="end_turn", stop_details=None, id="msg_2",
                   diagnostics=NS(cache_miss_reason=NS(type="messages")))
        fake = Capture(reply)
        with packaged(provider), patch.object(anthropic_messages, "client_for", lambda *a, **k: fake):
            resp = await anthropic_messages.call(provider, "sonnet-5.5", "claude-sonnet-5-5", input=SYS + TOOL_TURN,
                                                 diagnostics={"previous_message_id": "msg_1"}, retries=1)
        return fake.params, resp

    async def test_direct_api_and_foundry_send_diagnostics_and_read_the_verdict(self):
        for provider in ("anthropic", "foundry"):
            params, resp = await self.call(provider)
            self.assertEqual(params["diagnostics"], {"previous_message_id": "msg_1"}, provider)
            self.assertEqual((resp.id, resp.cache_miss_reason), ("msg_2", "messages"), provider)

    async def test_bedrock_and_vertex_never_get_diagnostics(self):
        for provider in ("bedrock", "vertex"):
            params, _resp = await self.call(provider)
            self.assertNotIn("diagnostics", params, provider)
            self.assertEqual(params["messages"][-1]["content"][-1]["cache_control"], ONE_HOUR, provider)


class OpenRouterParamsTests(unittest.IsolatedAsyncioTestCase):
    async def test_breakpoints_and_session_id_go_out(self):
        reply = NS(choices=[NS(message=NS(content="ok", tool_calls=None), finish_reason="stop")], usage=None)
        fake = Capture(reply)
        with packaged("openrouter"), patch.object(openai_chat, "client_for", lambda *a, **k: fake):
            await openai_chat.call("openrouter", "x/y", "x/y", input=SYS + TOOL_TURN, cache_key="mcc-abc", retries=1)
        self.assertEqual(fake.params["extra_body"]["session_id"], "mcc-abc")
        self.assertEqual(str(fake.params["messages"]).count("cache_control"), 3)


class ChatUsageTests(unittest.TestCase):
    def test_litellm_cache_fields(self):
        u = NS(prompt_tokens=100, completion_tokens=5, prompt_tokens_details=NS(cached_tokens=80),
               cache_creation_input_tokens=15)
        self.assertEqual(chat_adapter._usage(NS(usage=u)), {"input": 100, "output": 5, "cache_read": 80, "cache_write": 15})

    def test_no_cache_report_is_not_a_miss(self):
        u = NS(prompt_tokens=100, completion_tokens=5)
        self.assertEqual(chat_adapter._usage(NS(usage=u)), {"input": 100, "output": 5})


class LoopDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_call_names_the_previous_response(self):
        from test_use_tool_dispatcher import LoopCase, Scripted, final, turn, use

        class Case(LoopCase):
            async def runTest(self):
                first = turn(use("t1", "search_tools", {"action": "discover"}))
                first.id = "msg_a"
                second = final()
                second.id = "msg_b"
                model = Scripted(first, second)
                await self.run_loop(model, [])
                self.assertEqual(model.diagnostics[1], {"previous_message_id": "msg_a"})
                self.assertTrue(model.cache_keys[0].startswith("mcc-"))
                self.assertNotIn(os.path.basename(self.tmp.name), model.cache_keys[0])

        case = Case()
        case.setUp()
        try:
            await case.runTest()
        finally:
            case.doCleanups()


if __name__ == "__main__":
    unittest.main()
