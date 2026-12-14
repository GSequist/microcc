"""Fenced blocks Claude writes (math, abc, fin, chart; mermaid, tree, logic, goban in fence_grid_) drawn in terminal cells."""

import json
import re

from rich.cells import cell_len
from rich.text import Text

from micro_cc.utils import chart_, fence_grid_, fence_music_, theme_store_

Block = tuple[list[str], int]  # rows of equal cell width, index of the baseline row
_CACHE: dict = {}
_ALIASES = {"latex": "math", "tex": "math", "katex": "math", "mmd": "mermaid"}
_THEME_KEYS = ("fg", "info", "ok", "error", "warn", "accent", "banner_dim", "paused", "running", "bg")


def fence_lines(lang: str, code: str, width: int) -> list[Text] | None:
    """Lines drawing a fenced block, or None when lang is not a special one or the source does not draw."""
    kind = _ALIASES.get(lang.lower(), lang.lower())
    draw = {"math": _math, "abc": fence_music_.music, "fin": _fin, "chart": _chart, "mermaid": fence_grid_.mermaid, "tree": fence_grid_.tree,
            "logic": fence_grid_.logic, "goban": fence_grid_.goban}.get(kind)
    if draw is None or width < 8:
        return None
    colors = tuple(theme_store_.get(k) for k in _THEME_KEYS)
    key = (kind, code, width, colors)
    if key not in _CACHE:
        try:
            lines = draw(code, width, colors)
        except Exception:  # model-written source must never break the row: it shows as plain code instead
            lines = None
        if lines is not None and (not lines or any(t.cell_len > width for t in lines)):
            lines = None
        if len(_CACHE) > 64:
            _CACHE.clear()
        _CACHE[key] = lines
    return _CACHE[key]


def _fit(s: str, w: int, how: str = "c") -> str:
    """s padded to w cells: l(eft) / r(ight) / c(entre)."""
    gap = max(0, w - cell_len(s))
    return s + " " * gap if how == "l" else " " * gap + s if how == "r" else " " * (gap // 2) + s + " " * (gap - gap // 2)


# --- math -------------------------------------------------------------------------------------------------------


def _pairs(s: str) -> dict[str, str]:
    w = s.split()
    return dict(zip(w[::2], w[1::2]))


_SYMS = _pairs("""alpha α beta β gamma γ delta δ epsilon ϵ varepsilon ε zeta ζ eta η theta θ vartheta ϑ iota ι kappa κ
lambda λ mu μ nu ν xi ξ pi π varpi ϖ rho ρ varrho ϱ sigma σ varsigma ς tau τ upsilon υ phi ϕ varphi φ chi χ psi ψ omega ω
Gamma Γ Delta Δ Theta Θ Lambda Λ Xi Ξ Pi Π Sigma Σ Upsilon Υ Phi Φ Psi Ψ Omega Ω
infty ∞ partial ∂ nabla ∇ forall ∀ exists ∃ nexists ∄ emptyset ∅ varnothing ∅ in ∈ notin ∉ ni ∋ subset ⊂ subseteq ⊆
supset ⊃ supseteq ⊇ cup ∪ cap ∩ setminus ∖ land ∧ wedge ∧ lor ∨ vee ∨ neg ¬ lnot ¬ implies ⟹ iff ⟺ impliedby ⟸
Rightarrow ⇒ Leftarrow ⇐ Leftrightarrow ⇔ rightarrow → to → leftarrow ← leftrightarrow ↔ mapsto ↦ uparrow ↑
downarrow ↓ longrightarrow ⟶ sum ∑ prod ∏ coprod ∐ int ∫ iint ∬ iiint ∭ oint ∮ bigcup ⋃ bigcap ⋂ bigoplus ⨁ bigotimes ⨂
pm ± mp ∓ times × div ÷ cdot ⋅ ast ∗ star ⋆ circ ∘ bullet • oplus ⊕ otimes ⊗ sqcup ⊔
le ≤ leq ≤ ge ≥ geq ≥ ne ≠ neq ≠ approx ≈ sim ∼ simeq ≃ cong ≅ equiv ≡ propto ∝ ll ≪ gg ≫ prec ≺ succ ≻
perp ⊥ parallel ∥ mid ∣ vdash ⊢ models ⊨ top ⊤ bot ⊥ ldots … cdots ⋯ vdots ⋮ ddots ⋱ dots … angle ∠ triangle △
degree ° prime ′ hbar ℏ ell ℓ Re ℜ Im ℑ aleph ℵ wp ℘ square □ box □ langle ⟨ rangle ⟩ lfloor ⌊ rfloor ⌋ lceil ⌈ rceil ⌉
lbrace { rbrace } lbrack [ rbrack ] vert | Vert ‖ | ‖ lvert | rvert | lVert ‖ rVert ‖ euro € pounds £ yen ¥""")
_FUNCS = set("sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln lg exp lim limsup liminf max min sup inf "
             "det dim ker gcd arg deg Pr hom mod".split())
_SPACE = {"quad": "  ", "qquad": "    ", ",": " ", ";": " ", ":": " ", " ": " ", "!": "", ">": " ", "enspace": " "}
_REL = set("= < > ≤ ≥ ≠ ≈ ∼ ≃ ≅ ≡ ∝ ≪ ≫ → ← ↔ ⇒ ⇐ ⇔ ⟹ ⟺ ⟸ ↦ ⟶ ∈ ∉ ∋ ⊂ ⊆ ⊃ ⊇ ≺ ≻ ⊥ ∥ ⊢ ⊨ ∣ ≔".split())
_BIN = set("+ − ± ∓ × ÷ ⋅ ∗ ∘ ∪ ∩ ∖ ∧ ∨ ⊕ ⊗ ⊔".split())
_LIMITS = set("∑ ∏ ∐ ⋃ ⋂ ⨁ ⨂ lim limsup liminf max min sup inf".split())
_OPEN = set("([{⟨⌊⌈")
_BB, _CAL = _pairs("R ℝ N ℕ Z ℤ Q ℚ C ℂ P ℙ H ℍ"), _pairs("L ℒ H ℋ F ℱ B ℬ E ℰ I ℐ M ℳ R ℛ")
_SUP = _pairs("""0 ⁰ 1 ¹ 2 ² 3 ³ 4 ⁴ 5 ⁵ 6 ⁶ 7 ⁷ 8 ⁸ 9 ⁹ + ⁺ - ⁻ − ⁻ = ⁼ ( ⁽ ) ⁾ a ᵃ b ᵇ c ᶜ d ᵈ e ᵉ f ᶠ g ᵍ h ʰ i ⁱ j ʲ
k ᵏ l ˡ m ᵐ n ⁿ o ᵒ p ᵖ r ʳ s ˢ t ᵗ u ᵘ v ᵛ w ʷ x ˣ y ʸ z ᶻ A ᴬ B ᴮ D ᴰ E ᴱ G ᴳ H ᴴ I ᴵ J ᴶ K ᴷ L ᴸ M ᴹ N ᴺ O ᴼ P ᴾ R ᴿ
T ᵀ U ᵁ V ⱽ W ᵂ β ᵝ γ ᵞ δ ᵟ θ ᶿ φ ᵠ χ ᵡ ′ ′ ∗ ∗ T ᵀ""")
_SUB = _pairs("""0 ₀ 1 ₁ 2 ₂ 3 ₃ 4 ₄ 5 ₅ 6 ₆ 7 ₇ 8 ₈ 9 ₉ + ₊ - ₋ − ₋ = ₌ ( ₍ ) ₎ a ₐ e ₑ h ₕ i ᵢ j ⱼ k ₖ l ₗ m ₘ n ₙ o ₒ
p ₚ r ᵣ s ₛ t ₜ u ᵤ v ᵥ x ₓ β ᵦ γ ᵧ ρ ᵨ φ ᵩ χ ᵪ""")
_ACCENT = {"hat": "\u0302", "widehat": "\u0302", "tilde": "\u0303", "widetilde": "\u0303", "bar": "\u0304",
           "overline": "\u0305", "vec": "\u20d7", "dot": "\u0307", "ddot": "\u0308", "check": "\u030c", "breve": "\u0306"}
_DELIMS = {".": "", "\\{": "{", "\\}": "}", "\\langle": "⟨", "\\rangle": "⟩", "\\|": "‖", "\\lvert": "|", "\\rvert": "|",
           "\\lfloor": "⌊", "\\rfloor": "⌋", "\\lceil": "⌈", "\\rceil": "⌉", "\\vert": "|", "\\Vert": "‖", "\\lVert": "‖", "\\rVert": "‖"}
# top, filler, bottom[, centre] glyphs of a delimiter stretched over several rows
_BRACKETS = {"(": "⎛⎜⎝", ")": "⎞⎟⎠", "[": "⎡⎢⎣", "]": "⎤⎥⎦", "{": "⎧⎪⎩⎨", "}": "⎫⎪⎭⎬", "|": "│││", "‖": "║║║",
             "⌊": "⎢⎢⎣", "⌋": "⎥⎥⎦", "⌈": "⎡⎢⎢", "⌉": "⎤⎥⎥"}
_ENVS = {"pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"), "vmatrix": ("|", "|"),
         "Vmatrix": ("‖", "‖"), "cases": ("{", "")}
_TOP_MARK = {"\\overline": "▁", "\\bar": "▁", "\\widehat": "^", "\\widetilde": "~", "\\overrightarrow": "→"}


def _w(b: Block) -> int:
    return cell_len(b[0][0])


def _skip(tk: list[str], j: int) -> int:
    while j < len(tk) and tk[j].isspace():
        j += 1
    return j


def _raw(tk: list[str], i: int) -> tuple[str, int]:
    """The tokens of the next {group} (or one token) as plain text, and the index after it."""
    j = _skip(tk, i)
    if j >= len(tk):
        return "", j
    if tk[j] != "{":
        return tk[j], j + 1
    depth, out = 0, []
    for k in range(j, len(tk)):
        depth += (tk[k] == "{") - (tk[k] == "}")
        if depth == 0:
            return "".join(out[1:]), k + 1
        out.append(tk[k])
    return "".join(out[1:]), len(tk)


def _hcat(bs: list[Block]) -> Block:
    """Blocks side by side on a shared baseline."""
    bs = [b for b in bs if b[0] != [""]] or [([""], 0)]
    up = max(b[1] for b in bs)
    down = max(len(b[0]) - b[1] for b in bs)
    rows = []
    for r in range(up + down):
        line = ""
        for rws, base in bs:
            k = r - (up - base)
            line += rws[k] if 0 <= k < len(rws) else " " * cell_len(rws[0])
        rows.append(line)
    return rows, up


def _delim(b: Block, left: str, right: str) -> Block:
    """b wrapped in delimiters stretched to its height."""
    n, sides = len(b[0]), []
    for d in (left, right):
        g = _BRACKETS.get(d)
        if not d:
            sides.append(([""] * n, b[1]))
        elif n == 1 or not g:
            rows = [" " * cell_len(d)] * n
            rows[b[1]] = d
            sides.append((rows, b[1]))
        else:
            rows = [g[1]] * n
            rows[0], rows[-1] = g[0], g[2]
            if len(g) > 3 and n > 2:
                rows[n // 2] = g[3]
            sides.append((rows, b[1]))
    return _hcat([sides[0], b, sides[1]])


def _tex_seq(tk: list[str], i: int, ends: frozenset[str], one: bool = False) -> tuple[Block, int]:
    """Tokens from i as one Block, stopping at a token in ends (left unconsumed); one=True takes a single atom."""
    items: list[Block] = []
    last = ""  # "op" after an operator, "open" after an opening delimiter: a following + or - is unary
    arg = lambda j: _tex_seq(tk, _skip(tk, j), frozenset(), True)  # noqa: E731
    while i < len(tk):
        t = tk[i]
        if t in ends:
            break
        i += 1
        kind = ""
        if t.isspace() or t in ("}", "&", "\\\\", "\\displaystyle", "\\textstyle", "\\scriptstyle", "\\limits",
                                "\\nolimits", "\\big", "\\Big", "\\bigg", "\\Bigg", "\\bigl", "\\bigr", "\\Bigl", "\\Bigr"):
            continue
        if t == "\\right":
            i = min(_skip(tk, i) + 1, len(tk))
            continue
        if t == "\\end":
            _, i = _raw(tk, i)
            continue
        if t in ("^", "_"):
            i -= 1  # scripts with nothing before them attach to an empty atom
            atom: Block = ([""], 0)
        elif t == "{":
            atom, i = _tex_seq(tk, i, frozenset("}"))
            i = min(i + 1, len(tk))
        elif t == "\\left":
            j = _skip(tk, i)
            ld = _DELIMS.get(tk[j], tk[j]) if j < len(tk) else ""
            inner, i = _tex_seq(tk, j + 1, frozenset({"\\right"}))
            j = _skip(tk, i + 1)
            rd = _DELIMS.get(tk[j], tk[j]) if j < len(tk) else ""
            i = min(j + 1, len(tk))
            atom = _delim(inner, ld, rd)
        elif t in ("\\frac", "\\dfrac", "\\tfrac", "\\cfrac", "\\binom"):
            a, i = arg(i)
            b, i = arg(i)
            w = max(_w(a), _w(b)) + 2
            if t == "\\binom":
                atom = _delim(([_fit(r, w - 2) for r in a[0] + b[0]], len(a[0]) - 1), "(", ")")
            else:
                atom = ([_fit(r, w) for r in a[0]] + ["─" * w] + [_fit(r, w) for r in b[0]], len(a[0]))
        elif t == "\\sqrt":
            j, root = _skip(tk, i), ""
            if j < len(tk) and tk[j] == "[":
                k = tk.index("]", j) if "]" in tk[j:] else len(tk) - 1
                root, i = "".join(tk[j + 1:k]), k + 1
            b, i = arg(i)
            pre = "".join(_SUP.get(c, c) for c in root)
            rows = [" " * (len(pre) + 1) + "▁" * _w(b)]
            rows += [(pre + "√" if r == b[1] else " " * (len(pre) + 1)) + b[0][r] for r in range(len(b[0]))]
            atom = (rows, b[1] + 1)
        elif t in ("\\text", "\\mbox", "\\textrm", "\\textbf", "\\textit", "\\textsf"):
            s, i = _raw(tk, i)
            atom = ([s], 0)
        elif t in ("\\mathbb", "\\mathcal", "\\mathscr", "\\mathfrak", "\\mathbf", "\\mathrm", "\\mathit", "\\mathsf",
                   "\\mathtt", "\\boldsymbol", "\\bm", "\\operatorname", "\\operatorname*"):
            atom, i = arg(i)
            table = _BB if t == "\\mathbb" else _CAL if t in ("\\mathcal", "\\mathscr") else {}
            if table and len(atom[0]) == 1:
                atom = (["".join(table.get(c, c) for c in atom[0][0])], atom[1])
        elif t[1:] in _ACCENT or t == "\\underline" or t == "\\overrightarrow":
            b, i = arg(i)
            if t == "\\underline" and len(b[0]) == 1:
                atom = (b[0] + ["▔" * _w(b)], b[1])
            elif t in _TOP_MARK and len(b[0]) == 1 and _w(b) > 1:
                mark = _TOP_MARK[t]
                atom = ([mark * _w(b) if mark == "▁" else _fit(mark, _w(b))] + b[0], b[1] + 1)
            elif len(b[0]) == 1 and t[1:] in _ACCENT:
                atom = (["".join(c + _ACCENT[t[1:]] if c != " " else c for c in b[0][0])], b[1])
            else:
                atom = b
        elif t == "\\begin":
            name, i = _raw(tk, i)
            name = name.rstrip("*")
            if name == "array":
                _, i = arg(i)
            rows: list[list[Block]] = [[]]
            while i < len(tk):
                cell, i = _tex_seq(tk, i, frozenset({"&", "\\\\", "\\end"}))
                rows[-1].append(cell)
                if i >= len(tk):
                    break
                sep, i = tk[i], i + 1
                if sep == "&":
                    continue
                if sep == "\\\\":
                    rows.append([])
                    continue
                _, i = _raw(tk, i)  # \end{name}
                break
            while rows and all(c[0] == [""] for c in rows[-1]):
                rows.pop()
            if not rows:
                atom = ([""], 0)
            else:
                ncol = max(len(r) for r in rows)
                widths = [max((_w(r[c]) for r in rows if c < len(r)), default=0) for c in range(ncol)]
                aligned = name in ("aligned", "align", "split", "array", "alignedat")
                out: list[str] = []
                for r in rows:
                    r = r + [([""], 0)] * (ncol - len(r))
                    h = max(len(c[0]) for c in r)
                    cols = []
                    for c, blk in enumerate(r):
                        how = "l" if name == "cases" else ("r" if c == 0 else "l") if aligned else "c"
                        top = (h - len(blk[0])) // 2
                        pad = " " * widths[c]
                        cols.append([pad] * top + [_fit(x, widths[c], how) for x in blk[0]] + [pad] * (h - len(blk[0]) - top))
                    out += [("" if aligned else "  ").join(col[k] for col in cols) for k in range(h)]
                atom = _delim((out, (len(out) - 1) // 2), *_ENVS.get(name, ("", "")))
        elif t.startswith("\\"):
            name = t[1:]
            if name in _SPACE:
                atom = ([_SPACE[name]], 0)
            else:
                g = _SYMS.get(name) or (name if name in _FUNCS or len(name) == 1 else t)
                if name in _FUNCS:
                    nxt = tk[_skip(tk, i)] if _skip(tk, i) < len(tk) else ""
                    g += "" if nxt in ("", "(", "[", "^", "_", ")", "}", ",") else " "
                kind = "op" if g in _REL or (g in _BIN and (not items or last in ("op", "open"))) else "open" if g in _OPEN else ""
                spaced = g in _REL or (g in _BIN and bool(items) and last not in ("op", "open"))
                atom = ([f" {g} " if spaced else g], 0)
        else:
            g = {"-": "−", "'": "′", "~": " "}.get(t, t)
            if g == ":" and i < len(tk) and tk[i] == "=":
                g, i = "≔", i + 1
            spaced = g in _REL or (g in _BIN and bool(items) and last not in ("op", "open"))
            kind = "op" if g in _REL or g in _BIN else "open" if g in _OPEN else ""
            atom = ([f" {g} " if spaced else ", " if g == "," else g], 0)
        if one:
            return atom, i
        sup = sub = None
        while True:
            j = _skip(tk, i)
            if j < len(tk) and tk[j] in ("^", "_"):
                a, i = arg(j + 1)
                if len(a[0]) == 1:
                    a = ([a[0][0].replace(" ", "")], a[1])  # scripts are set tight
                sup, sub = (a, sub) if tk[j] == "^" else (sup, a)
            else:
                break
        if sup or sub:
            glyph = atom[0][0].strip() if len(atom[0]) == 1 else ""
            lin = lambda b, tab: None if b is None else ("".join(tab.get(c, c if c in tab.values() else "\0") for c in b[0][0]) if len(b[0]) == 1 else "\0")  # noqa: E731
            ls, lb = lin(sup, _SUP), lin(sub, _SUB)
            if glyph in _LIMITS:
                w = max(_w(x) for x in (sup, sub, atom) if x)
                parts = ([sup] if sup else []) + [atom] + ([sub] if sub else [])
                atom = ([_fit(r, w) for p in parts for r in p[0]], len(sup[0]) if sup else 0)
            elif "\0" not in (ls or "") + (lb or ""):
                atom = _hcat([atom, ([(lb or "") + (ls or "")], 0)])
            else:
                w = max(_w(x) for x in (sup, sub) if x)
                rows = ([_fit(r, w, "l") for r in sup[0]] if sup else []) + [" " * w] + ([_fit(r, w, "l") for r in sub[0]] if sub else [])
                atom = _hcat([atom, (rows, len(sup[0]) if sup else 0)])
        items.append(atom)
        last = kind
    return (_hcat(items) if items else ([""], 0)), i


def _math(code: str, width: int, colors: tuple) -> list[Text] | None:
    src = re.sub(r"^(\$\$|\\\[|\$)\s*|\s*(\$\$|\\\]|\$)$", "", code.strip())
    if not src or len(src) > 4000:
        return None
    groups, cur, depth = [], [], 0  # a line is one formula unless a {group} or environment is still open
    for line in src.splitlines():
        if not line.strip() and not cur:
            continue
        cur.append(line.strip())
        depth += line.count("{") - line.count("}") + len(re.findall(r"\\begin\b", line)) - len(re.findall(r"\\end\b", line))
        if depth <= 0:
            groups.append(" ".join(cur))
            cur, depth = [], 0
    if cur:
        groups.append(" ".join(cur))
    out: list[str] = []
    prev_tall = False
    for g in groups:
        tk = re.findall(r"\\[A-Za-z]+\*?|\\.|\s+|[{}^_&~]|.", g)
        i, parts = 0, []
        while i < len(tk):
            b, i = _tex_seq(tk, i, frozenset({"\\\\"}))
            parts.append(b)
            i += 1
        rows = [r.rstrip() for b in parts for r in b[0]]
        if out and (prev_tall or len(rows) > 1):
            out.append("")
        out += rows
        prev_tall = len(rows) > 1
    return [Text("  " + r, style=colors[1], no_wrap=True) for r in out]


# --- finance ----------------------------------------------------------------------------------------------------


def _fin(code: str, width: int, colors: tuple) -> list[Text] | None:
    fg, _info, ok, err, _warn, _accent, dim = colors[:7]
    items: list = []  # ("rule",) | ("row", cells, bold); the header is the first row and gets a rule under it
    after_rule = False
    for line in code.strip().splitlines():
        s = line.strip()
        if not s:
            continue
        if re.fullmatch(r"[\s|:─=-]{3,}", s) and re.search(r"[-─=]", s):
            if items and items[-1][0] != "rule":
                items.append(("rule",))
                after_rule = True  # the row after a rule is a subtotal: bold
            continue
        items.append(("row", [c.strip() for c in s.strip("|").split("|")], after_rule))
        if len(items) == 1:
            items.append(("rule",))
        after_rule = False
    rows = [it for it in items if it[0] == "row"]
    if not rows or len(rows) > 500:
        return None
    n = max(len(r[1]) for r in rows)
    shown = []  # (cells, colors, bold, header)
    for k, it in enumerate(items):
        if it[0] == "rule":
            shown.append(None)
            continue
        cells, hues = [], []
        for ci, c in enumerate(it[1] + [""] * (n - len(it[1]))):
            sign = 0
            if ci and k:
                neg = re.match(r"^\(.*\d.*\)\s*%?$", c) or re.match(r"^[-−–]\s*[$€£¥]?\s*\d", c)
                sign = -1 if neg else 1 if re.match(r"^\+\s*[$€£¥]?\s*\d", c) else 0
                if sign and c[0] in "+-−–" and re.search(r"(%|bps|pp|pts)$", c):
                    c = ("▲ " if sign > 0 else "▼ ") + c[1:].lstrip()
            cells.append(c)
            hues.append(err if sign < 0 else ok if sign > 0 else fg)
        shown.append((cells, hues, it[2], k == 0))
    widths = [max(cell_len(r[0][c]) for r in shown if r) for c in range(n)]
    total = 2 + sum(widths) + 2 * (n - 1)
    if total > width:
        widths[0] = max(8, widths[0] - (total - width))
        total = 2 + sum(widths) + 2 * (n - 1)
        if total > width:
            return None
    out: list[Text] = []
    for r in shown:
        if r is None:
            out.append(Text("  " + "─" * (total - 2), style=dim, no_wrap=True))
            continue
        cells, hues, bold, header = r
        line = Text("  ", no_wrap=True)
        for c in range(n):
            s = cells[c]
            if c == 0 and cell_len(s) > widths[0]:
                s = s[:widths[0] - 1] + "…"
            line.append(_fit(s, widths[c], "l" if c == 0 else "r"), style=("bold " if bold or header else "") + (fg if header else hues[c]))
            if c < n - 1:
                line.append("  ")
        out.append(line)
    return out


# --- chart ------------------------------------------------------------------------------------------------------


def _chart(code: str, width: int, colors: tuple) -> list[Text] | None:
    spec = json.loads(re.sub(r",(\s*[}\]])", r"\1", code.strip()))
    if not isinstance(spec, dict) or chart_.validate(spec):
        return None
    palette = [colors[k] for k in (5, 1, 2, 4, 7, 8)]
    return chart_.draw(spec, min(width - 2, 120), palette, colors[9])
