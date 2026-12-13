---
name: graph-orchestration
description: Reference for subagent orchestration — how spawning headless subagents (bash_ + microcc-headless), the ambient tracked-subagent status line, checkpoint wakeups (DONE/FAILED/PAUSED/NEEDS_INPUT), and message_session_ coordination between subagents actually work. re-read THIS skill any time during an orchestration (especially right after a checkpoint wakeup) to reload the full mechanism.
---

Orchestrate headless subagents (microcc-headless) toward a larger goal. There is no graph format: design
turn by turn and adjust as results come in. If the goal isn't clear, ask the user first.

Before spawning:
1. Show the user a plain ASCII diagram (subagents, jobs, dependencies, parallel vs blocking).
2. write_ GRAPH_PLAN.md in the project directory: a one-line mechanism reminder (bash_ + microcc-headless
   to spawn, monitor_ to check, message_session_ to coordinate, checkpoint wakeups) and each subagent's
   project_dir, job, dependencies and stage. Update it after every decision: it survives context
   compression, this turn does not, and a stale plan misleads a future you.

## Spawning

`bash_("microcc-headless <project_dir> \"<prompt>\"")` with NO trailing `&`: it registers the subagent,
detaches it itself, and returns within seconds with one of:

- `> STARTED — <name> running detached as pid N (log: …)`: running.
- `x REFUSED — <why>`: did NOT start, usually the concurrent cap (the user's /subagents, default 4). Wait
  for a checkpoint or stop one, then spawn again. Don't retry in a loop.

Rules:
- One level deep: a subagent's own spawns are REFUSED, so plan every agent from the boss.
- A subagent runs with no approval gate: scope its prompt safely.
- The STATUS: DONE/NEEDS_INPUT/FAILED instruction is appended for you; don't add it.
- Give each subagent its own fresh project_dir (its isolated conversation).
- Never pass `--foreground` from bash_: it blocks until bash_'s timeout.

Flags:
- `--model <alias>`: only when a step needs a different model; omitted = the session's current model.
  Use an exact alias the provider serves, read live (don't reuse an old list):
  `python3 -c 'from micro_cc.models import catalog, providers; print(catalog.models_for(providers.active_provider(), None))'`.
  On OpenRouter/Ollama the model is the free-text slug from /login, not a catalog alias:
  `python3 -c 'from micro_cc.utils.settings_store_ import get_setting; print(get_setting("model"))'`.
  An unknown alias is passed through and fails at the API.
- `--max-loops <N>`: for open-ended tasks that might never converge; when hit, the subagent reports PAUSED.

## Wakeups and checking

Every tracked subagent shows on the status line (> running, + done, x failed, = paused, ? needs input).
When one checkpoints you get a new turn on your own, no polling: one `<subagent-notification>` per
subagent with status, summary, its final reply in `<result>` (long ones cut, with the transcript path),
usage and transcript path. Act on it directly.

- `monitor_(action="check", targets=[project_dirs])`: on-demand sweep, safe to repeat, never double-wakes.
  While running it shows what the subagent is doing ("running bash_ for 3m" vs "waiting on the model for
  4m" vs "pid N NOT running"): a tool batch frozen for minutes is stuck; a long first model call is often
  just slow.
- `monitor_(action="watch", command="tail -f <path> | grep --line-buffered <pattern>", description=...)`:
  for anything more specific than a checkpoint (a pattern in a subagent's messages.jsonl or a log).
- A top-level headless boss stays up after its final reply until its subagents checkpoint, its timed
  watches end and its background jobs exit (--wait-timeout with no wakeup ends it). A subagent never
  waits: it ends at its final reply.

## Handling a checkpoint

- PAUSED: it hit a question and exited. Answer it yourself or ask the user, then relaunch:
  `microcc-headless <same project_dir> "<answer>"` continues its history.
- FAILED: retry, redesign that branch, or abandon it.
- DONE: start whatever depended on it.
Paused subagents stay on the status line until relaunched or abandoned. Update GRAPH_PLAN.md either way.

## Subagent-to-subagent coordination

Tell a subagent in its prompt to `message_session_(<sibling project_dir>, <message>)`, e.g. to hand over
findings. It works even if the sibling isn't running (durable inbox, read on its next run), so you need
not relay everything.

## Stopping a subagent

`bash_("kill <pid>")`, with the pid from its STARTED line or monitor_ check. SIGTERM stops it cleanly
(its shell jobs die with it, its transcript ends with STATUS: FAILED, a relaunch continues). Then do
nothing more: within 3s the tracker notices the dead pid, marks it FAILED and wakes you.
- Never find the pid with `ps`/`pgrep` on command text: it mismatches. Fallback source:
  `subagents[<project_dir>]["pid"]` in the tracker file below.
- Never edit, delete or search for the tracker file.

## Mechanism files and paths

Mechanisms live in the installed micro_cc package, not project_dir: start_headless_.py (spawn, wait),
utils/subagent_tracker_.py, tools/monitor_.py, tools/monitor_watch_.py, tools/message_session_.py.
Resolve the base once with `python3 -c 'import micro_cc, os; print(os.path.dirname(micro_cc.__file__))'`
and read_ paths under it. Never search from `/` (it blows bash_'s timeout); scope any search to that
package dir, `~/.micro-cc/`, or the project_dirs in play.

The boss's tracker is `~/.micro-cc/projects/<safe_basename>_<hash>/tracked_subagents.json`, where hash
is `sha256(abspath(project_dir)).hexdigest()[:16]` and safe_basename replaces non `[A-Za-z0-9_-]`
characters with `_` (or `ls ~/.micro-cc/projects/` and match the prefix).
