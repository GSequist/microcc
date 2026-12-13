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
    if drive and len(p) > 2 and p[2] not in "\\/" and is_wsl():  # bash ate the backslashes: C:\Users\x -> C:Usersx
        raise ValueError(f"{p!r} lost its backslashes (bash strips them). Put the path in quotes, e.g. microcc \"C:\\Users\\you\\Docs\", "
                         "or run microcc alone and paste it at the prompt.")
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


def show_path(p: str) -> str:
    """Path as the user knows it: C:\\Users\\x under WSL for /mnt/c/Users/x, unchanged elsewhere."""
    m = re.fullmatch(r"/mnt/([a-z])(/.*)?", p)
    return f"{m[1].upper()}:{(m[2] or '/').replace('/', chr(92))}" if m and is_wsl() else p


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
        try:
            return confirm_create(normalize_path(arg))
        except ValueError as e:
            sys.exit(f"micro-cc: {e}")
    cwd = os.getcwd()
    recent = recent_projects()
    used_here = any(r["path"] == cwd for r in recent)
    # home (~, or C:\Users\<name> under WSL): where a fresh terminal lands, so always offer the picker there
    at_home = cwd == os.path.expanduser("~") or bool(re.fullmatch(r"/mnt/[a-z]/Users/[^/]+", cwd))
    # drive roots, Windows/Program Files/ProgramData, C:\Users (admin PowerShell lands in System32): never a real project
    system = bool(re.fullmatch(r"/|/mnt(/[a-z])?|/mnt/[a-z]/(Windows|Program Files( \(x86\))?|ProgramData)(/.*)?|/mnt/[a-z]/Users", cwd))
    if not interactive or not (at_home or system or (recent and not used_here)):
        return cwd

    def menu(header: str, rows: list[str], footer: str, start: int = 0) -> tuple[str, int | str]:
        """Pick a row: arrows + Enter in a terminal (typing starts free text), numbers otherwise.
        Returns ("enter"|"left"|"esc", row) or ("text", typed)."""
        try:
            import termios, tty
            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
        except (ImportError, OSError, ValueError):  # no termios (native Windows) or stdin isn't a real tty
            saved = None
        if saved is None:
            print(f"\n{header}\n")
            for i, r in enumerate(rows[:40], 1):
                print(f"  {i:>2}  {r}")
            print(f"  …{len(rows) - 40} more: type a name" if len(rows) > 40 else "")
            while True:
                line = ask(f"Number, or a name or folder path (Enter = {start + 1}, u = up, q = back) > ")
                if not line:
                    return "enter", start
                if line.isdigit() and 1 <= int(line) <= len(rows):
                    return "enter", int(line) - 1
                if line.lower() in ("u", "up", ".."):
                    return "left", start
                if line.lower() in ("q", "back"):
                    return "esc", start
                if not line.isdigit():
                    return "text", line
                print(f"  pick 1–{len(rows)}")
        out, sel, typed, drawn, result = sys.stdout, start, None, 0, None
        bold, dim, inv, off = "\x1b[1m", "\x1b[2m", "\x1b[7m", "\x1b[0m"
        try:
            tty.setcbreak(fd, termios.TCSANOW)  # NOW: don't discard keys typed ahead
            out.write("\x1b[?25l")
            while result is None:
                size = shutil.get_terminal_size()
                room = max(3, size.lines - header.count("\n") - 5)
                top = max(0, min(sel - room // 2, len(rows) - room))
                lines = [bold + h[:size.columns - 1] + off for h in header.split("\n")] + [""]
                lines += [(inv if i == sel else "") + f"  {'▸' if i == sel else ' '} {rows[i]}"[:size.columns - 1] + off for i in range(top, min(len(rows), top + room))]
                lines += ["", dim + (f"  Type a name or paste a path, then Enter (Esc cancels):  {typed}_" if typed is not None else f"  {footer}")[:size.columns - 1] + off]
                out.write((f"\x1b[{drawn}A\r\x1b[J" if drawn else "") + "\n".join(lines) + "\n")
                out.flush()
                drawn = len(lines)
                chunk = os.read(fd, 4096).decode("utf-8", "ignore")
                if not chunk:
                    sys.exit(0)
                for tok in re.findall(r"\x1b\[[0-9;?]*[A-Za-z~]|\x1bO[A-Za-z]|\x1b|\r\n|.", chunk, re.S):
                    if typed is not None:
                        if tok in ("\r", "\n", "\r\n"):
                            result = ("text", typed.strip()) if typed.strip() else None
                            typed = typed if result else None
                        elif tok == "\x1b":
                            typed = None
                        elif tok in ("\x7f", "\x08"):
                            typed = typed[:-1] or None
                        elif tok.isprintable():
                            typed += tok
                    elif tok in ("\x1b[A", "\x1bOA"):
                        sel = (sel - 1) % len(rows)
                    elif tok in ("\x1b[B", "\x1bOB"):
                        sel = (sel + 1) % len(rows)
                    elif tok in ("\r", "\n", "\r\n", "\x1b[C", "\x1bOC"):
                        result = ("enter", sel)
                    elif tok in ("\x1b[D", "\x1bOD"):
                        result = ("left", sel)
                    elif tok == "\x1b":
                        result = ("esc", sel)
                    elif tok.isprintable() and not tok.isspace():
                        typed = tok
                    if result:
                        break
        except KeyboardInterrupt:
            print()
            sys.exit(0)
        finally:
            if drawn:
                out.write(f"\x1b[{drawn}A\r\x1b[J")
            out.write("\x1b[?25h")
            out.flush()
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        return result

    def browse() -> str | None:
        """Folder navigator from the Windows home (WSL) or ~; returns the chosen folder, None to go back."""
        m = re.match(r"/mnt/[a-z]/Users/[^/]+", cwd)
        here = m[0] if m else os.path.expanduser("~")
        if not m and is_wsl():  # ask Windows for the profile folder (cwd on C: because cmd.exe refuses UNC dirs)
            try:
                win = subprocess.run(["cmd.exe", "/c", "echo %USERPROFILE%"], cwd="/mnt/c", capture_output=True, text=True, timeout=15).stdout.strip()
                mapped = subprocess.run(["wslpath", "-u", win], capture_output=True, text=True, timeout=5).stdout.strip()
                here = mapped if win and "%" not in win and os.path.isdir(mapped) else here
            except (OSError, subprocess.TimeoutExpired):
                pass
        skip = {"appdata", "application data", "local settings", "cookies", "nethood", "printhood", "recent", "sendto",
                "start menu", "templates", "my documents", "documents and settings", "programdata", "windows",
                "$recycle.bin", "system volume information", "program files", "program files (x86)"}
        favourite = ("desktop", "documents", "downloads", "onedrive")
        profile = here
        while True:
            # the profile and its Desktop/Documents/Downloads/OneDrive hold everything the user owns: never a project
            big = here == profile or (os.path.dirname(here) == profile and os.path.basename(here).lower().startswith(favourite))
            try:
                names = [d.name for d in os.scandir(here) if d.is_dir() and not d.name.startswith((".", "$")) and d.name.lower() not in skip]
            except OSError:
                names = []
            names.sort(key=lambda n: (not n.lower().startswith(favourite), n.lower()))
            items = ([] if big else [("Use this folder", "use")]) + [(n + "/", n) for n in names] + [("New project folder here…", "new")]
            header = f"  {show_path(here)}"
            if big:
                header += "\n  Too big to work in: micro-cc would search all of it.\n  Open a folder, or make a new project folder here."
            kind, val = menu(header, [label for label, _ in items], "↑↓ move  → open  ← up  Enter choose  Esc back  or type a name")
            if kind == "esc":
                return None
            if kind == "left":
                here = os.path.dirname(here) if os.path.dirname(here) != here else here
            elif kind == "enter" and items[val][1] == "use":
                return here
            elif kind == "enter" and items[val][1] != "new":
                here = os.path.join(here, items[val][1])
            else:  # "New project folder here…" row, or free text: a path, an existing folder name, or a new name
                text = ask("  Name for the new folder: ") if kind == "enter" else val
                if not text:
                    continue
                if any(c in text for c in "/\\:~"):
                    try:
                        return confirm_create(normalize_path(text))
                    except ValueError as e:
                        print(f"  {e}")
                elif kind == "text" and text.lower() in {n.lower() for n in names}:
                    here = os.path.join(here, next(n for n in names if n.lower() == text.lower()))
                elif kind == "enter" or ask(f"  No folder called '{text}' here. Make it? [Y/n] ").lower() in ("", "y", "yes"):
                    path = os.path.join(here, text)
                    os.makedirs(path, exist_ok=True)
                    return path

    shown = [r for r in recent if r["path"] != cwd][:9]
    where = "your home folder" if at_home else "a system folder" if system else "a folder micro-cc hasn't used yet"
    header = f"micro-cc keeps one conversation per folder.\nYou're in {where}: {show_path(cwd)}"
    if system:
        header += "\nA system folder is slow to work in: micro-cc would search all of it."
    header += "\n\nWhere do you want to work?"
    width = max((len(os.path.basename(r["path"])) for r in shown), default=0)
    items = [] if (system or at_home) else [(f"{'Continue' if used_here else 'Start'} here", cwd)]  # a home or system folder is never a project
    items += [(f"{os.path.basename(r['path']).ljust(width)}  {ago(r['used']):>9}   {show_path(r['path'])}", r["path"]) for r in shown]
    items += [("Browse folders…", "")]
    while True:
        kind, val = menu(header, [label for label, _ in items], "↑↓ move  Enter choose  or type a new name / paste a path")
        if kind == "enter" and items[val][1]:
            return items[val][1]
        if kind == "enter":
            picked = browse()
            if picked:
                return picked
        elif kind == "text":
            if any(c in val for c in "/\\:~"):
                try:
                    return confirm_create(normalize_path(val))
                except ValueError as e:
                    print(f"  {e}")
            elif shown and not system:  # new projects sit next to the latest one
                return confirm_create(os.path.join(os.path.dirname(shown[0]["path"]), val))
            else:
                print("  Use Browse folders to choose where the new folder goes.")
