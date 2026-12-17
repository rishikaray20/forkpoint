"""Regression tests for analysis findings of the robustness review (round 2).

Each test writes a small program into a temp dir, records two real runs of it
(``record_run``) and analyzes them with ``pipeline.analyze`` exactly as
``forkpoint run`` does, then checks the fork, the causal chain origins and the
"independent" marking.
"""

from __future__ import annotations

import sys
import textwrap
import unittest
from pathlib import Path

from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K
from forkpoint.modes.runner import record_run, select_process
from forkpoint.pipeline import analyze, run_info_from
from forkpoint.tracefile.reader import read_trace
from tests.support import TempDirMixin


def write(tmp: Path, files: dict) -> None:
    for name, src in files.items():
        p = tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip("\n"), encoding="utf-8")


def record(tmp: Path, cmd: list, i: int, *, env=None, seed="0", options=None, tag=""):
    opts = options or Options(timeout=120)
    extra = {"PYTHONHASHSEED": seed}
    extra.update(env or {})
    res = record_run([sys.executable, *cmd], opts, tmp / f"run{tag}{i}", run_index=i, label="AB"[i - 1],
                     env_extra=extra, cwd=tmp, root=str(tmp))
    proc = select_process(res)
    return res, proc, read_trace(proc.path)


def pair(tmp: Path, cmd_a: list, cmd_b: list, *, env_a=None, env_b=None, mode="run", options=None,
         seeds=("0", "0"), tag=""):
    """Record ``python <cmd_a>`` and ``python <cmd_b>`` in ``tmp`` and analyze
    them; returns the DiffReport."""
    opts = options or Options(timeout=120)
    ra, pa, ta = record(tmp, cmd_a, 1, env=env_a, seed=seeds[0], options=opts, tag=tag)
    rb, pb, tb = record(tmp, cmd_b, 2, env=env_b, seed=seeds[1], options=opts, tag=tag)
    return analyze(ta, tb, mode=mode, options=opts, run_a=run_info_from(ra, pa, ta, "A"),
                   run_b=run_info_from(rb, pb, tb, "B"))


def origin(rep, key="fork"):
    ch = rep.chains.get(key)
    return ch.origin if ch is not None else None


def fork(rep):
    ref = rep.summary.fork
    if ref is None:
        return None
    rid = ref["id"] if isinstance(ref, dict) else ref.id
    return next(d for d in rep.divergences if d.id == rid)


def okind(rep, key="fork") -> str:
    o = origin(rep, key)
    return o.origin.value if o is not None else None


def render(rep, width=100) -> str:
    from forkpoint.report import term

    return term.render(rep, width=width, ascii=False, color=False)


class ExceptionPropagation(TempDirMixin, unittest.TestCase):
    """The same exception raised in both runs and propagating out of a
    function (caught by a caller) is not a divergence (findings 0 / 30)."""

    SRC = {
        "exc.py": """
            import sys
            CACHE = {"beta": 1}
            def get(key):
                return CACHE[key]
            def lookup(key):
                try:
                    return get(key)
                except KeyError:
                    return None
            def deep(n):
                if n == 0:
                    raise ValueError("x")
                return deep(n - 1)
            def main():
                limit = int(sys.argv[1])
                v = lookup("alpha")
                try:
                    deep(3)
                except ValueError:
                    pass
                n = 5
                if n > limit:
                    print("big", v)
                else:
                    print("small", v)
            main()
        """,
    }

    def test_identical_runs_have_no_divergence(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["exc.py", "3"], ["exc.py", "3"])
        self.assertEqual(rep.divergences, [])
        self.assertEqual(rep.exit_code, 0)

    def test_fork_is_the_real_control(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["exc.py", "3"], ["exc.py", "9"])
        self.assertFalse([d for d in rep.divergences if d.kind is K.EXCEPTION])
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.a.line, 23)
        self.assertEqual(okind(rep), "ENV")


class HeadlineAtTheLastStep(TempDirMixin, unittest.TestCase):
    """An EXCEPTION or CONTROL on the run's last step is the fork, not the
    EXIT it causes (findings 19 / 20 / 72)."""

    def test_uncaught_exception_beats_exit(self):
        write(self.tmp, {"lk.py": """
            import sys
            def lookup(k):
                table = {"ann": 1}
                return table[k]
            print(lookup(sys.argv[1]))
        """})
        rep = pair(self.tmp, ["lk.py", "ann"], ["lk.py", "cy"])
        f = fork(rep)
        self.assertIs(f.kind, K.EXCEPTION)
        self.assertEqual(f.detail["b"]["type"], "KeyError")
        self.assertEqual(okind(rep), "ENV")

    def test_last_branch_falls_off_the_frame(self):
        write(self.tmp, {"last.py": """
            import sys
            def main():
                v = int(sys.argv[1])
                print("v", v)
                if v != 0:
                    sys.exit(1)
            main()
        """})
        rep = pair(self.tmp, ["last.py", "0"], ["last.py", "1"])
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.a.line, 5)
        self.assertIsNotNone(f.a.seq)
        self.assertEqual(f.detail["taken"], {"a": "after", "b": "then"})
        self.assertEqual(f.detail["cond"], {"a": False, "b": True})
        self.assertEqual(okind(rep), "ENV")
        text = render(rep)
        self.assertIn("A → past the block, leaves main()", text)
        self.assertNotIn("A → ?", text)


class ReturnFromDifferentStatements(TempDirMixin, unittest.TestCase):
    """A callee that returns from different ``return`` statements leads the
    chain through the branch that chose them (finding 18)."""

    def test_chains_reach_the_origin(self):
        write(self.tmp, {"tax.py": """
            import sys
            FREE = int(sys.argv[1])
            def shipping(total):
                if total >= FREE:
                    return 0
                return 5
            def grand(s):
                ship = shipping(s)
                return s + ship
            def main():
                g = grand(53)
                print("total", g)
                if g != 53:
                    sys.exit(1)
            main()
        """})
        rep = pair(self.tmp, ["tax.py", "50"], ["tax.py", "60"])
        self.assertEqual(okind(rep), "ENV")
        for key, ch in rep.chains.items():
            if key.startswith(("group:", "out:")):
                self.assertIsNotNone(ch.origin, key)
                self.assertEqual(ch.origin.origin.value, "ENV", key)
                self.assertEqual(ch.origin.line, 2, key)
        text = render(rep)
        self.assertNotIn("independent", text)
        self.assertIn("(same origin)", text)


def seeds_with_different_first(items: list) -> tuple:
    """Two PYTHONHASHSEED values for which ``list(set(items))[0]`` differs."""
    import os
    import subprocess

    seen: dict = {}
    for s in range(1, 60):
        out = subprocess.run([sys.executable, "-c", f"print(list(set({items!r}))[0])"], capture_output=True,
                             text=True, env=dict(os.environ, PYTHONHASHSEED=str(s))).stdout.strip()
        for k, v in seen.items():
            if v != out:
                return str(k), str(s)
        seen[s] = out
    raise unittest.SkipTest("no two seeds with a different set order")


class InlineSetOrder(TempDirMixin, unittest.TestCase):
    """SET_ORDER for sets made inline or returned by a call and consumed in
    order (findings 6 / 17)."""

    def test_sources_inline_sets(self):
        from forkpoint.cause.sources import match_source
        from forkpoint.datatypes import Origin

        cases = {
            "for p in set(xs):\n    pass\n": 1,
            "for p in {'ann', 'bob'}:\n    pass\n": 1,
            "lead = list(set(xs))[0]\n": 1,
            "for i, p in enumerate(set(xs)):\n    pass\n": 1,
            "ys = [t for t in {s.lower() for s in xs}]\n": 1,
        }
        for src, line in cases.items():
            m = match_source(src, line, {"xs": "list"})
            self.assertIsNotNone(m, src)
            self.assertIs(m.origin, Origin.SET_ORDER, src)
        m = match_source("for t in normalize(x):\n    pass\n", 1, {"x": "list", "normalize()": "set"})
        self.assertIs(m.origin, Origin.SET_ORDER)
        # order-free uses stay no match
        self.assertIsNone(match_source("n = len(set(xs))\n", 1, {"xs": "list"}))
        self.assertIsNone(match_source("ys = sorted(set(xs))\n", 1, {"xs": "list"}))
        self.assertIsNone(match_source("for t in normalize(x):\n    pass\n", 1, {"x": "list", "normalize()": "list"}))

    def test_iterating_a_returned_set(self):
        items = ["ann", "bob", "cy"]
        sa, sb = seeds_with_different_first(items)
        write(self.tmp, {"tags.py": f"""
            import sys
            def normalize(tags):
                return {{t.strip().lower() for t in tags}}
            def build(xs):
                index = {{}}
                for tag in normalize(xs):
                    index[tag] = len(index)
                return index
            def main():
                idx = build({items!r})
                top = next(iter(idx))
                print("top", top)
            main()
        """})
        rep = pair(self.tmp, ["tags.py"], ["tags.py"], seeds=(sa, sb))
        self.assertEqual(okind(rep), "SET_ORDER")
        for key, ch in rep.chains.items():
            if key.startswith("out:"):
                self.assertEqual(ch.origin.origin.value, "SET_ORDER", key)
                self.assertEqual(ch.origin.line, 6, key)

    def test_for_over_set_call(self):
        items = ["ann", "bob", "cy"]
        sa, sb = seeds_with_different_first(items)
        write(self.tmp, {"slots.py": f"""
            def first(people):
                for p in set(people):
                    return p
            w = first({items!r})
            print(w)
        """})
        rep = pair(self.tmp, ["slots.py"], ["slots.py"], seeds=(sa, sb))
        self.assertEqual(okind(rep), "SET_ORDER")
        self.assertEqual(origin(rep).line, 2)


class MatchCase(TempDirMixin, unittest.TestCase):
    """A CONTROL at a ``case`` line is linked to the match subject (finding 2)."""

    def test_case_branch_follows_the_subject(self):
        write(self.tmp, {"cmds.py": """
            import sys
            def handle(cmd, state):
                match cmd.split():
                    case ["push", value]:
                        state.append(int(value))
                    case ["dup"]:
                        state.append(state[-1])
                    case _:
                        print("unknown", cmd)
            def run(program):
                state = []
                for cmd in program.split(";"):
                    handle(cmd.strip(), state)
                return state
            print(run(sys.argv[1]))
        """})
        rep = pair(self.tmp, ["cmds.py", "push 2; dup"], ["cmds.py", "push 2; dupe"])
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 6)
        self.assertEqual(f.detail["test"], "cmd.split()")
        self.assertEqual([v.name for v in f.vars], ["cmd"])
        self.assertEqual(okind(rep), "ENV")

    def test_defuse_case_uses_subject(self):
        from forkpoint.cause.defuse import DefUse

        src = "match cmd.split():\n    case ['dup']:\n        pass\n    case [x] if x > lim:\n        pass\n"
        du = DefUse(lambda _f: src)
        self.assertIn("cmd", du.at("f.py", 2).test_uses)
        self.assertEqual(du.at("f.py", 4).test_uses, frozenset({"cmd", "x", "lim"}))


class DifferentInputFiles(TempDirMixin, unittest.TestCase):
    """Two runs reading different files: the origin is the read (INPUT, both
    file names), not the argv that chose the path (finding 3); consequences
    through loops are "(same origin)" (finding 8)."""

    CFG = {
        "a/app.cfg": "# cfg\nworkers = 8\ntimeout = 60\n",
        "b/app.cfg": "# cfg\nworkers = 8.0\ntimeout = 60\n",
        "a/data.json": '{"rate": 2}\n',
        "b/data.json": '{"rate": 3}\n',
        "a/calc.txt": "2\n",
        "b/calc.txt": "3\n",
    }

    def setUp(self):
        super().setUp()
        write(self.tmp, self.CFG)

    def test_for_line_in_file(self):
        write(self.tmp, {"config.py": """
            import sys
            DEFAULTS = {"workers": 4, "timeout": 30}
            def coerce(key, value):
                try:
                    return int(value)
                except ValueError:
                    return DEFAULTS[key]
            def load(path):
                settings = dict(DEFAULTS)
                with open(path) as fh:
                    for raw in fh:
                        raw = raw.strip()
                        if not raw or raw.startswith("#"):
                            continue
                        key, _, value = raw.partition("=")
                        settings[key.strip()] = coerce(key.strip(), value.strip())
                return settings
            def plan(settings):
                batches = []
                remaining = 100
                while remaining > 0:
                    size = min(remaining, 100 // settings["workers"])
                    batches.append(size)
                    remaining -= size
                return batches
            def main():
                s = load(sys.argv[1])
                print(len(plan(s)))
            main()
        """})
        rep = pair(self.tmp, ["config.py", "a/app.cfg"], ["config.py", "b/app.cfg"])
        o = origin(rep)
        self.assertEqual(o.origin.value, "INPUT")
        self.assertEqual(o.detail.get("a_source"), "a/app.cfg")
        self.assertEqual(o.detail.get("source"), "b/app.cfg")
        self.assertEqual(o.detail.get("source_line"), 2)
        # every behavioural consequence (the while loop's extra iterations included) reaches it
        for d in rep.divergences:
            ch = rep.chains.get(f"group:{d.id}")
            if ch is not None and d.kind is not K.OUTPUT:
                self.assertFalse(ch.truncated, f"group:{d.id}")
                self.assertEqual(ch.origin.origin.value, "INPUT", f"group:{d.id}")
        self.assertNotIn("independent", render(rep))

    def test_json_load_and_read(self):
        write(self.tmp, {"prog.py": """
            import json, sys
            def rate(path):
                with open(path) as f:
                    return json.load(f)["rate"]
            def first(path):
                with open(path) as f:
                    text = f.read()
                return int(text.strip())
            r = rate(sys.argv[1] + "/data.json")
            n = first(sys.argv[1] + "/calc.txt")
            if r * n > 4:
                print("big")
            else:
                print("small")
        """})
        rep = pair(self.tmp, ["prog.py", "a"], ["prog.py", "b"])
        o = origin(rep)
        self.assertEqual(o.origin.value, "INPUT", o.label)
        self.assertIn(o.detail.get("a_source"), ("a/data.json", "a/calc.txt"))


class ClosureCells(TempDirMixin, unittest.TestCase):
    """A nonlocal rebound by a sibling closure is followed (finding 4)."""

    def test_nonlocal_written_by_sibling(self):
        write(self.tmp, {"limiter.py": """
            import sys
            def make_limiter(capacity):
                tokens = capacity
                def refill(n):
                    nonlocal tokens
                    tokens = min(capacity, tokens + n)
                def take(cost):
                    nonlocal tokens
                    if tokens < cost:
                        return False
                    tokens -= cost
                    return True
                return take, refill
            def simulate(costs, every):
                take, refill = make_limiter(5)
                out = []
                for i, cost in enumerate(costs):
                    if i and i % every == 0:
                        refill(2)
                    out.append("Y" if take(cost) else "n")
                return "".join(out)
            print(simulate([2, 2, 1, 3, 2, 2], int(sys.argv[1])))
        """})
        rep = pair(self.tmp, ["limiter.py", "3"], ["limiter.py", "2"])
        tested = 0
        for d in rep.divergences:
            if d.kind is K.CONTROL and d.detail.get("branch_line") == 9:
                ch = rep.chains.get(f"group:{d.id}")
                if ch is None:
                    continue
                tested += 1
                self.assertEqual(ch.origin.origin.value, "ENV", [(s.line, s.var) for s in ch.steps])
                self.assertIn(6, [s.line for s in ch.steps])  # refill()'s write of the cell
        self.assertTrue(tested)


class DefaultsAndImports(TempDirMixin, unittest.TestCase):
    """Defaulted parameters and ``from mod import X`` (findings 5 / 21)."""

    def test_mutable_default_filled_by_earlier_call(self):
        write(self.tmp, {"paths.py": """
            import sys
            def count(name, memo={}):
                if name in memo:
                    return memo[name]
                n = len(name)
                memo[name] = n
                return n
            def main():
                if sys.argv[1] == "warm":
                    count("open")
                for name in ["open", "wall"]:
                    print(name, count(name))
            main()
        """})
        rep = pair(self.tmp, ["paths.py", "warm"], ["paths.py", "cold"])
        hits = [d for d in rep.divergences if d.kind is K.CONTROL and d.detail.get("branch_line") == 3]
        self.assertTrue(hits)
        ch = rep.chains[f"group:{hits[0].id}"]
        self.assertEqual(ch.origin.origin.value, "ENV", [(s.line, s.var) for s in ch.steps])
        self.assertEqual(ch.origin.line, 9)
        self.assertIn(6, [s.line for s in ch.steps])  # memo[name] = n in the earlier call

    def test_default_from_environment_and_imported_global(self):
        write(self.tmp, {
            "config.py": """
                import os
                RETRIES = int(os.environ["RETRIES"])
            """,
            "app.py": """
                import os, sys
                from config import RETRIES
                def scale(x, factor=int(os.environ["FACTOR"])):
                    y = x * factor
                    return y
                def attempts():
                    n = 0
                    for i in range(RETRIES):
                        n += 1
                    return n
                a = scale(5) if sys.argv[1] == "scale" else 10
                b = attempts() if sys.argv[1] == "retry" else 3
                if a != 10 or b != 3:
                    print("bad", a, b)
            """})
        rep = pair(self.tmp, ["app.py", "scale"], ["app.py", "scale"], env_a={"FACTOR": "2", "RETRIES": "3"},
                   env_b={"FACTOR": "3", "RETRIES": "3"})
        o = origin(rep)
        self.assertEqual((o.origin.value, o.line, o.detail.get("name")), ("ENV", 3, "FACTOR"), o.label)
        rep = pair(self.tmp, ["app.py", "retry"], ["app.py", "retry"], env_a={"FACTOR": "2", "RETRIES": "3"},
                   env_b={"FACTOR": "2", "RETRIES": "2"}, tag="r")
        o = origin(rep)
        self.assertEqual((o.origin.value, o.file, o.line), ("ENV", "config.py", 2), o.label)

    def test_git_edited_default_and_imported_constant(self):
        import shutil
        import subprocess

        if shutil.which("git") is None:
            self.skipTest("git not installed")
        from tests.test_gitmode import cli_run, git_env, sh

        env = git_env(self.tmp)
        repo = self.tmp / "repo"
        repo.mkdir()
        sh(["init", "-q"], repo, env)
        sh(["config", "core.autocrlf", "false"], repo, env)
        app = ("import sys\nfrom config import RETRIES\n\n\ndef scale(x, factor=2):\n    return x * factor\n\n\n"
                "def attempts():\n    n = 0\n    for i in range(RETRIES):\n        n += 1\n    return n\n\n\n"
                "a = scale(5)\nb = attempts()\nprint(a, b)\n")
        (repo / "app.py").write_bytes(app.encode())
        (repo / "config.py").write_bytes(b"RETRIES = 3\n")
        sh(["add", "."], repo, env)
        sh(["commit", "-q", "-m", "v1"], repo, env)
        (repo / "app.py").write_bytes(app.replace("factor=2", "factor=3").encode())
        sh(["commit", "-q", "-a", "-m", "default"], repo, env)
        (repo / "config.py").write_bytes(b"RETRIES = 2\n")
        sh(["commit", "-q", "-a", "-m", "cfg"], repo, env)
        del subprocess
        for rev_a, rev_b, line, file in (("HEAD~2", "HEAD~1", 5, "app.py"), ("HEAD~1", "HEAD", 1, "config.py")):
            out = self.tmp / f"out_{line}"
            code, _o, err = cli_run("git", rev_a, rev_b, "--no-open", "--json", "--out", str(out), "--",
                                    sys.executable, "app.py", cwd=repo)
            self.assertEqual(code, 1, err)
            import json

            rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
            root = rep["summary"]["root"]
            self.assertEqual((root["origin"], root["file"], root["line"]), ("CODE", file, line), root)


class PermutedIterations(TempDirMixin, unittest.TestCase):
    """The same loop elements in another order are an order difference, not
    extra iterations on both sides (finding 7)."""

    def test_permuted_loop(self):
        write(self.tmp, {"votes.py": """
            import sys
            def tally(ballots):
                counts = {}
                for b in ballots:
                    counts[b] = counts.get(b, 0) + 1
                return counts
            def winner(counts):
                best = None
                for name in counts:
                    if best is None or counts[name] > counts[best]:
                        best = name
                return best
            print("winner:", winner(tally(sys.argv[1].split(","))))
        """})
        rep = pair(self.tmp, ["votes.py", "alice,bob,bob,alice"], ["votes.py", "bob,alice,alice,bob"])
        self.assertFalse([d for d in rep.divergences if d.kind is K.EXTRA_ITERATION])
        self.assertEqual(okind(rep), "ENV")
        self.assertNotIn("(B does not)", render(rep))

    def test_inserted_iteration_still_extra(self):
        write(self.tmp, {"ins.py": """
            import sys
            total = 0
            for w in sys.argv[1].split(","):
                total += len(w)
            print(total)
        """})
        rep = pair(self.tmp, ["ins.py", "x,a,b"], ["ins.py", "a,b"])
        extra = [d for d in rep.divergences if d.kind is K.EXTRA_ITERATION]
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0].side, "a")


class RuntimeObjectsAndProtocolExceptions(TempDirMixin, unittest.TestCase):
    """Threads / processes in scope do not make identical runs differ
    (finding 35); StopIteration / StopAsyncIteration are protocol control
    flow, not EXCEPTION divergences (finding 38)."""

    def test_thread_hash_ignores_ident(self):
        import threading

        from forkpoint.record.fingerprint import encode

        encs = []
        for _ in range(2):
            t = threading.Thread(target=lambda: None, name="w")
            t.start()
            t.join()
            encs.append(encode(t))
        self.assertNotEqual(encs[0][1:], [], encs)
        self.assertEqual(encs[0][1], encs[1][1])  # same hash although the idents differ

    def test_thread_hash_ignores_whether_it_already_finished(self):
        import threading

        from forkpoint.record.fingerprint import encode

        gate = threading.Event()
        t = threading.Thread(target=gate.wait, name="w")
        before = encode(t)
        t.start()
        running = encode(t)
        gate.set()
        t.join()
        done = encode(t)
        self.assertEqual(running[1], done[1])        # the hash does not depend on scheduling
        self.assertNotEqual(before[1], running[1])   # not started yet is a real difference

    def test_thread_hash_keeps_its_args_after_it_ends(self):
        import threading

        from forkpoint.record.fingerprint import encode

        hashes = []
        for arg in (1, 1, 2):
            t = threading.Thread(target=print, args=(arg,), kwargs={"end": ""}, name="w")
            seen = encode(t)[1]
            t.start()
            t.join()
            self.assertEqual(encode(t)[1], encode(t)[1])
            hashes.append((seen, encode(t)[1]))
        self.assertEqual(hashes[0][1], hashes[1][1])
        self.assertNotEqual(hashes[0][1], hashes[2][1])  # the args still count once run() deleted them

    def test_thread_subclass_hash_keeps_its_own_fields(self):
        import threading

        from forkpoint.record.fingerprint import encode

        class Job(threading.Thread):
            def __init__(self, n):
                super().__init__(name="job")
                self.n = n

            def run(self):
                pass

        a, b, c = Job(1), Job(1), Job(2)
        self.assertEqual(encode(a)[1], encode(b)[1])
        self.assertNotEqual(encode(a)[1], encode(c)[1])  # a subclass field is behaviour
        self.assertNotEqual(encode(Job(1))[1], encode(threading.Thread(name="job"))[1])
        named = [threading.Thread(name=f"w{i}") for i in range(3)]
        n0 = threading.active_count()
        self.assertEqual(len({encode(x)[1] for x in named}), 1)  # digit runs as '#' (D44)
        self.assertEqual(threading.active_count(), n0)

    def test_identical_threaded_runs(self):
        write(self.tmp, {"thr.py": """
            import sys, threading
            def work(v):
                print("worker", v * 10)
            t = threading.Thread(target=work, args=(int(sys.argv[1]),))
            t.start()
            t.join()
            print("done")
        """})
        rep = pair(self.tmp, ["thr.py", "1"], ["thr.py", "1"])
        self.assertEqual(rep.divergences, [], [(d.kind, d.vars) for d in rep.divergences])

    def test_async_and_generator_protocol(self):
        write(self.tmp, {"agen.py": """
            import asyncio, sys
            async def agen(n):
                for i in range(n):
                    await asyncio.sleep(0)
                    yield i
            async def main(n):
                return [v async for v in agen(n)]
            def take(it):
                out = []
                while True:
                    try:
                        out.append(next(it))
                    except StopIteration:
                        return out
            print(asyncio.run(main(int(sys.argv[1]))), take(iter(range(int(sys.argv[1])))))
        """})
        rep = pair(self.tmp, ["agen.py", "3"], ["agen.py", "4"])
        self.assertFalse([d for d in rep.divergences if d.kind is K.EXCEPTION])
        self.assertIs(fork(rep).kind, K.EXTRA_ITERATION)


class RecorderRobustness(TempDirMixin, unittest.TestCase):
    """A local whose attribute access raises keeps the frame recording
    (finding 33); recorder errors become a report warning."""

    PROXY = """
        import sys
        class Proxy:
            def __getattribute__(self, name):
                raise RuntimeError("proxy not configured: " + name)
        proxy = Proxy()
        n = int(sys.argv[1])
        total = 0
        for i in range(n):
            if i % 2:
                total += i
        print("total", total)
    """

    def test_hostile_proxy_does_not_stop_the_frame(self):
        import os

        write(self.tmp, {"px.py": self.PROXY})
        for rec in ("monitoring", "settrace"):
            _res, _proc, tr = record(self.tmp, ["px.py", "3"], 1, env={"FORKPOINT_RECORDER": rec}, tag=rec)
            self.assertEqual(tr.footer.get("errors"), 0, rec)
            self.assertIn(9, [s.line for s in tr.steps], rec)  # the loop body was recorded
            enc = next(s.delta["proxy"] for s in tr.steps if s.delta and "proxy" in s.delta)
            self.assertEqual(enc[0], "<unrepr-able Proxy>")
        del os
        rep = pair(self.tmp, ["px.py", "3"], ["px.py", "5"])
        self.assertEqual(okind(rep), "ENV")
        self.assertTrue([d for d in rep.divergences if d.kind is K.EXTRA_ITERATION])

    def test_recorder_errors_are_a_warning(self):
        write(self.tmp, {"ok.py": "x = 1\nprint(x)\n"})
        ra, pa, ta = record(self.tmp, ["ok.py"], 1)
        rb, pb, tb = record(self.tmp, ["ok.py"], 2)
        tb.footer = dict(tb.footer, errors=3, error="RuntimeError: boom")
        rep = analyze(ta, tb, mode="run", options=Options(), run_a=run_info_from(ra, pa, ta, "A"),
                      run_b=run_info_from(rb, pb, tb, "B"))
        self.assertTrue(any("recorder hit 3 internal errors" in w and "boom" in w for w in rep.summary.warnings),
                        rep.summary.warnings)


class RecordFailures(TempDirMixin, unittest.TestCase):
    """`record` of a script that cannot start exits 3; `diff` of two empty
    recordings exits 3 instead of "no divergence" (finding 69)."""

    def test_missing_script_and_empty_diff(self):
        from tests.test_gitmode import cli_run

        code, _out, err = cli_run("record", "-o", str(self.tmp / "m.fptrace"), "--", sys.executable, "missing.py",
                                  cwd=self.tmp)
        self.assertEqual(code, 3, err)
        self.assertIn("can't open file", err)
        _res, proc, _tr = record(self.tmp, ["missing.py"], 1)
        empty = proc.path
        code, out, err = cli_run("diff", str(empty), str(empty), "--no-open", "--out", str(self.tmp / "o"))
        self.assertEqual(code, 3, out + err)
        self.assertIn("nothing to compare", err)

    def test_footer_exit_follows_the_process(self):
        from forkpoint.pipeline import _fix_footer_exit

        p = self.tmp / "t.fptrace"
        p.write_text('{"fp":1,"k":"header"}\n["L",1,1,{}]\n{"k":"end","exit":0,"steps":1}\n', encoding="utf-8")
        tr = read_trace(str(p))
        _fix_footer_exit(str(p), tr, 2)
        self.assertEqual(read_trace(str(p)).footer["exit"], 2)
        self.assertEqual(read_trace(str(p)).footer["steps"], 1)


class TruncatedOutput(TempDirMixin, unittest.TestCase):
    """--max-steps keeps recording stdout, and output written after the
    truncation has no invented origin (findings 41 / 73)."""

    def test_output_after_truncation(self):
        write(self.tmp, {"long.py": """
            import sys
            n = int(sys.argv[1])
            acc = 0
            for i in range(20000):
                acc += i % 7
            if n > 1:
                acc += 1
            print("acc", acc)
        """})
        opts = Options(timeout=120, max_steps=50)
        rep = pair(self.tmp, ["long.py", "1"], ["long.py", "2"], options=opts)
        txt = render(rep)
        self.assertNotIn("Output identical", txt)
        self.assertIn("acc 59997", txt)
        self.assertIn("acc 59998", txt)
        outs = [ch.origin for k, ch in rep.chains.items() if k != "fork" and ch.origin is not None
                and "recording stopped" in ch.origin.label]
        self.assertTrue(outs, {k: ch.origin and ch.origin.label for k, ch in rep.chains.items()})
        self.assertEqual(outs[0].origin.value, "UNKNOWN")
        self.assertNotIn("range()", txt)
        same = pair(self.tmp, ["long.py", "1"], ["long.py", "1"], options=opts, tag="s")
        self.assertIn("No divergence", render(same))


class ByteLevelStdout(TempDirMixin, unittest.TestCase):
    """stdout written through sys.stdout.buffer or a TextIOWrapper built on
    it is recorded (finding 39, buffer part)."""

    def test_buffer_and_rewrapped_stream(self):
        write(self.tmp, {"b.py": """
            import io, json, sys
            sys.stdout.buffer.write(json.dumps({"k": sys.argv[1]}).encode() + b"\\n")
            sys.stdout.buffer.flush()
            out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
            out.write("caf\\u00e9 " + sys.argv[1] + "\\n")
            out.flush()
            out.detach()
            print("plain", sys.argv[1])
        """})
        res, _proc, tr = record(self.tmp, ["b.py", "1"], 1)
        self.assertEqual(tr.stdout, '{"k": "1"}\ncaf\u00e9 1\nplain 1\n')
        self.assertEqual(res.stdout, tr.stdout)
        rep = pair(self.tmp, ["b.py", "1"], ["b.py", "2"], tag="p")
        self.assertNotIn("Output identical", render(rep))


class ChildStdinAndEncoding(TempDirMixin, unittest.TestCase):
    """forkpoint's redirected stdin reaches the recorded program; an idle
    pipe does not hang it; PYTHONUTF8 is not forced on the child (findings
    10 / 32 / 31)."""

    PROG = {"wc.py": """
        import sys
        print("words", len(sys.stdin.read().split()))
    """}

    def _record(self, stdin, name):
        import subprocess

        out = self.tmp / f"{name}.fptrace"
        cp = subprocess.run([sys.executable, "-m", "forkpoint", "record", "-o", str(out), "--",
                             sys.executable, "wc.py"], cwd=self.tmp, stdin=stdin, capture_output=True,
                            timeout=120, env=_cli_env())
        self.assertEqual(cp.returncode, 0, cp.stderr)
        return [e for e in read_trace(str(out)).events if getattr(e, "text", None)], cp

    def test_file_on_stdin_reaches_the_program(self):
        write(self.tmp, self.PROG)
        (self.tmp / "in.txt").write_text("alpha beta gamma\n", encoding="utf-8")
        with open(self.tmp / "in.txt", "rb") as f:
            outs, _ = self._record(f, "f")
        self.assertIn("words 3", "".join(e.text for e in outs))

    def test_idle_pipe_is_not_waited_for(self):
        import subprocess
        import time

        write(self.tmp, self.PROG)
        t0 = time.monotonic()
        outs, cp = self._record(subprocess.PIPE, "p")  # run() closes it only at the end
        self.assertIn("words 0", "".join(e.text for e in outs))
        self.assertNotIn(b"end-of-file", cp.stderr)
        self.assertLess(time.monotonic() - t0, 60)

    def test_child_does_not_run_in_utf8_mode(self):
        import os
        import subprocess

        write(self.tmp, {"m.py": "import sys\nprint('utf8', sys.flags.utf8_mode)\n"})
        native = subprocess.run([sys.executable, "m.py"], cwd=self.tmp, capture_output=True, text=True,
                                env={**os.environ, "PYTHONHASHSEED": "0"}).stdout
        _res, _proc, tr = record(self.tmp, ["m.py"], 1)
        txt = "".join(getattr(e, "text", "") or "" for e in tr.events)
        self.assertEqual(txt, native)


def _cli_env():
    import os

    env = dict(os.environ)
    env.pop("PYTHONUTF8", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return env


if __name__ == "__main__":
    unittest.main()
