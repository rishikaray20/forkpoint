"""align/classify.py on hand-built traces (stage 4): every divergence kind,
CONTROL details, exception dedupe (D32), downstream taint, regions/rejoin,
headline selection, counts, AlignedOrder, warnings and output_fork.

Traces are built with tests.tracebuild.TB (the step delta passed is the
effect OF that step) and aligned with the real aligner; streams are checked
with check_stream first so a failure points at the right stage.
"""

from __future__ import annotations

import unittest

from forkpoint.align.aligner import align
from forkpoint.align.classify import LOW_MATCH_WARNING, classify, output_fork, tkey
from forkpoint.align.normalize import Comparator
from forkpoint.datatypes import DivergenceKind as K
from forkpoint.tracefile.model import Step
from tests.test_aligner_synthetic import build_extra_call
from tests.tracebuild import TB, check_stream


def run(tc, ta, tb, **kw):
    pairs = check_stream(tc, align(ta, tb), ta, tb)
    return classify(pairs, ta, tb, comparator=kw.pop("comparator", Comparator()), **kw)


def kinds(res) -> list:
    return [d.kind for d in res.divergences]


def of_kind(res, kind) -> list:
    return [d for d in res.divergences if d.kind is kind]


# ---------------------------------------------------------------- builders
BRANCH_SRC = ("def classify(x):\n"      # 1
              "    if x > 10:\n"         # 2
              "        label = 'big'\n"  # 3
              "    else:\n"              # 4
              "        label = 'small'\n"  # 5
              "    return label\n"       # 6
              "\n"                       # 7
              "x = X\n"                  # 8
              "print(classify(x))\n")    # 9


def build_branch(x: int):
    tb = TB()
    cm, cc = tb.code("<module>"), tb.code("classify")
    m = tb.call(cm)
    tb.step(m, 1)
    tb.step(m, 8, {"x": str(x)})
    tb.step(m, 9)
    c = tb.call(cc, parent=m, line=9, args={"x": str(x)})
    tb.step(c, 2)
    label = "'big'" if x > 10 else "'small'"
    tb.step(c, 3 if x > 10 else 5, {"label": label})
    tb.step(c, 6)
    tb.ret(c, 6, label)
    tb.out(m, label.strip("'") + "\n")
    tb.ret(m, 9)
    return tb.trace({"m.py": BRANCH_SRC})


EXC_SRC = ("def div(a, b):\n"     # 1
           "    return a / b\n"   # 2
           "\n"                   # 3
           "def main(b):\n"       # 4
           "    r = div(6, b)\n"  # 5
           "    print(r)\n"       # 6
           "\n"                   # 7
           "main(B)\n")           # 8


def build_exc(b: int):
    tb = TB()
    cm, cd, cmain = tb.code("<module>"), tb.code("div"), tb.code("main")
    m = tb.call(cm)
    tb.steps(m, 1, 4, 8)
    mn = tb.call(cmain, parent=m, line=8, args={"b": str(b)})
    tb.step(mn, 5)
    d = tb.call(cd, parent=mn, line=5, args={"a": "6", "b": str(b)})
    tb.step(d, 2)
    if b == 0:
        tb.raise_(d, 2, "ZeroDivisionError", "division by zero")
        tb.unwind(d, 2)
        tb.raise_(mn, 5, "ZeroDivisionError", "division by zero")
        tb.unwind(mn, 5)
        tb.raise_(m, 8, "ZeroDivisionError", "division by zero")
        tb.unwind(m, 8)
        tb.out(m, "Traceback ...\nZeroDivisionError: division by zero\n", "2")
        return tb.trace({"m.py": EXC_SRC}, exit_code=1)
    r = str(6 / b)
    tb.ret(d, 2, r)
    tb.step(mn, 5, {"r": r})  # the assignment completes when line 6 starts (delta of line 5)
    tb.step(mn, 6)
    tb.out(mn, r + "\n")
    tb.ret(mn, 6)
    tb.ret(m, 8)
    return tb.trace({"m.py": EXC_SRC})


LOOP_SRC = ("def f(n):\n"              # 1
            "    for i in range(n):\n"  # 2
            "        t = i\n"           # 3
            "    return n\n"            # 4
            "\n"                        # 5
            "f(N)\n")                   # 6


def build_loop(n: int):
    tb = TB()
    cm, cf = tb.code("<module>"), tb.code("f")
    m = tb.call(cm)
    tb.steps(m, 1, 6)
    f = tb.call(cf, parent=m, line=6, args={"n": str(n)})
    for i in range(n):
        tb.step(f, 2, {"i": str(i)})
        tb.step(f, 3, {"t": str(i)})
    tb.step(f, 2)
    tb.step(f, 4)
    tb.ret(f, 4, str(n))
    tb.ret(m, 6)
    return tb.trace({"m.py": LOOP_SRC})


FLOW_SRC = ("a = A\n"       # 1
            "b = a + 1\n"   # 2
            "c = 5\n"       # 3
            "d = c * 2\n")  # 4


def build_flow(a: int, c: int = 5):
    tb = TB()
    cm = tb.code("<module>")
    m = tb.call(cm)
    tb.step(m, 1, {"a": str(a)})
    tb.step(m, 2, {"b": str(a + 1)})
    tb.step(m, 3, {"c": str(c)})
    tb.step(m, 4, {"d": str(c * 2)})
    tb.ret(m, 4)
    return tb.trace({"m.py": FLOW_SRC})


# ---------------------------------------------------------------- tests
class TestIdentical(unittest.TestCase):
    def test_no_divergence(self):
        res = run(self, build_branch(5), build_branch(5))
        self.assertEqual(res.divergences, [])
        self.assertIsNone(res.fork)
        self.assertEqual(res.regions, [])
        self.assertEqual(res.counts, {})
        self.assertEqual(res.group_heads, [])
        self.assertEqual(res.identical_prefix, res.steps_a)
        self.assertEqual(res.matched_steps, res.steps_a)
        self.assertEqual(res.match_ratio, 1.0)
        self.assertIsNone(res.output_fork)
        self.assertEqual(res.warnings, [])

    def test_masked_values_are_equal(self):
        ta, tb = build_flow(1), build_flow(1)
        res = run(self, ta, tb)
        self.assertEqual(res.divergences, [])


class TestValueAndDownstream(unittest.TestCase):
    def setUp(self):
        self.ta, self.tb = build_flow(1), build_flow(2)
        self.res = run(self, self.ta, self.tb)

    def test_values(self):
        vals = of_kind(self.res, K.VALUE)
        self.assertEqual([(d.a.line, d.vars[0].name) for d in vals], [(1, "a"), (2, "b")])
        a, b = vals
        self.assertEqual((a.vars[0].a, a.vars[0].b), ("1", "2"))
        # observed: the step made calls, so its delta is seen when it ends (narrate.first_difference)
        self.assertEqual({k: v for k, v in a.detail.items() if k != "observed"}, {"where": "delta"})
        self.assertFalse(a.downstream)
        self.assertTrue(b.downstream)  # line 2 reads `a`, which already differed
        self.assertEqual(a.group, "m.py:1")

    def test_fork_region_rejoin_prefix(self):
        res = self.res
        self.assertEqual(res.fork, 0)
        self.assertEqual(res.group_heads, [0])
        self.assertEqual(res.identical_prefix, 0)
        self.assertEqual(res.counts, {"VALUE": 2})
        self.assertEqual(len(res.regions), 1)
        reg = res.regions[0]
        self.assertEqual(reg.fork, 0)
        self.assertIsNotNone(reg.rejoin)
        self.assertEqual(reg.rejoin.line, 3)
        self.assertEqual([self.res.divergences[i].region for i in reg.divergences], [0, 0])

    def test_taint_follows_the_statements_inputs(self):
        # line 3 reads nothing: although `a` already differs in the frame, its
        # VALUE is independent (D47: taint by the statement's inputs; the
        # frame-local rule only applies to steps that call recorded functions)
        res = run(self, build_flow(1, c=5), build_flow(2, c=6))
        vals = of_kind(res, K.VALUE)
        self.assertEqual([d.a.line for d in vals], [1, 2, 3, 4])
        self.assertEqual([d.downstream for d in vals], [False, True, False, True])
        self.assertTrue(all(v.downstream == d.downstream for d in vals for v in d.vars))
        self.assertEqual(res.group_heads, [vals[0].id, vals[2].id])
        self.assertEqual(len(res.regions), 1)
        self.assertIsNone(res.regions[0].rejoin)  # no equal step after the fork

    def test_independent_value_after_a_rejoin_opens_its_own_region(self):
        res = run(self, build_flow(1, c=5), build_flow(1, c=6))
        vals = of_kind(res, K.VALUE)
        self.assertEqual([d.a.line for d in vals], [3, 4])
        self.assertEqual([d.downstream for d in vals], [False, True])
        self.assertEqual(res.identical_prefix, 2)
        self.assertEqual(res.fork, vals[0].id)

    def test_masks_suppress_values(self):
        res = run(self, self.ta, self.tb, comparator=Comparator(masks=["a", "b"]))
        self.assertEqual(res.divergences, [])

    def test_tkey(self):
        d = self.res.divergences[0]
        self.assertEqual(tkey(d)[:2], (d.a.seq, d.b.seq))


class TestControl(unittest.TestCase):
    def setUp(self):
        self.ta, self.tb = build_branch(5), build_branch(15)
        self.res = run(self, self.ta, self.tb)
        self.ctrl = of_kind(self.res, K.CONTROL)

    def test_one_control_is_the_fork(self):
        self.assertEqual(len(self.ctrl), 1)
        c = self.ctrl[0]
        self.assertEqual(self.res.fork, c.id)
        self.assertEqual(self.res.group_heads[0], c.id)
        self.assertEqual(c.side, "both")
        self.assertEqual(c.group, "m.py:2")

    def test_control_detail(self):
        c = self.ctrl[0]
        det = c.detail
        self.assertEqual(det["branch_line"], 2)
        self.assertEqual(det["taken"], {"a": "else", "b": "then"})
        self.assertEqual(det["cond"], {"a": False, "b": True})
        self.assertEqual(det["test"], "x > 10")
        self.assertEqual((det["na"], det["nb"]), (1, 1))
        self.assertEqual((det["a_lines"], det["b_lines"]), ([5], [3]))
        self.assertFalse(det["at_start"])
        self.assertEqual((c.a.line, c.b.line), (5, 3))
        self.assertEqual(c.a.qual, "classify")
        self.assertEqual([(v.name, v.a, v.b) for v in c.vars], [("x", "5", "15")])

    def test_values_args_return_output(self):
        res = self.res
        vals = of_kind(res, K.VALUE)
        wheres = [d.detail["where"] for d in vals]
        self.assertIn("args", wheres)
        self.assertIn("return", wheres)
        ret = next(d for d in vals if d.detail["where"] == "return")
        self.assertTrue(ret.downstream)
        self.assertEqual((ret.vars[0].a, ret.vars[0].b), ("'small'", "'big'"))
        out = of_kind(res, K.OUTPUT)
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0].detail["stream"], out[0].detail["line"], out[0].detail["col"]), ("stdout", 1, 1))
        self.assertEqual(res.counts, {"VALUE": 3, "CONTROL": 1, "OUTPUT": 1})  # x, args, return
        self.assertEqual(list(res.counts), ["VALUE", "CONTROL", "OUTPUT"])

    def test_region_rejoins_after_the_if(self):
        regs = self.res.regions
        self.assertEqual(len(regs), 1)
        r = regs[0]
        self.assertEqual(r.fork_line, 2)
        self.assertEqual(r.rejoin.line, 6)
        c = self.ctrl[0]
        self.assertEqual(c.region, 0)
        self.assertEqual(self.res.divergences[r.fork].kind, K.CONTROL)

    def test_identical_prefix(self):
        # steps 1 and the 'def' of line 1 before x differs at line 8
        self.assertEqual(self.res.identical_prefix, 1)

    def test_aligned_order_covers_every_step_once(self):
        order = self.res.order
        a_seqs = [x for x in order.a if x >= 0]
        b_seqs = [x for x in order.b if x >= 0]
        self.assertEqual(sorted(a_seqs), [s.seq for s in self.ta.steps])
        self.assertEqual(sorted(b_seqs), [s.seq for s in self.tb.steps])
        self.assertEqual(len(a_seqs), len(set(a_seqs)))
        one_sided = sum(1 for x, y in zip(order.a, order.b) if (x < 0) != (y < 0))
        self.assertEqual(one_sided, 2)  # the two arms


class TestExtraCall(unittest.TestCase):
    def test_extra_call_inside_control_gap(self):
        ta, tb = build_extra_call(False), build_extra_call(True)
        res = run(self, ta, tb)
        ctrl = of_kind(res, K.CONTROL)
        extra = of_kind(res, K.EXTRA_CALL)
        self.assertEqual(len(ctrl), 1)
        self.assertEqual(len(extra), 1)
        c, e = ctrl[0], extra[0]
        self.assertEqual(res.fork, c.id)  # the branch, not its consequence
        self.assertEqual(c.detail["taken"], {"a": "after", "b": "then"})
        self.assertEqual(c.detail["cond"], {"a": False, "b": True})
        self.assertEqual(e.side, "b")
        self.assertEqual(e.detail["qual"], "log")
        self.assertEqual(e.detail["callsite"], 6)
        self.assertEqual(e.detail["steps"], 1)
        self.assertEqual(e.b.line, 6)
        self.assertLess(tkey(c), tkey(e))
        self.assertEqual(of_kind(res, K.MISSING_CALL), [])

    def test_missing_call_is_the_mirror(self):
        ta, tb = build_extra_call(True), build_extra_call(False)
        res = run(self, ta, tb)
        miss = of_kind(res, K.MISSING_CALL)
        self.assertEqual(len(miss), 1)
        self.assertEqual(miss[0].side, "a")
        self.assertEqual(miss[0].detail["qual"], "log")
        self.assertEqual(of_kind(res, K.EXTRA_CALL), [])


class TestExtraIteration(unittest.TestCase):
    def test_extra_iteration_at_the_end(self):
        res = run(self, build_loop(2), build_loop(3))
        ei = of_kind(res, K.EXTRA_ITERATION)
        self.assertEqual(len(ei), 1)
        d = ei[0]
        self.assertEqual(d.side, "b")
        self.assertEqual(d.detail["header"], 2)
        self.assertEqual(d.detail["index"], 3)
        self.assertEqual(d.detail["header_value"], "i=2")
        self.assertEqual(d.b.line, 2)
        self.assertEqual(res.fork, d.id)
        self.assertEqual(len(res.regions), 1)
        self.assertIsNotNone(res.regions[0].rejoin)

    def test_zero_vs_some_iterations(self):
        res = run(self, build_loop(0), build_loop(2))
        ei = of_kind(res, K.EXTRA_ITERATION)
        self.assertTrue(ei)
        self.assertTrue(all(d.side == "b" for d in ei))
        self.assertEqual(res.fork, ei[0].id)


class TestExceptions(unittest.TestCase):
    def setUp(self):
        self.ta, self.tb = build_exc(2), build_exc(0)
        self.res = run(self, self.ta, self.tb)

    def test_one_exception_per_raise(self):
        exc = of_kind(self.res, K.EXCEPTION)
        self.assertEqual(len(exc), 1)  # propagation X events are attached, not repeated
        d = exc[0]
        self.assertEqual(d.side, "both")  # the raising step is matched; detail says who raised
        self.assertIsNone(d.detail["a"])
        self.assertEqual(d.detail["b"], {"type": "ZeroDivisionError", "msg": "division by zero"})
        self.assertTrue(d.detail["escaped"])
        self.assertEqual(d.detail["frames"], 3)
        self.assertEqual(d.b.line, 2)
        self.assertEqual(d.b.qual, "div")
        self.assertEqual(self.res.fork, d.id)

    def test_exit_and_output(self):
        res = self.res
        ex = of_kind(res, K.EXIT)
        self.assertEqual(len(ex), 1)
        self.assertEqual((ex[0].detail["a"], ex[0].detail["b"]), (0, 1))
        self.assertEqual({d.detail["stream"] for d in of_kind(res, K.OUTPUT)}, {"stdout", "stderr"})
        self.assertIsNone(res.regions[res.divergences[res.fork].region].rejoin)
        self.assertEqual(list(res.counts)[-1], "EXIT")

    def test_no_value_for_lost_writes(self):
        # `r` is never written in B: that is part of the exception, not a VALUE
        vals = of_kind(self.res, K.VALUE)
        self.assertFalse(any(v.name == "r" for d in vals for v in d.vars))

    def test_exit_code_override(self):
        res = run(self, build_exc(2), build_exc(2), exit_a=0, exit_b=3)
        self.assertEqual(kinds(res), [K.EXIT])
        self.assertEqual(res.fork, 0)
        self.assertEqual(res.divergences[0].detail["b"], 3)


class TestBenignExit(unittest.TestCase):
    def test_system_exit_is_not_an_exception(self):
        def build(fail: bool):
            tb = TB()
            cm = tb.code("<module>")
            m = tb.call(cm)
            tb.step(m, 1, {"fail": str(fail)})
            tb.step(m, 2)
            if fail:
                tb.step(m, 3)
                tb.raise_(m, 3, "SystemExit", "1")
                tb.unwind(m, 3)
                return tb.trace({"m.py": SRC}, exit_code=1)
            tb.step(m, 4)
            tb.ret(m, 4)
            return tb.trace({"m.py": SRC})

        SRC = ("fail = F\n"            # 1
               "if fail:\n"            # 2
               "    sys.exit(1)\n"     # 3
               "print('ok')\n")        # 4
        res = run(self, build(False), build(True))
        self.assertEqual(of_kind(res, K.EXCEPTION), [])
        self.assertEqual(len(of_kind(res, K.EXIT)), 1)
        ctrl = of_kind(res, K.CONTROL)
        self.assertEqual(len(ctrl), 1)
        self.assertEqual(res.fork, ctrl[0].id)
        self.assertEqual([r["type"] for r in ctrl[0].detail.get("raises", [])], ["SystemExit"])


class TestOutputFork(unittest.TestCase):
    def build(self, lines):
        tb = TB()
        cm = tb.code("<module>")
        m = tb.call(cm)
        for i, text in enumerate(lines, 1):
            tb.step(m, i)
            tb.out(m, text)
        tb.ret(m, len(lines))
        return tb.trace({"m.py": "pass\n" * len(lines)})

    def test_writer_steps_and_texts(self):
        ta = self.build(["subtotal 100\n", "tax = 20.0\n"])
        tb = self.build(["subtotal 100\n", "tax = 25.0\n"])
        of = output_fork(ta, tb, Comparator())
        self.assertEqual((of.stream, of.line, of.col), ("stdout", 2, 8))
        self.assertEqual((of.a_text, of.b_text), ("tax = 20.0", "tax = 25.0"))
        second_a = ta.steps[1].seq
        second_b = tb.steps[1].seq
        self.assertEqual((of.a_seq, of.b_seq), (second_a, second_b))
        self.assertIsNone(output_fork(ta, ta, Comparator()))
        self.assertIsNone(output_fork(ta, tb, Comparator(), stream="2"))

    def test_one_side_ended(self):
        ta = self.build(["a\n"])
        tb = self.build(["a\n", "b\n"])
        of = output_fork(ta, tb, Comparator())
        self.assertEqual((of.line, of.col), (2, 1))
        self.assertIsNone(of.a_seq)
        self.assertIsNotNone(of.b_seq)
        self.assertEqual((of.a_text, of.b_text), ("", "b"))


class TestWarnings(unittest.TestCase):
    def test_incomplete_trace(self):
        ta = build_flow(1)
        b = TB()
        cm = b.code("<module>")
        m = b.call(cm)
        b.step(m, 1, {"a": "1"})
        tb = b.trace({"m.py": FLOW_SRC}, footer=False)
        res = run(self, ta, tb)
        self.assertTrue(any("trace B is incomplete" in w for w in res.warnings))

    def test_low_match_ratio(self):
        def build(n: int):
            tb = TB()
            cm = tb.code("<module>")
            m = tb.call(cm)
            tb.step(m, 1)
            for i in range(n):
                tb.step(m, 10 + i)
            tb.ret(m, 1)
            return tb.trace({"m.py": "pass\n" * 40})

        res = run(self, build(1), build(20))
        self.assertLess(res.match_ratio, 0.4)
        self.assertIn(LOW_MATCH_WARNING, res.warnings)


class TestStepsAreSteps(unittest.TestCase):
    def test_locs_point_at_steps(self):
        ta, tb = build_branch(5), build_branch(15)
        res = run(self, ta, tb)
        for d in res.divergences:
            for side, loc, t in (("a", d.a, ta), ("b", d.b, tb)):
                if loc is None or loc.seq is None or d.kind is K.OUTPUT:
                    continue
                ev = t.event(loc.seq) if hasattr(t, "event") else None
                if isinstance(ev, Step):
                    self.assertEqual(ev.line, loc.line, (d.kind, side))
                self.assertTrue(loc.ei, (d.kind, side))


if __name__ == "__main__":
    unittest.main()
