"""Animated banner: typed + shimmering tagline, with stacked scene layers behind the logo (see banner_scenes_)."""

import time

from rich.text import Span, Text

from micro_cc import mods_
from micro_cc.tui_native import banner_scenes_
from micro_cc.tui_native.cells_ import Grid
from micro_cc.tui_native.message_row_ import _render_to_lines
from micro_cc.tui_native.theme_ import _mix
from micro_cc.utils import banner_, settings_store_, theme_store_

FRAME_S = 0.1  # tagline clock and the slowest fx tick; scenes may ask for more frames
TAGLINE = "Knowledge work is, by extension, a coding problem."
TYPE_S = 0.035  # per-char typing speed of the tagline intro
BAND = 6  # shimmer band half-width, chars
PAUSE = 50  # ticks of calm between shimmer sweeps
MOD_SCENE_FPS = 30


class AnimatedBanner:
    """Drop-in for RichStatic(name="banner"); a mod hooking render(component="banner") owns it and turns fx off."""

    def __init__(self, content: str, hue: str):
        self._content = content
        self._hue = hue
        self._layers = banner_scenes_.layers(settings_store_.get_setting("banner_season"))
        self._state: dict[str, dict] = {}  # per-layer scene state, kept across frames
        self._start = self._last = time.monotonic()
        self._tick = 0
        self._base: list[Text] = []
        self._base_key: tuple[int, int] | None = None
        self._shown: object = None
        self._hooked = False
        self._key: tuple[int, int, int] | None = None
        self._lines: list[str] = []

    @property
    def frame_s(self) -> float:
        fps = [banner_scenes_.SCENES[n][1] if n in banner_scenes_.SCENES else MOD_SCENE_FPS for n, _ in self._layers]
        return 1 / max(fps) if fps else FRAME_S

    def update(self, content: str, hue: str | None = None) -> None:
        self._content = content
        self._hue = hue or self._hue
        self._state = {}  # respawn with new theme colors
        self.invalidate()

    def invalidate(self) -> None:
        self._base_key = None
        self._key = None

    def step(self) -> bool:
        """Advance one fx tick; True if the banner looks different now."""
        if mods_.has("render", component="banner"):
            return False  # a mod owns the banner: no fx, no repaints
        self._tick += 1
        playing = any(not self._state.get(n, {}).get("done") for n, _ in self._layers)
        return playing or self._tagline_moving()  # all layers played out and the tagline still: no repaints

    def _fx_tick(self) -> int:
        """Tagline clock in FRAME_S steps, whatever rate the banner is stepped at."""
        return int((time.monotonic() - self._start) / FRAME_S)

    def _tagline_moving(self) -> bool:
        if time.monotonic() - self._start < len(TAGLINE) * TYPE_S + 2.5:
            return True  # typing + cursor blink
        return self._fx_tick() % (len(TAGLINE) + 2 * BAND + PAUSE) < len(TAGLINE) + 2 * BAND + 1

    def render(self, width: int) -> list[str]:
        gen = mods_.generation()
        if self._key == (width, gen, self._tick):
            return self._lines
        if self._base_key != (width, gen):
            hooked = mods_.has("render", component="banner")
            content = self._content if width >= banner_.FULL_W else banner_.compact(self._hue, theme_store_.get("banner_dim"), width)
            markup = mods_.render_markup("banner", content, width) if hooked else content
            if markup != self._shown:
                self._shown, self._state = markup, {}  # another layout: scenes that measured the old logo start over
            if isinstance(markup, Grid):  # a mod drew the whole banner on cells
                markup = "\n".join(Text.from_ansi(line).markup for line in markup.to_lines())
            self._base = Text.from_markup(markup).split("\n", allow_blank=True) if markup else []
            self._base_key = (width, gen)
            self._hooked = hooked
        if not self._base:
            self._lines = []
        elif self._hooked:
            self._lines = _render_to_lines(Text("\n").join(self._base), width)  # mod output, untouched
        else:
            self._lines = _render_to_lines(Text("\n").join(self._paint()), width)
            if self._layers:
                self._lines = self._compose(width, self._lines)
        self._key = (width, gen, self._tick)
        return self._lines

    def _paint(self) -> list[Text]:
        """Base lines with the tagline fx applied."""
        out = []
        for line in self._base:
            chars, spans = list(line.plain), list(line.spans)
            at = line.plain.find(TAGLINE)
            if at >= 0:
                self._tagline(chars, spans, at)
            out.append(Text("".join(chars), style=line.style, spans=spans))
        return out

    def _compose(self, width: int, base: list[str]) -> list[str]:
        """Run every layer behind the logo; the logo and a one-cell halo around its text stay clear."""
        rows = len(base)
        logo = Grid(width, rows)
        logo.blit((0, 0, width, rows), base)
        now = time.monotonic()
        dt, self._last = min(0.1, now - self._last), now
        logo_w = max((len(logo.row_text(y).rstrip()) for y in range(rows)), default=0)
        free = (logo_w + 3, 0, max(0, width - logo_w - 3), rows)
        g, px = Grid(width, rows), [[None] * width for _ in range(2 * rows)]
        e = {"width": width, "rows": rows, "t": now - self._start, "dt": dt, "hue": self._hue,
             "colors": list(theme_store_.get("banner_colors")), "bg": theme_store_.get("bg"), "fg": theme_store_.get("fg"),
             "text": logo, "logo": (0, 0, logo_w, rows), "free": free}
        for name, times in self._layers:
            e["state"], e["times"] = self._state.setdefault(name, {}), times
            if name in banner_scenes_.SCENES:
                banner_scenes_.SCENES[name][0](g, px, e)
            elif mods_.has("banner_scene", name=name):
                mods_.banner_scene(name, {**e, "grid": g, "px": px})
        g.pixels(0, 0, px, under=True)
        for r in range(rows):
            text, row_c, row_s = logo.ch[r], g.ch[r], g.st[r]
            for c in range(width):
                if text[c] != " ":
                    row_c[c], row_s[c] = text[c], logo.st[r][c]
                elif (c and text[c - 1] != " ") or (c + 1 < width and text[c + 1] != " "):
                    row_c[c], row_s[c] = " ", 0  # halo: nothing glues onto a word
        return g.to_lines()

    def _tagline(self, chars: list[str], spans: list[Span], at: int) -> None:
        """Typewriter intro with a blinking cursor, then a hue band sweeps across every so often."""
        n = len(TAGLINE)
        elapsed = time.monotonic() - self._start
        typed = min(n, int(elapsed / TYPE_S))
        for i in range(typed, n):
            chars[at + i] = " "
        cur = at + typed
        if elapsed < n * TYPE_S + 2.5 and cur < len(chars) and chars[cur] == " " and (typed < n or self._fx_tick() % 6 < 3):
            chars[cur] = "▍"
            spans.append(Span(cur, cur + 1, self._hue))
        if typed < n:
            return
        base = theme_store_.get("banner_dim")
        pos = self._fx_tick() % (n + 2 * BAND + PAUSE) - BAND
        for i in range(n):
            k = max(0.0, 1 - abs(i - pos) / BAND)
            if k > 0:
                spans.append(Span(at + i, at + i + 1, _mix(base, self._hue, k)))
