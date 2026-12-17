"""record/fingerprint.py: encodings, canonical hashing, caps, robustness."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from tests.support import REPO

from forkpoint.record.fingerprint import (
    LARGE_CONTAINER, canonical, display, encode, encode_tracked, hash12, is_identity_stable, quick_state,
    same_state, scrub, state_unchanged,
)
from forkpoint.record.writer import dump_event


class Entry:
    def __init__(self, key, expires):
        self.key = key
        self.expires = expires


class Slotted:
    __slots__ = ("a", "b")

    def __init__(self, a, b):
        self.a = a
        self.b = b


class Pretty:
    def __init__(self, v):
        self.v = v

    def __repr__(self):
        return f"Pretty({self.v})"


class BadRepr:
    def __repr__(self):
        raise RuntimeError("boom")


class BadEverything:
    def __repr__(self):
        raise RuntimeError("boom")

    @property
    def __dict__(self):  # noqa: D401
        raise RuntimeError("no dict")


class TestScalars(unittest.TestCase):
    def test_short_scalars_are_plain_reprs(self):
        self.assertEqual(encode(5), "5")
        self.assertEqual(encode(None), "None")
        self.assertEqual(encode(True), "True")
        self.assertEqual(encode(1.5), "1.5")
        self.assertEqual(encode("EU "), "'EU '")
        self.assertEqual(encode(b"x"), "b'x'")

    def test_long_string_is_truncated_and_hashed(self):
        s = "x" * 500
        enc = encode(s, repr_len=40)
        self.assertIsInstance(enc, list)
        disp, h, tag = enc
        self.assertLessEqual(len(disp), 40)
        self.assertTrue(disp.endswith("…"))
        self.assertEqual(tag, "str")
        self.assertEqual(len(h), 12)
        # different tail -> different hash, same display
        enc2 = encode("x" * 499 + "y", repr_len=40)
        self.assertEqual(enc2[0], disp)
        self.assertNotEqual(enc2[1], h)

    def test_huge_int_does_not_raise(self):
        enc = encode(10 ** 6000)
        self.assertIsInstance(enc, list)
        self.assertEqual(enc[2], "int")

    def test_identity_stable(self):
        self.assertTrue(is_identity_stable(3))
        self.assertTrue(is_identity_stable("s"))
        self.assertTrue(is_identity_stable((1, "a")))
        self.assertTrue(is_identity_stable(len))
        self.assertTrue(is_identity_stable(json))
        self.assertFalse(is_identity_stable([1]))
        self.assertFalse(is_identity_stable((1, [2])))
        self.assertFalse(is_identity_stable(Entry("a", 1)))


class TestAddresses(unittest.TestCase):
    def test_scrub(self):
        self.assertEqual(scrub("<x at 0x000001AB34CD56EF>"), "<x at 0x…>")
        self.assertEqual(scrub("0x12"), "0x12")  # too short to be an address

    def test_object_display_and_hash_are_address_free(self):
        a, b = object(), object()
        ea, eb = encode(a), encode(b)
        self.assertIn("0x…", ea[0])
        self.assertEqual(ea, eb)

    def test_function_encoding_stable(self):
        def f():
            pass

        e = encode(f)
        self.assertNotRegex(e[0], r"0x[0-9a-fA-F]{6,}")
        self.assertEqual(e[2], "function")


class TestContainers(unittest.TestCase):
    def test_set_order_invariance_in_process(self):
        self.assertEqual(encode({"b", "a"})[1], encode({"a", "b"})[1])
        self.assertEqual(canonical(frozenset({3, 1, 2})), canonical(frozenset({2, 3, 1})))

    def test_set_order_invariance_across_hash_seeds(self):
        code = (
            "import sys, json; sys.path.insert(0, sys.argv[1]);"
            "from forkpoint.record.fingerprint import encode;"
            "s = {'alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot'};"
            "print(json.dumps([encode(s), list(s)]))"
        )
        outs = []
        for seed in ("1", "2", "3", "4"):
            env = dict(**__import__("os").environ, PYTHONHASHSEED=seed)
            r = subprocess.run([sys.executable, "-c", code, str(REPO)], capture_output=True, text=True,
                               env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(json.loads(r.stdout))
        hashes = {o[0][1] for o in outs}
        self.assertEqual(len(hashes), 1, "set hash must not depend on PYTHONHASHSEED")
        orders = {tuple(o[1]) for o in outs}
        self.assertGreater(len(orders), 1, "precondition: iteration order varies with the seed")

    def test_dict_order_invariance(self):
        self.assertEqual(encode({"a": 1, "b": 2})[1], encode({"b": 2, "a": 1})[1])

    def test_list_order_matters(self):
        self.assertNotEqual(encode([1, 2])[1], encode([2, 1])[1])
        self.assertNotEqual(encode([1, 2])[1], encode((1, 2))[1])

    def test_display_is_repr_like(self):
        self.assertEqual(display([1, "a", None]), "[1, 'a', None]")
        self.assertEqual(display((1,)), "(1,)")
        self.assertEqual(display({"k": [1]}), "{'k': [1]}")
        self.assertEqual(display(set()), "set()")

    def test_display_truncated(self):
        d = display(list(range(1000)), repr_len=30)
        self.assertLessEqual(len(d), 30)
        self.assertTrue(d.endswith("…"))

    def test_element_cap_bounds_display_not_hash(self):
        a = list(range(200))
        b = list(range(200))
        b[150] = -1
        # max_elems bounds the display only; the hash covers every element
        self.assertEqual(encode(a, max_elems=64)[0], encode(b, max_elems=64)[0])
        self.assertNotEqual(encode(a, max_elems=64)[1], encode(b, max_elems=64)[1])
        self.assertNotEqual(encode(a)[1], encode(a + [1])[1])
        d = {f"k{i}": i for i in range(100)}
        d2 = dict(d)
        d2["k99"] = -1
        self.assertNotEqual(encode(d)[1], encode(d2)[1])
        t = tuple(range(300))
        self.assertNotEqual(encode(t)[1], encode(t[:-1] + (-1,))[1])

    def test_depth_cap_bounds_display_not_hash(self):
        deep1 = [[[[[[1]]]]]]
        deep2 = [[[[[[2]]]]]]
        self.assertEqual(encode(deep1, max_depth=3)[0], encode(deep2, max_depth=3)[0])
        self.assertNotEqual(encode(deep1, max_depth=3)[1], encode(deep2, max_depth=3)[1])

    def test_large_container_is_sampled(self):
        big = list(range(LARGE_CONTAINER + 10))
        self.assertEqual(encode(big)[2], "list")
        self.assertNotEqual(encode(big)[1], encode(big + [1])[1])  # length always counts

    def test_cycles(self):
        x: list = [1]
        x.append(x)
        enc = encode(x)
        self.assertIsInstance(enc, list)
        d: dict = {}
        d["self"] = d
        self.assertIsInstance(encode(d), list)

    def test_large_set_does_not_explode(self):
        s = set(range(20000))
        enc = encode(s)
        self.assertEqual(enc[2], "set")


class TestInstances(unittest.TestCase):
    def test_default_repr_instance_shows_fields(self):
        e = Entry("a", 1734.0)
        enc = encode(e)
        self.assertEqual(enc[0], "<Entry expires=1734.0 key='a'>")
        self.assertEqual(enc[2], "Entry")

    def test_field_change_changes_hash(self):
        e = Entry("a", 1.0)
        h1 = encode(e)[1]
        e.expires = 2.0
        self.assertNotEqual(encode(e)[1], h1)
        self.assertEqual(encode(Entry("a", 2.0))[1], encode(e)[1])

    def test_slots(self):
        self.assertNotEqual(encode(Slotted(1, 2))[1], encode(Slotted(1, 3))[1])
        self.assertIn("a=1", encode(Slotted(1, 2))[0])

    def test_custom_repr_used(self):
        self.assertEqual(encode(Pretty(3))[0], "Pretty(3)")
        self.assertNotEqual(encode(Pretty(3))[1], encode(Pretty(4))[1])

    def test_repr_exceptions_swallowed(self):
        enc = encode(BadRepr())
        self.assertIn("unrepr-able", enc[0])
        enc2 = encode([BadRepr(), 1])
        self.assertIn("unrepr-able", enc2[0])
        enc3 = encode(BadEverything())
        self.assertIn("unrepr-able", enc3[0])

    def test_hash12_format(self):
        h = hash12("abc")
        self.assertRegex(h, r"^[0-9a-f]{12}$")


class TestQuickState(unittest.TestCase):
    def test_list(self):
        xs = [1, "a", None]
        st = quick_state(xs)
        self.assertTrue(state_unchanged(st, xs))
        self.assertTrue(same_state(st, quick_state(xs)))
        xs[0] = 1000000
        self.assertFalse(state_unchanged(st, xs))
        xs.append(2)
        self.assertFalse(state_unchanged(quick_state([1000000, "a", None]), xs))

    def test_nested_containers_signed_one_level(self):
        inner = [1]
        xs = [inner]
        st = quick_state(xs)
        self.assertIsNotNone(st)
        self.assertTrue(state_unchanged(st, xs))
        inner.append(2)  # in-place change of the nested list is detected
        self.assertFalse(state_unchanged(st, xs))
        deep = [[[1]]]  # nested levels are signed too (fixer round 5, up to SIG_DEPTH)
        st = quick_state(deep)
        self.assertIsNotNone(st)
        self.assertTrue(state_unchanged(st, deep))
        deep[0][0].append(2)
        self.assertFalse(state_unchanged(st, deep))
        v = [1]
        for _ in range(10):
            v = [v]
        self.assertIsNone(quick_state(v))  # deeper than SIG_DEPTH: no signature
        self.assertIsNone(quick_state(object()))

    def test_sampled_signature_for_huge_containers(self):
        big = list(range(LARGE_CONTAINER + 1))
        st = quick_state(big)
        self.assertEqual(st[0], "~")
        self.assertTrue(state_unchanged(st, big))
        big.append(1)
        self.assertFalse(state_unchanged(st, big))

    def test_dict_and_instance(self):
        d = {"a": 1}
        st = quick_state(d)
        self.assertTrue(state_unchanged(st, d))
        d["a"] = 2
        self.assertFalse(state_unchanged(st, d))
        e = Entry("k", 1.0)
        st = quick_state(e)
        self.assertTrue(state_unchanged(st, e))
        e.expires = 2.0
        self.assertFalse(state_unchanged(st, e))
        # custom repr: signed by its fields (repr is not re-run while they are unchanged)
        p = Pretty(1)
        st = quick_state(p)
        self.assertTrue(state_unchanged(st, p))
        p.v = 2
        self.assertFalse(state_unchanged(st, p))
        self.assertIsNone(quick_state(Slotted(1, 2)))

    def test_type_change(self):
        self.assertFalse(state_unchanged(quick_state([1]), (1,)))
        self.assertFalse(state_unchanged(None, [1]))


class TestTracked(unittest.TestCase):
    """encode_tracked must give exactly encode()'s result, incrementally."""

    def check(self, v, prev=(None, None)):
        enc, sig, inc = encode_tracked(v, *prev)
        self.assertEqual(enc, encode(v))
        return sig, inc

    def test_list_append_incremental(self):
        xs = []
        st = self.check(xs)
        for i in range(50):
            xs.append(i if i % 3 else str(i))
            st = self.check(xs, st)
            self.assertIsNotNone(st[1])
        xs[10] = "changed"  # in-place change -> full re-encode, still exact
        self.check(xs, st)

    def test_dict_insert_and_update_incremental(self):
        d = {}
        st = self.check(d)
        for i in range(40):
            d[f"k{i}"] = i
            st = self.check(d, st)
            d["k0"] = i * 2
            st = self.check(d, st)
        del d["k5"]
        self.check(d, st)

    def test_set_add_incremental(self):
        s = set()
        st = self.check(s)
        for i in range(40):
            s.add(f"x{i}")
            st = self.check(s, st)
        s.discard("x3")
        self.check(s, st)

    def test_mixed_falls_back(self):
        e = Entry("a", 1.0)
        self.check([e, 1])
        self.check({"a": [1, 2]})


class TestRobustness(unittest.TestCase):
    def test_base_exception_in_repr_swallowed(self):
        class ExitRepr:
            def __repr__(self):
                raise SystemExit(7)

        class GenExit:
            def __repr__(self):
                raise GeneratorExit()

        self.assertIn("unrepr-able", encode(ExitRepr())[0])
        self.assertIn("unrepr-able", encode([GenExit()])[0])
        self.assertIn("unrepr-able", display(ExitRepr()))

    def test_repr_called_once_per_encode(self):
        calls = []

        class Counting:
            def __repr__(self):
                calls.append(1)
                return f"Counting({len(calls)})"

        enc = encode(Counting())
        self.assertEqual(len(calls), 1)
        self.assertEqual(enc[0], "Counting(1)")
        self.assertEqual(enc[1], hash12("Counting(1)"))

    def test_container_subclass_display_uses_own_repr(self):
        from collections import Counter, OrderedDict, namedtuple

        P = namedtuple("P", "x y")
        self.assertEqual(encode(P(1, 2))[0], "P(x=1, y=2)")
        self.assertEqual(encode(Counter("hello"))[0], repr(Counter("hello")))
        self.assertEqual(encode(OrderedDict(a=1))[0], repr(OrderedDict(a=1)))
        # content still decides the hash
        self.assertNotEqual(encode(P(1, 2))[1], encode(P(1, 3))[1])


class TestDumpEvent(unittest.TestCase):
    def test_matches_json(self):
        cases = [
            ["L", 1, 2, {"x": "1", "y": ["<a \"q\" é>", "abc123abc123", "set"], "z": None}],
            ["O", 1, "1", "h\u00e9llo\n\ud800"],
            ["C", 1, 0, 1, 0, {}],
            ["C", 1, 0, 1, 0, {}, "lib"],
            ["X", 1, 2, "E", "m\\"],
            ["T", 3],
        ]
        for a in cases:
            self.assertEqual(dump_event(a), json.dumps(a, ensure_ascii=True, separators=(",", ":")))
        self.assertEqual(json.loads(dump_event(["R", 1, 2, 1.5, True])), ["R", 1, 2, 1.5, True])


if __name__ == "__main__":
    unittest.main()
