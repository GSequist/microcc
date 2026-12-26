import datetime
import fcntl
import json
from itertools import islice
import os
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional
from micro_cc.models import model_call
from micro_cc.utils.helpers import project_hash
from micro_cc.models.catalog import compaction_trigger_for, effective_trim_budget, summary_cap_for
from micro_cc.utils.tokenization_simple import CHARS_PER_TOKEN, _approx_tokens, _msg_tokens, total_tokens, _drop_orphaned_tool_blocks, token_stats, save_token_stats
from micro_cc.utils import system_prompt_
from micro_cc.utils.msg_normalize_ import (
    EPOCH_KEY, INJECTED_HEAD_KEY, UNREADABLE_ROW, WINDOW_KEY, flatten_content_for_search, is_valid_message, log_dropped_message, normalize_message,
    reconstruct_message, repair_dangling_tool_use, snippet, storable, window_base,
)
from micro_cc.postgres_store import pg_store_


def _use_postgres() -> bool:
    """MICRO_CC_POSTGRES_URL: the conversation is also kept in Postgres (messages.jsonl stays the working copy), and
    memory, settings, theme and token stats live there (their modules read this too)."""
    return bool(os.getenv("MICRO_CC_POSTGRES_URL"))


def _storage_path(project_dir: str) -> Path:
    """~/.micro-cc/projects/{name}_{hash}/ for this project (not created)."""
    normalized = os.path.abspath(os.path.expanduser(project_dir))
    folder_name = os.path.basename(normalized) or "root"
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in folder_name)
    return Path.home() / ".micro-cc" / "projects" / f"{safe_name}_{project_hash(normalized)}"


def _get_storage_dir(project_dir: str) -> Path:
    """~/.micro-cc/projects/{name}_{hash}/ for this project, created on first use."""
    storage_dir = _storage_path(project_dir)
    storage_dir.mkdir(parents=True, exist_ok=True)
    mapping_file = storage_dir / "project_path.txt"  # informational: which folder this store belongs to
    if not mapping_file.exists():
        mapping_file.write_text(os.path.abspath(os.path.expanduser(project_dir)))
    return storage_dir


def relink(old_dir: str, new_dir: str) -> str:
    """Move old_dir's store to new_dir's hash name (a moved project folder); returns a one-line report."""
    old = os.path.abspath(os.path.expanduser(old_dir))
    new = os.path.abspath(os.path.expanduser(new_dir))
    if _use_postgres():
        return "relink is local-only: the Postgres copy keys history by the original path's hash"
    source, target = _storage_path(old), _storage_path(new)
    if source == target:
        return f"nothing to do: {old} and {new} share one store"
    if not source.is_dir():
        return f"no micro-cc history for {old} (expected {source})"
    transcript = target / "messages.jsonl"
    if transcript.exists() and transcript.stat().st_size > 0:
        return f"{new} already has its own history ({target.name}); move that store aside first"

    # Refuse while a live micro-cc writes either store.
    fds = []
    try:
        for d in (source, target):
            if not d.is_dir():
                continue
            fd = os.open(d / "writer.lock", os.O_RDWR | os.O_CREAT, 0o644)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return f"{d.name} is in use by a running micro-cc; close it first"
        if target.is_dir():
            shutil.rmtree(target)  # the empty store a launch in the new folder created
        source.rename(target)
        (target / "project_path.txt").write_text(new)
    finally:
        for fd in fds:
            os.close(fd)
    return f"relinked: {source.name} -> {target.name} ({new})"


# One RLock per project_dir: the TUI loop and the /gui uvicorn thread share this state.
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _get_lock(project_dir: str) -> threading.RLock:
    with _locks_guard:
        lock = _locks.get(project_dir)
        if lock is None:
            lock = _locks[project_dir] = threading.RLock()
        return lock


# Lock fd per storage dir this process writes; the kernel drops the flock when the process dies (even kill -9).
_leases: dict[str, int] = {}


def claim_writer(project_dir: str) -> int | None:
    """Take the project's single-writer lease: None when held by this process, else the holder's pid (-1 unknown,
    e.g. a process on another machine holding its Postgres lock). With the Postgres copy on, the lease is also
    taken there, and the local file and the copy are brought level before anything reads them."""
    storage_dir = _get_storage_dir(project_dir)
    if str(storage_dir) in _leases:
        return None
    fd = os.open(storage_dir / "writer.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = os.read(fd, 32).decode(errors="replace").strip()
        os.close(fd)
        return int(holder) if holder.isdigit() else -1
    if _use_postgres():
        try:
            conn = pg_store_.take_lease(project_dir)
        except Exception:
            os.close(fd)
            raise
        if conn is None:
            os.close(fd)
            return -1
        _replicas[project_dir] = conn
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    _leases[str(storage_dir)] = fd
    _persisted.pop(project_dir, None)  # recounted as the writer, which also cuts a torn last line
    if _use_postgres():
        try:
            _sync_with_replica(project_dir)
        except Exception:
            _replicas.pop(project_dir).close()
            os.close(_leases.pop(str(storage_dir)))
            raise
    return None


def release_writer(project_dir: str) -> None:
    """Give up this process's writer lease on the project (an app done with it); the next write takes it again.
    The Postgres copy is sent what it still lacks first, then its lock is dropped."""
    if project_dir in _replicas:
        try:
            _replicate(project_dir)
        except Exception as e:
            print(f"[msg_store_] {e}", file=sys.stderr, flush=True)
        conn = _replicas.pop(project_dir)
        _replica_rows.pop(project_dir, None)
        try:
            conn.close()
        except Exception:
            pass
    fd = _leases.pop(str(_get_storage_dir(project_dir)), None)
    if fd is not None:
        os.close(fd)
    _persisted.pop(project_dir, None)  # another process may write it now


def inflight_path(project_dir: str) -> Path:
    """The in-flight tool batch: one line per call as it starts and as it finishes; deleted once its results row is stored."""
    return _get_storage_dir(project_dir) / "inflight.jsonl"


def note_inflight(project_dir: str, rec: dict) -> None:
    """One sidecar line as a call starts or finishes; with Postgres the batch so far also goes to the copy, so a
    machine that dies mid-batch leaves its finished results to whichever machine resumes."""
    try:
        with open(inflight_path(project_dir), "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass  # disk full: the sidecar is a crash record, the tool still runs and its result is stored
    if project_dir in _replicas:
        try:
            pg_store_.set_inflight(_replica_conn(project_dir), project_dir, _read_inflight(project_dir))
        except Exception as e:
            print(f"[msg_store_] inflight not replicated: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def clear_inflight(project_dir: str) -> None:
    """The batch's results row is stored: the sidecar, and its copy, are spent."""
    path = inflight_path(project_dir)
    had = path.exists()
    path.unlink(missing_ok=True)
    if had and project_dir in _replicas:
        try:
            pg_store_.set_inflight(_replica_conn(project_dir), project_dir, None)
        except Exception as e:
            print(f"[msg_store_] inflight not cleared: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def _read_inflight(project_dir: str) -> dict:
    """{tool_use_id: {"started": True, "result": text?}} from a batch a crash cut off; {} when none."""
    calls = {}
    try:
        lines = inflight_path(project_dir).read_text().splitlines()
    except OSError:
        return calls
    for line in lines:
        try:
            rec = json.loads(line)
            calls.setdefault(rec["id"], {}).update(rec)
        except (json.JSONDecodeError, KeyError, TypeError):
            continue  # the torn last line of a crash
    return calls


def _require_writer(project_dir: str) -> None:
    """Raise unless this process holds (or can take) the project's writer lease."""
    holder = claim_writer(project_dir)
    if holder is not None:
        raise RuntimeError(f"{project_dir} is open in another micro-cc process (pid {holder}); not writing its history")


# messages.jsonl: one message per line, appended to, never rewritten in normal use (a rewind cuts lines off the end).
# Row N is line N. A checkpoint (summary.json) says "rows before as_of_index are summarised": load_msgs parses only
# the rows from there on, reading the file backwards from its end, so a months-long transcript loads as fast as a
# short one. search_msgs still reads every row.

# What this process knows is on disk, per project: (rows, the byte where the last row ends). Trusted only while it
# holds the writer lease (nothing else writes then); store_msgs appends msgs past `rows`.
_persisted: dict[str, tuple[int, int]] = {}

# How often each project's rows were cut, erased or replaced by this process. load_msgs stamps the count on msgs[0];
# store_msgs refuses a list whose stamp is older (rows were removed under it, appending would bring them back), and
# a fold that began before a rewind must not store its now-stale checkpoint.
_rewinds: dict[str, int] = {}

def _on_disk(project_dir: str) -> tuple[int, int]:
    """(complete rows in messages.jsonl, byte where they end): remembered by the writer, else counted 1 MB at a time.
    Counting as the writer also cuts a torn last line (a crash mid-append), so the next append starts on a fresh line."""
    writer = str(_get_storage_dir(project_dir)) in _leases
    if writer and project_dir in _persisted:
        return _persisted[project_dir]
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
    rows = pos = end = 0  # end: the byte after the last newline
    if jsonl_path.exists():
        with open(jsonl_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                rows += chunk.count(b"\n")
                last = chunk.rfind(b"\n")
                if last != -1:
                    end = pos + last + 1
                pos += len(chunk)
    if writer:
        if end < pos:
            os.truncate(jsonl_path, end)
        _persisted[project_dir] = (rows, end)
    return rows, end


def _lines_from_end(project_dir: str, end: int):
    """The complete lines of messages.jsonl before byte `end`, newest first, read backwards 1 MB at a time: a caller
    that stops early never reads the rest of the file."""
    if end <= 0:
        return
    with open(_get_storage_dir(project_dir) / "messages.jsonl", "rb") as f:
        pos, tail = end - 1, []  # end - 1 drops the last newline, so every piece split out below is a whole line
        while pos > 0:
            step = min(1 << 20, pos)
            pos -= step
            f.seek(pos)
            parts = f.read(step).split(b"\n")
            # tail: pieces of the line this chunk ends, newest first; joined once, so a 50 MB row is read in linear time
            tail.append(parts[-1])
            if len(parts) > 1:
                yield b"".join(reversed(tail))
                yield from reversed(parts[1:-1])
                tail = [parts[0]]  # the end of a line that began in an earlier chunk
        yield b"".join(reversed(tail))


def _parse_row(project_dir: str, line: bytes) -> dict:
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        # Only the last line can be torn by a crash; a bad line mid-file is a bug or corruption.
        print(f"[msg_store_] unreadable row in {project_dir}'s history", file=sys.stderr, flush=True)
        return dict(UNREADABLE_ROW)  # one entry per row, so positions stay row numbers


def _last_rows(project_dir: str, end: int, count: int) -> list:
    """The last `count` rows before byte `end`, parsed, oldest first; nothing before them is read."""
    lines = []
    for line in _lines_from_end(project_dir, end):
        if len(lines) == count:
            break
        lines.append(line)
    return [_parse_row(project_dir, line) for line in reversed(lines)]


def _rewrite_all(project_dir: str, msgs, raw: bool = False) -> None:
    """Replace messages.jsonl with msgs atomically (tmp file + os.replace), written one row at a time. Caller holds the
    lock. raw: rows exactly as stored elsewhere (the Postgres copy, streamed), a broken one included, so load_msgs
    repairs them as it does local rows."""
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
    count = 0

    def lines():
        nonlocal count
        for m in msgs:
            count += 1
            yield json.dumps(m if raw else normalize_message(m)) + "\n"

    _atomic_write_text(jsonl_path, lines())
    _persisted[project_dir] = (count, jsonl_path.stat().st_size)
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1
    if not raw and msgs:
        msgs[0][EPOCH_KEY] = _rewinds[project_dir]  # the list that replaced the rows is the current one


def replace_tail(project_dir: str, msgs: list, keep: int, rows: list) -> list:
    """Put rows in place of everything after msgs[:keep], in one local rename; returns the new list."""
    _require_writer(project_dir)
    at = window_base(msgs) + keep
    _replica_cut(project_dir, at)  # first: a shorter copy is simply appended to, a differing one is a conflict
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"

    def lines():
        with open(jsonl_path, encoding="utf-8") as f:
            yield from islice(f, at)
        for m in rows:
            yield json.dumps(normalize_message(m)) + "\n"

    with _get_lock(project_dir):
        _atomic_write_text(jsonl_path, lines())
        _persisted[project_dir] = (at + len(rows), jsonl_path.stat().st_size)
        _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1
    new = msgs[:keep] + rows
    new[0][EPOCH_KEY] = _rewinds[project_dir]
    _replicate(project_dir)
    return new


# ---------------------------------------------------------------------------
# The Postgres copy (MICRO_CC_POSTGRES_URL). messages.jsonl stays the working copy: every read is local, every write
# goes there first, then to Postgres. The copy is written only by the process holding the project's lease there.
# ---------------------------------------------------------------------------

# Per project this process writes: the connection holding its Postgres lock, and how many local rows the copy is
# known to have (absent: unknown, so the next send asks the copy where it ends and checks it ends on our row).
_replicas: dict[str, object] = {}
_replica_rows: dict[str, int] = {}
_RETRY_WAITS = (0, 1, 3)  # seconds before each send attempt: a blip passes, an outage fails within ~4 s


_PUSH_BATCH = 2000  # rows per transaction when the copy is far behind (first enable, after an outage)


def _rows_forward(project_dir: str, start: int, total: int):
    """Local rows [start, total), read forward one line at a time: memory stays flat on a months-long history."""
    with open(_get_storage_dir(project_dir) / "messages.jsonl", "rb") as f:
        for i, line in enumerate(f):
            if i >= total:
                return
            if i >= start:
                yield _parse_row(project_dir, line)


def _row_at(project_dir: str, end: int, index: int, total: int) -> dict:
    """Local row `index` of `total`: read from the end when near it, else forward; never more than one batch held."""
    if total - index <= _PUSH_BATCH:
        return _last_rows(project_dir, end, total - index)[0]
    return next(_rows_forward(project_dir, index, index + 1))


def _push(conn, project_dir: str, start: int, total: int, end: int) -> None:
    """Append local rows [start, total) to the copy: a short tail read from the end in one go, a long run streamed in
    batches, each its own compare-and-append (a failure halfway leaves the copy a clean prefix to continue from)."""
    if total - start <= _PUSH_BATCH:
        if total > start:
            pg_store_.append_rows(conn, project_dir, start, _last_rows(project_dir, end, total - start))
        return
    batch = []
    for i, row in enumerate(_rows_forward(project_dir, start, total), start):
        batch.append(row)
        if len(batch) == _PUSH_BATCH or i == total - 1:
            pg_store_.append_rows(conn, project_dir, i - len(batch) + 1, batch)
            batch = []


def _stale_marker(project_dir: str) -> Path:
    """Present while the copy holds rows the local file no longer has (a cut or replace that didn't reach it): the
    next send, or claim, replaces the copy with the local file instead of trusting it. A file, so a crash keeps it."""
    return _get_storage_dir(project_dir) / "replica_stale"


def _local_checkpoints(project_dir: str) -> tuple[list, dict | None]:
    """(the fold log, the current checkpoint record) as stored locally."""
    storage_dir = _get_storage_dir(project_dir)
    log = []
    try:
        lines = (storage_dir / "checkpoints.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            log.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn last line
    try:
        current = json.loads((storage_dir / "summary.json").read_text())
    except (OSError, json.JSONDecodeError):
        current = None
    return log, current


def _take_checkpoints_from_replica(project_dir: str, rows: int) -> None:
    """The copy's fold log and checkpoint become the local ones (those within the first `rows` rows)."""
    storage_dir = _get_storage_dir(project_dir)
    log = [c for c in pg_store_.load_checkpoint_log(project_dir) if c.get("as_of_index", 0) <= rows]
    current = pg_store_.load_checkpoint(project_dir)
    if current is None or current["as_of_index"] > rows:
        current = log[-1] if log else None
    (storage_dir / "checkpoints.jsonl").unlink(missing_ok=True)
    (storage_dir / "summary.json").unlink(missing_ok=True)
    if log:
        _atomic_write_text(storage_dir / "checkpoints.jsonl", (json.dumps(c) + "\n" for c in log))
    if current:
        _atomic_write_text(storage_dir / "summary.json", json.dumps(current))


def _sync_with_replica(project_dir: str) -> None:
    """At claim: level the local file and the copy. Whichever is shorter (or empty) and ends on the same row as the
    other gets what it lacks appended. If they diverged, the copy (shared by every machine) replaces the local file;
    if a cut or replace never reached the copy (the stale mark), the local file replaces it. Caller holds the lease."""
    conn = _replicas[project_dir]
    with _get_lock(project_dir):
        local, end = _on_disk(project_dir)
        remote, last = pg_store_.replica_state(conn, project_dir)
        if _stale_marker(project_dir).exists():
            pg_store_.replace_rows(conn, project_dir, _rows_forward(project_dir, 0, local))
            pg_store_.set_checkpoints(project_dir, *_local_checkpoints(project_dir))
            _stale_marker(project_dir).unlink()
        elif remote <= local and (remote == 0 or storable(_row_at(project_dir, end, remote - 1, local)) == last):
            _push(conn, project_dir, remote, local, end)  # the copy is behind: send it the rest
            log, current = _local_checkpoints(project_dir)
            if log != pg_store_.load_checkpoint_log(project_dir) or current != pg_store_.load_checkpoint(project_dir):
                pg_store_.set_checkpoints(project_dir, log, current)
        elif local == 0 or pg_store_.row_at(conn, project_dir, local - 1) == storable(_row_at(project_dir, end, local - 1, local)):
            # This file is behind (another machine wrote on): append the rows past it, as stored.
            jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
            added, size = 0, end
            with open(jsonl_path, "ab") as f:
                for row in pg_store_.read_rows(conn, project_dir, local):
                    line = (json.dumps(row) + "\n").encode()
                    f.write(line)
                    added, size = added + 1, size + len(line)
            _persisted[project_dir] = (local + added, size)
            _take_checkpoints_from_replica(project_dir, local + added)
        else:
            _rewrite_all(project_dir, pg_store_.read_rows(conn, project_dir), raw=True)
            _take_checkpoints_from_replica(project_dir, _persisted[project_dir][0])
        _replica_rows[project_dir] = _on_disk(project_dir)[0]
        # A batch a crash cut off on another machine: its sidecar comes back, so load_msgs's repair keeps its results.
        if not inflight_path(project_dir).exists():
            remote_batch = pg_store_.load_inflight(conn, project_dir)
            if remote_batch:
                inflight_path(project_dir).write_text("".join(json.dumps(r) + "\n" for r in remote_batch.values()))


def _replica_conn(project_dir: str):
    """The lease connection; after it dropped, the lock taken again (refused if another writer took it meanwhile)."""
    conn = _replicas[project_dir]
    if conn.closed or conn.broken:
        conn = pg_store_.take_lease(project_dir)
        if conn is None:
            raise pg_store_.ReplicaConflict(f"another process took the Postgres writer lock of {project_dir}")
        _replicas[project_dir] = conn
        _replica_rows.pop(project_dir, None)  # ask the copy where it ends
    return conn


def _replicate(project_dir: str) -> None:
    """Send the copy what the local file has past it: appended past its end, or the whole file when a cut or replace
    didn't reach it. Retried; then raised, the rows staying on local disk for the next write or claim to send.
    ReplicaConflict (the copy changed under this writer) is raised at once and nothing is overwritten."""
    if project_dir not in _replicas:
        return
    error = None
    for wait in _RETRY_WAITS:
        time.sleep(wait)
        try:
            conn = _replica_conn(project_dir)
            with _get_lock(project_dir):
                local, end = _on_disk(project_dir)
                if _stale_marker(project_dir).exists():
                    pg_store_.replace_rows(conn, project_dir, _rows_forward(project_dir, 0, local))
                    _stale_marker(project_dir).unlink()
                else:
                    have = _replica_rows.get(project_dir)
                    if have is None:
                        have, last = pg_store_.replica_state(conn, project_dir)
                        if have > local or (have and storable(_row_at(project_dir, end, have - 1, local)) != last):
                            raise pg_store_.ReplicaConflict(
                                f"Postgres copy of {project_dir} ({have} rows) no longer matches this machine's ({local})")
                    _push(conn, project_dir, have, local, end)
                _replica_rows[project_dir] = local
            return
        except pg_store_.ReplicaConflict:
            _replica_rows.pop(project_dir, None)
            raise
        except Exception as e:
            _replica_rows.pop(project_dir, None)
            error = e
    raise RuntimeError(f"Postgres copy of {project_dir} not updated ({type(error).__name__}: {error}); "
                       "the rows are on local disk and are sent with the next write")


def _replica_cut(project_dir: str, cut_idx: int) -> None:
    """Cut the copy like the local file; if that fails, mark it stale so the next send replaces it."""
    if project_dir not in _replicas:
        return
    try:
        pg_store_.cut_rows(_replica_conn(project_dir), project_dir, cut_idx)
        if _replica_rows.get(project_dir, 0) > cut_idx:
            _replica_rows[project_dir] = cut_idx
    except Exception as e:
        _stale_marker(project_dir).touch()
        print(f"[msg_store_] Postgres copy of {project_dir} not cut ({e}); the next write replaces it",
              file=sys.stderr, flush=True)


def _replica_checkpoints(project_dir: str) -> None:
    """Make the copy's fold log and checkpoint the local ones (after a rewind or erase). A failure is logged: the next
    claim compares them and sends the local ones."""
    if project_dir not in _replicas:
        return
    try:
        pg_store_.set_checkpoints(project_dir, *_local_checkpoints(project_dir))
    except Exception as e:
        print(f"[msg_store_] Postgres checkpoints of {project_dir} not updated: {e}", file=sys.stderr, flush=True)


def store_msgs(project_dir: str, msgs: list) -> None:
    """Persist msgs: append the rows past what is stored, then send them to the Postgres copy (when on).
    msgs[i] is row window_base(msgs) + i."""
    if msgs and msgs[0].get(EPOCH_KEY, _rewinds.get(project_dir, 0)) != _rewinds.get(project_dir, 0):
        # Rows were cut, erased or replaced after this list was loaded: its rows past the cut would come back.
        raise RuntimeError(f"history of {project_dir} was rewound or replaced since this list was loaded; reload it")

    _require_writer(project_dir)
    with _get_lock(project_dir):
        known, end = _on_disk(project_dir)
        base = window_base(msgs)  # 0 for a whole list, the row msgs[0] is for a window from load_msgs
        if base + len(msgs) < known or base > known:
            # msgs ends before the stored rows. An app's own copy replaces them (as always). A list load_msgs gave
            # (stamped) refuses: rows were added by someone else after it was loaded, and replacing would delete them.
            if msgs and EPOCH_KEY in msgs[0]:
                raise RuntimeError(f"history of {project_dir} changed under this list (rows {base}.."
                                   f"{base + len(msgs)}, {known} stored); reload it before storing")
            _rewrite_all(project_dir, msgs)
            if project_dir in _replicas:
                _stale_marker(project_dir).touch()  # the copy is replaced, not appended to
        else:
            new_tail = msgs[known - base:]
            if new_tail:
                text = "".join(json.dumps(normalize_message(msg)) + "\n" for msg in new_tail).encode()
                try:
                    with open(_get_storage_dir(project_dir) / "messages.jsonl", "ab") as f:
                        f.write(text)
                except OSError:
                    # Disk full, quota: part of text may be on disk. Recount on the next write, which keeps the
                    # whole rows and cuts the torn one, so no later row is glued onto half a line.
                    _persisted.pop(project_dir, None)
                    raise
                _persisted[project_dir] = (base + len(msgs), end + len(text))

    # Also with nothing new: whatever an earlier failed send left the copy lacking goes now (a no-op when level).
    _replicate(project_dir)


def load_msgs(project_dir: str) -> list:
    """The transcript from the checkpoint on, repaired and reconstructed; msgs[0] carries its row number (WINDOW_KEY).

    The model is sent the checkpoint's summary plus these rows, never the ones before. The window opens one row
    before the checkpoint so it is never empty (that row is in the summary; the loop skips it). From row 0 before
    the first checkpoint, or with an old checkpoint that has no system_state yet (the next fold writes it)."""
    with _get_lock(project_dir):
        total, end = _on_disk(project_dir)
        checkpoint = load_checkpoint(project_dir)
        first_row = 0
        if checkpoint and "system_state" in checkpoint and 0 < checkpoint["as_of_index"] <= total:
            first_row = checkpoint["as_of_index"] - 1
        rows = _last_rows(project_dir, end, total - first_row)

    # A placeholder, not a gap: msgs[i] must stay row first_row + i.
    bad = {i for i, m in enumerate(rows) if not is_valid_message(m)}
    if bad:
        log_dropped_message("msg_store_", project_dir, len(bad))
        rows = [dict(UNREADABLE_ROW) if i in bad else m for i, m in enumerate(rows)]
    # Every call gets exactly one result (the sidecar's real one, else "interrupted"); duplicate/orphan results are dropped.
    rows = repair_dangling_tool_use(rows, _read_inflight(project_dir), project_dir)
    msgs = [reconstruct_message(m) for m in rows]

    if msgs:
        msgs[0][EPOCH_KEY] = _rewinds.get(project_dir, 0)
    if first_row and msgs:
        msgs[0][WINDOW_KEY] = first_row
        if checkpoint["system_state"] is not None and system_prompt_.HEAD_KEY not in msgs[0]:
            # What the rows before the window told the model, in memory only (normalize_message drops an injected
            # head); this row's own patch on top of it is a no-op, a patch sets values.
            msgs[0][system_prompt_.HEAD_KEY] = checkpoint["system_state"]
            msgs[0][INJECTED_HEAD_KEY] = True
    return msgs


def _typed_text(m: dict) -> str:
    """The text a user typed in row m; "" for tool results, harness nudges (_ephemeral) and hidden reminders."""
    if m.get("role") != "user" or m.get("_ephemeral"):
        return ""
    c = m.get("content")
    text = c if isinstance(c, str) else "\n".join(
        b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
    return "" if text.strip().startswith("<system-reminder>") else text


def last_typed_request(project_dir: str) -> str:
    """The newest message the user typed, searched from the end of the whole transcript (the approval gate, when the
    loaded window has none); stops at the first one."""
    with _get_lock(project_dir):
        _, end = _on_disk(project_dir)
    rows = (_parse_row(project_dir, line) for line in _lines_from_end(project_dir, end))
    return next((t for t in map(_typed_text, rows) if t), "")


def current_msgs(project_dir: str, msgs: list | None) -> list:
    """msgs while they are still exactly the stored rows (same epoch, same count), else load_msgs. The in-memory list
    keeps image bytes the store drops, so reusing it keeps the next turn's prefix byte-identical (and the image seen)."""
    if msgs and msgs[0].get(EPOCH_KEY, _rewinds.get(project_dir, 0)) == _rewinds.get(project_dir, 0):  # as store_msgs
        with _get_lock(project_dir):
            if _on_disk(project_dir)[0] == window_base(msgs) + len(msgs):
                return msgs
    return load_msgs(project_dir)


def rewind_msgs(project_dir: str, cut_idx: int) -> list:
    """Keep rows [0, cut_idx), cutting the file (never rewriting it), and the Postgres copy the same way; returns the
    new window. The checkpoint goes back to the newest one at or before the cut (checkpoints.jsonl), so a rewind
    past a fold keeps an earlier summary."""
    _require_writer(project_dir)  # before anything changes: a process that may not write changes nothing
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1  # a fold running now must not store its checkpoint
    rewind_checkpoint(project_dir, cut_idx)  # first: a summary at or before the cut is valid before and after it
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
    with _get_lock(project_dir):
        rows, _ = _on_disk(project_dir)
        if 0 <= cut_idx < rows:
            with open(jsonl_path, "rb") as f:  # the byte where row cut_idx starts: one forward pass
                cut_at = sum(len(line) for _, line in zip(range(cut_idx), f))
            os.truncate(jsonl_path, cut_at)
            _persisted[project_dir] = (cut_idx, cut_at)
    _replica_cut(project_dir, cut_idx)
    kept = load_msgs(project_dir)
    store_msgs(project_dir, kept)  # stores the answer repair gave a call the cut left unanswered; sends a missed cut
    return kept


def erase_msgs(project_dir: str) -> None:
    """Clear conversation history for project (and its Postgres copy)."""
    _require_writer(project_dir)
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1
    with _get_lock(project_dir):
        (_get_storage_dir(project_dir) / "messages.jsonl").unlink(missing_ok=True)
        _persisted[project_dir] = (0, 0)
    _replica_cut(project_dir, 0)
    _replicate(project_dir)  # a cut that failed is retried as a replace here, and raised if that fails too


# ---------------------------------------------------------------------------
# Conversation summary (sliding window)
# ---------------------------------------------------------------------------

def load_summary(project_dir: str) -> str:
    """Load conversation summary if it exists."""
    storage_dir = _get_storage_dir(project_dir)
    summary_path = storage_dir / "summary.json"
    if not summary_path.exists():
        return ""
    try:
        data = json.loads(summary_path.read_text())
        return data.get("content", "")
    except (json.JSONDecodeError, KeyError):
        return ""


def _atomic_write_text(path: Path, text) -> None:
    """Write text (a str, or an iterable of str written as it comes) via a synced tmp file and os.replace, so a reader
    or a crash never sees a torn file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w") as f:
            if isinstance(text, str):
                f.write(text)
            else:
                f.writelines(text)
            f.flush()
            os.fsync(f.fileno())  # rename must not land before the data does (power loss)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


MAX_RESUMES = 3  # resumes of the same unanswered tail before giving up: a request that keeps killing the run ends


def note_resume(project_dir: str, tail_len: int) -> int:
    """Count a resume of the transcript ending at tail_len; returns this attempt's number (1 = first)."""
    path = _get_storage_dir(project_dir) / "resume.json"
    try:
        last = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        last = {}
    attempt = last.get("attempt", 0) + 1 if last.get("tail_len") == tail_len else 1
    _atomic_write_text(path, json.dumps({"tail_len": tail_len, "attempt": attempt}))
    return attempt


def load_checkpoint(project_dir: str) -> dict | None:
    """{content, as_of_index, folded_tokens[, system_state]} from summary.json; None if absent or old-format.
    system_state (the system-prompt sections as of as_of_index) is what lets load_msgs start there."""
    summary_path = _get_storage_dir(project_dir) / "summary.json"
    try:
        data = json.loads(summary_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if "as_of_index" not in data:
        return None
    checkpoint = {"content": data.get("content", ""), "as_of_index": data["as_of_index"], "folded_tokens": data.get("folded_tokens", 0)}
    if "system_state" in data:
        checkpoint["system_state"] = data["system_state"]
    return checkpoint


def store_checkpoint(project_dir: str, summary: str, as_of_index: int, folded_tokens: int = 0,
                     system_state: dict | None = None) -> None:
    """Write the current checkpoint (summary.json) and append it to the fold log rewind reads; the Postgres copy too."""
    storage_dir = _get_storage_dir(project_dir)
    entry = {
        "content": summary,
        "as_of_index": as_of_index,
        "folded_tokens": folded_tokens,
        "system_state": system_state,
        "ts": datetime.datetime.now().isoformat(),
    }
    record = json.dumps(entry)
    with open(storage_dir / "checkpoints.jsonl", "a") as f:
        f.write(record + "\n")  # first: a crash before summary.json leaves a log entry nothing points to, harmless
    _atomic_write_text(storage_dir / "summary.json", record)
    if project_dir in _replicas:
        try:
            pg_store_.store_checkpoint(project_dir, entry)
        except Exception as e:  # the next claim finds the local log ahead and sends it
            print(f"[msg_store_] Postgres checkpoint of {project_dir} not stored: {e}", file=sys.stderr, flush=True)


def rewind_checkpoint(project_dir: str, cut_idx: int) -> None:
    """After a rewind to cut_idx: the newest fold at or before it becomes the checkpoint again, else none."""
    storage_dir = _get_storage_dir(project_dir)
    log_path = storage_dir / "checkpoints.jsonl"
    try:
        lines = log_path.read_text().splitlines()
    except OSError:
        lines = []
    kept = []
    for line in lines:
        try:
            if json.loads(line)["as_of_index"] <= cut_idx:
                kept.append(line)
        except (json.JSONDecodeError, KeyError, TypeError):
            continue  # a torn last line
    current = load_checkpoint(project_dir)
    if not kept and current and current["as_of_index"] <= cut_idx:
        return  # a checkpoint from before the fold log existed, still valid
    if not kept:
        erase_checkpoint(project_dir)
        return
    _atomic_write_text(log_path, "".join(line + "\n" for line in kept))
    _atomic_write_text(storage_dir / "summary.json", kept[-1])
    _replica_checkpoints(project_dir)


# Projects with a compaction in flight.
_compacting: set[str] = set()


async def compact_checkpoint(project_dir: str, msgs: list, as_of_index: int, model: str) -> str | None:
    """Fold rows [checkpoint:as_of_index] (absolute) into the summary past the trigger; the new summary, else None."""
    if project_dir in _compacting:
        return
    checkpoint = load_checkpoint(project_dir)
    base = window_base(msgs)
    old_index = checkpoint["as_of_index"] if checkpoint else 0
    if as_of_index <= old_index or old_index < base:  # nothing new, or a window from before a rewind
        return
    # From here on indices are into msgs: row r is msgs[r - base].
    old_index, as_of_index = old_index - base, as_of_index - base

    budget = effective_trim_budget(model)
    if total_tokens(msgs[old_index:as_of_index]) < compaction_trigger_for(model, budget):
        return

    _compacting.add(project_dir)
    rewinds_at_start = _rewinds.get(project_dir, 0)
    try:
        prev_summary = checkpoint["content"] if checkpoint else load_summary(project_dir)
        summary_cap = summary_cap_for(model, budget)

        # Cap the fold to the budget; running becomes folded_tokens.
        fold_budget = budget - _approx_tokens(prev_summary)
        cutoff = old_index
        running = 0
        for i in range(old_index, as_of_index):
            running += _msg_tokens(msgs[i])
            if running > fold_budget and cutoff > old_index:
                break
            cutoff = i + 1
        as_of_index = cutoff
        prev_folded_tokens = checkpoint["folded_tokens"] if checkpoint else 0
        folded_tokens = prev_folded_tokens + running
        # What the system prompt said as of the cut: the next load starts its window there without the rows before.
        system_state = system_prompt_.applied(msgs[:as_of_index])

        to_fold = _drop_orphaned_tool_blocks(
            [m for m in msgs[old_index:as_of_index] if m.get("role") != "system"]
        )
        if not to_fold:
            store_checkpoint(project_dir, prev_summary, base + as_of_index, folded_tokens, system_state)
            return

        new_summary = await _call_summary_model(prev_summary, to_fold, model, summary_cap, project_dir)
        if new_summary is None:
            # Failed: leave as_of_index so the next turn retries.
            return
        if _rewinds.get(project_dir, 0) != rewinds_at_start:
            return  # rewound or erased while the model summarised: these rows may be gone
        store_checkpoint(project_dir, new_summary, base + as_of_index, folded_tokens, system_state)
        return new_summary
    finally:
        _compacting.discard(project_dir)


def search_msgs(project_dir: str, query: str, limit: int = 10) -> list[dict]:
    """Substring search over every stored row, streamed, newest first: [{index (absolute row), role, snippet}]."""
    if not query:
        return []
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
    if not jsonl_path.exists():
        return []

    q = query.lower()
    matches = deque(maxlen=limit)
    with open(jsonl_path, "rb") as f:
        for idx, line in enumerate(f):
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = flatten_content_for_search(msg.get("content"))
            if q in text.lower():
                matches.append({"index": idx, "role": msg.get("role", ""), "snippet": snippet(text, query)})
    return list(reversed(matches))


def erase_summary(project_dir: str) -> None:
    """Delete conversation summary (the Postgres copy follows the local log and checkpoint)."""
    (_get_storage_dir(project_dir) / "summary.json").unlink(missing_ok=True)
    _replica_checkpoints(project_dir)


def _strip_images_for_summary(content):
    """Replace base64 image blocks with a text placeholder before summarizing."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return content
    out = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
        elif block.get("type") == "image":
            out.append({"type": "text", "text": "[image omitted from summary]"})
        elif block.get("type") == "tool_result" and isinstance(block.get("content"), list):
            out.append({**block, "content": _strip_images_for_summary(block["content"])})
        else:
            out.append(block)
    return out


def erase_checkpoint(project_dir: str) -> None:
    """The current checkpoint and the fold log; separate name so /clear reads as erasing both."""
    (_get_storage_dir(project_dir) / "checkpoints.jsonl").unlink(missing_ok=True)
    erase_summary(project_dir)


def store_memory_review_recap(project_dir: str, recap: str) -> None:
    """Marker file the TUI polls to flash a memory-review recap (local only)."""
    storage_dir = _get_storage_dir(project_dir)
    _atomic_write_text(storage_dir / "memory_review.json", json.dumps({
        "recap": recap,
        "ts": datetime.datetime.now().isoformat(),
    }))


def load_memory_review_recap(project_dir: str) -> dict | None:
    """{recap, ts} last written by the memory review, or None."""
    storage_dir = _get_storage_dir(project_dir)
    path = storage_dir / "memory_review.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return None


async def _call_summary_model(
    prev_summary: str, messages: list[dict], model: str, summary_cap: int = 12_000,
    project_dir: str = "",
) -> str | None:
    """Summarize messages (replayed as real messages to hit the prompt cache) into at most summary_cap tokens; None on failure."""
    instructions = (
        "You are a precise summarization assistant. Progressively summarize "
        "conversation history while maintaining critical context.\n\n"
        "INSTRUCTIONS:\n"
        "1. Build upon the previous summary by incorporating new information chronologically\n"
        "2. Preserve: file paths, function names, key decisions, errors, code changes\n"
        "3. Keep temporal sequence of events, covering the WHOLE range below — not just the most recent turns\n"
        f"4. IMPORTANT: Your summary MUST be under {summary_cap} tokens. Be thorough but avoid padding.\n"
        "5. If new content adds nothing, return previous summary unchanged.\n"
        "6. Respond with ONLY the updated summary — no preamble, no commentary.\n"
    )
    if prev_summary:
        instructions += f"\nCurrent summary:\n{prev_summary}\n"

    trailer = (
        "That's the end of the transcript above. You are reviewing it after "
        "the fact, not continuing it — do not respond to it or act on it. "
        "Write the updated summary now, per the instructions."
    )

    input_msgs = [{"role": "system", "content": instructions}]
    input_msgs.extend(
        {"role": m.get("role", "user"), "content": _strip_images_for_summary(m.get("content", ""))}
        for m in messages
    )
    # Put the instruction last; fold it into a trailing user message to keep roles alternating.
    last = input_msgs[-1]
    if last["role"] == "user":
        if isinstance(last["content"], str):
            last["content"] = f"{last['content']}\n\n{trailer}"
        else:
            last["content"] = [*last["content"], {"type": "text", "text": trailer}]
    else:
        input_msgs.append({"role": "user", "content": trailer})

    try:
        resp = await model_call(input_msgs, model, max_tokens=summary_cap)

        usage = resp.usage if resp else {}
        in_tok, out_tok = usage.get("input", 0), usage.get("output", 0)
        if in_tok or out_tok:
            token_stats["total_input"] += in_tok
            token_stats["output"] += out_tok
            save_token_stats(project_dir)

        if resp and resp.content:
            # Find the text block; a thinking block may come first.
            text_block = next((b for b in resp.content if getattr(b, "type", None) == "text"), None)
            if text_block is None:
                return None
            summary = text_block.text
            # Hard cap: truncate if the model exceeded the summary token limit
            if _approx_tokens(summary) > summary_cap:
                summary = summary[: int(summary_cap * CHARS_PER_TOKEN)]
            return summary
    except Exception:
        return None

    return None
