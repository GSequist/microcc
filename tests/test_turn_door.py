"""_inject_incoming_turn, the one door for turns nobody typed (session messages, subagent checkpoints, watches, polls,
schedules): it starts a turn only when none is running, and queues otherwise, including behind a turn parked on a
question or an approval (incident 2026-11-26: a second turn beside a parked one deleted the other's rows).
Real: MicroTui._inject_incoming_turn and _turn_running on a minimal app object. Fake: do_query, rows.
"""

import asyncio
from collections import deque
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from micro_cc.start_live_tui_ import MicroTui  # noqa: E402


def fake_app(mode="idle", running=False):
    app = SimpleNamespace(_input_mode=mode, _current_query_task=None, _queue=deque(), _msg_rows=[], started=[])
    app.message_list = SimpleNamespace(remove=lambda row: None)
    app._turn_running = lambda: MicroTui._turn_running(app)

    async def mount_row(msg):
        await asyncio.sleep(0)  # a real mount yields to the loop: where a second event could slip in
        return msg
    app._mount_row = mount_row

    async def do_query(content):
        app.started.append(content)
        await asyncio.sleep(3600)  # a turn that keeps running
    app.do_query = do_query
    app._safe_task = lambda coro, label="": asyncio.ensure_future(coro)
    return app


class TurnDoorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()

    async def start_turn(self, app):
        await MicroTui._inject_incoming_turn(app, "first")
        await asyncio.sleep(0)
        self.assertEqual(app.started, ["first"])

    async def test_parked_on_a_question_or_an_approval_queues(self):
        for mode in ("question_asked", "awaiting_approval"):
            app = fake_app()
            await self.start_turn(app)
            app._input_mode = mode  # the turn waits on the user
            await MicroTui._inject_incoming_turn(app, "[incoming from peer] reply")
            await asyncio.sleep(0)
            self.assertEqual(app.started, ["first"], mode)
            self.assertEqual([q[0] for q in app._queue], ["[incoming from peer] reply"], mode)

    async def test_a_turn_still_unwinding_after_esc_queues(self):
        app = fake_app()
        await self.start_turn(app)
        app._input_mode = "idle"  # Esc set idle; the task has not finished its finally yet
        await MicroTui._inject_incoming_turn(app, "[monitor: build] done")
        await asyncio.sleep(0)
        self.assertEqual(app.started, ["first"])
        self.assertEqual(len(app._queue), 1)

    async def test_two_events_at_once_start_one_turn(self):
        app = fake_app()
        await asyncio.gather(MicroTui._inject_incoming_turn(app, "subagent checkpoint"),
                             MicroTui._inject_incoming_turn(app, "[incoming from peer] reply"))
        await asyncio.sleep(0)
        self.assertEqual(len(app.started), 1)
        self.assertEqual(len(app._queue), 1)

    async def test_idle_starts_a_turn(self):
        app = fake_app()
        await self.start_turn(app)
        self.assertEqual(app._input_mode, "query_active")


if __name__ == "__main__":
    unittest.main()
