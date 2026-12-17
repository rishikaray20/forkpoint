"""Stage 11: per-thread alignment helpers (forkpoint/align/threads.py)."""

from __future__ import annotations

import sys
import unittest

from tests.support import TempDirMixin

from forkpoint.align import threads
from forkpoint.config import Options
from forkpoint.modes.runner import record_run, select_process
from forkpoint.tracefile.reader import load_records, read_trace


def _code(cid, qual, first):
    return {"k": "code", "id": cid, "file": "t.py", "qual": qual, "first": first, "last": first + 3, "name": qual}


def synthetic(order):
    """A threads=all trace: main <module> (fid 1, thread 0), then thread roots
    started in ``order`` (list of quals, thread ordinals 1, 2, ... in that
    order), then an atexit callback in the main thread."""
    recs = [{"k": "hdr", "threads": "all"}, _code(1, "<module>", 1), _code(2, "worker", 5), _code(3, "pump", 9),
            _code(4, "bye", 13), ["C", 1, 0, 1, 0, {}], ["L", 1, 2, {}]]
    cids = {"worker": 2, "pump": 3}
    fid = 2
    for ordinal, qual in enumerate(order, start=1):
        recs += [["T", ordinal], ["C", fid, 0, cids[qual], 0, {}], ["L", fid, 6, {}], ["R", fid, 6, "None", {}]]
        fid += 1
    recs += [["T", 0], ["R", 1, 3, "None", {}], ["C", fid, 0, 4, 0, {}], ["R", fid, 14, "None", {}],
             {"k": "end", "exit": 0, "steps": 1 + len(order), "events": 0}]
    return load_records(recs)


class TestThreadKeys(unittest.TestCase):
    def test_keys_are_scheduling_independent(self):
        ta = synthetic(["worker", "pump", "worker"])
        tb = synthetic(["pump", "worker", "worker"])  # B's threads started/ran in another order
        self.assertEqual(threads.thread_keys(ta), {0: ("main",), 1: ("thread", "t.py", "worker", 1),
                                                    2: ("thread", "t.py", "pump", 1),
                                                    3: ("thread", "t.py", "worker", 2)})
        self.assertEqual(threads.thread_key(tb, 1), ("thread", "t.py", "pump", 1))
        self.assertEqual(threads.thread_key(tb, 0), threads.MAIN_KEY)
        self.assertEqual(threads.thread_key(tb, 9), ("thread", "", "", 9))
        self.assertEqual(threads.pair_threads(ta, tb), [
            (("main",), 0, 0),
            (("thread", "t.py", "pump", 1), 2, 1),
            (("thread", "t.py", "worker", 1), 1, 2),
            (("thread", "t.py", "worker", 2), 3, 3),
        ])

    def test_root_groups_and_order(self):
        ta = synthetic(["worker", "pump"])
        groups = threads.root_groups(ta)
        self.assertEqual([k for k, _ in groups],
                         [("main",), ("thread", "t.py", "pump", 1), ("thread", "t.py", "worker", 1)])
        # main group: the module frame and the atexit callback, in seq order
        self.assertEqual(groups[0][1], [1, 4])
        self.assertEqual(threads.ordered_roots(ta), [1, 4, 3, 2])
        self.assertEqual(sorted(threads.ordered_roots(ta)), sorted(ta.roots))
        self.assertEqual(threads.root_thread_key(ta, 3), ("thread", "t.py", "pump", 1))
        tb = synthetic(["pump", "worker"])
        qa = [ta.frames[f].code.qual for f in threads.ordered_roots(ta)]
        qb = [tb.frames[f].code.qual for f in threads.ordered_roots(tb)]
        self.assertEqual(qa, qb)  # same order whatever the scheduling

    def test_single_thread_trace_unchanged(self):
        t = synthetic([])
        self.assertEqual(threads.ordered_roots(t), t.roots)
        self.assertEqual(threads.pair_threads(t, t), [(("main",), 0, 0)])


class TestRecordedThreads(TempDirMixin, unittest.TestCase):
    def test_recorded_threads_all(self):
        prog = self.tmp / "p"
        prog.mkdir()
        (prog / "thr.py").write_text(
            "import threading\n\n\ndef a():\n    x = 1\n\n\ndef b():\n    y = 2\n\n\n"
            "for f in (b, a, b):\n    t = threading.Thread(target=f)\n    t.start(); t.join()\n",
            encoding="utf-8")
        res = record_run([sys.executable, "thr.py"], Options(timeout=120, threads="all"), self.tmp / "r",
                         cwd=prog, root=str(prog))
        t = read_trace(select_process(res).path)
        self.assertEqual([k for k, _ in threads.root_groups(t)],
                         [("main",), ("thread", "thr.py", "a", 1), ("thread", "thr.py", "b", 1),
                          ("thread", "thr.py", "b", 2)])

    def test_code_run_while_a_thread_ends_keeps_its_number(self):
        """A finalizer run by the ending thread itself (its threading.local
        values are freed at thread teardown, after the thread's thread-local
        storage is gone) is still that thread, not a new one."""
        prog = self.tmp / "p"
        prog.mkdir()
        (prog / "td.py").write_text(
            "import threading\n\n\nclass D:\n    def __del__(self):\n        z = 3\n\n\n"
            "loc = threading.local()\n\n\ndef work():\n    loc.d = D()\n    y = 2\n\n\n"
            "for _ in range(3):\n    t = threading.Thread(target=work)\n    t.start(); t.join()\n",
            encoding="utf-8")
        for env in (None, {"FORKPOINT_RECORDER": "settrace"}):
            with self.subTest(recorder=(env or {}).get("FORKPOINT_RECORDER", "monitoring")):
                res = record_run([sys.executable, "td.py"], Options(timeout=120, threads="all"),
                                 self.tmp / ("r" if env is None else "rs"), cwd=prog, root=str(prog), env_extra=env)
                t = read_trace(select_process(res).path)
                by_thread: dict = {}
                for f in t.frames.values():
                    by_thread.setdefault(f.thread, []).append(t.code_of(f.fid).qual)
                # three worker threads, each running work and (maybe) D.__del__; never a
                # thread that ran only the finalizer
                workers = {k: v for k, v in by_thread.items() if k != 0}
                self.assertEqual(len(workers), 3, by_thread)
                for quals in workers.values():
                    self.assertIn("work", quals, by_thread)

    def test_raw_and_threading_threads_never_share_a_number(self):
        """_thread.start_new_thread threads (no threading.Thread object) and
        threading.Thread threads that the OS gives the same ident (pthreads
        reuse a finished thread's ident) are still different threads."""
        prog = self.tmp / "p"
        prog.mkdir()
        (prog / "rw.py").write_text(
            "import _thread, threading\n\n\ndef work(k):\n    x = k\n\n\n"
            "def raw(k, ev):\n    work(k)\n    ev.set()\n\n\n"
            "for k in range(3):\n    t = threading.Thread(target=work, args=(k,))\n    t.start(); t.join()\n"
            "    ev = threading.Event()\n    _thread.start_new_thread(raw, (k, ev))\n    ev.wait()\n"
            "    import time; time.sleep(0.05)\n",
            encoding="utf-8")
        res = record_run([sys.executable, "rw.py"], Options(timeout=120, threads="all"), self.tmp / "r",
                         cwd=prog, root=str(prog))
        t = read_trace(select_process(res).path)
        roots: dict = {}
        for f in t.frames.values():
            if f.parent == 0 and f.thread != 0:
                roots.setdefault(f.thread, []).append(t.code_of(f.fid).qual)
        self.assertEqual(len(roots), 6, roots)  # 3 threading + 3 raw threads, one root each
        self.assertTrue(all(len(v) == 1 for v in roots.values()), roots)


if __name__ == "__main__":
    unittest.main()
