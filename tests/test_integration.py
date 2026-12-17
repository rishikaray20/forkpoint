"""Integration fixes (final round): behaviour found by running every CLI
command for real and reading the reports.

* terminal "Also" block: divergences inside the fork's region or on the fork's
  causal chain are not "independent"; rows whose own chain ends at the fork's
  origin are marked "(same origin)";
* run lines elide the shared middle of two long commands, not the differing
  argument at their end;
* chain values whose displays are equal (cut at --repr-len) but differ in
  content say "(differs later)"; long chains keep both ends; a long origin
  label (git CODE origin) wraps instead of being cut;
* flaky "Reproduce fail" includes FORKPOINT_RUN_INDEX when the origin is that
  variable;
* `forkpoint run` on two commands that record 0 steps exits 3 with the
  child's error instead of reporting "no divergence";
* `--json` (and `explain --dry-run`) write UTF-8 to a redirected stdout;
* FORCE_COLOR=1 colors the box when stdout is not a TTY (it was ignored);
* viewdata labels "1 iteration" (not "1 iterations");
* the viewer boots cleanly on a timed-out run with thousands of extra-iteration
  stations (dense markers are drawn once);
* examples/regression/make_repo.py --help prints usage instead of creating a
  repository named "--help".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from forkpoint.datatypes import (
    CausalChain, ChainOrigin, ChainStep, Divergence, DivergenceKind as K, Edge, Loc, Origin,
)
from forkpoint.report import term
from tests.support import FIXTURES, REPO, TempDirMixin
from tests.test_term import flaky_report, plain


def _render(rep, width=80, ascii=False) -> str:
    return plain(term.render(rep, width=width, ascii=ascii, color=False))


def _also_block(text: str) -> list:
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if "│ Also" in ln or "| Also" in ln:
            out = [ln]
            for nxt in lines[i + 1:]:
                if nxt.strip("│| ") == "":
                    break
                out.append(nxt)
            return out
    return []


def _env_utf8_off() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


class TestAlsoBlock(unittest.TestCase):
    def _report(self):
        rep = flaky_report()
        late = rep.divergences[2]  # VALUE report.py:90 `stamp`, region 1: independent
        self.assertEqual(late.kind, K.VALUE)
        return rep, late

    def test_independent_difference_listed(self):
        rep, _ = self._report()
        block = _also_block(_render(rep))
        self.assertTrue(block)
        self.assertIn("1 more independent difference", block[0])
        self.assertIn("`stamp`", "\n".join(block))
        self.assertNotIn("same origin", "\n".join(block))

    def test_divergence_on_the_fork_chain_is_not_also(self):
        rep, late = self._report()
        # make the late VALUE's step a link of the fork chain
        rep.chains["fork"].steps.append(
            ChainStep("both", {"a": late.a.seq, "b": late.b.seq}, "report.py", 90, "stamp", "'1'", "'2'",
                      Edge.DATA, "stamp = now()"))
        self.assertEqual(_also_block(_render(rep)), [])

    def test_divergence_in_the_fork_region_is_not_also(self):
        rep, late = self._report()
        late.region = rep.divergences[0].region  # inside the fork's region: a consequence
        self.assertEqual(_also_block(_render(rep)), [])

    def test_same_origin_marked(self):
        rep, late = self._report()
        origin = rep.chains["fork"].origin
        rep.chains[f"group:{late.id}"] = CausalChain(f"group:{late.id}", [
            ChainStep("both", {"a": late.a.seq, "b": late.b.seq}, "report.py", 90, "stamp", "'1'", "'2'",
                      Edge.DATA, "")], ChainOrigin(origin.origin, origin.label, origin.file, origin.line))
        block = "\n".join(_also_block(_render(rep)))
        self.assertIn("(same origin)", block)
        self.assertIn("1 more difference", block)
        self.assertNotIn("independent", block)


class TestChainRendering(unittest.TestCase):
    def test_equal_displays_say_differs_later(self):
        rep = flaky_report()
        long = "[Customer(name='Globex Corporation', accounts=['C-1001', 'C-1005'], cities=['Springfield']), C…"
        rep.chains["fork"].steps.insert(1, ChainStep(
            "both", {"a": 18250, "b": 18251}, "dedupe.py", 39, "customers",
            [long, "0c803e31f1ec", "list"], [long, "ec7772f2721d", "list"], Edge.DATA, "customers = merge()"))
        text = _render(rep)
        row = next(ln for ln in text.splitlines() if "customers" in ln and "dedupe.py:39" in ln)
        self.assertIn("(differs later)", row)

    def test_long_chain_keeps_both_ends(self):
        rep = flaky_report()
        steps = [ChainStep("both", {"a": 100 + i, "b": 100 + i}, "m.py", 200 - i, f"v{i}", str(i), str(i + 1),
                           Edge.DATA, "") for i in range(12)]
        rep.chains["fork"] = CausalChain("fork", steps, ChainOrigin(Origin.ENV, "command-line argument sys.argv[1]",
                                                                     "m.py", 1))
        text = _render(rep)
        self.assertIn("m.py:200", text)  # newest link (the fork side)
        self.assertIn("m.py:189", text)  # oldest link (next to the origin)
        self.assertIn("… 4 more steps", text)
        self.assertNotIn("m.py:194 ", text)  # an elided middle link
        lines = text.splitlines()
        i_more = next(i for i, ln in enumerate(lines) if "more steps" in ln)
        i_origin = next(i for i, ln in enumerate(lines) if "ORIGIN:" in ln)
        self.assertLess(i_more, i_origin)

    def test_long_origin_label_wraps(self):
        rep = flaky_report()
        label = "line changed, A: `for i in range(0, len(amounts)):` → B: `for i in range(1, len(amounts)):`"
        rep.chains["fork"] = CausalChain("fork", [], ChainOrigin(Origin.CODE, label, "totals.py", 6))
        text = _render(rep)
        joined = " ".join(ln.strip("│| ").strip() for ln in text.splitlines())
        self.assertIn("range(0, len(amounts)):`", joined)
        self.assertIn("(totals.py:6)", joined)
        self.assertTrue(all(len(ln) == 80 for ln in text.splitlines()), "box lines keep the width")


class TestRunLines(unittest.TestCase):
    def test_differing_argument_stays_visible(self):
        from forkpoint.report.model import RunInfo

        rep = flaky_report()
        rep.mode = "run"
        blob = '[{"name":"alpha","qty":2},{"name":"bravo","qty":%d}]'
        rep.runs["A"] = RunInfo(cmd=["python", "prog.py", blob % 0], exit=0, steps=351, label="A")
        rep.runs["B"] = RunInfo(cmd=["python", "prog.py", blob % 5, "x"], exit=0, steps=348, label="B")
        lines = _render(rep).splitlines()
        a = next(ln for ln in lines if "Run A" in ln)
        b = next(ln for ln in lines if "Run B" in ln)
        self.assertIn('"qty":0}]', a)
        self.assertIn('"qty":5}]', b)
        self.assertIn("python prog.py …", a)

    def test_fit_cmd_plain_cases(self):
        from forkpoint.report.termbox import Pen, _fit_cmd

        pen = Pen(80, False, False)
        self.assertEqual(_fit_cmd(pen, "python x.py 1", "python x.py 2", 30), "python x.py 1")
        self.assertEqual(_fit_cmd(pen, "python a.py", "python b.py", 8), "python …")
        long = "python job.py --config " + "d/" * 30 + "prod.yaml"
        out = _fit_cmd(pen, long, long.replace("prod", "test"), 40)
        self.assertLessEqual(len(out), 40)
        self.assertIn("prod", out)


class TestReproduceLine(unittest.TestCase):
    def test_run_index_origin_adds_variable(self):
        rep = flaky_report()
        rep.runs["B"].env = {"PYTHONHASHSEED": "3117", "FORKPOINT_RUN_INDEX": "13"}
        rep.summary.root = {"origin": "ENV", "label": "environment variable FORKPOINT_RUN_INDEX",
                            "file": "job.py", "line": 3, "side": "both", "seq": {"a": 1, "b": 1},
                            "detail": {"name": "FORKPOINT_RUN_INDEX"}}
        joined = " ".join(ln.strip("│| ").strip() for ln in _render(rep, width=120).splitlines())
        self.assertIn("PYTHONHASHSEED=3117 FORKPOINT_RUN_INDEX=13 python run_report.py", joined)

    def test_other_origin_keeps_plain_line(self):
        rep = flaky_report()
        rep.runs["B"].env = {"PYTHONHASHSEED": "3117", "FORKPOINT_RUN_INDEX": "13"}
        text = _render(rep, width=120)
        self.assertIn("PYTHONHASHSEED=3117 python run_report.py", text)
        self.assertNotIn("FORKPOINT_RUN_INDEX=", text)


class TestForceColor(unittest.TestCase):
    def test_force_color_applies_without_a_tty(self):
        from unittest import mock

        from forkpoint import winterm

        saved = winterm._CACHED
        self.addCleanup(setattr, winterm, "_CACHED", saved)
        env = {k: v for k, v in os.environ.items() if k != "NO_COLOR"}
        env["FORCE_COLOR"] = "1"
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(winterm, "_isatty", return_value=False):
            self.assertTrue(winterm.enable(force=True).color)
            self.assertFalse(winterm.enable(color=False, force=True).color)  # --no-color wins
            os.environ["NO_COLOR"] = "1"
            self.assertFalse(winterm.enable(force=True).color)


class TestViewerRealData(unittest.TestCase):
    """The viewer boots without console errors on shapes seen in real runs:
    a run killed by --timeout and thousands of extra-iteration stations."""

    def test_timeout_and_dense_stations(self):
        import tempfile

        from tests.test_html import TestViewerBoots, find_chrome, load_json
        from forkpoint.report.model import DiffReport

        if not find_chrome():
            self.skipTest("Chrome/Edge not available")
        d = load_json("sample_report.fpdiff.json")
        d["runs"]["B"]["timed_out"] = True
        d["runs"]["B"]["complete"] = False
        total_b = d["timeline"]["total"]["b"]
        d["timeline"]["stations"] += [{"t": "extra", "a": None, "b": i % max(1, total_b), "label": f"iteration {i}",
                                       "div": None} for i in range(2000)]
        rep = DiffReport.from_json(d)
        boots = TestViewerBoots("test_boot")
        with tempfile.TemporaryDirectory() as tmp:
            res = boots.boot(rep, tmp, "dense")
        self.assertEqual(res["errs"], [])
        self.assertEqual(res["ready"], "1")
        # dense markers are deduplicated: far fewer SVG nodes than 2000 stations
        self.assertLess(res["stations"], 2000 * 2)


class TestViewdataLabels(unittest.TestCase):
    def test_one_iteration_singular(self):
        from forkpoint.report import viewdata

        src = Path(viewdata.__file__).read_text(encoding="utf-8")
        self.assertNotIn("{det['count']} iterations\")", src)
        self.assertIn("iteration{'' if det['count'] == 1 else 's'}", src)


class TestCliEndToEnd(TempDirMixin, unittest.TestCase):
    def test_nothing_recorded_exits_3_with_child_error(self):
        r = subprocess.run([sys.executable, "-m", "forkpoint", "run", "python no_such_script.py",
                            "python no_such_script.py", "--no-open", "--out", str(self.tmp / "out")],
                           cwd=self.tmp, env=_env_utf8_off(), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("nothing to compare", r.stderr)
        self.assertIn("no_such_script.py", r.stderr)  # the child's own error message
        self.assertNotIn("No divergence", r.stdout)
        self.assertFalse((self.tmp / "out" / "report.fpdiff.json").exists())

    def test_json_stdout_is_utf8_when_redirected(self):
        # fx_value's chain values contain '\n' escapes; the verdict/labels use non-ASCII ("…", "→")
        r = subprocess.run([sys.executable, "-m", "forkpoint", "run", "python fx_value.py a",
                            "python fx_value.py b", "--json", "--out", str(self.tmp / "out")],
                           cwd=FIXTURES, env=_env_utf8_off(), capture_output=True, timeout=180)
        self.assertEqual(r.returncode, 1, r.stderr.decode("utf-8", "replace"))
        doc = json.loads(r.stdout.decode("utf-8"))  # must not be the ANSI code page
        self.assertEqual(doc["mode"], "run")
        saved = json.loads((self.tmp / "out" / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["summary"], saved["summary"])

    def test_explain_dry_run_is_utf8_when_redirected(self):
        out = self.tmp / "out"
        r = subprocess.run([sys.executable, "-m", "forkpoint", "run", "python fx_branch.py 5",
                            "python fx_branch.py 15", "-q", "--no-open", "--out", str(out)],
                           cwd=FIXTURES, env=_env_utf8_off(), capture_output=True, timeout=180)
        self.assertEqual(r.returncode, 1, r.stderr.decode("utf-8", "replace"))
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        rep["summary"]["verdict"] += " … ␠"  # force non-ASCII into the payload
        (out / "report.fpdiff.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
        r = subprocess.run([sys.executable, "-m", "forkpoint", "explain", str(out), "--dry-run"],
                           cwd=self.tmp, env=_env_utf8_off(), capture_output=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        payload = json.loads(r.stdout.decode("utf-8"))
        self.assertTrue(payload["verdict"].endswith(" … ␠"))

    def test_make_repo_help_creates_nothing(self):
        script = REPO / "examples" / "regression" / "make_repo.py"
        r = subprocess.run([sys.executable, str(script), "--help"], cwd=self.tmp, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("usage", r.stdout)
        self.assertEqual(list(self.tmp.iterdir()), [])
        r = subprocess.run([sys.executable, str(script), "-x"], cwd=self.tmp, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(list(self.tmp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
