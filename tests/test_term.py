"""report/term.py, report/narrate.py (verdict, narrate) and the stage 4
report/build.py helpers (build_output_diff, build_segments, collect_files).

Golden renderings (width 80, ascii and color) live in tests/golden/term_*.txt;
regenerate them with FORKPOINT_UPDATE_GOLDEN=1 after an intended change and
review the diff.
"""

from __future__ import annotations

import io
import os
import re
import unittest
from pathlib import Path

from forkpoint.config import Options
from forkpoint.datatypes import (
    CausalChain, ChainOrigin, ChainStep, Divergence, DivergenceKind as K, Edge, Loc, Origin, Region, Rejoin,
    VarDiff,
)
from forkpoint.report import narrate, term
from forkpoint.report.model import DiffReport, RunInfo, Segment, StreamDiff, Summary
from forkpoint.winterm import TermCaps

GOLDEN = Path(__file__).resolve().parent / "golden"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return ANSI.sub("", text)


# ---------------------------------------------------------------- hand-made reports
def _loc(seq, line, ei="main>pick_canonical@12#1[38:3]", qual="pick_canonical", file="dedupe.py"):
    return Loc(seq, 7, file, line, ei, qual)


def flaky_report() -> DiffReport:
    """The SPEC 1.1 demo: CONTROL fork with chain, output diff, 2 regions,
    an explanation, flaky mode."""
    ctrl = Divergence(0, K.CONTROL, _loc(18300, 42), _loc(18301, 44), "both",
                      [VarDiff("best", "'ACME Corp'", "'Acme Corp.'")], 0, "dedupe.py:41", False,
                      {"branch_line": 41, "branch_seq": {"a": 18299, "b": 18300}, "a_lines": [42], "b_lines": [44],
                       "na": 1, "nb": 1, "test": "name.lower() == best.lower()",
                       "taken": {"a": "then", "b": "else"}, "cond": {"a": True, "b": False}, "at_start": False})
    val = Divergence(1, K.VALUE, _loc(18310, 46), _loc(18311, 46), "both",
                     [VarDiff("canonical", "'ACME Corp'", "'Acme Corp.'", downstream=True)], 0, "dedupe.py:46",
                     True, {"where": "delta"})
    late = Divergence(2, K.VALUE, _loc(30000, 90, "main>render@40", "render", "report.py"),
                      _loc(30010, 90, "main>render@40", "render", "report.py"), "both",
                      [VarDiff("stamp", "'14:12:03'", "'14:12:09'")], 1, "report.py:90", False, {"where": "delta"})
    out = Divergence(3, K.OUTPUT, _loc(30111, 95, "main>render@40", "render", "report.py"),
                     _loc(30118, 95, "main>render@40", "render", "report.py"), "both", [], None, "stdout:9", False,
                     {"stream": "stdout", "line": 9, "col": 14, "a_text": "9. vendor:   ACME Corp",
                      "b_text": "9. vendor:   Acme Corp. "})
    ext = Divergence(4, K.EXIT, _loc(41232, 99, "main", "main", "report.py"),
                     _loc(41239, 99, "main", "main", "report.py"), "both", [], None, "exit", False,
                     {"a": 0, "b": 1, "a_truncated": False, "b_truncated": False,
                      "a_complete": True, "b_complete": True})
    rep = DiffReport(mode="flaky", runs={
        "A": RunInfo(cmd=["python", "run_report.py"], exit=0, steps=41233, seed="1187", label="#4 PASS"),
        "B": RunInfo(cmd=["python", "run_report.py"], exit=1, steps=41240, seed="3117", label="#13 FAIL"),
    })
    rep.divergences = [ctrl, val, late, out, ext]
    rep.regions = [
        Region(0, [18300, 18312], [18301, 18313], 0, 41, "dedupe.py", Rejoin(18313, 18314, 77, "report.py"), [0, 1]),
        Region(1, [30000, 41232], [30010, 41239], 2, 90, "report.py", None, [2]),
    ]
    rep.chains = {"fork": CausalChain("fork", [
        ChainStep("both", {"a": 18299, "b": 18300}, "dedupe.py", 41, "best", "'ACME Corp'", "'Acme Corp.'",
                  Edge.CONTROL, "if name.lower() == best.lower():"),
        ChainStep("both", {"a": 18200, "b": 18201}, "dedupe.py", 36, None, None, None, Edge.DATA,
                  "best = next(iter(candidates))"),
    ], ChainOrigin(Origin.SET_ORDER, "set iteration order (string hash randomization)", "dedupe.py", 36))}
    rep.summary = Summary(
        identical_prefix=18204, fork=ctrl.ref(),
        output_fork={"stream": "stdout", "line": 9, "col": 14, "offset_a": 120, "offset_b": 120,
                     "a_seq": 30111, "b_seq": 30118, "a_text": "9. vendor:   ACME Corp",
                     "b_text": "9. vendor:   Acme Corp. "},
        counts={"VALUE": 2, "CONTROL": 1, "OUTPUT": 1, "EXIT": 1}, match_ratio=0.9931, matched_steps=40950,
        regions=2)
    rep.timeline.segments = [
        Segment("same", n=18204, a=[0, 18299], b=[0, 18300], label="main"),
        Segment("fork", na=7, nb=7, region=0, label="CONTROL dedupe.py:41"),
        Segment("same", n=11690, a=[18314, 29999], b=[18315, 30009], label="main>render"),
        Segment("fork", na=3, nb=9, region=1, label="VALUE report.py:90"),
        Segment("end", na=11000, nb=11000, region=1, label="no rejoin"),
    ]
    rep.output.stdout = StreamDiff(A="…\n9. vendor:   ACME Corp\n", B="…\n9. vendor:   Acme Corp. \n")
    rep.explain = {"model": "claude-opus-5-5", "confidence": "high",
                   "summary": "pick_canonical keeps the first candidate it sees, and the candidates come from a "
                              "set, so which spelling wins depends on PYTHONHASHSEED.",
                   "hypothesis": "Iteration order of `candidates` differs between seeds.",
                   "fix": "Iterate over sorted(candidates) or prefer the longest name explicitly.", "steps": []}
    rep.summary.verdict = narrate.verdict(rep)
    return rep


def exception_report() -> DiffReport:
    exc = Divergence(0, K.EXCEPTION, Loc(30, 3, "calc.py", 15, "main>run@20>compute@8", "compute"),
                     Loc(30, 3, "calc.py", 15, "main>run@20>compute@8", "compute"), "both", [], 0, "calc.py:15",
                     False, {"a": None, "b": {"type": "ZeroDivisionError", "msg": "division by zero"},
                             "escaped": True, "frames": 3, "skipped": {"a": 2, "b": 0}})
    ext = Divergence(1, K.EXIT, Loc(40, 1, "calc.py", 22, "main", "<module>"),
                     Loc(33, 1, "calc.py", 15, "main", "<module>"), "both", [], 0, "exit", False,
                     {"a": 0, "b": 1})
    rep = DiffReport(mode="run", runs={
        "A": RunInfo(cmd=["C:\\Python314\\python.exe", "calc.py", "2"], exit=0, steps=41, label="A"),
        "B": RunInfo(cmd=["C:\\Python314\\python.exe", "calc.py", "0"], exit=1, steps=33, label="B"),
    })
    rep.divergences = [exc, ext]
    rep.regions = [Region(0, [30, 41], [30, 33], 0, 15, "calc.py", None, [0, 1])]
    rep.summary = Summary(identical_prefix=29, fork=exc.ref(), counts={"EXCEPTION": 1, "EXIT": 1},
                          match_ratio=0.73, matched_steps=30, regions=1)
    rep.timeline.segments = [Segment("same", n=29, label="main"), Segment("fork", na=12, nb=4, region=0)]
    rep.summary.verdict = narrate.verdict(rep)
    return rep


def identical_report() -> DiffReport:
    rep = DiffReport(mode="run", runs={
        "A": RunInfo(cmd=["python", "noise.py"], exit=0, steps=1234, label="A"),
        "B": RunInfo(cmd=["python", "noise.py"], exit=0, steps=1234, label="B"),
    })
    rep.timeline.segments = [Segment("same", n=1234)]
    rep.summary.verdict = narrate.verdict(rep)
    return rep


REPORTS = {"flaky": flaky_report, "exception": exception_report, "identical": identical_report}


# ---------------------------------------------------------------- golden tests
class TestGolden(unittest.TestCase):
    def check(self, name: str, text: str):
        path = GOLDEN / f"term_{name}.txt"
        if os.environ.get("FORKPOINT_UPDATE_GOLDEN"):
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        expected = path.read_text(encoding="utf-8")
        self.assertEqual(text, expected, f"golden {path.name} differs (FORKPOINT_UPDATE_GOLDEN=1 to update)")

    def test_goldens(self):
        for name, make in REPORTS.items():
            for variant in ("ascii", "color"):
                with self.subTest(name=name, variant=variant):
                    text = term.render(make(), width=80, ascii=variant == "ascii", color=variant == "color",
                                       report_path=".forkpoint/2026-12-17_1412_flaky/report.html", opened=True)
                    self.check(f"{name}_{variant}", text)


# ---------------------------------------------------------------- layout properties
class TestRender(unittest.TestCase):
    def test_exact_width_every_variant(self):
        for name, make in REPORTS.items():
            rep = make()
            for width in (40, 57, 80, 132):
                for ascii in (False, True):
                    for color in (False, True):
                        text = term.render(rep, width=width, ascii=ascii, color=color, report_path="x/report.html")
                        self.assertTrue(text.endswith("\n"))
                        lines = plain(text)[:-1].split("\n")
                        bad = [ln for ln in lines if len(ln) != width]
                        self.assertEqual(bad, [], (name, width, ascii, color))
                        if ascii:
                            self.assertTrue(plain(text).isascii())
                        if not color:
                            self.assertNotIn("\x1b", text)

    def test_spec_layout_items(self):
        text = term.render(flaky_report(), width=80)
        self.assertTrue(text.startswith("╭─ forkpoint · flaky "))
        self.assertIn("Run A  #4   PASS  exit 0   seed 1187   41,233 steps", text)
        self.assertIn("Run B  #13  FAIL  exit 1   seed 3117   41,240 steps", text)
        self.assertIn("Runs agree for 18,204 steps, then FORK", text)
        self.assertIn("dedupe.py:41  in pick_canonical()  · loop @38, iteration 3", text)
        self.assertIn("CONTROL  A → line 42 (then)    B → line 44 (else)", text)
        self.assertIn("because  `name.lower() == best.lower()` was  True (A)  vs  False (B)", text)
        self.assertIn("Causal chain (newest → oldest)", text)
        self.assertIn("⟶ ORIGIN: set iteration order (string hash randomization)", text)
        self.assertIn("Rejoins at report.py:77 after 7 divergent steps. 1 more divergence region.", text)
        self.assertIn("Output differs at stdout line 9, col 14", text)
        self.assertIn("Acme Corp.␠", text)  # trailing space made visible in the differing part
        self.assertIn("Claude (claude-opus-5-5, confidence high)", text)
        self.assertIn("Reproduce fail:  PYTHONHASHSEED=3117 python run_report.py", text)
        self.assertIn("Report: .forkpoint/x/report.html", term.render(flaky_report(), report_path=".forkpoint/x/report.html"))
        self.assertIn("(opened in browser)", term.render(flaky_report(), report_path="r.html", opened=True))
        self.assertNotIn("Report:", term.render(flaky_report()))

    def test_ascii_replacements(self):
        text = term.render(flaky_report(), width=80, ascii=True)
        for s in ("A -> line 42", "(newest -> oldest)", "=> ORIGIN:", "Acme Corp._", "+- forkpoint - flaky"):
            self.assertIn(s, text)

    def test_colors(self):
        text = term.render(flaky_report(), width=80, color=True)
        self.assertIn("\x1b[38;5;214m", text)  # A amber
        self.assertIn("\x1b[38;5;51m", text)   # B cyan
        self.assertIn("\x1b[1;31mFORK", text)  # fork red
        self.assertIn("\x1b[2m", text)         # dim
        self.assertNotIn("^", plain(text).split("Output differs")[1].split("A,B")[0])  # highlight, no caret

    def test_cond_line_needs_both_conds(self):
        rep = flaky_report()
        rep.divergences[0].detail["cond"] = {"a": None, "b": False}
        self.assertNotIn("because", term.render(rep))
        rep.divergences[0].detail["cond"] = {"a": True, "b": False}
        rep.divergences[0].detail["test"] = ""
        self.assertNotIn("because", term.render(rep))

    def test_no_explain_no_reproduce_in_run_mode(self):
        rep = flaky_report()
        rep.explain = None
        rep.mode = "run"
        text = term.render(rep)
        self.assertNotIn("Claude", text)
        self.assertNotIn("Reproduce", text)

    def test_long_values_are_elided(self):
        rep = flaky_report()
        rep.divergences[0].vars[0] = VarDiff("best", "'" + "x" * 300 + "'", "'" + "y" * 300 + "'")
        rep.chains = {}
        text = plain(term.render(rep, width=80))
        line = next(ln for ln in text.split("\n") if "xxx" in ln)
        self.assertIn("…", line)
        self.assertIn("vs", line)


class TestSubway(unittest.TestCase):
    def test_two_lines_exact_width(self):
        for make in REPORTS.values():
            l1, l2 = term.subway(make(), 70)
            self.assertEqual((len(l1), len(l2)), (70, 70))

    def test_shapes(self):
        l1, l2 = term.subway(flaky_report(), 76)
        self.assertTrue(l1.startswith("A,B ═"))
        self.assertEqual(l1.count("╦"), 2)
        self.assertEqual(l1.count("╗"), 1)  # region 0 rejoins, region 1 runs to the exits
        self.assertEqual(l2.count("╝"), 1)
        self.assertIn("━ A ━", l1)
        self.assertIn("─ B ─", l2)
        self.assertTrue(l1.rstrip().endswith("exit 0"))
        self.assertTrue(l2.rstrip().endswith("exit 1"))

    def test_identical_is_a_single_trunk(self):
        l1, l2 = term.subway(identical_report(), 60)
        self.assertEqual(l1.rstrip(), "A,B " + "═" * (60 - 4 - len(" exit 0")) + " exit 0")
        self.assertEqual(l2.strip(), "")

    def test_ascii(self):
        l1, l2 = term.subway(flaky_report(), 76, ascii=True)
        self.assertTrue(l1.startswith("A,B ="))
        self.assertIn("+", l1)
        self.assertIn("\\", l2)
        self.assertIn("/", l2)
        self.assertTrue((l1 + l2).isascii())

    def test_many_regions_are_elided(self):
        rep = flaky_report()
        segs = []
        for i in range(30):
            segs.append(Segment("same", n=100))
            segs.append(Segment("fork", na=5, nb=6, region=0))
        segs.append(Segment("same", n=100))
        rep.timeline.segments = segs
        rep.runs["B"].exit = 0
        l1, l2 = term.subway(rep, 76)
        self.assertEqual((len(l1), len(l2)), (76, 76))
        self.assertIn("┄", l1)
        self.assertTrue(l1.rstrip().endswith("exit 0"))

    def test_exit_only_difference_splits_at_the_end(self):
        rep = identical_report()
        rep.runs["B"].exit = 2
        l1, l2 = term.subway(rep, 60)
        self.assertIn("╦", l1)
        self.assertTrue(l2.rstrip().endswith("exit 2"))


class _FakeStream(io.StringIO):
    """A stream that cannot encode non-ASCII text (legacy code page)."""

    def write(self, s):
        s.encode("ascii")
        return super().write(s)


class TestPrintReport(unittest.TestCase):
    def test_options_and_caps(self):
        caps = TermCaps(color=True, unicode=True, vt=True, width=200)
        buf = io.StringIO()
        term.print_report(identical_report(), Options(), caps=caps, file=buf)
        lines = plain(buf.getvalue()).rstrip("\n").split("\n")
        self.assertEqual(len(lines[0]), 100)  # terminal width clamped to 100
        self.assertIn("\x1b[", buf.getvalue())

        buf = io.StringIO()
        o = Options()
        o.width = 64
        o.no_color = True
        term.print_report(identical_report(), o, caps=caps, file=buf, report_path="r.html", opened=True)
        self.assertNotIn("\x1b", buf.getvalue())
        self.assertEqual(len(buf.getvalue().split("\n")[0]), 64)
        self.assertIn("(opened in browser)", buf.getvalue())

    def test_ascii_when_terminal_lacks_unicode(self):
        caps = TermCaps(color=False, unicode=False, vt=False, width=80)
        buf = io.StringIO()
        term.print_report(flaky_report(), Options(), caps=caps, file=buf)
        self.assertTrue(buf.getvalue().isascii())

    def test_encode_error_falls_back_to_ascii(self):
        caps = TermCaps(color=False, unicode=True, vt=True, width=80)
        buf = _FakeStream()
        term.print_report(flaky_report(), Options(), caps=caps, file=buf)
        self.assertIn("+- forkpoint", buf.getvalue())


# ---------------------------------------------------------------- narration
class TestNarrate(unittest.TestCase):
    def test_verdicts(self):
        self.assertEqual(narrate.verdict(identical_report()),
                         "No divergence: both runs executed the same 1,234 steps with equal values.")
        self.assertEqual(narrate.verdict(flaky_report()),
                         "Runs agree for 18,204 steps, then branch differently at dedupe.py:41 in "
                         "pick_canonical(): A goes to line 42 (then), B to line 44 (else).")
        self.assertEqual(narrate.verdict(exception_report()),
                         "Runs agree for 29 steps, then B raises ZeroDivisionError: division by zero at "
                         "calc.py:15 in compute(), unwinding 3 frames.")

    def test_value_and_exit_verdicts(self):
        rep = identical_report()
        v = Divergence(0, K.VALUE, Loc(5, 1, "inv.py", 27, "main", "main"), Loc(5, 1, "inv.py", 27, "main", "main"),
                       "both", [VarDiff("region", "'EU'", "'EU '")], 0, "inv.py:27", False, {"where": "delta"})
        rep.divergences = [v]
        rep.summary.fork = v.ref()
        rep.summary.identical_prefix = 4
        self.assertEqual(narrate.verdict(rep),
                         "Runs agree for 4 steps, then `region` differs at inv.py:27 in main(): 'EU' (A) vs "
                         "'EU␠' (B).")
        e = Divergence(0, K.EXIT, None, None, "both", [], None, "exit", False, {"a": 0, "b": 1})
        rep.divergences = [e]
        rep.summary.fork = e.ref()
        self.assertEqual(narrate.verdict(rep), "Runs agree for 4 steps but exit differently: exit 0 (A) vs exit 1 (B).")

    def test_narrative(self):
        self.assertEqual(narrate.narrate(identical_report()), [])
        sents = narrate.narrate(flaky_report())
        self.assertIn("Rejoins at report.py:77 after 7 divergent steps. 1 more divergence region.", sents)
        self.assertIn("Output differs at stdout line 9 col 14: '9. vendor:   ACME Corp' (A) vs "
                      "'9. vendor:   Acme Corp.␠' (B).", sents)
        self.assertIn("Exit status differs: exit 0 (A) vs exit 1 (B).", sents)
        self.assertEqual(sents[-1], "5 divergences in total (2 VALUE, 1 CONTROL, 1 OUTPUT, 1 EXIT), "
                                    "1 of them downstream of an earlier difference.")
        ex = narrate.narrate(exception_report())
        self.assertIn("The runs never rejoin after the fork.", ex)
        self.assertIn("Output (stdout and stderr) is identical in both runs.", ex)

    def test_one_sided_rejoin_wording(self):
        rep = flaky_report()
        rep.timeline.segments[1] = Segment("fork", na=0, nb=3, region=0)
        self.assertIn("Rejoins at report.py:77 after 3 divergent steps in B only. 1 more divergence region.",
                      narrate.narrate(rep))


# ---------------------------------------------------------------- build helpers on hand-built traces
class TestBuildHelpers(unittest.TestCase):
    def setUp(self):
        from forkpoint.align.aligner import align
        from forkpoint.align.classify import classify
        from forkpoint.align.normalize import Comparator
        from tests.test_classify import build_branch

        self.ta, self.tb = build_branch(5), build_branch(15)
        self.cmp = Comparator()
        self.res = classify(align(self.ta, self.tb), self.ta, self.tb, comparator=self.cmp)

    def test_output_diff(self):
        from forkpoint.report.build import build_output_diff

        od = build_output_diff(self.ta, self.tb, self.res, self.cmp)
        self.assertEqual((od.stdout.A, od.stdout.B), ("small\n", "big\n"))
        self.assertEqual(od.stdout.first_diff["line"], 1)
        self.assertEqual(len(od.stdout.spans["A"]), 1)
        start, end, seq = od.stdout.spans["A"][0]
        self.assertEqual((start, end), (0, 6))
        self.assertIsNone(od.stderr.first_diff)
        self.assertEqual(od.stdout.truncated, {"A": False, "B": False})

    def test_segments_cover_every_step(self):
        from forkpoint.report.build import build_segments

        segs = build_segments(self.ta, self.tb, self.res)
        self.assertEqual([s.t for s in segs], ["same", "fork", "same"])
        self.assertEqual(segs[1].region, 0)
        self.assertEqual((segs[1].na, segs[1].nb), (1, 1))
        n_a = sum(s.n for s in segs if s.t == "same") + sum(s.na for s in segs if s.t != "same")
        self.assertEqual(n_a, self.ta.n_steps)
        self.assertTrue(segs[0].label)

    def test_collect_files(self):
        from forkpoint.report.build import collect_files

        rep = DiffReport()
        rep.divergences = list(self.res.divergences)
        rep.regions = list(self.res.regions)
        files = collect_files(self.ta, self.tb, rep)
        self.assertEqual(list(files), ["m.py"])
        self.assertTrue(files["m.py"]["A"].startswith("def classify"))
        self.assertIsNone(files["m.py"]["B"])  # same text in both runs
        self.assertEqual(collect_files(self.ta, self.tb, rep, budget=10), {})


if __name__ == "__main__":
    unittest.main()
