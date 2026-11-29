---
name: design
description: Taste for any visual output (slide, diagram, poster, page, chart). Minimalist, Dieter Rams-inspired defaults you may depart from. Use before drawing or styling anything visual.
---

# Design

Default taste: **as little design as possible**. Dieter Rams' principles, applied:

- **Useful**: every element earns its place by carrying meaning. Cut the rest.
- **Honest**: show the real mechanism or data; no decoration pretending to be content.
- **Unobtrusive**: neutral ground, ink-dark type, one restrained accent at most. Colour marks what matters.
- **Thorough**: alignment, spacing, and type scale are consistent down to the last pixel. Nothing overlaps or leaves the canvas.
- **Long-lasting**: a grid and whitespace over trends, gradients, shadows, emoji.

These are defaults, not rules. Break them when the content or the user's brief calls for it (a loud poster, a rich dashboard, a brand palette). The user's brief and any template always win.

## Practice

- Pick the one thing the visual says, make it the focal point, then subordinate the rest.
- Type: one or two families, few sizes; small and quiet by default, large only for the focal word.
- Diagrams: label directly on the shape, thin lines, one highlighted element.
- Output: self-contained `.html`/`.svg` (inline CSS, no external assets), or `.png`/`.pdf` for static pieces. Render and look at it before handing over.
- Open every `.html` result for the user as the last step: `open "$FILE"` (macOS) or `wslview "$FILE"` (WSL).
- For decks use `pptx`; for pointer-reactive line figures use `hairline`.
