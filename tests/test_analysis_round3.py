"""Regression tests for analysis findings of the third review round.

* run mode with two different entry scripts pairs them (SrcMap.for_runs), so
  the fork is a CONTROL whose origin is the CODE line that changed;
* comprehensions: a call re-wrapped over several lines inside a comprehension
  is no CONTROL "A -> ?, B -> ?"; a fork in a multi-line comprehension filter
  is reported at the filter line with the filter as its condition; a loop
  that ends on one side names the next line ("past the block");
* origins: aliased imports (``from random import choice as pick``, ``import
  time as t``), Random instances (``RNG.random()``), ``random.seed`` from the
  clock (walk continues through the seed to TIME), os.listdir contents vs
  order;
* output written by library code (unittest) is attributed to the user call
  site; --mask-time masks durations and clock times;
* a list shared through a mutable default argument: the chain follows the
  mutation to the shared object's binding and the default;
* internal-only VALUE differences: "Runs behave identically", exit 0 unless
  --strict;
* verdict bounds long values and uses thousands separators; the CODE label
  reads "A: `old` -> B: `new`".
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
import unittest

from forkpoint.align.normalize import Comparator
from forkpoint.align.srcmap import SrcMap, similarity
from forkpoint.cause import sources
from forkpoint.config import Options
from forkpoint.datatypes import DivergenceKind as K
from forkpoint.datatypes import Origin
from tests.support import TempDirMixin
from tests.test_analysis_fixes import fork, origin, pair, render, write
from tests.test_gitmode import cli_run
from tests.test_gitmode_codeonly import make_repo

HAVE_GIT = shutil.which("git") is not None


def _chain_texts(rep, key="fork") -> list:
    ch = rep.chains.get(key)
    return [(s.file, s.line, s.note or "") for s in ch.steps] if ch is not None else []


# ----------------------------------------------------------------- item 1
IMPL_OLD = """
    def score(words):
        total = 0
        for w in words:
            if len(w) > 3:
                total += len(w)
        return total


    print(score(["tree", "a", "house", "cat"]))
"""


class TwoScripts(TempDirMixin, unittest.TestCase):
    def test_entry_scripts_paired_code_origin(self):
        write(self.tmp, {"impl_old.py": IMPL_OLD, "impl_new.py": IMPL_OLD.replace("> 3", ">= 3")})
        rep = pair(self.tmp, ["impl_old.py"], ["impl_new.py"])
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 4)
        o = origin(rep)
        self.assertIs(o.origin, Origin.CODE)
        self.assertEqual(o.label, "line changed, A: `if len(w) > 3:` → B: `if len(w) >= 3:`")
        self.assertGreater(rep.summary.match_ratio, 0.8)

    def test_paired_files_helpers(self):
        a = "def f():\n    return 1\nx = f()\nprint(x)\n"
        b = "def f():\n    return 2\nx = f()\nprint(x)\n"
        self.assertAlmostEqual(similarity(a, b), 0.75)
        self.assertLess(similarity(a, "import os\nos.getcwd()\n"), 0.5)
        self.assertEqual(similarity(a, None), 0.0)
        sm = SrcMap.build({"old.py": (a, b)}, renames={"old.py": "new.py"})
        self.assertEqual(sm.canon("b", "new.py"), "old.py")
        self.assertEqual(sm.canon("a", "old.py"), "old.py")


# ----------------------------------------------------------------- item 2
GRADES_V1 = textwrap.dedent("""\
    SCORES = {"ann": [91, 78, 88], "bob": [59, 61, 70], "cy": [100, 95, 99], "dee": [69, 70, 71]}


    def letter(avg):
        if avg >= 90:
            return "A"
        if avg >= 80:
            return "B"
        if avg >= 70:
            return "C"
        return "F"


    def summarize(scores):
        report = {
            name: letter(sum(marks) / len(marks))
            for name, marks in scores.items()
            if marks
        }
        return report


    def main():
        rep = summarize(SCORES)
        passing = [n for n, g in rep.items() if g != "F"]
        print("passing:", ", ".join(passing))


    main()
    """)

GRADES_V2 = GRADES_V1.replace(
    "        name: letter(sum(marks) / len(marks))\n",
    "        name: letter(\n"
    "            sum(marks) / len(marks)\n"
    "        )\n")
assert GRADES_V2 != GRADES_V1

ORDERS = """
    import os

    ORDERS = [
        {"id": 1, "amount": 40.0, "country": "DE"},
        {"id": 2, "amount": 15.5, "country": "FR"},
        {"id": 3, "amount": 99.9, "country": "DE"},
        {"id": 4, "amount": 20.0, "country": "US"},
    ]


    def eligible(orders, minimum):
        return [
            o["id"]
            for o in orders
            if o["amount"] >= minimum
            and o["country"] != "US"
        ]


    def main():
        minimum = float(os.environ.get("MIN_AMOUNT", "20"))
        ids = eligible(ORDERS, minimum)
        print("eligible:", ids)


    main()
"""

LOOPEND = """
    import sys


    def f(xs, t):
        n = 0
        for x in xs:
            n += 1
            if x > t:
                n += 10
        return n


    print(f([1, 3, 9], int(sys.argv[1])))
"""


class Comprehensions(TempDirMixin, unittest.TestCase):
    @unittest.skipUnless(HAVE_GIT, "git is not installed")
    def test_rewrapped_call_in_comprehension_no_control(self):
        repo = make_repo(self.tmp, "grades.py", [GRADES_V1, GRADES_V2])
        out = self.tmp / "out"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "100", "--out", str(out),
                                    "--", sys.executable, "grades.py", cwd=repo)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertEqual([d for d in rep["divergences"] if d["kind"] == "CONTROL"], [], stdout + err)
        self.assertNotIn("→ ?", stdout)
        self.assertEqual(code, 0, stdout + err)

    def test_fork_in_multiline_filter(self):
        write(self.tmp, {"orders.py": ORDERS})
        rep = pair(self.tmp, ["orders.py"], ["orders.py"], env_a={"MIN_AMOUNT": "20"},
                   env_b={"MIN_AMOUNT": "15"})
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        self.assertEqual(f.detail["branch_line"], 15)  # the filter line, not the comprehension's first
        self.assertIn('o["amount"] >= minimum', f.detail.get("test") or "")
        self.assertEqual(f.detail["taken"], {"a": None, "b": None})
        lines = [ln for _f, ln, _t in _chain_texts(rep)]
        self.assertIn(15, lines)
        self.assertIs(origin(rep).origin, Origin.ENV)

    def test_loop_end_arm_names_next_line(self):
        write(self.tmp, {"le.py": LOOPEND})
        rep = pair(self.tmp, ["le.py", "5"], ["le.py", "2"])
        f = fork(rep)
        self.assertIs(f.kind, K.CONTROL)
        text = render(rep)
        self.assertNotIn("→ ?", text)


# ------------------------------------------------------------- items 3, 4, 5
class Origins(TempDirMixin, unittest.TestCase):
    def kinds(self, src):
        """Origin kinds of the last line of ``src`` (a list: [] or [kind])."""
        text = textwrap.dedent(src).strip()
        m = sources.match_source(text, len(text.splitlines()))
        return [m.origin] if m is not None else []

    def test_aliased_imports(self):
        self.assertIn(Origin.RANDOM, self.kinds("from random import choice as pick\nc = pick(['a', 'b'])"))
        self.assertIn(Origin.TIME, self.kinds("import time as t\nns = t.time_ns()"))
        self.assertIn(Origin.TIME, self.kinds("from time import time\nnow = time()"))
        self.assertIn(Origin.TIME, self.kinds("from datetime import datetime as dt\nx = dt.now()"))
        # a local function that happens to be called pick is not RANDOM
        self.assertNotIn(Origin.RANDOM, self.kinds("def pick(xs):\n    return xs[0]\nc = pick(['a'])"))

    def test_resolve_alias(self):
        self.assertEqual(sources.resolve_alias("t.time_ns", {"t": "time"}), "time.time_ns")
        self.assertEqual(sources.resolve_alias("pick", {"pick": "random.choice"}), "random.choice")
        self.assertEqual(sources.resolve_alias("foo.bar", {}), "foo.bar")

    def test_defuse_imports(self):
        from forkpoint.cause.defuse import DefUse

        src = "import time as t\nfrom random import choice as pick, seed\nimport os.path\n"
        du = DefUse(lambda f: src if f == "m.py" else None)
        imp = du.imports("m.py")
        self.assertEqual(imp.get("t"), "time")
        self.assertEqual(imp.get("pick"), "random.choice")
        self.assertEqual(imp.get("seed"), "random.seed")

    def test_seed_call(self):
        import ast

        tree = ast.parse("random.seed(s)\nrng = random.Random(42)\nx = random.random()\nr.seed(1)")
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.stmt)]
        self.assertIsNotNone(sources.seed_call(calls[0]))
        self.assertIsNone(sources.seed_call(calls[1]))  # a constructor seeds an instance only
        self.assertIsNotNone(sources.seed_call(calls[1], instance="rng"))
        self.assertIsNone(sources.seed_call(calls[2]))
        self.assertIsNotNone(sources.seed_call(calls[3], instance="r"))

    def test_aliased_random_run(self):
        write(self.tmp, {"alias.py": """
            from random import choice as pick
            import os

            def color():
                c = pick(["red", "blue"])
                return c

            print([color() for _ in range(30)])
        """})
        rep = pair(self.tmp, ["alias.py"], ["alias.py"])
        self.assertTrue(rep.divergences)  # 30 unseeded picks: equal with probability 2**-30
        o = origin(rep)
        self.assertIs(o.origin, Origin.RANDOM, o.label)
        self.assertIn("random.choice", o.label)  # the alias resolved

    def test_rng_instance_and_seed_from_clock(self):
        write(self.tmp, {"seeded.py": """
            import random
            import time

            RNG = random.Random()


            def setup():
                seed = time.time_ns()
                random.seed(seed)


            def main():
                setup()
                x = random.random()
                print("x", x)
                y = RNG.random()
                print("y", y)


            main()
        """})
        rep = pair(self.tmp, ["seeded.py"], ["seeded.py"])
        self.assertTrue(rep.divergences)
        # the draw `x = random.random()` is traced through the seed to the clock
        through = [c for c in rep.chains.values() if any("random.seed(seed)" in (s.note or "") for s in c.steps)]
        self.assertTrue(through, {k: [s.note for s in c.steps] for k, c in rep.chains.items()})
        for c in through:
            self.assertIs(c.origin.origin, Origin.TIME, c.origin.label)
        # the y line is an independent RANDOM origin (a Random instance)
        found = [c.origin for k, c in rep.chains.items() if c.origin is not None
                 and c.origin.origin is Origin.RANDOM]
        self.assertTrue(any("Random instance" in o.label for o in found), [o.label for o in found])

    def test_listdir_contents_differ(self):
        write(self.tmp, {"fsc.py": """
            import os

            d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
            os.makedirs(d, exist_ok=True)
            for old in os.listdir(d):
                os.remove(os.path.join(d, old))
            for n in ["a.txt", "b.txt"]:
                open(os.path.join(d, n), "w").close()
            if os.environ.get("EXTRA") == "1":
                open(os.path.join(d, "c.txt"), "w").close()


            def listing():
                entries = os.listdir(d)
                return entries


            print(len(listing()))
        """})
        rep = pair(self.tmp, ["fsc.py"], ["fsc.py"], env_a={"EXTRA": "0"}, env_b={"EXTRA": "1"})
        fs = [c.origin for c in rep.chains.values() if c.origin is not None
              and c.origin.origin is Origin.FS_ORDER]
        self.assertTrue(fs, [c.origin.label for c in rep.chains.values() if c.origin])
        self.assertTrue(all(o.detail.get("contents_differ") for o in fs))
        self.assertIn("contents differ", fs[0].label)


# ----------------------------------------------------------------- item 6
class LibraryOutput(TempDirMixin, unittest.TestCase):
    def test_mask_time_durations(self):
        c = Comparator(mask_time=True)
        self.assertEqual(c.mask_text("Ran 2 tests in 0.003s"), c.mask_text("Ran 2 tests in 0.015s"))
        self.assertEqual(c.mask_text("took 12 ms"), c.mask_text("took 7 ms"))
        self.assertEqual(c.mask_text("at 12:34:56"), c.mask_text("at 01:02:03"))
        self.assertNotEqual(c.mask_text("v1.2s"), "v…")  # identifiers are left alone
        plain = Comparator()
        self.assertNotEqual(plain.mask_text("Ran 2 tests in 0.003s"), plain.mask_text("Ran 2 tests in 0.015s"))

    def test_unittest_output_attributed_to_user_call(self):
        write(self.tmp, {
            "grading.py": """
                import os

                LIMIT = int(os.environ.get("LIMIT", "90"))


                def grade(score):
                    if score > LIMIT:
                        return "A"
                    return "B"
            """,
            "test_grading.py": """
                import unittest
                from grading import grade


                class T(unittest.TestCase):
                    def test_top(self):
                        g = grade(90)
                        self.assertEqual(g, "B")


                unittest.main()
            """})
        rep = pair(self.tmp, ["test_grading.py"], ["test_grading.py"], env_a={"LIMIT": "90"},
                   env_b={"LIMIT": "80"}, options=Options(timeout=120, mask_time=True))
        self.assertTrue(rep.divergences)
        origins = [c.origin for c in rep.chains.values() if c.origin is not None]
        self.assertTrue(any(o.origin is Origin.ENV for o in origins), [o.label for o in origins])
        texts = " | ".join(s.note or "" for c in rep.chains.values() for s in c.steps)
        self.assertIn("grade(90)", texts)


# ----------------------------------------------------------------- item 7
TEAM = """
    import os


    class Team:
        def __init__(self, name, members=[]):
            self.name = name
            self.members = members

        def add(self, person):
            if person in self.members:
                return False
            self.members.append(person)
            return True


    def build():
        a = Team("alpha")
        b = Team("beta") if os.environ.get("SHARE") == "1" else Team("beta", [])
        log = []
        for team, person in [(a, "ann"), (b, "ann")]:
            ok = team.add(person)
            log.append(f"{team.name}+{person}:{'ok' if ok else 'dup'}")
        return log


    print(build())
"""


class SharedMutable(TempDirMixin, unittest.TestCase):
    def test_alias_mutation_followed(self):
        write(self.tmp, {"team.py": TEAM})
        rep = pair(self.tmp, ["team.py"], ["team.py"], env_a={"SHARE": "0"}, env_b={"SHARE": "1"})
        self.assertTrue(rep.divergences)
        notes = [s.note or "" for c in rep.chains.values() for s in c.steps]
        self.assertTrue(any("shared mutable object" in n for n in notes), notes)
        origins = [c.origin for c in rep.chains.values() if c.origin is not None]
        self.assertTrue(any(o.origin is Origin.ENV for o in origins), [o.label for o in origins])


# ----------------------------------------------------------------- item 8
STAMP = """
    import time


    def work(xs):
        started = time.time()
        total = sum(xs)
        return total


    print(work([1, 2, 3]))
"""


class InternalOnly(TempDirMixin, unittest.TestCase):
    def test_internal_only_exit_zero_unless_strict(self):
        from forkpoint.report import narrate, termbox  # noqa: F401  (imported for the render below)

        write(self.tmp, {"stamp.py": STAMP})
        rep = pair(self.tmp, ["stamp.py"], ["stamp.py"])
        self.assertTrue(rep.divergences)
        self.assertTrue(all(d.kind is K.VALUE for d in rep.divergences))
        self.assertTrue(rep.summary.internal_only)
        self.assertEqual(rep.exit_code, 0)
        self.assertTrue(rep.summary.verdict.startswith("Runs behave identically"), rep.summary.verdict)
        self.assertIn("internal value", rep.summary.verdict)
        self.assertIn("Runs behave identically", render(rep))
        self.assertTrue(rep.to_json()["summary"]["internal_only"])
        rep.options = dict(rep.options or {}, strict=True)
        self.assertEqual(rep.exit_code, 1)

    def test_output_difference_is_not_internal(self):
        write(self.tmp, {"p.py": "import os\nx = os.environ.get('X')\nprint(x)\n"})
        rep = pair(self.tmp, ["p.py"], ["p.py"], env_a={"X": "1"}, env_b={"X": "2"})
        self.assertFalse(rep.summary.internal_only)
        self.assertEqual(rep.exit_code, 1)
        self.assertNotIn("internal_only", rep.to_json()["summary"])

    def test_strict_option(self):
        from forkpoint.cli import build_parser

        ns = build_parser().parse_args(["run", "--strict", "x.py", "y.py"])
        self.assertTrue(ns.strict)


# ------------------------------------------------------------- items 10, 11
class Labels(unittest.TestCase):
    def test_code_label(self):
        m = sources.code_origin("f.py", 3, "x = 1", 3, "x = 2")
        self.assertEqual(m.label, "line changed, A: `x = 1` → B: `x = 2`")
        self.assertEqual(sources.code_origin("f.py", None, "", 3, "y = 2").label, "added in B: `y = 2`")
        self.assertEqual(sources.code_origin("f.py", 3, "y = 2", None, "").label, "removed in B: `y = 2`")

    def test_verdict_bounds_values(self):
        from forkpoint.report import narrate

        long = "'" + "x" * 500 + "'"
        self.assertLessEqual(len(narrate._cut(long, narrate.VERDICT_VALUE_WIDTH)), narrate.VERDICT_VALUE_WIDTH)
        self.assertEqual(narrate._cut("abc", 60), "abc")


class VerdictRun(TempDirMixin, unittest.TestCase):
    def test_long_value_and_thousands(self):
        write(self.tmp, {"big.py": """
            import os

            def run():
                n = 0
                for i in range(1500):
                    n += i
                big = os.environ.get("V", "a") * 400
                return big


            print(run()[:3])
        """})
        rep = pair(self.tmp, ["big.py"], ["big.py"], env_a={"V": "a"}, env_b={"V": "b"})
        v = rep.summary.verdict
        self.assertLess(len(v), 400, v)
        self.assertRegex(v, r"\d,\d{3} steps")


if __name__ == "__main__":
    unittest.main()
