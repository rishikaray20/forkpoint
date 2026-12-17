"""Regression tests for recorder / runner findings: exit codes, path
canonicalisation, variable cap, robustness against hostile __repr__, frame
release on truncation, tool ids, threads=all attribution, crash-safe flushing,
stdio tap transparency, module preloading, runner argument handling."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from tests.support import TempDirMixin

from forkpoint.config import Options
from forkpoint.modes.runner import RecordingError, RunResult, record_run, select_process
from forkpoint.tracefile.reader import read_trace


class _Proj(TempDirMixin):
    def write(self, name: str, src: str) -> Path:
        p = self.tmp / "proj" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src), encoding="utf-8")
        return p

    def rec(self, *args: str, options: Options | None = None, cwd: Path | None = None, label: str = "r"):
        proj = cwd or (self.tmp / "proj")
        res = record_run([sys.executable, *args], options or Options(timeout=120), self.tmp / label, cwd=proj)
        return res

    def trace(self, res):
        return read_trace(select_process(res).path)

    def events(self, res):
        with open(select_process(res).path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.startswith("[")]


class TestExitCodes(_Proj, unittest.TestCase):
    def check(self, name: str, src: str, *args: str, expect: int, options: Options | None = None):
        self.write(name, src)
        res = self.rec(*args, options=options, label=name.replace(".", "_"))
        self.assertEqual(res.exit_code, expect, res.stderr)
        t = self.trace(res)
        self.assertEqual(t.footer.get("exit"), expect, t.footer)
        self.assertIs(type(t.footer.get("exit")), int)
        return t

    def test_reraised_system_exit(self):
        self.check("a.py", """\
            import sys
            def main():
                sys.exit(2)
            try:
                main()
            except SystemExit:
                print("caught")
                raise
            """, "a.py", expect=2)

    def test_exit_through_finally(self):
        self.check("b.py", """\
            import sys
            try:
                sys.exit(4)
            finally:
                print()
            """, "b.py", expect=4)

    def test_handled_system_exit_is_forgotten(self):
        self.check("c.py", """\
            import sys
            try:
                sys.exit(3)
            except SystemExit:
                pass
            """, "c.py", expect=0)

    def test_bool_exit_code(self):
        self.check("d.py", "import sys\nsys.exit(True)\n", "d.py", expect=1)

    def test_main_package_with_user_excepthook(self):
        self.write("pkg/__init__.py", "X = 1\n")
        self.write("pkg/__main__.py", """\
            import sys
            def hook(t, v, tb):
                raise ValueError("hook")
            sys.excepthook = hook
            raise RuntimeError("boom")
            """)
        res = self.rec("-m", "pkg", label="pkg")
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(self.trace(res).footer.get("exit"), 1)

    def test_exit_code_survives_truncation(self):
        t = self.check("e.py", """\
            import sys
            acc = 0
            for i in range(100):
                acc += i
            sys.exit(9)
            """, "e.py", expect=9, options=Options(timeout=120, max_steps=50))
        self.assertTrue(t.truncated)

    def test_no_spurious_handled_before_unwind(self):
        self.write("f.py", """\
            def f():
                try:
                    raise ValueError("x")
                except ValueError:
                    raise
            try:
                f()
            except ValueError:
                pass
            """)
        evs = self.events(self.rec("f.py", label="f"))
        kinds = [e[0] for e in evs if e[0] in "XHU" and e[1] == 2]
        # X (raise), H (the except clause), U -- no implicit-cleanup H right before U
        self.assertEqual(kinds, ["X", "H", "U"])


class TestPaths(_Proj, unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_cwd_through_junction_is_recorded(self):
        self.write("m2.py", "def f(x):\n    y = x + 1\n    return y\nprint(1, f(1))\n")
        link = self.tmp / "projlink"
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.tmp / "proj")],
                           capture_output=True, text=True)
        if r.returncode != 0:
            self.skipTest("cannot create a junction: " + r.stdout + r.stderr)
        try:
            res = self.rec("m2.py", cwd=link, label="j")
            t = self.trace(res)
            self.assertGreater(t.n_steps, 0)
            self.assertEqual({c.file for c in t.codes.values()}, {"m2.py"})
            self.assertEqual(res.warnings, [])
        finally:
            os.rmdir(link)

    def test_symlinked_root_matches_real_files(self):
        from forkpoint.record.filters import CodeFilter

        self.write("m.py", "x = 1\n")
        real = self.tmp / "proj"
        link = self.tmp / "plink"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt":
                self.skipTest("symlinks unavailable")
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], capture_output=True)
            if r.returncode != 0:
                self.skipTest("cannot create a link")
        try:
            for root, fname in ((real, link / "m.py"), (link, real / "m.py")):
                f = CodeFilter(str(root))
                self.assertTrue(f.is_user(str(fname)), (root, fname))
                self.assertEqual(f.relpath(str(fname)), "m.py")
        finally:
            if link.is_symlink():
                link.unlink()
            else:
                os.rmdir(link)

    def test_zero_steps_warns(self):
        self.write("m.py", "print('hi')\n")
        other = self.tmp / "elsewhere"
        other.mkdir()
        res = record_run([sys.executable, "m.py"], Options(timeout=120, root=str(other)), self.tmp / "z",
                         cwd=self.tmp / "proj")
        self.assertEqual(len(res.processes), 1)
        self.assertTrue(any("0 steps" in w for w in res.warnings), res.warnings)

    def test_relative_run_dir(self):
        self.write("m.py", "x = 1\n")
        old = os.getcwd()
        os.chdir(self.tmp)
        try:
            res = record_run([sys.executable, "m.py"], Options(timeout=120), "rel_run", cwd=self.tmp / "proj")
        finally:
            os.chdir(old)
        self.assertEqual(len(res.processes), 1)
        self.assertTrue(Path(res.run_dir).is_absolute())
        self.assertFalse((self.tmp / "proj" / "rel_run").exists())

    def test_invalid_process_regex(self):
        r = RunResult(cmd=["x"], original_cmd=["x"], cwd=".", root=".", run_dir=".")
        from forkpoint.modes.runner import ProcessTrace

        r.processes = [ProcessTrace(ordinal=0, pid=1, path="p", argv=["a"])]
        with self.assertRaises(RecordingError):
            select_process(r, "(")


class TestRecorderBehaviour(_Proj, unittest.TestCase):
    def test_var_cap_prefers_data_and_marks_frame(self):
        lines = ["import os, sys, json, math, string"]
        lines += [f"def helper{i}(x):\n    return x + {i}\n" for i in range(70)]
        lines += [f"v{i} = {i}" for i in range(70)]
        lines += ["result = helper3(1)", "print(result)"]
        self.write("many.py", "\n".join(lines) + "\n")
        res = self.rec("many.py", options=Options(timeout=120, max_vars=64), label="many")
        t = self.trace(res)
        root = t.frames[t.roots[0]]
        self.assertTrue(root.vars_capped)
        names = set()
        for s in root.steps:
            names.update(s.delta)
        self.assertIn("helper69", names)  # defs do not count against the cap
        self.assertIn("v0", names)
        self.assertNotIn("result", names)  # beyond the cap: never recorded ...
        self.assertNotIn("v69", names)

    def test_cap_skipped_name_never_appears_later(self):
        self.write("cap.py", """\
            def f():
                a = 1
                b = 2
                c = 3
                del a
                d = 4
                return d
            f()
            """)
        res = self.rec("cap.py", options=Options(timeout=120, max_vars=2), label="cap")
        t = self.trace(res)
        fr = next(fr for fr in t.frames.values() if fr.code.qual == "f")
        names = set()
        for s in fr.steps:
            names.update(s.delta)
        self.assertTrue(fr.vars_capped)
        # deleting 'a' frees a slot: the skipped 'c' must not show up later as a spurious write
        # (a name first seen after the deletion, 'd', may take the slot)
        self.assertNotIn("c", names)
        self.assertIn("d", names)

    def test_hostile_repr_base_exceptions(self):
        self.write("h.py", """\
            class ExitRepr:
                def __repr__(self):
                    raise SystemExit(7)
            class Mutating:
                def __init__(self):
                    self.n = 0
                def __repr__(self):
                    self.n += 1
                    return f"Mutating({self.n})"
            m = Mutating()
            x = ExitRepr()
            for i in range(5):
                y = i
            print("survived", m.n)
            """)
        res = self.rec("h.py", label="h")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("survived", res.stdout)
        n = int(res.stdout.split()[-1])
        self.assertLessEqual(n, 2)  # repr runs once per real change, not once per line

    def test_truncation_releases_frames(self):
        self.write("t.py", """\
            class Res:
                def __del__(self):
                    print("Res finalized")
            def work():
                r = Res()
                for i in range(50):
                    pass
                return 1
            work()
            print("after work returned")
            """)
        res = self.rec("t.py", options=Options(timeout=120, max_steps=20), label="t")
        self.assertEqual(res.stdout.splitlines(), ["Res finalized", "after work returned"])

    def test_debugger_slot_left_free(self):
        self.write("tool.py", """\
            import sys
            sys.monitoring.use_tool_id(sys.monitoring.DEBUGGER_ID, "mydebugger")
            print("got debugger slot")
            """)
        res = self.rec("tool.py", label="tool")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertNotEqual(self.trace(res).header.get("tool"), 0)

    def test_threads_all_attribution(self):
        self.write("thr.py", """\
            import sys, threading
            sys.setswitchinterval(1e-6)
            def worker(k):
                acc = 0
                for i in range(200):
                    acc += i * k
                return acc
            ts = [threading.Thread(target=worker, args=(k,)) for k in range(3)]
            for t in ts:
                t.start()
            x = 0
            for i in range(200):
                x += i
            for t in ts:
                t.join()
            """)
        res = self.rec("thr.py", options=Options(timeout=120, threads="all"), label="thr")
        cur, owner, bad, prev_t = 0, {}, 0, False
        for ev in self.events(res):
            if ev[0] == "T":
                self.assertFalse(prev_t, "back-to-back T events")
                cur, prev_t = ev[1], True
                continue
            prev_t = False
            if ev[0] == "C":
                owner[ev[1]] = cur
                if ev[2] and owner.get(ev[2]) != cur:
                    bad += 1
            elif ev[0] in ("L", "R", "Y", "X", "H", "U", "Z") and owner.get(ev[1], cur) != cur:
                bad += 1
        self.assertEqual(bad, 0)
        self.assertEqual(sorted(set(owner.values())), [0, 1, 2, 3])
        t = self.trace(res)
        self.assertEqual(t.footer.get("errors"), 0)

    def test_hard_exit_keeps_flushed_output(self):
        self.write("x.py", "import os\nprint('bye', flush=True)\nos._exit(11)\n")
        res = self.rec("x.py", label="x")
        self.assertEqual(res.exit_code, 11)
        t = self.trace(res)
        # round 3: os._exit is wrapped, the recorder writes its buffer and the footer first
        self.assertTrue(t.complete)
        self.assertEqual(t.exit_code, 11)
        self.assertEqual(t.stdout, "bye\n")
        self.assertGreater(t.n_steps, 0)

    def test_stdout_tap_is_transparent(self):
        self.write("o.py", """\
            import io, sys
            print(isinstance(sys.stdout, io.TextIOBase), type(sys.stdout).__name__,
                  sys.stdout is sys.__stdout__, isinstance(sys.stderr, io.TextIOBase))
            """)
        res = self.rec("o.py", label="o")
        self.assertEqual(res.stdout.split(), ["True", "TextIOWrapper", "True", "True"])
        self.assertEqual(self.trace(res).stdout, res.stdout)

    def test_few_modules_preloaded(self):
        self.write("mods.py", "import sys\nprint(sorted(sys.modules))\n")
        plain = set(ast.literal_eval(subprocess.run([sys.executable, "mods.py"], cwd=self.tmp / "proj",
                                                    capture_output=True, text=True).stdout))
        res = self.rec("mods.py", label="mods")
        extra = set(ast.literal_eval(res.stdout)) - plain
        extra = {m for m in extra if not m.startswith(("forkpoint", "_forkpoint_rec"))} - {"sitecustomize"}
        for heavy in ("threading", "typing", "re", "json", "gzip", "hashlib", "platform", "importlib.util",
                      "sysconfig", "fnmatch", "collections"):
            self.assertNotIn(heavy, extra)
        self.assertLessEqual(len(extra), 8, sorted(extra))


if __name__ == "__main__":
    unittest.main()
