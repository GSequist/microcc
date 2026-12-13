"""microcc-watch --once over a synthetic headless event log: wordmark, steps, subagent-free run states."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SRC = str(Path(__file__).resolve().parents[1] / "src")
ANSI = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x07]*\x07")


def _frame(home: Path, project: str, width: int = 100, height: int = 24) -> str:
    env = {**os.environ, "HOME": str(home), "PYTHONPATH": SRC}
    out = subprocess.run([sys.executable, "-m", "micro_cc.watch_", project, "--once", "--width", str(width),
                          "--height", str(height)], env=env, capture_output=True, text=True, check=True).stdout
    return ANSI.sub("", out)


def _write_events(home: Path, project: str, rows: list[dict]) -> None:
    code = ("import sys; from micro_cc.utils.msg_store_ import _storage_path; print(_storage_path(sys.argv[1]))")
    env = {**os.environ, "HOME": str(home), "PYTHONPATH": SRC}
    store = Path(subprocess.run([sys.executable, "-c", code, project], env=env, capture_output=True, text=True,
                                check=True).stdout.strip())
    store.mkdir(parents=True)
    now = time.time()
    with open(store / "headless_events.jsonl", "w") as f:
        for i, r in enumerate(rows):
            f.write(json.dumps({"ts": now - 60 + i, "run": "r1", "pid": 999999, **r}) + "\n")


def test_waiting_before_any_run(tmp_path):
    frame = _frame(tmp_path, str(tmp_path / "proj"))
    assert "waiting for a headless run to start here" in frame
    assert "8b,dYb,dYb," in frame and "d8 · 8b" in frame and "q quit" in frame


def test_finished_run_shows_steps_and_result(tmp_path):
    project = str(tmp_path / "proj")
    _write_events(tmp_path, project, [
        {"type": "run_start", "model": "m1", "resume": False, "prompt": "reconcile november"},
        {"type": "tool_call", "name": "read_", "input": {"file_path": "data/invoices.csv"}, "id": "a"},
        {"type": "tool_result", "name": "read_", "output": "145 rows", "id": "a"},
        {"type": "tool_call", "name": "bash_", "input": {"command": "cd /work/proj && python check.py"}, "id": "b"},
        {"type": "tool_result", "name": "bash_", "output": "[Exit code: 1] STDERR: Traceback", "id": "b"},
        {"type": "turn_boundary"},
        {"type": "run_end", "status": "DONE", "summary": "3 duplicates found", "body": "- **one**\n- `two`"},
    ])
    frame = _frame(tmp_path, project)
    assert "● DONE" in frame and "reconcile november" in frame and "turns 1" in frame and "calls 2" in frame
    assert "timeline" in frame and "● main" in frame and "█" in frame and "activity" in frame
    assert "read_ 1 ·" in frame and "bash_ 1 ·" in frame  # the legend: each tool's calls and time
    assert "✓ ■ read_ data/invoices.csv  → 145 rows" in frame
    assert "✗ ■ bash_ python check.py" in frame  # cd <project> && dropped, nonzero exit is a failure
    assert "DONE — 3 duplicates found" in frame and "- one" in frame and "**" not in frame


def test_dead_pid_without_run_end_is_gone(tmp_path):
    project = str(tmp_path / "proj")
    _write_events(tmp_path, project, [
        {"type": "run_start", "model": "m1", "resume": False, "prompt": "x"},
        {"type": "tool_call", "name": "bash_", "input": {"command": "sleep 100"}, "id": "a"},
    ])
    assert "● GONE" in _frame(tmp_path, project)


def test_small_terminal_drops_the_wordmark(tmp_path):
    frame = _frame(tmp_path, str(tmp_path / "proj"), width=40, height=10)
    assert "dYb" not in frame and "q quit" in frame and "waiting for a headless run" in frame


def test_quits_on_plain_and_kitty_encoded_keys(tmp_path):
    import pty
    import select
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": SRC}
    for key in (b"q", b"\x1b[113u", b"\x1b", b"\x1b[99;5u"):  # plain, Kitty q, esc, Kitty ctrl-c
        master, slave = pty.openpty()
        proc = subprocess.Popen([sys.executable, "-m", "micro_cc.watch_", str(tmp_path / "proj")], env=env,
                                stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        seen, deadline = b"", time.time() + 10
        while b"\x1b[?1049h" not in seen and time.time() < deadline:  # wait until the viewer is up
            if select.select([master], [], [], 0.2)[0]:
                seen += os.read(master, 65536)
        os.write(master, key)
        try:
            while proc.poll() is None and time.time() < deadline + 10:  # keep reading: a full pty blocks its writes
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        os.read(master, 65536)
                    except OSError:
                        break
            assert proc.wait(timeout=5) == 0, key
        finally:
            proc.kill()
            os.close(master)


def test_subagent_gets_its_own_lane(tmp_path):
    project, child = str(tmp_path / "proj"), str(tmp_path / "proj" / "child")
    code = "import sys; from micro_cc.utils.msg_store_ import _storage_path; print(_storage_path(sys.argv[1]))"
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": SRC}
    child_store = subprocess.run([sys.executable, "-c", code, child], env=env, capture_output=True, text=True,
                                 check=True).stdout.strip()
    _write_events(tmp_path, project, [
        {"type": "run_start", "model": "m1", "resume": False, "prompt": "boss"},
        {"type": "tool_call", "name": "bash_", "input": {"command": "microcc-headless child"}, "id": "a"},
        {"type": "tool_result", "name": "bash_", "id": "a",
         "output": f"> STARTED — child running detached as pid 4242 (log: {child_store}/headless.log)."},
        {"type": "run_end", "status": "DONE", "summary": "merged", "body": ""},
    ])
    _write_events(tmp_path, child, [
        {"type": "run_start", "model": "m1", "resume": False, "prompt": "part"},
        {"type": "tool_call", "name": "grep_", "input": {"pattern": "x"}, "id": "c"},
        {"type": "tool_result", "name": "grep_", "output": "3 hits", "id": "c"},
        {"type": "run_end", "status": "DONE", "summary": "found 3", "body": ""},
    ])
    frame = _frame(tmp_path, project, width=110, height=30)
    assert "subagents 1" in frame and "● child" in frame and "╰" in frame and "◆" in frame
    assert "grep_ (child) x" in frame and "grep_ 1 ·" in frame
