from micro_cc.utils.msg_store_ import search_msgs


async def search_history_(query: str, limit: int = 10, project_dir: str = "") -> str:
    """Full-text search over this project's ENTIRE conversation history, including turns folded out of context by
    compaction (the summary is a paraphrase; this is the real thing). Use it for an exact quote, error string, file
    path, snippet or tool output.

    Case-insensitive substring match over every message's text (thinking, text, tool input and results; images
    skipped). Not semantic: search words you expect appeared verbatim.

    Args:
        query: Substring to search for, case-insensitive.
        limit: Max matches to return (default 10, most recent first).
    """
    matches = search_msgs(project_dir, query, limit)
    if not matches:
        return f"No matches for '{query}' in this project's history."
    lines = [f"[#{m['index']}, {m['role']}] {m['snippet']}" for m in matches]
    return f"{len(matches)} match(es) for '{query}':\n" + "\n".join(lines)
