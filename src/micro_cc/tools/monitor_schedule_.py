"""Scheduled prompts ("wake me in 20m", "check the deploy every 5m", cron): spec parsing,
next-fire math and storage, used by monitor_.

Tasks persist per project; session-only ones carry the owning pid and end with that session. Recurring tasks get
anti-herd jitter and auto-expire after 7 days. Firing is done by monitor_schedule_runtime,
and only in the live TUI.
"""

import json
import os
import time
import uuid
from datetime import datetime, timedelta

from micro_cc.utils.msg_store_ import _get_storage_dir

# ---------------------------------------------------------------- jitter config
_RECURRING_FRAC = 0.1                 # up to 10% of the period, late
_RECURRING_CAP_MS = 15 * 60 * 1000    # …capped at 15 min
_ONE_SHOT_MAX_MS = 90 * 1000          # one-shot may fire up to 90s early
_ONE_SHOT_MINUTE_MOD = 30             # only jitter one-shots on :00/:30

DEFAULT_MAX_AGE_DAYS = 7
MIN_INTERVAL_SECONDS = 60             # cron/interval floor is 1 minute

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


# ---------------------------------------------------------------- interval specs
def parse_interval(spec: str) -> int | None:
    """'30s' | '5m' | '2h' | '1d' | 'every 5 minutes' -> seconds, else None.
    Sub-minute is rounded up to the 1-minute floor (cron's granularity)."""
    if not spec:
        return None
    s = spec.strip().lower()
    if s.startswith("every "):
        s = s[len("every "):].strip()
        parts = s.split()
        if len(parts) == 2 and parts[0].isdigit():
            word = parts[1].rstrip("s")
            unit = {"second": "s", "minute": "m", "hour": "h", "day": "d"}.get(word)
            if unit is None:
                return None
            return max(MIN_INTERVAL_SECONDS, int(parts[0]) * _UNIT_SECONDS[unit])
        return None
    if len(s) >= 2 and s[-1] in _UNIT_SECONDS and s[:-1].isdigit():
        secs = int(s[:-1]) * _UNIT_SECONDS[s[-1]]
        return max(MIN_INTERVAL_SECONDS, secs)
    return None


# ---------------------------------------------------------------- cron specs
# 5-field local time: minute hour dom month dow. Cron dow: 0 and 7 are Sunday.
_FIELD_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]
_FIELD_NAMES = ("minute", "hour", "day-of-month", "month", "day-of-week")


def _expand_field(field: str, lo: int, hi: int) -> list | None:
    out = set()
    for part in field.split(","):
        step_m = _re_match(r"^\*(?:/(\d+))?$", part)
        if step_m is not None:
            step = int(step_m[0]) if step_m[0] else 1
            if step < 1:
                return None
            out.update(range(lo, hi + 1, step))
            continue
        rng = _re_match(r"^(\d+)-(\d+)(?:/(\d+))?$", part)
        if rng is not None:
            lo2, hi2, step2 = rng
            step = int(step2) if step2 else 1
            is_dow = (lo == 0 and hi == 6)
            eff_hi = 7 if is_dow else hi
            if int(lo2) > int(hi2) or step < 1 or int(lo2) < lo or int(hi2) > eff_hi:
                return None
            for i in range(int(lo2), int(hi2) + 1, step):
                out.add(0 if (is_dow and i == 7) else i)
            continue
        if _re_match(r"^\d+$", part) is not None:
            n = int(part)
            if lo == 0 and hi == 6 and n == 7:
                n = 0
            if n < lo or n > hi:
                return None
            out.add(n)
            continue
        return None
    if not out:
        return None
    return sorted(out)


def _re_match(pattern: str, text: str) -> tuple | None:
    """Capture-group tuple on match, else None. Unmatched optional groups are None inside it."""
    import re
    m = re.match(pattern, text)
    return m.groups() if m else None


def parse_cron(expr: str) -> dict | None:
    """5-field cron -> {'minute': [...], ...} or None if invalid."""
    parts = expr.strip().split()
    if len(parts) != 5:
        return None
    expanded = {}
    for i, (lo, hi) in enumerate(_FIELD_RANGES):
        vals = _expand_field(parts[i], lo, hi)
        if vals is None:
            return None
        expanded[_FIELD_NAMES[i]] = vals
    return expanded


def validate_spec(spec: str) -> tuple[str, str] | None:
    """(kind, normalized) for an interval or cron spec; None if neither."""
    if parse_interval(spec) is not None:
        return ("interval", spec.strip())
    if parse_cron(spec) is not None:
        return ("cron", spec.strip())
    return None


def _next_cron_dt(fields: dict, after: datetime) -> datetime | None:
    """Next local datetime strictly after `after` matching the cron fields (walk bounded at 366 days)."""
    minute_set = set(fields["minute"])
    hour_set = set(fields["hour"])
    dom_set = set(fields["day-of-month"])
    month_set = set(fields["month"])
    dow_set = set(fields["day-of-week"])

    dom_wild = len(fields["day-of-month"]) == 31
    dow_wild = len(fields["day-of-week"]) == 7

    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        if t.month not in month_set:
            y, m = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
            t = t.replace(year=y, month=m, day=1, hour=0, minute=0)
            continue
        # Python weekday 0=Mon; cron 0=Sun.
        dow = (t.weekday() + 1) % 7
        dom = t.day
        if dom_wild and dow_wild:
            day_ok = True
        elif dom_wild:
            day_ok = dow in dow_set
        elif dow_wild:
            day_ok = dom in dom_set
        else:
            day_ok = dom in dom_set or dow in dow_set
        if not day_ok:
            t = (t + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if t.hour not in hour_set:
            t = (t + timedelta(hours=1)).replace(minute=0)
            continue
        if t.minute not in minute_set:
            t = t + timedelta(minutes=1)
            continue
        return t
    return None


def cron_to_human(expr: str) -> str:
    """Best-effort human label for common cron shapes; falls back to the raw cron."""
    parts = expr.strip().split()
    if len(parts) != 5:
        return expr
    minute, hour, dom, month, dow = parts
    every_min = _re_match(r"^\*/(\d+)$", minute)
    if every_min and hour == dom == month == dow == "*":
        n = int(minute[2:])
        return "every minute" if n == 1 else f"every {n} minutes"
    if _re_match(r"^\d+$", minute) is not None and hour == dom == month == dow == "*":
        m = int(minute)
        return "every hour" if m == 0 else f"every hour at :{m:02d}"
    every_hour = _re_match(r"^\*/(\d+)$", hour)
    if _re_match(r"^\d+$", minute) is not None and every_hour and dom == month == dow == "*":
        n = int(hour[2:])
        m = int(minute)
        suffix = "" if m == 0 else f" at :{m:02d}"
        return f"every hour{suffix}" if n == 1 else f"every {n} hours{suffix}"
    if _re_match(r"^\d+$", minute) is not None and _re_match(r"^\d+$", hour) is not None:
        m, h = int(minute), int(hour)
        if dom == month == dow == "*":
            return f"every day at {h:02d}:{m:02d}"
        if dom == month == "*" and _re_match(r"^\d$", dow) is not None:
            names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
            return f"every {names[int(dow) % 7]} at {h:02d}:{m:02d}"
        if dom == month == "*" and dow == "1-5":
            return f"weekdays at {h:02d}:{m:02d}"
    return expr


# ---------------------------------------------------------------- jitter
def _jitter_frac(task_id: str) -> float:
    """Deterministic [0,1) from the id's first 8 hex chars; non-hex ids get 0."""
    try:
        return int(task_id[:8], 16) / 0x1_0000_0000
    except (ValueError, IndexError):
        return 0.0


def _jittered_recurring(anchor: datetime, task: dict) -> datetime:
    """Base next fire plus a deterministic delay up to 10% of the gap, capped at 15 min."""
    base = _base_next_fire(anchor, task)
    if base is None:
        return None
    after_base = _base_next_fire(base + timedelta(seconds=1), task)
    if after_base is None:
        return base
    gap_ms = (after_base - base).total_seconds() * 1000
    delay_ms = min(_jitter_frac(task["id"]) * _RECURRING_FRAC * gap_ms, _RECURRING_CAP_MS)
    return base + timedelta(milliseconds=delay_ms)


def _jittered_one_shot(anchor: datetime, task: dict) -> datetime:
    """Base next fire, minus a deterministic lead up to 90s, only for :00/:30 minutes."""
    base = _base_next_fire(anchor, task)
    if base is None:
        return None
    if base.minute % _ONE_SHOT_MINUTE_MOD == 0:
        lead_ms = _jitter_frac(task["id"]) * _ONE_SHOT_MAX_MS
        return base - timedelta(milliseconds=lead_ms)
    return base


def _base_next_fire(anchor: datetime, task: dict) -> datetime | None:
    """The un-jittered next fire strictly after `anchor`."""
    if task["kind"] == "interval":
        return anchor + timedelta(seconds=task["interval_seconds"])
    fields = parse_cron(task["spec"])
    if fields is None:
        return None
    return _next_cron_dt(fields, anchor)


def next_fire_at(task: dict, now: float | None = None) -> float | None:
    """Epoch seconds of the next fire, or None. Anchors on last_fired_at, else created_at."""
    now = time.time() if now is None else now
    anchor = datetime.fromtimestamp(task.get("last_fired_at") or task["created_at"])
    if task.get("recurring", True):
        nxt = _jittered_recurring(anchor, task)
    else:
        nxt = _jittered_one_shot(anchor, task)
    return nxt.timestamp() if nxt is not None else None


# ---------------------------------------------------------------- store
def _store_path(project_dir: str):
    return _get_storage_dir(project_dir) / "scheduled_prompts.json"


def _read(project_dir: str) -> list:
    """Every stored task: durable ones, and session-only ones tagged with the pid of the session that owns them."""
    path = _store_path(project_dir)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    tasks = data.get("tasks") if isinstance(data, dict) else None
    return [t for t in tasks if isinstance(t, dict) and t.get("id") and t.get("spec")] if tasks else []


def _write(project_dir: str, tasks: list) -> None:
    path = _store_path(project_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"tasks": tasks}, indent=2))
        tmp.replace(path)
    except OSError:
        pass


def load_schedules(project_dir: str) -> list:
    """Durable tasks + this session's. Session-only ones carry our pid, so they survive a self-reload (execv keeps it)."""
    return [t for t in _read(project_dir) if t.get("durable") or t.get("pid") == os.getpid()]


def rearm(project_dir: str) -> int:
    """At TUI start: drop session-only tasks of a dead session; every kept and dropped task is noted for the model."""
    from micro_cc.tools.monitor_store_ import note_restart

    tasks = _read(project_dir)
    kept = [t for t in tasks if t.get("durable") or t.get("pid") == os.getpid()]
    for t in tasks:
        if t in kept:
            note_restart(f"schedule_ {t['id']} ({t.get('description', '')}, {t['spec']}) is active after the restart"
                         f"{' (durable)' if t.get('durable') else ''}.")
        else:
            note_restart(f"schedule_ {t['id']} ({t.get('description', '')}) ended: it was session-only and the session "
                         "that created it is gone. Schedule it again if it is still needed.")
    if len(kept) != len(tasks):
        _write(project_dir, kept)
    return len(kept)


def add_schedule(
    project_dir: str,
    spec: str,
    prompt: str,
    description: str,
    *,
    recurring: bool = True,
    durable: bool = False,
    max_age_days: float = DEFAULT_MAX_AGE_DAYS,
) -> tuple[dict | None, str]:
    """Create a schedule; returns (task, error), task None on a bad spec. durable=True survives a restart."""
    validated = validate_spec(spec)
    if validated is None:
        return None, (
            f"Invalid schedule spec '{spec}'. Use an interval (30s, 5m, 2h, "
            "1d, 'every 5 minutes') or a 5-field cron expression "
            "('*/5 * * * *', '30 14 * * *')."
        )
    kind, normalized = validated
    task = {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "spec": normalized,
        "prompt": prompt,
        "description": description or prompt[:60],
        "created_at": time.time(),
        "recurring": bool(recurring),
        "durable": bool(durable),
        "max_age_seconds": 0 if max_age_days in (0, None) else max_age_days * 86400,
    }
    if kind == "interval":
        task["interval_seconds"] = parse_interval(normalized)
    if not durable:
        task["pid"] = os.getpid()
    _write(project_dir, _read(project_dir) + [task])
    return task, ""


def remove_schedule(project_dir: str, task_id: str) -> bool:
    """Remove a schedule. True if something was removed."""
    tasks = _read(project_dir)
    kept = [t for t in tasks if t["id"] != task_id]
    if len(kept) == len(tasks):
        return False
    _write(project_dir, kept)
    # Local import avoids a module-level cycle with monitor_schedule_runtime.
    from micro_cc.tools import monitor_schedule_runtime as _rt
    _rt.forget(task_id)
    return True


def _update_task(project_dir: str, task: dict) -> None:
    """Persist a fired task's new last_fired_at."""
    _write(project_dir, [task if t["id"] == task["id"] else t for t in _read(project_dir)])


def is_aged_out(task: dict, now: float) -> bool:
    """A recurring task past its max age: fires one last time, then is
    deleted. `max_age_seconds == 0` never ages out."""
    max_age = task.get("max_age_seconds", 0)
    if not task.get("recurring", True) or max_age == 0:
        return False
    return (now - task["created_at"]) >= max_age


def due_schedules(project_dir: str, now: float | None = None) -> list:
    """Every schedule whose next fire time has arrived. Pure read — the caller
    (the TUI tick) is responsible for firing and advancing them."""
    now = time.time() if now is None else now
    out = []
    for task in load_schedules(project_dir):
        nxt = next_fire_at(task, now)
        if nxt is not None and now >= nxt:
            out.append(task)
    return out


def fire_schedule(project_dir: str, task: dict, now: float | None = None) -> str | None:
    """Stamp last_fired_at, or delete a one-shot or aged-out task; returns the deleted id or None.
    Recurring tasks reschedule from now, so a late tick cannot trigger a catch-up storm."""
    now = time.time() if now is None else now
    aged = is_aged_out(task, now)
    if task.get("recurring", True) and not aged:
        task = {**task, "last_fired_at": now}
        _update_task(project_dir, task)
        return None
    # one-shot, or a recurring task that just aged out: fire then delete.
    remove_schedule(project_dir, task["id"])
    return task["id"]


def format_schedule_line(task: dict, now: float | None = None) -> str:
    """One-line description for monitor_'s listing / the model's view."""
    now = time.time() if now is None else now
    if task["kind"] == "interval":
        label = _interval_to_human(task["interval_seconds"])
    else:
        label = cron_to_human(task["spec"])
    kind = "recurring" if task.get("recurring", True) else "one-shot"
    scope = "durable" if task.get("durable") else "session-only"
    nxt = next_fire_at(task, now)
    when = ""
    if nxt is not None:
        delta = max(0, int(nxt - now))
        when = f", next in {_fmt_delta(delta)}"
    return f"{task['id']} · {label} ({kind}, {scope}){when} · {task['description']}"


def _interval_to_human(seconds: int) -> str:
    if seconds % 86400 == 0:
        d = seconds // 86400
        return f"every {d} day{'s' if d != 1 else ''}"
    if seconds % 3600 == 0:
        h = seconds // 3600
        return f"every {h} hour{'s' if h != 1 else ''}"
    m = seconds // 60
    return f"every {m} minute{'s' if m != 1 else ''}"


def _fmt_delta(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d"
