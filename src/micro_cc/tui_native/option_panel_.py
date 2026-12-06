"""Option Panel with label/description items."""

from dataclasses import dataclass, field

from micro_cc.tui_native.text_utils_ import slice_by_column, visible_width
from micro_cc.tui_native import cells_
from micro_cc.tui_native.cells_ import Grid

DEFAULT_MAX_VISIBLE = 8
PRIMARY_COLUMN_GAP = 2
MIN_DESCRIPTION_WIDTH = 10
DEFAULT_PRIMARY_MIN = 12
DEFAULT_PRIMARY_MAX = 32

MAX_DESC_LINES = 3


@dataclass
class PanelItem:
    value: str
    label: str
    description: str = ""
    choices: list = field(default_factory=list)  # ←/→ cycles; empty = no toggle
    choice: int = 0
    preview: list[str] = field(default_factory=list)  # canvas drawn as ANSI lines, shown under the list while selected

    @property
    def chosen(self):
        return self.choices[self.choice] if self.choices else None


def _truncate(text: str, max_width: int, ellipsis: str = "\u2026") -> str:
    if max_width <= 0:
        return ""
    if visible_width(text) <= max_width:
        return text
    ell_w = visible_width(ellipsis)
    if ell_w >= max_width:
        return slice_by_column(ellipsis, 0, max_width, True)
    return slice_by_column(text, 0, max_width - ell_w, True) + ellipsis


def _wrap_text_capped(text: str, width: int, max_lines: int) -> list[str]:
    """Wrap text capped at max_lines with ellipsis to indicate truncation."""
    lines = _wrap_text(text, width)
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    ellipsis = "…"
    ell_w = visible_width(ellipsis)
    room = max(0, width - ell_w)
    kept[-1] = slice_by_column(kept[-1], 0, room, True) + ellipsis
    return kept


def _wrap_text(text: str, width: int) -> list[str]:
    """Greedy word-wrap with hard-break for words wider than width."""
    if width <= 0 or not text:
        return [""]
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if visible_width(candidate) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        while visible_width(word) > width:
            lines.append(slice_by_column(word, 0, width, True))
            word = word[len(slice_by_column(word, 0, width, True)):]
        current = word
    if current:
        lines.append(current)
    return lines or [""]


class OptionPanel:
    """Scrolling option list with optional ←/→ choice per item and multi-select mode."""

    def __init__(self,
        show,
        hide,
        max_visible: int = DEFAULT_MAX_VISIBLE,
        primary_min: int = DEFAULT_PRIMARY_MIN,
        primary_max: int = DEFAULT_PRIMARY_MAX,
        max_desc_lines: int = MAX_DESC_LINES,
        max_title_lines: int | None = None,
    ):
        self._show, self._hide = show, hide  # injected by the host: where the panel lives
        self.is_open = False
        self.multi = False
        self.rank = False
        self.title = ""
        self.checked: set[str] = set()
        self.on_select = None            # single: (PanelItem); multi: (list[PanelItem])
        self.on_cancel = None            # ()
        self.on_selection_change = None  # (PanelItem)
        self.max_visible = max(1, max_visible)
        self.primary_min = max(1, min(primary_min, primary_max))
        self.primary_max = max(1, max(primary_min, primary_max))
        self.max_desc_lines = max(1, max_desc_lines)
        self.max_title_lines = max_title_lines  # None = uncapped; overflow is ellipsized
        self._all_items: list[PanelItem] = []
        self.items: list[PanelItem] = []
        self.selected_index = 0
        self._hit_rows: list[tuple[int, int, int]] = []  # (first_row, last_row, item index)

    # --- lifecycle -----------------------------------------------------
    def open(self, items, on_select, on_cancel=None, title="", multi=False, selected=None, checked=None, rank=False) -> None:
        self.set_items(items)
        self.on_select, self.on_cancel = on_select, on_cancel
        self.title, self.multi, self.checked = title, multi, set(checked or ())
        self.rank = rank
        if selected is not None:
            self.set_selected_value(selected)
        self.is_open = True
        self._show(self)

    def close(self) -> None:
        self.is_open = False
        self.max_title_lines = None
        self._hide()

    def confirm(self) -> None:
        if self.multi:
            result = [it for it in self._all_items if it.value in self.checked]
        elif self.rank:
            result = list(self.items)  # the user's order
        else:
            result = self.get_selected_item()
            if result is None:
                return
        on_select = self.on_select
        self.close()  # close first so the callback may reopen the panel
        if on_select is not None:
            on_select(result)

    def cancel(self) -> None:
        on_cancel = self.on_cancel
        self.close()
        if on_cancel is not None:
            on_cancel()

    # --- content -----------------------------------------------------
    def set_items(self, items) -> None:
        self._all_items = list(items)
        self.items = list(self._all_items)
        self.selected_index = 0

    def set_filter(self, text: str) -> None:
        """Prefix match on label (case-insensitive); reset selection to top."""
        needle = text.lower()
        self.items = [it for it in self._all_items if it.label.lower().startswith(needle)] if needle else list(self._all_items)
        self.selected_index = 0

    def set_selected_value(self, value) -> None:
        for i, it in enumerate(self.items):
            if it.value == value:
                self.selected_index = i
                return

    def get_selected_item(self) -> PanelItem | None:
        if 0 <= self.selected_index < len(self.items):
            return self.items[self.selected_index]
        return None

    # --- navigation ----------------------------------------------------
    def _notify_change(self) -> None:
        item = self.get_selected_item()
        if item is not None and self.on_selection_change is not None:
            self.on_selection_change(item)

    def move_up(self) -> None:
        if not self.items:
            return
        self.selected_index = max(0, self.selected_index - 1)
        self._notify_change()

    def move_down(self) -> None:
        if not self.items:
            return
        self.selected_index = min(len(self.items) - 1, self.selected_index + 1)
        self._notify_change()

    def cycle_choice(self, step: int) -> bool:
        item = self.get_selected_item()
        if item is None or not item.choices:
            return False
        item.choice = (item.choice + step) % len(item.choices)
        return True

    def toggle(self) -> None:
        item = self.get_selected_item()
        if item is not None:
            self.checked ^= {item.value}

    def click_row(self, row: int) -> bool:
        """Select (and confirm, or toggle in multi) the item at row."""
        for first, last, idx in self._hit_rows:
            if first <= row <= last:
                self.selected_index = idx
                self._notify_change()
                self.toggle() if self.multi else self.confirm()
                return True
        return False

    def handle_key(self, key: str) -> bool:
        """Handle up/down/left/right/space/enter/escape; return True if consumed."""
        if key == "up":
            self.move_up()
        elif key == "down":
            self.move_down()
        elif key in ("left", "right"):
            self.cycle_choice(-1 if key == "left" else 1)  # swallowed even when inert: no stray cursor keys
        elif key in (" ", "space") and self.multi:
            self.toggle()
        elif key == "enter":
            self.confirm()
        elif key == "escape":
            self.cancel()
        elif self.rank and key in ("shift+up", "shift+down"):
            i = self.selected_index
            j = i - 1 if key == "shift+up" else i + 1
            if 0 <= j < len(self.items):
                self.items[i], self.items[j] = self.items[j], self.items[i]
                self.selected_index = j
        else:
            return False
        return True

    # --- Component protocol --------------------------------------------
    def invalidate(self) -> None:
        pass

    def render(self, width: int) -> list[str]:
        g = self._grid(width)
        return g.to_lines() if g else []

    def measure(self, width: int) -> int:
        g = self._grid(width)
        return g.height if g else 0

    def draw(self, grid, rect) -> None:
        g = self._grid(rect[2])
        if g:
            grid.paste(g, rect)

    def _grid(self, width: int) -> Grid | None:
        """The panel drawn at width on its own grid (it grows a row per line); None while closed."""
        if not self.is_open:
            return None
        from micro_cc.utils import theme_store_
        accent = cells_.style(fg=theme_store_.get("accent"), bold=True)  # cursor row
        dim, ok = cells_.style(dim=True), cells_.style(fg=theme_store_.get("ok"))
        g = Grid(width)  # grows a row per line drawn
        y = 0
        # First title line bold, any further lines (after \n) dim detail.
        wrapped = [(n, w) for n, para in enumerate(self.title.split("\n") if self.title else [])
                   for w in _wrap_text(para, max(1, width - 2))]
        cap = self.max_title_lines
        if cap and len(wrapped) > cap:
            n, last = wrapped[cap - 1]
            wrapped = wrapped[:cap - 1] + [(n, _wrap_text_capped(last + " …", max(1, width - 2), 1)[0])]
        for n, w in wrapped:
            g.put(1, y, w, cells_.style(bold=True) if n == 0 else dim)
            y += 1
        if not self.items:
            g.put(2, y, "No matches", cells_.style(dim=True, italic=True))
            return g

        self._hit_rows = []
        primary = self._primary_column_width()
        start = max(0, min(self.selected_index - self.max_visible // 2, len(self.items) - self.max_visible))
        end = min(start + self.max_visible, len(self.items))
        for i in range(start, end):
            item, selected = self.items[i], i == self.selected_index
            top, s = y, accent if selected else 0
            x = g.put(0, y, "\u258c " if selected else "  ", s)
            if self.multi:
                x = g.put(x, y, "[x] " if item.value in self.checked else "[ ] ", s or ok)
            label = item.label
            if item.choices:  # chosen value in its own column; same width selected or not, so nothing jitters
                chosen = f"\u2039 {item.chosen} \u203a" if selected else f"  {item.chosen}  "
                label += " " * max(PRIMARY_COLUMN_GAP, primary - visible_width(label)) + chosen
            desc = " ".join(item.description.split())
            col_w = max(1, min(primary, width - x - 4))
            if desc and width > 40 and visible_width(label) <= col_w and visible_width(desc) <= width - x - col_w - PRIMARY_COLUMN_GAP:
                g.put(x, y, label, s)  # two columns: label, then description at the column edge
                g.put(x + max(visible_width(label) + 1, col_w), y, desc, s or dim)
                y += 1
            elif desc:  # narrow, or two columns didn't fit: label, then the description wrapped under it
                g.put(x, y, label, s)
                y += 1
                for w in _wrap_text_capped(desc, max(1, width - x), self.max_desc_lines):
                    g.put(x, y, w, s or dim)
                    y += 1
            else:
                for w in _wrap_text(label, max(1, width - x)):
                    g.put(x, y, w, s)
                    y += 1
            self._hit_rows.append((top, y - 1, i))

        tallest = max(len(it.preview) for it in self.items)
        if tallest:  # the cursor item's canvas, padded to the tallest so the panel doesn't jump
            preview = self.get_selected_item().preview
            g.blit((0, y, width, tallest), preview + [""] * (tallest - len(preview)))
            y += tallest
        hints = ["up/down move", "enter select", "esc cancel"]
        if self.multi:
            hints.insert(1, "space toggle")
        if self.rank:
            hints.insert(1, "shift+up/down reorder")
        if any(it.choices for it in self.items):
            hints.insert(1, "left/right change")
        if start > 0 or end < len(self.items):
            hints.append(f"{self.selected_index + 1}/{len(self.items)}")
        g.put(0, y, _truncate("  " + " · ".join(hints), width), dim)
        return g

    def _primary_column_width(self) -> int:
        widest = max((visible_width(it.label) + PRIMARY_COLUMN_GAP for it in self.items), default=0)
        return max(self.primary_min, min(widest, self.primary_max))
