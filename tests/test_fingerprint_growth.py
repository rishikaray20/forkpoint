"""record/fingerprint.py: EQUAL-tier change tracking is amortized O(1) per
observation for growing containers (docs/INTERFACES.md D10).

Before: every observation of a list/dict/set with 257..10,000 elements
compared (and on growth re-sliced / re-listed) every element, so a loop that
grew a container one element per step was quadratic (tests/test_perf
growing-container ratio 2.7-3.1 for 2x the steps). Now appends, removals at
the end, new dict keys and set additions are tracked from the ends (plus the
frame's locals for sets), with an amortized full verification."""

from __future__ import annotations

import math
import time
import unittest

from forkpoint.record import fingerprint as fp
from forkpoint.record.fingerprint import encode, encode_tracked, quick_state, state_unchanged


class Tracker:
    """The recorder's per-variable loop: state_unchanged, else encode_tracked."""

    def __init__(self, v, hints=None):
        self.v = v
        self.hints = hints
        self.enc, self.sig, self.inc = encode_tracked(v)

    def observe(self):
        if self.sig is not None and state_unchanged(self.sig, self.v):
            return self.enc
        self.enc, self.sig, self.inc = encode_tracked(self.v, self.sig, self.inc, hints=self.hints)
        return self.enc


class TestExactForGrowth(unittest.TestCase):
    """Growth patterns are seen at once and hash exactly like encode()."""

    def test_list_append_extend_pop(self):
        xs = list(range(300))
        tr = Tracker(xs)
        for i in range(2500):
            if i % 7 == 3:
                xs.pop()
            elif i % 11 == 5:
                del xs[-3:]
            elif i % 13 == 1:
                xs.extend(["a", 2.5, None])
            else:
                xs.append(i)
            self.assertEqual(tr.observe(), encode(xs), i)
            self.assertEqual(tr.observe(), encode(xs), i)  # unchanged observation
        self.assertIsInstance(tr.sig, fp._Eq)

    def test_dict_new_keys_and_recent_updates(self):
        d = {f"k{i}": i for i in range(300)}
        tr = Tracker(d)
        for i in range(500):
            d[f"n{i}"] = i
            if i % 5 == 0:
                d[f"n{i - 3}" if i > 3 else "k299"] = -i  # a recent key (last EDGE)
            if i % 9 == 0:
                d["k3"] = i  # a head key
            self.assertEqual(tr.observe(), encode(d), i)
            self.assertEqual(tr.observe(), encode(d), i)

    def test_set_add_discard(self):
        s = set(range(0, 600, 2))
        tr = Tracker(s)
        for i in range(600):
            x = f"s{i}"
            tr.hints = [("i", i), ("x", x)]
            s.add(x)  # explained by a local: O(locals)
            self.assertEqual(tr.observe(), encode(s), i)
            if i % 3 == 0:
                s.add(i * 1000 + 1)  # not a local: one C-level set difference
                self.assertEqual(tr.observe(), encode(s), i)
            if i % 4 == 0:
                s.discard(f"s{i // 2}")
                self.assertEqual(tr.observe(), encode(s), i)
            self.assertEqual(tr.observe(), encode(s), i)

    def test_shrink_below_and_grow_past_exact_limit(self):
        xs = list(range(fp.EXACT_LIMIT + 5))
        tr = Tracker(xs)
        for _ in range(12):
            xs.pop()
            self.assertEqual(tr.observe(), encode(xs))
        for i in range(30):
            xs.append(i)
            self.assertEqual(tr.observe(), encode(xs))


class TestAmortizedVerification(unittest.TestCase):
    """Changes that keep the length and the end elements are seen at the
    next full comparison: within ceil(n / budget) observations."""

    def lag(self, v, mutate, n):
        tr = Tracker(v)
        for _ in range(3):
            tr.observe()
        mutate()
        for k in range(1, n + 2):
            if tr.observe() == encode(v):
                return k
        return None

    def test_middle_list_change_bounded(self):
        n = 6000
        xs = list(range(n))
        k = self.lag(xs, lambda: xs.__setitem__(3000, -1), math.ceil(n / fp.LIST_VERIFY_BUDGET))
        self.assertIsNotNone(k)
        self.assertLessEqual(k, math.ceil(n / fp.LIST_VERIFY_BUDGET))

    def test_small_lists_stay_exact(self):
        xs = list(range(fp.LIST_VERIFY_BUDGET))
        self.assertEqual(self.lag(xs, lambda: xs.__setitem__(1000, -1), 1), 1)

    def test_middle_dict_value_bounded(self):
        n = 3000
        d = {i: i for i in range(n)}
        k = self.lag(d, lambda: d.__setitem__(1500, "x"), math.ceil(n / fp.VERIFY_BUDGET))
        self.assertIsNotNone(k)
        self.assertLessEqual(k, math.ceil(n / fp.VERIFY_BUDGET))

    def test_set_replacement_bounded(self):
        n = 3000
        s = set(range(n))

        def swap():
            s.discard(1500)
            s.add(-1)

        k = self.lag(s, swap, math.ceil(n / fp.VERIFY_BUDGET))
        self.assertIsNotNone(k)
        self.assertLessEqual(k, math.ceil(n / fp.VERIFY_BUDGET))

    def test_immutable_tuple_same_object(self):
        t = tuple(range(5000))
        st = quick_state(t)
        self.assertTrue(state_unchanged(st, t))
        self.assertTrue(state_unchanged(st, tuple(range(5000))))  # equal new object
        self.assertFalse(state_unchanged(st, tuple(range(4999)) + (-1,)))


class TestGrowthIsLinear(unittest.TestCase):
    """In-process timing of the recorder's per-variable loop: doubling the
    steps of a growing container must not quadruple the time (it did)."""

    def run_growth(self, n, kind):
        v = {"list": [], "dict": {}, "set": set()}[kind]
        tr = Tracker(v)
        t0 = time.perf_counter()
        for i in range(n):
            tr.observe()
            if kind == "list":
                v.append(i)
            elif kind == "dict":
                v[i] = i
            else:
                tr.hints = [("i", i)]
                v.add(i)
            tr.observe()
            tr.observe()
        return time.perf_counter() - t0

    def test_ratio(self):
        for kind in ("list", "dict", "set"):
            with self.subTest(kind=kind):
                t1 = min(self.run_growth(2500, kind) for _ in range(3))
                t2 = min(self.run_growth(10000, kind) for _ in range(3))
                # linear: 4x; the old quadratic code: ~10-14x here
                self.assertLess(t2 / t1, 6.5, f"{kind}: {t1:.3f}s -> {t2:.3f}s")


if __name__ == "__main__":
    unittest.main()
