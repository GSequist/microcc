"""micro_cc.cron against a real Postgres (MICRO_CC_TEST_POSTGRES_URL) with a stub headless that prints a scripted result."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from micro_cc.cron import db, runner

DB_URL = os.getenv("MICRO_CC_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL, reason="set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")

STUB = '''
import json, os, sys, time
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
time.sleep(float(os.environ.get("STUB_SLEEP", "0")))
print(os.environ["STUB_RESULT"])
'''
SETTINGS = runner.Settings(lease_s=3, max_attempts=3, max_loops=40, loop_resumes=1, skills=["docx"],
                           disallowed_tools=["memory_"], no_subagents=True, answer_deadline_s=None)


def _result(outcome: str, reason: str, summary: str = "s") -> str:
    return json.dumps({"status": "X", "outcome": outcome, "reason": reason, "decided_by": "harness",
                       "summary": summary, "body": "b", "question": None})


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    conn = db.connect(DB_URL)
    conn.execute("drop table if exists cron_waits, cron_proposals, cron_runs cascade")
    db.init_db(conn)
    stub = tmp_path / "stub.py"
    stub.write_text(STUB)
    log = tmp_path / "argv.log"
    monkeypatch.setenv("STUB_LOG", str(log))
    yield conn, [sys.executable, str(stub)], log
    conn.close()


def _run(conn, headless: list[str]) -> runner.Ran | None:
    return runner.run_one(conn, "tickets", SETTINGS, "w1", headless)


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
    assert "--resume" not in calls[0] and "--resume" in calls[1] and "--resume" in calls[2]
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
