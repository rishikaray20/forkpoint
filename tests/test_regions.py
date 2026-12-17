"""align/regions.py: loop discovery, header values, region trees (stage 3).

Hand-built traces (tests.tracebuild.TB -> reader.load_records) pin the stack
machine rules; one recorded program pins them against real CPython LINE events.
"""

from __future__ import annotations

import sys
import unittest

from forkpoint.align.regions import (
    LoopTable, build_frame_tree, find_loops, frame_tree, header_value, loop_table,
)
from forkpoint.datatypes import LoopInfo, LoopNode
from forkpoint.tracefile.model import Step
from tests.support import Options, TempDirMixin, frame_by_qual, read_trace, record_run, select_process
from tests.tracebuild import TB, render


def table(src: str, file: str = "m.py") -> LoopTable:
    return LoopTable(file, find_loops(src, file))


FIND_SRC = (
    "def f(xs):\n"                      # 1
    "    for i in xs:\n"                # 2
    "        if i:\n"                   # 3
    "            continue\n"            # 4
    "    else:\n"                       # 5
    "        pass\n"                    # 6
    "    while xs:\n"                   # 7
    "        xs.pop()\n"                # 8
    "    out = [x * 2\n"                # 9
    "           for x in xs]\n"         # 10
    "    d = {\n"                       # 11
    "        k: k\n"                    # 12
    "        for k in xs\n"             # 13
    "    }\n"                           # 14
    "    g = (y for y in xs)\n"         # 15
    "    s = {a for a in xs if a}\n"    # 16
    "    async def h(q):\n"             # 17
    "        async for z in q:\n"       # 18
    "            pass\n"                # 19
    "    m = [r\n"                      # 20
    "         for r in xs\n"            # 21
    "         if r\n"                   # 22
    "         for w in r]\n"            # 23
)


class TestFindLoops(unittest.TestCase):
    def test_all_kinds(self):
        loops = find_loops(FIND_SRC, "m.py")
        L = LoopInfo
        self.assertEqual(loops, [
            L("m.py", 2, 3, 4, 6, "for"),
            L("m.py", 7, 8, 8, 8, "while"),
            L("m.py", 10, 9, 9, 10, "comp", 9),
            L("m.py", 13, 12, 12, 14, "comp", 11),
            L("m.py", 15, 15, 15, 15, "comp", 15),
            L("m.py", 16, 16, 16, 16, "comp", 16),
            L("m.py", 18, 19, 19, 19, "async for"),
            L("m.py", 21, 20, 23, 23, "comp", 20),
        ])
        dc = loops[3]
        self.assertEqual(dc.first, 11)
        self.assertTrue(dc.contains(11) and dc.contains(14) and not dc.contains(10))
        self.assertEqual(loops[0].first, 2)  # for/while: extent starts at the header

    def test_syntax_error_and_empty(self):
        self.assertEqual(find_loops("def (:\n", "x.py"), [])
        self.assertEqual(find_loops("", "x.py"), [])
        self.assertEqual(find_loops("x = 1\n"), [])

    def test_shared_header_outermost_wins(self):
        t = table("for x in [y for y in z]:\n    pass\n")
        self.assertEqual(t.at_header(1).kind, "for")
        self.assertEqual(len(t.loops), 2)


class TestHeaderValue(unittest.TestCase):
    def test_values(self):
        self.assertEqual(header_value(None), "")
        self.assertEqual(header_value(Step(seq=0, fid=1, line=1, delta={})), "")
        self.assertEqual(header_value(Step(seq=0, fid=1, line=1, delta={"i": "4"})), "i=4")
        st = Step(seq=0, fid=1, line=1, delta={"b": "'x'", "a": ["(1, 2)", "abcdef123456", "tuple"], "c": None})
        self.assertEqual(header_value(st), "a=abcdef123456, b='x', c=<deleted>")


class TestFrameTreeBuilt(unittest.TestCase):
    """Stack-machine rules on hand-built traces."""

    def build(self, src: str, steps, *, qual="f", end=True, name=None):
        tb = TB()
        cid = tb.code(qual, name=name)
        fid = tb.call(cid)
        tb.steps(fid, *steps)
        if end:
            tb.ret(fid, 0)
        t = tb.trace({"m.py": src}, footer=end)
        return t, frame_tree(t, fid)

    def test_nested_loops_exit_checks_and_header_values(self):
        src = ("def f():\n"
               "    t = 0\n"
               "    for i in range(2):\n"
               "        for j in range(2):\n"
               "            t += j\n"
               "    return t\n")
        steps = [2]
        for i in range(2):
            steps += [(3, {"i": str(i)}), (4, {"j": "0"}), 5, (4, {"j": "1"}), 5, 4]
        steps += [3, 6]
        t, tr = self.build(src, steps)
        self.assertEqual(render(tr.children), "2 [3: 3 [4: 4 5 | 4 5 | *4] | 3 [4: 4 5 | 4 5 | *4] | *3] 6")
        outer = tr.children[1]
        self.assertIsInstance(outer, LoopNode)
        self.assertEqual([it.index for it in outer.iterations], [1, 2, 3])
        self.assertEqual([it.header_value for it in outer.iterations], ["i=0", "i=1", ""])
        self.assertIs(outer.iterations[0].header_step, outer.iterations[0].children[0])
        inner = outer.iterations[1].children[1]
        self.assertEqual([it.header_value for it in inner.iterations], ["j=0", "j=1", ""])
        self.assertEqual([it.exit_check for it in inner.iterations], [False, False, True])
        self.assertEqual(outer.first_seq, outer.iterations[0].children[0].seq)

    FOR_ELSE = ("def f(xs):\n"           # 1
                "    for x in xs:\n"     # 2
                "        if x:\n"        # 3
                "            break\n"    # 4
                "    else:\n"            # 5
                "        y = g()\n"      # 6
                "    n = 0\n"            # 7
                "    while n < 2:\n"     # 8
                "        n += 1\n"       # 9
                "    else:\n"            # 10
                "        n = 9\n"        # 11
                "    return n\n")        # 12

    def test_for_else_while_else(self):
        tb = TB()
        cid = tb.code("f")
        gid = tb.code("g")
        fid = tb.call(cid)
        tb.steps(fid, (2, {"x": "0"}), 3, 2, 3, 2, 6)
        g = tb.call(gid, parent=fid, line=6)
        tb.step(g, 1)
        tb.ret(g, 1)
        tb.steps(fid, 7, 8, 9, 8, 9, 8, 11, 12)
        tb.ret(fid, 12)
        t = tb.trace({"m.py": self.FOR_ELSE})
        tr = frame_tree(t, fid)
        # the else clause (and the call it makes) belongs to the exit-check iteration
        self.assertEqual(render(tr.children), "[2: 2 3 | 2 3 | *2 6 C6] 7 [8: 8 9 | 8 9 | *8 11] 12")

    def test_break_has_no_exit_check(self):
        t, tr = self.build(self.FOR_ELSE, [(2, {"x": "0"}), 3, (2, {"x": "1"}), 3, 4, 7, 12])
        self.assertEqual(render(tr.children), "[2: 2 3 | 2 3 4] 7 12")
        self.assertFalse(tr.children[0].iterations[-1].exit_check)

    def test_continue(self):
        src = ("def f():\n"
               "    for i in range(3):\n"
               "        if i == 1:\n"
               "            continue\n"
               "        print(i)\n"
               "    return\n")
        t, tr = self.build(src, [2, 3, 5, 2, 3, 4, 2, 3, 5, 2, 6])
        self.assertEqual(render(tr.children), "[2: 2 3 5 | 2 3 4 | 2 3 5 | *2] 6")

    COMP_SRC = ("def f(xs):\n"           # 1
                "    a = 1\n"            # 2
                "    b = 2\n"            # 3
                "    c = 3\n"            # 4
                "    out = [x * 2\n"     # 5  (O = E)
                "           for x in xs]\n"  # 6  (H)
                "    n = 0\n"            # 7
                "    n = 1\n"            # 8
                "    n = 2\n"            # 9
                "    n = 3\n"            # 10
                "    n = 4\n"            # 11
                "    k = 5\n"            # 12
                "    out = {\n"          # 13 (O)
                "        k: k\n"         # 14 (E)
                "        for k in xs\n"  # 15 (H)
                "    }\n"                # 16
                "    return out\n")      # 17

    def test_multiline_comprehensions_setup_and_exit(self):
        steps = [2, 3, 4,
                 6, 5, (6, {"x": "1"}), 5, (6, {"x": "2"}), 5, (6, {"x": "3"}), 5,
                 (6, {"x": None, "out": ["[2, 4, 6]", "aaaaaaaaaaaa", "list"]}),
                 7, 8, 9, 10, 11, (12, {"k": "5"}),
                 15, (13, {"k": None}), (15, {"k": "1"}), 14, (15, {"k": "2"}), 14, (15, {"k": "3"}), 14, 15,
                 (13, {"k": "5", "out": ["{1: 1}", "bbbbbbbbbbbb", "dict"]}),
                 17]
        t, tr = self.build(self.COMP_SRC, steps)
        # the setup header step + the opening line go BEFORE the LoopNode
        self.assertEqual(render(tr.children),
                         "2 3 4 6 5 [6: 6 5 | 6 5 | 6 5 | *6] 7 8 9 10 11 12 "
                         "15 13 [15: 15 14 | 15 14 | 15 14 | *15 13] 17")
        lc = tr.children[5]
        self.assertEqual([it.index for it in lc.iterations], [1, 2, 3, 4])
        self.assertEqual([it.header_value for it in lc.iterations],
                         ["x=1", "x=2", "x=3", "out=aaaaaaaaaaaa, x=<deleted>"])
        dc = tr.children[-2]
        self.assertEqual(dc.loop.span_first, 13)
        self.assertEqual([it.header_value for it in dc.iterations], ["k=1", "k=2", "k=3", ""])
        self.assertEqual([it.exit_check for it in dc.iterations], [False, False, False, True])

    def test_empty_comprehension(self):
        steps = [2, 3, 4, 6, 5, (6, {"out": ["[]", "cccccccccccc", "list"]}), 7, 17]
        t, tr = self.build(self.COMP_SRC, steps)
        self.assertEqual(render(tr.children), "2 3 4 6 5 [6: *6] 7 17")

    def test_one_line_loops_are_opaque(self):
        src = ("def f():\n"
               "    for j in range(2): pass\n"
               "    s = [k for k in range(3)]\n"
               "    return s\n")
        t, tr = self.build(src, [(2, {"j": "1"}), (3, {"s": "[0, 1, 2]"}), 4])
        self.assertEqual(render(tr.children), "[2: 2] [3: 3] 4")
        self.assertFalse(tr.children[0].iterations[0].exit_check)
        self.assertFalse(tr.children[1].iterations[0].exit_check)

    def test_unfinished_frame_has_no_exit_check(self):
        src = "def f():\n    for i in range(9):\n        pass\n"
        t, tr = self.build(src, [(2, {"i": "0"}), 3, 2], end=False)
        self.assertEqual(render(tr.children), "[2: 2 3 | 2]")

    def test_unwound_frame_has_no_exit_check(self):
        src = "def f():\n    for i in range(9):\n        pass\n"
        tb = TB()
        fid = tb.call(tb.code("f"))
        tb.steps(fid, (2, {"i": "0"}), 3, 2)
        tb.raise_(fid, 2, "KeyError")
        tb.unwind(fid, 2)
        t = tb.trace({"m.py": src})
        self.assertEqual(render(frame_tree(t, fid).children), "[2: 2 3 | 2]")

    GEN_SRC = ("def gen(n):\n"           # 1
               "    for i in range(n):\n"  # 2
               "        yield i\n"       # 3
               "\n"                      # 4
               "def main():\n"           # 5
               "    for v in gen(2):\n"  # 6
               "        print(v)\n"      # 7
               "main()\n")               # 8

    def test_generator_frames(self):
        tb = TB()
        mod, cmain, cgen = tb.code("<module>"), tb.code("main"), tb.code("gen")
        m = tb.call(mod)
        tb.steps(m, 1, 5, 8)
        fmain = tb.call(cmain, parent=m, line=8)
        tb.step(fmain, 6, {"v": "0"})
        g = tb.call(cgen, parent=fmain, line=6, args={"n": "2"})
        tb.step(g, 2, {"i": "0"})
        tb.step(g, 3)
        tb.yld(g, 3, "0")
        tb.step(fmain, 7)
        tb.out(fmain, "0\n")
        tb.step(fmain, 6, {"v": "1"})
        tb.resume(g, 3)
        tb.step(g, 2, {"i": "1"})
        tb.step(g, 3)
        tb.yld(g, 3, "1")
        tb.step(fmain, 7)
        tb.step(fmain, 6)
        tb.resume(g, 3)
        tb.step(g, 2)
        tb.ret(g, 2)
        tb.ret(fmain, 6)
        tb.ret(m, 8)
        t = tb.trace({"m.py": self.GEN_SRC})
        self.assertEqual(render(frame_tree(t, g).children), "[2: 2 3 | 2 3 | *2]")
        self.assertEqual([it.header_value for it in frame_tree(t, g).children[0].iterations], ["i=0", "i=1", ""])
        # the generator's Call sits in the consumer's first iteration; its
        # resumes are not items of the consumer frame
        self.assertEqual(render(frame_tree(t, fmain).children), "[6: 6 C6 7 | 6 7 | *6]")
        self.assertEqual(render(frame_tree(t, m).children), "1 5 8 C8")

    def test_generator_expression_loop_only_in_its_own_frame(self):
        src = ("def f(xs):\n"
               "    g = sum(y\n"
               "            for y in xs)\n"
               "    return g\n")
        tb = TB()
        cf, cg = tb.code("f"), tb.code("f.<locals>.<genexpr>", name="<genexpr>")
        f = tb.call(cf)
        tb.steps(f, 2, 3, 2)
        g = tb.call(cg, parent=f, line=2)
        tb.step(g, 2)
        tb.step(g, 3, {"y": "1"})
        tb.step(g, 2)
        tb.yld(g, 2, "1")
        tb.resume(g, 2)
        tb.step(g, 3)
        tb.ret(g, 3)
        tb.steps(f, (2, {"g": "1"}), 4)
        tb.ret(f, 4)
        t = tb.trace({"m.py": src})
        self.assertEqual(render(frame_tree(t, f).children), "2 3 2 C2 2 4")
        self.assertEqual(render(frame_tree(t, g).children), "2 [3: 3 2 | *3]")

    def test_missing_source_gives_flat_tree(self):
        t2 = TB()
        fid = t2.call(t2.code("f", file="nowhere.py"))
        t2.steps(fid, 2, 3, 2)
        t2.ret(fid, 2)
        tr2 = frame_tree(t2.trace(), fid)
        self.assertEqual(render(tr2.children), "2 3 2")
        self.assertEqual(loop_table(t2.trace(), "nowhere.py").loops, [])

    def test_build_frame_tree_is_pure(self):
        src = "def f():\n    for i in range(2):\n        pass\n    return\n"
        t, tr = self.build(src, [(2, {"i": "0"}), 3, (2, {"i": "1"}), 3, 2, 4])
        fr = tr.frame
        a = build_frame_tree(fr, table(src))
        b = build_frame_tree(fr, table(src))
        self.assertEqual(render(a.children), render(b.children))
        self.assertEqual(render(a.children), "[2: 2 3 | 2 3 | *2] 4")
        self.assertEqual(len(fr.items), 6)  # frame untouched


class TestLoopTableCache(unittest.TestCase):
    def test_revisions_do_not_share_tables(self):
        src_a = "for i in x:\n    pass\n"
        src_b = "\n\nfor i in x:\n    pass\n"
        ta, tb_ = TB().trace({"m.py": src_a}), TB().trace({"m.py": src_b})
        la, lb = loop_table(ta, "m.py"), loop_table(tb_, "m.py")
        self.assertEqual([lp.header for lp in la.loops], [1])
        self.assertEqual([lp.header for lp in lb.loops], [3])
        self.assertIs(loop_table(ta, "m.py"), la)  # cached
        ta.preload_sources({"m.py": src_b})  # new text -> new table
        self.assertEqual([lp.header for lp in loop_table(ta, "m.py").loops], [3])

    def test_same_text_shares_table(self):
        src = "while x:\n    pass\n"
        self.assertIs(loop_table(TB().trace({"m.py": src}), "m.py"), loop_table(TB().trace({"m.py": src}), "m.py"))


REC_SRC = '''def gen(n):
    for i in range(n):
        yield i


def f(xs):
    t = 0
    for i in range(2):
        for j in range(2):
            t += j
    for x in xs:
        if x == 2:
            continue
        if x == 9:
            break
    else:
        t = -t
    n = 0
    while n < 2:
        n += 1
    else:
        n = 10
    while True:
        n += 1
        if n > 11:
            break
    k = 5
    out = [x * 2
           for x in xs]
    d = {
        k: k
        for k in xs
    }
    g = sum(y
            for y in xs)
    for v in gen(2):
        t += v
    for q in range(3): t += q
    return t


f([1, 2])
'''


class TestRecordedLoops(TempDirMixin, unittest.TestCase):
    """The rules against real LINE events of the running CPython (3.12+)."""

    def test_recorded_program(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        (proj / "prog.py").write_text(REC_SRC, encoding="utf-8")
        res = record_run([sys.executable, "prog.py"], Options(timeout=120), self.tmp / "run", cwd=proj,
                         root=str(proj))
        t = read_trace(select_process(res).path)
        f = frame_by_qual(t, "f")
        self.assertEqual(
            render(frame_tree(t, f.fid).children),
            "7 [8: 8 [9: 9 10 | 9 10 | *9] | 8 [9: 9 10 | 9 10 | *9] | *8] "
            "[11: 11 12 14 | 11 12 13 | *11 17] "
            "18 [19: 19 20 | 19 20 | *19 22] "
            "[23: 23 24 25 | 23 24 25 26] "
            "27 29 28 [29: 29 28 | 29 28 | *29%s] "
            "32 30 [32: 32 31 | 32 31 | *32 30] "
            "34 35 34 C34 "
            "[36: 36 C36 37 | 36 37 | *36] "
            "[38: 38] 39" % ("" if sys.version_info >= (3, 14) else " 28"))  # 3.12/3.13: result store step
        tr = frame_tree(t, f.fid)
        loops = {it.header: it for it in tr.children if isinstance(it, LoopNode)}
        self.assertEqual([it.header_value for it in loops[29].iterations][:2], ["x=1", "x=2"])
        dict_comp = loops[32]
        self.assertEqual([it.header_value for it in dict_comp.iterations], ["k=1", "k=2", ""])
        self.assertEqual(render(frame_tree(t, frame_by_qual(t, "gen").fid).children), "[2: 2 3 | 2 3 | *2]")
        self.assertEqual(render(frame_tree(t, frame_by_qual(t, "f.<locals>.<genexpr>").fid).children),
                         "34 [35: 35 34 | 35 34 | *35]")


if __name__ == "__main__":
    unittest.main()
