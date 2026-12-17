"""modes/runner.py: Windows command splitting and interpreter-version notices
(review findings 43, 62, 79).

* ``split_windows`` follows CommandLineToArgvW: ``--name="a b"`` is one
  argument ``--name=a b``; backslash-escaped quotes; ``""`` inside quotes.
  A word starting with ``'`` is single-quoted (PowerShell style).
* ``rewrite_notice``: replacing ``py -3.12`` / ``python3.12`` by
  forkpoint's own interpreter of another version is reported as a warning
  (with the --no-rewrite hint) instead of silently comparing the wrong
  interpreter.
"""

from __future__ import annotations

import os
import sys
import unittest

from forkpoint.config import Options
from forkpoint.modes import runner
from forkpoint.modes.runner import record_run, rewrite_notice, rewrite_python, split_command, split_windows
from tests.support import TempDirMixin

CASES = [
    ('python t.py --name="a b"', ["python", "t.py", "--name=a b"]),
    ('python t.py "it\'s" "x\\"y"', ["python", "t.py", "it's", 'x"y']),
    ('C:\\dir\\x.py a\\\\"b c"', ["C:\\dir\\x.py", "a\\b c"]),
    ('x "" y', ["x", "", "y"]),
    ('"a""b c"', ['a"b c']),
    ("a\\b\\ c", ["a\\b\\", "c"]),
    ('"C:\\Program Files\\py.exe" -c 1', ["C:\\Program Files\\py.exe", "-c", "1"]),
    ("  spaced \t out  ", ["spaced", "out"]),
]


class TestSplitWindows(unittest.TestCase):
    def test_commandline_to_argv_rules(self):
        for text, want in CASES:
            with self.subTest(text=text):
                self.assertEqual(split_windows(text), want)

    def test_single_quoted_words(self):
        self.assertEqual(split_windows("python 'my file.py' a"), ["python", "my file.py", "a"])
        self.assertEqual(split_windows("a 'it''s' b's"), ["a", "it's", "b's"])
        self.assertEqual(split_windows("a 'open"), ["a", "'open"])

    @unittest.skipUnless(os.name == "nt", "Windows command-line parsing")
    def test_matches_what_a_python_program_receives(self):
        """The reference: the argv python.exe's C runtime builds from the raw
        command line, i.e. what the program gets when the text is typed in cmd."""
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        from tests.support import rmtree

        tmp = Path(tempfile.mkdtemp(prefix="fp-t-"))
        self.addCleanup(rmtree, tmp)
        script = tmp / "argv.py"
        script.write_text("import sys, json\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        for text, _want in CASES:
            line = subprocess.list2cmdline([sys.executable, str(script)]) + " " + text
            out = subprocess.run(line, capture_output=True, text=True, check=True).stdout
            with self.subTest(text=text):
                self.assertEqual(split_windows(text), json.loads(out))

    def test_split_command_uses_platform_rules(self):
        if os.name == "nt":
            self.assertEqual(split_command('python x.py --name="a b"'), ["python", "x.py", "--name=a b"])
        else:
            self.assertEqual(split_command("python x.py --name='a b'"), ["python", "x.py", "--name=a b"])


class TestArgvEndToEnd(TempDirMixin, unittest.TestCase):
    def test_program_receives_the_typed_arguments(self):
        (self.tmp / "a.py").write_text("import sys\nprint(sys.argv[1:])\n", encoding="utf-8")
        q = '"' if os.name == "nt" else "'"
        cmd = split_command(f"python a.py --name={q}a b{q} plain")
        res = record_run(cmd, Options(timeout=120), self.tmp / "run", cwd=self.tmp, root=str(self.tmp))
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "['--name=a b', 'plain']")


class TestRewriteNotice(unittest.TestCase):
    HAVE = f"{sys.version_info[0]}.{sys.version_info[1]}"

    def notice(self, cmd):
        return rewrite_notice(cmd, rewrite_python(cmd))

    def test_other_version_is_reported(self):
        for cmd in (["py", "-3.1", "e.py"], ["py", "-V:Astral/CPython3.1.16", "e.py"], ["python3.1", "e.py"]):
            with self.subTest(cmd=cmd):
                msg = self.notice(cmd)
                self.assertIsNotNone(msg)
                self.assertIn("--no-rewrite", msg)
                self.assertIn(f"Python {self.HAVE}", msg)

    def test_same_or_unspecified_version_is_silent(self):
        for cmd in (["python", "e.py"], ["py", "e.py"], ["py", f"-{self.HAVE}", "e.py"],
                    ["py", f"-{sys.version_info[0]}", "e.py"], [f"python{self.HAVE}", "e.py"],
                    [sys.executable, "e.py"], ["node", "x.js"]):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.notice(cmd))

    def test_record_run_warns(self):
        import tempfile
        from pathlib import Path

        from tests.support import rmtree

        tmp = Path(tempfile.mkdtemp(prefix="fp-t-"))
        self.addCleanup(rmtree, tmp)
        res = record_run(["python3.1", "-c", "pass"], Options(timeout=120), tmp / "run", cwd=tmp, root=str(tmp))
        self.assertTrue(any("python3.1" in w and "--no-rewrite" in w for w in res.warnings), res.warnings)
        self.assertIs(runner.rewrite_notice, rewrite_notice)


if __name__ == "__main__":
    unittest.main()
