"""Wake turns parsed into subagent_notice_-shaped cards: <process-status> (bash_tool.format_background_status), and
monitor_ / schedule_ events ("[monitor: …]", "[schedule: …]" blocks, several when queued wakes merged)."""

import re

_ENTRY = re.compile(r"^  PID (\d+) (started|finished|looks stuck): (.*?)  \(cwd=(.*?)\) — (.*)$", re.S)
_STATUS = {"started": "RUNNING", "finished": "DONE", "looks stuck": "NEEDS_INPUT"}


_WAKE_HEAD = re.compile(r"^\[(monitor|schedule): (.*?)\]( .*)?$")
_ENDED = ("stopped", "ended", "time limit", "exited", "finished")


def _wakes(text: str) -> dict | None:
    """One note per "[monitor: desc]" / "[schedule: label]" block when the turn is nothing else; None otherwise."""
    blocks = []
    for line in text.strip().splitlines():
        head = _WAKE_HEAD.match(line)
        if head:
            blocks.append([head[1], head[2], (head[3] or "").strip(), []])
        elif blocks:
            blocks[-1][3].append(line)
        else:
            return None  # text before the first block: an ordinary message
    notes = []
    for kind, label, inline, body in blocks:
        first = inline or next((b.strip() for b in body if b.strip()), "")
        ended = kind == "monitor" and any(w in first.lower() for w in _ENDED)
        result = "\n".join([inline] + body if inline else body).strip()
        if kind == "monitor" and result:
            result = f"```\n{result}\n```"  # log lines and items: shown as sent, not reflowed as markdown
        notes.append({
            "name": kind, "status": "DONE" if ended else "RUNNING", "summary": label + (f" — {first[:100]}" if first else ""),
            "usage": "", "result": result, "transcript": "",
            "project_dir": "", "unread_mail": "",
        })
    if not notes:
        return None
    return {"notes": notes, "text": "", "glyph": "schedule" if all(n["name"] == "schedule" for n in notes) else "watch"}


def parse(text: str) -> dict | None:
    """{notes, text, glyph} for a turn made of one <process-status> block (one note per PID event), or of monitor_ /
    schedule_ wake blocks (one note each); None otherwise."""
    m = re.fullmatch(r"\s*<process-status>\n(.*?)\n</process-status>\s*(.*)", text, re.S)
    if not m:
        return _wakes(text)
    entries: list[str] = []
    for line in m[1].splitlines():  # a stuck entry spans several lines: only "  PID n " starts a new one
        if re.match(r"  PID \d+ ", line) or not entries:
            entries.append(line)
        else:
            entries[-1] += "\n" + line
    notes = []
    for entry in entries:  # the "Background process update:" header line doesn't match and is skipped
        e = _ENTRY.match(entry)
        if not e:
            continue
        pid, verb, command, cwd, rest = e.groups()
        out = re.search(r"captured to (.+?), read it", rest)
        notes.append({
            "name": f"PID {pid} {verb}", "status": _STATUS[verb], "summary": command.strip(), "usage": "",
            "result": f"cwd: {cwd}\n{rest.strip()}", "transcript": out[1] if out else "", "project_dir": "",
            "unread_mail": "",
        })
    return {"notes": notes, "text": m[2].strip(), "glyph": "bgproc"} if notes else None
