"""EXCEPTION briefs say where a one-sided exception ended (classify
``detail.fate`` / ``detail.caught_in``, footer ``uncaught``).

Before: any exception that left its frame was called "uncaught: unwinds 1
frame", although an assertion in a unittest test method propagates out of the
recorded code and is caught by unittest (the run goes on and prints its
report). Now the brief distinguishes recorded code catching it, library code
catching it after it left the recorded code, and a truly uncaught exception
that ends the program with a traceback (the recorder writes the type of that
exception into the trace footer)."""

from __future__ import annotations

import os
import unittest

from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K
from forkpoint.report import narrate
from forkpoint.report import phrases as P
from forkpoint.report.termbox import brief
from tests.support import TempDirMixin
from tests.test_analysis_fixes import pair, record, render, write

PROG = """
    import sys

    def check(x):
        if x == "b":
            raise ValueError("bad input " + x)
        return x

    def work(x):
        return check(x)

    def main():
        if sys.argv[2] == "caught":
            try:
                work(sys.argv[1])
            except ValueError:
                print("recovered")
        else:
            work(sys.argv[1])
        print("done")

    main()
"""

UNITTEST = """
    import os
    import unittest

    def total(xs):
        return sum(xs)

    class T(unittest.TestCase):
        def test_total(self):
            bad = os.environ.get("FORKPOINT_RUN_INDEX") == "2"
            self.assertEqual(total([1, 2]), 4 if bad else 3)

        def test_zlater(self):
            self.assertTrue(total([]) == 0)

    if __name__ == "__main__":
        unittest.main()
"""

THREAD = """
    import sys
    import threading

    def job(x):
        if x == "b":
            raise KeyError(x)

    t = threading.Thread(target=job, args=(sys.argv[1],))
    t.start()
    t.join()
    print("joined")
"""


def exception(rep):
    exc = [d for d in rep.divergences if d.kind is K.EXCEPTION]
    assert len(exc) == 1, [d.kind for d in rep.divergences]
    return exc[0]


class TestFate(TempDirMixin, unittest.TestCase):
    def test_uncaught_ends_the_program(self):
        write(self.tmp, {"prog.py": PROG})
        rep = pair(self.tmp, ["prog.py", "a", "x"], ["prog.py", "b", "x"])
        d = exception(rep)
        self.assertEqual(d.detail["fate"], {"b": "uncaught"})
        self.assertEqual(d.detail["frames"], 4)
        self.assertEqual(brief(d).split("  ")[-1], "B raises ValueError")
        self.assertEqual(P.exc_fate(d.detail, "b"),
                         "uncaught: unwinds 4 frames and ends the program with a traceback")
        _, _, tb = record(self.tmp, ["prog.py", "b", "x"], 2, tag="u")
        self.assertEqual(tb.footer.get("uncaught"), "ValueError")

    def test_caught_by_a_recorded_caller(self):
        write(self.tmp, {"prog.py": PROG})
        rep = pair(self.tmp, ["prog.py", "a", "caught"], ["prog.py", "b", "caught"])
        d = exception(rep)
        self.assertEqual(d.detail["fate"], {"b": "caught"})
        self.assertEqual(d.detail["caught_in"], {"b": "main"})
        self.assertEqual(P.exc_fate(d.detail, "b"), "unwinds 2 frames, caught in main()")
        _, _, tb = record(self.tmp, ["prog.py", "b", "caught"], 2, tag="c")
        self.assertNotIn("uncaught", tb.footer)

    def check_library(self, cmd):
        rep = pair(self.tmp, cmd, cmd, env_b={"FORKPOINT_RUN_INDEX": "2"})
        d = exception(rep)
        self.assertEqual(d.detail["fate"], {"b": "library"})
        text = render(rep)
        self.assertIn("propagates out of the recorded code (unwinds 1 frame), caught by library code", text)
        self.assertNotIn("uncaught", text)
        self.assertIn("which propagates out of the recorded code (unwinding 1 frame) and is caught by library code",
                      narrate.verdict(rep))
        return rep

    def test_assertion_caught_by_unittest_main(self):
        write(self.tmp, {"test_x.py": UNITTEST})
        self.check_library(["test_x.py"])

    def test_assertion_caught_by_python_m_unittest(self):
        write(self.tmp, {"test_x.py": UNITTEST})
        self.check_library(["-m", "unittest", "test_x"])

    def test_thread_target(self):
        write(self.tmp, {"th.py": THREAD})
        rep = pair(self.tmp, ["th.py", "a"], ["th.py", "b"], options=Options(timeout=120, threads="all"))
        d = exception(rep)
        self.assertEqual(d.detail["fate"], {"b": "library"})  # threading's runner prints it, the program goes on

    def test_settrace_recorder_writes_the_footer_key(self):
        write(self.tmp, {"prog.py": PROG})
        old = os.environ.get("FORKPOINT_RECORDER")
        os.environ["FORKPOINT_RECORDER"] = "settrace"
        try:
            _, _, tb = record(self.tmp, ["prog.py", "b", "x"], 2, tag="s", options=Options(timeout=120))
        finally:
            if old is None:
                os.environ.pop("FORKPOINT_RECORDER", None)
            else:
                os.environ["FORKPOINT_RECORDER"] = old
        self.assertEqual(tb.header.get("recorder"), "settrace")
        self.assertEqual(tb.footer.get("uncaught"), "ValueError")


class TestWording(unittest.TestCase):
    def test_phrases(self):
        det = {"a": None, "b": {"type": "E"}, "escaped": True, "frames": 1}
        self.assertEqual(P.exc_fate(det, "b"), "unwinds 1 frame")  # older reports: no claim either way
        self.assertEqual(P.exc_fate(dict(det, fate={"b": "library"}), "b"),
                         "propagates out of the recorded code (unwinds 1 frame), caught by library code")
        self.assertEqual(P.exc_fate(dict(det, fate={"b": "caught"}, caught_in={"b": "<module>"}), "b"),
                         "unwinds 1 frame, caught in module level")
        self.assertEqual(P.exc_fate({"escaped": False, "frames": 0}, "a"), "caught in the same function")


if __name__ == "__main__":
    unittest.main()
