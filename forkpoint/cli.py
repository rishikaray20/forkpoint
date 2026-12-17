"""Command-line interface: argparse subcommands, shared options, exit codes.

Exit codes (SPEC 6): 0 no divergence, 1 divergence found, 2 usage error,
3 recording or run failure.

Every subcommand builds an :class:`forkpoint.config.Options` (defaults <
FORKPOINT_* env < CLI flags) and calls one FROZEN entry function:

  run      pipeline.run_mode(cmd_a, cmd_b, options)
  record   pipeline.record_mode(cmd, output, options)
  diff     pipeline.diff_mode(path_a, path_b, options)
  flaky    modes.flaky.main(cmd, options)
  git      modes.gitmode.main(rev_a, rev_b, cmd, options)
  view     report.server.view_main(path, options)
  explain  explain.main(path, options)
  demo     demo.main(which, options)
  doctor   cli.doctor(options)           (defined in this module)

Unexpected errors become a one-line message and exit code 3 (``-v`` shows
the traceback); Ctrl-C exits 130.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Sequence

from forkpoint import __version__
from forkpoint.config import EXIT_OK, EXIT_RUN_FAILED, EXIT_USAGE, Options


# ------------------------------------------------------------------ parser
def _add_shared(p: argparse.ArgumentParser) -> None:
    """Shared options. Every default is None so unset flags do not override
    FORKPOINT_* environment values (see Options.merge_namespace)."""
    g = p.add_argument_group("code selection")
    g.add_argument("--root", help="project root (default: cwd; worktree in git mode)")
    g.add_argument("--include", action="append", metavar="GLOB", help="always record files matching GLOB")
    g.add_argument("--exclude", action="append", metavar="GLOB", help="never record files matching GLOB")
    g = p.add_argument_group("comparison")
    g.add_argument("--mask", action="append", metavar="NAME", help="ignore variable NAME everywhere")
    g.add_argument("--mask-re", action="append", dest="mask_re", metavar="REGEX",
                   help="replace REGEX matches by an ellipsis before comparing")
    g.add_argument("--mask-time", action="store_true", default=None,
                   help="mask timestamps, epoch floats, clock times and durations (0.07s, 12 ms)")
    g.add_argument("--no-builtin-masks", dest="builtin_masks", action="store_false", default=None,
                   help="disable the built-in address/id=/temp-path masks")
    g.add_argument("--float-tol", type=float, metavar="TOL", help="float tolerance (abs and rel)")
    g.add_argument("--strict", action="store_true", default=None,
                   help="exit 1 even when the runs behave identically and only internal values differ")
    g = p.add_argument_group("recording")
    g.add_argument("--max-steps", type=int, metavar="N", help="stop recording after N steps (2,000,000)")
    g.add_argument("--repr-len", type=int, metavar="N", help="max value repr length (120)")
    g.add_argument("--max-elems", type=int, metavar="N", help="max container elements displayed per value (64); hashes cover the whole value")
    g.add_argument("--max-depth", type=int, metavar="N", help="max nesting depth displayed per value (3); hashes cover the whole value")
    g.add_argument("--threads", choices=["main", "all"], help="record main thread only (default) or all")
    g.add_argument("--process", metavar="N|REGEX", help="process to diff: ordinal or argv regex (default 0)")
    g.add_argument("--timeout", type=float, metavar="SEC", help="kill the run tree after SEC seconds (300)")
    g.add_argument("--no-rewrite", action="store_true", default=None,
                   help="do not replace python/py with the current interpreter")
    g.add_argument("--vary-hashseed", action="store_true", default=None,
                   help="run / record: do not pin PYTHONHASHSEED=0")
    g.add_argument("--gzip", action="store_true", default=None, help="write gzip-compressed traces")
    g = p.add_argument_group("output")
    g.add_argument("--out", metavar="DIR", help="report directory (default .forkpoint/<stamp>_<mode>/)")
    g.add_argument("--keep-traces", action="store_true", default=None, help="keep a.fptrace / b.fptrace")
    g.add_argument("--no-open", action="store_true", default=None, help="do not open the browser")
    g.add_argument("--json", action="store_true", default=None, help="print the .fpdiff.json to stdout")
    g.add_argument("--ascii", action="store_true", default=None, help="ASCII box drawing")
    g.add_argument("--no-color", action="store_true", default=None, help="no ANSI colors")
    g.add_argument("--width", type=int, metavar="COLS", help="terminal width for the report box")
    g.add_argument("-q", "--quiet", action="store_true", default=None)
    g.add_argument("-v", "--verbose", action="count", default=None)
    g = p.add_argument_group("explain (optional, needs forkpoint[explain])")
    g.add_argument("--explain", action="store_true", default=None, help="ask Claude to explain the fork")
    g.add_argument("--model", help="Claude model (default claude-opus-5-5)")
    g.add_argument("--redact", action="store_true", default=None,
                   help="with --explain: replace values by type shapes in the payload")


def _cmd_arg(p: argparse.ArgumentParser) -> None:
    # main() splits argv at the first '--' and assigns everything after it to
    # ns.cmd, so options may appear anywhere before '--'. Without '--' the
    # trailing positionals are taken as the command (options inside it would
    # then be parsed by forkpoint: always use '--').
    p.add_argument("cmd", nargs="*", metavar="-- CMD ...", help="command to run (after --)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="forkpoint",
        description="Differential debugger: finds the exact statement where two runs of a Python "
                    "program stopped agreeing, and the value that caused it.",
    )
    parser.add_argument("--version", action="version", version=f"forkpoint {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    p = sub.add_parser("run", help="record two commands and diff them")
    p.add_argument("cmd_a", metavar="CMD_A", help='first command, one string, e.g. "python app.py ok.csv"; leading '
                   'NAME=value words set environment variables for that run only '
                   '("DEBUG=1 python app.py ok.csv")')
    p.add_argument("cmd_b", metavar="CMD_B", help="second command, one string (NAME=value prefix allowed)")
    _add_shared(p)

    p = sub.add_parser("record", help="record one command to a .fptrace")
    p.add_argument("-o", "--output", metavar="FILE", help="trace file to write (.fptrace or .fptrace.gz)")
    _add_shared(p)
    _cmd_arg(p)

    p = sub.add_parser("diff", help="diff two existing traces")
    p.add_argument("trace_a", metavar="A.fptrace")
    p.add_argument("trace_b", metavar="B.fptrace")
    _add_shared(p)

    p = sub.add_parser("flaky", help="rerun until a pass and a fail are seen, then diff them")
    p.add_argument("-n", "--runs", type=int, metavar="N", help="maximum runs (30)")
    p.add_argument("--parallel", type=int, metavar="K", help="runs in parallel (1)")
    p.add_argument("--fail-if-output", metavar="RE", help="a run fails if its output matches RE")
    p.add_argument("--pass-if-output", metavar="RE", help="a run passes if its output matches RE")
    _add_shared(p)
    _cmd_arg(p)

    p = sub.add_parser("git", help="run a command at two git revisions and diff")
    p.add_argument("rev_a", metavar="REV_A")
    p.add_argument("rev_b", metavar="REV_B")
    p.add_argument("--repo", metavar="DIR", help="repository (default: the one containing cwd)")
    p.add_argument("--keep-worktrees", action="store_true", default=None)
    _add_shared(p)
    _cmd_arg(p)

    p = sub.add_parser("view", help="open (or serve) a report")
    p.add_argument("path", metavar="PATH", help="report dir, report.html or .fpdiff.json")
    p.add_argument("--serve", action="store_true", default=None, help="serve with lazy step/walk APIs")
    p.add_argument("--port", type=int, help="port for --serve (0 = any free port)")
    p.add_argument("--no-open", action="store_true", default=None)
    p.add_argument("-q", "--quiet", action="store_true", default=None)

    p = sub.add_parser("explain", help="ask Claude to explain a report (optional extra)")
    p.add_argument("path", metavar="PATH.fpdiff.json")
    p.add_argument("--dry-run", action="store_true", default=None, help="print the payload, send nothing")
    p.add_argument("--redact", action="store_true", default=None, help="replace values by type shapes")
    p.add_argument("--model", help="Claude model (default claude-opus-5-5)")
    p.add_argument("--no-open", action="store_true", default=None)
    p.add_argument("-q", "--quiet", action="store_true", default=None)

    p = sub.add_parser("demo", help="run the bundled examples")
    p.add_argument("which", nargs="?", default="all", choices=["flaky", "race", "invoice", "git", "all"])
    _add_shared(p)

    p = sub.add_parser("doctor", help="check the environment")
    p.add_argument("-q", "--quiet", action="store_true", default=None)
    p.add_argument("-v", "--verbose", action="count", default=None)
    return parser


def split_argv(argv: Sequence[str]) -> tuple[list[str], Optional[list[str]]]:
    """Split argv at the first '--': (forkpoint args, command or None)."""
    argv = list(argv)
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, None


_INTERPRETER = re.compile(r"(?i)^(?:python[\d.]*|py|pypy[\d.]*)(?:\.exe)?$")


def _run_usage_error(msg: str) -> None:
    sys.stderr.write("usage: forkpoint run [options] CMD_A CMD_B\n"
                     f"forkpoint run: error: {msg}\n")
    raise SystemExit(EXIT_USAGE)


def _parse_run(parser: argparse.ArgumentParser, head: list, tail: Optional[list]) -> argparse.Namespace:
    """``run`` takes two commands, each ONE argument (D49): ``run -- "A" "B"``
    is accepted (the two words after '--' are CMD_A / CMD_B, options must
    come before '--'); unquoted commands (``run python a.py python b.py``,
    ``run -- python a.py``) are a usage error that shows the quoted form."""
    quoted = 'quote each command as one argument: forkpoint run "python app.py a.csv" "python app.py b.csv"'
    if tail is not None:
        if len(tail) != 2:
            got = " ".join(tail) if tail else "nothing"
            _run_usage_error(f"expected two commands after '--', got {len(tail)} word(s) ({got}); "
                             f"{quoted} (options go before '--')")
        head = head + ["--"] + tail
    ns, extra = parser.parse_known_args(head)
    if extra:
        if any(w.startswith("-") for w in extra):
            parser.parse_args(head)  # argparse's own message for an unknown option
        _run_usage_error(f"expected two commands, got {2 + len(extra)} words "
                         f"({' '.join([ns.cmd_a, ns.cmd_b, *extra])}); {quoted}")
    for c in (ns.cmd_a, ns.cmd_b):
        if _INTERPRETER.match(c.strip()):
            _run_usage_error(f"command {c!r} is only an interpreter; {quoted}")
    return ns


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse forkpoint arguments; the command after '--' becomes ``ns.cmd``
    (``run``: the two commands, see ``_parse_run``). Raises SystemExit like
    argparse on usage errors."""
    head, tail = split_argv(argv)
    if head[:1] == ["run"]:
        return _parse_run(build_parser(), head, tail)
    ns = build_parser().parse_args(head)
    if tail is not None:
        if hasattr(ns, "cmd"):
            ns.cmd = list(ns.cmd or []) + tail
        else:
            build_parser().error(f"'{ns.command}' does not take a command after '--'")
    return ns


def strip_dashdash(cmd: Sequence[str]) -> list[str]:
    """Drop a leading '--' (kept for callers that build ns.cmd themselves)."""
    cmd = list(cmd or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    return cmd


# ------------------------------------------------------------------ doctor
def _status(ok: Optional[bool]) -> str:
    return {True: "ok  ", False: "FAIL", None: "warn"}[ok]


def doctor(options: Options, out=None) -> int:
    """Environment checks: Python >= 3.12 with sys.monitoring, git, console
    VT/UTF-8, writable temp dir, sitecustomize injection self-test.
    Prints one line per check; returns 0 if nothing FAILed, else 3."""
    from forkpoint import winterm

    out = out or sys.stdout
    caps = winterm.enable(ascii=options.ascii)
    results: list[tuple[Optional[bool], str, str]] = []

    v = sys.version_info
    results.append((v >= (3, 12) and hasattr(sys, "monitoring"),
                    "python", f"{sys.version.split()[0]} at {sys.executable} (need >= 3.12 with sys.monitoring)"))

    git = shutil.which("git")
    if git:
        try:
            ver = subprocess.run([git, "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
            results.append((True, "git", ver))
        except Exception as e:  # pragma: no cover
            results.append((None, "git", f"found but not runnable: {e}"))
    else:
        results.append((None, "git", "not found on PATH (only `forkpoint git` / `demo git` need it)"))

    st = winterm.status()
    enc = (st.get("stdout_encoding") or "").lower().replace("-", "")
    results.append((True if enc in ("utf8", "utf_8") else None, "console",
                    f"encoding={st.get('stdout_encoding')} tty={st.get('isatty')} vt={st.get('vt')} "
                    f"color={caps.color} unicode={caps.unicode} width={st.get('width')}"))

    py = shutil.which("python")
    results.append((True if py else None, "python on PATH",
                    py or "not found (commands starting with `python` are rewritten to the current interpreter)"))

    tmp_ok, tmp_msg, tmpdir = False, "", None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="fp-doctor-"))
        (tmpdir / "probe.txt").write_text("ok", encoding="utf-8")
        tmp_ok, tmp_msg = True, str(tmpdir)
    except Exception as e:
        tmp_msg = f"cannot write temp dir: {e}"
    results.append((tmp_ok, "temp dir", tmp_msg))

    if tmp_ok and tmpdir is not None:
        ok, msg = _selftest(tmpdir)
        results.append((ok, "recorder self-test", msg))
        shutil.rmtree(tmpdir, ignore_errors=True)
    else:
        results.append((False, "recorder self-test", "skipped (no temp dir)"))

    if not options.quiet:
        out.write(f"forkpoint {__version__} doctor\n")
        for ok, name, msg in results:
            out.write(f"  {_status(ok)}  {name:<20} {msg}\n")
    failed = [name for ok, name, _ in results if ok is False]
    if not options.quiet:
        out.write("all checks passed\n" if not failed else f"FAILED: {', '.join(failed)}\n")
    return EXIT_OK if not failed else EXIT_RUN_FAILED


_SELFTEST_SRC = '''\
def add_one(x):
    y = x + 1
    return y


print("selftest", add_one(41))
'''


def _selftest(tmpdir: Path) -> tuple[bool, str]:
    """Record a tiny script through the real injection path and validate it."""
    from forkpoint.modes.runner import record_run
    from forkpoint.tracefile.reader import read_trace

    proj = tmpdir / "proj"
    proj.mkdir()
    (proj / "selftest.py").write_text(_SELFTEST_SRC, encoding="utf-8")
    opts = Options(timeout=60)
    try:
        res = record_run([sys.executable, "selftest.py"], opts, tmpdir / "run", cwd=proj, root=str(proj))
    except Exception as e:
        return False, f"runner error: {type(e).__name__}: {e}"
    if res.error:
        return False, res.error
    if not res.processes:
        return False, f"0 processes recorded; {res.hint}"
    t = read_trace(res.processes[0].path)
    quals = sorted({c.qual for c in t.codes.values()})
    problems = []
    if not t.complete:
        problems.append("no footer")
    if t.n_steps < 4:
        problems.append(f"only {t.n_steps} steps")
    if "add_one" not in quals:
        problems.append("function frame missing")
    if t.stdout != "selftest 42\n":
        problems.append(f"stdout tap got {t.stdout!r}")
    if t.footer and t.footer.get("errors"):
        problems.append(f"recorder errors: {t.footer.get('error')}")
    if problems:
        return False, "; ".join(problems)
    return True, f"{len(res.processes)} process, {t.n_steps} steps, exit {res.exit_code}, sitecustomize injection works"


# ------------------------------------------------------------------ main
def make_options(ns: argparse.Namespace) -> Options:
    return Options.from_env().merge_namespace(ns)


def invalid_regex(options: Options) -> Optional[str]:
    """A message for the first option regex that does not compile (a usage
    error, exit 2, checked before anything is recorded), else None."""
    import re

    pats = [("--mask-re", p) for p in (options.mask_re or [])]
    if options.process and not str(options.process).isdigit():
        pats.append(("--process", options.process))
    for flag in ("fail_if_output", "pass_if_output"):
        v = getattr(options, flag, None)
        if v:
            pats.append(("--" + flag.replace("_", "-"), v))
    for flag, pat in pats:
        try:
            re.compile(pat)
        except re.error as e:
            return f"invalid {flag} regex {pat!r}: {e}"
    return None


def _dispatch(ns: argparse.Namespace, options: Options) -> int:
    cmd = ns.command
    if cmd == "doctor":
        return doctor(options)
    if cmd == "record":
        from forkpoint.pipeline import record_mode

        return record_mode(strip_dashdash(ns.cmd), ns.output, options)
    if cmd == "run":
        from forkpoint.pipeline import run_mode

        return run_mode(ns.cmd_a, ns.cmd_b, options)
    if cmd == "diff":
        from forkpoint.pipeline import diff_mode

        return diff_mode(ns.trace_a, ns.trace_b, options)
    if cmd == "flaky":
        from forkpoint.modes import flaky

        c = strip_dashdash(ns.cmd)
        if not c:
            sys.stderr.write("forkpoint flaky: missing command (usage: forkpoint flaky [-n N] -- CMD ...)\n")
            return EXIT_USAGE
        return flaky.main(c, options)
    if cmd == "git":
        from forkpoint.modes import gitmode

        c = strip_dashdash(ns.cmd)
        if not c:
            sys.stderr.write("forkpoint git: missing command (usage: forkpoint git REV_A REV_B -- CMD ...)\n")
            return EXIT_USAGE
        return gitmode.main(ns.rev_a, ns.rev_b, c, options)
    if cmd == "view":
        from forkpoint.report import server

        return server.view_main(ns.path, options)
    if cmd == "explain":
        from forkpoint import explain

        return explain.main(ns.path, options)
    if cmd == "demo":
        from forkpoint import demo

        return demo.main(ns.which, options)
    sys.stderr.write(f"forkpoint: unknown command {cmd!r}\n")
    return EXIT_USAGE


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Console-script entry point. Returns the exit code (never calls
    sys.exit itself except through argparse for usage errors, which exit 2)."""
    try:
        ns = parse_args(list(argv) if argv is not None else sys.argv[1:])
    except SystemExit as e:  # argparse: --help -> 0, usage error -> 2
        return int(e.code) if isinstance(e.code, int) else EXIT_USAGE
    options = make_options(ns)
    bad = invalid_regex(options)
    if bad:
        sys.stderr.write(f"forkpoint: error: {bad}\n")
        return EXIT_USAGE
    try:
        return _dispatch(ns, options)
    except KeyboardInterrupt:
        sys.stderr.write("forkpoint: interrupted\n")
        return 130
    except Exception as e:  # last resort: never a raw traceback unless -v
        if options.verbose:
            raise
        from forkpoint.modes.runner import RecordingError

        if isinstance(e, RecordingError):
            sys.stderr.write(f"forkpoint: {e}\n")
            return EXIT_RUN_FAILED
        sys.stderr.write(f"forkpoint: error: {type(e).__name__}: {e} (rerun with -v for a traceback)\n")
        return EXIT_RUN_FAILED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
