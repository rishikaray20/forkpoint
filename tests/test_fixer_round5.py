"""Regression tests for the fifth fixer round (numeric / OO / CLI findings).

* an RNG or clock reached through a parameter, a default argument or a
  variable is RANDOM / TIME (value aliases), and an UNKNOWN origin's
  reproduce line says it may not reproduce;
* a set reached by subscript (``for v in groups[g]``, ``adj = defaultdict(set)``)
  is SET_ORDER, and a dict whose only order difference is a nested set does
  not count as another insertion order;
* a dict with container values (cut displays) whose keys were inserted in
  set order is followed to its insertion loop;
* a parameter default bound in a loop (``lambda s, lab=lab: lab`` called as
  ``m(sample)``) is followed to the def-line run that bound it;
* ``for x in self.pending`` is SET_ORDER even when the instance display is
  cut before the field (the class's own assignments give its type);
* a value bound by ``except E as e`` is linked to the raise that made it;
* the walk follows an object built by a constructor into ``__init__``
  (``t = Ticket(0)``, ``[Ticket(i) for i in r]``, ``xs.append(Ticket(i))``),
  a class attribute (``Cfg.LIMIT``, ``self.LIMIT`` from a base class) into the
  class body, and the receiver of a method called through a variable
  (``handler = getattr(self, ...); handler(x)``);
* --mask-time masks the logging module's default asctime (``,701`` millis);
* a big container nested in a small one (``{"counts": {N entries}}``, a list
  of such dicts) gets a change signature, so recording is linear, not
  quadratic; lists of small tuples grow incrementally; builtin containers
  of plain scalars encode through repr() (same result); runs cut short
  (timeout) say so above the fork;
* Windows: a child run from a console gets PYTHONIOENCODING=utf-8 (as without
  forkpoint), and a UnicodeEncodeError crash gets a hint in the warnings;
* --float-tol never equates two ints, applies to printed output lines, and
  the viewer shows chain links with exact values;
* ``record`` pins PYTHONHASHSEED=0 like ``run``; ``diff`` warns about traces
  recorded without the same fixed seed;
* a request passed through middleware closures (``m(r, n)`` where ``m`` is a
  variable holding a function) is followed to the caller's argument;
* a CONTROL at ``return f(x)`` in a ``try`` that B leaves through ``except``
  does not precede the ``if`` inside f that raised (it is observed when the
  call returns);
"""

from __future__ import annotations

import unittest

from forkpoint.cause import sources
from forkpoint.datatypes import Origin
from tests.support import TempDirMixin
from tests.test_analysis_fixes import okind, origin, pair, seeds_with_different_first, write


class ValueAliases(unittest.TestCase):
    def test_module_parameter(self):
        src = "def draw(rng):\n    return rng.random()\n"
        m = sources.match_source(src, 2, {"rng": "module"}, {"rng": "<module 'random' from 'x/random.py'>"})
        self.assertIsNotNone(m)
        self.assertIs(m.origin, Origin.RANDOM)
        self.assertEqual(m.detail["call"], "random.random")

    def test_clock_default_argument(self):
        src = "def left(deadline, clock=None):\n    return deadline - clock()\n"
        m = sources.match_source(src, 2, {"clock": "builtin_function_or_method"},
                                 {"clock": "<built-in function perf_counter>", "deadline": "0.0"})
        self.assertIs(m.origin, Origin.TIME)
        self.assertEqual(m.detail["call"], "time.perf_counter")

    def test_bound_method_variable(self):
        src = "pick = None\nv = pick(['a', 'b'])\n"
        m = sources.match_source(src, 2, {"pick": "method"},
                                 {"pick": "<bound method Random.choice of <random.Random object at 0x…>>"})
        self.assertIs(m.origin, Origin.RANDOM)
        self.assertEqual(m.detail["call"], "random.choice")

    def test_user_function_is_not_aliased(self):
        src = "def f(fn):\n    return fn([1, 2])\n"
        self.assertIsNone(sources.match_source(src, 2, {"fn": "function"}, {"fn": "<function gauss at 0x…>"}))
        self.assertEqual(sources.value_aliases({"f": "<function f at 0x…>", "x": "3"}), {})


class AliasedNondeterminismEndToEnd(TempDirMixin, unittest.TestCase):
    def test_random_module_passed_as_parameter(self):
        write(self.tmp, {"m.py": """
            import random
            def draw(rng):
                return rng.random()
            v = draw(random)
            print(v)
        """})
        rep = pair(self.tmp, ["m.py"], ["m.py"])
        self.assertEqual(okind(rep), "RANDOM", origin(rep))

    def test_clock_default_argument(self):
        write(self.tmp, {"c.py": """
            import time
            def left(deadline, clock=time.perf_counter):
                return deadline - clock()
            v = left(0.0)
            print(v)
        """})
        rep = pair(self.tmp, ["c.py"], ["c.py"])
        self.assertEqual(okind(rep), "TIME", origin(rep))


WORDS = ["alpha", "beta", "gamma", "delta", "eps"]


class SetThroughSubscript(TempDirMixin, unittest.TestCase):
    def test_elem_type(self):
        self.assertEqual(sources.elem_type("{'k': {'alpha', 'beta'}}"), "set")
        self.assertEqual(sources.elem_type("defaultdict(<class 'set'>, {'a': {('b', 1)}})"), "set")
        self.assertEqual(sources.elem_type("[{1, 2}, set()]"), "set")
        self.assertIsNone(sources.elem_type("{'a': 1, 'b': {2}}"))
        self.assertEqual(sources.elem_type("{'a': {'x': 1}}"), "dict")
        self.assertEqual(sources.elem_type("{'a': {'b', 'c'}, 'd': {'e…"), "set")

    def test_match_subscript(self):
        src = "def f(groups, g):\n    for name in groups[g]:\n        return name\n"
        m = sources.match_source(src, 2, {"groups": "dict"}, {"groups": "{'k': {'a', 'b'}}", "g": "'k'"})
        self.assertIs(m.origin, Origin.SET_ORDER)
        src = "def f(groups, g):\n    for name in sorted(groups[g]):\n        return name\n"
        self.assertIsNone(sources.match_source(src, 2, {"groups": "dict"}, {"groups": "{'k': {'a', 'b'}}"}))

    def test_for_over_subscripted_set(self):
        sa, sb = seeds_with_different_first(WORDS)
        write(self.tmp, {"sub.py": f"""
            groups = {{"k": set({WORDS!r})}}
            def first_member(g):
                for name in groups[g]:
                    return name
            print(first_member("k"))
        """})
        rep = pair(self.tmp, ["sub.py"], ["sub.py"], seeds=(sa, sb))
        o = origin(rep)
        self.assertEqual(o.origin, Origin.SET_ORDER, o)
        self.assertEqual(o.line, 3)

    def test_dict_with_container_values_in_set_order(self):
        sa, sb = seeds_with_different_first(WORDS)
        write(self.tmp, {"d.py": f"""
            def build():
                scores = {{}}
                for t in set({WORDS!r}):
                    scores[t] = {{"n": len(t), "total": len(t) * 1.5, "pad": "x" * 40}}
                return scores
            def total(scores):
                acc = ""
                for k in scores:
                    acc += k[0]
                return acc
            print(total(build()))
        """})
        rep = pair(self.tmp, ["d.py"], ["d.py"], seeds=(sa, sb))
        o = origin(rep)
        self.assertEqual(o.origin, Origin.SET_ORDER, o)
        self.assertEqual(o.line, 3)


class DefaultArgument(TempDirMixin, unittest.TestCase):
    def test_lambda_default_in_set_loop(self):
        labels = ["cat", "dog", "fox", "owl"]
        sa, sb = seeds_with_different_first(labels)
        write(self.tmp, {"vote.py": f"""
            def predictions(models, sample):
                out = []
                for m in models:
                    out.append(m(sample))
                return out
            models = []
            for lab in set({labels!r}):
                models.append(lambda s, lab=lab: lab)
            print(predictions(models, 1)[0])
        """})
        rep = pair(self.tmp, ["vote.py"], ["vote.py"], seeds=(sa, sb))
        self.assertTrue(any(k.startswith("out:") for k in rep.chains))
        for key, ch in rep.chains.items():
            if key.startswith("out:"):
                self.assertIsNotNone(ch.origin, key)
                self.assertEqual(ch.origin.origin, Origin.SET_ORDER, (key, ch.origin))
                self.assertEqual(ch.origin.line, 7)

    def test_defuse_keeps_lambda_default_names(self):
        from forkpoint.cause.defuse import DefUse

        du = DefUse(lambda _f: "models.append(lambda s, lab=lab: lab + s)\n")
        self.assertEqual(du.at("x.py", 1).uses, frozenset({"models", "lab"}))


class ExceptAs(TempDirMixin, unittest.TestCase):
    def test_except_as_links_to_raise(self):
        words = ["alpha", "beta", "gamma"]
        sa, sb = seeds_with_different_first(words)
        write(self.tmp, {"exc.py": f"""
            import sys
            class AppError(Exception):
                pass
            def validate(kind):
                allowed = set({words!r})
                if kind not in allowed:
                    raise AppError("bad " + kind + "; allowed: " + ",".join(allowed))
                return kind
            try:
                validate("zeta")
            except AppError as e:
                msg = str(e)
                print("error:", msg)
        """})
        rep = pair(self.tmp, ["exc.py"], ["exc.py"], seeds=(sa, sb))
        outs = [k for k in rep.chains if k.startswith("out:")]
        self.assertTrue(outs)
        for k in outs:
            o = rep.chains[k].origin
            self.assertEqual(o.origin, Origin.SET_ORDER, (k, o))
            self.assertEqual(o.line, 7)
            self.assertIn(11, [st.line for st in rep.chains[k].steps])


class SetAttributeCutDisplay(TempDirMixin, unittest.TestCase):
    def test_long_instance_display(self):
        ids = ["tx-a1", "tx-b2", "tx-c3"]
        sa, sb = seeds_with_different_first(ids)
        write(self.tmp, {"s4.py": f"""
            class Settlement:
                def __init__(self):
                    self.config = {{"region": "eu-west-1", "currency": "EUR", "retries": 3, "timeout_s": 30,
                                   "audit": True, "owner": "treasury-team"}}
                    self.pending = set()
                    self.log = []
                def collect(self, ids):
                    for tx_id in ids:
                        self.pending.add(tx_id)
                def run(self):
                    for tx_id in self.pending:
                        self.log.append(tx_id)
                    return self.log
            s = Settlement()
            s.collect({ids!r})
            print(s.run()[0])
        """})
        rep = pair(self.tmp, ["s4.py"], ["s4.py"], seeds=(sa, sb))
        o = origin(rep)
        self.assertEqual(o.origin, Origin.SET_ORDER, o)
        self.assertEqual(o.line, 11)


ACCOUNT = """
    import os, sys
    class Account:
        def __init__(self):
            self.balance = int(os.environ.get("START", "0"))
        def apply(self, kind, amount):
            %s
        def on_withdraw(self, amount):
            if self.balance < amount:
                raise ValueError("insufficient funds")
            self.balance -= amount
    def main():
        acct = Account()
        try:
            acct.apply("withdraw", 10)
        except ValueError as e:
            print("rejected:", e)
            return 1
        print("ok", acct.balance)
        return 0
    sys.exit(main())
"""


class ObjectsAndClasses(TempDirMixin, unittest.TestCase):
    def env_origin(self, src, var="START", val="50"):
        write(self.tmp, {"p.py": src})
        rep = pair(self.tmp, ["p.py"], ["p.py"], env_a={var: val})
        o = origin(rep)
        self.assertIsNotNone(o)
        self.assertEqual(o.origin, Origin.ENV, o)
        self.assertEqual(o.detail.get("name"), var)
        return o

    def test_constructor_direct_method(self):
        o = self.env_origin(ACCOUNT % "self.on_withdraw(amount)")
        self.assertEqual(o.line, 4)

    def test_getattr_dispatch(self):
        o = self.env_origin(ACCOUNT % 'handler = getattr(self, "on_" + kind)\n            handler(amount)')
        self.assertEqual(o.line, 4)

    def test_constructor_in_comprehension_and_append(self):
        for build in ("tickets = [Ticket(i) for i in range(2)]",
                      "tickets = []\n" + " " * 24 + "for i in range(2):\n" + " " * 28 + "tickets.append(Ticket(i))"):
            with self.subTest(build=build):
                o = self.env_origin(f"""
                    import os
                    class Ticket:
                        def __init__(self, n):
                            self.n = n
                            self.limit = int(os.environ.get("LIM", "1"))
                    def main():
                        {build}
                        for t in tickets:
                            if t.n >= t.limit:
                                return 1
                        return 0
                    raise SystemExit(main())
                """, "LIM", "5")
                self.assertEqual(o.line, 5)

    def test_class_attribute(self):
        for read, base in (("Cfg.LIMIT", ""), ("self.LIMIT", "(Cfg)")):
            with self.subTest(read=read):
                o = self.env_origin(f"""
                    import os, sys
                    class Cfg:
                        LIMIT = int(os.environ.get("LIMIT", "10"))
                    class Job{base}:
                        def __init__(self, size):
                            self.size = size
                        def too_big(self):
                            return self.size > {read}
                    sys.exit(1 if Job(12).too_big() else 0)
                """, "LIMIT", "20")
                self.assertEqual(o.line, 3)


class MaskTimeLogging(unittest.TestCase):
    def test_logging_asctime(self):
        from forkpoint.align.normalize import Comparator

        c = Comparator(mask_time=True)
        a = "2026-12-17 10:39:29,701 INFO app: started"
        b = "2026-12-17 10:39:29,950 INFO app: started"
        self.assertTrue(c.equal_text(a, b))
        self.assertIsNone(c.first_text_diff(a, b))
        self.assertTrue(c.equal_text("10:39:29,701 x", "11:00:01,002 x"))
        self.assertFalse(Comparator().equal_text(a, b))
        # a CSV field after a timestamp is not eaten as milliseconds
        self.assertFalse(c.equal_text("2026-12-17 10:39:29,4200", "2026-12-17 10:39:29,4300"))


class NestedSignatures(TempDirMixin, unittest.TestCase):
    def test_signature_of_nested_big_dict(self):
        from forkpoint.record.fingerprint import quick_state, state_unchanged

        inner = {f"w{i}": i for i in range(3000)}
        res = {"chunk": 1, "counts": inner}
        st = quick_state(res)
        self.assertIsNotNone(st)
        self.assertTrue(state_unchanged(st, res))
        inner["new"] = 1  # a new key changes the length: seen at once
        self.assertFalse(state_unchanged(st, res))
        lst = [{"k": i, "counts": dict(inner)} for i in range(3)]
        st = quick_state(lst)
        self.assertIsNotNone(st)
        self.assertTrue(state_unchanged(st, lst))
        lst[1]["counts"]["w0"] = -1  # an edge value of a nested EQUAL-tier dict
        self.assertFalse(state_unchanged(st, lst))

    def test_recording_is_linear(self):
        import time

        from tests.test_analysis_fixes import record

        write(self.tmp, {"nested.py": """
            import sys
            N = int(sys.argv[1])
            res = {"chunk": 1, "counts": {f"w{i}": i % 7 for i in range(N)}}
            n = 0
            for w, c in res["counts"].items():
                n += c
            print(n)
        """})
        t0 = time.perf_counter()
        _r, _p, tr = record(self.tmp, ["nested.py", "4000"], 1)
        took = time.perf_counter() - t0
        self.assertGreater(tr.n_steps, 8000)
        self.assertLess(took, 30.0)  # was ~80 s (every step re-hashed the 4,000-entry dict)


class FastEncodings(unittest.TestCase):
    def test_plain_fast_path_equals_slow_path(self):
        from forkpoint.record import fingerprint as F

        def slow(v, rl=120, me=64, md=3):
            out = F._Out(rl + 1)
            F._disp(v, out, 0, me, md, F._Ctx())
            s = "".join(out.parts)
            disp = s if len(s) <= rl else s[: max(1, rl - 1)] + F.ELLIPSIS
            return [disp, F.hash12(F._canon(v, 0, F._Ctx())), type(v).__name__]

        cyc = [1]
        cyc.append(cyc)
        values = [[1.5, 0.0, 3], [[1, 2], [3, [4, [5]]]], {"a": (1, 2), 3: None, (1, 2): "x" * 200},
                  {1, 2.5, "b"}, frozenset({1}), (1,), [], set(), frozenset(), [True, None, b"x", -0.0],
                  [float("nan"), float("inf")], cyc, list(range(100)), {"k": {"a", "b"}}, [10 ** 5000]]
        for v in values:
            for rl, me, md in ((120, 64, 3), (20, 3, 2), (8, 2, 1)):
                self.assertEqual(F.encode(v, rl, me, md), slow(v, rl, me, md), (v if v is not cyc else "cyc"))

    def test_list_of_tuples_grows_incrementally(self):
        from forkpoint.record import fingerprint as F

        pts, sig, inc = [], None, None
        used = 0
        for i in range(600):
            pts.append((i * 0.5, float(i)))
            enc, sig, inc = F.encode_tracked(pts, sig, inc)
            used += inc is not None
            if i % 97 == 0 or i == 599:
                self.assertEqual(enc, F.encode(pts))
        self.assertGreater(used, 590)
        pts.pop()
        enc, sig, inc = F.encode_tracked(pts, sig, inc)
        self.assertEqual(enc, F.encode(pts))


class CutShortRuns(unittest.TestCase):
    def test_cut_note(self):
        from forkpoint.report import narrate
        from tests.test_termbox import flaky_report

        rep = flaky_report()
        self.assertIsNone(narrate.cut_note(rep))
        rep.runs["A"].timed_out = True
        rep.runs["B"].timed_out = True
        note = narrate.cut_note(rep)
        self.assertIn("Both runs were cut short", note)
        self.assertIn("timed out after", note)
        from tests.test_analysis_fixes import render

        self.assertIn("Both runs were cut short", render(rep).replace("│", " ").replace("\n  ", " "))


class ConsoleEncoding(TempDirMixin, unittest.TestCase):
    def test_console_io_env(self):
        import io
        import os
        from unittest import mock

        from forkpoint.modes import runner

        self.assertEqual(runner.console_io_env({}, streams=(io.StringIO(), io.StringIO())), {})
        with mock.patch("forkpoint.winterm.is_console", return_value=True):
            expect = {"PYTHONIOENCODING": "utf-8"} if os.name == "nt" else {}
            self.assertEqual(runner.console_io_env({}, streams=(object(), object())), expect)
            self.assertEqual(runner.console_io_env({"PYTHONUTF8": "1"}, streams=(object(), object())), {})
            self.assertEqual(runner.console_io_env({"PYTHONIOENCODING": "cp1252"}, streams=(object(),)), {})

    def test_hint_in_report_warnings(self):
        from forkpoint.modes import runner

        err = "Traceback ...\nUnicodeEncodeError: 'charmap' codec can't encode character '\\U0001f422'"
        self.assertIn("PYTHONIOENCODING=utf-8", runner.encoding_hint(err, {}))
        self.assertIsNone(runner.encoding_hint(err, {"PYTHONIOENCODING": "utf-8"}))
        self.assertIsNone(runner.encoding_hint("ValueError: x", {}))
        write(self.tmp, {"emo.py": """
            import sys
            sys.stdout.reconfigure(encoding="cp1252")
            print("turtle \\U0001f422")
        """})
        from forkpoint import pipeline
        from forkpoint.report.model import DiffReport, Summary
        from tests.test_analysis_fixes import record

        ra, _pa, ta = record(self.tmp, ["emo.py"], 1, env={"PYTHONIOENCODING": None, "PYTHONUTF8": None})
        self.assertTrue(any("UnicodeEncodeError" in w for w in ra.warnings), ra.warnings)
        rep = DiffReport()
        rep.summary = Summary()
        pipeline.add_empty_run_warnings(rep, [("A", ra, ta), ("B", ra, ta)])
        self.assertTrue(rep.summary.warnings[0].startswith("run A: the program raised UnicodeEncodeError"))


class RecordPinsHashSeed(TempDirMixin, unittest.TestCase):
    def test_record_pins_and_diff_warns(self):
        import os
        from unittest import mock

        from forkpoint import cli, pipeline
        from forkpoint.tracefile.reader import read_trace

        write(self.tmp, {"s.py": "print(sorted({'a', 'b'}))\n"})
        out = self.tmp / "a.fptrace"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONHASHSEED"}
        with mock.patch.dict(os.environ, env, clear=True):
            cwd = os.getcwd()
            os.chdir(self.tmp)
            try:
                self.assertEqual(cli.main(["record", "-q", "-o", str(out), "--", "python", "s.py"]), 0)
            finally:
                os.chdir(cwd)
        ta = read_trace(str(out))
        self.assertEqual(ta.header["env"].get("PYTHONHASHSEED"), "0")
        self.assertIsNone(pipeline.hashseed_warning(ta, ta))

        class T:
            def __init__(self, seed):
                self.header = {"env": {"PYTHONHASHSEED": seed} if seed is not None else {}}

        self.assertIn("neither trace pinned", pipeline.hashseed_warning(T(None), T(None)))
        self.assertIn("only trace A pinned", pipeline.hashseed_warning(T("0"), T(None)))
        self.assertIn("different PYTHONHASHSEED values (1 vs 2)", pipeline.hashseed_warning(T("1"), T("2")))


class FloatTolerance(unittest.TestCase):
    def test_ints_compare_exactly(self):
        from forkpoint.align.normalize import Comparator

        c = Comparator(float_tol=0.05)
        self.assertFalse(c.equal("16105", "16849"))
        self.assertFalse(c.equal("2000000000", "2000000001"))
        self.assertTrue(c.equal("1.10", "1.11"))
        self.assertTrue(c.equal("100", "100.000001"))  # an int vs a float: tolerance applies
        self.assertFalse(Comparator(float_tol=1e-9).equal("2000000000", "2000000001"))

    def test_output_lines_within_tolerance(self):
        from forkpoint.align.normalize import Comparator

        c = Comparator(float_tol=1e-9)
        a = "n 3\nmean 0.20000000000000004\nresidual 8.88e-16 ok"
        b = "n 3\nmean 0.19999999999999998\nresidual 1.33e-15 ok"
        self.assertIsNone(c.first_text_diff(a, b))
        self.assertTrue(c.lines_equal("x=1.0000000001.", "x=1.0."))
        self.assertIsNotNone(c.first_text_diff("n 3", "n 4"))  # ints: exact
        self.assertIsNotNone(c.first_text_diff("mean 0.2 a", "mean 0.2 b"))
        self.assertIsNotNone(Comparator().first_text_diff(a, b))
        self.assertEqual(Comparator().first_text_diff(a, b)[0], 2)

    def test_viewer_chain_links_compare_exactly(self):
        from pathlib import Path

        js = (Path(__file__).resolve().parents[1] / "forkpoint" / "report" / "viewer" / "viewer.js").read_text(
            encoding="utf-8")
        self.assertIn("encSame(st.a, st.b, true)", js)
        self.assertIn("function encSame(a, b, exact)", js)


class UnknownOriginReproduce(unittest.TestCase):
    def test_unknown_origin_command_is_hedged(self):
        from tests.test_termbox import TestReproduce, repro

        rep = TestReproduce.report(TestReproduce(), "UNKNOWN", "unknown origin (inputs equal)")
        text = repro(rep)
        self.assertIn("PYTHONHASHSEED=3117 python run_report.py", text)
        self.assertIn("may not reproduce", text)
        self.assertNotIn("may not reproduce", repro(TestReproduce.report(TestReproduce())))


class MiddlewareClosures(TempDirMixin, unittest.TestCase):
    SRC = {
        "mw.py": """
            import json
            import sys
            def logger(req, nxt):
                print("->", req["path"])
                return nxt(req)
            def auth(req, nxt):
                return nxt(req)
            def endpoint(req):
                if req["user"] == "admin":
                    return 200
                return 403
            MIDDLEWARE = [logger, auth]
            def handle(req):
                chain = endpoint
                for mw in reversed(MIDDLEWARE):
                    chain = (lambda m, n: (lambda r: m(r, n)))(mw, chain)
                return chain(req)
            def main():
                with open(sys.argv[1]) as fh:
                    for line in fh:
                        print(handle(json.loads(line)))
            main()
        """,
        "ok.jsonl": '{"path": "/a", "user": "admin"}\n',
        "bad.jsonl": '{"path": "/a", "user": "guest"}\n',
    }

    def test_request_followed_through_variable_callee(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["mw.py", "ok.jsonl"], ["mw.py", "bad.jsonl"])
        self.assertEqual(okind(rep), "INPUT")
        self.assertIn("ok.jsonl", origin(rep).label)


class ControlInsideTry(TempDirMixin, unittest.TestCase):
    SRC = {
        "tf.py": """
            import json
            import sys
            class BadRequest(Exception):
                pass
            def validate(body):
                name = body["name"]
                if not name:
                    raise BadRequest("empty name")
                return name.title()
            def handle(body):
                try:
                    return validate(body)
                except BadRequest as e:
                    return "error: " + str(e)
            def main():
                with open(sys.argv[1]) as fh:
                    for line in fh:
                        print(handle(json.loads(line)))
            main()
        """,
        "ok.jsonl": '{"name": "chair"}\n{"name": "desk"}\n',
        "bad.jsonl": '{"name": "chair"}\n{"name": ""}\n',
    }

    def test_fork_is_the_if_in_the_callee(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["tf.py", "ok.jsonl"], ["tf.py", "bad.jsonl"])
        fk = rep.summary.fork
        self.assertEqual(fk["kind"], "CONTROL")
        self.assertEqual((fk["a"]["file"], fk["a"]["qual"]), ("tf.py", "validate"))
        self.assertEqual(fk["a"]["line"], 9)  # A's arm: `return name.title()`
        self.assertEqual(okind(rep), "INPUT")


if __name__ == "__main__":
    unittest.main()
