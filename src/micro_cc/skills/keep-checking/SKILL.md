---
name: keep-checking
description: "Use when the user wants something checked or done repeatedly in the background: 'keep checking my emails and draft replies', 'let me know when X happens', 'every morning do Y', 'monitor this'."
---

# Keep checking

Poll and schedule live in `schedule_` (load it first: `search_tools(action="add", names="schedule_")`, then call via `use_tool_`); a live stream is `monitor_(action="watch")`. Each wakes you only when something happens. Don't loop or sleep in bash for this.

These run only in the interactive session: a headless run refuses a poll and never fires a schedule (there, cron re-runs you).

## Pick one

| User wants | Use |
|---|---|
| React to **new things** (emails, files, records) | `schedule_(action="poll")` |
| React to a **live stream** (a log, a running process) | `monitor_(action="watch", persistent=True)` with `tail -f … \| grep --line-buffered …` (without persistent it stops after 5 min) |
| Act **at a time** ("every morning at 9", "in 20 min") | `schedule_(action="schedule")` |

## Poll

```
schedule_(action="poll", spec="5m", description="new emails",
          mcp_tool="search_threads", mcp_args={"query": "is:unread in:inbox"}, key="id",
          prompt="For each new email: read it, draft a reply as a DRAFT. Never send.")

schedule_(action="poll", spec="2m", description="new Desktop files",
          command="ls -1 ~/Desktop",
          prompt="Upload each new file to <API> with curl, then tell the user.")
```

- Load the MCP tool with `search_tools` first and call it once yourself, so you know the args and output work.
- `key` = the field that identifies an item in JSON output (e.g. `id`). Leave it out for line output.
- Whatever is already there counts as seen; only new items wake you.
- `prompt` comes back with every wake. Write it so you can follow it without remembering this chat.
- 5m is a good default. Don't go under 2m unless the user asks.
- If the user wants it back after they close and reopen microcc, use `durable=True` (nothing runs while it's closed). Default limit is 7 days (`max_age_days=0` = no limit).
- Stop a poll or watch with `monitor_(action="stop", watch_id=…)`, a schedule with `schedule_(action="unschedule", schedule_id=…)`. List them with `monitor_(action="list")` and `schedule_(action="schedules")`.

## Safety

- Draft, don't act: never send, delete, pay or post for the user unless they asked for exactly that.
- If one wake brings lots of items, handle them briefly. For heavy work per item, spawn a subagent.

## Tell the user (plain words)

- What you're checking, how often, and what you'll do.
- microcc must stay open. The screen may go dark; the computer stays awake by itself.
  On a laptop: keep it plugged in and the lid open.
- To stop: tell you "stop checking", or press ctrl+b, select the check and press Enter.
- If a wake says it **stopped** (login expired, errors, time limit), tell them why and how to restart.
