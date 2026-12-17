"""``forkpoint demo [flaky|race|invoice|git|all]``. SPEC 6, 8.4.

FROZEN INTERFACE.

Runs the bundled examples end to end, offline:
  flaky    forkpoint flaky -n 30 -- python examples/dedupe/run_report.py
  race     forkpoint flaky -n 30 -- python examples/race_cache/race_cache.py
  invoice  forkpoint run "python examples/invoice/invoice.py data/ok.csv"
                         "python examples/invoice/invoice.py data/bad.csv"
           (cwd examples/invoice)
  git      builds a temp 2-commit repo with examples/regression/make_repo.py,
           then forkpoint git HEAD~1 HEAD -- python -m unittest test_totals
  all      all four; writes 4 reports.

Examples are located relative to the repository (``EXAMPLES_DIR``: the
``examples`` directory next to the ``forkpoint`` package; when installed as
a wheel the demo looks in ``sys.prefix/share/forkpoint/examples``). When the
examples lie inside a library directory (the wheel case: the recorder never
records code under sys.prefix / site-packages), they are copied to a
temporary directory first and the demos run from that copy.

Out dirs: base = options.out_dir('demo'); each demo runs with
``dataclasses.replace(options, out=str(base / <name>))`` (Options is a
dataclass; never mutate the caller's object), so ``all`` writes
``<base>/flaky``, ``<base>/race``, ``<base>/invoice``, ``<base>/git``.
The reports carry the mode of the command each demo drives ('flaky',
'run', 'git'); the report mode 'demo' is never produced.

Determinism: every demo must reach its divergence on every machine within
the default run count. In particular ``race`` must not depend on real
thread scheduling: the example derives its "bad interleaving" from
FORKPOINT_RUN_INDEX (e.g. a forced yield / sleep(0) on even run indexes
only), so run 1 passes and run 2 fails deterministically while the code
still reads as a race. (``dedupe`` relies on PYTHONHASHSEED, which flaky
mode varies deterministically via seed_for(i).)

Returns 1 when divergences were found in at least one demo (expected), 0
otherwise, 3 on run failure, 2 for an unknown demo name.

Implementation notes:

* Each demo runs with the example directory as the working directory (the
  process cwd is restored afterwards), so file names in the reports are
  short (``dedupe.py``, ``data/bad.csv``) and the printed "Reproduce" line
  works when run from that directory. ``--root`` is ignored (the example
  directory, or the worktree in git mode, is the project root).
* ``flaky`` ignores a PYTHONHASHSEED set in the user's environment (with a
  note): the dedupe bug only shows with varying hash seeds.
* ``git`` is skipped with a note when git is not on PATH while running
  ``all`` (exit code of the other demos); ``forkpoint demo git`` alone then
  returns 3.
* The children run with PYTHONDONTWRITEBYTECODE=1, so no ``__pycache__``
  is written into ``examples/`` (which may be read-only when installed).
* Before each demo a header names the example and the equivalent
  command; after ``all`` a summary lists the four reports.
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

from forkpoint.config import EXIT_OK, EXIT_RUN_FAILED, EXIT_USAGE, Options
from forkpoint.pipeline import _err

DEMOS = ("flaky", "race", "invoice", "git")
EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"

#: name -> (example dir, one-line story, equivalent command shown to the user)
_ABOUT = {
    "flaky": ("dedupe", "a nightly CRM roll-up that fails on some nights, with the same input",
              "forkpoint flaky -n {runs} -- python run_report.py"),
    "race": ("race_cache", "a checkout that sometimes charges a different amount than it quoted",
             "forkpoint flaky -n {runs} -- python race_cache.py"),
    "invoice": ("invoice", "the same invoice script on a good and a bad CSV export",
                'forkpoint run "python invoice.py data/ok.csv" "python invoice.py data/bad.csv"'),
    "git": ("regression", "a unit test that passed at HEAD~1 and fails at HEAD",
            "forkpoint git HEAD~1 HEAD -- python -m unittest test_totals"),
}


def examples_dir() -> Optional[Path]:
    """The bundled examples: next to the package (source checkout or
    editable install), else ``sys.prefix/share/forkpoint/examples``."""
    for cand in (EXAMPLES_DIR, Path(sys.prefix) / "share" / "forkpoint" / "examples"):
        if (cand / "dedupe" / "run_report.py").is_file():
            return cand
    return None


def _inside_library(path: Path) -> bool:
    """True when the recorder would treat files under ``path`` as library
    code (stdlib, site-packages, a venv / sys.prefix directory): the
    examples installed by a wheel under ``sys.prefix/share`` are such a
    place, so nothing in them would be recorded."""
    from forkpoint.record import filters

    p = filters._canon(str(path))
    parts = p.replace("\\", "/").split("/")
    if "site-packages" in parts or "dist-packages" in parts:
        return True
    return any(filters.CodeFilter._under(p, d) for d in filters.library_dirs())


@contextlib.contextmanager
def _recordable(ex: Path):
    """The examples dir to run from: ``ex`` itself, or a temporary copy when
    ``ex`` lies inside a library directory (non-editable install), so the
    recorder sees the examples as user code."""
    if not _inside_library(ex):
        yield ex
        return
    tmp = Path(tempfile.mkdtemp(prefix="fp-demo-ex-"))
    try:
        dst = tmp / "examples"
        shutil.copytree(ex, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".forkpoint"))
        yield dst
    finally:
        from forkpoint.modes.gitmode import rmtree

        rmtree(tmp)


@contextlib.contextmanager
def _chdir(path: Path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# ------------------------------------------------------------------ demos
@contextlib.contextmanager
def _without_env(name: str, why: str):
    old = os.environ.pop(name, None)
    if old is not None:
        _err(f"forkpoint demo: ignoring {name}={old} from your environment ({why})")
    try:
        yield
    finally:
        if old is not None:
            os.environ[name] = old


@contextlib.contextmanager
def _with_env(name: str, value: str):
    old = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old


def _demo_flaky(ex: Path, options: Options) -> int:
    from forkpoint.modes import flaky

    with _chdir(ex / "dedupe"), _without_env("PYTHONHASHSEED", "this demo needs a different hash seed per run"):
        return flaky.main(["python", "run_report.py"], options)


def _demo_race(ex: Path, options: Options) -> int:
    from forkpoint.modes import flaky

    with _chdir(ex / "race_cache"):
        return flaky.main(["python", "race_cache.py"], options)


def _demo_invoice(ex: Path, options: Options) -> int:
    from forkpoint.pipeline import run_mode

    with _chdir(ex / "invoice"):
        return run_mode(["python", "invoice.py", "data/ok.csv"], ["python", "invoice.py", "data/bad.csv"], options)


def _load_make_repo(ex: Path):
    spec = importlib.util.spec_from_file_location("forkpoint_demo_make_repo", ex / "regression" / "make_repo.py")
    if spec is None or spec.loader is None:
        raise FileNotFoundError(ex / "regression" / "make_repo.py")
    mod = importlib.util.module_from_spec(spec)
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # keep examples/ clean
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old
    return mod


def _demo_git(ex: Path, options: Options) -> int:
    from forkpoint.modes import gitmode

    if shutil.which("git") is None:
        _err(f"forkpoint demo git: {gitmode.GIT_MISSING_HINT}")
        return EXIT_RUN_FAILED
    tmp = Path(tempfile.mkdtemp(prefix="fp-demo-git-"))
    try:
        try:
            repo = _load_make_repo(ex).make_repo(tmp / "billing")
        except (OSError, RuntimeError) as e:
            _err(f"forkpoint demo git: could not build the demo repository: {e}")
            return EXIT_RUN_FAILED
        if not options.quiet and not options.json:
            _err(f"forkpoint demo git: built a 2-commit repository in {repo}")
        with _chdir(repo):
            return gitmode.main("HEAD~1", "HEAD", ["python", "-m", "unittest", "test_totals"],
                                dataclasses.replace(options, repo=str(repo)))
    finally:
        gitmode.rmtree(tmp)


_RUNNERS: dict[str, Callable[[Path, Options], int]] = {
    "flaky": _demo_flaky,
    "race": _demo_race,
    "invoice": _demo_invoice,
    "git": _demo_git,
}


# ------------------------------------------------------------------ output
def _banner(i: int, n: int, name: str, options: Options, unicode: bool) -> None:
    sub, story, cmd = _ABOUT[name]
    rule, dot = ("━━", "·") if unicode else ("==", "-")
    head = f"{rule} forkpoint demo {i}/{n} {dot} {name} {rule} examples/{sub}: {story}"
    sys.stdout.write(("\n" if i > 1 else "") + head + "\n")
    where = "in a temporary clone of examples/regression" if name == "git" else f"in examples/{sub}"
    sys.stdout.write(f"   $ {cmd.format(runs=options.runs)}    ({where})\n\n")
    sys.stdout.flush()


def _summary(results: list, unicode: bool) -> None:
    rule = "━━" if unicode else "=="
    sys.stdout.write(f"\n{rule} forkpoint demo: {len(results)} demo{'' if len(results) == 1 else 's'} {rule}\n")
    meaning = {0: "no divergence", 1: "divergence found", 2: "usage error", 3: "run failed", 130: "interrupted"}
    for name, code, report in results:
        where = str(report) if report is not None else "(no report)"
        sys.stdout.write(f"  {name:<8} exit {code}  {meaning.get(code, ''):<17} {where}\n")
    sys.stdout.flush()


def _report_path(out: Path) -> Optional[Path]:
    for name in ("report.html", "report.fpdiff.json"):
        if (out / name).is_file():
            return out / name
    return None


# ------------------------------------------------------------------ main
def main(which: str, options: Options) -> int:
    which = (which or "all").strip().lower()
    if which != "all" and which not in DEMOS:
        _err(f"forkpoint demo: unknown demo {which!r} (choose from {', '.join(DEMOS)}, all)")
        return EXIT_USAGE
    ex = examples_dir()
    if ex is None:
        _err(f"forkpoint demo: the bundled examples were not found (looked in {EXAMPLES_DIR} and "
             f"{Path(sys.prefix) / 'share' / 'forkpoint' / 'examples'}); run it from a source checkout "
             f"(pip install -e .)")
        return EXIT_RUN_FAILED
    names = DEMOS if which == "all" else (which,)
    base = options.out_dir("demo").resolve()
    show = not options.quiet and not options.json
    unicode = True
    if show:
        from forkpoint import winterm

        unicode = winterm.enable(ascii=options.ascii, color=False if options.no_color else None).unicode
    results = []
    with _recordable(ex) as ex:
        for i, name in enumerate(names, 1):
            out = base / name
            opts = dataclasses.replace(options, out=str(out), root=None)
            if name == "git" and which == "all" and shutil.which("git") is None:
                _err("forkpoint demo: skipping the git demo (git is not on PATH)")
                continue
            if show:
                _banner(i, len(names), name, options, unicode)
            with _with_env("PYTHONDONTWRITEBYTECODE", "1"):  # no __pycache__ in examples/ (may be read-only)
                code = _RUNNERS[name](ex, opts)
            results.append((name, code, _report_path(out)))
            if code == 130:
                break
    if show and len(names) > 1:
        _summary(results, unicode)
    codes = [c for _n, c, _r in results]
    bad = [c for c in codes if c not in (EXIT_OK, 1)]
    if bad:
        return 130 if 130 in bad else max(bad)
    return 1 if 1 in codes else EXIT_OK
