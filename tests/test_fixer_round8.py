"""Fixer round 8 (acceptance review follow-ups, D51 "Output and exception order").

* Output is ordered by when it was written: ``print(price(10))`` writes
  after ``price`` ran, so an OUTPUT divergence (whose Loc is the print
  statement's start) does not come before a fork inside ``price``. The
  headline is "Runs agree for N steps, then <fork>", not "then output
  differs; later ...". classify stores ``detail.written`` (the O events'
  seqs) and ``detail.observed`` (the A time a divergence becomes visible);
  the map places the OUTPUT station and the output tick at the write.
* The terminal map does not open a fork for steps that belong to no
  divergence (git: statements that exist in one revision only).
* "then X; later FORK" names the first difference ("`limit` differs",
  "stdout differs", "B raises KeyError" ...); an exception raised after the
  fork (the git demo's failing assertion, whose statement started before the
  fork) does not precede it, so the git demo headline is just the fork.
* The viewer's CODE origin card shows the A / B line texts once.
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import TempDirMixin
from tests.test_analysis_fixes import pair, render, write
from tests.test_gitmode import cli_run
from tests.test_gitmode_codeonly import make_repo

from forkpoint.datatypes import Divergence, DivergenceKind as K, Loc, VarDiff as Var
from forkpoint.report import narrate, termbox
from forkpoint.report.model import Segment

HAVE_GIT = shutil.which("git") is not None
REPO = Path(__file__).resolve().parents[1]

PRICE = """
    import os


    def price(q):
        if os.environ.get("MODE") == "x":
            return q * 9
        return q * 10


    print(price(10))
"""


class OutputWrittenAfterTheFork(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        write(self.tmp, {"app.py": PRICE})
        self.rep = pair(self.tmp, ["app.py"], ["app.py"], env_a={"MODE": "x"}, env_b={"MODE": "y"})

    def test_headline_is_the_fork(self):
        rep = self.rep
        fork = rep.fork
        self.assertEqual(fork.kind, K.CONTROL)
        self.assertNotIn("output differs", rep.summary.verdict)
        self.assertNotIn("stdout differs", rep.summary.verdict)
        self.assertNotIn("later", rep.summary.verdict)
        self.assertRegex(rep.summary.verdict, r"^Runs agree for \d+ steps?, then branch differently at app\.py:5")
        text = render(rep)
        self.assertRegex(text, r"Runs agree for \d+ steps?, then FORK")
        self.assertNotIn("later FORK", text)

    def test_output_is_observed_when_written(self):
        rep = self.rep
        out = next(d for d in rep.divergences if d.kind is K.OUTPUT)
        fork = rep.fork
        self.assertEqual(out.a.line, 10)  # the Loc stays the print statement
        self.assertLess(out.a.seq, fork.a.seq)  # ... which starts before the fork
        written = out.detail["written"]
        self.assertGreater(written["a"], fork.a.seq)  # but the text is written after it
        self.assertGreater(written["b"], fork.b.seq)
        self.assertEqual(out.detail["observed"], written["a"])
        self.assertEqual(narrate.observed_seq(out), written["a"])
        self.assertIsNone(narrate.first_difference(rep, fork))

    def test_map_places_output_at_the_write(self):
        rep = self.rep
        out = next(d for d in rep.divergences if d.kind is K.OUTPUT)
        sts = rep.timeline.stations
        st = next(s for s in sts if s.div == out.id)
        self.assertEqual((st.a, st.b), (out.detail["written"]["a"], out.detail["written"]["b"]))
        tick = next(s for s in sts if s.t == "out")
        self.assertEqual(tick.a, out.a.seq)  # click target / chain key: the writing step
        self.assertEqual(tick.at, out.detail["written"])
        self.assertEqual(tick.to_json()["at"], out.detail["written"])
        order = [s.t for s in sts]
        self.assertLess(order.index("fork"), order.index("out"))  # written after the fork
        self.assertEqual(order[-1], "exit")


class FirstDifferencePhrases(unittest.TestCase):
    def report(self, divs, fork_id):
        return SimpleNamespace(divergences=divs, fork=divs[fork_id])

    def fork(self, seq=50):
        return Divergence(0, K.CONTROL, Loc(seq, 2, "m.py", 9), Loc(seq, 2, "m.py", 11), "both", [], None,
                          "m.py:8", False, {"branch_seq": {"a": seq - 1, "b": seq - 1}, "taken": {}})

    def test_value_names_the_variable(self):
        v = Divergence(1, K.VALUE, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "both", [Var("limit", "3", "30")],
                       None, "m.py:2", False, {"where": "delta"})
        rep = self.report([self.fork(), v], 0)
        self.assertEqual(narrate.first_difference(rep, rep.fork), "`limit` differs")

    def test_kinds(self):
        cases = [
            (Divergence(1, K.OUTPUT, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "both", [], None, "stdout:1",
                        False, {"stream": "stdout"}), "stdout differs"),
            (Divergence(1, K.EXCEPTION, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "both", [], None, "m.py:2",
                        False, {"a": None, "b": {"type": "KeyError", "msg": "'x'"}}), "B raises KeyError"),
            (Divergence(1, K.EXTRA_CALL, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "b", [], None, "m.py:2",
                        False, {"qual": "load"}), "B calls load(), A does not"),
            (Divergence(1, K.EXTRA_ITERATION, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "a", [], None, "m.py:2",
                        False, {"index": 1}), "A runs an extra loop iteration"),
            (Divergence(1, K.VALUE, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "both", [Var("return", "1", "2")],
                        None, "m.py:2", False, {"where": "return"}), "a function returns a different value"),
        ]
        for d, want in cases:
            with self.subTest(want=want):
                rep = self.report([self.fork(), d], 0)
                self.assertEqual(narrate.first_difference(rep, rep.fork), want)

    def test_observed_after_the_fork_is_not_first(self):
        # an exception whose statement starts before the fork but is raised after it
        x = Divergence(1, K.EXCEPTION, Loc(3, 1, "t.py", 11), Loc(3, 1, "t.py", 11), "both", [], None, "t.py:11",
                       False, {"a": None, "b": {"type": "AssertionError"}, "observed": 80})
        rep = self.report([self.fork(), x], 0)
        self.assertIsNone(narrate.first_difference(rep, rep.fork))
        x.detail["observed"] = 20
        self.assertEqual(narrate.first_difference(rep, rep.fork), "B raises AssertionError")

    def test_code_only_is_not_informative(self):
        d = Divergence(1, K.EXTRA_CALL, Loc(3, 1, "m.py", 2), Loc(3, 1, "m.py", 2), "b", [], None, "m.py:2",
                       False, {"qual": "helper", "code_only": True})
        rep = self.report([self.fork(), d], 0)
        self.assertIsNone(narrate.first_difference(rep, rep.fork))


class TerminalMapNoForkWithoutDivergence(unittest.TestCase):
    def test_regionless_segment_is_trunk(self):
        rep = SimpleNamespace(timeline=SimpleNamespace(segments=[
            Segment("fork", na=0, nb=2, a=None, b=[1, 2], region=None, label="one-sided steps"),
            Segment("same", n=3, a=[1, 4], b=[3, 6]),
            Segment("end", na=1, nb=1, a=[5, 5], b=[7, 7], region=0, label="no rejoin"),
        ]), regions=[], summary=SimpleNamespace(identical_prefix=3), runs={})
        self.assertEqual(termbox._pieces(rep), [["same", 5, None, True], ["fork", 1, 0, False]])


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class GitOutputAfterFork(TempDirMixin, unittest.TestCase):
    """The acceptance repro: B adds an import and a helper above an edited
    condition; the output is printed after the branch."""

    V1 = textwrap.dedent("""\
        def price(q):
            if q >= 10:
                return q * 9
            return q * 10

        print(price(10))
        """)
    V2 = "import os\n\n\ndef helper():\n    return 1\n\n\n" + V1.replace("q >= 10", "q > 10")

    def test_headline_and_map(self):
        repo = make_repo(self.tmp, "app.py", [self.V1, self.V2])
        out = self.tmp / "out"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "80", "--out", str(out),
                                    "--", sys.executable, "app.py", cwd=repo)
        self.assertEqual(code, 1, stdout + err)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertRegex(rep["summary"]["verdict"], r"^Runs agree for 3 steps, then branch differently at app\.py:2")
        self.assertIn("Runs agree for 3 steps, then FORK", stdout)
        self.assertNotIn("output differs", stdout)
        # the subway map: shared trunk first (B's extra import / def are no fork), one split
        line1 = next(ln for ln in stdout.splitlines() if "A,B" in ln)
        self.assertNotRegex(line1, r"A,B\s*[╦+]")  # does not split at step 0
        self.assertEqual(line1.count("╦") + line1.count("+"), 1, line1)


class CodeOriginCardOnce(unittest.TestCase):
    def test_viewer_skips_texts_quoted_by_the_label(self):
        js = (REPO / "forkpoint" / "report" / "viewer" / "viewer.js").read_text(encoding="utf-8")
        body = js[js.index("function originCard(o)"):js.index("function kindCounts()")]
        self.assertIn("inLabel(det.a_text) && inLabel(det.b_text)", body)
        # the label quotes both texts (cause.sources.code_origin)
        from forkpoint.cause.sources import code_origin

        m = code_origin("app.py", 2, "if q >= 10:", 9, "if q > 10:")
        self.assertIn(m.detail["a_text"], m.label)
        self.assertIn(m.detail["b_text"], m.label)


if __name__ == "__main__":
    unittest.main()
