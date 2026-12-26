"""What every request carries: the prompt stays small, fences go only to the surface that draws them, skills stay terse."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_prompt_budget_")
os.environ.pop("MICRO_CC_POSTGRES_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.skills import skill_loader  # noqa: E402
from micro_cc.tools.file_tools_ import read_  # noqa: E402
from micro_cc.tools.memory_tool_ import memory_  # noqa: E402
from micro_cc.tools.search_history_tool_ import search_history_  # noqa: E402
from micro_cc.tools.search_tool_ import search_tools  # noqa: E402
from micro_cc.utils import system_prompt_ as versioned, system_prompt_text_ as text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def prompt(surface: str) -> str:
    s = text.sections("/tmp/p", surface)
    for volatile in ("skills", "claude_md", "memory"):  # what the project and the user add is not ours to budget
        s.pop(volatile, None)
    return text.render(s, "/tmp/p")[0]["content"]


class FencesAreTuiOnly(unittest.TestCase):
    def test_only_the_tui_is_told_about_fences(self):
        self.assertIn("fences", text.sections("/tmp/p", "tui"))
        for surface in ("headless", "gui"):
            self.assertNotIn("fences", text.sections("/tmp/p", surface), surface)
            self.assertNotIn("Drawn fences", prompt(surface), surface)
            self.assertNotIn("goban", prompt(surface), surface)
        self.assertIn("## Drawn fences", prompt("tui"))

    def test_every_fence_is_named_with_the_detail_that_fails_silently(self):
        p = prompt("tui")
        for tag in ("```math", "```abc", "```fin", "```chart", "```mermaid", "```tree", "```logic", "```goban"):
            self.assertIn(tag, p, tag)
        self.assertIn("Never ```go", p)  # the Go language fence must stay code
        self.assertIn("(gantt, er,\n  class, mindmap) are not drawn and show as source", p)  # undrawn mermaid types fail silently
        self.assertIn("(columns skip I)", p)  # a goban point in column I fails silently
        self.assertIn("Do not draw trees by hand", p)
        self.assertIn('"series":[{"name":"2025","values":[3,5]}]', p)  # the chart JSON shape, by example
        self.assertIn("\\frac", p)
        self.assertIn("you are not told", p)
        self.assertIn("---", p)  # the fin subtotal rule

    def test_a_late_arriving_fences_section_reaches_old_conversations_as_a_patch(self):
        old = {"date": "x"}
        new = {"date": "x", "fences": text.FENCES}
        msgs: list = [{"role": "user", "content": "hi", versioned.HEAD_KEY: old}, {"role": "assistant", "content": "ok"}]
        query = {"role": "user", "content": "again"}
        versioned.sync(msgs, new, query)
        self.assertEqual(len(msgs), 3)
        self.assertIn("## Drawn fences", msgs[-1]["content"])
        self.assertEqual(versioned.applied(msgs + [query]), new)

    def test_removing_the_section_is_a_patch_too(self):
        msgs: list = [{"role": "user", "content": "hi", versioned.HEAD_KEY: {"date": "x", "fences": text.FENCES}}]
        query = {"role": "user", "content": "again"}
        versioned.sync(msgs, {"date": "x"}, query)
        self.assertIn("(removed)", msgs[-1]["content"])


class UnattendedRunsAreNotToldAboutTheTerminal(unittest.TestCase):
    def test_headless_drops_the_tui_and_self_edit_lines(self):
        p = prompt("headless")
        for gone in ("reload_harness_", "schedule_", "in the terminal"):
            self.assertNotIn(gone, p, gone)
        self.assertIn("LOCALLY", p)

    def test_a_cron_run_is_told_it_is_one(self):
        with patch.dict(os.environ, {"MICROCC_CRON_JOB": "invoices"}):
            p = prompt("headless")
            self.assertNotIn("cron", text.sections("/tmp/p", "tui"))
        self.assertIn("scheduled run", p)
        for gone in ("LOCALLY", "Desktop", "computer_use", "message_session_"):
            self.assertNotIn(gone, p, gone)


class NothingIsSaidTwice(unittest.TestCase):
    def test_sections_that_only_restated_tool_descriptions_are_gone(self):
        p = prompt("tui")
        for gone in ("## Core Tools", "## Planning Tools", "## Conversation History Search", "## Long-term Memory"):
            self.assertNotIn(gone, p, gone)

    def test_the_facts_they_carried_live_in_the_tools_that_own_them(self):
        self.assertIn("image", read_.__doc__)
        self.assertIn("todo_tool_", memory_.__doc__)
        self.assertIn("every turn", memory_.__doc__)
        self.assertIn("~/.micro-cc/memory.json", memory_.__doc__)
        self.assertIn("~/.micro-cc/projects/{name}_{hash}/memory.json", memory_.__doc__)  # the project scope's file
        self.assertIn("Added tools are not in your tool list", " ".join(search_tools.__doc__.split()))
        self.assertIn("ENTIRE conversation history", search_history_.__doc__)
        self.assertIn("compaction", search_history_.__doc__)

    def test_how_to_load_more_tools_and_what_is_loadable_is_still_told(self):
        p = prompt("tui")
        for needle in ('search_tools(action="discover")', 'action="add"', "use_tool_", "browser", "computer_use", "message_session_",
                       "chart_ / canvas_ / scene_", "schedule_"):
            self.assertIn(needle, p, needle)

    def test_the_environment_and_guidelines_are_untouched(self):
        p = prompt("tui")
        for needle in ("LOCALLY", "reload_harness_", "customizing-micro-cc", "Read files before editing them", "remove all mannered prose"):
            self.assertIn(needle, p, needle)


class Budgets(unittest.TestCase):
    """Ceilings, not targets: raise one on purpose, with a reason, not by drifting."""

    def test_prompt_size(self):
        self.assertLess(len(prompt("headless")), 2600)  # + STATUS rules (~600), moved here from every headless user prompt
        self.assertLess(len(prompt("tui")), 4000)  # the TUI also carries the fences: 1.8k of it
        self.assertLess(len(text.FENCES), 2000)

    def test_skill_summary_size_and_no_description_balloons(self):
        for name, skill in skill_loader._scan_skills_dir(skill_loader.SKILLS_DIR).items():
            self.assertLess(len(skill["description"]), 300, name)
        self.assertLess(len(skill_loader.get_skill_summary("")), 3500)

    def test_hairline_is_gone(self):
        self.assertFalse((ROOT / "src/micro_cc/skills/hairline").exists())
        self.assertNotIn("hairline", skill_loader.get_skill_summary(""))
        self.assertNotIn("hairline", (ROOT / "pyproject.toml").read_text())
        self.assertNotIn("hairline", (ROOT / "THIRD_PARTY_NOTICES.md").read_text())
        self.assertNotIn("hairline", (ROOT / "src/micro_cc/skills/design/SKILL.md").read_text())

    def test_every_skill_still_has_its_trigger(self):
        found = skill_loader._scan_skills_dir(skill_loader.SKILLS_DIR)
        self.assertEqual(len(found), 13)
        for name, needle in (("xlsx", ".xlsx"), ("docx", ".docx"), ("pptx", "deck"), ("keep-checking", "monitor"), ("github", "GitHub"),
                             ("corpus-library", "wiki"), ("painted-video", "WebGL2"), ("skill-creator", "evals"),
                             ("graph-orchestration", "PAUSED")):
            self.assertIn(needle, found[name]["description"], name)


if __name__ == "__main__":
    unittest.main()
