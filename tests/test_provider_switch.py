"""A transcript written by one provider replays on another wire without a 400."""

from micro_cc.models.apis import anthropic_messages, openai_chat, openai_responses
from micro_cc.models.client import _origin, drop_foreign_thinking

SYS = [{"role": "system", "content": "sys"}]
OTHER = _origin("openrouter", "kimi", SYS)
HIST = [
    {"role": "user", "content": "q"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "r", "signature": "", "id": "", "origin": OTHER},
        {"type": "tool_use", "id": "functions.bash_:0", "name": "bash_", "input": {}},
    ]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "functions.bash_:0",
         "content": [{"type": "text", "text": "[image omitted from history]"}]},
    ]},
    {"role": "assistant", "content": "done"},
]


def test_anthropic_sanitizes_foreign_tool_ids():
    _, out = anthropic_messages._build_messages(drop_foreign_thinking(SYS + HIST, "anthropic/x/y"), None, None)
    use, result = out[1]["content"][0], out[2]["content"][0]
    assert use == {"type": "tool_use", "id": "functions_bash__0", "name": "bash_", "input": {}}
    assert result["tool_use_id"] == use["id"]


def test_no_phantom_image_placeholder_for_stripped_images():
    chat = openai_chat.to_chat(HIST)
    assert chat[2] == {"role": "tool", "tool_call_id": "functions.bash_:0", "content": "[image omitted from history]"}
    _, items = openai_responses.to_responses(HIST)
    assert items[2]["output"] == "[image omitted from history]"
