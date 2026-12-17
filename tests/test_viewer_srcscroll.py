"""Viewer: the source pane never shows its first visible line cut in half.

Centering a cursor line put the pane's scrollTop at arbitrary pixel offsets,
and when the pane grew (window resize, or the viewport change of a headless
screenshot) the browser clamped scrollTop to the new maximum, so the top line
of the invoice and git demo reports was partly clipped. The viewer now snaps
the scroll offset to a line boundary (``lineBoundary`` in viewer.js) and
re-snaps, keeping the cursor lines in view, when a pane changes size
(ResizeObserver). Runs the real viewer in headless Chrome/Edge."""

from __future__ import annotations

import html as html_mod
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from forkpoint.report import html as fphtml
from forkpoint.report.model import DiffReport
from tests.test_html import SAMPLES, find_chrome, load_json

# the scenario gets ``done(result)``; it may finish asynchronously
PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
window.__fpDone = function (res) {
  var p = document.createElement('pre'); p.id = 'fp-probe';
  p.textContent = JSON.stringify({errs: window.__fpErrs, res: res});
  document.body.appendChild(p);
};
(function wait(n) {
  if (document.documentElement.getAttribute('data-ready') === '1' || n > 200) {
    setTimeout(function () {
      try { (function (done) { %SCENARIO% })(window.__fpDone); }
      catch (e) { window.__fpDone({exception: String(e && e.stack || e)}); }
    }, 50);
    return;
  }
  setTimeout(function () { wait(n + 1); }, 20);
})(0);
</script>"""

LIB = r"""
var $$ = function (s, r) { return [].slice.call((r || document).querySelectorAll(s)); };
// per source pane: is the first visible line whole, and are the cursor lines visible?
var panes = function () {
  return $$('.src-pane > .card-b').map(function (b) {
    var rows = $$('.ln', b), first = null;
    for (var i = 0; i < rows.length; i++) { if (rows[i].offsetTop + rows[i].offsetHeight > b.scrollTop) { first = rows[i]; break; } }
    var cut = first && b.scrollTop > 0 ? b.scrollTop - first.offsetTop : 0;
    var cur = $$('.ln.cur-a, .ln.cur-b', b).map(function (r) {
      return r.offsetTop >= b.scrollTop - 1 && r.offsetTop + r.offsetHeight <= b.scrollTop + b.clientHeight + 1; });
    return {cut: cut, top: b.scrollTop, h: b.clientHeight, curVisible: cur.every(Boolean), nCur: cur.length};
  });
};
"""

NAVIGATE = LIB + r"""
var out = [];
out.push(panes());
for (var i = 0; i < 12; i++) { forkpoint.divStep(1); forkpoint.flush(); out.push(panes()); }
forkpoint.fork(); forkpoint.flush(); out.push(panes());
done(out);
"""

RESIZE = LIB + r"""
// the viewer re-snaps on window resize (and on pane resize through a
// ResizeObserver, whose callbacks headless Chrome delivers only when it
// renders a frame, so the test uses the window event)
var resize = function () { window.dispatchEvent(new Event('resize')); };
var size = function (bodies, h) {
  bodies.forEach(function (b) { var px = h(b); b.style.flex = '0 0 auto'; b.style.height = px + 'px'; void b.clientHeight; });
};
var out = {};
// scroll every pane to its very end (a manual scroll), then let it grow: the browser clamps scrollTop
var bodies = $$('.src-pane > .card-b');
bodies.forEach(function (b) { b.scrollTop = b.scrollHeight; });
size(bodies, function (b) { return b.clientHeight + 37; });
out.clamped = panes();
resize();
out.grown = panes();
forkpoint.fork(); forkpoint.flush();
size($$('.src-pane > .card-b'), function () { return 73; });
out.shrunkBefore = panes();
resize();
out.shrunk = panes();
done(out);
"""


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class TestSourcePaneScroll(unittest.TestCase):
    def run_viewer(self, data: dict, scenario: str, size: str = "1600,1000"):
        doc = fphtml.render_html(DiffReport.from_json(data))
        doc = doc.replace("<body>", "<body>" + PROBE.replace("%SCENARIO%", scenario), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.html"
            path.write_text(doc, encoding="utf-8", newline="\n")
            r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars",
                                f"--window-size={size}", "--virtual-time-budget=8000",
                                "--user-data-dir=" + str(Path(tmp) / "prof"), "--dump-dom", path.as_uri()],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        out = json.loads(html_mod.unescape(m.group(1)))
        self.assertEqual(out["errs"], [], out)
        self.assertNotIn("exception", out["res"] if isinstance(out["res"], dict) else {}, out["res"])
        return out["res"]

    def test_first_visible_line_is_whole_while_navigating(self):
        for name in SAMPLES:
            for size in ("1600,1000", "1366,768"):
                with self.subTest(report=name, size=size):
                    states = self.run_viewer(load_json(name), NAVIGATE, size)
                    panes = [p for st in states for p in st]
                    self.assertTrue(panes)
                    self.assertEqual([p for p in panes if p["cut"]], [], "a pane's top line is cut")
                    self.assertTrue(any(p["top"] > 0 for p in panes), "nothing scrolled: the test proves nothing")
                    self.assertEqual([p for p in panes if p["nCur"] and not p["curVisible"]], [])

    def test_resized_pane_is_resnapped_and_keeps_the_cursor(self):
        for name in SAMPLES:
            with self.subTest(report=name):
                res = self.run_viewer(load_json(name), RESIZE)
                # the setup really produced the bad states the viewer must repair
                self.assertTrue(any(p["cut"] for p in res["clamped"]), res["clamped"])
                self.assertTrue(any(p["nCur"] and not p["curVisible"] for p in res["shrunkBefore"]), res["shrunkBefore"])
                for phase in ("grown", "shrunk"):
                    self.assertEqual([p for p in res[phase] if p["cut"]], [], (phase, res[phase]))
                self.assertEqual([p for p in res["shrunk"] if p["nCur"] and not p["curVisible"]], [], res["shrunk"])


if __name__ == "__main__":
    unittest.main()
