# forkpoint: technical spec

**Tagline:** *Two runs of one program. forkpoint finds the exact statement where they stopped agreeing, and the value that caused it.*

**Winner:** #0 forkpoint. It came first with two judges and is the strongest on usefulness, novelty as a shipped tool, and how well it can be verified.

**Grafted from runners-up (they fit the same design):**
- From #1 "because": **printed output is a way in.** The viewer shows both runs' stdout. The first differing character is highlighted, and clicking any differing character walks backward to the statement and values that produced it. The trailing-space `'EU '` invoice bug from #1 becomes the bundled run-mode demo.
- From #13 Pentimento: the idea of **character-level value diffs with visible whitespace** (`'EU␠'` vs `'EU'`). Values are shown the way a proofreader would mark them, not as two opaque reprs.

**Stack:** Python 3.14 standard library only, with no runtime dependencies. There is one self-contained HTML/CSS/JS/SVG viewer. It runs offline on Windows 11, macOS and Linux. The Claude integration is an optional extra (`pip install forkpoint[explain]`), and nothing in the core imports it.

---

## 1. The experience

### 1.1 Flaky mode, the headline demo
```
> forkpoint flaky -n 30 -- python examples/dedupe/run_report.py
forkpoint 1.0 · flaky hunt · 30 runs max · PYTHONHASHSEED varied per run
 runs  ■■■■■■■■■■■■□  13/30   pass 12  fail 1   → pair found, stopping
╭─ forkpoint ─────────────────────────────────────────────────────────────────╮
│ Run A  #4  PASS  exit 0   seed 1187   41,233 steps                           │
│ Run B  #13 FAIL  exit 1   seed 3117   41,240 steps                           │
│                                                                              │
│ Runs agree for 18,204 steps, then FORK                                       │
│   dedupe.py:41  in pick_canonical()  · loop @38, iteration 3                 │
│   CONTROL  A → line 42 (keep existing)    B → line 44 (replace)              │
│   because  `name.lower() == best.lower()` was  True (A)  vs  False (B)       │
│                                                                              │
│ Causal chain (newest → oldest)                                               │
│   dedupe.py:41  best      'ACME Corp'      vs 'Acme Corp.'                   │
│   dedupe.py:36  best = next(iter(candidates))                                │
│   dedupe.py:30  candidates = {…} (set, 4 items, same contents)               │
│   ⟶ ORIGIN: set iteration order (string hash randomization)                  │
│                                                                              │
│ Rejoins at report.py:77 after 7 divergent steps. 2 more divergence regions.  │
│ Output differs at stdout line 9 col 14:  'ACME Corp'  vs  'Acme Corp.'       │
│                                                                              │
│ A,B ══════════════════════════╦━━━ A ━━━╗═══════════════╦━ A ━╗═══ exit 0    │
│                               ╚─── B ───╝               ╚─ B ─┝━━━ exit 1    │
│ Reproduce fail:  PYTHONHASHSEED=3117 python examples/dedupe/run_report.py    │
│ Report: .forkpoint\2026-12-17_1412_flaky\report.html (opened in browser)     │
╰──────────────────────────────────────────────────────────────────────────────╯
```

### 1.2 The browser viewer
- **Top bar:** the verdict sentence, run chips (A amber, B cyan) with exit code, steps, seed and command, and buttons to jump to the fork, the root, and the output fork.
- **Subway map (SVG):** a horizontal timeline. While the runs agree they are drawn as one braided trunk (two 2px lines 3px apart). At each divergence the lines separate with smooth Bézier curves into an A track and a B track, then merge again where they rejoin. Station markers show function entries (depth ≤ 1, labeled), the first fork (pulsing red ring), exceptions (diamond), extra/missing calls (square), and output writes (small tick). Identical stretches are log-compressed so a 1M-step trunk still fits. A draggable playhead scrubs the timeline. A minimap below shows the full uncompressed run with divergence density.
- **Source panes (side by side):** each shows the current line for A and B. When both are in the same file and line, one pane is shown with two cursors. Lines on the causal chain have a gutter marker. In git mode, A and B show the file at each revision.
- **Variable panels:** locals for the current frame on each side. Each row is tagged `same`, `differs` (character-level diff with visible whitespace and float-delta badges), or `only in A`/`only in B`. Below that is the call stack of each side, with execution-index breadcrumbs.
- **Causal-chain panel:** cards linked by arrows, from the fork back to the origin. Clicking a card scrubs to that step.
- **Output panel:** stdout of A and B as a character diff. Clicking any differing character jumps to the step that printed it and shows its causal chain.
- **Keyboard:** `←/→` step, `Shift+←/→` previous/next divergence, `f` fork, `r` root, `o` output fork, `c` cycle chain, `/` search for a variable or line.
- **Theme:** a dark "transit map" look, with amber `#F5A524` for A, cyan `#22D3EE` for B, and off-white for the shared trunk. It respects `prefers-reduced-motion`.

### 1.3 The other modes
- `forkpoint run "python invoice.py data/ok.csv" "python invoice.py data/bad.csv"` shows a VALUE fork. B took `else: 100.0` because `region` was `'EU␠'`, and the origin is an input leaf `bad.csv` line 4.
- `forkpoint git HEAD~1 HEAD -- python -m pytest tests/test_totals.py::test_sum` runs both commits in temporary git worktrees, maps line numbers across the two versions, and reports `EXTRA ITERATION in A: loop at totals.py:18, iteration 1 (i=0)` (here the commit changed `range(0, n)` to `range(1, n)`; the edited loop header still pairs with its old version through the srcmap's modified-line pairing, see INTERFACES.md D29).

---

## 2. Architecture

```
forkpoint/                          (repo root)
  pyproject.toml                    no deps; [project.optional-dependencies] explain = ["anthropic"]
                                    console script: forkpoint = forkpoint.cli:main
  README.md
  forkpoint/
    __init__.py  __main__.py        `python -m forkpoint`
    cli.py                (350)  argparse subcommands, shared options, exit codes
    config.py             (120)  Options dataclass, defaults, env (FORKPOINT_*) merge
    winterm.py             (80)  UTF-8 reconfigure, VT-mode enable via ctypes, NO_COLOR, --ascii
    record/
      boot/sitecustomize.py (60) child bootstrap: chain to real sitecustomize, start recorder if FORKPOINT_OUT set
      recorder.py         (520)  sys.monitoring tool: frames, events, locals deltas, caps, filters
      settrace_rec.py     (180)  fallback for child Python < 3.12 (same output format); stage 11, optional
      fingerprint.py      (200)  value → display repr + structural hash, normalization of addresses
      stdio_tap.py         (90)  tee for sys.stdout/stderr → "O" events
      writer.py           (110)  buffered JSONL writer, interning tables, atexit/footer, crash-safe
      filters.py           (90)  user-code predicate (root dir, include/exclude globs, stdlib/site paths)
    tracefile/
      model.py            (160)  dataclasses: Trace, CodeInfo, Frame, Step, Call, Event kinds
      reader.py           (150)  stream-parse .fptrace(.gz) → Trace (frames tree + flat steps)
      varindex.py         (130)  per-frame variable timelines (bisect lookups of value at seq)
    align/
      myers.py            (160)  Myers O(ND) LCS with D-cap + patience-anchor fallback
      srcmap.py           (110)  line mapping between two versions of a file (git mode)
      regions.py          (220)  loop-header discovery via ast; per-frame region tree (loops/iterations)
      aligner.py          (420)  recursive call-tree + region alignment → AlignedPair stream
      normalize.py        (120)  masks, regexes, float tolerance, comparison of encoded values
      classify.py         (260)  divergence detection/classification, region/rejoin computation
    cause/
      defuse.py           (200)  ast: uses/defs per (file,line), call-site arg mapping, cached
      sources.py          (140)  catalogue of nondeterminism/input origins (ast pattern matching)
      walk.py             (260)  backward causal walk (data + control dependence), chain builder
    modes/
      runner.py           (240)  spawn a recorded child: env injection, python rewrite, timeout, tree-kill
      flaky.py            (140)  repeat runs, outcome classification, pair selection, seeds
      gitmode.py          (180)  worktrees, per-rev runs, srcmap construction, cleanup
    report/
      model.py            (100)  DiffReport dataclass ↔ JSON (.fpdiff.json)
      narrate.py          (150)  offline template sentences ("B took the else-branch because …")
      term.py             (330)  boxed ANSI report, char-diff rendering, ASCII subway, progress bars
      html.py             (140)  inline viewer assets + embed JSON safely → report.html
      viewer/ viewer.html (120)  viewer.css (300)  viewer.js (1400)
      server.py           (130)  optional --serve: http.server, /api/steps, /api/walk lazy endpoints
    explain.py            (180)  optional Claude integration (lazy import anthropic)
    demo.py               (150)  `forkpoint demo …`: builds temp git repo, runs bundled examples
  examples/
    dedupe/          run_report.py, dedupe.py, report.py, companies.txt   (flaky: hash order)
    race_cache/      race_cache.py (flaky: perf_counter TTL boundary)
    invoice/         invoice.py, rates.py, data/ok.csv, data/bad.csv       (run mode: 'EU ')
    regression/      make_repo.py (builds 2-commit repo: totals.py off-by-one + line shift)
  tests/   (≈1,300 LOC, unittest; also runs under pytest if installed)
    fixtures/ fx_*.py   test_*.py   (see §8)
```
Estimated size: about 5.6k LOC of product code (about 1.8k of it viewer) plus about 1.3k of tests.

**Data flow:** the CLI chooses a mode. The runner spawns the target command twice (or N times) with the recorder injected, which produces `a.fptrace` and `b.fptrace`. The reader turns those into `Trace`. The aligner produces `AlignedPair[]`. The classifier produces `Divergence[]`, `Region[]` and the fork. The walker turns those into `CausalChain[]`. All of that goes into a `DiffReport`, which is then written out by `term` (stdout), as `.fpdiff.json`, and as `report.html`.

---

## 3. Recording

### 3.1 Injection into the child process
The program under test is often not launched by forkpoint directly (pytest, scripts, `py` launcher), so recording uses a **`sitecustomize` bootstrap**:
- The runner sets these child environment variables:
  - `PYTHONPATH=<forkpoint>/record/boot` prepended to any existing value.
  - `FORKPOINT_OUT=<dir>`. Every recorded Python process writes `<dir>/p<ordinal>-<pid>.fptrace`.
  - `FORKPOINT_ROOT=<project root>` (the cwd, the worktree in git mode, or `--root`).
  - `FORKPOINT_OPTS=<json>` for caps, include/exclude and threads.
  - `FORKPOINT_PKG=<parent dir of forkpoint package>`.
  - `PYTHONUTF8=1`.
  - `FORKPOINT_RUN_INDEX=<n>` (useful to programs and to tests).
- `boot/sitecustomize.py` does the following:
  1. Inserts `FORKPOINT_PKG` on `sys.path`.
  2. Removes its own directory from a temporary path copy and uses `importlib.util.find_spec("sitecustomize")` on that copy. If a real `sitecustomize` exists (for example in a venv), it executes it, so the chain is preserved.
  3. If `FORKPOINT_OUT` is set, calls `forkpoint.record.recorder.start()` and registers `atexit` to call `stop()`.
- **Python-command rewrite:** if argv[0] is `python`, `python3`, `py` or `python.exe`, the runner replaces it with `sys.executable` and drops `py`-launcher version flags like `-3.14`. This avoids the Windows Store alias and version mismatches. `--no-rewrite` disables it.
- **Documented limitation:** `-I`/`-E` children ignore PYTHONPATH. `forkpoint doctor` and the runner detect a recorded process count of 0 and print a hint.
- **Primary process:** the root process (ordinal 0, the first to start) is the one diffed by default. `--process N|argv-regex` selects another. Child processes are recorded and listed in the report.

### 3.2 The sys.monitoring recorder
- `tool = first free of (DEBUGGER_ID, 3, 4, 5)` through `sys.monitoring.use_tool_id`.
- **Global events:** `PY_START | RAISE | RERAISE | EXCEPTION_HANDLED | PY_UNWIND | PY_THROW`.
- **On `PY_START(code, off)`:** if `code` is not yet classified, `filters.is_user(code.co_filename)`, with the result cached in a dict keyed by code object. Non-user code returns `sys.monitoring.DISABLE`. For user code, call `set_local_events(tool, code, LINE | PY_RETURN | PY_YIELD | PY_RESUME)` the first time, then push a frame record.
- **Getting the frame:** `sys._getframe(1)` inside the callback is the monitored frame. Stage-1 spike verifies this on 3.14, with fallback to `inspect.currentframe().f_back`. A per-thread shadow stack maps `id(frame)` to `fid`, an incrementing integer. Generators keep their `fid` across `PY_YIELD`/`PY_RESUME`.
- **Call site:** `frame.f_back.f_lineno` if the parent is user code, otherwise the nearest user ancestor's line with `via:"lib"`.
- **Locals deltas:** each frame keeps `last = {name: (id(v), enc)}`. On every LINE, RETURN or YIELD in that frame, iterate `frame.f_locals.items()`. Immutable scalar types (int, float, str, bytes, bool, None, small tuples of those) are skipped when `id` is unchanged. Everything else gets a fresh fingerprint. The event carries `d = {name: enc}` for changed or new names and `x = [names]` for deleted ones.
- **Delta semantics:** a delta observed at the event following step *k* is the effect of step *k*. The reader attaches deltas back to the producing step.
- **Module-level frames are traced** (their locals are the module globals), filtered to names not starting with `__`.
- **Threads:** main thread only by default (`threading.main_thread().ident`). `--threads all` adds `tid` to events, and alignment then runs per thread ordinal.
- **Caps:**
  - `--max-steps` (default 2,000,000): stop emitting and set `truncated` in the footer.
  - `--repr-len` (default 120).
  - `--max-elems` (64 per container) and `--max-depth` (3).
  - Per-frame variable cap of 64 names.
- **Stop:** `set_events(tool, 0)`, clear local events, `free_tool_id`, write the footer `{"k":"end", "exit": code-if-known, "steps": n, "truncated": bool, "ms": t}`. Exit code is captured through a `sys.exit` hook and `atexit`. The parent also records the real process exit code.

### 3.3 Value fingerprints (`fingerprint.py`)
`encode(v)` returns either:
- a JSON string, which is the full repr when the repr is ≤ repr-len and `v` is a scalar; or
- `[display, hash12, typetag]`, where `display` is a truncated repr and `hash12 = blake2b(canonical(v), digest_size=6).hex()`.

`canonical(v)` is a bounded deep walk:
- dict items are ordered by `repr(key)`;
- **set/frozenset are sorted canonically, so equal contents hash equal**;
- lists and tuples keep their order;
- user-class instances become `ClassName{field: canonical}` over `__dict__`/`__slots__` at depth ≤ 2;
- floats use `repr`;
- everything else falls back to `repr()` with `0x[0-9a-f]{6,}` replaced by `0x…`.

The display repr gets the same address scrubbing. Instance display reprs use the object's own `__repr__` when it is not the default `object.__repr__`, otherwise `<Entry expires=1734.0 key='a'>`. Any exception inside `repr` is replaced by `<unrepr-able Foo>`. The recorder must never crash the program.

`typetag` records the container kind, for example `set`. The causal walk uses it to recognize set-iteration origins.

### 3.4 Output tap
`sys.stdout`/`sys.stderr` are wrapped by `TeeStream(orig, emit)`. Each `write(s)` emits `["O", fid, "1"|"2", s]` attributed to the current user frame and step, then passes through. `isatty`, `encoding` and `fileno` are delegated.

---

## 4. Data formats

### 4.1 `.fptrace`: JSON Lines (gzip if the name ends in `.gz`)
```jsonc
{"k":"hdr","fp":1,"py":"3.14.0","argv":["run_report.py"],"cwd":"C:/…/examples/dedupe","root":"C:/…/examples/dedupe",
 "pid":9120,"ordinal":0,"env":{"PYTHONHASHSEED":"3117","FORKPOINT_RUN_INDEX":"13"},"t0":1766000000.12,"opts":{…}}
{"k":"code","id":3,"file":"dedupe.py","qual":"pick_canonical","first":28,"last":52}   // file is root-relative, '/' separators
["C",7,2,3,61,{"names":"['Acme Corp.', …]"}]     // Call: fid, parent fid, code id, call-site line (in parent), args delta
["L",7,30,{}]                                     // Line: fid, line, delta (effects of previous step in this frame)
["L",7,36,{"candidates":["{'ACME Corp', 'Acme Corp.', …}","9f3a1c0e22b1","set"]}]
["R",7,52,["'ACME Corp'"],{"best":"'ACME Corp'"}] // Return: fid, line, retval enc, final delta
["X",7,44,"ValueError","bad name ''"]             // Raise: fid, line, type, msg (truncated)
["H",7,47]  ["U",7,44]  ["Y",9,12,"3",{}]  ["Z",9,12]   // handled, unwind, yield, resume
["O",7,"1","ACME Corp\n"]                         // output write
{"k":"end","exit":1,"steps":41240,"truncated":false,"ms":812}
```
The order of lines is the global sequence number (`seq` is the 0-based index of each event line after the header). Code records are written lazily before first use.

### 4.2 `.fpdiff.json`: the report (also embedded in the HTML)
```jsonc
{
 "fp":1, "mode":"flaky", "created":"…",
 "runs":{"A":{"cmd":[…],"exit":0,"steps":41233,"seed":"1187","label":"#4 PASS","git":null},
         "B":{…}},
 "files":{"dedupe.py":{"A":"<source>","B":"<source>"}},       // only files touched by divergences/chain (cap 2MB total)
 "codes":{"A":{"3":{"file":"dedupe.py","qual":"pick_canonical"}}, "B":{…}},
 "summary":{"identical_prefix":18204, "fork": <DivergenceRef>, "root": <StepRef>, "output_fork": <OutputFork>|null,
            "verdict":"…sentence…", "counts":{"CONTROL":3,"VALUE":41,"EXTRA_CALL":1,…}},
 "divergences":[{"id":0,"kind":"CONTROL","a":{"seq":18205,"file":"dedupe.py","line":42,"ei":"main>pick_canonical@61#2[38:3]"},
                 "b":{"seq":18205,"line":44,…},"vars":[{"name":"best","a":…,"b":…}],"region":2,"group":"dedupe.py:41"}],
 "regions":[{"id":2,"a":[18205,18212],"b":[18205,18213],"fork_line":41,"rejoin":{"a":18213,"b":18214,"line":77}}],
 "chains":{"fork":[{"side":"both","seq":{"a":18204,"b":18204},"file":"dedupe.py","line":41,"var":"best",
                    "a":"'ACME Corp'","b":"'Acme Corp.'","edge":"data|control|param|return","note":"…"}, …,
                   {"origin":"SET_ORDER","label":"set iteration order (string hash randomization)","line":36}],
           "out:0":[…]},
 "timeline":{"segments":[{"t":"same","n":18204,"label":"main>load"},{"t":"fork","region":2,"na":7,"nb":8},…],
             "windows":[{"from":{"a":17950,"b":17950},"to":{"a":18460,"b":18461},
                         "steps":{"a":[[seq,fid,line,delta…]],"b":[…]},"stacks":{…}}]},
 "output":{"stdout":{"A":"…","B":"…","first_diff":{"line":9,"col":14,"a_seq":30111,"b_seq":30118}},
           "spans":{"A":[[start,end,seq],…],"B":[…]}},
 "explain":null | {"model":"claude-opus-5-5","summary":"…","hypothesis":"…","fix":"…","confidence":"medium","steps":[…]}
}
```
**Viewer data budget:** full step data is embedded only inside *windows* (±250 steps around each divergence and chain step, merged, capped at 60k steps per side). With `--serve`, the viewer can lazily fetch any range through `/api/steps?side=a&from=&to=`.

**Execution index string (`ei`):** `qual@callsiteLine#ordinal` per frame, joined by `>`, with `[loopHeaderLine:iteration]` suffixes. Example: `main>pick_canonical@61#2[38:3]`. This is how locations are reported to humans.

---

## 5. Algorithms

### 5.1 Loop regions (`regions.py`)
For each source file (opened with `tokenize.open`), `ast` collects loop headers: `For`, `AsyncFor` and `While` nodes give `(header_line, body_first, body_last)`. Comprehensions are their own code objects in ≤3.11, but are inlined from 3.12 onward, so they are treated as loops spanning their line range. The result is cached per (file, revision).

For one frame's item sequence (steps and calls in order), a stack machine builds a **region tree**:
- Reaching a loop header line `h` while not inside loop `h` opens `Loop(h)` and starts iteration 1.
- Reaching `h` again while inside it starts the next iteration.
- Reaching a line outside `[h, last]` closes the loop. Nested loops close innermost-first.
- An iteration's **shape** = hash of the sequence of child keys. Its **header value** = fingerprint of the variables written by the header step (the loop variable).

### 5.2 Alignment (`aligner.py`)
**Keys:**
- Step: `("L", mappedLine)`.
- Call: `("C", file, qual, mappedCallsiteLine)`.
- Loop: `("LOOP", mappedHeader)`.

`mappedLine` is the line itself in run/flaky mode. In git mode it is `srcmap.b_to_a(file, line)`, which comes from a Myers diff of the two file versions. Unmapped (changed) lines get the key `("Lnew", file, text-hash)`, so inserted or deleted lines never falsely match. Exception (INTERFACES.md D29): inside a replace hunk, an edited line that starts the same kind of statement at the same indentation as a removed line is paired with it and both get the key `("Lmod", file, a_line)`, so an edited loop header still aligns (required by the 8.3 git test).

```
align_frame(FA, FB):                     # FA, FB: region trees of matched frames
  return align_seq(FA.children, FB.children)

align_seq(xs, ys):
  script = myers(keys(xs), keys(ys))      # list of (=, -, +) ops
  for op in script:
    '=' on Step   → emit Pair(a, b)
    '=' on Call   → emit CallPair; recurse align_frame(child_a, child_b)
    '=' on Loop   → align_iterations(la, lb)
    '-' / '+'     → emit OnlyA / OnlyB (subtree attached for counting & display)

align_iterations(la, lb):
  pass 1: myers over (shape, header_value)   # value-aware: aligns i=1..4 with i=1..4, extra i=0 in B
  if matched < 50% of min(len): pass 2: myers over shape only
  leftover in same gap: pair by index (so a changed iteration diffs internally rather than as delete+insert)
  for each matched iteration: align_seq(it_a.children, it_b.children)
  unmatched iterations → ExtraIteration(side, index)
```
Myers runs with a D cap (default 2,000). If the cap is exceeded, the fallback is patience anchoring on keys unique to both sides, recursively, and then index pairing. This guarantees near-linear behaviour on very different runs. Root frames (module code of `__main__`) are matched by definition. The output is a lazy generator of `AlignedPair` in A-major order, so memory stays bounded.

### 5.3 Classification (`classify.py`)
The classifier walks the aligned stream in A-major order (B-only items are positioned at their insertion point) and emits:

| kind | condition |
|---|---|
| `VALUE` | matched Step/Call/Return whose normalized deltas, args or retval differ |
| `CONTROL` | inside a matched frame, a `-`/`+` gap of Steps follows a matched step (that step is the **branch point**; the next `=` is the **rejoin**) |
| `EXTRA_CALL` / `MISSING_CALL` | unmatched Call subtree |
| `EXTRA_ITERATION` | unmatched loop iteration (with side, header value, index) |
| `EXCEPTION` | Raise on one side only, or differing exception type/message at a matched point; also an unwind of different depth |
| `OUTPUT` | stdout/stderr text differs (char-level), attributed to writing steps |
| `EXIT` | exit codes differ / one run truncated or crashed |

**Comparison (`normalize.py`):** the two encodings are equal if:
- both hashes are present and equal, or
- the display strings are equal after masks are applied,
- with one exception: if both parse as floats, they are equal when `abs(a - b) <= max(abs_tol, rel_tol * max(|a|, |b|))`. Defaults are exact; `--float-tol 1e-9` relaxes it. (Fixer round 5, INTERFACES D49: two int displays always compare exactly; output lines that differ only in float literals within the tolerance are equal.)

**Masks:**
- `--mask NAME` ignores a variable everywhere.
- `--mask-re REGEX` substitutes `…` in display strings before comparing.
- Built-in masks are always on: addresses, `id=`, and temp paths (`%TEMP%`, `/tmp/…`).
- `--mask-time` additionally masks ISO timestamps and epoch-looking floats in [1e9, 3e9] (round 3: also clock times `12:34:56` and durations such as `0.07s`, `0.123 seconds`, `12 ms`).

**Regions:** consecutive divergences linked by containment (inside one CONTROL gap, or below a fork in the same parent frame) form a **Region** with `fork` and `rejoin` (or `null` if the runs never rejoin, for example a different exit).

**Headline selection:**
1. **fork** = the first non-VALUE divergence (CONTROL, EXCEPTION, EXTRA_*, EXIT). This is where behavior splits.
2. If there is none, the fork is the first VALUE divergence whose taint reaches output, a return value of a root-level frame, or the exit.
3. **identical_prefix** = number of matched, equal steps strictly before the earliest divergence of any kind.
4. **Taint suppression:** a VALUE divergence whose differing variable's last writer (§5.4) is itself a step with a VALUE divergence is marked `downstream:true`. It is counted but not listed as a separate group head, which keeps reports small.

### 5.4 Causal walk (`cause/`)
`defuse.py` parses each `(file, line)` statement once and caches:
- **uses**: Name loads; for `a.b.c` it records both `a` and the path `a.b.c`; subscript bases.
- **defs**: Name stores, including augmented assignment, for-targets, with-as, except-as and walrus.
- **calls**: callee names and their argument expressions mapped to the names they use.
- **branch**: whether the line is an `if`/`elif`/`while`/`assert`/`match` test or the condition of a ternary or comprehension.

`varindex.py` gives `value_at(frame, name, seq)` and `last_write(frame, name, before_seq) → step` by bisecting per-variable timelines built from the deltas.

```
walk(start_pair, max_len=12):
  chain = []; work = [(start_pair, uses_of(start_line) or differing vars)]
  while work and len(chain) < max_len:
    pair, names = work.pop(0)
    diffs = [n for n in names if value_at(A,…) != value_at(B,…)]       # normalized compare
    if not diffs and pair is CONTROL fork:                               # control dependence
        diffs = uses_of(branch_line)                                     # the condition's inputs
    for n in diffs (ordered by first-differs):
      wa, wb = last_write(A, n), last_write(B, n)
      if wa and wb:   # written in this frame
          if uses at write line are all equal across runs → ORIGIN candidate at write line
          else chain.append(DataEdge(n, wa, wb)); work.append((pair(wa,wb), uses_of(write_line)))
          if write line contains a call whose return fed n → jump into callee return step (ReturnEdge)
      elif n is parameter: chain.append(ParamEdge); go to caller call-site, uses = arg expr names for that param
      elif n is attribute path a.b: find last step where fingerprint of a changed (object mutation) → DataEdge
      elif n is global/module name: search module frame timeline
  classify each terminal with sources.match(write_line_ast, value typetags):
```
The implemented walk refines this sketch (INTERFACES D41, D47, D49): among others it follows callee returns, constructors into `__init__`, a value bound by `except E as e` to the raise that made it, class attributes into the class body, parameter defaults to the `def` line that bound them, and callees called through variables; `sources.match` also recognises the RNG / clock modules and functions when they arrive as values (a parameter, a default, a variable).
**`sources.py` origin catalogue** (matched on the ast of the origin line, plus typetags):

| origin | pattern |
|---|---|
| TIME | `time.time/perf_counter/monotonic/time_ns`, `datetime.now/utcnow/today`, `date.today` |
| RANDOM | `random.*`, `secrets.*`, `uuid.uuid1/uuid4`, `os.urandom` |
| SET_ORDER | iterating, `next(iter(..))`, `pop()`, `list()`/`sorted`-less conversion of a value whose typetag is set/frozenset, or of a dict built from one |
| FS_ORDER | `os.listdir/scandir/glob.glob/Path.iterdir/rglob` without sorting |
| ENV | `os.environ[...]`, `os.getenv`, `sys.argv` |
| INPUT | `open(...)` reads, `csv.reader` rows, `input()`, `sys.stdin`; the leaf shows the file and, for line-oriented readers, the line number (from the loop iteration index) |
| IDENTITY | `id()`, `hash()` of str/bytes, `os.getpid()` |
| CODE | git mode: origin line is a *changed line* (`Lnew`), shown as "line changed, A: `range(1, n+1)` → B: `range(1, n)`" |
| UNKNOWN | terminal with equal inputs and no catalogue hit (e.g. opaque C call); labeled honestly |

**Output fork walk:** take the first differing char in stdout, find its span, the `O` event, the step that wrote it, and that step's print/format argument names. Then run `walk` from there. Chains are precomputed for: the fork, every group head (capped at 20), and every output-writing step whose text differs (capped at 200). The viewer looks these up when a character is clicked. In `--serve` mode it calls `/api/walk?side=&seq=` for anything else.

**Narration (`narrate.py`, offline):** template sentences built from the chain, for example:

> "B took the `else` branch at invoice.py:27 because `region` was `'EU␠'` (B) instead of `'EU'` (A). `region` came from `row[2]` at invoice.py:14, read from **data/bad.csv line 4**."

---

## 6. Modes and CLI

| command | behavior |
|---|---|
| `forkpoint run CMD_A CMD_B` | record both and diff. Each CMD is one string, split with `shlex.split(posix=(os.name!='nt'))` and quotes stripped on Windows. By default both runs get the same `PYTHONHASHSEED=0` (`--vary-hashseed` to disable). |
| `forkpoint record [-o FILE] -- CMD…` | record only (the primary process's trace is copied to FILE) |
| `forkpoint diff A.fptrace B.fptrace` | diff existing traces |
| `forkpoint flaky [-n 30] [--parallel K] [--fail-if-output RE] [--pass-if-output RE] -- CMD…` | Runs until ≥1 pass and ≥1 fail (outcome = exit code unless the regexes say otherwise). Each run gets a distinct `PYTHONHASHSEED` unless the user set one, and the seed is shown in the report. The pair diffed is the first fail plus the pass with the closest step count. Ctrl-C stops early. "Never failed in N runs" exits 0 with a note. |
| `forkpoint git REV_A REV_B [--repo DIR] -- CMD…` | `git worktree add --detach <tmp>/a REV_A` (and b), runs CMD with `cwd = worktree / relative(cwd, repo root)`, builds the srcmap for every user file present at both revisions, diffs, then `git worktree remove --force` (also in `finally`, with `--keep-worktrees` to retain them). Refuses on bare repos and prints a hint if `git` is missing. |
| `forkpoint view PATH [--serve] [--port 0]` | opens report.html, or serves it with lazy APIs |
| `forkpoint explain PATH.fpdiff.json [--dry-run]` | optional Claude explanation (§7) |
| `forkpoint demo [flaky\|race\|invoice\|git\|all]` | runs the bundled examples end to end |
| `forkpoint doctor` | checks Python ≥3.12, git, console VT/UTF-8, writable temp, sitecustomize injection self-test |

**Shared options:**
- `--root`, `--include GLOB`, `--exclude GLOB`
- `--mask`, `--mask-re`, `--mask-time`, `--float-tol`
- `--max-steps`, `--repr-len`, `--threads main|all`, `--process`
- `--timeout SEC` (default 300; kills the whole tree with `taskkill /T /F /PID` on Windows or a process group on POSIX)
- `--out DIR` (default `.forkpoint/<YYYY-MM-DD_HHMM>_<mode>/`), `--keep-traces`
- `--no-open`, `--json` (print the fpdiff to stdout), `--ascii`, `--no-color`, `-q`/`-v`

**Exit codes:** 0 no divergence, 1 divergence found, 2 usage error, 3 recording or run failure.

**Windows specifics:**
- `winterm.enable()` calls `sys.stdout.reconfigure(encoding="utf-8", errors="replace")` and enables VT mode with `kernel32.SetConsoleMode(h, mode | 0x0004)`. If that fails it falls back to `--ascii` box characters. It honours `NO_COLOR`.
- Browser launch is `webbrowser.open(Path(p).resolve().as_uri())`.
- File identity is the root-relative path with `/` separators and `os.path.normcase` comparisons.
- Sources are read with `tokenize.open`, so encodings and CRLF are handled.
- Child processes are spawned with list args and `shell=False`.
- Temp dirs are created with `tempfile.mkdtemp(prefix="fp-")` to keep paths short.

---

## 7. Optional Claude integration (`explain.py`), off unless asked
**What it adds:** a short "senior debugger" read of the divergence, returned as a structured `{summary, hypothesis, suggested_fix, confidence, cited_steps[]}`. It can do things the heuristics cannot:
- recognize higher-level patterns, such as "TTL comparison against wall-clock time races at the boundary; use monotonic time and a `>=` with grace";
- propose a code patch;
- say why the fork matters for the failing assertion.

The result appears in the terminal box (`--explain` on any diff-producing command, or `forkpoint explain`). It is also embedded in the report and rendered as a margin card in the viewer.

**Design rules:**
- **Optional dependency:** `anthropic` is imported lazily inside `explain.py`. If it is missing, print `pip install "forkpoint[explain]"` and exit 2. The core never imports it.
- **Auth:** the default is the SDK's zero-arg client. The user runs `ant auth login` once, or sets `ANTHROPIC_API_KEY`. Without credentials it prints that one-line hint. A static report never contains or needs a key.
- **Model and request:**
  - `claude-opus-5-5` (overridable with `--model`), using the official Python SDK, not raw HTTP.
  - Adaptive thinking.
  - `output_config.effort="medium"`, set explicitly.
  - `output_config.format` with a JSON schema for the result object.
  - Streaming with `get_final_message()`.
  - Server-side fallbacks `fallbacks="default"` with beta `server-side-fallback-2026-07-01`.
  - Check `stop_reason` (`refusal` gives a graceful message) before reading content.
  - The implementing agent must read the claude-api skill's `python/claude-api/README.md` before writing this module, and must not guess SDK signatures.
- **Payload (privacy):** only the digest is sent: verdict, chain steps (file:line, var names, values truncated to 120 chars), ±12 source lines around each chain/fork line, run commands and exit codes. There are no full traces and no full stdout. `--dry-run` prints exactly what would be sent. `--redact` replaces string literals and values with type shapes.
- **Tests:** they never hit the network. `explain.build_payload()` is unit-tested, and the client call is injected (a fake object) to test parsing, refusal and missing-SDK paths.

---

## 8. Test plan (`python -m unittest discover -s tests`; all offline, deterministic)

### 8.1 Unit tests
- `test_myers.py`: LCS correctness against a brute-force DP on 500 random small sequences; D-cap fallback still yields a valid common subsequence; empty and identical inputs.
- `test_srcmap.py`: insert/delete/shift mapping; changed lines unmapped.
- `test_fingerprint.py`:
  - address scrubbing;
  - set ordering invariance (`{'b','a'}` and `{'a','b'}` hash equal across `PYTHONHASHSEED` values, run in subprocesses with two seeds);
  - instance field reprs; repr exceptions are swallowed;
  - truncation, depth and element caps.
- `test_normalize.py`: masks, mask-re, float tolerance, time masking.
- `test_regions.py`: nested loops, while/for/else, comprehensions on 3.14, early `break`/`continue`, iteration counts.
- `test_aligner_synthetic.py`: hand-built traces covering extra call, extra iteration at the start/middle/end, recursion depth difference, and generator resume. The expected op script is asserted exactly.
- `test_defuse.py`: uses/defs for assignment forms, attribute paths, call argument mapping, branch detection.
- `test_sources.py`: every catalogue pattern positive and negative.
- `test_tracefile.py`: writer→reader round-trip, gzip, a truncated file (no footer) still loads with `complete=false`.
- `test_html.py`: the generated report contains exactly one `<script type="application/json" id="fp-data">`, it `json.loads` back equal to the report, and `</script>` inside source strings is escaped (`<\/`). The viewer JS file passes `node --check` if Node is available (skipped otherwise).
- `test_term.py`: golden ASCII and ANSI renderings of a fixed report (`--ascii` and color variants), at width 80.

### 8.2 Fixture integration tests (`tests/fixtures/fx_*.py`, each run twice through `forkpoint run` in-process via `cli.main([...])`)

| fixture | A vs B input | asserted result |
|---|---|---|
| `fx_branch.py` | argv `5` vs `15` | fork CONTROL at `classify` `if x > 10` (exact line), A→line L+1, B→line L+3; root ENV `sys.argv`; rejoin line asserted |
| `fx_extra_iter.py` | `limit=4` vs `limit=5` | EXTRA_ITERATION in B, loop header line H, iteration 5, header value `i=4`; no other CONTROL |
| `fx_extra_iter_front.py` | `range(1,5)` vs `range(0,5)` via argv | value-aware pairing: extra iteration in B is index 1 (`i=0`), iterations `i=1..4` matched |
| `fx_exception.py` | denominators `2` vs `0` | EXCEPTION ZeroDivisionError at `compute` line; EXIT divergence; chain to argv |
| `fx_extra_call.py` | flag off/on | EXTRA_CALL `log_warning` from `process` line X, then rejoin |
| `fx_value.py` | config rate 0.20 vs 0.25 (file input) | no CONTROL; fork = VALUE reaching output; OUTPUT fork line/col exact; chain ends INPUT `rate.cfg` |
| `fx_invoice` (example) | ok.csv vs bad.csv | CONTROL at `rates` lookup; chain contains `'EU␠'`; origin INPUT `bad.csv` line 4 |
| `fx_hashorder.py` | PYTHONHASHSEED s1 vs s2 (the test searches seeds 0..200 for a differing pair, then asserts) | origin SET_ORDER |
| `fx_recursion.py` | memo on/off | aligned recursion; EXTRA_CALL counts equal to known numbers |
| `fx_generator.py` | 3 vs 4 yields | divergence at consumer loop; generator frames aligned across resumes |
| `fx_noise.py` | identical logic, prints `object()` reprs and `id()` | **0 divergences** (exit 0) with defaults; >0 with `--no-builtin-masks` |
| `fx_reconverge.py` | branch differs, then continues identically | exactly 1 region, rejoin line asserted, identical steps after rejoin counted |
| `fx_attr.py` | `entry.expires` mutated differently | VALUE on `entry` with path `entry.expires` in chain |

### 8.3 Mode tests
- `test_gitmode.py` builds a temp repo with `git init` and two commits using fixed `GIT_AUTHOR_DATE`/`GIT_COMMITTER_DATE`, name and email set in env. Commit 2 inserts 3 comment lines above the loop (a line shift) and changes `range(1, n+1)` to `range(1, n)`. Assertions:
  - the fork is EXTRA_ITERATION in A (the last iteration, `i=n`; the edited header pairs via `Lmod`), reported at A's line and B's paired line;
  - there are **no spurious CONTROL divergences from the shift**;
  - the origin is CODE with both texts;
  - worktrees are removed afterwards (`git worktree list` has 1 entry).
  - The test is skipped if git is absent.
- `test_flaky.py`: a fixture fails iff `FORKPOINT_RUN_INDEX == "3"`. Assertions: the pair is found within 5 runs; A passes and B fails; the origin is ENV; `-n 2` with no failure exits 0 and prints "never failed".
- `test_runner.py`: python-command rewrite; an existing user `sitecustomize` still executes (chain test); timeout kills the tree; a child with `-I` gives "0 processes recorded" with a hint (exit 3).
- `test_perf.py` (marked slow, skipped unless `FORKPOINT_SLOW=1`):
  - a 300k-line-event loop records in < 25× the uninstrumented time;
  - the aligner handles 2×1M synthetic steps in < 30 s and < 1.5 GB of memory.

### 8.4 Determinism and smoke tests
- The same inputs produce a byte-identical `.fpdiff.json`, excluding `created`.
- `forkpoint demo all --no-open` exits 1 (divergences found) and writes 4 reports.

---

## 9. Staged build plan (each stage ends green before the next)

| # | stage | deliverables | exit criteria |
|---|---|---|---|
| 0 | Scaffold | pyproject, package skeleton, `cli.py` stubs, `winterm`, unittest runner, `doctor` | `python -m forkpoint doctor` OK on Windows; empty test suite runs |
| 1 | Recorder spike → recorder | `filters`, `fingerprint`, `writer`, `recorder`, `stdio_tap`, boot `sitecustomize`, `runner` (record only) | `forkpoint record -- python fx_branch.py 5` writes a valid trace; `_getframe(1)` approach confirmed; fingerprint/tracefile tests pass |
| 2 | Trace model | `tracefile/*`, delta back-attribution, `varindex` | round-trip tests; per-frame variable timelines are correct on fixtures |
| 3 | Aligner core | `myers`, `regions`, `aligner` (run mode, no srcmap) | synthetic aligner and regions tests pass |
| 4 | Classification and terminal report | `normalize`, `classify`, `report/model`, `narrate`, `term` | fixture table rows for branch, extra_iter, exception, extra_call, value, reconverge, noise pass; golden terminal output |
| 5 | Causal walk | `defuse`, `sources`, `walk`, output-fork attribution | chain/origin assertions for all fixtures, including invoice and hashorder |
| 6 | Flaky mode | `flaky.py`, seeds, pair selection, progress bar | `test_flaky` passes; `examples/dedupe` demo works |
| 7 | Git mode | `srcmap`, `gitmode` | `test_gitmode` passes on Windows (path separators, worktree cleanup) |
| 8 | Viewer | `html.py`, `viewer.*`: subway map, scrubber, source panes, variable diff, chain panel, output char-click, keyboard | `test_html` passes; manual check of all 4 demo reports in a browser (the agent can verify by structural tests plus `node --check`) |
| 9 | Serve and scale | `server.py` lazy endpoints, windows/budgets, caps and truncation UX | large-trace demo (1M steps) renders; perf tests within budget |
| 10 | Examples and demo | `examples/*`, `demo.py`, README with screenshots and GIF instructions | `forkpoint demo all` works end to end offline |
| 11 | Polish | settrace fallback for child Python < 3.12, `--threads all`, error messages, `--json` | full suite green; README "how it works" section |
| 12 | Optional explain | `explain.py`, `[explain]` extra, viewer card | unit tests with an injected fake client; `--dry-run` payload golden; core suite still passes with `anthropic` not installed |

---

## 10. Risks and mitigations
- **Trace size and overhead:** per-code-object local events and DISABLE for library code; id-based skipping of unchanged immutables; caps with honest truncation banners; gzip.
- **Noise (addresses, timestamps, hash order):**
  - built-in address/id masks;
  - `--mask-time`;
  - a pinned identical `PYTHONHASHSEED` in run/git modes;
  - set fingerprints that ignore order;
  - downstream-taint suppression so one root does not flood the report.
- **Poor alignment on very different runs:** call-tree and loop-region alignment, value-aware iteration pairing, a D-capped Myers with patience fallback, and srcmap in git mode. The report always states the matched-step percentage. Below 40% it adds the warning "runs are structurally very different; first fork is still exact, later regions are approximate".
- **sys.monitoring edge cases** (generators, exceptions, the `_getframe` contract): stage-1 spike, a generator fixture, and the settrace fallback.
- **Windows process quirks:** python rewrite, tree-kill, UTF-8 console, short temp paths, and `doctor`.

---

## 11. Credentials and setup to ask the user for afterwards
- Nothing is required. The full product works offline with only Python 3.14 and git.
- Optional: run `ant auth login` once (or set `ANTHROPIC_API_KEY`) and `pip install "forkpoint[explain]"` to enable `forkpoint explain` / `--explain`.
