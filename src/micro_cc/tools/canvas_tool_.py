from micro_cc.utils import svg_


def canvas_(svg: str, title: str = "", rows: int = 0) -> str:
    """Draw anything for the user right in the terminal: write it as SVG and it is painted on the terminal's cells,
    two true-color pixels per cell, about 100-200 px wide, so think poster or pixel art rather than fine detail.
    Use it when a picture explains better than words: illustrations, diagrams, schematics, maps, logos, UI mockups,
    explanations of geometry or physics. The user sees it; you get back its size and anything that was not drawn.

    Supported: rect circle ellipse line polyline polygon path (every command incl. arcs), g with transform,
    fill / stroke / stroke-width / opacity / fill-rule, style="...", linearGradient and radialGradient fills,
    <text> (drawn as crisp terminal text at its position: keep labels short, a character is a pixel wide).
    Not drawn: filters, masks, clipPath, <image>, <use>, CSS classes. An unset fill uses the terminal text color.

    Args:
        svg: a complete <svg> document with a viewBox; a wide aspect (about 2:1) fits the terminal best.
        title: short heading shown above it.
        rows: terminal rows to fill (default from the aspect ratio, at most 60).
    """
    try:
        out = svg_.render(svg, 100, rows)
    except ValueError as e:
        return f"Error: {e}"
    note = f" Not drawn: {'; '.join(out['warnings'])}." if out["warnings"] else ""
    return f"Canvas shown to the user: {out['rows']} rows, one pixel per column and two per row.{note}"
