#!/usr/bin/env bash
# Container entrypoint: prepare as root, then run your cron script as `app`. The agent runs as `app` too, so whatever root
# owns here it can use but not change. One pass, then the container exits; your scheduler starts it again.
set -euo pipefail

: "${MICRO_CC_POSTGRES_URL:?must be set}"

APP_HOME=/home/app
MCC="$APP_HOME/.micro-cc"

# --- 1. as root ---
# Fetch what the runs load and the agent must not touch, e.g. skills from a shared folder into /app/cron/jobs/invoices/skills.

# The home folder is root's and sticky: `app` can create files in it, but not move ~/.micro-cc away and put its own there.
install -d -o root -g app -m 1775 "$APP_HOME"
# ~/.micro-cc is closed: tools/ and hooks/ are code, mcps/ and catalog.json decide where keys are sent.
install -d -o root -g root -m 755 "$MCC" "$MCC"/{tools,hooks,skills,mcps}
: > "$MCC/.env"   # secrets come from the container's environment, never from a file `app` can read
# Only what micro-cc writes while it runs is open.
install -d -o app -g app -m 700 "$MCC"/{projects,sessions,s,mcp-logs} /work

# --- 2. as app ---
# exec: no root shell stays behind. The script inherits the secrets, run_one keeps them from the agent.
export HOME="$APP_HOME"
export PYTHONNOUSERSITE=1   # Python packages the agent puts in ~/.local don't load into the next run
# exec also makes the script the container's first process, which lets run_one wipe everything between items.
# No arguments: one pass over the queue. With arguments, run those instead: ... mycron python -m cron.jit report example
[ $# -gt 0 ] || set -- python -m cron.run
exec setpriv --reuid=app --regid=app --init-groups --no-new-privs "$@"
