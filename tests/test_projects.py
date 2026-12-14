"""Project folders: path normalisation, recent list, launch picker, /open fallback.

Plain script, no pytest needed — run directly:
    python tests/test_projects.py
Exit 0 = all held. Uses a fake HOME; never touches the real ~/.micro-cc.
"""

import builtins
import contextlib
import io
import os
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from micro_cc.utils import projects_  # noqa: E402


class _Tty(io.StringIO):
    def isatty(self):
        return True


@contextlib.contextmanager
def _printing():
    """The real print for the call: importing start_live_tui_ (any test of the TUI does) mutes builtins.print process-wide."""
    mod = sys.modules.get("micro_cc.start_live_tui_")
    muted, builtins.print = builtins.print, getattr(mod, "_real_print", builtins.print)
    try:
        yield
    finally:
        builtins.print = muted


def _fail(msg):
    sys.stderr.write(f"FAIL: {msg}\n")
    sys.exit(1)


def _check(got, want, what):
    if got != want:
        _fail(f"{what}: got {got!r}, want {want!r}")


def _make_project(home: str, path: str, used: float) -> None:
    """A store the way msg_store_ leaves it: project_path.txt + messages.jsonl."""
    os.makedirs(path, exist_ok=True)
    store = os.path.join(home, ".micro-cc", "projects", f"{os.path.basename(path)}_{abs(hash(path)):x}")
    os.makedirs(store, exist_ok=True)
    with open(os.path.join(store, "project_path.txt"), "w") as f:
        f.write(path)
    with open(os.path.join(store, "messages.jsonl"), "w") as f:
        f.write("{}\n")
    os.utime(os.path.join(store, "messages.jsonl"), (used, used))


def _pick(stdin_text: str, cwd: str) -> tuple[str, str]:
    """resolve_launch_dir(None) as a terminal user in cwd typing stdin_text; returns (choice, screen)."""
    old = sys.stdin, sys.stdout, os.getcwd()
    sys.stdin, sys.stdout = _Tty(stdin_text), _Tty()
    os.chdir(cwd)
    try:
        with _printing():
            got = projects_.resolve_launch_dir(None)
        screen = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = old[0], old[1]
        os.chdir(old[2])
    return got, screen


def _arrows(keys: bytes, cwd: str) -> str:
    """resolve_launch_dir(None) on a real pty with keys already typed; returns the choice."""
    import pty
    master, slave = pty.openpty()
    os.write(master, keys)
    old = sys.stdin, sys.stdout, os.getcwd()
    sys.stdin, sys.stdout = os.fdopen(os.dup(slave), "r"), os.fdopen(os.dup(slave), "w")
    os.chdir(cwd)
    try:
        with _printing():
            return projects_.resolve_launch_dir(None)
    finally:
        sys.stdin.close(), sys.stdout.close()
        sys.stdin, sys.stdout = old[0], old[1]
        os.chdir(old[2])
        os.close(master), os.close(slave)


def test_normalize():
    _check(projects_.normalize_path('"/a/b c"'), "/a/b c", "double quotes")
    _check(projects_.normalize_path("'/a/b'  "), "/a/b", "single quotes + space")
    _check(projects_.normalize_path("/a/My\\ Folder"), "/a/My Folder", "shell-escaped drag-drop")
    _check(projects_.normalize_path("~/x"), os.path.join(os.path.expanduser("~"), "x"), "tilde")
    real_wsl, real_run = projects_.is_wsl, projects_.subprocess.run
    projects_.is_wsl = lambda: True
    def no_wslpath(*a, **k):
        raise OSError("no wslpath")
    projects_.subprocess.run = no_wslpath
    try:
        _check(projects_.normalize_path('"C:\\Users\\Jo Doe\\Deals"'), "/mnt/c/Users/Jo Doe/Deals", "windows path by hand")
        _check(projects_.normalize_path("D:\\"), "/mnt/d", "drive root")
        try:
            projects_.normalize_path("C:UsersJoDeals")
            _fail("bash-mangled C:UsersJoDeals should be refused, not mapped to /mnt/c/UsersJoDeals")
        except ValueError:
            pass
    finally:
        projects_.is_wsl, projects_.subprocess.run = real_wsl, real_run
    if not projects_.is_wsl():  # outside WSL a C:\ path is left alone (just made absolute)
        _check(projects_.normalize_path("C:\\x").endswith("C:\\x"), True, "windows path off WSL untouched")


def test_recent_and_picker():
    base = tempfile.mkdtemp(dir=REPO, prefix=".test_projects_")  # not under /tmp: recent_projects skips scratch dirs
    try:
        _recent_and_picker(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _recent_and_picker(base: str):
    home = os.path.join(base, "home")
    deals = os.path.join(base, "Documents", "deals")
    a, b, gone = os.path.join(deals, "alpha"), os.path.join(deals, "beta"), os.path.join(deals, "gone")
    now = time.time()
    _make_project(home, a, now - 7200)
    _make_project(home, b, now - 60)
    _make_project(home, gone, now)
    shutil.rmtree(gone)
    os.makedirs(os.path.join(home, ".micro-cc", "projects", "empty_00"))  # store without a conversation
    with open(os.path.join(home, ".micro-cc", "projects", "empty_00", "project_path.txt"), "w") as f:
        f.write(deals)
    fresh = os.path.join(base, "fresh")
    os.makedirs(fresh)

    old_home, real_wsl = os.environ.get("HOME"), projects_.is_wsl
    os.environ["HOME"] = home
    projects_.is_wsl = lambda: False  # navigation runs from the fake HOME; the WSL profile lookup is test_browse_wsl_profile
    try:
        _check([r["path"] for r in projects_.recent_projects()], [b, a], "recent: newest first, missing/empty skipped")

        _check(projects_.resolve_launch_dir(a), a, "explicit existing folder")
        _check(projects_.resolve_launch_dir(f'"{a}"'), a, "explicit quoted folder")

        # cwd with history: no picker, old behaviour
        got, screen = _pick("", a)
        _check((got, screen), (a, ""), "cwd with history opens straight")

        # fresh cwd (numbered fallback, stdin is not a real tty): rows are Start here, beta, alpha, Browse
        got, screen = _pick("\n", fresh)
        _check(got, fresh, "Enter = start here")
        if "beta" not in screen or "alpha" not in screen or screen.index("beta") > screen.index("alpha"):
            _fail(f"picker should list beta then alpha:\n{screen}")
        _check(_pick("3\n", fresh)[0], a, "number picks a recent project")
        _check(_pick("9\n2\n", fresh)[0], b, "out-of-range number re-asks")

        got = _pick("q3 review\n\n", fresh)[0]
        _check((got, os.path.isdir(got)), (os.path.join(deals, "q3 review"), True), "name makes a sibling of the latest project")

        target = os.path.join(base, "pasted", "x")
        got = _pick(f'"{target}"\ny\n', fresh)[0]
        _check((got, os.path.isdir(target)), (target, True), "pasted missing path, confirmed, is created")

        # real arrow keys through a pty: down, down, Enter = alpha; typed path + Enter
        _check(_arrows(b"\x1b[B\x1b[B\r", fresh), a, "arrows: down down Enter picks alpha")
        _check(_arrows(f"{b}\r".encode(), fresh), b, "arrows: typing a path then Enter opens it")

        # home folder: always offered, never a project itself; Enter = most recent project
        os.makedirs(home, exist_ok=True)
        got, screen = _pick("\n", home)
        _check(got, b, "home: Enter continues the most recent project")
        if "home folder" not in screen or "Start here" in screen or "beta" not in screen:
            _fail(f"home: picker should list projects, not offer home itself:\n{screen}")
        _make_project(home, home, now)
        _check(_pick("2\n", home)[0], a, "home with history: 2 = second most recent project")
        if f"   {home}\n" in screen or "Continue here" in screen:
            _fail(f"home itself must not be a choice:\n{screen}")

        # browser (rows at home: Desktop/ Documents/ Zeta/ New): Browse is row 3 of beta, alpha, Browse
        for d in ("Zeta", "Documents", "Desktop", ".hidden"):
            os.makedirs(os.path.join(home, d), exist_ok=True)
        os.makedirs(os.path.join(home, "Documents", "Deals"), exist_ok=True)
        got, screen = _pick("3\n2\n1\n\n", home)
        _check(got, os.path.join(home, "Documents", "Deals"), "browse: Documents, Deals, Enter picks it")
        first = screen[screen.index("Desktop/"):]
        if not first.index("Desktop/") < first.index("Documents/") < first.index("Zeta/") or ".hidden" in first:
            _fail(f"browser should list Desktop, Documents, then the rest, no dot folders:\n{first}")
        _check(_pick("3\n2\nu\n3\n\n", home)[0], os.path.join(home, "Zeta"), "browse: u goes back up")
        got = _pick("3\n2\n2\nQ3 review\n", home)[0]
        _check((got, os.path.isdir(got)), (os.path.join(home, "Documents", "Q3 review"), True), "browse: New folder row asks a name")
        _check(_pick("3\nq\n\n", home)[0], b, "browse: q returns to the picker")
        _check(_pick("3\nnope\nn\nq\n\n", home)[0], b, "browse: unknown name asks first, 'n' declines")
        if os.path.exists(os.path.join(home, "nope")):
            _fail("declined folder must not be created")
        got, screen = _pick("3\n2\n\n1\n\n", home)
        _check(got, os.path.join(home, "Documents", "Deals"), "browse: Enter in Documents does not pick it, it opens the highlighted folder")
        if "Too big" not in screen or "Use this folder" in screen[screen.index("Too big"):screen.index("Deals/")]:
            _fail(f"Documents must say why and not offer 'Use this folder':\n{screen}")

        # system folders (admin PowerShell lands in C:\Windows\System32): picker shows, explains, never starts there
        got, screen = _pick("4\n3\n\n", "/")  # rows: home, beta, alpha, Browse
        _check((got, "Start here" in screen, "system folder" in screen, "slow" in screen), (os.path.join(home, "Zeta"), False, True, True),
               "root: system-folder picker explains, no start-here, browser opens at the profile")

        # not a terminal (scripts, CI): never prompt
        _check(projects_.resolve_launch_dir(None) == os.getcwd(), True, "non-interactive keeps cwd")
    finally:
        projects_.is_wsl = real_wsl
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home


def test_browse_wsl_profile():
    """Real WSL only: Browse opens at the Windows profile (cmd.exe %USERPROFILE%), not at HOME."""
    if not projects_.is_wsl():
        return
    import subprocess
    win = subprocess.run(["cmd.exe", "/c", "echo %USERPROFILE%"], cwd="/mnt/c", capture_output=True, text=True, timeout=15).stdout.strip()
    base = tempfile.mkdtemp(dir=REPO, prefix=".test_projects_")
    home, proj = os.path.join(base, "home"), os.path.join(base, "proj")
    os.makedirs(home)
    _make_project(home, proj, time.time())
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:  # at home the picker always shows: rows are proj, Browse; q backs out, Enter continues proj
        got, screen = _pick("2\nq\n\n", home)
        _check(got, proj, "browse under WSL: q returns to the picker")
        if not win or "%" in win or win not in screen:
            _fail(f"browse under WSL should open at the Windows profile {win!r}, not HOME:\n{screen}")
    finally:
        shutil.rmtree(base, ignore_errors=True)
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home


def test_open_headless():
    if sys.platform == "darwin" or projects_.is_wsl():
        return
    saved = {k: os.environ.pop(k, None) for k in ("DISPLAY", "WAYLAND_DISPLAY")}
    try:
        msg = projects_.open_folder("/some/where")
        if "/some/where" not in msg or "no file manager" not in msg:
            _fail(f"headless /open should name the folder: {msg!r}")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


if __name__ == "__main__":
    test_normalize()
    test_recent_and_picker()
    test_browse_wsl_profile()
    test_open_headless()
    print("ok")
