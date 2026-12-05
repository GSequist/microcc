---
name: custom-tools
description: Read before giving micro-cc a new tool of the user's own (call an API, query a database, wrap a script or CLI). User tools apply in every micro-cc process (TUI, headless, subagents).
---

# Custom tools

A tool file is one Python file in `~/.micro-cc/tools/<name>.py`. Every public function in it is a tool, added like the builtin ones: `search_tools(action="discover")` lists it, `search_tools(action="add", names="...")` loads it, `use_tool_` calls it.

```python
import json, urllib.request

def weather_(city: str, units: str = "c") -> str:
    """Current weather for a city.

    Args:
        city: city name, e.g. "Vienna".
        units: "c" or "f".
    """
    with urllib.request.urlopen(f"https://wttr.in/{city}?format=j1", timeout=20) as r:
        now = json.load(r)["current_condition"][0]
    return f"{city}: {now['temp_C' if units == 'c' else 'temp_F']}°{units.upper()}, {now['weatherDesc'][0]['value']}"

def _helper():   # a leading "_": not a tool
    ...
```

- The schema comes from the signature and docstring: type-hint every argument; the first docstring line is what `discover` shows; `Args:` describe the arguments. A keyword `project_dir` or `model` argument is filled in by the harness and hidden from the model.
- Return a `str` (or a dict like the builtins return for images). A raised exception reaches the model as `Tool error (...)`.
- Sync tools run on a thread and are abandoned after 120 s; make a tool `async` to run on the loop, and never block in an `async` one.
- A name can't be a builtin tool's name; two files with one name: the first file in name order wins. Imported functions are not tools.
- A changed file loads again on the next call, no restart. A leading `_` in the file name disables it; delete it to remove it. A file that fails to import is skipped and listed under `discover`, so build it, then check: `python -c "import importlib.util as u; s=u.spec_from_file_location('t', '<path>'); m=u.module_from_spec(s); s.loader.exec_module(m); print(m.weather_('Vienna'))"`.
- Tool hooks (`tool-hooks` skill) and `/dangerous` gating apply to user tools like any other.
