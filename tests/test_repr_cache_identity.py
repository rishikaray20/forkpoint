"""The recorder's repr cache must never serve one object's text for another.

CPython recycles the address (``id``) of a freed object, so a new object of
the same type can land where an old one lived. The cache once matched entries
by address, type and ``__dict__`` signature only; a fresh ``TextIOWrapper``
then showed the *previous* file's name, which put the wrong file into traces
and INPUT origins ("read from a.csv" when c.csv changed).
"""
from __future__ import annotations

import re
import sys
import textwrap
import unittest
from pathlib import Path

from tests.support import TempDirMixin

from forkpoint.config import Options
from forkpoint.datatypes import Origin
from forkpoint.modes.runner import record_run, select_process
from forkpoint.pipeline import analyze, run_info_from
from forkpoint.record import fingerprint
from forkpoint.tracefile.reader import read_trace


class _Proj(TempDirMixin):
    def write(self, name: str, src: str) -> None:
        p = self.tmp / "proj" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src), encoding="utf-8")

    def rec(self, label: str):
        res = record_run([sys.executable, "main.py"], Options(timeout=120), self.tmp / label,
                         cwd=self.tmp / "proj")
        return Path(select_process(res).path)


LOADER = """
    def load(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def main():
        out = [load(f"f{i}.txt") for i in range(10)]
        print(len(out))

    main()
"""

TOTALS = """
    import csv

    def total(path):
        s = 0
        with open(path, newline="") as fh:
            for row in csv.DictReader(fh):
                s += int(row["v"])
        return s

    def main():
        t = [total(p) for p in ["a.csv", "b.csv", "c.csv"]]
        print("high" if t[2] > 5 else "low")

    main()
"""


class RecordedFileObjects(_Proj, unittest.TestCase):
    def test_each_file_object_keeps_its_own_name(self):
        self.write("main.py", LOADER)
        for i in range(10):
            (self.tmp / "proj" / f"f{i}.txt").write_text(str(i), encoding="utf-8")
        text = self.rec("r").read_text(encoding="utf-8")
        names = re.findall(r"name='(f\d)\.txt'", text)
        self.assertEqual(sorted(set(names)), [f"f{i}" for i in range(10)])

    def test_input_origin_names_the_file_that_changed(self):
        self.write("main.py", TOTALS)
        proj = self.tmp / "proj"
        for name, v in (("a", 1), ("b", 2), ("c", 3)):
            (proj / f"{name}.csv").write_text(f"v\n{v}\n", encoding="utf-8")
        ta = read_trace(self.rec("a"))
        (proj / "c.csv").write_text("v\n9\n", encoding="utf-8")
        tb = read_trace(self.rec("b"))
        rep = analyze(ta, tb, mode="diff", options=Options(),
                      run_a=run_info_from(None, None, ta, "A"), run_b=run_info_from(None, None, tb, "B"))
        root = rep.summary.root
        self.assertIsNotNone(root)
        root = root if isinstance(root, dict) else root.to_json()
        self.assertEqual(root["origin"], Origin.INPUT.value)
        self.assertIn("c.csv", root["label"])
        self.assertNotIn("a.csv", root["label"])


class CacheEntriesAreBoundToTheirObject(unittest.TestCase):
    def setUp(self):
        fingerprint.enable_repr_cache(True)
        self.addCleanup(fingerprint.enable_repr_cache, False)

    def test_c_repr_is_not_reused_across_observations(self):
        class Box:  # default (C) repr shows nothing the signature sees
            pass

        b = Box()
        first = fingerprint._Ctx().repr_of(b)
        fingerprint.next_epoch()
        self.assertEqual(fingerprint._Ctx().repr_of(b), first)  # recomputed, same text

    def test_python_repr_runs_once_per_state(self):
        calls = []

        class Counter:
            def __init__(self):
                self.n = 0

            def __repr__(self):
                calls.append(1)
                return f"Counter({self.n})"

        c = Counter()
        fingerprint._Ctx().repr_of(c)
        fingerprint.next_epoch()
        fingerprint._Ctx().repr_of(c)
        self.assertEqual(len(calls), 1)
        c.n = 5
        fingerprint.next_epoch()
        self.assertEqual(fingerprint._Ctx().repr_of(c), "Counter(5)")
        self.assertEqual(len(calls), 2)

    def test_dead_object_entry_is_not_served_to_a_newcomer(self):
        class Named:
            def __init__(self, name):
                self.name = name

            def __repr__(self):
                return f"Named({self.name})"

        a = Named("x")
        key = id(a)
        fingerprint._Ctx().repr_of(a)
        ent = fingerprint._REPR_CACHE[key]
        del a
        fingerprint.next_epoch()
        b = Named("x")  # same type and same fields; may or may not reuse the address
        fingerprint._REPR_CACHE[id(b)] = (ent[0], ent[1], ent[2], "Named(STALE)", ent[4])
        self.assertEqual(fingerprint._Ctx().repr_of(b), "Named(x)")


SAME_FRAME = """
    import sys

    def main(d):
        bad = 0
        for i in range(3):
            with open(f"{d}/f{i}.txt") as fh:
                for line in fh:
                    if "ERR" in line:
                        bad += 1
        print(bad)

    main(sys.argv[1])
"""

PARTIALS = """
    import functools

    for n in [2, 3, 4]:
        f = functools.partial(pow, n)
        print(f(2))
"""


class SameFrameRebinding(_Proj, unittest.TestCase):
    """A name rebound to a NEW object with equal fields in the same frame is a
    change (the quick change signature is bound to the object it was taken from)."""

    def rec_args(self, label: str, *args: str):
        res = record_run([sys.executable, "main.py", *args], Options(timeout=120), self.tmp / label,
                         cwd=self.tmp / "proj")
        return Path(select_process(res).path)

    def test_file_rebound_in_a_loop_is_recorded_each_time(self):
        self.write("main.py", SAME_FRAME)
        proj = self.tmp / "proj"
        for side in ("a", "b"):
            (proj / side).mkdir()
            for i in range(3):
                (proj / side / f"f{i}.txt").write_text("ok\n", encoding="utf-8")
        (proj / "b" / "f2.txt").write_text("ok\nERR\n", encoding="utf-8")
        pa, pb = self.rec_args("a", "a"), self.rec_args("b", "b")
        names = re.findall(r"name='a/(f\d)\.txt'", pa.read_text(encoding="utf-8"))
        self.assertEqual(sorted(set(names)), ["f0", "f1", "f2"])
        ta, tb = read_trace(pa), read_trace(pb)
        rep = analyze(ta, tb, mode="diff", options=Options(),
                      run_a=run_info_from(None, None, ta, "A"), run_b=run_info_from(None, None, tb, "B"))
        root = rep.summary.root
        root = root if isinstance(root, dict) else root.to_json()
        self.assertEqual(root["origin"], Origin.INPUT.value)
        self.assertIn("f2.txt", root["label"])
        self.assertIn("line 2", root["label"])

    def test_partial_rebound_in_a_loop(self):
        self.write("main.py", PARTIALS)
        text = self.rec_args("p").read_text(encoding="utf-8")
        for n in (2, 3, 4):
            self.assertIn(f"pow>, {n})", text)


class InstanceSignatures(unittest.TestCase):
    def test_signature_is_bound_to_the_object(self):
        class Rec:
            def __init__(self):
                self.mode = "r"

        a, b = Rec(), Rec()
        b.mode = a.mode  # identical field references
        sig = fingerprint.quick_state(a)
        self.assertTrue(fingerprint.state_unchanged(sig, a))
        self.assertFalse(fingerprint.state_unchanged(sig, b))
        self.assertTrue(fingerprint.same_state(sig, fingerprint.quick_state(a)))
        self.assertFalse(fingerprint.same_state(sig, fingerprint.quick_state(b)))
        a.mode = "w"
        self.assertFalse(fingerprint.state_unchanged(sig, a))

    def test_c_repr_instances_get_no_signature(self):
        import functools
        self.assertIsNone(fingerprint.quick_state(functools.partial(pow, 2)))


C_STORAGE = """
    import array, collections, io

    class Stack(collections.deque):
        def __repr__(self):
            return f"Stack({list(self)})"

    class Buf(bytearray):
        def __repr__(self):
            return f"Buf({bytes(self)!r})"

    class Arr(array.array):
        def __repr__(self):
            return f"Arr({self.tolist()})"

    class Log(io.StringIO):
        def __repr__(self):
            return f"Log({self.getvalue()!r})"

    def main():
        s, b, a, g = Stack(), Buf(), Arr("i"), Log()
        s.append(1)
        b.extend(b"x")
        a.append(7)
        g.write("hi")
        return len(s)

    main()
"""


class CStorageSubclasses(_Proj, unittest.TestCase):
    """Subclasses of C containers keep their contents outside __dict__: a
    Python __repr__ on them must still see every in-place change."""

    def test_in_place_changes_are_recorded(self):
        self.write("main.py", C_STORAGE)
        text = self.rec("c").read_text(encoding="utf-8")
        for shown in ("Stack([1])", "Buf(b'x')", "Arr([7])", "Log('hi')"):
            self.assertIn(shown, text)

    def test_no_signature_for_c_storage(self):
        import collections

        class Stack(collections.deque):
            def __repr__(self):
                return f"Stack({list(self)})"

        self.assertIsNone(fingerprint.quick_state(Stack()))

        class Plain:
            def __repr__(self):
                return "Plain()"

        self.assertIsNotNone(fingerprint.quick_state(Plain()))


if __name__ == "__main__":
    unittest.main()
