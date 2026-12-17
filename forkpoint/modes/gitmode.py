"""Git mode: run one command at two revisions and diff. SPEC 6.

FROZEN INTERFACE.

``forkpoint git REV_A REV_B [--repo DIR] [--keep-worktrees] -- CMD…``

1. repo = --repo or the git toplevel of the cwd (``git rev-parse
   --show-toplevel``); refuse bare repos (``git rev-parse
   --is-bare-repository`` == 'true') with exit 2; if ``git`` is not on PATH
   print a hint ("forkpoint git needs git on PATH") and exit 3.
2. tmp = tempfile.mkdtemp(prefix="fp-"); ``git worktree add --detach
   <tmp>/a REV_A`` and ``<tmp>/b REV_B`` (sha via ``git rev-parse REV^{commit}``).
3. For each side: cwd = worktree / relpath(cwd, repo) (falls back to the
   worktree root if that dir does not exist at the revision); root =
   ``--root`` made relative to the repo and re-based onto the worktree, else
   the worktree root. record_run with PYTHONHASHSEED=0 (unless set by the
   user / --vary-hashseed), run_index 1 (A) / 2 (B).
4. Read both primary traces; set ``trace.source_root`` to the worktree root
   so sources resolve while the worktree exists; build the SrcMap
   (align.srcmap.SrcMap.build) for every user file recorded in either trace
   ({file: (text at A or None, text at B or None)}).
5. pipeline.analyze(mode='git', srcmap=...) with RunInfo.git =
   {"rev": REV, "sha": sha, "worktree": path}; report.files gets both
   revisions' texts. pipeline.maybe_explain, then pipeline.emit.
   With --keep-traces ALSO write ``<out>/sources.json`` =
   {file: {"A": text|null, "B": text|null}} -- exactly the input given to
   SrcMap.build (every user file recorded in either trace) -- so ``forkpoint
   view --serve`` can rebuild the SrcMap and both revisions' sources after
   the worktrees are gone (report/server.py).
6. finally: ``git worktree remove --force`` both (unless --keep-worktrees),
   then ``git worktree prune``; rmtree tmp. Must also run on exceptions and
   Ctrl-C. On Windows use '/'-normalized paths for comparison and retry
   rmtree with an onerror chmod handler (read-only .git files).

Implementation notes:

* Errors are reported as ``forkpoint git: <message>`` on stderr and the
  GitError's exit code is returned (2: not a repository, bare repository,
  unknown revision, --repo/--root outside the repository; 3: git missing or
  a git command failed). A recording failure returns 3.
* Command arguments that are absolute paths inside the repository are
  re-based onto each worktree (``python C:/repo/tool.py`` runs the
  revision's ``tool.py``, not the checkout's).
* The sources are read once while the worktrees exist and pinned with
  ``Trace.preload_sources``, so analysis and report building never depend
  on the worktrees still being there.
* With --keep-worktrees the worktrees stay registered in the repository
  (``git worktree list``) and their paths are printed; remove them with
  ``git worktree remove --force <path>``.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from forkpoint.config import EXIT_RUN_FAILED, EXIT_USAGE, Options
from forkpoint.pipeline import _err, _info

GIT_MISSING_HINT = ("forkpoint git needs git on PATH: install Git (https://git-scm.com/downloads) "
                    "and check with `forkpoint doctor`")


class GitError(Exception):
    """git failed or is unavailable. ``exit_code`` 2 (usage, e.g. bare repo /
    bad rev) or 3 (git missing / worktree failure)."""

    def __init__(self, message: str, exit_code: int = 3) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class Worktree:
    rev: str  # as given by the user
    sha: str  # full commit sha
    path: Path  # worktree directory


# ------------------------------------------------------------------ helpers
def _run_git(args: list, cwd) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"  # never block on a credential prompt
    try:
        return subprocess.run(["git", *[str(a) for a in args]], cwd=str(cwd), env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise GitError(GIT_MISSING_HINT, 3) from None
    except NotADirectoryError:
        raise GitError(f"not a directory: {cwd}", EXIT_USAGE) from None
    except OSError as e:
        raise GitError(f"cannot run git: {e}", 3) from None


def _git_message(cp: subprocess.CompletedProcess) -> str:
    lines = [ln.strip() for ln in (cp.stderr or cp.stdout or "").splitlines() if ln.strip()]
    # git prints "fatal: ..." / "error: ..." last; keep that line
    for ln in reversed(lines):
        if ln.startswith(("fatal:", "error:")):
            return ln
    return lines[-1] if lines else f"exit status {cp.returncode}"


def git(args: list[str], cwd: Path | str, *, check: bool = True) -> str:
    """Run ``git <args>`` (list args, no shell) in cwd; return stdout
    stripped. Raises GitError(exit 3) if git is missing, GitError on
    non-zero exit when check."""
    cp = _run_git(args, cwd)
    if check and cp.returncode != 0:
        raise GitError(f"git {' '.join(str(a) for a in args)} failed: {_git_message(cp)}", 3)
    return (cp.stdout or "").strip()


def _real(p) -> Path:
    return Path(os.path.realpath(str(p)))


def _same_or_inside(path: Path, base: Path) -> Optional[Path]:
    """``path`` relative to ``base`` (both real paths; compared
    case-insensitively on Windows), or None when it is outside."""
    try:
        rel = os.path.relpath(os.path.normcase(str(path)), os.path.normcase(str(base)))
    except ValueError:  # different drives
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    if rel == os.curdir:
        return Path()
    n = len(Path(rel).parts)
    return Path(*Path(str(path)).parts[-n:])  # keep the path's own spelling


def find_repo(start: Path | str) -> Path:
    """Toplevel of the repository containing ``start`` (GitError if none or bare)."""
    start = Path(start)
    if not start.is_dir():
        raise GitError(f"not a directory: {start}", EXIT_USAGE)
    cp = _run_git(["rev-parse", "--is-bare-repository"], start)
    if cp.returncode != 0:
        raise GitError(f"not a git repository: {start} ({_git_message(cp)}); "
                       "run inside a repository or pass --repo DIR", EXIT_USAGE)
    if cp.stdout.strip() == "true":
        raise GitError(f"{start} is a bare repository; forkpoint git needs a repository with a working tree "
                       "(clone it, or pass --repo with a non-bare clone)", EXIT_USAGE)
    cp = _run_git(["rev-parse", "--show-toplevel"], start)
    top = cp.stdout.strip()
    if cp.returncode != 0 or not top:
        raise GitError(f"{start} is not inside a git working tree ({_git_message(cp)})", EXIT_USAGE)
    return _real(top)


def add_worktree(repo: Path, rev: str, dest: Path) -> Worktree:
    """``git worktree add --detach <dest> <sha of rev>``. GitError exit 2 when
    ``rev`` is not a commit, exit 3 when the worktree cannot be created."""
    cp = _run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], repo)
    sha = cp.stdout.strip()
    if cp.returncode != 0 or not sha:
        raise GitError(f"unknown revision {rev!r}: not a commit in {repo}", EXIT_USAGE)
    dest = Path(dest)
    git(["worktree", "add", "--detach", "--quiet", dest.as_posix(), sha], repo)
    return Worktree(rev=rev, sha=sha, path=dest)


def _chmod_retry(func, path, exc_info=None) -> None:
    """rmtree error handler: make the path writable (read-only git objects on
    Windows) and its directory writable (POSIX: removing an entry needs write
    permission on the directory that holds it), then retry once."""
    try:
        parent = os.path.dirname(os.fspath(path))
        if parent and os.name != "nt":
            os.chmod(parent, stat.S_IRWXU)
        os.chmod(path, stat.S_IRWXU if os.path.isdir(path) else stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except Exception:
        pass


def rmtree(path) -> None:
    """Best-effort recursive delete that copes with read-only files."""
    p = Path(path)
    if not p.exists():
        return
    try:
        shutil.rmtree(p, onexc=_chmod_retry)
    except Exception:
        shutil.rmtree(p, ignore_errors=True)


def remove_worktree(repo: Path, wt: Worktree) -> None:
    """Remove a worktree; never raises (best effort, logs to stderr)."""
    try:
        cp = _run_git(["worktree", "remove", "--force", Path(wt.path).as_posix()], repo)
        ok = cp.returncode == 0
        msg = "" if ok else _git_message(cp)
    except GitError as e:
        ok, msg = False, str(e)
    except Exception as e:  # never raise from cleanup
        ok, msg = False, f"{type(e).__name__}: {e}"
    if Path(wt.path).exists():
        rmtree(wt.path)
    if not ok and Path(wt.path).exists():
        _err(f"forkpoint git: could not remove worktree {wt.path}: {msg} "
             f"(remove it with `git worktree remove --force` and `git worktree prune`)")


def _rebase_args(cmd: list, repo: Path, wt_root: Path) -> list:
    """Re-base command arguments that are absolute paths inside the repo."""
    out = []
    for a in cmd:
        s = str(a)
        if os.path.isabs(s) and os.path.exists(s):
            rel = _same_or_inside(_real(s), repo)
            if rel is not None:
                out.append(str(wt_root / rel))
                continue
        out.append(s)
    return out


def _side_paths(options: Options, repo: Path, cwd: Path, wt: Worktree) -> tuple[Path, Path]:
    """(child cwd, project root) for one worktree (module docstring, step 3)."""
    rel = _same_or_inside(cwd, repo)
    wcwd = wt.path / rel if rel is not None else wt.path
    if not wcwd.is_dir():
        wcwd = wt.path
    if options.root:
        root_abs = Path(options.root)
        if not root_abs.is_absolute():
            root_abs = cwd / root_abs
        rrel = _same_or_inside(_real(root_abs), repo)
        if rrel is None:
            raise GitError(f"--root {options.root} is outside the repository {repo}", EXIT_USAGE)
        root = wt.path / rrel
    else:
        root = wt.path
    return wcwd, root


def _git_info(wt: Worktree) -> dict:
    return {"rev": wt.rev, "sha": wt.sha, "worktree": str(wt.path).replace("\\", "/")}


def file_renames(repo: Path, wt_a: "Worktree", wt_b: "Worktree", ta, tb, root_a: Path) -> dict:
    """{A file: B file} for recorded user files that have another name in B
    (D47): the renames git reports between the two commits (``git diff -M``,
    paths made relative to the project root), else files recorded on one
    side only that are clearly the same file (``srcmap.paired_files``: >= 50 %
    equal lines, mutual best match). A pure ``git mv`` then aligns like an
    unchanged file and only edited lines are CODE differences."""
    from forkpoint.align.srcmap import paired_files

    rec_a = {f for f in ta.files() if f and not f.startswith("<")}
    rec_b = {f for f in tb.files() if f and not f.startswith("<")}
    only_a, only_b = rec_a - rec_b, rec_b - rec_a
    if not only_a or not only_b:
        return {}
    out: dict = {}
    try:
        cp = _run_git(["diff", "-M", "--name-status", "-z", "--no-color", wt_a.sha, wt_b.sha], repo)
        parts = cp.stdout.split("\0") if cp.returncode == 0 else []
    except GitError:
        parts = []
    rel = _same_or_inside(root_a, wt_a.path)
    prefix = "" if rel is None or str(rel) in ("", ".") else str(rel).replace("\\", "/").rstrip("/") + "/"
    i = 0
    while i < len(parts):
        st = parts[i]
        if st.startswith(("R", "C")) and i + 2 < len(parts):
            old, new = parts[i + 1], parts[i + 2]
            i += 3
            if st.startswith("R") and old.startswith(prefix) and new.startswith(prefix):
                fa, fb = old[len(prefix):], new[len(prefix):]
                if fa in only_a and fb in only_b:
                    out[fa] = fb
            continue
        i += 2 if st else 1
    for fa, fb in paired_files(ta, tb).items():
        if fa not in out and fb not in out.values() and fa in only_a and fb in only_b:
            out[fa] = fb
    return out


def rename_masks(renames: dict) -> list:
    """``--mask-re`` patterns that make the module names of renamed files
    compare equal (D47): a dotted name (``tests.test_store``) as a whole
    word, a top-level name (``helpers``) only where it names the module (a
    quoted module repr, ``helpers.py``, ``helpers.Class``)."""
    import re

    out = []
    for fa, fb in sorted(renames.items()):
        names = []
        for f in (fa, fb):
            if not f.endswith(".py"):
                continue
            mod = f[:-3].replace("\\", "/").strip("/").replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[:-len(".__init__")]
            if mod:
                names.append(mod)
        if len(names) != 2 or names[0] == names[1]:
            continue
        alts = []
        for m in names:
            e = re.escape(m)
            if "." in m:
                alts.append(r"(?<![\w.])" + e + r"(?![\w])")
            else:
                alts.append(r"(?<=')" + e + r"(?=')|(?<![\w.])" + e + r"(?=\.py\b|\.[A-Z])")
        out.append("|".join(alts))
    return out


def merge_renames(sources: dict, renames: dict) -> dict:
    """``sources`` ({file: (A text, B text)}) with each renamed pair keyed by
    its A name: (A's text, B's text of the new name); the B-only entry is
    dropped (``SrcMap.build(sources, renames)`` looks it up by either name)."""
    if not renames:
        return sources
    out = dict(sources)
    for fa, fb in renames.items():
        ta = (sources.get(fa) or (None, None))[0]
        tb = (sources.get(fb) or (None, None))[1]
        out.pop(fb, None)
        out[fa] = (ta, tb)
    return out


def _user_files(*traces) -> list:
    files = set()
    for t in traces:
        files.update(f for f in t.files() if f and not f.startswith("<"))
    return sorted(files)


# --------------------------------------------------------------------- main
def main(rev_a: str, rev_b: str, cmd: list[str], options: Options) -> int:
    """Entry point used by cli.py. Exit codes per SPEC 6."""
    try:
        return _main(rev_a, rev_b, list(cmd), options)
    except GitError as e:
        _err(f"forkpoint git: {e}")
        return e.exit_code


def _main(rev_a: str, rev_b: str, cmd: list, options: Options) -> int:
    from forkpoint import pipeline
    from forkpoint.align.srcmap import SrcMap
    from forkpoint.modes.runner import RecordingError, record_run, select_process
    from forkpoint.tracefile.reader import read_trace

    if not cmd:
        _err("forkpoint git: missing command (usage: forkpoint git REV_A REV_B -- CMD ...)")
        return EXIT_USAGE
    cwd = _real(Path.cwd())
    if options.repo:
        start = Path(options.repo)
        if not start.is_absolute():
            start = cwd / start
        if not start.is_dir():
            raise GitError(f"--repo {options.repo}: no such directory", EXIT_USAGE)
    else:
        start = cwd
    repo = find_repo(start)
    # resolve both revisions before creating anything (fast usage errors)
    for rev in (rev_a, rev_b):
        cp = _run_git(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], repo)
        if cp.returncode != 0 or not cp.stdout.strip():
            raise GitError(f"unknown revision {rev!r}: not a commit in {repo}", EXIT_USAGE)

    env_extra: dict = {}
    if not options.vary_hashseed and "PYTHONHASHSEED" not in os.environ:
        env_extra["PYTHONHASHSEED"] = "0"
    tmp = pipeline.make_temp_dir("git-")
    worktrees: list[Worktree] = []
    try:
        for rev, sub in ((rev_a, "a"), (rev_b, "b")):
            worktrees.append(add_worktree(repo, rev, tmp / sub))
        wt_a, wt_b = worktrees
        _info(options, f"forkpoint git: A = {rev_a} ({wt_a.sha[:10]}), B = {rev_b} ({wt_b.sha[:10]})"
                       f" in {repo}")
        results, procs, traces = [], [], []
        for wt, idx, label in ((wt_a, 1, "A"), (wt_b, 2, "B")):
            wcwd, root = _side_paths(options, repo, cwd, wt)
            wcmd = _rebase_args(cmd, repo, wt.path)
            if options.verbose:
                _info(options, f"  {label}: cwd {wcwd}  root {root}")
            results.append(record_run(wcmd, options, tmp / f"run-{label.lower()}", run_index=idx, label=label,
                                      env_extra=env_extra, cwd=wcwd, root=str(root)))
        pipeline.warn_runs(options, *results)
        try:
            procs = [select_process(r, options.process) for r in results]
        except RecordingError as e:
            _err(f"forkpoint: {e}")
            return EXIT_RUN_FAILED
        for r, p in zip(results, procs):
            t = read_trace(p.path)
            t.source_root = str(r.root)
            traces.append(t)
        ta, tb = traces
        if pipeline.nothing_recorded("git", [(rev_a, results[0], ta), (rev_b, results[1], tb)]):
            return EXIT_RUN_FAILED
        files = _user_files(ta, tb)
        sources = {f: (ta.source_text(f), tb.source_text(f)) for f in files}
        # pin the texts: analysis never needs the worktrees after this point
        ta.preload_sources({f: s[0] for f, s in sources.items()})
        tb.preload_sources({f: s[1] for f, s in sources.items()})
        renames = file_renames(repo, wt_a, wt_b, ta, tb, _side_paths(options, repo, cwd, wt_a)[1])
        sources = merge_renames(sources, renames)
        srcmap = SrcMap.build(sources, renames)

        info_a = pipeline.run_info_from(results[0], procs[0], ta, rev_a, git=_git_info(wt_a))
        info_b = pipeline.run_info_from(results[1], procs[1], tb, rev_b, git=_git_info(wt_b))
        out_dir = options.out_dir("git")
        if options.keep_traces:
            info_a.trace = pipeline._keep_trace(procs[0], out_dir, "a")
            info_b.trace = pipeline._keep_trace(procs[1], out_dir, "b")
            with open(out_dir / "sources.json", "w", encoding="utf-8", newline="\n") as fh:
                json.dump({f: ({"A": s[0], "B": s[1], "b_file": renames[f]} if f in renames
                               else {"A": s[0], "B": s[1]}) for f, s in sources.items()}, fh,
                          ensure_ascii=False, separators=(",", ":"))
        aopts = options
        extra = rename_masks(renames)
        if extra:
            import dataclasses

            # the module names of a renamed file (``tests.test_store`` -> ``tests.test_inventory``) show
            # up in class / instance / module reprs and test ids: compare them as equal
            aopts = dataclasses.replace(options, mask_re=list(options.mask_re or []) + extra)
        report = pipeline.analyze(ta, tb, mode="git", options=aopts, run_a=info_a, run_b=info_b,
                                  srcmap=srcmap)
        pipeline.add_empty_run_warnings(report, [(rev_a, results[0], ta), (rev_b, results[1], tb)])
        pipeline.maybe_explain(report, options)
        return pipeline.emit(report, options, out_dir)
    finally:
        _cleanup(repo, tmp, worktrees, options)


def _cleanup(repo: Path, tmp: Path, worktrees: list, options: Options) -> None:
    """Remove the worktrees (unless --keep-worktrees), prune, delete tmp.
    Never raises; a second Ctrl-C during cleanup is ignored until done."""
    try:
        if options.keep_worktrees:
            for wt in worktrees:
                _info(options, f"forkpoint git: kept worktree {wt.rev} at {wt.path}")
            for name in ("run-a", "run-b"):
                rmtree(tmp / name)
            return
        for wt in reversed(worktrees):
            remove_worktree(repo, wt)
        try:
            _run_git(["worktree", "prune"], repo)
        except Exception:
            pass
        rmtree(tmp)
    except KeyboardInterrupt:  # finish the cleanup that matters most, then stop
        if not options.keep_worktrees:
            for wt in worktrees:
                rmtree(wt.path)
            try:
                _run_git(["worktree", "prune"], repo)
            except Exception:
                pass
        raise
