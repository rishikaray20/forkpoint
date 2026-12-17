"""report/build.py build_windows / build_stations (stage 8, implemented in
report/viewdata.py): hand-built traces + hand-built ClassifyResults."""

from __future__ import annotations

import json
import unittest

from forkpoint.datatypes import (
    AlignedOrder, AlignmentIndex, CausalChain, ChainOrigin, ChainStep, ClassifyResult, Divergence, DivergenceKind,
    Loc, Origin,
)
from forkpoint.report import build, viewdata
from forkpoint.report.model import Station, Window
from forkpoint.tracefile.varindex import VarIndex
from tests.tracebuild import TB


# -------------------------------------------------------------------------
# fixtures
# -------------------------------------------------------------------------
def linear(n: int, *, exit_code: int = 0):
    """Root module frame with n steps (line i+1, delta {"k": "i"})."""
    tb = TB()
    cid = tb.code("<module>", first=1, last=n + 1)
    fid = tb.call(cid)
    for i in range(n):
        tb.step(fid, i + 1, {"k": str(i)})
    tb.ret(fid, n + 1)
    return tb.trace(exit_code=exit_code)


def matched(ta, tb_, b_extra_after: int | None = None, n_extra: int = 0):
    """AlignedOrder/AlignmentIndex pairing steps 1:1 (Calls/returns too).
    Optionally B has ``n_extra`` unmatched steps after A step index
    ``b_extra_after`` (the B trace must contain them)."""
    order = AlignedOrder()
    idx = AlignmentIndex(len(ta.events), len(tb_.events))
    sa, sb = ta.step_seqs, tb_.step_seqs
    j = 0
    for i, a in enumerate(sa):
        order.append(a, sb[j])
        idx.add(a, sb[j], is_step=True)
        j += 1
        if b_extra_after is not None and i == b_extra_after:
            for _ in range(n_extra):
                order.append(None, sb[j])
                j += 1
    for fid, fr in ta.frames.items():
        if fid in tb_.frames:
            idx.add(fr.call.seq, tb_.frames[fid].call.seq)
    return order, idx


def value_div(did: int, ta, tb_, pos: int, *, downstream: bool = False, side: str = "both") -> Divergence:
    """VALUE divergence at step index ``pos`` of both traces."""
    sa, sb = ta.steps[pos], tb_.steps[pos]
    return Divergence(did, DivergenceKind.VALUE, Loc(sa.seq, sa.fid, "m.py", sa.line),
                      Loc(sb.seq, sb.fid, "m.py", sb.line), side=side, group=f"m.py:{sa.line}",
                      downstream=downstream)


def result(divs, order, idx, *, fork=0, heads=None) -> ClassifyResult:
    return ClassifyResult(divergences=divs, fork=fork if divs else None,
                          group_heads=heads if heads is not None else ([fork] if divs else []),
                          order=order, index=idx)


def windows(ta, tb_, res, chains=None, **kw):
    return build.build_windows(ta, tb_, res, VarIndex(ta), VarIndex(tb_), chains or {}, **kw)


def span(ta, w):
    """(first, last) A step index covered by a window."""
    pos = {s: i for i, s in enumerate(ta.step_seqs)}
    seqs = [p[0] for p in w.pairs if p[0] is not None]
    return pos[seqs[0]], pos[seqs[-1]]


# -------------------------------------------------------------------------
# windows
# -------------------------------------------------------------------------
class TestWindowSelection(unittest.TestCase):
    def setUp(self):
        self.ta, self.tb = linear(100), linear(100)
        self.order, self.idx = matched(self.ta, self.tb)

    def run_divs(self, positions, heads=None, downstream=(), **kw):
        divs = [value_div(i, self.ta, self.tb, p, downstream=i in downstream) for i, p in enumerate(positions)]
        res = result(divs, self.order, self.idx, heads=heads)
        return windows(self.ta, self.tb, res, **kw)

    def test_radius(self):
        ws = self.run_divs([50], radius=5)
        self.assertEqual(len(ws), 1)
        w = ws[0]
        self.assertIsInstance(w, Window)
        self.assertEqual(span(self.ta, w), (45, 55))
        self.assertEqual(len(w.pairs), 11)
        self.assertEqual(w.frm, {"a": self.ta.steps[45].seq, "b": self.tb.steps[45].seq})
        self.assertEqual(w.to, {"a": self.ta.steps[55].seq, "b": self.tb.steps[55].seq})
        self.assertEqual([r[0] for r in w.steps["a"]], [self.ta.steps[i].seq for i in range(45, 56)])

    def test_clamped_at_edges(self):
        ws = self.run_divs([2], radius=5)
        self.assertEqual(span(self.ta, ws[0]), (0, 7))
        ws = self.run_divs([98], radius=5)
        self.assertEqual(span(self.ta, ws[0]), (93, 99))

    def test_merge_overlapping_and_adjacent(self):
        ws = self.run_divs([50, 58], heads=[0, 1], radius=5)
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 63)])
        ws = self.run_divs([50, 61], heads=[0, 1], radius=5)  # [45,55] + [56,66] are adjacent
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 66)])
        ws = self.run_divs([50, 62], heads=[0, 1], radius=5)
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 55), (57, 67)])

    def test_windows_sorted_and_disjoint(self):
        ws = self.run_divs([50, 10, 80], heads=[0, 1, 2], radius=3)
        spans = [span(self.ta, w) for w in ws]
        self.assertEqual(spans, [(7, 13), (47, 53), (77, 83)])

    def test_steps_cap_nearest_to_fork_first(self):
        # fork at 50; heads at 10 (far) and 70 (near): 70 wins the budget
        ws = self.run_divs([50, 10, 70], heads=[0, 1, 2], radius=5, steps_cap=22)
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 55), (65, 75)])
        for side in ("a", "b"):
            self.assertLessEqual(sum(len(w.steps[side]) for w in ws), 22)

    def test_steps_cap_trims_toward_fork(self):
        ws = self.run_divs([50, 90], heads=[0, 1], radius=5, steps_cap=15)
        # the fork window fits (11); the 90 window keeps 4 steps grown from its
        # end nearest the fork
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 55), (85, 88)])

    def test_cap_smaller_than_fork_window(self):
        ws = self.run_divs([50], radius=5, steps_cap=3)
        self.assertEqual(len(ws), 1)
        lo, hi = span(self.ta, ws[0])
        self.assertTrue(lo <= 50 <= hi)
        self.assertEqual(hi - lo + 1, 3)

    def test_tier2_uses_leftover_budget_only(self):
        # div 1 (downstream, not a head) at 60 is tier 2; head at 90 is tier 1
        ws = self.run_divs([50, 60, 90], heads=[0, 2], downstream=(1,), radius=5, steps_cap=22)
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 55), (85, 95)])
        ws = self.run_divs([50, 60, 90], heads=[0, 2], downstream=(1,), radius=5, steps_cap=1000)
        self.assertEqual([span(self.ta, w) for w in ws], [(45, 65), (85, 95)])

    def test_chain_points(self):
        divs = [value_div(0, self.ta, self.tb, 50)]
        res = result(divs, self.order, self.idx)
        s20a, s20b = self.ta.steps[20].seq, self.tb.steps[20].seq
        s30a = self.ta.steps[30].seq
        chain = CausalChain("fork", [ChainStep("both", {"a": s20a, "b": s20b}, "m.py", 21, var="k")],
                            ChainOrigin(Origin.INPUT, "input", "m.py", 31, side="a", seq={"a": s30a, "b": None}))
        ws = windows(self.ta, self.tb, res, {"fork": chain}, radius=2)
        self.assertEqual([span(self.ta, w) for w in ws], [(18, 22), (28, 32), (48, 52)])

    def test_non_step_seq_maps_to_step_at_or_before(self):
        # the Return event of the module frame is not a Step: it maps to the last step
        ret_a = self.ta.frames[1].end.seq
        d = Divergence(0, DivergenceKind.EXIT, Loc(ret_a, 1, "m.py", 101), Loc(self.tb.frames[1].end.seq, 1, "m.py", 101))
        ws = windows(self.ta, self.tb, result([d], self.order, self.idx), radius=1)
        self.assertEqual(span(self.ta, ws[0]), (98, 99))
        # the Call event precedes every Step: it maps to the first Step
        call_a = self.ta.frames[1].call.seq
        d = Divergence(0, DivergenceKind.VALUE, Loc(call_a, 1, "m.py", 0), None, side="a")
        ws = windows(self.ta, self.tb, result([d], self.order, self.idx), radius=1)
        self.assertEqual(span(self.ta, ws[0]), (0, 1))

    def test_no_order_or_no_points(self):
        divs = [value_div(0, self.ta, self.tb, 50)]
        self.assertEqual(windows(self.ta, self.tb, ClassifyResult(divergences=divs, fork=0)), [])
        self.assertEqual(windows(self.ta, self.tb, result([], self.order, self.idx)), [])
        self.assertEqual(windows(self.ta, self.tb, result([], AlignedOrder(), self.idx)), [])

    def test_deterministic_and_json_roundtrip(self):
        a = self.run_divs([50, 10, 70], heads=[0, 1, 2], radius=4)
        b = self.run_divs([50, 10, 70], heads=[0, 1, 2], radius=4)
        ja = [w.to_json() for w in a]
        self.assertEqual(ja, [w.to_json() for w in b])
        self.assertEqual([Window.from_json(json.loads(json.dumps(x))).to_json() for x in ja], ja)


class TestOneSidedWindows(unittest.TestCase):
    def test_side_without_entries_uses_nearest_seq(self):
        ta = linear(20)
        tbb = TB()
        cid = tbb.code("<module>", first=1, last=40)
        fid = tbb.call(cid)
        for i in range(20):
            tbb.step(fid, i + 1, {"k": str(i)})
            if i == 9:
                for j in range(5):  # 5 extra B steps after step index 9
                    tbb.step(fid, 30 + j, {"e": str(j)})
        tbb.ret(fid, 40)
        tb_ = tbb.trace()
        order, idx = matched(ta, tb_, b_extra_after=9, n_extra=5)
        extra = tb_.steps[12]  # the 3rd extra B step
        d = Divergence(0, DivergenceKind.EXTRA_ITERATION, Loc(ta.steps[9].seq, 1, "m.py", 10),
                       Loc(extra.seq, 1, "m.py", extra.line), side="b")
        ws = windows(ta, tb_, result([d], order, idx), radius=1)
        self.assertEqual(len(ws), 1)  # [8,10] and [11,13] touch: merged
        w = ws[0]
        self.assertIn([None, extra.seq], w.pairs)
        only_b = windows(ta, tb_, ClassifyResult(divergences=[Divergence(
            0, DivergenceKind.EXTRA_ITERATION, None, Loc(extra.seq, 1, "m.py", extra.line), side="b")],
            fork=0, group_heads=[0], order=order, index=idx), radius=1)
        w = only_b[0]
        self.assertEqual(w.pairs, [[None, tb_.steps[11].seq], [None, extra.seq], [None, tb_.steps[13].seq]])
        self.assertEqual(w.steps["a"], [])
        self.assertEqual(w.frm["a"], ta.steps[9].seq)  # nearest A seq before the window
        self.assertEqual(w.to["a"], ta.steps[9].seq)
        self.assertEqual(w.frm["b"], tb_.steps[11].seq)
        self.assertEqual(w.to["b"], tb_.steps[13].seq)
        self.assertEqual(w.stacks["a"], {})
        self.assertEqual(w.init["a"], {})
        self.assertEqual(w.init["b"]["1"], {"k": "9", "e": "0"})


class TestWindowContent(unittest.TestCase):
    def build(self):
        tb = TB()
        mod = tb.code("<module>", first=1, last=30)
        f = tb.code("f", first=20, last=25)
        m = tb.call(mod)
        tb.step(m, 1, {"a": "1"})
        tb.step(m, 2, {"b": "2"})
        tb.step(m, 3)
        c = tb.call(f, parent=m, line=3, args={"x": "7"})
        tb.step(c, 21, {"y": "8"})
        tb.step(c, 22)
        tb.out(c, "hello\n")
        tb.raise_(c, 22, "ValueError", "bad")
        tb.unwind(c, 22)
        tb.step(m, 4)
        tb.out(m, "z" * 3000)
        tb.ret(m, 5)
        return tb.trace(exit_code=1)

    def test_rows_stacks_init(self):
        ta, tb_ = self.build(), self.build()
        order, idx = matched(ta, tb_)
        first_f = ta.steps[3]  # f's first step
        self.assertEqual(first_f.fid, 2)
        d = Divergence(0, DivergenceKind.VALUE, Loc(first_f.seq, 2, "m.py", 21), Loc(first_f.seq, 2, "m.py", 21))
        ws = windows(ta, tb_, result([d], order, idx), radius=0)
        self.assertEqual(len(ws), 1)
        w = ws[0]
        self.assertEqual(w.pairs, [[first_f.seq, first_f.seq]])
        self.assertEqual(w.steps["a"], [[first_f.seq, 2, 21, {"y": "8"}]])
        # the frame entered inside the window starts from its Call args; its
        # caller (no step in the window) from its locals just before ``from``
        self.assertEqual(w.init["a"], {"1": {"a": "1", "b": "2"}, "2": {"x": "7"}})
        st = w.stacks["a"]
        self.assertEqual(sorted(st), ["1", "2"])
        self.assertEqual(st["2"]["parent"], 1)
        self.assertEqual(st["2"]["line"], 3)
        self.assertEqual(st["2"]["first"], ta.frames[2].call.seq)
        self.assertEqual(st["2"]["last"], ta.frames[2].end.seq)
        self.assertEqual(st["1"]["ei"], "main")
        self.assertTrue(st["2"]["ei"].startswith("main>f"), st["2"]["ei"])

    def test_extras(self):
        ta, tb_ = self.build(), self.build()
        order, idx = matched(ta, tb_)
        d = Divergence(0, DivergenceKind.VALUE, Loc(ta.steps[4].seq, 2, "m.py", 22), Loc(tb_.steps[4].seq, 2, "m.py", 22))
        w = windows(ta, tb_, result([d], order, idx), radius=1)[0]
        rows = {r[0]: r for r in w.steps["a"]}
        raising = rows[ta.steps[4].seq]
        self.assertEqual(len(raising), 5)
        kinds = [x[0] for x in raising[4]]
        self.assertIn("O", kinds)
        self.assertIn("X", kinds)
        self.assertIn(["X", "ValueError", "bad"], raising[4])
        self.assertEqual(next(x for x in raising[4] if x[0] == "O")[2], "hello\n")
        last = rows[ta.steps[5].seq]
        out = next(x for x in last[4] if x[0] == "O")
        self.assertEqual(len(out[2]), viewdata.OUT_TEXT_CAP)
        self.assertTrue(any(x[0] == "R" for x in last[4]))
        plain = rows[ta.steps[3].seq]
        self.assertEqual(len(plain), 4)  # no extras -> no 5th element
        self.assertEqual(viewdata.step_row(ta.steps[3]), plain)


# -------------------------------------------------------------------------
# stations
# -------------------------------------------------------------------------
class TestStations(unittest.TestCase):
    def build(self, *, b_variant: bool):
        tb = TB()
        mod = tb.code("<module>", first=1, last=50)
        f = tb.code("f", first=10, last=20)
        g = tb.code("g", first=30, last=40)
        m = tb.call(mod)
        tb.step(m, 1, {"a": "1"})
        c = tb.call(f, parent=m, line=1)
        tb.step(c, 11)
        cg = tb.call(g, parent=c, line=11)  # depth 2: no station
        tb.step(cg, 31)
        tb.ret(cg, 31)
        tb.ret(c, 11)
        tb.step(m, 2)
        tb.out(m, "total: 1\nmore\n")
        if b_variant:
            h = tb.call(g, parent=m, line=2)  # B-only depth-1 call
            tb.step(h, 31)
            tb.ret(h, 31)
        tb.step(m, 3)
        tb.ret(m, 4)
        return tb.trace(exit_code=1 if b_variant else 0)

    def setUp(self):
        self.ta, self.tb = self.build(b_variant=False), self.build(b_variant=True)
        ta, tb_ = self.ta, self.tb
        order = AlignedOrder()
        idx = AlignmentIndex(len(ta.events), len(tb_.events))
        sb = [s for s in tb_.step_seqs if tb_.events[s].fid != 4]
        for a, b in zip(ta.step_seqs, sb):
            order.append(a, b)
            idx.add(a, b, is_step=True)
        for fid in (1, 2, 3):
            idx.add(ta.frames[fid].call.seq, tb_.frames[fid].call.seq)
        self.extra_b = tb_.frames[4].call.seq
        s = lambda t, i: t.steps[i].seq  # noqa: E731
        D, K = Divergence, DivergenceKind
        self.divs = [
            D(0, K.VALUE, Loc(s(ta, 0), 1, "m.py", 1), Loc(s(tb_, 0), 1, "m.py", 1), group="m.py:1"),
            D(1, K.CONTROL, Loc(s(ta, 2), 1, "m.py", 2), Loc(s(tb_, 2), 1, "m.py", 2), group="m.py:2"),
            D(2, K.EXTRA_CALL, Loc(s(ta, 3), 1, "m.py", 2), Loc(self.extra_b, 4, "m.py", 2), side="b",
              group="m.py:2", detail={"qual": "pkg.g"}),
            D(3, K.EXCEPTION, Loc(s(ta, 1), 2, "m.py", 11), Loc(s(tb_, 1), 2, "m.py", 11),
              group="m.py:11", detail={"a": None, "b": {"type": "KeyError", "msg": "x"}}),
            D(4, K.VALUE, Loc(s(ta, 3), 1, "m.py", 3), Loc(s(tb_, 5), 1, "m.py", 3), group="m.py:3",
              downstream=True),
            D(5, K.EXTRA_ITERATION, Loc(s(ta, 3), 1, "m.py", 3), Loc(s(tb_, 5), 1, "m.py", 3), side="b",
              group="m.py:3", detail={"index": 3}),
            D(6, K.MISSING_CALL, Loc(s(ta, 1), 2, "m.py", 11), Loc(s(tb_, 1), 2, "m.py", 11), side="a",
              group="m.py:11", detail={"qual": "f"}),
            D(7, K.EXIT, Loc(s(ta, 3), 1, "m.py", 3), Loc(s(tb_, 5), 1, "m.py", 3), group="exit",
              detail={"a": 0, "b": 1}),
        ]
        self.res = ClassifyResult(divergences=self.divs, fork=1, group_heads=[1, 0, 2, 3, 7], order=order,
                                  index=idx)
        self.st = build.build_stations(ta, tb_, self.res)

    def by(self, t):
        return [s for s in self.st if s.t == t]

    def test_types_and_labels(self):
        self.assertTrue(all(isinstance(s, Station) for s in self.st))
        calls = self.by("call")
        self.assertEqual([c.label for c in calls], ["main", "f", "g"])
        main, f, g = calls
        self.assertEqual((main.a, main.b), (self.ta.frames[1].call.seq, self.tb.frames[1].call.seq))
        self.assertEqual((f.a, f.b), (self.ta.frames[2].call.seq, self.tb.frames[2].call.seq))
        self.assertEqual((g.a, g.b), (None, self.extra_b))  # B-only depth-1 call; depth-2 g excluded
        fork = self.by("fork")
        self.assertEqual(len(fork), 1)
        self.assertEqual((fork[0].div, fork[0].label), (1, "CONTROL m.py:2"))
        self.assertEqual([(s.div, s.label) for s in self.by("div")], [(0, "VALUE m.py:1")])  # not 4, not EXIT
        self.assertEqual([(s.div, s.label) for s in self.by("exc")], [(3, "KeyError")])
        extra = sorted((s.div, s.label, s.a) for s in self.by("extra"))
        self.assertEqual(extra, [(2, "g()", None), (5, "iteration 3", None)])
        miss = self.by("missing")
        self.assertEqual([(s.div, s.label, s.b) for s in miss], [(6, "f()", None)])
        ex = self.by("exit")
        self.assertEqual(len(ex), 1)
        self.assertEqual((ex[0].label, ex[0].div), ("exit 0 | 1", 7))
        self.assertEqual((ex[0].a, ex[0].b), (self.ta.steps[-1].seq, self.tb.steps[-1].seq))
        self.assertIs(self.st[-1], ex[0])

    def test_outputs_merge_matched_writers(self):
        outs = self.by("out")
        self.assertEqual(len(outs), 1)
        o = outs[0]
        self.assertEqual(o.label, "total: 1")
        self.assertEqual((o.a, o.b), (self.ta.steps[3].seq, self.tb.steps[3].seq))

    def test_sorted_by_a_key_with_anchors(self):
        anchors = viewdata._Anchors(self.res)

        def key(s):
            if s.t == "exit":  # D51: after everything the runs did
                return len(self.ta.events)
            a = s.at.get("a") if s.at and s.at.get("a") is not None else s.a  # D51: output ticks at the write
            if a is not None:
                return a
            if s.div is not None:  # a one-sided divergence: its absent side's Loc holds the anchor
                loc = self.res.divergences[s.div].a
                if loc is not None and loc.seq is not None:
                    return loc.seq
            return anchors.other("b", s.at.get("b") if s.at and s.at.get("b") is not None else s.b)
        keys = [key(s) for s in self.st]
        self.assertEqual(keys, sorted(keys))
        # the B-only call station sits after the A step it is anchored to
        g = self.by("call")[2]
        self.assertGreaterEqual(key(g), self.ta.steps[3].seq)

    def test_json_and_determinism(self):
        again = build.build_stations(self.ta, self.tb, self.res)
        self.assertEqual([s.to_json() for s in again], [s.to_json() for s in self.st])
        for s in self.st:
            self.assertEqual(Station.from_json(json.loads(json.dumps(s.to_json()))).to_json(), s.to_json())

    def test_identical_runs(self):
        ta = linear(5)
        order, idx = matched(ta, ta)
        st = build.build_stations(ta, ta, ClassifyResult(order=order, index=idx))
        self.assertEqual([(s.t, s.label) for s in st], [("call", "main"), ("exit", "exit 0")])

    def test_caps(self):
        old = viewdata.MAX_DIV_STATIONS
        viewdata.MAX_DIV_STATIONS = 2
        try:
            st = build.build_stations(self.ta, self.tb, self.res)
        finally:
            viewdata.MAX_DIV_STATIONS = old
        divish = [s for s in st if s.t in ("fork", "div", "exc", "extra", "missing")]
        self.assertEqual(len(divish), 2)
        self.assertIn("fork", [s.t for s in divish])

    def test_label_shortened(self):
        self.assertEqual(viewdata._short("x" * 40), "x" * 23 + "\u2026")
        self.assertEqual(viewdata._short("\n  hi\nthere"), "hi")


if __name__ == "__main__":
    unittest.main()
