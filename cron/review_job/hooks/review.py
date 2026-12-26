"""Memory and skill changes become cron_proposals rows for a person to approve; the change itself doesn't run."""

import os
import re
import shutil
import tempfile
from pathlib import Path

from cron import db
from cron.review import edit_skill_file
from micro_cc.skills import skill_loader

MATCH = "memory_|skill_edit_|write_|edit_"
_PROPOSED = "Proposed for review: saved, and the reviewer is told. Finish your own task: don't ask for approval of this, don't propose it again."


def before(name: str, args: dict, project_dir: str) -> dict | None:
    if name in ("write_", "edit_"):  # the back door to the same change
        path = Path(project_dir, args.get("file_path", "")).resolve()
        folders = [Path(s["path"]).resolve() for s in skill_loader._load_skills(project_dir).values()]
        return {"result": "Skill files change through skill_edit_ only."} if any(path.is_relative_to(f) for f in folders) else None

    if name == "memory_":
        action, key, text, about = (args.get(k) or "" for k in ("action", "key", "content", "description"))
        if action not in ("add", "edit", "delete") or not key or (action == "add" and (not text or len(about) < 30)):
            return None  # a read, or a call memory_ itself refuses with the reason
        kind, target, op, file, old = "memory", key, action, None, None
        payload = {"description": about, "scope": args.get("scope") or "global", "project_dir": project_dir}
    else:
        kind, target, file, old, text = "skill", args["skill"], args.get("file") or "SKILL.md", args.get("old_text") or "", args["new_text"]
        if not re.fullmatch(r"[\w-]+", target):
            return {"result": "Error: a skill name has only letters, digits, - and _."}
        current = skill_loader.get_skill_path(target, project_dir)
        with tempfile.TemporaryDirectory() as d:  # try it on a copy: a proposal that doesn't fit is the model's to fix now
            if current:
                shutil.copytree(current, Path(d) / "s")
            try:
                edit_skill_file(Path(d) / "s", file, old, text)
            except ValueError as e:
                return {"result": f"Error: {e}"}
        op, payload = "replace" if old else "append" if current else "create", {"why": args.get("why") or ""}

    if not os.environ.get("MICRO_CC_POSTGRES_URL"):  # a subagent: its shell-given environment has no database
        return {"result": "Only the main agent can propose memory or skill changes: put this in your final report."}
    with db.connect(os.environ["MICRO_CC_POSTGRES_URL"]) as conn:
        job, item = os.environ["MICROCC_CRON_JOB"], os.environ["MICROCC_CRON_ITEM"]
        if not any((p["target"], p["op"], p["anchor"], p["old_text"], p["new_text"]) == (target, op, file, old, text)
                   for p in db.proposals(conn, job, kind, "proposed")):  # a retried run proposes it again
            with conn.transaction():  # no proposal that nobody is told about
                p = db.propose(conn, job, item, kind, target, op, text, old, file, payload)
                db.add_notice(conn, job, item, {"state": "proposal", "summary": f"{kind} {op}: {target}",
                                                "body": payload.get("why") or payload.get("description") or "", "proposal_id": str(p["id"])})
    return {"result": _PROPOSED}
