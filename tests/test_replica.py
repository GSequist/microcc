"""The Postgres copy (MICRO_CC_POSTGRES_URL): messages.jsonl stays the working copy,
Postgres holds the same rows and checkpoints after every write, a fresh machine (a wiped container) continues from
it, one writer at a time across machines, and failures fail loud without losing or resurrecting rows. Broken rows,
torn tails, unstorable text, interrupted calls and a provider switch all survive the trip.
Real: msg_store_, pg_store_, claude_loop_, run_headless, the provider wire builders, a real Postgres, other OS
processes with their own HOME (other machines). Mocked: model_call (scripted). Needs MICRO_CC_TEST_POSTGRES_URL.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

_TMP_HOME = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from micro_cc import start_headless_ as headless  # noqa: E402
from micro_cc.models import ContentBlock, Response  # noqa: E402
from micro_cc.models.apis import anthropic_messages, openai_chat, openai_responses  # noqa: E402
from micro_cc.models.client import _origin, drop_foreign_thinking  # noqa: E402
from micro_cc.postgres_store import pg_store_  # noqa: E402
from micro_cc.utils import msg_store_, system_prompt_  # noqa: E402
from micro_cc.utils.helpers import project_hash  # noqa: E402
from micro_cc.utils.msg_normalize_ import EPOCH_KEY, UNREADABLE_ROW, window_base  # noqa: E402
from micro_cc.utils.msg_store_ import (  # noqa: E402
    _get_storage_dir, claim_writer, erase_msgs, load_checkpoint, load_msgs, release_writer, rewind_msgs, search_msgs,
    store_checkpoint, store_msgs,
)
from micro_cc.utils.system_prompt_ import HEAD_KEY, PATCH_KEY  # noqa: E402
from test_use_tool_dispatcher import LoopCase, Scripted, final, use  # noqa: E402

PG_URL = os.environ.get("MICRO_CC_TEST_POSTGRES_URL", "")
SRC = str(Path(__file__).resolve().parents[1] / "src")
SYS = [{"role": "system", "content": "sys"}]


def transcript(n: int, start: int = 0) -> list:
    """Rows start..n-1 alternating user/assistant; row 0 carries the system head, row 10 a patch."""
    rows = []
    for i in range(start, n):
        row = {"role": "user" if i % 2 == 0 else "assistant", "content": f"row {i}"}
        if i == 0:
            row[HEAD_KEY] = {"date": "Monday", "skills": "s1"}
        if i == 10:
            row[PATCH_KEY] = {"date": "Tuesday"}
        rows.append(row)
    return rows


def pg_rows(pd: str) -> list:
    with pg_store_._connect() as conn:
        return list(pg_store_.read_rows(conn, pd))


def local_rows(pd: str) -> list:
    path = _get_storage_dir(pd) / "messages.jsonl"
    return [msg_store_._parse_row(pd, line) for line in path.read_bytes().splitlines()] if path.exists() else []


def contents(rows: list) -> list:
    return [r.get("content") for r in rows]


def without_epoch(msgs: list) -> list:
    return [{k: v for k, v in m.items() if k != EPOCH_KEY} for m in msgs]


def fold(pd: str, at: int, summary: str) -> None:
    store_checkpoint(pd, summary, at, 100, system_prompt_.applied(local_rows(pd)[:at]))


@unittest.skipUnless(PG_URL, "set MICRO_CC_TEST_POSTGRES_URL to run against Postgres")
class ReplicaCase(LoopCase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": PG_URL})
        env.start()
        self.addCleanup(env.stop)
        waits = patch.object(msg_store_, "_RETRY_WAITS", (0, 0, 0))
        waits.start()
        self.addCleanup(waits.stop)
        self.pd = self.tmp.name  # run_loop's project_dir
        self.addCleanup(self.wipe)
        self.addCleanup(lambda: release_writer(self.pd))
        self.procs = []
        self.addCleanup(self.stop_procs)

    def wipe(self):
        with pg_store_._connect() as conn:
            for table in ("micro_cc_checkpoints", "micro_cc_messages", "micro_cc_sessions"):
                conn.execute(f"DELETE FROM {table} WHERE project_hash = %s", (project_hash(self.pd),))

    def stop_procs(self):
        for p in self.procs:
            p.kill()
            p.wait()

    def wipe_local(self):
        """This machine's copy gone (a wiped container, a new laptop): only Postgres is left."""
        release_writer(self.pd)
        shutil.rmtree(_get_storage_dir(self.pd))
        msg_store_._rewinds.pop(self.pd, None)

    def assertLevel(self):
        """Postgres holds exactly the local rows, fold log and checkpoint."""
        self.assertEqual(pg_rows(self.pd), local_rows(self.pd))
        log, current = msg_store_._local_checkpoints(self.pd)
        self.assertEqual(pg_store_.load_checkpoint_log(self.pd), log)
        self.assertEqual(pg_store_.load_checkpoint(self.pd), current if current and "as_of_index" in current else None)

    def other_machine(self, code: str, wait: bool = True):
        """Run code in another process with its own HOME (its own ~/.micro-cc), same Postgres; pd is defined."""
        home = tempfile.mkdtemp(prefix="mcc-other-")
        script = (f"import sys, time; sys.path.insert(0, {SRC!r})\n"
                  "from micro_cc.utils.msg_store_ import *\n"
                  f"pd = {self.pd!r}\n" + code)
        env = {**os.environ, "HOME": home}
        if wait:
            return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60)
        p = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, env=env)
        self.procs.append(p)
        return p


class CopyTests(ReplicaCase):
    def test_every_write_reaches_the_copy(self):
        store_msgs(self.pd, transcript(30))
        self.assertLevel()
        fold(self.pd, 20, "S20")
        self.assertLevel()
        msgs = load_msgs(self.pd)
        self.assertEqual(window_base(msgs), 19)
        msgs.append({"role": "assistant", "content": "row 30"})
        store_msgs(self.pd, msgs)  # a window: only row 30 travels
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 31)
        rewind_msgs(self.pd, 15)  # below the fold: no checkpoint left
        self.assertLevel()
        self.assertEqual(contents(pg_rows(self.pd)), [f"row {i}" for i in range(15)])
        self.assertIsNone(pg_store_.load_checkpoint(self.pd))
        erase_msgs(self.pd)
        self.assertLevel()
        self.assertEqual(pg_rows(self.pd), [])

    def test_a_fresh_machine_continues_where_the_last_one_stopped(self):
        store_msgs(self.pd, transcript(30))
        fold(self.pd, 20, "S20")
        before = load_msgs(self.pd)
        self.wipe_local()
        self.assertIsNone(claim_writer(self.pd))
        self.assertLevel()
        after = load_msgs(self.pd)
        self.assertEqual(without_epoch(after), without_epoch(before))  # same window, same injected head
        self.assertEqual(window_base(after), 19)
        self.assertEqual(load_checkpoint(self.pd)["content"], "S20")
        after.append({"role": "assistant", "content": "row 30"})
        store_msgs(self.pd, after)
        self.assertLevel()

    def test_a_rewind_past_a_fold_reaches_the_next_machine(self):
        store_msgs(self.pd, transcript(30))
        fold(self.pd, 20, "S20")
        fold(self.pd, 25, "S25")
        rewind_msgs(self.pd, 22)
        self.assertLevel()
        self.wipe_local()
        claim_writer(self.pd)
        self.assertEqual(load_checkpoint(self.pd)["content"], "S20")
        self.assertEqual(len(local_rows(self.pd)), 22)
        self.assertEqual(window_base(load_msgs(self.pd)), 19)

    def test_a_hydrated_history_is_byte_identical_tool_input_key_order_included(self):
        """A wiped machine rebuilds messages.jsonl from Postgres byte for byte: the prompt sent from it, tool input key
        order included, is the one the cache and the thinking signatures were made over."""
        edit = {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "edit_",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"}}]}
        result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}
        store_msgs(self.pd, transcript(4) + [edit, result])
        original = (_get_storage_dir(self.pd) / "messages.jsonl").read_bytes()
        self.wipe_local()
        self.assertIsNone(claim_writer(self.pd))
        self.assertEqual((_get_storage_dir(self.pd) / "messages.jsonl").read_bytes(), original)
        self.assertEqual(list(load_msgs(self.pd)[4]["content"][0]["input"]), ["file_path", "old_string", "new_string"])

    def test_a_jsonb_column_from_an_older_version_becomes_json(self):
        from micro_cc.postgres_store import schema_
        with pg_store_._connect() as conn:
            conn.execute("ALTER TABLE micro_cc_messages ALTER COLUMN message TYPE jsonb USING message::jsonb")
        with patch.object(schema_, "_messages_table_ready", False), pg_store_._connect() as conn:
            kind = conn.execute("SELECT data_type FROM information_schema.columns WHERE table_name = "
                                "'micro_cc_messages' AND column_name = 'message'").fetchone()[0]
        self.assertEqual(kind, "json")

    def test_search_and_the_gate_read_the_whole_local_history(self):
        store_msgs(self.pd, transcript(30))
        fold(self.pd, 20, "S20")
        self.wipe_local()
        claim_writer(self.pd)
        self.assertEqual([m["index"] for m in search_msgs(self.pd, "row 2")], [29, 28, 27, 26, 25, 24, 23, 22, 21, 20])
        self.assertEqual(search_msgs(self.pd, "role"), [])  # text, not JSON keys
        self.assertEqual(msg_store_.last_typed_request(self.pd), "row 28")


class BackfillTests(ReplicaCase):
    """At claim, whichever side is shorter (or empty) gets what it lacks; diverged copies take Postgres."""

    def test_an_existing_local_history_fills_an_empty_copy(self):
        with patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": ""}):  # months of local use before the copy was on
            store_msgs(self.pd, transcript(30))
            fold(self.pd, 20, "S20")
            release_writer(self.pd)
        self.assertIsNone(claim_writer(self.pd))
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 30)
        self.assertEqual(pg_store_.load_checkpoint(self.pd)["content"], "S20")

    def test_a_machine_that_fell_behind_gets_only_the_missing_rows_appended(self):
        store_msgs(self.pd, transcript(10))
        fold(self.pd, 8, "S8")
        release_writer(self.pd)
        path = _get_storage_dir(self.pd) / "messages.jsonl"
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:6]))  # this machine stopped at row 6
        (_get_storage_dir(self.pd) / "summary.json").unlink()
        (_get_storage_dir(self.pd) / "checkpoints.jsonl").unlink()
        inode = path.stat().st_ino
        self.assertIsNone(claim_writer(self.pd))
        self.assertEqual(path.stat().st_ino, inode)  # appended to, not rewritten
        self.assertLevel()
        self.assertEqual(len(local_rows(self.pd)), 10)
        self.assertEqual(load_checkpoint(self.pd)["content"], "S8")  # Postgres's checkpoint came with the rows

    def test_diverged_copies_take_postgres(self):
        store_msgs(self.pd, transcript(10))
        release_writer(self.pd)
        with pg_store_._connect() as conn:  # another machine rewound to 8 and wrote on
            conn.execute("DELETE FROM micro_cc_messages WHERE project_hash = %s AND row_index >= 8", (project_hash(self.pd),))
            for i, text in ((8, "theirs 8"), (9, "theirs 9"), (10, "theirs 10")):
                conn.execute("INSERT INTO micro_cc_messages (project_hash, row_index, message) VALUES (%s, %s, %s)",
                             (project_hash(self.pd), i, json.dumps({"role": "user" if i % 2 == 0 else "assistant", "content": text})))
        claim_writer(self.pd)
        self.assertLevel()
        self.assertEqual(contents(local_rows(self.pd))[-3:], ["theirs 8", "theirs 9", "theirs 10"])

    def test_a_long_backfill_goes_in_batches_and_resumes_after_a_failure(self):
        with patch.dict(os.environ, {"MICRO_CC_POSTGRES_URL": ""}):
            store_msgs(self.pd, transcript(10))
            release_writer(self.pd)
        real, calls = pg_store_.append_rows, []

        def flaky(conn, pd, start, rows):
            calls.append((start, len(rows)))
            if len(calls) == 2:
                raise ConnectionError("dropped")
            return real(conn, pd, start, rows)

        with patch.object(msg_store_, "_PUSH_BATCH", 3), patch.object(pg_store_, "append_rows", flaky):
            with self.assertRaises(ConnectionError):
                claim_writer(self.pd)
            self.assertEqual(contents(pg_rows(self.pd)), [f"row {i}" for i in range(3)])  # a clean prefix
            self.assertIsNone(claim_writer(self.pd))  # continues from row 3
        self.assertLevel()
        self.assertEqual(calls[:2], [(0, 3), (3, 3)])
        self.assertEqual(calls[2], (3, 3))


class LeaseTests(ReplicaCase):
    def test_another_machine_cannot_take_the_writer_until_this_one_lets_go(self):
        self.assertIsNone(claim_writer(self.pd))
        self.assertEqual(self.other_machine("print(claim_writer(pd))").stdout.strip(), "-1")
        release_writer(self.pd)
        self.assertEqual(self.other_machine("print(claim_writer(pd))").stdout.strip(), "None")

    def test_a_killed_writer_frees_its_lock(self):
        p = self.other_machine("claim_writer(pd); print('held', flush=True); time.sleep(60)", wait=False)
        self.assertEqual(p.stdout.readline().strip(), "held")
        self.assertEqual(claim_writer(self.pd), -1)
        p.kill()
        p.wait()
        for _ in range(50):  # Postgres notices the closed connection within moments
            if claim_writer(self.pd) is None:
                break
            subprocess.run(["sleep", "0.1"])
        self.assertIn(str(_get_storage_dir(self.pd)), msg_store_._leases)

    async def test_headless_on_a_project_another_machine_holds_fails_cleanly(self):
        p = self.other_machine("claim_writer(pd); print('held', flush=True); time.sleep(60)", wait=False)
        p.stdout.readline()
        result = await headless.run_headless(self.pd, "go", wait_timeout=0)
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("another micro-cc", result["summary"])
        self.assertEqual(pg_rows(self.pd), [])


class FailureTests(ReplicaCase):
    def down(self, *names):
        """Postgres unreachable for these pg_store_ calls."""
        import psycopg
        patches = [patch.object(pg_store_, n, side_effect=psycopg.OperationalError("server closed the connection"))
                   for n in names]
        for p in patches:
            p.start()
        return patches

    def test_postgres_down_mid_run_fails_loud_then_the_next_write_catches_up(self):
        store_msgs(self.pd, transcript(3))
        patches = self.down("append_rows")
        msgs = load_msgs(self.pd) + [{"role": "assistant", "content": "row 3"}]
        with self.assertRaises(RuntimeError) as e:
            store_msgs(self.pd, msgs)
        self.assertIn("on local disk", str(e.exception))
        self.assertEqual(len(local_rows(self.pd)), 4)  # never lost
        self.assertEqual(len(pg_rows(self.pd)), 3)
        for p in patches:
            p.stop()
        msgs = load_msgs(self.pd) + [{"role": "user", "content": "row 4"}]
        store_msgs(self.pd, msgs)
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 5)

    def test_rows_a_run_could_not_send_go_with_the_next_claim(self):
        store_msgs(self.pd, transcript(3))
        patches = self.down("append_rows")
        with self.assertRaises(RuntimeError):
            store_msgs(self.pd, load_msgs(self.pd) + [{"role": "assistant", "content": "row 3"}])
        release_writer(self.pd)  # its last send fails too: logged
        for p in patches:
            p.stop()
        self.assertIsNone(claim_writer(self.pd))
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 4)

    def test_a_cut_that_never_reached_the_copy_is_not_resurrected(self):
        store_msgs(self.pd, transcript(30))
        patches = self.down("cut_rows", "replace_rows")
        with self.assertRaises(RuntimeError):
            rewind_msgs(self.pd, 15)  # local cut; the copy keeps 30 rows, marked stale
        release_writer(self.pd)
        for p in patches:
            p.stop()
        self.assertTrue(msg_store_._stale_marker(self.pd).exists())
        claim_writer(self.pd)  # this machine's 15 rows replace the copy's 30
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 15)
        self.assertFalse(msg_store_._stale_marker(self.pd).exists())

    def test_a_replace_that_fails_leaves_the_copy_whole(self):
        store_msgs(self.pd, transcript(5))
        with patch.object(pg_store_, "_touch_session", side_effect=RuntimeError("dropped mid-transaction")):
            with self.assertRaises(RuntimeError):
                store_msgs(self.pd, [{"role": "user", "content": "an app's own shorter copy"}])
        self.assertEqual(len(pg_rows(self.pd)), 5)  # the old rows, not nothing
        store_msgs(self.pd, load_msgs(self.pd))  # back up: the marked replace goes through
        self.assertLevel()

    def test_a_copy_changed_behind_this_writer_is_refused_not_overwritten(self):
        store_msgs(self.pd, transcript(3))
        with pg_store_._connect() as conn:  # an old micro-cc, or a bug, writing without the lock
            conn.execute("INSERT INTO micro_cc_messages (project_hash, row_index, message) VALUES (%s, 3, %s)",
                         (project_hash(self.pd), json.dumps({"role": "assistant", "content": "foreign"})))
        with self.assertRaises(pg_store_.ReplicaConflict):
            store_msgs(self.pd, load_msgs(self.pd) + [{"role": "assistant", "content": "mine"}])
        self.assertEqual(contents(pg_rows(self.pd))[-1], "foreign")  # kept
        self.assertEqual(contents(local_rows(self.pd))[-1], "mine")  # kept too: nothing lost on either side


class BrokenRowTests(ReplicaCase):
    def test_a_broken_row_in_the_copy_keeps_its_place_on_a_fresh_machine(self):
        store_msgs(self.pd, transcript(4))
        with pg_store_._connect() as conn:
            conn.execute("UPDATE micro_cc_messages SET message = %s WHERE project_hash = %s AND row_index = 1",
                         (json.dumps({"role": "assistant"}), project_hash(self.pd)))  # no content: invalid
        self.wipe_local()
        claim_writer(self.pd)
        msgs = load_msgs(self.pd)
        self.assertEqual(len(msgs), 4)
        self.assertEqual(msgs[1]["content"], UNREADABLE_ROW["content"])  # a placeholder, numbering kept
        self.assertEqual(msgs[2]["content"], "row 2")
        store_msgs(self.pd, msgs + [{"role": "user", "content": "row 4"}])
        self.assertEqual(len(pg_rows(self.pd)), 5)
        self.assertEqual(pg_rows(self.pd)[1], {"role": "assistant"})  # the copy keeps what it had

    def test_a_torn_local_tail_and_the_copy_agree_after_a_crash(self):
        store_msgs(self.pd, transcript(3))
        release_writer(self.pd)
        with open(_get_storage_dir(self.pd) / "messages.jsonl", "a") as f:
            f.write('{"role": "user", "content": "tor')  # killed mid-append: Postgres never got it
        self.assertIsNone(claim_writer(self.pd))  # cuts the torn line, then compares: level, no conflict
        self.assertLevel()
        self.assertEqual(len(pg_rows(self.pd)), 3)

    def test_a_crash_between_the_local_write_and_the_copy(self):
        store_msgs(self.pd, transcript(3))
        release_writer(self.pd)
        with open(_get_storage_dir(self.pd) / "messages.jsonl", "a") as f:
            f.write(json.dumps({"role": "assistant", "content": "row 3", "ts": "t"}) + "\n")  # on disk, not sent
        claim_writer(self.pd)
        self.assertLevel()
        self.assertEqual(contents(pg_rows(self.pd))[-1], "row 3")

    def test_text_postgres_cannot_hold_is_stored_the_same_on_both_sides(self):
        text = "binary a\x00b, undecodable \udc80, emoji \U0001F600"
        store_msgs(self.pd, [{"role": "user", "content": "q"},
                             {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "bash_", "input": {"c": "\x00"}}]},
                             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}])
        self.assertLevel()
        stored = pg_rows(self.pd)[2]["content"][0]["content"]
        self.assertEqual(stored, "binary a�b, undecodable �, emoji \U0001F600")

    async def test_an_interrupted_run_resumes_on_a_fresh_container(self):
        call = {"role": "assistant", "content": [{"type": "tool_use", "id": "k", "name": "bash_", "input": {"command": "make"}}]}
        store_msgs(self.pd, [{"role": "user", "content": "task 3"}, call])  # killed mid-call
        self.wipe_local()  # the container, its sidecar with it, is gone
        with patch("micro_cc.claude_loop_.model_call", Scripted(final("STATUS: DONE — rebuilt"))):
            result = await headless.run_headless(self.pd, None, wait_timeout=0)
        self.assertEqual(result["status"], "DONE")
        rows = pg_rows(self.pd)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "user", "assistant"])
        self.assertIn("may have partly run", rows[2]["content"][0]["content"])
        self.assertEqual(rows, local_rows(self.pd))


class MigrationTests(ReplicaCase):
    def test_rows_written_before_row_index_are_numbered_once_in_their_old_order(self):
        from micro_cc.postgres_store import schema_
        phash = project_hash(self.pd)
        with pg_store_._connect() as conn:  # an older micro-cc's rows: no row_index, read order = id order
            conn.execute("INSERT INTO micro_cc_sessions (project_hash, project_dir) VALUES (%s, %s)", (phash, self.pd))
            for i in range(5):
                conn.execute("INSERT INTO micro_cc_messages (project_hash, message) VALUES (%s, %s)",
                             (phash, json.dumps({"role": "user" if i % 2 == 0 else "assistant", "content": f"old {i}"})))
        with patch.object(schema_, "_messages_table_ready", False):
            pg_store_._connect().close()  # the next start of a new micro-cc numbers them
        self.assertIsNone(claim_writer(self.pd))
        self.assertEqual(contents(local_rows(self.pd)), [f"old {i}" for i in range(5)])
        store_msgs(self.pd, load_msgs(self.pd) + [{"role": "assistant", "content": "new 5"}])
        self.assertLevel()


class ProviderSwitchTests(ReplicaCase):
    """History written on one provider, carried by the copy to a fresh machine, sent to another provider."""

    async def history(self, origin: str, reasoning: dict, reply_reasoning: dict, tool_id: str) -> list:
        tool_turn = Response(content=[ContentBlock(type="thinking", **reasoning), ContentBlock(type="text", text="Checking."),
                                      use(tool_id, "get_weather", {"city": "Wien"})], usage={"input": 10, "output": 1})
        reply = Response(content=[ContentBlock(type="thinking", **reply_reasoning), ContentBlock(type="text", text="Wien is 21c.")],
                         usage={"input": 10, "output": 1})
        msgs = []
        # The test replays SYS + msgs, so the loop must have sent (and stamped against) SYS as its system prompt.
        with patch("micro_cc.claude_loop_.thinking_origin", lambda *a: origin), \
             patch("micro_cc.claude_loop_.system_prompt_text_.render", lambda *a: SYS):
            await self.run_loop(Scripted(tool_turn, reply), msgs, query="weather in Wien?")
        self.assertLevel()
        self.wipe_local()
        claim_writer(self.pd)
        return load_msgs(self.pd)

    def assertToolsPaired(self, out: list):
        for i, m in enumerate(out):
            uses = [b["id"] for b in m.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use"]
            if uses:
                answered = [b["tool_use_id"] for b in out[i + 1]["content"] if b.get("type") == "tool_result"]
                self.assertEqual(answered, uses)

    async def test_openai_history_continues_on_anthropic_and_litellm(self):
        origin = _origin("openai", "gpt-5.5", SYS)
        msgs = await self.history(origin, {"thinking": "plan", "signature": "enc-1", "id": "rs_1"},
                                  {"thinking": "answer", "signature": "enc-2", "id": "rs_2"}, "call_9fz|fc_1")
        # Anthropic (and Foundry, Bedrock, Vertex: one builder): foreign reasoning dropped, ids made legal and paired.
        _, out = anthropic_messages._build_messages(drop_foreign_thinking(SYS + msgs, _origin("anthropic", "m", SYS)), None, None)
        blocks = [b for m in out if isinstance(m["content"], list) for b in m["content"]]
        self.assertFalse([b for b in blocks if b.get("type") == "thinking"])
        self.assertTrue(all(c.isalnum() or c in "_-" for b in blocks if b.get("type") == "tool_use" for c in b["id"]))
        self.assertToolsPaired(out)
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "user", "assistant"])
        # LiteLLM / OpenAI chat: tool calls answered by tool messages with the same ids.
        chat = openai_chat.to_chat(drop_foreign_thinking(msgs, _origin("litellm", "x", SYS)))
        calls = [c["id"] for m in chat if m.get("tool_calls") for c in m["tool_calls"]]
        self.assertEqual(calls, [m["tool_call_id"] for m in chat if m["role"] == "tool"])
        # Back on the same OpenAI origin: its reasoning items replay with their ids and encrypted content.
        _, items = openai_responses.to_responses(drop_foreign_thinking(SYS + msgs, origin), replay_reasoning=True)
        self.assertEqual([(i["id"], i["encrypted_content"]) for i in items if i.get("type") == "reasoning"],
                         [("rs_1", "enc-1"), ("rs_2", "enc-2")])

    async def test_anthropic_signed_thinking_survives_the_copy_byte_for_byte(self):
        origin = _origin("anthropic", "claude-opus-5-5", SYS)
        sig = "EqQBCkYIBRgCKkBx" + "Zm9v+/=" * 40  # base64 alphabet, long, as real signatures are
        msgs = await self.history(origin, {"thinking": "check the weather first", "signature": sig, "id": ""},
                                  {"thinking": "answer now", "signature": sig[::-1], "id": ""}, "toolu_01A")
        _, out = anthropic_messages._build_messages(drop_foreign_thinking(SYS + msgs, origin), None, None)
        thinking = [b for m in out if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "thinking"]
        self.assertEqual([b["signature"] for b in thinking], [sig, sig[::-1]])  # both turns, exact
        self.assertToolsPaired(out)
        # Foundry is another origin: same builder, its thinking dropped, everything else identical.
        _, foundry = anthropic_messages._build_messages(drop_foreign_thinking(SYS + msgs, _origin("foundry", "claude-opus-5-5", SYS)), None, None)
        blocks = lambda ms: [[b for b in m["content"] if b.get("type") != "thinking"] if isinstance(m["content"], list)
                             else m["content"] for m in ms]
        self.assertFalse([b for m in foundry if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "thinking"])
        self.assertEqual(len(foundry), len(out))
        self.assertToolsPaired(foundry)
        # LiteLLM: no thinking in the chat wire, tools paired.
        chat = openai_chat.to_chat(drop_foreign_thinking(msgs, _origin("litellm", "x", SYS)))
        calls = [c["id"] for m in chat if m.get("tool_calls") for c in m["tool_calls"]]
        self.assertEqual(calls, [m["tool_call_id"] for m in chat if m["role"] == "tool"])


if __name__ == "__main__":
    unittest.main()
