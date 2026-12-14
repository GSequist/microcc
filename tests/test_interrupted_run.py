"""Recovery text, cut-short helper, acked inbox, atomic summary and a killed headless run resuming.
Real: msg_normalize_, msg_store_ on a temp HOME, inbox_store_, run_headless with a
scripted model. Mocked: model_call, checkpoint/memory/token-stats storage. No network.
PostgresBackendTests run only when MICRO_CC_TEST_POSTGRES_URL is set (see docker-compose.yml).
"""

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_HOME = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from micro_cc import start_headless_ as headless  # noqa: E402
from micro_cc.utils import inbox_store_ as inbox, msg_store_  # noqa: E402
from micro_cc.utils.msg_normalize_ import (  # noqa: E402
    DROPPED_CALL_TEXT, DROPPED_RESULT_TEXT, REPAIR_RESULT_TEXT, cut_short_calls, repair_dangling_tool_use,
)
from micro_cc.utils.msg_store_ import _get_storage_dir, load_checkpoint, load_msgs, store_checkpoint, store_msgs  # noqa: E402
from micro_cc.postgres_store import pg_store_  # noqa: E402
from micro_cc.utils.helpers import project_hash  # noqa: E402
from test_use_tool_dispatcher import LoopCase, Scripted, direct, final, turn, use  # noqa: E402

PG_URL = os.environ.get("MICRO_CC_TEST_POSTGRES_URL", "")


def call(id, tool, **args):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": id, "name": tool, "input": args}]}


def result_text(msgs, idx=-1):
    return msgs[idx]["content"][0]["content"]


class RepairTextTests(unittest.TestCase):
    def test_unsafe_call_is_named_and_told_to_check_state(self):
        out = repair_dangling_tool_use([{"role": "user", "content": "go"}, call("t1", "bash_", command="deploy.sh --apply")])
        text = result_text(out)
        self.assertTrue(text.startswith(REPAIR_RESULT_TEXT))
        self.assertIn("bash_(", text)
        self.assertIn("deploy.sh --apply", text)
        self.assertIn("may have partly run", text)

    def test_read_only_call_is_told_to_call_again(self):
        out = repair_dangling_tool_use([{"role": "user", "content": "go"}, call("t1", "read_", path="a.py")])
        self.assertIn("call it again", result_text(out))

    def test_read_only_depends_on_action(self):
        get = repair_dangling_tool_use([call("t1", "memory_", action="get", key="k")])
        add = repair_dangling_tool_use([call("t2", "memory_", action="add", key="k")])
        self.assertIn("call it again", result_text(get))
        self.assertIn("may have partly run", result_text(add))

    def test_dispatcher_is_unwrapped_to_the_inner_call(self):
        out = repair_dangling_tool_use([call("t1", "use_tool_", name="browser", args={"code": "1"})])
        text = result_text(out)
        self.assertIn("browser(", text)
        self.assertNotIn("use_tool_(", text)
        self.assertIn("may have partly run", text)

    def test_long_args_are_truncated(self):
        out = repair_dangling_tool_use([call("t1", "write_", content="x" * 5000)])
        self.assertLess(len(result_text(out)), len(REPAIR_RESULT_TEXT) + 400)

    def test_corrupt_call_blocks_still_get_an_answer(self):
        bad_args = {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "memory_", "input": "oops"}]}
        no_name = {"role": "assistant", "content": [{"type": "tool_use", "id": "b", "input": {}}]}
        self.assertIn("may have partly run", result_text(repair_dangling_tool_use([bad_args])))
        self.assertEqual(result_text(repair_dangling_tool_use([no_name])), REPAIR_RESULT_TEXT)

    def test_several_calls_each_get_their_own_text(self):
        msg = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "a", "name": "read_", "input": {}},
            {"type": "tool_use", "id": "b", "name": "bash_", "input": {"command": "ls"}},
        ]}
        blocks = repair_dangling_tool_use([msg])[-1]["content"]
        self.assertEqual([b["tool_use_id"] for b in blocks], ["a", "b"])
        self.assertIn("call it again", blocks[0]["content"])
        self.assertIn("may have partly run", blocks[1]["content"])

    def test_mid_history_dangle_keeps_positions_and_merges(self):
        msgs = [{"role": "user", "content": "go"}, call("t1", "bash_", command="ls"), {"role": "user", "content": "continue"}]
        out = repair_dangling_tool_use(msgs)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[2]["content"][0]["type"], "tool_result")
        self.assertEqual(out[2]["content"][-1], {"type": "text", "text": "continue"})

    def test_answered_calls_are_untouched(self):
        msgs = [call("t1", "bash_", command="ls"),
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]
        self.assertEqual(repair_dangling_tool_use(msgs), msgs)


def res(*ids):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i, "content": f"r{i}"} for i in ids]}


def pairs_ok(msgs):
    """Every call answered exactly once by the row right after it; no other result anywhere."""
    for i, m in enumerate(msgs):
        c = m["content"] if isinstance(m["content"], list) else []
        uses = [b["id"] for b in c if b.get("type") == "tool_use"]
        got = [b["tool_use_id"] for b in c if b.get("type") == "tool_result"]
        prev = msgs[i - 1]["content"] if i and isinstance(msgs[i - 1]["content"], list) else []
        if got != [b["id"] for b in prev if b.get("type") == "tool_use"] and got:
            return False
        if uses:
            nxt = msgs[i + 1]["content"] if i + 1 < len(msgs) and isinstance(msgs[i + 1]["content"], list) else []
            if [b.get("tool_use_id") for b in nxt if b.get("type") == "tool_result"] != uses:
                return False
    return True


class RepairPairsTests(unittest.TestCase):
    def test_duplicate_result_row_is_dropped_in_place(self):
        msgs = [call("t1", "bash_", command="ls"), res("t1"), res("t1"), {"role": "assistant", "content": "done"}]
        out = repair_dangling_tool_use(msgs)
        self.assertEqual(len(out), 4)
        self.assertEqual(out[1], res("t1"))
        self.assertEqual(out[2]["content"], DROPPED_RESULT_TEXT)
        self.assertTrue(pairs_ok(out))

    def test_duplicate_result_inside_one_row(self):
        out = repair_dangling_tool_use([call("t1", "bash_", command="ls"), res("t1", "t1")])
        self.assertEqual(out[1], res("t1"))

    def test_result_found_in_a_later_user_row_moves_up(self):
        # a stray row between the call and its result (e.g. a patch stored first) no longer costs the real result
        msgs = [call("t1", "bash_", command="ls"), {"role": "user", "content": "patch"}, res("t1")]
        out = repair_dangling_tool_use(msgs)
        self.assertEqual(len(out), 3)
        self.assertEqual(out[1]["content"][0]["content"], "rt1")
        self.assertEqual(out[2]["content"], DROPPED_RESULT_TEXT)
        self.assertTrue(pairs_ok(out))

    def test_orphan_result_after_a_text_reply_is_dropped(self):
        msgs = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "hi"},
                {"role": "user", "content": [*res("t9")["content"], {"type": "text", "text": "next"}]}]
        out = repair_dangling_tool_use(msgs)
        self.assertEqual(out[2]["content"], [{"type": "text", "text": "next"}])

    def test_duplicated_call_row_is_dropped(self):
        msgs = [call("t1", "bash_", command="ls"), res("t1"), call("t1", "bash_", command="ls"), res("t1")]
        out = repair_dangling_tool_use(msgs)
        self.assertEqual(len(out), 4)
        self.assertEqual(out[2]["content"], DROPPED_CALL_TEXT)
        self.assertEqual(out[3]["content"], DROPPED_RESULT_TEXT)
        self.assertTrue(pairs_ok(out))

    def test_window_starting_on_a_result_row(self):
        out = repair_dangling_tool_use([res("t0"), call("t1", "read_", path="a"), res("t1")])
        self.assertEqual(out[0]["content"], DROPPED_RESULT_TEXT)
        self.assertTrue(pairs_ok(out[1:]))


class CutShortTests(unittest.TestCase):
    def test_tail_repair_names_the_cut_calls(self):
        out = repair_dangling_tool_use([{"role": "user", "content": "go"}, call("t1", "use_tool_", name="browser", args={})])
        self.assertEqual(cut_short_calls(out), ["browser"])

    def test_stops_once_the_user_continues(self):
        out = repair_dangling_tool_use([{"role": "user", "content": "go"}, call("t1", "bash_", command="ls")])
        self.assertEqual(cut_short_calls(out + [{"role": "user", "content": "continue"}]), [])

    def test_real_results_and_empty_history_do_not_fire(self):
        done = [call("t1", "bash_", command="ls"),
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]
        self.assertEqual(cut_short_calls(done), [])
        self.assertEqual(cut_short_calls([]), [])


class SummaryTests(unittest.TestCase):
    def test_failed_write_leaves_the_old_summary_whole(self):
        pd = tempfile.mkdtemp(prefix="mcc-proj-")
        store_checkpoint(pd, "first", 3, 10)
        with patch.object(os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                store_checkpoint(pd, "second", 4, 20)
        self.assertEqual(load_checkpoint(pd), {"content": "first", "as_of_index": 3, "folded_tokens": 10, "system_state": None})
        self.assertEqual([p.name for p in _get_storage_dir(pd).glob("*.tmp")], [])


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.pd = tempfile.mkdtemp(prefix="mcc-proj-")

    def incoming(self, msgs):
        return [m for m in msgs if isinstance(m["content"], str) and m["content"].startswith("[incoming from")]

    def test_crash_between_flush_and_ack_neither_loses_nor_duplicates(self):
        inbox.write_mail(self.pd, "/boss", "hello")
        msgs = load_msgs(self.pd)
        with patch.object(headless, "ack_mail", side_effect=OSError("died")):
            with self.assertRaises(OSError):
                headless._fold_mail(msgs, self.pd)
        self.assertEqual(inbox.peek_pending_count(self.pd), 1)
        restarted = load_msgs(self.pd)
        self.assertEqual(len(self.incoming(restarted)), 1)
        headless._fold_mail(restarted, self.pd)
        self.assertEqual(len(self.incoming(restarted)), 1)
        self.assertEqual(inbox.peek_pending_count(self.pd), 0)

    def test_failed_flush_keeps_the_mail_pending(self):
        inbox.write_mail(self.pd, "/boss", "hello")
        with patch.object(headless, "store_msgs", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                headless._fold_mail([], self.pd)
        self.assertEqual(inbox.peek_pending_count(self.pd), 1)
        msgs = load_msgs(self.pd)
        headless._fold_mail(msgs, self.pd)
        self.assertEqual(len(self.incoming(msgs)), 1)

    def test_mail_arriving_after_the_peek_survives_the_ack(self):
        inbox.write_mail(self.pd, "/a", "one")
        seen = inbox.peek_mail(self.pd)
        inbox.write_mail(self.pd, "/b", "two")
        inbox.ack_mail(self.pd, [m["id"] for m in seen])
        left = inbox.peek_mail(self.pd)
        self.assertEqual([m["text"] for m in left], ["two"])

    def test_mail_written_before_ids_existed_gets_one(self):
        path = _get_storage_dir(self.pd) / "inbox.json"
        path.write_text(json.dumps([{"from": "/old", "text": "legacy", "timestamp": "t"}]))
        mail = inbox.peek_mail(self.pd)
        self.assertTrue(mail[0]["id"])
        inbox.ack_mail(self.pd, [mail[0]["id"]])
        self.assertEqual(inbox.peek_pending_count(self.pd), 0)


class PostgresUrlTests(unittest.TestCase):
    def test_pg_store_uses_the_url_and_the_model_shell_never_sees_it(self):
        from micro_cc.tools.bash_tool import _bash_env
        seen = []
        fake = type("P", (), {"connect": staticmethod(lambda url, **kw: seen.append(url) or (_ for _ in ()).throw(RuntimeError("stop")))})
        with patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": "postgresql://main/db"}), patch.dict(sys.modules, {"psycopg": fake}):
            with self.assertRaises(RuntimeError):
                pg_store_._connect()
            hidden = _bash_env()
        self.assertEqual(seen, ["postgresql://main/db"])
        self.assertNotIn("MICRO_CC_POSTGRES_URL", hidden)


class HeadlessResumeTests(LoopCase):
    async def test_killed_run_resumes_with_tool_aware_text_and_no_duplicate_rows(self):
        pd = self.tmp.name
        store_msgs(pd, [{"role": "user", "content": "task 7"}, call("t1", "bash_", command="deploy.sh --apply")])
        model = Scripted(final("handled"))
        with patch("micro_cc.claude_loop_.model_call", model):
            await headless.run_headless(pd, "continue task 7")
        sent = [b for m in model.inputs[0] if isinstance(m.get("content"), list) for b in m["content"] if b.get("type") == "tool_result"]
        self.assertIn("Call: bash_(", sent[0]["content"])
        self.assertIn("may have partly run", sent[0]["content"])
        lines = (_get_storage_dir(pd) / "messages.jsonl").read_text().splitlines()
        roles = [json.loads(line)["role"] for line in lines]
        self.assertEqual(roles, ["user", "assistant", "user", "user", "assistant"])


class HeadlessWaitTests(LoopCase):
    """A headless boss stays up for its subagents, watches and mail, then exits clean."""

    def setUp(self):
        super().setUp()
        from micro_cc.utils import subagent_tracker_ as tracker
        self.tracker = tracker
        self.boss = self.tmp.name
        self.child, self.sleeper = self.track()
        p = patch.object(headless, "WAKE_POLL_S", 0.05)
        p.start()
        self.addCleanup(p.stop)

    def track(self):
        """Register a RUNNING subagent whose "process" is a sleeper."""
        child = tempfile.mkdtemp(prefix="mcc-child-")
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        self.tracker.add_tracked(self.boss, child)
        data = self.tracker.read_tracked(self.boss)
        data["subagents"][child]["pid"] = sleeper.pid
        (_get_storage_dir(self.boss) / "tracked_subagents.json").write_text(json.dumps(data))
        return child, sleeper

    def finish(self, child, summary):
        """What a child's run_headless does at its end: the reply, then its own entry closed."""
        store_msgs(child, [{"role": "user", "content": "go"},
                           {"role": "assistant", "content": f"ok\nSTATUS: DONE — {summary}"}])
        pid = self.tracker.read_tracked(self.boss)["subagents"][child]["pid"]
        with patch.object(self.tracker.os, "getpid", lambda: pid):
            self.tracker.close_tracked(self.boss, child, "DONE", summary)

    def seen(self, model) -> str:
        return json.dumps(model.inputs)

    async def test_wait_timeout_is_idle_and_resets_on_each_wakeup(self):
        child2, _ = self.track()

        async def staggered():
            await asyncio.sleep(0.3)
            self.finish(self.child, "first")
            await asyncio.sleep(0.5)  # past 0.6s since start, within 0.6s of the first wakeup
            self.finish(child2, "second")
        model = Scripted(*[final("ack\nSTATUS: DONE — ack")] * 3)
        bg = asyncio.ensure_future(staggered())
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.boss, "orchestrate", wait_timeout=0.6)
        await bg
        self.assertEqual(result["status"], "DONE")
        self.assertIn("first", self.seen(model))
        self.assertIn("second", self.seen(model))

    async def test_loop_limit_pause_is_not_turned_into_timeout(self):
        model = Scripted(*[turn(use(f"t{i}", "get_weather", {"city": "Paris"})) for i in range(6)])
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.boss, "orchestrate", max_loops=1, wait_timeout=0)
        self.assertEqual(result["status"], "PAUSED")
        self.assertIsNone(self.sleeper.poll())  # child left running for the relaunch
        self.assertIn(self.child, self.tracker.read_tracked(self.boss)["subagents"])

    async def test_kill_while_waiting_stops_children_and_ends_failed(self):
        kill_state: dict = {}
        model = Scripted(final("spawned\nSTATUS: DONE — spawned"))
        # Real one cancels every task, this test's own included; the CLI kill path is covered in test_subagent_lifecycle.
        with patch("micro_cc.claude_loop_.model_call", model), \
                patch.object(headless, "_stop_background_work", AsyncMock()):
            task = asyncio.ensure_future(headless.run_headless(self.boss, "orchestrate", kill_state=kill_state, wait_timeout=30))
            await asyncio.sleep(0.4)
            kill_state["signal"] = "SIGTERM"
            task.cancel()
            result = await task
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("stopped by SIGTERM while waiting on " + os.path.basename(self.child), result["summary"])
        self.assertEqual(self.sleeper.wait(timeout=5), -signal.SIGTERM)
        self.assertEqual(self.tracker.read_tracked(self.boss)["subagents"], {})
        self.assertTrue(load_msgs(self.boss)[-1]["content"].startswith("STATUS: FAILED — stopped by SIGTERM"))

    async def test_subagent_ends_at_final_reply_and_cannot_watch(self):
        sub = tempfile.mkdtemp(prefix="mcc-sub-")
        watch = direct("w1", "monitor_", action="watch", command="sleep 1; echo late", description="build")
        model = Scripted(turn(watch), final("waiting on build\nSTATUS: DONE — waiting on build"),
                         *[final("late\nSTATUS: DONE — late result")] * 3)
        with patch.dict(os.environ, {"MICROCC_CALLER_PROJECT_DIR": self.boss}), \
                patch("micro_cc.claude_loop_.model_call", model):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            result = await headless.run_headless(sub, "do it", wait_timeout=30)
        self.assertEqual(len(model.inputs), 2)  # no wake turn after the final reply
        self.assertIn("monitor watch unavailable", self.seen(model))
        self.assertEqual(result["summary"], "waiting on build")
        entry = self.tracker.read_tracked(self.boss)["subagents"][sub]
        self.assertEqual((entry["status"], entry["summary"], entry["closed"]), ("DONE", "waiting on build", True))

    async def test_waits_for_child_checkpoint_and_mail_then_continues(self):
        async def child_finishes():
            await asyncio.sleep(0.3)
            inbox.write_mail(self.boss, self.child, "partial findings")
            self.finish(self.child, "child finished")
        model = Scripted(final("spawned\nSTATUS: DONE — spawned"), final("merged\nSTATUS: DONE — merged"))
        bg = asyncio.ensure_future(child_finishes())
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.boss, "orchestrate", wait_timeout=30)
        await bg
        self.assertEqual((result["status"], result["summary"]), ("DONE", "merged"))
        self.assertEqual(len(model.inputs), 2)
        self.assertIn("<subagent-notification>", self.seen(model))
        self.assertIn("child finished", self.seen(model))
        self.assertIn("partial findings", self.seen(model))
        self.assertEqual(self.tracker.read_tracked(self.boss)["subagents"], {})  # notified + pruned
        self.assertEqual(inbox.peek_pending_count(self.boss), 0)

    async def test_timeout_stops_children_and_exits_failed(self):
        model = Scripted(final("spawned\nSTATUS: DONE — spawned"))
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.boss, "orchestrate", wait_timeout=0.4)
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("gave up after", result["summary"])
        self.assertIn(os.path.basename(self.child), result["summary"])
        self.assertEqual(self.sleeper.wait(timeout=5), -signal.SIGTERM)
        self.assertEqual(self.tracker.read_tracked(self.boss)["subagents"], {})
        self.assertTrue(load_msgs(self.boss)[-1]["content"].startswith("STATUS: FAILED — gave up"))

    async def test_watch_events_wake_headless_run(self):
        self.tracker.prune(self.boss)
        (_get_storage_dir(self.boss) / "tracked_subagents.json").unlink()  # no subagents: watch only
        watch = direct("w1", "monitor_", action="watch", command="sleep 0.2; echo hit-line", description="probe")
        model = Scripted(turn(watch), final("watching\nSTATUS: DONE — watching"),
                         *[final("seen\nSTATUS: DONE — seen")] * 3)
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.boss, "watch it", wait_timeout=30)
        self.assertEqual(result["status"], "DONE")
        self.assertIn("Watch started", self.seen(model))
        self.assertIn("[monitor: probe]", self.seen(model))
        self.assertIn("hit-line", self.seen(model))
        from micro_cc.tools import monitor_watch_
        self.assertIsNone(monitor_watch_._wake_callback)
        self.assertEqual(monitor_watch_.list_watches(), [])


    async def test_no_subagents_run_is_single_pass_but_keeps_watches(self):
        watch = direct("w1", "monitor_", action="watch", command="sleep 0.4; echo hit-line", description="probe")
        model = Scripted(turn(watch), final("watching\nSTATUS: DONE — watching"),
                         *[final("seen\nSTATUS: DONE — seen")] * 3)

        async def late_mail():  # arrives while the run waits on its watch; left for the next run
            while len(model.inputs) < 2:  # after the final reply, not a wall-clock guess (slow on WSL /mnt)
                await asyncio.sleep(0.01)
            inbox.write_mail(self.boss, self.child, "late mail")
        bg = asyncio.ensure_future(late_mail())
        with patch.dict(os.environ, {}), patch("micro_cc.claude_loop_.model_call", model):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            result = await headless.run_headless(self.boss, "watch it", wait_timeout=30, no_subagents=True)
            refusal = headless._nested_refusal(os.path.join(self.boss, "kid"))  # what its bash_ spawns would get
        await bg
        self.assertEqual(result["status"], "DONE")
        self.assertIn("hit-line", self.seen(model))  # watch still woke it
        self.assertNotIn("subagent-notification", self.seen(model))
        self.assertNotIn("late mail", self.seen(model))
        self.assertEqual(inbox.peek_pending_count(self.boss), 1)
        self.assertIn("disabled for this run (--no-subagents)", refusal)
        self.assertIsNone(self.sleeper.poll())  # the stray child is left alone, not waited on or killed

    async def test_no_subagents_without_watches_ends_at_final_reply(self):
        model = Scripted(final("done\nSTATUS: DONE — done"))
        with patch.dict(os.environ, {}), patch("micro_cc.claude_loop_.model_call", model):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            result = await headless.run_headless(self.boss, "go", wait_timeout=30, no_subagents=True)
        self.assertEqual((result["status"], len(model.inputs)), ("DONE", 1))

    async def test_status_rules_ride_in_the_system_prompt_not_the_user_prompt(self):
        model = Scripted(final("nothing new on this ticket\nSTATUS: DONE_QUIET — no change since last run"))
        with patch.dict(os.environ, {}), patch("micro_cc.claude_loop_.model_call", model):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            result = await headless.run_headless(self.boss, "check the ticket", wait_timeout=0, no_subagents=True)
        sent = model.inputs[0]
        system = " ".join(json.dumps(m["content"]) for m in sent if m.get("role") == "system")
        users = " ".join(json.dumps(m["content"]) for m in sent if m.get("role") == "user")
        self.assertIn("STATUS: DONE_QUIET", system)
        self.assertNotIn("STATUS: DONE", users)
        self.assertEqual((result["status"], result["outcome"], result["reason"]), ("DONE", "done", "nothing_to_report"))

    async def test_plain_done_is_still_model_reported(self):
        model = Scripted(final("did it\nSTATUS: DONE — booked"))
        with patch.dict(os.environ, {}), patch("micro_cc.claude_loop_.model_call", model):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            result = await headless.run_headless(self.boss, "go", wait_timeout=0, no_subagents=True)
        self.assertEqual((result["status"], result["reason"]), ("DONE", "model_reported"))

    def test_no_subagents_prompt_hint(self):
        self.assertIn(headless.NO_SUBAGENTS_HINT, headless._build_prompt("go", [], True))
        self.assertNotIn(headless.NO_SUBAGENTS_HINT, headless._build_prompt("go", []))


class HeadlessBackgroundTests(LoopCase):
    """A headless boss that ends its turn while a `cmd &` runs is woken when it exits, or kills it at the deadline."""

    def setUp(self):
        super().setUp()
        p = patch.object(headless, "WAKE_POLL_S", 0.05)
        p.start()
        self.addCleanup(p.stop)

    async def test_finished_background_job_wakes_the_boss(self):
        model = Scripted(
            turn(direct("b1", "bash_", command="(sleep 0.5; echo bgdone) &", description="start job")),
            final("started, will report"),
            final("job finished\nSTATUS: DONE — reported"),
        )
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await headless.run_headless(self.tmp.name, "run the job", wait_timeout=10)
        self.assertEqual(result["status"], "DONE")
        self.assertEqual(len(model.inputs), 3)
        self.assertIn("finished", json.dumps(model.inputs[2]))

    async def test_hung_background_job_is_killed_at_the_deadline(self):
        model = Scripted(
            turn(direct("b1", "bash_", command="sleep 30 &", description="start job")),
            final("started"),
        )
        with patch("micro_cc.claude_loop_.model_call", model):
            result = await asyncio.wait_for(headless.run_headless(self.tmp.name, "run the job", wait_timeout=0.5), 10)
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("sleep 30", result["summary"])
        from micro_cc.tools.bash_tool import list_background_processes
        self.assertEqual(list_background_processes(), [])


class NestedSpawnTests(unittest.TestCase):
    def test_subagent_cannot_register_a_subagent(self):
        boss, child, grandchild = (tempfile.mkdtemp(prefix=f"mcc-{n}-") for n in ("boss", "child", "grand"))
        with patch.dict(os.environ, {}):
            os.environ.pop(headless._SUBAGENT_ENV, None)
            self.assertIsNone(headless._register(boss, child))
            self.assertEqual(os.environ[headless._SUBAGENT_ENV], child)  # inherited by the child's bash_
            refusal = headless._register(child, grandchild)
        self.assertIn("one level deep", refusal)
        from micro_cc.utils import subagent_tracker_ as tracker
        self.assertEqual(tracker.read_tracked(child)["subagents"], {})


@unittest.skipUnless(PG_URL, "set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
class PostgresBackendTests(LoopCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": PG_URL})
        env.start()
        self.addCleanup(env.stop)
        self.pd = self.tmp.name
        self.addCleanup(self.wipe)

    def wipe(self):
        with pg_store_._connect() as conn:
            for table in ("micro_cc_messages", "micro_cc_sessions"):
                conn.execute(f"DELETE FROM {table} WHERE project_hash = %s", (project_hash(self.pd),))

    def rows(self):
        with pg_store_._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM micro_cc_messages WHERE project_hash = %s", (project_hash(self.pd),)).fetchone()[0]

    def test_dangling_tail_is_repaired_with_tool_aware_text_and_stored_once(self):
        store_msgs(self.pd, [{"role": "user", "content": "go"}, call("t1", "bash_", command="deploy.sh --apply")])
        self.assertEqual(self.rows(), 2)
        for _ in range(3):
            msgs = load_msgs(self.pd)
            self.assertEqual(len(msgs), 3)
            self.assertIn("deploy.sh --apply", result_text(msgs))
            self.assertIn("may have partly run", result_text(msgs))
            store_msgs(self.pd, msgs)
        self.assertEqual(self.rows(), 3)

    def test_mid_history_dangle_keeps_the_row_count_across_reloads(self):
        store_msgs(self.pd, [{"role": "user", "content": "go"}, call("t1", "read_", path="a.py"), {"role": "user", "content": "continue"}])
        for _ in range(3):
            store_msgs(self.pd, load_msgs(self.pd))
        self.assertEqual(self.rows(), 3)
        merged = load_msgs(self.pd)[2]["content"]
        self.assertIn("call it again", merged[0]["content"])
        self.assertEqual(merged[-1], {"type": "text", "text": "continue"})

    async def test_results_are_in_postgres_before_the_next_model_call(self):
        seen = []
        inner = Scripted(turn(use("a", "get_weather", {"city": "Paris"})), final("done"))

        async def model(**kw):
            seen.append(self.rows())
            return await inner(**kw)

        with patch("micro_cc.claude_loop_.model_call", model):
            await headless.run_headless(self.pd, "weather?")
        self.assertEqual(seen, [1, 3])  # the query is stored before the first model call
        roles = [m["role"] for m in load_msgs(self.pd)]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant"])

    async def test_killed_run_resumes_with_no_duplicate_rows(self):
        store_msgs(self.pd, [{"role": "user", "content": "task 7"}, call("t1", "bash_", command="deploy.sh --apply")])
        model = Scripted(final("handled"))
        with patch("micro_cc.claude_loop_.model_call", model):
            await headless.run_headless(self.pd, "continue task 7")
        sent = [b for m in model.inputs[0] if isinstance(m.get("content"), list) for b in m["content"] if b.get("type") == "tool_result"]
        self.assertIn("Call: bash_(", sent[0]["content"])
        self.assertEqual([m["role"] for m in load_msgs(self.pd)], ["user", "assistant", "user", "user", "assistant"])
        self.assertEqual(self.rows(), 5)

    def test_checkpoint_upsert_replaces_and_erases(self):
        store_checkpoint(self.pd, "first", 3, 10)
        store_checkpoint(self.pd, "second", 5, 20)
        self.assertEqual(load_checkpoint(self.pd), {"content": "second", "as_of_index": 5, "folded_tokens": 20, "system_state": None})
        msg_store_.erase_checkpoint(self.pd)
        self.assertIsNone(load_checkpoint(self.pd))


if __name__ == "__main__":
    unittest.main()
