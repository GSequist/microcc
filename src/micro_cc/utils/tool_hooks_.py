"""Tool hooks: ~/.micro-cc/hooks/<name>.py, run around every tool call claude_loop makes (TUI, webui, headless and
subagents alike: each micro-cc process loads the folder).

A hook file sets MATCH (regex over the whole tool name; omitted: every tool) and defines before and/or after:
    before(name, args, project_dir) -> None                (run the call as asked)
                                     | {"args": {...}}     (run it with these args instead)
                                     | {"result": "text"}  (don't run it: the model gets this text, the loop goes on)
                                     | {"park": {"key": "writeback:T-1", "question": "Write to T-1?"}}
                                       (a person must say yes first: the TUI asks now; headless ends NEEDS_INPUT, and
                                       cron runs the item again with the answer. One yes lets one call with that key
                                       through, so name the key after the action, not the args' wording)
    after(name, args, result, project_dir) -> None         (the call ran; result is what the model gets)
Either may be async. Hooks get a copy of args. Files run in name order, each before() seeing the args the previous
one returned; the first {"result"} wins. A leading "_" disables a file. A changed file is loaded again on the next
call. A hook that fails to load, raises or exceeds TIMEOUT_S blocks the call (fail closed: a policy that errors must
never wave the call through); an after() failure is only logged, the call has already run.
"""

import asyncio
import copy
import importlib.util
import inspect
import os
import re
import sys
from pathlib import Path

from micro_cc.utils.helpers import frozen, inject_dirs

TIMEOUT_S = 30

# Park keys a person said yes to, one per answer; a call that uses one spends it. Taken out of the environment, so the
# model's shell and subagents don't see them.
approved: set[str] = {k for k in os.environ.pop("MICROCC_APPROVED", "").split("\n") if k}

# path -> (mtime, module): a file is executed again only when it changes.
_loaded: dict[str, tuple[float, object]] = {}
_at_start: list | None = None  # the modules of the first load, all there is when frozen


def hooks_dir() -> Path:
    return Path.home() / ".micro-cc" / "hooks"


def _hooks() -> list:
    """The enabled hook modules, ~/.micro-cc first, then --inject, each in file-name order; raises if one fails to load."""
    global _at_start
    if frozen() and _at_start is not None:
        return _at_start
    paths = [p for d in [hooks_dir(), *(e / "hooks" for e in inject_dirs())] for p in sorted(d.glob("*.py"))
             if not p.name.startswith("_")]
    for gone in set(_loaded) - {str(p) for p in paths}:
        del _loaded[gone]
    modules = []
    for p in paths:
        mtime = p.stat().st_mtime
        if _loaded.get(str(p), (None,))[0] != mtime:
            spec = importlib.util.spec_from_file_location(f"micro_cc_hook_{p.stem}", p)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception as e:
                raise RuntimeError(f"{p}: {type(e).__name__}: {e}") from e
            _loaded[str(p)] = (mtime, module)
        modules.append(_loaded[str(p)][1])
    _at_start = modules
    return modules


async def _call(fn, *args):
    if inspect.iscoroutinefunction(fn):
        return await asyncio.wait_for(fn(*args), TIMEOUT_S)
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), TIMEOUT_S)


async def before(name: str, args: dict, project_dir: str) -> tuple[dict, str | dict[str, str] | None]:
    """(the args to run the call with, None), (args, the text the model gets instead of running it), or
    (args, {"key", "question"}) when a person has to approve it first."""
    spent = set()
    try:
        modules = _hooks()
    except Exception as e:
        return args, f"Blocked: a tool hook failed to load ({e}). Fix or remove it, then retry."
    for module in modules:
        fn = getattr(module, "before", None)
        if fn is None or not re.fullmatch(getattr(module, "MATCH", ".*"), name):
            continue
        hook = Path(module.__file__).name
        try:
            out = await _call(fn, name, copy.deepcopy(args), project_dir)
        except Exception as e:
            return args, f"Blocked by tool hook {hook}: it failed ({type(e).__name__}: {e})."
        if out is None:
            continue
        if isinstance(out, dict) and "result" in out:
            return args, str(out["result"])
        if isinstance(out, dict) and isinstance(out.get("args"), dict):
            args = out["args"]
            continue
        park = out.get("park") if isinstance(out, dict) else None
        if isinstance(park, dict) and park.get("key") and park.get("question"):
            if park["key"] in approved:
                spent.add(park["key"])
                continue
            return args, {"key": str(park["key"]), "question": str(park["question"])}
        return args, (f"Blocked by tool hook {hook}: before() returned {out!r}, not None, {{'args': ...}}, {{'result': ...}} "
                      f"or {{'park': {{'key': ..., 'question': ...}}}}.")
    approved.difference_update(spent)
    return args, None


async def after(name: str, args: dict, result, project_dir: str) -> None:
    """Tell the matching hooks the call ran; their failures are logged, never raised."""
    try:
        modules = _hooks()
    except Exception as e:
        print(f"[tool_hooks_] {e}", file=sys.stderr, flush=True)
        return
    for module in modules:
        fn = getattr(module, "after", None)
        if fn is None or not re.fullmatch(getattr(module, "MATCH", ".*"), name):
            continue
        try:
            await _call(fn, name, copy.deepcopy(args), result, project_dir)
        except Exception as e:
            print(f"[tool_hooks_] {Path(module.__file__).name} after() failed: {type(e).__name__}: {e}",
                  file=sys.stderr, flush=True)
