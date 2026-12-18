"""Startup splash: pure Rich-markup string; colors from active theme."""

import random

from micro_cc.utils import theme_store_


def banner_color() -> str:
    """One hue from the active theme's banner list, random per call."""
    return random.choice(theme_store_.get("banner_colors"))


def _banner_template(c: str, dim: str) -> str:
    return f"""\
                   [{c}]88[/]
                   [{dim}]""[/]

[{c}]88[/][{dim}],[/][{c}]dPYba[/][{dim}],,[/][{c}]adPYba[/][{dim}],[/]  [{c}]88[/]  [{dim}],[/][{c}]adPPYba[/][{dim}],[/] [{c}]8b[/][{dim}],[/][{c}]dPPYba[/][{dim}],[/]  [{dim}],[/][{c}]adPPYba[/][{dim}],[/]     [{dim}],[/][{c}]adPPYba[/][{dim}],[/]  [{dim}],[/][{c}]adPPYba[/][{dim}],[/]
[{c}]88P[/][{dim}]'[/]   [{dim}]"[/][{c}]88[/][{dim}]"[/]    [{dim}]"[/][{c}]8a[/] [{c}]88[/] [{c}]a8[/][{dim}]"[/]     [{dim}]""[/] [{c}]88P[/][{dim}]'[/]   [{dim}]"[/][{c}]Y8[/] [{c}]a8[/][{dim}]"[/]     [{dim}]"[/][{c}]8a[/]   [{c}]a8[/][{dim}]"[/]     [{dim}]""[/] [{c}]a8[/][{dim}]"[/]     [{dim}]""[/]
[{c}]88[/]      [{c}]88[/]      [{c}]88[/] [{c}]88[/] [{c}]8b[/]         [{c}]88[/]         [{c}]8b[/]       [{c}]d8[/] [bold {c}]\u00b7[/] [{c}]8b[/]         [{c}]8b[/]
[{c}]88[/]      [{c}]88[/]      [{c}]88[/] [{c}]88[/] [{dim}]"[/][{c}]8a[/][{dim}],[/]   [{dim}],[/][{c}]aa[/] [{c}]88[/]         [{dim}]"[/][{c}]8a[/][{dim}],[/]   [{dim}],[/][{c}]a8[/][{dim}]"[/]   [{dim}]"[/][{c}]8a[/][{dim}],[/]   [{dim}],[/][{c}]aa[/] [{dim}]"[/][{c}]8a[/][{dim}],[/]   [{dim}],[/][{c}]aa[/]
[{c}]88[/]      [{c}]88[/]      [{c}]88[/] [{c}]88[/]  [{dim}]`"[/][{c}]Ybbd8[/][{dim}]"'[/] [{c}]88[/]          [{dim}]`"[/][{c}]YbbdP[/][{dim}]"'[/]     [{dim}]`"[/][{c}]Ybbd8[/][{dim}]"'[/]  [{dim}]`"[/][{c}]Ybbd8[/][{dim}]"'[/]
{_tail(c, dim)}"""


def _tail(c: str, dim: str) -> str:
    return (f"[{dim} italic]{TAGLINE}[/]\n\n[{c}]enter[/] [{dim}]submit[/] [{dim}]\u00b7[/] [{c}]esc[/] "
            f"[{dim}]interrupt[/] [{dim}]\u00b7[/] [{c}]/[/] [{dim}]commands[/]\n")


FULL_W = 79  # the splash wordmark's width; narrower surfaces get compact()


def compact(c: str, dim: str, width: int) -> str:
    """Splash markup for a terminal narrower than the full wordmark: small wordmark, then just the name."""
    if width >= max(len(r) for r in SMALL):
        head = "\n".join("".join(f"[bold {c}]·[/]" if ch == "·" else f"[{c}]{ch}[/]" if ch.isalnum()
                                 else f"[{dim}]{ch}[/]" if ch != " " else " " for ch in row) for row in SMALL)
    else:
        head = f"[bold {c}]microcc[/]"
    return f"{head}\n{_tail(c, dim)}"


def wordmark() -> list[str]:
    """The splash's wordmark rows and tagline as plain text (for cell-grid surfaces such as microcc-watch)."""
    from rich.text import Text
    lines = Text.from_markup(_banner_template("default", "default")).plain.splitlines()
    return lines[: lines.index(TAGLINE) + 1]


TAGLINE = "Knowledge work is, by extension, a coding problem."


# The splash wordmark drawn small in the same strokes (8b, dP, Ybd8), for narrow surfaces such as microcc-watch.
SMALL = (
    "8b,dYb,dYb, \"\" ,adPb, 8b,dP ,adPb,   ,adPb, ,adPb,",
    "88  88  88  88 8b     88'   8b  d8 · 8b     8b",
    "88  88  88  88 `Ybd8' 88    `YbdP'   `Ybd8' `Ybd8'",
)

def banner() -> tuple[str, str]:
    """Return (splash_markup, chosen_hue); hue for matching wordmark color."""
    c = banner_color()
    return _banner_template(c, theme_store_.get("banner_dim")), c


# Picked once at import; start_live_tui_ rebuilds on /theme switch.
BANNER, BANNER_COLOR = banner()