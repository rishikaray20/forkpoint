"""cli.py / config.py: parser for every subcommand, option merging, doctor,
record end to end."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest

from tests.support import FIXTURES, TempDirMixin

from forkpoint import cli
from forkpoint.config import Options
from forkpoint.tracefile.reader import read_trace


class TestParser(unittest.TestCase):
    def parse(self, *argv):
        return cli.parse_args(list(argv))

    def test_all_subcommands_parse(self):
        ns = self.parse("run", "python a.py 1", "python a.py 2", "--mask", "t", "--mask", "u", "--float-tol", "1e-9")
        self.assertEqual((ns.cmd_a, ns.cmd_b, ns.mask, ns.float_tol), ("python a.py 1", "python a.py 2", ["t", "u"], 1e-9))
        ns = self.parse("record", "-o", "x.fptrace", "--", "python", "x.py", "-v")
        self.assertEqual(cli.strip_dashdash(ns.cmd), ["python", "x.py", "-v"])
        self.assertEqual(ns.output, "x.fptrace")
        ns = self.parse("diff", "a.fptrace", "b.fptrace", "--json")
        self.assertTrue(ns.json)
        ns = self.parse("flaky", "-n", "5", "--parallel", "2", "--fail-if-output", "FAIL", "--", "python", "t.py")
        self.assertEqual((ns.runs, ns.parallel, ns.fail_if_output), (5, 2, "FAIL"))
        self.assertEqual(cli.strip_dashdash(ns.cmd), ["python", "t.py"])
        ns = self.parse("git", "HEAD~1", "HEAD", "--repo", ".", "--keep-worktrees", "--", "python", "-m", "pytest")
        self.assertEqual((ns.rev_a, ns.rev_b, ns.repo, ns.keep_worktrees), ("HEAD~1", "HEAD", ".", True))
        self.assertEqual(cli.strip_dashdash(ns.cmd), ["python", "-m", "pytest"])
        ns = self.parse("view", "out", "--serve", "--port", "0")
        self.assertEqual((ns.path, ns.serve, ns.port), ("out", True, 0))
        ns = self.parse("explain", "r.fpdiff.json", "--dry-run", "--redact")
        self.assertTrue(ns.dry_run and ns.redact)
        ns = self.parse("demo")
        self.assertEqual(ns.which, "all")
        ns = self.parse("demo", "invoice", "--no-open")
        self.assertEqual(ns.which, "invoice")
        ns = self.parse("doctor")
        self.assertEqual(ns.command, "doctor")

    def test_cmd_options_after_dashdash_not_parsed(self):
        ns = self.parse("record", "--", "python", "x.py", "--json")
        self.assertIsNone(ns.json)
        self.assertEqual(cli.strip_dashdash(ns.cmd), ["python", "x.py", "--json"])

    def test_usage_errors_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["run", "only-one"]), 2)
            self.assertEqual(cli.main(["doctor", "--", "python"]), 2)
            self.assertEqual(cli.main([]), 2)
            self.assertEqual(cli.main(["bogus"]), 2)

    def test_unexpected_error_exits_3(self):
        # an unexpected exception in an entry point: one line on stderr, exit 3, no traceback
        from unittest import mock

        err = io.StringIO()
        with mock.patch("forkpoint.demo.main", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stderr(err):
            code = cli.main(["demo", "flaky", "--no-open"])
        self.assertEqual(code, 3)
        self.assertIn("error: RuntimeError: boom (rerun with -v for a traceback)", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class TestOptions(unittest.TestCase):
    def test_env_merge_and_precedence(self):
        env = {"FORKPOINT_MAX_STEPS": "10", "FORKPOINT_NO_OPEN": "1", "FORKPOINT_MASK": "a,b",
               "FORKPOINT_OUT": "child-var-ignored", "FORKPOINT_TIMEOUT": "bad"}
        o = Options.from_env(env)
        self.assertEqual(o.max_steps, 10)
        self.assertTrue(o.no_open)
        self.assertEqual(o.mask, ["a", "b"])
        self.assertIsNone(o.out)
        self.assertEqual(o.timeout, 300.0)
        ns = cli.parse_args(["run", "x", "y", "--max-steps", "20", "--mask", "c"])
        o.merge_namespace(ns)
        self.assertEqual(o.max_steps, 20)
        self.assertEqual(o.mask, ["a", "b", "c"])
        self.assertTrue(o.no_open)  # not overridden by an absent flag

    def test_recorder_opts_keys(self):
        self.assertEqual(set(Options().recorder_opts()),
                         {"max_steps", "repr_len", "max_elems", "max_depth", "max_vars", "include", "exclude",
                          "threads", "gzip"})

    def test_out_dir(self):
        import tempfile
        from pathlib import Path

        d = Path(tempfile.mkdtemp(prefix="fp-t-"))
        cwd = os.getcwd()
        os.chdir(d)
        try:
            p1 = Options().out_dir("run")
            p2 = Options().out_dir("run")
            self.assertNotEqual(p1, p2)
            self.assertEqual(p1.parent.name, ".forkpoint")
            self.assertTrue(p1.name.endswith("_run"))
        finally:
            os.chdir(cwd)
            import shutil

            shutil.rmtree(d, ignore_errors=True)


class TestCommands(TempDirMixin, unittest.TestCase):
    def test_doctor(self):
        out = io.StringIO()
        self.assertEqual(cli.doctor(Options(), out=out), 0, out.getvalue())
        self.assertIn("recorder self-test", out.getvalue())
        self.assertIn("all checks passed", out.getvalue())

    def test_record_end_to_end(self):
        dest = self.tmp / "out.fptrace"
        err = io.StringIO()
        cwd = os.getcwd()
        os.chdir(FIXTURES)
        try:
            with contextlib.redirect_stderr(err):
                code = cli.main(["record", "-o", str(dest), "--", "python", "fx_branch.py", "5"])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0, err.getvalue())
        t = read_trace(str(dest))
        self.assertTrue(t.complete)
        self.assertEqual(t.stdout, "5 is small\n")

    def test_record_gz_output(self):
        dest = self.tmp / "out.fptrace.gz"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["record", "-q", "-o", str(dest), "--root", str(FIXTURES), "--",
                             sys.executable, str(FIXTURES / "fx_branch.py"), "15"])
        self.assertEqual(code, 0, err.getvalue())
        with open(dest, "rb") as fh:
            self.assertEqual(fh.read(2), b"\x1f\x8b")
        self.assertEqual(read_trace(str(dest)).stdout, "15 is big\n")

    def test_record_missing_command(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["record", "-o", str(self.tmp / "x.fptrace")]), 2)


if __name__ == "__main__":
    unittest.main()
