"""Color helpers for tui_native: hex -> SGR, blends, shimmer markup."""


def _sgr(hexcode: str) -> str:
    """#rrggbb -> SGR foreground sequence (pickers paint raw ANSI, not Rich)."""
    r, g, b = int(hexcode[1:3], 16), int(hexcode[3:5], 16), int(hexcode[5:7], 16)
    return f"\x1b[38;2;{r};{g};{b}m"


def _mix(a: str, b: str, t: float) -> str:
    """Blend two #rrggbb colors; t=0 gives a, t=1 gives b."""
    pa = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    pb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(pa, pb))


def shimmer(text: str, tick: int, base: str, glow: str, band: int = 4) -> str:
    """Rich markup with a `glow` band sweeping across `text` over `base`; one step per tick."""
    from rich.markup import escape
    pos = tick % (len(text) + 2 * band) - band  # band centre; enters and leaves off-screen
    return "".join(
        f"[{_mix(base, glow, max(0, 1 - abs(i - pos) / band))}]{escape(ch)}[/]"
        for i, ch in enumerate(text)
    )
