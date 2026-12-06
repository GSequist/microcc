import os

from micro_cc.utils import svg_


def canvas_(svg: str = "", path: str = "", title: str = "", rows: int = 0, loops: int = 3, *, project_dir: str) -> str:
    """Draw anything for the user right in the terminal: write it as SVG, or show a picture file (png, jpg, webp,
    gif: a gif plays). It is drawn in the terminal's cells, two true-color pixels per cell, in any terminal: think
    poster or pixel art rather than fine detail. Use it when a picture explains better than words: illustrations,
    diagrams, schematics, maps, logos, UI mockups, geometry or physics. The user sees it; you get back its size
    and anything that was not drawn.

    To animate, put SMIL in the SVG itself (no scripts or gif files needed): <animate attributeName=...
    values="a;b;c" dur="2s" repeatCount="indefinite"/>, <animateTransform type="rotate|translate|scale" ...>,
    <set>; numbers, number lists and #hex colors interpolate. One loop is sampled into frames and plays `loops` times.

    SVG supported: rect circle ellipse line polyline polygon path (every command incl. arcs), g with transform,
    fill / stroke / stroke-width / opacity / fill-rule, style="...", linearGradient and radialGradient fills,
    <text> (drawn as crisp terminal text at its position: keep labels short, a character is a pixel wide).
    Not drawn: filters, masks, clipPath, <image>, <use>, CSS classes. An unset fill uses the terminal text color.

    Args:
        svg: a complete <svg> document with a viewBox; a wide aspect (about 2:1) fits the terminal best.
        path: instead of svg, a picture file to show (relative to the project or absolute).
        title: short heading shown above it.
        rows: terminal rows to fill (default from the aspect ratio, at most 60).
        loops: how many times an animation (svg or gif) plays before it rests on its first frame.
    """
    if bool(svg) == bool(path):
        return "Error: pass exactly one of svg or path"
    try:
        if path:
            full = os.path.abspath(os.path.join(project_dir, os.path.expanduser(path)))
            out = svg_.image(full, 100, rows)
            n = len(out["frames"])
            what = f"{n} frames, {sum(out['durations']):.1f}s a loop" if n > 1 else "a still picture"
            return f"Showing {full} to the user: {out['rows']} rows, {what}."
        out = svg_.render(svg, 100, rows)
    except (OSError, ValueError) as e:
        return f"Error: {e}"
    note = f" Not drawn: {'; '.join(out['warnings'])}." if out["warnings"] else ""
    anim = f", animated ({out['dur']:g}s a loop)" if out["dur"] else ""
    return f"Canvas shown to the user: {out['rows']} rows{anim}.{note}"
