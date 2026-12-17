"""Round-3 recorder / performance fixes (INTERFACES D45):

* deep recursion: bounded execution indexes (``Trace.frame_ei``: ``seg×n``
  runs, ``…(N frames)…`` elision, cached), iterative ``iter_tree_steps``,
  window ``stacks`` capped at STACK_ANCESTORS above frames with steps; a
  FORKPOINT_SLOW perf test runs depth 50,000 end to end;
* a program with its own ``forkpoint`` module (the recorder is loaded as
  ``_forkpoint_rec``);
* user ``__repr__`` runs at most once per observed object state;
* ``os._exit`` writes the footer; multiprocessing Pool workers keep their
  events when terminated (idle flush);
* ``os.write(1/2, ...)`` and output of unrecorded threads are recorded;
* threads=all chains never blame an identical ``sys.argv`` and end at an
  honest UNKNOWN ("changed by another thread ...").
"""

from __future__ import annotations

import json
import os
import random
import sys
import textwrap
import time
import unittest
from pathlib import Path

from tests.support import TempDirMixin
from tests.tracebuild import TB

from forkpoint.config import Options
from forkpoint.datatypes import Origin, iter_tree_steps
from forkpoint.modes.runner import record_run, select_process
from forkpoint.pipeline import analyze, run_info_from
from forkpoint.record import fingerprint
from forkpoint.tracefile.model import (EI_HEAD, EI_TAIL, Call, CodeInfo, Frame, Trace, _compress_segs)
from forkpoint.tracefile.reader import read_trace

SLOW = os.environ.get("FORKPOINT_SLOW") == "1"


class _Proj(TempDirMixin):
    def write(self, name: str, src: str) -> Path:
        p = self.tmp / "proj" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src), encoding="utf-8")
        return p

    def rec(self, *args: str, options: Options | None = None, label: str = "r", env=None):
        return record_run([sys.executable, *args], options or Options(timeout=120), self.tmp / label,
                          cwd=self.tmp / "proj", env_extra=env)

    def trace(self, res, ordinal=None):
        return read_trace(select_process(res, ordinal).path)

    def analyze(self, ta, tb):
        return analyze(ta, tb, mode="diff", options=Options(), run_a=run_info_from(None, None, ta, "A"),
                       run_b=run_info_from(None, None, tb, "B"))


# ===================================================================== item 1
def _synthetic(n_frames: int, labels, seed: int, push: float = 0.7) -> Trace:
    """A random call tree (parent pointers only) for frame_ei checks."""
    rnd = random.Random(seed)
    t = Trace()
    codes = [CodeInfo(i + 1, "f.py", q, 1, 9) for i, q in enumerate(labels)]
    stack: list = []
    for fid in range(1, n_frames + 1):
        if stack and rnd.random() > push:
            stack.pop()
        parent = stack[-1] if stack else 0
        c = rnd.choice(codes)
        call = Call(seq=fid, fid=fid, line=rnd.choice([1, 1, 1, 2]), parent=parent, cid=c.id)
        depth = t.frames[parent].depth + 1 if parent else 0
        t.frames[fid] = Frame(fid=fid, parent=parent, code=c, call=call, depth=depth)
        stack.append(fid)
    return t


def _chain(depth: int, quals=("f",)) -> Trace:
    """main > f > f > ... (one frame per level)."""
    t = Trace()
    main = CodeInfo(1, "m.py", "<module>", 1, 9)
    codes = [CodeInfo(i + 2, "m.py", q, 1, 9) for i, q in enumerate(quals)]
    t.frames[1] = Frame(fid=1, parent=0, code=main, call=Call(seq=0, fid=1, line=0), depth=0)
    for fid in range(2, depth + 2):
        c = codes[fid % len(codes)]
        t.frames[fid] = Frame(fid=fid, parent=fid - 1, code=c, call=Call(seq=fid, fid=fid, line=6, parent=fid - 1),
                              depth=fid - 1)
    return t


class TestExecIndexBounded(unittest.TestCase):
    def test_short_stacks_unchanged(self):
        t = _chain(2)
        self.assertEqual(t.frame_ei(3), "main>f@6#1>f@6#1")
        self.assertEqual(t.frame_ei(3, {3: [(4, 2)]}), "main>f@6#1>f@6#1[4:2]")

    def test_recursion_is_run_length_encoded(self):
        t = _chain(50_000)
        self.assertEqual(t.frame_ei(50_001), "main>f@6#1×50000")
        self.assertEqual(t.frame_ei(50_001, {50_001: [(4, 1)]}), "main>f@6#1×49999>f@6#1[4:1]")

    def test_alternating_recursion_is_elided_and_linear(self):
        t = _chain(30_000, quals=("f", "g"))
        t0 = time.perf_counter()
        total = sum(len(t.frame_ei(fid)) for fid in t.frames)
        self.assertLess(time.perf_counter() - t0, 10)
        ei = t.frame_ei(30_001)
        self.assertIn("…(", ei)
        self.assertEqual(ei.count(">"), EI_HEAD + EI_TAIL)
        self.assertLess(total, 30_001 * 200)  # bounded per frame (quadratic: ~10^10 chars)

    def test_cached_equals_reference(self):
        for seed in range(150):
            t = _synthetic(300, ["f", "g"] if seed % 2 else ["f"], seed)
            fids = list(t.frames)
            random.Random(seed).shuffle(fids)  # memo filled in any order
            for fid in fids:
                ref = _compress_segs([t.frame_label(x) for x in t.stack(fid)])
                self.assertEqual(t.frame_ei(fid), ref, (seed, fid))

    def test_iter_tree_steps_deep_call_tree(self):
        tb = TB()
        f = tb.code("f", first=1)
        m = tb.code("<module>")
        root = tb.call(m)
        tb.step(root, 10)
        parent, fids = root, []
        for _ in range(5000):
            parent = tb.call(f, parent, 3)
            fids.append(parent)
            tb.step(parent, 2)
        for fid in reversed(fids):
            tb.ret(fid, 3)
        tb.ret(root, 10)
        t = tb.trace()
        steps = list(iter_tree_steps(t.frames[root].items, t, into_calls=True))
        self.assertEqual(len(steps), 5001)
        self.assertEqual([s.seq for s in steps], sorted(s.seq for s in steps))


DEEP = """\
    import sys
    sys.setrecursionlimit(200000)
    def f(n):
        if n == 0:
            return 0
        return 1 + f(n - 1)
    total = 0
    if sys.argv[1] == "deep":
        total = f(int(sys.argv[2]))
    print(total)
    """


class TestDeepRecursionAnalysis(_Proj, unittest.TestCase):
    def test_one_sided_deep_subtree_and_bounded_report(self):
        self.write("deep.py", DEEP)
        ra = self.rec("deep.py", "deep", "3000", label="a")
        rb = self.rec("deep.py", "deep", "3001", label="b")
        rc = self.rec("deep.py", "flat", "0", label="c")
        ta, tb, tc = self.trace(ra), self.trace(rb), self.trace(rc)
        # A has a 3000-deep subtree that C lacks: classify walks it (no RecursionError)
        rep = self.analyze(ta, tc)
        self.assertIn("MISSING_CALL", rep.to_json()["summary"]["counts"])
        rep = self.analyze(ta, tb)
        js = rep.to_json()
        size = len(json.dumps(js))
        self.assertLess(size, 6_000_000)  # was ~O(depth^2): ~150 MB at depth 3000
        for d in js["divergences"]:
            for side in ("a", "b"):
                if d[side]:
                    self.assertLess(len(d[side]["ei"]), 400)
        from forkpoint.report.viewdata import STACK_ANCESTORS
        for w in js["timeline"]["windows"]:
            for side in ("a", "b"):
                stepped = {r[1] for r in w["steps"][side]}
                self.assertLessEqual(len(w["stacks"][side]), len(stepped) + STACK_ANCESTORS + 1)
                for st in w["stacks"][side].values():
                    self.assertLess(len(st["ei"]), 400)


@unittest.skipUnless(SLOW, "set FORKPOINT_SLOW=1")
class TestDeepRecursionPerf(_Proj, unittest.TestCase):
    """Depth 50,000 (was > 5 min and ~2 GB): run mode end to end."""

    def test_depth_50000(self):
        from forkpoint import cli

        self.write("deep.py", DEEP)
        out = self.tmp / "out"
        cwd = os.getcwd()
        os.chdir(self.tmp / "proj")
        t0 = time.perf_counter()
        try:
            code = cli.main(["run", "python deep.py deep 50000", "python deep.py deep 50001", "--no-open",
                             "--out", str(out), "-q"])
        finally:
            os.chdir(cwd)
        elapsed = time.perf_counter() - t0
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 60)
        size = (out / "report.fpdiff.json").stat().st_size
        self.assertLess(size, 64_000_000)  # measured ~52 MB: ~100k downstream VALUE divergences


# ===================================================================== item 2
class TestOwnForkpointModule(_Proj, unittest.TestCase):
    def test_user_module_named_forkpoint(self):
        self.write("forkpoint.py", "VALUE = 42\ndef helper(x):\n    return x + VALUE\n")
        self.write("main.py", """\
            import sys
            import forkpoint
            print("helper", forkpoint.helper(int(sys.argv[1])), forkpoint.__file__.endswith("forkpoint.py"))
            print(sorted(m for m in sys.modules if m == "forkpoint" or m.startswith("forkpoint.")))
            """)
        res = self.rec("main.py", "1")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["helper 43 True", "['forkpoint']"])
        t = self.trace(res)
        self.assertIn("helper", {c.qual for c in t.codes.values()})
        self.assertEqual(t.stdout, res.stdout)

    def test_user_package_named_forkpoint(self):
        self.write("forkpoint/__init__.py", "from .record import NAME\n")
        self.write("forkpoint/record.py", "NAME = 'user record'\n")
        self.write("main.py", "import forkpoint.record\nprint(forkpoint.NAME, forkpoint.record.NAME)\n")
        res = self.rec("main.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "user record user record")
        self.assertTrue(self.trace(res).complete)


# ===================================================================== item 3
class TestReprOncePerState(_Proj, unittest.TestCase):
    def test_counting_repr_called_once_per_state(self):
        self.write("m.py", """\
            class Mut:
                calls = 0
                def __init__(self):
                    self.n = 0
                def __repr__(self):
                    Mut.calls += 1          # class attribute: the instance state is unchanged
                    return f"Mut({self.n})"
            class Counting:
                def __init__(self):
                    self.n = 0
                def __repr__(self):
                    self.n += 1             # mutates the instance: settles after one call
                    return "Counting"
            def use(o, k):
                total = 0
                for i in range(k):
                    total += i
                return total
            m = Mut()
            c = Counting()
            box = [m, c]
            for i in range(5):
                use(m, 3)
                use(c, 3)
            m.n = 5
            for i in range(3):
                x = i
            print("calls", Mut.calls, "n", c.n)
            """)
        res = self.rec("m.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        calls, n = res.stdout.split()[1], res.stdout.split()[3]
        # states of m: before __init__ (repr raises), n=0, n=5; c: one settled state per
        # observation of a new state (no repeated calls on every step)
        self.assertLessEqual(int(calls), 3, res.stdout)
        self.assertLessEqual(int(n), 2, res.stdout)
        t = self.trace(res)
        mod = next(f for f in t.frames.values() if f.code.qual == "<module>")
        disp = [s.delta["m"] for s in mod.steps if "m" in s.delta]
        self.assertIn("Mut(5)", json.dumps(disp))

    def test_cache_only_inside_recorder(self):
        class P:
            def __init__(self, v):
                self.v = v

            def __repr__(self):
                return f"P({self.v})"

        self.assertNotEqual(fingerprint.encode(P(3))[1], fingerprint.encode(P(4))[1])
        calls = []

        class Q:
            def __repr__(self):
                calls.append(1)
                return "Q"

        q = Q()
        fingerprint.enable_repr_cache(True)
        try:
            for _ in range(3):
                fingerprint.next_epoch()
                fingerprint.encode([q, q])
            self.assertEqual(len(calls), 1)
            q.x = 1  # state changed: one more call
            fingerprint.next_epoch()
            fingerprint.encode(q)
            self.assertEqual(len(calls), 2)
        finally:
            fingerprint.enable_repr_cache(False)
        fingerprint.encode(q)
        self.assertEqual(len(calls), 3)


# ===================================================================== item 4
class TestHardExits(_Proj, unittest.TestCase):
    def test_os_exit_without_flush_writes_footer(self):
        self.write("x.py", """\
            import os
            def compute(n):
                return sum(range(n))
            r = compute(5)
            extra = r * 2
            os._exit(3)
            """)
        res = self.rec("x.py")
        self.assertEqual(res.exit_code, 3)
        t = self.trace(res)
        self.assertTrue(t.complete)
        self.assertEqual(t.exit_code, 3)
        self.assertIn(5, [s.line for s in t.steps])  # `extra = r * 2` ran (its step was buffered)

    def test_pool_workers_keep_events_when_terminated(self):
        self.write("mp.py", """\
            import multiprocessing as mp, sys
            def sq(x):
                return x * x
            def main():
                with mp.Pool(2) as pool:          # __exit__ terminates the workers
                    r = pool.map(sq, range(int(sys.argv[1])))
                print("sum", sum(r))
            if __name__ == "__main__":
                main()
            """)
        res = self.rec("mp.py", "8")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "sum 140")
        workers = [p for p in res.processes if p.ordinal > 0]
        self.assertTrue(workers)
        sq_steps = 0
        for p in workers:
            t = read_trace(p.path)
            sq_steps += sum(1 for s in t.steps if t.code_of(s.fid).qual == "sq")
        self.assertEqual(sq_steps, 8)  # every task's step reached the disk before terminate()


# ===================================================================== item 5
OUT_PROG = """\
    import os, sys, threading
    print("a")
    os.write(1, b"raw out\\n")
    os.write(2, "raw err \\xe9\\n".encode("utf-8"))
    def work(v):
        print("worker", v)
        sys.stdout.write("w2\\n")
        os.write(1, b"worker raw\\n")
    t = threading.Thread(target=work, args=(int(sys.argv[1]),))
    t.start(); t.join()
    print("main done")
    """


class TestOutputCompleteness(_Proj, unittest.TestCase):
    def check(self, env=None):
        self.write("o.py", OUT_PROG)
        res = self.rec("o.py", "3", env=env, label="o" + ("s" if env else ""))
        self.assertEqual(res.exit_code, 0, res.stderr)
        t = self.trace(res)
        self.assertEqual(t.stdout, "a\nraw out\nworker 3\nw2\nworker raw\nmain done\n")
        self.assertEqual(t.stderr, "raw err \xe9\n")
        self.assertEqual(sorted(t.stdout.splitlines()), sorted(res.stdout.splitlines()))
        worker = [o for o in t.outputs if "worker 3" in o.text]
        self.assertEqual([o.fid for o in worker], [0])  # threads=main: another thread's output, frame 0
        return t

    def test_monitoring_recorder(self):
        self.check()

    def test_settrace_recorder(self):
        self.check({"FORKPOINT_RECORDER": "settrace"})

    def test_output_diff_sees_thread_output(self):
        self.write("o.py", OUT_PROG)
        ta = self.trace(self.rec("o.py", "3", label="a"))
        tb = self.trace(self.rec("o.py", "4", label="b"))
        js = self.analyze(ta, tb).to_json()
        self.assertIsNotNone(js["output"]["stdout"]["first_diff"])
        self.assertEqual(js["output"]["stdout"]["first_diff"]["line"], 3)


# ===================================================================== item 6
SRC = {"m.py": textwrap.dedent("""\
    import sys, threading
    shared = []
    def work(k):
        shared.append(k)
    ts = [threading.Thread(target=work, args=(k,)) for k in range(2)]
    for t in ts[:int(sys.argv[1])]: t.start()
    print(shared)
    """)}


def _thread_trace(order, argv, threads_all=True):
    """Hand-built trace: the main frame's step on line 6 starts two workers
    that append to ``shared`` in ``order``."""
    tb = TB(argv=["m.py", argv])
    tb.recs[0]["threads"] = "all" if threads_all else "main"
    m = tb.code("<module>")
    w = tb.code("work", first=3)
    main = tb.call(m)
    tb.step(main, 2, {"shared": "[]"})
    tb.step(main, 5, {"ts": ["[<Thread(Thread-1, initial)>, <Thread(Thread-2, initial)>]", "aaaaaaaaaaaa", "list"]})
    tb.step(main, 6, {"shared": [str(list(order)), "a" + "".join(map(str, order)) + "0" * 9, "list"],
                      "t": ["<Thread(Thread-2, started #)>", "bbbbbbbbbbbb", "Thread"]})
    for k in order:
        if threads_all:
            tb._ev(["T", k + 1])
        fid = tb.call(w, 0, 0, {"k": str(k)})
        tb.step(fid, 4)
        tb.ret(fid, 4)
    if threads_all:
        tb._ev(["T", 0])
    tb.step(main, 7)
    tb.out(main, f"{list(order)}\n")
    tb.ret(main, 7)
    return tb.trace(SRC)


class TestThreadOrigins(_Proj, unittest.TestCase):
    def fork_origin(self, ta, tb):
        js = self.analyze(ta, tb).to_json()
        chain = js["chains"]["fork"]
        origins = [x for x in chain if "origin" in x]
        self.assertTrue(origins, chain)
        return origins[0], js

    def test_identical_argv_is_never_the_origin(self):
        o, js = self.fork_origin(_thread_trace((0, 1), "2"), _thread_trace((1, 0), "2"))
        self.assertEqual(o["origin"], "UNKNOWN", o)
        self.assertIn("another thread", o["label"])
        self.assertEqual((o["file"], o["line"]), ("m.py", 6))
        for c in js["chains"].values():
            for x in c:
                if "origin" in x:
                    self.assertNotEqual(x["origin"], "ENV", c)

    def test_threads_main_identical_argv_unknown(self):
        o, _ = self.fork_origin(_thread_trace((0, 1), "2", False), _thread_trace((1, 0), "2", False))
        self.assertEqual(o["origin"], "UNKNOWN", o)
        self.assertNotIn("sys.argv", o["label"])

    def test_differing_argv_still_env(self):
        from forkpoint.cause.walk import CausalWalker

        ta, tb = _thread_trace((0, 1), "2"), _thread_trace((0, 1), "1")
        w = CausalWalker(ta, tb, None, None)
        self.assertFalse(w._argv_equal({"name": "sys.argv", "index": 1}))
        self.assertTrue(w._argv_equal({"name": "sys.argv", "index": 0}))
        self.assertFalse(w._argv_equal({"name": "sys.argv"}))
        self.assertFalse(w._argv_equal({"name": "HOME"}))

    def test_root_call_origin_has_a_location(self):
        from forkpoint.cause.walk import CausalWalker

        t = _thread_trace((0, 1), "2")
        w = CausalWalker(t, t, None, None)
        call = next(e for e in t.events if isinstance(e, Call) and t.frames[e.fid].code.qual == "work")
        o = w._unknown_origin("a", call.seq)
        self.assertEqual((o.file, o.line), ("m.py", 3))
        self.assertIn("work() was called in another thread", o.label)

    def test_recorded_threads_identical_commands(self):
        self.write("thr.py", """\
            import sys, threading, time
            results = {}
            def work(name, n):
                tot = 0
                for i in range(n):
                    tot += i
                results[name] = tot
            n = int(sys.argv[1])
            ts = [threading.Thread(target=work, args=(f"t{k}", n + k)) for k in range(3)]
            for t in ts: t.start()
            for t in ts: t.join()
            print(sorted(results.items()))
            """)
        opts = Options(timeout=120, threads="all")
        ta = self.trace(self.rec("thr.py", "300", options=opts, label="a"))
        tb = self.trace(self.rec("thr.py", "300", options=opts, label="b"))
        js = self.analyze(ta, tb).to_json()
        for c in js["chains"].values():
            for x in c:
                if "origin" in x:
                    self.assertNotEqual(x["origin"], "ENV", c)  # scheduling may or may not differ
                    self.assertNotEqual((x["file"], x["line"]), ("?", 0), c)


if __name__ == "__main__":
    unittest.main()
