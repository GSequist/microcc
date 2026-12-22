"""Plain Chat Completions: no thinking requested, reasoning_content or reasoning read if sent."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'fireworks'
MODEL = 'your-model'

# What we send for the history in try_provider.py.
OUT = {'model': 'your-model',
 'stream': True,
 'messages': [{'role': 'system', 'content': 'You are helpful.'},
              {'role': 'user', 'content': 'Weather in Paris?'},
              {'role': 'assistant',
               'content': None,
               'tool_calls': [{'id': 'call_1',
                               'type': 'function',
                               'function': {'name': 'weather', 'arguments': '{"city": "Paris"}'}}]},
              {'role': 'tool', 'tool_call_id': 'call_1', 'content': '18C'}],
 'stream_options': {'include_usage': True},
 'tools': [{'type': 'function',
            'function': {'name': 'weather',
                         'description': 'Weather for a city',
                         'parameters': {'type': 'object',
                                        'properties': {'city': {'type': 'string'}},
                                        'required': ['city']}}}],
 'tool_choice': 'auto'}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "thinking": {
        "response": {"choices": [{"message": {"role": "assistant", "content": "391", "reasoning_content": "17*23"}, "finish_reason": "stop"}]},
        "blocks": [ContentBlock(type="thinking", thinking="17*23"), ContentBlock(type="text", text="391")],
    },
    "thinking_stream": {
        "chunks": [
            {"choices": [{"delta": {"reasoning_content": "17*23"}}]},
            {"choices": [{"delta": {"content": "391"}, "finish_reason": "stop"}]},
        ],
        "blocks": [ContentBlock(type="thinking", thinking="17*23"), ContentBlock(type="text", text="391")],
    },

    "tool_calls_stream": {  # two calls, fragments interleaved: `index` says which one a fragment extends
        "chunks": [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "weather", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "weather", "arguments": '{"city": "Rome"}'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"Paris"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ],
        "blocks": [
            ContentBlock(type="tool_use", id="call_a", name="weather", input={"city": "Paris"}),
            ContentBlock(type="tool_use", id="call_b", name="weather", input={"city": "Rome"}),
        ],
    },
}
