---
name: hairline
description: Draw an interactive line figure that reacts to the pointer (isometric solids, or free-form maps, contours, waves, plots, circuits), as one self-contained HTML file. Use for a distinctive animated visual for a slide, hero or explainer. For static diagrams use `design`; for decks use `pptx`.
argument-hint: "[idea]"
---

# Hairline

Adapted from [hairline](https://github.com/lucasmarkes/hairline) by Lucas Marques (MIT, see `LICENSE-lib`). One figure in a single stroke that answers the pointer, shipped as one HTML file with nothing to install.

## When to use

- Use: an interactive or animated line drawing where the pointer does something to an object.
- Skip: static diagrams (plain SVG, see `design`), slide decks (`pptx`), charts (a chart library).

## Modes

- **iso**: isometric rounded solids via `HL` (`Cam`, `prism`, `rings`, ...). See `examples/terrain.js`, `examples/riffle.js`.
- **free**: anything drawn as lines, via `HL` (clocks, input) and `FR` (`free.js`: curves, noise, morphing, draw-on, transforms). See `examples/contour.js`.

Pick the mode from the idea. Don't mix them in one figure.

## Build

1. Optional: read `concepts.md` for ideas and `rules.md` for the house style. Use as much of it as helps.
2. Read the API index: the comment at the top of `kernel.js` (down to `var HL`) and, for free figures, the top of `free.js`.
3. Write `<name>.js` in the working directory, shaped like the examples: define `mount({ stage, svg, read }, value)` returning `{ set, destroy }`, and end with `hairline({ name, means, rules, range, mount })`.
   - `means`: one sentence (<=140 chars) under the stage.
   - `range`: the one number the slider drives at intensity 0, 0.5, 1 (middle = default).
4. `node build.mjs <name>.js` writes `hairline-<name>.html`. Without Node, paste `kernel.js` then `free.js` at `/*KERNEL*/` and the figure at `/*FIGURE*/` in `bench.html`.
5. Check: `node validate.mjs hairline-<name>.html`; optionally `node look.mjs <name>.js` for a screenshot sheet (see `look.md`). Run these from the working directory.
6. Hand over the HTML (publish or give the path) with one line on the metaphor, and say what you couldn't verify.

## Hard constraints

- Never edit `kernel.js`, `free.js` or `bench.html` from a figure; if a helper is missing, say so in the hand-over.
- Animate with `register(stage, tick)` and springs/tweens, never timers, `requestAnimationFrame` or CSS animation.
- Use `FR.reveal`, `FR.cut`, `FR.xf` instead of hand-written dasharray, transform strings or `style`.
- One figure, one idea.
