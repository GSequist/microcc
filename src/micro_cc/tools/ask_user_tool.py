import math
from typing import TypedDict, List, NotRequired, Literal

from micro_cc.utils import canvas_
from micro_cc.utils.canvas_ import Canvas


class AskOption(TypedDict):
    label: str
    description: str
    preview: NotRequired[str]        # markdown beside the list
    canvas: NotRequired[Canvas]      # a drawing beside the list

class AskScale(TypedDict):
    min: float
    max: float
    step: float
    unit: NotRequired[str]           # "EUR", "%", "people"
    default: NotRequired[float]

class AskField(TypedDict):
    label: str
    kind: Literal["text", "number", "choice"]
    options: NotRequired[List[str]]  # kind="choice" only
    default: NotRequired[str]

class AskQuestion(TypedDict):
    question: str
    header: str
    options: List[AskOption]         # choice / rank; [] for the others
    multiSelect: bool
    kind: NotRequired[Literal["choice", "edit", "scale", "rank", "form"]]  # absent = today's behaviour
    draft: NotRequired[str]          # edit
    scale: NotRequired[AskScale]     # scale
    fields: NotRequired[List[AskField]]  # form


# What the model sends, one dict per question in `questions` (every one also carries "header" and "question"):
#
# choice (default) pick one:   {"question": "Which deck?", "header": "Deck", "options": [{"label": "A", "description": "short"}, ...], "multiSelect": False}
# choice, pick several:        same, "multiSelect": True                                         → answer ["A", "C"]
# choice, typed answer:        {"question": "Client name?", "header": "Client", "options": [], "multiSelect": False}   → answer "Acme"
# choice with pictures:        an option may add "canvas": {"w": 40, "h": 6, "shapes": [{"type": "box", "x": 0, "y": 0, "w": 18, "h": 5, "text": "Plan A"}]}
# edit:                        {"question": "Adjust the email", "header": "Email", "options": [], "multiSelect": False, "kind": "edit", "draft": "Dear Maria, ..."}
#                                                                                                 → answer "the edited text"
# scale:                       {"question": "Budget?", "header": "Budget", "options": [], "multiSelect": False, "kind": "scale",
#                               "scale": {"min": 10000, "max": 200000, "step": 5000, "unit": "EUR", "default": 50000}}   → answer 50000
# rank:                        {"question": "Order by priority", "header": "Priority", "options": [{"label": "Cost", "description": ""}, ...],
#                               "multiSelect": False, "kind": "rank"}                              → answer ["Speed", "Cost", "Risk"]
# form (several inputs, one go): {"question": "Project intake", "header": "Intake", "options": [], "multiSelect": False, "kind": "form",
#                               "fields": [{"label": "Client", "kind": "text"},
#                                          {"label": "Budget", "kind": "number", "default": "50000"},
#                                          {"label": "Region", "kind": "choice", "options": ["EU", "US"]}]}
#                                                                                                 → answers "Client", "Budget", "Region" (each field's label is its key)


_REQUIRED_QUESTION_KEYS = ("question", "header", "options", "multiSelect")
_KINDS = ("choice", "edit", "scale", "rank", "form")
_MAX_SCALE_STEPS = 1000


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_ask_questions(questions) -> str | None:
    """Check `questions` against the AskQuestion shape before it ever reaches the TUI/webui, which index straight
    into each dict. Returns an error string for an is_error tool_result so the model can retry, or None if fine."""
    if not isinstance(questions, list) or not questions:
        return "questions must be a non-empty list"
    for i, q in enumerate(questions):
        if not isinstance(q, dict):
            return f"questions[{i}] must be an object"
        missing = [k for k in _REQUIRED_QUESTION_KEYS if k not in q]
        if missing:
            return f"questions[{i}] missing required field(s): {', '.join(missing)}"
        if not isinstance(q["options"], list):
            return f"questions[{i}].options must be a list"
        for j, opt in enumerate(q["options"]):
            if not isinstance(opt, dict) or "label" not in opt or "description" not in opt:
                return f"questions[{i}].options[{j}] must be an object with 'label' and 'description'"
            if "canvas" in opt and (err := canvas_.validate(opt["canvas"])):
                return f"questions[{i}].options[{j}].canvas: {err}"

        kind = q.get("kind", "choice")
        if kind not in _KINDS:
            return f"questions[{i}].kind must be one of {', '.join(_KINDS)}"
        if kind == "edit" and not isinstance(q.get("draft"), str):
            return f"questions[{i}] (edit) needs a string draft"
        if kind == "rank" and len(q["options"]) < 2:
            return f"questions[{i}] (rank) needs at least 2 options"
        if kind == "scale":
            s = q.get("scale")
            if not isinstance(s, dict) or not all(_num(s.get(k)) for k in ("min", "max", "step")):
                return f"questions[{i}] (scale) needs scale: {{min, max, step}} numbers"
            if s["step"] <= 0 or s["min"] >= s["max"]:
                return f"questions[{i}].scale needs min < max and step > 0"
            if (s["max"] - s["min"]) / s["step"] > _MAX_SCALE_STEPS:
                return f"questions[{i}].scale has more than {_MAX_SCALE_STEPS} steps: raise step"
            if "default" in s and not (_num(s["default"]) and s["min"] <= s["default"] <= s["max"]):
                return f"questions[{i}].scale.default must be a number between min and max"
        if kind == "form":
            fields = q.get("fields")
            if not isinstance(fields, list) or not fields:
                return f"questions[{i}] (form) needs a non-empty fields list"
            for j, f in enumerate(fields):
                if not isinstance(f, dict) or not isinstance(f.get("label"), str) or f.get("kind") not in ("text", "number", "choice"):
                    return f"questions[{i}].fields[{j}] needs a string label and kind text, number or choice"
                if f["kind"] == "choice" and not (isinstance(f.get("options"), list) and f["options"]):
                    return f"questions[{i}].fields[{j}] (choice) needs a non-empty options list"
    headers = [q["header"] for q in expand_form_questions(questions)]  # answers come back keyed by header
    if repeated := sorted({h for h in headers if headers.count(h) > 1}):
        return f"headers and form field labels must be unique, repeated: {', '.join(repeated)}"
    return None


def expand_form_questions(questions: list) -> list:
    """Replace each form question by one plain question per field: the UIs show these one after another."""
    out = []
    for q in questions:
        if q.get("kind") != "form":
            out.append(q)
            continue
        for n, f in enumerate(q["fields"], 1):
            # question = the field name; part = "Profile · 2 of 4" heads the stage; context = the form's own question
            one = {"question": f["label"], "header": f["label"], "part": f"{q['header']} · {n} of {len(q['fields'])}",
                   "context": q["question"], "multiSelect": False,
                   "options": [{"label": o, "description": ""} for o in f.get("options", [])]}
            if f["kind"] != "choice" and "default" in f:
                one["kind"], one["draft"] = "edit", str(f["default"])  # typed answer, pre-filled
            if f["kind"] == "number":
                one["numeric"] = True  # internal: the UIs reject a non-number
            out.append(one)
    return out


async def ask_user_question_tool_(
    questions: List[AskQuestion],
    *,
    project_dir,
    model,
) -> str:
    """
    Ask the user one or more questions, shown one at a time in order.

    Args:
        questions: The answers come back as {header: answer}. Every question needs `question`, `header`,
            `options` and `multiSelect`: use `options: []` and `multiSelect: false` where they don't apply.
            `kind` (default "choice") picks how a question is asked:
              choice  options=[] → the user types an answer. Options set → the user picks one, or several when
                      multiSelect is true. Answer: the label (or a list of labels). "Other" is always added
                      so the user can type their own: never add it yourself.
              edit    draft="Dear Maria, ..." → the user edits your text in place. Answer: the edited text.
              scale   scale={"min": 10000, "max": 200000, "step": 5000, "unit": "EUR", "default": 50000} → the
                      user picks a number on the range (at most 1000 steps). Answer: the number.
              rank    options=[...] (2 or more) → the user puts them in order. Answer: the labels, first = top.
              form    fields=[{"label": "Client", "kind": "text"}, {"label": "Budget", "kind": "number",
                      "default": "50000"}, {"label": "Region", "kind": "choice", "options": ["EU", "US"]}]
                      → asked one field at a time. Answer: each field's label → its value.
            An option's `preview` (markdown) or `canvas` (a drawing) is shown next to the list while the cursor
            is on that option: use them only where seeing beats reading the description.

            Canvas: {"w": 60, "h": 12, "shapes": [...]}. w and h are a grid where 1 unit = 1 terminal
            column/row; it scales down to fit, never up. Shapes are drawn in order, later ones on top.
            Every shape has "type" and may set color (0-5, a theme palette slot), bold, dim:
              box    x, y, w, h; text = title; border = light|heavy|double|round
              text   x, y, text ("\n" for more lines); align = left|center|right (relative to x)
              line   x, y → x2, y2; arrow = true adds an arrowhead at the end
              fill   x, y, w, h; shade = light|medium|dark|full
              dots   points = [[x, y], ...]
              table  x, y, rows = [[header cells], [row cells], ...]
              chart  x, y, w, chart = the same spec the chart tool takes
            Example: {"w": 40, "h": 6, "shapes": [{"type": "box", "x": 0, "y": 0, "w": 18, "h": 5, "text": "Plan A"},
            {"type": "line", "x": 18, "y": 2, "x2": 30, "y2": 2, "arrow": true}]}
    """
    return questions
