# Scheduled runs

`cron/` runs `microcc-headless` over queued work items, on any number of machines. It is not part of the pip package: it is a library you copy into your project and build into your image. micro-cc is installed inside the image, so your machine needs only Docker.

## Build your own

`cron/` never imports your project. Your project wraps it, and four things are yours: the `Dockerfile`, `run.py`, the jobs and the secrets.

```
invoices-cron/
  Dockerfile        yours, and the one that is built
  .dockerignore     **/.env  **/.git  **/__pycache__   (one per line)
  .env              for local runs, never in the image; start from cron/.env.example
  run.py            yours: what to queue, what each job may do, where messages go
  jobs/invoices/    yours: tools/ hooks/ skills/ mcps/ CLAUDE.md
  cron/             copied from micro-cc, unchanged
```

```bash
docker build -t invoices .                                        # from your project's root, not from cron/
docker run --rm --env-file .env invoices                          # one pass; your scheduler starts it again
docker run --rm --env-file .env invoices python -m cron.jit report invoices
```

**Dockerfile.** `cron/Dockerfile` is only an example and your build never reads it. Yours starts from it:

```dockerfile
FROM python:3.13-slim
# curl for the agent's calls; procps (ps) so background jobs are tracked
RUN apt-get update && apt-get install -y --no-install-recommends curl procps && rm -rf /var/lib/apt/lists/*
# pin it: micro-cc[postgres]==X.Y.Z
RUN pip install --no-cache-dir "micro-cc[postgres]"
RUN useradd --create-home --uid 10001 app
WORKDIR /app
# root's, like everything copied: the agent can't change them
COPY cron /app/cron
COPY jobs /app/jobs
COPY run.py /app/run.py
ENV PYTHONPATH=/app
# emptied after every item
ENV CRON_WIPE=/home/app:/work:/tmp:/var/tmp:/dev/shm:/dev/mqueue:/run/lock
RUN chmod 755 cron/startup.sh
ENTRYPOINT ["/app/cron/startup.sh"]
# your run.py, not the example cron.run
CMD ["python", "-m", "run"]
```

**What starts.** `startup.sh` runs at every container start: it prepares the folders as root, drops to `app` and execs the `CMD`, so your `run.py` is the container's first process. Arguments to `docker run` replace the `CMD`.

**run.py.** An item is `item_key` in its job's queue and works in `project_dir`. The conversation in Postgres is stored under that path, so keep it the same on every machine and put the job's name in it. `request_id` says which version of the item this is: the same one twice is queued once.

```python
"""One pass: queue the open work, run it, send the messages."""
import os, signal, sys
from cron import db, runner

JOB = "invoices"

def settings() -> runner.Settings:
    return runner.Settings(
        **runner.DEFAULT_SETTINGS | {"max_loops": 60, "answer_deadline_s": 3 * 24 * 3600},   # add model="..." for this job
        inject=["/app/jobs/invoices"],   # this job's tools/ hooks/ skills/ mcps/ CLAUDE.md
        proxy={"erp": {"url": os.environ["ERP_URL"], "headers": {"Authorization": f"Bearer {os.environ['ERP_TOKEN']}"},
                       "allow": ["GET /tickets/{item}", "POST /tickets/{item}/notes"]}},   # {item}: this run's item_key
        expect=["POST /erp/tickets/{item}/notes"],   # "done" without this call is reported as in doubt
        review_edits=True,               # memory and skill changes wait for a person
    )

def open_items() -> list[tuple[str, str]]:
    """(item_key, version), from your system."""
    return []

def send(notice: db.Notice) -> None:
    """Tell a person: Teams, mail, your system. Raise to have it retried."""
    print(notice["message"]["summary"], *notice["message"].get("doubts", []), sep="\n  ! ")

def main() -> None:
    if os.getpid() != 1:                 # only then is everything wiped between items
        sys.exit("run it through startup.sh")
    signal.signal(signal.SIGTERM, runner.stop)   # a deploy: store the run and give the item back
    conn = db.connect(os.environ["MICRO_CC_POSTGRES_URL"])
    db.init_db(conn)
    for item, version in open_items():
        db.submit(conn, JOB, item, f"/work/{JOB}/{item}", f"Check invoice {item}", request_id=f"{item}:{version}")
    db.expire_waits(conn, JOB)
    while runner.run_one(conn, JOB, settings()):
        runner.dispatch(conn, JOB, send)   # a question goes out now, not after the last item
    runner.dispatch(conn, JOB, send)

if __name__ == "__main__":
    main()
```

`run_one` takes four more functions when a job needs them:

| argument | what it is for |
|---|---|
| `before_run(run) -> str \| None` | fresh facts fetched right before every launch; the text joins the prompt |
| `put_file(path, key)`, `get_file(key, path)` | keep the item's folder between runs; without them its files are gone after each run |
| `delete_file(key)` | remove the archive a newer one replaced |

A question is answered with `db.answer(conn, wait_id, {"text": ...}, by)`, from your own system or with `cron.watch` below; the next pass goes on with it.

**Keeping cron/ up to date.** Change nothing inside it, so an update is a plain replacement. Then run your tests and rebuild:

```bash
rm -rf cron && cp -R ~/micro-cc/cron cron     # from a fresh pull of micro-cc
```

Pin `micro-cc[postgres]` in your `Dockerfile` to the release that came with that copy.

## How a run goes

What a run ends with, and what happens next (`runner.decide`):

| headless reports | the item | next launch |
|---|---|---|
| done, or failed by its own account | done / failed | when you submit it again |
| a question, or a tool hook's `park` | waiting, with a row in `cron_waits` | after `db.answer(conn, wait_id, {"text": ...}, by)`; for an approval `{"approved": True}` |
| killed, crashed, loop limit, timeout, model error | pending, failed after `max_attempts` | the same conversation, told to continue |
| busy (another process holds the conversation), or the container was told to stop | pending, the attempt isn't counted | the same way again, or told to continue |

### When something dies halfway

A run's effects count at one moment: the commit that ends `run_one`. The item's state, its files, the answers it used, its question and the message to a person are stored in that commit, and only if this worker still holds the lease.

| what happens | result |
|---|---|
| the machine dies | the lease runs out (`lease_s`) and the next claim continues the conversation |
| the container is told to stop (deploy, scale-in) | `runner.stop` handles SIGTERM: headless stores its transcript, the files are stored, the item goes back to the queue at once |
| Postgres fails over | the run goes on and renews when it is back. If it stays away for about two thirds of `lease_s`, headless is stopped while the lease still holds, so two machines never work on one item |
| a worker stalls and another takes the item | the first one can store nothing: the lease check is in the same commit |
| it dies between sending a message and marking it sent | the message goes out twice: `notice["id"]` is the same, use it to drop the second one |

Give the container time to stop, 60 s or more: `docker stop -t 60`, `terminationGracePeriodSeconds` in Kubernetes, `stopTimeout` on ECS. With less it is killed as if the machine had died. A write to your own system can't be part of the commit: a run that is continued is told to check whether it took effect, so make such calls repeatable (an idempotency key) where you can.

A run continued after a crash repeats its open request byte for byte only on the same micro-cc version: tool definitions and
parts of the system prompt come from the code. If something downstream recognises requests by content, finish a run on the
version it started with.

Background work doesn't outlive a run: subagents, `cmd &` jobs and watches. `run_one` notes what each run starts, while it
runs, and the next launch names what was not seen to finish, also after the machine died.

### Watching it

`cron.watch` shows what needs a person, and any run as a graph of what the agent thought, called and got back, live or weeks later. It reads only Postgres, so it runs on any machine that reaches the database.

```bash
docker run --rm -it --env-file .env invoices python -m cron.watch --as Ann              # all jobs
docker run --rm -it --env-file .env invoices python -m cron.watch invoices T-4711       # one item; live when it is running
docker run --rm --env-file .env invoices python -m cron.watch invoices T-4711 --once --run 2     # its second run, as text
docker run --rm --env-file .env invoices python -m cron.watch invoices --calls writes --once    # what was written where
```

**Over weeks** you don't keep it open. `send` in `run.py` tells people when an item asks something, fails or is in doubt; open `watch` then:

1. **needs you** holds every open question, failure and result in doubt, whatever its age. If it says "nothing needs you", you are done.
2. Enter opens an item. `a` answers its question, and the next pass goes on with it. `x` marks a failed or doubted result as checked. Both need `--as NAME`, which is stored with it.
3. `/` finds an item of any age by its key or summary.
4. The third line turns red when an item has been due for more than an hour and no run has started: cron can't report that its own scheduler has stopped.

**After a long time.** Every screen is paged, so nothing is out of reach: scroll past the last row for the next page and past the
first to go back. In an item, ← past the oldest loaded run fetches earlier ones, and ↑ past a long run's first step fetches
the steps before it. "lately" and the calls list go back `--since` days (default 7); what needs you and `/` have no limit of age.

**Calls.** `c` opens every call the agents made to your systems, from the list (the job) or from an item (all its runs): counted
by endpoint on top, then one line each with its status and time. `f` narrows to writes, then to problems (refused, or never
answered), `/` to a path or item, and Enter opens the step that made the call. The same POST going through twice is marked. Only
calls through the proxy are there, without their bodies or query strings; what was sent is in the step.

**Live**, the list shows what each running item is thinking or calling at that moment. Open one and the graph grows as it works, with its current thought appearing word by word on the right. ↑ stops following, `l` goes back to live.

```
 agent    ─────███──────█████████────███──      one axis for all runs; time without a run is drawn short
 systems       r        r  r         ✗          calls the proxy saw: r read, W write, ✗ refused, ? no answer
 people                                         ? asked, ! answered

 ╭─    2s  ■   GET /erp/invoices/4711 → 200            │ agent called
 │     2s  ◇   The invoice is over 12,400.50 from V-9  │ POST /erp/invoices → 409
 │     4s  ■   GET /erp/orders/PO-5531 → 200           │ ! 4170  first came up in its own thinking, no result had it
 │     4s  ■   starts vendor-check                     │ ← 12400.5, v-9  from curl $ERP_URL/invoices/4711
 │     5s  ├─◇ vendor-check: I look at its changes     │
 ├─    5s  ◇ │ The order allows it, so post it         │ curl -X POST $ERP_URL/invoices -d '{"amount": 12400.50, ...
 ╰▶ ▌  6s  ✗ │ POST /erp/invoices → 409                │ ── came back
       6s  │ ■ GET /erp/vendors/V-9/changes → 200      │ {"error": "cost centre 4170 is closed"}
```

- `◇` thought, `◆` said, `■` call, `▲` a write that went through, `✗` failed or refused. A subagent has its own branch.
- The arrows on the left lead to the selected step from the steps that first had its values, and from it to the steps that use them. What it doesn't rest on is greyed out.
- `w` ("where from") jumps back along the graph, step by step, also into an earlier run.
- `!` marks a value in a call that no result had: the agent worked it out, or made it up.
- ↑ ↓ choose a step and the top shows the item as it stood then; ← → choose the run; Enter shows a step's full text.

Values are ids, amounts and dates, compared as text, so names and free text aren't linked, and a result is only searched in its first 4,000 characters. A subagent's thoughts come when they are finished, not word by word. A subagent that starts one of its own shows only that call.

**In doubt.** When an item ends, `runner.find_doubts` compares its result with the calls the proxy saw. These are fixed rules, no model:

| the item is | in doubt when |
|---|---|
| done | a write was refused, or got no answer, and the same call didn't succeed later |
| done | the same POST with the same content went through twice, without an `Idempotency-Key` header |
| done | a call you listed in `expect` didn't succeed (not after `DONE_QUIET`, nothing to report) |
| failed | a write went through all the same, so the work may be half done |

```python
expect=["POST /erp/tickets/{item}/notes"],                  # in Settings: METHOD /<route>/path
proxy={"erp": {..., "reads": ["POST /search"]}},            # calls that aren't GET but change nothing
```

Without `expect`, an agent that says "posted" and never tried isn't noticed, so list the calls that make the job done. A call that succeeded says the system accepted it, not that the amount was right. Calls the agent makes without a proxy route aren't seen. Calls to an MCP server are all POSTs, and which tool they called isn't recorded; put its path in `reads`, or repeated lookups look like double writes.

`cron_attempts` and `cron_effects` keep every run and call (method and path, no query string, a hash of the body but not the body). `cron_trace` keeps the steps with their text, so it holds what your systems returned, like the transcripts do. Nothing deletes them; decide how long you need them.

### What a job injects

A folder in `inject` is copied for each run and only that run sees it (its subagents too), so one image serves many jobs:

```
jobs/invoices/
  tools/erp.py          public functions are tools, offered from the first turn
  hooks/policy.py       before / after around every tool call, after the image's own ~/.micro-cc/hooks
  skills/recon/SKILL.md
  mcps/erp.json
  CLAUDE.md             read before the project's own CLAUDE.md
```

A folder that is missing, or has a tool or hook that doesn't load, fails the run instead of running without it. Outside cron the same is `microcc-headless --inject DIR`.

### Keys stay out of the agent

For each route in `proxy`, `run_one` listens on localhost while the run lasts and gives the agent `$ERP_URL`. The agent calls `curl $ERP_URL/tickets/7`; the proxy adds the headers and forwards the call. Your skill or `CLAUDE.md` says which calls to make when.

`allow` is what the run may do, whatever the ticket's text talks it into; everything else gets a 403 and never leaves the machine. `"GET /tickets/{item}"` is that exact path for the run's own item. `*` is any one segment, a final `/**` anything below, `?*` at the end allows a query string, and method `*` is any.

Model calls and web search go through the same proxy without any setup: the run has a stand-in for each key, and the proxy puts in the real one on the way out. So subagents work (their memory or skill ideas go into their report, for the main agent to propose), and no key is in the agent's environment or shell. For an MCP server, make it a route and write `"url": "${ERP_URL}/mcp"` in its `mcp.json`.

Of the cron process's environment the run gets only `PATH`, locale, certificate and micro-cc settings; name others it needs in `env=["REPORT_LANG"]`. The provider is the one your env names (`MICROCC_PROVIDER` if several); Vertex isn't supported, as it signs in with Google credentials rather than a key. The Postgres URL can't go through the proxy: headless holds it and hides it from the shell. The proxy connects directly and doesn't use `HTTPS_PROXY`.

The `Dockerfile` and `startup.sh` here do the following:
- Secrets are container environment variables (`--env-file` locally, secrets on the container job). No `.env` goes into the image or `~/.micro-cc`.
- The container starts as root only to prepare, then `exec setpriv ... --reuid=app` runs the script. With `exec` no root shell stays behind holding the environment.
- `/app/cron` and `~/.micro-cc` are root's; only what micro-cc writes (`projects`, `sessions`, `s`, `mcp-logs`) is open, so the agent can't change the code, its tools, hooks or where keys are sent.

### Approvals

A tool hook that returns `{"park": {"key": "writeback:T-1", "question": "Write to T-1?"}}` ends the run with that question. After `db.answer(conn, wait_id, {"approved": True}, "Ann")` the agent makes the call again and it goes through, once. In the TUI the same hook asks on the spot.

### Memory and skills a person approves

With `review_edits=True` the agent gets `skill_edit_`, and a hook turns its memory and skill changes into rows in `cron_proposals` instead of making them. The reviewer gets a message through `dispatch`.

```bash
python -m cron.jit proposals invoices     # what runs want to change, and why
python -m cron.jit approve ID             # or reject ID
python -m cron.jit applied ID             # you merged an approved skill edit into the skill itself
```

From the next launch on, an approved memory is written and an approved skill edit is laid over the job's copy of the skill.

### Reviewing as files in two folders

Instead of the commands above, a person can review `.md` files in any storage: S3, Blob, GitHub, SharePoint, a share.

**Setup, once per job:**

1. Create two folders in your storage, for example `review/invoices/proposed/` and `review/invoices/approved/`.
2. Name them in `run.py`: `REVIEW = {"invoices": ("review/invoices/proposed", "review/invoices/approved")}`.
3. Fill in `review_put(path, key)`, which uploads a local file, and `review_list(folder)`, which returns the file names in a folder.
4. Put the storage credentials in cron's environment (`.env` or container secrets). The agent doesn't get them; if it could write to `approved/`, it could approve itself. On a machine with a cloud role (EC2 instance profile, managed identity) any process may be able to ask for that role's credentials, so don't give the role write access to `approved/`, or block the metadata address for the agent.
5. Keep `review_edits=True` in the job's settings, or nothing is proposed.

**What happens:**

1. A run wants to change a memory or a skill. The change is not made; it is stored in `cron_proposals`.
2. After the runs, `review.sync` writes it to `proposed/` as `<memory|skill>-<name>-<id>.md`:

```
skill replace: recon SKILL.md
item: T1
why: the old rule misses credit notes

OLD--->

Match invoices by amount.

====

<---NEW

Match invoices by amount and credit note.

====
```

3. A person reads it and **moves it to `approved/`**, keeping its name. To turn it down, leave it or delete it: nothing is applied without the move.
4. The next pass sees it there before the runs: a memory is written, a skill edit is laid over the job's copy of the skill. Edits made inside the file are not read back.
5. When you have merged a skill edit into the skill in your repo, run `python -m cron.jit applied ID` so it isn't laid over again.

If the storage is unreachable, the pass logs it and runs the items anyway.

The two functions for S3 (add `boto3` to the `Dockerfile`):

```python
s3 = boto3.client("s3")

def review_put(path: str, key: str) -> None:
    s3.upload_file(path, BUCKET, key)

def review_list(folder: str) -> list[str]:
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=folder)
    return [o["Key"].rsplit("/", 1)[-1] for page in pages for o in page.get("Contents", [])]
```

And for a GitHub repository (git keeps no empty folders, so commit a `.gitkeep` into both):

```python
API = "https://api.github.com/repos/acme/agent-review/contents/"
HEADERS = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}

def review_put(path: str, key: str) -> None:
    body = {"message": f"proposal {key}", "content": base64.b64encode(Path(path).read_bytes()).decode()}
    try:
        urllib.request.urlopen(urllib.request.Request(API + key, json.dumps(body).encode(), HEADERS, method="PUT"))
    except urllib.error.HTTPError as e:
        if e.code != 422:  # 422: the file is already there
            raise

def review_list(folder: str) -> list[str]:
    with urllib.request.urlopen(urllib.request.Request(API + folder.rstrip("/"), headers=HEADERS)) as reply:
        return [f["name"] for f in json.load(reply)]
```

### Files and clean-up

One container runs one item after another, so after each `run_one` kills every other process in the container and deletes every file its user owns in the folders `CRON_WIPE` names (the `Dockerfile` lists all it can write to): the item's folder, transcripts, temp files. Nothing of one item is there for the next. This happens only when `CRON_WIPE` is set, cron is the container's first process (`startup.sh` sees to that) and it isn't root. Mounted volumes under those folders are left alone.

So files only survive between runs if you store them. That covers everything in the item's folder, libraries too when they are installed there (a venv in `.venv`, a local `npm install`), so say so in the job's `CLAUDE.md`:

```python
runner.run_one(..., put_file=lambda path, key: s3.upload_file(path, BUCKET, key), get_file=lambda key, path: s3.download_file(BUCKET, key, path),
               delete_file=lambda key: s3.delete_object(Bucket=BUCKET, Key=key))
```

Every run stores a new file and the commit that ends the run switches the item to it, so a half-finished upload is never used. `delete_file` then removes the one it replaced; without it they stay in your storage.

The folder is stored when a run ends; a container that dies mid-run loses that run's files, and the conversation in Postgres says what was done. If storing fails, the item runs again.

### Compiling repeated lookups

Runs of one job often start with the same lookups. `python -m cron.jit` finds them, has a model turn them into code, and lets you test that code before the model depends on it. It needs `MICRO_CC_POSTGRES_URL` set for both the runs and the command, because it reads the transcripts micro-cc keeps there.

```bash
python -m cron.jit report invoices             # which steps repeat across the last 30 finished items, and how many turns they take
python -m cron.jit compile invoices            # a model reads those runs and writes gather.py; read it
python -m cron.jit shadow invoices gather.py   # run it beside the next runs, only recording what it finds
python -m cron.jit report invoices             # how many of the facts the model used did gather find, and what it missed
python -m cron.jit live invoices --as prompt   # run it before each new item's launch and put its output in the prompt
python -m cron.jit live invoices --as tool     # or: offer it to the model as the tool gather_
python -m cron.jit off invoices                # stop
```

`gather.py` defines one function, `gather(item_key: str, prompt: str) -> str`. It runs in its own process with a 30 s limit; when it fails, the model does the lookups itself, as before. It gets the agent's environment, so systems through the proxy and no keys, but the cron user's file rights, and `compile` learned it from transcripts that may hold outside text, so read it before `shadow` and check that it only reads. `compile` after a shadow period improves the current version using what it missed. `report` matches SQL by its verb and tables and shell commands without flags and numbers. "Facts" are ids, amounts and dates, so a missed name or free text doesn't show up in the count.
