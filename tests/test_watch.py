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
    assert "█▀▄▀█ █ █▀▀ █▀█ █▀█" in frame and "watch · read-only" in frame


def test_finished_run_shows_steps_and_result(tmp_path):
    project = str(tmp_path / "proj")
    _write_events(tmp_path, project, [
        {"type": "run_start", "model": "m1", "resume": False, "prompt": "reconcile november"},
        {"type": "tool_call", "name": "read_", "input": {"file_path": "data/invoices.csv"}, "id": "a"},
        {"type": "tool_result", "name": "read_", "output": "145 rows", "id": "a"},
        {"type": "tool_call", "name": "bash_", "input": {"command": "python check.py"}, "id": "b"},
        {"type": "tool_result", "name": "bash_", "output": "Error: no such file", "id": "b"},
        {"type": "turn_boundary"},
        {"type": "run_end", "status": "DONE", "summary": "3 duplicates found", "body": "- **one**\n- `two`"},
    ])
    frame = _frame(tmp_path, project)
    assert "● DONE" in frame and "reconcile november" in frame and "turns 1" in frame
    assert "✓ read_ data/invoices.csv" in frame and "145 rows" in frame
    assert "✗ bash_ python check.py" in frame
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
    assert "█▀▄▀█" not in frame and "waiting for a headless run" in frame
