"""The cron tables (cron_runs, cron_attempts, cron_effects, cron_trace, cron_waits, cron_outbox, cron_proposals, cron_gathers,
cron_gather_runs) and every SQL statement on them; micro-cc's own tables are only read (transcript, whole_result)."""

import json
from datetime import datetime
from typing import Literal, TypedDict

import psycopg
from psycopg.rows import dict_row

from micro_cc.utils.helpers import project_hash

RunState = Literal["pending", "running", "waiting", "done", "failed"]
NextMode = Literal["prompt", "resume", "answer"]
GatherMode = Literal["shadow", "prompt", "tool", "off"]


class Background(TypedDict):
    """Something a run started that goes on beside it."""
    kind: str  # subagent | job | watch | poll
    what: str
    done: bool


class Run(TypedDict):
    job: str
    item_key: str
    project_dir: str
    state: RunState
    next_mode: NextMode
    prompt: str
    request_id: str | None
    claimed_by: str | None
    lease_until: datetime | None
    not_before: datetime | None
    attempts: int
    outcome: str | None
    reason: str | None
    summary: str | None
    body: str | None
    files_ref: str | None      # the archive of project_dir that put_file stored; get_file fetches it before the next launch
    doubts: list[str] | None   # where the finished item's result and the calls the proxy saw disagree: runner.find_doubts
    checked_by: str | None     # the person who looked at a failed or doubted result; a new result clears it
    created_at: datetime
    updated_at: datetime
    background: list[Background] | None  # started by the last run and not seen to finish


class Attempt(TypedDict):
    """One claim of an item. cron_runs has the item as it is now, these are its history."""
    id: int
    job: str
    item_key: str
    worker: str
    request_id: str | None
    mode: NextMode
    started_at: datetime
    ended_at: datetime | None  # None while it runs
    state: RunState | None     # what the item became: waiting, done, failed, or pending (it goes on in another attempt)
    outcome: str | None
    reason: str | None
    summary: str | None
    doubts: list[str] | None


class Effect(TypedDict):
    """A call to one of the job's systems, written down by the proxy: the agent can neither add nor change one."""
    id: str
    seq: int                   # the order they were made in: closer than started_at, which is measured on two clocks
    job: str
    item_key: str
    worker: str                # the attempt that made it
    route: str                 # the name in Settings.proxy
    method: str
    path: str                  # without the query string
    writes: bool               # not GET, HEAD or OPTIONS, and not in the route's reads
    body_hash: str | None      # None: no body, or the call has an idempotency key
    status: int | None         # None: no answer (yet), so a write may or may not have taken effect
    error: str | None          # why there is no answer, or that the allow list refused it
    started_at: datetime
    ended_at: datetime | None


class Step(TypedDict):
    """One thing an agent of a run thought, said or called, written by trace.py while it happens."""
    id: int
    job: str
    item_key: str
    worker: str                # the attempt it belongs to
    key: str                   # a call's id, or a name of its own; unique in the attempt
    agent: str                 # "" is the main agent, else the subagent's name
    parent: str | None         # the call that started the subagent
    kind: Literal["told", "think", "say", "call", "next"]  # next: the call whose arguments it is writing now
    name: str                  # a call's tool
    text: str                  # the thought, or a call's arguments as JSON
    output: str                # a call's result, its start
    error: bool                # the call failed, or the model's stream broke and it began again
    started_at: datetime
    ended_at: datetime | None  # None while it goes on, or when the run was cut off in it
    updated_at: datetime


class Notice(TypedDict):
    id: int
    job: str
    item_key: str
    message: dict              # a run: state, outcome, reason, summary, body, doubts, wait_id (set when it asks for an answer);
                               # a memory or skill change to review: state "proposal", summary, body, proposal_id
    attempts: int              # sends tried so far
    next_try_at: datetime
    sent_at: datetime | None
    error: str | None          # why the last send failed
    created_at: datetime


class Wait(TypedDict):
    id: str
    job: str
    item_key: str
    key: str
    kind: str                  # question | approval (a parked tool call: answer {"approved": true or false}) | anything a job defines
    question: dict             # what was asked, shown to the person
    deadline: datetime | None
    answer: dict | None
    answered_by: str | None
    answered_at: datetime | None
    consumed_at: datetime | None
    created_at: datetime


class Proposal(TypedDict):
    id: str
    job: str
    item_key: str | None
    kind: str                  # memory | skill | anything a job defines
    target: str                # which memory / skill / file it changes
    op: str                    # memory: add | edit | delete; skill: replace | append | create; or a job's own
    anchor: str | None         # skill: the file it changes; insert_after: the line it goes after
    old_text: str | None
    new_text: str | None
    payload: dict              # kind-specific extras
    status: str                # proposed | in_review | rejected | approved (skill: laid over every launch) |
                               # applied (memory: written; skill: you merged it into the skill itself)
    review_ref: str | None     # where it was put up for review (a doc link)
    created_at: datetime
    updated_at: datetime


class Gather(TypedDict):
    job: str
    mode: GatherMode           # shadow: beside headless, only recorded | prompt: output goes into the prompt |
                               # tool: the model can call it as gather_ | off: ignored
    code: str                  # Python source defining gather(item_key, prompt) -> str
    version: int               # +1 when the code changes; report compares the current version only
    updated_at: datetime


class GatherRun(TypedDict):
    job: str
    item_key: str
    version: int               # the cron_gathers version that ran
    mode: GatherMode           # the mode it ran in: only in shadow did the model not see the output
    output: str | None         # what gather returned
    error: str | None          # why there is no output: exception, timeout
    took_ms: int
    started_at: datetime       # started_at..finished_at: the transcript rows headless wrote in the same run
    finished_at: datetime


# One process at a time: create ... if not exists fails when two replicas run it together.
SCHEMA = """
select pg_advisory_xact_lock(hashtext('microcc_cron_schema')::bigint);
create table if not exists cron_runs (
  job text not null, item_key text not null,
  project_dir text not null,
  state text not null default 'pending',
  next_mode text not null default 'prompt',
  prompt text not null default '',
  request_id text,
  claimed_by text, lease_until timestamptz, not_before timestamptz,
  attempts int not null default 0,
  outcome text, reason text, summary text, body text,
  created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
  primary key (job, item_key)
);
alter table cron_runs add column if not exists files_ref text;
alter table cron_runs add column if not exists doubts text[];
alter table cron_runs add column if not exists checked_by text;
alter table cron_runs add column if not exists background jsonb;
create index if not exists cron_runs_claimable on cron_runs (job, state, not_before);
create index if not exists cron_runs_order on cron_runs (updated_at, job, item_key);
create index if not exists cron_runs_job_order on cron_runs (job, updated_at, item_key);
create index if not exists cron_runs_needing on cron_runs (updated_at, job, item_key)
  where checked_by is null and (state in ('waiting', 'failed') or doubts <> '{}');
drop index if exists cron_runs_updated;
drop index if exists cron_runs_open;
create table if not exists cron_attempts (
  id bigserial primary key,
  job text not null, item_key text not null, worker text not null, request_id text, mode text not null,
  started_at timestamptz not null default now(), ended_at timestamptz,
  state text, outcome text, reason text, summary text, doubts text[]
);
create index if not exists cron_attempts_item on cron_attempts (job, item_key, id);
create index if not exists cron_attempts_started on cron_attempts (job, started_at);
create table if not exists cron_effects (
  id uuid primary key, seq bigserial,
  job text not null, item_key text not null, worker text not null,
  route text not null, method text not null, path text not null, writes boolean not null,
  body_hash text, status int, error text,
  started_at timestamptz not null, ended_at timestamptz
);
create index if not exists cron_effects_item on cron_effects (job, item_key, seq);
create index if not exists cron_effects_started on cron_effects (started_at);
create table if not exists cron_trace (
  id bigserial primary key,
  job text not null, item_key text not null, worker text not null, key text not null,
  agent text not null, parent text, kind text not null, name text not null, text text not null, output text not null,
  error boolean not null, started_at timestamptz not null, ended_at timestamptz, updated_at timestamptz not null default clock_timestamp(),
  unique (job, item_key, worker, key)
);
create index if not exists cron_trace_item on cron_trace (job, item_key, id);
create table if not exists cron_waits (
  id uuid primary key default gen_random_uuid(),
  job text not null, item_key text not null, key text not null, kind text not null,
  question jsonb not null, deadline timestamptz,
  answer jsonb, answered_by text, answered_at timestamptz, consumed_at timestamptz,
  created_at timestamptz not null default now(),
  foreign key (job, item_key) references cron_runs (job, item_key) on delete cascade
);
alter table cron_waits drop constraint if exists cron_waits_job_item_key_key_key;
create unique index if not exists cron_waits_open on cron_waits (job, item_key, key) where answered_at is null and consumed_at is null;
create index if not exists cron_waits_item on cron_waits (job, item_key, created_at);
create table if not exists cron_outbox (
  id bigserial primary key,
  job text not null, item_key text not null, message jsonb not null,
  attempts int not null default 0, next_try_at timestamptz not null default now(),
  sent_at timestamptz, error text, created_at timestamptz not null default now()
);
create index if not exists cron_outbox_due on cron_outbox (job, next_try_at) where sent_at is null;
create table if not exists cron_proposals (
  id uuid primary key default gen_random_uuid(),
  job text not null, item_key text, kind text not null, target text not null,
  op text not null, anchor text, old_text text, new_text text,
  payload jsonb not null default '{}', status text not null default 'proposed', review_ref text,
  created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index if not exists cron_proposals_status on cron_proposals (job, kind, status);
create table if not exists cron_gathers (
  job text primary key, mode text not null, code text not null, version int not null default 1,
  updated_at timestamptz not null default now()
);
create table if not exists cron_gather_runs (
  id bigserial primary key,
  job text not null, item_key text not null, version int not null, mode text not null,
  output text, error text, took_ms int not null,
  started_at timestamptz not null, finished_at timestamptz not null default now()
);
create index if not exists cron_gather_runs_version on cron_gather_runs (job, version, id);
"""


class Conn:
    """A Postgres connection that opens again after it dropped: a failover must not end a run that has worked for hours."""

    def __init__(self, url: str):
        self.url = url
        self.pg = self._open()

    def _open(self) -> psycopg.Connection:
        # A dead network must raise within the lease, not block the renewal until another machine has the item.
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row, connect_timeout=10, keepalives=1,
                               keepalives_idle=30, keepalives_interval=10, keepalives_count=3, tcp_user_timeout=30_000)

    def execute(self, query: str, params: tuple | None = None) -> psycopg.Cursor:
        if self.pg.closed:
            self.pg = self._open()
        return self.pg.execute(query, params)

    def transaction(self):
        """All statements in the with block are stored together or not at all."""
        if self.pg.closed:
            self.pg = self._open()
        return self.pg.transaction()

    def close(self) -> None:
        self.pg.close()

    def __enter__(self) -> "Conn":
        return self

    def __exit__(self, *_) -> None:
        self.close()


def connect(url: str) -> Conn:
    return Conn(url)


def init_db(conn: Conn) -> None:
    conn.execute(SCHEMA)


def submit(conn: Conn, job: str, item_key: str, project_dir: str, prompt: str,
           request_id: str) -> Literal["queued", "duplicate", "busy"]:
    """Queue work for an item; the same request_id twice is a no-op, and a running item is never re-queued."""
    with conn.transaction():
        row = conn.execute(
            """insert into cron_runs (job, item_key, project_dir, prompt, request_id) values (%s, %s, %s, %s, %s)
               on conflict (job, item_key) do update set
                 prompt = excluded.prompt, request_id = excluded.request_id, project_dir = excluded.project_dir,
                 state = 'pending', next_mode = 'prompt', attempts = 0, not_before = null, updated_at = now(),
                 doubts = null, checked_by = null
               where cron_runs.request_id is distinct from excluded.request_id and cron_runs.state <> 'running'
               returning item_key""",
            (job, item_key, project_dir, prompt, request_id),
        ).fetchone()
        if row is not None:  # nobody waits for the old question any more: a late answer is told "closed", not lost
            conn.execute("""update cron_waits set consumed_at=now()
                            where job=%s and item_key=%s and answered_at is null and consumed_at is null""", (job, item_key))
            return "queued"
    current = conn.execute("select request_id from cron_runs where job=%s and item_key=%s", (job, item_key)).fetchone()
    return "duplicate" if current and current["request_id"] == request_id else "busy"


def claim(conn: Conn, job: str, worker: str, lease_s: int) -> Run | None:
    """Atomically take one claimable item and open its attempt; a running item whose lease lapsed (its replica died) comes back
    as a resume, and the attempt that died is closed."""
    return conn.execute(
        """with pick as (
             select job, item_key, lease_until from cron_runs
             where job = %s and (state = 'pending' or (state = 'running' and lease_until < now()))
               and (not_before is null or not_before <= now())
             order by updated_at
             for update skip locked limit 1),
           got as (update cron_runs r set
             next_mode = case when r.state = 'running' then 'resume' else r.next_mode end,
             state = 'running', claimed_by = %s, lease_until = now() + make_interval(secs => %s),
             attempts = r.attempts + 1, updated_at = now()
           from pick where r.job = pick.job and r.item_key = pick.item_key returning r.*),
           died as (update cron_attempts a set ended_at = greatest(a.started_at, pick.lease_until), state = 'pending', outcome = 'failed',
             reason = 'machine_lost', summary = 'the machine died, or stalled until its lease ran out'
           from pick where a.job = pick.job and a.item_key = pick.item_key and a.ended_at is null),
           opened as (insert into cron_attempts (job, item_key, worker, request_id, mode)
             select job, item_key, claimed_by, request_id, next_mode from got)
           select * from got""",
        (job, worker, lease_s),
    ).fetchone()


def merged(older: list[Background], newer: list[Background]) -> list[Background]:
    """Both lists, each piece of work once."""
    return list({(b["kind"], b["what"]): b for b in [*older, *newer]}.values())


def set_background(conn: Conn, job: str, item_key: str, worker: str, background: list[Background]) -> None:
    """What the run at work has started and not finished, while the item is still ours."""
    conn.execute("update cron_runs set background=%s where job=%s and item_key=%s and claimed_by=%s",
                 (json.dumps(background), job, item_key, worker))


def extend_lease(conn: Conn, job: str, item_key: str, worker: str, lease_s: int) -> bool:
    """Keep the claim while the process lives; False means another worker took it over."""
    row = conn.execute(
        """update cron_runs set lease_until = now() + make_interval(secs => %s)
           where job=%s and item_key=%s and claimed_by=%s and state='running' returning item_key""",
        (lease_s, job, item_key, worker),
    ).fetchone()
    return row is not None


def finish(conn: Conn, job: str, item_key: str, worker: str, state: RunState, next_mode: NextMode,
           retry_in_s: int | None, result: dict[str, str | None], message: dict | None = None, charge: bool = True,
           doubts: list[str] | None = None) -> None:
    """Record a run's result and what the next claim does with the item; message goes into the outbox in the same commit.
    charge=False gives the attempt back: the run was stopped or never started, it didn't fail."""
    conn.execute(
        """with done as (update cron_runs set state=%s, next_mode=%s, claimed_by=null, lease_until=null,
             not_before = case when %s::int is null then null else now() + make_interval(secs => %s::int) end,
             outcome=%s, reason=%s, summary=%s, body=%s, attempts = attempts - %s, updated_at=now(), doubts=%s, checked_by=null
           where job=%s and item_key=%s and claimed_by=%s returning *),
           closed as (update cron_attempts a set ended_at=now(), state=done.state, outcome=done.outcome, reason=done.reason,
             summary=done.summary, doubts=done.doubts
           from done where a.job=done.job and a.item_key=done.item_key and a.worker=%s and a.ended_at is null)
           insert into cron_outbox (job, item_key, message) select job, item_key, %s::jsonb from done where %s::jsonb is not null""",
        (state, next_mode, retry_in_s, retry_in_s, result.get("outcome"), result.get("reason"),
         result.get("summary"), result.get("body"), 0 if charge else 1, doubts, job, item_key, worker, worker,
         *[json.dumps(message) if message else None] * 2),
    )


def set_files_ref(conn: Conn, job: str, item_key: str, ref: str | None) -> None:
    """Where the item's project_dir is stored between runs."""
    conn.execute("update cron_runs set files_ref=%s where job=%s and item_key=%s", (ref, job, item_key))


def add_notice(conn: Conn, job: str, item_key: str, message: dict) -> None:
    """Queue a message for dispatch; a run's own result goes in through finish."""
    conn.execute("insert into cron_outbox (job, item_key, message) values (%s, %s, %s)", (job, item_key, json.dumps(message)))


def take_notice(conn: Conn, job: str, retry_s: int, max_attempts: int) -> Notice | None:
    """The next unsent message; it comes back after retry_s, doubling each time, unless notice_sent is called."""
    return conn.execute(
        """update cron_outbox set attempts = attempts + 1, next_try_at = now() + make_interval(secs => %s * 2 ^ attempts)
           where id = (select id from cron_outbox where job=%s and sent_at is null and attempts < %s and next_try_at <= now()
                       order by id for update skip locked limit 1)
           returning *""",
        (retry_s, job, max_attempts),
    ).fetchone()


def notice_sent(conn: Conn, notice_id: int, error: str | None = None) -> None:
    """Mark a message sent, or note why it wasn't."""
    conn.execute("update cron_outbox set sent_at = case when %s::text is null then now() end, error=%s where id=%s",
                 (error, error, notice_id))


def open_wait(conn: Conn, job: str, item_key: str, key: str, kind: str, question: dict,
              deadline_s: int | None) -> Wait:
    """Ask a person something; the same key again returns the open wait, or asks anew once that one was answered or expired."""
    return conn.execute(
        """insert into cron_waits (job, item_key, key, kind, question, deadline)
           values (%s, %s, %s, %s, %s, case when %s::int is null then null else now() + make_interval(secs => %s::int) end)
           on conflict (job, item_key, key) where answered_at is null and consumed_at is null do update set question = excluded.question
           returning *""",
        (job, item_key, key, kind, json.dumps(question), deadline_s, deadline_s),
    ).fetchone()


def open_question(conn: Conn, job: str, item_key: str) -> Wait | None:
    """The unanswered question a waiting item is blocked on, if any."""
    return conn.execute(
        """select w.* from cron_waits w join cron_runs r using (job, item_key)
           where r.job=%s and r.item_key=%s and r.state='waiting' and w.answered_at is null and w.consumed_at is null
           order by w.created_at desc limit 1""",
        (job, item_key),
    ).fetchone()


def answer(conn: Conn, wait_id: str, value: dict, by: str) -> Literal["delivered", "duplicate", "closed", "not_found"]:
    """Deliver a person's answer once; it re-queues the item so the next claim resumes with it."""
    with conn.transaction():
        row = conn.execute(
            """update cron_waits set answer=%s, answered_by=%s, answered_at=now()
               where id=%s and answered_at is null and consumed_at is null and (deadline is null or deadline > now())
               returning job, item_key""",
            (json.dumps(value), by, wait_id),
        ).fetchone()
        if row is not None:
            conn.execute(
                """update cron_runs set state='pending', next_mode='answer', attempts=0, not_before=null, updated_at=now()
                   where job=%s and item_key=%s and state='waiting'""",
                (row["job"], row["item_key"]),
            )
            return "delivered"
    current = conn.execute("select answered_at from cron_waits where id=%s", (wait_id,)).fetchone()
    if current is None:
        return "not_found"
    return "duplicate" if current["answered_at"] is not None else "closed"


def open_answers(conn: Conn, job: str, item_key: str) -> list[Wait]:
    """Answered waits not yet handed to the agent."""
    return conn.execute(
        """select * from cron_waits
           where job=%s and item_key=%s and answered_at is not null and consumed_at is null order by answered_at""",
        (job, item_key),
    ).fetchall()


def consume_answers(conn: Conn, wait_ids: list[str]) -> None:
    """Mark answers as handed to the agent (its transcript now holds them)."""
    if wait_ids:
        conn.execute("update cron_waits set consumed_at=now() where id = any(%s::uuid[])", (wait_ids,))


def expire_waits(conn: Conn, job: str) -> list[Wait]:
    """Waits past their deadline without an answer: closed, their items marked failed, and a message about it queued."""
    with conn.transaction():
        expired = conn.execute(
            """update cron_waits set consumed_at=now()
               where job=%s and answered_at is null and consumed_at is null and deadline < now()
               returning *""",
            (job,),
        ).fetchall()
        for w in expired:
            failed = conn.execute(
                """update cron_runs set state='failed', reason='no_answer', updated_at=now()
                   where job=%s and item_key=%s and state='waiting' returning item_key""",
                (w["job"], w["item_key"]),
            ).fetchone()
            if failed:
                add_notice(conn, w["job"], w["item_key"], {
                    "state": "failed", "outcome": "failed", "reason": "no_answer", "body": "", "wait_id": None,
                    "summary": f"no answer in time to: {w['question'].get('text', '')}"})
    return expired


def propose(conn: Conn, job: str, item_key: str | None, kind: str, target: str, op: str,
            new_text: str | None, old_text: str | None = None, anchor: str | None = None,
            payload: dict | None = None) -> Proposal:
    """Queue a change for a person to review."""
    return conn.execute(
        """insert into cron_proposals (job, item_key, kind, target, op, anchor, old_text, new_text, payload)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning *""",
        (job, item_key, kind, target, op, anchor, old_text, new_text, json.dumps(payload or {})),
    ).fetchone()


def proposals(conn: Conn, job: str, kind: str, status: str) -> list[Proposal]:
    """A job's memory or skill changes in one status, oldest first."""
    return conn.execute(
        "select * from cron_proposals where job=%s and kind=%s and status=%s order by created_at",
        (job, kind, status),
    ).fetchall()


def take_proposal(conn: Conn, proposal_id: str) -> bool:
    """approved -> applied, for exactly one worker."""
    return conn.execute("update cron_proposals set status='applied', updated_at=now() where id=%s and status='approved' returning id",
                        (proposal_id,)).fetchone() is not None


def set_proposal_status(conn: Conn, proposal_id: str, status: str, review_ref: str | None = None,
                        only_from: str | None = None) -> bool:
    """Move a proposal on; from approved, the next launch picks it up. False when there is no such proposal, or it is no
    longer in only_from: another worker moved it on since you read it."""
    return conn.execute(
        """update cron_proposals set status=%s, review_ref=coalesce(%s, review_ref), updated_at=now()
           where id=%s and status = coalesce(%s, status) returning id""",
        (status, review_ref, proposal_id, only_from),
    ).fetchone() is not None


def set_gather(conn: Conn, job: str, code: str) -> Gather:
    """Put a job's gather code in shadow; the same code again keeps its version, and so its recorded runs."""
    return conn.execute(
        """insert into cron_gathers (job, mode, code) values (%s, 'shadow', %s)
           on conflict (job) do update set mode = 'shadow', code = excluded.code, updated_at = now(),
             version = cron_gathers.version + case when cron_gathers.code = excluded.code then 0 else 1 end
           returning *""",
        (job, code),
    ).fetchone()


def set_gather_mode(conn: Conn, job: str, mode: GatherMode) -> bool:
    """How the next runs use a job's gather; its code and recorded runs stay. False when the job has none."""
    return conn.execute("update cron_gathers set mode=%s, updated_at=now() where job=%s returning job",
                        (mode, job)).fetchone() is not None


def gather_of(conn: Conn, job: str) -> Gather | None:
    """The job's gather, whatever its mode; None also on a database init_db has not upgraded yet."""
    try:
        return conn.execute("select * from cron_gathers where job=%s", (job,)).fetchone()
    except psycopg.errors.UndefinedTable:
        return None


def record_gather(conn: Conn, job: str, item_key: str, version: int, mode: GatherMode, output: str | None,
                  error: str | None, took_ms: int, run_s: float) -> None:
    """Keep one gather result; run_s is how long the whole run took, so started_at is on Postgres's clock like the transcript."""
    conn.execute(
        """insert into cron_gather_runs (job, item_key, version, mode, output, error, took_ms, started_at)
           values (%s, %s, %s, %s, %s, %s, %s, now() - make_interval(secs => %s))""",
        (job, item_key, version, mode, output, error, took_ms, run_s),
    )


def gather_runs(conn: Conn, job: str, version: int, mode: GatherMode, limit: int) -> list[GatherRun]:
    """The newest results of one version in one mode."""
    return conn.execute("select * from cron_gather_runs where job=%s and version=%s and mode=%s order by id desc limit %s",
                        (job, version, mode, limit)).fetchall()


def done_runs(conn: Conn, job: str, limit: int) -> list[Run]:
    """The newest finished items: what report reads."""
    return conn.execute("select * from cron_runs where job=%s and state='done' order by updated_at desc limit %s",
                        (job, limit)).fetchall()


def transcript(conn: Conn, project_dir: str, start: datetime | None = None,
               end: datetime | None = None) -> list[dict]:
    """An item's messages as micro-cc replicated them (MICRO_CC_POSTGRES_URL); start / end keep one run's rows."""
    rows = conn.execute(
        """select message from micro_cc_messages
           where project_hash=%s and created_at >= coalesce(%s::timestamptz, '-infinity')
             and created_at <= coalesce(%s::timestamptz, 'infinity') order by row_index""",
        (project_hash(project_dir), start, end),
    ).fetchall()
    return [r["message"] for r in rows]


def record_effect(conn: Conn, job: str, item_key: str, worker: str, effect: Effect, age_s: float, took_s: float | None) -> None:
    """Write down a proxied call: once before it is forwarded, again with its answer. It began age_s ago and took took_s, so its
    times are on Postgres's clock."""
    conn.execute(
        """insert into cron_effects (id, job, item_key, worker, route, method, path, writes, body_hash, status, error, started_at, ended_at)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() - make_interval(secs => %s),
                   now() - make_interval(secs => %s) + make_interval(secs => %s))
           on conflict (id) do update set body_hash = excluded.body_hash, status = excluded.status, error = excluded.error,
             ended_at = cron_effects.started_at + make_interval(secs => %s)""",
        (effect["id"], job, item_key, worker, effect["route"], effect["method"], effect["path"], effect["writes"],
         effect["body_hash"], effect["status"], effect["error"], age_s, age_s, took_s, took_s),
    )


def request_effects(conn: Conn, job: str, item_key: str) -> list[Effect]:
    """The calls made for the item's current request, over all its attempts, in order."""
    return conn.execute(
        """select e.* from cron_effects e where e.job=%s and e.item_key=%s and e.worker in (
             select a.worker from cron_attempts a join cron_runs r using (job, item_key)
             where a.job=%s and a.item_key=%s and a.request_id is not distinct from r.request_id)
           order by e.seq""",
        (job, item_key, job, item_key),
    ).fetchall()


# What watch.py reads.

Only = Literal["all", "writes", "problems"]


class Endpoint(TypedDict):
    """The calls of one kind: path segments with a digit in them, ids mostly, read as *."""
    route: str
    method: str
    shape: str
    writes: bool
    calls: int
    ok: int
    refused: int      # status 400 and up, the allow list included
    unanswered: int


# No answer and nothing still waiting for one: the proxy gave up, or the run that asked is over.
_UNANSWERED = """e.status is null and (e.ended_at is not null or not exists (select 1 from cron_attempts a
    where a.job=e.job and a.item_key=e.item_key and a.worker=e.worker and a.ended_at is null))"""


def _where(job: str | None, item_key: str | None, since_s: int, only: Only, text: str) -> tuple[str, list]:
    """The calls asked for: one item's whole history, else those of the last since_s."""
    wanted, values = ["true"], []
    if job:
        wanted.append("e.job=%s")
        values.append(job)
    if item_key:
        wanted.append("e.item_key=%s")
        values.append(item_key)
    else:
        wanted.append("e.started_at > now() - make_interval(secs => %s)")
        values.append(since_s)
    if only == "writes":
        wanted.append("e.writes")
    if only == "problems":
        wanted.append(f"(e.status >= 400 or ({_UNANSWERED}))")
    if text:
        wanted.append("strpos(lower(e.method || ' /' || e.route || e.path || ' ' || e.item_key), lower(%s)) > 0")
        values.append(text)
    return " and ".join(wanted), values


def calls(conn: Conn, job: str | None, item_key: str | None, since_s: int, only: Only, text: str, limit: int,
          before: int | None = None) -> list[Effect]:
    """The calls the proxy saw, newest first; before: those older than the call with that seq."""
    where, values = _where(job, item_key, since_s, only, text)
    past, older = (" and e.seq < %s", (before,)) if before else ("", ())
    return conn.execute(f"select e.* from cron_effects e where {where}{past} order by e.seq desc limit %s",
                        (*values, *older, limit)).fetchall()


class Totals(TypedDict):
    all: int
    writes: int
    refused: int
    unanswered: int
    problems: int


def call_totals(conn: Conn, job: str | None, item_key: str | None, since_s: int, text: str) -> Totals:
    where, values = _where(job, item_key, since_s, "all", text)
    return conn.execute(
        f"""select count(*) as all, count(*) filter (where writes) as writes, count(*) filter (where status >= 400) as refused,
                   count(*) filter (where {_UNANSWERED}) as unanswered,
                   count(*) filter (where status >= 400 or ({_UNANSWERED})) as problems
            from cron_effects e where {where}""", values).fetchone()


def endpoints(conn: Conn, job: str | None, item_key: str | None, since_s: int, text: str) -> list[Endpoint]:
    """The same calls counted by kind, the ones that went wrong first."""
    where, values = _where(job, item_key, since_s, "all", text)
    return conn.execute(
        f"""select route, method, regexp_replace(path, '/(?!v[0-9]+(/|$))[^/]*[0-9][^/]*', '/*', 'g') as shape, writes,
                   count(*) as calls, count(*) filter (where status < 400) as ok, count(*) filter (where status >= 400) as refused,
                   count(*) filter (where {_UNANSWERED}) as unanswered
            from cron_effects e where {where} group by 1, 2, 3, 4
            order by count(*) filter (where status >= 400 or ({_UNANSWERED})) desc, writes desc, count(*) desc limit 50""",
        values,
    ).fetchall()


def attempt_ids(conn: Conn, job: str, item_key: str) -> list[tuple[int, str]]:
    """(id, worker) of every run of the item, oldest first: a run's number is its place here."""
    return [(a["id"], a["worker"]) for a in conn.execute("select id, worker from cron_attempts where job=%s and item_key=%s order by id", (job, item_key))]

class Tally(TypedDict):
    state: RunState
    items: int


class Pulse(TypedDict):
    last_start: datetime | None   # of any attempt
    due_since: datetime | None    # the oldest item that could run now and doesn't: with an old last_start, nothing picks up work


def tallies(conn: Conn, job: str | None, since_s: int) -> list[Tally]:
    """Items by state among those that changed in the last since_s."""
    return conn.execute(
        """select state, count(*) as items from cron_runs
           where updated_at > now() - make_interval(secs => %s) and (%s::text is null or job=%s) group by state""",
        (since_s, job, job),
    ).fetchall()


def pulse(conn: Conn, job: str | None) -> Pulse:
    return conn.execute(
        """select (select max(started_at) from cron_attempts where %s::text is null or job=%s) as last_start,
                  (select min(greatest(updated_at, not_before)) from cron_runs
                   where (%s::text is null or job=%s) and state='pending' and (not_before is null or not_before <= now())) as due_since""",
        (job, job, job, job),
    ).fetchone()


Section = Literal["open", "running", "rest", "found"]  # needs a person; running; changed lately; a search's finds


class Start(TypedDict):
    """Where a page of the list begins: after this row of a section. By key, not by offset: rows that arrive don't shift it."""
    section: Section
    after: tuple[datetime, str, str] | None  # (updated_at, job, item_key) of the last row before it
    seen: dict[str, int]                     # section -> its rows on the pages before


class Page(TypedDict):
    rows: list[tuple[Section, Run]]
    totals: dict[str, int]     # section -> rows it has in all
    seen: dict[str, int]       # of those, on the pages before this one
    next: Start | None


_NEEDS = "(checked_by is null and (state in ('waiting', 'failed') or coalesce(doubts, '{}') <> '{}'))"


def item_page(conn: Conn, job: str | None, since_s: int, text: str, start: Start | None, limit: int) -> Page:
    """One page of the list. First what a person should look at, however old, longest waiting first; then what runs; then what
    else changed in the last since_s, newest first. With text: items of any age whose key or summary contains it."""
    lately = "updated_at > now() - make_interval(secs => %s)"
    matches = "(strpos(lower(item_key), lower(%s)) > 0 or strpos(lower(coalesce(summary, '')), lower(%s)) > 0)"
    sections: dict[Section, tuple[str, tuple, bool]] = {"found": (matches, (text, text), False)} if text else {
        "open": ("checked_by is null and (state in ('waiting', 'failed') or doubts <> '{}')", (), True),
        "running": (f"state = 'running' and not {_NEEDS} and {lately}", (since_s,), False),
        "rest": (f"state <> 'running' and not {_NEEDS} and {lately}", (since_s,), False),
    }
    mine, job_value = ("job = %s and ", (job,)) if job else ("", ())
    totals = {name: conn.execute(f"select count(*) as n from cron_runs where {mine}{where}", (*job_value, *values)).fetchone()["n"]
              for name, (where, values, _) in sections.items()}
    names = list(sections)
    first = names.index(start["section"]) if start and start["section"] in names else 0
    rows: list[tuple[Section, Run]] = []
    after = start["after"] if start else None
    following: Start | None = None
    seen = dict(start["seen"]) if start else {}
    for name in names[first:]:
        where, values, oldest_first = sections[name]
        room = limit - len(rows)
        past = f" and (updated_at, job, item_key) {'>' if oldest_first else '<'} (%s, %s, %s)" if after else ""
        order = "updated_at, job, item_key" if oldest_first else "updated_at desc, job desc, item_key desc"
        got = conn.execute(f"select * from cron_runs where {mine}{where}{past} order by {order} limit %s",
                           (*job_value, *values, *(after or ()), room + 1)).fetchall()
        rows += [(name, r) for r in got[:room]]
        if len(got) > room:
            done = dict(seen)
            for section, _ in rows:
                done[section] = done.get(section, 0) + 1
            last = got[room - 1] if room else None
            following = Start(section=name, after=(last["updated_at"], last["job"], last["item_key"]) if last else None, seen=done)
            break
        after = None
    return Page(rows=rows, totals=totals, seen=seen, next=following)


def item(conn: Conn, job: str, item_key: str) -> Run | None:
    return conn.execute("select * from cron_runs where job=%s and item_key=%s", (job, item_key)).fetchone()


def history(conn: Conn, job: str, item_key: str, limit: int, upto: int | None = None) -> tuple[list[Attempt], list[Effect], list[Wait]]:
    """An item's newest attempts (upto: those up to that attempt id), the calls made and questions asked while they ran, each
    oldest first."""
    attempts = conn.execute("""select * from cron_attempts where job=%s and item_key=%s and id <= coalesce(%s, 9223372036854775807)
                               order by id desc limit %s""", (job, item_key, upto, limit)).fetchall()[::-1]
    start = attempts[0]["started_at"] if attempts else None
    later = conn.execute("select started_at from cron_attempts where job=%s and item_key=%s and id > %s order by id limit 1",
                         (job, item_key, upto)).fetchone() if upto else None
    end = later["started_at"] if later else None
    effects = conn.execute(
        """select * from cron_effects where job=%s and item_key=%s and started_at >= coalesce(%s::timestamptz, '-infinity')
             and started_at < coalesce(%s::timestamptz, 'infinity') order by seq desc limit 5000""", (job, item_key, start, end)).fetchall()[::-1]
    waits = conn.execute(
        """select * from cron_waits where job=%s and item_key=%s and created_at >= coalesce(%s::timestamptz, '-infinity')
             and created_at < coalesce(%s::timestamptz, 'infinity') order by created_at""", (job, item_key, start, end)).fetchall()
    return attempts, effects, waits


def record_step(conn: Conn, job: str, item_key: str, worker: str, step: dict, now: float) -> None:
    """Store a step, or what it has become. now is the caller's clock at this moment: times are stored on Postgres's."""
    text, output = (step[k].replace("\0", "").encode("utf-8", "replace").decode() for k in ("text", "output"))
    conn.execute(
        """insert into cron_trace (job, item_key, worker, key, agent, parent, kind, name, text, output, error, started_at, ended_at)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() - make_interval(secs => %s), now() - make_interval(secs => %s))
           on conflict (job, item_key, worker, key) do update set name = excluded.name, text = excluded.text, output = excluded.output,
             error = excluded.error, ended_at = excluded.ended_at, updated_at = clock_timestamp(),
             started_at = case when excluded.kind = 'next' then excluded.started_at else cron_trace.started_at end""",
        (job, item_key, worker, step["key"], step["agent"], step["parent"], step["kind"], step["name"], text, output, step["error"],
         max(0.0, now - step["began"]), None if step["ended"] is None else max(0.0, now - step["ended"])),
    )


def steps(conn: Conn, job: str, item_key: str, since: datetime | None, limit: int) -> list[Step]:
    """An item's newest steps, over all its runs, that changed after since; oldest first."""
    return conn.execute(
        """select * from cron_trace where job=%s and item_key=%s and updated_at > coalesce(%s::timestamptz, '-infinity')
           order by id desc limit %s""", (job, item_key, since, limit)).fetchall()[::-1]


def run_steps(conn: Conn, job: str, item_key: str, worker: str, before: int | None, limit: int) -> list[Step]:
    """One run's newest steps (before: older than that step id), oldest first: for runs past the item's newest steps."""
    return conn.execute(
        """select * from cron_trace where job=%s and item_key=%s and worker=%s and id < coalesce(%s, 9223372036854775807)
           order by id desc limit %s""", (job, item_key, worker, before, limit)).fetchall()[::-1]


def doing_now(conn: Conn, job: str | None) -> list[Step]:
    """The newest step of every running item."""
    return conn.execute(
        """select t.* from cron_runs r cross join lateral (
             select * from cron_trace t where t.job=r.job and t.item_key=r.item_key and t.worker=r.claimed_by order by t.updated_at desc limit 1) t
           where r.state='running' and (%s::text is null or r.job=%s)""", (job, job)).fetchall()


def whole_result(conn: Conn, project_dir: str, call_id: str) -> str | None:
    """A call's result from the transcript, up to a million characters; None when it isn't there (a subagent's, or still running)."""
    row = conn.execute(
        """select left(coalesce(b.block->>'content', ''), 1000000) as text from micro_cc_messages m
             cross join lateral json_array_elements(case when json_typeof(m.message->'content') = 'array' then m.message->'content' else '[]'::json end) b(block)
           where m.project_hash=%s and b.block->>'type'='tool_result' and b.block->>'tool_use_id'=%s order by m.row_index desc limit 1""",
        (project_hash(project_dir), call_id)).fetchone()
    return row["text"] if row else None


def check_item(conn: Conn, job: str, item_key: str, by: str) -> bool:
    """A person has looked at a failed or doubted result: it leaves the open items until there is a new result."""
    return conn.execute(
        """update cron_runs set checked_by=%s where job=%s and item_key=%s and checked_by is null
             and (state='failed' or (state='done' and doubts <> '{}')) returning item_key""",
        (by, job, item_key)).fetchone() is not None
