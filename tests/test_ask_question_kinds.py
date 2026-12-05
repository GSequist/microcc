"""ask_user question kinds: validation, form expansion, and the TUI flow on a stub app."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from micro_cc.tools.ask_user_tool import expand_form_questions, validate_ask_questions
from micro_cc.tui_native import question_ui_
from micro_cc.tui_native.option_panel_ import OptionPanel
from micro_cc.tui_native.message_row_ import HRule
from micro_cc.tui_native.prompt_input_ import PromptInput

BASE = {"header": "h", "options": [], "multiSelect": False}
CANVAS = {"w": 20, "h": 4, "shapes": [{"type": "box", "x": 0, "y": 0, "w": 10, "h": 3, "text": "A"}]}


class _Label:
    def __init__(self):
        self.text = ""

    def update(self, t):
        self.text = t


def _app(questions):
    app = SimpleNamespace(
        top_rule=HRule(), bottom_rule=HRule(), statusbar=_Label(), static_hintbar=_Label(), ask_question_text=_Label(), prompt=PromptInput(),
        tui=SimpleNamespace(_terminal_size=lambda: (80, 40)), _ask_picked=None,
        _pending_input=asyncio.Event(), _pending_result="unset", _refresh_status=lambda: None, _static_hint_text=lambda: None,
    )
    app._option_panel = OptionPanel(show=lambda _p: None, hide=lambda: None)
    with mock.patch.object(question_ui_, "fit", lambda *a: (8, 3, None)):
        question_ui_.start(app, questions)
    return app


class ValidationTests(unittest.TestCase):
    def test_bad_inputs_are_named(self):
        cases = [
            ({"kind": "nope"}, "kind"),
            ({"kind": "edit"}, "draft"),
            ({"kind": "rank", "options": [{"label": "a", "description": ""}]}, "2 options"),
            ({"kind": "scale", "scale": {"min": 0, "max": 10, "step": 0}}, "step"),
            ({"kind": "scale", "scale": {"min": 0, "max": 10**6, "step": 1}}, "steps"),
            ({"kind": "scale", "scale": {"min": 0, "max": 10, "step": 1, "default": 99}}, "default"),
            ({"kind": "form", "fields": []}, "fields"),
            ({"kind": "form", "fields": [{"label": "R", "kind": "choice"}]}, "options"),
            ({"options": [{"label": "a", "description": "", "canvas": {"w": 5, "h": 5, "shapes": []}}]}, "canvas"),
        ]
        for extra, word in cases:
            err = validate_ask_questions([{**BASE, "question": "q", **extra}])
            self.assertIn(word, err or "", extra)

    def test_good_inputs_pass(self):
        good = [
            {"kind": "edit", "draft": "Dear Maria"},
            {"kind": "scale", "scale": {"min": 0, "max": 10, "step": 1, "default": 5}},
            {"kind": "rank", "options": [{"label": "a", "description": ""}, {"label": "b", "description": ""}]},
            {"kind": "form", "fields": [{"label": "Client", "kind": "text"}, {"label": "R", "kind": "choice", "options": ["EU"]}]},
            {"options": [{"label": "a", "description": "", "canvas": CANVAS}]},
        ]
        for extra in good:
            self.assertIsNone(validate_ask_questions([{**BASE, "question": "q", **extra}]), extra)

    def test_form_expands_one_question_per_field(self):
        form = {**BASE, "question": "Intake", "kind": "form", "fields": [
            {"label": "Client", "kind": "text"},
            {"label": "Budget", "kind": "number", "default": 5},
            {"label": "Region", "kind": "choice", "options": ["EU", "US"]}]}
        client, budget, region = expand_form_questions([form])
        self.assertEqual((client["header"], client["options"], "kind" in client), ("Client", [], False))
        self.assertEqual((client["question"], client["part"], client["context"]), ("Client", "h · 1 of 3", "Intake"))
        self.assertEqual((budget["kind"], budget["draft"], budget["numeric"]), ("edit", "5", True))
        self.assertEqual([o["label"] for o in region["options"]], ["EU", "US"])


class TuiFlowTests(unittest.TestCase):
    def test_edit_prefills_prompt_and_submit_answers(self):
        app = _app([{**BASE, "question": "q", "kind": "edit", "draft": "line one\nline two"}])
        self.assertEqual(app.prompt.text, "line one\nline two")
        question_ui_.advance(app, app.prompt.text)
        self.assertEqual(app._pending_result, {"h": "line one\nline two"})

    def test_scale_cycles_and_answers_a_number(self):
        app = _app([{**BASE, "question": "q", "kind": "scale", "scale": {"min": 10000, "max": 20000, "step": 5000, "unit": "EUR", "default": 15000}}])
        panel = app._option_panel
        self.assertEqual(panel.get_selected_item().chosen, "15,000 EUR")
        panel.handle_key("right")
        panel.handle_key("enter")
        self.assertEqual(app._pending_result, {"h": 20000})

    def test_rank_reorders_and_answers_labels(self):
        opts = [{"label": x, "description": ""} for x in "abc"]
        app = _app([{**BASE, "question": "q", "kind": "rank", "options": opts}])
        panel = app._option_panel
        panel.handle_key("shift+down")
        panel.handle_key("enter")
        self.assertEqual(app._pending_result, {"h": ["b", "a", "c"]})

    def test_canvas_option_gets_a_preview_and_panel_height_is_stable(self):
        opts = [{"label": "a", "description": "", "canvas": CANVAS}, {"label": "b", "description": ""}]
        app = _app([{**BASE, "question": "q", "options": opts}])
        panel = app._option_panel
        self.assertTrue(panel.items[0].preview)
        self.assertEqual(panel.items[1].preview, [])
        before = len(panel.render(60))
        panel.handle_key("down")
        self.assertEqual(len(panel.render(60)), before)

    def test_answer_stages_are_labelled_and_the_rules_light_up(self):
        app = _app([{**BASE, "question": "Name of the client?", "header": "Client"}])
        self.assertIn("Client", app.ask_question_text.text)
        self.assertIn("Name of the client?", app.ask_question_text.text)
        self.assertIn("your answer", app.top_rule.label)
        self.assertIn("\x1b[", app.top_rule.render(60)[0])
        question_ui_.hide(app)
        self.assertEqual((app.top_rule.color, app.top_rule.label), ("", ""))

    def test_form_number_rejects_text_then_accepts_number(self):
        form = {**BASE, "question": "Intake", "kind": "form", "fields": [{"label": "Budget", "kind": "number"}]}
        app = _app([form])
        question_ui_.advance(app, "lots")
        self.assertEqual(app._pending_result, "unset")  # not answered
        self.assertIn("Enter a number", app.ask_question_text.text)
        question_ui_.advance(app, "1,250")
        self.assertEqual(app._pending_result, {"Budget": 1250})


if __name__ == "__main__":
    unittest.main()
