"""Fenced mermaid / tree / logic / goban blocks: exact output, structural properties on random graphs, fuzz."""
import os
import random
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ["HOME"] = tempfile.mkdtemp(prefix="mcc_fence_grid_")
os.environ.pop("MICRO_CC_POSTGRES_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from micro_cc.tui_native.md_render_ import render_md  # noqa: E402
from micro_cc.tui_native.message_row_ import MessageRow, StreamingRow, _render_to_lines  # noqa: E402
from micro_cc.utils import fence_, fence_grid_ as grid, theme_store_  # noqa: E402

COLORS = tuple(theme_store_.get(k) for k in fence_._THEME_KEYS)
plain = lambda s: re.sub(r"\x1b\[[0-9;]*m", "", s)  # noqa: E731
LINES = set("│─┌┐└┘├┤┬┴┼┃━┏┓┗┛┣┫┳┻╋┆┄▲▼◀▶ox")


def rows(fn, code, width=90):
    out = fn(code, width, COLORS)
    return None if out is None else [t.plain for t in out]


def parse_flow(code):
    nodes, edges = {}, []
    for line in code.strip().splitlines():
        for part in line.split(";"):
            if part.strip():
                grid._flow_line(part.strip(), nodes, edges)
    return nodes, edges


class TreeTests(unittest.TestCase):
    def t(self, code, width=80):
        return rows(grid.tree, code, width)

    def test_outline_becomes_branches(self):
        self.assertEqual(self.t("src/\n  a.py\n  b/\n    c.py\ntests/"), ["  src/", "  ├── a.py", "  └── b/", "      └── c.py", "  tests/"])
        out = self.t("root\n  a\n    a1\n    a2\n  b\n    b1")
        self.assertEqual(out, ["  root", "  ├── a", "  │   ├── a1", "  │   └── a2", "  └── b", "      └── b1"])

    def test_bullets_tabs_and_a_forest(self):
        self.assertEqual(self.t("- a\n  - b\n  - c\n- d"), ["  a", "  ├── b", "  └── c", "  d"])
        self.assertEqual(self.t("a\n\tb\n\t\tc"), ["  a", "  └── b", "      └── c"])
        self.assertEqual(self.t("* a\n* b"), ["  a", "  b"])

    def test_an_already_drawn_tree_redraws_to_itself(self):
        drawn = ["  .", "  ├── src", "  │   ├── a.py", "  │   └── b.py", "  └── README.md"]
        again = self.t("\n".join(r[2:] for r in drawn))
        self.assertEqual(again, drawn)
        self.assertEqual(self.t("\n".join(again)), drawn)

    def test_comments_and_dirs_are_styled(self):
        out = grid.tree("src/   # code\n  a.py  // entry", 80, COLORS)
        self.assertIn("bold", str(out[0].spans[-2].style) + str(out[0].spans[0].style))
        self.assertTrue(any("# code" in out[0].plain[s.start:s.end] for s in out[0].spans))

    def test_limits_and_blank(self):
        self.assertIsNone(self.t(""))
        self.assertIsNone(self.t("\n\n  \n"))
        self.assertIsNone(self.t("\n".join(f"n{i}" for i in range(600))))

    def test_deep_and_irregular_indent(self):
        out = self.t("a\n      b\n  c\n    d\ne")
        self.assertEqual(len(out), 5)
        self.assertTrue(out[1].lstrip().startswith(("├", "└")))

    def test_fuzz(self):
        rng = random.Random(1)
        alphabet = list("ab/ \t-*+│├└─#") + ["\n", "  ", "// "]
        for _ in range(2000):
            src = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
            out = self.t(src, 200)
            self.assertTrue(out is None or all(isinstance(r, str) for r in out), src)


class LogicTests(unittest.TestCase):
    def body(self, code):
        """The 0/1 digits of each data row of the table."""
        return [re.findall(r"[01]", r) for r in rows(grid.logic, code, 100) if re.match(r"\s*│ [01] ", r)]

    def final_column(self, code):
        return "".join(r[-1] for r in self.body(code))

    def test_basic_operators(self):
        self.assertEqual(self.final_column("A & B"), "0001")
        self.assertEqual(self.final_column("A | B"), "0111")
        self.assertEqual(self.final_column("!A"), "10")
        self.assertEqual(self.final_column("A ^ B"), "0110")
        self.assertEqual(self.final_column("A -> B"), "1101")
        self.assertEqual(self.final_column("A <-> B"), "1001")
        self.assertEqual(self.final_column("A nand B"), "1110")
        self.assertEqual(self.final_column("A NOR B"), "1000")
        self.assertEqual(self.final_column("A xnor B"), "1001")

    def test_spellings_agree(self):
        base = self.final_column("A & !B | C")
        for alt in ("A AND NOT B OR C", "A ∧ ¬B ∨ C", "A && ~B || C", "A * !B + C", "a and not b or c".upper()):
            self.assertEqual(self.final_column(alt), base, alt)

    def test_precedence_and_associativity(self):
        self.assertEqual(self.final_column("A | B & C"), self.final_column("A | (B & C)"))
        self.assertNotEqual(self.final_column("A | B & C"), self.final_column("(A | B) & C"))
        self.assertEqual(self.final_column("A -> B -> C"), self.final_column("A -> (B -> C)"))
        self.assertNotEqual(self.final_column("A -> B -> C"), self.final_column("(A -> B) -> C"))
        self.assertEqual(self.final_column("!!A"), "01")
        self.assertEqual(self.final_column("!A & B"), self.final_column("(!A) & B"))
        self.assertEqual(self.final_column("A ^ B | C"), self.final_column("(A ^ B) | C"))

    def test_constants_and_row_order(self):
        self.assertEqual(self.final_column("A | 1"), "11")
        self.assertEqual(self.final_column("A & 0"), "00")
        self.assertEqual(["".join(r[:2]) for r in self.body("A & B")], ["00", "01", "10", "11"])  # counting up, first variable is the high bit

    def test_formatting_uses_minimal_parentheses(self):
        out = rows(grid.logic, "(A & B) | C", 100)
        self.assertIn("A ∧ B ∨ C", out[1])
        out = rows(grid.logic, "A & (B | C)", 100)
        self.assertIn("A ∧ (B ∨ C)", out[1])
        out = rows(grid.logic, "!(A & B)", 100)
        self.assertIn("¬(A ∧ B)", out[1])
        out = rows(grid.logic, "(A -> B) -> C", 100)
        self.assertIn("(A → B) → C", out[1])

    def test_steps_for_one_expression_and_verdicts(self):
        out = rows(grid.logic, "(A & B) | !C", 100)
        self.assertIn("A ∧ B", out[1])
        self.assertIn("¬C", out[1])
        self.assertTrue(out[-1].strip().startswith("satisfiable"))
        self.assertTrue(rows(grid.logic, "A | !A", 100)[-1].strip().startswith("tautology"))
        self.assertTrue(rows(grid.logic, "A & !A", 100)[-1].strip().startswith("contradiction"))

    def test_two_expressions_are_compared(self):
        self.assertIn("equivalent: the columns match", rows(grid.logic, "!(A & B)\n!A | !B", 100)[-1])
        self.assertIn("not equivalent", rows(grid.logic, "A & B\nA | B", 100)[-1])
        three = rows(grid.logic, "A\nB\nC", 100)
        self.assertNotIn("equivalent", three[-1])

    def test_wide_tables_drop_the_steps(self):
        src = "(A & B) | (C & D) | (!A & !D)"
        wide, narrow = rows(grid.logic, src, 200), rows(grid.logic, src, 70)
        self.assertLess(len(narrow[1]), len(wide[1]))
        self.assertTrue(all(len(r) <= 70 for r in narrow))
        self.assertIsNone(fence_.fence_lines("logic", src, 40))  # not even the final column fits: show the source

    def test_limits_and_errors(self):
        self.assertIsNone(fence_.fence_lines("logic", "A & B & C & D & E & F & G", 100))  # 7 variables: 128 rows
        for bad in ("", "A &", "& A", "(A", "A )", "A B", "A & & B", "A $ B", "->"):
            self.assertIsNone(fence_.fence_lines("logic", bad, 100), bad)
        self.assertIsNotNone(fence_.fence_lines("logic", "A & B & C & D & E & F", 200))

    def test_fuzz_only_value_errors(self):
        rng = random.Random(5)
        atoms = ["A", "B", "c", "(", ")", "&", "|", "!", "->", "<->", "^", "AND", "or", "not", "1", "0", " ", "∧", "¬", "xor"]
        for _ in range(4000):
            src = " ".join(rng.choice(atoms) for _ in range(rng.randint(0, 14)))
            try:
                out = grid.logic(src, 100, COLORS)
            except (ValueError, RecursionError):
                continue
            self.assertTrue(out is None or out, src)
        self.assertIsNone(fence_.fence_lines("logic", "(" * 800 + "A" + ")" * 800, 100))


class GobanTests(unittest.TestCase):
    def g(self, code, width=90):
        return rows(grid.goban, code, width)

    def test_stones_land_on_their_points(self):
        out = self.g("size 9\nB: D4\nW: E5")
        flat = {r: ln for r, ln in enumerate(out)}
        row4 = next(ln for ln in out if re.match(r"\s*4 ", ln))
        row5 = next(ln for ln in out if re.match(r"\s*5 ", ln))
        header = out[0]
        col_d, col_e = header.index("D"), header.index("E")
        self.assertEqual(row4[col_d], "●")  # black is a filled stone, white a ring: readable without colour too
        self.assertEqual(row5[col_e], "○")
        self.assertEqual(sum(ln.count("●") + ln.count("○") for ln in flat.values()), 2)

    def test_black_and_white_differ_by_style(self):
        out = grid.goban("size 9\nB: D4\nW: E5", 90, COLORS)
        style_of = lambda glyph: [str(s.style) for ln in out for s in ln.spans if ln.plain[s.start:s.end] == glyph]  # noqa: E731
        self.assertTrue(all("#111111" in x for x in style_of("●")) and style_of("●"))
        self.assertTrue(all("#fbf8ee" in x for x in style_of("○")) and style_of("○"))

    def test_columns_skip_i_and_rows_count_from_the_bottom(self):
        out = self.g("size 19\nB: J10 T19 A1")
        self.assertIn("J", out[0])
        self.assertNotIn("I", out[0])
        self.assertEqual(out[0].split()[-1], "T")
        self.assertEqual(sum(ln.count("●") for ln in out), 3)
        top = next(ln for ln in out if re.match(r"\s*19 ", ln))
        self.assertEqual(top[out[0].index("T")], "●")
        bottom = next(ln for ln in out if re.match(r"\s*1 ", ln))
        self.assertEqual(bottom[out[0].index("A")], "●")

    def test_size_is_inferred_from_the_points(self):
        self.assertEqual(len(self.g("B: D4")), 11)      # 9 rows + two letter rows
        self.assertEqual(len(self.g("B: K10")), 15)     # 13
        self.assertEqual(len(self.g("B: Q16")), 21)     # 19
        self.assertEqual(len(self.g("9x9\nB: D4")), 11)

    def test_star_points(self):
        stars = lambda size: sum(ln.count("╋") for ln in self.g(f"size {size}"))  # noqa: E731
        self.assertEqual((stars(9), stars(13), stars(19)), (5, 5, 9))
        self.assertEqual(stars(7), 0)

    def test_last_move_marks(self):
        out = "\n".join(self.g("size 9\nB: D4\nW: E5\nlast: E5"))
        self.assertIn("◎", out)
        out = "\n".join(self.g("size 9\nB: D4\nW: E5\nlast: D4"))
        self.assertIn("◉", out)

    def test_diagram_form(self):
        out = self.g(". . . . .\n. X O . .\n. . X . .\n. O . . .\n. . . . .")
        self.assertEqual((sum(ln.count("●") for ln in out), sum(ln.count("○") for ln in out)), (2, 2))
        self.assertEqual(len(out), 7)
        self.assertIsNone(self.g(". . . .\n. X O .\n. . . ."))  # not square

    def test_rejects_bad_input(self):
        for bad in ("", "size 9\nB: I4", "size 9\nB: D10", "size 9\nB: D0", "B: D4\nW: D4", "size 2\nB: A1", "size 30\nB: A1",
                    "hello", "B: Z99", "X O\nB: D4"):
            self.assertIsNone(fence_.fence_lines("goban", bad, 90), bad)

    def test_go_language_fences_are_left_alone(self):
        self.assertIsNone(fence_.fence_lines("go", "package main\nfunc main() {}", 90))
        self.assertIsNone(fence_.fence_lines("golang", "B: D4", 90))

    def test_fits_the_screen(self):
        out = self.g("size 19\nB: D4", 90)
        self.assertTrue(all(len(r) <= 90 for r in out))
        self.assertIsNone(fence_.fence_lines("goban", "size 19\nB: D4", 30))

    def test_fuzz(self):
        rng = random.Random(9)
        alphabet = list("BWbw:ABCDEFGHJKL0123456789 .xXoO●\n") + ["size ", "last:", "9x9", "#"]
        for _ in range(3000):
            src = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
            try:
                out = grid.goban(src, 120, COLORS)
            except ValueError:
                continue
            self.assertTrue(out is None or out, src)


class FlowParseTests(unittest.TestCase):
    def test_shapes_and_text(self):
        nodes, edges = parse_flow('A[Rect] --> B(Round) --> C([Pill]) --> D((Circle)) --> E{Dec} --> F{{Hex}} --> G[(Db)] --> H[[Sub]] --> I>Flag]')
        self.assertEqual([n["shape"] for n in nodes.values()], ["rect", "round", "stadium", "circle", "diamond", "hex", "cyl", "sub", "rect"])
        self.assertEqual([n["text"] for n in nodes.values()][:3], ["Rect", "Round", "Pill"])
        self.assertEqual(len(edges), 8)

    def test_links(self):
        cases = {"A --> B": ("solid", "", ">", ""), "A --- B": ("solid", "", "", ""), "A -.-> B": ("dotted", "", ">", ""),
                 "A ==> B": ("thick", "", ">", ""), "A <--> B": ("solid", ">", ">", ""), "A --o B": ("solid", "", "o", ""),
                 "A --x B": ("solid", "", "x", ""), "A ~~~ B": ("none", "", "", ""), "A -->|yes| B": ("solid", "", ">", "yes"),
                 "A -- yes --> B": ("solid", "", ">", "yes"), "A == big ==> B": ("thick", "", ">", "big"),
                 "A -. maybe .-> B": ("dotted", "", ">", "maybe"), "A ---> B": ("solid", "", ">", "")}
        for src, (style, ah, bh, text) in cases.items():
            _, (e,) = parse_flow(src)
            self.assertEqual((e["style"], e["ah"], e["bh"], e["text"]), (style, ah, bh, text), src)

    def test_chains_groups_and_quoting(self):
        nodes, edges = parse_flow('A & B --> C & D')
        self.assertEqual([(e["a"], e["b"]) for e in edges], [("A", "C"), ("A", "D"), ("B", "C"), ("B", "D")])
        nodes, edges = parse_flow('A["has (parens) and [brackets]"] --> B')
        self.assertEqual(nodes["A"]["text"], "has (parens) and [brackets]")
        nodes, _ = parse_flow('A[line one<br/>line two] --> B')
        self.assertEqual(nodes["A"]["text"], "line one\nline two")
        nodes, _ = parse_flow("A:::cls --> B")
        self.assertIn("A", nodes)
        nodes, edges = parse_flow("A --> B; B --> C")
        self.assertEqual(len(edges), 2)

    def test_redefinition_keeps_the_latest_text(self):
        nodes, _ = parse_flow("A --> B\nA[Start here] --> C")
        self.assertEqual(nodes["A"]["text"], "Start here")

    def test_garbage_is_a_value_error(self):
        for bad in ("A -->", "--> B", "A[unclosed", 'A["x] --> B', "A ??? B", "A --> B ???"):
            with self.assertRaises(ValueError, msg=bad):
                parse_flow(bad)


class FlowDrawTests(unittest.TestCase):
    def m(self, code, width=100):
        return rows(grid.mermaid, code, width)

    def test_text_and_arrows_appear(self):
        out = "\n".join(self.m("graph TD\n A[Start] --> B{OK?}\n B -->|yes| C[Go]\n B -->|no| D[Stop]"))
        for word in ("Start", "OK?", "Go", "Stop", "yes", "no", "▼"):
            self.assertIn(word, out)

    def test_direction_changes_the_shape_of_the_picture(self):
        td = self.m("graph TD\n A --> B --> C")
        lr = self.m("graph LR\n A --> B --> C")
        self.assertGreater(len(td), len(lr))
        self.assertGreater(max(map(len, lr)), max(map(len, td)))
        self.assertIn("▶", "\n".join(lr))

    def test_edge_styles_draw_differently(self):
        self.assertIn("┆", "\n".join(self.m("graph TD\n A -.-> B")))
        self.assertIn("┃", "\n".join(self.m("graph TD\n A ==> B")))
        self.assertNotIn("▼", "\n".join(self.m("graph TD\n A --- B")))
        none = "\n".join(self.m("graph TD\n A ~~~ B"))
        self.assertEqual(none.count("│"), 4)  # just the two boxes: nothing between them
        self.assertNotIn("▼", none)

    def test_two_way_and_back_edges_have_two_arrowheads_apart(self):
        out = "\n".join(self.m("graph TD\n A --> B\n B --> A"))
        self.assertIn("▼", out)
        self.assertIn("▲", out)
        self.assertEqual(out.count("▼"), 1)

    def test_self_loop_is_marked(self):
        self.assertIn("↺", "\n".join(self.m("graph TD\n A[Retry] --> A\n A --> B")))

    def test_cycles_terminate(self):
        out = self.m("graph TD\n A --> B --> C --> A")
        self.assertIsNotNone(out)

    def test_wide_graph_falls_back_to_the_other_direction(self):
        src = "graph LR\n A[Alpha] --> B[Bravo] --> C[Charlie] --> D[Delta] --> E[Echo] --> F[Foxtrot]"
        lr = self.m(src, 200)
        narrow = self.m(src, 40)
        self.assertIsNotNone(narrow)
        self.assertTrue(all(len(r) <= 45 for r in narrow))
        self.assertGreater(len(narrow), len(lr))

    def test_fits_or_falls_back_to_source(self):
        chain = fence_.fence_lines("mermaid", "graph LR\n" + " --> ".join(f"Node{i}" for i in range(15)), 40)
        self.assertTrue(chain and all(t.cell_len <= 40 for t in chain))  # too wide as a row: drawn as a column instead
        wide = "graph TD\n" + "\n".join(" --> ".join(f"N{i}x{j}" for j in range(8)) for i in range(8))
        self.assertIsNone(fence_.fence_lines("mermaid", wide, 40))  # too wide either way: the source is shown
        self.assertIsNone(fence_.fence_lines("mermaid", "graph TD\n" + "\n".join(f"A{i} --> A{i + 1}" for i in range(70)), 120))

    def test_other_mermaid_types_and_garbage_fall_back(self):
        for src in ("gantt\n title x\n section a\n t :a1, 2024-01-01, 3d", "erDiagram\n A ||--o{ B : has", "classDiagram\n A <|-- B",
                    "", "graph TD\n A -->", "journey\n title t"):
            self.assertIsNone(fence_.fence_lines("mermaid", src, 100), src)

    def test_front_matter_comments_and_ignored_lines(self):
        src = "---\ntitle: demo\n---\nflowchart TD\n %% a comment\n A --> B\n classDef x fill:#fff\n class A x\n style B fill:#f00\n direction LR\n click A call f()"
        out = "\n".join(self.m(src))
        self.assertIn("A", out)
        self.assertIn("B", out)

    def test_subgraphs_are_flattened(self):
        out = "\n".join(self.m("graph TD\n subgraph one [Group]\n A --> B\n end\n B --> C"))
        for ch in "ABC":
            self.assertIn(f" {ch} ", out)

    def test_deterministic(self):
        src = "graph TD\n A-->B\n A-->C\n B-->D\n C-->D\n D-->A\n C-->E\n E-->F\n F-->A"
        first = self.m(src)
        for _ in range(3):
            self.assertEqual(self.m(src), first)

    def test_shapes_have_their_own_outline(self):
        out = "\n".join(self.m("graph TD\n A[a] --> B(b) --> C{c} --> D[(d)] --> E((e))"))
        for glyph in ("┌", "╭", "╱", "╔"):
            self.assertIn(glyph, out)

    def test_long_labels_wrap_and_long_edge_labels_truncate(self):
        out = "\n".join(self.m("graph TD\n A[A very long node label that should wrap onto several lines] --> B\n A -->|" + "z" * 60 + "| B"))
        self.assertIn("…", out)
        self.assertTrue(all(len(r) <= 100 for r in out.splitlines()))

    def test_merged_long_labels_are_kept_whole_in_a_footnote(self):
        edges = "\n".join(f"A -->|label number {i}| B" for i in range(6))
        out = "\n".join(self.m("graph TD\n" + edges, 120))
        self.assertIn("…", out)
        for i in range(6):
            self.assertIn(f"label number {i}", out)

    def test_big_graph_is_fast(self):
        rng = random.Random(3)
        edges = [f"N{rng.randrange(40)} --> N{rng.randrange(40)}" for _ in range(70)]
        t0 = time.monotonic()
        grid.mermaid("graph TD\n" + "\n".join(edges), 400, COLORS)
        self.assertLess(time.monotonic() - t0, 8.0)


def random_flow(rng):
    n = rng.randint(1, 12)
    shapes = ["[{}]", "({})", "{{{}}}", "([{}])", "[[{}]]", "[({})]", "(({}))", "{{{{{}}}}}"]
    lines = []
    for i in range(rng.randint(0, 22)):
        a, b = rng.randrange(n), rng.randrange(n)
        link = rng.choice(["-->", "-.->", "==>", "---", "--o", "<-->"])
        label = f"|L{i}|" if rng.random() < 0.4 else ""
        sa = rng.choice(shapes).format(f"Node {a}") if rng.random() < 0.5 else ""
        lines.append(f"n{a}{sa} {link}{label} n{b}")
    if not lines:
        lines = ["n0"]
    return "\n".join(lines)


class FlowPropertyTests(unittest.TestCase):
    """Whatever graph Claude writes: no overlapping boxes, every visible edge connected, every label drawn or footnoted."""

    def check(self, code, vertical):
        nodes, edges = parse_flow(code)
        out = grid._flow_layout(nodes, edges, vertical, 22, COLORS)
        if out is None:
            return False
        cells, total, rects = out
        text = [ln.plain for ln in grid.cells_lines(cells, total, 0)]
        top = min(r for r, _ in cells)
        occupied = {}
        for x, (r, c, h, w) in rects.items():
            for rr in range(r, r + h):
                for cc in range(c, c + w):
                    self.assertNotIn((rr, cc), occupied, f"boxes {x} and {occupied.get((rr, cc))} overlap\n{code}")
                    occupied[(rr, cc)] = x
            first = nodes[x]["text"].split("\n")[0].replace(" ↺", "")
            self.assertIn(first.split()[0] if first.split() else first, text[r + 1 - top] if h > 2 else text[r - top], x)
        self.assertTrue(all(0 <= c < total for _, c in cells))
        line = {pt for pt, (ch, _) in cells.items() if ch in LINES and pt not in occupied}
        for e in edges:
            if e["a"] == e["b"] or e["style"] == "none":
                continue
            ring = lambda x: {(r + dr, c + dc) for (r, c, h, w) in [rects[x]] for dr in range(-1, h + 1) for dc in range(-1, w + 1)  # noqa: E731
                              if (dr in (-1, h) or dc in (-1, w)) and not ((dr in (-1, h)) and (dc in (-1, w)))}
            seen, todo = set(), [pt for pt in ring(e["a"]) if pt in line]
            seen.update(todo)
            while todo:
                r, c = todo.pop()
                for nxt in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                    if nxt in line and nxt not in seen:
                        seen.add(nxt)
                        todo.append(nxt)
            self.assertTrue(seen & ring(e["b"]), f"{e['a']} -> {e['b']} is not connected ({'TD' if vertical else 'LR'})\n{code}\n" + "\n".join(text))
        joined = "\n".join(text)
        for e in edges:
            if e["text"]:
                self.assertIn(e["text"], joined, f"label {e['text']} lost\n{code}")
        return True

    def test_random_graphs_both_directions(self):
        rng = random.Random(2024)
        drawn = 0
        for _ in range(400):
            code = random_flow(rng)
            for vertical in (True, False):
                drawn += self.check(code, vertical)
        self.assertGreater(drawn, 500)

    def test_random_graphs_never_raise_through_the_fence(self):
        rng = random.Random(77)
        for _ in range(300):
            code = "graph " + rng.choice(["TD", "LR", "TB", "RL", "BT"]) + "\n" + random_flow(rng)
            out = fence_.fence_lines("mermaid", code, rng.choice((40, 80, 160)))
            self.assertTrue(out is None or all(t.cell_len <= 160 for t in out), code)

    def test_mermaid_fuzz_never_raises_unexpectedly(self):
        rng = random.Random(8)
        atoms = ["graph TD", "flowchart LR", "A", "B[x]", "-->", "---", "-.->", "==>", "|t|", "--", "&", ";", "\n", " ", "((", "))", "{", "}",
                 "subgraph", "end", "sequenceDiagram", "pie", "stateDiagram-v2", "[*]", ":", '"', "->>", "-->>", "participant", "Note over A,B: n"]
        for _ in range(4000):
            src = "".join(rng.choice(atoms) + rng.choice(["", " ", "\n"]) for _ in range(rng.randint(1, 16)))
            try:
                out = grid.mermaid(src, 100, COLORS)
            except (ValueError, RecursionError):
                continue
            self.assertTrue(out is None or all(isinstance(t.plain, str) for t in out), src)


class SequenceTests(unittest.TestCase):
    def s(self, body, width=100):
        return rows(grid.mermaid, "sequenceDiagram\n" + body, width)

    def test_participants_in_order_with_aliases(self):
        out = self.s("participant B as Bob\nparticipant A as Alice\nA->>B: hi")
        self.assertLess(out[1].index("Bob"), out[1].index("Alice"))

    def test_undeclared_participants_appear_in_first_mention_order(self):
        out = self.s("X->>Y: a\nY->>Z: b")
        self.assertTrue(out[1].index("X") < out[1].index("Y") < out[1].index("Z"))

    def test_arrows_and_labels(self):
        out = self.s("A->>B: Hello\nB-->>A: Reply\nA-)B: async\nA-xB: lost\nA->B: plain")
        text = "\n".join(out)
        self.assertIn("▶", text)
        self.assertIn("◀┄", text)
        self.assertIn("▷", text)
        self.assertIn("✕", text)
        label_row = next(i for i, r in enumerate(out) if "Hello" in r)
        self.assertIn("├─", out[label_row + 1])
        dashed = next(r for r in out if "◀┄" in r)
        self.assertIn("┤", dashed)

    def test_label_sits_between_the_lifelines(self):
        out = self.s("A->>B: a rather long label here")
        row = next(r for r in out if "rather" in r)
        arrow = next(r for r in out if "├" in r and "▶" in r)
        self.assertGreater(row.index("rather"), arrow.index("├"))
        self.assertLess(row.index("here"), arrow.index("▶") + 1)

    def test_lifelines_run_the_whole_height(self):
        out = self.s("A->>B: x\nB->>A: y")
        self.assertTrue(all("┆" in r or "├" in r or "┤" in r or "▶" in r for r in out[3:]))

    def test_self_message_takes_three_rows(self):
        plain_rows = self.s("A->>A: think")
        self.assertEqual(sum(1 for r in plain_rows if "think" in r), 1)
        before = len(self.s("A->>B: x"))
        self.assertGreater(len(self.s("A->>A: x\nA->>B: x")), before)

    def test_notes(self):
        for pos in ("over A", "over A,B", "left of A", "right of B"):
            out = "\n".join(self.s(f"A->>B: x\nNote {pos}: remember<br/>this"))
            self.assertIn("remember", out, pos)
            self.assertIn("╭", out)

    def test_blocks_frame_their_content(self):
        out = self.s("A->>B: x\nloop every minute\nB->>A: tick\nalt ok\nA->>B: y\nelse failed\nA->>B: z\nend\nend")
        text = "\n".join(out)
        self.assertIn("loop every minute", text)
        self.assertIn("alt ok", text)
        self.assertIn("else failed", text)
        self.assertEqual(sum(1 for r in out[3:] if "╰" in r), 2)  # one frame bottom per block
        self.assertTrue(all(len(r) <= 100 for r in out))

    def test_autonumber_and_title(self):
        out = self.s("title Flow\nautonumber\nA->>B: first\nB->>A: second")
        self.assertEqual(out[0].strip(), "Flow")
        text = "\n".join(out)
        self.assertIn("1. first", text)
        self.assertIn("2. second", text)

    def test_wide_diagram_falls_back(self):
        self.assertIsNone(fence_.fence_lines("mermaid", "sequenceDiagram\n" + "\n".join(f"P{i}->>P{i + 1}: a message number {i}" for i in range(9)), 60))
        self.assertIsNone(fence_.fence_lines("mermaid", "sequenceDiagram\nA->>B: x\nloop l\nB->>A: y", 100))  # unclosed block
        self.assertIsNone(fence_.fence_lines("mermaid", "sequenceDiagram\nA ?? B", 100))
        self.assertIsNone(fence_.fence_lines("mermaid", "sequenceDiagram\n" + "\n".join(f"P{i}->>P{i + 1}: m" for i in range(14)), 400))  # 15 participants

    def test_fuzz(self):
        rng = random.Random(13)
        atoms = ["A", "B", "->>", "-->>", "-x", "-)", ": hi", "Note over A,B: n", "loop x", "alt y", "else z", "end", "participant C", "autonumber", "\n", " "]
        for _ in range(3000):
            src = "sequenceDiagram\n" + "".join(rng.choice(atoms) + rng.choice(["", " ", "\n"]) for _ in range(rng.randint(1, 14)))
            try:
                out = grid.mermaid(src, 120, COLORS)
            except (ValueError, RecursionError):
                continue
            self.assertTrue(out is None or all(isinstance(t.plain, str) for t in out), src)


class PieAndStateTests(unittest.TestCase):
    def test_pie(self):
        out = "\n".join(rows(grid.mermaid, 'pie title Pets\n "Dogs" : 386\n "Cats" : 85', 80))
        for word in ("Pets", "Dogs", "Cats", "386"):
            self.assertIn(word, out)
        self.assertIsNotNone(rows(grid.mermaid, 'pie showData\n "A" : 1\n "B" : 2.5', 80))
        for bad in ('pie\n "A" : -1', 'pie\n "A" : x', "pie", 'pie\n A : 1'):
            self.assertIsNone(fence_.fence_lines("mermaid", bad, 80), bad)

    def test_state_diagram(self):
        out = "\n".join(rows(grid.mermaid, "stateDiagram-v2\n [*] --> Idle\n Idle --> Busy : start\n Busy --> Idle : done\n Busy --> [*]", 90))
        for word in ("●", "◉", "Idle", "Busy", "start", "done"):
            self.assertIn(word, out)

    def test_state_features(self):
        src = 'stateDiagram-v2\n state "Long name" as L\n state Pick <<choice>>\n [*] --> L\n L --> Pick\n Pick --> A : yes\n Pick --> B : no\n L : a description\n' \
              ' note right of L : ignored\n state Group {\n  [*] --> X\n }\n'
        out = "\n".join(rows(grid.mermaid, src, 100))
        for word in ("Long name", "a description", "yes", "no", "╱"):
            self.assertIn(word, out)
        self.assertNotIn("ignored", out)
        self.assertIsNone(fence_.fence_lines("mermaid", "stateDiagram-v2\n A ==> B", 100))


class IntegrationTests(unittest.TestCase):
    MSG = ("Intro.\n\n```mermaid\ngraph TD\n A[Start] --> B{Ok?}\n\n B -->|yes| C[Done]\n```\n\nTree:\n\n```tree\nsrc/\n  a.py\n  b/\n    c.py\n```\n\n"
           "Logic:\n\n```logic\nA & B | !C\n```\n\nBoard:\n\n```goban\nsize 9\nB: D4\nW: E5\n```\n\nGo code:\n\n```go\nfunc main() {}\n```\n\nSequence:\n\n"
           "```mermaid\nsequenceDiagram\nA->>B: hi\n```\n\nBye.")

    def lines(self, md, width=80, fences=True):
        return [plain(ln).rstrip() for ln in _render_to_lines(render_md(md, fences=fences), width)]

    def test_sources_are_hidden_and_go_code_stays(self):
        drawn = "\n".join(self.lines(self.MSG))
        for hidden in ("graph TD", "sequenceDiagram", "size 9", "A & B"):
            self.assertNotIn(hidden, drawn)
        self.assertIn("func main()", drawn)
        for shown in ("Start", "├── a.py", "satisfiable", "●", "hi"):
            self.assertIn(shown, drawn)
        code = "\n".join(self.lines(self.MSG, fences=False))
        self.assertIn("graph TD", code)

    def test_mmd_alias_and_case(self):
        self.assertNotIn("graph", "\n".join(self.lines("```mmd\ngraph TD\n A --> B\n```")))
        self.assertNotIn("graph", "\n".join(self.lines("```Mermaid\ngraph TD\n A --> B\n```")))

    def test_blank_lines_inside_a_diagram_do_not_split_it(self):
        out = "\n".join(self.lines("```mermaid\ngraph TD\n A --> B\n\n B --> C\n```"))
        self.assertIn("C", out)
        self.assertNotIn("graph", out)

    def test_streaming_equals_one_shot(self):
        one = [plain(ln) for ln in MessageRow({"type": "text", "content": self.MSG}).render(80)]
        for chunk in (1, 9, 40):
            sr = StreamingRow("text")
            sr.append(self.MSG)
            while sr.backlog():
                sr.reveal(chunk)
                sr.render(80)
            self.assertEqual([plain(ln) for ln in sr.render(80)], one, chunk)

    def test_every_prefix_renders(self):
        for k in range(0, len(self.MSG), 7):
            lines = _render_to_lines(render_md(self.MSG[:k], fences=True), 70)
            self.assertTrue(all(isinstance(ln, str) for ln in lines))

    def test_long_conversation_with_diagrams(self):
        msgs = [{"type": "text", "content": f"Step {i}\n\n```mermaid\ngraph LR\n A{i}[Start] -->|go| B{{Check}}\n B --> C[Ship {i}]\n B --> D[Fix]\n D --> B\n```\n\n"
                                            f"```logic\nA{i % 3} & B -> C\n```\n\n```tree\nr{i}/\n  a\n  b\n```"} for i in range(150)]
        t0 = time.monotonic()
        first = [MessageRow(m).render(100) for m in msgs]
        cold = time.monotonic() - t0
        self.assertLess(cold, 60.0)
        self.assertTrue(all(any("Ship" in plain(ln) for ln in r) for r in first))
        self.assertLessEqual(len(fence_._CACHE), 65)


if __name__ == "__main__":
    unittest.main()
