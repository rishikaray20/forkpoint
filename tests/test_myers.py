"""align/myers.py: LCS optimality vs brute force, script invariants, D-cap fallback."""

from __future__ import annotations

import random
import time
import unittest

from forkpoint.align.myers import DEFAULT_D_CAP, diff, lcs_pairs, ops, patience_anchors


def lcs_len(a, b) -> int:
    """Brute-force DP LCS length."""
    n, m = len(a), len(b)
    prev = [0] * (m + 1)
    for i in range(n):
        cur = [0] * (m + 1)
        for j in range(m):
            cur[j + 1] = prev[j] + 1 if a[i] == b[j] else max(prev[j + 1], cur[j])
        prev = cur
    return prev[m]


class ScriptChecks:
    def check_script(self, a, b, script):
        """Invariants 1-4 of the module docstring (common subsequence)."""
        ai, bj = [], []
        prev_tag = None
        for h in script:
            tag, i, j, n = h
            self.assertIn(tag, "=-+")
            self.assertGreaterEqual(n, 1, script)
            self.assertNotEqual(tag, prev_tag, f"adjacent hunks share a tag: {script}")
            if prev_tag == "+":
                self.assertNotEqual(tag, "-", f"'+' before '-' within a change: {script}")
            # i/j are the current positions in a/b
            self.assertEqual(i, len(ai), script)
            self.assertEqual(j, len(bj), script)
            if tag == "=":
                for k in range(n):
                    self.assertEqual(a[i + k], b[j + k])
                ai.extend(range(i, i + n))
                bj.extend(range(j, j + n))
            elif tag == "-":
                ai.extend(range(i, i + n))
            else:
                bj.extend(range(j, j + n))
            prev_tag = tag
        self.assertEqual(ai, list(range(len(a))), "'='/'-' must tile a")
        self.assertEqual(bj, list(range(len(b))), "'='/'+' must tile b")

    def matched(self, script) -> int:
        return sum(n for tag, _, _, n in script if tag == "=")


class TestMyers(ScriptChecks, unittest.TestCase):
    def test_edge_cases(self):
        self.assertEqual(diff([], []), [])
        self.assertEqual(diff([1, 2, 3], [1, 2, 3]), [("=", 0, 0, 3)])
        self.assertEqual(diff([1, 2], []), [("-", 0, 0, 2)])
        self.assertEqual(diff([], [1, 2]), [("+", 0, 0, 2)])
        self.assertEqual(diff("abc", "xyz"), [("-", 0, 0, 3), ("+", 3, 0, 3)])
        self.assertEqual(lcs_pairs([], [1]), [])
        self.assertEqual(lcs_pairs("ab", "ab"), [(0, 0), (1, 1)])

    def test_classic_example(self):
        a, b = "abcabba", "cbabac"
        s = diff(a, b)
        self.check_script(a, b, s)
        self.assertEqual(self.matched(s), 4)

    def test_delete_before_insert_within_change(self):
        s = diff("axc", "ayc")
        self.assertEqual(s, [("=", 0, 0, 1), ("-", 1, 1, 1), ("+", 2, 1, 1), ("=", 2, 2, 1)])

    def test_ops_expansion(self):
        s = diff("axc", "ayzc")
        self.assertEqual(ops(s), [("=", 0, 0), ("-", 1, 1), ("+", 2, 1), ("+", 2, 2), ("=", 2, 3)])

    def test_any_hashable_and_sequences(self):
        a = (("L", 1), ("C", "f.py", "f", 3), ("L", 2))
        b = [("L", 1), ("L", 2)]
        s = diff(a, b)
        self.check_script(a, b, s)
        self.assertEqual(s, [("=", 0, 0, 1), ("-", 1, 1, 1), ("=", 2, 1, 1)])

    def test_random_vs_bruteforce(self):
        rnd = random.Random(1234)
        for case in range(500):
            n, m = rnd.randint(0, 25), rnd.randint(0, 25)
            alpha = rnd.randint(1, 6)
            a = [rnd.randrange(alpha) for _ in range(n)]
            if rnd.random() < 0.4:  # related sequences: b is an edit of a
                b = list(a)
                for _ in range(rnd.randint(0, 6)):
                    op = rnd.random()
                    if op < 0.4 and b:
                        del b[rnd.randrange(len(b))]
                    elif op < 0.8:
                        b.insert(rnd.randint(0, len(b)), rnd.randrange(alpha + 2))
                    elif b:
                        b[rnd.randrange(len(b))] = rnd.randrange(alpha + 2)
            else:
                b = [rnd.randrange(alpha) for _ in range(m)]
            s = diff(a, b)
            with self.subTest(case=case, a=a, b=b):
                self.check_script(a, b, s)
                self.assertEqual(self.matched(s), lcs_len(a, b))
                self.assertEqual(lcs_pairs(a, b), [(i, j) for t, i, j in ops(s) if t == "="])

    def test_deterministic(self):
        rnd = random.Random(7)
        a = [rnd.randrange(4) for _ in range(60)]
        b = [rnd.randrange(4) for _ in range(60)]
        self.assertEqual(diff(a, b), diff(list(a), list(b)))
        self.assertEqual(diff(a, b, d_cap=3), diff(a, b, d_cap=3))


class TestDCapFallback(ScriptChecks, unittest.TestCase):
    def test_fallback_is_valid_common_subsequence(self):
        rnd = random.Random(99)
        for case in range(300):
            n, m = rnd.randint(0, 40), rnd.randint(0, 40)
            alpha = rnd.randint(2, 30)
            a = [rnd.randrange(alpha) for _ in range(n)]
            b = [rnd.randrange(alpha) for _ in range(m)]
            for cap in (0, 1, 3):
                s = diff(a, b, d_cap=cap)
                with self.subTest(case=case, cap=cap, a=a, b=b):
                    self.check_script(a, b, s)
                    self.assertLessEqual(self.matched(s), lcs_len(a, b))

    def test_cap_not_reached_is_optimal(self):
        a = list("the quick brown fox")
        b = list("the quack brown fix")
        self.assertEqual(self.matched(diff(a, b, d_cap=4)), lcs_len(a, b))

    def test_patience_anchors_recover_structure(self):
        # unique markers interleaved with noise that differs completely: the
        # capped run must still match every marker (patience anchors)
        rnd = random.Random(5)
        a, b = [], []
        for k in range(50):
            a.append(("M", k))
            b.append(("M", k))
            a.extend(("x", rnd.randrange(3)) for _ in range(6))
            b.extend(("y", rnd.randrange(3)) for _ in range(6))
        s = diff(a, b, d_cap=10)
        self.check_script(a, b, s)
        matched = {a[i] for t, i, j in ops(s) if t == "="}
        self.assertEqual(matched, {("M", k) for k in range(50)})

    def test_index_pairing_without_anchors(self):
        # no element unique on both sides, D > cap: equal elements at the same
        # offset are matched, nothing else
        a = [1, 2, 1, 2, 1, 2]
        b = [2, 2, 1, 1, 1, 1]
        s = diff(a, b, d_cap=0)
        self.check_script(a, b, s)
        self.assertEqual([(i, j) for t, i, j in ops(s) if t == "="], [(1, 1), (2, 2), (4, 4)])

    def test_patience_anchors(self):
        self.assertEqual(patience_anchors("abcde", "xbdyz"), [(1, 1), (3, 2)])
        # 'a' repeats in a -> not an anchor; LIS keeps the increasing pairs
        self.assertEqual(patience_anchors("abca", "cab"), [(2, 0)])
        anchors = patience_anchors("pqrst", "tsrqp")
        self.assertEqual(len(anchors), 1)
        self.assertEqual(patience_anchors([], [1]), [])
        self.assertEqual(patience_anchors("aab", "abb"), [])
        # increasing in both
        rnd = random.Random(3)
        for _ in range(50):
            a = rnd.sample(range(40), 20)
            b = rnd.sample(range(40), 20)
            an = patience_anchors(a, b)
            self.assertEqual(an, sorted(an))
            self.assertEqual([j for _, j in an], sorted(j for _, j in an))
            for i, j in an:
                self.assertEqual(a[i], b[j])

    def test_large_inputs_small_d_are_fast(self):
        n = 1_000_000
        a = [i % 1000 for i in range(n)]
        b = list(a)
        for pos in (10, 300_000, 700_001, 999_990):
            b[pos] = -pos
        del b[500_000]
        b.insert(800_000, -1)
        t0 = time.perf_counter()
        s = diff(a, b)
        dt = time.perf_counter() - t0
        self.check_script(a, b, s)
        self.assertGreaterEqual(self.matched(s), n - 6)
        self.assertLess(dt, 20.0, f"1M-element diff took {dt:.1f}s")

    def test_completely_different_large_inputs_are_fast(self):
        a = list(range(200_000))
        b = list(range(200_000, 400_000))
        t0 = time.perf_counter()
        s = diff(a, b)
        self.assertEqual(s, [("-", 0, 0, 200_000), ("+", 200_000, 0, 200_000)])
        self.assertLess(time.perf_counter() - t0, 5.0)

    def test_default_cap(self):
        self.assertEqual(DEFAULT_D_CAP, 2000)


if __name__ == "__main__":
    unittest.main()
