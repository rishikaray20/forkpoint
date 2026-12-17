"""forkpoint demo (stage 10), SPEC 8.4: ``forkpoint demo all --no-open``
exits 1 and writes 4 reports. The reports are also checked against the story
each example is meant to tell (the examples' READMEs): the fork, its kind
and the origin of its causal chain.

The four demos record ~10 short runs in total (a few seconds). The git demo
is skipped when git is not on PATH.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from forkpoint import cli, demo
from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K, Origin
from forkpoint.report.model import DiffReport
from tests.support import TempDirMixin, rmtree

HAVE_GIT = shutil.which("git") is not None


def _run_cli(argv) -> tuple:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class TestDemoAll(unittest.TestCase):
    """One `demo all` run shared by the assertions below."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = Path(tempfile.mkdtemp(prefix="fp-demo-"))
        cls.addClassCleanup(rmtree, cls.tmp)
        cls.cwd = os.getcwd()
        with mock.patch.dict(os.environ):
            os.environ.pop("PYTHONHASHSEED", None)
            cls.code, cls.out, cls.err = _run_cli(["demo", "all", "--no-open", "--out", str(cls.tmp / "out")])
        cls.cwd_after = os.getcwd()

    def report(self, name: str) -> DiffReport:
        path = self.tmp / "out" / name / "report.fpdiff.json"
        if name == "git" and not HAVE_GIT:
            self.skipTest("git not on PATH")
        self.assertTrue(path.is_file(), f"{path} missing\nstdout:\n{self.out}\nstderr:\n{self.err}")
        return DiffReport.load(path)

    def test_exit_code_and_four_reports(self):
        self.assertEqual(self.code, 1, self.err)
        names = ["flaky", "race", "invoice"] + (["git"] if HAVE_GIT else [])
        for name in names:
            d = self.tmp / "out" / name
            self.assertTrue((d / "report.fpdiff.json").is_file(), name)
            self.assertTrue((d / "report.html").is_file(), name)
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir()), sorted(names))

    def test_cwd_restored_and_nothing_left_behind(self):
        self.assertEqual(self.cwd_after, self.cwd)
        for sub in ("dedupe", "race_cache", "invoice", "regression"):
            self.assertFalse((demo.EXAMPLES_DIR / sub / ".forkpoint").exists(), sub)

    def test_terminal_output(self):
        for i, name in enumerate(demo.DEMOS, 1):
            if name == "git" and not HAVE_GIT:
                continue
            self.assertIn(f"forkpoint demo {i}/4", self.out.replace("━━ ", "").replace("== ", ""))
        self.assertIn("Causal chain", self.out)
        self.assertIn("ORIGIN:", self.out)
        self.assertIn("forkpoint demo: ", self.out)  # the summary after `all`
        self.assertNotIn("Traceback", self.out + self.err)

    def test_flaky_dedupe_story(self):
        rep = self.report("flaky")
        self.assertEqual(rep.mode, "flaky")
        self.assertEqual((rep.runs["A"].exit, rep.runs["B"].exit), (0, 1))
        self.assertNotEqual(rep.runs["A"].seed, rep.runs["B"].seed)
        fork = rep.fork
        self.assertIs(fork.kind, K.CONTROL)
        self.assertEqual((fork.a.file, fork.a.qual), ("run_report.py", "main"))
        chain = rep.chains["fork"]
        self.assertFalse(chain.truncated)
        self.assertIs(chain.origin.origin, Origin.SET_ORDER)
        self.assertEqual(chain.origin.file, "dedupe.py")
        self.assertEqual(chain.origin.detail.get("typetag"), "set")
        self.assertIn("name = pick_canonical(spellings)", [s.note for s in chain.steps])
        self.assertEqual(rep.summary.root["origin"], "SET_ORDER")
        self.assertIn("Acme Corp", rep.output.stdout.B)

    def test_race_story(self):
        rep = self.report("race")
        self.assertEqual(rep.mode, "flaky")
        self.assertEqual((rep.runs["A"].env.get("FORKPOINT_RUN_INDEX"), rep.runs["B"].env.get("FORKPOINT_RUN_INDEX")),
                         ("1", "2"))  # deterministic: run 2 is the first slow run
        fork = rep.fork
        self.assertIs(fork.kind, K.CONTROL)
        self.assertEqual((fork.a.file, fork.a.qual), ("race_cache.py", "cached_price"))
        self.assertEqual(fork.detail["cond"], {"a": True, "b": False})
        origin = rep.chains["fork"].origin
        self.assertIs(origin.origin, Origin.TIME)
        self.assertEqual(origin.detail.get("call"), "time.time")

    def test_invoice_story(self):
        rep = self.report("invoice")
        self.assertEqual(rep.mode, "run")
        fork = rep.fork
        self.assertIs(fork.kind, K.CONTROL)
        self.assertEqual((fork.a.file, fork.a.qual), ("rates.py", "shipping_cost"))
        self.assertEqual(fork.detail["taken"], {"a": "then", "b": "else"})
        chain = rep.chains["fork"]
        self.assertIn(("region", "'EU'", "'EU '"), [(s.var, s.a, s.b) for s in chain.steps])
        o = chain.origin
        self.assertIs(o.origin, Origin.INPUT)
        self.assertEqual(o.detail["source"], "data/bad.csv")
        self.assertEqual(o.detail["a_source"], "data/ok.csv")
        self.assertEqual(o.detail["source_line"], 4)  # header row + 3rd shipment
        self.assertEqual(o.label, "read from data/ok.csv (A) vs data/bad.csv (B), line 4")
        self.assertEqual(rep.summary.output_fork["line"], 6)
        self.assertIn("EU␠", self.out)  # visible whitespace in the terminal report

    def test_git_story(self):
        rep = self.report("git")
        self.assertEqual(rep.mode, "git")
        self.assertEqual((rep.runs["A"].exit, rep.runs["B"].exit), (0, 1))
        fork = rep.fork
        self.assertIs(fork.kind, K.EXTRA_ITERATION)
        self.assertEqual(fork.side, "a")
        self.assertEqual((fork.a.file, fork.a.line), ("totals.py", 6))
        self.assertEqual(fork.detail["header_value"], "i=0")
        self.assertEqual(fork.detail["index"], 1)
        self.assertNotIn("CONTROL", rep.summary.counts)  # the 4-line shift causes no CONTROL
        o = rep.chains["fork"].origin
        self.assertIs(o.origin, Origin.CODE)
        self.assertIn("range(1, len(amounts))", o.label)
        self.assertIn("range(0, len(amounts))", o.label)
        self.assertEqual((o.line, o.b_line), (6, 10))


class TestDemoUnits(TempDirMixin, unittest.TestCase):
    def test_unknown_demo_is_a_usage_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(demo.main("nope", Options(out=str(self.tmp))), 2)
        self.assertIn("unknown demo", err.getvalue())
        code, _out, _err = _run_cli(["demo", "nope"])
        self.assertEqual(code, 2)

    def test_examples_present(self):
        ex = demo.examples_dir()
        self.assertEqual(ex, demo.EXAMPLES_DIR)
        for rel in ("dedupe/run_report.py", "dedupe/dedupe.py", "dedupe/report.py", "dedupe/companies.txt",
                    "race_cache/race_cache.py", "invoice/invoice.py", "invoice/rates.py", "invoice/data/ok.csv",
                    "invoice/data/bad.csv", "regression/make_repo.py"):
            self.assertTrue((ex / rel).is_file(), rel)

    def test_bad_csv_differs_only_by_the_trailing_space(self):
        ok = (demo.EXAMPLES_DIR / "invoice" / "data" / "ok.csv").read_text(encoding="utf-8").splitlines()
        bad = (demo.EXAMPLES_DIR / "invoice" / "data" / "bad.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ok), len(bad))
        diff = [i + 1 for i, (x, y) in enumerate(zip(ok, bad)) if x != y]
        self.assertEqual(diff, [4])
        self.assertEqual(bad[3], ok[3].replace(",EU,", ",EU ,"))

    def test_missing_examples_exit_3(self):
        err = io.StringIO()
        with mock.patch.object(demo, "examples_dir", return_value=None), contextlib.redirect_stderr(err):
            self.assertEqual(demo.main("invoice", Options(out=str(self.tmp))), 3)
        self.assertIn("examples were not found", err.getvalue())

    def test_options_not_mutated_and_out_dirs(self):
        seen = []

        def fake(_ex, opts):
            seen.append(opts)
            return 1

        opts = Options(out=str(self.tmp / "base"), root="somewhere", quiet=True)
        before = dataclasses.asdict(opts)
        with mock.patch.dict(demo._RUNNERS, {n: fake for n in demo.DEMOS}), \
                mock.patch("shutil.which", return_value="git"):
            self.assertEqual(demo.main("all", opts), 1)
        self.assertEqual(dataclasses.asdict(opts), before)
        self.assertEqual([Path(o.out) for o in seen], [(self.tmp / "base").resolve() / n for n in demo.DEMOS])
        self.assertTrue(all(o.root is None for o in seen))

    def test_exit_code_priority(self):
        codes = iter([1, 3, 0, 1])
        with mock.patch.dict(demo._RUNNERS, {n: (lambda _e, _o: next(codes)) for n in demo.DEMOS}), \
                mock.patch("shutil.which", return_value="git"):
            self.assertEqual(demo.main("all", Options(out=str(self.tmp), quiet=True)), 3)
        with mock.patch.dict(demo._RUNNERS, {n: (lambda _e, _o: 0) for n in demo.DEMOS}), \
                mock.patch("shutil.which", return_value="git"):
            self.assertEqual(demo.main("all", Options(out=str(self.tmp), quiet=True)), 0)

    def test_git_skipped_in_all_without_git(self):
        ran = []
        err = io.StringIO()
        with mock.patch.dict(demo._RUNNERS, {n: (lambda _e, _o, n=n: ran.append(n) or 1) for n in demo.DEMOS}), \
                mock.patch("shutil.which", return_value=None), contextlib.redirect_stderr(err):
            self.assertEqual(demo.main("all", Options(out=str(self.tmp), quiet=True)), 1)
        self.assertEqual(ran, ["flaky", "race", "invoice"])
        self.assertIn("skipping the git demo", err.getvalue())

    def test_user_hashseed_is_ignored_by_the_dedupe_demo(self):
        seen = {}

        def fake_flaky(cmd, opts):
            seen["seed"] = os.environ.get("PYTHONHASHSEED")
            seen["cwd"] = Path.cwd()
            return 1

        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PYTHONHASHSEED": "7"}), \
                mock.patch("forkpoint.modes.flaky.main", side_effect=fake_flaky), contextlib.redirect_stderr(err):
            self.assertEqual(demo.main("flaky", Options(out=str(self.tmp), quiet=True)), 1)
            self.assertEqual(os.environ.get("PYTHONHASHSEED"), "7")
        self.assertIsNone(seen["seed"])
        self.assertEqual(seen["cwd"].resolve(), (demo.EXAMPLES_DIR / "dedupe").resolve())
        self.assertIn("ignoring PYTHONHASHSEED=7", err.getvalue())


@unittest.skipUnless(HAVE_GIT, "git not on PATH")
class TestMakeRepo(TempDirMixin, unittest.TestCase):
    def test_two_deterministic_commits(self):
        mod = demo._load_make_repo(demo.EXAMPLES_DIR)
        shas = []
        for name in ("one", "two"):
            repo = mod.make_repo(self.tmp / name)
            log = subprocess.run(["git", "log", "--format=%H %s"], cwd=repo, capture_output=True, text=True,
                                 check=True).stdout.splitlines()
            self.assertEqual([x.split(" ", 1)[1] for x in log], ["Skip header row in subtotal", "Add invoice totals"])
            shas.append(log)
        self.assertEqual(shas[0], shas[1])  # same shas on every machine / run
        # HEAD passes at HEAD~1 and fails at HEAD
        repo = self.tmp / "one"
        head = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_totals"], cwd=repo,
                              capture_output=True, text=True)
        self.assertEqual(head.returncode, 1)
        subprocess.run(["git", "checkout", "-q", "HEAD~1"], cwd=repo, check=True, capture_output=True)
        prev = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_totals"], cwd=repo,
                              capture_output=True, text=True)
        self.assertEqual(prev.returncode, 0, prev.stderr)

    def test_refuses_non_empty_dest(self):
        mod = demo._load_make_repo(demo.EXAMPLES_DIR)
        (self.tmp / "x").mkdir()
        (self.tmp / "x" / "f").write_text("", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            mod.make_repo(self.tmp / "x")


if __name__ == "__main__":
    unittest.main()
