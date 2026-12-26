"""Reviewed learning: runs propose memory and skill changes (review_job/ is injected into them), a person decides, and
approved ones reach the next runs from here."""

import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from cron import db
from micro_cc.skills import skill_loader
from micro_cc.utils import memory_store_

REVIEW_JOB = Path(__file__).parent / "review_job"  # skill_edit_, and the hook that turns edits into cron_proposals rows


def edit_skill_file(folder: Path, file: str, old_text: str, new_text: str) -> None:
    """Replace old_text (must occur once) in a skill's file, or append when old_text is empty; ValueError when it can't."""
    path = (folder / file).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise ValueError(f"{file} is outside the skill's folder")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if old_text and text.count(old_text) != 1:
        raise ValueError(f"old_text occurs {text.count(old_text)} times in {file}, it must occur exactly once")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace(old_text, new_text) if old_text else
                    f"{text.rstrip()}\n\n{new_text}\n" if text else new_text, encoding="utf-8")


def apply_memories(conn, job: str) -> None:
    """Write approved memory proposals into micro-cc's memory: approved -> applied."""
    for p in db.proposals(conn, job, "memory", "approved"):
        scope = p["payload"]["project_dir"] if p["payload"]["scope"] == "project" else None
        with conn.transaction():  # applied only counts once the memory is written: dying in between leaves it approved
            if not db.take_proposal(conn, str(p["id"])):
                continue  # another worker applied it
            if p["op"] == "delete":
                memory_store_.delete_memory(p["target"], project_dir=scope)
                continue
            text, description = p["new_text"] or None, p["payload"]["description"] or None
            changed = memory_store_.edit_memory(p["target"], text, description, project_dir=scope)
            if changed["status"] == "missing":
                memory_store_.add_memory(p["target"], description or p["target"], text or "", project_dir=scope)


def overlay_skills(conn, job: str, job_folders: list[Path], into: Path) -> list[str]:
    """Copy each skill with approved edits to into/skills and apply them there, so the image's own copy never changes; returns
    their names. An edit stays approved, and is laid over every launch, until you merge it and set it to applied."""
    edits = db.proposals(conn, job, "skill", "approved")
    if not edits:
        return []
    skills = {}
    for d in [skill_loader.SKILLS_DIR, skill_loader.GLOBAL_SKILLS_DIR, *(f / "skills" for f in job_folders)]:
        skills.update(skill_loader._scan_skills_dir(d))
    names = []
    for p in edits:
        folder = into / "skills" / p["target"]
        if p["target"] not in names:
            names.append(p["target"])
            if p["target"] in skills:
                shutil.copytree(skills[p["target"]]["path"], folder)
        try:
            edit_skill_file(folder, p["anchor"], p["old_text"] or "", p["new_text"] or "")
        except ValueError as e:  # the skill changed since: the edit no longer fits
            print(f"approved skill edit {p['id']} ({p['target']}) not applied: {e}", file=sys.stderr)
    return names


def sync(conn, job: str, proposed: str, approved: str, put_file: Callable[[str, str], None],
         list_files: Callable[[str], list[str]]) -> None:
    """Review proposals as .md files in two folders of any storage: each new one is written to proposed/, and once a person
    moves it to approved/ the next sync approves it. put_file(path, key) uploads; list_files("folder/") gives its names."""
    proposed, approved = proposed.rstrip("/"), approved.rstrip("/")
    try:
        moved = {Path(n).name for n in list_files(f"{approved}/")}
        for kind in ("memory", "skill"):
            for p in db.proposals(conn, job, kind, "proposed"):
                name = f"{kind}-{re.sub(r'[^A-Za-z0-9_-]+', '-', p['target'])[:60]}-{p['id']}.md"
                if name in moved:
                    db.set_proposal_status(conn, str(p["id"]), "approved", only_from="proposed")
                    continue
                if p["review_ref"]:  # already up for review
                    continue
                old = p["old_text"]
                if kind == "memory":  # what is there now
                    scope = p["payload"]["project_dir"] if p["payload"]["scope"] == "project" else None
                    old = (memory_store_.get_memory(p["target"], project_dir=scope) or {}).get("content")
                about = p["payload"].get("why") or p["payload"].get("description") or ""
                with tempfile.TemporaryDirectory() as d:
                    Path(d, name).write_text(
                        f"{kind} {p['op']}: {p['target']} {p['anchor'] or ''}\nitem: {p['item_key']}\nwhy: {about}\n\n"
                        f"OLD--->\n\n{old or ''}\n\n====\n\n<---NEW\n\n{p['new_text'] or ''}\n\n====\n", encoding="utf-8")
                    put_file(f"{d}/{name}", f"{proposed}/{name}")
                db.set_proposal_status(conn, str(p["id"]), "proposed", f"{proposed}/{name}", only_from="proposed")
    except Exception as e:  # storage that is down must not stop the queue
        print(f"review sync of {job} failed: {type(e).__name__}: {e}", file=sys.stderr)
