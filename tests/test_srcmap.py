"""align/srcmap.py: line maps between two revisions (stage 7, D29).

Covers the INTERFACES 5.2 checklist (a shifted unchanged line maps; an
edited ``for`` header pairs as Lmod and is still changed; an inserted line
never matches), the pairing rules (statement kind + indentation, LCS order,
blank/comment lines never paired), CRLF / trailing whitespace, files present
at one revision only, and an end-to-end analysis of two recorded versions of
a program without git (the git-mode test needs git; this one does not).
"""

from __future__ import annotations

import hashlib
import sys
import textwrap
import unittest

from forkpoint.align.srcmap import FileMap, SrcMap, head, line_digest, split_lines
from forkpoint.config import Options
from tests.support import TempDirMixin

V1 = textwrap.dedent("""\
    import sys


    def total(n):
        t = 0
        for i in range(1, n+1):
            t += i
        return t


    def main():
        n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
        print("total", total(n))


    main()
    """)

V2 = V1.replace("    for i in range(1, n+1):\n",
                "    # sum the numbers\n    # from 1 to n\n    # (inclusive)\n    for i in range(1, n):\n")


def keys(sm: SrcMap, side: str, file: str, n: int) -> list:
    return [sm.line_key(side, file, ln) for ln in range(1, n + 1)]


class TestHelpers(unittest.TestCase):
    def test_split_lines(self):
        self.assertEqual(split_lines(None), [])
        self.assertEqual(split_lines(""), [])
        self.assertEqual(split_lines("a\nb\n"), ["a", "b"])
        self.assertEqual(split_lines("a\r\nb"), ["a", "b"])
        self.assertEqual(split_lines("a\rb\n\n"), ["a", "b", ""])
        # a form feed is not a line break for Python (unlike str.splitlines)
        self.assertEqual(split_lines("a\fb\nc"), ["a\fb", "c"])

    def test_head(self):
        self.assertEqual(head("    for i in x:"), (4, "for"))
        self.assertEqual(head("\tfor i in x:"), (8, "for"))
        self.assertEqual(head("total += 1"), (0, "total"))
        self.assertEqual(head("  )"), (2, ")"))
        self.assertEqual(head("_x1 = 2"), (0, "_x1"))
        self.assertIsNone(head(""))
        self.assertIsNone(head("    "))
        self.assertIsNone(head("    # just a comment"))

    def test_digest_is_deterministic(self):
        want = hashlib.blake2b(b"x = 1", digest_size=8).hexdigest()
        self.assertEqual(line_digest("x = 1   "), want)
        self.assertEqual(line_digest("x = 1"), want)


class TestIdentity(unittest.TestCase):
    def test_identity(self):
        sm = SrcMap.identity()
        self.assertTrue(sm.is_identity)
        self.assertEqual(sm.line_key("a", "m.py", 7), 7)
        self.assertEqual(sm.line_key("b", "m.py", 7), 7)
        self.assertEqual(sm.a_to_b("m.py", 3), 3)
        self.assertEqual(sm.b_to_a("m.py", 3), 3)
        self.assertFalse(sm.is_changed("m.py", "a", 3))
        self.assertIsNone(sm.modified_pair("m.py", "a", 3))
        self.assertEqual(sm.text("m.py", "a", 3), "")


class TestBuild(unittest.TestCase):
    def setUp(self):
        self.sm = SrcMap.build({"totals.py": (V1, V2)})
        self.na, self.nb = len(split_lines(V1)), len(split_lines(V2))
        self.hdr_a = split_lines(V1).index("    for i in range(1, n+1):") + 1
        self.hdr_b = split_lines(V2).index("    for i in range(1, n):") + 1

    def test_shifted_unchanged_lines_map(self):
        sm = self.sm
        self.assertEqual((self.hdr_a, self.hdr_b), (6, 9))
        # lines above the edit keep their numbers, lines below shift by 3
        for la in range(1, self.hdr_a):
            self.assertEqual(sm.a_to_b("totals.py", la), la)
            self.assertEqual(sm.line_key("b", "totals.py", la), la)
        for la in range(self.hdr_a + 1, self.na + 1):
            lb = la + 3
            self.assertEqual(sm.a_to_b("totals.py", la), lb)
            self.assertEqual(sm.b_to_a("totals.py", lb), la)
            self.assertEqual(sm.line_key("b", "totals.py", lb), la)
            self.assertEqual(sm.line_key("a", "totals.py", la), la)
            self.assertFalse(sm.is_changed("totals.py", "b", lb))
            self.assertEqual(sm.text("totals.py", "a", la), sm.text("totals.py", "b", lb))

    def test_edited_for_header_pairs_and_stays_changed(self):
        sm, ha, hb = self.sm, self.hdr_a, self.hdr_b
        self.assertIsNone(sm.a_to_b("totals.py", ha))
        self.assertIsNone(sm.b_to_a("totals.py", hb))
        self.assertTrue(sm.is_changed("totals.py", "a", ha))
        self.assertTrue(sm.is_changed("totals.py", "b", hb))
        self.assertEqual(sm.modified_pair("totals.py", "a", ha), hb)
        self.assertEqual(sm.modified_pair("totals.py", "b", hb), ha)
        self.assertEqual(sm.line_key("a", "totals.py", ha), ("Lmod", "totals.py", ha))
        self.assertEqual(sm.line_key("b", "totals.py", hb), ("Lmod", "totals.py", ha))
        self.assertEqual(sm.text("totals.py", "a", ha), "    for i in range(1, n+1):")
        self.assertEqual(sm.text("totals.py", "b", hb), "    for i in range(1, n):")

    def test_inserted_lines_never_match(self):
        sm = self.sm
        ka = set(keys(sm, "a", "totals.py", self.na))
        for lb in (6, 7, 8):  # the three inserted comment lines
            k = sm.line_key("b", "totals.py", lb)
            self.assertIsInstance(k, tuple)
            self.assertEqual(k[0], "Lnew")
            self.assertNotIn(k, ka)
            self.assertTrue(sm.is_changed("totals.py", "b", lb))
            self.assertIsNone(sm.modified_pair("totals.py", "b", lb))
            self.assertIsNone(sm.b_to_a("totals.py", lb))
        # all three comment lines are different keys
        self.assertEqual(len({sm.line_key("b", "totals.py", lb) for lb in (6, 7, 8)}), 3)

    def test_keys_are_deterministic(self):
        again = SrcMap.build({"totals.py": (V1, V2)})
        self.assertEqual(keys(self.sm, "b", "totals.py", self.nb), keys(again, "b", "totals.py", self.nb))
        self.assertEqual(self.sm.line_key("b", "totals.py", 6),
                         ("Lnew", "totals.py", line_digest("    # sum the numbers")))

    def test_filemap_fields(self):
        fm = self.sm.files["totals.py"]
        self.assertIsInstance(fm, FileMap)
        self.assertEqual(fm.a_mod, {6: 9})
        self.assertEqual(fm.b_mod, {9: 6})
        self.assertEqual(len(fm.a_lines), self.na)
        self.assertEqual(len(fm.b_lines), self.nb)
        self.assertEqual(len(fm.a_to_b), self.na - 1)

    def test_out_of_range_lines(self):
        sm = self.sm
        ka, kb = sm.line_key("a", "totals.py", 999), sm.line_key("b", "totals.py", 999)
        self.assertEqual(ka[0], "Lnew")
        self.assertNotEqual(ka, kb)
        self.assertEqual(sm.text("totals.py", "a", 999), "")
        self.assertEqual(sm.text("totals.py", "a", 0), "")


class TestPairing(unittest.TestCase):
    def pairs(self, a: str, b: str) -> dict:
        return SrcMap.build({"f.py": (a, b)}).files["f.py"].a_mod

    def test_same_kind_and_indent_only(self):
        a = "x = 1\nif x:\n    y = 2\nz = 3\n"
        # 'if' -> 'while' (different kind), 'y' line re-indented (different indent)
        b = "x = 1\nwhile x:\n        y = 2\nz = 3\n"
        self.assertEqual(self.pairs(a, b), {})

    def test_lcs_order(self):
        a = "start()\nfor i in a:\n    total = 0\n    print(i)\nend()\n"
        b = "start()\nfor j in b:\n    extra()\n    total = 1\n    print(j, 1)\nend()\n"
        fm = SrcMap.build({"f.py": (a, b)}).files["f.py"]
        self.assertEqual(fm.a_mod, {2: 2, 3: 4, 4: 5})
        self.assertEqual(fm.b_mod, {2: 2, 4: 3, 5: 4})
        sm = SrcMap.build({"f.py": (a, b)})
        self.assertEqual(sm.line_key("b", "f.py", 3)[0], "Lnew")  # extra() is new

    def test_comments_and_blank_lines_never_pair(self):
        a = "a = 1\n# old comment\n\nb = 2\n"
        b = "a = 1\n# new comment\n   \nb = 2\n"
        sm = SrcMap.build({"f.py": (a, b)})
        self.assertEqual(sm.files["f.py"].a_mod, {})
        self.assertEqual(sm.line_key("a", "f.py", 2)[0], "Lnew")
        self.assertNotEqual(sm.line_key("a", "f.py", 2), sm.line_key("b", "f.py", 2))

    def test_pure_insert_and_delete_hunks_do_not_pair(self):
        # an insertion followed by an unchanged line is no replace hunk
        a = "a = 1\nb = 2\n"
        b = "a = 1\na = 5\nb = 2\n"
        sm = SrcMap.build({"f.py": (a, b)})
        self.assertEqual(sm.files["f.py"].b_mod, {})
        self.assertEqual(sm.line_key("b", "f.py", 3), 2)

    def test_whitespace_and_crlf(self):
        a = "def f():\n    return 1\n"
        b = "def f():   \r\n    return 1\r\n"
        sm = SrcMap.build({"f.py": (a, b)})
        self.assertEqual(sm.files["f.py"].a_to_b, {1: 1, 2: 2})
        self.assertFalse(sm.is_changed("f.py", "b", 1))

    def test_file_at_one_revision_only(self):
        sm = SrcMap.build({"new.py": (None, "x = 1\ny = 2\n"), "old.py": ("x = 1\n", None)})
        self.assertIsNone(sm.b_to_a("new.py", 1))
        self.assertTrue(sm.is_changed("new.py", "b", 1))
        self.assertEqual(sm.line_key("b", "new.py", 1)[0], "Lnew")
        self.assertIsNone(sm.a_to_b("old.py", 1))
        self.assertTrue(sm.is_changed("old.py", "a", 1))
        self.assertEqual(sm.text("new.py", "b", 2), "y = 2")
        self.assertEqual(sm.text("new.py", "a", 1), "")

    def test_unknown_file_is_identity_and_names_normalized(self):
        sm = SrcMap.build({"pkg/Mod.py": ("a = 1\nb = 2\n", "a = 1\nb = 3\n")})
        self.assertEqual(sm.line_key("b", "other.py", 4), 4)
        self.assertEqual(sm.b_to_a("other.py", 4), 4)
        self.assertFalse(sm.is_changed("other.py", "a", 4))
        self.assertTrue(sm.is_changed("pkg/Mod.py", "b", 2))
        if sys.platform == "win32":  # names compare like paths (normcase)
            self.assertTrue(sm.is_changed("PKG\\mod.py", "b", 2))
            self.assertEqual(sm.line_key("a", "pkg\\mod.py", 2), ("Lmod", "pkg/Mod.py", 2))

    def test_empty_and_identical(self):
        sm = SrcMap.build({})
        self.assertEqual(sm.files, {})
        same = SrcMap.build({"f.py": (V1, V1)})
        n = len(split_lines(V1))
        self.assertEqual(keys(same, "a", "f.py", n), list(range(1, n + 1)))
        self.assertEqual(keys(same, "b", "f.py", n), list(range(1, n + 1)))


class TestTwoRevisionsEndToEnd(TempDirMixin, unittest.TestCase):
    """Record V1 and V2 from two directories (like two worktrees) and analyze
    with the SrcMap: the fork is the EXTRA iteration in A (the last one), with
    no CONTROL from the 3-line shift."""

    def test_extra_iteration_without_spurious_control(self):
        from forkpoint import pipeline
        from forkpoint.datatypes import DivergenceKind
        from forkpoint.modes.runner import record_run, select_process
        from forkpoint.tracefile.reader import read_trace

        traces, runs = [], []
        for side, text in (("a", V1), ("b", V2)):
            d = self.tmp / side
            d.mkdir()
            (d / "totals.py").write_text(text, encoding="utf-8")
            res = record_run([sys.executable, "totals.py"], Options(timeout=120), self.tmp / f"run-{side}",
                             cwd=d, root=str(d), env_extra={"PYTHONHASHSEED": "0"})
            t = read_trace(select_process(res).path)
            traces.append(t)
            runs.append(pipeline.run_info_from(res, select_process(res), t, side.upper()))
        ta, tb = traces
        sm = SrcMap.build({"totals.py": (ta.source_text("totals.py"), tb.source_text("totals.py"))})
        rep = pipeline.analyze(ta, tb, mode="git", options=Options(), run_a=runs[0], run_b=runs[1], srcmap=sm)
        kinds = [d.kind for d in rep.divergences]
        self.assertNotIn(DivergenceKind.CONTROL, kinds)
        fork = rep.fork
        self.assertIsNotNone(fork)
        self.assertEqual(fork.kind, DivergenceKind.EXTRA_ITERATION)
        self.assertEqual(fork.side, "a")
        self.assertEqual(fork.a.line, 6)
        self.assertEqual(fork.detail["header_value"], "i=3")
        self.assertEqual(fork.detail["index"], 3)
        self.assertIn(fork.b.line, (9, 10))  # inside B's (shifted) loop
        self.assertEqual(rep.runs["A"].exit, 0)
        self.assertEqual(rep.files["totals.py"]["B"], tb.source_text("totals.py"))

        # without the SrcMap the shift breaks the alignment of the loop
        plain = pipeline.analyze(ta, tb, mode="run", options=Options(), run_a=runs[0], run_b=runs[1])
        self.assertNotEqual([(d.kind, d.a and d.a.line) for d in plain.divergences],
                            [(d.kind, d.a and d.a.line) for d in rep.divergences])


if __name__ == "__main__":
    unittest.main()
