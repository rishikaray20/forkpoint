"""modes/flaky.py without a pass/fail pair (review finding 67).

* No run executed any code under the project root (a mistyped script name):
  the hunt stops after two such runs and exits 3 with "nothing to compare"
  and the child's own error, like ``run`` and ``git``.
* Every run failed ("never passed"): exit 3 plus the first failing run's
  exit code and last stderr lines (the command is broken, not flaky).
* "never failed" still exits 0.
"""

from __future__ import annotations

import json
import sys
import unittest
from unittest import mock

from forkpoint.config import Options
from forkpoint.modes import flaky
from forkpoint.modes.flaky import FlakyResult, FlakyRun
from tests.support import TempDirMixin
from tests.test_flaky import cli_run, rr


def frun(index, outcome, steps):
    return FlakyRun(index, rr(0 if outcome == "pass" else 2, stderr=f"boom {index}\n"), outcome, None, steps=steps)


class TestHopeless(unittest.TestCase):
    def test_runs_without_steps_are_hopeless(self):
        self.assertFalse(flaky._hopeless(FlakyResult(runs=[frun(1, "fail", 0)])))
        self.assertTrue(flaky._hopeless(FlakyResult(runs=[frun(1, "fail", 0), frun(2, "fail", 0)])))
        self.assertTrue(flaky._hopeless(FlakyResult(runs=[frun(1, "pass", 0), frun(2, "fail", 0)])))
        self.assertFalse(flaky._hopeless(FlakyResult(runs=[frun(1, "fail", 0), frun(2, "fail", 5)])))

    def test_no_pair_exit_codes(self):
        o = Options(quiet=True)
        with mock.patch.object(flaky, "_err"):
            self.assertEqual(flaky._no_pair(FlakyResult(runs=[frun(1, "fail", 0), frun(2, "fail", 0)]), o), 3)
            self.assertEqual(flaky._no_pair(FlakyResult(runs=[frun(1, "fail", 4), frun(2, "fail", 4)]), o), 3)
            self.assertEqual(flaky._no_pair(FlakyResult(runs=[frun(1, "pass", 4), frun(2, "pass", 4)]), o), 0)


class TestEndToEnd(TempDirMixin, unittest.TestCase):
    def flaky(self, script, *extra, n=5):
        return cli_run("flaky", "-n", str(n), "--no-open", "--root", str(self.tmp), "--out", str(self.tmp / "out"),
                       *extra, "--", sys.executable, str(self.tmp / script))

    def test_mistyped_script_exits_3_with_the_childs_error(self):
        code, out, err = self.flaky("missing.py")
        self.assertEqual(code, 3, err)
        self.assertIn("nothing to compare", err)
        self.assertIn("missing.py", err)
        self.assertIn("2/5", err)  # stopped after two runs that recorded nothing
        self.assertNotIn("3/5", err)
        self.assertFalse((self.tmp / "out" / "report.fpdiff.json").exists())

    def test_mistyped_script_json(self):
        code, out, err = self.flaky("missing.py", "--json")
        self.assertEqual(code, 3, err)
        data = json.loads(out)
        self.assertFalse(data["found"])
        self.assertIn("nothing to compare", data["message"])

    def test_every_run_failing_exits_3(self):
        (self.tmp / "bad.py").write_text("import sys\nx = 1\nsys.stderr.write('usage: bad.py ARG\\n')\n"
                                         "sys.exit(4)\n", encoding="utf-8")
        code, out, err = self.flaky("bad.py", n=3)
        self.assertEqual(code, 3, err)
        self.assertIn("never passed in 3 runs", err)
        self.assertIn("#1: exit 4", err)
        self.assertIn("usage: bad.py ARG", err)

    def test_never_failing_still_exits_0(self):
        (self.tmp / "ok.py").write_text("x = 1\n", encoding="utf-8")
        code, out, err = self.flaky("ok.py", n=2)
        self.assertEqual(code, 0, err)
        self.assertIn("never failed in 2 runs", err)


if __name__ == "__main__":
    unittest.main()
