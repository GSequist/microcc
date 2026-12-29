"""Anthropic wire with OAuth: adds the Claude Code system line and renames some tools."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'claude-code'
MODEL = 'opus-5.5'

# What we send for the history in try_provider.py.
OUT = {'model': 'claude-opus-5-5',
 'fallbacks': 'default',
 'system': [{'type': 'text', 'text': "You are Claude Code, Anthropic's official CLI for Claude."},
            {'type': 'text', 'text': 'You are helpful.'}],
 'tools': [{'name': 'mcp__weather',
            'description': 'Weather for a city',
            'input_schema': {'type': 'object', 'properties': {'city': {'type': 'string'}}, 'required': ['city']}}],
 'tool_choice': {'type': 'auto', 'disable_parallel_tool_use': False},
 'max_tokens': 128000,
 'thinking': {'type': 'adaptive',
              'block_binding': {'prefix_mismatch_behavior': 'drop_block'},
              'display': 'summarized'},
 'output_config': {'effort': 'medium'},
 'messages': [{'role': 'user',
               'content': [{'type': 'text',
                            'text': 'Weather in Paris?',
                            'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]},
              {'role': 'assistant',
               'content': [{'type': 'thinking', 'thinking': 'Need the tool.', 'signature': 'sig'},
                           {'type': 'tool_use', 'id': 'call_1', 'name': 'mcp__weather', 'input': {'city': 'Paris'}}]},
              {'role': 'user',
               'content': [{'type': 'tool_result',
                            'content': '18C',
                            'tool_use_id': 'call_1',
                            'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]}],
 'stream': True}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "thinking_tool": {
        "response": {"role": "assistant", "stop_reason": "tool_use", "content": [
            {"type": "thinking", "thinking": "Need the tool.", "signature": "sig"},
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Paris"}},
        ]},
        "blocks": [
            ContentBlock(type="thinking", thinking="Need the tool.", signature="sig"),
            ContentBlock(type="text", text="Checking."),
            ContentBlock(type="tool_use", id="toolu_1", name="weather", input={"city": "Paris"}),
        ],
    },
    "thinking_tool_stream": {
        "chunks": [
            {"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Need the tool."}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"city": '}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"Paris"}'}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ],
        "blocks": [
            ContentBlock(type="thinking", thinking="Need the tool.", signature="sig"),
            ContentBlock(type="tool_use", id="toolu_1", name="weather", input={"city": "Paris"}),
        ],
    },
}
