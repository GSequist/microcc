"""Tool calls in a reply cut at the output cap are answered with an error, never run."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from micro_cc.models import Response
from test_use_tool_dispatcher import CALLS, LoopCase, Scripted, final, use


class TruncatedCalls(LoopCase):
    async def test_capped_reply_runs_no_tools(self):
        capped = Response(content=[use("t1", "get_weather", {"city": "Wien"})],
                          usage={"input": 10, "output": 1}, stop_reason="max_tokens")
        model = Scripted(capped, final())
        msgs = []
        await self.run_loop(model, msgs)
        self.assertEqual(CALLS, [])
        result = next(b for m in msgs if isinstance(m.get("content"), list)
                      for b in m["content"] if b.get("type") == "tool_result")
        self.assertTrue(result["is_error"])
        self.assertIn("token limit", result["content"])

    async def test_normal_reply_still_runs(self):
        ok = Response(content=[use("t1", "get_weather", {"city": "Wien"})], usage={"input": 10, "output": 1})
        await self.run_loop(Scripted(ok, final()), [])
        self.assertEqual(CALLS, [("Wien", "c")])


if __name__ == "__main__":
    unittest.main()
