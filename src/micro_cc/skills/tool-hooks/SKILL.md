---
name: tool-hooks
description: Read before adding a rule that runs on tool calls — block a tool, require approval, change a call's arguments, or log/audit calls. Hooks apply in every micro-cc process (TUI, headless, subagents).
---

# Tool hooks

A hook is one Python file in `~/.micro-cc/hooks/<name>.py`. Every tool call of every micro-cc process passes through the enabled hooks before it runs (`before`) and after it ran (`after`).

```python
MATCH = "memory_"          # regex over the whole tool name; omit for every tool

def before(name, args, project_dir):
    # None                -> run the call as asked
    # {"args": {...}}     -> run it with these args
    # {"result": "text"}  -> don't run it; the model gets this text and carries on
    # {"park": {"key": "writeback:T-1", "question": "Write to T-1?"}} -> a person must approve it: the TUI asks now,
    #                        headless ends NEEDS_INPUT (reason "parked"); one approval lets one call with that key through
    if args.get("scope", "global") == "global" and args.get("action") in ("add", "edit", "delete"):
        return {"result": "Proposed for review; not stored until a person approves it."}
    return None

def after(name, args, result, project_dir):   # optional: the call ran, result is what the model got
    pass
```

- `name` is the real tool name (a `use_tool_` call arrives as the tool it dispatches to); `args` is a copy.
- Either function may be `async`. Files run in name order; each `before` sees the args the previous one returned; the first `{"result"}` or `{"park"}` wins.
- Fail closed: if a hook raises, takes over 30 s, returns anything else, or the file fails to load, the call is blocked and the model is told why. A broken file blocks **every** call until fixed, so build it disabled first:
  1. Write it as `~/.micro-cc/hooks/_<name>.py` (a leading `_` disables it).
  2. Check it: `python -c "import importlib.util as u; s=u.spec_from_file_location('h', '<path>'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.before('memory_', {'scope': 'global', 'action': 'add'}, '/tmp'))"`
  3. Rename it to `<name>.py`. It applies from the next tool call, no restart.
- Disable a hook by renaming it with a leading `_`; remove it by deleting the file. Ask the user before enabling a hook that blocks or rewrites calls.
