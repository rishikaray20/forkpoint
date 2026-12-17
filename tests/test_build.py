"""report/build.py: the implemented helpers (differing_output_steps,
build_density, build_timeline glue). Stage 4/8 add tests for the rest."""

from __future__ import annotations

import unittest
from unittest import mock

from forkpoint.align.normalize import Comparator, apply_builtin_masks
from forkpoint.datatypes import ClassifyResult, Divergence, DivergenceKind, Loc
from forkpoint.report import build
from forkpoint.tracefile.reader import load_records
from forkpoint.tracefile.varindex import VarIndex


class MaskOnly(Comparator):
    """mask_text without stage 4: built-in masks only."""

    def mask_text(self, s: str) -> str:
        return apply_builtin_masks(s)


def trace(outputs):
    """Root frame with one step per output write: [(stream, text), ...]."""
    recs = [{"k": "hdr", "fp": 1, "root": "."},
            {"k": "code", "id": 1, "file": "m.py", "qual": "<module>", "first": 1, "last": 9, "name": "<module>"},
            ["C", 1, 0, 1, 0, {}]]
    for i, (stream, text) in enumerate(outputs, 1):
        recs.append(["L", 1, i, {}])
        recs.append(["O", 1, stream, text])
    recs.append(["R", 1, 9, "None", {}])
    return load_records(recs)


def step_seq(t, n):
    return t.steps[n].seq


class TestDifferingOutputSteps(unittest.TestCase):
    def test_lines_and_sides(self):
        ta = trace([("1", "same\n"), ("1", "x = 1\n"), ("2", "warn\n")])
        tb = trace([("1", "same\n"), ("1", "x = 2\n"), ("2", "warn\n")])
        got = build.differing_output_steps(ta, tb, MaskOnly())
        self.assertEqual(got, [("a", step_seq(ta, 1)), ("b", step_seq(tb, 1))])

    def test_write_spanning_lines_and_missing_line(self):
        ta = trace([("1", "a\nb\n")])
        tb = trace([("1", "a\nB\n"), ("1", "extra\n")])
        got = build.differing_output_steps(ta, tb, MaskOnly())
        # line 1 differs: A's single write covers it; B's first write; line 2 only exists in B
        self.assertEqual(got, [("a", step_seq(ta, 0)), ("b", step_seq(tb, 0)), ("b", step_seq(tb, 1))])

    def test_masked_equal(self):
        ta = trace([("1", "<X at 0x7ffd00001111>\n")])
        tb = trace([("1", "<X at 0x7ffd00002222>\n")])
        self.assertEqual(build.differing_output_steps(ta, tb, MaskOnly()), [])


class TestDensity(unittest.TestCase):
    def test_keyed_by_a_seq(self):
        ta = trace([("1", "x\n")] * 5)
        n = len(ta.events)
        res = ClassifyResult(divergences=[
            Divergence(0, DivergenceKind.VALUE, Loc(3, 1, "m.py", 2), None),
            Divergence(1, DivergenceKind.EXTRA_CALL, Loc(3, 1, "m.py", 2), Loc(5, 1, "m.py", 3), side="b"),
            Divergence(2, DivergenceKind.OUTPUT, None, Loc(1, 1, "m.py", 1)),
        ])
        d = build.build_density(ta, res, buckets=4)
        width = -(-n // 4)
        self.assertEqual([b[0] for b in d], [i * width for i in range(len(d))])
        self.assertEqual(sum(c for _, c in d), 2)
        self.assertEqual(d[3 // width][1], 2)
        self.assertEqual(build.build_density(load_records([{"k": "hdr", "fp": 1}]), res), [])


class TestTimelineGlue(unittest.TestCase):
    def test_optional_parts_degrade(self):
        ta = trace([("1", "x\n")])
        res = ClassifyResult()
        with mock.patch.object(build, "build_segments", return_value=[]):
            tl = build.build_timeline(ta, ta, res, VarIndex(ta), VarIndex(ta))
        # stage 8: stations come from the traces alone (no index: nothing is
        # matched); windows need ClassifyResult.order
        self.assertEqual([s.t for s in tl.stations], ["call", "out", "call", "out", "exit"])
        self.assertEqual(tl.windows, [])
        self.assertEqual(tl.total, {"a": 1, "b": 1})
        self.assertEqual(sum(c for _, c in tl.density), 0)


if __name__ == "__main__":
    unittest.main()
