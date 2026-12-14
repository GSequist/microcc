"""Status marker convention: DONE/NEEDS_INPUT/FAILED in final text."""
import re

STATUS_INSTRUCTIONS = (
    "Before you finish, review your work against the original request: check each requirement "
    "and the evidence that it is met, run anything you built the way it was asked to be used, "
    "sanity-check the figures you report, and fix what falls short.\n"
    "When you are done, end your reply with exactly one line and nothing after it:\n"
    "STATUS: DONE — <one-line summary of what you did>\n"
    "or STATUS: DONE_QUIET — <one-line summary> when you checked and nothing needed doing or reporting\n"
    "or STATUS: NEEDS_INPUT — <one-line question for the user>\n"
    "or STATUS: FAILED — <one-line reason you could not finish>"
)
# Lenient: **STATUS: DONE** — x, STATUS: DONE: x, STATUS: DONE (no summary).
_STATUS_RE = re.compile(r"STATUS[*_`]*\s*:\s*[*_`]*\s*(DONE_QUIET|DONE|NEEDS_INPUT|FAILED|PAUSED)\b[*_`]*[ \t]*(?:[—–:-][ \t]*)?(.*)$",
                        re.IGNORECASE | re.MULTILINE)
SYMBOL = {"DONE": "+", "FAILED": "x", "NEEDS_INPUT": "?", "UNKNOWN": "?", "PAUSED": "=", "RUNNING": ">"}  # RUNNING tracked for completeness
def color(status: str) -> str:
    """Map status to color from active theme."""
    from micro_cc.utils import theme_store_
    return {
        "DONE": theme_store_.get("ok"),
        "FAILED": theme_store_.get("error"),
        "NEEDS_INPUT": theme_store_.get("warn"),
        "UNKNOWN": theme_store_.get("warn"),
        "PAUSED": theme_store_.get("paused"),
        "RUNNING": theme_store_.get("running"),
    }.get(status, theme_store_.get("warn"))


def parse(final_content: str):
    """Return (status, summary, body) from the last STATUS line (a reply may quote others before it); UNKNOWN if none."""
    matches = list(_STATUS_RE.finditer(final_content))
    if not matches:
        last_line = final_content.strip().splitlines()[-1][:100]
        return "UNKNOWN", last_line, final_content.strip()
    match = matches[-1]
    status = match.group(1).upper().replace("DONE_QUIET", "DONE")  # quiet is DONE to every reader; headless reads the word
    summary = match.group(2).strip().strip("*_`").strip() or "no summary given"
    body = final_content[: match.start()].rstrip().rstrip("*_`>#").strip()
    return status, summary, body
