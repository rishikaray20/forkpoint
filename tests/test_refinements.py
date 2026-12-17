"""Stage-10 refinements found while building the bundled examples.

* cause/walk.py: ``x = f(arg)`` follows f's differing return even when the
  arguments differ too; arguments bound by the step itself (one-line
  comprehension variables) fall back to the line's uses; a run of in-place
  mutations that only carry an existing difference (``rows.append`` in a loop)
  is one link at the write where the difference entered; a newest write that
  ran on one side only, on another line than the other side's write, is a
  one-sided link; INPUT ``source_line`` also counts line reads of the same
  reader on other lines (``header = next(rd)``).
* align/classify.py: identical_prefix and the order of the behavioral fork
  candidates use the time a VALUE delta / EXCEPTION is observed (the end of a
  step that called functions).
* report/narrate.visible_ws marks leading/trailing spaces of quoted items
  inside container displays; report/termbox shows two long values from just
  before their first difference.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K, Edge, Origin
from forkpoint.modes.runner import record_run, select_process
from forkpoint.pipeline import analyze, run_info_from
from forkpoint.report.narrate import visible_ws
from forkpoint.tracefile.model import enc_display
from forkpoint.tracefile.reader import read_trace

PROGRAMS = {
    "csvhdr.py": '''
        import csv
        import sys


        def load(path):
            rows = []
            with open(path, newline="") as fh:
                rd = csv.reader(fh)
                header = next(rd)
                for row in rd:
                    rows.append(row)
            return rows


        def rate(region):
            if region == "EU":
                return 0.2
            return 0.0


        def main(argv):
            rows = load(argv[1])
            out = [rate(r[1]) for r in rows]
            print(out)


        main(sys.argv)
    ''',
    "afterloop.py": '''
        import sys


        def total(xs, start):
            t = 0
            for i in range(start, len(xs)):
                t += xs[i]
            return t


        def check(xs, start):
            assert total(xs, start) == 6, "bad total"


        check([1, 2, 3], int(sys.argv[1]))
    ''',
    "prefix.py": '''
        import sys


        def work():
            s = 0
            for i in range(5):
                s += i
            return s + len(sys.argv[1])


        def main():
            v = work()
            print(v)


        main()
    ''',
    "onesided.py": '''
        import sys


        def collect(flag):
            found = []
            if flag:
                found.append("x")
            return found


        def main():
            hits = collect(sys.argv[1] == "on")
            if hits:
                print("hits", hits)


        main()
    ''',
}

OK_CSV = "name,region\na,EU\nb,US\nc,EU\nd,EU\n"
BAD_CSV = "name,region\na,EU\nb,US\nc,EU \nd,EU\n"

JOBS = {
    "csvhdr": ("csvhdr.py", ["ok.csv"], ["bad.csv"]),
    "afterloop": ("afterloop.py", ["0"], ["1"]),
    "prefix": ("prefix.py", ["x"], ["yy"]),
    "onesided": ("onesided.py", ["off"], ["on"]),
}


class Scenarios(unittest.TestCase):
    reports: dict = {}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmp = Path(tempfile.mkdtemp(prefix="fp-ref-"))
        cls.addClassCleanup(shutil.rmtree, tmp, True)
        root = tmp / "proj"
        root.mkdir()
        for name, src in PROGRAMS.items():
            (root / name).write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
        (root / "ok.csv").write_text(OK_CSV, encoding="utf-8", newline="")
        (root / "bad.csv").write_text(BAD_CSV, encoding="utf-8", newline="")

        def rec(key):
            script, aa, ab = JOBS[key]
            out = []
            for side, args in (("a", aa), ("b", ab)):
                res = record_run([sys.executable, script, *args], Options(timeout=120), tmp / "rec" / key / side,
                                 cwd=root, root=str(root), env_extra={"PYTHONHASHSEED": "0"})
                proc = select_process(res)
                trace = read_trace(proc.path)
                out.append((trace, run_info_from(res, proc, trace, side.upper())))
            (ta, ra), (tb, rb) = out
            return key, analyze(ta, tb, mode="run", options=Options(), run_a=ra, run_b=rb)

        with ThreadPoolExecutor(max_workers=4) as ex:
            cls.reports = dict(ex.map(rec, JOBS))

    def rep(self, key):
        rep = self.reports[key]
        self.assertFalse([w for w in rep.summary.warnings if w.startswith("causal walk")])
        return rep


class TestWalk(Scenarios):
    def test_return_followed_through_comprehension_to_input_line(self):
        rep = self.rep("csvhdr")
        self.assertIs(rep.fork.kind, K.CONTROL)
        chain = rep.chains["fork"]
        o = chain.origin
        self.assertIsNotNone(o, [s.to_json() for s in chain.steps])
        self.assertIs(o.origin, Origin.INPUT)
        # header read by next(rd) on another line + 3rd row -> line 4 of the file
        self.assertEqual(o.detail["source_line"], 4)
        self.assertEqual(o.label, "read from ok.csv (A) vs bad.csv (B), line 4")
        edges = [s.edge for s in chain.steps]
        self.assertIn(Edge.RETURN, edges)  # rows = load(argv[1]): into load(), not to argv
        notes = [s.note for s in chain.steps]
        self.assertEqual(notes.count("rows.append(row)"), 1)  # carried appends collapsed
        self.assertNotIn("argv", [s.var for s in chain.steps])

    def test_one_sided_newest_write_link(self):
        rep = self.rep("onesided")
        ctl = next(d for d in rep.divergences if d.kind is K.CONTROL and d.a.line == 13)  # `if hits:`
        chain = rep.chains[f"group:{ctl.id}"]
        found = [s for s in chain.steps if s.var == "found"]
        self.assertTrue(found, [s.to_json() for s in chain.steps])
        link = found[0]
        self.assertEqual(link.side, "b")
        self.assertEqual(link.note, 'found.append("x")')
        self.assertEqual((link.seq["a"], enc_display(link.a), enc_display(link.b)), (None, "[]", "['x']"))
        self.assertIs(chain.origin.origin, Origin.ENV)


class TestClassifyTiming(Scenarios):
    def test_fork_is_the_extra_iteration_not_the_later_assert(self):
        rep = self.rep("afterloop")
        kinds = {d.kind for d in rep.divergences}
        self.assertIn(K.EXCEPTION, kinds)
        self.assertIs(rep.fork.kind, K.EXTRA_ITERATION)
        self.assertEqual(rep.fork.side, "a")
        self.assertEqual(rep.fork.detail["header_value"], "i=0")

    def test_identical_prefix_counts_callee_steps_before_the_value(self):
        rep = self.rep("prefix")
        first = min(d.a.seq for d in rep.divergences if d.a is not None and d.a.seq is not None)
        # the earliest divergence by tkey is `v = work()` (seq before the callee ran) ...
        self.assertTrue(any(d.kind is K.VALUE and d.a.line == 12 and d.a.seq == first for d in rep.divergences))
        # ... but work()'s loop (s = 0, 6 header steps, 5 bodies) agreed before the value was observed
        self.assertGreaterEqual(rep.summary.identical_prefix, 12)


class TestDisplay(unittest.TestCase):
    def test_visible_ws_in_containers(self):
        self.assertEqual(visible_ws("{'region': 'EU ', 'name': 'a b'}"), "{'region': 'EU␠', 'name': 'a b'}")
        self.assertEqual(visible_ws("['a', ' b', \"it's \"]"), "['a', '␠b', \"it's␠\"]")
        self.assertEqual(visible_ws("Customer(name='Acme Corp', city='Oslo')"),
                         "Customer(name='Acme Corp', city='Oslo')")
        self.assertEqual(visible_ws("'EU '"), "'EU␠'")
        self.assertEqual(visible_ws("['abc', 'de…"), "['abc', 'de…")  # truncated display

    def test_term_values_show_the_first_difference(self):
        from forkpoint.report.termbox import Pen, _vals, cells

        pen = Pen(80, ascii=False, color=False)
        a = ["{'order': 'NW-1043', 'region': 'EU', 'weight_kg': '5.1', 'net_value': '310.25'}", "0" * 12, "dict"]
        b = ["{'order': 'NW-1043', 'region': 'EU ', 'weight_kg': '5.1', 'net_value': '310.25'}", "1" * 12, "dict"]
        va, vb = _vals(a, b, pen, 24)
        self.assertTrue(va.startswith("…") and vb.startswith("…"), (va, vb))
        self.assertIn("'EU'", va)
        self.assertIn("'EU␠'", vb)
        self.assertLessEqual(max(cells(va), cells(vb)), 24)
        # short or unrelated values are unchanged
        self.assertEqual(_vals("'EU'", "'EU '", pen, 24), ("'EU'", "'EU␠'"))
        va, vb = _vals(["x" * 60, "0" * 12, "str"], ["y" * 60, "1" * 12, "str"], pen, 20)
        self.assertTrue(va.startswith("x") and vb.startswith("y"))


if __name__ == "__main__":
    unittest.main()
