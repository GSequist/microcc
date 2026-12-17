"""bash_ background jobs across a restart: a self-reload's execv hands them (and their pipes) to the new image, a dead
owner's jobs die by watchdog or at the next start, and every outcome reaches the model's next turn.
Real processes on a temp HOME; scripts run in subprocesses so execv and kill -9 hit them, not the test runner."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

SRC = os.path.join(os.path.dirname(__file__), "..", "src")
sys.path.insert(0, SRC)
sys.path.insert(0, os.path.dirname(__file__))

# Runs as a script: "start" promotes a job then reloads (execv) into "adopt", or dies like kill -9 ("crash").
SCRIPT = textwrap.dedent('''
    import asyncio, json, os, sys, time
    from micro_cc.tools import bash_tool as bt, monitor_store_
    bt.PROMOTE_AFTER_S = 1
    phase, pd = sys.argv[1], sys.argv[2]

    async def main():
        if phase in ("start", "crash"):
            out = await bt.bash_("for i in $(seq 1 15); do echo line$i; sleep 0.2; done; exit 3", "test job", project_dir=pd)
            pid = int(out.split("as PID ")[1].split(" ")[0])
            print(json.dumps({"pid": pid}), flush=True)
            if phase == "crash":
                os._exit(0)  # no cleanup ran: only the watchdog can end the job now
            bt.handoff_background()
            os.execv(sys.executable, [sys.executable, sys.argv[0], "adopt", pd])
        bt.adopt_background(pd)
        notes = monitor_store_.take_restart_notes()
        for _ in range(100):
            procs = bt.list_background_processes()
            if not procs:
                break
            await asyncio.sleep(0.1)
        print(json.dumps({"notes": notes, "status": bt.format_background_status(),
                          "jobs_file": os.path.exists(bt._jobs_file)}), flush=True)

    asyncio.run(main())
''')


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class BgRestartTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="mcc-bg-home-")
        self.pd = tempfile.mkdtemp(prefix="mcc-bg-proj-")
        self.script = os.path.join(tempfile.mkdtemp(), "bg_script.py")
        with open(self.script, "w") as f:
            f.write(SCRIPT)
        self.env = {**os.environ, "HOME": self.home, "PYTHONPATH": SRC}

    def run_script(self, phase: str) -> list:
        out = subprocess.run([sys.executable, self.script, phase, self.pd], env=self.env, capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]

    def test_self_reload_hands_the_job_and_its_pipe_to_the_new_image(self):
        started, adopted = self.run_script("start")
        self.assertIn(str(started["pid"]), " ".join(adopted["notes"]))  # the model is told it is tracked again
        self.assertIn("tracked again", " ".join(adopted["notes"]))
        self.assertIn(f"PID {started['pid']} finished", adopted["status"])  # finished after the reload...
        self.assertIn("exit 3", adopted["status"])  # ...with its exit code, reaped as our child
        log = adopted["status"].split("captured to ")[1].split(",")[0]
        self.assertIn("line15", open(log).read())  # written after execv: the pipe survived and kept draining
        self.assertFalse(adopted["jobs_file"])  # nothing tracked, nothing left on disk

    def test_owner_killed_takes_its_jobs_down(self):
        (started,) = self.run_script("crash")
        deadline = time.time() + 10
        while _alive(started["pid"]) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(_alive(started["pid"]), "the watchdog must kill a job whose owner died")

    def test_next_start_kills_a_dead_sessions_job_and_says_so(self):
        os.environ["HOME"] = self.home
        from micro_cc.tools import bash_tool as bt, monitor_store_
        from micro_cc.utils.msg_store_ import _get_storage_dir

        job = subprocess.Popen(["sleep", "4242"], start_new_session=True)
        stranger = subprocess.Popen(["sleep", "4343"], start_new_session=True)  # a reused id: not ours, never killed
        try:
            jobs = {str(job.pid): {"pgid": job.pid, "command": "sleep 4242", "cwd": self.pd, "output_path": "/x.log",
                                   "started_at": 0, "child": False},
                    str(stranger.pid): {"pgid": stranger.pid, "command": "make build", "cwd": self.pd,
                                        "output_path": "/y.log", "started_at": 0, "child": False}}
            (_get_storage_dir(self.pd) / "bgprocs.json").write_text(json.dumps({"owner": 999999999, "jobs": jobs}))
            monitor_store_.take_restart_notes()
            bt.adopt_background(self.pd)
            self.assertEqual(job.wait(timeout=5), -signal.SIGKILL)
            self.assertIsNone(stranger.poll())
            notes = monitor_store_.take_restart_notes()
            self.assertTrue(any(str(job.pid) in n and "was killed" in n for n in notes), notes)
            self.assertTrue(any(str(stranger.pid) in n and "had ended" in n for n in notes), notes)
            self.assertFalse((_get_storage_dir(self.pd) / "bgprocs.json").exists())
            self.assertEqual(bt._background_procs, {})
        finally:
            for p in (job, stranger):
                p.kill()
                p.wait()


class LoopNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_notes_reach_the_next_call(self):
        from micro_cc.tools import monitor_store_
        from test_use_tool_dispatcher import LoopCase, Scripted, final

        class Case(LoopCase):
            async def runTest(self):
                monitor_store_.note_restart("schedule_ abc (daily report) ended: it was session-only")
                model = Scripted(final("ok"))
                await self.run_loop(model, [])
                sent = json.dumps(model.inputs[0])
                assert "<restored-after-restart>" in sent and "schedule_ abc" in sent, sent
                assert monitor_store_.take_restart_notes() == []  # told once

        case = Case()
        case.setUp()
        try:
            await case.runTest()
        finally:
            case.doCleanups()


if __name__ == "__main__":
    unittest.main()
