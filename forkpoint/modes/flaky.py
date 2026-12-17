"""Flaky mode: repeat runs until >= 1 pass and >= 1 fail, then diff.
SPEC 6 ``forkpoint flaky``.

FROZEN INTERFACE.

* Run indexes are 1-based: run i (i = 1, 2, ...; FORKPOINT_RUN_INDEX=str(i))
  records via modes.runner.record_run into ``<tmp>/run<i>``.
* Seeds: unless the user's environment sets PYTHONHASHSEED, run i gets
  PYTHONHASHSEED = ``seed_for(i)`` (distinct, deterministic, in [1, 4294967295]);
  the seed is shown in the report (RunInfo.seed) and in the reproduce line.
* Outcome (``classify_outcome``): 'fail' if --fail-if-output RE matches
  stdout+stderr, else 'pass' if --pass-if-output RE matches, else by exit
  code (0 pass, non-zero fail); timed-out runs are 'fail'; runs with no
  recorded process are 'error' (not usable for the pair).
* Stops as soon as there is >= 1 pass and >= 1 fail (or after
  ``options.runs`` runs, or on Ctrl-C: then uses what it has).
  ``--parallel K`` runs up to K at once (run indexes still assigned in order).
  The runs share the working directory: with K > 1 its files are
  snapshotted before and after the hunt and a warning (stderr and report)
  names the files created / changed / removed (``shared_write_warning``,
  D50): overlapping runs may have read each other's files.
* Pair: B = the FIRST fail; A = the pass whose primary trace step count is
  closest to B's (ties: earliest run).
* Never failed in N runs -> prints "never failed in N runs" (stderr unless
  --json) and returns 0; never passed -> "never passed in N runs" plus the
  first failing run's exit code and its stderr failure lines (test
  ``FAIL:`` / ``ERROR:`` headers, pytest ``FAILED`` / ``E`` lines, exception
  lines) and last 3 lines (``_child_error``, D50), returns 3 (every run
  failed: the command is broken, not flaky); no run executed any code under
  the project root (0 steps everywhere, e.g. a mistyped script name) ->
  "nothing to compare" plus the child's error, returns 3.
* Run labels: '#<i> PASS' / '#<i> FAIL' with i = the run index (the same
  number the child saw in FORKPOINT_RUN_INDEX).
* Progress: report.term.Progress (one line, redrawn) unless -q/--json.
* Then pipeline.analyze(mode='flaky') + pipeline.maybe_explain(report,
  options) + pipeline.emit; the term report adds
  'Reproduce fail:  PYTHONHASHSEED=<seed> <cmd>' where <cmd> is
  RunInfo.original_cmd or RunInfo.cmd of run B, quoted for the user's shell
  (report/termbox.py ``shell_words``: POSIX, PowerShell or cmd); for RANDOM /
  TIME / IDENTITY origins the line says the failure is not pinned by the
  seed instead (D43).

Implementation notes (refinements of the rules above):

* ``seed_for(i)`` = ``i * 1187 mod 9973`` for i < 9973 (short, distinct,
  never 0), else ``10000 + i``.
* The regexes are searched with ``re.MULTILINE`` in ``stdout + "\n" +
  stderr`` of the child (the captured streams, D19). Invalid regexes are a
  usage error (exit 2). Order: --fail-if-output, timeout, --pass-if-output,
  exit code (unknown exit code -> 'error'). A run whose ``--process``
  selector matches nothing is 'error'.
* ``--parallel K``: the stop rule is evaluated on the longest CONTIGUOUS
  prefix of finished runs (#1..#i), so the pair is the same as with K=1;
  runs still in flight when the pair is found are killed (their recorded
  processes' trees) and ignored. ``FlakyResult.runs`` lists every finished
  run that was not cancelled, in index order.
* Ctrl-C stops the hunt (sequential: the running child tree is killed by
  the runner; parallel: the in-flight runs are killed); the pair is then
  chosen from all finished runs. No pair after an interrupt -> exit 130.
* The hunt also stops early when no run has executed any code yet (every
  run so far is 'error' or recorded 0 steps) and either a run could not be
  started at all or two runs recorded nothing: every later run would fail
  the same way (exit 3 with the runner's hint or the child's error).
* Trace files of runs that can no longer be chosen (fails after the first,
  errors) are deleted as the hunt goes, so long hunts stay small on disk.
* "never failed/passed in N runs" goes to stderr (also with -q); with
  --json a JSON object ``{"mode": "flaky", "found": false, "message": ...,
  "runs": N, "passes": P, "fails": F, "errors": E}`` is printed to stdout.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from forkpoint.config import EXIT_OK, EXIT_RUN_FAILED, EXIT_USAGE, Options
from forkpoint.modes.runner import RecordingError, RunResult
from forkpoint.pipeline import _err

_SMALL_PRIME = 9973
_SMALL_MULT = 1187
_MAX_SEED = 4294967295
#: exit code for an interrupted hunt with nothing to diff
EXIT_INTERRUPTED = 130


@dataclass
class FlakyRun:
    index: int  # 1-based run index (== FORKPOINT_RUN_INDEX)
    result: RunResult
    outcome: str  # 'pass' | 'fail' | 'error'
    seed: Optional[str] = None
    steps: int = 0  # steps of the primary process trace (0 if none)

    @property
    def label(self) -> str:
        return f"#{self.index} {self.outcome.upper()}"


@dataclass
class FlakyResult:
    runs: list = field(default_factory=list)  # list[FlakyRun] in index order
    pass_run: Optional[FlakyRun] = None  # chosen A
    fail_run: Optional[FlakyRun] = None  # chosen B
    interrupted: bool = False

    @property
    def found(self) -> bool:
        return self.pass_run is not None and self.fail_run is not None

    @property
    def passes(self) -> int:
        return sum(1 for r in self.runs if r.outcome == "pass")

    @property
    def fails(self) -> int:
        return sum(1 for r in self.runs if r.outcome == "fail")


def seed_for(index: int) -> str:
    """Deterministic distinct PYTHONHASHSEED for run ``index``."""
    i = int(index)
    if i < 1:
        raise ValueError(f"run index must be >= 1, got {index}")
    if i < _SMALL_PRIME:
        return str(i * _SMALL_MULT % _SMALL_PRIME)  # a permutation of 1..9972
    if 10_000 + i > _MAX_SEED:
        raise ValueError(f"run index too large for a PYTHONHASHSEED: {index}")
    return str(10_000 + i)


def _search(pattern: Optional[str], text: str) -> bool:
    return bool(pattern) and re.search(pattern, text, re.MULTILINE) is not None


def classify_outcome(result: RunResult, options: Options) -> str:
    """'pass' | 'fail' | 'error' for one run (see module docstring)."""
    if result.error or not result.processes:
        return "error"
    if options.process:
        from forkpoint.modes.runner import select_process

        try:
            select_process(result, options.process)
        except RecordingError:
            return "error"
    text = (result.stdout or "") + "\n" + (result.stderr or "")
    if _search(options.fail_if_output, text):
        return "fail"
    if result.timed_out:
        return "fail"
    if _search(options.pass_if_output, text):
        return "pass"
    if result.exit_code is None:
        return "error"
    return "pass" if result.exit_code == 0 else "fail"


def select_pair(runs: list) -> Optional[tuple]:
    """(pass_run, fail_run) per the pair rule, or None."""
    fails = [r for r in runs if r.outcome == "fail"]
    passes = [r for r in runs if r.outcome == "pass"]
    if not fails or not passes:
        return None
    b = min(fails, key=lambda r: r.index)
    a = min(passes, key=lambda r: (abs(int(r.steps) - int(b.steps)), r.index))
    return a, b


# ------------------------------------------------------------------ hunting
def _primary_steps(result: RunResult, options: Options) -> int:
    from forkpoint.modes.runner import select_process, trace_steps

    try:
        proc = select_process(result, options.process)
    except RecordingError:
        return 0
    n = trace_steps(proc.path)
    if n is None:  # no footer (killed) or gzip: count the steps
        try:
            from forkpoint.tracefile.reader import read_trace

            n = read_trace(proc.path).n_steps
        except Exception:
            n = 0
    return int(n or 0)


def _one_run(cmd: list, options: Options, work_dir: Path, index: int, user_seed: Optional[str]) -> FlakyRun:
    from forkpoint.modes.runner import record_run

    env_extra = {} if user_seed is not None else {"PYTHONHASHSEED": seed_for(index)}
    result = record_run(cmd, options, work_dir / f"run{index}", run_index=index, label=f"#{index}",
                        env_extra=env_extra)
    outcome = classify_outcome(result, options)
    steps = _primary_steps(result, options) if outcome != "error" else 0
    seed = env_extra.get("PYTHONHASHSEED", user_seed)
    return FlakyRun(index=index, result=result, outcome=outcome, seed=seed, steps=steps)


def _error_run(cmd: list, work_dir: Path, index: int, exc: BaseException) -> FlakyRun:
    rr = RunResult(cmd=list(cmd), original_cmd=list(cmd), cwd=os.getcwd(), root="",
                   run_dir=str(work_dir / f"run{index}"), run_index=index, label=f"#{index}")
    rr.error = f"{type(exc).__name__}: {exc}"
    return FlakyRun(index=index, result=rr, outcome="error")


def _prune(res: FlakyResult) -> None:
    """Delete the traces of runs that can no longer be chosen: every fail
    except the earliest, and every error."""
    fails = [r for r in res.runs if r.outcome == "fail"]
    first = min((r.index for r in fails), default=None)
    for r in res.runs:
        if r.outcome == "error" or (r.outcome == "fail" and r.index != first):
            d = Path(r.result.run_dir) / "traces"
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)


def _empty(r: FlakyRun) -> bool:
    """A run that could not be used: not recorded ('error'), or recorded
    without a single step under the project root (a mistyped script name,
    code outside --root)."""
    return r.outcome == "error" or not r.steps


def _hopeless(res: FlakyResult) -> bool:
    """No run executed any code yet and the runs so far say every run will
    fail the same way: a spawn failure, or two runs that recorded nothing."""
    if any(not _empty(r) for r in res.runs):
        return False
    return len(res.runs) >= 2 or any(r.result.error for r in res.runs)


def _kill_pid_tree(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _kill_run(run_dir: Path) -> None:
    """Kill the still-running recorded processes of an in-flight run (found
    through their trace files, which carry the pid; a trace with a footer
    belongs to a process that already finished)."""
    from forkpoint.modes.runner import list_traces

    for pt in list_traces(str(Path(run_dir) / "traces")):
        try:
            with open(pt.path, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 512))
                if b'{"k":"end"' in fh.read():
                    continue
        except OSError:
            continue
        _kill_pid_tree(pt.pid)


def hunt(cmd: list[str], options: Options, work_dir: Path, *,
         progress: Optional[Callable[[FlakyResult], None]] = None) -> FlakyResult:
    """Run until a pass/fail pair is found (see module docstring)."""
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    user_seed = os.environ.get("PYTHONHASHSEED")
    total = max(1, int(options.runs or 1))
    k = max(1, min(int(options.parallel or 1), total))
    res = FlakyResult()

    def settle(candidates: list) -> bool:
        pair = select_pair(candidates)
        if pair is not None:
            res.pass_run, res.fail_run = pair
            return True
        return False

    if k == 1:
        try:
            for i in range(1, total + 1):
                res.runs.append(_one_run(cmd, options, work_dir, i, user_seed))
                found = settle(res.runs)
                _prune(res)
                if progress is not None:
                    progress(res)
                if found or _hopeless(res):
                    break
        except KeyboardInterrupt:
            res.interrupted = True
            settle(res.runs)
        return res

    done: dict = {}  # index -> FlakyRun
    inflight: dict = {}  # Future -> index
    next_i = 1
    stop = False
    ex = ThreadPoolExecutor(max_workers=k, thread_name_prefix="fp-flaky")
    try:
        while True:
            while not stop and len(inflight) < k and next_i <= total:
                inflight[ex.submit(_one_run, cmd, options, work_dir, next_i, user_seed)] = next_i
                next_i += 1
            if not inflight:
                break
            finished, _ = wait(list(inflight), timeout=0.25, return_when=FIRST_COMPLETED)
            if not finished:
                continue
            for fut in sorted(finished, key=lambda f: inflight[f]):
                i = inflight.pop(fut)
                try:
                    done[i] = fut.result()
                except Exception as e:  # record_run does not raise for child failures
                    done[i] = _error_run(cmd, work_dir, i, e)
            res.runs = [done[i] for i in sorted(done)]
            prefix = []
            for i in range(1, total + 1):
                if i not in done:
                    break
                prefix.append(done[i])
            found = settle(prefix)
            _prune(res)
            if progress is not None:
                progress(res)
            if found or _hopeless(res):
                stop = True
            if stop:
                break
    except KeyboardInterrupt:
        res.interrupted = True
        res.runs = [done[i] for i in sorted(done)]
        settle(res.runs)
    finally:
        _cancel(ex, inflight, work_dir)
    return res


def _cancel(ex: ThreadPoolExecutor, inflight: dict, work_dir: Path) -> None:
    """Kill the runs still in flight and wait for their threads."""
    ex.shutdown(wait=False, cancel_futures=True)
    pending = [f for f in inflight if not f.done()]
    deadline = time.monotonic() + 60
    while pending:
        for f in pending:
            _kill_run(work_dir / f"run{inflight[f]}")
        try:
            wait(pending, timeout=0.25)
        except KeyboardInterrupt:  # a second Ctrl-C: stop waiting
            break
        pending = [f for f in pending if not f.done()]
        if time.monotonic() > deadline:
            break


# --------------------------------------------------------------------- main
def _version() -> str:
    from forkpoint import __version__

    parts = __version__.split(".")
    return ".".join(parts[:2]) if len(parts) > 2 and parts[2] == "0" else __version__


#: stderr lines that say WHAT failed: unittest ``FAIL: test_x (mod.Case.test_x)`` /
#: ``ERROR:`` headers, pytest ``FAILED ...`` / ``E   assert ...`` lines and exception lines
#: (``AssertionError: 'a' != 'b'``, ``ValueError: ...``)
_FAIL_LINE = re.compile(r"^(?:(?:FAIL|ERROR)\s*:|FAILED\s|E\s{2,}\S|[\w.]*(?:Error|Exception|Exit|Interrupt)\b)")
_CHILD_ERROR_LINES = 12


#: a failure reported on STDOUT by the program itself (``AUDIT FAIL: ...``, ``ERROR: ...``, ``3 tests failed``)
_STDOUT_FAIL = re.compile(r"\b(?:FAIL(?:ED|URE|S)?|ERROR|MISMATCH)\b|\b(?:[Ff]ail(?:ed|ure|s)?|[Ee]rror)\b")


def _fail_lines(text: str, extra=None) -> list:
    """The lines of a stream that name a failure (``_FAIL_LINE``, plus
    ``extra``) and its last 3 lines, in order, at most _CHILD_ERROR_LINES
    ('…' marks skipped lines)."""
    lines = [ln.rstrip() for ln in (text or "").strip().splitlines() if ln.strip()]
    keep = set(range(max(0, len(lines) - 3), len(lines)))
    for i, ln in enumerate(lines):
        if _FAIL_LINE.match(ln.strip()) or (extra is not None and extra.search(ln)):
            keep.add(i)
    idx = sorted(keep)
    if len(idx) > _CHILD_ERROR_LINES:
        idx = idx[:_CHILD_ERROR_LINES - 3] + idx[-3:]
    out, prev = [], None
    for i in idx:
        if prev is not None and i != prev + 1:
            out.append("…")
        out.append(lines[i])
        prev = i
    return out


def _child_error(r: FlakyRun) -> str:
    """'exit N' + what the child said on stderr: the lines that name a
    failure (test headers, exception lines; see ``_FAIL_LINE``) and the last
    3 lines, in order, at most _CHILD_ERROR_LINES ('…' marks skipped lines).
    When stderr names no failure (a program that reports ``AUDIT FAIL: ...``
    on stdout), the same for stdout, under a ``stdout:`` label (fixer round
    7)."""
    rr = r.result
    err = getattr(rr, "stderr", "") or ""
    out = _fail_lines(err)
    named = any(_FAIL_LINE.match(ln.strip()) for ln in err.splitlines() if ln.strip())
    std = getattr(rr, "stdout", "") or ""
    if not named and isinstance(std, str) and std.strip():
        so = _fail_lines(std, _STDOUT_FAIL)
        if so:
            out += ["stdout:"] + ["  " + ln for ln in so]
    return f"  #{r.index}: exit {rr.exit_code}" + "".join(f"\n    {ln}" for ln in out)


def _no_pair(res: FlakyResult, options: Options) -> int:
    """Report a hunt without a pass/fail pair. Exit 3 when no run executed
    any code under the project root (nothing could ever be compared) or when
    every run failed (the command is broken, not flaky: the child's error is
    shown); exit 0 when it never failed."""
    n = len(res.runs)
    errors = n - res.passes - res.fails
    runs = f"{n} run{'s' if n != 1 else ''}"
    if res.passes == 0 and res.fails == 0:
        first = next((r for r in res.runs if r.outcome == "error"), None)
        detail = ""
        if first is not None:
            rr = first.result
            detail = rr.error or "0 processes recorded"
            if rr.hint:
                detail += f"\n  hint: {rr.hint}"
        _err(f"forkpoint flaky: no run could be recorded ({runs}): {detail}")
        return EXIT_RUN_FAILED
    if all(_empty(r) for r in res.runs):
        first = next(r for r in res.runs if r.outcome != "error")
        msg = (f"nothing to compare: no run executed any code under the project root "
               f"(0 steps recorded in {runs})")
        if options.json:
            sys.stdout.write(json.dumps({"mode": "flaky", "found": False, "message": msg, "runs": n,
                                         "passes": res.passes, "fails": res.fails, "errors": errors}) + "\n")
        _err(f"forkpoint flaky: {msg}\n{_child_error(first)}\n  check the command, the working directory and --root")
        return EXIT_RUN_FAILED
    if res.fails == 0:
        msg = f"never failed in {runs}"
        hint = "try more runs with -n N, or --fail-if-output RE when a failure does not set the exit code"
        code = EXIT_OK
    else:
        msg = f"never passed in {runs}"
        hint = "every run failed; compare against a known-good command with `forkpoint run`, or use --pass-if-output RE"
        code = EXIT_RUN_FAILED
    extra = f" ({errors} not recorded)" if errors else ""
    if options.json:
        sys.stdout.write(json.dumps({"mode": "flaky", "found": False, "message": msg + extra, "runs": n,
                                     "passes": res.passes, "fails": res.fails, "errors": errors}) + "\n")
    else:
        _err(f"forkpoint flaky: {msg}{extra}; nothing to diff ({hint})")
    if code != EXIT_OK and not options.quiet:
        first = next(r for r in res.runs if r.outcome == "fail")
        _err("  first failing run:\n" + _child_error(first))
    return code


#: directories never scanned for writes made by parallel runs (forkpoint's own output, caches)
_SNAP_SKIP = frozenset({".forkpoint", "__pycache__", ".git", ".hg", ".venv", "venv", "node_modules",
                        ".mypy_cache", ".pytest_cache", ".tox"})
_SNAP_MAX = 5000


def _cwd_snapshot(root: str) -> dict:
    """{relative path: (mtime_ns, size)} of the files under ``root`` (at most
    _SNAP_MAX, skipping _SNAP_SKIP directories): what --parallel runs could
    write to in the working directory they share."""
    out: dict = {}
    stack = [root]
    while stack and len(out) < _SNAP_MAX:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for e in it:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name not in _SNAP_SKIP:
                        stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    out[os.path.relpath(e.path, root)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
            if len(out) >= _SNAP_MAX:
                break
    return out


def shared_write_warning(before: dict, after: dict, k: int) -> Optional[str]:
    """--parallel K (K > 1): a warning when files of the shared working
    directory were created, changed or removed during the hunt (the runs
    write files relative to the cwd: runs that overlap can see each other's
    files, so a failure may come from another run), else None."""
    changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
    if not changed:
        return None
    shown = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if len(changed) > 3 else "")
    return (f"--parallel {k}: the runs share the working directory and wrote to it ({shown}); runs "
            "that overlapped may have read each other's files, so a failure can come from another "
            "run rather than from the program; rerun without --parallel to confirm")


def _state_warning(snaps: dict, a_run: FlakyRun, b_run: FlakyRun) -> Optional[str]:
    """Sequential hunt: a warning when a run before the later of the pair
    created / changed / removed files in the working directory (``snaps``:
    {run index: snapshot after it, 0: before the hunt}), so the pair did not
    start from the same file-system state (run #1 writes quote_cache.json,
    run #2 reads it back) (fixer round 7)."""
    from forkpoint import pipeline

    first, last = sorted((a_run.index, b_run.index))
    start = snaps.get(first - 1)
    end = snaps.get(last - 1)
    if start is None or end is None or first == last:
        return None
    writers = [i for i in range(first, last) if i in snaps and i - 1 in snaps and snaps[i] != snaps[i - 1]]
    if not writers:
        return None
    who = f"#{writers[0]}" if len(writers) == 1 else f"#{writers[0]}-#{writers[-1]}"
    return pipeline.state_write_warning(who, start, end, f"run #{last}")


def main(cmd: list[str], options: Options) -> int:
    """``forkpoint flaky [-n N] [--parallel K] [--fail-if-output RE]
    [--pass-if-output RE] -- CMD…``. Returns 0 (never failed / no
    divergence), 1 (divergence), 2 (usage), 3 (run failure)."""
    from forkpoint import pipeline, winterm
    from forkpoint.modes.runner import select_process
    from forkpoint.report import term
    from forkpoint.tracefile.reader import read_trace

    cmd = list(cmd)
    if not cmd:
        _err("forkpoint flaky: missing command (usage: forkpoint flaky [-n N] -- CMD ...)")
        return EXIT_USAGE
    if options.runs is None or int(options.runs) < 1:
        _err(f"forkpoint flaky: -n must be at least 1 (got {options.runs})")
        return EXIT_USAGE
    if options.parallel is None or int(options.parallel) < 1:
        _err(f"forkpoint flaky: --parallel must be at least 1 (got {options.parallel})")
        return EXIT_USAGE
    for flag, rx in (("--fail-if-output", options.fail_if_output), ("--pass-if-output", options.pass_if_output)):
        if rx:
            try:
                re.compile(rx)
            except re.error as e:
                _err(f"forkpoint flaky: invalid {flag} regex {rx!r}: {e}")
                return EXIT_USAGE

    show = not options.quiet and not options.json
    progress = None
    prog = None
    if show:
        caps = winterm.enable(ascii=options.ascii, color=False if options.no_color else None)
        dot = " - " if (options.ascii or not caps.unicode) else " · "
        user_seed = os.environ.get("PYTHONHASHSEED")
        seeds = (f"PYTHONHASHSEED={user_seed} from your environment" if user_seed is not None
                 else "PYTHONHASHSEED varied per run")
        par = f"{dot}{options.parallel} at a time" if int(options.parallel) > 1 else ""
        _err(f"forkpoint {_version()}{dot}flaky hunt{dot}{options.runs} runs max{dot}{seeds}{par}")
        prog = term.Progress(int(options.runs), caps=caps, file=sys.stderr)

        def progress(r: FlakyResult) -> None:
            note = "pair found, stopping" if r.found else ""
            prog.update(len(r.runs), r.passes, r.fails, note)

    work_dir = pipeline.make_temp_dir("flaky-")
    par_k = int(options.parallel)
    before = _cwd_snapshot(os.getcwd())
    # sequential hunt: the working directory after each run, to tell which run left files that a
    # later run may read (``_state_warning``)
    snaps: dict = {0: before}

    def on_run(r: FlakyResult) -> None:
        if par_k == 1 and r.runs:
            snaps[max(x.index for x in r.runs)] = _cwd_snapshot(os.getcwd())
        if progress is not None:
            progress(r)

    try:
        res = hunt(cmd, options, work_dir, progress=on_run)
        shared = shared_write_warning(before, _cwd_snapshot(os.getcwd()), par_k) if par_k > 1 else None
        if shared is None and par_k == 1 and res.found:
            shared = _state_warning(snaps, res.pass_run, res.fail_run)
        if shared and not options.json:
            _err(f"forkpoint flaky: warning: {shared}")
        if prog is not None:
            if res.found:
                note = f"pair: {res.pass_run.label} vs {res.fail_run.label}"
            elif res.interrupted:
                note = "interrupted"
            elif all(_empty(r) for r in res.runs):
                note = "nothing recorded"
            else:
                note = "never failed" if res.fails == 0 else "never passed"
            prog.finish(note)
        if not res.found:
            if res.interrupted:
                _err(f"forkpoint flaky: interrupted after {len(res.runs)} run(s) "
                     f"(pass {res.passes}, fail {res.fails}); no pass/fail pair to diff")
                return EXIT_INTERRUPTED
            return _no_pair(res, options)
        if res.interrupted and show:
            _err("forkpoint flaky: interrupted; diffing the pair found so far")
        a_run, b_run = res.pass_run, res.fail_run
        pipeline.warn_runs(options, a_run.result, b_run.result)
        try:
            pa = select_process(a_run.result, options.process)
            pb = select_process(b_run.result, options.process)
        except RecordingError as e:
            _err(f"forkpoint: {e}")
            return EXIT_RUN_FAILED
        ta, tb = read_trace(pa.path), read_trace(pb.path)
        if pipeline.nothing_recorded("flaky", [(a_run.label, a_run.result, ta), (b_run.label, b_run.result, tb)]):
            return EXIT_RUN_FAILED
        info_a = pipeline.run_info_from(a_run.result, pa, ta, a_run.label)
        info_b = pipeline.run_info_from(b_run.result, pb, tb, b_run.label)
        for info, run in ((info_a, a_run), (info_b, b_run)):
            if info.seed is None and run.seed is not None:
                info.seed = run.seed
        out_dir = options.out_dir("flaky")
        if options.keep_traces:
            info_a.trace = pipeline._keep_trace(pa, out_dir, "a")
            info_b.trace = pipeline._keep_trace(pb, out_dir, "b")
        report = pipeline.analyze(ta, tb, mode="flaky", options=options, run_a=info_a, run_b=info_b)
        pipeline.add_empty_run_warnings(report, [("A", a_run.result, ta), ("B", b_run.result, tb)])
        if shared:
            report.summary.warnings.append(shared)
        pipeline.maybe_explain(report, options)
        return pipeline.emit(report, options, out_dir)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
