"""align/normalize.Comparator (stage 4): masks, value equality, deltas and
the first text difference with raw-offset mapping."""

from __future__ import annotations

import unittest

from forkpoint.align.normalize import Comparator
from forkpoint.config import Options


class TestMasks(unittest.TestCase):
    def test_builtin_masks_hide_addresses(self):
        c = Comparator()
        self.assertTrue(c.equal("<Obj at 0x7f00aa11>", "<Obj at 0x7f00bb22>"))
        self.assertFalse(Comparator(builtin_masks=False).equal("<Obj at 0x7f00aa11>", "<Obj at 0x7f00bb22>"))

    def test_mask_re_applies_before_builtins(self):
        c = Comparator(mask_re=[r"run-\d+"])
        self.assertTrue(c.equal("'run-12 done'", "'run-345 done'"))
        self.assertEqual(c.mask_text("run-7"), "…")

    def test_invalid_mask_re_raises_value_error(self):
        c = Comparator(mask_re=["(unclosed"])
        with self.assertRaises(ValueError) as cm:
            c.mask_text("x")
        self.assertIn("--mask-re", str(cm.exception))
        self.assertIn("(unclosed", str(cm.exception))

    def test_mask_time_iso_and_epoch(self):
        off = Comparator(builtin_masks=False)
        on = Comparator(builtin_masks=False, mask_time=True)
        a, b = "'at 2026-12-17T14:12:03.5+00:00'", "'at 2026-12-18T01:00:00Z'"
        self.assertFalse(off.equal(a, b))
        self.assertTrue(on.equal(a, b))
        self.assertTrue(on.equal("1765980000.25", "1765980123.5"))
        # small numbers are not timestamps
        self.assertFalse(on.equal("12", "13"))

    def test_mask_text_memo_is_consistent(self):
        c = Comparator(mask_re=[r"\d+"])
        self.assertEqual(c.mask_text("a1b22"), "a…b…")
        self.assertEqual(c.mask_text("a1b22"), "a…b…")

    def test_from_options(self):
        o = Options()
        o.mask = ["ts"]
        o.float_tol = 0.5
        c = Comparator.from_options(o)
        self.assertTrue(c.ignored("ts"))
        self.assertTrue(c.ignored("ts.value"))
        self.assertFalse(c.ignored("tsx"))
        self.assertTrue(c.equal("1.0", "1.4"))


class TestEqual(unittest.TestCase):
    def setUp(self):
        self.c = Comparator()

    def test_none(self):
        self.assertTrue(self.c.equal(None, None))
        self.assertFalse(self.c.equal(None, "1"))
        self.assertFalse(self.c.equal("1", None))

    def test_same_hash_is_equal_even_if_display_differs(self):
        self.assertTrue(self.c.equal(["{1, 2}", "h1", "set"], ["{2, 1}", "h1", "set"]))

    def test_list_enc_compares_display_when_hashes_differ(self):
        self.assertTrue(self.c.equal(["[1, 2]", "h1", "list"], ["[1, 2]", "h2", "list"]))
        self.assertFalse(self.c.equal(["[1, 2]", "h1", "list"], ["[1, 3]", "h2", "list"]))

    def test_truncated_display_lets_hash_decide(self):
        a = ["[0, 1, 2, …]", "h1", "list"]
        self.assertFalse(self.c.equal(a, ["[0, 1, 2, …]", "h2", "list"]))
        self.assertTrue(self.c.equal(a, ["[0, 1, 2, …]", "h1", "list"]))

    def test_address_ellipsis_is_not_truncation(self):
        a = ["<Node at 0x…>", "h1", "Node"]
        self.assertTrue(self.c.equal(a, ["<Node at 0x…>", "h2", "Node"]))

    def test_numbers(self):
        self.assertTrue(self.c.equal("1", "1.0"))
        self.assertTrue(self.c.equal("nan", "nan"))
        self.assertFalse(self.c.equal("1.0", "1.0000001"))
        tol = Comparator(float_tol=1e-6)
        self.assertTrue(tol.equal("1.0", "1.0000001"))
        self.assertTrue(tol.equal("1e9", "1000000000.5"))  # relative
        self.assertFalse(tol.equal("1.0", "1.1"))
        self.assertFalse(tol.equal("'1.0'", "'1.0000001'"))  # strings are not numbers

    def test_equal_text(self):
        self.assertTrue(self.c.equal_text("x at 0x1234abcd", "x at 0xdeadbeef"))
        self.assertFalse(self.c.equal_text("a", "b"))


class TestDiffDeltas(unittest.TestCase):
    def test_order_and_one_sided_names(self):
        c = Comparator()
        da = {"x": "1", "y": "2", "z": "3"}
        db = {"w": "0", "z": "4", "y": "2"}
        self.assertEqual(c.diff_deltas(da, db), ["x", "z", "w"])

    def test_ignored_names_and_paths(self):
        c = Comparator(masks=["t"])
        self.assertEqual(c.diff_deltas({"t": "1", "u": "1"}, {"t": "2", "u": "2"}), ["u"])
        self.assertEqual(c.diff_deltas({}, {"t": "1"}), [])

    def test_empty_and_identity(self):
        c = Comparator()
        d = {"a": "1"}
        self.assertEqual(c.diff_deltas(d, d), [])
        self.assertEqual(c.diff_deltas({}, {}), [])


class TestFirstTextDiff(unittest.TestCase):
    def test_equal_texts(self):
        c = Comparator()
        self.assertIsNone(c.first_text_diff("a\nb\n", "a\nb\n"))
        self.assertIsNone(c.first_text_diff("p 0x1234abcd\n", "p 0xdeadbeef\n"))

    def test_line_col_offsets(self):
        c = Comparator()
        a = "subtotal = 100\ntax = 20.0\n"
        b = "subtotal = 100\ntax = 25.0\n"
        self.assertEqual(c.first_text_diff(a, b), (2, 8, 22, 22))

    def test_offsets_are_raw_after_masks(self):
        c = Comparator()
        a = "obj 0x1234abcd: x=1\n"
        b = "obj 0xdeadbeefcafe: x=2\n"
        line, col, oa, ob = c.first_text_diff(a, b)
        self.assertEqual(line, 1)
        self.assertEqual(a[oa], "1")
        self.assertEqual(b[ob], "2")
        self.assertEqual(col, oa + 1)

    def test_offsets_shift_with_different_line_lengths(self):
        c = Comparator()
        a = "short\nsame\nX\n"
        b = "a much longer line\nsame\nY\n"
        self.assertEqual(c.first_text_diff(a, b)[:2], (1, 1))
        a2 = "aa\nlast A\n"
        b2 = "aa\nlast B\n"
        line, col, oa, ob = c.first_text_diff(a2, b2)
        self.assertEqual((line, col), (2, 6))
        self.assertEqual((a2[oa], b2[ob]), ("A", "B"))

    def test_missing_line_counts_as_empty(self):
        c = Comparator()
        line, col, oa, ob = c.first_text_diff("a\n", "a\nmore\n")
        self.assertEqual((line, col), (2, 1))
        self.assertEqual(oa, 2)
        self.assertEqual(ob, 2)
        line, col, oa, ob = c.first_text_diff("", "x")
        self.assertEqual((line, col, oa, ob), (1, 1, 0, 0))

    def test_prefix_line(self):
        c = Comparator()
        line, col, oa, ob = c.first_text_diff("EU\n", "EU \n")
        self.assertEqual((line, col, oa, ob), (1, 3, 2, 2))


if __name__ == "__main__":
    unittest.main()
