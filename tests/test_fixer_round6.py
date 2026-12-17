"""Regressions of the sixth fixer round: recorder robustness (findings 7-10, 15)
and analysis / flaky-mode findings (11-23).

Recorder (each program is recorded for real with ``record_run``):

* 7  a signal handler that runs while a recorder callback is active (the
     main thread is inside the recorder when ``_thread.interrupt_main``
     delivers the signal) still runs, its exception (``sys.exit(3)``, a user
     exception) reaches the program, and its output is recorded;
* 8  a ``__repr__`` that takes a lock the program holds does not deadlock
     the recorder (the instance is shown by its fields); a run killed before
     its first flush says "no run wrote a recorded step before it was ended",
     not "no run executed any code";
* 9  stdout re-wrapped with ``io.TextIOWrapper(sys.stdout.detach())`` or
     ``open(sys.stdout.fileno(), "w")`` is still recorded; output written
     through a dup'd descriptor gets a warning;
* 10 output printed by ``__del__`` while the recorder is busy (the cycle
     collector runs inside a callback) is recorded, not lost;
* 15 the recursion limit the program sees and the depth it reaches are the
     same as without forkpoint.

Analysis:

* 11 an exception thrown into a generator (``gen.throw``) is walked to the
     statement that threw it;
* 12 threads=all: pool workers / thread targets are linked to the statement
     that submitted them, and ``f.result()`` to the worker's return;
* 13 a patched clock (``time.time = FrozenClock(t)``) is not TIME;
* 14 ``yield from <set>`` is SET_ORDER;
* 16 ``captured = buf.getvalue()`` after ``redirect_stdout(buf)`` is linked to
     the statements that printed into the buffer;
* 17 ``os.environ.get("SEED", random.randrange(...))`` with SEED unset is
     RANDOM (also the ``or`` form);
* 18 tests shuffled by a ``load_tests`` hook: the call made by the
     (unrecorded) runner is linked to the shuffled list, and "B never calls
     it" is not claimed when B calls it elsewhere;
* 19 --mask-time does not stop the walk at an ``int(time.time())`` key;
* 20 a set kept in an object and joined in a callee is SET_ORDER at the join;
* 21 flaky --parallel warns when the runs write to the shared working dir;
* 22 the "never passed" message shows the failing tests' lines;
* 23 a loop whose items were visited in another order says so.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import unittest
from unittest import mock

from forkpoint.cause import sources
from forkpoint.config import Options
from forkpoint.datatypes import Divergence, DivergenceKind, Loc, Origin
from forkpoint.tracefile.model import Output
from tests.support import TempDirMixin
from tests.test_analysis_fixes import okind, origin, pair, record, render, seeds_with_different_first, write


def outputs(trace) -> str:
    return "".join(e.text for e in trace.events if isinstance(e, Output))


def all_origins(rep) -> list:
    return [(k, ch.origin.origin.value) for k, ch in rep.chains.items() if ch.origin is not None]


# ====================================================================== recorder
class SignalsDuringCallbacks(TempDirMixin, unittest.TestCase):
    PROG = """
        import _thread
        import signal
        import sys
        import threading
        import time

        done = []


        class Budget(Exception):
            pass


        def on_term(signum, frame):
            print(f"shutdown after {len(done)} items")
            sys.exit(3)


        def on_int(signum, frame):
            raise Budget("time budget exhausted")


        def fire(sig):
            time.sleep(0.3)
            _thread.interrupt_main(sig)


        def handle(i):
            s = 0
            for k in range(50):
                s += (i ^ k) & 3
            return s


        def main():
            mode = sys.argv[1]
            signal.signal(signal.SIGTERM, on_term)
            signal.signal(signal.SIGINT, on_int)
            threading.Thread(target=fire, args=(signal.SIGTERM if mode == "term" else signal.SIGINT,),
                             daemon=True).start()
            start = time.monotonic()
            try:
                while time.monotonic() - start < 30:
                    done.append(handle(len(done)))
            except Budget as e:
                print("stopped:", e)
                return 0
            print("never interrupted")
            return 1


        sys.exit(main())
        """

    def test_sys_exit_in_handler(self):
        write(self.tmp, {"w.py": self.PROG})
        res, _proc, t = record(self.tmp, ["w.py", "term"], 1)
        self.assertEqual(res.exit_code, 3, res.stderr)
        self.assertIn("shutdown after", outputs(t))
        self.assertNotIn("never interrupted", res.stdout)

    def test_exception_in_handler_reaches_program(self):
        write(self.tmp, {"w.py": self.PROG})
        res, _proc, t = record(self.tmp, ["w.py", "int"], 1)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("stopped: time budget exhausted", outputs(t))

    def test_getsignal_returns_the_users_handler(self):
        write(self.tmp, {"g.py": """
            import signal

            def h(signum, frame):
                pass

            old = signal.signal(signal.SIGINT, h)
            print(signal.getsignal(signal.SIGINT) is h, signal.signal(signal.SIGINT, old) is h)
            """})
        res, _proc, t = record(self.tmp, ["g.py"], 1)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("True True", outputs(t))


class ReprTakesALock(TempDirMixin, unittest.TestCase):
    def test_no_deadlock_and_fields_shown(self):
        write(self.tmp, {"c.py": """
            import threading


            class Stats:
                def __init__(self):
                    self._lock = threading.Lock()
                    self.hits = 0
                    self.misses = 0

                def __repr__(self):
                    with self._lock:
                        return f"Stats(hits={self.hits}, misses={self.misses})"

                def record(self, hit):
                    with self._lock:
                        if hit:
                            self.hits += 1
                        else:
                            self.misses += 1
                        ratio = self.hits / (self.hits + self.misses)
                    return ratio


            stats = Stats()
            for k in ["a", "b", "a"]:
                stats.record(k == "a")
            print(stats)
            """})
        res, _proc, t = record(self.tmp, ["c.py"], 1, options=Options(timeout=60))
        self.assertFalse(res.timed_out, "the recorder deadlocked on a __repr__ that takes a held lock")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("Stats(hits=2, misses=1)", outputs(t))
        shown = [str(v) for e in t.events for v in (getattr(e, "delta", None) or {}).values()]
        self.assertTrue(any("<Stats" in s and "hits=" in s for s in shown), shown[:20])

    def test_killed_before_first_flush_message(self):
        from forkpoint import pipeline

        class T:
            n_steps = 0
            header = {"v": 1}
            complete = False

        class R:
            timed_out = True
            exit_code = None
            stderr = ""
            stdout = ""
            error = None
            hint = None
            warnings = []

        err = []
        with mock.patch.object(pipeline, "_err", side_effect=err.append):
            self.assertTrue(pipeline.nothing_recorded("run", [("A", R(), T()), ("B", R(), T())]))
        self.assertIn("no run wrote a recorded step before it was ended", err[0])
        self.assertNotIn("no run executed any code", err[0])


class RewrappedStdout(TempDirMixin, unittest.TestCase):
    def check(self, setup: str):
        write(self.tmp, {"e.py": setup + textwrap.dedent("""
            import sys
            print("name,price")
            for name in ("Zoe", "Ana"):
                print(f"{name},{len(name) * float(sys.argv[1])}")
            """)})
        res, _proc, t = record(self.tmp, ["e.py", "2"], 1)
        self.assertEqual(res.exit_code, 0, res.stderr)
        text = outputs(t)
        self.assertIn("name,price", text)
        self.assertIn("Zoe,6.0", text)

    def test_detach_and_rewrap(self):
        self.check('import io, sys\nsys.stdout = io.TextIOWrapper(sys.stdout.detach(), encoding="utf-8")\n')

    def test_open_fileno(self):
        self.check('import sys\nsys.stdout = open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False)\n')

    def test_open_fd_1_binary(self):
        write(self.tmp, {"b.py": 'f = open(1, "wb", closefd=False)\nf.write(b"raw bytes\\n")\nf.flush()\n'})
        res, _proc, t = record(self.tmp, ["b.py"], 1)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("raw bytes", outputs(t))

    def test_dup_fd_output_is_warned_about(self):
        from forkpoint.pipeline import untapped_output_warning

        write(self.tmp, {"d.py": 'import os\nf = open(os.dup(1), "w")\nprint("hidden", file=f)\nf.flush()\n'
                                 'print("seen")\n'})
        res, _proc, t = record(self.tmp, ["d.py"], 1)
        self.assertIn("hidden", res.stdout)
        w = untapped_output_warning("A", res, t)
        self.assertIsNotNone(w)
        self.assertIn("1 of 2 stdout lines", w)


class FinalizerOutput(TempDirMixin, unittest.TestCase):
    def test_del_prints_are_recorded(self):
        write(self.tmp, {"g.py": """
            import gc


            class Conn:
                def __init__(self, i):
                    self.i = i
                    self.peer = None

                def __del__(self):
                    print(f"released conn {self.i}")


            def churn(n):
                for i in range(n):
                    a, b = Conn(2 * i), Conn(2 * i + 1)
                    a.peer, b.peer = b, a
                    junk = [[j] for j in range(50)]


            gc.set_threshold(50, 1, 1)
            churn(60)
            gc.collect()
            print("end")
            """})
        res, _proc, t = record(self.tmp, ["g.py"], 1)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.count("released conn"), 120)
        self.assertEqual(outputs(t).count("released conn"), 120)


class RecursionHeadroom(TempDirMixin, unittest.TestCase):
    def test_same_depth_and_limit_as_without_forkpoint(self):
        write(self.tmp, {"r.py": """
            import sys
            sys.setrecursionlimit(int(sys.argv[1]))


            def probe(n):
                try:
                    return probe(n + 1)
                except RecursionError:
                    return n


            print("limit", sys.getrecursionlimit(), "depth", probe(0))
            """})
        native = subprocess.run([sys.executable, "r.py", "1500"], cwd=self.tmp, capture_output=True,
                                text=True).stdout.strip()
        res, _proc, t = record(self.tmp, ["r.py", "1500"], 1, options=Options(timeout=120, max_steps=10**7))
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), native)
        self.assertIn("limit 1500", native)


# ====================================================================== analysis
class GeneratorThrow(TempDirMixin, unittest.TestCase):
    def test_thrown_exception_walks_to_the_thrower(self):
        write(self.tmp, {
            "ingest.py": """
                import sys


                class BadRecord(Exception):
                    pass


                def validator():
                    accepted = 0
                    while True:
                        try:
                            rec = yield accepted
                        except BadRecord as e:
                            print(f"reject: {e}")
                            continue
                        if rec is None:
                            break
                        accepted += 1


                def parse(line):
                    name, _, qty = line.strip().partition(",")
                    if not qty.isdigit():
                        return None
                    return name, int(qty)


                def main(path):
                    v = validator()
                    next(v)
                    with open(path) as fh:
                        for lineno, line in enumerate(fh, 1):
                            rec = parse(line)
                            if rec is None:
                                v.throw(BadRecord(f"line {lineno}"))
                            else:
                                v.send(rec)
                    return 0


                sys.exit(main(sys.argv[1]))
                """,
            "ok.csv": "apple,3\npear,5\nplum,2\n",
            "bad.csv": "apple,3\npear,5\nplum,two\n",
        })
        rep = pair(self.tmp, ["ingest.py", "ok.csv"], ["ingest.py", "bad.csv"])
        ex = [d for d in rep.divergences if d.kind is DivergenceKind.EXCEPTION]
        self.assertTrue(ex, render(rep))
        key = "fork" if rep.fork is ex[0] else next((k for k in rep.chains if k.startswith("group:")
                                                       and rep.chains[k].steps
                                                       and rep.chains[k].steps[0].line == 12), "fork")
        o = origin(rep, key)
        self.assertIsNotNone(o, render(rep))
        self.assertEqual(o.origin, Origin.INPUT, render(rep))
        self.assertNotIn("unknown origin", render(rep, width=140))


class ThreadWorkers(TempDirMixin, unittest.TestCase):
    def test_thread_target_args(self):
        write(self.tmp, {"fetch.py": """
            import sys
            import threading

            results = {}


            def worker(name, fail):
                if fail:
                    sys.exit(4)
                results[name] = len(name)


            bad = sys.argv[1]
            ts = [threading.Thread(target=worker, args=(n, n == bad)) for n in ["alpha", "beta", "gamma"]]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print("results", dict(sorted(results.items())))
            """})
        rep = pair(self.tmp, ["fetch.py", "zeta"], ["fetch.py", "beta"], options=Options(timeout=120, threads="all"))
        self.assertEqual(okind(rep), "ENV", render(rep, width=140))

    def test_pool_result_links_to_worker_return(self):
        write(self.tmp, {"pool.py": """
            import sys
            from concurrent.futures import ThreadPoolExecutor

            PRICES = {"apple": 3, "pear": 5, "plum": 2}


            def lookup(item, markup):
                base = PRICES[item]
                return round(base * (1 + markup), 2)


            def main():
                markup = float(sys.argv[1])
                with ThreadPoolExecutor(max_workers=3) as ex:
                    futs = [ex.submit(lookup, it, markup) for it in ["apple", "pear", "plum"]]
                    prices = [f.result() for f in futs]
                print(f"total {sum(prices):.2f}")


            main()
            """})
        rep = pair(self.tmp, ["pool.py", "0.1"], ["pool.py", "0.3"], options=Options(timeout=120, threads="all"))
        text = render(rep, width=140)
        self.assertEqual(okind(rep), "ENV", text)
        for key, kind in all_origins(rep):
            self.assertNotEqual(kind, "UNKNOWN", (key, text))


class PatchedClock(TempDirMixin, unittest.TestCase):
    def test_frozen_clock_is_not_time(self):
        write(self.tmp, {"expiry.py": """
            import sys
            import time


            class FrozenClock:
                def __init__(self, at):
                    self.at = at

                def __call__(self):
                    return self.at


            def is_expired(token, now=None):
                now = time.time() if now is None else now
                return now >= token["exp"]


            time.time = FrozenClock(float(sys.argv[1]))
            print("expired" if is_expired({"exp": 1_800_000_000.0}) else "valid")
            """})
        rep = pair(self.tmp, ["expiry.py", "1700000000"], ["expiry.py", "1900000000"])
        self.assertEqual(okind(rep), "ENV", render(rep, width=140))


class YieldFromSet(unittest.TestCase):
    def test_match(self):
        m = sources.match_source("def g(seen):\n    yield from seen\n", 2, {"seen": "set"})
        self.assertIsNotNone(m)
        self.assertIs(m.origin, Origin.SET_ORDER)
        self.assertEqual(m.detail["how"], "yield from")

    def test_inline_set(self):
        m = sources.match_source("def g(xs):\n    yield from set(xs)\n", 2, {})
        self.assertIs(m.origin, Origin.SET_ORDER)


class RedirectedStdoutBuffer(TempDirMixin, unittest.TestCase):
    def test_getvalue_links_to_the_print(self):
        write(self.tmp, {"cap.py": """
            import contextlib
            import io
            import sys


            def compute(values):
                return [v * 2 if v > 5 else v for v in values]


            values = [int(x) for x in sys.argv[1].split(",")]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                print("captured", compute(values))
            captured = buf.getvalue()
            print("result:", captured.strip())
            """})
        rep = pair(self.tmp, ["cap.py", "1,2,9"], ["cap.py", "1,7,9"])
        text = render(rep, width=140)
        for key, kind in all_origins(rep):
            self.assertNotEqual(kind, "UNKNOWN", (key, text))


class EnvFallback(unittest.TestCase):
    SRC_GET = "import os, random\nseed = int(os.environ.get('SAMPLE_SEED', random.randrange(1000)))\n"
    SRC_OR = "import os, random\nseed = int(os.environ.get('SAMPLE_SEED') or random.randrange(1000))\n"
    SRC_TIME = "import os, time\nt = os.getenv('START', time.time())\n"

    def test_unset_variable_is_its_fallbacks_origin(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SAMPLE_SEED", None)
            os.environ.pop("START", None)
            for src in (self.SRC_GET, self.SRC_OR):
                m = sources.match_source(src, 2)
                self.assertIs(m.origin, Origin.RANDOM, src)
                self.assertEqual(m.detail["env_fallback"], "SAMPLE_SEED")
                self.assertIn("unset environment variable SAMPLE_SEED", m.label)
            self.assertIs(sources.match_source(self.SRC_TIME, 2).origin, Origin.TIME)

    def test_set_variable_stays_env(self):
        with mock.patch.dict(os.environ, {"SAMPLE_SEED": "7"}):
            m = sources.match_source(self.SRC_GET, 2)
            self.assertIs(m.origin, Origin.ENV)
            self.assertEqual(m.detail["name"], "SAMPLE_SEED")

    def test_plain_default_stays_env(self):
        m = sources.match_source("import os\nx = os.environ.get('NOPE_X', '3')\n", 2)
        self.assertIs(m.origin, Origin.ENV)


class ShuffledTests(TempDirMixin, unittest.TestCase):
    def test_runner_calls_link_to_the_shuffled_list(self):
        write(self.tmp, {
            "app/__init__.py": "",
            "app/config.py": """
                _settings = None


                def load(overrides=None):
                    global _settings
                    if _settings is None:
                        _settings = {"page_size": 20, "debug": False}
                    if overrides:
                        _settings.update(overrides)
                    return _settings
                """,
            "tests/__init__.py": """
                import os
                import random
                import unittest


                def load_tests(loader, standard_tests, pattern):
                    this_dir = os.path.dirname(__file__)
                    suite = loader.discover(start_dir=this_dir, pattern=pattern or "test*.py",
                                            top_level_dir=os.path.dirname(this_dir))
                    cases = []

                    def flatten(s):
                        for t in s:
                            if isinstance(t, unittest.TestSuite):
                                flatten(t)
                            else:
                                cases.append(t)

                    flatten(suite)
                    random.Random(int(os.environ["ORDER"])).shuffle(cases)
                    return unittest.TestSuite(cases)
                """,
            "tests/test_config.py": """
                import unittest

                from app import config


                class ConfigTests(unittest.TestCase):
                    def test_defaults(self):
                        self.assertEqual(config.load()["page_size"], 20)

                    def test_override(self):
                        self.assertEqual(config.load({"page_size": 50})["page_size"], 50)

                    def test_debug(self):
                        self.assertFalse(config.load()["debug"])
                """,
        })
        import random

        def order(seed):
            names = ["test_debug", "test_defaults", "test_override"]
            random.Random(seed).shuffle(names)
            return names

        a = 0
        b = next(s for s in range(1, 50) if order(s)[0] != order(a)[0])
        rep = pair(self.tmp, ["-m", "unittest"], ["-m", "unittest"], env_a={"ORDER": str(a)},
                   env_b={"ORDER": str(b)})
        text = render(rep, width=140)
        self.assertEqual(okind(rep), "ENV", text)
        self.assertNotIn("never calls", text)


class MaskTimeKey(TempDirMixin, unittest.TestCase):
    def test_epoch_window_key_reaches_time(self):
        write(self.tmp, {"win.py": """
            import os
            import time


            class WindowCounter:
                def __init__(self, limit):
                    self.limit = limit
                    self.counts = {}

                def _window(self):
                    return int(time.time())

                def hit(self, client):
                    key = (client, self._window())
                    self.counts[key] = self.counts.get(key, 0) + 1

                def remaining(self, client):
                    key = (client, self._window())
                    return max(0, self.limit - self.counts.get(key, 0))


            time.sleep(1.01 - time.time() % 1)
            wc = WindowCounter(10)
            for _ in range(4):
                wc.hit("bob")
            time.sleep(float(os.environ.get("NAP", "0")))
            left = wc.remaining("bob")
            assert left == 6, left
            """})
        opts = Options(timeout=120, mask_time=True)
        rep = pair(self.tmp, ["win.py"], ["win.py"], env_a={"NAP": "0"}, env_b={"NAP": "1.1"}, options=opts)
        self.assertEqual(okind(rep), "TIME", render(rep, width=140))


class SetInAnObject(TempDirMixin, unittest.TestCase):
    def test_join_in_callee_is_the_origin(self):
        tags = ["red", "green", "blue"]
        sa, sb = seeds_with_different_first(tags)
        write(self.tmp, {"fmt.py": f"""
            import sys


            class Item:
                def __init__(self, name, tags):
                    self.name = name
                    self.tags = tags

                def __repr__(self):
                    return f"Item({{self.name!r}}, {{self.tags!r}})"


            def label(item):
                return item.name + " [" + ", ".join(item.tags) + "]"


            def check(actual):
                if actual != "x [" + ", ".join(sorted({tags!r})) + "]":
                    print("mismatch:", actual)
                    sys.exit(1)


            p = Item("x", set({tags!r}))
            check(label(p))
            print(label(p))
            """})
        rep = pair(self.tmp, ["fmt.py"], ["fmt.py"], seeds=(sa, sb), mode="flaky")
        text = render(rep, width=140)
        o = origin(rep)
        self.assertIsNotNone(o, text)
        self.assertIs(o.origin, Origin.SET_ORDER, text)
        self.assertEqual(o.line, 14, text)  # the join in label(), not Item.__init__
        for key, kind in all_origins(rep):
            # the object itself (``p``) differs only in its set's order: SET_ORDER, not UNKNOWN
            self.assertNotEqual(kind, "UNKNOWN", (key, text))


class ParallelSharedCwd(TempDirMixin, unittest.TestCase):
    def test_warning(self):
        from forkpoint.modes import flaky

        (self.tmp / "keep.txt").write_text("x", encoding="utf-8")
        (self.tmp / ".forkpoint").mkdir()
        before = flaky._cwd_snapshot(str(self.tmp))
        self.assertIsNone(flaky.shared_write_warning(before, flaky._cwd_snapshot(str(self.tmp)), 4))
        (self.tmp / "build_cache.json").write_text("{}", encoding="utf-8")
        (self.tmp / ".forkpoint" / "report.json").write_text("{}", encoding="utf-8")
        w = flaky.shared_write_warning(before, flaky._cwd_snapshot(str(self.tmp)), 4)
        self.assertIsNotNone(w)
        self.assertIn("--parallel 4", w)
        self.assertIn("build_cache.json", w)
        self.assertNotIn("report.json", w)


class NeverPassedMessage(unittest.TestCase):
    def test_failing_tests_are_shown(self):
        from forkpoint.modes import flaky

        stderr = textwrap.dedent("""\
            .F.F
            ======================================================================
            FAIL: test_export (tests.test_render.RenderTests.test_export)
            ----------------------------------------------------------------------
            Traceback (most recent call last):
              File "tests/test_render.py", line 22, in test_export
                self.assertEqual(out, '[1, 2]')
            AssertionError: '[2, 1]' != '[1, 2]'

            ======================================================================
            FAIL: test_summary (tests.test_render.RenderTests.test_summary)
            ----------------------------------------------------------------------
            Traceback (most recent call last):
              File "tests/test_render.py", line 17, in test_summary
                self.assertEqual(a, b)
            AssertionError: 'b, a' != 'a, b'

            ----------------------------------------------------------------------
            Ran 4 tests in 0.009s

            FAILED (failures=2)
            """)

        class R:
            exit_code = 1

        R.stderr = stderr
        run = mock.Mock(index=1, result=R())
        text = flaky._child_error(run)
        for want in ("FAIL: test_export", "AssertionError: '[2, 1]'", "FAIL: test_summary",
                     "AssertionError: 'b, a'", "FAILED (failures=2)"):
            self.assertIn(want, text)
        self.assertNotIn("Traceback", text)


class ReorderedIterations(unittest.TestCase):
    @staticmethod
    def it(i, side, idx, ei):
        loc = Loc(seq=10 + i, fid=6, file="t.py", line=18, ei=ei, qual="f")
        other = Loc(seq=10 + i, fid=6, file="t.py", line=17, ei="f@1#1[16:4]", qual="f")
        return Divergence(id=i, kind=DivergenceKind.EXTRA_ITERATION, a=loc if side == "a" else other,
                          b=loc if side == "b" else other, vars=[], region=i, group="t.py:18",
                          downstream=False, detail={"header": 18, "index": idx, "header_value": "", "steps": 2},
                          side=side)

    def test_reordered_pair(self):
        from forkpoint.report import phrases

        d1 = self.it(0, "a", 1, "f@1#1[16:4][18:1]")
        d2 = self.it(1, "b", 2, "f@1#1[16:4][18:2]")
        rep = mock.Mock(divergences=[d1, d2])
        self.assertTrue(phrases.iteration_reordered(rep, d1))
        self.assertTrue(phrases.iteration_reordered(rep, d2))
        # another loop instance (outer iteration 5): not a reorder of this one
        d3 = self.it(2, "b", 2, "f@1#1[16:5][18:2]")
        self.assertFalse(phrases.iteration_reordered(mock.Mock(divergences=[d1, d3]), d1))

    def test_calls_elsewhere(self):
        from forkpoint.report import phrases

        loc = Loc(seq=1, fid=2, file="t.py", line=3, ei="", qual="T.test_a")
        e = Divergence(id=0, kind=DivergenceKind.EXTRA_CALL, a=None, b=loc, vars=[], region=0, group="g",
                       downstream=False, detail={"qual": "T.test_a"}, side="b")
        m = Divergence(id=1, kind=DivergenceKind.MISSING_CALL, a=loc, b=None, vars=[], region=1, group="g",
                       downstream=False, detail={"qual": "T.test_a"}, side="a")
        self.assertTrue(phrases.calls_elsewhere(mock.Mock(divergences=[e, m]), e))
        self.assertFalse(phrases.calls_elsewhere(mock.Mock(divergences=[e]), e))


if __name__ == "__main__":
    unittest.main()
