"""Chat wire: `think` to ask, `reasoning` back."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'ollama-cloud'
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
 'max_tokens': 64000,
 'stream_options': {'include_usage': True},
 'extra_body': {'think': True},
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
        "response": {"choices": [{"message": {"role": "assistant", "content": "391", "reasoning": "17*23"}, "finish_reason": "stop"}]},
        "blocks": [ContentBlock(type="thinking", thinking="17*23"), ContentBlock(type="text", text="391")],
    },
    "thinking_stream": {
        "chunks": [
            {"choices": [{"delta": {"reasoning": "17*23"}}]},
            {"choices": [{"delta": {"content": "391"}, "finish_reason": "stop"}]},
        ],
        "blocks": [ContentBlock(type="thinking", thinking="17*23"), ContentBlock(type="text", text="391")],
    },
}
