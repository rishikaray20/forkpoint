"""Recorder integration: record fixture programs in a real child process and
check the events (SPEC 3.2, 4.1)."""

from __future__ import annotations

import sys
import unittest

from tests.support import FIXTURES, TempDirMixin, frame_by_qual, record_fixture, step_lines

from forkpoint.config import Options
from forkpoint.modes.runner import record_run, select_process
from forkpoint.tracefile.model import Call, Handled, Output, Raise, Resume, Return, Step, Unwind, Yield
from forkpoint.tracefile.reader import iter_records, read_trace


class TestBranchFixture(TempDirMixin, unittest.TestCase):
    """tests/fixtures/fx_branch.py: classify() if at line 20, then-body 21,
    else-body 23, return 24; main reads argv at 28, calls classify at 29."""

    def test_events_A(self):
        res, t = record_fixture("fx_branch.py", "5", tmp=self.tmp)
        self.assertEqual(res.exit_code, 0)
        self.assertTrue(t.complete)
        self.assertEqual(t.footer["exit"], 0)
        self.assertEqual(t.footer["errors"], 0)
        self.assertFalse(t.footer["truncated"])
        self.assertEqual(t.footer["steps"], t.n_steps)
        hdr = t.header
        self.assertEqual(hdr["fp"], 1)
        self.assertEqual(hdr["argv"], ["fx_branch.py", "5"])
        self.assertEqual(hdr["ordinal"], 0)
        self.assertEqual({c.file for c in t.codes.values()}, {"fx_branch.py"})
        self.assertEqual(sorted(c.qual for c in t.codes.values()), ["<module>", "classify", "main"])

        mod = t.frames[t.roots[0]]
        self.assertEqual(mod.code.qual, "<module>")
        self.assertEqual(mod.parent, 0)
        main = frame_by_qual(t, "main")
        cls = frame_by_qual(t, "classify")
        self.assertEqual(main.parent, mod.fid)
        self.assertEqual(main.call.line, 33)  # main() call at module level
        self.assertEqual(cls.parent, main.fid)
        self.assertEqual(cls.call.line, 29)
        self.assertFalse(cls.call.via_lib)
        self.assertEqual(step_lines(cls), [20, 23, 24])
        self.assertEqual(step_lines(main), [28, 29, 30])
        self.assertEqual(cls.call.args, {"x": "5"})
        self.assertIsInstance(cls.end, Return)
        self.assertEqual(cls.end.value, "'small'")
        self.assertEqual(t.frame_ei(cls.fid), "main>main@33#1>classify@29#1")
        # output attributed to main's print step (line 30), coalesced in 1 event
        self.assertEqual(t.stdout, "5 is small\n")
        self.assertEqual(len(t.outputs), 1)
        self.assertEqual(t.outputs[0].fid, main.fid)
        self.assertEqual(t.events[t.outputs[0].step].line, 30)

    def test_events_B(self):
        res, t = record_fixture("fx_branch.py", "15", tmp=self.tmp)
        self.assertEqual(step_lines(frame_by_qual(t, "classify")), [20, 21, 24])
        self.assertEqual(t.stdout, "15 is big\n")

    def test_raw_format(self):
        res, t = record_fixture("fx_branch.py", "5", tmp=self.tmp)
        recs = list(iter_records(res.processes[0].path))
        self.assertEqual(recs[0]["k"], "hdr")
        self.assertEqual(recs[-1]["k"], "end")
        kinds = [r[0] for r in recs if isinstance(r, list)]
        self.assertEqual(kinds[0], "C")
        self.assertTrue(set(kinds) <= {"C", "L", "R", "O"})
        # code records precede their first use
        seen = set()
        for r in recs:
            if isinstance(r, dict) and r.get("k") == "code":
                seen.add(r["id"])
            elif isinstance(r, list) and r[0] == "C":
                self.assertIn(r[3], seen)
        # deltas are raw (effect of the previous step): classify's 'label' is
        # reported on the L event of line 24, i.e. after line 23 ran
        cls_fid = frame_by_qual(t, "classify").fid
        raw = [r for r in recs if isinstance(r, list) and r[0] == "L" and r[1] == cls_fid]
        self.assertEqual(raw[2], ["L", cls_fid, 24, {"label": "'small'"}])


class TestOtherFixtures(TempDirMixin, unittest.TestCase):
    def test_generator_keeps_fid(self):
        res, t = record_fixture("fx_generator.py", "4", tmp=self.tmp)
        gens = [f for f in t.frames.values() if f.code.qual == "numbers"]
        self.assertEqual(len(gens), 1, "one generator frame across all resumes")
        g = gens[0]
        ys = [e for e in g.events if isinstance(e, Yield)]
        zs = [e for e in g.events if isinstance(e, Resume)]
        self.assertEqual([y.value for y in ys], ["0", "1", "2", "3"])
        self.assertEqual(len(zs), 4)
        self.assertIsInstance(g.end, Return)
        main = frame_by_qual(t, "main")
        self.assertEqual(g.parent, main.fid)
        self.assertEqual(g.call.line, 24)
        # header line 16 runs 4 times + 1 exhaustion check
        self.assertEqual(step_lines(g), [16, 17] * 4 + [16])
        self.assertEqual(t.stdout, "count 4 sum 6\n")

    def test_exception_and_exit(self):
        res, t = record_fixture("fx_exception.py", "0", tmp=self.tmp)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(t.footer["exit"], 1)
        comp = frame_by_qual(t, "compute")
        raises = [e for e in comp.events if isinstance(e, Raise)]
        self.assertEqual([(r.line, r.exc_type, r.msg) for r in raises], [(15, "ZeroDivisionError", "division by zero")])
        self.assertIsInstance(comp.end, Unwind)
        # propagation: every frame on the way up gets X then U
        main = frame_by_qual(t, "main")
        self.assertIsInstance(main.end, Unwind)
        self.assertTrue(any(isinstance(e, Raise) and e.line == 21 for e in main.events))
        self.assertIn("ZeroDivisionError", t.stderr)

    def test_exception_ok_run(self):
        res, t = record_fixture("fx_exception.py", "2", tmp=self.tmp)
        self.assertEqual(t.footer["exit"], 0)
        self.assertEqual(frame_by_qual(t, "compute").end.value, "5.0")

    def test_module_level_frames_and_set_typetag(self):
        res, t = record_fixture("fx_hashorder.py", tmp=self.tmp, env_extra={"PYTHONHASHSEED": "1"})
        mod = t.frames[t.roots[0]]
        self.assertEqual(step_lines(mod), [12, 13, 14])
        names_step = mod.steps[0]
        enc = names_step.delta["names"]
        self.assertIsInstance(enc, list)
        self.assertEqual(enc[2], "set")
        self.assertIn("first", mod.steps[1].delta)

    def test_set_fingerprint_equal_across_seeds(self):
        hashes = set()
        firsts = set()
        for seed in ("1", "2", "3", "4", "5", "6"):
            res, t = record_fixture("fx_hashorder.py", tmp=self.tmp, env_extra={"PYTHONHASHSEED": seed},
                                    label=f"s{seed}")
            mod = t.frames[t.roots[0]]
            hashes.add(mod.steps[0].delta["names"][1])
            firsts.add(mod.steps[1].delta["first"])
        self.assertEqual(len(hashes), 1)
        self.assertGreater(len(firsts), 1, "different seeds should pick different first elements")

    def test_attr_mutation_visible_in_caller(self):
        res, t = record_fixture("fx_attr.py", "45", tmp=self.tmp)
        main = frame_by_qual(t, "main")
        touch_step = [s for s in main.steps if s.line == 28][0]
        self.assertIn("entry", touch_step.delta)
        self.assertIn("expires=1045.0", touch_step.delta["entry"][0])

    def test_flaky_fixture_env(self):
        res, t = record_fixture("fx_flaky.py", tmp=self.tmp)  # run index 1 -> passes
        self.assertEqual(res.exit_code, 0)
        res3 = record_run([sys.executable, "fx_flaky.py"], Options(), self.tmp / "r3", cwd=FIXTURES,
                          root=str(FIXTURES), run_index=3)
        self.assertEqual(res3.exit_code, 1)
        t3 = read_trace(select_process(res3).path)
        self.assertEqual(t3.footer["exit"], 1)  # via SystemExit


class TestValueFixture(TempDirMixin, unittest.TestCase):
    def test_only_file_content_differs(self):
        _, ta = record_fixture("fx_value.py", "a", tmp=self.tmp, label="a")
        _, tb = record_fixture("fx_value.py", "b", tmp=self.tmp, label="b")
        fa, fb = frame_by_qual(ta, "load_rate"), frame_by_qual(tb, "load_rate")
        self.assertEqual(fa.call.args, fb.call.args)
        self.assertEqual(step_lines(fa), step_lines(fb))
        # line 27 has two steps: entering the with block and leaving it (__exit__)
        self.assertEqual(step_lines(fa), [27, 28, 27, 29, 30])
        da = {s.line: s.delta for s in reversed(fa.steps)}  # first step per line wins
        db = {s.line: s.delta for s in reversed(fb.steps)}
        self.assertEqual(da[27]["fh"], db[27]["fh"])  # same file object repr
        self.assertNotEqual(da[28]["line"], db[28]["line"])
        self.assertEqual(ta.stdout.splitlines()[1], "tax = 20.0")
        self.assertEqual(tb.stdout.splitlines()[1], "tax = 25.0")


class TestRecursionFixture(TempDirMixin, unittest.TestCase):
    def test_fib_frame_counts(self):
        for mode, n in (("memo", 15), ("plain", 67)):
            res, t = record_fixture("fx_recursion.py", mode, tmp=self.tmp, label=mode)
            fibs = [f for f in t.frames.values() if f.code.qual == "fib"]
            self.assertEqual(len(fibs), n, mode)
            self.assertEqual(t.stdout, "fib 21\n")
            self.assertEqual(max(f.depth for f in fibs), 9)  # module(0) > main(1) > fib(2..9)


class TestRobustness(TempDirMixin, unittest.TestCase):
    def run_src(self, src: str, options: Options | None = None, *args: str):
        proj = self.tmp / "proj"
        proj.mkdir(exist_ok=True)
        (proj / "prog.py").write_text(src, encoding="utf-8")
        res = record_run([sys.executable, "prog.py", *args], options or Options(), self.tmp / "run",
                         cwd=proj, root=str(proj))
        return res, read_trace(select_process(res).path)

    def test_hostile_values_never_crash_program(self):
        src = (
            "class Bad:\n"
            "    def __repr__(self):\n"
            "        raise RuntimeError('repr boom')\n"
            "    def __eq__(self, other):\n"
            "        raise RuntimeError('eq boom')\n"
            "    __hash__ = object.__hash__\n"
            "class Loud:\n"
            "    def __repr__(self):\n"
            "        print('repr called')\n"
            "        return 'Loud()'\n"
            "def f():\n"
            "    b = Bad()\n"
            "    l = Loud()\n"
            "    big = 10 ** 5000\n"
            "    cyc = []\n"
            "    cyc.append(cyc)\n"
            "    return b\n"
            "f()\n"
            "print('done')\n"
        )
        res, t = self.run_src(src)
        self.assertEqual(res.exit_code, 0, res.stderr)
        # print() inside __repr__ runs only because we fingerprint: swallowed
        self.assertEqual(res.stdout, "done\n")
        self.assertEqual(t.footer["errors"], 0, t.footer.get("error"))
        f = frame_by_qual(t, "f")
        self.assertIn("unrepr-able", f.end.value[0])
        # output produced by __repr__ during fingerprinting is not recorded as program output
        self.assertEqual(t.stdout, "done\n")

    def test_generator_closed_early(self):
        src = (
            "def gen():\n"
            "    for i in range(10):\n"
            "        yield i\n"
            "def main():\n"
            "    for v in gen():\n"
            "        if v == 2:\n"
            "            break\n"
            "    after = v\n"
            "    return after\n"
            "main()\n"
        )
        res, t = self.run_src(src)
        self.assertEqual(t.footer["errors"], 0, t.footer.get("error"))
        g = frame_by_qual(t, "gen")
        m = frame_by_qual(t, "main")
        self.assertIsInstance(g.end, Unwind)  # closed via GeneratorExit
        self.assertTrue(any(isinstance(e, Raise) and e.exc_type == "GeneratorExit" for e in g.events))
        self.assertEqual(m.end.value, "2")
        self.assertEqual(step_lines(m)[-2:], [8, 9])

    def test_in_place_mutations_detected(self):
        src = (
            "class E:\n"
            "    pass\n"
            "def f():\n"
            "    xs = [1, 2, 3]\n"
            "    xs[0] = 10\n"
            "    xs.append(4)\n"
            "    d = {'a': 1}\n"
            "    d['a'] = 2\n"
            "    e = E()\n"
            "    e.v = 5\n"
            "    e.v = 6\n"
            "    s = {1}\n"
            "    s.add(2)\n"
            "    return xs\n"
            "f()\n"
        )
        res, t = self.run_src(src)
        f = frame_by_qual(t, "f")
        by_line = {s.line: s.delta for s in f.steps}
        disp = lambda line, name: by_line[line][name][0]  # noqa: E731
        self.assertEqual(disp(4, "xs"), "[1, 2, 3]")
        self.assertEqual(disp(5, "xs"), "[10, 2, 3]")
        self.assertEqual(disp(6, "xs"), "[10, 2, 3, 4]")
        self.assertEqual(disp(8, "d"), "{'a': 2}")
        self.assertEqual(disp(10, "e"), "<E v=5>")
        self.assertEqual(disp(11, "e"), "<E v=6>")
        self.assertEqual(disp(13, "s"), "{1, 2}")
        self.assertNotIn("xs", by_line[7])  # unchanged list is not re-reported

    def test_max_steps_truncates(self):
        src = "def f(n):\n    t = 0\n    for i in range(n):\n        t += i\n    return t\nprint(f(1000))\n"
        res, t = self.run_src(src, Options(max_steps=50))
        self.assertEqual(res.stdout, "499500\n")
        self.assertTrue(t.footer["truncated"])
        self.assertEqual(t.footer["steps"], 50)
        self.assertEqual(t.n_steps, 50)

    def test_main_thread_only(self):
        src = (
            "import threading\n"
            "def work():\n"
            "    x = 1\n"
            "    return x\n"
            "def main():\n"
            "    th = threading.Thread(target=work)\n"
            "    th.start()\n"
            "    th.join()\n"
            "    return work()\n"
            "main()\n"
        )
        res, t = self.run_src(src)
        works = [f for f in t.frames.values() if f.code.qual == "work"]
        self.assertEqual(len(works), 1, "the worker thread's frame must not be recorded")
        self.assertEqual(works[0].parent, frame_by_qual(t, "main").fid)

    def test_handled_exception_and_lib_callbacks(self):
        src = (
            "import json\n"
            "def key(v):\n"
            "    return -v\n"
            "def main():\n"
            "    try:\n"
            "        json.loads('{bad')\n"
            "    except ValueError:\n"
            "        pass\n"
            "    return sorted([1, 3, 2], key=key)\n"
            "main()\n"
        )
        res, t = self.run_src(src)
        main = frame_by_qual(t, "main")
        self.assertTrue(any(isinstance(e, Raise) and e.exc_type == "JSONDecodeError" for e in main.events))
        self.assertTrue(any(isinstance(e, Handled) for e in main.events))
        keys = [f for f in t.frames.values() if f.code.qual == "key"]
        self.assertEqual(len(keys), 3)
        self.assertTrue(all(k.parent == main.fid for k in keys))
        self.assertEqual(main.end.value, ["[3, 2, 1]", main.end.value[1], "list"])
        self.assertEqual({k.ordinal for k in keys}, {1, 2, 3})

    def test_deleted_names_and_loop_line_events(self):
        src = (
            "def f():\n"
            "    t = 0\n"
            "    for i in range(2):\n"
            "        t += i\n"
            "    else:\n"
            "        t += 100\n"
            "    tmp = 1\n"
            "    del tmp\n"
            "    for j in range(2): t += j\n"
            "    sq = [k * k\n"
            "          for k in range(2)]\n"
            "    return t\n"
            "f()\n"
        )
        res, t = self.run_src(src)
        f = frame_by_qual(t, "f")
        # for: header before each iteration + one exhaustion check, else body,
        # one-line loop: a single step; multi-line comprehension alternates
        # (3.12/3.13 add a step on the element line for the result store)
        store = [] if sys.version_info >= (3, 14) else [10]
        self.assertEqual(step_lines(f), [2, 3, 4, 3, 4, 3, 6, 7, 8, 9, 11, 10, 11, 10, 11, 10, 11, *store, 12])
        del_step = [s for s in f.steps if s.line == 8][0]
        self.assertEqual(del_step.delta, {"tmp": None})
        hdr_steps = [s for s in f.steps if s.line == 3]
        self.assertEqual([s.delta.get("i") for s in hdr_steps], ["0", "1", None])

    def test_class_body_and_import_of_user_module(self):
        proj = self.tmp / "proj"
        proj.mkdir(exist_ok=True)
        (proj / "helper.py").write_text("VALUE = 3\n\ndef helper():\n    return VALUE\n", encoding="utf-8")
        src = "import helper\nclass K:\n    a = 1\n    __private = 2\nprint(helper.helper())\n"
        res, t = self.run_src(src)
        quals = sorted(f.code.qual for f in t.frames.values())
        self.assertEqual(quals, ["<module>", "<module>", "K", "helper"])
        mods = [f for f in t.frames.values() if f.code.file == "helper.py" and f.code.qual == "<module>"]
        self.assertEqual(mods[0].parent, t.roots[0])
        self.assertTrue(mods[0].call.via_lib)  # imported through importlib
        self.assertEqual(t.frame_ei(mods[0].fid), "main>mod:helper@1#1")
        k = frame_by_qual(t, "K")
        names = set()
        for s in k.steps:
            names.update(s.delta)
        self.assertIn("a", names)
        self.assertFalse(any(n.startswith("__") for n in names))


if __name__ == "__main__":
    unittest.main()
