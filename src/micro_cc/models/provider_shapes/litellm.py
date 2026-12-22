"""LiteLLM in front of Claude, chat wire with signed thinking_blocks (its gpt models use the Responses wire)."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'litellm'
MODEL = 'sonnet-5'

# What we send for the history in try_provider.py.
OUT = {'model': 'bedrock.anthropic.claude-sonnet-5',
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
               'thinking_blocks': [{'type': 'thinking', 'thinking': 'Need the tool.', 'signature': 'sig'}]},
              {'role': 'tool',
               'tool_call_id': 'call_1',
               'content': [{'type': 'text', 'text': '18C', 'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]}],
 'max_tokens': 128000,
 'stream_options': {'include_usage': True},
 'extra_body': {'thinking': {'type': 'adaptive', 'display': 'summarized'},
                'output_config': {'effort': 'medium'},
                'anthropic_beta': ['context-1m-2025-08-07']},
 'tools': [{'type': 'function',
            'function': {'name': 'weather',
                         'description': 'Weather for a city',
                         'parameters': {'type': 'object',
                                        'properties': {'city': {'type': 'string'}},
                                        'required': ['city']}}}],
 'tool_choice': 'auto'}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "signed_thinking": {
        "response": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "391",
            "thinking_blocks": [{"type": "thinking", "thinking": "17*23", "signature": "sig"}]}}]},
        "blocks": [ContentBlock(type="thinking", thinking="17*23", signature="sig"), ContentBlock(type="text", text="391")],
    },
    "signed_thinking_stream": {
        "chunks": [
            {"choices": [{"delta": {"reasoning_content": "17*23"}}]},
            {"choices": [{"delta": {"thinking_blocks": [{"type": "thinking", "thinking": "17*23", "signature": "sig"}]}}]},
            {"choices": [{"delta": {"content": "391"}, "finish_reason": "stop"}]},
        ],
        "blocks": [ContentBlock(type="thinking", thinking="17*23", signature="sig"), ContentBlock(type="text", text="391")],
    },
}
