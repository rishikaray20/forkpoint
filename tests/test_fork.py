"""Forked children (os.fork, multiprocessing's fork and forkserver start
methods) record into their own trace and never into the parent's.

POSIX only. Before this, a forked child kept the inherited recorder and wrote
into the parent's trace file through the shared descriptor (worker events
mixed into the parent's trace, a child's atexit footer appended to it)."""

from __future__ import annotations

import os
import sys
import unittest

from forkpoint.config import Options
from forkpoint.tracefile.reader import read_trace
from tests.test_recorder_robustness import _Proj

FORK_PROG = """\
    import os, sys
    def child_work(n):
        total = 0
        for i in range(n):
            total += i
        return total
    def parent_work():
        acc = []
        for i in range(3):
            acc.append(i * 10)
        return acc
    def main():
        before = 1
        pid = os.fork()
        if pid == 0:
            r = child_work(5)
            print("child", r, flush=True)
            sys.exit(7)                     # a normal exit: atexit runs in the child
        _, status = os.waitpid(pid, 0)
        print("parent", parent_work(), os.waitstatus_to_exitcode(status), flush=True)
    if __name__ == "__main__":
        main()
    """

POOL_PROG = """\
    import multiprocessing as mp, sys
    def sq(x):
        return x * x
    def main():
        ctx = mp.get_context(sys.argv[2])
        with ctx.Pool(2) as pool:          # __exit__ terminates the workers
            r = pool.map(sq, range(int(sys.argv[1])))
        print("sum", sum(r))
    if __name__ == "__main__":
        main()
    """

PREEXEC_PROG = """\
    import os, subprocess, sys
    def main():
        # preexec_fn makes CPython run the at-fork hooks in the short-lived child;
        # a builtin runs no project code there, and the exec'd Python gets no
        # FORKPOINT_* environment, so nothing is recorded outside this process
        subprocess.run([sys.executable, "-c", "pass"], preexec_fn=os.getpid, check=True, env={"PATH": ""})
        print("ok")
    if __name__ == "__main__":
        main()
    """


SIGNAL_PROG = """\
    import os, signal, sys
    class Boom(Exception):
        pass
    def handler(signum, frame):
        raise Boom()
    def work(n):
        t = 0
        for i in range(n):
            t += i
        return t
    def run(tag):
        caught = 0
        for _ in range(200):
            try:
                os.kill(os.getpid(), signal.SIGUSR1)
                work(3)
            except Boom:
                caught += 1
        print(tag, caught, flush=True)
    def main():
        signal.signal(signal.SIGUSR1, handler)
        run("parent")
        pid = os.fork()
        if pid == 0:
            run("child")
            os._exit(0)
        os.waitpid(pid, 0)
    if __name__ == "__main__":
        main()
    """

PREEXEC_USER_PROG = """\
    import os, subprocess, sys
    def setup():
        os.umask(0o022)
    def main():
        subprocess.run([sys.executable, "-c", "print('hi from exec')"], preexec_fn=setup, check=True)
    if __name__ == "__main__":
        main()
    """

THREAD_FORK_PROG = """\
    import os, threading
    def work(n):
        t = 0
        for i in range(n):
            t += i
        return t
    def forker():
        pid = os.fork()
        if pid == 0:
            work(4)
            os._exit(0)
        os.waitpid(pid, 0)
    def main():
        th = threading.Thread(target=forker)
        th.start(); th.join()
    if __name__ == "__main__":
        main()
    """

TRUNC_PROG = """\
    import os, sys
    def work(n):
        t = 0
        for i in range(n):
            t += i
        return t
    def main():
        work(100)
        pid = os.fork()
        if pid == 0:
            print("child", work(5), flush=True)
            sys.exit(4)
        os.waitpid(pid, 0)
    if __name__ == "__main__":
        main()
    """

DOUBLE_FORK_PROG = """\
    import os, time
    def grandchild():
        time.sleep(0.3)               # the middle process is gone by now
        return 1
    def main():
        pid = os.fork()
        if pid == 0:
            if os.fork() == 0:
                grandchild()
                os._exit(0)
            os._exit(0)               # the middle process exits at once
        os.waitpid(pid, 0)
        time.sleep(0.8)               # let the grandchild finish before the run ends
    if __name__ == "__main__":
        main()
    """


EXECV_PROG = """\
    import os, sys
    def second():
        print("second", flush=True)
    def main():
        pid = os.fork()
        if pid == 0:
            os.execv(sys.executable, [sys.executable, "-c", "print('execd')"])
        os.waitpid(pid, 0)
        pid = os.fork()
        if pid == 0:
            second()
            os._exit(0)
        os.waitpid(pid, 0)
    if __name__ == "__main__":
        main()
    """


def quals(t) -> list:
    return [t.code_of(s.fid).qual for s in t.steps]


@unittest.skipUnless(hasattr(os, "fork"), "os.fork is POSIX only")
class TestForkedChildren(_Proj, unittest.TestCase):
    def check_fork(self, options: Options, env=None):
        self.write("fk.py", FORK_PROG)
        res = self.rec("fk.py", options=options, env=env)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("child 10", res.stdout)
        self.assertIn("parent [0, 10, 20] 7", res.stdout)
        procs = sorted(res.processes, key=lambda p: p.ordinal)
        self.assertEqual(len(procs), 2, [p.path for p in procs])
        parent, child = (read_trace(p.path) for p in procs)
        # each trace is whole: one header, one footer, and only its own process's work
        for t in (parent, child):
            self.assertTrue(t.complete, t.errors)
        self.assertEqual(parent.footer["exit"], 0)
        self.assertEqual(child.footer["exit"], 7)
        self.assertNotIn("child_work", quals(parent))
        self.assertIn("parent_work", quals(parent))
        self.assertIn("child_work", quals(child))
        self.assertNotIn("parent_work", quals(child))
        self.assertEqual(child.header["ppid"], parent.header["pid"])
        # the child picks main() up where os.fork() returned (line 15: `if pid == 0:`),
        # as a frame that is already running (with its locals) at the root of the tree
        child_main = [s.line for s in child.steps if child.code_of(s.fid).qual == "main"]
        self.assertEqual(child_main[0], 15, child_main)
        self.assertNotIn(14, child_main)
        cw = [f for f in child.frames.values() if child.code_of(f.fid).qual == "child_work"]
        self.assertTrue(cw)
        for f in cw:
            self.assertEqual(child.code_of(f.parent).qual, "main")

    def test_os_fork_child_has_its_own_trace(self):
        self.check_fork(Options(timeout=120))

    def test_os_fork_gzip_parent_trace_stays_readable(self):
        self.check_fork(Options(timeout=120, gzip=True))

    def test_os_fork_threads_all(self):
        self.check_fork(Options(timeout=120, threads="all"))

    def test_os_fork_settrace_recorder(self):
        self.check_fork(Options(timeout=120), env={"FORKPOINT_RECORDER": "settrace"})

    def test_pool_workers_record_their_tasks(self):
        methods = ["fork", "forkserver"] if sys.platform != "darwin" else ["fork"]
        for method in methods:
            with self.subTest(method=method):
                self.write("mp.py", POOL_PROG)
                res = self.rec("mp.py", "8", method, label=method)
                self.assertEqual(res.exit_code, 0, res.stderr)
                self.assertEqual(res.stdout.strip(), "sum 140")
                traces = [read_trace(p.path) for p in res.processes]
                main = [t for t in traces if t.header["ordinal"] == 0][0]
                self.assertTrue(main.complete, main.errors)
                self.assertNotIn("sq", quals(main))
                # every task's step reached a worker's own trace before terminate()
                self.assertEqual(sum(quals(t).count("sq") for t in traces if t is not main), 8)

    def test_fork_then_exec_leaves_no_trace(self):
        self.write("px.py", PREEXEC_PROG)
        res = self.rec("px.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual([p.ordinal for p in res.processes], [0], [p.path for p in res.processes])

    def test_signal_handlers_still_deferred_in_the_child(self):
        self.write("sg.py", SIGNAL_PROG)
        for env in (None, {"FORKPOINT_RECORDER": "settrace"}):
            with self.subTest(recorder=(env or {}).get("FORKPOINT_RECORDER", "monitoring")):
                res = self.rec("sg.py", env=env, label="sg" if env is None else "sgs")
                self.assertEqual(res.exit_code, 0, res.stderr)
                self.assertIn("parent 200", res.stdout)
                self.assertIn("child 200", res.stdout)   # every handler exception reached the program
                for p in res.processes:
                    self.assertEqual(read_trace(p.path).footer.get("errors"), 0)

    def test_preexec_child_running_project_code_leaves_no_trace(self):
        self.write("pu.py", PREEXEC_USER_PROG)
        res = self.rec("pu.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("hi from exec", res.stdout)
        procs = sorted(res.processes, key=lambda p: p.ordinal)
        self.assertEqual([p.ordinal for p in procs], [0, 1], [p.path for p in procs])
        exec_d = read_trace(procs[1].path)
        self.assertTrue(exec_d.complete, exec_d.errors)
        self.assertIn("-c", exec_d.header["argv"])  # ordinal 1 is the exec'd interpreter

    def test_fork_from_a_thread_is_recorded_by_both_recorders(self):
        self.write("tf.py", THREAD_FORK_PROG)
        for env in (None, {"FORKPOINT_RECORDER": "settrace"}):
            with self.subTest(recorder=(env or {}).get("FORKPOINT_RECORDER", "monitoring")):
                res = self.rec("tf.py", env=env, label="tf" if env is None else "tfs")
                self.assertEqual(res.exit_code, 0, res.stderr)
                child = [read_trace(p.path) for p in res.processes if p.ordinal > 0]
                self.assertEqual(len(child), 1)
                self.assertIn("work", quals(child[0]))

    def test_child_of_a_truncated_parent_has_its_own_budget(self):
        self.write("tr.py", TRUNC_PROG)
        for env in (None, {"FORKPOINT_RECORDER": "settrace"}):
            with self.subTest(recorder=(env or {}).get("FORKPOINT_RECORDER", "monitoring")):
                res = self.rec("tr.py", env=env, options=Options(timeout=120, max_steps=50),
                               label="tr" if env is None else "trs")
                self.assertIn("child 10", res.stdout)
                traces = {p.ordinal: read_trace(p.path) for p in res.processes}
                self.assertTrue(traces[0].footer["truncated"])
                child = traces[1]
                self.assertFalse(child.footer["truncated"])
                self.assertEqual(child.footer["exit"], 4)
                self.assertIn("work", quals(child))

    def test_header_names_the_real_parent(self):
        self.write("df.py", DOUBLE_FORK_PROG)
        res = self.rec("df.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        hdrs = {p.ordinal: read_trace(p.path).header for p in res.processes}
        by_pid = {h["pid"]: h for h in hdrs.values()}
        grand = [h for h in hdrs.values() if h["ppid"] not in (hdrs[0]["pid"],) and h["ordinal"] != 0]
        self.assertEqual(len(grand), 1, hdrs)
        self.assertIn(grand[0]["ppid"], by_pid)    # the middle process, not init / a subreaper
        self.assertEqual(sorted(hdrs), [0, 1, 2])

    def test_fork_then_execv_leaves_no_ordinal_gap(self):
        self.write("ev.py", EXECV_PROG)
        res = self.rec("ev.py")
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertIn("execd", res.stdout)
        self.assertIn("second", res.stdout)
        self.assertEqual(sorted(p.ordinal for p in res.processes), [0, 1, 2], [p.path for p in res.processes])
        for p in res.processes:
            self.assertTrue(read_trace(p.path).complete, p.path)


if __name__ == "__main__":
    unittest.main()
