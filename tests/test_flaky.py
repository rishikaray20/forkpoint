"""modes/flaky.py and report.term.Progress (stage 6).

SPEC 8.3: with fx_flaky (fails iff FORKPOINT_RUN_INDEX == "3") the pair is
found within 5 runs, A passes and B fails, the origin is ENV (asserted once
causal chains exist), and ``-n 2`` never fails: exit 0 + "never failed".
Plus unit tests for seeds, outcomes, pair selection, the --parallel prefix
rule, Ctrl-C, early stop, pruning and the progress line.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from forkpoint import cli
from forkpoint.config import Options
from forkpoint.modes import flaky
from forkpoint.modes.flaky import FlakyResult, FlakyRun, classify_outcome, seed_for, select_pair
from forkpoint.modes.runner import ProcessTrace, RunResult
from forkpoint.report.term import Progress
from forkpoint.winterm import TermCaps
from tests.support import FIXTURES, TempDirMixin


def rr(exit_code=0, *, stdout="", stderr="", timed_out=False, procs=1, error=None, run_dir="") -> RunResult:
    r = RunResult(cmd=["python", "x.py"], original_cmd=["python", "x.py"], cwd=".", root=".", run_dir=run_dir)
    r.exit_code = exit_code
    r.stdout, r.stderr, r.timed_out, r.error = stdout, stderr, timed_out, error
    r.processes = [ProcessTrace(i, 100 + i, f"p{i}.fptrace", ["x.py", f"arg{i}"]) for i in range(procs)]
    return r


def run(index, outcome, steps=10, run_dir="") -> FlakyRun:
    return FlakyRun(index=index, result=rr(0 if outcome == "pass" else 1, run_dir=run_dir), outcome=outcome,
                    seed=seed_for(index), steps=steps)


def cli_run(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


# --------------------------------------------------------------- unit tests
class TestSeeds(unittest.TestCase):
    def test_distinct_deterministic_in_range(self):
        seeds = [seed_for(i) for i in range(1, 30001)]
        self.assertEqual(len(set(seeds)), len(seeds))
        for s in seeds:
            self.assertTrue(s.isdigit())
            self.assertTrue(1 <= int(s) <= 4294967295)
        self.assertEqual(seed_for(1), "1187")
        self.assertEqual(seed_for(7), seed_for(7))
        self.assertTrue(all(len(seed_for(i)) <= 4 for i in range(1, 100)))

    def test_bad_index(self):
        with self.assertRaises(ValueError):
            seed_for(0)


class TestOutcome(unittest.TestCase):
    def test_exit_code(self):
        o = Options()
        self.assertEqual(classify_outcome(rr(0), o), "pass")
        self.assertEqual(classify_outcome(rr(1), o), "fail")
        self.assertEqual(classify_outcome(rr(-11), o), "fail")
        self.assertEqual(classify_outcome(rr(None), o), "error")

    def test_unrecorded_runs_are_errors(self):
        o = Options()
        self.assertEqual(classify_outcome(rr(0, procs=0), o), "error")
        self.assertEqual(classify_outcome(rr(None, procs=0, error="cannot start"), o), "error")
        # --process selector that matches nothing
        self.assertEqual(classify_outcome(rr(0), Options(process="nomatch")), "error")
        self.assertEqual(classify_outcome(rr(0), Options(process="arg0")), "pass")

    def test_timeout_fails(self):
        self.assertEqual(classify_outcome(rr(0, timed_out=True), Options()), "fail")
        self.assertEqual(classify_outcome(rr(1, timed_out=True, stdout="OK"), Options(pass_if_output="OK")),
                         "fail")

    def test_regexes(self):
        o = Options(fail_if_output=r"^ERROR\b", pass_if_output=r"all good")
        self.assertEqual(classify_outcome(rr(0, stdout="x\nERROR boom\n"), o), "fail")
        self.assertEqual(classify_outcome(rr(0, stderr="ERROR: x"), o), "fail")  # stderr too
        self.assertEqual(classify_outcome(rr(1, stdout="all good"), o), "pass")
        # fail beats pass
        self.assertEqual(classify_outcome(rr(0, stdout="all good\nERROR"), o), "fail")
        # neither matches -> exit code
        self.assertEqual(classify_outcome(rr(3, stdout="meh"), o), "fail")
        self.assertEqual(classify_outcome(rr(0, stdout="meh"), o), "pass")
        # no match across the stdout/stderr boundary
        self.assertEqual(classify_outcome(rr(0, stdout="ERR", stderr="OR x"), Options(fail_if_output="ERROR")),
                         "pass")


class TestSelectPair(unittest.TestCase):
    def test_rule(self):
        runs = [run(1, "pass", 100), run(2, "pass", 108), run(3, "error", 0), run(4, "fail", 110),
                run(5, "pass", 112), run(6, "fail", 50)]
        a, b = select_pair(runs)
        self.assertEqual(b.index, 4)  # first fail
        self.assertEqual(a.index, 2)  # |108-110| = 2 ties |112-110| = 2: earliest wins
        self.assertEqual(a.label, "#2 PASS")
        self.assertEqual(b.label, "#4 FAIL")

    def test_none(self):
        self.assertIsNone(select_pair([]))
        self.assertIsNone(select_pair([run(1, "pass"), run(2, "pass")]))
        self.assertIsNone(select_pair([run(1, "fail"), run(2, "error")]))

    def test_result_counts(self):
        r = FlakyResult(runs=[run(1, "pass"), run(2, "fail"), run(3, "error")])
        self.assertEqual((r.passes, r.fails, r.found), (1, 1, False))


class FakeRuns:
    """Stand-in for flaky._one_run: outcome per index, optional delays."""

    def __init__(self, outcomes: dict, delays: dict | None = None, default="pass", interrupt_at=None):
        self.outcomes, self.delays, self.default = outcomes, delays or {}, default
        self.interrupt_at = interrupt_at
        self.started: list = []
        self.lock = threading.Lock()

    def __call__(self, cmd, options, work_dir, index, user_seed):
        with self.lock:
            self.started.append(index)
        if index == self.interrupt_at:
            raise KeyboardInterrupt
        time.sleep(self.delays.get(index, 0))
        outcome = self.outcomes.get(index, self.default)
        res = rr(0 if outcome == "pass" else 1, procs=0 if outcome == "error" else 1,
                 run_dir=str(Path(work_dir) / f"run{index}"))
        if outcome == "error":
            res.error = "cannot start"
        return FlakyRun(index, res, outcome, seed_for(index), steps=10 + index)


class TestHunt(TempDirMixin, unittest.TestCase):
    def hunt(self, fake, **opts):
        seen = []
        with mock.patch.object(flaky, "_one_run", fake):
            res = flaky.hunt(["python", "x.py"], Options(**opts), self.tmp / "w",
                             progress=lambda r: seen.append((len(r.runs), r.passes, r.fails, r.found)))
        return res, seen

    def test_sequential_stops_at_pair(self):
        res, seen = self.hunt(FakeRuns({3: "fail"}), runs=10)
        self.assertEqual([r.index for r in res.runs], [1, 2, 3])
        self.assertTrue(res.found)
        self.assertEqual((res.pass_run.index, res.fail_run.index), (2, 3))  # 12 is closest to 13
        self.assertEqual(seen, [(1, 1, 0, False), (2, 2, 0, False), (3, 2, 1, True)])
        self.assertFalse(res.interrupted)

    def test_never_failed_runs_all(self):
        res, seen = self.hunt(FakeRuns({}), runs=4)
        self.assertEqual(len(res.runs), 4)
        self.assertFalse(res.found)
        self.assertEqual(len(seen), 4)

    def test_fail_first_then_pass(self):
        res, _ = self.hunt(FakeRuns({1: "fail", 2: "fail"}), runs=10)
        self.assertEqual((res.pass_run.index, res.fail_run.index), (3, 1))

    def test_parallel_gives_the_sequential_pair(self):
        # run 5 fails quickly while 2..4 are slow; run 3 also fails. The
        # sequential answer is (#2, #3); parallel must not pick #5.
        outcomes = {3: "fail", 5: "fail"}
        delays = {2: 0.4, 3: 0.3, 4: 0.5, 5: 0.0}
        seq, _ = self.hunt(FakeRuns(outcomes), runs=8)
        par, _ = self.hunt(FakeRuns(outcomes, delays), runs=8, parallel=4)
        self.assertEqual((seq.pass_run.index, seq.fail_run.index), (2, 3))
        self.assertEqual((par.pass_run.index, par.fail_run.index), (2, 3))
        self.assertTrue(all(r.index <= 8 for r in par.runs))

    def test_parallel_never_failed(self):
        fake = FakeRuns({})
        res, seen = self.hunt(fake, runs=6, parallel=3)
        self.assertEqual([r.index for r in res.runs], [1, 2, 3, 4, 5, 6])
        self.assertEqual(sorted(fake.started), [1, 2, 3, 4, 5, 6])
        self.assertFalse(res.found)

    def test_parallel_stops_submitting(self):
        fake = FakeRuns({2: "fail"}, delays={i: 0.05 for i in range(1, 30)})
        res, _ = self.hunt(fake, runs=30, parallel=2)
        self.assertTrue(res.found)
        self.assertLess(len(fake.started), 10)

    def test_ctrl_c_sequential(self):
        fake = FakeRuns({}, interrupt_at=3)
        res, _ = self.hunt(fake, runs=10)
        self.assertTrue(res.interrupted)
        self.assertEqual([r.index for r in res.runs], [1, 2])
        self.assertEqual(fake.started, [1, 2, 3])
        self.assertFalse(res.found)

    def test_ctrl_c_with_a_pair_still_diffs(self):
        # parallel: run 2 fails, run 1 is still running when Ctrl-C comes
        # -> the pair is chosen from every finished run (#3 pass, #2 fail)
        calls = {"n": 0}
        real_wait = flaky.wait

        def wait(fs, timeout=None, **kw):
            calls["n"] += 1
            if calls["n"] == 8:
                raise KeyboardInterrupt
            return real_wait(fs, timeout=0.05, **kw)

        fake = FakeRuns({2: "fail"}, delays={1: 0.6, 2: 0.0, 3: 0.0, 4: 0.6})
        with mock.patch.object(flaky, "wait", wait):
            res, _ = self.hunt(fake, runs=4, parallel=4)
        self.assertTrue(res.interrupted)
        self.assertTrue(res.found)
        self.assertEqual((res.pass_run.index, res.fail_run.index), (3, 2))

    def test_ctrl_c_parallel(self):
        calls = {"n": 0}
        real_wait = flaky.wait

        def wait(*a, **k):
            calls["n"] += 1
            if calls["n"] == 3:
                raise KeyboardInterrupt
            return real_wait(*a, **k)

        fake = FakeRuns({}, delays={i: 0.1 for i in range(1, 50)})
        with mock.patch.object(flaky, "wait", wait):
            res, _ = self.hunt(fake, runs=40, parallel=2)
        self.assertTrue(res.interrupted)
        self.assertFalse(res.found)
        self.assertLess(len(fake.started), 40)

    def test_hopeless_stops_early(self):
        res, _ = self.hunt(FakeRuns({}, default="error"), runs=30)
        self.assertEqual(len(res.runs), 1)  # a spawn failure: no point in 29 more
        self.assertFalse(res.found)

    def test_prune_keeps_only_candidates(self):
        runs = []
        for i, outcome in enumerate(["pass", "fail", "fail", "error"], 1):
            d = self.tmp / f"run{i}"
            (d / "traces").mkdir(parents=True)
            runs.append(run(i, outcome, run_dir=str(d)))
        flaky._prune(FlakyResult(runs=runs))
        self.assertEqual([(self.tmp / f"run{i}" / "traces").is_dir() for i in (1, 2, 3, 4)],
                         [True, True, False, False])

    def test_user_seed_is_kept(self):
        with mock.patch.dict(os.environ, {"PYTHONHASHSEED": "42"}):
            captured = {}

            def record_run(cmd, options, run_dir, **kw):
                captured.update(kw)
                return rr(0, run_dir=str(run_dir))

            with mock.patch("forkpoint.modes.runner.record_run", record_run), \
                    mock.patch.object(flaky, "_primary_steps", lambda r, o: 5):
                fr = flaky._one_run(["python", "x.py"], Options(), self.tmp, 4, "42")
        self.assertEqual(captured["env_extra"], {})
        self.assertEqual(captured["run_index"], 4)
        self.assertEqual(fr.seed, "42")
        self.assertEqual((fr.outcome, fr.steps), ("pass", 5))


# ---------------------------------------------------------------- progress
class FakeTTY(io.StringIO):
    def __init__(self, tty=True, encoding="utf-8"):
        super().__init__()
        self._tty, self._enc = tty, encoding

    def isatty(self):
        return self._tty

    @property
    def encoding(self):
        return self._enc


CAPS = TermCaps(color=False, unicode=True, vt=True, width=80)


class TestProgress(unittest.TestCase):
    def test_line_layout(self):
        p = Progress(30)
        line = p.line(13, 12, 1, "pair found, stopping", width=100)
        self.assertTrue(line.startswith(" runs  ■■"))
        self.assertIn("□", line)
        self.assertIn("13/30", line)
        self.assertIn("pass 12  fail 1", line)
        self.assertTrue(line.endswith("→ pair found, stopping"))
        self.assertLessEqual(len(line), 99)
        bar = line.split()[1]
        self.assertEqual(bar.count("■"), 12)
        self.assertEqual(bar.count("□"), 1)

    def test_ascii_and_errors(self):
        line = Progress(5).line(4, 2, 1, "x", unicode=False)
        self.assertTrue(line.startswith(" runs  ##X?.  4/5"))
        self.assertIn("error 1", line)
        self.assertIn("-> x", line)
        self.assertTrue(all(ord(c) < 128 for c in line))

    def test_width_and_scaling(self):
        p = Progress(1000)
        for w in (40, 60, 80, 120):
            line = p.line(900, 899, 1, "a rather long note that will not fit everywhere", width=w)
            self.assertLessEqual(len(line), w - 1, (w, line))
            self.assertIn("□", line)  # a single fail keeps a cell
        line = Progress(100).line(0, 0, 0, width=80)
        self.assertNotIn("■", line)

    def test_color(self):
        plain = Progress(3).line(2, 1, 1)
        colored = Progress(3).line(2, 1, 1, color=True)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\x1b[31;1m□", colored)
        self.assertEqual(Progress._visible_len(colored), len(plain))

    def test_non_tty_prints_one_line_per_update(self):
        f = FakeTTY(tty=False)
        p = Progress(3, caps=CAPS, file=f)
        p.update(1, 1, 0)
        p.update(2, 1, 1, "pair found, stopping")
        p.finish("pair: #1 PASS vs #2 FAIL")
        p.update(3, 1, 1)  # ignored after finish
        lines = f.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertNotIn("\r", f.getvalue())
        self.assertNotIn("\x1b", f.getvalue())
        self.assertTrue(lines[-1].endswith("pair: #1 PASS vs #2 FAIL"))

    def test_tty_redraws_in_place(self):
        f = FakeTTY(tty=True)
        p = Progress(3, caps=CAPS, file=f)
        p.update(1, 1, 0, "a long note here")
        p.update(2, 2, 0)
        p.finish()
        out = f.getvalue()
        self.assertEqual(out.count("\r"), 3)
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.endswith("\n"))
        second = out.split("\r")[2]
        self.assertTrue(second.endswith(" "))  # padded over the longer previous line

    def test_tty_color_only_with_caps(self):
        f = FakeTTY(tty=True)
        Progress(2, caps=TermCaps(color=True, unicode=True, vt=True, width=80), file=f).update(1, 1, 0)
        self.assertIn("\x1b[", f.getvalue())
        g = FakeTTY(tty=False)
        Progress(2, caps=TermCaps(color=True, unicode=True, vt=True, width=80), file=g).update(1, 1, 0)
        self.assertNotIn("\x1b[", g.getvalue())

    def test_unencodable_stream_falls_back_to_ascii(self):
        f = FakeTTY(tty=False, encoding="cp1252")
        Progress(2, caps=CAPS, file=f).update(1, 0, 1, "x")
        self.assertIn(" runs  X.", f.getvalue())
        f2 = FakeTTY(tty=False)
        Progress(2, caps=TermCaps(color=False, unicode=False, vt=False, width=80), file=f2).update(1, 1, 0)
        self.assertIn(" runs  #.", f2.getvalue())


# ----------------------------------------------------------- end to end
class TestFlakyEndToEnd(TempDirMixin, unittest.TestCase):
    def flaky(self, *extra, n=5):
        return cli_run("flaky", "-n", str(n), "--no-open", "--width", "80", "--root", str(FIXTURES),
                       "--out", str(self.tmp / "out"), *extra, "--", sys.executable, str(FIXTURES / "fx_flaky.py"))

    def check_report(self, *, parallel=False):
        rep = json.loads((self.tmp / "out" / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["mode"], "flaky")
        a, b = rep["runs"]["A"], rep["runs"]["B"]
        self.assertEqual(b["label"], "#3 FAIL")
        self.assertIn(a["label"], ("#1 PASS", "#2 PASS"))
        self.assertEqual(a["label"], "#1 PASS")  # equal step counts: the earliest pass
        self.assertEqual((a["exit"], b["exit"]), (0, 1))
        self.assertEqual(b["env"].get("FORKPOINT_RUN_INDEX"), "3")
        self.assertEqual((a["seed"], b["seed"]), (seed_for(1), seed_for(3)))
        self.assertEqual(b["env"].get("PYTHONHASHSEED"), seed_for(3))
        fork = rep["summary"]["fork"]
        self.assertEqual(fork["kind"], "CONTROL")
        div = next(d for d in rep["divergences"] if d["id"] == fork["id"])
        self.assertEqual(div["detail"]["branch_line"], 17)  # if run == "3"
        self.assertEqual((fork["a"]["line"], fork["b"]["line"]), (20, 18))
        self.assertIn("EXIT", rep["summary"]["counts"])
        if rep["chains"]:  # causal chains (stage 5) landed
            self.assertEqual(rep["summary"]["root"]["origin"], "ENV")
            self.assertEqual(rep["summary"]["root"]["line"], 16)
        return rep

    def test_pair_found_within_five_runs(self):
        code, out, err = self.flaky()
        self.assertEqual(code, 1, err)
        self.check_report()
        self.assertIn("flaky hunt", err)
        self.assertIn("pair: #1 PASS vs #3 FAIL", err)
        self.assertIn("3/5", err)
        self.assertNotIn("4/5", err)  # stopped as soon as the pair was found
        self.assertIn("Reproduce fail:", out)
        self.assertIn(f"PYTHONHASHSEED={seed_for(3)}", out)
        self.assertIn("#3", out)
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir()),
                         ["report.fpdiff.json", "report.html"])

    def test_parallel_same_pair(self):
        code, out, err = self.flaky("--parallel", "3", "--keep-traces")
        self.assertEqual(code, 1, err)
        rep = self.check_report(parallel=True)
        self.assertEqual((rep["runs"]["A"]["trace"], rep["runs"]["B"]["trace"]), ("a.fptrace", "b.fptrace"))
        self.assertTrue((self.tmp / "out" / "b.fptrace").is_file())
        self.assertIn("3 at a time", err)

    def test_never_failed(self):
        code, out, err = self.flaky(n=2)
        self.assertEqual(code, 0, err)
        self.assertIn("never failed in 2 runs", err)
        self.assertFalse((self.tmp / "out" / "report.fpdiff.json").exists())

    def test_never_failed_json(self):
        code, out, err = self.flaky("--json", n=2)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["found"], data["runs"], data["passes"], data["fails"]), (False, 2, 2, 0))
        self.assertIn("never failed", data["message"])
        self.assertEqual(err, "")

    def test_never_passed_with_fail_regex(self):
        # every run prints 'ok' or 'FAIL on run 3' -> with this regex all fail
        code, out, err = self.flaky("--fail-if-output", r"^(ok|FAIL)", n=2)
        self.assertEqual(code, 3, err)  # every run failed: a broken command, not a flaky one
        self.assertIn("never passed in 2 runs", err)
        self.assertIn("first failing run:", err)

    def test_pass_regex_flips_outcome(self):
        # run 3 exits 1 but counts as a pass; runs 1/2 print 'ok' and are made to fail
        code, out, err = self.flaky("--pass-if-output", "FAIL on run", "--fail-if-output", "^ok$", "-q")
        self.assertEqual(code, 1, err)
        rep = json.loads((self.tmp / "out" / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertEqual((rep["runs"]["A"]["label"], rep["runs"]["B"]["label"]), ("#3 PASS", "#1 FAIL"))
        self.assertEqual(out, "")
        self.assertEqual(err, "")

    def test_usage_errors(self):
        code, _, err = self.flaky("--fail-if-output", "(", n=2)
        self.assertEqual(code, 2)
        self.assertIn("invalid --fail-if-output regex", err)
        code, _, err = self.flaky(n=0)
        self.assertEqual(code, 2)
        code, _, err = self.flaky("--parallel", "0")
        self.assertEqual(code, 2)

    def test_unrecordable_command(self):
        code, out, err = cli_run("flaky", "-n", "5", "--no-open", "--out", str(self.tmp / "out"), "--",
                                 str(self.tmp / "no-such-program.exe"))
        self.assertEqual(code, 3)
        self.assertIn("no run could be recorded (1 run)", err)
        self.assertIn("cannot start", err)


if __name__ == "__main__":
    unittest.main()
