"""bash_ background jobs: run_in_background, promotion of a slow command (also one with a long explicit timeout, killed at it), a short timeout still kills, the finish notice (exit code) and the idle wake turn.

Run directly:  python tests/test_bash_background.py
Temp HOME and project dir, real shell; no network.
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["HOME"] = tempfile.mkdtemp()
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from micro_cc.tools import bash_tool  # noqa: E402


class BashBackgroundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pd = tempfile.mkdtemp()
        self.addCleanup(bash_tool.kill_background_processes)

    async def finished(self) -> str:
        """Wait until every tracked job has exited; return the one-shot status notice."""
        for _ in range(100):
            if not bash_tool.list_background_processes():
                return bash_tool.format_background_status() or ""
            await asyncio.sleep(0.05)
        self.fail("background job never finished")

    async def test_run_in_background_returns_pid_at_once_and_logs_output(self):
        out = await asyncio.wait_for(bash_tool.bash_("sleep 0.3; echo bgdone", "job", project_dir=self.pd,
                                                     run_in_background=True), 2)
        self.assertIn("Started in the background as PID", out)
        log = out.split("(log: ")[1].split(")")[0]
        self.assertIn("finished", await self.finished())
        self.assertEqual(Path(log).read_text().strip(), "bgdone")

    async def test_slow_command_moves_to_background_with_output_so_far(self):
        with patch.object(bash_tool, "PROMOTE_AFTER_S", 0.3):
            out = await bash_tool.bash_("echo early; sleep 0.8; echo late", "job", project_dir=self.pd)
        self.assertIn("moved to the background as PID", out)
        self.assertIn("early", out)
        log = out.split("(log: ")[1].split(")")[0]
        self.assertIn("finished", await self.finished())
        self.assertEqual(Path(log).read_text().split(), ["early", "late"])

    async def test_explicit_timeout_still_kills(self):
        out = await bash_tool.bash_("sleep 5", "job", project_dir=self.pd, timeout=1)
        self.assertEqual(out, "[Command timed out after 1s]")
        self.assertEqual(bash_tool.list_background_processes(), [])

    async def test_long_explicit_timeout_still_returns_at_promotion_then_kills(self):
        with patch.object(bash_tool, "PROMOTE_AFTER_S", 0.3):
            out = await asyncio.wait_for(bash_tool.bash_("for i in 1 2 3 4 5 6 7 8 9 10; do sleep 0.5; done", "loop",
                                                         project_dir=self.pd, timeout=1), 2)
            self.assertIn("moved to the background as PID", out)
            self.assertIn("killed at the 1s timeout", out)
            await self.finished()

    async def test_background_job_does_not_move_the_session_cwd(self):
        sub = os.path.join(self.pd, "sub")
        os.mkdir(sub)
        await bash_tool.bash_(f"cd {sub}; sleep 0.2", "job", project_dir=self.pd, run_in_background=True)
        await self.finished()
        self.assertEqual(await bash_tool.bash_("pwd -P", "where", project_dir=self.pd), os.path.realpath(self.pd))

    async def test_promoted_result_says_it_will_be_notified_not_to_poll(self):
        with patch.object(bash_tool, "PROMOTE_AFTER_S", 0.2):
            out = await bash_tool.bash_("sleep 0.6", "job", project_dir=self.pd)
        self.assertIn("notified when it finishes, even after your turn ends", out)
        self.assertIn("don't poll", out)
        await self.finished()

    async def test_finished_notice_carries_the_exit_code(self):
        with patch.object(bash_tool, "PROMOTE_AFTER_S", 0.2):
            out = await bash_tool.bash_("echo early; sleep 0.5; exit 3", "job", project_dir=self.pd)
        pid = out.split("PID ")[1].split(" ")[0]
        self.assertIn(f"PID {pid} finished: ", note := await self.finished())
        self.assertIn("exit 3; output was captured to", note)

    def test_idle_wake_turn_says_to_continue_and_still_renders_as_a_card(self):
        from micro_cc.utils import process_notice_
        bash_tool._finished_procs[:] = [{"pid": 7, "command": "npm run build", "cwd": "/w", "output_path": "/o/7.log"}]
        turn = bash_tool.wake_turn(bash_tool.format_background_status())
        self.assertIn("continue that task now", turn)
        notes = process_notice_.parse(turn)["notes"]
        self.assertEqual([n["name"] for n in notes], ["PID 7 finished"])


if __name__ == "__main__":
    unittest.main()
