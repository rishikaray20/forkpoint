"""report/termbox.py and term.Progress: review findings 12, 14, 23, 28, 59, 66, 77
and the progress bar width.

* Text from the program (output, exception messages, file names, argv)
  never reaches the terminal with control characters: ESC/BEL/CR/LF and
  C1 controls become control pictures (``␛``) or ``<U+XXXX>``, bidi
  overrides ``<U+202E>``; the box keeps its exact width (findings 59, 28).
* A flaky run's PASS/FAIL comes from its verdict (``#5 FAIL`` label, e.g.
  --fail-if-output), not from the exit code (finding 12).
* "Reproduce fail": the shell syntax of the user's shell, whitespace inside
  arguments kept, FORKPOINT_RUN_INDEX when the program reads it, and no
  pinned command when the origin is RANDOM / TIME / IDENTITY (23, 66, 77).
* EXTRA_ITERATION header values show displays, not content hashes (14).
* The progress bar has the same width on every line of a hunt.
"""

from __future__ import annotations

import os
import re
import unittest
from unittest import mock

from forkpoint.align.classify import header_display
from forkpoint.datatypes import Divergence, DivergenceKind as K, Loc
from forkpoint.report import term, termbox
from forkpoint.report.model import RunInfo
from forkpoint.report.term import Progress
from tests.test_term import exception_report, flaky_report, plain

WIDTHS = (40, 80, 120)


def box_lines(text: str) -> list:
    return plain(text)[:-1].split("\n")


class TestPrintable(unittest.TestCase):
    EVIL = "\x1b[2J\x1b]0;PWNTITLE\x07\x1b[31mRED\u202eevil\x9b1m\r"

    def hostile_report(self):
        rep = flaky_report()
        of = rep.summary.output_fork
        of["a_text"] = self.EVIL + "a"
        of["b_text"] = self.EVIL + "b"
        of["col"] = len(self.EVIL) + 1
        rep.divergences[3].detail.update(a_text=of["a_text"], b_text=of["b_text"], col=of["col"])
        for d in rep.divergences:
            for loc in (d.a, d.b):
                if loc is not None:
                    loc.file = "ev\u202eyp.lmth&x'y.py"
        rep.runs["B"].cmd = ["python", "ev\u202eyp.py", "\x1b]8;;http://x\x07link"]
        rep.explain["summary"] = "fine\x1b[2Jline"
        return rep

    def test_no_control_characters_reach_the_terminal(self):
        rep = self.hostile_report()
        for width in WIDTHS:
            for ascii_ in (False, True):
                text = term.render(rep, width=width, ascii=ascii_, color=False, report_path="r.html")
                self.assertNotIn("\x1b", text)
                self.assertNotIn("\x07", text)
                self.assertNotIn("\x9b", text)
                self.assertNotIn("\u202e", text)
                self.assertNotIn("\r", text)
                lines = box_lines(text)
                self.assertEqual([ln for ln in lines if len(ln) != width], [], (width, ascii_))
                if ascii_:
                    self.assertTrue(text.isascii())
        text = term.render(rep, width=120)
        self.assertIn("␛[2J␛]0;PWNTITLE␇␛[31mRED<U+202E>evil<U+009B>1m␍a", text)
        self.assertIn("ev<U+202E>yp.lmth&x'y.py", text)
        self.assertIn("^[[2J^[]0;PWNTITLE^G", term.render(rep, width=120, ascii=True))

    def test_color_escapes_are_only_ours(self):
        text = term.render(self.hostile_report(), width=100, color=True)
        for esc in re.findall(r"\x1b[^m]*m?", text):
            self.assertRegex(esc, r"^\x1b\[[0-9;]*m$")

    def test_caret_points_at_the_difference(self):
        text = plain(term.render(self.hostile_report(), width=120))
        lines = text.split("\n")
        i = next(k for k, ln in enumerate(lines) if "␛[2J" in ln and "A │" in ln)
        caret = lines[i + 2].index("^")
        self.assertEqual(lines[i][caret], "a")
        self.assertEqual(lines[i + 1][caret], "b")

    def test_multiline_exception_message_stays_in_the_box(self):
        rep = exception_report()
        rep.divergences[0].detail["b"] = {"type": "AssertionError",
                                          "msg": "'replica' != 'primary'\n- replica\n+ primary\n"}
        for width in WIDTHS:
            lines = box_lines(term.render(rep, width=width))
            self.assertEqual([ln for ln in lines if len(ln) != width], [], width)
            self.assertTrue(all(ln[0] in "│╭╰" for ln in lines))
        self.assertIn("AssertionError: 'replica' != 'primary'␤- replica␤+ primary", term.render(rep, width=120))

    def test_printable_is_idempotent_and_keeps_text(self):
        s = "plain ünïcode 中文 'x'"
        self.assertEqual(termbox.printable(s), s)
        once = termbox.printable(self.EVIL)
        self.assertEqual(termbox.printable(once), once)


class TestRunStatus(unittest.TestCase):
    def test_flaky_label_verdict_wins_over_exit_code(self):
        rep = flaky_report()
        rep.runs["B"] = RunInfo(cmd=["python", "sampler.py"], exit=0, steps=47, seed="2374", label="#5 FAIL")
        rep.runs["A"] = RunInfo(cmd=["python", "sampler.py"], exit=3, steps=46, seed="1187", label="#1 PASS")
        text = plain(term.render(rep, width=100))
        self.assertRegex(text, r"Run A  #1  PASS  exit 3")
        self.assertRegex(text, r"Run B  #5  FAIL  exit 0")

    def test_other_modes_use_the_exit_code(self):
        text = plain(term.render(exception_report(), width=100))
        self.assertIn("Run A  PASS  exit 0", text)
        self.assertIn("Run B  FAIL  exit 1", text)


def repro(rep, width: int = 200, flavor: str = "posix") -> str:
    with mock.patch.dict(os.environ, {"FORKPOINT_SHELL": flavor}):
        text = plain(term.render(rep, width=width))
    lines = [ln.strip("│ ").rstrip() for ln in text.split("\n")]
    i = next(k for k, ln in enumerate(lines) if ln.startswith("Reproduce fail:"))
    out = [lines[i]]
    for ln in lines[i + 1:]:
        if not ln or ln.startswith(("Report:", "╰")):
            break
        out.append(ln)
    return "\n".join(out)


class TestReproduce(unittest.TestCase):
    def report(self, origin="SET_ORDER", label="set iteration order (string hash randomization)", detail=None,
               cmd=("python", "run_report.py")):
        rep = flaky_report()
        rep.runs["B"].cmd = list(cmd)
        rep.runs["B"].env = {"PYTHONHASHSEED": "3117", "FORKPOINT_RUN_INDEX": "13"}
        rep.summary.root = {"origin": origin, "label": label, "file": "x.py", "line": 3, "side": "both",
                            "seq": {"a": 1, "b": 1}, "detail": detail or {}}
        return rep

    def test_seed_origin_posix(self):
        self.assertEqual(repro(self.report()), "Reproduce fail:  PYTHONHASHSEED=3117 python run_report.py")

    def test_powershell_and_cmd_syntax(self):
        rep = self.report(cmd=("python", "my job.py", "it's", "--n=3"))
        self.assertEqual(repro(rep, flavor="powershell"),
                         "Reproduce fail:  $env:PYTHONHASHSEED='3117'; python 'my job.py' 'it''s' --n=3")
        self.assertEqual(repro(rep, flavor="cmd"),
                         'Reproduce fail:  set "PYTHONHASHSEED=3117" && python "my job.py" it\'s --n=3')
        self.assertEqual(repro(rep, flavor="posix"),
                         "Reproduce fail:  PYTHONHASHSEED=3117 python 'my job.py' 'it'\"'\"'s' --n=3")

    def test_powershell_quoted_program_uses_call_operator(self):
        words = termbox.shell_words([("A", "1")], ["C:/Program Files/py.exe", "x.py"], "powershell")
        self.assertEqual(words, ["$env:A='1';", "&", "'C:/Program Files/py.exe'", "x.py"])

    def test_whitespace_inside_arguments_is_kept_when_wrapped(self):
        rep = self.report(cmd=("python", "job.py", "a    b", "--long=" + "x" * 50))
        text = repro(rep, width=60)
        self.assertIn("'a    b'", text)
        self.assertIn("x" * 20, text)

    def test_random_origin_has_no_pinned_command(self):
        rep = self.report("RANDOM", "random number generator (random.random())")
        text = repro(rep)
        self.assertIn("not pinned by PYTHONHASHSEED", text)
        self.assertIn("random number generator (random.random())", text)
        self.assertNotIn("PYTHONHASHSEED=3117", text)
        for kind in ("TIME", "IDENTITY"):
            self.assertIn("not pinned", repro(self.report(kind, "x")))

    def test_hash_identity_is_seed_pinned(self):
        rep = self.report("IDENTITY", "hash value (hash())", {"call": "hash"})
        self.assertEqual(repro(rep), "Reproduce fail:  PYTHONHASHSEED=3117 python run_report.py")

    def test_program_reading_run_index_gets_it(self):
        rep = self.report("TIME", "wall-clock / timer value (time.time())")
        rep.files = {"race.py": {"A": "run = os.environ.get('FORKPOINT_RUN_INDEX')\n", "B": None}}
        text = repro(rep)
        self.assertIn("PYTHONHASHSEED=3117 FORKPOINT_RUN_INDEX=13 python run_report.py", text)
        self.assertIn("(may still pass: the failure also depends on the wall-clock / timer value", text)

    def test_shell_detection(self):
        f = termbox.shell_flavor
        self.assertEqual(f({}, "posix"), "posix")
        self.assertEqual(f({"MSYSTEM": "MINGW64"}, "nt"), "posix")
        self.assertEqual(f({"PROMPT": "$P$G"}, "nt"), "cmd")
        self.assertEqual(f({}, "nt"), "powershell")
        self.assertEqual(f({"FORKPOINT_SHELL": "cmd", "MSYSTEM": "x"}, "nt"), "cmd")
        self.assertEqual(f({"FORKPOINT_SHELL": "bogus"}, "nt"), "powershell")


class TestHeaderDisplay(unittest.TestCase):
    class _Step:
        def __init__(self, delta):
            self.delta = delta

    def test_object_loop_variable_shows_its_display(self):
        st = self._Step({"wh": ["<Warehouse name='north'>", "199ecd6d3b0a", "Warehouse"], "i": "1"})
        self.assertEqual(header_display(st), "i=1, wh=<Warehouse name='north'>")
        self.assertEqual(header_display(None, "x=1"), "x=1")

    def test_terminal_shows_it(self):
        rep = exception_report()
        rep.divergences[0] = Divergence(0, K.EXTRA_ITERATION, Loc(30, 3, "inv.py", 7, "main>f@3", "f"),
                                        Loc(29, 3, "inv.py", 7, "main>f@3", "f"), "a", [], 0, "inv.py:7", False,
                                        {"header": 7, "index": 1, "header_value": "wh=<Warehouse name='north'>",
                                         "steps": 4})
        self.assertIn("A runs iteration 1 (wh=<Warehouse name='north'>)", plain(term.render(rep, width=100)))


class TestProgressWidth(unittest.TestCase):
    STATES = [(1, 1, 0, ""), (2, 1, 1, "pair found, stopping"), (2, 1, 1, "pair: #1 PASS vs #2 FAIL"),
              (5, 2, 1, ""), (9, 3, 3, "interrupted"), (12, 12, 0, "never failed")]

    def bar(self, line: str, unicode: bool = True) -> str:
        return line[len(" runs  "):].split("  ")[0]

    def test_bar_width_is_constant_across_a_hunt(self):
        for total in (5, 30, 100):
            for width in (60, 80, 100, 132):
                p = Progress(total)
                bars = {len(self.bar(p.line(*s[:3], s[3], width=width))) for s in self.STATES if s[0] <= total}
                self.assertEqual(len(bars), 1, (total, width, bars))
                for s in self.STATES:
                    self.assertLessEqual(len(p.line(*s[:3], s[3], width=width)), width - 1)

    def test_pair_note_fits_at_80_columns(self):
        line = Progress(30).line(2, 1, 1, "pair: #1 PASS vs #2 FAIL", width=80)
        self.assertTrue(line.endswith("→ pair: #1 PASS vs #2 FAIL"), line)


if __name__ == "__main__":
    unittest.main()
