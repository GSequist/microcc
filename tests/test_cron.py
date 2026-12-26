"""cron against a real Postgres (MICRO_CC_TEST_POSTGRES_URL) with a stub headless that prints a scripted result."""

import asyncio
import fcntl
import http.client
import json
import os
import pty
import re
import select
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
from pathlib import Path

import psycopg
import pytest

from micro_cc.models.providers import PROVIDERS
from micro_cc.postgres_store import pg_store_, schema_

ROOT = str(Path(__file__).parent.parent)  # cron/ is a folder of this repo, not part of the installed package
sys.path.insert(0, ROOT)
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [ROOT, os.environ.get("PYTHONPATH")]))  # headless processes import it too

from cron import db, jit, proxy, review, runner, trace, watch  # noqa: E402

os.environ.pop("CRON_WIPE", None)  # a test run never kills or wipes, also inside the image

DB_URL = os.getenv("MICRO_CC_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL, reason="set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")

STUB = '''
import json, os, sys, time
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps([sys.argv[1], sys.stdin.read(), *sys.argv[2:]]) + "\\n")  # project_dir, prompt, flags
time.sleep(float(os.environ.get("STUB_SLEEP", "0")))
print(os.environ["STUB_RESULT"])
'''
SETTINGS = runner.Settings(lease_s=3, max_attempts=3, max_loops=40, loop_resumes=1, skills=["docx"],
                           disallowed_tools=["memory_"], no_subagents=True, answer_deadline_s=None, wait_timeout_s=600,
                           env=["STUB_LOG", "STUB_SLEEP", "STUB_RESULT"])


def _result(outcome: str, reason: str, summary: str = "s") -> str:
    return json.dumps({"status": "X", "outcome": outcome, "reason": reason, "decided_by": "harness",
                       "summary": summary, "body": "b", "question": None})


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    conn = db.connect(DB_URL)
    conn.execute("drop table if exists cron_waits, cron_attempts, cron_effects, cron_trace, cron_outbox, cron_proposals, cron_gathers, cron_gather_runs, cron_runs cascade")
    db.init_db(conn)
    stub = tmp_path / "stub.py"
    stub.write_text(STUB)
    log = tmp_path / "argv.log"
    monkeypatch.setenv("STUB_LOG", str(log))
    yield conn, [sys.executable, str(stub)], log
    conn.close()


def _run(conn, headless: list[str]) -> runner.Ran | None:
    return runner.run_one(conn, "tickets", SETTINGS, headless)


def _argv(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def _row(conn, key: str) -> db.Run:
    return conn.execute("select * from cron_runs where job='tickets' and item_key=%s", (key,)).fetchone()


def test_submit_dedups_by_request_id(env):
    conn, _, _ = env
    assert db.submit(conn, "tickets", "T1", "/p", "do it", "r1") == "queued"
    assert db.submit(conn, "tickets", "T1", "/p", "do it", "r1") == "duplicate"
    assert db.claim(conn, "tickets", "w1", 30) is not None
    assert db.submit(conn, "tickets", "T1", "/p", "new info", "r2") == "busy"  # running items are never re-queued


def test_one_claim_per_item(env):
    conn, _, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    assert db.claim(conn, "tickets", "w1", 30)["item_key"] == "T1"
    assert db.claim(conn, "tickets", "w2", 30) is None


def test_idle_returns_none(env):
    conn, headless, _ = env
    assert _run(conn, headless) is None


def test_done_passes_flags_and_finishes(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported", "booked 6 corrections"))
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    ran = _run(conn, headless)
    assert ran["next"]["state"] == "done" and ran["next"]["notify"] and ran["result"]["summary"] == "booked 6 corrections"
    argv = _argv(log)[0]
    assert argv[:2] == ["/p", "reconcile"]
    assert argv[argv.index("--skills") + 1] == "docx" and argv[argv.index("--disallowed-tools") + 1] == "memory_"
    assert "--no-subagents" in argv and argv[argv.index("--run-id") + 1] == "tickets:T1:1"
    assert argv[argv.index("--wait-timeout") + 1] == "600" and "--model" not in argv
    db.submit(conn, "tickets", "T2", "/p2", "x", "r1")
    runner.run_one(conn, "tickets", {**SETTINGS, "model": "m-1"}, headless)
    assert _argv(log)[1][_argv(log)[1].index("--model") + 1] == "m-1"
    row = _row(conn, "T1")
    assert (row["state"], row["summary"], row["claimed_by"]) == ("done", "booked 6 corrections", None)


def test_question_answer_resume(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "model_reported", "Account 4100 or 4200?"))
    db.submit(conn, "tickets", "T1", "/p", "post it", "r1")
    ran = _run(conn, headless)
    assert ran["next"]["state"] == "waiting" and ran["wait_id"]
    wait = conn.execute("select * from cron_waits").fetchone()
    assert str(wait["id"]) == ran["wait_id"] and wait["question"]["text"] == "Account 4100 or 4200?"
    assert db.claim(conn, "tickets", "w1", 30) is None  # waiting items are not claimable

    assert db.answer(conn, ran["wait_id"], {"text": "4200"}, "reviewer") == "delivered"
    assert db.answer(conn, ran["wait_id"], {"text": "4100"}, "reviewer") == "duplicate"  # a second click changes nothing

    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    _run(conn, headless)
    prompt = _argv(log)[1][1]
    assert "4200" in prompt and "Account 4100 or 4200?" in prompt and "reviewer" in prompt
    assert conn.execute("select consumed_at from cron_waits").fetchone()["consumed_at"] is not None
    assert _row(conn, "T1")["state"] == "done"


def test_busy_keeps_the_answer_for_the_next_run(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "model_reported", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    ran = _run(conn, headless)
    db.answer(conn, ran["wait_id"], {"text": "Acme"}, "reviewer")
    monkeypatch.setenv("STUB_RESULT", _result("stopped", "busy"))
    _run(conn, headless)
    row = _row(conn, "T1")
    assert (row["state"], row["next_mode"]) == ("pending", "answer")
    assert conn.execute("select consumed_at from cron_waits").fetchone()["consumed_at"] is None
    conn.execute("update cron_runs set not_before = null")
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    _run(conn, headless)
    assert "Acme" in _argv(log)[2][1]


def test_same_question_twice_is_one_wait(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "model_reported", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    _run(conn, headless)
    conn.execute("update cron_runs set state='pending'")
    _run(conn, headless)
    assert conn.execute("select count(*) as n from cron_waits").fetchone()["n"] == 1


def test_killed_resumes_then_gives_up(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("stopped", "killed"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    for _ in range(3):
        _run(conn, headless)
    calls = _argv(log)
    assert calls[0][1] == "x" and all("stopped before it finished (killed)" in c[1] and "request was:\n\nx" in c[1] for c in calls[1:])
    assert not any("--resume" in c for c in calls)  # it answers "done" to a transcript ending on STATUS: FAILED
    assert _row(conn, "T1")["state"] == "failed"  # max_attempts reached


def test_busy_backs_off(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("stopped", "busy"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    ran = _run(conn, headless)
    assert ran["next"]["notify"] is False
    row = _row(conn, "T1")
    assert row["state"] == "pending" and row["not_before"] is not None
    assert db.claim(conn, "tickets", "w1", 30) is None  # not before the back-off


def test_lapsed_lease_comes_back_as_resume(env):
    conn, _, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    db.claim(conn, "tickets", "dead-replica", 1)
    time.sleep(1.2)
    taken = db.claim(conn, "tickets", "w2", 30)
    assert taken["claimed_by"] == "w2" and taken["next_mode"] == "resume"


def test_lease_extended_while_process_lives(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    monkeypatch.setenv("STUB_SLEEP", "4.5")  # longer than the 3 s lease: only heartbeats keep the claim
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    _run(conn, headless)
    assert _row(conn, "T1")["state"] == "done"


def test_crash_without_result_line(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", "Traceback: boom")
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    _run(conn, headless)
    row = _row(conn, "T1")
    assert (row["state"], row["reason"], row["next_mode"]) == ("pending", "crashed", "resume")


def test_proposals_flow(env):
    conn, _, _ = env
    p = db.propose(conn, "tickets", "T1", "skill", "vendor-recon", "insert_after", "- check IBAN changes", anchor="## Steps")
    db.set_proposal_status(conn, str(p["id"]), "in_review", "https://docs.example/review/1")
    db.set_proposal_status(conn, str(p["id"]), "approved")
    approved = db.proposals(conn, "tickets", "skill", "approved")
    assert len(approved) == 1 and approved[0]["review_ref"] == "https://docs.example/review/1"


def test_open_question_answered_by_new_entry(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "model_reported", "Which cost line?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    _run(conn, headless)
    q = db.open_question(conn, "tickets", "T1")
    assert q["question"]["text"] == "Which cost line?"
    assert db.answer(conn, str(q["id"]), {"text": "line 7"}, "reviewer") == "delivered"
    assert db.open_question(conn, "tickets", "T1") is None


def test_quiet_done_is_done_without_a_notification():
    nxt = runner.decide({"outcome": "done", "reason": "nothing_to_report"}, 1, runner.DEFAULT_SETTINGS)
    assert (nxt["state"], nxt["notify"]) == ("done", False)
    nxt = runner.decide({"outcome": "done", "reason": "model_reported"}, 1, runner.DEFAULT_SETTINGS)
    assert (nxt["state"], nxt["notify"]) == ("done", True)


GATHER = '''
import json
def gather(item_key, prompt):
    print("debug noise")
    return json.dumps({"item": item_key, "vendor": "V-7001", "amount": "1200.5", "prompt": prompt})
'''


def _gather_runs(conn) -> list[db.GatherRun]:
    return conn.execute("select * from cron_gather_runs order by id").fetchall()


def _shadowed(conn, headless, monkeypatch, code: str) -> runner.Ran:
    db.set_gather(conn, "tickets", code)
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    return _run(conn, headless)


def test_shadow_records_and_leaves_the_run_alone(env, monkeypatch):
    conn, headless, log = env
    ran = _shadowed(conn, headless, monkeypatch, GATHER)
    assert ran["next"]["state"] == "done" and _argv(log)[0][:2] == ["/p", "reconcile"]  # nothing of gather's in the prompt
    [r] = _gather_runs(conn)
    assert json.loads(r["output"]) == {"item": "T1", "vendor": "V-7001", "amount": "1200.5", "prompt": "reconcile"}
    assert r["error"] is None and r["started_at"] < r["finished_at"]


@pytest.mark.parametrize("code, error", [
    ("def gather(item_key, prompt):\n    raise ValueError('no such vendor')", "ValueError: no such vendor"),
    ("def gather(item_key, prompt):\n    import time; time.sleep(60)", "timed out after 1s"),
])
def test_a_failing_gather_never_fails_the_item(env, monkeypatch, code, error):
    conn, headless, _ = env
    monkeypatch.setattr(runner, "GATHER_TIMEOUT_S", 1)
    assert _shadowed(conn, headless, monkeypatch, code)["next"]["state"] == "done"
    [r] = _gather_runs(conn)
    assert (r["output"], r["error"]) == (None, error)


def test_gather_skips_resumes_busy_runs_and_off(env, monkeypatch):
    conn, headless, _ = env
    db.set_gather(conn, "tickets", GATHER)
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    monkeypatch.setenv("STUB_RESULT", _result("stopped", "busy"))
    _run(conn, headless)
    assert _gather_runs(conn) == []  # the prompt never ran
    conn.execute("update cron_runs set next_mode='resume', not_before=null")
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    _run(conn, headless)
    assert db.set_gather_mode(conn, "tickets", "off")
    db.submit(conn, "tickets", "T1", "/p", "x", "r2")
    _run(conn, headless)
    assert _gather_runs(conn) == []


def test_runs_go_on_without_the_gather_tables(env, monkeypatch):
    conn, headless, _ = env
    conn.execute("drop table cron_gathers, cron_gather_runs")  # upgraded micro-cc, init_db not run again
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    assert _run(conn, headless)["next"]["state"] == "done"


def test_gather_version_changes_with_the_code(env):
    conn, _, _ = env
    assert [db.set_gather(conn, "tickets", c)["version"] for c in ("a", "a", "b")] == [1, 1, 2]


def _transcript(conn, project_dir: str, calls: list[tuple[dict, str]], final: str) -> None:
    """Store a conversation as micro-cc would: one turn per (tool input, result), then the final reply."""
    rows = [{"role": "user", "content": "reconcile"}]
    for i, (args, result) in enumerate(calls):
        rows += [{"role": "assistant", "content": [{"type": "tool_use", "id": f"c{i}", "name": "bash_", "input": args}]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": result}]}]
    pg_store_.replace_rows(conn, project_dir, rows + [{"role": "assistant", "content": final}])


def test_report_finds_the_same_lookup_written_differently(env, monkeypatch):
    conn, headless, _ = env
    schema_.ensure_all(pg := psycopg.connect(DB_URL, autocommit=True))
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    queries = {"T1": "psql -c \"select * from vendors where id=7\"", "T2": "psql -At -c \"SELECT name, iban FROM vendors WHERE id = 9\"",
               "T3": "psql -c 'select iban from vendors v where v.id=11 limit 1'"}
    for key, sql in queries.items():
        db.submit(conn, "tickets", key, f"/p/{key}", "reconcile", key)
        _run(conn, headless)
        _transcript(pg, f"/p/{key}", [
            ({"command": sql, "description": f"look at {key}"}, "V-7001"),
            ({"command": f"cd /p/{key} && head -{key[1]}0 notes.md"}, "text"),
            ({"command": f"psql -c \"update invoices set ok=true where id='{key}'\""}, "UPDATE 1"),
        ], "done")
    r = jit.report(conn, "tickets", 30, 0.5)
    assert (r["items"], r["turns"], r["saveable"]) == (3, 9, 6)  # the update repeats too, but is no lookup
    assert {(s["key"], s["lookup"], s["items"]) for s in r["repeats"]} == {
        ("sql select vendors", True, 3), ("bash head notes.md", True, 3), ("sql update invoices", False, 3)}


@pytest.mark.parametrize("command, expected", [
    ("echo '== notes ==' && sed -n '1,40p' notes.md", [("bash sed #,#p notes.md", True)]),
    ("sed -i 's/a/b/' notes.md", [("bash sed s/a/b/ notes.md", False)]),
    ("echo ok > status.txt", [("bash echo ok > status.txt", False)]),
    ("rm notes.md; cat T1.txt", [("bash rm notes.md", False), ("bash cat $item.txt", True)]),
    ("echo 'unbalanced", [("bash echo 'unbalanced", True)]),
])
def test_steps_separate_lookups_from_writes(command, expected):
    assert [(s["key"], s["lookup"]) for s in jit.steps("bash_", {"command": command}, "T1", "/p")] == expected


def test_facts_are_ids_amounts_and_dates():
    assert jit.facts("PAY-5552,V-7002,800.00 on 2026-11-05. Total 1,200.50, or 1200.5; line 7, Alpha.") == {
        "pay-5552", "v-7002", "800", "2026-11-05", "1200.5"}


def test_coverage_names_what_gather_missed(env, monkeypatch):
    conn, headless, _ = env
    schema_.ensure_all(pg := psycopg.connect(DB_URL, autocommit=True))
    _shadowed(conn, headless, monkeypatch, GATHER)
    _transcript(pg, "/p", [
        ({"command": "psql -c 'select * from vendors where id=1'"}, "V-7001 | 1,200.50 | unused-999"),
        ({"command": "psql -c 'select * from payments'"}, "PAY-555"),
    ], "V-7001 owes 1,200.50, settled by PAY-555.")
    conn.execute("update cron_gather_runs set finished_at = now()")  # the stub wrote no transcript during the run itself
    s = jit.coverage(conn, "tickets", 1, "shadow", 30)
    assert (s["runs"], s["used"], s["found"], s["missed"]) == (1, 3, 2, [("sql select payments", 1)])


def test_cli_shadow_report_off(env, monkeypatch, tmp_path, capsys):
    conn, _, _ = env
    good, bad = tmp_path / "g.py", tmp_path / "b.py"
    good.write_text(GATHER)
    bad.write_text("def lookup(x): pass")

    def cli(*args: str) -> str:
        monkeypatch.setattr(sys, "argv", ["cron.jit", "--db", DB_URL, *args])
        jit.main()
        return capsys.readouterr().out

    with pytest.raises(SystemExit, match="gather"):
        cli("shadow", "tickets", str(bad))
    assert "gather v1 in shadow" in cli("shadow", "tickets", str(good))
    assert "gather v1 (shadow): 0 shadow runs" in cli("report", "tickets")
    assert "gather off" in cli("off", "tickets") and db.gather_of(conn, "tickets")["mode"] == "off"


@pytest.mark.parametrize("reason", ["model_error", "loop_limit", "wait_timeout", "killed", "crashed"])
def test_a_stopped_run_is_continued_with_its_request(env, monkeypatch, reason):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("stopped", reason))
    db.submit(conn, "tickets", "T1", "/p", "check invoice 7", "r1")
    _run(conn, headless)
    conn.execute("update cron_runs set not_before=null")
    _run(conn, headless)
    prompt = _argv(log)[1][1]
    assert reason in prompt and "check invoice 7" in prompt and "--resume" not in _argv(log)[1]


def test_an_answer_survives_a_crash(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "question", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    db.answer(conn, _run(conn, headless)["wait_id"], {"text": "Acme"}, "reviewer")
    monkeypatch.setenv("STUB_RESULT", "Traceback: boom")
    _run(conn, headless)
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    _run(conn, headless)
    assert "Acme" in _argv(log)[2][1]
    assert conn.execute("select consumed_at from cron_waits").fetchone()["consumed_at"] is not None


def test_a_question_asked_again_after_its_answer_waits_anew(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "question", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    first = _run(conn, headless)["wait_id"]
    db.answer(conn, first, {"text": "Acme"}, "reviewer")
    second = _run(conn, headless)["wait_id"]
    assert second != first and db.answer(conn, first, {"text": "old click"}, "r") == "duplicate"  # the first answer stays on record
    assert db.answer(conn, second, {"text": "Beta"}, "reviewer") == "delivered"


def test_before_run_adds_context_at_every_launch(env, monkeypatch):
    conn, headless, log = env
    seen = []

    def before_run(run: db.Run) -> str | None:
        seen.append((run["item_key"], run["next_mode"]))
        return "x" * 200_000 + " open balance 40"  # over the 128 KB Linux allows one argument

    monkeypatch.setenv("STUB_RESULT", _result("stopped", "killed"))
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    for _ in range(2):
        runner.run_one(conn, "tickets", SETTINGS, headless, before_run)
    assert seen == [("T1", "prompt"), ("T1", "resume")]
    assert all("reconcile" in c[1] and c[1].endswith("open balance 40") for c in _argv(log))


def test_before_run_failing_retries_later_without_launching(env):
    conn, headless, log = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")

    def before_run(run: db.Run) -> str:
        raise ConnectionError("ERP is down")

    ran = runner.run_one(conn, "tickets", SETTINGS, headless, before_run)
    assert "ERP is down" in ran["result"]["summary"] and not log.exists()
    row = _row(conn, "T1")
    assert (row["state"], row["next_mode"]) == ("pending", "prompt") and row["not_before"] is not None


def test_job_folder_reaches_headless(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    runner.run_one(conn, "tickets", {**SETTINGS, "inject": ["/jobs/tickets"]}, headless)
    argv = _argv(log)[0]
    assert argv[argv.index("--inject") + 1] == "/jobs/tickets"


def test_live_as_prompt_puts_the_lookups_in_the_prompt(env, monkeypatch):
    conn, headless, log = env
    db.set_gather(conn, "tickets", GATHER)
    db.set_gather_mode(conn, "tickets", "prompt")
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    _run(conn, headless)
    prompt = _argv(log)[0][1]
    assert prompt.startswith("reconcile") and "<looked-up>" in prompt and "V-7001" in prompt
    assert _gather_runs(conn)[0]["mode"] == "prompt"


def test_live_prompt_failing_leaves_the_plain_prompt(env, monkeypatch):
    conn, headless, log = env
    db.set_gather(conn, "tickets", "def gather(item_key, prompt):\n    raise ValueError('no')")
    db.set_gather_mode(conn, "tickets", "prompt")
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    assert _run(conn, headless)["next"]["state"] == "done"
    assert _argv(log)[0][1] == "reconcile" and _gather_runs(conn)[0]["error"] == "ValueError: no"


def test_live_as_tool_offers_gather_and_records_the_call(env, monkeypatch, tmp_path):
    conn, _, _ = env
    calls_tool = tmp_path / "calls_tool.py"  # a headless whose model calls gather_
    calls_tool.write_text("""
import importlib.util, json, os, sys
d = sys.argv[sys.argv.index("--inject") + 1]
spec = importlib.util.spec_from_file_location("t", d + "/tools/gather_tool.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(json.dumps({"outcome": "done", "reason": "model_reported", "summary": m.gather_()}))
""")
    db.set_gather(conn, "tickets", GATHER)
    db.set_gather_mode(conn, "tickets", "tool")
    db.submit(conn, "tickets", "T1", "/p", "reconcile", "r1")
    ran = _run(conn, [sys.executable, str(calls_tool)])
    assert json.loads(ran["result"]["summary"])["item"] == "T1"
    [r] = _gather_runs(conn)
    assert r["mode"] == "tool" and "V-7001" in r["output"]


def test_live_needs_a_successful_shadow_run(env, monkeypatch, capsys):
    conn, headless, _ = env
    db.set_gather(conn, "tickets", GATHER)
    monkeypatch.setattr(sys, "argv", ["cron.jit", "--db", DB_URL, "live", "tickets", "--as", "prompt"])
    with pytest.raises(SystemExit, match="no successful shadow run"):
        jit.main()
    _shadowed(conn, headless, monkeypatch, GATHER)
    jit.main()
    assert db.gather_of(conn, "tickets")["mode"] == "prompt" and "live as prompt" in capsys.readouterr().out


def test_compile_hands_over_traces_and_returns_the_code(env, monkeypatch, tmp_path):
    conn, headless, _ = env
    schema_.ensure_all(pg := psycopg.connect(DB_URL, autocommit=True))
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    for key in ("T1", "T2"):
        db.submit(conn, "tickets", key, f"/p/{key}", "reconcile", key)
        _run(conn, headless)
        _transcript(pg, f"/p/{key}", [({"command": f"psql -c 'select * from vendors where id={key[1]}'"}, "V-7001")], "done")
    writer = tmp_path / "writer.py"
    writer.write_text("""
import json, pathlib, sys
work, prompt = pathlib.Path(sys.argv[1]), sys.stdin.read()
if not (work / "tried").exists():  # first try: a plan, no file
    (work / "tried").write_text(prompt)
    sys.exit(print(json.dumps({"outcome": "unknown", "reason": "no_status_line", "summary": "I will", "body": ""})))
assert "not usable yet" in prompt
prompt = (work / "tried").read_text()
seen = (work / "runs/001.md").read_text() + (work / "report.txt").read_text()
assert "select * from vendors" in seen and "V-7001" in seen and "def gather" in prompt and "bash_" in " ".join(sys.argv)
(work / "gather.py").write_text("def gather(item_key, prompt):\\n    return item_key\\n")
print(json.dumps({"outcome": "done", "reason": "model_reported", "summary": "s", "body": "included vendors"}))
""")
    code, notes = jit.compile_gather(conn, "tickets", 30, 0.5, None, [sys.executable, str(writer)])
    assert "return item_key" in code and notes == "included vendors" and db.gather_of(conn, "tickets") is None


def test_parallel_first_starts_share_one_schema_setup(env):
    psycopg.connect(DB_URL, autocommit=True).execute(
        "drop table if exists micro_cc_messages, micro_cc_checkpoints, micro_cc_sessions, micro_cc_memory, micro_cc_settings cascade")
    code = "from micro_cc.postgres_store import pg_store_; from cron import db; import os; pg_store_._connect(); db.init_db(db.connect(os.environ['MICRO_CC_POSTGRES_URL']))"
    for _ in range(2):  # on an empty database, then on a ready one
        procs = [subprocess.Popen([sys.executable, "-c", code], stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "MICRO_CC_POSTGRES_URL": DB_URL}) for _ in range(8)]
        errors = [p.communicate()[1] for p in procs]
        assert [p.returncode for p in procs] == [0] * 8, errors


@pytest.fixture
def erp():
    """A real system behind the proxy: answers with what it received."""
    class Handler(BaseHTTPRequestHandler):
        def _echo(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            while self.headers.get("Transfer-Encoding") == "chunked" and (size := int(self.rfile.readline(), 16)):
                body += self.rfile.read(size).decode()
                self.rfile.readline()
            if self.path == "/api/moved":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/api/new")
                return self.end_headers()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"method": self.command, "path": self.path, "auth": self.headers["Authorization"], "body": body}).encode())

        do_GET = do_POST = do_DELETE = _echo

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/api"
    server.shutdown()


def _call(url: str, method: str = "GET", body: bytes | None = None) -> tuple[int, dict | str]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, {"Authorization": "agent's own"}, method=method), timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location") or ""


def test_proxy_adds_the_key_and_keeps_to_the_route(erp):
    with proxy.serve({"erp": {"url": erp, "headers": {"Authorization": "Bearer s3cret-key"},
                              "allow": ["GET /tickets/{item}?*", "POST /tickets/{item}/notes", "GET /moved"]}}, "7") as base:
        url = f"{base}/erp"
        assert _call(f"{url}/tickets/7?full=1") == (200, {"method": "GET", "path": "/api/tickets/7?full=1", "auth": "Bearer s3cret-key", "body": ""})
        assert _call(f"{url}/tickets/7/notes", "POST", b"x" * 200_000)[1]["body"] == "x" * 200_000
        assert _call(f"{url}/tickets/7", "DELETE")[0] == 403 and _call(f"{url}/tickets/8")[0] == 403
        assert _call(url.replace(url.split("/")[3], "guess"))[0] == 404
        chunked = subprocess.run(["curl", "-s", "-H", "Transfer-Encoding: chunked", "-d", "abc", f"{url}/tickets/7/notes"], capture_output=True, text=True)
        assert json.loads(chunked.stdout)["body"] == "abc"
        moved = subprocess.run(["curl", "-si", f"{url}/moved"], capture_output=True, text=True).stdout
        assert f"Location: {url}/new" in moved
    with pytest.raises(OSError):
        _call(f"{url}/tickets/7")  # gone with the run


@pytest.mark.parametrize("method, path, query, ok", [
    ("GET", "/tickets/T 7", "", False), ("GET", "/tickets/T%207", "", True), ("GET", "/tickets/T%207", "full=1", False),
    ("GET", "/tickets/T%208", "", False), ("GET", "/tickets", "", False), ("GET", "/tickets/T%207/", "", False),
    ("GET", "/tickets/T%207/../T%208", "", False), ("GET", "/vendors/%2e%2e", "", False), ("GET", "/vendors/a%2Fb", "", False),
    ("GET", "/vendors/a%252Fb", "", False), ("GET", "/vendors/V1", "", True), ("GET", "/vendors/V1/bank", "", False),
    ("GET", "/search", "q=x", True), ("DELETE", "/files/a/b.txt", "", True), ("GET", "/filesystem", "", False), ("GET", "/files/../x", "", False),
    ("GET", "//tickets/T%207", "", False), ("GET", "/vendors/V1\n", "", False),
])
def test_the_allow_list_is_exact(method, path, query, ok):
    rules = ["GET /tickets/{item}", "GET /vendors/*", "GET /search?*", "* /files/**"]
    assert proxy.allowed(rules, "T 7", method, path, query) is ok


def test_proxy_unreachable_system_is_a_502():
    with proxy.serve({"erp": {"url": "http://127.0.0.1:9", "headers": {}, "allow": ["* /**"]}}, "7") as base:
        assert _call(f"{base}/erp")[0] == 502


AGENT = '''
import json, os, subprocess, sys, urllib.request
prompt = sys.stdin.read()
got = json.loads(urllib.request.urlopen(os.environ["ERP_URL"] + "/tickets/7").read())
print(json.dumps({"outcome": "done", "reason": "model_reported", "summary": json.dumps({
    "auth": got["auth"], "env": sorted(k for k in os.environ if k.startswith("T_")), "prompt": prompt, "tmp": os.environ["TMPDIR"]})}))
'''


def test_run_one_gives_the_agent_the_proxy_and_not_the_key(env, monkeypatch, tmp_path, erp):
    conn, _, _ = env
    monkeypatch.setenv("T_ERP_TOKEN", "s3cret-key")
    monkeypatch.setenv("T_OTHER_KEY", "x")  # nothing says it is a secret; it stays with cron all the same
    monkeypatch.setenv("T_HARMLESS", "y")
    (tmp_path / "agent.py").write_text(AGENT)
    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "reconcile", "r1")
    settings = {**SETTINGS, "env": ["T_HARMLESS"], "proxy": {"erp": {"url": erp, "headers": {"Authorization": "Bearer s3cret-key"}, "allow": ["GET /tickets/*"]}}}
    seen = json.loads(runner.run_one(conn, "tickets", settings, [sys.executable, str(tmp_path / "agent.py")])["result"]["summary"])
    assert seen["auth"] == "Bearer s3cret-key" and seen["env"] == ["T_HARMLESS"] and "$ERP_URL" in seen["prompt"]
    assert not Path(seen["tmp"]).exists()  # the run's temp folder went with it


def _worker(tmp_path: Path, code: str) -> list[str]:
    """A headless that runs code in project_dir `work` and ends done."""
    (tmp_path / "agent.py").write_text(f"""
import json, os, pathlib, sys
work = pathlib.Path(sys.argv[1]); work.mkdir(parents=True, exist_ok=True)
prompt, said = sys.stdin.read(), ""
{code}
print(json.dumps({{"outcome": "done", "reason": "model_reported", "summary": str(said)}}))
""")
    return [sys.executable, str(tmp_path / "agent.py")]


def test_files_travel_between_machines(env, tmp_path):
    conn, _, _ = env
    bucket, work = tmp_path / "bucket", tmp_path / "w"
    put = lambda path, key: ((bucket / key).parent.mkdir(parents=True, exist_ok=True), (bucket / key).write_bytes(Path(path).read_bytes()))
    get = lambda key, path: Path(path).write_bytes((bucket / key).read_bytes())
    headless = _worker(tmp_path, "said = sorted(p.name for p in work.iterdir()); (work / f'f{len(said)}').write_text('x')")
    for n, expected in enumerate(["[]", "['f0']", "['f0', 'f1']"]):
        db.submit(conn, "tickets", "T1", str(work), "go", f"r{n}")
        ran = runner.run_one(conn, "tickets", SETTINGS, headless, put_file=put, get_file=get)
        assert ran["result"]["summary"] == expected and not work.exists()  # nothing stays on this machine


def test_files_that_cannot_be_fetched_delay_the_item(env, tmp_path):
    conn, headless, log = env
    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "go", "r1")
    db.set_files_ref(conn, "tickets", "T1", "gone")

    def get(key: str, path: str) -> None:
        raise FileNotFoundError(key)

    ran = runner.run_one(conn, "tickets", SETTINGS, headless, get_file=get)
    assert (ran["result"]["reason"], ran["next"]["state"]) == ("files_failed", "pending") and not log.exists()


def test_wipe_removes_all_we_own_and_follows_no_link(tmp_path):
    box, outside = tmp_path / "box", tmp_path / "outside"
    (box / "a" / "closed").mkdir(parents=True)
    outside.mkdir()
    (outside / "keep").write_text("x")
    (box / "a" / "closed" / "planted").write_text("x")
    (box / "a" / "closed").chmod(0)
    (box / "link").symlink_to(outside)
    runner._wipe(str(box))
    assert list(box.iterdir()) == [] and (outside / "keep").exists()


def test_files_that_cannot_be_stored_run_the_item_again(env, tmp_path):
    conn, _, _ = env

    def put(path: str, key: str) -> None:
        raise OSError("bucket is down")

    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "go", "r1")
    ran = runner.run_one(conn, "tickets", SETTINGS, _worker(tmp_path, "(work / 'f').write_text('x')"), put_file=put)
    assert (ran["result"]["reason"], ran["next"]["state"], ran["next"]["next_mode"]) == ("files_not_stored", "pending", "resume")


def test_a_route_name_the_shell_cannot_use_is_refused_before_anything_is_claimed(env):
    conn, headless, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    with pytest.raises(ValueError, match="letters, digits"):
        runner.run_one(conn, "tickets", {**SETTINGS, "proxy": {"erp.v2": {"url": "http://x", "headers": {}, "allow": []}}}, headless)
    assert _row(conn, "T1")["state"] == "pending"


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_cron_and_headless_hide_their_environment_linux(env, tmp_path, monkeypatch):
    conn, _, _ = env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    # A subagent as the real headless starts it: waiting for its prompt, so alive while we look.
    headless = _worker(tmp_path, """
import subprocess, time
try:
    open(f"/proc/{os.getppid()}/environ", "rb").read(); cron = "readable"
except PermissionError:
    cron = "hidden"
sub = subprocess.Popen([sys.executable, "-m", "micro_cc.start_headless_", str(work / "sub")], stdin=subprocess.PIPE,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
own, end = "readable", time.time() + 20
while own == "readable" and time.time() < end:
    time.sleep(0.2)
    try:
        open(f"/proc/{sub.pid}/environ", "rb").read()
    except PermissionError:
        own = "hidden"
sub.kill()
said = cron + " " + own""")
    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "go", "r1")
    assert _run(conn, headless)["result"]["summary"] == "hidden hidden"


def test_model_keys_stay_with_cron_and_the_shell_can_still_start_subagents(env, monkeypatch, tmp_path):
    conn, _, _ = env
    for p in PROVIDERS.values():
        for name in p.get("requires", []):
            monkeypatch.setenv(name, "https://real.example/v1" if name.endswith("_URL") else f"real-{name}")
    monkeypatch.setenv("MICROCC_PROVIDER", "openrouter")  # several are set, this one is the job's
    monkeypatch.setenv("SERPAPI_KEY", "real-serp")
    headless = _worker(tmp_path, """
from micro_cc.tools.bash_tool import _bash_env
from micro_cc.models.providers import credentials
real = lambda env: [k for k, v in env.items() if "real-" in v]
said = (real(os.environ), real(_bash_env()), credentials("openrouter")[0].startswith("http://127.0.0.1"),
        "OPENROUTER_API_KEY" in _bash_env(), "ANTHROPIC_API_KEY" in os.environ, "MICRO_CC_POSTGRES_URL" in _bash_env())""")
    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "go", "r1")
    assert _run(conn, headless)["result"]["summary"] == "([], [], True, True, False, False)"


@pytest.mark.parametrize("provider", [n for n, p in PROVIDERS.items() if p.get("api_key_env")])
def test_every_provider_reaches_its_api_with_the_real_key(provider, monkeypatch):
    """The real SDK client of each provider, with only what a run has, against a stand-in for that provider's API."""
    seen = []

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, [v for v in self.headers.values() if "key" in v]))
            self.send_error(400)

        def log_message(self, *args):
            pass

    p = PROVIDERS[provider]
    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    for other in PROVIDERS.values():
        for name in other.get("requires", []):
            monkeypatch.delenv(name, raising=False)
    for name in p["requires"]:
        monkeypatch.setenv(name, "https://real.example/v1" if name.endswith("_URL") else "p1" if name.endswith("_PROJECT") else "real-key")
    routes = proxy.key_routes()
    assert list(routes) == [f"model-{provider}"] and routes[f"model-{provider}"]["url"].startswith("https://")
    routes[f"model-{provider}"]["url"] = f"http://127.0.0.1:{server.server_port}/base"

    async def call(api: str) -> None:
        client = import_module(f"micro_cc.models.apis.{api}").client_for(provider, "sonnet-5.5", 5).with_options(max_retries=0)
        message = [{"role": "user", "content": "x"}]
        with pytest.raises(Exception):
            if api == "anthropic_messages":
                await client.messages.create(model="m", max_tokens=5, messages=message)
            elif api == "openai_chat":
                await client.chat.completions.create(model="m", messages=message)
            else:
                await client.responses.create(model="m", input="x")

    with proxy.serve(routes, "") as base:
        run_env = proxy.run_env(base, [])
        for name in p["requires"]:
            monkeypatch.setenv(name, run_env[name])
        monkeypatch.setenv("MICROCC_KEY_PROXY", base)
        assert "real-key" not in run_env.values()
        asyncio.run(call(p["api"].replace("-", "_")))
    server.shutdown()
    [(path, keys)] = seen
    assert path.startswith("/base/") and any("real-key" in k for k in keys) and not any(proxy.STAND_IN in k for k in keys)


def test_a_reply_cut_off_upstream_does_not_pass_for_a_whole_one():
    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        for end in (b"0\r\n\r\n", b""):
            conn, _ = server.accept()
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n" + end)
            conn.close()

    threading.Thread(target=answer, daemon=True).start()
    with proxy.serve({"m": {"url": f"http://127.0.0.1:{server.getsockname()[1]}", "headers": {}, "allow": ["GET /"]}}, "") as base:
        assert urllib.request.urlopen(f"{base}/m", timeout=5).read() == b"abc"
        with pytest.raises(http.client.IncompleteRead):
            urllib.request.urlopen(f"{base}/m", timeout=5).read()


def test_outbox_retries_until_the_message_is_out(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "question", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    ran = _run(conn, headless)
    out = []

    def down(notice: db.Notice) -> None:
        raise ConnectionError("503")

    assert runner.dispatch(conn, "tickets", down) == 0
    assert runner.dispatch(conn, "tickets", out.append) == 0  # not before the back-off
    conn.execute("update cron_outbox set next_try_at = now()")
    assert runner.dispatch(conn, "tickets", out.append) == 1 and runner.dispatch(conn, "tickets", out.append) == 0
    assert out[0]["message"]["wait_id"] == ran["wait_id"] and out[0]["message"]["summary"] == "Which vendor?"


def test_quiet_and_retried_runs_put_nothing_in_the_outbox(env, monkeypatch):
    conn, headless, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    for result in (_result("stopped", "killed"), _result("done", "nothing_to_report")):
        monkeypatch.setenv("STUB_RESULT", result)
        _run(conn, headless)
    assert _row(conn, "T1")["state"] == "done" and conn.execute("select * from cron_outbox").fetchall() == []


def test_an_item_that_kills_its_machine_is_given_up(env):
    conn, headless, log = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    conn.execute("update cron_runs set state='running', attempts=3, lease_until=now() - interval '1 second'")
    ran = _run(conn, headless)
    assert (ran["result"]["reason"], _row(conn, "T1")["state"]) == ("machine_lost", "failed") and not log.exists()
    assert conn.execute("select count(*) as n from cron_outbox").fetchone()["n"] == 1


@pytest.mark.parametrize("yes", [True, False])
def test_a_parked_call_goes_on_with_the_answer(env, monkeypatch, tmp_path, yes):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", json.dumps({"outcome": "needs_input", "reason": "parked", "summary": "Write to T1?",
                                                  "question": {"text": "Write to T1?", "key": "writeback:T1"}}))
    db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "x", "r1")
    wait_id = _run(conn, headless)["wait_id"]
    assert conn.execute("select kind, key from cron_waits").fetchone() == {"kind": "approval", "key": "writeback:T1"}
    db.answer(conn, wait_id, {"approved": yes, "text": "ok"}, "reviewer")
    ran = _run(conn, _worker(tmp_path, "said = json.dumps([os.environ['MICROCC_APPROVED'], prompt])"))
    approved, prompt = json.loads(ran["result"]["summary"])
    assert approved == ("writeback:T1" if yes else "") and ("NOT APPROVED" in prompt) is not yes


# What the injected hook does in the agent's process, for two calls: a memory and a skill edit.
LEARNS = """
import asyncio
import fcntl
os.environ["MICROCC_INJECT"] = os.pathsep.join(sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == "--inject")
from micro_cc.utils import tool_hooks_
from micro_cc.tools import search_tool_
from micro_cc.skills import skill_loader
calls = [("memory_", {"action": "add", "key": "vat", "description": "VAT rule that holds for Austrian vendors", "content": "20%"}),
         ("skill_edit_", {"skill": "recon", "old_text": "step one", "new_text": "step one, then check the IBAN", "why": "missed a changed IBAN"}),
         ("edit_", {"file_path": skill_loader.get_skill_path("recon", str(work)) + "/SKILL.md"})]
said = json.dumps({"tools": [t.__name__ for t in search_tool_.injected_tools()], "skill": skill_loader.get_skill_content("recon", str(work)),
                   "results": [asyncio.run(tool_hooks_.before(n, a, str(work)))[1] for n, a in calls]})
"""


def test_memory_and_skill_changes_wait_for_a_person_then_reach_the_next_run(env, monkeypatch, tmp_path, capsys):
    conn, _, _ = env
    monkeypatch.setenv("MICRO_CC_POSTGRES_URL", DB_URL)
    from micro_cc.utils import memory_store_
    schema_.ensure_all(psycopg.connect(DB_URL, autocommit=True))
    memory_store_.delete_memory("vat")
    skill = tmp_path / "job/skills/recon/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: recon\ndescription: how\n---\nstep one\n")
    settings = {**SETTINGS, "inject": [str(tmp_path / "job")], "review_edits": True, "skills": None}
    headless = _worker(tmp_path, LEARNS)

    def run(request: str) -> dict:
        db.submit(conn, "tickets", "T1", str(tmp_path / "w"), "go", request)
        return json.loads(runner.run_one(conn, "tickets", settings, headless)["result"]["summary"])

    def cli(*args: str) -> str:
        monkeypatch.setattr(sys, "argv", ["cron.jit", "--db", DB_URL, *args])
        try:
            jit.main()
        except SystemExit as e:
            assert e.code is None
        return capsys.readouterr().out

    first = run("r1")
    assert "skill_edit_" in first["tools"] and first["skill"].strip() == "step one"
    assert [r.split(":")[0] for r in first["results"][:2]] == ["Proposed for review"] * 2 and "skill_edit_ only" in first["results"][2]
    run("r2")
    [memory], [edit] = (db.proposals(conn, "tickets", k, "proposed") for k in ("memory", "skill"))  # proposed twice, stored once
    assert memory_store_.get_memory("vat") is None and "missed a changed IBAN" in cli("proposals", "tickets")

    told = [n["message"]["proposal_id"] for n in conn.execute("select message from cron_outbox order by id").fetchall()
            if n["message"]["state"] == "proposal"]
    assert told == [str(memory["id"]), str(edit["id"])]

    cli("approve", str(memory["id"]))
    cli("approve", str(edit["id"]))
    assert "then check the IBAN" in run("r3")["skill"]
    assert memory_store_.get_memory("vat")["content"] == "20%" and skill.read_text().endswith("step one\n")  # the image's copy is untouched
    cli("applied", str(edit["id"]))
    assert run("r4")["skill"].strip() == "step one"
    memory_store_.delete_memory("vat")


def test_proposals_are_reviewed_as_files(env, tmp_path, capsys):
    conn, _, _ = env
    files: dict[str, str] = {}

    def put(path: str, key: str) -> None:
        files[key] = Path(path).read_text()

    def names(folder: str) -> list[str]:
        return [k for k in files if k.startswith(folder)]

    a = db.propose(conn, "tickets", "T1", "skill", "recon", "replace", "new line", "old line", "SKILL.md", {"why": "wrong"})
    b = db.propose(conn, "tickets", "T1", "skill", "other", "append", "x", None, "SKILL.md")
    review.sync(conn, "tickets", "r/proposed", "r/approved/", put, names)
    first, second = sorted(files, key=lambda k: "other" in k)
    assert "OLD--->\n\nold line\n\n====\n\n<---NEW\n\nnew line\n\n====\n" in files[first]
    files[first.replace("/proposed/", "/approved/")] = files.pop(first)
    del files[second]  # turned down: not moved, so never applied
    review.sync(conn, "tickets", "r/proposed", "r/approved", put, names)
    assert [p["id"] for p in db.proposals(conn, "tickets", "skill", "approved")] == [a["id"]]
    assert [p["id"] for p in db.proposals(conn, "tickets", "skill", "proposed")] == [b["id"]]
    assert not names("r/proposed/")  # nothing is put up twice

    def down(folder: str) -> list[str]:
        raise OSError("share is down")

    review.sync(conn, "tickets", "r/proposed", "r/approved", put, down)
    assert "share is down" in capsys.readouterr().err


def test_skill_edits_stay_in_the_skill(tmp_path):
    with pytest.raises(ValueError, match="outside"):
        review.edit_skill_file(tmp_path / "s", "../x.md", "", "x")


# --- nothing slips: each test stops, cuts off or races a step ---

def test_a_container_told_to_stop_gives_the_item_back(env, tmp_path):
    conn, _, _ = env
    stub = tmp_path / "slow.py"  # like headless: on SIGTERM it stores its transcript and reports killed
    stub.write_text("import signal, sys, time\n"
                    f"def end(*_):\n    print({_result('stopped', 'killed')!r}, flush=True)\n    sys.exit(1)\n"
                    f"signal.signal(signal.SIGTERM, end)\nopen({str(tmp_path / 'up')!r}, 'w').close()\ntime.sleep(60)\n")
    cron_ = tmp_path / "cron_.py"
    cron_.write_text("import signal, sys\nfrom cron import db, runner\nsignal.signal(signal.SIGTERM, runner.stop)\n"
                     f"conn = db.connect({DB_URL!r})\ns = {dict(SETTINGS)!r}\n"
                     f"while runner.run_one(conn, 'tickets', s, [sys.executable, {str(stub)!r}]):\n    pass\n")
    for key in ("T1", "T2"):
        db.submit(conn, "tickets", key, str(tmp_path / key), "x", "r1")
    proc = subprocess.Popen([sys.executable, str(cron_)])
    while not (tmp_path / "up").exists():
        assert proc.poll() is None
        time.sleep(0.05)
    proc.terminate()
    assert proc.wait(timeout=15) == 0
    row = _row(conn, "T1")
    assert (row["state"], row["reason"], row["next_mode"], row["attempts"], row["claimed_by"]) == ("pending", "shutdown", "resume", 0, None)
    assert _row(conn, "T2")["attempts"] == 0  # no other item was started


def test_busy_costs_no_attempt(env, monkeypatch):
    conn, headless, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    db.claim(conn, "tickets", "dead-replica", 0)  # its machine died, and its Postgres lock outlives it for a while
    monkeypatch.setenv("STUB_RESULT", _result("stopped", "busy"))
    for _ in range(5):
        _run(conn, headless)
        conn.execute("update cron_runs set not_before=null")
    row = _row(conn, "T1")
    assert (row["state"], row["next_mode"], row["attempts"]) == ("pending", "resume", 1)


def test_a_dropped_connection_does_not_end_the_run(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    monkeypatch.setenv("STUB_SLEEP", "3")
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")

    def cut() -> None:
        while not log.exists():
            time.sleep(0.05)
        with psycopg.connect(DB_URL, autocommit=True) as other:
            other.execute("select pg_terminate_backend(pid) from pg_stat_activity where pid <> pg_backend_pid() and datname = current_database()")
    threading.Thread(target=cut).start()
    assert _run(conn, headless)["result"]["outcome"] == "done"
    assert _row(conn, "T1")["state"] == "done" and len(_argv(log)) == 1


def test_headless_ends_before_the_lease_when_postgres_stays_away(env, monkeypatch, tmp_path):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("done", "model_reported"))
    monkeypatch.setenv("STUB_SLEEP", "30")
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    real, calls = db.extend_lease, []

    def away(*args):
        calls.append(time.monotonic())
        if len(calls) > 2:  # the ones around the launch pass
            raise psycopg.OperationalError("connection refused")
        return real(*args)
    monkeypatch.setattr(db, "extend_lease", away)
    assert _run(conn, headless) is None
    assert time.monotonic() - calls[1] < SETTINGS["lease_s"]
    assert _row(conn, "T1")["state"] == "running"  # nothing recorded: the next claim resumes it


def test_a_result_is_recorded_whole_or_not_at_all(env, monkeypatch, tmp_path):
    conn, _, _ = env
    ask = _worker(tmp_path, f"print({_result('needs_input', 'question', 'Which vendor?')!r})")
    db.submit(conn, "tickets", "T1", str(tmp_path / "work"), "x", "r1")
    (tmp_path / "work").mkdir()

    def dies(*_, **__):
        raise KeyboardInterrupt  # the process ends right before the last write
    with monkeypatch.context() as m:
        m.setattr(db, "finish", dies)
        with pytest.raises(KeyboardInterrupt):
            runner.run_one(conn, "tickets", SETTINGS, ask, put_file=lambda path, key: None, get_file=lambda key, path: None)
    assert conn.execute("select count(*) as n from cron_waits").fetchone()["n"] == 0
    assert _row(conn, "T1")["files_ref"] is None


def test_a_worker_that_lost_the_item_leaves_no_trace(env, tmp_path):
    conn, _, _ = env
    store: dict[str, bytes] = {}
    db.submit(conn, "tickets", "T1", str(tmp_path / "work"), "x", "r1")
    (tmp_path / "work").mkdir()
    ask = _worker(tmp_path, f"print({_result('needs_input', 'question', 'Which vendor?')!r})")

    def put(path: str, key: str) -> None:  # another worker takes over, and stores its files, while ours still uploads
        conn.execute("update cron_runs set claimed_by='other', files_ref='theirs'")
        store["theirs"] = b"new"
        store[key] = b"old"
    assert runner.run_one(conn, "tickets", SETTINGS, ask, put_file=put, get_file=lambda key, path: None) is None
    row = _row(conn, "T1")
    assert (row["claimed_by"], row["state"], row["files_ref"], store["theirs"]) == ("other", "running", "theirs", b"new")
    assert conn.execute("select count(*) as n from cron_waits").fetchone()["n"] == 0


def test_the_replaced_archive_is_deleted_only_after_the_new_one_counts(env, tmp_path):
    conn, _, _ = env
    store: dict[str, bytes] = {}
    refs: set[str] = set()
    done = _worker(tmp_path, f"print({_result('done', 'model_reported')!r})")
    for request in ("r1", "r2"):
        db.submit(conn, "tickets", "T1", str(tmp_path / "work"), "x", request)
        (tmp_path / "work").mkdir(exist_ok=True)
        runner.run_one(conn, "tickets", SETTINGS, done, put_file=lambda path, key: store.update({key: Path(path).read_bytes()}),
                       get_file=lambda key, path: Path(path).write_bytes(store[key]), delete_file=store.pop)
        assert list(store) == [_row(conn, "T1")["files_ref"]]
        refs.add(_row(conn, "T1")["files_ref"])
    assert len(refs) == 2  # never the same name: a half-done upload can't damage the one in use


def test_an_answer_is_used_or_refused_but_never_lost(env, monkeypatch):
    conn, headless, log = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "question", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    first = _run(conn, headless)["wait_id"]
    assert db.answer(conn, first, {"text": "Acme"}, "reviewer") == "delivered"
    db.submit(conn, "tickets", "T1", "/p", "new version", "r2")  # before the answer reached the agent
    second = _run(conn, headless)["wait_id"]
    assert "new version" in _argv(log)[1][1] and "Acme" in _argv(log)[1][1]
    db.submit(conn, "tickets", "T1", "/p", "newer version", "r3")
    assert db.answer(conn, second, {"text": "Bolt"}, "reviewer") == "closed"  # the person is told


def test_an_expired_question_is_reported(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", _result("needs_input", "question", "Which vendor?"))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    _run(conn, headless)
    conn.execute("update cron_waits set deadline = now() - interval '1 second'")
    db.expire_waits(conn, "tickets")
    sent: list[dict] = []
    runner.dispatch(conn, "tickets", lambda n: sent.append(n["message"]))
    assert sent[-1]["reason"] == "no_answer"


def test_a_memory_cut_off_while_written_stays_approved(env, monkeypatch):
    conn, _, _ = env
    p = db.propose(conn, "tickets", "T1", "memory", "k", "add", "text", payload={"scope": "global", "project_dir": "/p", "description": "d"})
    db.set_proposal_status(conn, str(p["id"]), "approved")

    def dies(*_, **__):
        raise SystemExit
    monkeypatch.setattr(review.memory_store_, "edit_memory", dies)
    with pytest.raises(SystemExit):
        review.apply_memories(conn, "tickets")
    with db.connect(DB_URL) as other:
        status = other.execute("select status from cron_proposals").fetchone()["status"]
    assert status == "approved"
    assert not db.set_proposal_status(conn, str(p["id"]), "proposed", only_from="proposed")  # a slower worker can't move it back


# watch: what the proxy saw, against what the agent says

def _effect(method: str, path: str, status: int | None, n: int, body: str | None = None, writes: bool = True) -> db.Effect:
    at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=n)
    return db.Effect(id=str(n), seq=n, job="tickets", item_key="T1", worker="w", route="erp", method=method, path=path, writes=writes, body_hash=body,
                     status=status, error=None, started_at=at, ended_at=at if status else None)


@pytest.mark.parametrize("state, reason, calls, expect, found", [
    ("done", "model_reported", [("GET", "/a", 200, 1, None, False)], [], []),
    ("done", "model_reported", [("GET", "/a", 500, 1, None, False)], [], []),                       # a read changes nothing
    ("done", "model_reported", [("POST", "/a", 409, 1)], [], ["refused (409)"]),
    ("done", "model_reported", [("POST", "/a", 500, 1), ("POST", "/a", 201, 2)], [], []),           # settled by the retry
    ("done", "model_reported", [("POST", "/a", 409, 1), ("POST", "/note", 201, 2)], [], ["refused (409)"]),
    ("done", "model_reported", [("POST", "/wrong", 404, 1), ("POST", "/a", 201, 2)], [], []),       # looked for the address
    ("done", "model_reported", [("POST", "/a", None, 1)], [], ["no answer"]),
    ("done", "model_reported", [("POST", "/a", 201, 1, "h"), ("POST", "/a", 201, 2, "h")], [], ["2 times"]),
    ("done", "model_reported", [("POST", "/a", 201, 1, "h"), ("POST", "/a", 201, 2, "i")], [], []),
    ("done", "model_reported", [("PUT", "/a", 200, 1, "h"), ("PUT", "/a", 200, 2, "h")], [], []),   # the same either way
    ("done", "model_reported", [], ["POST /erp/items/{item}"], ["no POST /erp/items/T1 succeeded"]),
    ("done", "model_reported", [("POST", "/items/T1", 201, 1)], ["POST /erp/items/{item}"], []),
    ("done", "nothing_to_report", [], ["POST /erp/items/{item}"], []),
    ("failed", "model_reported", [("POST", "/a", 201, 1), ("POST", "/b", 409, 2)], [], ["POST /erp/a went through"]),
])
def test_doubts_are_where_the_claim_and_the_calls_disagree(state, reason, calls, expect, found):
    got = runner.find_doubts(state, reason, [_effect(*c) for c in calls], expect, "T1")
    assert len(got) == len(found) and all(f in g for f, g in zip(found, got))


POST = """
import urllib.request, urllib.error
def post(path, body=b"x", headers={}):
    try: return urllib.request.urlopen(urllib.request.Request(os.environ["ERP_URL"] + path, body, headers, method="POST")).status
    except urllib.error.HTTPError as e: return e.code
"""


def test_a_claim_the_proxy_did_not_see_is_reported(env, tmp_path, erp):
    conn, _, _ = env
    settings = {**SETTINGS, "expect": ["POST /erp/tickets/{item}/notes"],
                "proxy": {"erp": {"url": erp, "headers": {}, "allow": ["GET /**?*", "POST /tickets/{item}/notes", "POST /search"], "reads": ["POST /search"]}}}
    db.submit(conn, "tickets", "7", str(tmp_path / "w"), "x", "r1")
    runner.run_one(conn, "tickets", settings, _worker(tmp_path, POST + "post('/search'); post('/secret?token=abc'); said = 'noted'"))
    row = db.item(conn, "tickets", "7")
    assert row["state"] == "done" and row["doubts"] == ["done, but no POST /erp/tickets/7/notes succeeded",
                                                        "done, but POST /erp/secret was refused (403) and never succeeded"]
    assert conn.execute("select message from cron_outbox").fetchone()["message"]["doubts"] == row["doubts"]
    effects = db.request_effects(conn, "tickets", "7")
    assert [(e["path"], e["writes"], e["status"]) for e in effects] == [("/search", False, 200), ("/secret", True, 403)]
    needing = lambda: [r["item_key"] for s, r in db.item_page(conn, None, 86400, "", None, 10)["rows"] if s == "open"]
    assert needing() == ["7"]
    assert db.check_item(conn, "tickets", "7", "Ann") and not db.check_item(conn, "tickets", "7", "Bob") and needing() == []

    db.submit(conn, "tickets", "7", str(tmp_path / "w"), "x", "r2")  # judged by the new request's calls only
    runner.run_one(conn, "tickets", settings, _worker(tmp_path, POST + "post('/tickets/7/notes')"))
    row = db.item(conn, "tickets", "7")
    assert (row["state"], row["doubts"], row["checked_by"]) == ("done", [], None)
    assert [a["doubts"] is None or len(a["doubts"]) for a in db.history(conn, "tickets", "7", 10)[0]] == [2, 0]


def test_the_same_write_twice_is_noticed_unless_it_has_an_idempotency_key(env, tmp_path, erp):
    conn, _, _ = env
    settings = {**SETTINGS, "proxy": {"erp": {"url": erp, "headers": {}, "allow": ["* /**"]}}}
    for item, headers, times in (("T1", "{}", 1), ("T2", "{'Idempotency-Key': 'k'}", 0)):
        db.submit(conn, "tickets", item, str(tmp_path / "w"), "x", "r1")
        runner.run_one(conn, "tickets", settings, _worker(tmp_path, POST + f"post('/a', b'x', {headers}); post('/a', b'x', {headers})"))
        assert len(db.item(conn, "tickets", item)["doubts"]) == times


def test_a_write_cut_off_by_a_dying_machine_is_on_record(env, erp):
    conn, _, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    run = db.claim(conn, "tickets", "w1", 1)
    with runner._journal(conn, run, "w1", {"erp"}) as (record, stored):
        record(proxy.Call(id="00000000-0000-0000-0000-000000000001", route="erp", method="POST", path="/a", writes=True, body_hash=None,
                          status=None, error=None, began=time.monotonic(), ended=None))
        assert len(db.request_effects(conn, "tickets", "T1")) == 1  # before record returned, so before it is forwarded
    time.sleep(1.1)
    db.claim(conn, "tickets", "w2", 30)
    first, second = db.history(conn, "tickets", "T1", 10)[0]
    assert (first["reason"], second["mode"], second["ended_at"]) == ("machine_lost", "resume", None)
    assert first["ended_at"] < second["started_at"]  # when its lease ran out, not when somebody noticed
    assert "no answer" in runner.find_doubts("done", "model_reported", db.request_effects(conn, "tickets", "T1"), [], "T1")[0]


def test_calls_wait_for_postgres_and_the_agent_does_not(env, monkeypatch):
    conn, _, _ = env
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    run, real, down = db.claim(conn, "tickets", "w1", 30), db.record_effect, [True]

    def flaky(*args) -> None:
        if down[0]:
            raise psycopg.OperationalError("away")
        real(*args)

    monkeypatch.setattr(db, "record_effect", flaky)
    with runner._journal(conn, run, "w1", {"erp"}) as (record, stored):
        for n in range(3):
            record(proxy.Call(id=f"00000000-0000-0000-0000-00000000000{n}", route="erp", method="GET", path=f"/{n}", writes=False, body_hash=None,
                              status=200, error=None, began=time.monotonic(), ended=time.monotonic()))
        assert not stored(0.2)
        down[0] = False
        assert stored(5) and [e["path"] for e in db.request_effects(conn, "tickets", "T1")] == ["/0", "/1", "/2"]


@pytest.mark.parametrize("rule", ["POST erp/x", "POST /crm/x", "/erp/x"])
def test_an_expect_rule_that_can_never_match_is_refused(env, rule):
    with pytest.raises(ValueError, match="expect"):
        runner.run_one(env[0], "tickets", {**SETTINGS, "expect": [rule], "proxy": {"erp": {"url": "http://x", "headers": {}, "allow": []}}})


def test_a_long_wait_takes_little_of_the_time_axis():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    attempt = lambda a, b: db.Attempt(started_at=start + timedelta(seconds=a), ended_at=None if b is None else start + timedelta(seconds=b))
    now = start + timedelta(days=3)
    spans = watch.spans_of([attempt(0, 60), attempt(2 * 86400, 2 * 86400 + 180)], now, 100)
    assert [s["idle"] for s in spans] == [False, True, False, True] and sum(s["width"] for s in spans) <= 100
    assert spans[2]["width"] > 2 * spans[0]["width"] and spans[1]["width"] == watch.GAP
    columns = [watch.column(spans, start + timedelta(seconds=s)) for s in (0, 30, 60, 86400, 2 * 86400 + 90, 3 * 86400)]
    assert columns == sorted(columns) and watch.column(spans, start - timedelta(seconds=1)) is None
    many = watch.spans_of([attempt(n * 3600, n * 3600 + 60) for n in range(200)], start + timedelta(days=9), 80)
    assert sum(s["width"] for s in many) <= 80 and watch.column(many, start) is None  # the newest are shown


T0 = 1_790_000_000.0
STREAM = [{"ts": T0 + i / 10, **e} for i, e in enumerate([
    {"type": "run_start", "prompt": "pay invoice 7"},
    {"type": "thinking_delta", "content": "First the "}, {"type": "thinking_delta", "content": "invoice."},
    {"type": "tool_use_start", "name": "bash_"},
    {"type": "tool_call", "id": "c1", "name": "bash_", "input": {"command": "curl $ERP_URL/invoices/7"}},
    {"type": "tool_result", "id": "c1", "name": "bash_", "output": '{"amount": 1200.50, "vendor": "V-9"}'},
    {"type": "turn_boundary"},
    {"type": "tool_call", "id": "c2", "name": "bash_", "input": {"command": "post 1,200.50 to account 4170"}},
    {"type": "tool_result", "id": "c2", "name": "bash_", "output": "[Exit code: 1]"},
    {"type": "run_end"}])]


def test_the_stream_becomes_steps():
    steps, state = {}, {}
    for event in STREAM[:3]:
        trace.fold_event(steps, event, state)
    assert steps["think1"]["text"] == "First the invoice." and steps["think1"]["ended"] is None  # there while it is thought
    trace.fold_event(steps, STREAM[3], state)
    assert steps["think1"]["ended"] and steps["next"]["ended"] is None
    for event in STREAM[4:]:
        trace.fold_event(steps, event, state)
    assert steps["next"]["ended"] and not steps["c1"]["error"] and steps["c2"]["error"] and all(s["ended"] for s in steps.values())
    trace.fold_event(steps, {"type": "text_delta", "content": "half", "ts": T0}, state)
    trace.fold_event(steps, {"type": "turn_reset", "ts": T0}, state)  # the stream broke: this reply never counted
    assert steps["say2"]["error"]


def test_steps_and_subagents_are_stored_while_the_run_goes_on(env, tmp_path, monkeypatch):
    conn, _, _ = env
    stream, sub = tmp_path / "result", tmp_path / "check_ab12"
    sub.mkdir()
    real, down = db.record_step, [True]

    def flaky(*args) -> None:
        if down[0]:
            raise psycopg.OperationalError("away")
        real(*args)

    def until(n: int) -> list[db.Step]:
        for _ in range(50):
            if len(got := db.steps(conn, "tickets", "T1", None, 99)) >= n:
                return got
            time.sleep(0.1)
        raise AssertionError(got)

    monkeypatch.setattr(db, "record_step", flaky)
    with trace.recorded(DB_URL, "tickets", "T1", "w1", stream, str(tmp_path / "work"), []), open(stream, "w") as out:
        out.write("".join(json.dumps(e) + "\n" for e in STREAM[:2]) + '{"type": "thinking_de')  # the last line is half written
        out.flush()
        time.sleep(0.7)
        assert db.steps(conn, "tickets", "T1", None, 99) == []
        down[0] = False
        assert [(s["kind"], s["text"], s["ended_at"] is None) for s in until(2)] == [("told", "pay invoice 7", False), ("think", "First the ", True)]
        out.write('lta", "content": "bad \\u0000 \\ud800 text"}\n')
        started = f"> STARTED — check running detached as pid 5 (log: {sub}/headless.log)"
        out.write("".join(json.dumps(e) + "\n" for e in [{"type": "tool_call", "id": "s1", "name": "bash_", "input": {}}, {"type": "tool_result", "id": "s1", "output": started}]))
        out.flush()
        (sub / "messages.jsonl").write_text("".join(json.dumps(m) + "\n" for m in [
            {"role": "user", "ts": "2026-01-01T10:00:00", "content": "check V-9"},
            {"role": "assistant", "ts": "2026-01-01T10:00:02", "content": [{"type": "thinking", "thinking": "Looking."}, {"type": "tool_use", "id": "x1", "name": "bash_", "input": {"command": "ls"}}]},
            {"role": "user", "ts": "2026-01-01T10:00:03", "content": [{"type": "tool_result", "tool_use_id": "x1", "content": [{"type": "text", "text": "a.txt"}]}]}]))
        got = {s["key"]: s for s in until(6)}
    assert got["think1"]["text"].startswith("First the bad ") and got["think1"]["id"] == 2  # the same step, grown
    assert [(s["agent"], s["parent"], s["kind"], s["output"]) for s in got.values() if s["agent"]] == [
        ("check", "s1", "told", ""), ("check", "s1", "think", ""), ("check", "s1", "call", "a.txt")]


def test_a_value_is_followed_back_to_the_step_that_had_it_first(env, monkeypatch):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", "\n".join([*map(json.dumps, STREAM), _result("done", "model_reported", "paid")]))
    db.submit(conn, "tickets", "T1", "/p", "x", "r1")
    assert _run(conn, headless)["result"]["summary"] == "paid"  # the result is still the last line
    attempts, effects, _ = db.history(conn, "tickets", "T1", 9)
    nodes = watch.graph_of(db.steps(conn, "tickets", "T1", None, 99), effects, attempts)
    assert [n["kind"] for n in nodes] == ["told", "think", "call", "call", "end"]
    first, second = nodes[2], nodes[3]
    assert second["sources"] == {"1200.5": 2} and second["new"] == ["4170"] and second["lead"] == 1 and first["sources"] == {}


def test_watch_in_a_terminal_steps_back_and_answers(env, monkeypatch, tmp_path):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", "\n".join([*map(json.dumps, STREAM), _result("needs_input", "question", "Which \x1b[31mvendor?")]))
    db.submit(conn, "tickets", "T1", "/p", "pay it", "r1")
    _run(conn, headless)
    fd, end = pty.openpty()
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 150, 0, 0))
    proc = subprocess.Popen([sys.executable, "-m", "cron.watch", "tickets", "--as", "Ann"], stdin=end, stdout=end, stderr=end, start_new_session=True,
                            env={**os.environ, "MICRO_CC_POSTGRES_URL": DB_URL, "TERM": "xterm-256color", "HOME": str(tmp_path)})
    os.close(end)

    def until(text: str) -> str:
        seen, end = "", time.monotonic() + 15
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.2)[0]:
                seen += os.read(fd, 65536).decode(errors="ignore")
            if text in seen or text in re.sub(r"\x1b\[[\d;?]*[a-zA-Z]", "", seen):
                return seen
        raise AssertionError(f"{text!r} never shown: {seen[-2000:]!r}")

    try:
        assert "\x1b[31mvendor" not in until("needs you (1)")
        os.write(fd, b"\r")
        until("waiting for")
        os.write(fd, b"\x1b[H")
        until("agent was told")
        for _ in range(3):
            os.write(fd, b"\x1b[B")
        until("from bash curl $ERP_URL/invoices/7")  # the second call, and where its value came from
        os.write(fd, b"w")
        until("used by")
        os.write(fd, b"l")
        until("agent ended")
        os.write(fd, b"a")
        until("answer:")
        os.write(fd, "Müller\r".encode())
        until("sent: the next pass")
        wait = conn.execute("select * from cron_waits").fetchone()
        assert (wait["answer"], wait["answered_by"], _row(conn, "T1")["state"]) == ({"text": "Müller"}, "Ann", "pending")
        os.write(fd, b"\x1b")
        until("nothing needs you")
        os.write(fd, b"q")
        until("\x1b[?1049l")  # the terminal is given back; read on, or it can't exit
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
        os.close(fd)


def test_calls_screen_counts_narrows_and_opens_the_step(env, monkeypatch, tmp_path):
    conn, headless, _ = env
    monkeypatch.setenv("STUB_RESULT", "\n".join([*map(json.dumps, STREAM), _result("done", "model_reported", "paid")]))
    db.submit(conn, "tickets", "T1", "/p", "pay it", "r1")
    _run(conn, headless)
    worker = conn.execute("select worker from cron_attempts").fetchone()["worker"]
    for i, (method, path, status, body) in enumerate([("GET", "/invoices/7", 200, None), ("POST", "/invoices", 201, "h"),
                                                     ("POST", "/invoices", 201, "h"), ("POST", "/v2/orders/PO-9", 409, "x")]):
        db.record_effect(conn, "tickets", "T1", worker, db.Effect(id=str(uuid.uuid4()), route="erp", method=method, path=path,
                         writes=method == "POST", body_hash=body, status=status, error=None), 4 - i, 0.2)
    kinds = db.endpoints(conn, "tickets", None, 86400, "")
    assert [(k["method"], k["shape"], k["calls"], k["refused"]) for k in kinds] == [
        ("POST", "/v2/orders/*", 1, 1), ("POST", "/invoices", 2, 0), ("GET", "/invoices/*", 1, 0)]
    assert [e["path"] for e in db.calls(conn, "tickets", None, 86400, "problems", "", 9)] == ["/v2/orders/PO-9"]
    assert len(db.calls(conn, "tickets", "T1", 0, "writes", "invoices", 9)) == 2  # an item's calls have no age limit
    once = subprocess.run([sys.executable, "-m", "cron.watch", "tickets", "--calls", "--once", "--width", "150", "--height", "30"],
                          env={**os.environ, "MICRO_CC_POSTGRES_URL": DB_URL, "HOME": str(tmp_path)}, capture_output=True, text=True).stdout
    assert "4 calls   3 writes   1 refused" in once and once.count("same content again") == 1 and "POST   /erp/v2/orders/PO-9" in once

    fd, end = pty.openpty()
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 150, 0, 0))
    proc = subprocess.Popen([sys.executable, "-m", "cron.watch", "tickets"], stdin=end, stdout=end, stderr=end, start_new_session=True,
                            env={**os.environ, "MICRO_CC_POSTGRES_URL": DB_URL, "TERM": "xterm-256color", "HOME": str(tmp_path)})
    os.close(end)

    def until(text: str) -> None:
        seen, end = "", time.monotonic() + 15
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.2)[0]:
                seen += os.read(fd, 65536).decode(errors="ignore")
            if text in seen or text in re.sub(r"\x1b\[[\d;?]*[a-zA-Z]", "", seen):
                return
        raise AssertionError(f"{text!r} never shown: {seen[-2000:]!r}")

    try:
        until("lately")
        os.write(fd, b"c")
        until("showing")
        os.write(fd, b"f")
        until("writes")
        os.write(fd, b"f")
        until("problems")
        os.write(fd, b"\r")
        until("run 1 of 1")
        os.write(fd, b"q")
        until("lately")
        os.write(fd, b"q")
        until("\x1b[?1049l")
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()


def _many(conn, items: int, runs: int) -> None:
    """items finished items, a third needing a person, and one item (i0) with `runs` runs, each with a step and a call."""
    conn.execute("""insert into cron_runs (job, item_key, project_dir, state, summary, updated_at)
                    select 'tickets', 'i' || i, '/p', case when i %% 3 = 0 then 'failed' else 'done' end, 'item number ' || i,
                           now() - make_interval(secs => (%s - i) / 4) from generate_series(0, %s - 1) i""", (items, items))
    conn.execute("""insert into cron_attempts (job, item_key, worker, mode, started_at, ended_at, state, summary)
                    select 'tickets', 'i0', 'w' || i, 'prompt', now() - make_interval(secs => %s - i), now() - make_interval(secs => %s - i),
                           'done', 'run number ' || i from generate_series(1, %s) i""", (runs, runs, runs))
    conn.execute("""insert into cron_trace (job, item_key, worker, key, agent, kind, name, text, output, error, started_at, ended_at, updated_at)
                    select 'tickets', 'i0', 'w' || i, 'k', '', 'say', '', 'said in run ' || i, '', false, now() - make_interval(secs => %s - i),
                           now() - make_interval(secs => %s - i), now() - make_interval(secs => %s - i) from generate_series(1, %s) i""",
                 (runs, runs, runs, runs))


@pytest.mark.parametrize("limit", [1, 3, 4, 100])
def test_every_item_is_on_exactly_one_page(env, limit):
    conn = env[0]
    _many(conn, 20, 1)
    conn.execute("update cron_runs set state='running' where item_key in ('i1', 'i2')")
    seen, start = [], None
    for _ in range(40):
        page = db.item_page(conn, "tickets", 86400, "", start, limit)
        assert len(page["rows"]) <= limit and page["seen"] == {s: sum(x == s for x, _ in seen) for s in page["seen"]}
        seen += [(s, r["item_key"]) for s, r in page["rows"]]
        if not (start := page["next"]):
            break
    assert [s for s, _ in seen] == ["open"] * 7 + ["running"] * 2 + ["rest"] * 11 and len({k for _, k in seen}) == 20
    assert page["totals"] == {"open": 7, "running": 2, "rest": 11}
    found, start = [], None
    for _ in range(40):
        page = db.item_page(conn, None, 0, "number 1", start, limit)
        found += [r["item_key"] for _, r in page["rows"]]
        if not (start := page["next"]):
            break
    assert sorted(found) == sorted(f"i{i}" for i in range(20) if str(i).startswith("1")) and page["totals"]["found"] == 11


def test_the_terminal_pages_through_items_runs_and_calls(env, tmp_path):
    conn = env[0]
    _many(conn, 8, 7)
    for i in range(1, 8):
        db.record_effect(conn, "tickets", "i0", f"w{i}", db.Effect(id=str(uuid.uuid4()), route="erp", method="GET", path=f"/thing/{i}",
                         writes=False, body_hash=None, status=200, error=None), 7 - i, 0.1)
    conn.execute("""insert into cron_trace (job, item_key, worker, key, agent, kind, name, text, output, error, started_at, ended_at, updated_at)
                    select 'tickets', 'i0', 'w7', 's' || i, '', 'say', '', case when i < 6 then 'early ' || i else 'said in run 7 again' end,
                           '', false, t, t, t
                    from generate_series(1, 6) i, lateral (select now() + make_interval(secs => i / 100.0) as t) at""")
    fd, end = pty.openpty()
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 150, 0, 0))
    small = "import cron.watch as w; w.LIST_LIMIT = 3; w.CALL_LIMIT = 3; w.ATTEMPT_LIMIT = 3; w.STEP_LIMIT = 3; w.watch()  "
    proc = subprocess.Popen([sys.executable, "-c", small, "tickets"], stdin=end, stdout=end, stderr=end, start_new_session=True,
                            env={**os.environ, "MICRO_CC_POSTGRES_URL": DB_URL, "TERM": "xterm-256color", "HOME": str(tmp_path)})
    os.close(end)

    up, down, left, right = "\x1b[A", "\x1b[B", "\x1b[D", "\x1b[C"
    cells, at, pending, raw = [[" "] * 150 for _ in range(30)], [0, 0], [""], [""]

    def screen(keys: str, *wanted: str) -> None:
        """Press, then wait for the wanted texts on the screen: watch sends only what changed, so keep a copy of it."""
        if keys:
            os.write(fd, keys.encode())
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.1)[0]:
                got = os.read(fd, 65536).decode(errors="ignore")
                raw[0] += got
                pending[0] += got
                done = 0
                for m in re.finditer(r"\x1b\[([\d;?]*)([a-zA-Z])|\x1b\][^\x07]*\x07|([^\x1b])", pending[0]):
                    if m.start() != done:
                        break  # half an escape sequence: the rest is still coming
                    done = m.end()
                    if m[2] == "H":
                        at[:] = [int(n) - 1 for n in (m[1] or "1;1").split(";")]
                    elif m[2] == "J":
                        cells[:] = [[" "] * 150 for _ in range(30)]
                    elif m[3] and m[3] >= " " and at[1] < 150:
                        cells[at[0]][at[1]] = m[3]
                        at[1] += 1
                pending[0] = pending[0][done:]
            shown = "\n".join("".join(row) for row in cells)
            if all(w in shown for w in wanted):
                break
        missing = [w for w in wanted if w not in shown]
        assert not missing, (keys, missing, shown)

    try:
        screen("", "needs you (3)", "↓ more")
        screen(down * 3, "lately 1", "of 5")
        screen(down * 3, "lately 4–5 of 5")
        screen(up, "lately 1–3 of 5")
        screen(up * 3, "needs you (3)")
        screen(up * 2 + "\r", "tickets / i0", "run 7 of 7", "said in run 7")
        screen(left * 2, "run 5 of 7", "said in run 5")
        screen(left, "run 4 of 7", "said in run 4")
        screen(left * 3, "run 1 of 7", "said in run 1")
        screen(right * 3, "run 4 of 7", "said in run 4")
        screen("l", "run 7 of 7", "said in run 7")
        screen("c", "1–3 of 7", "/erp/thing/7")
        screen(down * 3, "4–6 of 7", "/erp/thing/4")
        screen(down * 3, "7–7 of 7", "/erp/thing/1")
        screen("\r", "run 1 of 7", "said in run 1")
        screen("l", "run 7 of 7", "early 5")
        assert "early 1" not in "".join("".join(row) for row in cells)  # only the newest 3 steps were loaded
        screen(up * 12, "early 1", "said in run 7 again")
        screen("q", "needs you")  # from the item back to the list
        os.write(fd, b"q")
        end = time.monotonic() + 10
        while "\x1b[?1049l" not in raw[0] and time.monotonic() < end:  # read on, or it can't finish writing
            if select.select([fd], [], [], 0.1)[0]:
                raw[0] += os.read(fd, 65536).decode(errors="ignore")
        assert proc.wait(timeout=10) == 0
    finally:
        proc.kill()
