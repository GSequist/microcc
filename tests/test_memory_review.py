"""Memory review end to end with a fake model: it must actually run its rounds and write memory.

Regression: the round cap went missing when review_memory moved modules; the NameError was swallowed by the
review's catch-all, so every review silently did nothing.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_memrev_")
os.environ.pop("MICRO_CC_POSTGRES_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tools import memory_review_  # noqa: E402
from micro_cc.utils import memory_store_  # noqa: E402
from micro_cc.utils.msg_store_ import load_memory_review_recap  # noqa: E402


class MemoryReviewTests(unittest.TestCase):
    def test_review_runs_rounds_and_writes_memory(self):
        project = tempfile.mkdtemp(prefix="mcc_memrev_proj_")
        add = SimpleNamespace(type="tool_use", id="t1", name="memory_",
                              input={"action": "add", "key": "prefers_short_docstrings", "scope": "global",
                                     "description": "George prefers short docstrings.", "content": "evidence: #3"})
        replies = iter([
            SimpleNamespace(content=[add], usage={"input": 10, "output": 5}),
            SimpleNamespace(content=[SimpleNamespace(type="text", text="done")], usage={}),
        ])
        calls = []

        async def fake_model_call(msgs, model, **kw):
            calls.append(len(msgs))
            return next(replies)

        real = memory_review_.model_call
        memory_review_.model_call = fake_model_call
        try:
            asyncio.run(memory_review_.review_memory("George asked for short docstrings.", "fake", project))
        finally:
            memory_review_.model_call = real
        self.assertEqual(len(calls), 2)  # it ran its rounds instead of dying at the loop
        self.assertIn("prefers_short_docstrings", [it["key"] for it in memory_store_.list_memories()])
        self.assertIn("+ prefers_short_docstrings", load_memory_review_recap(project)["recap"])


    def test_a_tool_hook_can_stop_a_review_edit(self):
        add = SimpleNamespace(type="tool_use", id="t1", name="memory_", input={"action": "add", "key": "hooked", "content": "x",
                              "description": "A fact that the policy hook refuses."})
        replies = iter([SimpleNamespace(content=[add], usage={}), SimpleNamespace(content=[], usage={})])

        async def fake_model_call(msgs, model, **kw):
            return next(replies)

        async def refuse(name, args, project_dir):
            return args, "Proposed for review"

        with patch.object(memory_review_, "model_call", fake_model_call), patch.object(memory_review_.tool_hooks_, "before", refuse):
            asyncio.run(memory_review_.review_memory("x", "fake", tempfile.mkdtemp()))
        self.assertNotIn("hooked", [it["key"] for it in memory_store_.list_memories()])

    def test_a_failing_review_is_logged_not_swallowed(self):
        async def broken(msgs, model, **kw):
            raise RuntimeError("model down")

        real = memory_review_.model_call
        memory_review_.model_call = broken
        try:
            asyncio.run(memory_review_.review_memory("x", "fake", tempfile.mkdtemp()))  # must not raise
        finally:
            memory_review_.model_call = real
        log = Path(os.environ["HOME"]) / ".micro-cc" / "memory_review_errors.log"
        self.assertIn("RuntimeError: model down", log.read_text())


if __name__ == "__main__":
    unittest.main()
