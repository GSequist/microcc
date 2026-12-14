"""Customized Rich Markdown: clean code blocks, left-aligned headings."""

import re

from rich.console import Group
from rich.markdown import Markdown, CodeBlock, Heading
from rich.syntax import Syntax
from rich.console import Console, ConsoleOptions, RenderResult
from rich.text import Text
from rich.theme import Theme

from micro_cc.utils import fence_, theme_store_


def rich_theme() -> Theme:
    """Markdown styles from active color set; rebuilt fresh per call for live /theme switch."""
    c = theme_store_.get
    return Theme({
        "markdown.code": c("inline_code"),
        "markdown.code_block": c("code_fg"),
        "markdown.block_quote": c("quote"),
        "markdown.h1": f"{c('heading')} underline",
        "markdown.h2": c("heading"),
        "markdown.h3": c("heading"),
        "markdown.h4": f"italic {c('heading')}",
        "markdown.strong": c("heading"),
        "markdown.link": c("link"),
        "markdown.link_url": f"{c('link_url')} underline",
        "markdown.list": c("list"),
        "markdown.item.number": c("list"),
        "markdown.item.bullet": c("list"),
        "markdown.table.border": c("table_border"),
        "markdown.table.header": c("table_header"),
    })


class CleanCodeBlock(CodeBlock):
    """Code block without full-width background or padding."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        code = str(self.text).rstrip()
        yield Syntax(
            code,
            self.lexer_name,
            theme=self.theme,
            word_wrap=True,
            padding=0,
            background_color="default",
        )


class FencedCodeBlock(CleanCodeBlock):
    """Code block whose math / abc / fin / chart source is drawn as a picture; any other language stays code."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        lines = fence_.fence_lines(self.lexer_name, str(self.text), options.max_width)
        if lines is None:
            yield from super().__rich_console__(console, options)
        else:
            yield from lines


class CleanHeading(Heading):
    """Left-aligned heading (h1 not centered)."""

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        text = self.text.copy()
        text.justify = "left"
        yield text


class CleanMarkdown(Markdown):
    """Markdown with clean code blocks, left-aligned headings, body text dimmed."""

    elements = {**Markdown.elements}
    elements["fence"] = CleanCodeBlock
    elements["code_block"] = CleanCodeBlock
    elements["heading_open"] = CleanHeading

    def __init__(self, markup: str, fences: bool = False, **kwargs):
        # code_theme is Pygments theme name from active color set (e.g. "monokai").
        kwargs.setdefault("code_theme", theme_store_.get("syntax"))
        super().__init__(markup, **kwargs)
        self.style = theme_store_.get("fg")
        if fences:
            self.elements = {**self.elements, "fence": FencedCodeBlock}


class DimMarkdown(CleanMarkdown):
    """CleanMarkdown with everything rendered dim (for thinking)."""

    def __init__(self, markup: str, **kwargs):
        super().__init__(markup, **kwargs)
        self.style = "dim"


def fence_spans(text: str) -> list[tuple[int, int | None]]:
    """(start, end) char offsets of each fenced block; end is None while the fence is still open."""
    spans, start, mark, pos = [], None, "", 0
    for line in text.split("\n"):
        m = re.match(r"\s*(`{3,}|~{3,})(.*)$", line)
        if m and start is None:
            start, mark = pos, m.group(1)
        elif m and m.group(1)[0] == mark[0] and len(m.group(1)) >= len(mark) and not m.group(2).strip():
            spans.append((start, pos + len(line)))
            start = None
        pos += len(line) + 1
    if start is not None:
        spans.append((start, None))
    return spans


def safe_boundary(text: str) -> int:
    """Last blank line that is not inside a fenced block (-1 if none): safe to cut the text there."""
    spans = fence_spans(text)
    b = text.rfind("\n\n")
    while b > 0 and any(s < b < (len(text) + 1 if e is None else e) for s, e in spans):
        b = text.rfind("\n\n", 0, b)
    return b


def render_md(content: str, dim: bool = False, fences: bool = False):
    """Return a Rich renderable for markdown content; fences=True draws math / abc / fin / chart blocks."""
    md = DimMarkdown if dim else CleanMarkdown
    spans = fence_spans(content) if fences else []
    if spans and spans[-1][1] is None:  # still streaming: the open fence stays plain code until it closes
        head, tail = content[:spans[-1][0]], content[spans[-1][0]:]
        return Group(md(head, fences=True), Text(""), md(tail)) if head.strip() else md(tail)
    return md(content, fences=fences)
