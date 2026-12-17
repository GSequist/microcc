"""<process-status> wake turns render as one-line cards (like subagent notices) that expand on click.
Real: bash_tool.format_background_status output, MessageRow. No network."""

import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc-home-")
os.environ["MICRO_CC_POSTGRES_URL"] = ""

from rich.text import Text  # noqa: E402

from micro_cc.tools import bash_tool  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow  # noqa: E402
from micro_cc.utils import process_notice_  # noqa: E402


def plain(lines):
    return [Text.from_ansi(line).plain.rstrip() for line in lines]


def _turn() -> str:
    bash_tool._finished_procs[:] = [{"pid": 7, "command": "npm run build", "cwd": "/w/app", "output_path": "/o/7.log"}]
    bash_tool._stalled_procs[:] = [{"pid": 9, "command": "pip install x", "cwd": "/w/app", "tail": "Proceed (y/n)?"}]
    news = bash_tool.format_background_status()
    return f"<process-status>\n{news}\n</process-status>"


class ProcessNoticeTests(unittest.TestCase):
    def test_one_note_per_event_with_status_and_output_path(self):
        notes = process_notice_.parse(_turn())["notes"]
        self.assertEqual([(n["name"], n["status"], n["summary"]) for n in notes],
                         [("PID 7 finished", "DONE", "npm run build"), ("PID 9 looks stuck", "NEEDS_INPUT", "pip install x")])
        self.assertEqual(notes[0]["transcript"], "/o/7.log")
        self.assertIn("Proceed (y/n)?", notes[1]["result"])  # the multi-line stuck detail stays with its PID

    def test_collapsed_is_one_line_per_event_and_click_expands(self):
        row = MessageRow({"type": "user", "content": _turn()})
        self.assertEqual(plain(row.render(100)),
                         ["& + PID 7 finished — npm run build   (click to expand)", "& ? PID 9 looks stuck — pip install x"])
        self.assertTrue(row.toggle_expanded())
        out = "\n".join(plain(row.render(100)))
        self.assertIn("cwd: /w/app", out)
        self.assertIn("/o/7.log", out)

    def test_monitor_and_schedule_wakes_are_one_line_cards(self):
        n = process_notice_.parse("[monitor: deploy log]\nERROR build failed\nline 2")
        self.assertEqual(n["glyph"], "watch")
        self.assertEqual([(x["name"], x["summary"]) for x in n["notes"]], [("monitor", "deploy log — ERROR build failed")])
        self.assertIn("line 2", n["notes"][0]["result"])
        self.assertEqual(process_notice_.parse("[monitor: inbox] stopped — 3 failed probes")["notes"][0]["status"], "DONE")
        s = process_notice_.parse("[schedule: daily report]\nWrite the daily report")
        self.assertEqual((s["glyph"], s["notes"][0]["summary"]), ("schedule", "daily report — Write the daily report"))
        merged = process_notice_.parse("[schedule: a]\nx\n[monitor: b]\ny")  # queued wakes merged into one turn
        self.assertEqual([x["name"] for x in merged["notes"]], ["schedule", "monitor"])
        self.assertIsNone(process_notice_.parse("see [monitor: x] in the docs"))

    def test_plain_and_pasted_text_stay_normal_user_rows(self):
        self.assertIsNone(process_notice_.parse("hello"))
        self.assertIsNone(process_notice_.parse("why <process-status>\nx\n</process-status>"))
        self.assertTrue(plain(MessageRow({"type": "user", "content": "hello"}).render(80))[0].startswith("> hello"))


if __name__ == "__main__":
    unittest.main()
