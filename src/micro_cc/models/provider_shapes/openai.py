"""OpenAI Responses API (not Chat Completions)."""
from micro_cc.models.types import ContentBlock

PROVIDER = 'openai'
MODEL = 'gpt-6.2-sol'

# What we send for the history in try_provider.py.
OUT = {'model': 'gpt-6.2-sol',
 'input': [{'role': 'developer',
            'content': [{'type': 'input_text',
                         'text': 'You are helpful.',
                         'prompt_cache_breakpoint': {'mode': 'explicit'}}]},
           {'role': 'user',
            'content': [{'type': 'input_text',
                         'text': 'Weather in Paris?',
                         'prompt_cache_breakpoint': {'mode': 'explicit'}}]},
           {'type': 'function_call', 'call_id': 'call_1', 'name': 'weather', 'arguments': '{"city": "Paris"}'},
           {'type': 'function_call_output',
            'call_id': 'call_1',
            'output': [{'type': 'input_text', 'text': '18C', 'prompt_cache_breakpoint': {'mode': 'explicit'}}]}],
 'max_output_tokens': 128000,
 'stream': True,
 'reasoning': {'effort': 'medium', 'summary': 'auto'},
 'include': ['reasoning.encrypted_content'],
 'prompt_cache_options': {'mode': 'explicit', 'ttl': '12h'},
 'prompt_cache_key': 'mcc-abc',
 'tools': [{'type': 'function',
            'name': 'weather',
            'description': 'Weather for a city',
            'parameters': {'type': 'object', 'properties': {'city': {'type': 'string'}}, 'required': ['city']}}],
 'tool_choice': 'auto'}

# "response" = non-stream, "chunks" = stream, "blocks" = what the adapter must build.
CASES = {
    "reasoning_tool": {
        "response": {"output": [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc", "summary": [{"type": "summary_text", "text": "Need the tool."}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking."}]},
            {"type": "function_call", "call_id": "call_1", "name": "weather", "arguments": '{"city": "Paris"}'},
        ]},
        "blocks": [
            ContentBlock(type="thinking", thinking="Need the tool.", id="rs_1", signature="enc"),
            ContentBlock(type="text", text="Checking."),
            ContentBlock(type="tool_use", id="call_1", name="weather", input={"city": "Paris"}),
        ],
    },
    "tool_stream": {
        "chunks": [
            {"type": "response.output_text.delta", "delta": "Checking."},
            {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking."}]}},
            {"type": "response.output_item.added", "item": {"type": "function_call", "name": "weather"}},
            {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_1", "name": "weather", "arguments": '{"city": "Paris"}'}},
            {"type": "response.completed", "response": {"usage": {"input_tokens": 10, "output_tokens": 5}}},
        ],
        "blocks": [
            ContentBlock(type="text", text="Checking."),
            ContentBlock(type="tool_use", id="call_1", name="weather", input={"city": "Paris"}),
        ],
    },
}
