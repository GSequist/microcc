"""Layout engine: containers give each child a rect on the screen grid and the child paints itself there.

A component draws with draw(grid, rect) when it has one; otherwise its render(width) lines are blitted into the rect
(the line bridge, like drawLines for laid-out text). measure(width) is its natural height."""

import os
import sys
import time
import traceback
from dataclasses import dataclass
from typing import Any

from micro_cc.tui_native import cells_
from micro_cc.tui_native.cells_ import Grid

MAX_SIZE = sys.maxsize  # "no cap"

# _safe_render isolates render() failures; one broken widget doesn't kill the whole frame.
_last_logged: dict[int, str] = {}  # id(component) -> last error signature logged


def _log_render_error(component) -> None:
    """Log each distinct failure per component once."""
    sig = traceback.format_exc()
    if _last_logged.get(id(component)) == sig:
        return
    _last_logged[id(component)] = sig
    try:
        log_path = os.path.expanduser("~/.micro-cc/render_errors.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a") as f:
            f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {type(component).__name__} ---\n")
            f.write(sig)
            f.write("\n")
    except OSError:
        pass


def _safe_render(component, width: int) -> list[str]:
    try:
        return component.render(width)
    except Exception:
        _log_render_error(component)
        return []


@dataclass
class Entry:
    """Stack entry: component + sizing options."""
    component: Any
    basis: object = "auto"        # "auto" or a fixed int
    grow: int = 0
    shrink: int = 1
    min_size: int = 0
    max_size: int = MAX_SIZE


def clamp_size(size: int, e: Entry) -> int:
    """Bound size into [min_size, max_size]; max is bounded below by min."""
    lo = max(0, e.min_size)
    hi = max(lo, e.max_size)
    return max(lo, min(hi, max(0, size)))


def distribute(sizes: list[int], entries: list[Entry], amount: int, mode: str) -> None:
    """Distribute size by grow/shrink weights; shrink is flexbox-style (by current size)."""
    remaining = amount
    while remaining > 0:
        candidates = []
        for i, e in enumerate(entries):
            if mode == "grow":
                if e.grow > 0 and sizes[i] < e.max_size:
                    candidates.append(i)
            else:
                if e.shrink > 0 and sizes[i] > e.min_size:
                    candidates.append(i)
        if not candidates:
            return

        def weight(i: int) -> int:
            e = entries[i]
            if mode == "grow":
                return e.grow
            return e.shrink * max(1, sizes[i])

        total_weight = sum(weight(i) for i in candidates)
        distributed = 0
        for i in candidates:
            if remaining <= 0:
                break
            e = entries[i]
            proposed = max(1, (remaining * weight(i)) // total_weight)
            capacity = (e.max_size - sizes[i]) if mode == "grow" else (sizes[i] - e.min_size)
            delta = min(remaining, proposed, capacity)
            if delta <= 0:
                continue
            sizes[i] += delta if mode == "grow" else -delta
            remaining -= delta
            distributed += delta
        if distributed == 0:  # deadlock guard
            return


def allocate_stack_sizes(entries: list[Entry], intrinsic_sizes: list[int],
                          available_size: int | None, gap: int) -> list[int]:
    """Allocate sizes across stack entries using grow/shrink distribution."""
    sizes = [
        clamp_size(intrinsic_sizes[i] if e.basis == "auto" else e.basis, e)
        for i, e in enumerate(entries)
    ]
    if available_size is None:
        return sizes
    content_size = max(0, available_size - max(0, len(entries) - 1) * gap)
    total = sum(sizes)
    if total < content_size:
        distribute(sizes, entries, content_size - total, "grow")
    elif total > content_size:
        distribute(sizes, entries, total - content_size, "shrink")
    return sizes


def measure(component, width: int) -> int:
    """Natural height of component at width."""
    m = getattr(component, "measure", None)
    if m is not None:
        try:
            return m(width)
        except Exception:
            _log_render_error(component)
            return 0
    return len(_safe_render(component, width))


def draw_child(component, grid, rect, lines: list[str] | None = None) -> None:
    """Paint component into rect: its own draw(grid, rect), else its lines (pass lines already rendered at rect width)."""
    try:
        draw = getattr(component, "draw", None)
        if draw is not None:
            draw(grid, rect)
        else:
            grid.blit(rect, (lines if lines is not None else component.render(rect[2]))[:max(0, rect[3])])
    except Exception:
        _log_render_error(component)


class VStack:
    """Vertical stack: children sized by grow/shrink (flexbox, one axis), each painted into its own rect."""

    def __init__(self, gap: int = 0):
        self.gap = gap
        self.entries: list[Entry] = []
        # Set by draw()/render(); rows relative to the stack's top, used by find_offset and find_component_at.
        self.last_sizes: list[int] = []
        self.last_offsets: list[int] = []

    def add(self, component, *, basis="auto", grow=0, shrink=1,
            min_size=0, max_size=MAX_SIZE) -> None:
        self.entries.append(Entry(component, basis, grow, shrink, min_size, max_size))

    def render(self, width: int) -> list[str]:
        """Natural-height lines (a stack inside a scroll view): every child at its own height, stacked."""
        out: list[str] = []
        self.last_offsets, self.last_sizes = [], []
        for i, e in enumerate(self.entries):
            lines = _safe_render(e.component, width)
            size = clamp_size(len(lines) if e.basis == "auto" else e.basis, e)
            self.last_offsets.append(len(out))
            self.last_sizes.append(size)
            out.extend((lines + [""] * size)[:size])
            if self.gap and i < len(self.entries) - 1:
                out.extend([""] * self.gap)
        return out

    def measure(self, width: int) -> int:
        return len(self.render(width))

    def draw(self, grid, rect) -> None:
        """Size children into rect's height, then paint each into its slice."""
        x, y, w, h = rect
        lines_of, natural = [], []
        for e in self.entries:  # line children render once: the same lines size them and get painted
            c = e.component
            ls = None if hasattr(c, "draw") else _safe_render(c, w)
            lines_of.append(ls)
            natural.append(len(ls) if ls is not None else measure(c, w))
        sizes = allocate_stack_sizes(self.entries, natural, available_size=h, gap=self.gap)
        self.last_sizes, self.last_offsets = sizes, []
        at = 0
        for e, size, ls in zip(self.entries, sizes, lines_of):
            self.last_offsets.append(at)
            if size > 0:
                draw_child(e.component, grid, (x, y + at, w, min(size, max(0, h - at))), ls)
            at += size + self.gap

    def render_in(self, width: int, height: int) -> list[str]:
        """The stack drawn into exactly width x height, as lines."""
        grid = Grid(width, height)
        self.draw(grid, (0, 0, width, height))
        return grid.to_lines()

    def remove(self, component) -> None:
        """Drop the entry wrapping component; safe to call if not present."""
        self.entries = [e for e in self.entries if e.component is not component]

    def replace(self, old_component, new_component, *, basis="auto", grow=0,
                shrink=1, min_size=0, max_size=MAX_SIZE) -> None:
        """Swap new_component into old_component's exact slot; not a floating overlay."""
        for i, e in enumerate(self.entries):
            if e.component is old_component:
                self.entries[i] = Entry(new_component, basis, grow, shrink, min_size, max_size)
                return
        raise ValueError("replace(): old_component not found in this stack")

    def clear(self) -> None:
        self.entries = []

    def find_offset(self, component) -> int | None:
        """Return row where component's block starts in composed output; None if not found."""
        for i, entry in enumerate(self.entries):
            if entry.component is component:
                return self.last_offsets[i]
            nested_find = getattr(entry.component, "find_offset", None)
            if nested_find is not None:
                nested = nested_find(component)
                if nested is not None:
                    return self.last_offsets[i] + nested
        return None

    def find_component_at(self, row: int):
        """Return leaf component containing row in composed output; None if no match."""
        for i, entry in enumerate(self.entries):
            start = self.last_offsets[i]
            height = self.last_sizes[i] if i < len(self.last_sizes) else 0
            if start <= row < start + height:
                child = entry.component
                nested_find = getattr(child, "find_component_at", None)
                if nested_find is not None:
                    found = nested_find(row - start)
                    return found if found is not None else child
                return child
        return None

    def invalidate(self) -> None:
        for e in self.entries:
            e.component.invalidate()



class HSplit:
    """Conversation plus an optional right/top/bottom mod pane; collapses when too small or closed."""

    MIN_LEFT = 60     # conversation columns kept beside a right pane
    MIN_PANE = 24     # narrowest right pane
    MIN_ROWS = 6      # conversation rows kept beside a top/bottom pane
    MIN_PANE_ROWS = 3

    def __init__(self, left):
        self.left = left
        self.pane = None           # callable(width, height) -> lines or a Grid, or None when the pane closed itself
        self.pane_width = "40%"    # size: columns for "right", rows for "top"/"bottom"; int or "NN%"
        self.side = "right"        # "right" | "top" | "bottom"
        self.on_close = None       # called when pane returns None
        self.rect = None           # (col, row, width, height) of the pane in the last frame, relative to the split
        self._left_top = 0         # rows above the conversation (top pane + divider)

    @staticmethod
    def _size(spec, total: int) -> int:
        return total * int(spec[:-1]) // 100 if isinstance(spec, str) and spec.endswith("%") else int(spec)

    def _pane_cols(self, width: int) -> int:
        if self.pane is None or self.side != "right":
            return 0
        cols = min(self._size(self.pane_width, width), width - self.MIN_LEFT - 1)
        return cols if cols >= self.MIN_PANE else 0

    def _pane_rows(self, height: int) -> int:
        rows = min(self._size(self.pane_width, height), height - self.MIN_ROWS - 1)
        return rows if rows >= self.MIN_PANE_ROWS else 0

    def render(self, width: int) -> list[str]:
        """The conversation's natural lines at the width it gets beside a right pane."""
        cols = self._pane_cols(width)
        return _safe_render(self.left, width - cols - 1 if cols else width)

    def measure(self, width: int) -> int:
        return len(self.render(width))

    def _draw_pane(self, w: int, h: int):
        """Pane lines or Grid, or None after closing a pane that returned None."""
        try:
            out = self.pane(w, h)
        except Exception:
            _log_render_error(self.pane)
            out = []
        if out is None:
            self.pane, self.rect = None, None
            if self.on_close:
                self.on_close()
        return out

    def draw(self, grid, rect) -> None:
        """Split rect into conversation | divider | pane (or pane / rule / conversation) and paint each part."""
        x, y, w, h = rect
        self._left_top, dim = 0, cells_.style(dim=True)
        vertical = self.pane is not None and self.side in ("top", "bottom")
        ph = self._pane_rows(h) if vertical else 0
        cols = self._pane_cols(w)
        pane = self._draw_pane(w if ph else cols, ph or h) if (ph or cols) else None
        if pane is None:
            self.rect = None
            draw_child(self.left, grid, rect)
            return
        if ph:
            top = self.side == "top"
            left_h = h - ph - 1
            pane_y, rule_y, left_y = (y, y + ph, y + ph + 1) if top else (y + left_h + 1, y + left_h, y)
            self.rect, self._left_top = (0, pane_y - y, w, ph), (ph + 1 if top else 0)
            pane_rect, left_rect = (x, pane_y, w, ph), (x, left_y, w, left_h)
            grid.put(x, rule_y, "─" * w, dim)
        else:
            col = w - cols
            self.rect = (col, 0, cols, h)
            pane_rect, left_rect = (x + col, y, cols, h), (x, y, col - 1, h)
            for r in range(h):
                grid.put(x + col - 1, y + r, "│", dim)
        draw_child(self.left, grid, left_rect)
        if isinstance(pane, Grid):
            grid.paste(pane, pane_rect)  # a mod drew on cells: straight onto the screen grid
        else:
            grid.blit(pane_rect, list(pane))

    def render_in(self, width: int, height: int) -> list[str]:
        grid = Grid(width, height)
        self.draw(grid, (0, 0, width, height))
        return grid.to_lines()

    def find_offset(self, component) -> int | None:
        if component is self.left:
            return self._left_top
        nested = getattr(self.left, "find_offset", None)
        found = nested(component) if nested else None
        return None if found is None else self._left_top + found

    def find_component_at(self, row: int):
        row -= self._left_top  # pane/divider rows land outside the conversation's viewport
        nested = getattr(self.left, "find_component_at", None)
        return nested(row) if nested else self.left

    def invalidate(self) -> None:
        self.left.invalidate()
