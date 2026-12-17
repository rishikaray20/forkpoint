"""Fixer round 9 (third acceptance review, cosmetic findings).

* A causal chain does not repeat a link: ``totals[i] = sum(<genexpr>)`` is
  two steps of one statement (before and after the generator ran) and the
  walk reached both with the same variable and values; consecutive links
  with the same side, file, line, variable, path and values collapse into
  one (``cause.walk.collapse_repeats``, applied by ``build_chains``).
* The viewer's "Causal chain" tab counts the cards of the chain it shows
  (links + origin), not the number of chains in the picker.
* The two run chips share the header row fairly: when space is short each
  gets about half, the meta ellipsizes before the command, and the
  argument that differs stays visible in both chips.
"""

from __future__ import annotations

import unittest

from forkpoint.cause.walk import collapse_repeats
from forkpoint.datatypes import CausalChain, ChainOrigin, ChainStep, Edge, Origin
from tests.support import TempDirMixin
from tests.test_analysis_fixes import pair, write
from tests.test_html import SAMPLES, find_chrome, load_json
from tests.test_viewer_ux import BrowserCase

TOTALS = {
    "main.py": """
        import sys


        def rows(name):
            with open(name, encoding="utf-8") as fh:
                return [int(x) for x in fh.read().split()]


        def main(d):
            totals = {}
            for i in range(3):
                rs = rows(f"{d}/r{i}.txt")
                totals[i] = sum(n * 2 for n in rs)
            for k, v in totals.items():
                if v > 50:
                    print("too much", k, v)
                    return 1
            print("all good")
            return 0


        sys.exit(main(sys.argv[1]))
    """,
    "a/r0.txt": "1 2\n", "a/r1.txt": "1 2 3\n", "a/r2.txt": "4\n",
    "b/r0.txt": "1 2\n", "b/r1.txt": "1 2 3 99\n", "b/r2.txt": "4\n",
}


def step(line, var="x", a="1", b="2", seq=10, **kw):
    return ChainStep(side=kw.pop("side", "both"), seq={"a": seq, "b": seq}, file=kw.pop("file", "m.py"), line=line,
                     var=var, a=a, b=b, **kw)


def links(ch):
    return [(s.side, s.file, s.line, s.b_file, s.b_line, s.var, s.path, s.a, s.b) for s in ch.steps]


class CollapseRepeats(unittest.TestCase):
    def test_consecutive_same_link_collapses_into_the_newer(self):
        ch = CausalChain(key="k", steps=[step(5, seq=30), step(4, seq=20), step(4, seq=22), step(4, seq=18),
                                         step(3, seq=10)],
                         origin=ChainOrigin(origin=Origin.INPUT, label="x", file="m.py", line=1))
        collapse_repeats(ch)
        self.assertEqual([(s.line, s.seq["a"]) for s in ch.steps], [(5, 30), (4, 20), (3, 10)])
        self.assertIsNotNone(ch.origin)

    def test_different_links_stay(self):
        steps = [step(4), step(4, a="9"), step(4, var="y"), step(4, path="x.f"), step(4, side="a"),
                 step(4, file="n.py"), step(4, b_line=7), step(4, edge=Edge.CONTROL, var=None, a=None, b=None),
                 step(4)]  # the last repeats the first, but not consecutively
        ch = CausalChain(key="k", steps=list(steps))
        collapse_repeats(ch)
        self.assertEqual(len(ch.steps), len(steps))


class NoRepeatedLinkEndToEnd(TempDirMixin, unittest.TestCase):
    def test_genexpr_statement_is_one_link(self):
        write(self.tmp, TOTALS)
        rep = pair(self.tmp, ["main.py", "a"], ["main.py", "b"])
        fork = rep.chains["fork"]
        lines = [(s.line, s.var) for s in fork.steps]
        self.assertIn((13, "totals"), lines, lines)
        self.assertEqual(lines.count((13, "totals")), 1, lines)
        self.assertIsNotNone(fork.origin)
        self.assertEqual(fork.origin.origin, Origin.INPUT)
        for key, ch in rep.chains.items():
            ls = links(ch)
            for i in range(1, len(ls)):
                self.assertNotEqual(ls[i - 1], ls[i], (key, i, ls))


@unittest.skipUnless(find_chrome(), "no Chrome/Edge")
class ChainTabCountsLinks(BrowserCase):
    def test_tab_counts_the_cards_of_the_chain_shown(self):
        d = load_json(SAMPLES[0])
        self.assertGreater(len(d["chains"]), 2)
        res = self.run_viewer(d, r"""
          var n = function () { return +$('[data-fk="tab:chain"] .n').textContent; };
          var cards = function () { return $$('#fp-side .chain .ccard').length; };
          var out = {n1: n(), c1: cards(), title: $('[data-fk="tab:chain"] .n').title,
                     sel: $('#fp-chain-sel').title};
          var sel = $('#fp-chain-sel'), other = $$('option', sel).map(function (o) { return o.value; })
            .filter(function (v) { return v !== sel.value; })[0];
          sel.value = other; sel.dispatchEvent(new Event('change')); forkpoint.flush();
          out.n2 = n(); out.c2 = cards(); out.key = other;
          $('[data-fk="tab:divs"]').click(); forkpoint.flush();
          out.n3 = n();
          // a jump to a divergence on the Divergences tab picks its chain: the count follows
          var list = $('#fp-side ul.dlist');
          forkpoint.fork(); forkpoint.flush();
          out.sameList = $('#fp-side ul.dlist') === list;
          out.n4 = n();
          $('[data-fk="tab:chain"]').click(); forkpoint.flush();
          out.c4 = cards(); out.key4 = $('#fp-chain-sel').value;
          return out;
        """)
        self.assertEqual(res["n1"], res["c1"], res)
        self.assertEqual(res["n2"], res["c2"], res)
        self.assertEqual(res["n3"], res["c2"], res)  # the other tab still counts the chain it would show
        ch = d["chains"]["fork"]
        n_fork = sum(1 for s in ch if "edge" in s) + sum(1 for s in ch if "origin" in s)
        self.assertEqual(res["n1"], n_fork)
        self.assertNotEqual(res["n2"], n_fork, res)
        self.assertEqual(res["key4"], "fork", res)
        self.assertEqual(res["n4"], res["c4"], res)
        self.assertEqual(res["n4"], n_fork, res)
        self.assertTrue(res["sameList"], res)  # updated in place, the list is not rebuilt
        self.assertNotEqual(res["n1"], len(d["chains"]))
        self.assertIn(f"{len(d['chains'])} chains", res["title"])
        self.assertIn(f"{len(d['chains'])} causal chains", res["sel"])


CHIPS = r"""
  var out = {};
  $$('#fp-top .run').forEach(function (r) {
    var R = rect(r), cmd = $('.run-cmd', r), diff = cmd && $('.cmd-diff', cmd);
    out[r.classList.contains('a') ? 'a' : 'b'] = {
      w: R[1] - R[0], over: r.scrollWidth > r.clientWidth + 1,
      cmdCut: cmd.scrollWidth > cmd.clientWidth + 1,
      diffCut: diff ? diff.scrollWidth > diff.clientWidth + 1 || rect(diff)[1] > R[1] + 0.5 : null,
      text: cmd.textContent};
  });
  return out;
"""


@unittest.skipUnless(find_chrome(), "no Chrome/Edge")
class RunChipsShareFairly(BrowserCase):
    def git_like(self) -> dict:
        """The git demo's header: A's label and sha are longer than B's."""
        d = load_json(SAMPLES[1])
        cmd = ["python", "-m", "unittest", "test_totals"]
        for k, rev, sha, steps, ex in (("A", "HEAD~1", "7c524b103ed5ac4acb182f0b6377493beff88739", 35, 0),
                                       ("B", "HEAD", "268a44a2749283eb0dbd9525a8f32b52bbdbc415", 31, 1)):
            r = d["runs"][k]
            r.update(label=rev, cmd=["C:/venv/Scripts/python.exe"] + cmd[1:], original_cmd=cmd, steps=steps, exit=ex)
            r["git"] = {"rev": rev, "sha": sha, "worktree": f"C:/Temp/fp-git/{k.lower()}"}
        d["summary"]["counts"] = {"VALUE": 8, "EXTRA_ITERATION": 2, "EXCEPTION": 2, "OUTPUT": 1, "EXIT": 1}
        return d

    def differing_arg(self) -> dict:
        d = load_json(SAMPLES[0])
        d["runs"]["A"]["label"] = "#1 PASS with a long label"
        for k, f in (("A", "data/ok.csv"), ("B", "data/bad.csv")):
            d["runs"][k]["cmd"] = ["python", "tools/invoice_generator_with_a_long_name.py", "--currency", "EUR", f]
        return d

    def test_git_header_shows_both_commands(self):
        res = self.run_viewer(self.git_like(), CHIPS, size="1600,1000")
        self.assertFalse(res["a"]["cmdCut"], res)
        self.assertFalse(res["b"]["cmdCut"], res)

    def test_differing_argument_visible_in_both(self):
        for size in ("1100,800", "1280,720", "1600,1000"):
            with self.subTest(size=size):
                res = self.run_viewer(self.differing_arg(), CHIPS, size=size)
                for side in "ab":
                    self.assertIs(res[side]["diffCut"], False, res)
                if res["a"]["cmdCut"] and res["b"]["cmdCut"]:
                    self.assertLess(abs(res["a"]["w"] - res["b"]["w"]), 3, res)  # both short: half each


if __name__ == "__main__":
    unittest.main()
