"""Example cron entrypoint built on micro_cc.cron: copy into your project, fill the four marked functions, run from cron.

    pip install "micro-cc[postgres]"
    MICRO_CC_POSTGRES_URL=postgresql://... python cron_tickets.py      # every N minutes, on any number of replicas
"""

import os
import shutil
import socket
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from micro_cc.cron import db, runner

JOB = "tickets"
WORK_DIR = Path(os.getenv("WORK_DIR", "/work"))          # one project_dir (one conversation) per ticket
EXTENSIONS = Path(__file__).parent                       # this project's hooks/, tools/, skills/
SETTINGS = runner.Settings(lease_s=300, max_attempts=3, max_loops=60, loop_resumes=1,
                           skills=["xlsx", "docx"], disallowed_tools=[], no_subagents=False,
                           answer_deadline_s=3 * 24 * 3600)


class Ticket(TypedDict):
    id: str
    title: str
    last_entry_at: datetime      # newest entry on the ticket in your system
    last_entry_text: str
    last_entry_by: str


def fetch_open_tickets() -> list[Ticket]:
    """YOURS: open tickets from your ticket system, each with its newest entry."""
    return []


def build_prompt(t: Ticket) -> str:
    """YOURS: the prompt for a ticket's new entry (the conversation already holds everything before it)."""
    return f"Ticket {t['id']}: {t['title']}\n\nNew entry from {t['last_entry_by']}:\n{t['last_entry_text']}"


def write_back(ran: runner.Ran) -> None:
    """YOURS: put the run's analysis on the ticket (summary + body), mark it waiting / done in your system."""


def notify(ran: runner.Ran) -> None:
    """YOURS: tell a person (chat webhook, email); the summary is the message."""


def main() -> None:
    conn = db.connect(os.environ["MICRO_CC_POSTGRES_URL"])
    db.init_db(conn)
    for kind in ("hooks", "tools", "skills"):  # this project's extensions, as micro-cc loads them from ~/.micro-cc
        if (EXTENSIONS / kind).is_dir():
            shutil.copytree(EXTENSIONS / kind, Path.home() / ".micro-cc" / kind, dirs_exist_ok=True)

    # Gate: a ticket whose newest entry changed gets a new request_id and is queued; unchanged is a no-op.
    # An open question on the ticket is answered by that new entry.
    for t in fetch_open_tickets():
        request_id = f"{t['id']}:{t['last_entry_at'].isoformat()}"
        waiting = db.open_question(conn, JOB, t["id"])
        if waiting and waiting["created_at"] < t["last_entry_at"]:
            db.answer(conn, str(waiting["id"]), {"text": t["last_entry_text"]}, t["last_entry_by"])
        else:
            db.submit(conn, JOB, t["id"], str(WORK_DIR / t["id"]), build_prompt(t), request_id)

    for w in db.expire_waits(conn, JOB):
        print(f"no answer in time: {w['item_key']}")

    worker = f"{socket.gethostname()}:{os.getpid()}"
    while (ran := runner.run_one(conn, JOB, SETTINGS, worker)) is not None:
        print(f"{ran['item_key']}: {ran['result']['outcome']}/{ran['result']['reason']} -> {ran['next']['state']}")
        if ran["next"]["state"] in ("done", "waiting", "failed"):
            write_back(ran)
        if ran["next"]["notify"]:
            notify(ran)


if __name__ == "__main__":
    main()
