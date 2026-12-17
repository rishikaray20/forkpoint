"""Stage 11: the sys.settrace fallback recorder (record/settrace_rec.py).

The fallback exists for child Pythons < 3.12; on this interpreter it is
forced with FORKPOINT_RECORDER=settrace and every trace is compared with the
sys.monitoring recorder's trace of the same program: same events (H events
excepted: settrace cannot observe EXCEPTION_HANDLED), same code records,
same deltas, same footer.
"""

from __future__ import annotations

import ast
import json
import re
import sys
import textwrap
import types
import unittest
from pathlib import Path

from tests.support import FIXTURES, TempDirMixin, record_fixture

from forkpoint.config import Options
from forkpoint.modes.runner import record_run, select_process
from forkpoint.record import settrace_rec
from forkpoint.tracefile.reader import iter_records, read_trace

MON = {"FORKPOINT_RECORDER": "monitoring", "PYTHONHASHSEED": "0"}
SET = {"FORKPOINT_RECORDER": "settrace", "PYTHONHASHSEED": "0"}

# (fixture, args) pairs: both sides of every fixture of INTERFACES section 8
FIXTURE_RUNS = [
    ("fx_branch.py", "5"), ("fx_branch.py", "15"),
    ("fx_extra_iter.py", "4"), ("fx_extra_iter.py", "5"),
    ("fx_extra_iter_front.py", "1"), ("fx_extra_iter_front.py", "0"),
    ("fx_exception.py", "2"), ("fx_exception.py", "0"),
    ("fx_extra_call.py", "off"), ("fx_extra_call.py", "on"),
    ("fx_value.py", "a"), ("fx_value.py", "b"),
    ("fx_hashorder.py",),
    ("fx_recursion.py", "memo"), ("fx_recursion.py", "plain"),
    ("fx_generator.py", "3"), ("fx_generator.py", "4"),
    ("fx_reconverge.py", "fast"), ("fx_reconverge.py", "slow"),
    ("fx_attr.py", "30"), ("fx_attr.py", "45"),
    ("fx_flaky.py",),
]

#: generators (send/close/yield from/return value), user iterators, one-line
#: loops, exceptions (handled, finally, propagated, SystemExit caught),
#: decorators, nested classes, lambdas via a library (``"lib"``), async
#: code, comprehensions, a ``__repr__`` with a side effect, del.
HARD_PROGRAM = '''\
import asyncio
import functools
import sys


def gen(n):
    for i in range(n):
        yield i
    return 99


def sub():
    r = yield from gen(2)
    return r


def echo():
    got = None
    while True:
        got = yield got


class It:
    def __init__(self, n):
        self.n = n

    def __iter__(self):
        return self

    def __next__(self):
        if self.n <= 0:
            raise StopIteration
        self.n -= 1
        return self.n


class Box:
    class Inner:
        def m(self):
            return [x * 2 for x in range(3)]

    def __repr__(self):
        print("repr side effect")
        return "Box()"


def deco(f):
    @functools.wraps(f)
    def w(*a):
        return f(*a)
    return w


@deco
def decorated(x):
    return x + 1


def one():
    t = 0
    for i in range(4): t += i
    while t > 3: t -= 2
    return t


def catcher():
    try:
        sys.exit(3)
    except SystemExit:
        pass
    try:
        1 / 0
    except ZeroDivisionError:
        y = 1
    finally:
        z = 2
    try:
        try:
            raise KeyError("k")
        finally:
            q = 1
    except KeyError:
        pass
    with open(__file__) as fh:
        fh.readline()
    del y
    return z


async def coro(x):
    await asyncio.sleep(0)
    return x * 2


async def amain():
    a = await coro(1)

    async def agen():
        for i in range(2):
            yield i
    out = [v async for v in agen()]
    return a, out


def main():
    b = Box()
    for v in gen(3): print(v)
    print(list(sub()))
    g = gen(5); next(g); g.close()
    e = echo(); next(e); e.send(5); e.close()
    it = It(3)
    for v in it: pass
    try:
        next(iter(It(0)))
    except StopIteration:
        pass
    print(sorted([3, 1, 2], key=lambda k: -k))
    print(Box.Inner().m(), decorated(1), one(), catcher())
    print(asyncio.run(amain()))
    sq = {k: k * k
          for k in range(3)}
    print(sq, b, file=sys.stderr)


main()
sys.exit(4)
'''

EXITS_PROGRAM = '''\
import sys


def f(mode):
    if mode == "exit5":
        sys.exit(5)
    if mode == "raise":
        raise ValueError("boom")
    if mode == "caught":
        try:
            sys.exit(7)
        except SystemExit:
            return 0
    if mode == "finally":
        try:
            sys.exit(6)
        finally:
            x = 1
    if mode == "false":
        sys.exit(False)
    if mode == "text":
        sys.exit("bye")
    return 0


for i in range(50):
    pass
f(sys.argv[1])
'''

THREADS_PROGRAM = '''\
import threading


def work(n):
    total = 0
    for i in range(n):
        total += i
    print("worker", n, total)
    return total


for k in (3, 2):
    t = threading.Thread(target=work, args=(k,))
    t.start(); t.join()  # one line: the next step sees a stopped thread (no race)
print("main done")
'''

_ADDR = re.compile(r"0x[0-9a-fA-F]+|0x…|stopped \d+|started \d+|\b[0-9a-f]{12}\b")


def _records(path):
    """(header, codes, events, footer) of a raw trace file."""
    hdr, codes, events, footer, caps = None, [], [], None, []
    for r in iter_records(path, []):
        if isinstance(r, list):
            events.append(r)
        elif r.get("k") == "hdr":
            hdr = r
        elif r.get("k") == "code":
            codes.append({k: r[k] for k in ("id", "file", "qual", "first", "last", "name")})
        elif r.get("k") == "end":
            footer = r
        elif r.get("k") == "cap":
            caps.append(r)
    return hdr, codes, events, footer, caps


def _scrub(obj):
    """Remove run-dependent text (addresses, thread idents, hashes of them)."""
    return json.loads(_ADDR.sub("~", json.dumps(obj, ensure_ascii=False)))


class _Both(TempDirMixin, unittest.TestCase):
    """Helpers: record one command with both recorders."""

    def record(self, cmd, env, *, label, cwd, options=None):
        opts = options or Options(timeout=120)
        res = record_run([sys.executable, *cmd], opts, self.tmp / label, cwd=cwd, root=str(cwd), env_extra=env)
        proc = select_process(res)
        return res, proc.path

    def both(self, cmd, *, cwd, options=None, tag="x"):
        ra, pa = self.record(cmd, MON, label=f"{tag}-mon", cwd=cwd, options=options)
        rb, pb = self.record(cmd, SET, label=f"{tag}-set", cwd=cwd, options=options)
        return (ra, _records(pa), pa), (rb, _records(pb), pb)

    def assertSameTrace(self, a, b, *, scrub=False, msg=""):
        (ra, (ha, ca, ea, fa, capa), _pa), (rb, (hb, cb, eb, fb, capb), _pb) = a, b
        self.assertEqual(ha.get("recorder"), None, "monitoring header must not claim settrace")
        self.assertEqual(hb["recorder"], "settrace")
        self.assertIsNone(hb["tool"])
        self.assertEqual(ra.exit_code, rb.exit_code, msg)
        self.assertEqual(ca, cb, msg)
        ea = [e for e in ea if e[0] != "H"]  # settrace cannot observe EXCEPTION_HANDLED
        self.assertFalse([e for e in eb if e[0] == "H"])
        if scrub:
            ea, eb = _scrub(ea), _scrub(eb)
        # compare event by event for a readable failure
        for i, (x, y) in enumerate(zip(ea, eb)):
            self.assertEqual(x, y, f"{msg} first difference at event #{i}")
        self.assertEqual(len(ea), len(eb), msg)
        for key in ("exit", "steps", "truncated", "errors"):
            self.assertEqual(fa[key], fb[key], f"{msg} footer {key}")
        self.assertEqual(fb["events"], len(eb))
        self.assertEqual(capa, capb, msg)


class TestFixturesMatchMonitoring(_Both):
    """Every fixture side: settrace trace == monitoring trace (minus H)."""

    def test_fixtures(self):
        for run in FIXTURE_RUNS:
            with self.subTest(run=run):
                tag = "-".join(run).replace(".py", "")
                a, b = self.both(list(run), cwd=FIXTURES, tag=tag)
                self.assertSameTrace(a, b, msg=str(run))

    def test_noise_structure(self):
        # fx_noise prints addresses and a temp path: equal after scrubbing
        a, b = self.both(["fx_noise.py"], cwd=FIXTURES, tag="noise")
        (_ra, (_h, _c, ea, _f, _x), _), (_rb, (_h2, _c2, eb, _f2, _x2), _) = a, b
        self.assertEqual([(e[0], e[1], e[2]) for e in ea if e[0] not in ("H", "O")],
                         [(e[0], e[1], e[2]) for e in eb if e[0] != "O"])

    def test_reader_model(self):
        """The reader builds the same frame tree from a settrace trace."""
        _res, t = record_fixture("fx_branch.py", "5", tmp=self.tmp, env_extra=SET, label="model")
        self.assertTrue(t.complete)
        self.assertEqual(t.header["recorder"], "settrace")
        self.assertEqual(t.footer["steps"], t.n_steps)
        cls = next(f for f in t.frames.values() if f.code.qual == "classify")
        self.assertEqual([s.line for s in cls.steps], [20, 23, 24])
        self.assertEqual(cls.call.args, {"x": "5"})
        self.assertEqual(cls.call.line, 29)
        self.assertEqual(t.stdout, "5 is small\n")


class TestHardPrograms(_Both):
    def setUp(self):
        super().setUp()
        self.prog = self.tmp / "prog"
        self.prog.mkdir()
        (self.prog / "hard.py").write_text(HARD_PROGRAM, encoding="utf-8")
        (self.prog / "exits.py").write_text(EXITS_PROGRAM, encoding="utf-8")
        (self.prog / "thr.py").write_text(THREADS_PROGRAM, encoding="utf-8")

    def test_hard_program(self):
        a, b = self.both(["hard.py"], cwd=self.prog, tag="hard")
        self.assertSameTrace(a, b, scrub=True, msg="hard.py")
        (ra, (_h, codes, eb, footer, _c), _p) = b
        self.assertEqual(footer["exit"], 4)
        quals = {c["qual"] for c in codes}
        self.assertTrue({"Box.Inner.m", "It.__next__", "main.<locals>.<lambda>", "amain.<locals>.agen",
                         "deco.<locals>.w", "decorated"} <= quals, quals)
        kinds = {e[0] for e in eb}
        self.assertTrue({"C", "L", "R", "Y", "Z", "X", "U", "O"} <= kinds, kinds)
        # the one-line loop `for i in range(4): t += i` is ONE step, as with sys.monitoring
        one = next(c["id"] for c in codes if c["qual"] == "one")
        fid = next(e[1] for e in eb if e[0] == "C" and e[3] == one)
        base = HARD_PROGRAM.splitlines().index("def one():") + 1
        self.assertEqual([e[2] for e in eb if e[0] == "L" and e[1] == fid], [base + 1, base + 2, base + 3, base + 4])
        # the __repr__ print made while fingerprinting `b` is swallowed; only the
        # program's own print(..., b) shows it
        self.assertEqual(ra.stdout.count("repr side effect"), 1)
        self.assertEqual("".join(e[3] for e in eb if e[0] == "O").count("repr side effect"), 1)

    def test_exit_codes(self):
        expect = {"exit5": 5, "raise": 1, "caught": 0, "finally": 6, "false": 0, "text": 1, "none": 0}
        for mode, code in expect.items():
            with self.subTest(mode=mode):
                a, b = self.both(["exits.py", mode], cwd=self.prog, tag=f"exit-{mode}")
                self.assertSameTrace(a, b, msg=mode)
                self.assertEqual(b[1][3]["exit"], code)
                self.assertEqual(b[0].exit_code, code)

    def test_truncation_keeps_exit_code(self):
        opts = Options(timeout=120, max_steps=20)
        a, b = self.both(["exits.py", "finally"], cwd=self.prog, options=opts, tag="trunc")
        self.assertSameTrace(a, b, msg="truncated")
        footer = b[1][3]
        self.assertTrue(footer["truncated"])
        self.assertEqual(footer["steps"], 20)
        self.assertEqual(footer["exit"], 6)

    def test_threads_all(self):
        opts = Options(timeout=120, threads="all")
        a, b = self.both(["thr.py"], cwd=self.prog, options=opts, tag="thr")
        self.assertSameTrace(a, b, scrub=True, msg="threads=all")
        eb = b[1][2]
        self.assertIn(["T", 1], eb)
        self.assertIn(["T", 2], eb)
        t = read_trace(b[2])
        self.assertEqual(sorted({f.thread for f in t.frames.values()}), [0, 1, 2])
        self.assertEqual(sorted(t.frames[r].code.qual for r in t.roots), ["<module>", "work", "work"])

    def test_threads_main_only(self):
        a, b = self.both(["thr.py"], cwd=self.prog, tag="thrmain")
        self.assertSameTrace(a, b, scrub=True, msg="threads=main")
        self.assertNotIn("work", {c["qual"] for c in b[1][1]})

    def test_gzip_and_caps(self):
        src = "def f():\n" + "".join(f"    v{i} = {i}\n" for i in range(8)) + "    return v0\n\nf()\n"
        (self.prog / "caps.py").write_text(src, encoding="utf-8")
        opts = Options(timeout=120, max_vars=3, gzip=True, repr_len=8)
        a, b = self.both(["caps.py"], cwd=self.prog, options=opts, tag="caps")
        self.assertTrue(str(b[2]).endswith(".fptrace.gz"))
        self.assertSameTrace(a, b, msg="caps")
        self.assertEqual(b[1][4], [{"k": "cap", "fid": 2, "max_vars": 3}])

    def test_default_is_monitoring(self):
        res = record_run([sys.executable, "exits.py", "none"], Options(timeout=120), self.tmp / "auto",
                         cwd=self.prog, root=str(self.prog), env_extra={"FORKPOINT_RECORDER": None})
        hdr = read_trace(select_process(res).path).header
        self.assertNotIn("recorder", hdr)
        self.assertIsInstance(hdr["tool"], int)


class TestHelpers(unittest.TestCase):
    def _trace_kinds(self, fn, *args):
        """Run fn under an in-process tracer that classifies 'return' and
        'exception' events with the recorder's helpers."""
        out = []
        target = fn.__code__.co_filename
        xpend = {}

        def local(frame, event, arg):
            if event == "line":
                xpend[id(frame)] = False
            elif event == "return":
                out.append((frame.f_code.co_name, settrace_rec.end_kind(frame, arg, xpend.get(id(frame), False)),
                            arg))
            elif event == "exception":
                art = settrace_rec.is_artificial_stop(frame, arg[0])
                if not art:
                    xpend[id(frame)] = True
                out.append((frame.f_code.co_name, "X" + ("-artificial" if art else ""), arg[0].__name__))
            return local

        def glob(frame, event, arg):
            return local if frame.f_code.co_filename == target and frame.f_code.co_name != "local" else None

        old = sys.gettrace()
        sys.settrace(glob)
        try:
            fn(*args)
        finally:
            sys.settrace(old)
        return out

    def test_end_kinds(self):
        def g():
            yield None  # a yielded None is still a yield
            yield 2

        def ret_none():
            return None

        def boom():
            raise ValueError("x")

        def driver():
            list(g())
            ret_none()
            try:
                boom()
            except ValueError:
                pass
            it = g()
            next(it)
            it.close()

        got = self._trace_kinds(driver)
        g_ends = [k for n, k, _ in got if n == "g"]
        self.assertEqual(g_ends, ["Y", "Y", "R", "Y", "X", "U"])
        self.assertIn(("ret_none", "R", None), got)
        self.assertEqual([k for n, k, _ in got if n == "boom"], ["X", "U"])
        # the X that propagated into driver, then driver returns normally
        self.assertEqual([k for n, k, _ in got if n == "driver"], ["X", "R"])

    def test_artificial_stop_iteration(self):
        def gen_none():
            yield 1

        def gen_value():
            yield 1
            return 5

        def delegating():
            r = yield from gen_value()
            return r

        def consumer():
            for _ in gen_none():
                pass
            for _ in gen_value():  # a real StopIteration(5): RAISE in both recorders
                pass
            list(delegating())

        got = self._trace_kinds(consumer)
        cons = [(k, e) for n, k, e in got if n == "consumer" and k.startswith("X")]
        real = [c for c in cons if c[0] == "X"]
        self.assertEqual(real, [("X", "StopIteration")], got)
        self.assertFalse([k for n, k, _ in got if n == "delegating" and k == "X"], got)

    def test_qual_table_matches_co_qualname(self):
        src = textwrap.dedent('''\
            import functools

            def deco(f):
                @functools.wraps(f)
                def wrapper(*a, key=lambda v: v):
                    return f(*a)
                return wrapper

            @deco
            @deco
            def top(x):
                inner = lambda y: y + 1
                def nested():
                    class Local:
                        def meth(self):
                            return 1
                    return Local
                return inner(x), nested

            class Outer:
                attr = (lambda: 0)

                class Inner:
                    @staticmethod
                    def s():
                        pass

                async def am(self):
                    pass
            ''')
        table = settrace_rec.qual_table(src)
        code = compile(src, "<q>", "exec")
        checked = 0

        def walk(c):
            nonlocal checked
            for k in c.co_consts:
                if isinstance(k, types.CodeType):
                    if k.co_name != "__annotate__":
                        self.assertEqual(table.get((k.co_firstlineno, k.co_name), k.co_name), k.co_qualname,
                                         (k.co_name, k.co_firstlineno))
                        checked += 1
                    walk(k)

        walk(code)
        self.assertGreaterEqual(checked, 12)
        # comprehension scopes as Python <= 3.11 names them (own code objects)
        comp = settrace_rec.qual_table("def f():\n    return [x for x in (y for y in z)]\n")
        self.assertEqual(comp[(2, "<listcomp>")], "f.<locals>.<listcomp>")
        self.assertEqual(comp[(2, "<genexpr>")], "f.<locals>.<listcomp>.<locals>.<genexpr>")
        self.assertEqual(settrace_rec.qual_table("def broken(:\n"), {})

    def test_last_line(self):
        def f():
            a = 1
            b = 2
            return a + b

        self.assertEqual(settrace_rec._last_line(f.__code__), f.__code__.co_firstlineno + 3)

    def test_module_api_without_env(self):
        self.assertIsNone(settrace_rec.active())
        env_out = __import__("os").environ.pop("FORKPOINT_OUT", None)
        try:
            self.assertIsNone(settrace_rec.start())  # nothing to do without FORKPOINT_OUT / path
        finally:
            if env_out is not None:
                __import__("os").environ["FORKPOINT_OUT"] = env_out
        settrace_rec.stop()  # no-op, never raises


class TestOldPythonCompat(unittest.TestCase):
    """The fallback targets child Pythons 3.8-3.11; we cannot run them here,
    so check statically that nothing 3.12-only is evaluated at import time."""

    FILES = ["settrace_rec.py", "fingerprint.py", "filters.py", "writer.py", "stdio_tap.py",
             "boot/sitecustomize.py"]

    def test_parses_with_38_grammar(self):
        base = Path(settrace_rec.__file__).parent
        for name in self.FILES:
            with self.subTest(file=name):
                src = (base / name).read_text(encoding="utf-8")
                ast.parse(src, feature_version=(3, 8))

    def test_annotations_are_lazy(self):
        """PEP 604/585 annotations (``str | None``, ``list[str]``) raise at
        def time before 3.9/3.10 unless annotations are postponed."""
        base = Path(settrace_rec.__file__).parent
        for name in self.FILES[:-1]:
            with self.subTest(file=name):
                tree = ast.parse((base / name).read_text(encoding="utf-8"))
                has_future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__"
                                 and any(a.name == "annotations" for a in n.names) for n in tree.body)
                annotated = any(
                    (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and (n.returns is not None or any(a.annotation is not None for a in n.args.args)))
                    for n in ast.walk(tree))
                self.assertTrue(has_future or not annotated, name)

    def test_no_monitoring_use(self):
        tree = ast.parse(Path(settrace_rec.__file__).read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            self.assertFalse(isinstance(n, ast.Attribute) and n.attr == "monitoring", ast.dump(n))
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                names = {a.name for a in n.names} | {getattr(n, "module", None) or ""}
                self.assertFalse({"recorder", "forkpoint.record.recorder"} & names, names)


if __name__ == "__main__":
    unittest.main()
