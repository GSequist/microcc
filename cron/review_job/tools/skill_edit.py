from pathlib import Path

from cron.review import edit_skill_file
from micro_cc.skills.skill_loader import GLOBAL_SKILLS_DIR, get_skill_path, reload_skills


def skill_edit_(skill: str, new_text: str, old_text: str = "", file: str = "SKILL.md", why: str = "", *, project_dir: str) -> str:
    """Improve a skill, or add a new one, when this work taught you something the next run should know.

    Args:
        skill: the skill's name; a new name creates it (then new_text is a whole SKILL.md, with name and description frontmatter).
        new_text: the text to put in.
        old_text: the exact text it replaces, which must occur once. Empty: new_text is added at the end.
        file: which file of the skill.
        why: what happened that shows the change is needed; the reviewer reads this.
    """
    try:
        edit_skill_file(Path(get_skill_path(skill, project_dir) or GLOBAL_SKILLS_DIR / Path(skill).name), file, old_text, new_text)
    except ValueError as e:
        return f"Error: {e}"
    reload_skills(project_dir)
    return f"Updated skill {skill}."
