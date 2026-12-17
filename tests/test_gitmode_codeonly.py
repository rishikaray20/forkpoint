"""git mode: code-only differences are not CONTROL forks (review findings 15, 16, 27).

* A docstring added at the top, a function moved below another and a local
  renamed are behaviour-preserving refactors: the steps they add/remove run
  lines that exist in one revision only ("Lnew" keys), so classify emits no
  CONTROL for those gaps and the report says "No divergence" (exit 0).
* An added early return (``if len(orders) < 2: return log``) is a CONTROL at
  the NEW ``if`` in the call where B returns early (``detail.branch_side``
  "b", A's branch seq None) whose causal chain ends at the CODE origin
  "added in B: ...", not at an UNKNOWN origin on ``log = []`` in the first
  (benign) call.
* An edited condition (``score >= 90`` -> ``score > 90``) carries both texts
  (``detail.test_b``) and shows the condition's input even though its value
  is equal on both sides.
"""

from __future__ import annotations

import json
import shutil
import sys
import textwrap
import unittest
from pathlib import Path

from tests.support import TempDirMixin
from tests.test_gitmode import cli_run, git_env, sh

HAVE_GIT = shutil.which("git") is not None

NAMES_V1 = textwrap.dedent("""\
    import sys


    def normalize(name):
        cleaned = name.strip()
        cleaned = cleaned.lower()
        return cleaned


    def dedupe(names):
        seen = []
        for n in names:
            key = normalize(n)
            if key not in seen:
                seen.append(key)
        return seen


    def main():
        raw = ["Alice", " alice", "Bob ", "carol", "BOB"]
        out = dedupe(raw)
        print(len(out), out)
        if len(out) != 3:
            sys.exit(1)


    main()
    """)

DOCSTRING = '"""Name utilities."""\n' + NAMES_V1
MOVED = NAMES_V1.replace(
    "def normalize(name):\n    cleaned = name.strip()\n    cleaned = cleaned.lower()\n    return cleaned\n\n\n", "")
MOVED = MOVED.replace("def main():", "def normalize(name):\n    cleaned = name.strip()\n"
                                      "    cleaned = cleaned.lower()\n    return cleaned\n\n\ndef main():")
RENAMED_LOCAL = NAMES_V1.replace("cleaned", "result")

INVENTORY_V1 = textwrap.dedent("""\
    import sys


    def restock(stock, orders):
        log = []
        for item, qty in orders:
            have = stock.get(item, 0)
            stock[item] = have + qty
            log.append(item)
        return log


    def main():
        stock = {"apple": 3}
        batches = [[("apple", 2), ("pear", 5)], [("kiwi", 1)]]
        n = sum(len(restock(stock, b)) for b in batches)
        print(n, sorted(stock.items()))
        if n != 3:
            sys.exit(1)


    main()
    """)
INVENTORY_V2 = INVENTORY_V1.replace("    log = []\n", "    log = []\n    if len(orders) < 2:\n        return log\n")
assert INVENTORY_V2 != INVENTORY_V1

GRADING_V1 = textwrap.dedent("""\
    import sys


    def grade(score):
        if score >= 90:
            return "A"
        return "B"


    print(grade(90))
    sys.exit(0 if grade(90) == "A" else 1)
    """)
GRADING_V2 = GRADING_V1.replace("score >= 90", "score > 90")


def make_repo(tmp: Path, name: str, versions: list) -> Path:
    env = git_env(tmp)
    repo = tmp / "repo"
    repo.mkdir()
    sh(["init", "-q"], repo, env)
    sh(["config", "core.autocrlf", "false"], repo, env)
    for i, text in enumerate(versions):
        (repo / name).write_bytes(text.encode())
        sh(["add", "."], repo, env)
        sh(["commit", "-q", "-m", f"v{i}"], repo, env)
    return repo


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class TestCodeOnly(TempDirMixin, unittest.TestCase):
    def git(self, name: str, versions: list) -> tuple:
        repo = make_repo(self.tmp, name, versions)
        out = self.tmp / "out"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "100", "--out", str(out),
                                    "--", sys.executable, name, cwd=repo)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        return code, stdout, err, rep

    def assert_no_divergence(self, versions: list) -> None:
        code, out, err, rep = self.git("names.py", versions)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(rep["divergences"], [])
        self.assertIn("No divergence", out)
        self.assertNotIn("unknown origin", out)

    def test_added_module_docstring(self):
        self.assert_no_divergence([NAMES_V1, DOCSTRING])

    def test_moved_function(self):
        self.assert_no_divergence([NAMES_V1, MOVED])

    def test_renamed_local(self):
        self.assert_no_divergence([NAMES_V1, RENAMED_LOCAL])

    def test_refactor_plus_bug_names_the_changed_line(self):
        code, out, err, rep = self.git("names.py", [NAMES_V1, DOCSTRING.replace("name.strip()", "name.rstrip()")])
        self.assertEqual(code, 1, err)
        root = rep["summary"]["root"]
        self.assertEqual(root["origin"], "CODE")
        self.assertIn("rstrip", root["label"])
        # the docstring step is not a branch: every CONTROL is a real branch with a condition
        # (here main()'s `if len(out) != 3:`), none at the module's first line
        controls = [d for d in rep["divergences"] if d["kind"] == "CONTROL"]
        self.assertTrue(all(d["detail"]["test"] for d in controls), controls)
        fork = rep["divergences"][rep["summary"]["fork"]["id"]]
        self.assertEqual((fork["kind"], fork["detail"]["test"]), ("CONTROL", "key not in seen"))

    def test_added_early_return(self):
        code, out, err, rep = self.git("inventory.py", [INVENTORY_V1, INVENTORY_V2])
        self.assertEqual(code, 1, err)
        fork = rep["summary"]["fork"]
        div = rep["divergences"][fork["id"]]
        self.assertEqual(div["kind"], "CONTROL")
        det = div["detail"]
        self.assertEqual(det["branch_side"], "b")
        self.assertIsNone(det["branch_seq"]["a"])
        self.assertEqual(det["branch_line"], 6)  # B's new `if len(orders) < 2:`
        self.assertEqual(det["test"], "len(orders) < 2")
        self.assertEqual(det["taken"]["b"], "then")
        # the first restock() call (B evaluates the new `if` and falls through) is no CONTROL
        in_restock = [d for d in rep["divergences"] if d["kind"] == "CONTROL"
                      and ((d["a"] or {}).get("qual") == "restock" or (d["b"] or {}).get("qual") == "restock")]
        self.assertEqual([d["id"] for d in in_restock], [div["id"]])
        root = rep["summary"]["root"]
        self.assertEqual(root["origin"], "CODE")
        self.assertIn("added in B: `if len(orders) < 2:`", root["label"])
        self.assertIn("(B only)", out)
        self.assertNotIn("unknown origin", out)

    def test_edited_condition_shows_both_texts(self):
        code, out, err, rep = self.git("grading.py", [GRADING_V1, GRADING_V2])
        self.assertEqual(code, 1, err)
        div = rep["divergences"][rep["summary"]["fork"]["id"]]
        self.assertEqual(div["kind"], "CONTROL")
        self.assertEqual(div["detail"]["test"], "score >= 90")
        self.assertEqual(div["detail"]["test_b"], "score > 90")
        self.assertEqual([(v["name"], v["a"], v["b"]) for v in div["vars"]], [("score", "90", "90")])
        self.assertIn("`score >= 90` was  True (A)", out)
        self.assertIn("`score > 90`  was  False (B)", out)
        self.assertIn("score  90  vs  90", out)


if __name__ == "__main__":
    unittest.main()
