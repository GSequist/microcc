"""Windowed load: load_msgs parses only the rows from the checkpoint on (opening one already-folded row before it, so
it is never empty), reading messages.jsonl backwards from its end; search_msgs still reads every row. Rewind cuts the
file. The model is sent exactly what a whole-transcript load sends. Real: msg_store_, claude_loop_, the web server.
Postgres tests (and the embedding-app mirror flow) run when MICRO_CC_TEST_POSTGRES_URL is set.
"""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_HOME = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from micro_cc import claude_loop_ as loop_mod  # noqa: E402
from micro_cc.postgres_store import pg_store_  # noqa: E402
from micro_cc.utils import msg_store_, system_prompt_  # noqa: E402
from micro_cc.utils.helpers import project_hash  # noqa: E402
from micro_cc.utils.msg_normalize_ import WINDOW_KEY, window_base  # noqa: E402
from micro_cc.utils.msg_store_ import (  # noqa: E402
    _all_rows, _get_storage_dir, load_checkpoint, load_msgs, rewind_msgs, search_msgs, store_checkpoint, store_msgs,
)
from micro_cc.utils.system_prompt_ import HEAD_KEY, PATCH_KEY  # noqa: E402
from test_use_tool_dispatcher import LoopCase, Scripted, final  # noqa: E402

PG_URL = os.environ.get("MICRO_CC_TEST_POSTGRES_URL", "")


def transcript(n: int) -> list:
    """n rows alternating user/assistant; row 0 carries the system head, row 10 a patch."""
    rows = []
    for i in range(n):
        row = {"role": "user" if i % 2 == 0 else "assistant", "content": f"row {i}"}
        if i == 0:
            row[HEAD_KEY] = {"date": "Monday", "skills": "s1"}
        if i == 10:
            row[PATCH_KEY] = {"date": "Tuesday"}
        rows.append(row)
    return rows


def fold(pd: str, rows: list, at: int, summary: str = "summary") -> None:
    store_checkpoint(pd, summary, at, 100, system_prompt_.applied(rows[:at]))


class PagingTests(unittest.TestCase):
    def setUp(self):
        self.pd = tempfile.mkdtemp()
        msg_store_.claim_writer(self.pd)

    def test_window_starts_at_the_checkpoint_and_store_only_appends(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 20)
        msgs = load_msgs(self.pd)
        self.assertEqual(window_base(msgs), 19)
        self.assertEqual([m["content"] for m in msgs], [f"row {i}" for i in range(19, 30)])
        self.assertEqual(msgs[0][HEAD_KEY], {"date": "Tuesday", "skills": "s1"})  # head + the patch at row 10
        msgs.append({"role": "user", "content": "row 30"})
        store_msgs(self.pd, msgs)
        self.assertEqual(len(_all_rows(self.pd)), 31)
        self.assertEqual([m["content"] for m in _all_rows(self.pd)], [f"row {i}" for i in range(31)])

    def test_search_reaches_before_the_window(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 20)
        hit = search_msgs(self.pd, "row 3", limit=1)
        self.assertIn("row 3", hit[0]["snippet"])  # before the window (index: the row locally, the row id on Postgres, as before)

    def test_rewind_past_the_checkpoint_restores_the_earlier_fold(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 10, "first")
        fold(self.pd, rows, 20, "second")
        kept = rewind_msgs(self.pd, 15)
        self.assertEqual(load_checkpoint(self.pd)["content"], "first")
        self.assertEqual(window_base(kept), 9)
        self.assertEqual([m["content"] for m in kept], [f"row {i}" for i in range(9, 15)])
        self.assertEqual(len(_all_rows(self.pd)), 15)
        rewind_msgs(self.pd, 4)
        self.assertIsNone(load_checkpoint(self.pd))
        self.assertEqual(len(load_msgs(self.pd)), 4)

    def test_a_fold_at_the_very_end_never_empties_the_window(self):
        """Regression: as_of == row count used to load [], lose the base, and the next store wiped the history."""
        rows = transcript(10)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 10)
        msgs = load_msgs(self.pd)
        self.assertEqual(window_base(msgs), 9)
        msgs.append({"role": "user", "content": "row 10"})
        store_msgs(self.pd, msgs)
        self.assertEqual(len(_all_rows(self.pd)), 11)
        kept = rewind_msgs(self.pd, 10)  # a rewind to exactly the checkpoint
        self.assertEqual(len(_all_rows(self.pd)), 10)
        self.assertEqual(window_base(kept), 9)

    def test_a_list_from_before_a_rewind_is_refused_not_written(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 20)
        stale = load_msgs(self.pd)  # base 19
        rewind_msgs(self.pd, 12)  # another tab rewinds below it
        stale.append({"role": "user", "content": "late"})
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, stale)
        self.assertEqual(len(_all_rows(self.pd)), 12)

    def test_the_injected_head_is_never_stored(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 20)
        msgs = load_msgs(self.pd)
        self.assertIn(HEAD_KEY, msgs[0])
        rewind_msgs(self.pd, 25)  # stores the window again
        self.assertNotIn(HEAD_KEY, _all_rows(self.pd)[19])


class LocalFileTests(unittest.TestCase):
    """messages.jsonl is only appended to and cut: a rewind never rewrites it, a bad row keeps its place."""

    def setUp(self):
        self.pd = tempfile.mkdtemp()
        msg_store_.claim_writer(self.pd)
        self.jsonl = _get_storage_dir(self.pd) / "messages.jsonl"

    def test_search_index_is_the_row(self):
        store_msgs(self.pd, transcript(12))
        self.assertEqual(search_msgs(self.pd, "row 3", limit=1)[0]["index"], 3)

    def test_rewind_truncates_in_place(self):
        store_msgs(self.pd, transcript(20))
        inode = self.jsonl.stat().st_ino
        rewind_msgs(self.pd, 8)
        self.assertEqual(self.jsonl.stat().st_ino, inode)  # same file: truncated, not copied
        self.assertEqual(len(self.jsonl.read_text().splitlines()), 8)

    def test_bad_rows_keep_their_place(self):
        store_msgs(self.pd, transcript(6))
        lines = self.jsonl.read_text().splitlines()
        lines[2] = '{"role": "user", "content": ""}'  # valid JSON, invalid message
        lines[3] = '{"role": "assist'  # corrupt mid-file
        self.jsonl.write_text("\n".join(lines) + "\n")
        msg_store_._persisted.clear()  # read by a new process
        msgs = load_msgs(self.pd)
        self.assertEqual([m["content"] for m in msgs][4:], ["row 4", "row 5"])  # still row i at msgs[i]
        msgs.append({"role": "user", "content": "row 6"})
        store_msgs(self.pd, msgs)
        self.assertEqual(len(_all_rows(self.pd)), 7)

class ReviewRegressionTests(LoopCase):
    """Each test pins a finding from the round-4 review."""

    def setUp(self):
        super().setUp()
        self.pd = tempfile.mkdtemp()

    def test_rows_larger_than_a_read_chunk_come_back_whole(self):
        big = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{i} " + "x" * 700_000} for i in range(6)]
        store_msgs(self.pd, big)
        self.assertEqual([m["content"][:2] for m in _all_rows(self.pd)], [f"{i} " for i in range(6)])
        fold(self.pd, big, 4)
        self.assertEqual([m["content"][:2] for m in load_msgs(self.pd)], ["3 ", "4 ", "5 "])

    def test_an_unleased_load_then_a_store_never_appends_onto_a_torn_line(self):
        store_msgs(self.pd, transcript(2))
        msg_store_.release_writer(self.pd)
        with open(_get_storage_dir(self.pd) / "messages.jsonl", "a") as f:
            f.write('{"role": "user", "content": "to')  # a crash mid-append
        msgs = load_msgs(self.pd)  # a reader: it may not cut the file
        msgs.append({"role": "user", "content": "row 2"})
        store_msgs(self.pd, msgs)  # takes the lease: recounts as the writer, cutting the torn line first
        self.assertEqual([m["content"] for m in _all_rows(self.pd)], ["row 0", "row 1", "row 2"])

    def test_repair_mid_history_never_adds_a_row(self):
        rows = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "bash_", "input": {"command": "ls"}}]},
                {"role": "assistant", "content": "done"}]
        store_msgs(self.pd, rows)
        msgs = load_msgs(self.pd)
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[1]["content"][0]["type"], "text")  # the unanswered call, said in words
        store_msgs(self.pd, msgs)
        self.assertEqual(len(_all_rows(self.pd)), 3)

    async def test_a_fold_that_finishes_after_a_rewind_stores_nothing(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        msgs = load_msgs(self.pd)

        async def summarise_while_the_user_rewinds(*_a, **_k):
            rewind_msgs(self.pd, 10)
            return "a summary of rows that are gone now"
        with patch.object(msg_store_, "_call_summary_model", summarise_while_the_user_rewinds), \
                patch.object(msg_store_, "compaction_trigger_for", lambda *_: 0):
            await msg_store_.compact_checkpoint(self.pd, msgs, 30, "fake")
        self.assertIsNone(load_checkpoint(self.pd))

    def test_a_stale_list_is_refused_even_when_it_still_overlaps_the_file(self):
        """The gap the length check missed: rewound rows must not come back from a list loaded before the rewind."""
        rows = transcript(6)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 3)
        stale = load_msgs(self.pd)  # a window: rows 2..5
        rewind_msgs(self.pd, 3)  # rows 3..5 are gone; row 2 is still on disk, so the stale window overlaps it
        stale.append({"role": "user", "content": "late"})
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, stale)
        self.assertEqual([m["content"] for m in _all_rows(self.pd)], ["row 0", "row 1", "row 2"])
        fresh = load_msgs(self.pd)  # a reload is stamped current: storing works again
        fresh.append({"role": "user", "content": "row 3"})
        store_msgs(self.pd, fresh)
        self.assertEqual(len(_all_rows(self.pd)), 4)

    def test_a_whole_list_loaded_before_a_rewind_or_an_erase_is_refused_too(self):
        store_msgs(self.pd, transcript(6))
        before_rewind = load_msgs(self.pd)  # no checkpoint yet: the whole list
        rewind_msgs(self.pd, 3)
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, before_rewind)
        before_erase = load_msgs(self.pd)
        msg_store_.erase_msgs(self.pd)
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, before_erase)
        self.assertEqual(_all_rows(self.pd), [])

    def test_a_second_turn_beside_a_parked_one_never_loses_rows(self):
        """Incident 2026-11-26: a session message arrived while a question was open and started a second turn on the
        same history; the parked turn then ended and stored its shorter list, which replaced the file and deleted the
        second turn's rows. A list load_msgs gave must refuse to replace rows it never saw."""
        store_msgs(self.pd, [{"role": "user", "content": "make a deck"}])
        first = load_msgs(self.pd)  # turn 1
        first.append({"role": "assistant", "content": [{"type": "tool_use", "id": "q", "name": "ask_user_question_tool_", "input": {}}]})
        store_msgs(self.pd, first)  # parked on the question
        second = load_msgs(self.pd)  # turn 2, started by the incoming message
        second.append({"role": "user", "content": "[incoming from peer] here is the explainer"})
        store_msgs(self.pd, second)
        first.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "q", "content": "Not run", "is_error": True}]})
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, first)  # used to replace the file: the peer's reply was gone
        self.assertIn("[incoming from peer] here is the explainer", [m["content"] for m in _all_rows(self.pd)])

    def test_the_gate_skips_harness_nudges(self):
        store_msgs(self.pd, [{"role": "user", "content": "deploy the site"},
                             {"role": "user", "content": "<system-reminder>emit a call</system-reminder>", "_ephemeral": True}])
        self.assertEqual(msg_store_.last_typed_request(self.pd), "deploy the site")


class SameRequestTests(LoopCase):
    """The point of the design: a window and the full transcript produce the identical API request."""

    async def test_window_and_full_history_send_the_same_input(self):
        rows = transcript(30)
        checkpoint = {"content": "summary", "as_of_index": 20, "folded_tokens": 100,
                      "system_state": system_prompt_.applied(rows[:20])}
        window = [dict(r) for r in rows[19:]]  # what load_msgs builds: from one row before the checkpoint
        window[0][WINDOW_KEY], window[0][HEAD_KEY] = 19, checkpoint["system_state"]
        sent = []
        for msgs in ([dict(r) for r in rows], window):
            model = Scripted(final("ok"))
            with patch.object(loop_mod, "load_checkpoint", lambda _: checkpoint), \
                    patch.object(loop_mod, "store_msgs", lambda *_: None):
                await self.run_loop(model, msgs, query="next")
            # What the wires read: storage-only keys (window row, head, patch) are dropped by every adapter.
            sent.append([{k: v for k, v in m.items() if k not in (WINDOW_KEY, HEAD_KEY, PATCH_KEY)} for m in model.inputs[0]])
        self.assertEqual(sent[0], sent[1])
        self.assertIn("summary", json.dumps(sent[1]))


class WebRewindTests(unittest.TestCase):
    def test_rewind_options_are_row_numbers_and_cut_those_rows(self):
        from fastapi.testclient import TestClient
        from micro_cc.webui import server, session

        pd = tempfile.mkdtemp()
        rows = transcript(30)
        store_msgs(pd, rows)
        fold(pd, rows, 20)
        session.init(pd, msgs=[], model="fake", trim_budget=100_000)
        with TestClient(server.app) as client:
            self.assertEqual(len(client.get("/api/messages").json()["messages"]), 11)  # rows 19..29
            options = [o["index"] for o in client.get("/api/rewind").json()["options"]]
            self.assertEqual(options, list(range(20, 30, 2)))  # the typed user rows in the window, by row number
            done = client.post("/api/rewind", json={"index": 24}).json()
            self.assertEqual(done["rewound_text"], "row 24")
            self.assertEqual(len(_all_rows(pd)), 24)


class EmbeddingTests(LoopCase):
    """What an embedding app relies on: whole lists still store, the sink keeps a complete copy, leases are released."""

    def setUp(self):
        super().setUp()
        self.pd = tempfile.mkdtemp()

    def test_a_whole_list_shorter_than_the_file_still_replaces_it(self):
        store_msgs(self.pd, transcript(10))
        store_msgs(self.pd, transcript(4))  # an app's own copy, or a list rewound in memory: replace, as before
        self.assertEqual([m["content"] for m in load_msgs(self.pd)], [f"row {i}" for i in range(4)])

    def test_the_sink_gets_the_window_and_the_rows_it_lacks(self):
        rows = transcript(30)
        store_msgs(self.pd, rows)
        fold(self.pd, rows, 20)
        got = []
        msg_store_.set_sink(lambda _pd, msgs: got.append((window_base(msgs), len(msgs))))
        self.addCleanup(msg_store_.set_sink, None)
        msgs = load_msgs(self.pd)
        msgs.append({"role": "user", "content": "row 30"})
        store_msgs(self.pd, msgs)  # no hydrate in this process: the sink's extent is unknown, it gets everything once
        msgs.append({"role": "assistant", "content": "row 31"})
        store_msgs(self.pd, msgs)  # from then on just the window
        self.assertEqual(got, [(0, 31), (19, 13)])

    def test_the_gate_sees_a_request_older_than_the_window(self):
        from micro_cc.utils.gate_check_ import _last_user_text, _request_before_window
        rows = [{"role": "user", "content": "deploy the site"}]
        for i in range(12):  # a long autonomous run: tool calls and their results, no typed request
            rows.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "bash_", "input": {"command": "ls"}}]})
            rows.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]})
        store_msgs(self.pd, rows)
        window = load_msgs(self.pd)[20:]  # what a window past the request holds
        self.assertEqual(_last_user_text(window), "")
        self.assertEqual(_request_before_window(self.pd), "deploy the site")

    async def test_headless_releases_its_lease_when_the_run_ends(self):
        from micro_cc import start_headless_ as headless
        store_msgs(self.pd, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
        with patch("micro_cc.claude_loop_.model_call", Scripted(final("STATUS: DONE — ok"))):
            await headless.run_headless(self.pd, "again", wait_timeout=0)
        self.assertNotIn(str(_get_storage_dir(self.pd)), msg_store_._leases)


@unittest.skipUnless(PG_URL, "set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
class OrchestratorFlowTests(LoopCase):
    """An embedding app's calls: hydrate from Postgres, run_headless locally, mirror every store back."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"MICRO_CC_MIRROR_POSTGRES_URL": PG_URL, "MICRO_CC_POSTGRES_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        self.pd = tempfile.mkdtemp()
        self.addCleanup(self.wipe)
        msg_store_.set_sink(lambda pd, msgs: pg_store_.store_msgs(pd, msgs))
        self.addCleanup(msg_store_.set_sink, None)

    def wipe(self):
        with pg_store_._connect() as conn:
            for table in ("micro_cc_checkpoints", "micro_cc_messages", "micro_cc_sessions"):
                conn.execute(f"DELETE FROM {table} WHERE project_hash = %s", (project_hash(self.pd),))

    async def test_two_tickets_in_one_process(self):
        from micro_cc import start_headless_ as headless
        for n, reply in enumerate(["STATUS: DONE — one", "STATUS: DONE — two"]):
            msg_store_.hydrate_local_msgs(self.pd, pg_store_.load_msgs(self.pd))  # microcc_bridge.hydrate
            with patch("micro_cc.claude_loop_.model_call", Scripted(final(reply))):
                result = await headless.run_headless(self.pd, f"ticket {n}", wait_timeout=0)
            self.assertEqual(result["status"], "DONE")
        mirrored = [m["content"] for m in pg_store_.load_msgs(self.pd)]
        self.assertEqual(len(mirrored), 4)
        self.assertEqual(mirrored[-1], "STATUS: DONE — two")
        self.assertEqual(mirrored, [m["content"] for m in _all_rows(self.pd)])  # Postgres = local


    def test_a_fresh_container_starts_from_the_last_summary(self):
        """The cron case: the container (and its local summary.json) is gone after every run."""
        import shutil
        rows = transcript(30)
        msg_store_.hydrate_local_msgs(self.pd, [])
        store_msgs(self.pd, rows)  # ticket 1: the sink mirrors the rows
        fold(self.pd, rows, 20)  # ticket 1 folds: the checkpoint is mirrored too
        self.assertEqual(pg_store_.load_checkpoint(self.pd)["as_of_index"], 20)
        msg_store_.release_writer(self.pd)
        shutil.rmtree(_get_storage_dir(self.pd))  # the container is wiped
        msg_store_.hydrate_local_msgs(self.pd, pg_store_.load_msgs(self.pd))  # ticket 2
        self.assertEqual(load_checkpoint(self.pd)["content"], "summary")
        self.assertEqual(window_base(load_msgs(self.pd)), 19)  # paged from the summary, nothing to fold again
        rewind_msgs(self.pd, 15)  # a rewind below the summary reaches Postgres too
        self.assertIsNone(pg_store_.load_checkpoint(self.pd))


@unittest.skipUnless(PG_URL, "set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
class WindowedMirrorTests(OrchestratorFlowTests):
    """The same flow on a history past its first summary: local runs paged, the Postgres copy complete."""

    def setUp(self):
        super().setUp()
        self.failing = False

        def sink(pd, msgs):
            if self.failing:
                raise ConnectionError("postgres down")
            pg_store_.store_msgs(pd, msgs)
        msg_store_.set_sink(sink)

    def pg_rows(self):
        return [m["content"] for m in pg_store_.load_msgs(self.pd)]

    def test_paged_runs_keep_the_mirror_complete_through_a_failure_and_a_rewind(self):
        rows = transcript(30)
        pg_store_.store_msgs(self.pd, rows)  # a long ticket history already in Postgres
        msg_store_.hydrate_local_msgs(self.pd, pg_store_.load_msgs(self.pd))
        fold(self.pd, rows, 20)  # past its first summary: load_msgs returns a window
        msgs = load_msgs(self.pd)
        self.assertEqual(window_base(msgs), 19)

        msgs.append({"role": "user", "content": "row 30"})
        store_msgs(self.pd, msgs)  # the sink gets only the window: Postgres appends row 30
        self.assertEqual(len(self.pg_rows()), 31)

        self.failing = True  # Postgres unreachable for one store
        msgs.append({"role": "assistant", "content": "row 31"})
        store_msgs(self.pd, msgs)
        self.assertEqual(len(self.pg_rows()), 31)
        self.failing = False
        msgs = load_msgs(self.pd)
        msgs.append({"role": "user", "content": "row 32"})
        store_msgs(self.pd, msgs)  # this call also sends row 31, which the failed one missed
        self.assertEqual(self.pg_rows(), [m["content"] for m in _all_rows(self.pd)])
        self.assertEqual(len(self.pg_rows()), 33)

        with patch.object(pg_store_, "store_msgs", wraps=pg_store_.store_msgs) as sink_store:
            rewind_msgs(self.pd, 25)  # the mirror loses the cut rows too: cut in place, not re-sent whole
        self.assertEqual(self.pg_rows(), [f"row {i}" for i in range(25)])
        self.assertTrue(all(len(c.args[1]) < 25 for c in sink_store.call_args_list))


    def test_an_outage_after_a_killed_ticket_never_wedges_the_mirror(self):
        """Regression (review round 3): hydrate adds a repaired row Postgres lacks, Postgres goes down, a fold moves
        the window; the mirror used to raise forever after. A failed call now resets, the next sends everything."""
        rows = transcript(19) + [{"role": "assistant", "content": [{"type": "tool_use", "id": "k", "name": "bash_", "input": {"command": "ls"}}]}]
        pg_store_.store_msgs(self.pd, rows)  # killed mid-call: Postgres has 20 rows, hydrate gives 21
        msg_store_.hydrate_local_msgs(self.pd, pg_store_.load_msgs(self.pd))
        self.failing = True
        msgs = load_msgs(self.pd)
        for i in range(4):
            msgs.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"x{i}"})
            store_msgs(self.pd, msgs)
        store_checkpoint(self.pd, "S", 24, 0, {"date": "d"})  # a fold during the outage
        self.failing = False
        msgs = load_msgs(self.pd)
        msgs.append({"role": "user", "content": "after"})
        store_msgs(self.pd, msgs)
        self.assertEqual(self.pg_rows(), [m["content"] for m in _all_rows(self.pd)])


@unittest.skipUnless(PG_URL, "set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
class PostgresPagingTests(PagingTests):
    def setUp(self):
        env = patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": PG_URL})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MICRO_CC_MIRROR_POSTGRES_URL", None)
        self.pd = tempfile.mkdtemp()
        self.addCleanup(self.wipe)

    def wipe(self):
        with pg_store_._connect() as conn:
            for table in ("micro_cc_checkpoints", "micro_cc_messages", "micro_cc_sessions"):
                conn.execute(f"DELETE FROM {table} WHERE project_hash = %s", (project_hash(self.pd),))


if __name__ == "__main__":
    unittest.main()
