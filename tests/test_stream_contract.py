"""What model_call's streams, errors and conversions promise every consumer (this loop and tvagonagent-harness). Fakes only."""

from pathlib import Path
from types import SimpleNamespace as NS
import sys
import unittest
from unittest.mock import AsyncMock, patch

import anthropic
import httpx2
import openai

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from micro_cc.models import ContextOverflowError, model_call, retry
from micro_cc.models.adapters import anthropic as anthropic_adapter, chat, responses
from micro_cc.models.apis import anthropic_messages, openai_responses
from micro_cc.models.apis.openai_chat import to_chat
from micro_cc.models.apis.openai_responses import to_responses
from micro_cc.models.types import ModelStreamError

REQ = httpx2.Request("POST", "https://example.invalid")


async def replay(*events):
    for e in events:
        yield e


async def drain(gen):
    return [e async for e in gen]


def status_error(sdk, name, code, message):
    return getattr(sdk, name)(message, response=httpx2.Response(code, request=REQ), body=None)


def a_start(block): return NS(type="content_block_start", content_block=block)
def a_delta(**d): return NS(type="content_block_delta", delta=NS(**d))


A_STOP, A_END = NS(type="content_block_stop"), NS(type="message_stop")
A_TOOL = a_start(NS(type="tool_use", id="toolu_1", name="bash_"))
A_TEXT = [a_start(NS(type="text", text="")), a_delta(type="text_delta", text="hi")]
R_CALL = NS(type="function_call", id="fc_1", call_id="call_1", name="bash_", arguments='{"c": 1}')
R_DONE = NS(type="response.completed", response=NS(incomplete_details=None, usage=None, id="r"))


def c_chunk(finish=None, tool_calls=None, content=None):
    return NS(choices=[NS(delta=NS(content=content, tool_calls=tool_calls), finish_reason=finish)], usage=None)


class Events(unittest.IsolatedAsyncioTestCase):
    def check_call(self, events, call_id):
        self.assertEqual([e["type"] for e in events], ["tool_use_start", "tool_use_delta", "tool_use_delta", "block_end", "response"])
        self.assertEqual({e["id"] for e in events[:3]}, {call_id})
        self.assertEqual("".join(e["delta"] for e in events[1:3]), '{"c": 1}')
        self.assertIs(events[3]["block"], events[4]["response"].content[0])
        self.assertEqual((events[3]["block"].id, events[3]["block"].input), (call_id, {"c": 1}))

    async def test_anthropic_call(self):
        self.check_call(await drain(anthropic_adapter.stream_response(replay(
            A_TOOL, a_delta(type="input_json_delta", partial_json='{"c"'), a_delta(type="input_json_delta", partial_json=": 1}"),
            A_STOP, A_END))), "toolu_1")

    async def test_responses_call(self):
        self.check_call(await drain(responses.stream_response(replay(
            NS(type="response.output_item.added", item=R_CALL),
            NS(type="response.function_call_arguments.delta", item_id="fc_1", delta='{"c"'),
            NS(type="response.function_call_arguments.delta", item_id="fc_1", delta=": 1}"),
            NS(type="response.output_item.done", item=R_CALL), R_DONE))), "call_1")

    async def test_chat_call_and_made_up_id(self):
        for sent, in (("call_9",), (None,)):
            events = await drain(chat.stream_response(replay(
                c_chunk(tool_calls=[NS(index=0, id=sent, function=NS(name="bash_", arguments='{"c"'))]),
                c_chunk(tool_calls=[NS(index=0, id=None, function=NS(name=None, arguments=": 1}"))]), c_chunk("tool_calls"))))
            self.assertTrue(events[0]["id"])
            self.check_call(events, sent or events[0]["id"])

    async def test_citation_passes_through(self):
        cite = NS(type="page_location")
        events = await drain(anthropic_adapter.stream_response(replay(*A_TEXT, a_delta(type="citations_delta", citation=cite), A_STOP, A_END)))
        self.assertIs(next(e for e in events if e["type"] == "citation_delta")["citation"], cite)

    async def test_call_left_open_at_the_end_never_runs(self):
        events = await drain(anthropic_adapter.stream_response(replay(A_TOOL, A_END)))
        self.assertIn("cut off", events[-1]["response"].content[0].parse_error)

    async def test_arguments_that_are_no_object(self):
        events = await drain(anthropic_adapter.stream_response(replay(A_TOOL, a_delta(type="input_json_delta", partial_json="[1]"), A_STOP, A_END)))
        block = events[-1]["response"].content[0]
        self.assertEqual((block.input, block.parse_error), ({}, "the arguments were not a JSON object"))


class Failures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patch.object(retry, "BASE_SLEEP", 0).start()
        self.addCleanup(patch.stopall)

    async def test_cut_stream_is_dropped_not_finished(self):
        for gen in (anthropic_adapter.stream_response(replay(*A_TEXT)),
                    responses.stream_response(replay(NS(type="response.output_text.delta", delta="hi")))):
            with self.assertRaises(ConnectionError) as c:
                await drain(gen)
            self.assertTrue(retry.is_transient(c.exception))

    async def test_responses_failure_events(self):
        for code, transient in (("server_error", True), ("rate_limit_exceeded", True), ("invalid_prompt", False)):
            for ev in (NS(type="response.failed", response=NS(error=NS(code=code, message="boom"))), NS(type="error", code=code, message="boom")):
                with self.assertRaises(ModelStreamError) as c:
                    await drain(responses.stream_response(replay(ev)))
                self.assertEqual(retry.is_transient(c.exception), transient, code)

    async def attempt(self, error, in_stream=False):
        calls = []

        async def send():
            calls.append(1)
            if not in_stream:
                raise error

        async def decode(_raw):
            raise error
            yield

        try:
            result = await retry.retry_call(send, stream=True, decode=None, decode_stream=decode, timeout=5, retries=3, label="test")
        except Exception as e:
            result = e
        return result, len(calls)

    async def test_overflow_is_raised_at_once(self):
        for error in (status_error(anthropic, "BadRequestError", 400, "prompt is too long: 1200000 tokens > 1000000 maximum"),
                      status_error(openai, "BadRequestError", 400, "Your input exceeds the context window of this model."),
                      status_error(openai, "BadRequestError", 400, "This model's maximum context length is 128000 tokens.")):
            result, n = await self.attempt(error)
            self.assertIsInstance(result, ContextOverflowError)
            self.assertEqual(n, 1)
        result, n = await self.attempt(ModelStreamError("too big", "context_length_exceeded"), in_stream=True)
        self.assertIsInstance(result, ContextOverflowError)
        self.assertEqual(n, 1)

    async def test_403_keeps_its_message_and_500_is_still_retried(self):
        error = status_error(anthropic, "PermissionDeniedError", 403, "Daily spending limit of $50 reached.")
        self.assertEqual(await self.attempt(error), (error, 1))
        self.assertEqual(await self.attempt(status_error(anthropic, "InternalServerError", 500, "x")), (None, 3))


SEARCH = {"type": "search_result", "source": "k#0", "title": "a.docx", "content": [{"type": "text", "text": "FACT"}], "citations": {"enabled": True}}
PDF = {"type": "document", "title": "b.pdf [pages 1-2]", "source": {"type": "base64", "media_type": "application/pdf", "data": "QUJD"}}
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}


def result(call_id, *blocks): return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": list(blocks)}]}


CALLS = {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "read_", "input": {}} for i in ("t1", "t2", "t3")]}


class CitableBlocks(unittest.TestCase):
    HISTORY = [CALLS, result("t1", PDF), result("t2", SEARCH), result("t3", IMAGE)]

    def test_responses(self):
        items = to_responses(self.HISTORY)[1]
        outputs = {i["call_id"]: i["output"] for i in items if i.get("type") == "function_call_output"}
        self.assertEqual(outputs["t2"], "[a.docx]\nFACT")
        self.assertIn("b.pdf [pages 1-2] attached", outputs["t1"])
        file = next(p for i in items if i.get("role") == "user" for p in i["content"] if p["type"] == "input_file")
        self.assertEqual((file["filename"], file["file_data"]), ("b.pdf [pages 1-2].pdf", "data:application/pdf;base64,QUJD"))

    def test_chat_keeps_tool_messages_together(self):
        messages = to_chat(self.HISTORY, dialect="litellm")
        self.assertEqual([m["role"] for m in messages], ["assistant", "tool", "tool", "tool", "user", "user"])
        self.assertEqual([m["tool_call_id"] for m in messages[1:4]], ["t1", "t2", "t3"])
        self.assertEqual(messages[2]["content"], "[a.docx]\nFACT")
        self.assertEqual(messages[4]["content"][0]["type"], "file")

    def test_chat_host_without_files_is_told(self):
        self.assertIn("can't be shown", to_chat(self.HISTORY, dialect="read")[4]["content"])


class CountOnly(unittest.IsolatedAsyncioTestCase):
    MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    TOOLS = [{"name": "t", "description": "", "input_schema": {"type": "object", "properties": {}}}]

    async def test_each_wire(self):
        count = AsyncMock(return_value=NS(input_tokens=42))
        clients = NS(beta=NS(messages=NS(count_tokens=count)), responses=NS(input_tokens=NS(count=count)))
        with patch.object(anthropic_messages, "client_for", return_value=clients), patch.object(openai_responses, "client_for", return_value=clients):
            for provider, model in (("anthropic", "sonnet-5.6"), ("openai", "gpt-6.2-sol")):
                got = await model_call(self.MESSAGES, model, provider=provider, tools=self.TOOLS, thinking=True, count_only=True)
                self.assertEqual(got, 42)
                self.assertIn("tools", count.await_args.kwargs)
                self.assertFalse({"stream", "max_tokens", "max_output_tokens"} & set(count.await_args.kwargs))
            count.side_effect = RuntimeError("down")
            self.assertIsNone(await model_call(self.MESSAGES, "sonnet-5.6", provider="anthropic", count_only=True))
        self.assertIsNone(await model_call(self.MESSAGES, "gemini-helium", provider="gemini", count_only=True))


if __name__ == "__main__":
    unittest.main()
