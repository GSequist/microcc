from dotenv import load_dotenv
from PIL import Image
import base64
import ctypes
import hashlib
import os
from pathlib import Path
import io
import sys
import warnings


load_dotenv(os.path.expanduser("~/.micro-cc/.env"))
load_dotenv()


def write_env(values: dict, drop: list = ()):
    """Upsert `values` into ~/.micro-cc/.env and os.environ; lines for `drop` keys are removed, others kept."""
    for key in drop:
        os.environ.pop(key, None)  # clear this session's env, not just the file
    os.environ.update(values)

    env_path = os.path.expanduser("~/.micro-cc/.env")
    kept = []
    if os.path.isfile(env_path):
        for line in open(env_path).read().splitlines():
            name = line.removeprefix("export ").split("=", 1)[0].strip()
            if name not in values and name not in drop:
                kept.append(line)

    # Owner-only from the first byte, swapped in atomically so no reader sees a half-written file.
    tmp = f"{env_path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            for line in kept:
                f.write(f"{line}\n")
            for k, v in values.items():
                f.write(f"{k}={v}\n")
        os.replace(tmp, env_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def apply_login(values: dict, provider: str):
    """Write `provider`'s keys, clear the other providers' keys, and pin it as the active provider."""
    from micro_cc.models.providers import PROVIDER_ENV, routing_env_keys
    write_env({**values, PROVIDER_ENV: provider}, drop=routing_env_keys())


def apply_project_keys(project_dir: str, values: dict):
    """Upsert secrets into project .env (sourced fresh per bash call); re-entered names replace the old line."""
    values = {k: v for k, v in values.items() if v}
    if not values:
        return

    env_path = os.path.join(project_dir, ".env")
    kept = []
    if os.path.isfile(env_path):
        for line in open(env_path).read().splitlines():
            name = line.removeprefix("export ").split("=", 1)[0].strip()
            if name not in values:
                kept.append(line)
    with open(env_path, "w") as f:
        f.write("".join(f"{line}\n" for line in kept))
        for k, v in values.items():
            f.write(f"{k}={v}\n")

    gitignore_path = os.path.join(project_dir, ".gitignore")
    existing_lines = []
    if os.path.isfile(gitignore_path):
        existing_lines = open(gitignore_path).read().splitlines()
    if ".env" not in existing_lines:
        with open(gitignore_path, "a") as f:
            f.write(".env\n")


############################################################################################################


def project_hash(project_dir: str) -> str:
    """Stable hash for project path (doesn't leak path in folder names)."""
    normalized = os.path.abspath(os.path.expanduser(project_dir))
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]

############################################################################################################
##dirs

WORK_FOLDER = os.path.join(os.getcwd(), "workspace/")

############################################################################################################


_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _extract_one_leading_image_path(text: str):
    """Extract quoted/escaped leading image path from text."""
    stripped = text.strip()
    if not stripped:
        return text, None

    if stripped[0] in "'\"":
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end == -1:
            return text, None
        candidate, remainder = stripped[1:end], stripped[end + 1:].strip()
    else:
        i, n, raw = 0, len(stripped), []  # Parse backslash-escaped spaces only
        while i < n:
            if stripped[i] == "\\" and i + 1 < n and stripped[i + 1] == " ":
                raw.append(" ")
                i += 2
            elif stripped[i] in (" ", "\t"):
                break
            else:
                raw.append(stripped[i])
                i += 1
        candidate, remainder = "".join(raw), stripped[i:].strip()

    candidate = os.path.expanduser(candidate)
    if candidate.lower().endswith(_IMAGE_EXTENSIONS) and os.path.isfile(candidate):
        return remainder, candidate
    return text, None


def extract_image_paths(text: str):
    """Extract leading image paths; return (remaining_text, paths)."""
    paths = []
    remaining = text
    while True:
        candidate_remaining, path = _extract_one_leading_image_path(remaining)
        if path is None:
            break
        paths.append(path)
        remaining = candidate_remaining
    return (remaining if paths else text), paths


def read_clipboard_image() -> str | None:
    """Save the clipboard image as a PNG under ~/.micro-cc/cache/pastes; return its path, or None."""
    import subprocess, sys, time
    dest_dir = os.path.expanduser("~/.micro-cc/cache/pastes")
    os.makedirs(dest_dir, exist_ok=True)
    for old in sorted(os.listdir(dest_dir))[:-50]:  # keep the 50 newest
        os.remove(os.path.join(dest_dir, old))
    path = os.path.join(dest_dir, f"clip-{int(time.time() * 1000)}.png")
    if sys.platform == "darwin":
        script = [
            "set d to (the clipboard as «class PNGf»)",
            f'set f to open for access POSIX file "{path}" with write permission',
            "set eof f to 0", "write d to f", "close access f",
        ]
        cmds = [["osascript", *[x for line in script for x in ("-e", line)]]]
    elif sys.platform == "win32":
        ps = f"$i=Get-Clipboard -Format Image; if($i){{$i.Save('{path}')}}"
        cmds = [["powershell", "-NoProfile", "-Command", ps]]
    else:
        cmds = [["wl-paste", "-t", "image/png"], ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]]
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if sys.platform in ("darwin", "win32"):
            ok = r.returncode == 0 and os.path.isfile(path) and os.path.getsize(path) > 0
        else:
            ok = r.returncode == 0 and r.stdout[:8] == b"\x89PNG\r\n\x1a\n"
            if ok:
                open(path, "wb").write(r.stdout)
        if ok:
            return path
    if os.path.isfile(path):
        os.remove(path)
    return None


_HISTORY_IMAGE_MAX_DIMENSION = 2000   # reasonable default for max image dimension in history
_HISTORY_IMAGE_MAX_BASE64_BYTES = int(4.5 * 1024 * 1024)   # headroom under Anthropic's 5MB inline-image limit


def resize_image_for_history_(base64_data: str) -> str:
    """Resize image to fit pixel/byte limits for history."""
    raw_bytes = base64.b64decode(base64_data)
    with Image.open(io.BytesIO(raw_bytes)) as img:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            img = img.convert("RGB")
        if max(img.size) > _HISTORY_IMAGE_MAX_DIMENSION:
            scale = _HISTORY_IMAGE_MAX_DIMENSION / max(img.size)
            img = img.resize(
                (round(img.width * scale), round(img.height * scale)), Image.LANCZOS
            )
        for quality in (80, 60, 40):
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=quality)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            if len(encoded) <= _HISTORY_IMAGE_MAX_BASE64_BYTES:
                return encoded
        img = img.resize((img.width // 2, img.height // 2), Image.LANCZOS)  # Over budget: shrink and accept
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=40)
        return base64.b64encode(buffer.getvalue()).decode("ascii")


def sanitize_and_encode_image_(img_data):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            if isinstance(img_data, str) and os.path.exists(img_data):
                with Image.open(img_data) as img:
                    img = img.convert("RGB")
                    buffer = io.BytesIO()
                    img.save(buffer, format="JPEG")
                    return base64.b64encode(buffer.getvalue()).decode("utf-8")
            else:
                with Image.open(io.BytesIO(img_data)) as img:
                    img = img.convert("RGB")
                    buffer = io.BytesIO()
                    img.save(buffer, format="JPEG")
                    return base64.b64encode(buffer.getvalue()).decode("utf-8")
    except Exception:  # Silent drop: can run in alt screen
        return None

#################################


def ollama_daemon_up(base_url: str = None) -> bool:
    """Check if Ollama daemon is responding."""
    import urllib.request

    base_url = base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    tags_url = base_url.rstrip("/").removesuffix("/v1") + "/api/tags"
    try:
        urllib.request.urlopen(tags_url, timeout=2)
        return True
    except Exception:
        return False


def start_ollama_daemon(timeout: float = 10.0) -> bool:
    """Start Ollama via brew and wait until ready."""
    import subprocess
    import time

    try:
        subprocess.run(
            ["brew", "services", "start", "ollama"],
            capture_output=True, timeout=15,
        )
    except Exception:
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ollama_daemon_up():
            return True
        time.sleep(0.5)
    return False


def check_ollama(model: str, base_url: str = None, cloud: bool = False) -> str:
    """Validate an Ollama model tag against the local daemon, or Ollama Cloud's public list (empty string = ok)."""
    import urllib.request
    import json as _json

    if not model:
        return "Enter a model tag, e.g. " + ("gpt-oss:120b" if cloud else "qwen3:14b")

    base_url = "https://ollama.com/v1" if cloud else base_url or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    tags_url = base_url.rstrip("/").removesuffix("/v1") + "/api/tags"

    try:
        with urllib.request.urlopen(tags_url, timeout=5 if cloud else 2) as resp:
            data = _json.loads(resp.read())
    except Exception:
        if cloud:
            return "Couldn't reach ollama.com to verify the model — check your connection and retry"
        return (
            f"Ollama daemon not reachable at {base_url}. "
            f"Run: brew install ollama && brew services start ollama, then: ollama pull {model}"
        )

    models = {m.get("name", ""): m for m in data.get("models", [])}
    if ":" not in model:
        model += ":latest"  # Ollama resolves a bare name to :latest
    if cloud:
        if model not in models:
            return f"Model '{model}' not on Ollama Cloud (drop any :cloud suffix) — browse ollama.com/search?c=cloud"
        if "tools" not in models[model].get("capabilities", ["tools"]):
            return f"Model '{model}' has no tool calling on Ollama Cloud — pick one tagged 'tools'"
        return ""
    if model not in models:
        pulled = ", ".join(models) if models else "none"
        return f"Model '{model}' not pulled — run: ollama pull {model}  (pulled: {pulled})"

    return ""


def check_openrouter(model: str, base_url: str = None) -> str:
    """Validate model on OpenRouter (empty string = ok)."""
    import urllib.request
    import json as _json

    if not model:
        return "Enter a model slug, author/name — e.g. qwen/qwen3-235b-a22b-thinking-2507"

    base_url = (base_url or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")).rstrip("/")

    try:
        with urllib.request.urlopen(f"{base_url}/models", timeout=5) as resp:
            data = _json.loads(resp.read())
    except Exception:
        return f"Couldn't reach OpenRouter at {base_url} to verify the model — check your connection and retry"

    ids = {m.get("id", "") for m in data.get("data", [])}
    if model not in ids:
        return f"Model '{model}' not found on OpenRouter — browse exact slugs at openrouter.ai/models"

    return ""


def inject_dirs() -> list[Path]:
    """headless --inject folders (tools/ hooks/ skills/ mcps/ CLAUDE.md), read on top of ~/.micro-cc; subagents inherit them."""
    return [Path(d) for d in os.environ.get("MICROCC_INJECT", "").split(os.pathsep) if d]


def hide_process_env() -> None:
    """Linux: other processes of this user (the model's shell) can't read our keys from /proc/<pid>/environ or our memory.
    Ends at exec, so every process that holds keys calls it for itself."""
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE


def frozen() -> bool:
    """MICROCC_FROZEN, set by cron: tools, hooks and injected mcps stay as they were at start, and the project's own mcps/ is ignored, so a run
    can't edit its way around its hooks or into this process."""
    return os.environ.get("MICROCC_FROZEN") == "1"
