# micro_cc_sessions (parent) -> micro_cc_messages (child, FK project_hash).
# micro_cc_memory / micro_cc_settings are independent tables. micro_cc_settings holds one
# document per id: 'global' (settings) and 'theme'. micro_cc_theme is legacy, read once to migrate.

_sessions_table_ready = False
_messages_table_ready = False
_memory_table_ready = False
_settings_table_ready = False
_checkpoints_table_ready = False


def _ensure_sessions_table(conn) -> None:
    global _sessions_table_ready
    if _sessions_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS micro_cc_sessions (
                project_hash TEXT PRIMARY KEY,
                project_dir TEXT NOT NULL,
                summary JSONB,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute(
            "ALTER TABLE micro_cc_sessions ADD COLUMN IF NOT EXISTS tokens JSONB"
        )
        # The running tool batch (inflight.jsonl's copy); NULL = none. Nullable, so existing sessions need nothing.
        cur.execute("ALTER TABLE micro_cc_sessions ADD COLUMN IF NOT EXISTS inflight JSONB")
    _sessions_table_ready = True


def _ensure_messages_table(conn) -> None:
    # FK requires the session row to exist first — pg_store_._touch_session
    # runs before _insert_rows for exactly this reason (autocommit, no
    # shared transaction to defer the check across).
    global _messages_table_ready
    if _messages_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS micro_cc_messages (
                id BIGSERIAL PRIMARY KEY,
                project_hash TEXT NOT NULL REFERENCES micro_cc_sessions(project_hash) ON DELETE CASCADE,
                message JSON NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        # json, not jsonb: jsonb re-sorts object keys, so a row hydrated onto a fresh machine came back with tool
        # input keys reordered, changing the prompt bytes (cache rewrite, replayed thinking refused). json keeps the
        # text as sent. Rows stored before this keep jsonb's order; the ALTER can't restore what jsonb threw away.
        cur.execute("""
            SELECT data_type FROM information_schema.columns
            WHERE table_name = 'micro_cc_messages' AND column_name = 'message' AND table_schema = current_schema()
        """)
        if cur.fetchone()[0] == "jsonb":
            cur.execute("ALTER TABLE micro_cc_messages ALTER COLUMN message TYPE json USING message::json")
        cur.execute("""
            CREATE INDEX IF NOT EXISTS micro_cc_messages_project_hash_id_idx
            ON micro_cc_messages (project_hash, id)
        """)
        # No "ADD CONSTRAINT IF NOT EXISTS" in Postgres — backfills the FK
        # for tables that already existed pre-migration.
        cur.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint WHERE conname = 'micro_cc_messages_project_hash_fkey'
                ) THEN
                    ALTER TABLE micro_cc_messages
                        ADD CONSTRAINT micro_cc_messages_project_hash_fkey
                        FOREIGN KEY (project_hash) REFERENCES micro_cc_sessions(project_hash)
                        ON DELETE CASCADE;
                END IF;
            END $$;
        """)
        # row_index: the row's number in messages.jsonl. Rows written before it existed are numbered once, in id
        # order (the old read order); the partial index makes "any left?" instant once none are.
        cur.execute("ALTER TABLE micro_cc_messages ADD COLUMN IF NOT EXISTS row_index BIGINT")
        cur.execute("""
            CREATE INDEX IF NOT EXISTS micro_cc_messages_unnumbered_idx
            ON micro_cc_messages (project_hash, id) WHERE row_index IS NULL
        """)
        cur.execute("SELECT 1 FROM micro_cc_messages WHERE row_index IS NULL LIMIT 1")
        if cur.fetchone():
            cur.execute("""
                UPDATE micro_cc_messages m SET row_index = n.position
                FROM (SELECT id, row_number() OVER (PARTITION BY project_hash ORDER BY id) - 1 AS position
                      FROM micro_cc_messages
                      WHERE project_hash IN (SELECT project_hash FROM micro_cc_messages WHERE row_index IS NULL)) n
                WHERE m.id = n.id AND m.row_index IS NULL
            """)
        cur.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS micro_cc_messages_row_idx
            ON micro_cc_messages (project_hash, row_index)
        """)
    _messages_table_ready = True


def _ensure_memory_table(conn) -> None:
    # No FK to micro_cc_sessions: project_hash='' (global scope) has no
    # matching session row by design.
    global _memory_table_ready
    if _memory_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS micro_cc_memory (
                project_hash TEXT NOT NULL DEFAULT '',
                key TEXT NOT NULL,
                description TEXT NOT NULL,
                content TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_hash, key)
            )
        """)
        cur.execute("ALTER TABLE micro_cc_memory ADD COLUMN IF NOT EXISTS project_hash TEXT NOT NULL DEFAULT ''")
        # Tables from before project scopes have the key on (key) alone: rebuilt once, never on a normal start.
        cur.execute("""
            SELECT count(*) FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'micro_cc_memory'::regclass AND c.contype = 'p' AND a.attname IN ('project_hash', 'key')
        """)
        if cur.fetchone()[0] != 2:
            cur.execute("ALTER TABLE micro_cc_memory DROP CONSTRAINT IF EXISTS micro_cc_memory_pkey, "
                        "ADD CONSTRAINT micro_cc_memory_pkey PRIMARY KEY (project_hash, key)")
    _memory_table_ready = True


def _ensure_settings_table(conn) -> None:
    global _settings_table_ready
    if _settings_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS micro_cc_settings (
                id TEXT PRIMARY KEY DEFAULT 'global',
                data JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
    _settings_table_ready = True


def _ensure_checkpoints_table(conn) -> None:
    # Every fold, oldest first: a rewind past the current checkpoint restores the newest one before the cut.
    global _checkpoints_table_ready
    if _checkpoints_table_ready:
        return
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS micro_cc_checkpoints (
                id BIGSERIAL PRIMARY KEY,
                project_hash TEXT NOT NULL REFERENCES micro_cc_sessions(project_hash) ON DELETE CASCADE,
                as_of_index BIGINT NOT NULL,
                checkpoint JSONB NOT NULL
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS micro_cc_checkpoints_project_hash_id_idx
            ON micro_cc_checkpoints (project_hash, id)
        """)
    _checkpoints_table_ready = True


def ensure_all(conn) -> None:
    """Create or upgrade the tables, one process at a time: CREATE ... IF NOT EXISTS fails when two run it together."""
    if all((_sessions_table_ready, _messages_table_ready, _checkpoints_table_ready, _memory_table_ready, _settings_table_ready)):
        return
    conn.execute("SELECT pg_advisory_lock(hashtext('micro_cc_schema')::bigint)")
    try:
        _ensure_sessions_table(conn)
        _ensure_messages_table(conn)
        _ensure_checkpoints_table(conn)
        _ensure_memory_table(conn)
        _ensure_settings_table(conn)
    finally:
        conn.execute("SELECT pg_advisory_unlock(hashtext('micro_cc_schema')::bigint)")
