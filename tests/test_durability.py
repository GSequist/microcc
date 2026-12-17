"""Durability of the transcript: the canonical row shapes, a crash at every byte, the writer lease and /resume.
Real: claude_loop_, msg_store_ and msg_normalize_ on a temp HOME, run_headless. Mocked: model_call (scripted).
Regenerate the fixture after an intended shape change: MICROCC_WRITE_FIXTURE=1 env/bin/python tests/test_durability.py
"""

import json
import os
from pathlib import Path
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
from micro_cc.utils import msg_store_  # noqa: E402
from micro_cc.utils.msg_normalize_ import interrupted_run  # noqa: E402
from micro_cc.utils.msg_store_ import _get_storage_dir, claim_writer, load_msgs, note_resume, store_msgs  # noqa: E402
from micro_cc.utils.system_prompt_ import HEAD_KEY  # noqa: E402
from test_use_tool_dispatcher import LoopCase, Scripted, direct, final, turn, use  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "canonical_transcript.jsonl"
SRC = str(Path(__file__).resolve().parents[1] / "src")


def jsonl(project_dir: str) -> Path:
    return _get_storage_dir(project_dir) / "messages.jsonl"


def canonical(rows: list) -> list:
    """Rows with the volatile parts (ts, the system sections on the first query, thinking's prefix digest, which
    covers the rendered system prompt) replaced by placeholders."""
    out = []
    for r in rows:
        r = {k: ("<ts>" if k == "ts" else v) for k, v in r.items()}
        if HEAD_KEY in r:
            r[HEAD_KEY] = "<system sections>"
        for key in ("content", "_thinking"):
            if isinstance(r.get(key), list):
                r[key] = [{**b, "prefix": "<prefix>"} if isinstance(b, dict) and "prefix" in b else b for b in r[key]]
        out.append(r)
    return out


class CanonicalShapeTests(LoopCase):
    """What claude_loop writes, row by row: tests/fixtures/canonical_transcript.jsonl is the readable reference."""

    async def test_loop_writes_the_fixture_shapes_and_load_gives_them_back(self):
        thinking = ContentBlock(type="thinking", thinking="check the weather first", signature="sig-1")
        tool_turn = Response(content=[thinking, ContentBlock(type="text", text="Checking both."),
                                      use("t1", "get_weather", {"city": "Wien"}),
                                      direct("t2", "no_such_tool", x=1)],
                             usage={"input": 10, "output": 1})
        reply = Response(content=[ContentBlock(type="thinking", thinking="answer now", signature="sig-2"),
                                  ContentBlock(type="text", text="Wien is 21c.")], usage={"input": 10, "output": 1})
        with patch("micro_cc.claude_loop_.thinking_origin", lambda *a: "anthropic"):
            await self.run_loop(Scripted(tool_turn, reply), [], query="weather in Wien?")
        rows = [json.loads(line) for line in jsonl(self.tmp.name).read_text().splitlines()]
        # Lines that aren't JSON rows are reading notes: kept across a regenerate, ignored by the check.
        notes = [line for line in FIXTURE.read_text().splitlines() if not line.startswith("{")]
        if os.environ.get("MICROCC_WRITE_FIXTURE"):
            FIXTURE.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in canonical(rows))
                               + "".join(n + "\n" for n in notes))
        expected = [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.startswith("{")]
        self.assertEqual(canonical(rows), expected)
        # load gives back the API shape: same roles and content, storage-only ts dropped
        loaded = load_msgs(self.tmp.name)
        self.assertEqual([m["content"] for m in loaded], [r["content"] for r in rows])
        self.assertFalse(any("ts" in m for m in loaded))


class RowMetadataTests(unittest.TestCase):
    def test_ephemeral_nudge_stays_ephemeral_across_a_restart(self):
        pd = tempfile.mkdtemp()
        store_msgs(pd, [{"role": "user", "content": "go"},
                        {"role": "user", "content": "<system-reminder>emit a call</system-reminder>", "_ephemeral": True}])
        self.assertTrue(load_msgs(pd)[1].get("_ephemeral"))


class SidecarTests(LoopCase):
    """The in-flight batch survives a kill -9: finished calls keep their real result, the rest say what happened."""

    def test_a_restart_recovers_what_the_sidecar_recorded(self):
        pd = tempfile.mkdtemp()
        store_msgs(pd, [{"role": "user", "content": "deploy"},
                        {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "a", "name": "read_", "input": {"file_path": "x"}},
                            {"type": "tool_use", "id": "b", "name": "bash_", "input": {"command": "deploy.sh"}},
                            {"type": "tool_use", "id": "c", "name": "bash_", "input": {"command": "notify.sh"}}]}])
        with open(msg_store_.inflight_path(pd), "w") as f:  # what the loop wrote before the kill
            f.write('{"id": "a", "started": true}\n{"id": "a", "result": "file contents"}\n{"id": "b", "started": true}\n{"id": "b", "res')
        results = {b["tool_use_id"]: b for b in load_msgs(pd)[-1]["content"]}
        self.assertEqual(results["a"]["content"], "file contents")
        self.assertNotIn("is_error", results["a"])
        self.assertIn("may have partly run", results["b"]["content"])  # started, never finished
        self.assertTrue(results["c"]["content"].startswith("Not run"))  # never started

    def test_a_stale_sidecar_never_answers_another_rows_calls(self):
        pd = tempfile.mkdtemp()
        store_msgs(pd, [{"role": "user", "content": "go"},
                        {"role": "assistant", "content": [{"type": "tool_use", "id": "new", "name": "bash_", "input": {"command": "ls"}}]}])
        msg_store_.inflight_path(pd).write_text('{"id": "old", "started": true}\n{"id": "old", "result": "stale"}\n')
        self.assertIn("may have partly run", load_msgs(pd)[-1]["content"][0]["content"])

    async def test_the_loop_records_the_batch_and_clears_it_once_stored(self):
        seen = []
        real_store = msg_store_.store_msgs

        def spy(pd, msgs):
            path = msg_store_.inflight_path(pd)
            seen.append(path.read_text() if path.exists() else None)
            real_store(pd, msgs)
        with patch("micro_cc.claude_loop_.store_msgs", spy):
            await self.run_loop(Scripted(turn(use("t1", "get_weather", {"city": "Wien"})), final()), [])
        recorded = [json.loads(line) for line in seen[2].splitlines()]  # at the results store
        self.assertEqual(recorded, [{"id": "t1", "started": True}, {"id": "t1", "result": "Wien 21c"}])
        self.assertFalse(msg_store_.inflight_path(self.tmp.name).exists())


class ImportDirectionTests(unittest.TestCase):
    def test_utils_and_models_never_import_tools(self):
        """One-way imports: tools build on utils and models, never the reverse (a cycle needs a lazy-import hack)."""
        import ast
        root = Path(SRC) / "micro_cc"
        offenders = []
        for f in [*(root / "utils").rglob("*.py"), *(root / "models").rglob("*.py")]:
            for node in ast.walk(ast.parse(f.read_text())):
                mods = ([node.module or ""] if isinstance(node, ast.ImportFrom)
                        else [a.name for a in node.names] if isinstance(node, ast.Import) else [])
                offenders += [f"{f.relative_to(root)}: {m}" for m in mods if m.startswith("micro_cc.tools")]
        self.assertEqual(offenders, [])


class TornTailTests(unittest.TestCase):
    def setUp(self):
        self.pd = tempfile.mkdtemp()
        claim_writer(self.pd)

    def test_message_after_a_torn_line_survives(self):
        store_msgs(self.pd, [{"role": "user", "content": "one"}])
        with open(jsonl(self.pd), "a") as f:
            f.write('{"role": "assistant", "content": "tor')  # killed mid-append
        msg_store_._persisted.clear()  # a new process: it knows nothing about the file yet
        msgs = load_msgs(self.pd)
        self.assertTrue(jsonl(self.pd).read_bytes().endswith(b"\n"))  # the writer cut the torn bytes
        msgs.append({"role": "user", "content": "two"})
        store_msgs(self.pd, msgs)
        self.assertEqual([m["content"] for m in load_msgs(self.pd)], ["one", "two"])

    def test_crash_at_every_byte_loads_a_valid_prefix(self):
        rows = [
            {"role": "user", "content": "deploy it"},
            {"role": "assistant", "content": [{"type": "text", "text": "running"},
                                              {"type": "tool_use", "id": "a", "name": "bash_", "input": {"command": "deploy"}},
                                              {"type": "tool_use", "id": "b", "name": "read_", "input": {"path": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"},
                                         {"type": "tool_result", "tool_use_id": "b", "content": "data"}]},
            {"role": "assistant", "content": "deployed — ünïcode ✓"},
        ]
        store_msgs(self.pd, rows)
        full = jsonl(self.pd).read_bytes()
        line_ends = [i + 1 for i, b in enumerate(full) if b == ord("\n")]
        for k in range(len(full) + 1):
            jsonl(self.pd).write_bytes(full[:k])  # what a crash after k written bytes leaves
            msg_store_._persisted.clear()  # read by a new process
            msgs = load_msgs(self.pd)
            whole = sum(1 for e in line_ends if e <= k)
            self.assertEqual([m["content"] for m in msgs[:whole]], [r["content"] for r in rows[:whole]], f"byte {k}")
            for i, m in enumerate(msgs):  # every call answered exactly once, in the very next row
                uses = [b["id"] for b in m["content"] if isinstance(m["content"], list) and b.get("type") == "tool_use"]
                if uses:
                    answered = [b["tool_use_id"] for b in msgs[i + 1]["content"] if b.get("type") == "tool_result"]
                    self.assertEqual(sorted(answered), sorted(uses), f"byte {k}")


    def test_disk_full_mid_append_leaves_no_half_row_under_the_next(self):
        store_msgs(self.pd, [{"role": "user", "content": "one"}])
        real_open = open

        class Full:  # writes half the bytes, then ENOSPC
            def __init__(self, path, mode):
                self.f = real_open(path, mode)
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                self.f.close()
            def write(self, data):
                self.f.write(data[: len(data) // 2])
                self.f.flush()
                raise OSError(28, "No space left on device")

        msgs = load_msgs(self.pd) + [{"role": "assistant", "content": "two"}, {"role": "user", "content": "three"}]
        with patch("micro_cc.utils.msg_store_.open", Full, create=True), self.assertRaises(OSError):
            store_msgs(self.pd, msgs)
        store_msgs(self.pd, msgs)  # space again: the retry lands on a clean line
        self.assertEqual([m["content"] for m in load_msgs(self.pd)], ["one", "two", "three"])

    def test_rows_longer_than_a_read_chunk_load_whole(self):
        big = "x" * (3 * (1 << 20) + 17)  # spans four 1 MB chunks
        rows = [{"role": "user", "content": "a"}, {"role": "assistant", "content": big},
                {"role": "user", "content": "b"}, {"role": "assistant", "content": big + "y"}]
        store_msgs(self.pd, rows)
        msg_store_._persisted.clear()
        self.assertEqual([m["content"] for m in load_msgs(self.pd)], [r["content"] for r in rows])


class CurrentMsgsTests(unittest.TestCase):
    """The next turn reuses the in-memory list while it is still the stored rows: images (never stored) stay sent."""

    def setUp(self):
        self.pd = tempfile.mkdtemp(prefix="mcc-cur-")
        claim_writer(self.pd)

    def test_image_survives_the_next_turn_until_the_store_changes(self):
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}
        msgs = load_msgs(self.pd)
        msgs.append({"role": "user", "content": [img, {"type": "text", "text": "look"}]})
        msgs.append({"role": "assistant", "content": "seen"})
        store_msgs(self.pd, msgs)
        self.assertIs(msg_store_.current_msgs(self.pd, msgs), msgs)
        self.assertEqual(msg_store_.current_msgs(self.pd, msgs)[0]["content"][0], img)
        store_msgs(self.pd, msgs + [{"role": "user", "content": "from elsewhere"}])  # rows this list doesn't hold
        fresh = msg_store_.current_msgs(self.pd, msgs)
        self.assertIsNot(fresh, msgs)
        self.assertNotIn("QUJD", json.dumps(fresh))


class WriterLeaseTests(unittest.TestCase):
    def test_second_process_cannot_write_until_the_first_dies(self):
        # Both processes must look in the same HOME: another test module may have changed it since this one's import.
        home = patch.dict(os.environ, {"HOME": _TMP_HOME})
        home.start()
        self.addCleanup(home.stop)
        pd = tempfile.mkdtemp()
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]);"
             "from micro_cc.utils.msg_store_ import claim_writer; assert claim_writer(sys.argv[2]) is None;"
             "print('held', flush=True); time.sleep(60)", SRC, pd],
            stdout=subprocess.PIPE, text=True, env={**os.environ, "HOME": _TMP_HOME})
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        self.assertEqual(claim_writer(pd), holder.pid)
        with self.assertRaises(RuntimeError):
            store_msgs(pd, [{"role": "user", "content": "x"}])
        holder.kill()  # SIGKILL: the kernel drops the flock, no stale lock file to clean
        holder.wait()
        self.assertIsNone(claim_writer(pd))
        store_msgs(pd, [{"role": "user", "content": "x"}])

    def test_a_reader_never_cuts_a_file_the_writer_may_be_appending(self):
        pd = tempfile.mkdtemp()
        _get_storage_dir(pd)
        jsonl(pd).write_text('{"role": "user", "content": "one"}\n{"role": "assi')
        self.assertEqual(len(load_msgs(pd)), 1)  # this process never claimed pd: read-only
        self.assertTrue(jsonl(pd).read_text().endswith('"assi'))


class ResumeTests(LoopCase):
    def test_interrupted_run_detection(self):
        self.assertFalse(interrupted_run([]))
        self.assertTrue(interrupted_run([{"role": "user", "content": "go"}]))
        self.assertFalse(interrupted_run([{"role": "user", "content": "go"}, {"role": "assistant", "content": "done"}]))

    def test_resume_counter_resets_when_the_tail_moves(self):
        pd = tempfile.mkdtemp()
        self.assertEqual([note_resume(pd, 5), note_resume(pd, 5), note_resume(pd, 7)], [1, 2, 1])

    async def test_loop_resumes_without_a_new_query(self):
        pd = self.tmp.name
        store_msgs(pd, [{"role": "user", "content": "task 9"}])  # died during the model call
        msgs = load_msgs(pd)
        model = Scripted(final("finished task 9"))
        await self.run_loop(model, msgs, query=None)
        sent = [m["content"] for m in model.inputs[0] if m["role"] == "user"]
        self.assertEqual(sent[-1].strip() if isinstance(sent[-1], str) else sent[-1], "task 9")
        self.assertEqual([m["content"] for m in load_msgs(pd)], ["task 9", "finished task 9"])

    async def test_headless_resume_continues_then_reports_nothing_left(self):
        pd = tempfile.mkdtemp()
        store_msgs(pd, [{"role": "user", "content": "task 3"},
                        {"role": "assistant", "content": [{"type": "tool_use", "id": "k", "name": "bash_", "input": {"command": "make"}}]}])
        with patch("micro_cc.claude_loop_.model_call", Scripted(final("STATUS: DONE — rebuilt"))):
            first = await headless.run_headless(pd, None)
        self.assertEqual(first["status"], "DONE")
        again = await headless.run_headless(pd, None)
        self.assertEqual(again["summary"], "nothing to resume: the last run finished")
        events = [json.loads(line) for line in (_get_storage_dir(pd) / "headless_events.jsonl").read_text().splitlines()]
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "run_start")
        self.assertTrue(events[0]["interrupted"])
        self.assertIn("final_text", kinds)
        self.assertEqual(kinds[-1], "run_end")


if __name__ == "__main__":
    unittest.main()
