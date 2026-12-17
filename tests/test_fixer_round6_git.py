"""git mode regressions of the sixth fixer round (findings 0-6).

One small invoicing program (``shop.py``) is committed in several versions;
each test diffs a range of commits with ``forkpoint git`` and checks the
headline fork, the exit code and where the causal chain ends:

* 0  ranges over several commits (a refactor, then a bug): the chain walks
     through the refactored lines to the line that introduced the bug;
* 1  a refactor-only range (a loop turned into a comprehension inlined into
     the call, a type annotation added) is "no divergence" (exit 0), and the
     headline never goes to a code-only difference;
* 2  an ``if`` and its body edited together keep the CONTROL at the ``if``;
* 3  a statement reformatted over several lines (black) is not a VALUE;
* 4  with the invoices built by a comprehension inside the call arguments,
     the fork is the FIRST invoice whose tax differs, not the last;
* 5  the terminal chain and ORIGIN show B's line when it differs;
* 6  functions swapped in the module (and one of them changed) are paired by
     name: the chain ends at the changed line, not at an unrelated ``def``.
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

from tests.support import TempDirMixin
from tests.test_gitmode import cli_run, git_env, sh

HAVE_GIT = shutil.which("git") is not None

BASE = '''\
import sys
from dataclasses import dataclass, field

TAX = {"north": 0.2, "south": 0.07}


@dataclass
class Order:
    oid: str
    region: str
    lines: list = field(default_factory=list)


ORDERS = [
    Order("1001", "north", [("apple", 3, 4.0), ("pear", 12, 1.5)]),
    Order("1002", "south", [("plum", 10, 1.3)]),
    Order("1003", "south", [("fig", 2, 2.25)]),
]


def line_amount(qty, price):
    amount = qty * price
    if qty >= 10:
        amount = amount * 0.9
    return amount


def net_of(lines):
    total = 0.0
    for _, qty, price in lines:
        total += line_amount(qty, price)
    return round(total, 2)


def tax_for(net, region):
    rate = TAX.get(region, 0.0)
    return round(net * rate, 2)


def invoice(order):
    net = net_of(order.lines)
    return {"order": order.oid, "net": net, "tax": tax_for(net, order.region)}


def render(invoices):
    return "\\n".join(f"{i['order']} net={i['net']:.2f} tax={i['tax']:.2f}" for i in invoices)


def main():
    invoices = []
    for order in ORDERS:
        invoices.append(invoice(order))
    print(render(invoices))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

LOOP = '''\
    invoices = []
    for order in ORDERS:
        invoices.append(invoice(order))
    print(render(invoices))
'''
COMP = '''\
    invoices = [invoice(order) for order in ORDERS]
    print(render(invoices))
'''
INLINE = '''\
    print(render([invoice(order) for order in ORDERS]))
'''
TAX_OK = "    return round(net * rate, 2)\n"
TAX_BUG = "    return round(net * TAX.get(region.title(), 0.0), 2)\n"


def v(*edits: tuple) -> str:
    text = BASE
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new)
    return text


def make_repo(tmp: Path, versions: list) -> Path:
    env = git_env(tmp)
    k = 0
    while (tmp / f"repo{k}").exists():
        k += 1
    repo = tmp / f"repo{k}"
    repo.mkdir()
    sh(["init", "-q"], repo, env)
    sh(["config", "core.autocrlf", "false"], repo, env)
    for i, text in enumerate(versions):
        (repo / "shop.py").write_bytes(text.encode())
        sh(["add", "."], repo, env)
        sh(["commit", "-q", "-m", f"v{i}"], repo, env)
    return repo


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class GitRanges(TempDirMixin, unittest.TestCase):
    def git(self, versions: list, rev_a: str = "HEAD~1", rev_b: str = "HEAD") -> tuple:
        repo = make_repo(self.tmp, versions)
        out = repo.parent / (repo.name + "-out")
        code, stdout, err = cli_run("git", rev_a, rev_b, "--no-open", "--width", "140", "--out", str(out),
                                    "--", sys.executable, "shop.py", cwd=repo)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        return code, stdout, err, rep

    @staticmethod
    def fork(rep):
        ref = rep["summary"]["fork"]
        return None if ref is None else rep["divergences"][ref["id"]]

    @staticmethod
    def root(rep):
        return rep["summary"]["root"] or {}

    def assert_refactor_only(self, versions: list, **kw) -> tuple:
        code, out, err, rep = self.git(versions, **kw)
        self.assertEqual(code, 0, out + err)
        kinds = {d["kind"] for d in rep["divergences"]}
        self.assertNotIn("CONTROL", kinds, out)
        self.assertNotIn("OUTPUT", kinds, out)
        self.assertNotIn("unknown origin", out)
        return code, out, err, rep

    # ---------------------------------------------------------------- 1
    def test_loop_to_inlined_comprehension_is_refactor_only(self):
        self.assert_refactor_only([BASE, v((LOOP, INLINE))])

    def test_assigned_comprehension_to_inlined_is_refactor_only(self):
        self.assert_refactor_only([v((LOOP, COMP)), v((LOOP, INLINE))])

    def test_inlined_comprehension_back_to_loop_is_refactor_only(self):
        self.assert_refactor_only([v((LOOP, INLINE)), BASE])

    def test_annotation_only_change_is_refactor_only(self):
        code, out, err, rep = self.assert_refactor_only(
            [BASE, v(("    lines: list = field", "    lines: list[tuple] = field"),
                     ("def invoice(order):", "def invoice(order: Order) -> dict:"))])
        # an internal-only difference (``__annotate__``) is explained by the changed line
        for key, ch in rep["chains"].items():
            last = ch[-1]
            if "origin" in last:
                self.assertNotEqual(last["origin"], "UNKNOWN", (key, last))

    # ---------------------------------------------------------------- 0 / 4
    def test_range_refactor_then_bug_ends_at_bug_line(self):
        versions = [BASE, v((LOOP, INLINE)), v((LOOP, INLINE), (TAX_OK, TAX_BUG))]
        code, out, err, rep = self.git(versions, "HEAD~2", "HEAD")
        self.assertEqual(code, 1, out + err)
        f = self.fork(rep)
        self.assertEqual(f["kind"], "VALUE", out)
        root = self.root(rep)
        self.assertEqual(root.get("origin"), "CODE", out)
        self.assertIn("region.title()", root.get("label", ""))
        self.assertNotIn("CONTROL", {d["kind"] for d in rep["divergences"]}, out)

    def test_loop_rewritten_plus_bug_in_one_range(self):
        # loop -> comprehension inlined in the call AND the tax bug, in one commit
        code, out, err, rep = self.git([BASE, v((LOOP, INLINE), (TAX_OK, TAX_BUG))])
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.fork(rep)["kind"], "VALUE", out)
        self.assertEqual(self.root(rep).get("origin"), "CODE", out)
        self.assertIn("region.title()", self.root(rep).get("label", ""))

    def test_comprehension_in_call_args_forks_at_first_differing_invoice(self):
        code, out, err, rep = self.git([v((LOOP, INLINE)), v((LOOP, INLINE), (TAX_OK, TAX_BUG))])
        self.assertEqual(code, 1, out + err)
        f = self.fork(rep)
        self.assertEqual(f["kind"], "VALUE", out)
        # order 1001 (north, tax 5.64) is the first invoice whose tax differs
        vals = json.dumps(f["vars"]) + json.dumps(f["detail"])
        self.assertIn("5.64", vals, out)
        self.assertEqual(self.root(rep).get("origin"), "CODE", out)

    # ---------------------------------------------------------------- 2
    def test_if_and_body_edited_together_keep_the_control(self):
        code, out, err, rep = self.git([BASE, v(("    if qty >= 10:\n        amount = amount * 0.9\n",
                                                 "    if qty > 10:\n        amount *= 0.9\n"))])
        self.assertEqual(code, 1, out + err)
        f = self.fork(rep)
        self.assertEqual(f["kind"], "CONTROL", out)
        self.assertIn("shop.py:23  in line_amount()", out)
        root = self.root(rep)
        self.assertEqual(root.get("origin"), "CODE", out)
        self.assertIn("qty > 10", root.get("label", ""))

    # ---------------------------------------------------------------- 3
    def test_black_reformat_is_not_a_value(self):
        black = ('    return {"order": order.oid, "net": net, "tax": tax_for(net, order.region)}\n',
                 '    return {\n        "order": order.oid,\n        "net": net,\n'
                 '        "tax": tax_for(net, order.region),\n    }\n')
        code, out, err, rep = self.git([BASE, v(black)])
        self.assertEqual(code, 0, out + err)
        self.assertEqual([d for d in rep["divergences"] if d["kind"] in ("VALUE", "CONTROL")], [], out)

    # ---------------------------------------------------------------- 5
    def test_terminal_chain_shows_b_line(self):
        # two lines added above tax_for: its return moves from line 37 to 39 in B
        code, out, err, rep = self.git([BASE, v(("def tax_for(net, region):\n",
                                                 "def tax_for(net, region):\n    # rates by region\n"
                                                 "    # (title-case keys)\n"), (TAX_OK, TAX_BUG))])
        self.assertEqual(code, 1, out + err)
        self.assertIn("(B: line 39)", out)
        self.assertIn("shop.py:37, B: line 39)", out.replace("│", "").replace("\n", " ").replace("  ", " "))

    # ---------------------------------------------------------------- 6
    def test_swapped_functions_pair_by_name(self):
        net_fn = BASE[BASE.index("def net_of"):BASE.index("def tax_for")]
        tax_fn = BASE[BASE.index("def tax_for"):BASE.index("def invoice")]
        swapped = BASE.replace(net_fn + tax_fn, tax_fn + net_fn)
        self.assertNotEqual(swapped, BASE)
        self.assert_refactor_only([BASE, swapped])
        code, out, err, rep = self.git([BASE, swapped.replace(TAX_OK, TAX_BUG)])
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("CONTROL", {d["kind"] for d in rep["divergences"]}, out)
        root = self.root(rep)
        self.assertEqual(root.get("origin"), "CODE", out)
        self.assertIn("region.title()", root.get("label", ""))


class SrcMapMoves(unittest.TestCase):
    def test_swapped_blocks_are_moved_not_paired_with_other_defs(self):
        from forkpoint.align.srcmap import SrcMap

        net_fn = BASE[BASE.index("def net_of"):BASE.index("def tax_for")]
        tax_fn = BASE[BASE.index("def tax_for"):BASE.index("def invoice")]
        swapped = BASE.replace(net_fn + tax_fn, tax_fn + net_fn)
        sm = SrcMap.build({"shop.py": (BASE, swapped)}, {})
        a_lines = BASE.splitlines()
        b_lines = swapped.splitlines()
        a_tax = a_lines.index("def tax_for(net, region):") + 1
        b_tax = b_lines.index("def tax_for(net, region):") + 1
        # every line of a moved function maps to its own text, and is marked moved on one side
        self.assertEqual(sm.a_to_b("shop.py", a_tax), b_tax)
        self.assertEqual(sm.a_to_b("shop.py", a_tax + 2), b_tax + 2)
        moved = [sm.is_moved("shop.py", "a", ln) for ln in range(1, len(a_lines) + 1)]
        self.assertTrue(any(moved))
        self.assertFalse(sm.is_changed("shop.py", "a", a_tax + 2))


if __name__ == "__main__":
    unittest.main()
