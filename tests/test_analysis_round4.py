"""Regression tests for findings of the fourth review round (analysis, git
mode, CLI).

* classify scales linearly: a loop that calls a function no longer scans every
  earlier iteration pair at each frame end, and an exception unwinding many
  matched frames no longer walks the whole ancestor chain per deferred entry;
* iterations of a search loop pair by header value, so ``find("a")`` vs
  ``find("b")`` is a CONTROL at the ``if``, not EXTRA iterations;
* the causal walk follows a value received from a callee in a ``for``
  header (a generator's yields, a returned list), an alias of a mutated
  object, a ``csv.DictReader`` (its header row counts), a one-sided write
  of a global, ``await``-ed coroutines and ``asyncio.gather``, and a
  context manager's ``__exit__`` that suppresses the exception in one run;
* taint within a frame follows the statement's inputs, not "anything
  before it differs";
* ``--float-tol`` does not hide the exact difference the chain follows;
* a root call outside ``--root`` shows the callee's def line, not ``?:0``;
* the terminal report counts the other differing output lines and hints a
  ``--mask-re`` when the first difference is the command-line argument;
* an invalid ``--mask-re`` is a usage error (exit 2) before recording;
* a run that recorded no steps is named in the warnings;
* git mode: an added import, a loop rewritten as a comprehension, a renamed
  function and a renamed file are code-only (exit 0).
"""

from __future__ import annotations

import sys
import time
import unittest

from forkpoint.align import classify as classify_mod
from forkpoint.align.aligner import align
from forkpoint.align.normalize import Comparator
from forkpoint.config import Options
import json
import shutil
import textwrap
from pathlib import Path

from forkpoint.datatypes import DivergenceKind as K, Origin
from forkpoint.tracefile.varindex import VarIndex
from tests.support import TempDirMixin
from tests.test_analysis_fixes import fork, origin, pair, record, render, seeds_with_different_first, write
from tests.test_gitmode import cli_run, git_env, sh

HAVE_GIT = shutil.which("git") is not None


def _classify(ta, tb):
    return classify_mod.classify(align(ta, tb), ta, tb, comparator=Comparator.from_options(Options()),
                                 varindex_a=VarIndex(ta), varindex_b=VarIndex(tb))


# ----------------------------------------------------------------- performance
LOOP = """
    import sys
    def step(acc, i):
        if i == N // 2 and sys.argv[1] == "b":
            return acc + 1
        return acc + i % 7
    N = int(sys.argv[2])
    acc = 0
    for i in range(N):
        acc = step(acc, i)
    print(acc)
"""

REC = """
    import sys
    sys.setrecursionlimit(10000)
    LIMIT = int(sys.argv[1])
    DEPTH = int(sys.argv[2])
    def walk(n):
        if n == 0:
            return 0
        if n == 50:
            if LIMIT > 5:
                raise ValueError("too deep at %d" % n)
        return 1 + walk(n - 1)
    def main():
        try:
            r = walk(DEPTH)
        except ValueError:
            r = -1
        print("result", r)
    main()
"""


class _CountingDict(dict):
    """Counts the entries visited by whole-dict scans."""

    visited = 0

    def items(self):
        _CountingDict.visited += len(self)
        return super().items()

    def values(self):
        _CountingDict.visited += len(self)
        return super().values()

    def keys(self):
        _CountingDict.visited += len(self)
        return super().keys()

    def __iter__(self):
        _CountingDict.visited += len(self)
        return super().__iter__()


class ClassifyScaling(TempDirMixin, unittest.TestCase):
    def test_loop_calling_function_is_not_quadratic(self):
        """A module-level loop calling a function: every frame end used to
        scan all iteration pairs of the (still open) module frame."""
        write(self.tmp, {"big.py": LOOP})
        n = 1500
        _, _, ta = record(self.tmp, ["big.py", "a", str(n)], 1)
        _, _, tb = record(self.tmp, ["big.py", "b", str(n)], 2)
        orig = classify_mod._Classifier.__init__

        def init(self_, *a, **k):
            orig(self_, *a, **k)
            self_.iterpairs = _CountingDict()
            self_.pending = _CountingDict()

        _CountingDict.visited = 0
        classify_mod._Classifier.__init__ = init
        try:
            res = _classify(ta, tb)
        finally:
            classify_mod._Classifier.__init__ = orig
        self.assertTrue(res.divergences)
        # linear: a few visits per iteration at most (was ~n*n/2)
        self.assertLess(_CountingDict.visited, 10 * n)

    def test_deep_unwind_is_fast(self):
        """An exception unwinding ~1,200 matched frames: the drain of the
        deferred propagations was O(entries x depth) per pair (100 s for
        a 6k-step trace)."""
        write(self.tmp, {"rec.py": REC})
        _, _, ta = record(self.tmp, ["rec.py", "1", "1250"], 1)
        _, _, tb = record(self.tmp, ["rec.py", "9", "1250"], 2)
        t0 = time.perf_counter()
        res = _classify(ta, tb)
        dt = time.perf_counter() - t0
        kinds = [d.kind.value for d in res.divergences]
        self.assertIn("EXCEPTION", kinds)
        self.assertEqual(kinds.count("EXCEPTION"), 1)
        self.assertLess(dt, 3.0)


# ------------------------------------------------------------------- analysis
FIND = """
    import sys

    ITEMS = ["a", "b", "c", "d"]

    def find(key):
        for o in ITEMS:
            if o == key:
                return o
        return None

    def main():
        key = sys.argv[1]
        hit = find(key)
        print("found", hit)

    main()
"""

GEN = """
    import sys

    def numbers(path):
        with open(path) as fh:
            for line in fh:
                n = int(line)
                yield n * 10

    def main():
        total = 0
        for v in numbers(sys.argv[1]):
            total += v
        print("total", total)

    main()
"""
LISTRET = textwrap.dedent(GEN).replace("            yield n * 10", "            out.append(n * 10)\n    return out").replace(
    "    with open(path) as fh:", "    out = []\n    with open(path) as fh:")

GENSET = """
    import sys

    TAGS = ["alpha", "beta", "gamma", "delta"]

    def unique_tags():
        seen = set(TAGS)
        for t in seen:
            yield t.upper()

    def main():
        order = []
        for tag in unique_tags():
            order.append(tag)
        print(",".join(order))

    main()
"""

ALIAS = """
    import sys

    class Box:
        def __init__(self):
            self.items = {}

        def put(self, k, v):
            self.items.setdefault(k, []).append(v)

        def finish(self):
            out = []
            for k, lst in self.items.items():
                if len(lst) < 2:
                    lst.append(0)
                out.append((k, sum(lst)))
            return out

    def main():
        b = Box()
        vals = [int(x) for x in sys.argv[1].split(",")]
        b.put("x", 1)
        b.put("y", 5)
        b.put("y", vals[0])
        res = b.finish()
        for k, s in res:
            print(k, s)

    main()
"""

DICTREADER = """
    import csv, sys
    def read(path):
        out = []
        with open(path, newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                out.append(row["b"])
        return out
    print(read(sys.argv[1]))
"""

TAINT = """
    import sys
    x = int(sys.argv[1]) * 10
    y = 7
    print("x is", x)
    print("y is", y)
"""

GLOBAL_ONE_SIDED = """
    import sys
    CONFIG = {"limit": 10}
    def configure():
        if len(sys.argv) > 1:
            CONFIG["limit"] = int(sys.argv[1])
    configure()
    if CONFIG["limit"] > 12:
        print("high")
    else:
        print("low")
"""

GATHER = """
    import asyncio, sys

    async def fetch(i, delay):
        await asyncio.sleep(0)
        return i * delay

    async def main(mode):
        tasks = [fetch(i, 2 if mode == "a" else (3 if i == 2 else 2)) for i in range(4)]
        res = await asyncio.gather(*tasks)
        total = sum(res)
        if total > 12:
            print("big", total)
        else:
            print("small", total)

    asyncio.run(main(sys.argv[1]))
"""

AWAIT = """
    import asyncio, sys

    async def fetch(i, delay):
        await asyncio.sleep(0)
        return i * delay

    async def main(mode):
        d = 2 if mode == "a" else 3
        r1 = await fetch(1, d)
        total = r1 + 1
        if total > 3:
            print("big", total)
        else:
            print("small", total)

    asyncio.run(main(sys.argv[1]))
"""

FLOAT = """
    import sys
    x = 0.1 + 0.2 if sys.argv[1] == "a" else 0.3
    y = x * 3
    print("y", round(y, 6))
    if y > 0.9:
        print("hi")
"""

GUARD = """
    import sys

    class Guard:
        def __init__(self, strict):
            self.strict = strict
        def __enter__(self):
            return self
        def __exit__(self, et, ev, tb):
            if et is KeyError and not self.strict:
                return True
            return False

    def lookup(d, k, strict):
        with Guard(strict):
            return d[k]
        return None

    strict = sys.argv[1] == "strict"
    try:
        v = lookup({"x": 1}, "y", strict)
    except KeyError:
        v = "missing"
    print(v)
"""


def _steps(rep, key="fork"):
    return rep.chains[key].steps


class LoopsAndCallees(TempDirMixin, unittest.TestCase):
    def test_search_loop_is_a_control(self):
        """find("a") returns at the 1st iteration, find("b") at the 2nd: the
        iterations pair by header value (o='a' with o='a'), so the fork is
        the CONTROL at the ``if`` whose origin is the argument."""
        write(self.tmp, {"f.py": FIND})
        rep = pair(self.tmp, ["f.py", "a"], ["f.py", "b"])
        d = fork(rep)
        self.assertIs(d.kind, K.CONTROL, d)
        self.assertEqual(d.detail["branch_line"], 7)
        self.assertEqual(d.detail["taken"], {"a": "then", "b": "after"})
        o = origin(rep)
        self.assertIs(o.origin, Origin.ENV, o)
        self.assertEqual(o.detail.get("name"), "sys.argv")

    def _input_chain(self, src):
        write(self.tmp, {"g.py": src, "ok.txt": "1\n2\n3\n", "bad.txt": "1\n5\n3\n"})
        rep = pair(self.tmp, ["g.py", "ok.txt"], ["g.py", "bad.txt"])
        o = origin(rep)
        self.assertIsNotNone(o, [s.to_json() for s in _steps(rep)])
        self.assertIs(o.origin, Origin.INPUT, o)
        self.assertIn("ok.txt (A) vs bad.txt (B), line 2", o.label)

    def test_generator_in_for_header(self):
        self._input_chain(GEN)

    def test_list_returned_to_for_header(self):
        self._input_chain(LISTRET)

    def test_set_iterated_in_generator(self):
        write(self.tmp, {"s.py": GENSET})
        seeds = seeds_with_different_first(["alpha", "beta", "gamma", "delta"])
        rep = pair(self.tmp, ["s.py"], ["s.py"], seeds=seeds)
        self.assertIs(origin(rep).origin, Origin.SET_ORDER, origin(rep))

    def test_mutation_through_an_alias(self):
        """``lst`` aliases ``self.items["y"]``: the walk follows the
        mutation (``append``) to the argument it appended."""
        write(self.tmp, {"m.py": ALIAS})
        rep = pair(self.tmp, ["m.py", "1"], ["m.py", "4"])
        o = origin(rep)
        self.assertIs(o.origin, Origin.ENV, [s.to_json() for s in _steps(rep)])
        self.assertEqual(o.detail.get("name"), "sys.argv")

    def test_dictreader_line_counts_the_header(self):
        write(self.tmp, {"v.py": DICTREADER, "ok.csv": "a,b\n1,x\n2,y\n3,z\n4,w\n",
                         "bad.csv": "a,b\n1,x\n2,y\n3,Z\n4,w\n"})
        rep = pair(self.tmp, ["v.py", "ok.csv"], ["v.py", "bad.csv"])
        o = origin(rep)
        self.assertIs(o.origin, Origin.INPUT, o)
        self.assertEqual(o.detail.get("source_line"), 4)
        self.assertIn("ok.csv (A) vs bad.csv (B), line 4", o.label)


class TaintAndGlobals(TempDirMixin, unittest.TestCase):
    def test_taint_follows_statement_inputs(self):
        """``y = 7`` after a differing ``x`` is not downstream of it: the
        output fork's VALUE is ``x`` and its origin the argument."""
        write(self.tmp, {"t.py": TAINT})
        rep = pair(self.tmp, ["t.py", "1"], ["t.py", "2"])
        d = fork(rep)
        self.assertIs(d.kind, K.VALUE, d)
        self.assertEqual(d.vars[0].name, "x")
        self.assertIs(origin(rep).origin, Origin.ENV)

    def test_global_written_in_one_run_only(self):
        """CONFIG["limit"] is written in B only: the output's chain goes
        through that B-only write and the condition that guards it."""
        write(self.tmp, {"g.py": GLOBAL_ONE_SIDED})
        rep = pair(self.tmp, ["g.py"], ["g.py", "20"])
        key = next(k for k in rep.chains if k.startswith("out:"))
        steps = _steps(rep, key)
        self.assertIs(origin(rep, key).origin, Origin.ENV, [s.to_json() for s in steps])
        write_step = [s for s in steps if s.note == 'CONFIG["limit"] = int(sys.argv[1])']
        self.assertEqual([s.side for s in write_step], ["b"], [s.to_json() for s in steps])
        self.assertIn("if len(sys.argv) > 1:", [s.note for s in steps])

    def test_float_tol_keeps_the_exact_chain(self):
        """With --float-tol x (0.30000000000000004 vs 0.3) compares equal, but
        the chain must still reach the argument that made y differ."""
        from forkpoint.config import Options as O

        write(self.tmp, {"ft.py": FLOAT})
        rep = pair(self.tmp, ["ft.py", "a"], ["ft.py", "b"], options=O(timeout=120, float_tol=1e-9))
        o = origin(rep)
        self.assertIsNotNone(o)
        self.assertIs(o.origin, Origin.ENV, [s.to_json() for s in _steps(rep)])
        self.assertIn("x", [s.var for s in _steps(rep)])


class AsyncAndHandlers(TempDirMixin, unittest.TestCase):
    def test_gather_results_reach_the_argument(self):
        write(self.tmp, {"asy.py": GATHER})
        rep = pair(self.tmp, ["asy.py", "a"], ["asy.py", "b"])
        o = origin(rep)
        names = [s.var for s in _steps(rep)]
        self.assertIs(o.origin, Origin.ENV, names)
        self.assertIn("res", names)
        self.assertIn("delay", names)
        # timeline segments are in time order on both sides
        for side in ("a", "b"):
            starts = [getattr(s, side)[0] for s in rep.timeline.segments if getattr(s, side)]
            self.assertEqual(starts, sorted(starts), side)

    def test_awaited_return(self):
        write(self.tmp, {"aw.py": AWAIT})
        rep = pair(self.tmp, ["aw.py", "a"], ["aw.py", "b"])
        names = [s.var for s in _steps(rep)]
        self.assertIs(origin(rep).origin, Origin.ENV, names)
        self.assertIn("r1", names)
        self.assertIn("d", names)

    def test_exit_suppressing_in_one_run(self):
        """KeyError in both runs, suppressed by Guard.__exit__ in A only:
        the brief says how far it unwinds, the chain follows __exit__'s
        return to ``strict``."""
        write(self.tmp, {"cm.py": GUARD})
        rep = pair(self.tmp, ["cm.py", "lax"], ["cm.py", "strict"])
        exc = [d for d in rep.divergences if d.kind is K.EXCEPTION]
        self.assertTrue(exc, [d.kind for d in rep.divergences])
        self.assertIn("unwound", exc[0].detail)
        from forkpoint.report.termbox import brief

        self.assertIn("KeyError unwinds", brief(exc[0]))
        self.assertNotIn("handled differently", render(rep))
        self.assertIs(origin(rep).origin, Origin.ENV)


class ReportWording(unittest.TestCase):
    def test_both_raise_wording(self):
        from forkpoint.report.termbox import _both_raise

        a, b = {"type": "KeyError", "msg": "'y'"}, {"type": "KeyError", "msg": "'y'"}
        self.assertEqual(_both_raise({"a": a, "b": b, "unwound": {"a": 0, "b": 1}}),
                         "KeyError unwinds 1 frame in B only")
        self.assertEqual(_both_raise({"a": a, "b": {"type": "ValueError"}}), "A raises KeyError, B raises ValueError")
        self.assertEqual(_both_raise({"a": a, "b": b}), "KeyError in both, handled differently")

    def test_control_brief_without_condition_names_the_line(self):
        from forkpoint.datatypes import Divergence, Loc
        from forkpoint.report.termbox import brief

        la = Loc(seq=5, fid=1, file="m.py", line=3, qual="<module>")
        lb = Loc(seq=5, fid=1, file="m.py", line=4, qual="<module>")
        d = Divergence(id=1, kind=K.CONTROL, a=la, b=lb, detail={})
        text = brief(d)
        self.assertNotIn("?", text)
        self.assertIn("A → line 3, B → line 4", text)

    def test_time_ordered_columns(self):
        from forkpoint.report.build import _time_ordered

        self.assertEqual(_time_ordered([0, 1, 2], [0, 1, 2]), ([0, 1, 2], [0, 1, 2]))
        self.assertEqual(_time_ordered([0, 5, -1, 1, 2], [0, 5, 6, 1, 2]),
                         ([0, 1, 2, 5, -1], [0, 1, 2, 5, 6]))


class CliAndRuns(TempDirMixin, unittest.TestCase):
    def _run(self, *argv):
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", *argv, "--no-open", "--width", "100", "--out", str(out), cwd=self.tmp)
        path = out / "report.fpdiff.json"
        rep = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        return code, stdout, err, rep

    def test_invalid_mask_re_is_a_usage_error(self):
        write(self.tmp, {"f.py": FIND})
        code, out, err, rep = self._run("python f.py a", "python f.py b", "--mask-re", "(")
        self.assertEqual(code, 2, out + err)
        self.assertIn("--mask-re", err)
        self.assertIsNone(rep)
        self.assertFalse((self.tmp / "out").exists() and any((self.tmp / "out").rglob("*.fptrace")))

    def test_run_that_recorded_nothing_is_named(self):
        write(self.tmp, {"f.py": FIND})
        code, out, err, rep = self._run("python f.py a", "python missing.py a")
        self.assertEqual(code, 1, out + err)
        warns = rep["summary"]["warnings"]
        self.assertTrue(warns and warns[0].startswith("run B recorded 0 steps"), warns)
        self.assertIn("recorded no steps", out)

    def test_root_call_outside_root_shows_def_line(self):
        write(self.tmp, {
            "pkg/__init__.py": "", "pkg/sub/__init__.py": "",
            "pkg/sub/calc.py": "def total(xs):\n    s = 0\n    for x in xs:\n        s += x\n    return s\n",
            "pkg/__main__.py": "import sys\nfrom pkg.sub.calc import total\nv = total([1, 2, int(sys.argv[1])])\n"
                               "print(v)\n",
        })
        code, out, err, rep = self._run("python -m pkg 1", "python -m pkg 3", "--root", "pkg/sub")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("?:0", out)
        self.assertIn("calc.py:1", out)
        self.assertIn("was called by code that is not recorded", out)

    def test_more_output_lines_and_mask_hint(self):
        write(self.tmp, {
            "rep.py": """
                import sys
                rows = open(sys.argv[1]).read().split()
                print("read", len(rows), "rows from", sys.argv[1])
                for r in rows:
                    print("row", r)
            """,
            "nov.csv": "1\n2\n3\n4\n", "dec.csv": "1\n2\n5\n6\n",
        })
        code, out, err, rep = self._run("python rep.py nov.csv", "python rep.py dec.csv")
        self.assertEqual(code, 1, out + err)
        self.assertIn("2 more stdout lines differ (4, 5)", out)
        self.assertIn('--mask-re "nov|dec"', out)


# ------------------------------------------------------------------- git mode
def _git_repo(tmp: Path, versions: list) -> Path:
    """versions: list of {path: text or None (deleted)}; one commit each."""
    env = git_env(tmp)
    repo = tmp / "repo"
    repo.mkdir()
    sh(["init", "-q"], repo, env)
    sh(["config", "core.autocrlf", "false"], repo, env)
    for i, files in enumerate(versions):
        for name, text in files.items():
            p = repo / name
            if text is None:
                sh(["rm", "-q", name], repo, env)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(textwrap.dedent(text).lstrip("\n").encode())
        sh(["add", "-A"], repo, env)
        sh(["commit", "-q", "-m", f"v{i}"], repo, env)
    return repo


TOTALS = textwrap.dedent("""
    from util import fmt


    def total(rows):
        out = 0
        for r in rows:
            out += r
        return out


    def main():
        rows = [3, 4, 5]
        print(fmt(total(rows)))


    main()
""")
UTIL = """
    def fmt(v):
        return "total=%d" % v
"""


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class GitRefactors(TempDirMixin, unittest.TestCase):
    def git(self, versions: list) -> tuple:
        repo = _git_repo(self.tmp, versions)
        out = self.tmp / "out"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "100", "--out", str(out),
                                    "--", sys.executable, "app.py", cwd=repo)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        return code, stdout + err, rep

    def assert_code_only(self, versions):
        code, out, rep = self.git(versions)
        self.assertEqual(code, 0, out)
        self.assertNotIn("unknown origin", out)
        return out, rep

    def test_loop_rewritten_as_comprehension(self):
        v2 = TOTALS.replace("    out = 0\n    for r in rows:\n        out += r\n    return out",
                            "    return sum([r for r in rows])")
        self.assertNotEqual(v2, TOTALS)
        self.assert_code_only([{"app.py": TOTALS, "util.py": UTIL}, {"app.py": v2}])

    def test_added_import(self):
        v2 = TOTALS.replace("from util import fmt\n", "import json\nimport decimal\nfrom util import fmt\n")
        self.assert_code_only([{"app.py": TOTALS, "util.py": UTIL}, {"app.py": v2}])

    def test_renamed_function(self):
        v2 = TOTALS.replace("total(", "sum_rows(")
        self.assert_code_only([{"app.py": TOTALS, "util.py": UTIL}, {"app.py": v2}])

    def test_renamed_file(self):
        v2 = TOTALS.replace("from util import fmt", "from helpers import fmt")
        out, rep = self.assert_code_only([{"app.py": TOTALS, "util.py": UTIL},
                                          {"app.py": v2, "util.py": None, "helpers.py": UTIL}])


if __name__ == "__main__":
    unittest.main()
