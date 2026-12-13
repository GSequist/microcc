"""microcc-cron tables (cron_runs, cron_waits, cron_proposals) and every SQL statement on them; micro-cc's own tables are untouched."""

import json
from datetime import datetime
from typing import Literal, TypedDict

import psycopg
from psycopg.rows import dict_row

RunState = Literal["pending", "running", "waiting", "done", "failed"]
NextMode = Literal["prompt", "resume", "answer"]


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
    created_at: datetime
    updated_at: datetime


class Wait(TypedDict):
    id: str
    job: str
    item_key: str
    key: str
    kind: str                  # question | approval | anything a job defines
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
    op: str                    # replace | insert_after | append | delete
    anchor: str | None         # insert_after: the line it goes after
    old_text: str | None
    new_text: str | None
    payload: dict              # kind-specific extras
    status: str                # proposed | in_review | approved | rejected | applied
    review_ref: str | None     # where it was put up for review (a doc link)
    created_at: datetime
    updated_at: datetime


SCHEMA = """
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
create index if not exists cron_runs_claimable on cron_runs (job, state, not_before);
create table if not exists cron_waits (
  id uuid primary key default gen_random_uuid(),
  job text not null, item_key text not null, key text not null, kind text not null,
  question jsonb not null, deadline timestamptz,
  answer jsonb, answered_by text, answered_at timestamptz, consumed_at timestamptz,
  created_at timestamptz not null default now(),
  unique (job, item_key, key),
  foreign key (job, item_key) references cron_runs (job, item_key) on delete cascade
);
create table if not exists cron_proposals (
  id uuid primary key default gen_random_uuid(),
  job text not null, item_key text, kind text not null, target text not null,
  op text not null, anchor text, old_text text, new_text text,
  payload jsonb not null default '{}', status text not null default 'proposed', review_ref text,
  created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create index if not exists cron_proposals_status on cron_proposals (job, kind, status);
"""


def connect(url: str) -> psycopg.Connection:
    return psycopg.connect(url, autocommit=True, row_factory=dict_row)


def init_db(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA)


def submit(conn: psycopg.Connection, job: str, item_key: str, project_dir: str, prompt: str,
           request_id: str) -> Literal["queued", "duplicate", "busy"]:
    """Queue work for an item; the same request_id twice is a no-op, and a running item is never re-queued."""
    row = conn.execute(
        """insert into cron_runs (job, item_key, project_dir, prompt, request_id) values (%s, %s, %s, %s, %s)
           on conflict (job, item_key) do update set
             prompt = excluded.prompt, request_id = excluded.request_id, project_dir = excluded.project_dir,
             state = 'pending', next_mode = 'prompt', attempts = 0, not_before = null, updated_at = now()
           where cron_runs.request_id is distinct from excluded.request_id and cron_runs.state <> 'running'
           returning item_key""",
        (job, item_key, project_dir, prompt, request_id),
    ).fetchone()
    if row is not None:
        return "queued"
    current = conn.execute("select request_id from cron_runs where job=%s and item_key=%s", (job, item_key)).fetchone()
    return "duplicate" if current and current["request_id"] == request_id else "busy"


def claim(conn: psycopg.Connection, job: str, worker: str, lease_s: int) -> Run | None:
    """Atomically take one claimable item; a running item whose lease lapsed (its replica died) comes back as a resume."""
    return conn.execute(
        """update cron_runs set
             next_mode = case when state = 'running' then 'resume' else next_mode end,
             state = 'running', claimed_by = %s, lease_until = now() + make_interval(secs => %s),
             attempts = attempts + 1, updated_at = now()
           where (job, item_key) = (
             select job, item_key from cron_runs
             where job = %s and (state = 'pending' or (state = 'running' and lease_until < now()))
               and (not_before is null or not_before <= now())
             order by updated_at
             for update skip locked limit 1)
           returning *""",
        (worker, lease_s, job),
    ).fetchone()


def extend_lease(conn: psycopg.Connection, job: str, item_key: str, worker: str, lease_s: int) -> bool:
    """Keep the claim while the process lives; False means another worker took it over."""
    row = conn.execute(
        """update cron_runs set lease_until = now() + make_interval(secs => %s)
           where job=%s and item_key=%s and claimed_by=%s and state='running' returning item_key""",
        (lease_s, job, item_key, worker),
    ).fetchone()
    return row is not None


def finish(conn: psycopg.Connection, job: str, item_key: str, worker: str, state: RunState, next_mode: NextMode,
           retry_in_s: int | None, result: dict[str, str | None]) -> None:
    """Record a run's result and what the next claim does with the item."""
    conn.execute(
        """update cron_runs set state=%s, next_mode=%s, claimed_by=null, lease_until=null,
             not_before = case when %s::int is null then null else now() + make_interval(secs => %s::int) end,
             outcome=%s, reason=%s, summary=%s, body=%s, updated_at=now()
           where job=%s and item_key=%s and claimed_by=%s""",
        (state, next_mode, retry_in_s, retry_in_s, result.get("outcome"), result.get("reason"),
         result.get("summary"), result.get("body"), job, item_key, worker),
    )


def open_wait(conn: psycopg.Connection, job: str, item_key: str, key: str, kind: str, question: dict,
              deadline_s: int | None) -> Wait:
    """Ask a person something; the same key again returns the open wait instead of asking twice."""
    return conn.execute(
        """insert into cron_waits (job, item_key, key, kind, question, deadline)
           values (%s, %s, %s, %s, %s, case when %s::int is null then null else now() + make_interval(secs => %s::int) end)
           on conflict (job, item_key, key) do update set key = excluded.key
           returning *""",
        (job, item_key, key, kind, json.dumps(question), deadline_s, deadline_s),
    ).fetchone()


def open_question(conn: psycopg.Connection, job: str, item_key: str) -> Wait | None:
    """The unanswered question a waiting item is blocked on, if any."""
    return conn.execute(
        """select w.* from cron_waits w join cron_runs r using (job, item_key)
           where r.job=%s and r.item_key=%s and r.state='waiting' and w.answered_at is null and w.consumed_at is null
           order by w.created_at desc limit 1""",
        (job, item_key),
    ).fetchone()


def answer(conn: psycopg.Connection, wait_id: str, value: dict, by: str) -> Literal["delivered", "duplicate", "closed", "not_found"]:
    """Deliver a person's answer once; it re-queues the item so the next claim resumes with it."""
    with conn.transaction():
        row = conn.execute(
            """update cron_waits set answer=%s, answered_by=%s, answered_at=now()
               where id=%s and answered_at is null and (deadline is null or deadline > now())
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


def open_answers(conn: psycopg.Connection, job: str, item_key: str) -> list[Wait]:
    """Answered waits not yet handed to the agent."""
    return conn.execute(
        """select * from cron_waits
           where job=%s and item_key=%s and answered_at is not null and consumed_at is null order by answered_at""",
        (job, item_key),
    ).fetchall()


def consume_answers(conn: psycopg.Connection, wait_ids: list[str]) -> None:
    """Mark answers as handed to the agent (its transcript now holds them)."""
    if wait_ids:
        conn.execute("update cron_waits set consumed_at=now() where id = any(%s::uuid[])", (wait_ids,))


def expire_waits(conn: psycopg.Connection, job: str) -> list[Wait]:
    """Waits past their deadline without an answer: closed, and their items marked failed."""
    with conn.transaction():
        expired = conn.execute(
            """update cron_waits set consumed_at=now()
               where job=%s and answered_at is null and consumed_at is null and deadline < now()
               returning *""",
            (job,),
        ).fetchall()
        for w in expired:
            conn.execute(
                """update cron_runs set state='failed', reason='no_answer', updated_at=now()
                   where job=%s and item_key=%s and state='waiting'""",
                (w["job"], w["item_key"]),
            )
    return expired


def propose(conn: psycopg.Connection, job: str, item_key: str | None, kind: str, target: str, op: str,
            new_text: str | None, old_text: str | None = None, anchor: str | None = None,
            payload: dict | None = None) -> Proposal:
    return conn.execute(
        """insert into cron_proposals (job, item_key, kind, target, op, anchor, old_text, new_text, payload)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning *""",
        (job, item_key, kind, target, op, anchor, old_text, new_text, json.dumps(payload or {})),
    ).fetchone()


def proposals(conn: psycopg.Connection, job: str, kind: str, status: str) -> list[Proposal]:
    return conn.execute(
        "select * from cron_proposals where job=%s and kind=%s and status=%s order by created_at",
        (job, kind, status),
    ).fetchall()


def set_proposal_status(conn: psycopg.Connection, proposal_id: str, status: str, review_ref: str | None = None) -> None:
    conn.execute(
        "update cron_proposals set status=%s, review_ref=coalesce(%s, review_ref), updated_at=now() where id=%s",
        (status, review_ref, proposal_id),
    )
