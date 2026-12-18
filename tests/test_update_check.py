"""/update in a long-open session: asks PyPI itself instead of trusting the startup check.

Plain script: python tests/test_update_check.py — exit 0 = all held. No network, no install.
"""

import asyncio
import io
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from micro_cc.tui_native import screen_cmds_, self_update_  # noqa: E402


class _App:
    def __init__(self):
        self._update_available = None
        self.flashes = []
        self.prompt = type("P", (), {"clear": lambda s: None})()

    def _flash_status(self, text, seconds=3.0):
        self.flashes.append(text)

    def _static_hint_text(self):
        pass


def _fail(msg):
    sys.stderr.write(f"FAIL: {msg}\n")
    sys.exit(1)


def _run(pypi_version, source=False):
    """cmd_update with PyPI serving pypi_version (None = offline); returns (app, version _run_update got or None)."""
    ran = []

    async def fake_run_update(app):
        ran.append(app._update_available)

    def fake_urlopen(req, timeout=0):
        if pypi_version is None:
            raise OSError("offline")
        body = {"versions": ["0.0.1", pypi_version, "0.0.2", "9.9.9rc1"]} if "simple" in req.full_url else {"info": {"version": "0.0.1"}}
        return io.BytesIO(json.dumps(body).encode())

    saved = screen_cmds_._run_update, self_update_.urlopen, self_update_._is_source_checkout
    screen_cmds_._run_update, self_update_.urlopen = fake_run_update, fake_urlopen
    self_update_._is_source_checkout = lambda: source
    try:
        app = _App()
        asyncio.run(screen_cmds_.cmd_update(app))
    finally:
        screen_cmds_._run_update, self_update_.urlopen, self_update_._is_source_checkout = saved
    return app, (ran[0] if ran else None)


if __name__ == "__main__":
    app, got = _run("999.0.0")
    if got != "999.0.0":
        _fail(f"a release published after startup must be installed by /update, got {got!r} flashes={app.flashes}")

    app, got = _run("0.0.1")
    if got is not None or not any("already on the latest" in f for f in app.flashes):
        _fail(f"older PyPI version: no install, 'already on the latest' — got {got!r} {app.flashes}")

    app, got = _run(None)
    if got is not None or not any("couldn't reach PyPI" in f for f in app.flashes):
        _fail(f"offline must say so, not claim latest — got {got!r} {app.flashes}")

    app, got = _run("999.0.0", source=True)
    if got is not None or not any("source checkout" in f for f in app.flashes):
        _fail(f"source checkout must point at git pull + /reload — got {got!r} {app.flashes}")
    print("ok")
