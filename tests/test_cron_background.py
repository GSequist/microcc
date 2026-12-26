"""What a run starts in the background is named to the next one: real headless and cron, a stand-in model, real Postgres."""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_answer_call import ASK, DONE, _sse

DB_URL = os.getenv("MICRO_CC_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not DB_URL, reason="set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
ROOT = Path(__file__).parent.parent

PASS = '''
import sys
from cron import db, runner
conn = db.connect(sys.argv[1])
db.init_db(conn)
runner.run_one(conn, sys.argv[2], runner.Settings(**runner.DEFAULT_SETTINGS | {"lease_s": 3, "wait_timeout_s": 60}))
'''


def _call(name: str, args: dict, n: int) -> list:
    return [{"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": name, "arguments": json.dumps(args),
             "status": "completed"}]


@pytest.fixture
def cron(tmp_path):
    """replies: the main agent's scripted turns; bodies: its requests. A subagent's model call never answers."""
    replies, bodies, release = [], [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if "SUBTASK" in body and "Check the order." not in body:
                release.wait(60)
                return
            bodies.append(body)
            time.sleep(1)  # a model takes a while: what headless did before asking is seen before the answer
            if replies:
                self.wfile.write(_sse(replies.pop(0)))
            else:
                release.wait(60)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**{k: v for k, v in os.environ.items() if k in ("LANG", "TMPDIR")},
           "PATH": os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]),
           "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT)]), "HOME": str(tmp_path), "MICRO_CC_POSTGRES_URL": DB_URL, "MICROCC_PROVIDER": "openai",
           "OPENAI_API_KEY": "not-a-key", "NO_PROXY": "127.0.0.1", "OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1"}
    job, project = f"bg-{os.getpid()}-{time.monotonic_ns()}", str(tmp_path / "work")

    def start() -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-c", PASS, DB_URL, job], env=env, start_new_session=True)

    from cron import db
    conn = db.connect(DB_URL)
    db.init_db(conn)
    db.submit(conn, job, "item", project, "Check the order.", "1")
    yield conn, job, project, replies, bodies, start
    release.set()
    server.shutdown()
    subprocess.run(["pkill", "-9", "-f", str(tmp_path)])


STARTS = [_call("bash_", {"command": "sleep 41 &", "description": "slow job"}, 1),
          _call("monitor_", {"action": "watch", "command": "tail -f /dev/null", "description": "order feed"}, 2),
          _call("bash_", {"command": "microcc-headless vendor-check 'SUBTASK: check the vendor' --model gpt-6.3-astra",
                          "description": "subagent"}, 3)]
NAMED = ("subagent: vendor-check", "job: sleep 41", "watch: order feed")


def _new_machine(project: str) -> None:
    """What the container does between runs: every process ends and micro-cc's local files are gone."""
    home = Path(project).parent
    subprocess.run(["pkill", "-9", "-f", str(home)])
    shutil.rmtree(home / ".micro-cc" / "projects")


def test_the_next_run_hears_what_stopped_with_the_last_one(cron):
    conn, job, project, replies, bodies, start = cron
    replies += [*STARTS, ASK]
    start().wait(60)
    run = conn.execute("select * from cron_runs where job=%s", (job,)).fetchone()
    assert run["state"] == "waiting", run
    assert sorted(b["kind"] for b in run["background"]) == ["job", "subagent", "watch"], run["background"]
    from cron import db
    db.answer(conn, str(db.open_question(conn, job, "item")["id"]), {"text": "B"}, "Ann")
    _new_machine(project)
    replies.append(DONE)
    start().wait(60)
    told = bodies[-1]
    assert all(name in told for name in NAMED), told[-2000:]
    assert conn.execute("select background from cron_runs where job=%s", (job,)).fetchone()["background"] == []


def test_after_a_dead_machine_too(cron):
    conn, job, project, replies, bodies, start = cron
    replies += STARTS  # then the model never answers: the run is at work when the machine dies
    first = start()
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        seen = conn.execute("select background from cron_runs where job=%s", (job,)).fetchone()["background"] or []
        if len(seen) == 3 and len(bodies) == 4:
            break
        time.sleep(0.2)
    assert len(seen) == 3, seen
    os.killpg(first.pid, signal.SIGKILL)  # cron and its headless, mid-run
    first.wait()
    _new_machine(project)
    time.sleep(4)  # the lease runs out
    replies.append(DONE)
    start().wait(60)
    told = bodies[-1]
    assert all(name in told for name in NAMED), told[-2000:]
    assert "Files and processes you left outside" in told


def test_only_proof_marks_work_finished(tmp_path):
    from cron import trace

    def left() -> list[str]:
        return sorted(b["what"] for b in found.values() if not b["done"])

    subagents = {"/w/read": {"status": "DONE", "closed": True, "notified": True}, "/w/unread": {"status": "DONE", "closed": True},
                 "/w/cut": {"status": "FAILED", "closed": True, "notified": True, "summary": "stopped by SIGTERM"}}
    (tmp_path / "tracked_subagents.json").write_text(json.dumps({"subagents": subagents}))
    jobs = tmp_path / "bgprocs.json"
    jobs.write_text(json.dumps({"jobs": {"1": {"command": "reported", "started_at": 1}, "2": {"command": "killed", "started_at": 1}}}))
    found: dict = {}
    filed: dict = {}
    trace.note_background(found, filed, 0, tmp_path)
    assert left() == ["cut", "killed", "reported", "unread"]
    jobs.write_text(json.dumps({"jobs": {"2": {"command": "killed", "started_at": 1}}}))
    trace.note_background(found, filed, 1, tmp_path)
    trace.note_background(found, filed, 2, tmp_path)  # the agent went on: it was told that one finished
    jobs.unlink()  # what headless does to the jobs it kills on the way out: nothing follows
    trace.note_background(found, filed, 2, tmp_path)
    trace.note_background(found, filed, 2, tmp_path)
    assert left() == ["cut", "killed", "unread"]


@pytest.mark.skipif(sys.platform != "linux", reason="needs /proc and a pid 1 of its own")
def test_a_finished_job_of_the_containers_runner_is_reaped(tmp_path):
    inner = f"""
import os, subprocess, sys, time
from cron import trace
assert os.getpid() == 1
ours = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
subprocess.run("sleep 0.2 & echo $! > {tmp_path}/pid", shell=True, start_new_session=True)
time.sleep(1)
job = int(open("{tmp_path}/pid").read())
os.kill(job, 0)
trace.reap_orphans()
try:
    os.kill(job, 0)
except ProcessLookupError:
    print("reaped", ours.wait())
"""
    p = subprocess.run(["unshare", "--user", "--map-root-user", "--pid", "--fork", "--mount-proc", sys.executable, "-c", inner],
                       capture_output=True, text=True)
    if "unshare" in p.stderr:
        pytest.skip("can't make a pid namespace here")
    assert p.stdout.strip() == "reaped 3", p.stderr


def test_an_older_list_survives_a_run_that_may_not_have_heard_it(cron):
    conn, job, project, replies, _, start = cron
    conn.execute("update cron_runs set background=%s where job=%s",
                 (json.dumps([{"kind": "job", "what": "from before", "done": False}]), job))
    replies += [_call("bash_", {"command": "sleep 42 &", "description": "slow job"}, 1)]
    first = start()
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        seen = conn.execute("select background from cron_runs where job=%s", (job,)).fetchone()["background"]
        if len(seen) == 2:
            break
        time.sleep(0.2)
    first.send_signal(signal.SIGKILL)
    first.wait()
    assert sorted(b["what"] for b in seen) == ["from before", "sleep 42"], seen


def test_work_that_finished_and_was_reported_is_not_named(cron):
    conn, job, _, replies, bodies, start = cron
    replies += [_call("bash_", {"command": "sleep 0.5 &", "description": "short job"}, 1),
                _call("monitor_", {"action": "watch", "command": "sleep 4", "description": "short watch"}, 2),
                _call("bash_", {"command": "sleep 2", "description": "work"}, 3),
                DONE,  # the run waits for the watch and tells the model it ended
                ASK]
    start().wait(60)
    run = conn.execute("select * from cron_runs where job=%s", (job,)).fetchone()
    assert run["state"] == "waiting" and "stream ended" in bodies[-1], run
    assert run["background"] == [], run["background"]
