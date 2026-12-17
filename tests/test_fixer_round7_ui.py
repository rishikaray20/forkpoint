"""Regressions of the seventh fixer round: runs, terminal and viewer findings.

* 2  a file written by run A (flaky: run #1) and read by run B: the report
     warns that the runs did not start from the same file-system state,
     the origin is the file-system state (``os.path.exists``), and flaky's
     reproduce line says it needs the same files;
* 4  the source pane shows the cursor line of a run when A's and B's lines
     do not fit in the pane together (not the empty midpoint between them);
* 6  the Also row of an exception raised in B only shows B's line;
* 7  flaky's "never passed" message shows the failure lines a program
     printed on stdout when stderr names none;
* 8  a single space between two words of a differing output segment is not
     marked ``␠``;
* 11 a run that starts no Python process is compared against an empty run
     (exit 1, first warning names it) instead of aborting with exit 3;
* 12 ``NAME=value cmd`` sets environment variables for that run;
* 14 no ligatures in the viewer (``>=`` stays two characters), also in
     elements whose ``font:`` shorthand resets font-variant-ligatures;
* 15 the reproduce line's shell is the nearest shell among the ancestor
     processes (PowerShell started from cmd.exe inherits PROMPT);
* 16 Also rows that repeat the fork's own branch say "(same origin)" and the
     header drops "independent"; a value whose own statement's call contains
     the fork (``w = wait_for(...)`` cut short) is not an Also row;
* 18 the timeline draws one FORK badge, and an exception surfacing in a
     statement that started before the fork is drawn where it was raised.
"""

from __future__ import annotations

import html as html_mod
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from forkpoint.datatypes import Divergence, DivergenceKind, Loc, VarDiff
from forkpoint.modes import flaky
from forkpoint.modes.runner import split_env_prefix
from forkpoint import pipeline
from forkpoint.report import termbox
from forkpoint.report.phrases import fork_line
from tests.support import TempDirMixin
from tests.test_analysis_fixes import write
from tests.test_gitmode import cli_run
from tests.test_html import find_chrome

VIEWER = Path(__file__).resolve().parents[1] / "forkpoint" / "report" / "viewer"

CACHE = '''
import json
import os

CACHE = "quote_cache.json"


def quote():
    if os.path.exists(CACHE):
        with open(CACHE) as f:
            return json.load(f)["price"], "cache"
    price = 100
    with open(CACHE, "w") as f:
        json.dump({"price": price - 1}, f)
    return price, "fresh"


p, src = quote()
print(f"price {p} from {src}")
raise SystemExit(0 if p == 100 else 1)
'''

EXC = '''
import sys


def total(x):
    if x > 5:
        return x
    return x * 2


def check(v):
    assert total(v) == 6, f"total({v}) is not 6"
    return "ok"


print(check(int(sys.argv[1])))
'''

SLOW = '''
import os

SLOW = int(os.environ.get("SLOW_MS", "500"))


def main():
    rows = [120, 600, 250, 700, 900, 300, 800, 50]
    slow = []
    for i, ms in enumerate(rows):
        if ms > SLOW:
            slow.append(i)
        print(i, ms)
    print("slow:", len(slow))


main()
'''

FAR = "import sys\n\nif sys.argv[1] == 'a':\n    x = 1\n" + "".join(f"    # filler {i}\n" for i in range(150)) + \
      "else:\n    x = 2\nprint(x)\n"


def report_json(out: Path) -> dict:
    return json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))


class FileSystemState(TempDirMixin, unittest.TestCase):
    """2: a cache file left by the first run."""

    def test_run_mode_warns_and_names_the_state(self):
        write(self.tmp, {"cache.py": CACHE})
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", "--no-open", "--width", "120", "--out", str(out),
                                    "python cache.py", "python cache.py", cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        rep = report_json(out)
        warns = rep["summary"]["warnings"]
        self.assertTrue(warns and "run A created quote_cache.json" in warns[0], warns)
        self.assertIn(termbox.STATE_WARNING_MARK, warns[0])
        root = rep["summary"]["root"]
        self.assertEqual(root["origin"], "INPUT", root)
        self.assertTrue(root["detail"].get("fs_state"), root)
        self.assertIn("quote_cache.json", root["label"])
        self.assertIn("file-system state", root["label"])

    def test_flaky_warns_and_reproduce_line_says_so(self):
        write(self.tmp, {"cache.py": CACHE})
        out = self.tmp / "out"
        code, stdout, err = cli_run("flaky", "-n", "3", "--no-open", "--width", "120", "--out", str(out),
                                    "--", "python", "cache.py", cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        text = " ".join((stdout + err).split())
        self.assertIn("run #1 created quote_cache.json", text)
        self.assertIn("reproduces only with the same files in the working directory", text)

    def test_state_warning_helper(self):
        a = flaky.FlakyRun(1, SimpleNamespace(), "pass")
        b = flaky.FlakyRun(2, SimpleNamespace(), "fail")
        snaps = {0: {}, 1: {"c.json": (1, 2)}}
        w = flaky._state_warning(snaps, a, b)
        self.assertIn("run #1 created c.json", w)
        self.assertIsNone(flaky._state_warning({0: {}, 1: {}}, a, b))
        self.assertIsNone(pipeline.state_write_warning("A", {"x": (1, 1)}, {"x": (1, 1)}, "run B"))
        self.assertIn("changed x", pipeline.state_write_warning("A", {"x": (1, 1)}, {"x": (2, 1)}, "run B"))


class OneSidedStart(TempDirMixin, unittest.TestCase):
    """11: one command is not Python."""

    def test_report_compares_against_an_empty_run(self):
        write(self.tmp, {"ok.py": "print('hello')\n"})
        other = "cmd /c exit 4" if os.name == "nt" else "sh -c 'exit 4'"
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", "--no-open", "--out", str(out), "python ok.py", other, cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        warns = report_json(out)["summary"]["warnings"]
        self.assertTrue(warns[0].startswith("run B recorded no Python process"), warns)
        self.assertIn("exit 4", warns[0])


class EnvPrefix(TempDirMixin, unittest.TestCase):
    """12: ``NAME=value`` words before the command."""

    def test_split(self):
        self.assertEqual(split_env_prefix(["A=1", "B=x y", "python", "p.py", "C=3"]),
                         ({"A": "1", "B": "x y"}, ["python", "p.py", "C=3"]))
        self.assertEqual(split_env_prefix(["python", "A=1"]), ({}, ["python", "A=1"]))
        self.assertEqual(split_env_prefix(["A=1"]), ({}, ["A=1"]))
        self.assertEqual(split_env_prefix(["1A=1", "python"]), ({}, ["1A=1", "python"]))

    def test_prefix_reaches_the_program(self):
        write(self.tmp, {"slow.py": SLOW})
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", "--no-open", "--width", "120", "--out", str(out),
                                    "python slow.py", "SLOW_MS=200 python slow.py", cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        rep = report_json(out)
        root = rep["summary"]["root"]
        self.assertEqual((root["origin"], root["detail"].get("name")), ("ENV", "SLOW_MS"), root)
        self.assertEqual(rep["runs"]["B"]["original_cmd"][0], "SLOW_MS=200")
        # 16: the same branch in a later iteration shares the fork's origin
        self.assertIn("Also  1 more difference", stdout)
        self.assertNotIn("independent", stdout)
        self.assertRegex(stdout, r"CONTROL\s+slow\.py:10 .*\(same origin\)")


class AlsoRows(unittest.TestCase):
    """16: a value written by the statement whose call contains the fork."""

    def test_enclosing_statement_value_is_the_forks_consequence(self):
        def loc(seq, line, ei):
            return Loc(seq, 1 if ei == "main" else 2, "poller.py", line, ei)

        fork = Divergence(6, DivergenceKind.CONTROL, loc(19, 17, "main>wait_for@26#1[14:1]"),
                          loc(19, 18, "main>wait_for@26#1[14:1]"))
        w = Divergence(0, DivergenceKind.VALUE, loc(7, 26, "main"), loc(7, 26, "main"),
                       vars=[VarDiff("w", "0.0", None)], detail={"where": "delta"})
        path = Divergence(1, DivergenceKind.VALUE, loc(8, 26, "main"), loc(8, 26, "main"),
                          vars=[VarDiff("path", "'ok.txt'", "'stuck.txt'")], detail={"where": "args"})
        other = Divergence(2, DivergenceKind.VALUE, loc(30, 28, "main"), loc(30, 28, "main"),
                           vars=[VarDiff("z", "1", "2")], detail={"where": "delta"})
        self.assertTrue(termbox._encloses_fork(w, fork))
        self.assertFalse(termbox._encloses_fork(path, fork))
        self.assertFalse(termbox._encloses_fork(other, fork))
        # a call on another line of the same frame does not contain the fork
        w2 = Divergence(3, DivergenceKind.VALUE, loc(7, 25, "main"), loc(7, 25, "main"),
                        vars=[VarDiff("w", "0.0", None)], detail={"where": "delta"})
        self.assertFalse(termbox._encloses_fork(w2, fork))

    def test_b_only_exception_shows_b_line(self):
        # 6: the Also row / headline location of an exception raised in B only
        d = Divergence(4, DivergenceKind.EXCEPTION, Loc(10, 1, "sheet.py", 25), Loc(12, 3, "lang.py", 85),
                       detail={"a": None, "b": {"type": "SyntaxError", "msg": "bad"}})
        self.assertEqual(fork_line(d)[:2], ("lang.py", 85))
        self.assertIn("lang.py:85", termbox.brief(d))


class Terminal(unittest.TestCase):
    def test_mid_sentence_space_is_not_marked(self):
        # 8
        mark = termbox._mark_ws
        self.assertEqual(mark("in ", at_start=False, at_end=False), "in ")
        self.assertEqual(mark(" 3", at_start=False, at_end=False), " 3")
        self.assertEqual(mark("EU ", at_start=False, at_end=True), "EU␠")
        self.assertEqual(mark(" x", at_start=True, at_end=False), "␠x")
        self.assertEqual(mark("a  ", at_start=False, at_end=False), "a␠␠")
        self.assertEqual(mark(" "), "␠")

    def test_child_error_shows_stdout_failure_lines(self):
        # 7
        res = SimpleNamespace(exit_code=1, stderr="", stdout="loading rates\nrate 0.012\nAUDIT FAIL: total 3 != 4\n"
                                                                 "done\n")
        text = flaky._child_error(flaky.FlakyRun(1, res, "fail"))
        self.assertIn("stdout:", text)
        self.assertIn("AUDIT FAIL: total 3 != 4", text)
        # stderr that names a failure keeps the old form
        res2 = SimpleNamespace(exit_code=1, stderr="Traceback (most recent call last):\nValueError: x\n",
                               stdout="AUDIT FAIL\n")
        self.assertNotIn("stdout:", flaky._child_error(flaky.FlakyRun(2, res2, "fail")))

    def test_shell_from_ancestor_processes(self):
        # 15: PowerShell started from cmd.exe inherits PROMPT
        f = termbox.shell_flavor
        tree = {10: (11, "python.exe"), 11: (12, "py.exe"), 12: (13, "powershell.exe"), 13: (14, "cmd.exe"),
                14: (1, "explorer.exe")}
        self.assertEqual(f({"PROMPT": "$P$G"}, "nt", tree, 10), "powershell")
        tree2 = {10: (11, "python.exe"), 11: (13, "forkpoint.exe"), 13: (14, "cmd.exe"), 14: (1, "explorer.exe")}
        self.assertEqual(f({}, "nt", tree2, 10), "cmd")
        tree3 = {10: (11, "python.exe"), 11: (12, "pwsh.exe"), 12: (1, "bash.exe")}
        self.assertEqual(f({"MSYSTEM": "MINGW64"}, "nt", tree3, 10), "powershell")
        # no shell found: the variables decide; FORKPOINT_SHELL still wins
        self.assertEqual(f({"PROMPT": "$P$G"}, "nt", {10: (11, "python.exe")}, 10), "cmd")
        self.assertEqual(f({"FORKPOINT_SHELL": "posix"}, "nt", tree, 10), "posix")
        self.assertEqual(f({}, "posix", tree, 10), "posix")
        # a parent loop or a missing process ends the walk
        self.assertIsNone(termbox.ancestor_shell({10: (11, "a.exe"), 11: (10, "b.exe")}, 10))
        self.assertIsNone(termbox.ancestor_shell({}, 10))


class Stations(TempDirMixin, unittest.TestCase):
    """18: the exception marker is anchored where B raised."""

    def test_exception_station_after_the_fork(self):
        write(self.tmp, {"exc.py": EXC})
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", "--no-open", "--out", str(out), "python exc.py 3", "python exc.py 7",
                                    cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        sts = report_json(out)["timeline"]["stations"]
        fk = [s for s in sts if s["t"] == "fork"]
        ex = [s for s in sts if s["t"] == "exc"]
        self.assertEqual(len(fk), 1, sts)
        self.assertEqual(len(ex), 1, sts)
        self.assertGreater(ex[0]["b"], fk[0]["b"], sts)


class Css(unittest.TestCase):
    def test_ligatures_off_on_every_element(self):
        # 14: a later ``font:`` shorthand (.code, .inl, .val ...) resets the property on its element
        css = (VIEWER / "viewer.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\*, \*::before, \*::after \{ font-variant-ligatures: none !important; \}")


PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
(function wait(n) {
  if (document.documentElement.getAttribute('data-ready') === '1' || n > 200) {
    setTimeout(function () {
      var res = {};
      try { %SCENARIO% } catch (e) { res.exception = String(e && e.stack || e); }
      var p = document.createElement('pre'); p.id = 'fp-probe';
      p.textContent = JSON.stringify({errs: window.__fpErrs, res: res});
      document.body.appendChild(p);
    }, 50);
    return;
  }
  setTimeout(function () { wait(n + 1); }, 20);
})(0);
</script>"""

SCROLL = r"""
forkpoint.fork(); forkpoint.flush();
var $$ = function (s, r) { return [].slice.call((r || document).querySelectorAll(s)); };
res.panes = $$('.src-pane > .card-b').map(function (b) {
  var vis = function (sel) {
    return $$(sel, b).map(function (r) {
      return r.offsetTop >= b.scrollTop - 1 && r.offsetTop + r.offsetHeight <= b.scrollTop + b.clientHeight + 1; });
  };
  return {a: vis('.ln.cur-a'), b: vis('.ln.cur-b'), h: b.clientHeight};
});
var code = document.querySelector('.code');
res.lig = code ? getComputedStyle(code).fontVariantLigatures : null;
var inl = document.querySelector('.inl');
res.ligInl = inl ? getComputedStyle(inl).fontVariantLigatures : null;
res.forks = $$('.station[data-t="fork"]').length;
"""


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class Viewer(TempDirMixin, unittest.TestCase):
    def probe(self, out: Path, scenario: str) -> dict:
        doc = (out / "report.html").read_text(encoding="utf-8")
        doc = doc.replace("<body>", "<body>" + PROBE.replace("%SCENARIO%", scenario), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.html"
            path.write_text(doc, encoding="utf-8", newline="\n")
            r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars",
                                "--window-size=1600,1000", "--virtual-time-budget=8000",
                                "--user-data-dir=" + str(Path(tmp) / "prof"), "--dump-dom", path.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        got = json.loads(html_mod.unescape(m.group(1)))
        self.assertEqual(got["errs"], [], got)
        self.assertNotIn("exception", got["res"], got["res"])
        return got["res"]

    def test_far_apart_lines_show_a_cursor_line(self):
        # 4 (and 14: computed ligatures)
        write(self.tmp, {"far.py": FAR})
        out = self.tmp / "out"
        code, stdout, err = cli_run("run", "--no-open", "--out", str(out), "python far.py a", "python far.py b",
                                    cwd=self.tmp)
        self.assertEqual(code, 1, stdout + err)
        res = self.probe(out, SCROLL)
        panes = [p for p in res["panes"] if p["a"] and p["b"]]
        self.assertTrue(panes, res)
        for p in panes:
            self.assertTrue(all(p["a"]), p)  # A's line (the run with a step there) is in view
        self.assertEqual(res["lig"], "none", res)
        if res["ligInl"] is not None:
            self.assertEqual(res["ligInl"], "none", res)

    def test_one_fork_badge(self):
        # 18
        write(self.tmp, {"exc.py": EXC})
        out = self.tmp / "out"
        cli_run("run", "--no-open", "--out", str(out), "python exc.py 3", "python exc.py 7", cwd=self.tmp)
        res = self.probe(out, SCROLL)
        self.assertEqual(res["forks"], 1, res)


if __name__ == "__main__":
    unittest.main()
