"""<process-status> wake turn (bash_tool.format_background_status) parsed into subagent_notice_-shaped cards."""

import re

_ENTRY = re.compile(r"^  PID (\d+) (started|finished|looks stuck): (.*?)  \(cwd=(.*?)\) — (.*)$", re.S)
_STATUS = {"started": "RUNNING", "finished": "DONE", "looks stuck": "NEEDS_INPUT"}


def parse(text: str) -> dict | None:
    """{notes, text, glyph} for a turn made of one <process-status> block, one note per PID event; None otherwise."""
    m = re.fullmatch(r"\s*<process-status>\n(.*?)\n</process-status>\s*(.*)", text, re.S)
    if not m:
        return None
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
