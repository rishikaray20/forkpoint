"""datatypes.py: optional contract fields, seq normalization, AlignedOrder, LoopInfo extent."""

from __future__ import annotations

import json
import unittest

from forkpoint.align.regions import LoopTable
from forkpoint.datatypes import (
    AlignedOrder, CausalChain, ChainOrigin, ChainStep, ClassifyResult, Edge, LoopInfo, Origin, Region, Rejoin,
    norm_seq,
)


class TestOptionalBSideFields(unittest.TestCase):
    def test_absent_by_default(self):
        self.assertNotIn("b_line", Rejoin(1, 2, 3, "f.py").to_json())
        self.assertNotIn("b_file", Region(0, [1, 2], None, 0, 5).to_json())
        self.assertNotIn("b_line", ChainStep("both", {"a": 1, "b": 2}, "f.py", 3).to_json())

    def test_round_trip(self):
        rj = Rejoin(1, 2, 30, "a.py", b_line=33, b_file="b.py")
        reg = Region(0, [1, 2], [1, 3], 0, 18, "t.py", rejoin=rj, divergences=[0], b_line=21)
        cs = ChainStep("both", {"a": 4, "b": 5}, "t.py", 18, var="i", a="1", b="2", edge=Edge.DATA, b_line=21)
        co = ChainOrigin(Origin.CODE, "changed", "t.py", 18, seq={"a": 4}, b_line=21, b_file="u.py")
        for obj, cls in ((rj, Rejoin), (reg, Region), (cs, ChainStep), (co, ChainOrigin)):
            j = json.loads(json.dumps(obj.to_json()))
            self.assertEqual(cls.from_json(j).to_json(), obj.to_json())
        self.assertEqual(reg.to_json()["rejoin"]["b_line"], 33)
        self.assertEqual(co.to_json()["b_file"], "u.py")


class TestSeqNormalization(unittest.TestCase):
    def test_both_keys_always(self):
        self.assertEqual(norm_seq({"a": 3}), {"a": 3, "b": None})
        self.assertEqual(norm_seq(None), {"a": None, "b": None})
        co = ChainOrigin(Origin.ENV, "argv", "m.py", 3, side="a", seq={"a": 7})
        self.assertEqual(co.to_json()["seq"], {"a": 7, "b": None})
        cs = ChainStep.from_json({"side": "b", "seq": {"b": 9}, "file": "m.py", "line": 1})
        self.assertEqual(cs.seq, {"a": None, "b": 9})
        ch = CausalChain("fork", [cs], co)
        self.assertEqual(CausalChain.from_json("fork", ch.to_json()).to_json(), ch.to_json())


class TestAlignedOrder(unittest.TestCase):
    def test_basic(self):
        o = AlignedOrder()
        for p in [(0, 0), (1, None), (None, 1), (2, 2), (3, 3)]:
            o.append(*p)
        self.assertEqual(len(o), 5)
        self.assertEqual(list(o), [(0, 0), (1, None), (None, 1), (2, 2), (3, 3)])
        self.assertEqual(o[2], (None, 1))
        self.assertEqual(o.positions("b"), {0: 0, 1: 2, 2: 3, 3: 4})
        self.assertEqual(o.window("a", 1, 2), [[1, None], [None, 1], [2, 2]])
        self.assertEqual(o.window("b", 7, 9), [])
        self.assertIsNone(ClassifyResult().order)


class TestLoopExtent(unittest.TestCase):
    def test_comp_span_first(self):
        comp = LoopInfo("f.py", header=7, body_first=6, body_last=6, last=8, kind="comp", span_first=5)
        loop = LoopInfo("f.py", header=3, body_first=4, body_last=9, last=9)
        self.assertEqual(comp.first, 5)
        self.assertEqual(loop.first, 3)
        self.assertTrue(comp.contains(6))
        self.assertFalse(comp.contains(9))
        t = LoopTable("f.py", [comp, loop])
        self.assertEqual(t.enclosing(6), [loop, comp])
        self.assertIs(t.at_header(7), comp)


if __name__ == "__main__":
    unittest.main()
