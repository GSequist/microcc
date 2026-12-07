"""Project folders: normalise pasted paths, list past micro-cc projects, pick one at launch."""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time


def is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/sys/kernel/osrelease") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def normalize_path(raw: str) -> str:
    """Absolute path from typed or pasted input: strips quotes, maps C:\\... to /mnt/c/... under WSL, expands ~."""
    p = raw.strip().strip("\"'").strip()
    drive = len(p) >= 2 and p[1] == ":" and p[0].isalpha()
    windows = drive or p.startswith("\\\\")
    if windows and is_wsl():
        try:
            out = subprocess.run(["wslpath", "-u", p], capture_output=True, text=True, timeout=5)
            mapped = out.stdout.strip() if out.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            mapped = ""
        if not mapped and drive:  # no wslpath: map C:\x by hand
            mapped = f"/mnt/{p[0].lower()}/" + p[2:].replace("\\", "/").lstrip("/")
        p = mapped or p
    elif not windows:
        p = p.replace("\\ ", " ")  # a folder dragged into a mac/linux terminal arrives shell-escaped
    return os.path.abspath(os.path.expanduser(p))


def open_folder(path: str) -> str:
    """Show path in the OS file manager (Finder, Explorer via WSL, xdg-open); returns a status line."""
    if sys.platform == "darwin":
        cmd = ["open", path]
    elif is_wsl():
        try:
            win = subprocess.run(["wslpath", "-w", path], capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            win = ""
        cmd = ["explorer.exe", win or path]
    elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        cmd = ["xdg-open", path]
    else:
        return f"no file manager on this machine (SSH or headless). The folder is: {path}"
    try:  # explorer.exe exits 1 even when it opened the window, so the exit code means nothing
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return f"couldn't open the file manager ({e}). The folder is: {path}"
    return f"opened {path}"


def install_windows_launcher() -> str:
    """Under WSL: put microcc.cmd on the Windows user PATH so PowerShell/cmd run `microcc` without typing wsl."""
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    exe = shutil.which("microcc") or os.path.expanduser("~/.local/bin/microcc")
    if not is_wsl() or os.environ.get("MICROCC_WINDOWS_LAUNCHER") == "0":
        return "skipped: not WSL, or MICROCC_WINDOWS_LAUNCHER=0"
    if not distro or not os.path.exists(exe):
        return "skipped: no WSL_DISTRO_NAME or no microcc on PATH"
    # .cmd, not a $PROFILE function: execution policy (Restricted on stock Windows, often GPO-locked) skips profiles
    body = f"@echo off\r\nrem written by micro-cc: runs microcc inside WSL ({distro})\r\nwsl.exe -d {distro} -e {exe} %*\r\n"
    state_path = os.path.join(os.path.expanduser("~"), ".micro-cc", "windows_launcher.json")
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    if state.get("body") == body and os.path.exists(state.get("cmd", "")):
        return f"up to date: {state.get('win', state['cmd'])}"
    try:  # cwd on a Windows drive: cmd.exe refuses UNC (\\wsl$) working dirs
        win_home = subprocess.run(["cmd.exe", "/c", "echo %USERPROFILE%"], cwd="/mnt/c", capture_output=True,
                                  text=True, timeout=30).stdout.strip()
        home = subprocess.run(["wslpath", "-u", win_home], capture_output=True, text=True, timeout=10).stdout.strip()
        if not win_home or "%" in win_home or not os.path.isdir(home):
            return f"failed: couldn't find the Windows user folder (got {win_home!r})"
        win_bin = win_home + "\\.micro-cc\\bin"
        cmd = os.path.join(home, ".micro-cc", "bin", "microcc.cmd")
        os.makedirs(os.path.dirname(cmd), exist_ok=True)
        with open(cmd, "w", newline="") as f:
            f.write(body)
        quoted = win_bin.replace("'", "''")
        ps = (f"$d='{quoted}'; $p=[Environment]::GetEnvironmentVariable('Path','User'); "
              "if (($p -split ';') -contains $d) { 'present' } else { "
              "[Environment]::SetEnvironmentVariable('Path', ((@($p, $d) | Where-Object { $_ }) -join ';'), 'User'); 'added' }")
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps], cwd="/mnt/c",
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"failed: {e}"
    if r.returncode != 0 or r.stdout.strip() not in ("added", "present"):
        return f"failed: user PATH not updated ({(r.stderr or r.stdout).strip()[:300]})"
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w") as f:
        json.dump({"body": body, "cmd": cmd, "win": win_bin + "\\microcc.cmd"}, f)
    tail = "added to your PATH: open a new terminal, then run microcc" if r.stdout.strip() == "added" else "already on PATH"
    return f"installed {win_bin}\\microcc.cmd ({tail})"


def recent_projects() -> list[dict]:
    """Folders with a micro-cc conversation that still exist, most recently used first: [{path, used}]."""
    scratch = (os.path.realpath(tempfile.gettempdir()), "/tmp/", "/private/tmp/", "/private/var/folders/")
    used_by_path: dict[str, float] = {}
    for marker in glob.glob(os.path.join(os.path.expanduser("~"), ".micro-cc", "projects", "*", "project_path.txt")):
        try:
            with open(marker) as f:
                path = f.read().strip()
            used = os.path.getmtime(os.path.join(os.path.dirname(marker), "messages.jsonl"))
        except OSError:
            continue  # opened once, never talked to
        if path.startswith(scratch) or not os.path.isdir(path):
            continue
        used_by_path[path] = max(used, used_by_path.get(path, 0.0))
    return [{"path": p, "used": t} for p, t in sorted(used_by_path.items(), key=lambda kv: -kv[1])]


def ago(ts: float) -> str:
    s = max(0, time.time() - ts)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{int(s // size)}{unit} ago"
    return "just now"


def resolve_launch_dir(arg: str | None) -> str:
    """The folder to open: the argument normalised; at home or in an unused folder, ask (Enter keeps cwd)."""
    interactive = sys.stdin.isatty() and sys.stdout.isatty()

    def ask(q: str) -> str:
        try:
            return input(q).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)

    def confirm_create(path: str) -> str:
        if os.path.isdir(path) or not interactive:
            return path
        if ask(f"Folder {path} doesn't exist. Create it? [Y/n] ").lower() in ("", "y", "yes"):
            os.makedirs(path, exist_ok=True)
            return path
        sys.exit(0)

    if arg:
        return confirm_create(normalize_path(arg))
    cwd = os.getcwd()
    recent = recent_projects()
    used_here = any(r["path"] == cwd for r in recent)
    # home (~, or C:\Users\<name> under WSL): where a fresh terminal lands, so always offer the picker there
    at_home = cwd == os.path.expanduser("~") or bool(re.fullmatch(r"/mnt/[a-z]/Users/[^/]+", cwd))
    if not interactive or not (at_home or (recent and not used_here)):
        return cwd

    shown = [r for r in recent if r["path"] != cwd][:9]
    where = "your home folder" if at_home else "a folder micro-cc hasn't used yet"
    print(f"\nmicro-cc keeps one conversation per folder. You're in {where}:\n  {cwd}\n")
    print(f"  Enter   {'continue' if used_here else 'start'} here")
    width = max((len(os.path.basename(r["path"])) for r in shown), default=0)
    for i, r in enumerate(shown, 1):
        print(f"  {i}       {os.path.basename(r['path']).ljust(width)}  {ago(r['used']):>9}   {r['path']}")
    print(f"\n  …or type a name to make a new project folder, or paste a folder path.\n")
    while True:
        choice = ask("> ")
        if not choice:
            return cwd
        if choice.isdigit() and 1 <= int(choice) <= len(shown):
            return shown[int(choice) - 1]["path"]
        if any(c in choice for c in "/\\:~"):
            return confirm_create(normalize_path(choice))
        if choice.isdigit():
            print(f"  pick 1–{len(shown)}, or press Enter" if shown else "  type a name, or press Enter")
            continue
        base = os.path.dirname(shown[0]["path"]) if shown else cwd  # new projects sit next to the latest one
        return confirm_create(os.path.join(base, choice))
