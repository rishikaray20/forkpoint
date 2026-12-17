"""Causal walk (stage 5): chains and origins for every recorded fixture
(INTERFACES section 8), build_chains keys / caps / VALUE fork re-selection,
walk_from / walk_output entry points, chain_sentence, and end-to-end
scenario programs (CSV input, global mutation, closures, attribute hash
order, time, git-mode CODE origins).

Fixture pairs are recorded once (shared with test_fixtures_e2e through
FixtureCase's class cache); scenario programs are written to and recorded in
a temp dir.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from forkpoint.align.aligner import align
from forkpoint.align.classify import classify
from forkpoint.align.normalize import Comparator
from forkpoint.cause.walk import CausalWalker, build_chains
from forkpoint.config import Options
from forkpoint.datatypes import CausalChain, DivergenceKind as K, Edge, Origin
from forkpoint.modes.runner import record_run, select_process
from forkpoint.pipeline import analyze, run_info_from
from forkpoint.report.narrate import chain_sentence
from forkpoint.tracefile.reader import read_trace
from tests.test_fixtures_e2e import FixtureCase


def _links(chain):
    """Compact form of a chain's steps: (edge, side, line, var)."""
    return [(s.edge.value, s.side, s.line, s.var) for s in chain.steps]


class WalkCase(FixtureCase):
    """FixtureCase plus the walker / chains for a fixture key."""

    def walked(self, key, **kw):
        ta, tb, ea, eb = self.traces(key)
        res = classify(align(ta, tb), ta, tb, comparator=Comparator(), exit_a=ea, exit_b=eb)
        walker = CausalWalker(ta, tb, res.index, Comparator(), max_len=kw.pop("max_len", 12))
        chains = build_chains(res, walker, **kw)
        return res, walker, chains

    def chains(self, key, **kw):
        res, _, chains = self.walked(key, **kw)
        self.assertFalse([w for w in res.warnings if w.startswith("causal walk")], res.warnings)
        return chains

    def report(self, key):
        ta, tb, _, _ = self.traces(key)
        return analyze(ta, tb, mode="run", options=Options(), run_a=run_info_from(None, None, ta, "A"),
                       run_b=run_info_from(None, None, tb, "B"))

    def assertOrigin(self, chain, origin, line, label=None, **detail):
        self.assertIsNotNone(chain.origin, f"{chain.key}: no origin; steps {_links(chain)}")
        o = chain.origin
        self.assertIs(o.origin, origin, (chain.key, o))
        self.assertEqual(o.line, line, (chain.key, o))
        if label is not None:
            self.assertEqual(o.label, label)
        for k, v in detail.items():
            self.assertEqual(o.detail.get(k), v, (k, o.detail))
        self.assertFalse(chain.truncated)

    def assertArgv(self, chain, line):
        self.assertOrigin(chain, Origin.ENV, line, "command-line argument sys.argv[1]", name="sys.argv", index=1)


# ===================================================================== fixtures
class TestFixtureChains(WalkCase):
    """One test per INTERFACES section 8 row: the fork chain is short, walks the
    right edges and ends at the expected origin."""

    def test_branch_control_param_argv(self):
        ch = self.chains("branch")
        fork = ch["fork"]
        self.assertEqual(_links(fork), [("control", "both", 20, None), ("param", "both", 29, "x"),
                                        ("data", "both", 28, "x")])
        self.assertArgv(fork, 28)
        self.assertEqual(fork.origin.file, "fx_branch.py")
        self.assertEqual(fork.steps[0].note, "if x > 10:")
        self.assertEqual(fork.steps[-1].note, "x = int(sys.argv[1])")
        self.assertEqual((fork.steps[-1].a, fork.steps[-1].b), ("5", "15"))

    def test_value_input_rate_cfg_line_1(self):
        res, _, ch = self.walked("value")
        fork = ch["fork"]
        self.assertEqual(_links(fork), [("data", "both", 28, "line")])
        self.assertOrigin(fork, Origin.INPUT, 28, "read from rate.cfg line 1", source="rate.cfg", source_line=1)
        self.assertEqual(fork.origin.detail["reader"], "fh")
        self.assertNotIn("a_source", fork.origin.detail)  # same file name in both runs

    def test_value_fork_reselected_to_the_cause(self):
        res, _, ch = self.walked("value")
        f = res.fork_divergence
        self.assertIs(f.kind, K.VALUE)
        self.assertEqual(f.a.line, 28)
        self.assertEqual([v.name for v in f.vars], ["line"])
        self.assertEqual(res.group_heads[0], res.fork)
        self.assertEqual(len(res.group_heads), len(set(res.group_heads)))
        groups = [res.divergences[h].group for h in res.group_heads]
        self.assertEqual(len(groups), len(set(groups)))
        # the 'variant' VALUE from argv is unrelated to the output: not the fork
        self.assertNotIn("variant", [v.name for v in f.vars])

    def test_value_output_chain_goes_through_return_edge(self):
        ch = self.chains("value")
        out = ch["out:a:22"]
        self.assertEqual(_links(out), [
            ("data", "both", 40, None), ("data", "both", 38, "tax"), ("data", "both", 37, "rate"),
            ("return", "both", 30, None), ("data", "both", 29, "rate"), ("data", "both", 28, "line")])
        self.assertOrigin(out, Origin.INPUT, 28, source="rate.cfg", source_line=1)
        self.assertEqual(_links(ch["out:b:22"]), _links(out))

    def test_value_summary_root_is_input(self):
        rep = self.report("value")
        self.assertEqual(rep.summary.root["origin"], "INPUT")
        self.assertEqual(rep.summary.root["detail"]["source_line"], 1)
        fork = rep.divergences[rep.summary.fork["id"]]
        self.assertEqual((fork.kind, fork.a.line), (K.VALUE, 28))

    def test_exception_chain_reaches_argv(self):
        ch = self.chains("exception")
        fork = ch["fork"]
        self.assertEqual(_links(fork), [("data", "both", 15, None), ("param", "both", 21, "denom"),
                                        ("data", "both", 20, "d")])
        self.assertArgv(fork, 20)

    def test_exception_one_sided_output_descends_into_raise(self):
        ch = self.chains("exception")
        out = ch["out:a:12"]  # A prints a result B never reaches
        self.assertEqual(_links(out)[:2], [("data", "a", 22, None), ("control", "both", 15, None)])
        self.assertArgv(out, 20)

    def test_exception_traceback_output_without_step(self):
        # B's traceback is written after unwinding: walk_output falls back to the last step
        ta, tb, ea, eb = self.traces("exception")
        res = classify(align(ta, tb), ta, tb, comparator=Comparator(), exit_a=ea, exit_b=eb)
        walker = CausalWalker(ta, tb, res.index, Comparator())
        o_events = [e for e in tb.events if e.kind == "O" and e.stream == "2" and e.step is None]
        self.assertTrue(o_events)
        ch = walker.walk_output("b", o_events[0].seq)
        self.assertEqual(ch.key, f"out:b:{o_events[0].seq}")
        self.assertEqual(ch.steps[0].line, 15)
        self.assertArgv(ch, 20)

    def test_extra_call(self):
        ch = self.chains("extra_call")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 21, None), ("param", "both", 28, "warn"),
                                              ("data", "both", 27, "warn")])
        self.assertArgv(ch["fork"], 27)
        out = ch["out:b:14"]  # only B writes the warning (stderr)
        self.assertEqual(_links(out)[:2], [("data", "b", 17, None), ("control", "both", 21, None)])
        self.assertArgv(out, 27)

    def test_extra_iteration(self):
        ch = self.chains("extra_iter")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 19, None), ("data", "both", 17, "limit")])
        self.assertArgv(ch["fork"], 17)
        out = ch["out:a:20"]
        self.assertEqual(_links(out), [("data", "both", 22, None), ("data", "both", 21, "total"),
                                       ("control", "both", 19, None), ("data", "both", 17, "limit")])
        total = out.steps[1]
        self.assertNotEqual(total.seq["a"], total.seq["b"])  # last writes of total differ in position

    def test_extra_iteration_at_front(self):
        ch = self.chains("extra_iter_front")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 18, None), ("data", "both", 16, "start")])
        self.assertArgv(ch["fork"], 16)

    def test_recursion_collapses_param_hops(self):
        ch = self.chains("recursion")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 22, None), ("param", "both", 21, "memo"),
                                              ("param", "both", 29, "memo"), ("data", "both", 28, "memo")])
        self.assertArgv(ch["fork"], 28)
        for key, chain in ch.items():
            self.assertLessEqual(len(chain.steps), 6, key)
            self.assertArgv(chain, 28)

    def test_generator(self):
        ch = self.chains("generator")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 16, None), ("param", "both", 24, "n"),
                                              ("data", "both", 21, "n")])
        self.assertArgv(ch["fork"], 21)

    def test_reconverge(self):
        ch = self.chains("reconverge")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 17, None), ("param", "both", 26, "mode"),
                                              ("data", "both", 25, "mode")])
        self.assertArgv(ch["fork"], 25)

    def test_attr_chain_contains_entry_expires(self):
        ch = self.chains("attr")
        self.assertArgv(ch["fork"], 26)
        out = ch["out:a:21"]
        self.assertIn("entry.expires", [s.path for s in out.steps])
        self.assertEqual(_links(out), [("data", "both", 29, None), ("data", "both", 28, "entry"),
                                       ("data", "both", 22, "entry"), ("param", "both", 28, "ttl"),
                                       ("data", "both", 26, "ttl")])
        self.assertArgv(out, 26)

    def test_flaky_env_var(self):
        ch = self.chains("flaky")
        self.assertEqual(_links(ch["fork"]), [("control", "both", 17, None), ("data", "both", 16, "run")])
        self.assertOrigin(ch["fork"], Origin.ENV, 16, "environment variable FORKPOINT_RUN_INDEX",
                          name="FORKPOINT_RUN_INDEX")

    def test_hashorder_set_order(self):
        ch = self.chains("hashorder")
        self.assertEqual(_links(ch["fork"]), [("data", "both", 13, "first")])
        self.assertOrigin(ch["fork"], Origin.SET_ORDER, 13, name="names", typetag="set", how="iter()")
        self.assertIn("hash", ch["fork"].origin.label)
        self.assertEqual(ch["out:a:3"].origin.origin, Origin.SET_ORDER)

    def test_noise_has_no_chains(self):
        self.assertEqual(self.chains("noise"), {})

    def test_every_chain_is_short_and_has_an_origin(self):
        keys = ["branch", "extra_iter", "extra_iter_front", "exception", "extra_call", "value", "recursion",
                "generator", "reconverge", "attr", "flaky", "hashorder"]
        for key in keys:
            with self.subTest(key=key):
                for k, chain in self.chains(key).items():
                    self.assertIsNotNone(chain.origin, (key, k))
                    self.assertIsNot(chain.origin.origin, Origin.UNKNOWN, (key, k))
                    self.assertFalse(chain.truncated, (key, k))
                    self.assertLessEqual(len(chain.steps), 6, (key, k))
                    for s in chain.steps:
                        self.assertIn(s.side, ("a", "b", "both"))
                        self.assertEqual(set(s.seq), {"a", "b"})
                        self.assertIsNone(s.b_line)  # run mode, same lines


# ================================================================ build_chains
class TestBuildChains(WalkCase):
    def test_key_order(self):
        res, _, ch = self.walked("exception")
        keys = list(ch)
        self.assertEqual(keys[0], "fork")
        kinds = [k.split(":")[0] for k in keys]
        self.assertEqual(kinds, sorted(kinds, key=["fork", "group", "out"].index))
        heads = [h for h in res.group_heads if h != res.fork]
        self.assertEqual([k for k in keys if k.startswith("group:")], [f"group:{h}" for h in heads])
        for k, c in ch.items():
            self.assertEqual(c.key, k)

    def test_caps(self):
        _, _, ch = self.walked("exception", max_groups=1, max_outputs=1)
        self.assertEqual(sum(k.startswith("group:") for k in ch), 1)
        self.assertEqual(sum(k.startswith("out:") for k in ch), 1)
        _, _, ch = self.walked("exception", max_groups=0, max_outputs=0)
        self.assertEqual(list(ch), ["fork"])

    def test_max_len_truncates(self):
        _, _, ch = self.walked("branch", max_len=2)
        fork = ch["fork"]
        self.assertTrue(fork.truncated)
        self.assertIsNone(fork.origin)
        self.assertEqual(len(fork.steps), 2)

    def test_json_round_trip(self):
        for key in ("branch", "value", "attr", "exception"):
            for k, chain in self.chains(key).items():
                with self.subTest(key=key, chain=k):
                    js = json.loads(json.dumps(chain.to_json()))
                    back = CausalChain.from_json(k, js)
                    self.assertEqual(back.to_json(), chain.to_json())

    def test_deterministic(self):
        one = {k: c.to_json() for k, c in self.chains("value").items()}
        two = {k: c.to_json() for k, c in self.chains("value").items()}
        self.assertEqual(one, two)

    def test_walk_failure_becomes_warning(self):
        ta, tb, ea, eb = self.traces("branch")
        res = classify(align(ta, tb), ta, tb, comparator=Comparator(), exit_a=ea, exit_b=eb)
        walker = CausalWalker(ta, tb, res.index, Comparator())

        def boom(*a, **k):
            raise RuntimeError("kaput")

        walker.walk_divergence = boom
        ch = build_chains(res, walker)
        self.assertNotIn("fork", ch)
        self.assertTrue(any(w.startswith("causal walk for fork failed: RuntimeError: kaput") for w in res.warnings))
        self.assertTrue([k for k in ch if k.startswith("out:")])  # the rest still walked


# =================================================================== walk_from
class TestWalkFrom(WalkCase):
    def setUp(self):
        super().setUp()
        ta, tb, ea, eb = self.traces("branch")
        self.ta, self.tb = ta, tb
        res = classify(align(ta, tb), ta, tb, comparator=Comparator(), exit_a=ea, exit_b=eb)
        self.walker = CausalWalker(ta, tb, res.index, Comparator())

    @staticmethod
    def _steps_at(t, line):
        return [e.seq for e in t.events if e.kind == "L" and e.line == line]

    def test_needs_a_seq(self):
        with self.assertRaises(ValueError):
            self.walker.walk_from(None, None, ["x"], "k")

    def test_explicit_names(self):
        # the branch line in both runs (matched), names given explicitly
        a20, b20 = self._steps_at(self.ta, 20), self._steps_at(self.tb, 20)
        self.assertTrue(a20 and b20)
        ch = self.walker.walk_from(a20[0], b20[0], ["x"], "probe")
        self.assertEqual(ch.key, "probe")
        self.assertArgv(ch, 28)
        self.assertEqual(ch.steps[-1].var, "x")

    def test_one_sided_start(self):
        b21 = self._steps_at(self.tb, 21)
        ch = self.walker.walk_from(None, b21[0], None, "b-only")
        self.assertEqual(ch.steps[0].side, "b")
        self.assertArgv(ch, 28)


# ============================================================== chain_sentence
class TestChainSentence(WalkCase):
    def test_branch(self):
        rep = self.report("branch")
        self.assertEqual(
            chain_sentence(rep.chains["fork"], rep),
            "The branch at fx_branch.py:20 goes differently (`x > 10` is False in A, True in B) because `x` is "
            "5 (A) vs 15 (B). Origin (fx_branch.py:28, `x = int(sys.argv[1])`): command-line argument "
            "sys.argv[1].")

    def test_value(self):
        rep = self.report("value")
        self.assertEqual(
            chain_sentence(rep.chains["fork"], rep),
            "`line` is 'rate=0.20\\n' (A) vs 'rate=0.25\\n' (B) at fx_value.py:28. Origin (fx_value.py:28, "
            "`line = fh.readline()`): read from rate.cfg line 1.")

    def test_exception_and_extra_iteration(self):
        rep = self.report("exception")
        s = chain_sentence(rep.chains["fork"], rep)
        self.assertTrue(s.startswith("B raises ZeroDivisionError at fx_exception.py:15 because `denom` is 2 (A) "
                                     "vs 0 (B)."), s)
        rep = self.report("extra_iter")
        s = chain_sentence(rep.chains["fork"], rep)
        self.assertTrue(s.startswith("B runs an extra iteration of the loop at fx_extra_iter.py:19"), s)
        self.assertTrue(s.endswith("command-line argument sys.argv[1]."), s)

    def test_empty_and_truncated(self):
        rep = self.report("branch")
        self.assertEqual(chain_sentence(CausalChain(key="fork"), rep), "")
        fork = rep.chains["fork"]
        cut = CausalChain(key="fork", steps=fork.steps[:2], origin=None, truncated=True)
        s = chain_sentence(cut, rep)
        self.assertIn("The chain was cut after 2 steps before reaching its origin.", s)
        self.assertNotIn("Origin (", s)


# =================================================================== scenarios
SCENARIOS = {
    "invoice.py": '''
        import csv
        import sys

        RATES = {"EU": 0.2, "US": 0.07}


        def rate_for(region):
            if region in RATES:
                return RATES[region]
            else:
                return 100.0


        def load(path):
            rows = []
            with open(path, newline="") as fh:
                rd = csv.reader(fh)
                for row in rd:
                    rows.append(row)
            return rows


        def main():
            rows = load(sys.argv[1])
            total = 0.0
            for name, amount, region in rows:
                r = rate_for(region)
                total += float(amount) * (1 + r)
            print(f"total {total:.2f}")


        main()
    ''',
    "glob.py": '''
        import sys

        CACHE = {}


        def put(k, v):
            CACHE[k] = v


        def main():
            put("a", int(sys.argv[1]))
            print("value", CACHE["a"])


        main()
    ''',
    "clos.py": '''
        import sys


        def make(scale):
            def apply(x):
                return x * scale
            return apply


        def main():
            f = make(int(sys.argv[1]))
            print("y", f(3))


        main()
    ''',
    "reg.py": '''
        class Registry:
            def __init__(self):
                self.names = set()

            def add(self, n):
                self.names.add(n)

            def pick(self):
                best = None
                for n in self.names:
                    if best is None or len(n) > len(best):
                        best = n
                return best


        def build(items):
            reg = Registry()
            for it in items:
                reg.add(it.lower())
            return reg


        def main():
            reg = build(["Alpha", "bravo", "Delta", "echo1", "golf"])
            print("best", reg.pick())


        main()
    ''',
    "stamp.py": '''
        import time


        def main():
            t = time.perf_counter_ns()
            print("stamp", t)


        main()
    ''',
}

ROWS_OK = "a,10,EU\nb,20,US\nc,30,EU\nd,40,EU\n"
ROWS_BAD = "a,10,EU\nb,20,US\nc,30,EU\nd,40,EU \n"

TOTALS_A = '''def total(n):
    s = 0
    for i in range(1, n + 1):
        s += i
    return s


print("total", total(4))
'''
TOTALS_B = "# helper\n# more\n# lines\n" + TOTALS_A.replace("range(1, n + 1)", "range(1, n)")


def _reg_seeds(root: Path) -> tuple:
    def out(seed):
        return subprocess.run([sys.executable, "reg.py"], cwd=root, capture_output=True, text=True,
                              env={**os.environ, "PYTHONHASHSEED": str(seed)}).stdout
    first = out(0)
    for s in range(1, 201):
        if out(s) != first:
            return "0", str(s)
    return None


class ScenarioCase(unittest.TestCase):
    _reports: dict = {}
    _tmp = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmp = Path(tempfile.mkdtemp(prefix="fp-walk-"))
        cls._tmp = tmp
        cls.addClassCleanup(shutil.rmtree, tmp, True)
        root = tmp / "proj"
        (root / "data").mkdir(parents=True)
        for name, src in SCENARIOS.items():
            (root / name).write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
        (root / "data" / "ok.csv").write_text(ROWS_OK, encoding="utf-8", newline="")
        (root / "data" / "bad.csv").write_text(ROWS_BAD, encoding="utf-8", newline="")
        for side, src in (("a", TOTALS_A), ("b", TOTALS_B)):
            (tmp / "git" / side).mkdir(parents=True)
            (tmp / "git" / side / "totals.py").write_text(src, encoding="utf-8")

        jobs = [("invoice", "invoice.py", ["data/ok.csv"], ["data/bad.csv"], ("0", "0")),
                ("glob", "glob.py", ["1"], ["2"], ("0", "0")),
                ("clos", "clos.py", ["2"], ["5"], ("0", "0")),
                ("stamp", "stamp.py", [], [], ("0", "0"))]
        seeds = _reg_seeds(root)
        if seeds:
            jobs.append(("reg", "reg.py", [], [], seeds))

        def rec(job):
            key, script, aa, ab, (sa, sb) = job
            out = []
            for side, args, seed in (("a", aa, sa), ("b", ab, sb)):
                res = record_run([sys.executable, script, *args], Options(timeout=120), tmp / "rec" / key / side,
                                 cwd=root, root=str(root), env_extra={"PYTHONHASHSEED": seed})
                proc = select_process(res)
                trace = read_trace(proc.path)
                out.append((trace, run_info_from(res, proc, trace, side.upper())))
            return key, out

        def rec_git(_):
            out = []
            for side in "ab":
                d = tmp / "git" / side
                res = record_run([sys.executable, "totals.py"], Options(timeout=120), tmp / "rec" / "git" / side,
                                 cwd=d, root=str(d))
                proc = select_process(res)
                trace = read_trace(proc.path)
                out.append((trace, run_info_from(res, proc, trace, side.upper())))
            return "git", out

        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(rec, j) for j in jobs] + [ex.submit(rec_git, None)]
            recorded = dict(f.result() for f in futs)
        for key, ((ta, ra), (tb, rb)) in recorded.items():
            srcmap = None
            mode = "run"
            if key == "git":
                from forkpoint.align.srcmap import SrcMap

                files = sorted(set(ta.files()) | set(tb.files()))
                srcmap = SrcMap.build({f: (ta.source_text(f), tb.source_text(f)) for f in files})
                mode = "git"
            cls._reports[key] = analyze(ta, tb, mode=mode, options=Options(), run_a=ra, run_b=rb, srcmap=srcmap)

    def rep(self, key):
        if key not in self._reports:
            self.skipTest(f"scenario {key} not recorded")
        rep = self._reports[key]
        self.assertFalse([w for w in rep.summary.warnings if w.startswith("causal walk")])
        return rep


class TestScenarios(ScenarioCase):
    def test_invoice_csv_row(self):
        rep = self.rep("invoice")
        fork = rep.chains["fork"]
        o = fork.origin
        self.assertIs(o.origin, Origin.INPUT)
        self.assertEqual(o.detail["source"], "data/bad.csv")
        self.assertEqual(o.detail["a_source"], "data/ok.csv")
        self.assertEqual(o.detail["source_line"], 4)
        self.assertEqual(o.label, "read from data/ok.csv (A) vs data/bad.csv (B), line 4")
        self.assertEqual(fork.steps[0].edge, Edge.CONTROL)
        self.assertEqual(fork.steps[0].line, 8)
        names = [s.var for s in fork.steps]
        self.assertIn("region", names)
        self.assertIn("rows", names)
        self.assertIn(Edge.RETURN, [s.edge for s in fork.steps])
        self.assertLessEqual(len(fork.steps), 8)

    def test_global_mutated_in_function(self):
        rep = self.rep("glob")
        chain = next(c for k, c in rep.chains.items() if k.startswith("out:"))
        self.assertIs(chain.origin.origin, Origin.ENV)
        self.assertEqual(chain.origin.detail.get("name"), "sys.argv")
        self.assertIn("CACHE", [s.var for s in chain.steps])
        self.assertIn("CACHE[k] = v", [s.note for s in chain.steps])

    def test_closure_free_variable(self):
        rep = self.rep("clos")
        chain = next(c for k, c in rep.chains.items() if k.startswith("out:"))
        self.assertIs(chain.origin.origin, Origin.ENV, [s.to_json() for s in chain.steps])
        self.assertIn("scale", [s.var for s in chain.steps])

    def test_attribute_set_order(self):
        rep = self.rep("reg")
        chain = rep.chains["fork"]
        o = chain.origin
        self.assertIs(o.origin, Origin.SET_ORDER, o)
        self.assertEqual(o.detail.get("name"), "self.names")
        self.assertEqual(o.detail.get("typetag"), "set")

    def test_time_origin(self):
        rep = self.rep("stamp")
        chain = rep.chains["fork"]
        self.assertIs(chain.origin.origin, Origin.TIME)
        self.assertEqual(chain.origin.line, 5)
        self.assertEqual([s.var for s in chain.steps], ["t"])

    def test_git_code_origin(self):
        rep = self.rep("git")
        chain = rep.chains["fork"]
        self.assertEqual(chain.steps[0].edge, Edge.CONTROL)
        self.assertEqual((chain.steps[0].line, chain.steps[0].b_line), (3, 6))
        o = chain.origin
        self.assertIs(o.origin, Origin.CODE)
        self.assertEqual((o.line, o.b_line), (3, 6))
        self.assertIn("for i in range(1, n):", o.label)
        self.assertIn("for i in range(1, n + 1):", o.label)


if __name__ == "__main__":
    unittest.main()
