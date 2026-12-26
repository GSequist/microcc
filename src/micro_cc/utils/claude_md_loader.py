import os

from micro_cc.utils.helpers import inject_dirs


def load_claude_md_file(project_dir: str) -> str:
    """CLAUDE.md of each --inject folder, then the project's own; "" when there is none."""
    found = []
    for path in [*(d / "CLAUDE.md" for d in inject_dirs()), os.path.join(project_dir, "CLAUDE.md")]:
        if os.path.exists(path):
            with open(path, "r") as f:
                found.append(f.read())
    return "\n\n".join(found)
