"""explain.py --redact (review finding 61): no runtime value, comment text or
user path leaves the machine.

* The verdict and narrative are regenerated from type shapes ("`pin` is
  <int> (A) vs <int> (B)"), and any value display still in free text is
  scrubbed, so they agree with the redacted ``vars`` of the same payload.
* Comments in source snippets become ``# <comment>``.
* Script and argument paths inside the run's root/cwd are made relative
  (also without --redact: the digest never carries the cwd); a script
  outside them keeps only its file name with --redact.
"""

from __future__ import annotations

import os
import sys
import unittest

from forkpoint import explain, pipeline
from forkpoint.config import Options
from forkpoint.report.model import DiffReport
from tests.support import TempDirMixin

APP = """\
import sys
# admin password is CommentSecret99
pin = 48213907 + int(sys.argv[1])
if pin > 48213907:
    print('PIN', pin)
else:
    print('no')
"""


class TestRedactEndToEnd(TempDirMixin, unittest.TestCase):
    def make_report(self) -> DiffReport:
        (self.tmp / "app2.py").write_text(APP, encoding="utf-8")
        script = str(self.tmp / "app2.py")
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)
        code = pipeline.run_mode([sys.executable, script, "0"], [sys.executable, script, "1"],
                                 Options(quiet=True, no_open=True, out=str(self.tmp / "rep"), timeout=120))
        self.assertEqual(code, 1)
        return DiffReport.load(self.tmp / "rep" / "report.fpdiff.json")

    def test_redacted_payload_carries_no_runtime_value(self):
        rep = self.make_report()
        self.assertIn("48213908", " ".join([rep.summary.verdict] + list(rep.summary.narrative)))  # the leak source
        p = explain.build_payload(rep, redact=True)
        text = explain.payload_text(p)
        self.assertNotIn("48213908", text)  # B's runtime value (not in the source)
        self.assertNotIn("CommentSecret99", text)
        self.assertNotIn(str(self.tmp.name), text)
        self.assertNotIn(os.path.expanduser("~").replace("\\", "/").split("/")[-1] + "/", text.replace("\\\\", "/"))
        prose = " ".join([p["verdict"]] + p["narrative"])
        self.assertIn("<int>", prose)
        self.assertEqual(p["runs"]["A"]["cmd"], ["python.exe" if os.name == "nt" else os.path.basename(
            sys.executable), "app2.py", "<arg>"])
        self.assertIn("# <comment>", p["sources"][0]["text"])

    def test_plain_payload_has_no_cwd(self):
        rep = self.make_report()
        p = explain.build_payload(rep, redact=False)
        self.assertEqual(p["runs"]["B"]["cmd"][1:], ["app2.py", "1"])
        self.assertNotIn(str(self.tmp.name), explain.payload_text(p))


class TestHelpers(unittest.TestCase):
    def test_scrub_values(self):
        vals = ["48213907", "'secret'", "secret"]
        self.assertEqual(explain.scrub_values("x is 48213907 at a.py:12, 'secret'", vals),
                         "x is <int> at a.py:12, <str len=6>")
        self.assertEqual(explain.scrub_values("x148213907 and v48213907", vals), "x148213907 and v48213907")

    def test_cmd_paths(self):
        bases = ["C:/proj", None]
        self.assertEqual(explain._cmd(["C:/py/python.exe", "C:/proj/sub/x.py", "C:/proj/data.csv"], False, bases),
                         ["python.exe", "sub/x.py", "data.csv"])
        self.assertEqual(explain._cmd(["python", "D:/elsewhere/x.py", "--k=v"], True, bases),
                         ["python", "x.py", "--k=<value>"])

    def test_cmd_env_prefix(self):
        cmd = ["TOKEN=s3cret", "MODE=fast", "python", "app.py", "--key=abc", "data.csv"]
        self.assertEqual(explain._cmd(cmd, True, ["C:/proj", None]),
                         ["TOKEN=<value>", "MODE=<value>", "python", "app.py", "--key=<value>", "<arg>"])
        plain = explain._cmd(cmd, False, ["C:/proj", None])
        self.assertEqual(plain[:3], ["TOKEN=s3cret", "MODE=fast", "python"])


class TestRelArgThroughSymlink(TempDirMixin, unittest.TestCase):
    """The run's root and cwd are real paths; the command may name the script
    through a symlink (on macOS every temp path does: /var -> /private/var)."""

    def test_symlinked_argument_is_made_relative(self):
        real = self.tmp.resolve() / "proj"
        (real / "sub").mkdir(parents=True)
        (real / "sub" / "app.py").write_text("", encoding="utf-8")
        link = self.tmp / "link"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        arg = str(link / "sub" / "app.py")
        self.assertEqual(explain._rel_arg(arg, [str(real), None]), "sub/app.py")
        # and the other way round: a symlinked base, a real argument
        self.assertEqual(explain._rel_arg(str(real / "sub" / "app.py"), [str(link)]), "sub/app.py")
        # outside every base: unchanged
        self.assertEqual(explain._rel_arg(arg, [str(self.tmp / "other")]), arg)


if __name__ == "__main__":
    unittest.main()
