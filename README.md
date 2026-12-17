# forkpoint

**Two runs of one program. forkpoint finds the exact statement where they
stopped agreeing, and the value that caused it.**

The test passed yesterday and fails today. The nightly job fails one night in
three with the same input. The invoice for one customer is off by 22.43 and the
two CSV exports look identical. You know the *symptom*: two runs that should
behave the same and don't. What you want is the first point where they
actually went different ways, and why.

forkpoint is a differential debugger for Python. It records both runs
statement by statement, lines them up by call tree and loop iteration (not by
time or line number, so an extra loop iteration or a shifted line does not
throw it off), reports the **first divergence** (a branch taken differently, an
extra call, an extra loop iteration, an exception, a different value) and walks
the data and control dependencies **backward to the origin**: an input file and
line, an environment variable or argument, hash/set ordering, the clock,
randomness, or the line of code that changed between two commits.

Standard library only. Python 3.12+ (`sys.monitoring`). Windows, macOS, Linux.
You get a terminal report and a self-contained HTML "subway map" viewer that
works offline.

![The HTML viewer on the flaky demo: the subway map of both runs, the fork at run_report.py:24, both runs' source and locals, and the causal chain back to the set iteration order](docs/img/viewer-flaky.png)

## Quickstart (60 seconds)

```
git clone <this repository> forkpoint
cd forkpoint
pip install -e .          # installs the `forkpoint` command; no dependencies
forkpoint demo            # runs four bundled bugs and opens their reports
```

`forkpoint demo --no-open` prints the terminal reports only, and
`forkpoint doctor` checks your setup (Python, `sys.monitoring`, git, console,
recorder injection). Then point it at your own program:

```
forkpoint run "python app.py input_ok.csv" "python app.py input_bad.csv"
forkpoint flaky -- python job.py
forkpoint git HEAD~1 HEAD --mask-re "in \d+(\.\d+)?s\b" -- python -m pytest tests/test_totals.py
```

(The `--mask-re` hides the test runner's "in 0.07s" timing line, which
always differs; see [`flaky`](#flaky-a-command-that-sometimes-fails).)

`python -m forkpoint …` works too, except in a directory that has its own
`forkpoint.py` or `forkpoint/` package, which `-m` would pick up first (use
the `forkpoint` command or `python -P -m forkpoint` there; the program under
test can always import its own `forkpoint` module).

## What it looks like

A nightly CRM roll-up that fails on some nights (`examples/dedupe`).
`forkpoint flaky` reruns it with a different hash seed each time until it has
one passing and one failing run, then diffs the pair (captured from a real
run):

```
> forkpoint flaky -n 30 -- python run_report.py
forkpoint 1.0 · flaky hunt · 30 runs max · PYTHONHASHSEED varied per run
 runs  ■□·············   2/30   pass 1  fail 1   → pair: #1 PASS vs #2 FAIL
╭─ forkpoint · flaky ──────────────────────────────────────────────────────────╮
│ Run A  #1  PASS  exit 0   seed 1187   859 steps   python run_report.py       │
│ Run B  #2  FAIL  exit 1   seed 2374   861 steps   python run_report.py       │
│                                                                              │
│ Runs agree for 651 steps, then `tied` differs; later FORK                    │
│   run_report.py:24  in main()                                                │
│   CONTROL  A → line 28 (past the block)    B → line 25 (then)                │
│   because  `missing` was  False (A)  vs  True (B)                            │
│                                                                              │
│ Causal chain (newest → oldest)                                               │
│   run_report.py:24  if missing:                                              │
│   run_report.py:23  missing  []  vs  ['Acme Corp']                           │
│   report.py:22      return [c.name for c in customers if c.name not in bill… │
│   run_report.py:23  customers  [Customer(name='Gl…  vs  (differs later)      │
│   … 3 more steps                                                             │
│   dedupe.py:73      customer  …ame='ACME Corp', a…  vs  …ame='Acme Corp', a… │
│   dedupe.py:72      name  'ACME Corp'  vs  'Acme Corp'                       │
│   dedupe.py:66      return tied[0]                                           │
│   dedupe.py:65      tied  ['ACME Corp', 'Acme C…  vs  ['Acme Corp', 'ACME C… │
│   ⟶ ORIGIN: set iteration order (string hash randomization)  (dedupe.py:65)  │
│                                                                              │
│ The runs never rejoin after the fork.                                        │
│ Output differs at stdout line 3, col 2                                       │
│   A │ ACME Corp                             3  Phoenix, Tucson               │
│   B │ Acme Corp                             3  Phoenix, Tucson               │
│        ^                                                                     │
│   1 more stdout line differs (21)                                            │
│ stderr differs too at line 1, col 1                                          │
│   A │ (no stderr output)                                                     │
│   B │ ERROR: no billing account for customer 'Acme Corp'                     │
│       ^                                                                      │
│                                                                              │
│ A,B ═════════════════════════════════════════════╦━━━━━━━━ A ━━━━━━━━ exit 0 │
│                                                  ╚──────── B ──────── exit 1 │
│                                                                              │
│   52 divergences (47 VALUE, 1 CONTROL, 1 EXTRA ITERATION, 2 OUTPUT, 1 EXIT)  │
│   99% of steps aligned                                                       │
│                                                                              │
│ Reproduce fail:  PYTHONHASHSEED=2374 python run_report.py                    │
│ Report: …oknows\examples\dedupe\.forkpoint\2026-12-17_1447_flaky\report.html │
╰──────────────────────────────────────────────────────────────────────────────╯
```

Eleven links lead from the failing `if` back to the line that picks "the
first spelling seen" out of a `set`: `tied = [s for s in spellings if len(s)
== longest]` in `dedupe.py`. `report.html` shows the same thing as a subway
map you can scrub step by step, with both runs' source, locals, call stacks
and output side by side.

The `git` demo (a unit test that passed at `HEAD~1` and fails at `HEAD`)
in the viewer: run A executes one more loop iteration than run B, and the
causal chain ends at the edited `for` line, shown in both revisions.

![The HTML viewer on the git demo: an extra loop iteration in A, the two revisions side by side and the CODE origin, the edited for line](docs/img/viewer-git.png)

### The demos

```
forkpoint demo            # all four: prints four reports, opens them in the browser
forkpoint demo invoice    # one of: flaky | race | invoice | git
forkpoint demo --no-open  # terminal only
```

| demo | example | the bug | what forkpoint reports |
|---|---|---|---|
| `flaky` | `examples/dedupe` | a tie broken by "first spelling seen" in a set | CONTROL in `main()`, origin **set iteration order** |
| `race` | `examples/race_cache` | a price-cache TTL that expires between quote and charge | CONTROL at the TTL check, origin **`time.time()`** |
| `invoice` | `examples/invoice` | `EU ` with a trailing space in one CSV row | CONTROL in `shipping_cost()`, `'EU'` vs `'EU␠'`, origin **`data/bad.csv` line 4** |
| `git` | `examples/regression` | `range(0, n)` → `range(1, n)` plus a 4-line shift | EXTRA ITERATION `i=0` in A, origin **the edited `for` line** |

Each example directory has a README with the story. The demos take a few
seconds in total and never touch the network.

## Modes

| command | what it does |
|---|---|
| `forkpoint run "CMD A" "CMD B"` | record two commands (different inputs, flags, environments) and diff them |
| `forkpoint flaky -- CMD` | rerun a command until it has passed and failed, then diff a pass with a fail |
| `forkpoint git REV_A REV_B -- CMD` | run a command at two git revisions and diff |
| `forkpoint record -o FILE -- CMD` | record one run to a trace file (`.fptrace`, or `.fptrace.gz`) |
| `forkpoint diff A.fptrace B.fptrace` | diff two recorded traces |
| `forkpoint view REPORT [--serve]` | reopen a report; `--serve` adds step loading and "walk from here" |
| `forkpoint explain REPORT` | ask Claude to explain a report (optional, see below) |
| `forkpoint demo [flaky\|race\|invoice\|git\|all]` | run the bundled examples |
| `forkpoint doctor` | check the environment |

### `run`: two commands

```
forkpoint run "python invoice.py data/ok.csv" "python invoice.py data/bad.csv"
```

Each command is one string (`forkpoint run -- "cmd A" "cmd B"` works too, with
options before `--`; unquoted words get a usage error that shows the quoted
form). Both runs get `PYTHONHASHSEED=0` (unless you set it, or pass
`--vary-hashseed`), so hash order is not a difference you did not ask for.
`python`/`py` is replaced by the interpreter forkpoint runs on (`--no-rewrite`
to keep it; forkpoint warns when that replaces an interpreter version you
asked for, such as `py -3.12`). On Windows a command string is split like the
C runtime splits a command line, so `--name="a b"` reaches the program as
`--name=a b`.

To give one run different environment variables, start its command with
`NAME=value` words (commands run without a shell, so forkpoint sets them
itself; they win over the inherited environment). The words are split like
the rest of the command: on Windows a value with spaces needs double quotes
(`API_KEY="a b"`), elsewhere POSIX quoting applies:

```
forkpoint run "python -m app.cli logs" "SLOW_MS=200 DEBUG=1 python -m app.cli logs"
```

The same prefix works for `record`, `flaky` and `git` commands. When run A
creates or changes files in the working directory that run B then finds, the
report warns that the runs did not start from the same file-system state.

### `flaky`: a command that sometimes fails

```
forkpoint flaky -n 30 --mask-re "in \d+(\.\d+)?s\b" -- python -m pytest tests/test_report.py -x
forkpoint flaky --fail-if-output "Traceback" -- python job.py   # failure without an exit code
forkpoint flaky --parallel 4 -n 100 -- python job.py
```

forkpoint reruns the command (at most `-n`, default 30) until it has passed
and failed at least once, then diffs the closest pass with the first fail. A
run fails when `--fail-if-output` matches, it times out, `--pass-if-output`
does not match, or it exits non-zero (in that order).

Every run gets its own `PYTHONHASHSEED` and `FORKPOINT_RUN_INDEX=<n>`, both
shown in the report with a copy-pasteable "Reproduce fail" line in your
shell's syntax (POSIX, PowerShell `$env:PYTHONHASHSEED='2374'; python job.py`
or cmd, from the shell that started forkpoint; `FORKPOINT_SHELL=posix|powershell|cmd`
overrides the guess). When the failure comes from an unseeded random number
generator, the clock or object identities (also reached through an unset
variable's fallback, `os.environ.get("SEED", random.randrange(1000))`), the
report says the seed does not pin it instead of printing a command that may
pass.

`--parallel K` runs share the working directory: a program (or test suite)
that writes files relative to it (a cache, a report, a lock file) can see
another run's files, so a failure may come from the overlap rather than from
the program. forkpoint warns (on stderr and in the report) when files in the
working directory were created or changed during a `--parallel` hunt; rerun
without `--parallel` to confirm. Sequential runs share it too: when a run
before the failing one created or changed files there, the report warns and
the reproduce line says it needs those files.

`flaky` exits `3` when every run failed (the command is broken, not flaky; the
child's failure lines are shown: unittest `FAIL:` / `ERROR:` headers, pytest
`FAILED` / `E` lines, exception lines, and its last lines) or when no run
executed any code under the project root. "Never failed" exits `0`.

**Test runners print how long they took** (pytest's `1 passed in 0.07s`,
unittest's `Ran 3 tests in 0.002s`). Two runs never take exactly the same
time, so that line is an output difference of its own, even when the tests
behave identically. `--mask-time` masks it: besides timestamps and epoch
values it masks durations (`0.07s`, `in 0.002s`, `0.123 seconds`, `12 ms`,
`250us`, `2 min`) and clock times (`0:00:01.25`). A narrower alternative is
`--mask-re "in \d+(\.\d+)?s\b"` as in the examples here. Output that a library
writes (unittest's progress dots, pytest's summary) is attributed to the
statement of yours that called the library (`unittest.main()`); when a test
callback of yours behaved differently before it, the causal chain continues
into that callback, otherwise its origin says "written by library code called
from …".

### `git`: a regression between two commits

```
forkpoint git HEAD~1 HEAD --mask-re "in \d+(\.\d+)?s\b" -- python -m pytest tests/test_totals.py::test_sum
forkpoint git v1.4.0 main --repo ../service -- python -m unittest
```

Both revisions are checked out in temporary `git worktree`s (your checkout is
untouched; `--keep-worktrees` keeps them), the command runs in each, and line
numbers are mapped between the two versions of every file, so code that merely
moved does not count as a difference while edited lines are reported as the
origin. Renamed files and functions, added imports, reformatting and loops
rewritten as comprehensions are recognized as code-only changes.

### `record` and `diff`: record now, compare later

```
forkpoint record -o good.fptrace -- python app.py
forkpoint record -o bad.fptrace.gz -- python app.py --new-cache
forkpoint diff good.fptrace bad.fptrace.gz
```

`record` pins `PYTHONHASHSEED=0` like `run` (unless you set it or pass
`--vary-hashseed`); `diff` warns when the two traces were not recorded with
the same fixed seed, because set order can then differ for that reason alone.

### `view`: look at a report again

```
forkpoint view .forkpoint/2026-12-17_1412_flaky            # opens report.html
forkpoint view .forkpoint/2026-12-17_1412_flaky --serve    # lazy step loading + "walk from here"
```

Reports land in `.forkpoint/<date>_<time>_<mode>/` (`--out DIR` to choose):
`report.html` (self-contained, no external resources), `report.fpdiff.json`
(the same data, documented schema) and, with `--keep-traces`, the two traces
that `view --serve` needs to load any step and walk back from any step.
`--json` prints the report as UTF-8 JSON on stdout instead of the box.

## Reading a report

**The fork** is the first divergence in time that changes *behaviour*. The
headline counts the steps before the first difference of any kind; when
something already differed before the fork (a parsed argument), it names it:
"Runs agree for N steps, then `limit` differs; later FORK". Output counts
from when it was written and an exception from when it was raised, so
`print(f(x))` or a failing `assertEqual(f(x), ...)` whose difference comes
from a branch inside `f` gives just "Runs agree for N steps, then FORK".

| kind | meaning |
|---|---|
| `CONTROL` | the same statement took a different branch (`then` / `else` / `elif`, loop body vs exit, `case`, `except` handler); shows the condition and its value on each side |
| `EXTRA_ITERATION` | one run ran a loop iteration the other did not (iterations are paired by their loop variables, so it is the *right* iteration) |
| `EXTRA_CALL` / `MISSING_CALL` | a call (with its whole subtree) only in B / only in A |
| `EXCEPTION` | an exception raised on one side only, or a different exception; one divergence per exception, however many frames it unwinds. The brief says where it ended: caught by your code, "propagates out of the recorded code, caught by library code" (a failing assertion in a unittest test), or "uncaught ... ends the program with a traceback" |
| `VALUE` | the same step wrote a different value; the fork only when no behaviour differs and the value reaches the output, the exit code or a top-level return |
| `OUTPUT` | stdout/stderr differ (first differing character, attributed to the step that printed it) |
| `EXIT` | exit codes differ, or one run was truncated or killed |

Later divergences that are only consequences of an earlier one are marked
*downstream* and folded away. Divergences are grouped into **regions** that
open at a fork and close where the runs **rejoin**: control flow reconverges,
i.e. both runs execute the same aligned statement again (values may still
differ there; such differences show up as their own, often downstream,
`VALUE` divergences). The terminal lists the remaining ones under **Also**:
not those inside the fork's region or on its causal chain (they are part of
the fork's story), and a row whose own chain ends at the fork's origin (the
same branch again in a later iteration) says *(same origin)*, so a second,
unrelated bug stands out.

**Internal differences only.** When no behaviour differs (no `CONTROL`,
`EXTRA_*`, `EXCEPTION`, `OUTPUT` or `EXIT` divergence) and no differing value
reaches the output, the exit code or a top-level return (a `time.time()`
stored but never printed, a `Thread` object in scope), the report says "Runs
behave identically; N internal values differ (e.g. …)", lists those values
with their origins and exits `0`. With `--strict` it exits `1` for any
difference.

**The causal chain** goes newest to oldest. Each link is a statement and the
variable whose value differed (`data`), a parameter traced to its call site
(`param`), a return value traced into the callee (`return`), or the branch
that decided whether a statement ran at all (`control`). It ends at an
**origin**.

### Origins

| origin | recognized from |
|---|---|
| INPUT | `open()` reads, file objects, `csv` rows (with the file and line number), `input()`, `sys.stdin`, `json.load`, `Path.read_text`; the file-system state (`os.path.exists`, `Path.exists()`, `os.stat` ...: a file one run created) |
| ENV | `sys.argv`, `os.environ`, `os.getenv`, `argparse` |
| SET_ORDER | iterating, `next(iter())`, `pop()`, `list()`/`join()` of a set or frozenset (string hash randomization) |
| FS_ORDER | `os.listdir`, `os.scandir`, `os.walk`, `glob`, `Path.iterdir/glob/rglob` without `sorted()` |
| TIME | `time.time/perf_counter/monotonic/…`, `datetime.now/utcnow/today`, `date.today` |
| RANDOM | `random.*`, `secrets.*`, `uuid.uuid1/uuid4`, `os.urandom`, draws from a `random.Random()` / numpy generator instance; when the generator was seeded with a value that differs, the chain continues through the seed |
| IDENTITY | `id()`, `hash()`, `os.getpid()`, `threading.get_ident()`, default object reprs |
| CODE | git mode (or two different scripts): the origin line was edited between the two versions (shows both texts) |
| UNKNOWN | equal inputs, different result, nothing recognizable (for example an opaque C call); said honestly, with the reason when one is known: another thread changed the value, output written by library code, a shared mutable object, a caller that is not recorded, output written after `--max-steps` |

Values are shown the way a proofreader would mark them: `'EU␠'` has a trailing
space; tabs, newlines and non-breaking spaces are visible too.

## Exit codes

| code | meaning |
|---|---|
| `0` | no divergence, or the runs **behave identically** (same steps, output and exit code) and only internal values differ; `flaky`: the command never failed; `doctor`: all checks passed (a missing git is only a warning) |
| `1` | divergence found (also with `--strict` when only internal values differ) |
| `2` | usage error (bad arguments, an invalid regex, not a git repository, an unknown revision) |
| `3` | recording or run failure: neither run executed any code under the project root (a mistyped script name: forkpoint shows the child's error instead of reporting "no divergence"), `record` of a run that recorded no step and failed or timed out, `diff` of two empty traces, `flaky` when every run failed, a failing `doctor` check, git missing or failing |
| `130` | interrupted (Ctrl-C); `flaky` instead diffs the pass/fail pair found so far, when it has one |

When only one of the two runs recorded nothing, or one command started no
Python at all (`py -3.99` with no such runtime, a command that is not Python),
the report compares the other run against an empty one, its first warning
says so (with that run's exit code and stderr line) and the exit code is `1`.

## Options

Shared by `run`, `flaky`, `git`, `diff`, `record` and `demo`. Most are also
settable as `FORKPOINT_<NAME>` environment variables (the command line wins;
for example `FORKPOINT_MASK=ts,now`, `FORKPOINT_MASK_TIME=1`,
`FORKPOINT_BUILTIN_MASKS=0`); `--root` and `--out` are `FORKPOINT_ROOT_DIR`
and `FORKPOINT_OUT_DIR`, and `--json`, `--explain` and `--redact` have no
environment form. `FORKPOINT_MAX_VARS` (64) caps the variables recorded per
frame.

| option | effect |
|---|---|
| `--root DIR` | project root: only code under it is recorded (default: cwd; the worktree in git mode) |
| `--include GLOB` / `--exclude GLOB` | always / never record files matching GLOB |
| `--mask NAME` | ignore a variable everywhere (repeatable) |
| `--mask-re REGEX` | replace matches by `…` in values and output before comparing |
| `--mask-time` | also mask ISO timestamps (including the logging module's default `2026-12-17 10:39:29,701`), epoch-like floats, clock times and durations (`0.07s`, `12 ms`, `0.123 seconds`) |
| `--no-builtin-masks` | compare addresses, `id=` and temp paths too |
| `--float-tol TOL` | floats equal within `TOL` (absolute and relative), in values and in printed output; two ints still compare exactly |
| `--strict` | exit `1` even when the runs behave identically and only internal values differ |
| `--max-steps N` | stop recording after N steps (2,000,000; the report says so) |
| `--repr-len N`, `--max-elems N`, `--max-depth N` | how much of each value is displayed (hashes always cover the whole value) |
| `--threads main\|all` | record only the main thread (default) or all threads |
| `--process N\|REGEX` | which recorded Python process to diff (default: the first): an ordinal, or a regex searched in the process's command line (`-m jobs.worker` included) |
| `--timeout SEC` | kill the whole process tree after SEC seconds (300) |
| `--vary-hashseed` | `run`, `record`: do not pin `PYTHONHASHSEED=0` |
| `--no-rewrite` | do not replace `python`/`py` by the current interpreter |
| `--out DIR`, `--keep-traces`, `--gzip` | where reports go; keep the traces (for `view --serve`); compress them |
| `--no-open`, `--json`, `--ascii`, `--no-color`, `--width COLS`, `-q`, `-v` | output control |
| `--explain`, `--model`, `--redact` | ask Claude for an explanation (below) |

`flaky`: `-n/--runs N` (30), `--parallel K`, `--fail-if-output RE`,
`--pass-if-output RE`. `git`: `--repo DIR`, `--keep-worktrees`. `view`:
`--serve`, `--port N`. `forkpoint COMMAND --help` lists everything.

## How it works

**Recording.** The runner starts your command unchanged, with a
`sitecustomize` bootstrap on `PYTHONPATH`, so recording also works when the
program is started by pytest, a shell script, the `py` launcher or a
subprocess (every Python process gets its own trace, forked children and
multiprocessing workers included; `--process` picks which one to diff). The
recorder is a [PEP 669](https://peps.python.org/pep-0669/) `sys.monitoring`
tool: `PY_START`/`LINE`/`RETURN`/`YIELD`/`RAISE`/... events for
code under the project root only (library code is disabled per code object, so
it costs nothing after the first call). For every statement it records the
*changes* to the frame's locals since the previous statement. Values are
stored as a short display string plus a structural hash: containers are
hashed by content (sets and dicts order-independently), addresses, `id=` and
temp paths are masked, unchanged objects are skipped cheaply, and growing
lists, dicts and sets are re-hashed incrementally (amortized O(1) per step).
stdout/stderr writes are tapped and attributed to the statement that made
them. The trace is JSON Lines (`.fptrace`, optionally gzip).

**Execution indexing.** A step is identified by *where it is in the
execution*, not by when it ran: `main>main@59#1>bill_shipment@53#3>shipping_cost@31#1`
is "the first call of `shipping_cost` from line 31, inside the 3rd call of
`bill_shipment` from line 53 of `main()`, which the main module called at
line 59"; `subtotal@17#1[6:1]` adds "iteration 1 of the loop at line 6".
Two runs are compared index to index, so a run that does more work earlier
does not shift everything after it.

**Alignment.** Both traces become call trees whose frames contain *regions*:
loops (found with `ast`, including comprehensions) split into iterations. The
aligner diffs the children of matched frames with Myers' O(ND) algorithm
(patience-anchored beyond a cost cap), keyed by statement, callee and call
site, and pairs loop iterations by shape and loop-variable values first, so an
extra iteration at the front of a loop is reported as *that* iteration and not
as "every iteration differs". In git mode statement keys go through a line map
between the two revisions (an edited line still pairs with its old version).
The aligner is lazy and iterative (deep recursion in your program is fine).

**Classification.** One pass over the aligned stream finds every divergence
of the taxonomy above, the regions and rejoins, and marks downstream values
(a value is downstream when one of its inputs already differed). The headline
fork is the earliest behavioural divergence in time.

**Causal walk.** From the fork, the walker parses each involved statement
once (`ast`: uses, definitions, call arguments, branch conditions) and
repeatedly asks "which input of this statement already differed just before
it ran, and where was it last written?", in both traces at once. It follows
data dependencies, parameters to call sites, return values into callees,
object mutations into the callee that made them, globals and closures, and
control dependencies to the branch that decided whether a write happened.
When every input of a statement is equal but its result is not, that
statement is the origin, classified by the catalogue above. Chains are
precomputed for the fork, every independent divergence and every line of
output that differs, so the viewer can answer "where did this character come
from?" offline.

## Limitations

- **Overhead.** Every recorded statement costs Python-level work, so
  recorded code is much slower than normal: about 6 µs per statement that
  only touches numbers and strings, 15-20 µs for one that calls a function,
  and 30-70 µs for one that changes a list or dict (each changed value is
  re-fingerprinted). Tight numeric loops therefore run 50-300× slower
  (a 2,100-point k-means: 0.1 s plain, 6 s recorded); library code is not
  recorded. Use `--root`, `--include`/`--exclude` and `--max-steps` to focus
  on large programs, and a smaller input when hunting with `flaky`.
- **Python 3.12+** for forkpoint itself. A child process on an older Python
  falls back to a `sys.settrace` recorder (slower, no `except`-handled
  events).
- **Standard input**: a file or a finished pipe on forkpoint's stdin
  (`forkpoint run ... < in.txt`) is given to every recorded run; a terminal
  gives the program an empty stdin, so interactive `input()` does not work.
- **Your `__repr__` methods are called** to display objects: at most once
  per observed state of an object (a `__repr__` that changes its object, e.g.
  a call counter, settles after one call; an object without weak-reference
  support, e.g. a `__slots__` class without `__weakref__`, has its `__repr__`
  called once per recorded step that shows it). Their printed output is
  swallowed; other side effects are not. A `__repr__` of an object that holds a lock
  that is currently held (it would block) is not called: the object is shown
  by its fields (`<Stats _lock=<lock> hits=0 misses=1>`). A `__repr__`
  whose text depends on state outside its object (a class attribute, a
  module global) is not re-run when only that outside state changes, so
  the recorded text can lag until the object itself changes.
- **Signal handlers, `__del__` and recursion** behave as without
  forkpoint: a handler that runs while the recorder is busy is run right
  after (its `sys.exit()` or exception reaches your program), output printed
  by finalizers is recorded, and `sys.getrecursionlimit()` and the depth at
  which `RecursionError` is raised are your program's own (the recorder keeps
  120 extra frames for itself).
- **Big containers are checked at their ends first**: a list, dict or set
  of 257 to 10,000 elements is compared completely only every few steps
  (lists of up to 2,048 elements every step), so a change in its middle that
  keeps its length (`counts[w] += 1` for an old key) can show up to
  n/2,048 (lists) or n/256 (dicts, sets) steps late; appends, `pop()`, new
  keys and additions are seen at once. Containers of more than 10,000
  elements are compared by length and a sample, so in-place changes of
  unsampled elements can be missed.
- **One-line loops and comprehensions are one step**: their iterations cannot
  be aligned individually (multi-line loops can).
- **Threads**: only the main thread is recorded by default. `--threads all`
  records every thread (each thread's top-level function is aligned as its
  own root). A thread's or pool worker's arguments are traced back to the
  statement that started it (`Thread(target=worker, args=...)`,
  `ex.submit(f, x)`), and `future.result()` to the worker's return. A
  difference caused by another interleaving of threads ends its causal
  chain at "unknown origin: changed by another thread while this step ran";
  the chain does not reach the scheduling decision itself.
- **Output written around Python's streams** by C extensions or child
  processes (or through a duplicated descriptor, `os.dup(1)`) is not
  recorded; when the captured stdout has more lines than the recorded
  output, the report warns. `print`, `sys.stdout.write`,
  `sys.stdout.buffer.write`, `os.write(1/2, ...)`, a stdout re-wrapped with
  `io.TextIOWrapper(sys.stdout.detach(), ...)` or `open(sys.stdout.fileno(),
  "w")`, and the output of threads that are not recorded (attributed to no
  frame, so their causal chains are short) are.
- **`os._exit()`** ends the recording cleanly. Text still sitting in an
  unflushed `sys.stdout` buffer at that moment is in the trace although it
  never reached the terminal. A process killed from outside
  (`Pool.terminate()`, a timeout) keeps the events written up to its last
  return to library code (a Pool worker: its last finished task).
- **Chains stop after 32 links** (the report says "chain cut short"); the
  walk does not follow values through C extensions, files written and read
  back, or other processes.
- **`--float-tol` applies to numbers, not to containers**: two lists of
  floats that differ below the tolerance are still a VALUE difference (they
  are grouped under the same origin); the causal chain itself is walked (and
  shown, in the terminal and the viewer) with exact values. It never makes
  two different ints equal (`16105` vs `16849` differ under any tolerance).
  In printed output, lines that differ only in float literals within the
  tolerance (`mean 0.20000000000000004` vs `mean 0.19999999999999998`) count
  as equal; for other noise use `--mask-re`.
- **Coroutines** (`asyncio`): a coroutine's step is shown nested under the
  recorded frame that created it, not under the coroutine that awaited it
  (the event loop is library code and is not recorded).
- **Git refactors**: renamed files, renamed functions, added imports,
  functions moved or swapped within a module, statements reformatted over
  several lines, type annotations, and loops rewritten as comprehensions
  (also inlined into a call: `xs = [f(o) for o in os]; print(g(xs))` ->
  `print(g([f(o) for o in os]))`) are recognised as code-only changes
  (exit 0 when output and exit code match); a range over several commits
  walks through such refactored lines to the line that changed behaviour. A
  function that is renamed and whose call is moved into a rewritten statement
  in the same range can still show up as an extra call.
- **Time-dependent programs**: two runs always see different clock values;
  forkpoint reports them as VALUE differences (or masks them with
  `--mask-time` / `--mask NAME`) and points at the clock when it matters.
  The causal chain is walked without the time mask when a masked value is the
  cause (an `int(time.time())` window key). A patched clock (`time.time =
  FrozenClock(t)`) is not reported as the clock: the chain continues to where
  the patch got its value. A clock value that is never printed and never
  changes behaviour only makes the runs "behave identically" (exit `0`).
- **`FORKPOINT_RUN_INDEX` differs between runs** (`run`/`git`: A=1, B=2;
  `flaky`: the run number). A program that copies or prints its whole
  environment (`dict(os.environ)`) therefore differs by that entry even when
  the two runs are otherwise identical; the report then warns and suggests
  `--mask-re "FORKPOINT_RUN_INDEX\W+\d+"` (it masks printed output; a long
  environment dict stays an internal difference, exit `0`).

## Optional: ask Claude to explain a report

The report is complete without it. If you want a second opinion in plain
words (a hypothesis, a suggested fix, the steps that matter), install the
extra and give it credentials, either an API key or a login:

```
pip install "forkpoint[explain]"       # from a checkout: pip install -e ".[explain]"
export ANTHROPIC_API_KEY=...           # or: ant auth login
```

```
forkpoint explain .forkpoint/2026-12-17_1412_flaky --dry-run   # see exactly what would be sent
forkpoint explain .forkpoint/2026-12-17_1412_flaky
forkpoint flaky --explain -- python run_report.py              # explain right away
```

Only a digest is sent: the verdict, the fork, the causal chain with values
truncated to 120 characters, ±12 source lines around each fork/chain line,
the commands (paths relative to the project) and exit codes. No traces, no
full output. `--redact` replaces every value and string literal by its type
shape (`<str len=5>`), also in the verdict and narrative, drops comment
text from the source lines, and replaces command arguments, `--option=value`
values and `NAME=value` environment prefixes by placeholders (`TOKEN=<value>`).
Without `--redact`, commands are sent as typed. Use `--dry-run` to see the exact payload. The default model is `claude-opus-5-5` (`--model`
to change). The answer is shown in the terminal box and embedded in the HTML
report. `forkpoint explain` exits `2` when the SDK or credentials are missing
and `3` when the API call fails; a failing `--explain` never aborts the diff.

## Contributing and testing

```
pip install -e .
python -m unittest discover -s tests -t .              # about 1,000 tests, a few minutes
FORKPOINT_SLOW=1 python -m unittest discover -s tests -t .   # adds the performance tests
```

Everything is offline and deterministic; the git-mode tests need `git` on
`PATH`. CI (`.github/workflows/ci.yml`) runs the suite on Linux, macOS and
Windows with Python 3.12, 3.13 and 3.14. The core must stay standard-library
only (`anthropic` is imported lazily, by `forkpoint explain` only).

The design is in `docs/SPEC.md`; the interfaces, trace format and report
schema are in `docs/INTERFACES.md` (which wins where the two disagree).
Changes are listed in `CHANGELOG.md`.

## License

MIT. See [`LICENSE`](LICENSE).
