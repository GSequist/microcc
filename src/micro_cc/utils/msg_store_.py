import datetime
import fcntl
import json
import os
import shutil
import sys
import threading
import uuid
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
    reconstruct_message, repair_dangling_tool_use, snippet, window_base,
)
from micro_cc.postgres_store import pg_store_


def _use_postgres() -> bool:
    """MICRO_CC_POSTGRES_URL set: every call here goes to Postgres instead of local disk."""
    return bool(os.getenv("MICRO_CC_POSTGRES_URL"))


def _mirror_checkpoint(fn, *args) -> None:
    """An app mirroring into Postgres (MICRO_CC_MIRROR_POSTGRES_URL, micro-cc itself local): the checkpoint goes there
    too, so a fresh container starts from the last summary instead of folding the whole history again."""
    if not os.getenv("MICRO_CC_MIRROR_POSTGRES_URL") or _use_postgres():
        return
    try:
        fn(*args)
    except Exception as e:
        print(f"[msg_store_] checkpoint mirror failed for {args[0]}: {e}", file=sys.stderr, flush=True)


# Post-local-write relay (e.g. an embedding app's durable store); errors are logged, not raised.
_sink: Optional[Callable[[str, list], None]] = None


def set_sink(fn) -> None:
    """Register a post-local-write callback. None to unregister."""
    global _sink
    _sink = fn


# Per project: how many rows the sink's copy has after its last successful call (hydrate_local_msgs sets it too).
# Unknown (absent) means: send the whole transcript, which any copy can take (pg_store_.store_msgs appends by COUNT).
_sink_rows: dict[str, int] = {}


def _notify_sink(project_dir: str, msgs: list) -> None:
    """Give the sink every row its copy lacks: the window when its copy reaches the window's first row, else (or if
    sending the window fails) the whole transcript; pg_store_.store_msgs appends either past its own COUNT(*)."""
    if _sink is None:
        return
    payload = msgs
    if msgs and WINDOW_KEY in msgs[0] and _sink_rows.get(project_dir, -1) < msgs[0][WINDOW_KEY]:
        payload = _all_rows(project_dir)
    for attempt in (payload, None):
        try:
            if attempt is None:  # the window failed: the copy may lack rows before it, so send everything once
                attempt = _all_rows(project_dir)
            _sink(project_dir, attempt)
            _sink_rows[project_dir] = window_base(attempt) + len(attempt)
            return
        except Exception as e:
            _sink_rows.pop(project_dir, None)  # unknown now: the next call sends everything
            print(f"[msg_store_] sink failed for {project_dir}: {e}", flush=True)
            if not (msgs and WINDOW_KEY in msgs[0]) or attempt is not payload:
                return


# normalized project path -> its store; a store belongs to the path its project_path.txt names (the dir name is a label).
_resolved: dict[str, Path] = {}


def _claims(normalized: str) -> list[Path]:
    """Stores whose project_path.txt names this path, newest transcript first."""
    found = []
    for mapping in (Path.home() / ".micro-cc" / "projects").glob("*/project_path.txt"):
        try:
            if mapping.read_text().strip() == normalized:
                found.append(mapping.parent)
        except OSError:
            continue
    mtime = lambda d: (d / "messages.jsonl").stat().st_mtime if (d / "messages.jsonl").exists() else d.stat().st_mtime
    return sorted(found, key=mtime, reverse=True)


def _get_storage_dir(project_dir: str) -> Path:
    """~/.micro-cc/projects/<store>/ whose project_path.txt names this project; created as {name}_{hash} if none."""
    normalized = os.path.abspath(os.path.expanduser(project_dir))
    projects_dir = Path.home() / ".micro-cc" / "projects"
    cached = _resolved.get(normalized)
    if cached is not None and cached.parent == projects_dir and cached.is_dir():
        return cached

    folder_name = os.path.basename(normalized) or "root"
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in folder_name)
    hashed = projects_dir / f"{safe_name}_{project_hash(normalized)}"

    claims = _claims(normalized)
    if len(claims) > 1:
        print(f"[msg_store_] {len(claims)} stores claim {normalized}; using {claims[0].name}, ignoring "
              f"{', '.join(d.name for d in claims[1:])}", file=sys.stderr, flush=True)
    if claims:
        storage_dir = claims[0]
    elif hashed.is_dir() and not (hashed / "project_path.txt").exists():
        storage_dir = hashed  # legacy store without a mapping file
    else:
        # The hash name is taken only when that store was relinked to another path.
        storage_dir = hashed if not hashed.exists() else projects_dir / f"{safe_name}_{uuid.uuid4().hex[:16]}"
        storage_dir.mkdir(parents=True, exist_ok=True)
    mapping = storage_dir / "project_path.txt"
    if not mapping.exists():
        mapping.write_text(normalized)
    _resolved[normalized] = storage_dir
    return storage_dir


def relink(old_dir: str, new_dir: str) -> str:
    """Point old_dir's history at new_dir (a moved project folder); returns a one-line report."""
    old = os.path.abspath(os.path.expanduser(old_dir))
    new = os.path.abspath(os.path.expanduser(new_dir))
    if old == new:
        return f"nothing to do: {old} is already linked to itself"
    if _use_postgres():
        return "relink is local-only: the Postgres store keys history by the original path's hash"
    sources = _claims(old)
    if not sources:
        return f"no micro-cc history found for {old}"
    source = sources[0]
    stubs = _claims(new)
    for stub in stubs:
        transcript = stub / "messages.jsonl"
        if transcript.exists() and transcript.stat().st_size > 0:
            return f"{new} already has its own history ({stub.name}); move that store aside first"

    # Refuse while a live micro-cc writes either store.
    fds = []
    try:
        for d in [source, *stubs]:
            fd = os.open(d / "writer.lock", os.O_RDWR | os.O_CREAT, 0o644)
            fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return f"{d.name} is in use by a running micro-cc; close it first"
        for stub in stubs:  # the empty store a launch in the new folder created
            shutil.rmtree(stub)
        (source / "project_path.txt").write_text(new)
    finally:
        for fd in fds:
            os.close(fd)
    _resolved.pop(old, None)
    _resolved.pop(new, None)
    return f"relinked {source.name}: {old} -> {new}"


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
    """Take the project's single-writer lease: None when held by this process, else the holder's pid (-1 unknown)."""
    if _use_postgres():
        return None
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
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    _leases[str(storage_dir)] = fd
    _persisted.pop(project_dir, None)  # recounted as the writer, which also cuts a torn last line
    return None


def release_writer(project_dir: str) -> None:
    """Give up this process's writer lease on the project (an app done with it); the next write takes it again."""
    fd = _leases.pop(str(_get_storage_dir(project_dir)), None)
    if fd is not None:
        os.close(fd)
    _persisted.pop(project_dir, None)  # another process may write it now


def inflight_path(project_dir: str) -> Path:
    """The in-flight tool batch: one line per call as it starts and as it finishes; deleted once its results row is stored."""
    return _get_storage_dir(project_dir) / "inflight.jsonl"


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
        pos, carry = end - 1, b""  # end - 1 drops the last newline, so every piece split out below is a whole line
        while pos > 0:
            step = min(1 << 20, pos)
            pos -= step
            f.seek(pos)
            parts = (f.read(step) + carry).split(b"\n")
            carry = parts[0]  # the start of a line that began in an earlier chunk
            yield from reversed(parts[1:])
        yield carry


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


def _all_rows(project_dir: str) -> list:
    """Every stored row from row 0, reconstructed, unrepaired: a sink's whole copy, the approval gate's fallback."""
    if _use_postgres():
        return [reconstruct_message(m) for m in pg_store_.read_raw(project_dir, 0)]
    with _get_lock(project_dir):
        rows, end = _on_disk(project_dir)
        return [reconstruct_message(m) for m in _last_rows(project_dir, end, rows)]


def _rewrite_all(project_dir: str, msgs: list) -> None:
    """Replace messages.jsonl with msgs atomically (tmp file + os.replace). Caller holds the lock."""
    jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
    _atomic_write_text(jsonl_path, "".join(json.dumps(normalize_message(m)) + "\n" for m in msgs))
    _persisted[project_dir] = (len(msgs), jsonl_path.stat().st_size)
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1
    if msgs:
        msgs[0][EPOCH_KEY] = _rewinds[project_dir]  # the list that replaced the rows is the current one


def hydrate_local_msgs(project_dir: str, msgs: list) -> None:
    """Seed local jsonl from an embedding app's durable copy (the sink's own store). Does not notify the sink, and
    records that the sink's copy has all len(msgs) rows, so the sink is sent only new rows from here on."""
    _require_writer(project_dir)
    with _get_lock(project_dir):
        _rewrite_all(project_dir, msgs)
        storage_dir = _get_storage_dir(project_dir)
        if os.getenv("MICRO_CC_MIRROR_POSTGRES_URL"):
            # The summaries come from the same place as the rows: Postgres. The newest one is the current checkpoint.
            log = [c for c in pg_store_.load_checkpoint_log(project_dir) if c.get("as_of_index", 0) <= len(msgs)]
            (storage_dir / "checkpoints.jsonl").unlink(missing_ok=True)
            (storage_dir / "summary.json").unlink(missing_ok=True)
            if log:
                _atomic_write_text(storage_dir / "checkpoints.jsonl", "".join(json.dumps(c) + "\n" for c in log))
                _atomic_write_text(storage_dir / "summary.json", json.dumps(log[-1]))
        else:
            checkpoint = load_checkpoint(project_dir)
            if checkpoint and checkpoint["as_of_index"] > len(msgs):  # a summary of rows this copy doesn't have
                erase_checkpoint(project_dir)
    _sink_rows[project_dir] = len(msgs)


def store_msgs(project_dir: str, msgs: list) -> None:
    """Persist msgs: append the rows past what is stored (Postgres: insert them). msgs[i] is row window_base(msgs) + i."""
    if msgs and msgs[0].get(EPOCH_KEY, _rewinds.get(project_dir, 0)) != _rewinds.get(project_dir, 0):
        # Rows were cut, erased or replaced after this list was loaded: its rows past the cut would come back.
        raise RuntimeError(f"history of {project_dir} was rewound or replaced since this list was loaded; reload it")
    if _use_postgres():
        return pg_store_.store_msgs(project_dir, msgs)

    _require_writer(project_dir)
    # Sink notified after the lock is released, not while held.
    wrote = False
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
            wrote = True
        else:
            new_tail = msgs[known - base:]
            if new_tail:
                text = "".join(json.dumps(normalize_message(msg)) + "\n" for msg in new_tail).encode()
                with open(_get_storage_dir(project_dir) / "messages.jsonl", "ab") as f:
                    f.write(text)
                _persisted[project_dir] = (base + len(msgs), end + len(text))
                wrote = True

    if wrote:
        _notify_sink(project_dir, msgs)


def load_msgs(project_dir: str) -> list:
    """The transcript from the checkpoint on, repaired and reconstructed; msgs[0] carries its row number (WINDOW_KEY).

    The model is sent the checkpoint's summary plus these rows, never the ones before. The window opens one row
    before the checkpoint so it is never empty (that row is in the summary; the loop skips it). From row 0 before
    the first checkpoint, or with an old checkpoint that has no system_state yet (the next fold writes it)."""
    with _get_lock(project_dir):
        if _use_postgres():
            total = pg_store_.row_count(project_dir)
        else:
            total, end = _on_disk(project_dir)
        checkpoint = load_checkpoint(project_dir)
        first_row = 0
        if checkpoint and "system_state" in checkpoint and 0 < checkpoint["as_of_index"] <= total:
            first_row = checkpoint["as_of_index"] - 1
        if _use_postgres():
            rows = pg_store_.read_raw(project_dir, first_row)
        else:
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
    if _use_postgres():
        rows = (reconstruct_message(m) for m in reversed(pg_store_.read_raw(project_dir, 0)))
    else:
        with _get_lock(project_dir):
            _, end = _on_disk(project_dir)
        rows = (_parse_row(project_dir, line) for line in _lines_from_end(project_dir, end))
    return next((t for t in map(_typed_text, rows) if t), "")


def rewind_msgs(project_dir: str, cut_idx: int) -> list:
    """Keep rows [0, cut_idx), cutting the file (never rewriting it), and return the new window. The checkpoint goes
    back to the newest one at or before the cut (checkpoints.jsonl), so a rewind past a fold keeps an earlier summary."""
    if not _use_postgres():
        _require_writer(project_dir)  # before anything changes: a process that may not write changes nothing
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1  # a fold running now must not store its checkpoint
    rewind_checkpoint(project_dir, cut_idx)  # first: a summary at or before the cut is valid before and after it
    if _use_postgres():
        pg_store_.truncate_rows(project_dir, cut_idx)
    else:
        jsonl_path = _get_storage_dir(project_dir) / "messages.jsonl"
        with _get_lock(project_dir):
            rows, _ = _on_disk(project_dir)
            if 0 <= cut_idx < rows:
                with open(jsonl_path, "rb") as f:  # the byte where row cut_idx starts: one forward pass
                    cut_at = sum(len(line) for _, line in zip(range(cut_idx), f))
                os.truncate(jsonl_path, cut_at)
                _persisted[project_dir] = (cut_idx, cut_at)
        if os.getenv("MICRO_CC_MIRROR_POSTGRES_URL") and _sink is not None:
            # A Postgres mirror is cut the same way (deleting from the row), not rewritten whole.
            _mirror_checkpoint(pg_store_.truncate_rows, project_dir, cut_idx)
            _sink_rows[project_dir] = min(_sink_rows.get(project_dir, 0), cut_idx)
    kept = load_msgs(project_dir)
    store_msgs(project_dir, kept)  # stores the answer repair gave a call the cut left unanswered
    if not _use_postgres() and _sink is not None and not os.getenv("MICRO_CC_MIRROR_POSTGRES_URL"):
        # Any other sink's copy must lose the cut rows too: a whole list (no WINDOW_KEY) replaces what it stored.
        _notify_sink(project_dir, _all_rows(project_dir))
    return kept


def erase_msgs(project_dir: str) -> None:
    """Clear conversation history for project."""
    _rewinds[project_dir] = _rewinds.get(project_dir, 0) + 1
    if _use_postgres():
        return pg_store_.erase_msgs(project_dir)

    _require_writer(project_dir)
    with _get_lock(project_dir):
        (_get_storage_dir(project_dir) / "messages.jsonl").unlink(missing_ok=True)
        _persisted[project_dir] = (0, 0)

    _notify_sink(project_dir, [])


# ---------------------------------------------------------------------------
# Conversation summary (sliding window)
# ---------------------------------------------------------------------------

def load_summary(project_dir: str) -> str:
    """Load conversation summary if it exists."""
    if _use_postgres():
        return pg_store_.load_summary(project_dir)

    storage_dir = _get_storage_dir(project_dir)
    summary_path = storage_dir / "summary.json"
    if not summary_path.exists():
        return ""
    try:
        data = json.loads(summary_path.read_text())
        return data.get("content", "")
    except (json.JSONDecodeError, KeyError):
        return ""


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a synced tmp file and os.replace so a reader or a crash never sees a torn file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(text)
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
    """{content, as_of_index, folded_tokens[, system_state]} from summary.json or the Postgres row; None if absent
    or old-format. system_state (the system-prompt sections as of as_of_index) is what lets load_msgs start there."""
    if _use_postgres():
        return pg_store_.load_checkpoint(project_dir)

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
    """Write the current checkpoint (summary.json or the Postgres row) and append it to the fold log rewind reads."""
    if _use_postgres():
        return pg_store_.store_checkpoint(project_dir, summary, as_of_index, folded_tokens, system_state)

    storage_dir = _get_storage_dir(project_dir)
    record = json.dumps({
        "content": summary,
        "as_of_index": as_of_index,
        "folded_tokens": folded_tokens,
        "system_state": system_state,
        "ts": datetime.datetime.now().isoformat(),
    })
    with open(storage_dir / "checkpoints.jsonl", "a") as f:
        f.write(record + "\n")  # first: a crash before summary.json leaves a log entry nothing points to, harmless
    _atomic_write_text(storage_dir / "summary.json", record)
    _mirror_checkpoint(pg_store_.store_checkpoint, project_dir, summary, as_of_index, folded_tokens, system_state)


def rewind_checkpoint(project_dir: str, cut_idx: int) -> None:
    """After a rewind to cut_idx: the newest fold at or before it becomes the checkpoint again, else none."""
    if _use_postgres():
        return pg_store_.rewind_checkpoint(project_dir, cut_idx)
    _mirror_checkpoint(pg_store_.rewind_checkpoint, project_dir, cut_idx)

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
    if _use_postgres():
        return pg_store_.search_msgs(project_dir, query, limit)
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
    """Delete conversation summary."""
    if _use_postgres():
        return pg_store_.erase_summary(project_dir)

    storage_dir = _get_storage_dir(project_dir)
    summary_path = storage_dir / "summary.json"
    if summary_path.exists():
        summary_path.unlink()
    _mirror_checkpoint(pg_store_.erase_summary, project_dir)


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
    erase_summary(project_dir)
    if not _use_postgres():
        (_get_storage_dir(project_dir) / "checkpoints.jsonl").unlink(missing_ok=True)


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
