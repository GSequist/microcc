import asyncio
from urllib.request import Request, urlopen
import json
import os


def _is_source_checkout():
    """True when running from a source tree (editable install or PYTHONPATH), not site-packages."""
    this_file = os.path.abspath(__file__)
    return "site-packages" not in this_file and "dist-packages" not in this_file


def _version_tuple(v):
    parts = []
    for p in v.split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


async def check_and_update(app, current_version) -> str | None:
    """Check PyPI off the UI path; records a newer version for the /update notice and returns it ("" none, None
    unreachable). Never installs. Runs at startup and again from /update, so a session open for days sees releases."""

    if _is_source_checkout():
        return ""

    def _fetch_latest():
        # The simple index revalidates like pip does; /pypi/<name>/json is CDN-cached 15 min and ignores no-cache.
        req = Request("https://pypi.org/simple/micro-cc/", headers={
            "Accept": "application/vnd.pypi.simple.v1+json", "Cache-Control": "max-age=0"})
        versions = [v for v in json.loads(urlopen(req, timeout=5).read()).get("versions", []) if v.replace(".", "").isdigit()]
        return max(versions, key=_version_tuple, default="")

    try:
        latest = await asyncio.to_thread(_fetch_latest)
    except Exception:
        return None  # offline or PyPI unreachable

    # Strict >: PyPI JSON can lag a fresh publish; a stale read must not look like a downgrade.
    if not latest or _version_tuple(latest) <= _version_tuple(current_version):
        return ""

    app._update_available = latest
    app._static_hint_text()
    return latest
