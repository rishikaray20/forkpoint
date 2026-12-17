"""report/html.py + viewer assets (stage 8): the self-contained report.html.

Structural tests always run; ``node --check`` runs when node is installed,
and a headless-Chrome smoke test (the viewer boots without JS errors on the
sample report and on degenerate reports) runs when Chrome is found."""

from __future__ import annotations

import copy
import html as html_mod
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from forkpoint.report import html as fphtml
from forkpoint.report.model import DiffReport, RunInfo, Summary

DATA = Path(__file__).resolve().parent / "data"
VIEWER = Path(fphtml.__file__).resolve().parent / "viewer"
SAMPLES = ["sample_report.fpdiff.json", "sample_report_git.fpdiff.json"]
TAG = '<script type="application/json" id="fp-data">'


def load_json(name: str) -> dict:
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def sample(name: str = SAMPLES[0]) -> DiffReport:
    return DiffReport.from_json(load_json(name))


def embedded(doc: str) -> str:
    i = doc.index(TAG) + len(TAG)
    return doc[i:doc.index("</script>", i)]


def identical_report() -> DiffReport:
    r = DiffReport(mode="run", runs={"A": RunInfo(cmd=["python", "app.py"], exit=0, steps=12, label="A"),
                                     "B": RunInfo(cmd=["python", "app.py"], exit=0, steps=12, label="B")})
    r.summary = Summary(verdict="No divergence.", matched_steps=12)
    r.timeline.total = {"a": 12, "b": 12}
    return r


def stripped(d: dict) -> dict:
    """The sample with no windows, stations, segments, chains or root."""
    d = copy.deepcopy(d)
    d["timeline"]["windows"] = []
    d["timeline"]["stations"] = []
    d["timeline"]["segments"] = []
    d["chains"] = {}
    d["summary"]["root"] = None
    return d


def find_chrome():
    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        p = shutil.which(name)
        if p:
            return p
    for p in (r"C:/Program Files/Google/Chrome/Application/chrome.exe",
              r"C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
              r"C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"):
        if os.path.exists(p):
            return p
    return None


class TestSampleData(unittest.TestCase):
    def test_samples_validate_and_roundtrip(self):
        for name in SAMPLES:
            with self.subTest(name=name):
                d = load_json(name)
                r = DiffReport.from_json(d)
                self.assertEqual(r.to_json(), d)
                self.assertEqual(json.loads(r.to_json_str()), d)

    def test_sample_coverage(self):
        d = load_json(SAMPLES[0])
        kinds = {x["kind"] for x in d["divergences"]}
        self.assertTrue({"CONTROL", "VALUE", "EXCEPTION", "EXTRA_ITERATION"} <= kinds)
        self.assertTrue(any(isinstance(x, dict) and "origin" in x for c in d["chains"].values() for x in c))
        self.assertTrue(any(k.startswith("out:") for k in d["chains"]))
        self.assertTrue(d["timeline"]["windows"])
        self.assertTrue(d["output"]["stdout"]["spans"])
        g = load_json(SAMPLES[1])
        self.assertEqual(g["mode"], "git")
        self.assertTrue(any(r.get("b_line") is not None for r in g["regions"]))


class TestRender(unittest.TestCase):
    def test_single_data_tag_and_roundtrip(self):
        for name in SAMPLES:
            with self.subTest(name=name):
                r = sample(name)
                doc = fphtml.render_html(r)
                self.assertEqual(doc.count('id="fp-data"'), 1)
                self.assertEqual(doc.count(TAG), 1)
                self.assertEqual(json.loads(embedded(doc)), r.to_json())

    def test_placeholders_substituted(self):
        doc = fphtml.render_html(sample())
        for ph in fphtml.PLACEHOLDERS:
            self.assertNotIn(ph, doc)
        self.assertTrue(doc.startswith("<!DOCTYPE html>"))
        self.assertIn("</html>", doc)

    def test_no_external_resources(self):
        doc = fphtml.render_html(sample())
        self.assertIsNone(re.search(r'<(?:script|link|img|iframe)[^>]+(?:src|href)\s*=\s*["\']?(?:https?:)?//', doc))
        self.assertNotIn("@import", doc)
        self.assertNotIn("fonts.googleapis", doc)

    def test_hostile_strings_escaped(self):
        d = load_json(SAMPLES[0])
        evil = "</script><script>alert(1)</script><!--<script>\u2028x"
        d["divergences"][0]["note"] = evil
        d["runs"]["A"]["label"] = "</title><b>A & B"
        d["summary"]["verdict"] = "FP_DATA /*FP_JS*/ FP_TITLE " + evil
        r = DiffReport.from_json(d)
        doc = fphtml.render_html(r)
        data = embedded(doc)
        self.assertNotIn("</", data)
        self.assertNotIn("<!--", data)
        self.assertNotIn("\u2028", data)
        self.assertIn("<\\/script>", data)
        self.assertIn("<\\u0021--", data)
        self.assertEqual(json.loads(data), r.to_json())
        # exactly the template's scripts: no injected element
        self.assertEqual(doc.count("</script>"), 2)
        outside = doc.replace(data, "")
        self.assertEqual(outside.count("<script"), 2)
        title = re.search(r"<title>(.*?)</title>", doc, re.S).group(1)
        self.assertNotIn("<", title)
        self.assertIn("&lt;/title&gt;", title)
        self.assertIn(html_mod.escape("A & B"), title)

    def test_title(self):
        t = fphtml.report_title(sample())
        self.assertTrue(t.startswith("forkpoint"))
        self.assertIn("fork shop.py:", t)
        self.assertIn("identical", fphtml.report_title(identical_report()))

    def test_degenerate_reports_render(self):
        for r in (DiffReport.from_json(stripped(load_json(SAMPLES[0]))), identical_report(), DiffReport()):
            doc = fphtml.render_html(r)
            self.assertEqual(json.loads(embedded(doc)), r.to_json())

    def test_write_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nested" / "report.html"
            fphtml.write_html(sample(), p)
            raw = p.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            self.assertEqual(raw.decode("utf-8"), fphtml.render_html(sample()))


class TestAssets(unittest.TestCase):
    def test_template_placeholders_once(self):
        tpl = (VIEWER / "viewer.html").read_text(encoding="utf-8")
        for ph in fphtml.PLACEHOLDERS:
            self.assertEqual(tpl.count(ph), 1, ph)
        self.assertEqual(tpl.count(TAG), 1)

    def test_css_js_clean(self):
        for name in ("viewer.css", "viewer.js"):
            text = (VIEWER / name).read_text(encoding="utf-8")
            with self.subTest(asset=name):
                for ph in fphtml.PLACEHOLDERS:
                    self.assertNotIn(ph, text)
                self.assertNotIn("</script", text.lower())
                self.assertNotIn("<!--", text)
                self.assertNotIn("http://", text.replace("http://www.w3.org/2000/svg", ""))
                self.assertNotIn("https://", text)
                self.assertNotIn(b"\r", (VIEWER / name).read_bytes())

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_viewer_js_syntax(self):
        r = subprocess.run(["node", "--check", str(VIEWER / "viewer.js")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
(function () { var ce = console.error; console.error = function () {
  window.__fpErrs.push(Array.prototype.join.call(arguments, ' ')); return ce.apply(console, arguments); }; })();
setTimeout(function () {
  var p = document.createElement('pre'); p.id = 'fp-probe';
  p.textContent = JSON.stringify({ready: document.documentElement.getAttribute('data-ready'),
    errs: window.__fpErrs, stations: document.querySelectorAll('#fp-subway svg *').length});
  document.body.appendChild(p);
}, 1200);
</script>"""


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class TestViewerBoots(unittest.TestCase):
    """Headless browser smoke test: the viewer initializes without errors."""

    def boot(self, report: DiffReport, tmp: str, name: str, hash_: str = "") -> dict:
        doc = fphtml.render_html(report).replace("<body>", "<body>" + PROBE, 1)
        path = Path(tmp) / f"{name}.html"
        path.write_text(doc, encoding="utf-8", newline="\n")
        r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run",
                            "--window-size=1400,900", "--virtual-time-budget=3000",
                            "--user-data-dir=" + str(Path(tmp) / "prof"), "--dump-dom", path.as_uri() + hash_],
                           capture_output=True, text=True, encoding="utf-8", timeout=90)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        return json.loads(html_mod.unescape(m.group(1)))

    def test_boot(self):
        cases = [
            ("sample", sample(), ""),
            ("git", sample(SAMPLES[1]), ""),
            ("stripped", DiffReport.from_json(stripped(load_json(SAMPLES[0]))), ""),
            ("identical", identical_report(), ""),
            ("hash", sample(), "#out=b:16&stream=stderr"),
            ("chain", sample(), "#chain=group:10&tab=chain&split=1"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for name, rep, h in cases:
                with self.subTest(case=name):
                    res = self.boot(rep, tmp, name, h)
                    self.assertEqual(res["errs"], [])
                    self.assertEqual(res["ready"], "1")
                    self.assertGreater(res["stations"], 0)


if __name__ == "__main__":
    unittest.main()
