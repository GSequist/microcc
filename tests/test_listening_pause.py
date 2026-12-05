"""Floor control: the loop waits while the user types, runs the batch if they just stop, holds it if they sent."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from micro_cc import claude_loop_ as loop_mod
from test_use_tool_dispatcher import CALLS, LoopCase, Scripted, final, turn, use


class ListeningPause(LoopCase):
    async def run_with(self, states):
        """paused() answers from `states` in order, then '' forever."""
        it = iter(states)
        events = []
        msgs = []
        async for ev in self._loop(msgs, lambda: next(it, "")):
            events.append(ev)
        return events, msgs

    async def _loop(self, msgs, paused):
        from unittest.mock import patch
        model = Scripted(turn(use("t1", "get_weather", {"city": "Wien"})), final())
        with patch.object(loop_mod, "model_call", model), patch.object(loop_mod.asyncio, "sleep", _no_sleep):
            async for ev in loop_mod.claude_loop("go", msgs, project_dir=self.tmp.name, dangerous_tools=set(),
                                                 paused=paused):
                yield ev

    async def test_typing_then_quiet_runs_the_calls(self):
        events, _ = await self.run_with(["typing", "typing", ""])
        self.assertEqual(CALLS, [("Wien", "c")])
        self.assertEqual([e["on"] for e in events if e["type"] == "listening"], [True, False])

    async def test_sent_holds_the_calls(self):
        events, msgs = await self.run_with(["", "sent"])
        self.assertEqual(CALLS, [])
        result = next(b for m in msgs if isinstance(m.get("content"), list)
                      for b in m["content"] if b.get("type") == "tool_result")
        self.assertIn("user sent a message", result["content"])

    async def test_sent_never_waits_at_the_boundary(self):
        events, _ = await self.run_with(["", "sent", "sent", "sent"])
        self.assertFalse(any(e["type"] == "listening" for e in events))


class Booking(unittest.TestCase):
    """A mid-turn draft books one hold even if the user stopped typing before the loop reached a step."""

    def app(self, text="draft", booked=True, last_key=0.0, hold_at=0.0):
        from types import SimpleNamespace
        from micro_cc.start_live_tui_ import MicroTui
        return SimpleNamespace(_input_mode="query_active", _subagent_viewing_target=None, _user_sent_mid_turn=False,
                               prompt=SimpleNamespace(text=text), _listen_booked=booked, _time_last_key_typed=last_key,
                               _listen_hold_at=hold_at, _LISTEN_IDLE_S=MicroTui._LISTEN_IDLE_S)

    def state(self, app):
        from micro_cc.start_live_tui_ import MicroTui
        return MicroTui._user_is_typing(app)

    def test_stale_booked_draft_still_holds(self):
        self.assertEqual(self.state(self.app()), "typing")

    def test_hold_grants_grace_then_releases(self):
        import time
        self.assertEqual(self.state(self.app(hold_at=time.monotonic())), "typing")
        self.assertEqual(self.state(self.app(hold_at=time.monotonic() - 10)), "")

    def test_empty_draft_never_holds(self):
        self.assertEqual(self.state(self.app(text="  ")), "")


async def _no_sleep(_):
    return None


if __name__ == "__main__":
    unittest.main()
