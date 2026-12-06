"""Message row components with caching, image support, and streaming text."""

import base64
import io
import time
from math import ceil

from rich.console import Console
from rich.text import Text
from PIL import Image as PILImage

from micro_cc import mods_
from micro_cc.tui_native.md_render_ import render_md, rich_theme
from micro_cc.utils import subagent_notice_, theme_store_
from micro_cc.tui_native.theme_ import _mix
from micro_cc.tui_native.text_ import _hex_fg
from micro_cc.tui_native.glyphs_ import glyph
from micro_cc.tui_native.cells_ import Grid
from micro_cc.tui_native.renderers_ import animating, canvas_pixels, render_msg, scene_lines
from micro_cc.tui_native.detect_images_ import (
    detect_capabilities, calculate_image_cell_size, encode_kitty,
    get_cell_dimensions, allocate_image_id, image_fallback, ImageDimensions,
    register_kitty_image_metadata,
)
_ANSI_PLAIN_CACHE_MISS = object()


def _render_to_lines(renderable, width: int) -> list[str]:
    """Flatten Rich renderable to ANSI lines; applies consistent theme at the choke point."""
    buf = io.StringIO()
    console = Console(
        file=buf,
        width=max(1, width),
        force_terminal=True,
        color_system="truecolor",
        highlight=False,
        soft_wrap=False,
        theme=rich_theme(),
    )
    console.print(renderable, end="")
    return buf.getvalue().split("\n")


class Image:
    """Re-encodes base64 image data as PNG and renders via Kitty protocol."""

    # Avoid transmitting unnecessary resolution; no terminal displays >500px.
    _MAX_DIMENSION_PX = 500
    # Cap display to 60 cells to prevent images from dominating the layout.
    _MAX_DISPLAY_WIDTH_CELLS = 60

    def __init__(self, base64_data: str):
        raw_bytes = base64.b64decode(base64_data)
        with PILImage.open(io.BytesIO(raw_bytes)) as img:
            img = img.convert("RGBA")
            if max(img.size) > self._MAX_DIMENSION_PX:
                scale = self._MAX_DIMENSION_PX / max(img.size)
                img = img.resize((round(img.width * scale), round(img.height * scale)), PILImage.LANCZOS)
            self.dims = ImageDimensions(*img.size)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            self.encoded_data = base64.b64encode(buf.getvalue()).decode("ascii")
        self.image_id = None

    def render(self, width: int) -> list[str]:
        caps = detect_capabilities()
        if not caps.images:
            return [image_fallback(self.dims)]  # "[Image: 800x600]"
        max_width = max(1, min(width - 2, self._MAX_DISPLAY_WIDTH_CELLS))
        cell_px = get_cell_dimensions()
        # Cap height to prevent tall images from balloons past viewport (cells taller than wide).
        max_height = max(1, ceil(max_width * cell_px.w / cell_px.h))
        size = calculate_image_cell_size(self.dims, max_width, max_height, cell_px)
        self.image_id = self.image_id or allocate_image_id()
        # Register pixel dimensions for partial-window cropping; not recoverable from escape sequence.
        register_kitty_image_metadata(self.image_id, self.dims.width, self.dims.height)
        seq = encode_kitty(self.encoded_data, size.columns, size.rows, self.image_id)
        return [seq] + [""] * (size.rows - 1)


class MessageRow:
    """One message = one component with per-width render caching."""

    def __init__(self, msg: dict):
        self._msg = msg
        self._cached_width: int | None = None
        self._cached_lines: list[str] | None = None
        self._cached_image: Image | None = None
        self._live = False  # last render was mid-animation: draw again next frame

    def _build(self):
        """Rich renderable for the msg via the renderer registry."""
        return render_msg(self._msg)

    def _render_image_result(self, width: int) -> list[str]:
        if self._cached_image is None:
            self._cached_image = Image(self._msg["result"]["data"])
        header = _render_to_lines(Text(f"{glyph('tool')} {self._msg['name']}", style="dim"), width)
        return header + self._cached_image.render(width)

    def render(self, width: int) -> list[str]:
        # Cache once per width; simple caching is the proven design for all row types.
        if self._cached_width == width and self._cached_lines is not None and not self._live:
            return self._cached_lines
        result = self._msg.get("result")
        if self._msg["type"] == "tool_call" and isinstance(result, dict) and result.get("type") == "image":
            lines = self._render_image_result(width)
        else:
            lines = None
            ok = self._msg["type"] == "tool_call" and result and not str(result).startswith("Error")
            if ok and self._msg.get("name") == "scene_":
                lines = scene_lines(self._msg, width)  # the model's frame program, run for this moment, on cells
            elif ok and self._msg.get("name") == "canvas_":
                lines = canvas_pixels(self._msg, width)  # real pixels where the terminal shows images
            if lines is None:
                lines = _render_to_lines(self._build(), width)
            self._live = self._msg.get("type") == "tool_call" and animating(self._msg)
        self._cached_width = width
        self._cached_lines = lines
        return lines

    def invalidate(self) -> None:
        self._cached_width = None
        self._cached_lines = None

    def invalidate_cache(self) -> None:
        """Force re-render; called when message content changes (tool result, toggle)."""
        self.invalidate()

    def update_msg(self, msg: dict) -> None:
        self._msg = msg
        self.invalidate_cache()

    def toggle_expanded(self) -> bool:
        t = self._msg.get("type")
        expandable = t == "approval" or (t == "tool_call" and self._msg.get("result") is not None) or (
            t in ("user", "user_queued") and any(n["result"] for n in (subagent_notice_.parse(self._msg["content"]) or {"notes": []})["notes"]))
        if expandable:
            self._msg["expanded"] = not self._msg.get("expanded", False)
            self.invalidate_cache()

            return True
        return False


class StreamingRow:
    """Streaming text/thinking block; append() buffers, reveal() paces what renders."""

    def __init__(self, mode: str = "text"):
        self._mode = mode  # "text" or "thinking"
        self._content = ""  # everything received
        self._shown = 0  # chars revealed so far
        # Lines up to the last "\n\n" are cached so a frame only lays out the tail paragraph.
        self._stable_len = 0
        self._stable_width: int | None = None
        self._stable_lines: list[str] = []
        self._cached_width: int | None = None
        self._cached_lines: list[str] | None = None

    def append(self, chunk: str) -> None:
        self._content += chunk

    def backlog(self) -> int:
        return len(self._content) - self._shown

    def reveal(self, n: int) -> int:
        """Show up to n more chars; returns how many were revealed."""
        k = min(n, self.backlog())
        if k > 0:
            self._shown += k
            self.invalidate()
        return k

    def _md_lines(self, text: str, width: int) -> list[str]:
        dim = self._mode == "thinking"
        boundary = text.rfind("\n\n")
        if boundary <= 0:
            return _render_to_lines(render_md(text, dim=dim), width)
        if boundary != self._stable_len or width != self._stable_width:
            self._stable_lines = _render_to_lines(render_md(text[:boundary], dim=dim), width)
            self._stable_len, self._stable_width = boundary, width
        return self._stable_lines + _render_to_lines(render_md(text[boundary:], dim=dim), width)

    def render(self, width: int) -> list[str]:
        if self._cached_width == width and self._cached_lines is not None:
            return self._cached_lines
        text = self._content[:self._shown]
        if not text:
            lines = []  # nothing revealed yet: take no space while an earlier row still types
        elif self._mode == "thinking":
            lines = _render_to_lines(Text(glyph("thinking"), style="dim italic"), width)[:1] + self._md_lines(text, width)
        else:
            lines = self._md_lines(text, width)
        self._cached_width = width
        self._cached_lines = lines
        return lines

    def invalidate(self) -> None:
        self._cached_width = None
        self._cached_lines = None

    def get_content(self) -> str:
        return self._content


class RichStatic:
    """Cached Rich markup renderer for banner/statusbar/hint lines; named ones are mod-hookable."""

    def __init__(self, content: str = "", single_line: bool = False, max_lines: int | None = None,
                 name: str | None = None):
        """single_line=True enforces 1 row for status/hint lines; max_lines caps multi-line content."""
        self._content = content
        self._single_line = single_line
        self._max_lines = max_lines
        self._name = name
        self._cached_width: int | None = None
        self._cached_lines: list[str] | None = None
        self._cached_gen: int | None = None

    def update(self, content: str) -> None:
        if content == self._content:
            return
        self._content = content
        self.invalidate()

    def render(self, width: int) -> list[str]:
        hooked = self._name is not None and mods_.has("render", component=self._name)
        gen = mods_.generation() if hooked else None
        if self._cached_width == width and self._cached_lines is not None and self._cached_gen == gen:
            return self._cached_lines
        content = mods_.render_markup(self._name, self._content, width) if hooked else self._content
        lines = []
        if isinstance(content, Grid):  # a mod drew this component on cells
            lines = content.to_lines()[:1 if self._single_line else self._max_lines]
        elif content:
            renderable = Text.from_markup(content)
            if self._single_line:
                renderable.no_wrap = True
                renderable.overflow = "ellipsis"
            lines = _render_to_lines(renderable, width)
            if self._single_line and len(lines) > 1:
                lines = lines[:1]  # belt-and-braces — Rich's own no_wrap should already guarantee this
            elif self._max_lines is not None and len(lines) > self._max_lines:
                lines = lines[: self._max_lines]
                lines[-1] = lines[-1] + " …"
        self._cached_width = width
        self._cached_lines = lines
        self._cached_gen = gen
        return lines

    def invalidate(self) -> None:
        self._cached_width = None
        self._cached_lines = None


class HRule:
    """Full-width horizontal divider; dim by default for quiet structure."""

    def __init__(self, char: str | None = None, dim: bool = True):
        self._char = char or glyph("rule")
        self._dim = dim
        self.color = ""   # "#rrggbb" while highlighted; "" = default
        self.label = ""   # text over the line's right end while highlighted
        self.solid = False  # highlighted as one steady colour instead of the sweeping band

    def render(self, width: int) -> list[str]:
        line = self._char * max(0, width)
        if self.label and width > len(self.label) + 4:
            left = width - len(self.label) - 2  # right-aligned, two rule chars after it
            line = line[:left] + self.label + line[left + len(self.label):]
        if self.color and self.solid:  # a question is waiting: one steady accent line
            return [_hex_fg(self.color) + line + "\x1b[0m"]
        if self.color:  # listening: a bright band sweeps along the rule (redrawn by the busy-turn render loop)
            band = 8
            pos = int(time.monotonic() / 0.02) % (width + 2 * band) - band
            dim = theme_store_.get("banner_dim")
            return ["".join(_hex_fg(_mix(dim, self.color, max(0, 1 - abs(i - pos) / band))) + ch
                            for i, ch in enumerate(line)) + "\x1b[0m"]
        return [f"\x1b[2m{line}\x1b[0m" if self._dim else line]

    def invalidate(self) -> None:
        pass
