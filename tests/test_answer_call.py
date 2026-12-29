"""--answer-call, the model_call event, keep-alives and repeated form labels, against a stand-in model on localhost."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from micro_cc.models import retry
from micro_cc.tools.ask_user_tool import validate_ask_questions

QUESTION = {"question": "Which deck?", "header": "Deck", "multiSelect": False,
            "options": [{"label": "A", "description": "short"}, {"label": "B", "description": "long"}]}
ASK = [{"type": "function_call", "id": "fc_1", "call_id": "call_q", "name": "ask_user_question_tool_",
        "arguments": json.dumps({"questions": [QUESTION]}), "status": "completed"}]
DONE = [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
         "content": [{"type": "output_text", "text": "STATUS: DONE - ok", "annotations": []}]}]


def _sse(output: list) -> bytes:
    done = {"id": "resp_7", "object": "response", "created_at": 0, "model": "scripted", "status": "completed", "output": output,
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 9, "output_tokens": 4, "total_tokens": 13,
                      "input_tokens_details": {"cached_tokens": 5}, "output_tokens_details": {"reasoning_tokens": 0}}}
    events = [{"type": "response.created", "response": {**done, "status": "in_progress", "output": []}}]
    for i, item in enumerate(output):
        events += [{"type": "response.output_item.added", "output_index": i, "item": item},
                   {"type": "response.output_item.done", "output_index": i, "item": item}]
    events.append({"type": "response.completed", "response": done})
    return "".join(f"event: {e['type']}\ndata: {json.dumps({**e, 'sequence_number': n})}\n\n" for n, e in enumerate(events)).encode()


from test_mcp import SERVER


@pytest.fixture
def model(tmp_path):
    """replies: one scripted output per request; bodies: what was asked."""
    replies, bodies = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse(replies.pop(0)))

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**{k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "TMPDIR", "PYTHONPATH")},
           "HOME": str(tmp_path), "MICROCC_PROVIDER": "openai", "OPENAI_API_KEY": "not-a-key", "NO_PROXY": "127.0.0.1",
           "OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1"}

    def headless(*args: str) -> list[dict]:
        """The run's stream-json lines; the last is its result."""
        p = subprocess.run([sys.executable, "-m", "micro_cc.start_headless_", str(tmp_path / "project"), *args, "--model",
                            "gpt-6.3-astra", "--output-format", "stream-json", "--no-subagents"],
                           env=env, capture_output=True, text=True, timeout=60)
        return [json.loads(line) for line in p.stdout.splitlines() if line.startswith("{")]

    yield replies, bodies, headless
    server.shutdown()


def test_answer_becomes_the_questions_result(model, tmp_path):
    replies, bodies, headless = model
    replies += [ASK, DONE]
    paused = headless("Choose a deck.")[-1]
    assert paused["status"] == "PAUSED" and paused["question"]["call_id"] == "call_q"
    assert headless("B", "--answer-call", "call_other")[-1]["reason"] == "no_pending_question"
    assert headless("B", "--answer-call", "call_q")[-1]["status"] == "DONE"
    sent = [i for i in bodies[-1]["input"] if i.get("role") != "developer"]
    assert [i.get("type") or i["role"] for i in sent] == ["user", "function_call", "function_call_output"]
    assert [b["text"] for b in sent[-1]["output"]] == ["B"]
    assert headless("A", "--answer-call", "call_q")[-1]["reason"] == "no_pending_question"  # used once
    rows = [json.loads(line) for f in Path(tmp_path, ".micro-cc", "projects").rglob("messages.jsonl") for line in f.open()]
    assert [r["role"] for r in rows] == ["user", "assistant", "user", "assistant"]


def test_one_event_per_model_call(model):
    replies, _, headless = model
    replies.append(DONE)
    calls = [e for e in headless("Say done.", "--run-id", "job:1") if e.get("type") == "model_call"]
    assert [{k: v for k, v in e.items() if k not in ("ts", "pid", "model")} for e in calls] == [
        {"type": "model_call", "run": "job:1", "response_id": "resp_7", "provider": "openai",
         "input": 9, "output": 4, "cache_read": 5, "cache_write": 0}]


def test_a_server_that_fails_to_connect_does_not_fail_the_run(model, tmp_path):
    replies, _, headless = model
    (tmp_path / "inject" / "mcps").mkdir(parents=True)
    (tmp_path / "inject" / "mcps" / "down.json").write_text(json.dumps({"mcpServers": {"down": {"url": "http://127.0.0.1:9/mcp"}}}))
    add = [{"type": "function_call", "id": "fc_2", "call_id": "call_add", "name": "search_tools",
            "arguments": json.dumps({"action": "add", "names": "down"}), "status": "completed"}]
    use = [{"type": "function_call", "id": "fc_3", "call_id": "call_use", "name": "use_tool_",
            "arguments": json.dumps({"name": "ping", "args": {}}), "status": "completed"}]
    replies += [add, use, DONE]
    events = headless("Ping it.", "--inject", str(tmp_path / "inject"))
    assert events[-1]["status"] == "DONE", events[-1]


def test_tools_is_an_allowlist(model):
    replies, bodies, headless = model
    write = [{"type": "function_call", "id": "fc_4", "call_id": "call_w", "name": "write_",
              "arguments": json.dumps({"file_path": "x.txt", "content": "no"}), "status": "completed"}]
    replies += [write, DONE]
    assert headless("Go.", "--tools", "read_,chart_")[-1]["status"] == "DONE"
    assert sorted(t["name"] for t in bodies[0]["tools"]) == ["chart_", "read_"]
    assert "is disabled for this run" in json.dumps(bodies[1]["input"])


def test_tools_keeps_the_servers_in_mcps(model, tmp_path):
    replies, bodies, headless = model
    (tmp_path / "srv.py").write_text(SERVER)
    (tmp_path / "inject" / "mcps").mkdir(parents=True)
    (tmp_path / "inject" / "mcps" / "t.json").write_text(json.dumps({"mcpServers": {"t": {"command": sys.executable, "args": [str(tmp_path / "srv.py")]}}}))
    add = [{"type": "function_call", "id": "fc_5", "call_id": "call_add", "name": "search_tools",
            "arguments": json.dumps({"action": "add", "names": "t"}), "status": "completed"}]
    use = [{"type": "function_call", "id": "fc_6", "call_id": "call_use", "name": "use_tool_",
            "arguments": json.dumps({"name": "echo_v2", "args": {"text": "pong-1"}}), "status": "completed"}]
    replies += [add, use, DONE]
    assert headless("Go.", "--tools", "read_", "--inject", str(tmp_path / "inject"))[-1]["status"] == "DONE"
    assert sorted(t["name"] for t in bodies[0]["tools"]) == ["read_", "search_tools", "use_tool_"]
    assert "pong-1|" in json.dumps(bodies[2]["input"])


@pytest.mark.parametrize("alive_for, ceiling, arrives", [(1.0, 5, True), (0.0, 5, False), (3.0, 0.7, False)])
def test_new_bytes_keep_the_first_event_waiting(alive_for, ceiling, arrives):
    """Bytes without events (SSE comments) reset the timer, up to the ceiling."""
    async def go():
        began = time.monotonic()

        async def stream():
            await asyncio.sleep(1.0)
            yield "first"

        def received():
            return int(min(time.monotonic() - began, alive_for) * 1000)

        return [e async for e in await retry.prime_stream(stream(), 0.3, received, ceiling)]

    if arrives:
        assert asyncio.run(go()) == ["first"]
    else:
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(go())


def test_repeated_labels_are_refused():
    form = {"question": "Intake", "header": "Intake", "options": [], "multiSelect": False, "kind": "form",
            "fields": [{"label": "Budget", "kind": "number"}, {"label": "Budget", "kind": "number"}]}
    assert "Budget" in validate_ask_questions([form])
    assert "Deck" in validate_ask_questions([QUESTION, QUESTION])
    assert validate_ask_questions([QUESTION, {**QUESTION, "header": "Deck 2"}]) is None
