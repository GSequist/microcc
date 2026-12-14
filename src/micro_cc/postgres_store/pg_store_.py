import json
import os

from micro_cc.postgres_store import schema_
from micro_cc.utils.helpers import project_hash
from micro_cc.utils.msg_normalize_ import storable

# The Postgres copy of a project's messages.jsonl: row N of the file is the row with row_index N. msg_store_ keeps
# the local file and sends this copy each change; it only ever appends past its own end (compare-and-append, the
# UNIQUE (project_hash, row_index) key refuses a writer whose view is stale), cuts, or replaces in one transaction.

def _connect():
    try:
        import psycopg
    except ImportError as e:
        raise RuntimeError(
            "Postgres backend selected but psycopg isn't installed — "
            "run `pip install micro-cc[postgres]`"
        ) from e
    conn = psycopg.connect(os.environ["MICRO_CC_POSTGRES_URL"], autocommit=True)
    schema_.ensure_all(conn)
    return conn


class ReplicaConflict(RuntimeError):
    """The Postgres copy is not where this writer left it: another writer changed it."""


def take_lease(project_dir: str):
    """A connection holding the project's writer lock, for as long as it stays open (Postgres drops the lock when the
    connection or the process dies); None when another connection holds it."""
    conn = _connect()
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)::bigint)", (f"micro_cc_writer:{project_hash(project_dir)}",))
        if cur.fetchone()[0]:
            return conn
    conn.close()
    return None


def _touch_session(cur, phash: str, project_dir: str) -> None:
    normalized = os.path.abspath(os.path.expanduser(project_dir))
    cur.execute(
        """
        INSERT INTO micro_cc_sessions (project_hash, project_dir, updated_at)
        VALUES (%s, %s, now())
        ON CONFLICT (project_hash) DO UPDATE
            SET project_dir = EXCLUDED.project_dir, updated_at = now()
        """,
        (phash, normalized),
    )


def replica_state(conn, project_dir: str) -> tuple[int, dict | None]:
    """(rows in the copy, its last row): how far it reaches, and what it ends with."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT row_index, message FROM micro_cc_messages WHERE project_hash = %s ORDER BY row_index DESC LIMIT 1",
            (project_hash(project_dir),),
        )
        row = cur.fetchone()
    return (row[0] + 1, row[1]) if row else (0, None)


def row_at(conn, project_dir: str, index: int) -> dict | None:
    """The copy's row `index`, as stored; None past its end."""
    with conn.cursor() as cur:
        cur.execute("SELECT message FROM micro_cc_messages WHERE project_hash = %s AND row_index = %s",
                    (project_hash(project_dir), index))
        row = cur.fetchone()
    return row[0] if row else None


def read_rows(conn, project_dir: str, start: int = 0):
    """The copy's rows from row `start` on, as stored (unrepaired), streamed through a server-side cursor 2,000 at a
    time: a months-long history never sits in memory whole."""
    with conn.transaction(), conn.cursor(name="micro_cc_read_rows") as cur:
        cur.itersize = 2000
        cur.execute(
            "SELECT message FROM micro_cc_messages WHERE project_hash = %s AND row_index >= %s ORDER BY row_index",
            (project_hash(project_dir), start),
        )
        for row in cur:
            yield row[0]


def append_rows(conn, project_dir: str, start: int, rows: list) -> None:
    """Insert rows as rows start, start+1, ... in one transaction; ReplicaConflict unless the copy ends at `start`."""
    import psycopg
    phash = project_hash(project_dir)
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(row_index) + 1, 0) FROM micro_cc_messages WHERE project_hash = %s", (phash,))
            have = cur.fetchone()[0]
            if have != start:
                raise ReplicaConflict(f"Postgres copy of {project_dir} has {have} rows, this writer expected {start}")
            _touch_session(cur, phash, project_dir)  # parent row before its messages (FK)
            cur.executemany(
                "INSERT INTO micro_cc_messages (project_hash, row_index, message) VALUES (%s, %s, %s)",
                ((phash, start + i, json.dumps(storable(m))) for i, m in enumerate(rows)),
            )
    except psycopg.errors.UniqueViolation as e:  # another writer inserted the same row numbers between check and insert
        raise ReplicaConflict(f"Postgres copy of {project_dir} changed under this writer") from e


def replace_rows(conn, project_dir: str, rows: list) -> None:
    """Make the copy exactly rows (any iterable, consumed as it is sent), in one transaction: a failure leaves it
    as it was."""
    phash = project_hash(project_dir)
    with conn.transaction(), conn.cursor() as cur:
        _touch_session(cur, phash, project_dir)
        cur.execute("DELETE FROM micro_cc_messages WHERE project_hash = %s", (phash,))
        cur.executemany(
            "INSERT INTO micro_cc_messages (project_hash, row_index, message) VALUES (%s, %s, %s)",
            ((phash, i, json.dumps(storable(m))) for i, m in enumerate(rows)),
        )


def cut_rows(conn, project_dir: str, cut_idx: int) -> None:
    """Keep rows [0, cut_idx)."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM micro_cc_messages WHERE project_hash = %s AND row_index >= %s",
                    (project_hash(project_dir), cut_idx))


def load_checkpoint(project_dir: str) -> dict | None:
    """The copy's current checkpoint (micro_cc_sessions.summary); None if absent or old-format (no as_of_index)."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT summary FROM micro_cc_sessions WHERE project_hash = %s", (project_hash(project_dir),))
        row = cur.fetchone()
    return row[0] if row and row[0] and "as_of_index" in row[0] else None


def store_checkpoint(project_dir: str, record: dict) -> None:
    """Append a fold to the log and make it current, in one transaction (the local summary.json record)."""
    phash = project_hash(project_dir)
    with _connect() as conn, conn.transaction(), conn.cursor() as cur:
        _touch_session(cur, phash, project_dir)
        cur.execute("INSERT INTO micro_cc_checkpoints (project_hash, as_of_index, checkpoint) VALUES (%s, %s, %s)",
                    (phash, record["as_of_index"], json.dumps(record)))
        cur.execute("UPDATE micro_cc_sessions SET summary = %s, updated_at = now() WHERE project_hash = %s",
                    (json.dumps(record), phash))


def load_checkpoint_log(project_dir: str) -> list:
    """Every fold of the project, oldest first."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT checkpoint FROM micro_cc_checkpoints WHERE project_hash = %s ORDER BY id", (project_hash(project_dir),)
        )
        return [row[0] for row in cur.fetchall()]


def set_checkpoints(project_dir: str, log: list, current: dict | None) -> None:
    """Make the copy's fold log exactly `log` and its checkpoint `current` (None: no checkpoint), in one transaction:
    what rewind, erase and a claim that finds the local log ahead all end in."""
    phash = project_hash(project_dir)
    with _connect() as conn, conn.transaction(), conn.cursor() as cur:
        _touch_session(cur, phash, project_dir)
        cur.execute("DELETE FROM micro_cc_checkpoints WHERE project_hash = %s", (phash,))
        cur.executemany("INSERT INTO micro_cc_checkpoints (project_hash, as_of_index, checkpoint) VALUES (%s, %s, %s)",
                        [(phash, c["as_of_index"], json.dumps(c)) for c in log])
        cur.execute("UPDATE micro_cc_sessions SET summary = %s, updated_at = now() WHERE project_hash = %s",
                    (json.dumps(current) if current else None, phash))


def set_inflight(conn, project_dir: str, calls: dict | None) -> None:
    """The running tool batch {id: {started, result?}}, or None once its results row is stored."""
    with conn.cursor() as cur:
        cur.execute("UPDATE micro_cc_sessions SET inflight = %s WHERE project_hash = %s",
                    (json.dumps(calls) if calls else None, project_hash(project_dir)))


def load_inflight(conn, project_dir: str) -> dict:
    """The batch a crash left on another machine; {} when none (and for sessions stored before the column)."""
    with conn.cursor() as cur:
        cur.execute("SELECT inflight FROM micro_cc_sessions WHERE project_hash = %s", (project_hash(project_dir),))
        row = cur.fetchone()
    return row[0] if row and row[0] else {}


def load_token_stats(project_dir: str) -> dict | None:
    """Token stats dict or None; the Postgres twin of tokenization_simple's tokens.json."""
    phash = project_hash(project_dir)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tokens FROM micro_cc_sessions WHERE project_hash = %s",
            (phash,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] else None


def save_token_stats(project_dir: str, token_stats: dict) -> None:
    """Upsert the whole token_stats dict, as tokenization_simple writes it to tokens.json."""
    phash = project_hash(project_dir)
    normalized = os.path.abspath(os.path.expanduser(project_dir))
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO micro_cc_sessions (project_hash, project_dir, tokens, updated_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (project_hash) DO UPDATE
                SET tokens = EXCLUDED.tokens, updated_at = now()
            """,
            (phash, normalized, json.dumps(token_stats)),
        )


# ---------------------------------------------------------------------------
# Long-term memory (memory_store_'s Postgres backend — see _ensure_memory_table)
# ---------------------------------------------------------------------------

def list_memories(project_hash: str = "") -> list:
    """Manifest [{key, description, updated_at}], newest first; project_hash '' is the global scope."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT key, description, updated_at FROM micro_cc_memory WHERE project_hash = %s ORDER BY updated_at DESC",
            (project_hash,),
        )
        rows = cur.fetchall()
    return [
        {"key": r[0], "description": r[1], "updated_at": r[2].isoformat() if r[2] else ""}
        for r in rows
    ]


def get_memory(key: str, project_hash: str = "") -> dict | None:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT description, content FROM micro_cc_memory WHERE key = %s AND project_hash = %s",
            (key, project_hash),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"key": key, "description": row[0], "content": row[1]}


def count_memories(project_hash: str = "") -> int:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM micro_cc_memory WHERE project_hash = %s", (project_hash,))
        return cur.fetchone()[0]


def add_memory(key: str, description: str, content: str, project_hash: str = "") -> dict:
    """{'status': 'ok'|'exists'}; ON CONFLICT keeps the existence check atomic across processes."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO micro_cc_memory (project_hash, key, description, content, updated_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (project_hash, key) DO NOTHING
            """,
            (project_hash, key, description, content),
        )
        status = "ok" if cur.rowcount else "exists"
    return {"status": status, "key": key}


def edit_memory(
    key: str,
    new_content: str | None = None,
    new_description: str | None = None,
    project_hash: str = "",
) -> dict:
    """{'status': 'ok'|'missing'}; COALESCE merges in one atomic UPDATE."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE micro_cc_memory
            SET description = COALESCE(%s, description),
                content = COALESCE(%s, content),
                updated_at = now()
            WHERE key = %s AND project_hash = %s
            """,
            (new_description, new_content, key, project_hash),
        )
        status = "ok" if cur.rowcount else "missing"
    return {"status": status, "key": key}


def delete_memory(key: str, project_hash: str = "") -> dict:
    """{'status': 'ok'|'missing'}."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM micro_cc_memory WHERE key = %s AND project_hash = %s", (key, project_hash))
        status = "ok" if cur.rowcount else "missing"
    return {"status": status, "key": key}


# ---------------------------------------------------------------------------
# Settings (settings_store_'s Postgres backend — see _ensure_settings_table)
# ---------------------------------------------------------------------------

def load_settings() -> dict | None:
    """None on a missing row, so settings_store_ can tell unwritten from {}."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT data FROM micro_cc_settings WHERE id = 'global'")
        row = cur.fetchone()
    return row[0] if row else None


def load_theme() -> dict | None:
    """Theme row of micro_cc_settings; None if never written. Falls back to the legacy micro_cc_theme table."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT data FROM micro_cc_settings WHERE id = 'theme'")
        row = cur.fetchone()
        if row:
            return row[0]
        cur.execute("SELECT to_regclass('micro_cc_theme') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute("SELECT data FROM micro_cc_theme WHERE id = 'global'")
        row = cur.fetchone()
        if not row:
            return None
        # Idempotent: racing processes write the same row; legacy table left in place.
        cur.execute(
            "INSERT INTO micro_cc_settings (id, data, updated_at) VALUES ('theme', %s, now()) ON CONFLICT (id) DO NOTHING",
            (json.dumps(row[0]),),
        )
        return row[0]


def save_theme(store: dict) -> None:
    """Whole-dict upsert into the 'theme' row of micro_cc_settings; edited via /theme, not a hot path."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO micro_cc_settings (id, data, updated_at)
            VALUES ('theme', %s, now())
            ON CONFLICT (id) DO UPDATE
                SET data = EXCLUDED.data, updated_at = now()
            """,
            (json.dumps(store),),
        )


def save_settings(store: dict) -> None:
    """Whole-dict upsert; settings are human-edited, so no append/lock path like store_msgs."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO micro_cc_settings (id, data, updated_at)
            VALUES ('global', %s, now())
            ON CONFLICT (id) DO UPDATE
                SET data = EXCLUDED.data, updated_at = now()
            """,
            (json.dumps(store),),
        )
