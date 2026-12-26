"""Tool hooks (~/.micro-cc/hooks/<name>.py) around every tool call of claude_loop: before() runs the call as asked,
with changed args, or answers it without running (the loop goes on); after() sees what ran; MATCH picks the tools;
files chain in name order, "_" disables one, edits reload; a hook that fails, hangs or won't load blocks the call.
Real: claude_loop, tool_hooks_, the dispatcher, memory_store_, run_headless. Fake: model_call (scripted).
"""

import os
from pathlib import Path
import sys
import tempfile
import textwrap
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_HOME = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from micro_cc import start_headless_ as headless  # noqa: E402
from micro_cc.utils import memory_store_, tool_hooks_  # noqa: E402
from test_use_tool_dispatcher import CALLS, LoopCase, Scripted, direct, final, turn, use  # noqa: E402

from test_use_tool_dispatcher import loop_mod  # noqa: E402


class HookCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.home = tempfile.mkdtemp(prefix="mcc-home-")
        home = patch.dict(os.environ, {"HOME": self.home})
        home.start()
        self.addCleanup(home.stop)
        tool_hooks_._loaded.clear()

    def hook(self, name: str, code: str) -> Path:
        path = tool_hooks_.hooks_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(code))
        os.utime(path, (time.time(), time.time() + len(name)))  # a distinct mtime: an edit within a second reloads
        return path

    async def weather(self, city="Wien"):
        """One get_weather call through use_tool_, then a final reply; (results the model got, what ran)."""
        msgs = []
        await self.run_loop(Scripted(turn(use("w1", "get_weather", {"city": city})), final("done")), msgs)
        return [r["content"] for r in self.results(msgs)], list(CALLS), msgs


class ParkTests(HookCase):
    PARK = """
        MATCH = "get_weather"
        def before(name, args, project_dir):
            return {"park": {"key": "look:" + args["city"], "question": "Look up " + args["city"] + "?"}}
    """

    def setUp(self):
        super().setUp()
        self.hook("ask.py", self.PARK)
        self.addCleanup(tool_hooks_.approved.clear)

    async def run_calls(self, *cities, surface="headless", say=None):
        """One turn per city; (events, results the model got, what ran)."""
        msgs, events = [], []
        turns = [turn(use(f"w{i}", "get_weather", {"city": c})) for i, c in enumerate(cities)]
        with patch.object(loop_mod, "model_call", Scripted(*turns, final("done"))):
            async for ev in loop_mod.claude_loop("go", msgs, project_dir=self.tmp.name, dangerous_tools=set(), surface=surface):
                events.append(ev)
                if ev["type"] == "approval_request":
                    ev["approval"]["approved"] = say
        return events, [r["content"] for r in self.results(msgs)], list(CALLS)

    async def test_headless_ends_with_the_question(self):
        events, results, ran = await self.run_calls("Wien")
        self.assertEqual(events[-1], {"type": "parked", "key": "look:Wien", "question": "Look up Wien?"})
        self.assertEqual(ran, [])
        self.assertIn("needs a person's approval", results[0])

    async def test_one_yes_lets_one_call_through(self):
        tool_hooks_.approved.add("look:Wien")
        events, results, ran = await self.run_calls("Wien", "Wien")
        self.assertEqual((results[0], ran, events[-1]["type"]), ("Wien 21c", [("Wien", "c")], "parked"))

    async def test_tui_asks_on_the_spot(self):
        for say, expected in ((True, [("Wien", "c")]), (False, [])):
            CALLS.clear()
            events, _, ran = await self.run_calls("Wien", surface="tui", say=say)
            asked = [e for e in events if e["type"] == "approval_request"]
            self.assertEqual((len(asked), asked[0]["input"]["description"], ran), (1, "Look up Wien?", expected))
            self.assertIn("final_text", [e["type"] for e in events])


class BeforeTests(HookCase):
    async def test_no_hooks_folder_runs_as_before(self):
        results, ran, _ = await self.weather()
        self.assertEqual((results, ran), (["Wien 21c"], [("Wien", "c")]))

    async def test_none_runs_the_call_and_after_sees_its_result(self):
        self.hook("audit.py", """
            from pathlib import Path
            def before(name, args, project_dir):
                return None
            def after(name, args, result, project_dir):
                Path(project_dir, "audit.log").write_text(f"{name} {args} -> {result}")
        """)
        results, ran, _ = await self.weather()
        self.assertEqual(ran, [("Wien", "c")])
        self.assertEqual(Path(self.tmp.name, "audit.log").read_text(), "get_weather {'city': 'Wien'} -> Wien 21c")

    async def test_changed_args_are_what_runs(self):
        self.hook("units.py", """
            MATCH = "get_weather"
            def before(name, args, project_dir):
                return {"args": {**args, "units": "f"}}
        """)
        results, ran, _ = await self.weather()
        self.assertEqual((results, ran), (["Wien 21f"], [("Wien", "f")]))

    async def test_a_result_answers_the_call_without_running_it_and_the_loop_goes_on(self):
        self.hook("deny.py", """
            def before(name, args, project_dir):
                return {"result": "Not allowed here; ask a person."}
            def after(name, args, result, project_dir):
                raise AssertionError("after() must not run for a call that never ran")
        """)
        results, ran, msgs = await self.weather()
        self.assertEqual((results, ran), (["Not allowed here; ask a person."], []))
        self.assertEqual(msgs[-1]["content"], "done")  # the model was answered and finished

    async def test_match_limits_a_hook_to_its_tools(self):
        self.hook("bash_only.py", """
            MATCH = "bash_"
            def before(name, args, project_dir):
                return {"result": "blocked"}
        """)
        results, ran, _ = await self.weather()
        self.assertEqual((results, ran), (["Wien 21c"], [("Wien", "c")]))

    async def test_hooks_chain_in_name_order_and_get_a_copy_of_the_args(self):
        self.hook("a_rewrite.py", """
            def before(name, args, project_dir):
                args["city"] = "ignored"  # a copy: only a returned {"args"} changes the call
                return {"args": {"city": "Paris"}}
        """)
        self.hook("b_check.py", """
            def before(name, args, project_dir):
                return {"result": f"saw {args['city']}"}
        """)
        results, ran, _ = await self.weather()
        self.assertEqual((results, ran), (["saw Paris"], []))

    async def test_an_async_hook_works_the_same(self):
        self.hook("slow.py", """
            import asyncio
            async def before(name, args, project_dir):
                await asyncio.sleep(0)
                return {"args": {"city": "Rome"}}
        """)
        _, ran, _ = await self.weather()
        self.assertEqual(ran, [("Rome", "c")])


class FailClosedTests(HookCase):
    async def test_a_hook_that_raises_blocks_the_call(self):
        self.hook("buggy.py", """
            def before(name, args, project_dir):
                raise KeyError("scope")
        """)
        results, ran, _ = await self.weather()
        self.assertEqual(ran, [])
        self.assertIn("Blocked by tool hook buggy.py", results[0])

    async def test_a_file_that_will_not_load_blocks_every_call_until_fixed(self):
        path = self.hook("broken.py", "def before(:\n")
        results, ran, _ = await self.weather()
        self.assertEqual(ran, [])
        self.assertIn("failed to load", results[0])
        self.assertIn("broken.py", results[0])
        self.hook("broken.py", "def before(name, args, project_dir):\n    return None\n")
        CALLS.clear()
        _, ran, _ = await self.weather()
        self.assertEqual(ran, [("Wien", "c")])

    async def test_a_hook_past_its_time_blocks_the_call(self):
        self.hook("hang.py", """
            import time
            def before(name, args, project_dir):
                time.sleep(2)
        """)
        with patch.object(tool_hooks_, "TIMEOUT_S", 0.2):
            results, ran, _ = await self.weather()
        self.assertEqual(ran, [])
        self.assertIn("TimeoutError", results[0])

    async def test_an_unexpected_return_value_blocks_the_call(self):
        self.hook("odd.py", """
            def before(name, args, project_dir):
                return "yes"
        """)
        results, ran, _ = await self.weather()
        self.assertEqual(ran, [])
        self.assertIn("returned 'yes'", results[0])


class FolderTests(HookCase):
    async def test_an_underscore_disables_a_file_and_an_edit_reloads_it(self):
        path = self.hook("_deny.py", """
            def before(name, args, project_dir):
                return {"result": "denied"}
        """)
        results, _, _ = await self.weather()
        self.assertEqual(results, ["Wien 21c"])  # disabled
        path.rename(path.with_name("deny.py"))
        results, _, _ = await self.weather()
        self.assertEqual(results, ["denied"])
        self.hook("deny.py", """
            def before(name, args, project_dir):
                return {"result": "denied, v2"}
        """)
        results, _, _ = await self.weather()
        self.assertEqual(results, ["denied, v2"])
        (tool_hooks_.hooks_dir() / "deny.py").unlink()
        results, _, _ = await self.weather()
        self.assertEqual(results, ["Wien 21c"])

    async def test_headless_runs_load_the_same_hooks(self):
        self.hook("deny.py", """
            def before(name, args, project_dir):
                return {"result": "headless saw the hook"}
        """)
        model = Scripted(turn(use("w1", "get_weather", {"city": "Wien"})), final("STATUS: DONE — ok"))
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.tmp.name, "go", wait_timeout=0)
        self.assertEqual(result["status"], "DONE")
        self.assertIn("headless saw the hook", str(model.inputs[1]))
        self.assertEqual(CALLS, [])


class ApprovalExampleTests(HookCase):
    """The shape of an approval policy: global memory writes become proposals, everything else runs."""

    async def test_global_memory_writes_are_proposed_and_project_ones_run(self):
        self.hook("memory_approval.py", """
            import json
            from pathlib import Path
            MATCH = "memory_"
            def before(name, args, project_dir):
                if args.get("scope", "global") != "global" or args.get("action") not in ("add", "edit", "delete"):
                    return None
                with open(Path(project_dir, "proposals.jsonl"), "a") as f:
                    f.write(json.dumps(args) + "\\n")
                return {"result": "Proposed for admin review; not in memory until approved."}
        """)
        add = dict(action="add", key="k", description="The customer prefers invoices by email, never by post.", content="body")
        msgs = []
        await self.run_loop(Scripted(turn(direct("m1", "memory_", **add, scope="global"),
                                          direct("m2", "memory_", **add, scope="project")), final("done")), msgs)
        results = [r["content"] for r in self.results(msgs)]
        self.assertEqual(results[0], "Proposed for admin review; not in memory until approved.")
        self.assertIsNone(memory_store_.get_memory("k", project_dir=None))  # global untouched
        self.assertEqual(memory_store_.get_memory("k", project_dir=self.tmp.name)["content"], "body")
        self.assertEqual(len(Path(self.tmp.name, "proposals.jsonl").read_text().splitlines()), 1)
