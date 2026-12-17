"""align/aligner.py on real recorded fixture pairs (tests/fixtures, docs/INTERFACES.md
section 8). Each pair is recorded once per class into a temp dir; every stream
must pass tests.tracebuild.check_stream and the fixture's documented shape."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from forkpoint.align.aligner import Aligner, align
from forkpoint.datatypes import (
    AlignmentIndex, CallPair, ExtraIteration, FrameEnd, IterPair, StepPair, Unmatched, subtree_size,
)
from tests.support import FIXTURES, Options, read_trace, record_fixture, record_run, select_process
from tests.tracebuild import check_stream, tokens

PAIRS = {
    "branch": ("fx_branch.py", "5", "15"),
    "extra_call": ("fx_extra_call.py", "off", "on"),
    "exception": ("fx_exception.py", "2", "0"),
    "reconverge": ("fx_reconverge.py", "fast", "slow"),
    "value": ("fx_value.py", "a", "b"),
    "attr": ("fx_attr.py", "30", "45"),
    "noise": ("fx_noise.py", None, None),
    "extra_iter": ("fx_extra_iter.py", "4", "5"),
    "extra_iter_front": ("fx_extra_iter_front.py", "1", "0"),
    "generator": ("fx_generator.py", "3", "4"),
    "recursion": ("fx_recursion.py", "memo", "plain"),
}


class TestAlignFixtures(unittest.TestCase):
    traces: dict = {}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp(prefix="fp-t-"))
        opts = Options(timeout=120)
        for key, (name, a, b) in PAIRS.items():
            args_a = [a] if a is not None else []
            args_b = [b] if b is not None else []
            _, ta = record_fixture(name, *args_a, tmp=cls.tmp, options=opts, label=f"{key}-a")
            _, tb = record_fixture(name, *args_b, tmp=cls.tmp, options=opts, label=f"{key}-b")
            cls.traces[key] = (ta, tb)
        # fx_flaky: the run index selects the behaviour (fails iff it is 3)
        flaky = []
        for idx in (1, 3):
            res = record_run([sys.executable, "fx_flaky.py"], opts, cls.tmp / f"flaky-{idx}", run_index=idx,
                             cwd=FIXTURES, root=str(FIXTURES))
            flaky.append(read_trace(select_process(res).path))
        cls.traces["flaky"] = tuple(flaky)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    def aligned(self, key):
        ta, tb = self.traces[key]
        pairs = check_stream(self, align(ta, tb), ta, tb)
        return ta, tb, pairs, tokens(pairs, ta, tb)

    # ------------------------------------------------------------ every pair
    def test_all_streams_valid_and_deterministic(self):
        for key in list(PAIRS) + ["flaky"]:
            with self.subTest(key):
                ta, tb, pairs, toks = self.aligned(key)
                self.assertEqual(toks, tokens(list(align(ta, tb)), ta, tb))
                self.assertEqual(toks[0], "=C <module>")
                self.assertEqual(toks[-1], "=end <module>")

    def test_self_alignment_is_total(self):
        for key in PAIRS:
            ta, _ = self.traces[key]
            with self.subTest(key):
                pairs = check_stream(self, align(ta, ta), ta, ta)
                self.assertTrue(all(p.op == "=" for p in pairs))
                idx = AlignmentIndex.from_pairs(pairs, len(ta.events), len(ta.events))
                self.assertEqual(idx.matched_steps, ta.n_steps)

    # ------------------------------------------------------------ per fixture
    def test_branch(self):
        _, _, pairs, toks = self.aligned("branch")
        self.assertEqual(toks, ["=C <module>", "=L16", "=L19", "=L27", "=L33", "=C main", "=L28", "=L29",
                                "=C classify", "=L20", "-L23", "+L21", "=L24", "=end classify", "=L30",
                                "=end main", "=end <module>"])
        if_pair = [p for p in pairs if isinstance(p, StepPair) and p.a.line == 20][0]
        gap = [p for p in pairs if isinstance(p, Unmatched)]
        self.assertEqual([u.anchor for u in gap], [(if_pair.a.seq, if_pair.b.seq)] * 2)
        self.assertEqual([(u.side, u.item.line) for u in gap], [("a", 23), ("b", 21)])

    def test_extra_call(self):
        ta, tb, pairs, toks = self.aligned("extra_call")
        i = toks.index("=C process")
        self.assertEqual(toks[i:i + 6], ["=C process", "=L21", "+L22", "+C log_warning", "=L23", "=end process"])
        call = [p for p in pairs if isinstance(p, Unmatched) and p.item.kind == "C"][0]
        self.assertEqual((call.side, call.item.line), ("b", 22))
        if_pair = [p for p in pairs if isinstance(p, StepPair) and p.a.line == 21][0]
        self.assertEqual(call.anchor, (if_pair.a.seq, if_pair.b.seq))
        self.assertEqual(subtree_size(call.item, tb), (2, 1))

    def test_exception(self):
        ta, tb, pairs, toks = self.aligned("exception")
        self.assertEqual(toks[5:], ["=C main", "=L20", "=L21", "=C compute", "=L15", "-L16", "=end compute",
                                    "-L22", "=end main", "=end <module>"])
        fe = [p for p in pairs if isinstance(p, FrameEnd) and p.a.code.qual == "compute"][0]
        self.assertEqual((type(fe.a.end).__name__, type(fe.b.end).__name__), ("Return", "Unwind"))
        div = [p for p in pairs if isinstance(p, StepPair) and p.a.line == 15][0]
        self.assertIn("ZeroDivisionError", [getattr(e, "exc_type", "") for e in div.b.extras])

    def test_reconverge(self):
        _, _, pairs, toks = self.aligned("reconverge")
        self.assertEqual(toks[8:13], ["=C pick", "=L17", "-L18", "+L20", "=L21"])
        iters = [p for p in pairs if isinstance(p, IterPair)]
        self.assertEqual([(p.a.index, p.b.index, p.how) for p in iters], [(i, i, "value") for i in range(1, 7)])
        self.assertTrue(iters[-1].a.exit_check and iters[-1].b.exit_check)
        self.assertEqual(sum(1 for p in pairs if isinstance(p, Unmatched)), 2)

    def test_value_attr_noise_have_identical_structure(self):
        for key in ("value", "attr", "noise"):
            with self.subTest(key):
                _, _, pairs, toks = self.aligned(key)
                self.assertTrue(all(p.op == "=" for p in pairs), toks)
        _, _, _, toks = self.aligned("value")
        # the `with` line gets a second step when the block exits
        i = toks.index("=C load_rate")
        self.assertEqual(toks[i:i + 8], ["=C load_rate", "=L27", "=L28", "=L27", "=L29", "=L30", "=end load_rate",
                                       "=L38"])

    def test_extra_iteration_end(self):
        _, _, pairs, toks = self.aligned("extra_iter")
        self.assertNotIn("-", [t[0] for t in toks])
        ex = [p for p in pairs if isinstance(p, ExtraIteration)]
        self.assertEqual([(e.side, e.index, e.header_value, e.iteration.exit_check) for e in ex],
                         [("b", 5, "i=4", False)])
        self.assertEqual(ex[0].loop.header, 19)
        iters = [p for p in pairs if isinstance(p, IterPair)]
        self.assertEqual([(p.a.index, p.b.index) for p in iters], [(1, 1), (2, 2), (3, 3), (4, 4), (5, 6)])
        self.assertEqual(ex[0].anchor, (iters[3].a.last_seq, iters[3].b.last_seq))
        self.assertFalse([p for p in pairs if isinstance(p, Unmatched)])

    def test_extra_iteration_front_value_aware(self):
        _, _, pairs, _ = self.aligned("extra_iter_front")
        ex = [p for p in pairs if isinstance(p, ExtraIteration)]
        self.assertEqual([(e.side, e.index, e.header_value) for e in ex], [("b", 1, "i=0")])
        iters = [p for p in pairs if isinstance(p, IterPair)]
        self.assertEqual([(p.a.index, p.b.index, p.how) for p in iters],
                         [(1, 2, "value"), (2, 3, "value"), (3, 4, "value"), (4, 5, "value"), (5, 6, "value")])
        self.assertEqual([p.a.header_value for p in iters[:4]], ["i=1", "i=2", "i=3", "i=4"])
        lp = [p for p in pairs if p.kind == "loop"][0]
        self.assertEqual(ex[0].anchor, (lp.a.first_seq - 1, lp.b.first_seq - 1))
        self.assertEqual(ex[0].ctx, lp.ctx)

    def test_generator(self):
        ta, tb, pairs, toks = self.aligned("generator")
        ex = [p for p in pairs if isinstance(p, ExtraIteration)]
        self.assertEqual([(e.side, e.loop.header, e.index, e.header_value) for e in ex],
                         [("b", 16, 4, "i=3"), ("b", 24, 4, "v=3")])
        # one fid per generator frame across all resumes; its body follows its CallPair
        gen_call = [p for p in pairs if isinstance(p, CallPair) and ta.frames[p.a.fid].code.qual == "numbers"][0]
        i = pairs.index(gen_call)
        self.assertEqual(toks[i + 1:i + 3], ["=loop 16", "=iter 1/1 value"])
        gen_steps = [p for p in pairs if isinstance(p, StepPair) and p.ctx.fa == gen_call.a.fid]
        self.assertEqual(len(gen_steps), len(ta.frames[gen_call.a.fid].steps))
        self.assertEqual({p.a.fid for p in gen_steps}, {gen_call.a.fid})
        # B's extra consumer iteration comes after the generator's in the stream,
        # but is earlier in time (call-tree order)
        self.assertLess(pairs.index(ex[0]), pairs.index(ex[1]))
        self.assertGreater(ex[0].iteration.first_seq, ex[1].iteration.first_seq)

    def test_recursion(self):
        ta, tb, pairs, toks = self.aligned("recursion")
        fib_a = [f for f in ta.frames.values() if f.code.qual == "fib"]
        fib_b = [f for f in tb.frames.values() if f.code.qual == "fib"]
        self.assertEqual((len(fib_a), len(fib_b)), (15, 67))
        matched = [p for p in pairs if isinstance(p, CallPair) and ta.frames[p.a.fid].code.qual == "fib"]
        self.assertEqual(len(matched), 15)  # A's whole recursion tree is aligned
        extra = [p for p in pairs if isinstance(p, Unmatched) and p.item.kind == "C"]
        self.assertEqual(len(extra), 10)
        self.assertEqual({p.side for p in extra}, {"b"})
        self.assertEqual({p.item.line for p in extra}, {21})
        self.assertEqual(sum(subtree_size(p.item, tb)[1] for p in extra), 52)
        # every frame A computed stores into the memo (line 23), B never does:
        # fib(8..0) = 9 one-sided steps, right after the matched line-22 step
        stores = [p for p in pairs if isinstance(p, Unmatched) and p.side == "a" and p.item.line == 23]
        self.assertEqual(len(stores), 9)
        for u in stores:
            self.assertEqual(ta.events[u.anchor[0]].line, 22)

    def test_flaky(self):
        _, _, pairs, toks = self.aligned("flaky")
        self.assertEqual(toks[5:], ["=C main", "=L16", "=L17", "-L20", "+L18", "+L19", "=end main",
                                    "=end <module>"])

    def test_small_d_cap_still_valid(self):
        for key in ("recursion", "generator", "reconverge"):
            ta, tb = self.traces[key]
            with self.subTest(key):
                check_stream(self, Aligner(ta, tb, d_cap=0).pairs(), ta, tb)


if __name__ == "__main__":
    unittest.main()
