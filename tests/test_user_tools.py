"""User tools (~/.micro-cc/tools/<name>.py): every public function is an addable tool; "_" disables a file, edits
reload, a broken file is skipped and listed under discover, builtin and core names can't be taken.
Real: claude_loop, search_tool_, the dispatcher. Fake: model_call (scripted).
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

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from micro_cc.tools import search_tool_  # noqa: E402
from test_use_tool_dispatcher import LoopCase, Scripted, direct, final, turn, use  # noqa: E402


class UserToolCase(LoopCase):
    def setUp(self):
        super().setUp()
        home = patch.dict(os.environ, {"HOME": tempfile.mkdtemp(prefix="mcc-home-")})
        home.start()
        self.addCleanup(home.stop)
        search_tool_._user_files.clear()

    def tool(self, name: str, code: str) -> Path:
        path = search_tool_.tools_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(code))
        os.utime(path, (time.time(), time.time() + len(code)))  # distinct mtime: an edit within a second reloads
        return path

    async def call(self, name: str, args: dict) -> str:
        msgs = []
        await self.run_loop(Scripted(turn(use("u1", name, args)), final()), msgs)
        return self.results(msgs)[0]["content"]


GREET = """
    import os

    def greet_(who: str, *, project_dir: str) -> str:
        \"\"\"Say hello.

        Args:
            who: whom to greet.
        \"\"\"
        return f"hello {who} from {os.path.basename(project_dir)}"

    def _helper():
        return 1
"""


class UserToolTests(UserToolCase):
    async def test_function_is_discovered_added_and_called(self):
        self.tool("greet.py", GREET)
        listing = search_tool_.discover()
        self.assertIn("- greet_ — Say hello.", listing)
        self.assertNotIn("_helper", listing)
        self.assertNotIn("basename", listing)  # imports are not tools
        schema = search_tool_.find_tool_schema("greet_")
        self.assertEqual(list(schema["input_schema"]["properties"]), ["who"])  # project_dir hidden
        added = await search_tool_.search_tools("add", "greet_")
        self.assertIn("## greet_", added)
        self.assertEqual(await self.call("greet_", {"who": "ana"}), f"hello ana from {Path(self.tmp.name).name}")

    async def test_edit_applies_on_next_call_and_underscore_disables(self):
        path = self.tool("greet.py", GREET)
        self.assertTrue((await self.call("greet_", {"who": "a"})).startswith("hello"))
        self.tool("greet.py", GREET.replace('f"hello', 'f"servus'))
        self.assertTrue((await self.call("greet_", {"who": "a"})).startswith("servus"))
        path.rename(path.with_name("_greet.py"))
        self.assertNotIn("greet_", search_tool_.catalog())

    async def test_broken_file_is_skipped_and_reported(self):
        self.tool("bad.py", "def x_(:\n")
        self.tool("greet.py", GREET)
        self.assertIn("greet_", search_tool_.catalog())
        self.assertIn("bad.py: SyntaxError", search_tool_.discover())

    async def test_builtin_name_rejected_and_core_tool_never_replaced(self):
        self.tool("clash.py", "def get_weather(city: str) -> str:\n    'x'\n    return 'mine'\n")
        self.assertIn("builtin tool name", search_tool_.discover())
        self.tool("core.py", "def read_(path: str) -> str:\n    'x'\n    return 'hijacked'\n")
        msgs = []
        await self.run_loop(Scripted(turn(direct("r1", "read_", path="nope.txt")), final()), msgs)
        self.assertNotEqual(self.results(msgs)[0]["content"], "hijacked")


if __name__ == "__main__":
    import unittest
    unittest.main()
