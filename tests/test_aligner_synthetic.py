"""align/aligner.py on hand-built traces: exact aligned streams (stage 3).

Every stream is also run through tests.tracebuild.check_stream (grammar, ctx
rules, anchors, gap order, every step/call covered exactly once).
"""

from __future__ import annotations

import unittest

from forkpoint.align.aligner import ROOT_CTX_FIDS, Aligner, align
from forkpoint.align.srcmap import SrcMap
from forkpoint.datatypes import (
    AlignCtx, AlignmentIndex, CallPair, ExtraIteration, FrameEnd, IterPair, LoopNode, StepPair, Unmatched,
)
from tests.tracebuild import TB, check_stream, tokens


def stream(tc, ta, tb, **kw):
    pairs = check_stream(tc, align(ta, tb, **kw), ta, tb)
    return pairs, tokens(pairs, ta, tb)


# ---------------------------------------------------------------- builders
CALL_SRC = ("def log(n):\n"            # 1
            "    print(n)\n"           # 2
            "\n"                       # 3
            "def process(n, warn):\n"  # 4
            "    if warn:\n"           # 5
            "        log(n)\n"         # 6
            "    return n * 2\n"       # 7
            "\n"                       # 8
            "process(3, W)\n")         # 9


def build_extra_call(warn: bool):
    tb = TB()
    cm, cl, cp = tb.code("<module>"), tb.code("log"), tb.code("process")
    m = tb.call(cm)
    tb.steps(m, 1, 4, 9)
    p = tb.call(cp, parent=m, line=9, args={"n": "3", "warn": str(warn)})
    tb.step(p, 5)
    if warn:
        tb.step(p, 6)
        lg = tb.call(cl, parent=p, line=6, args={"n": "3"})
        tb.step(lg, 2)
        tb.out(lg, "3\n")
        tb.ret(lg, 2)
    tb.step(p, 7)
    tb.ret(p, 7, "6")
    tb.ret(m, 9)
    return tb.trace({"m.py": CALL_SRC})


LOOP_SRC = ("def f(xs):\n"        # 1
            "    for x in xs:\n"  # 2
            "        y = x\n"     # 3
            "    return\n")       # 4


def build_loop(values):
    tb = TB()
    fid = tb.call(tb.code("f"), args={"xs": repr(values)})
    for v in values:
        tb.step(fid, 2, {"x": str(v)})
        tb.step(fid, 3, {"y": str(v)})
    tb.steps(fid, 2, 4)
    tb.ret(fid, 4)
    return tb.trace({"m.py": LOOP_SRC})


BREAK_SRC = ("def f(xs):\n"           # 1
             "    for x in xs:\n"     # 2
             "        if x > 2:\n"    # 3
             "            break\n"    # 4
             "    return\n")          # 5


def build_break(values):
    tb = TB()
    fid = tb.call(tb.code("f"))
    broke = False
    for v in values:
        tb.step(fid, 2, {"x": str(v)})
        tb.step(fid, 3)
        if v > 2:
            tb.step(fid, 4)
            broke = True
            break
    if not broke:
        tb.step(fid, 2)
    tb.step(fid, 5)
    tb.ret(fid, 5)
    return tb.trace({"m.py": BREAK_SRC})


REC_SRC = ("def f(n):\n"           # 1
           "    if n > 0:\n"       # 2
           "        f(n - 1)\n"    # 3
           "    return\n")         # 4


def build_recursion(depth: int):
    tb = TB()
    cf = tb.code("f")
    parent, frames = 0, []
    for n in range(depth, -1, -1):  # descend
        fid = tb.call(cf, parent=parent, line=3 if parent else 0, args={"n": str(n)})
        frames.append(fid)
        tb.step(fid, 2)
        if n > 0:
            tb.step(fid, 3)
        parent = fid
    for fid in reversed(frames):  # unwind the stack
        tb.step(fid, 4)
        tb.ret(fid, 4)
    return tb.trace({"m.py": REC_SRC})


GEN_SRC = ("def gen(n):\n"            # 1
           "    for i in range(n):\n"  # 2
           "        yield i\n"        # 3
           "\n"                       # 4
           "def main():\n"            # 5
           "    for v in gen(N):\n"   # 6
           "        print(v)\n"       # 7
           "main()\n")                # 8


def build_generator(n: int):
    tb = TB()
    cm, cmain, cgen = tb.code("<module>"), tb.code("main"), tb.code("gen")
    m = tb.call(cm)
    tb.steps(m, 1, 5, 8)
    fm = tb.call(cmain, parent=m, line=8)
    g = None
    for k in range(n + 1):
        tb.step(fm, 6, {"v": str(k)} if k < n else {})
        if g is None:
            g = tb.call(cgen, parent=fm, line=6, args={"n": str(n)})
        else:
            tb.resume(g, 3)
        if k < n:
            tb.step(g, 2, {"i": str(k)})
            tb.step(g, 3)
            tb.yld(g, 3, str(k))
            tb.step(fm, 7)
            tb.out(fm, f"{k}\n")
        else:
            tb.step(g, 2)
            tb.ret(g, 2)
    tb.ret(fm, 6)
    tb.ret(m, 8)
    return tb.trace({"m.py": GEN_SRC})


def build_roots(names):
    """One root Call per name, each running one step on its own line."""
    tb = TB()
    lines = {"<module>": 1, "cleanup": 10, "hook": 20, "early": 30, "Res.__del__": 40}
    for name in names:
        fid = tb.call(tb.code(name))
        tb.step(fid, lines[name])
        tb.ret(fid, lines[name])
    return tb.trace({"m.py": "\n" * 50})


# ---------------------------------------------------------------- tests
class TestExtraCall(unittest.TestCase):
    def test_extra_call_and_step_in_b(self):
        ta, tb = build_extra_call(False), build_extra_call(True)
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks, ["=C <module>", "=L1", "=L4", "=L9", "=C process", "=L5", "+L6", "+C log", "=L7",
                                "=end process", "=end <module>"])
        un = [p for p in pairs if isinstance(p, Unmatched)]
        step5 = [p for p in pairs if isinstance(p, StepPair) and p.a.line == 5][0]
        self.assertEqual([u.anchor for u in un], [(step5.a.seq, step5.b.seq)] * 2)
        self.assertEqual([u.op for u in un], ["+", "+"])
        self.assertEqual(un[1].ctx, step5.ctx)

    def test_missing_call_is_side_a(self):
        ta, tb = build_extra_call(True), build_extra_call(False)
        _, toks = stream(self, ta, tb)
        self.assertEqual(toks[5:9], ["=L5", "-L6", "-C log", "=L7"])

    def test_identical_traces_match_fully(self):
        ta, tb = build_extra_call(True), build_extra_call(True)
        pairs, toks = stream(self, ta, tb)
        self.assertTrue(all(p.op == "=" for p in pairs))
        idx = AlignmentIndex.from_pairs(pairs, len(ta.events), len(tb.events))
        self.assertEqual(idx.matched_steps, ta.n_steps)
        for st in ta.steps:
            self.assertEqual(idx.b_of(st.seq), st.seq)


class TestExtraIteration(unittest.TestCase):
    def loop_tokens(self, a_vals, b_vals):
        ta, tb = build_loop(a_vals), build_loop(b_vals)
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks[:2], ["=C f", "=loop 2"])
        self.assertEqual(toks[-3:], ["=endloop", "=L4", "=end f"])
        return pairs, [t for t in toks[2:-3] if not t.startswith("=L")]

    def test_extra_iteration_front(self):
        pairs, toks = self.loop_tokens([1, 2, 3], [0, 1, 2, 3])
        self.assertEqual(toks, ["+iter 1 x=0", "=iter 1/2 value", "=iter 2/3 value", "=iter 3/4 value",
                                "=iter 4/5 value"])
        ex = [p for p in pairs if isinstance(p, ExtraIteration)][0]
        lp = pairs[1]
        self.assertEqual(ex.anchor, (lp.a.first_seq - 1, lp.b.first_seq - 1))
        self.assertIs(ex.ctx, lp.ctx)
        self.assertEqual((ex.a_seq, ex.b_seq), (None, ex.iteration.first_seq))

    def test_extra_iteration_middle(self):
        pairs, toks = self.loop_tokens([1, 2, 3], [1, 2, 7, 3])
        self.assertEqual(toks, ["=iter 1/1 value", "=iter 2/2 value", "+iter 3 x=7", "=iter 3/4 value",
                                "=iter 4/5 value"])
        it2 = [p for p in pairs if isinstance(p, IterPair)][1]
        ex = [p for p in pairs if isinstance(p, ExtraIteration)][0]
        self.assertEqual(ex.anchor, (it2.a.last_seq, it2.b.last_seq))

    def test_extra_iteration_end(self):
        _, toks = self.loop_tokens([1, 2, 3], [1, 2, 3, 4])
        self.assertEqual(toks, ["=iter 1/1 value", "=iter 2/2 value", "=iter 3/3 value", "+iter 4 x=4",
                                "=iter 4/5 value"])

    def test_missing_iteration_in_b(self):
        _, toks = self.loop_tokens([1, 2, 3, 4], [1, 2, 4])
        self.assertEqual(toks, ["=iter 1/1 value", "=iter 2/2 value", "-iter 3 x=3", "=iter 4/3 value",
                                "=iter 5/4 value"])

    def test_changed_iteration_pairs_by_index(self):
        pairs, toks = self.loop_tokens([1, 2, 3], [1, 5, 3])
        self.assertEqual(toks, ["=iter 1/1 value", "=iter 2/2 index", "=iter 3/3 value", "=iter 4/4 value"])
        ip = [p for p in pairs if isinstance(p, IterPair)][1]
        self.assertEqual((ip.a.header_value, ip.b.header_value), ("x=2", "x=5"))
        # the body of a changed iteration is aligned step by step
        i = pairs.index(ip)
        self.assertEqual([type(p).__name__ for p in pairs[i + 1:i + 3]], ["StepPair", "StepPair"])
        self.assertEqual(pairs[i + 1].ctx.loops, ((2, 2, 2, 2),))

    def test_all_values_differ_uses_shape_pass(self):
        _, toks = self.loop_tokens([1, 2, 3, 4], [5, 6, 7, 8])
        self.assertEqual(toks, [f"=iter {i}/{i} shape" for i in range(1, 6)])

    def test_empty_loop_vs_iterations(self):
        _, toks = self.loop_tokens([], [1, 2])
        self.assertEqual(toks, ["+iter 1 x=1", "+iter 2 x=2", "=iter 1/3 value"])

    def test_exit_check_never_pairs_with_a_real_iteration(self):
        ta, tb = build_break([1, 2]), build_break([1, 2, 3])
        pairs, toks = stream(self, ta, tb)
        loop_toks = [t for t in toks if "iter" in t]
        self.assertEqual(loop_toks, ["=iter 1/1 value", "=iter 2/2 value", "-iter 3*", "+iter 3 x=3"])

    def test_iteration_ctx(self):
        pairs, _ = stream(self, build_loop([1, 2]), build_loop([1, 2]))
        call = pairs[0]
        ips = [p for p in pairs if isinstance(p, IterPair)]
        self.assertEqual([p.ctx.loops for p in ips], [((2, 1, 2, 1),), ((2, 2, 2, 2),), ((2, 3, 2, 3),)])
        self.assertEqual(ips[0].ctx.loop_suffix("a"), [(2, 1)])
        self.assertTrue(all(p.ctx.parent is call.ctx and p.ctx.depth == call.child.depth for p in ips))
        self.assertEqual(ips[-1].a.exit_check, True)


class TestRecursion(unittest.TestCase):
    def test_depth_difference(self):
        ta, tb = build_recursion(2), build_recursion(3)
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks, ["=C f", "=L2", "=L3",
                                "=C f", "=L2", "=L3",
                                "=C f", "=L2", "+L3", "+C f", "=L4", "=end f",
                                "=L4", "=end f",
                                "=L4", "=end f"])
        calls = [p for p in pairs if isinstance(p, CallPair)]
        self.assertEqual([c.child.depth for c in calls], [1, 2, 3])
        self.assertIs(calls[2].child.parent, calls[1].child)
        extra = [p for p in pairs if isinstance(p, Unmatched) and p.kind == "unmatched"][1]
        self.assertEqual(extra.item.args, {"n": "0"})

    def test_deep_recursion_does_not_recurse_in_the_aligner(self):
        ta, tb = build_recursion(3000), build_recursion(3001)
        al = Aligner(ta, tb)
        n = 0
        for p in al.pairs():
            n += 1
        self.assertGreater(n, 3000 * 4)
        self.assertEqual(al._trees, {}, "frame trees must be released at FrameEnd")

    def test_d_cap_zero_still_valid(self):
        ta, tb = build_recursion(4), build_recursion(6)
        stream(self, ta, tb, d_cap=0)
        ta, tb = build_loop([1, 2, 3, 4]), build_loop([0, 2, 9, 4, 5])
        stream(self, ta, tb, d_cap=0)


class TestGenerator(unittest.TestCase):
    def test_generator_resume_in_call_tree_order(self):
        ta, tb = build_generator(2), build_generator(3)
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks, [
            "=C <module>", "=L1", "=L5", "=L8",
            "=C main", "=loop 6", "=iter 1/1 value", "=L6",
            "=C gen", "=loop 2",
            "=iter 1/1 value", "=L2", "=L3",
            "=iter 2/2 value", "=L2", "=L3",
            "+iter 3 i=2",
            "=iter 3/4 value", "=L2",
            "=endloop", "=end gen",
            "=L7",
            "=iter 2/2 value", "=L6", "=L7",
            "+iter 3 v=2",
            "=iter 3/4 value", "=L6",
            "=endloop", "=end main", "=end <module>"])
        # the generator body is one block after its CallPair: its resumed
        # iterations come before main's line-7 step in the stream although
        # they ran after it (call-tree order, not time order)
        gen_it2 = [p for p in pairs if isinstance(p, IterPair) and p.a.header_step.line == 2][1]
        main_l7 = [p for p in pairs if isinstance(p, StepPair) and p.a.line == 7][0]
        self.assertLess(pairs.index(gen_it2), pairs.index(main_l7))
        self.assertGreater(gen_it2.a_seq, main_l7.a_seq)
        fe = [p for p in pairs if isinstance(p, FrameEnd) and p.a.code.qual == "gen"][0]
        self.assertEqual(type(fe.a.end).__name__, "Return")


class TestMultipleRoots(unittest.TestCase):
    def test_one_sided_root_between_matched_roots(self):
        ta = build_roots(["<module>", "cleanup", "Res.__del__"])
        tb = build_roots(["<module>", "hook", "cleanup", "Res.__del__"])
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks, ["=C <module>", "=L1", "=end <module>", "+C hook",
                                "=C cleanup", "=L10", "=end cleanup",
                                "=C Res.__del__", "=L40", "=end Res.__del__"])
        hook = pairs[3]
        self.assertEqual(hook.anchor, (pairs[0].a.seq, pairs[0].b.seq))
        self.assertIs(hook.ctx, pairs[0].ctx)
        self.assertEqual((hook.ctx.fa, hook.ctx.fb), ROOT_CTX_FIDS)

    def test_one_sided_root_first_has_no_anchor(self):
        ta = build_roots(["<module>", "cleanup"])
        tb = build_roots(["early", "<module>", "cleanup"])
        pairs, toks = stream(self, ta, tb)
        self.assertEqual(toks[0], "+C early")
        self.assertIsNone(pairs[0].anchor)
        self.assertEqual(toks[1:], ["=C <module>", "=L1", "=end <module>", "=C cleanup", "=L10", "=end cleanup"])

    def test_root_only_in_a(self):
        ta = build_roots(["<module>", "cleanup", "hook"])
        tb = build_roots(["<module>", "cleanup"])
        _, toks = stream(self, ta, tb)
        self.assertEqual(toks[-1], "-C hook")

    def test_empty_traces(self):
        empty = TB().trace()
        self.assertEqual(list(align(empty, TB().trace())), [])
        pairs, toks = stream(self, empty, build_roots(["<module>"]))
        self.assertEqual(toks, ["+C <module>"])


class _ShiftMap(SrcMap):
    """Git-mode stand-in: B's lines are A's lines shifted down by ``k``."""

    def __init__(self, k: int) -> None:
        super().__init__({}, identity=False)
        self.k = k

    def line_key(self, side, file, line):
        return line if side == "a" else line - self.k


class TestKeysAndSrcmap(unittest.TestCase):
    def test_keys(self):
        ta = build_extra_call(True)
        al = Aligner(ta, ta)
        m = ta.frames[ta.roots[0]]
        proc = ta.frames[m.children[0]]
        self.assertEqual(al.key("a", m.call, ""), ("C", "m.py", "<module>", 0))
        self.assertEqual(al.key("a", proc.call, "m.py"), ("C", "m.py", "process", 9))
        self.assertEqual(al.key("b", proc.steps[0], "m.py"), ("L", 5))
        lt = build_loop([1])
        tree = Aligner(lt, lt).tree("a", lt.roots[0])
        loop = tree.children[0]
        self.assertIsInstance(loop, LoopNode)
        self.assertEqual(Aligner(lt, lt).key("a", loop, "m.py"), ("LOOP", 2))
        with self.assertRaises(TypeError):
            al.key("a", object(), "m.py")

    def test_srcmap_line_keys_are_used(self):
        def build(shift):
            tb = TB()
            cm, cf = tb.code("<module>"), tb.code("f")
            m = tb.call(cm)
            tb.steps(m, 1 + shift, 5 + shift)
            f = tb.call(cf, parent=m, line=5 + shift)
            for v in (1, 2):
                tb.step(f, 2 + shift, {"x": str(v)})
                tb.step(f, 3 + shift)
            tb.step(f, 2 + shift)
            tb.ret(f, 2 + shift)
            tb.ret(m, 5 + shift)
            src = "\n" * shift + LOOP_SRC + "f([1, 2])\n"
            return tb.trace({"m.py": src})

        ta, tb = build(0), build(3)
        pairs, toks = stream(self, ta, tb, srcmap=_ShiftMap(3))
        self.assertTrue(all(p.op == "=" for p in pairs), toks)
        self.assertIn("=L2/5", toks)
        self.assertIn("=iter 3/3 value", toks)
        al = Aligner(ta, tb, srcmap=_ShiftMap(3))
        fb = tb.frames[tb.roots[0]]
        self.assertEqual(al.key("b", fb.items[-1], "m.py"), ("C", "m.py", "f", 5))
        # without the map nothing below the root lines up
        _, toks = stream(self, ta, tb)
        self.assertEqual(toks[:3], ["=C <module>", "-L1", "-L5"])


class TestApi(unittest.TestCase):
    def test_align_frames_and_laziness(self):
        ta, tb = build_extra_call(False), build_extra_call(True)
        al = Aligner(ta, tb)
        it = al.pairs()
        self.assertIs(iter(it), it)
        first = next(it)
        self.assertIsInstance(first, CallPair)
        pa, pb = ta.frames[ta.roots[0]].children[0], tb.frames[tb.roots[0]].children[0]
        ctx = AlignCtx(pa, pb, (), None, 1)
        body = list(Aligner(ta, tb).align_frames(pa, pb, ctx))
        self.assertEqual(tokens(body, ta, tb), ["=L5", "+L6", "+C log", "=L7"])
        self.assertTrue(all(p.ctx is ctx for p in body))

    def test_deterministic(self):
        ta, tb = build_generator(3), build_generator(5)
        t1 = tokens(list(align(ta, tb)), ta, tb)
        t2 = tokens(list(align(build_generator(3), build_generator(5))), ta, tb)
        self.assertEqual(t1, t2)

    def test_shapes_are_stable_digests(self):
        ta = build_loop([1, 2])
        al = Aligner(ta, ta)
        list(al.pairs())
        loop = Aligner(ta, ta).tree("a", ta.roots[0]).children[0]
        al2 = Aligner(ta, ta)
        shape = al2._shape("a", loop.iterations[0], "m.py")
        self.assertRegex(shape, r"^[0-9a-f]{16}$")
        self.assertEqual(shape, Aligner(ta, ta)._shape("a", loop.iterations[1], "m.py"))
        self.assertNotEqual(shape, Aligner(ta, ta)._shape("a", loop.iterations[2], "m.py"))


if __name__ == "__main__":
    unittest.main()
