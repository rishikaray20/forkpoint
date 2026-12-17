"""modes/runner.py: python-command rewrite, env injection, sitecustomize chain,
timeout + tree kill, -I hint, process selection."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path

from tests.support import FIXTURES, TempDirMixin, pid_alive

from forkpoint import cli
from forkpoint.config import Options
from forkpoint.modes.runner import (
    BOOT_DIR, PKG_PARENT, RecordingError, build_env, injection_hint, python_flags, record_run,
    rewrite_python, select_process, split_command,
)
from forkpoint.tracefile.reader import read_trace

EXE = sys.executable


class TestRewrite(unittest.TestCase):
    def test_python_names(self):
        for name in ("python", "python3", "python3.14", "python.exe", "PYTHON.EXE", "py", "py.exe"):
            self.assertEqual(rewrite_python([name, "x.py", "-v"]), [EXE, "x.py", "-v"], name)

    def test_explicit_interpreter_path_kept(self):
        for name in ("C:/Some Dir/python.exe", r"C:\proj\.venv\Scripts\python.exe", "/usr/bin/python3",
                     "./python", r".venv\Scripts\python"):
            self.assertEqual(rewrite_python([name, "app.py"]), [name, "app.py"], name)

    def test_py_launcher_version_flags_dropped(self):
        self.assertEqual(rewrite_python(["py", "-3.14", "x.py"]), [EXE, "x.py"])
        self.assertEqual(rewrite_python(["py", "-3", "-m", "pytest"]), [EXE, "-m", "pytest"])
        self.assertEqual(rewrite_python(["py", "-3.12-64", "x.py"]), [EXE, "x.py"])
        self.assertEqual(rewrite_python(["py", "-V:3.14", "x.py"]), [EXE, "x.py"])
        self.assertEqual(rewrite_python(["py", "-V:PythonCore/3.14", "-m", "pytest"]), [EXE, "-m", "pytest"])
        # a python (not py) keeps its flags
        self.assertEqual(rewrite_python(["python", "-3", "x.py"]), [EXE, "-3", "x.py"])

    def test_non_python_untouched(self):
        for cmd in (["node", "x.js"], ["pythonista", "x"], ["pytest", "-q"], []):
            self.assertEqual(rewrite_python(cmd), cmd)

    def test_split_command(self):
        if os.name == "nt":
            self.assertEqual(split_command('python "my file.py" a'), ["python", "my file.py", "a"])
        else:
            self.assertEqual(split_command("python 'my file.py' a"), ["python", "my file.py", "a"])
        self.assertEqual(split_command("python x.py 5"), ["python", "x.py", "5"])

    def test_python_flags_and_hint(self):
        self.assertEqual(python_flags(["python", "-I", "x.py"]), {"I"})
        self.assertEqual(python_flags(["python", "-Iu", "x.py"]), {"I", "u"})
        self.assertEqual(python_flags(["python", "-X", "dev", "-E", "x.py"]), {"E"})
        self.assertEqual(python_flags(["python", "x.py", "-I"]), set())
        self.assertEqual(python_flags(["node", "-I"]), set())
        self.assertIn("-I", injection_hint(["python", "-I", "x.py"]))
        self.assertIn("doctor", injection_hint(["python", "x.py"]))


class TestEnv(unittest.TestCase):
    def test_injection(self):
        base = {"PYTHONPATH": "C:/mine", "FORKPOINT_OUT": "stale", "KEEP": "1"}
        env = build_env(Options(max_steps=7), "T", "R", 4, {"PYTHONHASHSEED": "0"}, base_env=base)
        self.assertEqual(env["PYTHONPATH"], str(BOOT_DIR) + os.pathsep + "C:/mine")
        self.assertEqual(env["FORKPOINT_OUT"], "T")
        self.assertEqual(env["FORKPOINT_ROOT"], "R")
        self.assertEqual(env["FORKPOINT_PKG"], str(PKG_PARENT))
        self.assertEqual(env["FORKPOINT_RUN_INDEX"], "4")
        self.assertNotIn("PYTHONUTF8", env)  # round 2: the child's encodings are not changed
        self.assertEqual(env["PYTHONHASHSEED"], "0")
        self.assertEqual(env["KEEP"], "1")
        self.assertEqual(json.loads(env["FORKPOINT_OPTS"])["max_steps"], 7)

    def test_env_extra_pythonpath_still_prefixed_and_none_removes(self):
        env = build_env(Options(), "T", "R", 1, {"PYTHONPATH": "X", "KEEP": None}, base_env={"KEEP": "1"})
        self.assertEqual(env["PYTHONPATH"], str(BOOT_DIR) + os.pathsep + "X")
        self.assertNotIn("KEEP", env)


class TestRecordRun(TempDirMixin, unittest.TestCase):
    def write(self, name: str, text: str) -> Path:
        p = self.tmp / "proj" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_basic_run_and_outputs(self):
        res = record_run(["python", "fx_branch.py", "15"], Options(), self.tmp / "r", cwd=FIXTURES,
                         root=str(FIXTURES), run_index=7, env_extra={"PYTHONHASHSEED": "123"})
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.cmd[0], EXE)
        self.assertEqual(res.stdout.strip(), "15 is big")
        self.assertEqual(res.seed, "123")
        self.assertEqual(len(res.processes), 1)
        p = select_process(res)
        self.assertEqual(p.ordinal, 0)
        self.assertEqual(p.header["env"], {"PYTHONHASHSEED": "123", "FORKPOINT_RUN_INDEX": "7"})
        self.assertEqual(p.header["root"], str(FIXTURES).replace("\\", "/"))
        self.assertTrue(read_trace(p.path).complete)

    def test_existing_sitecustomize_is_chained(self):
        site = self.tmp / "usersite"
        site.mkdir()
        (site / "sitecustomize.py").write_text(
            "import sys\nMARK = 'user-sitecustomize-ran'\nprint('USER SITECUSTOMIZE')\n", encoding="utf-8")
        self.write("app.py", "import sitecustomize\nprint(sitecustomize.MARK)\n\ndef f():\n    return 1\n\nf()\n")
        res = record_run([EXE, "app.py"], Options(), self.tmp / "r", cwd=self.tmp / "proj",
                         env_extra={"PYTHONPATH": str(site)})
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("USER SITECUSTOMIZE", res.stdout)
        self.assertIn("user-sitecustomize-ran", res.stdout)
        self.assertEqual(len(res.processes), 1, res.stderr)
        t = read_trace(res.processes[0].path)
        self.assertIn("f", {c.qual for c in t.codes.values()})
        self.assertEqual(t.stdout, "user-sitecustomize-ran\n")

    def test_boot_dir_hidden_from_program(self):
        self.write("p.py", "import sys\nprint(any('boot' in p and 'forkpoint' in p for p in sys.path))\n"
                           "print('forkpoint' in sys.modules)\n")
        res = record_run([EXE, "p.py"], Options(), self.tmp / "r", cwd=self.tmp / "proj")
        lines = res.stdout.split()
        self.assertEqual(lines[0], "False")

    def test_timeout_kills_tree(self):
        pidfile = self.tmp / "grandchild.pid"
        self.write("sleeper.py", "import sys, time\nopen(sys.argv[1], 'w').write(str(__import__('os').getpid()))\n"
                                 "time.sleep(120)\n")
        self.write("parent.py", "import subprocess, sys, time\n"
                                "subprocess.Popen([sys.executable, 'sleeper.py', sys.argv[1]])\n"
                                "time.sleep(120)\n")
        t0 = time.monotonic()
        res = record_run([EXE, "parent.py", str(pidfile)], Options(timeout=4), self.tmp / "r",
                         cwd=self.tmp / "proj")
        self.assertTrue(res.timed_out)
        self.assertLess(time.monotonic() - t0, 60)
        for _ in range(100):  # the grandchild wrote its pid before we killed it?
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.05)
        self.assertTrue(pidfile.exists(), "grandchild never started")
        gpid = int(pidfile.read_text())
        for _ in range(100):
            if not pid_alive(gpid):
                break
            time.sleep(0.1)
        self.assertFalse(pid_alive(gpid), "grandchild survived the tree kill")
        # killed processes leave traces without footer
        self.assertGreaterEqual(len(res.processes), 1)
        self.assertFalse(read_trace(res.processes[0].path).complete)

    def test_isolated_child_gives_hint(self):
        self.write("iso.py", "print('isolated')\n")
        res = record_run([EXE, "-I", "iso.py"], Options(), self.tmp / "r", cwd=self.tmp / "proj")
        self.assertEqual(res.processes, [])
        self.assertIn("-I", res.hint)
        with self.assertRaises(RecordingError) as cm:
            select_process(res)
        self.assertIn("0 processes recorded", str(cm.exception))

    def test_isolated_child_cli_exit_3(self):
        self.write("iso.py", "print('isolated')\n")
        err = io.StringIO()
        cwd = os.getcwd()
        os.chdir(self.tmp / "proj")
        try:
            with contextlib.redirect_stderr(err):
                code = cli.main(["record", "-q", "-o", str(self.tmp / "x.fptrace"), "--", "python", "-I", "iso.py"])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 3)
        self.assertIn("0 processes recorded", err.getvalue())
        self.assertIn("-I", err.getvalue())

    def test_spawn_failure(self):
        res = record_run(["definitely-not-a-command-xyz"], Options(), self.tmp / "r")
        self.assertIsNone(res.exit_code)
        self.assertTrue(res.error)
        with self.assertRaises(RecordingError):
            select_process(res)

    def test_multiprocess_selection(self):
        self.write("child.py", "def work():\n    return 2\n\nprint('child', work())\n")
        self.write("main.py", "import subprocess, sys\n"
                              "out = subprocess.run([sys.executable, 'child.py'], capture_output=True, text=True)\n"
                              "print('main got', out.stdout.strip())\n")
        res = record_run([EXE, "main.py"], Options(), self.tmp / "r", cwd=self.tmp / "proj")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual([p.ordinal for p in res.processes], [0, 1])
        self.assertEqual(select_process(res).argv, ["main.py"])
        self.assertEqual(select_process(res, "1").argv, ["child.py"])
        self.assertEqual(select_process(res, r"child\.py").ordinal, 1)
        with self.assertRaises(RecordingError):
            select_process(res, "5")
        self.assertEqual(read_trace(select_process(res, "1").path).stdout, "child 2\n")


if __name__ == "__main__":
    unittest.main()
