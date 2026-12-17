"""Build the regression demo repository: two commits of a tiny billing module.

    python make_repo.py [DEST]        (default: a new temp directory)

Commit 1 ("Add invoice totals") is correct and its tests pass. Commit 2
("Skip header row in subtotal") documents the function -- which shifts every
line below it -- and changes ``range(0, len(amounts))`` to
``range(1, len(amounts))``: the export's header row is already stripped by
the CSV reader, so the first real amount is now dropped. The tests fail.

Then:

    cd DEST
    forkpoint git HEAD~1 HEAD -- python -m unittest test_totals

forkpoint reports the loop's first iteration (i=0) as running in A only and
traces it to the edited ``for`` line, even though the edit moved it down by
four lines.

Author, committer and dates are fixed and the user's git configuration is
ignored, so the commits (and their shas) are the same on every machine.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

TOTALS_V1 = '''\
"""Invoice totals. Amounts are integer cents."""


def subtotal(amounts):
    total = 0
    for i in range(0, len(amounts)):
        total += amounts[i]
    return total


def apply_discount(total, percent):
    """Discount rounded down to whole cents."""
    return total - total * percent // 100


def invoice_total(amounts, discount_percent=0):
    return apply_discount(subtotal(amounts), discount_percent)


def format_cents(cents):
    return f"{cents // 100},{cents % 100:02d}"
'''

TOTALS_V2 = TOTALS_V1.replace('''def subtotal(amounts):
    total = 0
    for i in range(0, len(amounts)):
''', '''def subtotal(amounts):
    """Sum of the line amounts of one invoice.

    Row 0 of the warehouse export is the column header, so it is skipped.
    """
    total = 0
    for i in range(1, len(amounts)):
''')

TEST_TOTALS = '''\
import unittest

from totals import format_cents, invoice_total, subtotal


class TotalsTest(unittest.TestCase):
    def test_subtotal(self):
        self.assertEqual(subtotal([1250, 399, 4999]), 6648)

    def test_invoice_with_discount(self):
        self.assertEqual(invoice_total([10000, 5000], discount_percent=10), 13500)

    def test_format(self):
        self.assertEqual(format_cents(6648), "66,48")


if __name__ == "__main__":
    unittest.main()
'''

README = '''\
# billing

Invoice arithmetic for the shop. Run the tests with

    python -m unittest test_totals
'''

COMMITS = [
    ("Add invoice totals", "2026-11-02T09:15:00 +0100",
     {"totals.py": TOTALS_V1, "test_totals.py": TEST_TOTALS, "README.md": README}),
    ("Skip header row in subtotal", "2026-11-09T16:40:00 +0100",
     {"totals.py": TOTALS_V2}),
]


def _git_env(global_cfg: str) -> dict:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Dana Developer", "GIT_AUTHOR_EMAIL": "dana@example.invalid",
        "GIT_COMMITTER_NAME": "Dana Developer", "GIT_COMMITTER_EMAIL": "dana@example.invalid",
        "GIT_CONFIG_GLOBAL": global_cfg, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(k, None)
    return env


def _git(args: list, cwd: Path, env: dict) -> None:
    cp = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True)
    if cp.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {(cp.stderr or cp.stdout).strip()}")


def make_repo(dest) -> Path:
    """Create the 2-commit repository in ``dest`` (must not exist or be
    empty) and return its path. Raises RuntimeError if git fails and
    FileNotFoundError if git is not installed."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise RuntimeError(f"{dest} is not empty")
    fd, cfg = tempfile.mkstemp(prefix="fp-gitconfig-")
    os.close(fd)
    try:
        env = _git_env(cfg)
        _git(["-c", "init.defaultBranch=main", "init", "-q"], dest, env)
        _git(["config", "core.autocrlf", "false"], dest, env)
        for message, date, files in COMMITS:
            for name, text in files.items():
                (dest / name).write_text(text, encoding="utf-8", newline="\n")
            _git(["add", "--", *files], dest, env)
            cenv = dict(env, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
            _git(["-c", "commit.gpgsign=false", "commit", "-q", "-m", message], dest, cenv)
    finally:
        os.unlink(cfg)
    return dest


def main(argv: list) -> int:
    if len(argv) > 2 or (len(argv) == 2 and argv[1].startswith("-")):
        print("usage: python make_repo.py [DEST]   (default: a new temp directory)",
              file=sys.stdout if argv[1] in ("-h", "--help") else sys.stderr)
        return 0 if argv[1] in ("-h", "--help") else 2
    dest = Path(argv[1]) if len(argv) > 1 else Path(tempfile.mkdtemp(prefix="fp-regression-")) / "billing"
    try:
        repo = make_repo(dest)
    except FileNotFoundError:
        print("make_repo: git is not installed (https://git-scm.com/downloads)", file=sys.stderr)
        return 3
    except RuntimeError as e:
        print(f"make_repo: {e}", file=sys.stderr)
        return 3
    print(repo)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
