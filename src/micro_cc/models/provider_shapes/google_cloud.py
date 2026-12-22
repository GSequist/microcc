"""Gemini via Google Cloud, chat wire: thought signature on the first tool call, no `index` when streaming."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'google-cloud'
MODEL = 'gemini-4-carbon'

# What we send for the history in try_provider.py.
OUT = {'model': 'google/gemini-4-carbon',
 'stream': True,
 'messages': [{'role': 'system', 'content': 'You are helpful.'},
              {'role': 'user', 'content': 'Weather in Paris?'},
              {'role': 'assistant',
               'content': None,
               'tool_calls': [{'id': 'call_1',
                               'type': 'function',
                               'function': {'name': 'weather', 'arguments': '{"city": "Paris"}'}}]},
              {'role': 'tool', 'tool_call_id': 'call_1', 'content': '18C'}],
 'max_tokens': 65536,
 'stream_options': {'include_usage': True},
 'extra_body': {'reasoning_effort': 'medium'},
 'tools': [{'type': 'function',
            'function': {'name': 'weather',
                         'description': 'Weather for a city',
                         'parameters': {'type': 'object',
                                        'properties': {'city': {'type': 'string'}},
                                        'required': ['city']}}}],
 'tool_choice': 'auto'}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "tool_calls": {
        "response": {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Paris"}'}, "extra_content": {"google": {"thought_signature": "tsig"}}},
            {"id": "b", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Rome"}'}},
        ]}}]},
        "blocks": [
            ContentBlock(type="tool_use", id="a", name="weather", input={"city": "Paris"}, provider_data={"google": {"thought_signature": "tsig"}}),
            ContentBlock(type="tool_use", id="b", name="weather", input={"city": "Rome"}),
        ],
    },
    "tool_calls_stream": {
        "chunks": [
            {"choices": [{"delta": {"tool_calls": [{"id": "a", "function": {"name": "weather", "arguments": '{"city": "Paris"}'}, "extra_content": {"google": {"thought_signature": "tsig"}}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"id": "b", "function": {"name": "weather", "arguments": '{"city": "Rome"}'}}]}, "finish_reason": "tool_calls"}]},
        ],
        "blocks": [
            ContentBlock(type="tool_use", id="a", name="weather", input={"city": "Paris"}, provider_data={"google": {"thought_signature": "tsig"}}),
            ContentBlock(type="tool_use", id="b", name="weather", input={"city": "Rome"}),
        ],
    },
}
