"""Viewer UX regressions (report.html): performance of the side panel on big
reports, scroll / focus preservation, robust URL hashes, the chain picker,
git-mode changed-line marks, map label collisions, run-chip and breadcrumb
overflow, contrast, Trojan-Source bidi characters, placeholder substitution
in html.py, and the CLI help / README fixes that go with the viewer round.

The structural and Python-side tests always run; the browser tests run the
real viewer in headless Chrome/Edge (skipped when none is installed) with a
probe script that drives it through ``window.forkpoint`` and DOM events and
reports what it sees as JSON."""

from __future__ import annotations

import copy
import html as html_mod
import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from forkpoint.report import html as fphtml
from forkpoint.report.model import DiffReport
from tests.test_html import SAMPLES, TAG, embedded, find_chrome, load_json

REPO = Path(__file__).resolve().parent.parent
VIEWER = REPO / "forkpoint" / "report" / "viewer"


# ---------------------------------------------------------------- helpers
def big_report(n: int = 5000) -> dict:
    """The sample report plus ``n`` extra VALUE divergences (a long list)."""
    d = load_json(SAMPLES[0])
    base = next(x for x in d["divergences"] if x["kind"] == "VALUE")
    nid = max(x["id"] for x in d["divergences"]) + 1
    for i in range(n):
        x = copy.deepcopy(base)
        x["id"] = nid + i
        x["a"]["seq"] = x["b"]["seq"] = 1000 + i
        x["region"] = None
        x["downstream"] = True
        d["divergences"].append(x)
    d["summary"]["counts"]["VALUE"] = d["summary"]["counts"].get("VALUE", 0) + n
    return d


PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
(function () { var ce = console.error; console.error = function () {
  window.__fpErrs.push(Array.prototype.join.call(arguments, ' ')); return ce.apply(console, arguments); }; })();
window.__fpDone = function (res) {
  var p = document.createElement('pre'); p.id = 'fp-probe';
  p.textContent = JSON.stringify({ready: document.documentElement.getAttribute('data-ready'), errs: window.__fpErrs, res: res});
  document.body.appendChild(p);
};
(function wait(n) {
  if (document.documentElement.getAttribute('data-ready') === '1' || n > 200) {
    setTimeout(function () {
      var res;
      try { res = (function () { %SCENARIO% })(); } catch (e) { res = {exception: String(e && e.stack || e)}; }
      window.__fpDone(res);
    }, 50);
    return;
  }
  setTimeout(function () { wait(n + 1); }, 20);
})(0);
</script>"""

# shared JS helpers for the scenarios
JS_LIB = r"""
var $ = function (s, r) { return (r || document).querySelector(s); };
var $$ = function (s, r) { return [].slice.call((r || document).querySelectorAll(s)); };
var key = function (el, k, shift) { el.dispatchEvent(new KeyboardEvent('keydown', {key: k, shiftKey: !!shift, bubbles: true, cancelable: true})); forkpoint.flush(); };
var rect = function (el) { var r = el.getBoundingClientRect(); return [r.left, r.right, r.top, r.bottom]; };
var inter = function (p, q) { return p[0] < q[1] - 0.5 && q[0] < p[1] - 0.5 && p[2] < q[3] - 0.5 && q[2] < p[3] - 0.5; };
"""


@unittest.skipUnless(find_chrome(), "Chrome/Edge not available")
class BrowserCase(unittest.TestCase):
    """Base: render a report with the probe and run one scenario in Chrome."""

    def run_viewer(self, data: dict, scenario: str, hash_: str = "", size: str = "1400,900") -> dict:
        report = DiffReport.from_json(data)
        probe = PROBE.replace("%SCENARIO%", JS_LIB + scenario)
        doc = fphtml.render_html(report).replace("<body>", "<body>" + probe, 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.html"
            path.write_text(doc, encoding="utf-8", newline="\n")
            r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--hide-scrollbars",
                                f"--window-size={size}", "--virtual-time-budget=8000",
                                "--user-data-dir=" + str(Path(tmp) / "prof"), "--dump-dom", path.as_uri() + hash_],
                               capture_output=True, text=True, encoding="utf-8", timeout=120)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        out = json.loads(html_mod.unescape(m.group(1)))
        self.assertEqual(out["errs"], [], out)
        self.assertEqual(out["ready"], "1")
        self.assertNotIn("exception", out["res"] or {}, out["res"])
        return out["res"]


# ---------------------------------------------------------------- #44 #46 #53 side panel
class TestSidePanel(BrowserCase):
    def test_divergence_list_is_paged_and_updated_in_place(self):
        res = self.run_viewer(big_report(5000), r"""
          $('[data-fk="tab:divs"]').click(); forkpoint.flush();
          var out = {};
          out.tabCount = $('[data-fk="tab:divs"] .n').textContent;
          out.rows = $$('#fp-side li.ditem').length;
          out.nodes = $$('#fp-side *').length;
          var ul = $('#fp-side ul.dlist');
          forkpoint.step(1); forkpoint.flush();
          forkpoint.step(1); forkpoint.flush();
          forkpoint.divStep(1); forkpoint.flush();
          out.sameList = $('#fp-side ul.dlist') === ul;
          out.onCount = $$('#fp-side li.ditem.on').length;
          // walk far down the list: the page follows the current divergence
          for (var i = 0; i < 400; i++) { forkpoint.divStep(1); }
          forkpoint.flush();
          var on = $('#fp-side li.ditem.on'), cur = forkpoint.state;
          out.farOn = !!on;
          out.farNodes = $$('#fp-side *').length;
          var b = $('#fp-side-body'), r = rect(b), q = on ? rect(on) : [0, 0, -1, -1];
          out.farVisible = q[2] >= r[2] - 1 && q[3] <= r[3] + 1;
          out.more = $$('#fp-side button.dmore').map(function (x) { return x.getAttribute('data-fk'); });
          return out;
        """)
        self.assertEqual(res["tabCount"], "5,017")       # thousands separator (#58)
        self.assertLessEqual(res["rows"], 250)            # one page, not 5,017 rows
        self.assertLess(res["nodes"], 4000)
        self.assertTrue(res["sameList"], "a cursor move rebuilt the divergence list")
        self.assertEqual(res["onCount"], 1)
        self.assertTrue(res["farOn"])
        self.assertTrue(res["farVisible"])
        self.assertLess(res["farNodes"], 4000)
        self.assertIn("earlier", res["more"])
        self.assertIn("more", res["more"])

    def test_click_keeps_scroll_and_focus(self):
        res = self.run_viewer(big_report(300), r"""
          $('[data-fk="tab:divs"]').click(); forkpoint.flush();
          var body = $('#fp-side-body'); body.scrollTop = 1500;
          var r = rect(body);
          var li = $$('#fp-side li.ditem').filter(function (l) { var q = rect(l); return q[2] > r[2] + 80 && q[3] < r[3] - 10; })[0];
          var fk = li.getAttribute('data-fk');
          var before = body.scrollTop;
          li.click(); forkpoint.flush();
          var out = {before: before, after: $('#fp-side-body').scrollTop, on: $('#fp-side li.ditem.on').getAttribute('data-fk'), fk: fk,
                     sameBody: $('#fp-side-body') === body};
          // keyboard: rows are focusable buttons, Enter activates and keeps focus
          var row = $$('#fp-side li.ditem')[2];
          out.rowRole = row.getAttribute('role'); out.rowTab = row.getAttribute('tabindex');
          row.focus(); key(row, 'Enter');
          out.afterEnterActive = document.activeElement.getAttribute('data-fk');
          out.afterEnterOn = $('#fp-side li.ditem.on').getAttribute('data-fk');
          out.rowFk = row.getAttribute('data-fk');
          // chain cards: Enter keeps the focus on the card; the origin card takes Enter / Space
          $('[data-fk="tab:chain"]').click(); forkpoint.flush();
          var cards = $$('#fp-side .ccard:not(.origin)');
          var c = cards[Math.min(1, cards.length - 1)], cfk = c.getAttribute('data-fk');
          c.focus(); key(c, 'Enter');
          out.cardActive = document.activeElement.getAttribute('data-fk'); out.cardFk = cfk;
          var o = $('#fp-side .ccard.origin');
          out.hasOrigin = !!o;
          if (o) { var h0 = location.hash; o.focus(); key(o, ' '); out.originMoved = location.hash !== h0; out.originActive = document.activeElement.getAttribute('data-fk'); }
          out.stationStops = $$('#fp-subway [tabindex]').length;
          return out;
        """)
        self.assertTrue(res["sameBody"])
        self.assertEqual(res["after"], res["before"])     # #46: no jump to the top
        self.assertEqual(res["on"], res["fk"])
        self.assertEqual(res["rowRole"], "button")
        self.assertEqual(res["rowTab"], "0")
        self.assertEqual(res["afterEnterActive"], res["rowFk"])
        self.assertEqual(res["afterEnterOn"], res["rowFk"])
        self.assertEqual(res["cardActive"], res["cardFk"])  # #53: focus not lost to BODY
        self.assertTrue(res["hasOrigin"])
        self.assertTrue(res["originMoved"])
        self.assertEqual(res["originActive"], "origin")
        self.assertGreater(res["stationStops"], 0)

    def test_chain_picker_groups_output_lines(self):
        d = load_json(SAMPLES[0])
        # three writes on the same output line of A (unittest dots): one picker entry
        sd = d["output"]["stdout"]
        line_end = sd["A"].index("\n")
        sd["spans"]["A"] = [[0, 1, 900], [1, 2, 901], [2, line_end, 902]] + [s for s in sd["spans"]["A"] if s[0] >= line_end]
        for seq in (900, 901, 902):
            d["chains"][f"out:a:{seq}"] = copy.deepcopy(d["chains"]["out:a:67"])
        res = self.run_viewer(d, r"""
          var sel = $('#fp-chain-sel');
          var opts = $$('option', sel).map(function (o) { return [o.value, o.textContent, o.parentNode.tagName]; });
          return {opts: opts, selected: sel.value, pills: $$('#fp-side .cpill').length,
                  firstCard: !!$('#fp-side .chain .ccard')};
        """)
        values = [o[0] for o in res["opts"]]
        self.assertEqual(res["selected"], "fork")
        self.assertEqual(values[0], "fork")
        self.assertEqual(res["opts"][0][1], "The fork: branch at shop.py:13", res["opts"][0])
        self.assertEqual(sum(1 for v in values if v in ("out:a:900", "out:a:901", "out:a:902")), 1)
        self.assertTrue(all(o[2] == "OPTGROUP" for o in res["opts"][1:]))
        self.assertTrue(res["firstCard"])
        self.assertFalse(any("`" in o[1] for o in res["opts"]))


# ---------------------------------------------------------------- #47 #63 URL hash
class TestHash(BrowserCase):
    SCEN = r"""
      return {src: ($('#fp-source .pane-h') || {}).textContent || '', empty: !!$('#fp-source .empty'),
              tab: ($('#fp-side .tab.on') || {}).textContent || '', vars: !!$('#fp-locals table.vars')};
    """

    def test_bad_hashes_fall_back_to_the_fork(self):
        d = load_json(SAMPLES[0])
        for h in ("#a=99999&b=99999", "#a=abc", "#a=50%", "#a=%ZZ&b=%E0%A4%A", "#chain=__proto__",
                  "#chain=constructor", "#div=__proto__", "#tab=bogus", "#out=a:abc", "#tab=toString"):
            with self.subTest(hash=h):
                res = self.run_viewer(d, self.SCEN, hash_=h)
                self.assertFalse(res["empty"], res)
                self.assertIn("shop.py", res["src"])
                self.assertTrue(res["vars"])
                self.assertTrue(res["tab"].startswith("Causal chain"), res)

    def test_good_hash_still_applies(self):
        res = self.run_viewer(load_json(SAMPLES[0]), self.SCEN, hash_="#chain=group:10&tab=divs")
        self.assertTrue(res["tab"].startswith("Divergences"))


# ---------------------------------------------------------------- #52 #55 #58 #64 text details
class TestTextRendering(BrowserCase):
    def test_control_summary_backticks_bidi_and_empty_output(self):
        d = load_json(SAMPLES[0])
        fork = next(x for x in d["divergences"] if x["id"] == d["summary"]["fork"]["id"])
        fork["detail"]["b_lines"] = []          # B goes straight past the block
        fork["detail"]["nb"] = 0
        d["summary"]["verdict"] = "Runs agree, then `region` differs: `'EU'` (A) vs `'EU '` (B)."
        d["output"]["stdout"]["B"] = ""          # B wrote nothing
        d["output"]["stdout"]["spans"]["B"] = []
        rlo = "‮"
        for side in ("A", "B"):
            if d["files"]["shop.py"][side] is not None:
                d["files"]["shop.py"][side] = d["files"]["shop.py"][side].replace("def ", "def " + rlo, 1)
        d["output"]["stdout"]["A"] = "abc" + rlo + "dcba⁦x⁩a\n" + d["output"]["stdout"]["A"]
        res = self.run_viewer(d, r"""
          var bidiRe = /[؜‎‏‪-‮⁦-⁩]/;
          return {
            callout: $('#fp-callout').textContent,
            verdictText: $('.verdict').textContent, verdictCode: $$('.verdict code.ic').length,
            srcRaw: bidiRe.test($('#fp-source').textContent), srcMarks: $$('#fp-source .bidi').length,
            outRaw: bidiRe.test($('#fp-output').textContent), outMarks: $$('#fp-output .bidi').length,
            noneRow: $$('#fp-output .oline.none').map(function (x) { return x.textContent; }),
            bRows: $$('#fp-output .oline.b').filter(function (x) { return !x.classList.contains('none'); }).length,
            topRaw: bidiRe.test(document.getElementById('app').textContent)
          };
        """)
        self.assertIn("B → line 15 (past the block)", res["callout"])   # #52: not "nothing"
        self.assertNotIn("nothing", res["callout"])
        self.assertNotIn("`", res["verdictText"])                              # #55
        self.assertEqual(res["verdictCode"], 3)
        self.assertFalse(res["srcRaw"])                                        # #64
        self.assertGreater(res["srcMarks"], 0)
        self.assertFalse(res["outRaw"])
        self.assertEqual(res["outMarks"], 3)
        self.assertFalse(res["topRaw"])
        self.assertEqual(res["noneRow"], ["B(no stdout output)"])              # #58
        self.assertEqual(res["bRows"], 0)


# ---------------------------------------------------------------- #48 #49 git panes, stacks
class TestGitPanes(BrowserCase):
    def test_toggle_matches_layout_and_changed_lines_marked(self):
        d = load_json(SAMPLES[1])
        long_qual = "TotalsTest.test_invoice_with_discount_and_a_very_long_name"
        for x in d["divergences"]:
            for s in ("a", "b"):
                if x.get(s) and x[s].get("ei"):
                    x[s]["ei"] = x[s]["ei"].replace("main>", "main>" + long_qual + "@11#1>", 1)
        res = self.run_viewer(d, r"""
          forkpoint.fork(); forkpoint.flush();
          var btns = $$('#fp-source .toggle button');
          var out = {panes: $$('#fp-source .src-pane').length, unifiedOn: btns[0].classList.contains('on'),
                     unifiedDisabled: btns[0].disabled, splitOn: btns[1].classList.contains('on'),
                     chg: $$('#fp-source .ln.chg').length, marks: $$('#fp-source .chg-mark').length,
                     header: $('#fp-source .pane-h').textContent};
          // breadcrumbs stay inside their own stack column
          out.crumbOverflow = $$('#fp-stack .stk').map(function (col) {
            var c = rect(col); return $$('.crumb', col).filter(function (k) { var q = rect(k); return q[1] > c[1] + 0.5; }).length; });
          out.crumbs = $$('#fp-stack .crumb').length;
          return out;
        """, size="1600,1000")
        self.assertEqual(res["panes"], 2)
        self.assertFalse(res["unifiedOn"])
        self.assertTrue(res["unifiedDisabled"])
        self.assertTrue(res["splitOn"])
        self.assertGreater(res["chg"], 0)
        self.assertEqual(res["chg"], res["marks"])
        self.assertIn("changed line", res["header"])
        self.assertGreater(res["crumbs"], 0)
        self.assertEqual(res["crumbOverflow"], [0, 0])


# ---------------------------------------------------------------- #45 #57 layout
class TestLayout(BrowserCase):
    SCEN = r"""
      var runs = $$('#fp-top .run'), counts = $('#fp-top .counts');
      var boxes = runs.map(rect).concat([rect(counts)]);
      var clash = 0;
      for (var i = 0; i < boxes.length; i++) { for (var j = i + 1; j < boxes.length; j++) { if (inter(boxes[i], boxes[j])) { clash++; } } }
      var spill = 0;
      runs.forEach(function (r) { var R = rect(r); [].slice.call(r.children).forEach(function (k) { var q = rect(k); if (q[1] > R[1] + 0.5 || q[0] < R[0] - 0.5) { spill++; } }); });
      return {clash: clash, spill: spill, sideTop: rect($('#fp-side'))[2], sideChain: !!$('#fp-side .ccard'), vh: window.innerHeight};
    """

    def long_runs(self) -> dict:
        d = load_json(SAMPLES[0])
        d["mode"] = "flaky"
        for k, seed in (("A", 2374), ("B", 9124)):
            r = d["runs"][k]
            r["label"] = "#1 PASS" if k == "A" else "#2 FAIL"
            r["seed"] = seed
            r["cmd"] = ["python", "-m", "pytest", "tests/test_report_generation_with_a_long_name.py", "-x", "-q", "--tb=short"]
        return d

    def test_run_chips_never_overlap(self):
        for size in ("1100,800", "1280,720", "1600,1000"):
            with self.subTest(size=size):
                res = self.run_viewer(self.long_runs(), self.SCEN, size=size)
                self.assertEqual(res["clash"], 0, res)
                self.assertEqual(res["spill"], 0, res)

    def test_chain_on_first_screen_at_laptop_widths(self):
        for size in ("1100,800", "1280,720"):
            with self.subTest(size=size):
                res = self.run_viewer(load_json(SAMPLES[0]), self.SCEN, size=size)
                self.assertTrue(res["sideChain"])
                self.assertLess(res["sideTop"], res["vh"] - 150, res)


# ---------------------------------------------------------------- #50 map labels
LABEL_OVERLAPS = r"""
  var svg = $('#fp-subway svg.map'), inv = svg.getCTM().inverse();
  var poly = function (el) {
    var b = el.getBBox(), m = inv.multiply(el.getCTM());
    return [[b.x, b.y], [b.x + b.width, b.y], [b.x + b.width, b.y + b.height], [b.x, b.y + b.height]].map(function (p) {
      return [m.a * p[0] + m.c * p[1] + m.e, m.b * p[0] + m.d * p[1] + m.f]; });
  };
  var sat = function (a, b) {
    var ps = [a, b];
    for (var k = 0; k < 2; k++) { var Q = ps[k]; for (var i = 0; i < Q.length; i++) {
      var A = Q[i], B = Q[(i + 1) % Q.length], nx = A[1] - B[1], ny = B[0] - A[0], l = Math.hypot(nx, ny) || 1; nx /= l; ny /= l;
      var r = ps.map(function (R) { var lo = 1e9, hi = -1e9; R.forEach(function (v) { var d = v[0] * nx + v[1] * ny; lo = Math.min(lo, d); hi = Math.max(hi, d); }); return [lo, hi]; });
      if (r[0][1] - r[1][0] <= 1 || r[1][1] - r[0][0] <= 1) { return false; } } }
    return true;
  };
  var els = $$('g > text, g > g[pointer-events]', svg).filter(function (e) { return !e.closest('.station') && !e.parentNode.getAttribute('pointer-events'); });
  var P = els.map(poly), bad = [];
  for (var i = 0; i < P.length; i++) { for (var j = i + 1; j < P.length; j++) { if (sat(P[i], P[j])) { bad.push(els[i].textContent + ' / ' + els[j].textContent); } } }
  var line = $('#fp-subway .playhead line'), labelsG = els.length ? els[0].parentNode : null;
  return {labels: els.length, bad: bad.slice(0, 5), nBad: bad.length,
          playheadUnderLabels: !!(line && labelsG && (line.compareDocumentPosition(labelsG) & Node.DOCUMENT_POSITION_FOLLOWING))};
"""


class TestMapLabels(BrowserCase):
    def dense(self) -> dict:
        """Many calls close together and many regions: labels would pile up."""
        d = load_json(SAMPLES[0])
        sts = [s for s in d["timeline"]["stations"] if s["t"] != "call"]
        for i in range(60):
            sts.append({"t": "call", "a": 2 + i % 9, "b": 2 + i % 9, "label": f"TotalsTest.test_case_{i}", "div": None})
        d["timeline"]["stations"] = sts
        return d

    def test_no_label_overlaps(self):
        for name, data, size in (("sample", load_json(SAMPLES[0]), "1100,800"), ("git", load_json(SAMPLES[1]), "1600,1000"),
                                 ("dense", self.dense(), "1100,800")):
            with self.subTest(report=name):
                res = self.run_viewer(data, LABEL_OVERLAPS, size=size)
                self.assertGreater(res["labels"], 3)
                self.assertEqual(res["nBad"], 0, res["bad"])
                self.assertTrue(res["playheadUnderLabels"])


# ---------------------------------------------------------------- #56 search
class TestSearch(BrowserCase):
    def test_selection_visible_focus_trapped_rows_distinct(self):
        res = self.run_viewer(big_report(200), r"""
          forkpoint.search('VALUE');
          var inp = $('#fp-overlay input');
          for (var i = 0; i < 30; i++) { key(inp, 'ArrowDown'); }
          var ul = $('#fp-overlay ul'), on = $('#fp-overlay li.on'), R = rect(ul), q = rect(on);
          var tab = new KeyboardEvent('keydown', {key: 'Tab', bubbles: true, cancelable: true});
          inp.focus(); inp.dispatchEvent(tab);
          var rows = $$('#fp-overlay li:not(.more)').map(function (l) { return l.textContent; });
          var uniq = {}; rows.forEach(function (t) { uniq[t] = 1; });
          return {visible: q[2] >= R[2] - 1 && q[3] <= R[3] + 1, tabPrevented: tab.defaultPrevented,
                  rows: rows.length, distinct: Object.keys(uniq).length, more: !!$('#fp-overlay li.more')};
        """)
        self.assertTrue(res["visible"])
        self.assertTrue(res["tabPrevented"])
        self.assertEqual(res["rows"], 60)
        self.assertEqual(res["distinct"], res["rows"])
        self.assertTrue(res["more"])


# ---------------------------------------------------------------- #54 contrast (static)
def _lum(hexcolor: str) -> float:
    h = hexcolor.lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


class TestContrast(unittest.TestCase):
    def setUp(self):
        self.css = (VIEWER / "viewer.css").read_text(encoding="utf-8")
        self.var = dict(re.findall(r"--([\w-]+):\s*(#[0-9A-Fa-f]{6})\b", self.css))

    def test_small_text_colors_meet_wcag_aa(self):
        backgrounds = [self.var[k] for k in ("fp-panel", "fp-raised", "fp-hover", "fp-bg", "fp-bg2")]
        for name in ("fp-fg3", "fp-fg2", "fp-lineno", "code-com"):
            for bg in backgrounds:
                with self.subTest(color=name, bg=bg):
                    self.assertGreaterEqual(contrast(self.var[name], bg), 4.5)

    def test_line_numbers_use_the_variable(self):
        self.assertRegex(self.css, r"\.ln \.no \{ color: var\(--fp-lineno\)")
        self.assertRegex(self.css, r"\.oline \.on \{ color: var\(--fp-lineno\)")
        js = (VIEWER / "viewer.js").read_text(encoding="utf-8")
        for old in ("#6B7785", "#4A5562", "#5C6773"):
            self.assertNotIn(old, js)
            self.assertNotIn(old, self.css)


# ---------------------------------------------------------------- #60 html.py placeholders
class TestPlaceholderSubstitution(unittest.TestCase):
    def test_placeholder_names_in_the_title_are_not_substituted(self):
        d = load_json(SAMPLES[0])
        d["summary"]["fork"]["a"]["file"] = "FP_DATA.py"
        d["runs"]["A"]["label"] = "/*FP_JS*/"
        d["runs"]["B"]["label"] = "/*FP_CSS*/ FP_TITLE"
        r = DiffReport.from_json(d)
        doc = fphtml.render_html(r)
        title = re.search(r"<title>(.*?)</title>", doc, re.S).group(1)
        self.assertIn("FP_DATA.py", title)
        self.assertIn("/*FP_JS*/", title)
        self.assertIn("/*FP_CSS*/ FP_TITLE", title)
        self.assertLess(len(title), 300)
        self.assertEqual(doc.count(TAG), 1)
        self.assertEqual(json.loads(embedded(doc)), r.to_json())
        css = (VIEWER / "viewer.css").read_text(encoding="utf-8")
        style = re.search(r"<style>(.*?)</style>", doc, re.S).group(1)
        self.assertEqual(style, css.replace("</", "<\\/"))
        self.assertIn("window.forkpoint", doc[doc.rindex("<script>"):])

    def test_data_holding_placeholder_names_round_trips(self):
        d = load_json(SAMPLES[0])
        d["summary"]["verdict"] = "FP_TITLE FP_DATA /*FP_CSS*/ /*FP_JS*/"
        r = DiffReport.from_json(d)
        doc = fphtml.render_html(r)
        self.assertEqual(json.loads(embedded(doc)), r.to_json())


# ---------------------------------------------------------------- #78 CLI help
class TestCliHelp(unittest.TestCase):
    def help_text(self, *argv) -> str:
        from forkpoint import cli
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(list(argv) + ["--help"])
        return buf.getvalue()

    def test_help_is_ascii_and_matches_the_readme(self):
        for cmd in ((), ("run",), ("flaky",), ("git",), ("diff",), ("record",), ("view",), ("demo",), ("explain",)):
            with self.subTest(cmd=cmd):
                text = self.help_text(*cmd)
                # piped help is written in the console code page: keep it ASCII
                self.assertTrue(text.isascii(), [c for c in text if not c.isascii()])
                self.assertNotIn("fingerprinted", text)
        run = re.sub(r"\s+", " ", self.help_text("run"))
        self.assertIn("--max-elems N max container elements displayed per value (64); hashes cover the whole value", run)
        self.assertIn("--max-depth N max nesting depth displayed per value (3); hashes cover the whole value", run)

    def test_limits_bound_display_not_detection(self):
        from forkpoint.record.fingerprint import encode
        a, b = list(range(200)), list(range(200))
        b[150] = -1
        ea, eb = encode(a, max_elems=64), encode(b, max_elems=64)
        self.assertEqual(ea[0], eb[0])            # same display (index 150 is not shown)
        self.assertNotEqual(ea[1], eb[1])         # but the hash differs
        deep = lambda v: [[[[[[v]]]]]]            # noqa: E731  (depth 6)
        da, db = encode(deep(1), max_depth=3), encode(deep(2), max_depth=3)
        self.assertEqual(da[0], db[0])
        self.assertNotEqual(da[1], db[1])


# ---------------------------------------------------------------- #71 README pytest examples
class TestReadmePytest(unittest.TestCase):
    def test_pytest_examples_mask_durations(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        cmds = [ln for ln in readme.splitlines() if "pytest" in ln and ln.startswith("forkpoint ")]
        self.assertGreaterEqual(len(cmds), 2)
        for c in cmds:
            self.assertIn('--mask-re "in \\d+(\\.\\d+)?s\\b"', c)

    def test_documented_mask_hides_test_runner_durations_only(self):
        from forkpoint.align.normalize import Comparator
        cmp = Comparator(mask_re=[r"in \d+(\.\d+)?s\b"])
        same = [("1 passed in 0.07s", "1 passed in 0.06s"),
                ("==== 3 passed, 1 warning in 12.40s ====", "==== 3 passed, 1 warning in 9.03s ===="),
                ("Ran 3 tests in 0.002s", "Ran 3 tests in 0.010s")]
        for a, b in same:
            self.assertEqual(cmp.mask_text(a), cmp.mask_text(b))
        for a, b in (("total in 3 steps", "total in 4 steps"), ("in 0.5 seconds", "in 0.6 seconds"), ("1 passed", "1 failed")):
            self.assertNotEqual(cmp.mask_text(a), cmp.mask_text(b))


if __name__ == "__main__":
    unittest.main()
