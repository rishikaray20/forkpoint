# Changelog

All notable changes to forkpoint are documented here. The project follows
[semantic versioning](https://semver.org/).

## 1.0.0 (2026-12-17)

First public release.

### Modes

- `forkpoint run "cmd A" "cmd B"`: record two commands (different inputs,
  flags or environment variables via leading `NAME=value` words) and diff them.
- `forkpoint flaky -- cmd`: rerun a command with a different `PYTHONHASHSEED`
  per run until it has passed and failed, then diff the pair. Supports
  `--parallel K`, `--fail-if-output` / `--pass-if-output` and prints a
  copy-pasteable "Reproduce fail" line in your shell's syntax.
- `forkpoint git REV_A REV_B -- cmd`: run a command at two revisions in
  temporary git worktrees and diff, with line numbers mapped between the two
  versions (moved code, renamed files and functions, reformatting and other
  code-only refactors are recognized).
- `forkpoint record` / `forkpoint diff`: record now (`.fptrace`, optionally
  gzip), compare later.
- `forkpoint view [--serve]`: reopen a report; `--serve` adds lazy step
  loading and "walk from here" for any step.
- `forkpoint explain`: optional plain-language explanation by Claude
  (`pip install "forkpoint[explain]"`), with `--dry-run` and `--redact`.
- `forkpoint demo [flaky|race|invoice|git|all]`: four bundled examples.
- `forkpoint doctor`: environment self-check.

### Analysis

- Recorder built on `sys.monitoring` (PEP 669), injected through a
  `sitecustomize` bootstrap so it also follows pytest, shell scripts, the `py`
  launcher, subprocesses, forked children and multiprocessing workers (fork,
  forkserver and spawn start methods), each into its own trace;
  `sys.settrace` fallback for child Pythons older than 3.12. Records per-statement local changes with content hashes
  (order-independent for sets and dicts, incremental for growing containers),
  stdout/stderr writes, exceptions and exit codes; optional all-thread
  recording.
- Alignment by execution index (call tree plus loop iterations) with Myers
  diff and patience anchors, so extra work earlier in a run does not shift
  everything after it.
- Divergence taxonomy: CONTROL, VALUE, EXCEPTION, EXTRA_CALL, MISSING_CALL,
  EXTRA_ITERATION, OUTPUT, EXIT, with regions, rejoins and downstream
  folding; runs that behave identically but differ only in internal values
  exit 0 (`--strict` to fail).
- Backward causal walk over data and control dependencies, parameters,
  return values, mutations, globals, closures, generators, coroutines and
  threads, ending at an origin: INPUT, ENV, SET_ORDER, FS_ORDER, TIME,
  RANDOM, IDENTITY, CODE or UNKNOWN (with the reason).
- Supports CPython 3.12, 3.13 and 3.14 (the CI matrix covers Windows, macOS and Linux).
- Masks for noise: built-in address/temp-path masks, `--mask`, `--mask-re`,
  `--mask-time` (timestamps, clock times, durations) and `--float-tol`.

### Reports

- Boxed terminal report (Unicode or `--ascii`, color, width-aware) with the
  fork, the causal chain, other independent differences, the first output
  difference and an ASCII subway map.
- Self-contained HTML viewer (no external resources) with a scrubbable
  subway-map timeline, both runs' source, locals, call stacks and output side
  by side, and a causal-chain panel for every differing output line. It fits
  any window from a phone to a wide monitor (one column on phones, two on
  tablets, three on laptops and up); on touch screens a tap on the map picks
  a step and a swipe scrolls it.
- `report.fpdiff.json` with a documented, deterministic schema; `--json`
  prints it on stdout.
