"""Pipeline orchestration shared by every diff-producing command.

Call graph (see docs/INTERFACES.md "Pipeline")::

    cli.main
      -> pipeline.run_mode / diff_mode / record_mode      (this module)
         modes.flaky.main / modes.gitmode.main / demo.main (call back into analyze/emit)
      run:   modes.runner.record_run (x2) -> runner.select_process
             -> tracefile.reader.read_trace (x2)
      -> pipeline.analyze(trace_a, trace_b, ...)
           align.normalize.Comparator.from_options
           align.aligner.align            -> Iterator[AlignedPair]
           align.classify.classify        -> ClassifyResult (+ AlignmentIndex)
           cause.walk.CausalWalker + build_chains -> {key: CausalChain}
           report.build.*                 -> files, codes, timeline, output diff
           report.narrate.verdict/narrate -> Summary.verdict / narrative
           => report.model.DiffReport
      -> [explain.explain_report if --explain]
      -> pipeline.emit(report, options, out_dir)
           report.term.print_report  (or --json: DiffReport JSON to stdout)
           DiffReport.save(out_dir/report.fpdiff.json)
           report.html.write_html(out_dir/report.html) + open browser
      -> exit code 0 (no divergence) / 1 (divergence) / 3 (run failure)

The signatures here are frozen (docs/INTERFACES.md section 9).
``fallback_verdict`` is a minimal one-line verdict kept for callers that
need a verdict without the narration module.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import Optional

from forkpoint.config import EXIT_OK, EXIT_RUN_FAILED, EXIT_USAGE, Options
from forkpoint.modes.runner import ProcessTrace, RecordingError, RunResult, record_run, select_process, split_command
from forkpoint.report.model import DiffReport, RunInfo
from forkpoint.tracefile.model import Trace
from forkpoint.tracefile.reader import read_trace


def _err(msg: str) -> None:
    """One line on stderr (shared by the mode modules); never raises."""
    try:
        sys.stderr.write(msg.rstrip("\n") + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _info(options: Options, msg: str) -> None:
    """_err unless -q/--json."""
    if not options.quiet and not options.json:
        _err(msg)


def warn_runs(options: Options, *results: RunResult) -> None:
    """Print RunResult.warnings (e.g. 'recorded 0 steps') unless -q/--json."""
    for r in results:
        for w in getattr(r, "warnings", None) or []:
            _info(options, f"forkpoint: warning ({r.label}): {w}")


def make_temp_dir(tag: str = "") -> Path:
    """Short temp dir (``fp-`` prefix) for raw recordings."""
    return Path(tempfile.mkdtemp(prefix=f"fp-{tag}" if tag else "fp-"))


# ---------------------------------------------------------------- record
def record_mode(cmd: list[str], output: Optional[str], options: Options) -> int:
    """``forkpoint record [-o FILE] -- CMD…``: record only; copy the primary
    process trace to FILE (gzip-compressed when FILE ends with .gz).
    Default FILE: ``<out dir>/trace.fptrace`` where out dir is ``--out`` or
    ``.forkpoint/<stamp>_record/``. Returns 0, or 3 if nothing was recorded."""
    if not cmd:
        _err("forkpoint record: missing command (usage: forkpoint record [-o FILE] -- CMD ...)")
        return EXIT_USAGE
    tmp = make_temp_dir("rec-")
    # like ``run``: pin the hash seed, so two recordings diffed later do not differ in set
    # and str-keyed hash order alone (the header records it; --vary-hashseed opts out)
    env_extra = {}
    if not options.vary_hashseed and "PYTHONHASHSEED" not in os.environ:
        env_extra["PYTHONHASHSEED"] = "0"
    try:
        result = record_run(cmd, options, tmp / "run", run_index=1, label="A", env_extra=env_extra)
        warn_runs(options, result)
        try:
            proc = select_process(result, options.process)
        except RecordingError as e:
            _err(f"forkpoint: {e}")
            return EXIT_RUN_FAILED
        trace = read_trace(proc.path)
        if not trace.n_steps and (result.exit_code not in (0, None) or result.timed_out):
            # e.g. a mistyped script name: the child never ran
            nothing_recorded("record", [("A", result, trace)])
            return EXIT_RUN_FAILED
        if proc.ordinal == 0 and len(result.processes) == 1:
            _fix_footer_exit(proc.path, trace, result.exit_code)
        if output:
            dest = Path(output)
        else:
            # keep the raw trace's suffixes (.fptrace.gz with --gzip)
            dest = options.out_dir("record") / ("trace" + ("".join(Path(proc.path).suffixes) or ".fptrace"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if str(dest).endswith(".gz") and not proc.path.endswith(".gz"):
            with open(proc.path, "rb") as src, gzip.open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        else:
            shutil.copyfile(proc.path, dest)
        if options.keep_traces and len(result.processes) > 1:
            for p in result.processes[1:]:
                shutil.copyfile(p.path, dest.with_name(f"{dest.stem}.p{p.ordinal}{''.join(Path(p.path).suffixes)}"))
        hdr = proc.header
        n = len(result.processes)
        _info(options, f"forkpoint: recorded {n} process{'' if n == 1 else 'es'}; "
                       f"primary p{proc.ordinal} pid {proc.pid} exit {result.exit_code}"
                       f"{' (TIMED OUT)' if result.timed_out else ''} -> {dest}")
        if options.verbose and hdr:
            _info(options, f"  argv: {hdr.get('argv')}")
        return EXIT_OK
    finally:
        if not options.keep_traces:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            _info(options, f"forkpoint: raw recordings kept in {tmp}")


def _fix_footer_exit(path: str, trace: Trace, exit_code: Optional[int]) -> None:
    """Make the footer's exit code the real process exit code (known to the
    runner) when they disagree: the recorder writes its footer from an atexit
    hook and cannot see an exit status the interpreter sets afterwards
    ("can't open file" -> 2, a failing flush of stdout -> 120). Plain
    (uncompressed) single-process traces only."""
    foot = trace.footer
    if exit_code is None or not foot or foot.get("exit") == exit_code or path.endswith(".gz"):
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        body = data.rstrip(b"\r\n")
        cut = body.rfind(b"\n") + 1
        last = json.loads(body[cut:].decode("utf-8"))
        if not isinstance(last, dict) or last.get("k") != "end":
            return
        last["exit"] = exit_code
        line = json.dumps(last, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        with open(path, "wb") as fh:
            fh.write(body[:cut] + line + b"\n")
        foot["exit"] = exit_code
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- run info
def run_info_from(result: Optional[RunResult], proc: Optional[ProcessTrace], trace: Trace, label: str,
                  *, git: Optional[dict] = None) -> RunInfo:
    """Build a report RunInfo from runner output and the loaded trace.
    ``result``/``proc`` may be None (diff mode: traces given directly)."""
    hdr = trace.header or {}
    exit_code = result.exit_code if result is not None and result.exit_code is not None else trace.exit_code
    env = dict(hdr.get("env") or {})
    seed = (result.seed if result is not None else None) or env.get("PYTHONHASHSEED")
    original = None
    if result is not None and result.original_cmd and list(result.original_cmd) != list(result.cmd):
        original = list(result.original_cmd)
    return RunInfo(
        cmd=list(result.cmd if result is not None else (hdr.get("orig_argv") or hdr.get("argv") or [])),
        original_cmd=original,
        exit=exit_code,
        steps=trace.n_steps,
        seed=seed,
        label=label,
        git=git,
        cwd=str(result.cwd if result is not None else hdr.get("cwd", "")).replace("\\", "/"),
        root=str(hdr.get("root", "")),
        process=proc.ordinal if proc is not None else int(hdr.get("ordinal", 0) or 0),
        processes=[{"ordinal": p.ordinal, "pid": p.pid, "argv": list(p.argv)}
                   for p in (result.processes if result is not None else [])],
        truncated=trace.truncated,
        complete=trace.complete,
        timed_out=bool(result.timed_out) if result is not None else False,
        duration_ms=int(result.duration * 1000) if result is not None else (trace.footer or {}).get("ms"),
        env=env,
    )


# ---------------------------------------------------------------- analysis
def fallback_verdict(report: DiffReport) -> str:
    """Deterministic one-line verdict used while narrate.verdict is not
    implemented."""
    fork = report.fork
    if fork is None:
        return "No divergence."
    loc = fork.a or fork.b
    where = f" at {loc.file}:{loc.line}" if loc is not None else ""
    return f"{len(report.divergences)} divergence(s); first fork: {fork.kind.value}{where}."


def analyze(
    trace_a: Trace,
    trace_b: Trace,
    *,
    mode: str,
    options: Options,
    run_a: RunInfo,
    run_b: RunInfo,
    srcmap=None,
) -> DiffReport:
    """Full analysis of two traces -> DiffReport (no I/O besides reading
    sources). ``srcmap`` is an align.srcmap.SrcMap in git mode, else None:
    then ``SrcMap.for_runs`` pairs files recorded under different names
    (two different entry scripts), or the identity line mapping applies."""
    from forkpoint.align.aligner import align
    from forkpoint.align.classify import classify
    from forkpoint.align.normalize import Comparator
    from forkpoint.cause.walk import CausalWalker, build_chains
    from forkpoint.report import build, narrate
    from forkpoint.report.model import Summary
    from forkpoint.tracefile.varindex import VarIndex

    comparator = Comparator.from_options(options)
    if srcmap is None:
        # run/diff of two DIFFERENT scripts (impl_old.py vs impl_new.py): pair the renamed files
        from forkpoint.align.srcmap import SrcMap

        srcmap = SrcMap.for_runs(trace_a, trace_b)
    va, vb = VarIndex(trace_a), VarIndex(trace_b)
    pairs = align(trace_a, trace_b, srcmap=srcmap)
    result = classify(pairs, trace_a, trace_b, comparator=comparator, varindex_a=va, varindex_b=vb,
                      exit_a=run_a.exit, exit_b=run_b.exit, srcmap=srcmap)
    walker = CausalWalker(trace_a, trace_b, result.index, comparator, varindex_a=va, varindex_b=vb,
                          srcmap=srcmap)
    chains = build_chains(result, walker)  # may re-select a VALUE fork (mutates result)
    report = DiffReport(mode=mode, runs={"A": run_a, "B": run_b})
    report.divergences = list(result.divergences)
    report.regions = list(result.regions)
    report.chains = chains
    fork = result.fork_divergence
    fork_chain = chains.get("fork")
    report.summary = Summary(
        identical_prefix=result.identical_prefix,
        fork=fork.ref() if fork is not None else None,
        root=fork_chain.origin.to_json() if fork_chain is not None and fork_chain.origin is not None else None,
        output_fork=(result.output_fork or result.stderr_fork).to_json()
        if (result.output_fork or result.stderr_fork) else None,
        counts=dict(result.counts),
        match_ratio=result.match_ratio,
        matched_steps=result.matched_steps,
        regions=len(result.regions),
        warnings=list(result.warnings),
    )
    report.output = build.build_output_diff(trace_a, trace_b, result, comparator)
    report.timeline = build.build_timeline(trace_a, trace_b, result, va, vb, chains=chains,
                                           comparator=comparator)
    report.codes = build.build_codes(trace_a, trace_b)
    report.files = build.collect_files(trace_a, trace_b, report)
    report.options = build.report_options(options)
    report.summary.internal_only = build.internal_only(report.divergences)
    w = run_index_warning(report)
    if w and w not in report.summary.warnings:
        report.summary.warnings.append(w)
    report.summary.verdict = narrate.verdict(report)
    report.summary.narrative = narrate.narrate(report)
    return report


def run_index_warning(report: DiffReport) -> Optional[str]:
    """Explain a difference that forkpoint itself put into the runs: every
    recorded run gets FORKPOINT_RUN_INDEX (D14: run / git A=1, B=2; flaky
    run i = i). A program that copies or prints the whole environment
    (``dict(os.environ)``, ``for k in os.environ``) sees that entry differ
    even when the two runs are otherwise identical. When a chain ends at the
    whole environment (ENV origin ``os.environ``) -- or, outside flaky mode,
    at FORKPOINT_RUN_INDEX itself -- and the runs' indexes differ, the
    warning says so and how to leave it out. None otherwise (D49)."""
    ia = (report.runs.get("A").env or {}).get("FORKPOINT_RUN_INDEX") if report.runs.get("A") else None
    ib = (report.runs.get("B").env or {}).get("FORKPOINT_RUN_INDEX") if report.runs.get("B") else None
    if ia is None or ib is None or ia == ib:
        return None
    names = {"os.environ", "environ"} | ({"FORKPOINT_RUN_INDEX"} if report.mode != "flaky" else set())
    for ch in (report.chains or {}).values():
        o = getattr(ch, "origin", None)
        if o is None or getattr(o.origin, "value", o.origin) != "ENV":
            continue
        name = str((o.detail or {}).get("name") or "")
        if name in names or name.endswith(".environ"):
            return (f"the runs see FORKPOINT_RUN_INDEX={ia} (A) and {ib} (B): forkpoint sets it for every "
                    f"recorded run, so a program that copies or prints the whole environment differs by "
                    f"that entry; leave FORKPOINT_* variables out, or add --mask-re "
                    f"\"FORKPOINT_RUN_INDEX\\W+\\d+\" (masks printed output and short values)")
    return None


def emit(report: DiffReport, options: Options, out_dir: Path, *, open_browser: bool = True) -> int:
    """Write report.fpdiff.json + report.html into ``out_dir``, print the
    terminal box (or the JSON with --json), open the browser unless
    --no-open. Returns report.exit_code (0/1).

    ``opened`` (passed to term) is decided BEFORE printing: True when the
    browser will be asked to open report.html (open_browser and not
    --no-open/--json); the terminal then says
    "(opened in browser)"."""
    from forkpoint import winterm
    from forkpoint.report import html, term

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report.save(out_dir / "report.fpdiff.json")
    html_path = html.write_html(report, out_dir / "report.html")
    opened = bool(open_browser and not options.no_open and not options.json)
    if options.json:
        winterm.utf8_streams()  # a redirected stdout defaults to the ANSI code page on Windows
        sys.stdout.write(report.to_json_str() + "\n")
    elif not options.quiet:
        caps = winterm.enable(ascii=options.ascii, color=False if options.no_color else None)
        term.print_report(report, options, caps=caps, report_path=html_path, opened=opened)
    if opened:
        try:
            webbrowser.open(html_path.resolve().as_uri())
        except Exception:
            pass
    return report.exit_code


def _keep_trace(proc: ProcessTrace, out_dir: Path, name: str) -> str:
    dest = out_dir / (name + "".join(Path(proc.path).suffixes))
    shutil.copyfile(proc.path, dest)
    return dest.name


def add_empty_run_warnings(report: DiffReport, runs: list) -> None:
    """When one run recorded 0 steps and the other did not (B's script could
    not be opened, it crashed on import, ...), say so first among the
    report warnings, with the run's exit code and last stderr line: every
    divergence of such a report only says "the other run did nothing".
    ``runs`` = [(label, RunResult|None, Trace)]. A run that died of a
    UnicodeEncodeError (a legacy code page on its redirected output, see
    ``runner.encoding_hint``) gets that hint among the warnings too."""
    for label, res, t in reversed(runs):
        w = untapped_output_warning(label, res, t)
        if w and w not in report.summary.warnings:
            report.summary.warnings.insert(0, w)
    for label, res, _t in reversed(runs):
        for w in (getattr(res, "warnings", None) or []):
            if w.startswith("the program raised UnicodeEncodeError") and f"run {label}: {w}" not in \
                    report.summary.warnings:
                report.summary.warnings.insert(0, f"run {label}: {w}")
    if not any(t.n_steps for _, _, t in runs):
        return
    for label, res, t in runs:
        if t.n_steps:
            continue
        msg = f"run {label} recorded 0 steps: its command ran no code under the project root"
        if res is not None and not res.processes:
            # the command started no recorded Python process (fixer round 7)
            why = res.error or ("the command may not run Python, may run a Python < 3.12, or may start "
                                "Python with -I/-E/-S")
            msg = f"run {label} recorded no Python process ({why})"
        if res is not None:
            msg += " (timed out)" if res.timed_out else f" (exit {res.exit_code})"
            tail = [ln.strip() for ln in (res.stderr or "").strip().splitlines() if ln.strip()]
            if tail:
                # a launcher / shell error leads with what went wrong ("No suitable Python runtime
                # found"); a Python traceback ends with it
                msg += f"; stderr: {tail[0] if not res.processes else tail[-1]}"
        report.summary.warnings.insert(0, msg)


def untapped_output_warning(label: str, res, trace) -> Optional[str]:
    """A warning when a run's real stdout/stderr (captured by the runner)
    has more lines than the recorded output of its only process: the program
    wrote through a stream the recorder does not tap (a C extension, a file
    object built on a duplicated descriptor ...), so those lines are not
    compared. None when the run timed out, its trace is incomplete, or it
    started other processes (their output is legitimately not in this trace)."""
    if res is None or getattr(res, "timed_out", False) or not getattr(trace, "complete", True):
        return None
    if len(getattr(res, "processes", None) or []) != 1:
        return None
    missing = []
    for name, real, rec in (("stdout", res.stdout or "", trace.stdout or ""),
                            ("stderr", res.stderr or "", trace.stderr or "")):
        n_real = len(real.splitlines())
        n_rec = len(rec.splitlines())
        if n_real > n_rec:
            missing.append(f"{n_real - n_rec} of {n_real} {name} lines")
    if not missing:
        return None
    return (f"run {label}: {' and '.join(missing)} reached the terminal without passing through a stream "
            f"forkpoint records (written by a C extension or through a re-opened descriptor); they are "
            f"not compared")


def nothing_recorded(command: str, runs: list) -> bool:
    """True (after explaining why on stderr) when no run recorded a single
    step: then there is nothing to compare, and "no divergence" would be a
    lie (typically a typo in the script name, or code outside --root).
    ``runs`` = [(label, RunResult|None, Trace)]."""
    if any(t.n_steps for _, _, t in runs):
        return False
    what = "nothing was recorded" if command == "record" else "nothing to compare"
    ended = [(res is not None and res.timed_out) or bool(t.header and not t.complete) for _, res, t in runs]
    if all(ended):
        # the recorder buffers its events: a process killed (--timeout) or ended by
        # os._exit before the first flush leaves a trace with no steps, although
        # code ran (it may have hung, e.g. a deadlock)
        _err(f"forkpoint {command}: {what}: no run wrote a recorded step before it was ended "
             f"(0 steps in the trace{'s' if len(runs) > 1 else ''}; code may have run and then hung)")
    else:
        _err(f"forkpoint {command}: {what}: no run executed any code under the project root "
             f"(0 steps recorded)")
    abrupt = False
    for label, res, t in runs:
        why = ""
        if res is not None and res.timed_out:
            why = " (killed by --timeout)"
            abrupt = True
        elif t.header and not t.complete:
            why = " (the trace has no footer: the process ended abruptly, e.g. os._exit() or killed)"
            abrupt = True
        if res is None:
            if why:
                _err(f"  {label}:{why}")
            continue
        tail = [ln for ln in (res.stderr or "").strip().splitlines() if ln.strip()][-3:]
        if res.exit_code not in (0, None) or tail or why:
            code = "timed out" if res.timed_out else f"exit {res.exit_code}"
            _err(f"  {label}: {code}{why if not res.timed_out else ''}" + "".join(f"\n    {ln}" for ln in tail))
    if abrupt:
        _err("  events still buffered when a process is killed or calls os._exit() are lost")
    else:
        _err("  check the command, the working directory and --root")
    return True


# ---------------------------------------------------------------- run / diff
def cwd_snapshot() -> dict:
    """{relative path: (mtime_ns, size)} of the files in the working directory
    (bounded; ``modes.flaky._cwd_snapshot``)."""
    from forkpoint.modes.flaky import _cwd_snapshot

    try:
        return _cwd_snapshot(os.getcwd())
    except OSError:
        return {}


def state_write_warning(writer: str, before: dict, after: dict, reader: str) -> Optional[str]:
    """A warning when the run ``writer`` created, changed or removed files in
    the working directory before the run(s) ``reader`` started (a cache file
    such as ``quote_cache.json`` written by run A and read by run B: the runs
    did not start from the same file-system state), else None (fixer round
    7)."""
    created = sorted(p for p in after if p not in before)
    changed = sorted(p for p in after if p in before and before[p] != after[p])
    removed = sorted(p for p in before if p not in after)
    if not (created or changed or removed):
        return None

    def names(xs: list) -> str:
        return ", ".join(xs[:3]) + (f" and {len(xs) - 3} more" if len(xs) > 3 else "")

    parts = []
    if created:
        parts.append(f"created {names(created)}")
    if changed:
        parts.append(f"changed {names(changed)}")
    if removed:
        parts.append(f"removed {names(removed)}")
    return (f"run {writer} {'; '.join(parts)} in the working directory before {reader} started, so the runs "
            "did not start from the same file-system state (a cache or state file left by an earlier run "
            "may be what differs); remove those files before each run to compare like with like")


def one_sided_start_failure(ra: RunResult, rb: RunResult, options: Options) -> Optional[tuple]:
    """``run``: exactly one of the two runs recorded no Python process (a
    command that is not Python, ``py -3.99`` with no such runtime, a command
    that could not start) while the other did: (ProcessTrace or None,
    ProcessTrace or None) with None for that run, so the report compares the
    good run against an empty one and its first warning names the failed run
    (``add_empty_run_warnings``). None when both or neither failed, or the
    good run's --process selector matches nothing (fixer round 7)."""
    if bool(ra.processes) == bool(rb.processes):
        return None
    try:
        if ra.processes:
            return select_process(ra, options.process), None
        return None, select_process(rb, options.process)
    except RecordingError:
        return None


def empty_trace(other: Trace) -> Trace:
    """A trace with no events standing for a run that recorded no process
    (``one_sided_start_failure``); it shares ``other``'s root so file paths
    stay comparable."""
    hdr = {k: v for k, v in (other.header or {}).items() if k in ("root", "cwd", "fp", "threads")}
    hdr["argv"] = []
    hdr["env"] = {}
    return Trace(path="", header=hdr, footer={"exit": None}, complete=True)


def run_mode(cmd_a: str | list, cmd_b: str | list, options: Options) -> int:
    """``forkpoint run CMD_A CMD_B``: record both (same PYTHONHASHSEED=0
    unless --vary-hashseed or the user set one), analyze, emit."""
    ca = split_command(cmd_a) if isinstance(cmd_a, str) else list(cmd_a)
    cb = split_command(cmd_b) if isinstance(cmd_b, str) else list(cmd_b)
    if not ca or not cb:
        _err("forkpoint run: two non-empty commands are required")
        return EXIT_USAGE
    env_extra: dict = {}
    if not options.vary_hashseed and "PYTHONHASHSEED" not in os.environ:
        env_extra["PYTHONHASHSEED"] = "0"
    tmp = make_temp_dir("run-")
    try:
        before = cwd_snapshot()
        ra = record_run(ca, options, tmp / "a", run_index=1, label="A", env_extra=env_extra)
        state = state_write_warning("A", before, cwd_snapshot(), "run B")
        rb = record_run(cb, options, tmp / "b", run_index=2, label="B", env_extra=env_extra)
        warn_runs(options, ra, rb)
        try:
            pa, pb = select_process(ra, options.process), select_process(rb, options.process)
        except RecordingError as e:
            one = one_sided_start_failure(ra, rb, options)
            if one is None:
                _err(f"forkpoint: {e}")
                return EXIT_RUN_FAILED
            pa, pb = one
        ta = read_trace(pa.path) if pa is not None else empty_trace(read_trace(pb.path))
        tb = read_trace(pb.path) if pb is not None else empty_trace(ta)
        if nothing_recorded("run", [("A", ra, ta), ("B", rb, tb)]):
            return EXIT_RUN_FAILED
        info_a, info_b = run_info_from(ra, pa, ta, "A"), run_info_from(rb, pb, tb, "B")
        out_dir = options.out_dir("run")
        if options.keep_traces:
            info_a.trace, info_b.trace = _keep_trace(pa, out_dir, "a"), _keep_trace(pb, out_dir, "b")
        report = analyze(ta, tb, mode="run", options=options, run_a=info_a, run_b=info_b)
        add_empty_run_warnings(report, [("A", ra, ta), ("B", rb, tb)])
        if state and report.divergences:
            report.summary.warnings.insert(0, state)
        maybe_explain(report, options)
        return emit(report, options, out_dir)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def diff_mode(path_a: str, path_b: str, options: Options) -> int:
    """``forkpoint diff A.fptrace B.fptrace``: analyze existing traces."""
    for p in (path_a, path_b):
        if not Path(p).is_file():
            _err(f"forkpoint diff: no such trace file: {p}")
            return EXIT_USAGE
    ta, tb = read_trace(path_a), read_trace(path_b)
    if not ta.header:
        _err(f"forkpoint diff: not a forkpoint trace: {path_a}")
        return EXIT_USAGE
    if not tb.header:
        _err(f"forkpoint diff: not a forkpoint trace: {path_b}")
        return EXIT_USAGE
    if nothing_recorded("diff", [("A", None, ta), ("B", None, tb)]):
        return EXIT_RUN_FAILED  # two empty recordings: "no divergence" would be a lie
    info_a, info_b = run_info_from(None, None, ta, "A"), run_info_from(None, None, tb, "B")
    report = analyze(ta, tb, mode="diff", options=options, run_a=info_a, run_b=info_b)
    seed_warning = hashseed_warning(ta, tb)
    if seed_warning:
        report.summary.warnings.insert(0, seed_warning)
    maybe_explain(report, options)
    return emit(report, options, options.out_dir("diff"))


def hashseed_warning(ta: Trace, tb: Trace) -> Optional[str]:
    """``diff``: a warning when the two traces were not recorded with the same
    fixed PYTHONHASHSEED (from their headers' env): set iteration and other
    hash-dependent orders may then differ for that reason alone. None when
    both pinned the same seed."""
    def seed(t: Trace):
        v = ((t.header or {}).get("env") or {}).get("PYTHONHASHSEED")
        return None if v in (None, "", "random") else str(v)

    sa, sb = seed(ta), seed(tb)
    if sa is not None and sa == sb:
        return None
    if sa is None and sb is None:
        what = "neither trace pinned PYTHONHASHSEED"
    elif sa is None or sb is None:
        what = f"only trace {'B' if sa is None else 'A'} pinned PYTHONHASHSEED ({sa or sb})"
    else:
        what = f"the traces were recorded with different PYTHONHASHSEED values ({sa} vs {sb})"
    return (f"{what}: set iteration and other hash-dependent orders may differ for that reason alone "
            f"(`forkpoint record` pins PYTHONHASHSEED=0 unless --vary-hashseed)")


def maybe_explain(report: DiffReport, options: Options) -> None:
    """Attach a Claude explanation when --explain was given. Failures are
    reported on stderr and never abort the diff."""
    if not options.explain:
        return
    try:
        from forkpoint import explain

        report.explain = explain.explain_report(report, model=options.model, redact=bool(options.redact))
    except explain.ExplainError as e:  # type: ignore[attr-defined]
        _err(f"forkpoint: explain: {e}")
