"""Chat wire: `reasoning` in and out, session_id, cache_control inside messages."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'openrouter'
MODEL = 'vendor/your-model'

# What we send for the history in try_provider.py.
OUT = {'model': 'vendor/your-model',
 'stream': True,
 'messages': [{'role': 'system', 'content': 'You are helpful.'},
              {'role': 'user',
               'content': [{'type': 'text',
                            'text': 'Weather in Paris?',
                            'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]},
              {'role': 'assistant',
               'content': None,
               'tool_calls': [{'id': 'call_1',
                               'type': 'function',
                               'function': {'name': 'weather', 'arguments': '{"city": "Paris"}'}}],
               'reasoning': 'Need the tool.'},
              {'role': 'tool',
               'tool_call_id': 'call_1',
               'content': [{'type': 'text', 'text': '18C', 'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]}],
 'max_tokens': 64000,
 'stream_options': {'include_usage': True},
 'extra_body': {'reasoning': {'effort': 'high'}, 'session_id': 'mcc-abc'},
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
