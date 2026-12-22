"""Chat wire: reply content is a list of typed chunks. Guessed from the API reference, not yet seen live."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'mistral'
MODEL = 'mistral-5-0-flash'

# What we send for the history in try_provider.py.
OUT = {'model': 'mistral-5-0-flash',
 'stream': True,
 'messages': [{'role': 'system', 'content': 'You are helpful.'},
              {'role': 'user', 'content': 'Weather in Paris?'},
              {'role': 'assistant',
               'content': None,
               'tool_calls': [{'id': 'call_1',
                               'type': 'function',
                               'function': {'name': 'weather', 'arguments': '{"city": "Paris"}'}}]},
              {'role': 'tool', 'tool_call_id': 'call_1', 'content': '18C'}],
 'max_tokens': 256000,
 'stream_options': {'include_usage': True},
 'extra_body': {'reasoning_effort': 'high', 'prompt_cache_key': 'mcc-abc'},
 'tools': [{'type': 'function',
            'function': {'name': 'weather',
                         'description': 'Weather for a city',
                         'parameters': {'type': 'object',
                                        'properties': {'city': {'type': 'string'}},
                                        'required': ['city']}}}],
 'tool_choice': 'auto'}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "text": {
        "response": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "391"}}]},
        "blocks": [ContentBlock(type="text", text="391")],
    },
    "thinking": {
        "response": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": [
            {"type": "thinking", "closed": True, "thinking": [{"type": "text", "text": "17*23 = "}, {"type": "text", "text": "391"}]},
            {"type": "text", "text": "391"},
        ]}}]},
        "blocks": [ContentBlock(type="thinking", thinking="17*23 = 391"), ContentBlock(type="text", text="391")],
    },
    "thinking_stream": {
        "chunks": [
            {"choices": [{"delta": {"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "17*"}]}]}}]},
            {"choices": [{"delta": {"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "23=391"}]}]}}]},
            {"choices": [{"delta": {"content": [{"type": "thinking", "thinking": []}, {"type": "text", "text": "The"}]}}]},
            {"choices": [{"delta": {"content": " answer is 391"}}]},
            {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}]},
        ],
        "blocks": [ContentBlock(type="thinking", thinking="17*23=391"), ContentBlock(type="text", text="The answer is 391")],
    },
    "tool_calls": {
        "response": {"choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": "D681PevKs", "type": "function", "index": 0, "function": {"name": "weather", "arguments": '{"city": "Paris"}'}},
            {"id": "Xk29aLq0m", "type": "function", "index": 1, "function": {"name": "weather", "arguments": {"city": "Rome"}}},
        ]}}]},
        "blocks": [
            ContentBlock(type="tool_use", id="D681PevKs", name="weather", input={"city": "Paris"}),
            ContentBlock(type="tool_use", id="Xk29aLq0m", name="weather", input={"city": "Rome"}),
        ],
    },
    "tool_calls_stream": {
        "chunks": [
            {"choices": [{"delta": {"tool_calls": [
                {"id": "D681PevKs", "index": 0, "function": {"name": "weather", "arguments": '{"city": "Paris"}'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"id": "Xk29aLq0m", "index": 1, "function": {"name": "weather", "arguments": {"city": "Rome"}}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ],
        "blocks": [
            ContentBlock(type="tool_use", id="D681PevKs", name="weather", input={"city": "Paris"}),
            ContentBlock(type="tool_use", id="Xk29aLq0m", name="weather", input={"city": "Rome"}),
        ],
    },
}
