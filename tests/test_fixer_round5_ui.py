"""Regression tests for fixer round 5, user-interface findings (viewer,
terminal box, CLI messages, process selection). The analysis findings of the
same round are in tests/test_fixer_round5.py.

* ViewerForkPosition: at a CONTROL fork the viewer shows each run at the
  divergence's own step (B on its first branch step, not on the step aligned
  with A after B's extra branch steps), so the header seqs and the loop pills
  of both call stacks match the fork the report names.
* AlsoSameOrigin: "(same origin)" in the terminal "Also" list comes from the
  chain of one of the row's own divergences, not from another variable that
  differs at the same file:line.
* RunIndexWarning: a program that copies the whole environment differs by
  FORKPOINT_RUN_INDEX (A=1, B=2); the report warns and names the mask.
* RunArguments: ``run -- "A" "B"`` works; unquoted commands are a usage
  error that shows the quoted form.
* EarlyDifference: when a value differs before the fork, the verdict and the
  box say "then `limit` differs; later ..." (named since D51; was "values
  differ") instead of placing the fork at step N+1.
* ArgparseExit: an argparse usage error: B's EXIT is at the ``parse_args``
  line in main (not in build_parser), the box shows stderr's error line,
  and there is no "structurally very different" warning; the viewer's
  command pills mark the differing characters.
* OutputGutterAndRtl: the viewer's output line numbers fit 5+ digits, and
  right-to-left words are isolated (<bdi>) so table columns keep their order.
* ProcessSelection: ``--process jobs.worker`` matches ``python -m
  jobs.worker`` (sys.orig_argv).
* InvisibleDifferences: NFC vs NFD strings are spelled out (``\\u0301``) in
  the terminal.
* ChainLocations: a long path in the 80-column chain keeps its line number
  (``…/access.py:21``).
"""

from __future__ import annotations

import contextlib
import html as html_mod
import io
import json
import re
import subprocess
import unittest
from pathlib import Path

from tests.support import TempDirMixin
from tests.test_analysis_fixes import pair, render, write
from tests.test_html import find_chrome

PROBE_STACKS = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
setTimeout(function () {
  var notes = Array.prototype.map.call(document.querySelectorAll('.note'), function (n) { return n.textContent; });
  var crumbs = Array.prototype.map.call(document.querySelectorAll('.stk .crumbs'), function (c) { return c.textContent; });
  var p = document.createElement('pre'); p.id = 'fp-probe';
  p.textContent = JSON.stringify({errs: window.__fpErrs, notes: notes, crumbs: crumbs});
  document.body.appendChild(p);
}, 1500);
</script>"""


def boot_probe(tmp: Path, report, probe: str, name: str = "v") -> dict:
    from forkpoint.report import html as fphtml

    doc = fphtml.render_html(report).replace("<body>", "<body>" + probe, 1)
    path = tmp / f"{name}.html"
    path.write_text(doc, encoding="utf-8", newline="\n")
    r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run",
                        "--window-size=1600,1000", "--virtual-time-budget=4000",
                        "--user-data-dir=" + str(tmp / "prof"), "--dump-dom", path.as_uri()],
                       capture_output=True, text=True, encoding="utf-8", timeout=120)
    m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
    assert m is not None, r.stderr[-1500:]
    return json.loads(html_mod.unescape(m.group(1)))


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class ViewerForkPosition(TempDirMixin, unittest.TestCase):
    SRC = {
        "w.py": """
            import sys
            def worst(rows, t):
                w = 0
                for row in rows:
                    for x in row:
                        if x > t:
                            w = x
                return w
            print(worst([[1, 2, 3], [4, 5]], float(sys.argv[1])))
        """,
    }

    def test_both_runs_shown_at_the_fork_step(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["w.py", "4.5"], ["w.py", "2.5"])
        fk = rep.summary.fork
        self.assertEqual(fk["kind"], "CONTROL")
        res = boot_probe(self.tmp, rep, PROBE_STACKS)
        self.assertEqual(res["errs"], [])
        header = next(n for n in res["notes"] if n.startswith("After "))
        self.assertIn("A #%d" % fk["a"]["seq"], header)
        self.assertIn("B #%d" % fk["b"]["seq"], header)
        # both call-stack pills carry the fork's loop position
        self.assertEqual(len(res["crumbs"]), 2)
        loops = re.findall(r"\[(\d+):(\d+)\]", fk["b"]["ei"])
        self.assertTrue(loops)
        for crumb in res["crumbs"]:
            for line, it in loops:
                self.assertIn("↻%s:%s" % (line, it), crumb)


class AlsoSameOrigin(TempDirMixin, unittest.TestCase):
    SRC = {
        "med.py": """
            import csv
            import math
            import statistics
            import sys
            def load(path):
                vals = []
                with open(path, newline="") as fh:
                    for rec in csv.DictReader(fh):
                        vals.append(float(rec["value"]))
                return vals
            def main():
                vals = load(sys.argv[1])
                med = statistics.median(vals)
                if math.isnan(med):
                    print("median undefined")
                    return 1
                return 0
            sys.exit(main())
        """,
        "m1.csv": "id,value\n1,4.2\n2,nan\n3,3.9\n4,5.1\n5,4.4\n6,4.0\n",
        "m2.csv": "id,value\n1,4.2\n2,3.9\n3,nan\n4,5.1\n5,4.4\n6,4.0\n",
    }

    def test_neighbour_variable_not_same_origin(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["med.py", "m1.csv"], ["med.py", "m2.csv"])
        out = render(rep, width=110)
        row = next((ln for ln in out.splitlines() if "`path`" in ln), None)
        self.assertIsNotNone(row, out)
        self.assertNotIn("same origin", row)
        self.assertIn("more independent difference", out)


class RunIndexWarning(TempDirMixin, unittest.TestCase):
    def test_environment_copy_warns(self):
        write(self.tmp, {"env.py": """
            import os
            def child_env(extra):
                env = dict(os.environ)
                env.update(extra)
                return env
            env = child_env({"STAGE": "prod"})
            print("stage", env["STAGE"])
        """, "plain.py": """
            import os
            stage = os.environ.get("STAGE", "dev")
            print("stage", stage)
        """})
        rep = pair(self.tmp, ["env.py"], ["env.py"])
        self.assertTrue(any("FORKPOINT_RUN_INDEX=1 (A) and 2 (B)" in w for w in rep.summary.warnings),
                        rep.summary.warnings)
        rep = pair(self.tmp, ["plain.py"], ["plain.py"], tag="p")
        self.assertFalse(any("FORKPOINT_RUN_INDEX" in w for w in rep.summary.warnings))


class RunArguments(unittest.TestCase):
    def parse_error(self, *argv) -> str:
        from forkpoint import cli

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                cli.parse_args(list(argv))
        self.assertEqual(cm.exception.code, 2)
        return err.getvalue()

    def test_dashdash_form(self):
        from forkpoint import cli

        ns = cli.parse_args(["run", "--no-open", "--", "python a.py 1", "python a.py 2"])
        self.assertEqual((ns.cmd_a, ns.cmd_b, ns.no_open), ("python a.py 1", "python a.py 2", True))
        ns = cli.parse_args(["run", "x", "y"])
        self.assertEqual((ns.cmd_a, ns.cmd_b), ("x", "y"))

    def test_unquoted_commands_get_a_hint(self):
        msg = self.parse_error("run", "python", "a.py", "python", "b.py")
        self.assertIn("expected two commands, got 4 words", msg)
        self.assertIn('forkpoint run "python app.py a.csv"', msg)
        self.assertIn("only an interpreter", self.parse_error("run", "--", "python", "a.py"))
        self.assertIn("got 3 word(s)", self.parse_error("run", "--", "python", "a.py", "x"))
        self.assertIn("expected two commands after '--'", self.parse_error("run", "--", "python a.py"))
        self.assertIn("only an interpreter", self.parse_error("run", "python", "a.py"))
        self.assertIn("unrecognized arguments", self.parse_error("run", "--bogus", "a", "b"))


class EarlyDifference(TempDirMixin, unittest.TestCase):
    def test_value_before_fork(self):
        write(self.tmp, {"p.py": """
            import sys
            limit = int(sys.argv[1])
            total = 0
            for i in range(5):
                total += i
            if total > limit:
                print("big")
            else:
                print("small")
        """})
        rep = pair(self.tmp, ["p.py", "3"], ["p.py", "30"])
        # D51: the first difference is named ("`limit` differs", not "values differ")
        self.assertIn("then `limit` differs; later they branch differently at p.py:6", rep.summary.verdict)
        self.assertIn("then `limit` differs; later FORK", render(rep))

    def test_fork_first(self):
        write(self.tmp, {"q.py": """
            import os
            if os.environ.get("MODE") == "x":
                print("x")
            else:
                print("y")
        """})
        rep = pair(self.tmp, ["q.py"], ["q.py"], env_b={"MODE": "x"})
        self.assertNotIn("later", rep.summary.verdict)


class ArgparseExit(TempDirMixin, unittest.TestCase):
    SRC = {
        "tool.py": """
            import argparse
            import sys
            def build_parser():
                p = argparse.ArgumentParser(prog="tool")
                p.add_argument("--slow", type=float, default=200.0)
                return p
            def main(argv=None):
                args = build_parser().parse_args(argv)
                for i in range(40):
                    print(i, i > args.slow)
                return 0
            sys.exit(main())
        """,
        "ret.py": """
            import sys
            def main():
                n = int(sys.argv[1])
                if n > 3:
                    return 1
                return 0
            sys.exit(main())
        """,
    }

    def test_usage_error(self):
        from forkpoint.align.classify import LOW_MATCH_WARNING

        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["tool.py", "--slow", "100"], ["tool.py", "--slow", "1OO"])
        ex = next(d for d in rep.divergences if d.kind.value == "EXIT")
        self.assertEqual((ex.b.qual, ex.b.line), ("main", 8))
        self.assertEqual((ex.a.qual, ex.a.line), ("main", 11))
        self.assertNotIn(LOW_MATCH_WARNING, rep.summary.warnings)
        out = render(rep, width=110)
        self.assertIn("stderr differs too", out)
        self.assertIn("invalid float value: '1OO'", out)

    def test_exit_status_from_return_keeps_return_line(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["ret.py", "1"], ["ret.py", "9"])
        ex = next(d for d in rep.divergences if d.kind.value == "EXIT")
        self.assertEqual((ex.a.line, ex.b.line), (6, 5))

    @unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
    def test_command_pills_mark_characters(self):
        write(self.tmp, self.SRC)
        rep = pair(self.tmp, ["tool.py", "--slow", "100"], ["tool.py", "--slow", "1OO"])
        probe = PROBE_STACKS.replace(
            "var crumbs =", "var marks = Array.prototype.map.call(document.querySelectorAll('.run .cmd-arg .d-del, "
            ".run .cmd-arg .d-ins'), function (c) { return c.textContent; }); var crumbs =").replace(
            "notes: notes,", "notes: notes, marks: marks,")
        res = boot_probe(self.tmp, rep, probe)
        self.assertEqual(res["errs"], [])
        self.assertEqual(sorted(res["marks"]), ["00", "OO"])


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class OutputGutterAndRtl(TempDirMixin, unittest.TestCase):
    PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
setTimeout(function () {
  var box = document.querySelector('.out-body');
  var bdis = Array.prototype.map.call(document.querySelectorAll('.out-body bdi'), function (b) { return b.textContent; });
  var p = document.createElement('pre'); p.id = 'fp-probe';
  p.textContent = JSON.stringify({errs: window.__fpErrs, onw: box ? box.style.getPropertyValue('--fp-onw') : null,
    bdis: bdis});
  document.body.appendChild(p);
}, 1500);
</script>"""

    def test_wide_line_numbers_and_isolated_rtl(self):
        write(self.tmp, {"o.py": """
            import sys
            sys.stdout.write("".join("row %d\\n" % i for i in range(10050)))
            print("\u0645\u062d\u0645\u062f  1  80.0  " + sys.argv[1])
        """})
        utf8 = {"PYTHONIOENCODING": "utf-8"}
        rep = pair(self.tmp, ["o.py", "0"], ["o.py", "1"], env_a=utf8, env_b=utf8)
        res = boot_probe(self.tmp, rep, self.PROBE)
        self.assertEqual(res["errs"], [])
        self.assertIn("5ch", res["onw"])
        self.assertIn("\u0645\u062d\u0645\u062f", res["bdis"])


class ProcessSelection(unittest.TestCase):
    def test_module_name_matches_orig_argv(self):
        from forkpoint.modes.runner import ProcessTrace, RunResult, select_process

        procs = [ProcessTrace(0, 10, "p0", argv=["C:/x/jobs/run.py", "small.txt"],
                              header={"orig_argv": ["python", "-m", "jobs.run", "small.txt"]}),
                 ProcessTrace(1, 11, "p1", argv=["C:/x/jobs/worker.py", "0", "lower"],
                              header={"orig_argv": ["python", "-m", "jobs.worker", "0", "lower"]})]
        res = RunResult(cmd=[], original_cmd=[], cwd=".", root=".", run_dir=".", processes=procs)
        self.assertEqual(select_process(res, "jobs.worker").ordinal, 1)
        self.assertEqual(select_process(res, "worker.py").ordinal, 1)
        self.assertIn("-m jobs.worker", procs[1].label)


class InvisibleDifferences(unittest.TestCase):
    def test_nfc_nfd_spelled_out(self):
        from forkpoint.report.termbox import Pen, _vals, looks_alike, spell_invisible

        a, b = "'jos\u00e9'", "'jose\u0301'"
        self.assertTrue(looks_alike(a, b))
        self.assertFalse(looks_alike("'abc'", "'abd'"))
        self.assertEqual(spell_invisible("a\u200bb"), "a\\u200bb")
        va, vb = _vals(a, b, Pen(100, False, False), 40)
        self.assertEqual(va, "'jos\u00e9'")
        self.assertEqual(vb, "'jose\\u0301'")


class ChainLocations(unittest.TestCase):
    def test_line_number_kept(self):
        from forkpoint.report.termbox import Pen, _fit_loc

        pen = Pen(80, False, False)
        self.assertEqual(_fit_loc(pen, "logtool/parsers/access.py:21", 16).rstrip(), "\u2026/access.py:21")
        self.assertEqual(_fit_loc(pen, "a.py:3", 8), "a.py:3  ")
        self.assertTrue(_fit_loc(pen, "logtool/parsers/access.py:21", 9).endswith(".py:21"))


if __name__ == "__main__":
    unittest.main()
