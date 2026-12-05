"""Ask-user question flow on the OptionPanel; module functions taking the app."""

from rich.console import Group
from rich.markup import escape

from micro_cc.tools.ask_user_tool import expand_form_questions
from micro_cc.utils import canvas_, theme_store_
from micro_cc.tui_native.message_row_ import _render_to_lines
from micro_cc.tui_native.option_panel_ import PanelItem
from micro_cc.tui_native.panel_layout_ import fit

OTHER = "Other"


def start(app, questions: list) -> None:
    app._ask_questions, app._ask_stage, app._ask_answers = expand_form_questions(questions), 0, {}
    show_current(app)


def show_current(app, typing: bool = False, error: str = "") -> None:
    q = app._ask_questions[app._ask_stage]
    kind = q.get("kind", "choice")
    accent = theme_store_.get("accent")
    app.statusbar.update("")
    app.static_hintbar.update("")
    app.ask_question_text.update("")
    problem = f"\n[red]{escape(error)}[/]" if error else ""
    part = q.get("part", "")  # a form field: "Profile · 2 of 4"
    context = f"\n[dim]{escape(q['context'])}[/]" if q.get("context") else ""
    heading = escape(part or q["header"])
    answer_box = kind == "edit" or (kind == "choice" and (typing or not q["options"]))  # the prompt itself is the answer
    for rule in (app.top_rule, app.bottom_rule):  # steady accent lines around whatever is being answered
        rule.color, rule.solid = accent, True
        rule.label = " your answer · enter to send · esc to skip " if answer_box else " Claude is asking · esc to skip "

    if kind == "edit":
        # The real prompt is the editor: pre-filled with the draft, enter submits it like any typed answer.
        app._option_panel.close()
        app.ask_question_text.update(f"[bold {accent}]? {heading} — {'change the number below, then enter' if q.get('numeric') else 'edit the draft below, then enter'}[/]\n{escape(q['question'])}{context}{problem}")
        app.prompt.clear()
        app.prompt.insert(q.get("draft", ""))
        return
    if kind == "choice" and (typing or not q["options"]):
        # Freeform stage: question above the real prompt, which is the answer box.
        app._option_panel.close()
        app.ask_question_text.update(f"[bold {accent}]? {heading} — {'type a number' if q.get('numeric') else 'type your answer below'}[/]\n{escape(q['question'])}{context}{problem}")
        app.prompt.placeholder = "Type a number and press enter" if q.get("numeric") else "Type your answer and press enter"
        return

    multi = bool(q.get("multiSelect")) and kind == "choice"
    rank = kind == "rank"
    if kind == "scale":
        s = q["scale"]
        values = [s["min"] + i * s["step"] for i in range(round((s["max"] - s["min"]) / s["step"]) + 1)]
        fmt = ",.0f" if float(s["step"]).is_integer() else ",.2f"
        shown = [f"{v:{fmt}} {s.get('unit', '')}".strip() for v in values]
        start_at = min(max(round((s.get("default", s["min"]) - s["min"]) / s["step"]), 0), len(values) - 1)
        items = [PanelItem(q["header"], q["header"], choices=shown, choice=start_at)]  # ←/→ cycle `shown`

        def on_scale(it):
            advance(app, values[it.choice])  # the number, not the shown text

        on_select = on_scale
    else:  # choice / rank
        palette = [theme_store_.get(t) for t in ("accent", "info", "ok", "warn", "paused", "running")]
        width = app.tui._terminal_size()[0] - 2
        items = [PanelItem(o["label"], o["label"], o.get("description", ""),
                           preview=_render_to_lines(Group(*canvas_.draw(o["canvas"], width, palette, theme_store_.get("bg"))), width) if "canvas" in o else [])
                 for o in q["options"]]
        if kind == "choice":
            items.append(PanelItem(OTHER, OTHER, "type your own answer"))  # always offered

        def on_multi(its):
            labels = [it.label for it in its]
            if OTHER not in labels:
                return advance(app, labels)
            app._ask_picked = [l for l in labels if l != OTHER]  # typed text is appended to these
            show_current(app, typing=True)

        def on_single(it):
            advance(app, it.label) if it.label != OTHER else show_current(app, typing=True)

        def on_rank(its):
            advance(app, [it.label for it in its])  # panel hands over the items in the user's order

        if rank:
            on_select = on_rank
        elif multi:
            on_select = on_multi
        else:
            on_select = on_single

    panel = app._option_panel
    panel.max_visible, panel.max_desc_lines, panel.max_title_lines = fit(app, items, q["question"])
    title = f"{q['question']}\n{part}" if part else q["question"]  # bold field name, dim "Profile · 4 of 4"
    panel.open(items, on_select=on_select, on_cancel=lambda: cancel(app), title=title, multi=multi, rank=rank)


def advance(app, answer) -> None:
    q = app._ask_questions[app._ask_stage]
    if q.get("numeric"):  # a form's number field
        try:
            n = float(str(answer).replace(",", "").strip())
        except ValueError:
            return show_current(app, typing=True, error="Enter a number")
        answer = int(n) if n.is_integer() else n
    if app._ask_picked is not None:
        answer, app._ask_picked = app._ask_picked + [answer], None
    app._ask_answers[q["header"]] = answer
    app._ask_stage += 1
    if app._ask_stage >= len(app._ask_questions):
        app._pending_result = app._ask_answers
        app._pending_input.set()
    else:
        show_current(app)


def cancel(app) -> None:
    if app._pending_input is not None and not app._pending_input.is_set():
        app._pending_result = None
        app._pending_input.set()


def hide(app) -> None:
    app._option_panel.close()
    for rule in (app.top_rule, app.bottom_rule):
        rule.color, rule.label, rule.solid = "", "", False
    app.ask_question_text.update("")
    app.prompt.placeholder = ""
    app._refresh_status()
    app._static_hint_text()
