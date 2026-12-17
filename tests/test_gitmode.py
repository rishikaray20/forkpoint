"""modes/gitmode.py (stage 7), SPEC 8.3.

A temp repository is built with fixed GIT_* names/dates and an isolated git
config. Commit 2 inserts 3 comment lines above the loop (a line shift) and
changes ``range(1, n+1)`` to ``range(1, n)``. Expected: the fork is the
EXTRA_ITERATION in A for the last iteration (i=n; the edited header pairs
through the SrcMap's Lmod key), no CONTROL from the shift, the origin is
CODE (asserted once causal chains exist), and the worktrees are removed
(``git worktree list`` has 1 entry). Skipped when git is absent.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from forkpoint import cli
from forkpoint.align.srcmap import SrcMap
from forkpoint.config import Options
from forkpoint.modes import gitmode
from forkpoint.modes.gitmode import GitError
from tests.support import TempDirMixin

HAVE_GIT = shutil.which("git") is not None

V1 = textwrap.dedent("""\
    import sys


    def total(n):
        t = 0
        for i in range(1, n+1):
            t += i
        return t


    def main():
        n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
        print("total", total(n))


    main()
    """)

V2 = V1.replace("    for i in range(1, n+1):\n",
                "    # sum the numbers\n    # from 1 to n\n    # (inclusive)\n    for i in range(1, n):\n")


def git_env(tmp: Path) -> dict:
    cfg = tmp / "gitconfig"
    cfg.write_text("", encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "forkpoint test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "forkpoint test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00 +0000", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00 +0000",
        "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1",
    })
    return env


def sh(args, cwd, env) -> str:
    cp = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True)
    if cp.returncode != 0:
        raise AssertionError(f"git {args} failed: {cp.stderr}")
    return cp.stdout.strip()


def make_repo(tmp: Path) -> Path:
    """repo/app/totals.py with two commits (V1, V2)."""
    env = git_env(tmp)
    repo = tmp / "repo"
    (repo / "app").mkdir(parents=True)
    sh(["init", "-q"], repo, env)
    sh(["config", "core.autocrlf", "false"], repo, env)
    (repo / "app" / "totals.py").write_bytes(V1.encode())
    sh(["add", "."], repo, env)
    sh(["commit", "-q", "-m", "one"], repo, env)
    (repo / "app" / "totals.py").write_bytes(V2.encode())
    sh(["commit", "-q", "-a", "-m", "two"], repo, env)
    return repo


def cli_run(*argv, cwd=None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    old = os.getcwd()
    try:
        if cwd is not None:
            os.chdir(cwd)
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


def worktrees(repo: Path) -> list:
    out = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(repo), capture_output=True,
                         text=True).stdout
    return [ln[len("worktree "):] for ln in out.splitlines() if ln.startswith("worktree ")]


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class TestGitMode(TempDirMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import tempfile

        cls.ctmp = Path(tempfile.mkdtemp(prefix="fp-tg-"))
        cls.repo = make_repo(cls.ctmp)
        cls.out = cls.ctmp / "out"
        # run from a subdirectory of the repo: cwd mapping onto the worktrees
        cls.result = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "80", "--keep-traces",
                             "--out", str(cls.out), "--", sys.executable, "totals.py", cwd=cls.repo / "app")
        cls.report = None
        p = cls.out / "report.fpdiff.json"
        if p.is_file():
            cls.report = json.loads(p.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        gitmode.rmtree(cls.ctmp)
        super().tearDownClass()

    def test_exit_and_terminal(self):
        code, out, err = self.result
        self.assertEqual(code, 1, err)
        self.assertIn("forkpoint · git", out)
        self.assertIn("EXTRA ITERATION", out)
        self.assertIn("HEAD~1", out)

    def test_fork_is_extra_iteration_in_a(self):
        rep = self.report
        self.assertIsNotNone(rep, self.result[2])
        self.assertEqual(rep["mode"], "git")
        fork = rep["summary"]["fork"]
        self.assertEqual(fork["kind"], "EXTRA_ITERATION")
        self.assertEqual(fork["side"], "a")
        div = next(d for d in rep["divergences"] if d["id"] == fork["id"])
        self.assertEqual(div["detail"]["header"], 6)
        self.assertEqual(div["detail"]["index"], 3)
        self.assertEqual(div["detail"]["header_value"], "i=3")  # the last iteration, i = n
        self.assertEqual((fork["a"]["file"], fork["a"]["line"]), ("app/totals.py", 6))
        # B is reported inside its own (shifted) loop: header 9, body 10
        self.assertIn(fork["b"]["line"], (9, 10))
        sm = SrcMap.build({"totals.py": (V1, V2)})
        self.assertEqual(sm.modified_pair("totals.py", "a", 6), 9)
        self.assertEqual(rep["summary"]["counts"].get("EXTRA_ITERATION"), 1)

    def test_no_spurious_control(self):
        kinds = [d["kind"] for d in self.report["divergences"]]
        self.assertNotIn("CONTROL", kinds)
        self.assertNotIn("EXTRA_CALL", kinds)
        self.assertNotIn("MISSING_CALL", kinds)
        self.assertEqual(self.report["summary"]["regions"], 1)

    def test_origin_is_code_when_chains_exist(self):
        rep = self.report
        self.assertTrue(rep["chains"])
        root = rep["summary"]["root"]
        self.assertEqual(root["origin"], "CODE")
        self.assertIn("range(1, n+1)", json.dumps(root["detail"]))
        self.assertIn("range(1, n)", json.dumps(root["detail"]))

    def test_runs_and_files(self):
        rep = self.report
        a, b = rep["runs"]["A"], rep["runs"]["B"]
        self.assertEqual((a["label"], b["label"]), ("HEAD~1", "HEAD"))
        env = git_env(self.ctmp)
        self.assertEqual(a["git"]["sha"], sh(["rev-parse", "HEAD~1"], self.repo, env))
        self.assertEqual(b["git"]["sha"], sh(["rev-parse", "HEAD"], self.repo, env))
        self.assertEqual((a["git"]["rev"], b["git"]["rev"]), ("HEAD~1", "HEAD"))
        self.assertEqual((a["exit"], b["exit"]), (0, 0))
        self.assertEqual((a["seed"], b["seed"]), ("0", "0"))
        # cwd mapping: the child ran in <worktree>/app
        self.assertTrue(a["cwd"].endswith("/a/app"), a["cwd"])
        self.assertTrue(b["cwd"].endswith("/b/app"), b["cwd"])
        files = rep["files"]["app/totals.py"]
        self.assertEqual(files["A"].replace("\r\n", "\n"), V1)
        self.assertEqual(files["B"].replace("\r\n", "\n"), V2)

    def test_keep_traces_and_sources_json(self):
        rep = self.report
        self.assertEqual((rep["runs"]["A"]["trace"], rep["runs"]["B"]["trace"]), ("a.fptrace", "b.fptrace"))
        self.assertTrue((self.out / "a.fptrace").is_file())
        self.assertTrue((self.out / "b.fptrace").is_file())
        sources = json.loads((self.out / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(list(sources), ["app/totals.py"])
        self.assertEqual(sources["app/totals.py"]["A"].replace("\r\n", "\n"), V1)
        self.assertEqual(sources["app/totals.py"]["B"].replace("\r\n", "\n"), V2)
        sm = SrcMap.build({f: (v["A"], v["B"]) for f, v in sources.items()})
        self.assertEqual(sm.line_key("b", "app/totals.py", 9), ("Lmod", "app/totals.py", 6))

    def test_worktrees_removed(self):
        self.assertEqual(len(worktrees(self.repo)), 1, worktrees(self.repo))
        for side in ("A", "B"):
            self.assertFalse(Path(self.report["runs"][side]["git"]["worktree"]).exists())
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["a.fptrace", "b.fptrace", "report.fpdiff.json", "report.html", "sources.json"])

    def test_repo_option_from_outside(self):
        out = self.tmp / "out2"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--json", "--repo", str(self.repo),
                                    "--out", str(out), "--", sys.executable, "app/totals.py", "4")
        self.assertEqual(code, 1, err)
        rep = json.loads(stdout)
        self.assertEqual(rep["mode"], "git")
        div = next(d for d in rep["divergences"] if d["id"] == rep["summary"]["fork"]["id"])
        self.assertEqual(div["detail"]["header_value"], "i=4")
        self.assertEqual(rep["summary"]["fork"]["a"]["file"], "app/totals.py")  # root = worktree root
        self.assertEqual(len(worktrees(self.repo)), 1)

    def test_same_revision_no_divergence(self):
        code, out, err = cli_run("git", "HEAD", "HEAD", "--no-open", "-q", "--repo", str(self.repo),
                                 "--root", str(self.repo / "app"), "--out", str(self.tmp / "o"), "--",
                                 sys.executable, "app/totals.py")
        self.assertEqual(code, 0, err)
        rep = json.loads((self.tmp / "o" / "report.fpdiff.json").read_text(encoding="utf-8"))
        self.assertEqual(rep["divergences"], [])
        self.assertEqual(rep["summary"]["fork"], None)

    def test_keep_worktrees(self):
        code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--keep-worktrees", "--repo",
                                 str(self.repo), "--out", str(self.tmp / "o"), "--", sys.executable,
                                 "app/totals.py")
        try:
            self.assertEqual(code, 1, err)
            self.assertIn("kept worktree", err)
            kept = worktrees(self.repo)
            self.assertEqual(len(kept), 3)
            for p in kept[1:]:
                self.assertTrue((Path(p) / "app" / "totals.py").is_file())
        finally:
            for p in worktrees(self.repo)[1:]:
                subprocess.run(["git", "worktree", "remove", "--force", p], cwd=str(self.repo),
                               capture_output=True)
                gitmode.rmtree(Path(p).parent)
        self.assertEqual(len(worktrees(self.repo)), 1)

    def test_cleanup_on_error_and_ctrl_c(self):
        for exc, want in ((RuntimeError("boom"), 3), (KeyboardInterrupt(), 130)):
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch("forkpoint.pipeline.analyze", side_effect=exc):
                code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--repo", str(self.repo),
                                         "--out", str(self.tmp / "o"), "--", sys.executable, "app/totals.py")
                self.assertEqual(code, want, err)
                self.assertEqual(len(worktrees(self.repo)), 1)

    def test_unknown_revision(self):
        code, out, err = cli_run("git", "HEAD~1", "no-such-rev", "--no-open", "--repo", str(self.repo),
                                 "--out", str(self.tmp / "o"), "--", sys.executable, "app/totals.py")
        self.assertEqual(code, 2)
        self.assertIn("unknown revision 'no-such-rev'", err)
        self.assertEqual(len(worktrees(self.repo)), 1)
        self.assertFalse((self.tmp / "o").exists())

    def test_root_outside_repo(self):
        code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--repo", str(self.repo),
                                 "--root", str(self.tmp), "--out", str(self.tmp / "o"), "--",
                                 sys.executable, "app/totals.py")
        self.assertEqual(code, 2)
        self.assertIn("outside the repository", err)
        self.assertEqual(len(worktrees(self.repo)), 1)

    def test_recording_failure(self):
        code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--repo", str(self.repo),
                                 "--out", str(self.tmp / "o"), "--", str(self.tmp / "no-such-program.exe"))
        self.assertEqual(code, 3)
        self.assertIn("0 processes recorded", err)
        self.assertEqual(len(worktrees(self.repo)), 1)

    def test_find_repo(self):
        self.assertEqual(os.path.normcase(str(gitmode.find_repo(self.repo / "app"))),
                         os.path.normcase(os.path.realpath(str(self.repo))))
        with self.assertRaises(GitError) as cm:
            gitmode.find_repo(self.tmp)
        self.assertEqual(cm.exception.exit_code, 2)
        self.assertIn("not a git repository", str(cm.exception))

    def test_bare_repo_refused(self):
        env = git_env(self.tmp)
        bare = self.tmp / "bare.git"
        sh(["clone", "-q", "--bare", str(self.repo), str(bare)], self.tmp, env)
        with self.assertRaises(GitError) as cm:
            gitmode.find_repo(bare)
        self.assertEqual(cm.exception.exit_code, 2)
        code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--repo", str(bare), "--",
                                 sys.executable, "app/totals.py")
        self.assertEqual(code, 2)
        self.assertIn("bare repository", err)

    def test_git_helper_errors(self):
        with self.assertRaises(GitError) as cm:
            gitmode.git(["no-such-subcommand"], self.repo)
        self.assertEqual(cm.exception.exit_code, 3)
        self.assertEqual(gitmode.git(["no-such-subcommand"], self.repo, check=False), "")
        self.assertEqual(len(gitmode.git(["rev-parse", "HEAD"], self.repo)), 40)


class TestWithoutGit(TempDirMixin, unittest.TestCase):
    def test_git_missing_hint(self):
        with mock.patch("forkpoint.modes.gitmode.subprocess.run", side_effect=FileNotFoundError("git")):
            with self.assertRaises(GitError) as cm:
                gitmode.git(["status"], self.tmp)
            self.assertEqual(cm.exception.exit_code, 3)
            self.assertIn("needs git on PATH", str(cm.exception))
            code, out, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--repo", str(self.tmp), "--",
                                     sys.executable, "x.py")
        self.assertEqual(code, 3)
        self.assertIn("forkpoint git needs git on PATH", err)

    def test_missing_repo_dir(self):
        code, out, err = cli_run("git", "A", "B", "--no-open", "--repo", str(self.tmp / "nope"), "--",
                                 sys.executable, "x.py")
        self.assertEqual(code, 2)
        self.assertIn("no such directory", err)

    def test_missing_command(self):
        code, out, err = cli_run("git", "A", "B")
        self.assertEqual(code, 2)

    def test_same_or_inside(self):
        base = Path(os.path.realpath(str(self.tmp)))
        self.assertEqual(gitmode._same_or_inside(base / "x" / "y", base), Path("x") / "y")
        self.assertEqual(gitmode._same_or_inside(base, base), Path())
        self.assertIsNone(gitmode._same_or_inside(base.parent, base))
        self.assertIsNone(gitmode._same_or_inside(base.parent / (base.name + "2"), base))
        if os.name == "nt":
            upper = Path(str(base / "Sub").upper())
            self.assertEqual(str(gitmode._same_or_inside(upper, base)).lower(), "sub")

    def test_rebase_args(self):
        repo = Path(os.path.realpath(str(self.tmp)))
        (repo / "tool.py").write_text("", encoding="utf-8")
        wt = repo / "wt"
        out = gitmode._rebase_args(["python", str(repo / "tool.py"), "-x", "rel.py", str(repo.parent)], repo, wt)
        self.assertEqual(out, ["python", str(wt / "tool.py"), "-x", "rel.py", str(repo.parent)])

    def test_side_paths(self):
        repo = Path(os.path.realpath(str(self.tmp)))
        wt = gitmode.Worktree("HEAD", "0" * 40, repo / "wt")
        (wt.path / "app").mkdir(parents=True)
        cwd, root = gitmode._side_paths(Options(), repo, repo / "app", wt)
        self.assertEqual((cwd, root), (wt.path / "app", wt.path))
        # a cwd that does not exist at the revision falls back to the worktree root
        cwd, root = gitmode._side_paths(Options(root="app"), repo, repo / "gone", wt)
        self.assertEqual(cwd, wt.path)
        self.assertEqual(root, wt.path / "gone" / "app")
        with self.assertRaises(GitError):
            gitmode._side_paths(Options(root=str(repo.parent)), repo, repo, wt)

    def test_rmtree_read_only(self):
        d = self.tmp / "ro"
        (d / "sub").mkdir(parents=True)
        f = d / "sub" / "obj"
        f.write_text("x", encoding="utf-8")
        os.chmod(f, stat.S_IREAD)
        gitmode.rmtree(d)
        self.assertFalse(d.exists())
        gitmode.rmtree(d)  # missing: no error

    def test_remove_worktree_never_raises(self):
        wt = gitmode.Worktree("HEAD", "0" * 40, self.tmp / "not-a-worktree")
        (wt.path).mkdir()
        err = io.StringIO()
        with redirect_stderr(err):
            gitmode.remove_worktree(self.tmp, wt)  # not a repo: git fails, dir is still deleted
        self.assertFalse(wt.path.exists())


if __name__ == "__main__":
    unittest.main()
