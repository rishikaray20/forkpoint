"""report/model.py + datatypes.py: JSON round trips, determinism, helpers."""

from __future__ import annotations

import json
import unittest

from forkpoint.datatypes import (
    AlignCtx, AlignmentIndex, CausalChain, ChainOrigin, ChainStep, Divergence, DivergenceKind, Edge, Loc,
    Origin, OutputFork, Region, Rejoin, StepPair, VarDiff,
)
from forkpoint.report.html import embed_json
from forkpoint.report.model import (
    DiffReport, OutputDiff, RunInfo, Segment, Station, StreamDiff, Summary, Timeline, Window,
)
from forkpoint.report.narrate import char_diff, visible_ws
from forkpoint.tracefile.model import Step


def sample_report() -> DiffReport:
    a = Loc(seq=18205, fid=7, file="dedupe.py", line=42, ei="main>pick_canonical@61#2[38:3]", qual="pick_canonical")
    b = Loc(seq=18205, fid=7, file="dedupe.py", line=44, ei="main>pick_canonical@61#2[38:3]", qual="pick_canonical")
    d0 = Divergence(id=0, kind=DivergenceKind.CONTROL, a=a, b=b, side="both",
                    vars=[VarDiff("best", "'ACME Corp'", "'Acme Corp.'")], region=0, group="dedupe.py:41",
                    detail={"branch_line": 41, "branch_seq": {"a": 18204, "b": 18204}})
    d1 = Divergence(id=1, kind=DivergenceKind.VALUE, a=a, b=b, vars=[VarDiff("e", ["<E>", "aaaaaaaaaaaa", "E"],
                    ["<E>", "bbbbbbbbbbbb", "E"], path="e.expires", downstream=True)], region=0,
                    group="dedupe.py:42", downstream=True)
    reg = Region(id=0, a=[18205, 18212], b=[18205, 18213], fork=0, fork_line=41, file="dedupe.py",
                 rejoin=Rejoin(a=18213, b=18214, line=77, file="report.py"), divergences=[0, 1])
    origin = ChainOrigin(Origin.SET_ORDER, "set iteration order (string hash randomization)", "dedupe.py", 36,
                         seq={"a": 18000, "b": 18000})
    chain = CausalChain(key="fork", steps=[
        ChainStep(side="both", seq={"a": 18204, "b": 18204}, file="dedupe.py", line=41, var="best",
                  a="'ACME Corp'", b="'Acme Corp.'", edge=Edge.CONTROL, note="if name.lower() == best.lower():"),
    ], origin=origin)
    out_chain = CausalChain(key="out:b:30118", steps=[], origin=None, truncated=True)
    of = OutputFork(stream="stdout", line=9, col=14, offset_a=200, offset_b=201, a_seq=30111, b_seq=30118,
                    a_text="x ACME Corp", b_text="x Acme Corp.")
    r = DiffReport(mode="flaky", created="2026-12-17T14:12:00+00:00")
    r.runs = {"A": RunInfo(cmd=["python", "run_report.py"], exit=0, steps=41233, seed="1187", label="#4 PASS"),
              "B": RunInfo(cmd=["python", "run_report.py"], exit=1, steps=41240, seed="3117", label="#13 FAIL",
                           git={"rev": "HEAD", "sha": "abc", "worktree": "C:/t/b"})}
    r.divergences = [d0, d1]
    r.regions = [reg]
    r.chains = {"fork": chain, "out:b:30118": out_chain}
    r.summary = Summary(identical_prefix=18204, fork=d0.ref(), root=origin.to_json(), output_fork=of.to_json(),
                        verdict="Runs agree for 18,204 steps, then FORK", counts={"CONTROL": 1, "VALUE": 1},
                        match_ratio=0.99, matched_steps=41000, regions=1)
    r.timeline = Timeline(
        segments=[Segment(t="same", n=18204, a=[0, 18204], b=[0, 18204], label="main>load"),
                  Segment(t="fork", region=0, na=7, nb=8, a=[18205, 18212], b=[18205, 18213])],
        stations=[Station(t="fork", a=18205, b=18205, label="pick_canonical", div=0)],
        windows=[Window(frm={"a": 17950, "b": 17950}, to={"a": 18460, "b": 18461},
                        steps={"a": [[18205, 7, 42, {"best": "'x'"}], [18206, 7, 43, {}, [["R", "'x'"]]]], "b": []},
                        stacks={"a": {"7": {"parent": 1, "cid": 3, "line": 61, "ei": "main>p@61#2", "first": 1,
                                            "last": 9}}, "b": {}},
                        init={"a": {"7": {"best": "None"}}, "b": {}}, pairs=[[18205, 18205], [18206, None]])],
        total={"a": 41233, "b": 41240}, density=[[0, 0], [200, 2]])
    r.output = OutputDiff(stdout=StreamDiff(A="ACME Corp\n", B="Acme Corp.\n", first_diff=of.to_json(),
                                            spans={"A": [[0, 10, 30111]], "B": [[0, 11, 30118]]}))
    r.files = {"dedupe.py": {"A": "x = 1\n</script>\n", "B": None}}
    r.codes = {"A": {"3": {"file": "dedupe.py", "qual": "pick_canonical", "first": 28, "last": 52}}, "B": {}}
    return r


class TestReportJson(unittest.TestCase):
    def test_round_trip(self):
        r = sample_report()
        j = r.to_json()
        r2 = DiffReport.from_json(json.loads(json.dumps(j)))
        self.assertEqual(r2.to_json(), j)
        self.assertEqual(r2.fork.kind, DivergenceKind.CONTROL)
        self.assertEqual(r2.chains["fork"].origin.origin, Origin.SET_ORDER)
        self.assertTrue(r2.chains["out:b:30118"].truncated)
        self.assertEqual(r2.summary.root_origin.line, 36)
        self.assertEqual(r2.summary.output_fork_obj.col, 14)
        self.assertEqual(r2.exit_code, 1)

    def test_top_level_keys_match_spec(self):
        j = sample_report().to_json()
        for k in ("fp", "mode", "created", "runs", "files", "codes", "summary", "divergences", "regions", "chains",
                  "timeline", "output", "explain"):
            self.assertIn(k, j)
        self.assertEqual(j["chains"]["fork"][-1]["origin"], "SET_ORDER")
        self.assertEqual(j["divergences"][0]["a"]["ei"], "main>pick_canonical@61#2[38:3]")
        self.assertEqual(j["timeline"]["windows"][0]["from"], {"a": 17950, "b": 17950})
        self.assertEqual(j["output"]["stdout"]["first_diff"]["line"], 9)

    def test_deterministic_text(self):
        a, b = sample_report(), sample_report()
        self.assertEqual(a.to_json_str(), b.to_json_str())
        self.assertEqual(DiffReport.from_json_str(a.to_json_str()).to_json_str(), a.to_json_str())

    def test_save_load(self):
        import tempfile
        from pathlib import Path

        d = Path(tempfile.mkdtemp(prefix="fp-t-"))
        try:
            p = sample_report().save(d / "r.fpdiff.json")
            self.assertEqual(DiffReport.load(p).to_json(), sample_report().to_json())
        finally:
            import shutil

            shutil.rmtree(d, ignore_errors=True)

    def test_embed_json_escapes_script_end(self):
        s = embed_json(sample_report())
        self.assertNotIn("</script>", s)
        self.assertEqual(json.loads(s), sample_report().to_json())

    def test_embed_json_escapes_html_comment_open(self):
        r = sample_report()
        r.files["evil.py"] = {"A": "s = '<!--<script>'  # \u2028", "B": None}
        s = embed_json(r)
        self.assertNotIn("<!--", s)
        self.assertNotIn("\u2028", s)
        self.assertEqual(json.loads(s), r.to_json())

    def test_run_info_original_cmd(self):
        ri = RunInfo(cmd=["C:/Python314/python.exe", "x.py"], original_cmd=["python", "x.py"])
        self.assertEqual(RunInfo.from_json(ri.to_json()).original_cmd, ["python", "x.py"])
        self.assertIsNone(RunInfo().to_json()["original_cmd"])

    def test_from_json_rejects_garbage(self):
        with self.assertRaises(ValueError):
            DiffReport.from_json({"nope": 1})

    def test_empty_report(self):
        r = DiffReport()
        self.assertEqual(r.exit_code, 0)
        self.assertIsNone(r.fork)
        self.assertEqual(DiffReport.from_json(r.to_json()).to_json(), r.to_json())


class TestDatatypes(unittest.TestCase):
    def test_alignment_index(self):
        idx = AlignmentIndex(10, 12)
        ctx = AlignCtx(0, 0)
        idx.add_pair(StepPair(Step(seq=3, fid=1, line=5), Step(seq=4, fid=1, line=5), ctx))
        self.assertEqual(idx.b_of(3), 4)
        self.assertEqual(idx.a_of(4), 3)
        self.assertIsNone(idx.b_of(2))
        self.assertIsNone(idx.a_of(99))
        self.assertEqual(idx.other("a", 3), 4)
        self.assertEqual(idx.matched_steps, 1)

    def test_ctx_loop_suffix(self):
        ctx = AlignCtx(1, 2, loops=((38, 3, 38, 4), (40, 0, 40, 2)))
        self.assertEqual(ctx.loop_suffix("a"), [(38, 3)])
        self.assertEqual(ctx.loop_suffix("b"), [(38, 4), (40, 2)])

    def test_kind_str(self):
        self.assertEqual(json.dumps({"k": DivergenceKind.VALUE.value}), '{"k": "VALUE"}')
        self.assertEqual(str(DivergenceKind.EXIT), "EXIT")


class TestNarrateUtils(unittest.TestCase):
    def test_visible_ws(self):
        self.assertEqual(visible_ws("'EU '"), "'EU\u2420'")
        self.assertEqual(visible_ws("'Acme Corp'"), "'Acme Corp'")
        self.assertEqual(visible_ws("a\tb"), "a\u2409b")
        self.assertEqual(visible_ws("a b", all_spaces=True), "a\u2420b")

    def test_char_diff(self):
        self.assertEqual(char_diff("EU ", "EU"), [("=", "EU"), ("-", " ")])
        self.assertEqual(char_diff("abc", "abc"), [("=", "abc")])
        ops = char_diff("ACME Corp", "Acme Corp.")
        self.assertEqual("".join(t for o, t in ops if o != "+"), "ACME Corp")
        self.assertEqual("".join(t for o, t in ops if o != "-"), "Acme Corp.")


if __name__ == "__main__":
    unittest.main()
