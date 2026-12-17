"""End-to-end checks on the recorded fixtures (stage 4): every row of
INTERFACES.md section 8 at the classify level (fork kind and location,
counts, regions, rejoin, noise), the full report pipeline + terminal
rendering for every fixture, and one real `forkpoint run` through cli.main.

Fixture pairs are recorded once per class (in parallel) into a temp dir.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from forkpoint.align.aligner import align
from forkpoint.align.classify import LOW_MATCH_WARNING, classify
from forkpoint.align.normalize import Comparator
from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K
from forkpoint.modes.runner import record_run, select_process
from forkpoint.tracefile.reader import read_trace
from tests.support import FIXTURES, REPO, TempDirMixin

#: key -> (fixture, args A, args B, extra env A, extra env B, run index A, run index B)
PAIRS = {
    "branch": ("fx_branch.py", ["5"], ["15"]),
    "extra_iter": ("fx_extra_iter.py", ["4"], ["5"]),
    "extra_iter_front": ("fx_extra_iter_front.py", ["1"], ["0"]),
    "exception": ("fx_exception.py", ["2"], ["0"]),
    "extra_call": ("fx_extra_call.py", ["off"], ["on"]),
    "value": ("fx_value.py", ["a"], ["b"]),
    "recursion": ("fx_recursion.py", ["memo"], ["plain"]),
    "generator": ("fx_generator.py", ["3"], ["4"]),
    "noise": ("fx_noise.py", [], []),
    "reconverge": ("fx_reconverge.py", ["fast"], ["slow"]),
    "attr": ("fx_attr.py", ["30"], ["45"]),
}

HASH_NAMES = '{"alpha", "bravo", "charlie", "delta", "echo"}'


def _first_for_seed(seed: int) -> str:
    out = subprocess.run([sys.executable, "-c", f"print(next(iter({HASH_NAMES})))"],
                         env={**os.environ, "PYTHONHASHSEED": str(seed)}, capture_output=True, text=True)
    return out.stdout.strip()


def _hash_seeds() -> tuple:
    """Two PYTHONHASHSEED values that make fx_hashorder pick different firsts
    (searched with plain Python, not recorded)."""
    first0 = _first_for_seed(0)
    for s in range(1, 201):
        if _first_for_seed(s) != first0:
            return "0", str(s)
    raise unittest.SkipTest("no seed pair with a different set order")


class _Recorded:
    traces: dict = {}
    exits: dict = {}


def _record(tmp: Path, key: str, side: str, script: str, args: list, env: dict | None = None,
            run_index: int = 1):
    opts = Options(timeout=120)
    res = record_run([sys.executable, script, *args], opts, tmp / f"{key}-{side}", run_index=run_index,
                     cwd=FIXTURES, root=str(FIXTURES), env_extra={"PYTHONHASHSEED": "0", **(env or {})})
    proc = select_process(res)
    return key, side, read_trace(proc.path), res.exit_code


class FixtureCase(unittest.TestCase):
    """Records every pair once; ``self.res(key)`` is the classify result."""

    _cache: dict = {}
    _tmpdir = None

    @classmethod
    def setUpClass(cls):
        import shutil
        import tempfile

        super().setUpClass()
        if FixtureCase._cache:
            return
        tmp = Path(tempfile.mkdtemp(prefix="fp-e2e-"))
        FixtureCase._tmpdir = tmp
        jobs = []
        for key, (script, a, b) in PAIRS.items():
            jobs.append((key, "a", script, a, None, 1))
            jobs.append((key, "b", script, b, None, 1))
        jobs.append(("flaky", "a", "fx_flaky.py", [], None, 1))
        jobs.append(("flaky", "b", "fx_flaky.py", [], None, 3))
        s1, s2 = _hash_seeds()
        jobs.append(("hashorder", "a", "fx_hashorder.py", [], {"PYTHONHASHSEED": s1}, 1))
        jobs.append(("hashorder", "b", "fx_hashorder.py", [], {"PYTHONHASHSEED": s2}, 1))
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda j: _record(tmp, *j), jobs))
        for key, side, trace, code in results:
            FixtureCase._cache[(key, side)] = (trace, code)
        cls.addClassCleanup(shutil.rmtree, tmp, True)

    def traces(self, key):
        (ta, ea), (tb, eb) = self._cache[(key, "a")], self._cache[(key, "b")]
        return ta, tb, ea, eb

    def res(self, key, comparator=None):
        ta, tb, ea, eb = self.traces(key)
        return classify(align(ta, tb), ta, tb, comparator=comparator or Comparator(), exit_a=ea, exit_b=eb)

    @staticmethod
    def fork(res):
        return res.divergences[res.fork]

    @staticmethod
    def of(res, kind):
        return [d for d in res.divergences if d.kind is kind]

    def value_at(self, res, line, name=None):
        for d in self.of(res, K.VALUE):
            if (d.a.line == line or d.b.line == line) and (name is None or any(v.name == name for v in d.vars)):
                return d
        self.fail(f"no VALUE at line {line} ({name})")


class TestFixtureRows(FixtureCase):
    def test_branch(self):
        r = self.res("branch")
        f = self.fork(r)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 20)
        self.assertEqual((f.a.line, f.b.line), (23, 21))
        self.assertEqual(f.detail["taken"], {"a": "else", "b": "then"})
        self.assertEqual(f.detail["cond"], {"a": False, "b": True})
        self.assertEqual(len(r.regions), 1)
        self.assertEqual(r.regions[0].rejoin.line, 24)
        self.value_at(r, 28, "x")
        self.assertEqual(r.counts.get("CONTROL"), 1)

    def test_extra_iter(self):
        r = self.res("extra_iter")
        f = self.fork(r)
        self.assertIs(f.kind, K.EXTRA_ITERATION)
        self.assertEqual(f.side, "b")
        self.assertEqual((f.detail["header"], f.detail["index"], f.detail["header_value"]), (19, 5, "i=4"))
        self.value_at(r, 17)

    def test_extra_iter_front(self):
        r = self.res("extra_iter_front")
        f = self.fork(r)
        self.assertIs(f.kind, K.EXTRA_ITERATION)
        self.assertEqual(f.side, "b")
        self.assertEqual((f.detail["header"], f.detail["index"], f.detail["header_value"]), (18, 1, "i=0"))
        self.value_at(r, 16)

    def test_exception(self):
        r = self.res("exception")
        f = self.fork(r)
        self.assertIs(f.kind, K.EXCEPTION)
        self.assertEqual(len(self.of(r, K.EXCEPTION)), 1)  # D32
        self.assertEqual(f.b.line, 15)
        self.assertEqual(f.detail["b"]["type"], "ZeroDivisionError")
        self.assertIsNone(f.detail["a"])
        self.assertEqual(r.counts, {"VALUE": 2, "EXCEPTION": 1, "OUTPUT": 2, "EXIT": 1})
        self.assertEqual(len(r.regions), 1)
        ex = self.of(r, K.EXIT)[0]
        self.assertEqual((ex.detail["a"], ex.detail["b"]), (0, 1))
        self.value_at(r, 20)

    def test_extra_call(self):
        r = self.res("extra_call")
        f = self.fork(r)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 21)
        calls = self.of(r, K.EXTRA_CALL)
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0].detail["qual"], calls[0].detail["callsite"]), ("log_warning", 22))
        self.assertEqual(r.regions[0].rejoin.line, 23)
        self.value_at(r, 27)
        self.assertTrue(any(d.detail["stream"] == "stderr" for d in self.of(r, K.OUTPUT)))

    def test_value(self):
        r = self.res("value")
        f = self.fork(r)
        self.assertIs(f.kind, K.VALUE)
        self.assertEqual((f.a.line, f.vars[0].name), (34, "variant"))  # provisional (build_chains may re-select)
        line = self.value_at(r, 28)
        self.assertFalse(line.downstream)
        self.assertIn(line.id, r.group_heads)
        of = r.output_fork
        self.assertEqual((of.stream, of.line, of.col), ("stdout", 2, 8))

    def test_hashorder(self):
        r = self.res("hashorder")
        d = self.value_at(r, 13, "first")
        self.assertFalse(d.downstream)
        self.assertFalse(any(v.name == "names" for x in self.of(r, K.VALUE) for v in x.vars))
        of = r.output_fork
        self.assertEqual((of.stream, of.line, of.col), ("stdout", 1, 8))

    def test_recursion(self):
        r = self.res("recursion")
        f = self.fork(r)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 22)
        self.assertEqual((f.a.line, f.b.line), (23, 24))
        self.assertEqual(len(self.of(r, K.EXTRA_CALL)), 10)
        ta, tb, _, _ = self.traces("recursion")
        fibs = [sum(1 for fr in t.frames.values() if fr.code.qual == "fib") for t in (ta, tb)]
        self.assertEqual(fibs, [15, 67])
        self.assertEqual(sum(d.detail["calls"] for d in self.of(r, K.EXTRA_CALL)), 52)
        self.assertIn(LOW_MATCH_WARNING, r.warnings)

    def test_generator(self):
        r = self.res("generator")
        f = self.fork(r)
        self.assertIs(f.kind, K.EXTRA_ITERATION)
        self.assertEqual((f.side, f.detail["header"], f.detail["index"], f.detail["header_value"]),
                         ("b", 16, 4, "i=3"))
        consumer = [d for d in self.of(r, K.EXTRA_ITERATION) if d.detail["header"] == 24]
        self.assertEqual(len(consumer), 1)
        self.assertEqual((consumer[0].side, consumer[0].detail["index"], consumer[0].detail["header_value"]),
                         ("b", 4, "v=3"))

    def test_noise(self):
        r = self.res("noise")
        self.assertEqual(r.divergences, [])
        self.assertIsNone(r.fork)
        raw = self.res("noise", Comparator(builtin_masks=False))
        self.assertGreater(len(raw.divergences), 0)

    def test_reconverge(self):
        r = self.res("reconverge")
        f = self.fork(r)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 17)
        self.assertEqual((f.a.line, f.b.line), (18, 20))
        self.assertEqual(len(r.regions), 1)
        self.assertEqual(r.regions[0].rejoin.line, 21)
        self.assertIsNone(self.value_at(r, 25).region)

    def test_attr(self):
        r = self.res("attr")
        self.value_at(r, 26)
        paths = [v.path for d in self.of(r, K.VALUE) for v in d.vars if v.name == "entry"]
        self.assertIn("entry.expires", paths)

    def test_flaky(self):
        r = self.res("flaky")
        f = self.fork(r)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 17)
        self.assertEqual(f.b.line, 18)
        self.assertEqual(self.of(r, K.EXCEPTION), [])  # sys.exit is not an EXCEPTION
        ex = self.of(r, K.EXIT)[0]
        self.assertEqual((ex.detail["a"], ex.detail["b"]), (0, 1))


class TestReportsRender(FixtureCase):
    """The full analysis + terminal box works for every fixture."""

    def test_every_fixture_renders(self):
        from forkpoint.pipeline import analyze, run_info_from
        from forkpoint.report import term
        from forkpoint.report.model import DiffReport

        keys = sorted({k for k, _ in self._cache})
        for key in keys:
            with self.subTest(key=key):
                ta, tb, ea, eb = self.traces(key)
                rep = analyze(ta, tb, mode="run", options=Options(), run_a=run_info_from(None, None, ta, "A"),
                              run_b=run_info_from(None, None, tb, "B"))
                self.assertTrue(rep.summary.verdict)
                rep2 = DiffReport.from_json_str(rep.to_json_str())  # renders from the saved form too
                for width, ascii, color in ((80, False, False), (80, True, False), (100, False, True),
                                            (40, True, True)):
                    text = term.render(rep2, width=width, ascii=ascii, color=color, report_path="r.html")
                    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
                    lines = plain.rstrip("\n").split("\n")
                    self.assertTrue(all(len(ln) == width for ln in lines), (key, width))
                    if ascii:
                        self.assertTrue(plain.isascii(), key)
                    if not color:
                        self.assertNotIn("\x1b", text)
                if rep.divergences:
                    self.assertIn("FORK", text)
                else:
                    self.assertIn("No divergence", text)


class TestCliRun(TempDirMixin, unittest.TestCase):
    def test_forkpoint_run_branch(self):
        from forkpoint import cli

        out_dir = self.tmp / "out"
        buf = io.StringIO()
        before = sorted(os.listdir(REPO))
        cwd = os.getcwd()
        os.chdir(REPO)
        try:
            with contextlib.redirect_stdout(buf):
                code = cli.main(["run", "python tests/fixtures/fx_branch.py 5",
                                 "python tests/fixtures/fx_branch.py 15",
                                 "--no-open", "--out", str(out_dir), "--width", "80", "--ascii", "--no-color"])
        finally:
            os.chdir(cwd)
        text = buf.getvalue()
        self.assertEqual(code, 1)
        self.assertTrue((out_dir / "report.fpdiff.json").exists())
        self.assertEqual(sorted(os.listdir(REPO)), before)  # nothing left in the project root
        self.assertIn("Runs agree for 4 steps, then `x` differs; later FORK", text)  # argv differs first (D49), named (D51)
        self.assertIn("fx_branch.py:20", text)
        self.assertIn("CONTROL  A -> line 23 (else)    B -> line 21 (then)", text)
        self.assertIn("because  `x > 10` was  False (A)  vs  True (B)", text)
        self.assertIn("Rejoins at tests/fixtures/fx_branch.py:24", text)
        self.assertNotIn("\x1b", text)
        self.assertTrue(all(len(ln) == 80 for ln in text.rstrip("\n").split("\n") if ln.startswith(("|", "+"))))


if __name__ == "__main__":
    unittest.main()
