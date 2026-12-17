"""align/normalize.py: the implemented built-in masks (contract source of truth).

Stage 4 adds Comparator tests to this file."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

from forkpoint.align.normalize import apply_builtin_masks, builtin_masks

WIN_TMP = r"C:\Users\someone\AppData\Local\Temp"


class TestBuiltinMasks(unittest.TestCase):
    def test_temp_dir_three_spellings(self):
        raw = WIN_TMP + r"\fp-abc123\data.txt"
        escaped = raw.replace("\\", "\\\\")
        forward = raw.replace("\\", "/")
        for text in (raw, repr(raw), escaped, forward, f"path='{forward}' mode='r'"):
            masked = apply_builtin_masks(text, WIN_TMP)
            self.assertNotIn("fp-abc123", masked, text)
            self.assertIn("…", masked)

    def test_two_runs_with_different_temp_dirs_compare_equal(self):
        a = repr(WIN_TMP + r"\fp-aaaa\x.csv")
        b = repr(WIN_TMP + r"\fp-bbbbbbbb\x.csv")
        self.assertEqual(apply_builtin_masks(a, WIN_TMP), apply_builtin_masks(b, WIN_TMP))

    def test_mask_stops_at_quote_and_space(self):
        masked = apply_builtin_masks("open('" + WIN_TMP.replace("\\", "/") + "/f.txt') ok", WIN_TMP)
        self.assertEqual(masked, "open('…') ok")

    @unittest.skipUnless(sys.platform == "win32", "case-insensitive only on Windows")
    def test_case_insensitive_on_windows(self):
        self.assertEqual(apply_builtin_masks(WIN_TMP.lower() + "\\q", WIN_TMP), "…")

    def test_generic_patterns(self):
        self.assertEqual(apply_builtin_masks("/tmp/abc/d.txt x", WIN_TMP), "… x")
        self.assertEqual(apply_builtin_masks("/var/folders/zz/T/x", WIN_TMP), "…")
        # macOS spells resolved temp paths under /private (/tmp and /var are symlinks)
        self.assertEqual(apply_builtin_masks("/private/tmp/abc/d.txt x", WIN_TMP), "… x")
        self.assertEqual(apply_builtin_masks("/private/var/folders/zz/T/x", WIN_TMP), "…")
        self.assertEqual(apply_builtin_masks("/home/private/tmpl.txt", WIN_TMP), "/home/private/tmpl.txt")
        self.assertEqual(apply_builtin_masks(r"'D:\\Users\\other\\AppData\\Local\\Temp\\q'", WIN_TMP), "'…'")
        self.assertEqual(apply_builtin_masks("nottmp/tmp/x", WIN_TMP), "nottmp/tmp/x")

    def test_address_and_id(self):
        self.assertEqual(apply_builtin_masks("<X at 0x7ffdeadbeef0> id=42", WIN_TMP), "<X at 0x…> id=…")
        self.assertEqual(apply_builtin_masks("0x1f", WIN_TMP), "0x1f")

    def test_default_tempdir_and_realpath(self):
        td = tempfile.gettempdir()
        self.assertEqual(apply_builtin_masks(os.path.join(td, "fp-zz", "a.txt")), "…")
        self.assertEqual(apply_builtin_masks(os.path.realpath(td) + os.sep + "fp-q"), "…")
        self.assertIs(builtin_masks(), builtin_masks())  # cached


if __name__ == "__main__":
    unittest.main()
