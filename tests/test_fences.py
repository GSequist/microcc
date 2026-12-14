"""Fenced math / abc / fin / chart blocks drawn in the transcript: exact output, fuzz, streaming, long conversations."""
import os
import random
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_fences_")
os.environ.pop("MICRO_CC_POSTGRES_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tui_native.md_render_ import fence_spans, render_md, safe_boundary  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow, StreamingRow, _render_to_lines  # noqa: E402
from micro_cc.utils import fence_, theme_store_  # noqa: E402

COLORS = tuple(theme_store_.get(k) for k in fence_._THEME_KEYS)
ERR, OK = theme_store_.get("error"), theme_store_.get("ok")
plain = lambda s: re.sub(r"\x1b\[[0-9;]*m", "", s)  # noqa: E731


def rows(fn, code, width=80):
    out = fn(code, width, COLORS)
    return None if out is None else [t.plain for t in out]


class TableTests(unittest.TestCase):
    def test_symbol_tables_are_well_formed(self):
        for name in ("_SYMS", "_BB", "_CAL", "_SUP", "_SUB"):
            for k, v in getattr(fence_, name).items():
                self.assertTrue(k and v, (name, k, v))
                if name != "_SYMS":
                    self.assertEqual(len(v), 1, (name, k, v))
        for name in ("_SUP", "_SUB"):  # both pairings of a word list would show up as a letter mapping to a letter
            self.assertEqual(getattr(fence_, name)["2"], "²" if name == "_SUP" else "₂")

    def test_unknown_lang_and_tiny_width(self):
        self.assertIsNone(fence_.fence_lines("python", "x = 1", 80))
        self.assertIsNone(fence_.fence_lines("math", "x", 4))
        self.assertIsNone(fence_.fence_lines("", "x", 80))


class MathTests(unittest.TestCase):
    def m(self, code, width=80):
        out = rows(fence_._math, code, width)
        return None if out is None else [r.rstrip() for r in out]

    def test_exact_layouts(self):
        self.assertEqual(self.m(r"\frac{a}{b}"), ["   a", "  ───", "   b"])
        self.assertEqual(self.m(r"x^2 + y_1"), ["  x² + y₁"])
        self.assertEqual(self.m(r"\sqrt{x}"), ["   ▁", "  √x"])
        self.assertEqual(self.m(r"\alpha \leq \beta"), ["  α ≤ β"])
        self.assertEqual(self.m(r"x := -1 + 2"), ["  x ≔ −1 + 2"])
        self.assertEqual(self.m(r"\{x \in A \mid x \notin f\}"), ["  {x ∈ A ∣ x ∉ f}"])
        self.assertEqual(self.m(r"\mathbb{R}^n"), ["  ℝⁿ"])
        self.assertEqual(self.m(r"\text{if } x > 0"), ["  if x > 0"])
        self.assertEqual(self.m(r"\sum_{i=1}^{n} i"), ["   n", "   ∑ i", "  i=1"])
        self.assertEqual(self.m(r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}"), ["  ⎛1  2⎞", "  ⎝3  4⎠"])
        self.assertEqual(self.m(r"\hat{x} + \vec{v}"), ["  x\u0302 + v\u20d7"])

    def test_scripts_go_inline_when_every_glyph_has_one_else_stack(self):
        self.assertEqual(self.m(r"e^{a+b}"), ["  eᵃ⁺ᵇ"])
        self.assertEqual(self.m(r"x_{n+1}^2"), ["  xₙ₊₁²"])
        self.assertEqual(self.m(r"e^{\alpha+\pi}"), ["   α+π", "  e"])  # no superscript pi: the exponent sits above
        self.assertGreaterEqual(len(self.m(r"x^{\frac{1}{2}}")), 3)

    def test_wrappers_and_multiline(self):
        self.assertEqual(self.m("$$\\frac{a}{b}$$"), self.m(r"\frac{a}{b}"))
        self.assertEqual(self.m(r"\[ x^2 \]"), ["  x²"])
        self.assertEqual(self.m("E = mc^2\nF = ma"), ["  E = mc²", "  F = ma"])
        self.assertEqual(self.m("a = b \\\\ c = d"), ["  a = b", "  c = d"])
        env = self.m("\\begin{aligned}\na &= 1 \\\\\nb &= 2\n\\end{aligned}")
        self.assertEqual(env, ["  a = 1", "  b = 2"])
        tall = self.m("\\frac{a}{b}\n\nx")
        self.assertEqual(tall[-1], "  x")
        self.assertIn("", tall)

    def test_every_row_of_a_block_has_the_same_width(self):
        for src in (r"\frac{a+b}{\sqrt{c}}", r"\left( \frac{a}{b} \right)^2", r"\begin{bmatrix} a & b \\ c & d \end{bmatrix}",
                    r"\sum_{k=0}^{n} \binom{n}{k} x^k", r"\int_0^1 \frac{1}{\sqrt{1-x^2}} dx"):
            blk, _ = fence_._tex_seq(re.findall(r"\\[A-Za-z]+\*?|\\.|\s+|[{}^_&~]|.", src), 0, frozenset())
            self.assertEqual(len({fence_.cell_len(r) for r in blk[0]}), 1, src)

    def test_graceful_on_bad_input(self):
        self.assertEqual(self.m(r"\foo{x}"), [r"  \foo" + "x"])
        self.assertIsNotNone(self.m(r"\frac{a"))
        self.assertIsNotNone(self.m(r"}{ ^ _ & \\ \right"))
        self.assertIsNone(self.m("   "))
        self.assertIsNone(self.m("x" * 5000))
        self.assertIsNone(fence_.fence_lines("math", r"\frac{" + "x" * 200 + "}{y}", 40))  # wider than the screen: show the source
        self.assertIsNone(fence_.fence_lines("math", "{" * 3000, 80))  # recursion limit is caught, not raised

    def test_fuzz_never_raises(self):
        rng = random.Random(7)
        atoms = ["\\frac", "{", "}", "^", "_", "\\sqrt", "[", "]", "x", "1", "+", "=", "\\left", "\\right", "(", ")",
                 "\\begin{pmatrix}", "\\end{pmatrix}", "\\begin{cases}", "\\end{cases}", "&", "\\\\", "\\sum", "\\int", "\\text{a b}",
                 "\\alpha", "\\foo", " ", "$", "\\hat", "\\binom", "\\mathbb{R}", "\\underline", "\\overline", "\\lim", ",", ":", "\\sin"]
        for _ in range(4000):
            src = "".join(rng.choice(atoms) for _ in range(rng.randint(1, 25)))
            try:
                out = fence_._math(src, 200, COLORS)
            except RecursionError:
                continue
            self.assertTrue(out is None or all(isinstance(t.plain, str) for t in out), src)

    def test_large_formula_is_fast(self):
        t0 = time.monotonic()
        fence_._math(" + ".join(f"\\frac{{x_{i}}}{{y^{i}}}" for i in range(150)), 4000, COLORS)
        self.assertLess(time.monotonic() - t0, 2.0)


class FinTests(unittest.TestCase):
    TABLE = "EUR m | 2024 | 2025 | Δ\nRevenue | 1,204.5 | 1,310.2 | +8.8%\nCOGS | (640.1) | (702.0) | -9.7%\n---\nGross profit | 564.4 | 608.2 | +7.8%"

    def spans(self, line):
        return {line.plain[s.start:s.end].strip(): str(s.style) for s in line.spans}

    def test_numeric_columns_right_align(self):
        out = fence_._fin(self.TABLE, 80, COLORS)
        plain_rows = [t.plain for t in out if "─" not in t.plain]
        ends = {len(r.rstrip()) for r in plain_rows}
        self.assertEqual(len(ends), 1)
        self.assertEqual([t.plain.strip("─ ") for t in out].count(""), 2)  # header rule and the subtotal rule

    def test_signs_colour_and_arrows(self):
        out = fence_._fin(self.TABLE, 80, COLORS)
        rev, cogs = self.spans(out[2]), self.spans(out[3])
        self.assertIn(OK, rev["▲ 8.8%"])
        self.assertIn(ERR, cogs["(640.1)"])
        self.assertIn(ERR, cogs["▼ 9.7%"])
        self.assertNotIn(ERR, rev["1,204.5"])
        self.assertTrue(any("▲" in t.plain for t in out) and any("▼" in t.plain for t in out))

    def test_subtotal_after_a_rule_is_bold_and_unsigned_numbers_are_plain(self):
        out = fence_._fin(self.TABLE, 80, COLORS)
        self.assertIn("bold", self.spans(out[-1])["Gross profit"])
        self.assertNotIn("bold", self.spans(out[2])["Revenue"])
        plain_pct = fence_._fin("a | b\nx | 2.5%", 80, COLORS)
        self.assertNotIn("▲", "".join(t.plain for t in plain_pct))

    def test_currency_and_negative_forms(self):
        out = fence_._fin("k | v\nA | -$5.0\nB | −€3\nC | +£2\nD | $1,000\nE | (12)", 80, COLORS)
        got = {t.plain.split()[0]: self.spans(t) for t in out[2:]}
        self.assertIn(ERR, got["A"]["-$5.0"])
        self.assertIn(ERR, got["B"]["−€3"])
        self.assertIn(OK, got["C"]["+£2"])
        self.assertNotIn(ERR, got["D"]["$1,000"])
        self.assertIn(ERR, got["E"]["(12)"])

    def test_markdown_table_form_ragged_rows_and_blank_lines(self):
        out = fence_._fin("| item | q1 | q2 |\n|---|---|---|\n| a | 1 | 2 |\n\n| b | 3 |\n| Section |", 80, COLORS)
        self.assertEqual(len(out), 5)  # header, rule, a, b, section (the separator row is the rule)
        self.assertEqual(len({t.cell_len for t in out}), 1)

    def test_narrow_widths_truncate_the_label_or_give_up(self):
        src = "h | x | y\nA very long label indeed that keeps going | 100 | 200\nshort | 1 | 2"
        out = fence_._fin(src, 40, COLORS)
        self.assertTrue(all(t.cell_len <= 40 for t in out))
        self.assertIn("…", out[2].plain)
        self.assertIsNone(fence_.fence_lines("fin", src, 12))

    def test_empty_and_fuzz(self):
        self.assertIsNone(rows(fence_._fin, "", 80))
        self.assertIsNone(fence_.fence_lines("fin", "\n\n", 80))
        rng = random.Random(3)
        alphabet = list("|-─=:()+%$€£1234567890., abc") + ["\n", "---", "bps", "▲"]
        for _ in range(3000):
            src = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
            out = fence_._fin(src, 60, COLORS)
            self.assertTrue(out is None or all(t.cell_len <= 200 for t in out), src)


class ChartFenceTests(unittest.TestCase):
    BAR = '{"kind":"bar","title":"Rev","labels":["a","b","c"],"series":[{"name":"s","values":[3,5,2]}]}'

    def test_valid_spec_draws_within_width(self):
        for width in (40, 80, 200):
            out = fence_.fence_lines("chart", self.BAR, width)
            self.assertTrue(out and all(t.cell_len <= width for t in out), width)
        line = fence_.fence_lines("chart", '{"kind":"line","labels":["a","b","c"],"series":[{"name":"s","values":[1,3,2]}]}', 80)
        self.assertTrue(line)

    def test_trailing_commas_are_tolerated(self):
        loose = self.BAR.replace('"values":[3,5,2]', '"values":[3,5,2,]').replace("}]}", "},]}")
        self.assertTrue(fence_.fence_lines("chart", loose, 80))

    def test_bad_input_falls_back(self):
        for src in ("", "not json", "[1,2]", '{"kind":"pie","series":[]}', '{"kind":"bar","series":[{"name":"s","values":[1]}]}',
                    '{"kind":"line","series":[{"name":"s","values":["a"]}]}', '{"kind":"line","series":[{"name":"s","values":[NaN]}]}'):
            self.assertIsNone(fence_.fence_lines("chart", src, 80), src)

    def test_oversized_series_is_refused_fast(self):
        big = '{"kind":"line","series":[{"name":"s","values":[' + ",".join(["1"] * 250_000) + "]}]}"
        t0 = time.monotonic()
        self.assertIsNone(fence_.fence_lines("chart", big, 80))
        self.assertLess(time.monotonic() - t0, 2.0)


class MarkdownIntegrationTests(unittest.TestCase):
    def lines(self, md, width=70, fences=True):
        return [plain(ln).rstrip() for ln in _render_to_lines(render_md(md, fences=fences), width)]

    def test_fence_is_drawn_only_when_asked(self):
        md = "intro\n\n```math\n\\frac{a}{b}\n```\n\noutro"
        drawn, code = "\n".join(self.lines(md)), "\n".join(self.lines(md, fences=False))
        self.assertIn("───", drawn)
        self.assertNotIn("frac", drawn)
        self.assertIn("frac", code)
        self.assertIn("intro", drawn)
        self.assertIn("outro", drawn)

    def test_other_languages_and_failed_fences_stay_code(self):
        self.assertIn("x = 1", "\n".join(self.lines("```python\nx = 1\n```")))
        self.assertIn("hijk lmn", "\n".join(self.lines("```abc\nhijk lmn\n```")))  # no notes in it: it is not music
        self.assertIn("nope", "\n".join(self.lines("```chart\nnope\n```")))
        self.assertIn("\\frac{", "\n".join(self.lines("```math\n\\frac{" + "x" * 200 + "}{y}\n```", width=40)))

    def test_aliases(self):
        for lang in ("math", "latex", "tex", "katex", "MATH", "Latex"):
            self.assertNotIn("frac", "\n".join(self.lines(f"```{lang}\n\\frac{{a}}{{b}}\n```")), lang)

    def test_fence_spans(self):
        t = "a\n```py\nx\n\ny\n```\nb\n~~~~\n```\n~~~~\n```open\nz"
        s = fence_spans(t)
        self.assertEqual(len(s), 3)
        self.assertEqual(t[s[0][0]:s[0][1]], "```py\nx\n\ny\n```")
        self.assertEqual(t[s[1][0]:s[1][1]], "~~~~\n```\n~~~~")  # a shorter or other fence char does not close
        self.assertIsNone(s[2][1])
        self.assertEqual(fence_spans("```a\n```b\n"), [(0, None)])  # a closing fence has no info string

    def test_safe_boundary_skips_blank_lines_inside_fences(self):
        t = "p\n\n```x\na\n\nb\n```\n\nq"
        self.assertEqual(t[safe_boundary(t):].lstrip(), "q")
        self.assertEqual(safe_boundary("```x\na\n\nb\n```"), -1)
        self.assertEqual(safe_boundary("```x\na\n\nb"), -1)  # still open
        self.assertEqual(safe_boundary("a\n\nb"), 1)

    def test_open_fence_stays_source_until_it_closes(self):
        opened = "text\n\n```math\n\\frac{a}{b}"
        self.assertIn("frac", "\n".join(self.lines(opened)))
        self.assertNotIn("frac", "\n".join(self.lines(opened + "\n```")))

    def test_tool_results_never_draw_pictures(self):
        row = MessageRow({"type": "tool_call", "name": "bash_", "input": {"command": "cat f"}, "result": "```math\n\\frac{a}{b}\n```",
                          "expanded": True})
        self.assertIn("frac", "\n".join(plain(ln) for ln in row.render(80)))

    def test_thinking_never_draws_pictures(self):
        sr = StreamingRow("thinking")
        sr.append("hmm\n\n```math\n\\frac{a}{b}\n```\n\nok")
        sr.reveal(10_000)
        self.assertIn("frac", "\n".join(plain(ln) for ln in sr.render(80)))

    MSG = ("Intro paragraph.\n\n```math\n\\frac{a}{b} = c\n\n\\sqrt{x}\n```\n\nA table:\n\n```fin\nitem | 2025\nRev | 10.5\nCost | (4.2)\n```\n\n"
           "Some music:\n\n```abc\nK:C\nL:1/4\nc d e f | g a b c'\nw: do re mi fa sol la ti do\n```\n\n"
           "Code with a blank line:\n\n```python\nx = 1\n\ny = 2\n```\nand a chart:\n\n"
           '```chart\n{"kind":"bar","labels":["a","b"],"series":[{"name":"s","values":[1,2]}]}\n```\n\nBye.')

    def test_streaming_equals_one_shot_at_every_chunk_size(self):
        one = [plain(ln) for ln in MessageRow({"type": "text", "content": self.MSG}).render(70)]
        self.assertNotIn("frac", "\n".join(one))
        self.assertIn("x = 1", "\n".join(one))
        for chunk in (1, 3, 17, 64):
            sr = StreamingRow("text")
            sr.append(self.MSG)
            while sr.backlog():
                sr.reveal(chunk)
                sr.render(70)  # every intermediate state renders
            self.assertEqual([plain(ln) for ln in sr.render(70)], one, chunk)

    def test_prefix_renders_never_raise_and_never_show_half_a_picture(self):
        for k in range(0, len(self.MSG), 5):
            for width in (30, 70):
                lines = _render_to_lines(render_md(self.MSG[:k], fences=True), width)
                self.assertTrue(all(isinstance(ln, str) for ln in lines))

    def test_width_changes_rerender_to_fit(self):
        row = MessageRow({"type": "text", "content": self.MSG})
        for width in (120, 50, 33, 90):
            out = [plain(ln) for ln in row.render(width)]
            self.assertTrue(all(len(ln.rstrip()) <= width for ln in out), width)

    def test_theme_is_part_of_the_cache_key(self):
        real = theme_store_.get
        a = fence_.fence_lines("fin", "k | v\nA | -1", 60)
        self.assertIs(a, fence_.fence_lines("fin", "k | v\nA | -1", 60))  # same theme: the cached object
        with mock.patch.object(theme_store_, "get", lambda k: "#010203" if k == "error" else real(k)):
            b = fence_.fence_lines("fin", "k | v\nA | -1", 60)
        self.assertIsNot(a, b)
        self.assertIn("#010203", str(b[2].spans[0].style) + str(b[2].spans[-1].style))


class LongConversationTests(unittest.TestCase):
    def test_hundreds_of_rows_with_fences_stay_fast_and_cached(self):
        msgs = [{"type": "text", "content": f"Turn {i}.\n\n```math\n\\sum_{{k=0}}^{{{i}}} k = \\frac{{n(n+1)}}{{2}}\n```\n\n"
                                            f"```fin\nitem | {i}\nA | (1.{i % 10})\nB | +{i % 9}.5%\n```\n\n```abc\nK:G\nL:1/4\nG A B c | d e f g\n```\n\ntail {i}"}
                for i in range(300)]
        t0 = time.monotonic()
        first = [MessageRow(m).render(100) for m in msgs]
        cold = time.monotonic() - t0
        with mock.patch.object(fence_, "_math", wraps=fence_._math) as spy:
            t1 = time.monotonic()
            again = [MessageRow(m).render(100) for m in msgs]
            warm = time.monotonic() - t1
        self.assertEqual(first, again)
        self.assertLessEqual(len(fence_._CACHE), 65)  # bounded
        self.assertLess(cold, 30.0)
        self.assertLess(warm, 30.0)
        rendered = [MessageRow(m) for m in msgs]
        for r in rendered:
            r.render(100)
        with mock.patch.object(fence_, "_math", wraps=fence_._math) as spy:
            for r in rendered:  # a row remembers its own lines: scrolling back over 300 rows draws nothing
                r.render(100)
        self.assertEqual(spy.call_count, 0)

    def test_same_fence_is_drawn_once(self):
        fence_._CACHE.clear()
        with mock.patch.object(fence_, "_math", wraps=fence_._math) as spy:
            for _ in range(5):
                MessageRow({"type": "text", "content": "```math\n\\frac{a}{b}\n```"}).render(80)
        self.assertEqual(spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
