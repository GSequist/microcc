"""Gemini thought signatures: read off tool calls (whole, unindexed stream chunks too), replayed on Gemini only."""

import asyncio
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from openai._models import construct_type
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from micro_cc.models.adapters import chat
from micro_cc.models.apis import anthropic_messages, openai_chat

SIG = "ErEDCq4DAVjVB3ukOqNKW_fake_signature"
GOOGLE = {"google": {"thought_signature": SIG}}

# Shape of a real gemini-helium reply to two parallel calls: only the first carries the signature.
CALL_1 = {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Vienna\"}"},
          "extra_content": GOOGLE}
CALL_2 = {"id": "call_2", "type": "function", "function": {"name": "get_weather", "arguments": "{\"city\":\"Bratislava\"}"}}


async def _final(stream):
    async for ev in stream:
        if ev["type"] == "response":
            return ev["response"]


class GeminiSignatureTests(unittest.TestCase):
    def test_non_stream_reads_signature_on_first_call_only(self):
        raw = ChatCompletion.model_validate({
            "id": "x", "object": "chat.completion", "created": 0, "model": "gemini-helium",
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": [CALL_1, CALL_2]}}]})
        calls = chat.response(raw, reasoning="gemini").content
        self.assertEqual([c.provider_data for c in calls], [GOOGLE, {}])

    def test_stream_unindexed_calls_stay_separate(self):
        # Gemini streams each call whole in its own chunk, with no index; built unvalidated, as the SDK does.
        def chunk(tc):
            return construct_type(type_=ChatCompletionChunk, value={
                "id": "x", "object": "chat.completion.chunk", "created": 0, "model": "gemini-helium",
                "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [tc]}, "finish_reason": None}]})

        async def raw():
            yield chunk(CALL_1)
            yield chunk(CALL_2)

        calls = asyncio.run(_final(chat.stream_response(raw(), reasoning="gemini"))).content
        self.assertEqual([c.input for c in calls], [{"city": "Vienna"}, {"city": "Bratislava"}])
        self.assertEqual([c.provider_data for c in calls], [GOOGLE, {}])

    def test_replayed_on_gemini_only(self):
        history = [{"role": "assistant", "content": [
            {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {"city": "Vienna"}, "provider_data": GOOGLE},
            {"type": "tool_use", "id": "call_2", "name": "get_weather", "input": {"city": "Bratislava"}}]}]
        gemini = openai_chat.to_chat(history, dialect="gemini")[0]["tool_calls"]
        self.assertEqual(gemini[0]["extra_content"], GOOGLE)
        self.assertNotIn("extra_content", gemini[1])
        other = openai_chat.to_chat(history, dialect="openrouter")[0]["tool_calls"]
        self.assertFalse(any("extra_content" in c for c in other))

    def test_anthropic_never_sees_provider_data(self):
        history = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {"city": "Vienna"}, "provider_data": GOOGLE}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "sunny", "is_error": False}]}]
        _system, messages = anthropic_messages._build_messages(history, None, None)
        tool_use = messages[0]["content"][0]
        self.assertEqual(set(tool_use) - {"cache_control"}, {"type", "id", "name", "input"})
        self.assertEqual(set(messages[1]["content"][0]) - {"cache_control"}, {"type", "tool_use_id", "content", "is_error"})

    def test_google_cloud_key_in_own_header_and_project_in_url(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {"GOOGLE_CLOUD_API_KEY": "AQ.test", "GOOGLE_CLOUD_PROJECT": "proj-1"}):
            client = asyncio.run(self._client("google-cloud"))
        self.assertEqual(str(client.base_url),
                         "https://aiplatform.googleapis.com/v1/projects/proj-1/locations/global/endpoints/openapi/")
        self.assertEqual(client.default_headers["x-goog-api-key"], "AQ.test")
        self.assertNotEqual(client.api_key, "AQ.test")  # a key sent as Bearer gets blocked

    async def _client(self, provider):
        return openai_chat.client_for(provider, "gemini-helium")


if __name__ == "__main__":
    unittest.main()
