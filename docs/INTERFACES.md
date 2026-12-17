# forkpoint: frozen interfaces

This document plus `docs/SPEC.md` plus the module docstrings form the complete
contract. Where this document and SPEC.md disagree, **this document wins** (the
deviations are listed first). Docstrings in the code are normative too; they
repeat and refine what is here.

Build status: **complete (1.0.0).** Every module has its final public API; there are no stubs left. Every CLI
command (doctor, record, run, diff, flaky, git, view --serve, demo, explain --dry-run, --json/--ascii/--no-color)
is exercised end to end by the test suite, `forkpoint diff` output is deterministic, and `pip install .` provides
the `forkpoint` console script. Test suite: `python -m unittest discover -s tests -t .` (8 slow tests are skipped
unless `FORKPOINT_SLOW=1`: 5 in `test_perf`, 2 in `test_perf_align`, 1 in `test_recorder_robustness`).

The project was built in stages (0-12) by parallel agents; the stage numbers in sections 3-5 and 9 and the
D-numbered deviations below record that history and who owned which function.

---

## 0. Deviations from SPEC.md (read these first)

| # | topic | SPEC says | implemented / frozen as |
|---|---|---|---|
| D1 | file layout | no shared-types module | **`forkpoint/datatypes.py`** holds all shared analysis types (region tree, aligned pairs, AlignmentIndex, Divergence and friends, Origin, chains), fully implemented with JSON (de)serialization. It is *not* named `types.py`, because that name would shadow the stdlib module when a script runs from inside `forkpoint/`. Modules re-export the types they own (for example `from forkpoint.align.aligner import StepPair` works). |
| D2 | file layout | no pipeline module | **`forkpoint/pipeline.py`** holds the orchestration (`record_mode`, `run_mode`, `diff_mode`, `analyze`, `emit`, `run_info_from`, `maybe_explain`, `warn_runs`, `fallback_verdict`). **`forkpoint/report/build.py`** builds the non-divergence parts of a report (output diff, timeline pieces, codes, files; one owner per function, section 9). |
| D3 | delta deletions | `x = [names]` | A deleted name appears in the delta dict with value **`null`** (`{"tmp": null}`). An enc is never null. |
| D4 | return / yield value | `["R",7,52,["'ACME Corp'"],{…}]` | The value is a **plain enc** (`"'ACME Corp'"` or `[display, hash12, typetag]`), not wrapped in a 1-element list. |
| D5 | `seq` | "index of each event line after the header" | `seq` counts **event lines only** (JSON arrays). Object lines (`code` records, the footer) get no seq. |
| D6 | call via library | `via:"lib"` | The `C` event gets an optional **7th element `"lib"`**. |
| D7 | `--threads all` | `tid` added to events | **`["T", thread_ordinal]`** switch events are emitted whenever the emitting thread changes (never two T in a row). Frames inherit the thread current at their `C` event (`Frame.thread`). Each thread has its own shadow stack; "emit T if needed + emit the event" is atomic under one lock. Tested by `tests/test_recorder_regressions.py` (per-thread attribution); aligning per thread is still stage 11. |
| D8 | output events | one `O` per write | Consecutive writes by the **same frame to the same stream are coalesced** into one `O` event (print() issues several writes). Writes made while the recorder runs user `__repr__` code are **swallowed** (neither written nor recorded), because they are side effects of recording. |
| D9 | RERAISE | in the global event set | **Subscribed, but emits no event.** RERAISE (a) keeps the pending SystemExit current for the footer exit code (`finally:` / `except: raise` re-raise it) and (b) cancels a held-back `H` of the same frame: `H` events are held until the frame's next event and dropped when that is a RERAISE, because implicit cleanup handlers (`finally`, `with` exit, bare `raise`) fire EXCEPTION_HANDLED although the exception continues. **Never return DISABLE from RAISE/RERAISE**: the spike showed that it silently stops later delivery; only PY_START returns DISABLE. |
| D10 | locals skip | skip immutable scalars when `id` is unchanged | The skip also covers functions, classes, modules, code objects and `range`. Containers and instances get a cheap change signature (`fingerprint.quick_state` / `state_unchanged`, docstring normative) in three tiers: **EXACT** (≤ 256 elements, or an instance `__dict__`, custom `__repr__` or not: element identities; nested builtin containers get their own signature of any tier, up to `SIG_DEPTH` (6) levels and `SIG_BUDGET` (20,000) references in all, D49), **EQUAL** (≤ 10,000 identity-stable elements; **amortized**, fixer round: every observation compares the length and, for lists/tuples and dicts, the first and last `EDGE` (16) elements (dicts: keys and values); a full comparison of all element references (list `==`: identity shortcut per element) runs whenever a per-variable credit, `LIST_VERIFY_BUDGET` = 2,048 elements per observation for lists and `VERIFY_BUDGET` = 256 for dicts and sets, reaches the length; tuples and frozensets: the same object is unchanged), **SAMPLED** (> 10,000: length + identities of first/last 16 and 32 strided elements). Growing flat lists, dicts and sets are re-encoded **incrementally** (`encode_tracked`) at amortized O(1) per step: list appends / `extend` / removals at the end (`pop`, `del xs[k:]`; blake2b checkpoints every 64 elements), new dict keys and value changes of the first and last 16 keys, set additions of values held by the frame's locals (str/bytes/int/None; `encode_tracked(..., hints=<the frame's (name, value) pairs>)`, an optional keyword); other set changes cost one C-level set difference (~10 ns per element, exact). So a loop that grows a container is linear (`tests/test_perf`: t(8000)/t(4000) < 2.4, measured 1.8-2.0, was 2.7-3.1; append/add/push-pop loop at 8,000 steps 10.4 s → 0.9 s). Guarantees: in the EXACT tier, and for lists of ≤ 2,048 elements, every change is seen at the step that made it; in the EQUAL tier a change of the length or of the end elements is seen at once (encoded exactly), while a change that keeps both (`xs[5000] = 0`, `counts[w] += 1` for an old key in the middle, a set's `discard(a); add(b)` or an addition no local explains made in the same step as one that a local explains) is seen at the next full comparison, that is **within ceil(n / budget) observations of the variable** (≤ 5 for lists, ≤ 40 for dicts and sets of 10,000 elements); until then the variable keeps its previous encoding (an append in the same step re-hashes from the stale prefix). Deterministic: the same execution makes the same observations, so two runs that behave alike record alike. Limitations: EQUAL misses an element replaced by an equal scalar of another type (`1` → `1.0`); SAMPLED misses in-place changes of unsampled elements of huge containers. Tests: `tests/test_fingerprint_growth.py`. |
| D11 | canonical() / display bounds | dict items ordered by `repr(key)`, sets sorted, depth ≤ 2 | **Display and hash have different bounds.** `--max-elems`/`--max-depth`/`--repr-len` bound only the *display*. The hash covers the **whole content** of every container with ≤ `LARGE_CONTAINER` (10,000) elements, nested up to `HASH_DEPTH` (12), within `ELEM_BUDGET` (20,000) visited elements per value (`NODE_BUDGET` is an alias). Lists/tuples: ordered blake2b stream; dicts and sets: **order-invariant sum of 64-bit item digests** (equal contents hash equal whatever the insertion order or PYTHONHASHSEED). Bigger containers hash length + a sample (sets: iteration-order dependent); an exhausted budget hashes the rest as `…`. Strings > 2048 chars and huge ints are canonicalized by digest / `hex()`. `repr()` is called at most once per encode. Container subclasses with their own `__repr__` (namedtuple, Counter, OrderedDict…) display with it when they have ≤ max_elems elements. |
| D12 | fx_branch | "A→L+1, B→L+3" | With `if x > 10` and A=5 / B=15, **A takes the else branch (line 23 = L+3) and B the then branch (line 21 = L+1)**. The fixture header says so. |
| D13 | fx_value | "config rate 0.20 vs 0.25 (file input)" | The argument `a`/`b` only **chdir**s into `tests/fixtures/cfg_a` or `cfg_b`. The file is always opened as `rate.cfg`, so path, file object and repr are equal on both sides and only the content differs. The chain can therefore end at INPUT instead of ENV. |
| D14 | FORKPOINT_RUN_INDEX | unspecified base | **1-based**: run mode A=1, B=2; flaky run *i* = *i* (labels `#i`); record = 1. fx_flaky fails iff the index is `"3"`, that is, the third run. |
| D15 | option env vars | FORKPOINT_* | `FORKPOINT_OUT`, `FORKPOINT_ROOT`, `FORKPOINT_OPTS`, `FORKPOINT_PKG` and `FORKPOINT_RUN_INDEX` are **child-injection** variables and are never read as options. The option equivalents are `FORKPOINT_OUT_DIR` and `FORKPOINT_ROOT_DIR` (full list: `Options._ENV_MAP`). |
| D16 | fpdiff.json | spec 4.2 sketch | The exact schema is in section 7 below. Additions: `tool`, `options`, `summary.{narrative,match_ratio,matched_steps,regions,warnings}`, `divergence.{side,downstream,detail,note}`, `region.{fork,file,divergences,b_line?,b_file?}`, `run.original_cmd`, `timeline.{stations,total,density}`, `window.{init,pairs}`, optional `b_line`/`b_file` on rejoins, chain steps and origins (git mode). **Output spans live per stream** (`output.stdout.spans`, `output.stderr.spans`), not at `output.spans`. `summary.fork` is a DivergenceRef object, `summary.root` is a ChainOrigin object, and `summary.output_fork` is an OutputFork object. `mode` is never `"demo"` (demos report the mode they drive). |
| D17 | chain keys | `"fork"`, `"out:0"` | `"fork"`, `"group:<divergence id>"`, and **`"out:<a\|b>:<step seq>"`**. A chain's JSON is a list of step objects, then optionally one origin object (the only element with an `"origin"` key), then optionally `{"truncated": true}`. |
| D18 | CLI | `REMAINDER` after `--` | argv is split at the **first `--`**; everything after it is the command, and options may appear anywhere before it. Extra shared options: `--no-builtin-masks`, `--width`, `--gzip`, `--vary-hashseed`, `--no-rewrite`, `--model`, `--explain`. An unexpected error in an entry function exits with code 3 and a one-line message (`-v` shows the traceback). |
| D19 | runner I/O | — | The child's stdin is `DEVNULL`, except when forkpoint's own stdin is a regular file or a pipe with data (D44): then the same bytes are fed to every recorded run. Its stdout/stderr are captured to `<run_dir>/stdout.txt` / `stderr.txt` and not shown live; the stdout of the program under test reaches the report through the trace (`O` events). |
| D20 | record default | — | Without `-o`, `forkpoint record` writes to `<--out or .forkpoint/<stamp>_record>/trace.fptrace`. If `-o` ends with `.gz`, the copy is gzip-compressed. |
| D21 | call divergences | "EXTRA_CALL / MISSING_CALL" | **EXTRA_CALL = call present only in B**, **MISSING_CALL = only in A**. Every Divergence has `side` (`a`, `b` or `both`). |
| D22 | loops | — | `IterationNode.exit_check`: the final header evaluation that ends a `for`/`while` loop forms a trailing pseudo-iteration (section 3.3). |
| D23 | execution index | `main>pick_canonical@61#2[38:3]` | The root `<module>` frame is shown as `main`; other module frames as `mod:<stem>`; other root frames as their qual. Non-root segments are `qual@callsite#ordinal`. `ordinal` counts calls from the same parent frame with the same (code, call-site line), 1-based. Deep stacks are bounded (D45): `seg×n` runs and a `…(N frames)…` elision. |
| D24 | process ordinals | "first to start" | Ordinals are claimed atomically by exclusive creation of `ordinal-<n>.claim` files in FORKPOINT_OUT. Since D45 the recorder is imported in the child under the **private package name `_forkpoint_rec`** (`_forkpoint_rec.record.recorder`; the record modules use relative imports only): nothing named `forkpoint` enters `sys.modules` and `sys.path` is never changed, so a program with its own `forkpoint` module/package imports its own. The boot dir is removed from `sys.path`. |
| D25 | doctor | — | Exits 0 if all checks are ok or warn, and 3 if any check FAILs. A missing git is only a warning. |
| D26 | tool id | first free of `(DEBUGGER_ID, 3, 4, 5)` | First free of **`(3, 4, 5, DEBUGGER_ID)`**, so a program that uses the debugger slot itself (debugpy, pdb on 3.14) keeps working. The id used is in the header (`tool`). |
| D27 | recorder overhead | SPEC 8.3: < 25× uninstrumented | **Not reached; the bound is ~40×.** Measured on the reference machine (Windows 11, 3.14.3): a 300k-LINE-event loop takes 0.063 s plain vs 2.14 s recorded (**34×**, ~6 µs per event, from ~250× before the stage-9 work); 100k list appends ~32 µs/step (incremental hashing). The remaining cost is per-event Python callback overhead (PEP 669 callback + f_locals proxy + JSON line), which a pure-stdlib recorder cannot remove. `tests/test_perf.py` (FORKPOINT_SLOW=1) asserts ratio < `FORKPOINT_PERF_RATIO` (default 40), linear growth (t(8000)/t(4000) < 2.4 for a list + dict append loop and for a set-add + list push/pop loop; amortized EQUAL tier, D10), and time bounds for 9k-element sets/dicts and 100k-element wrapped lists. |
| D28 | `-V:`/explicit interpreter | rewrite python/py | `rewrite_python` rewrites only **bare names** (`python`, `python3`, `python3.14`, `py`, with optional `.exe`); an explicit path (`C:/venv/Scripts/python.exe`, `./python`) is kept so venvs keep working. After `py`, version selectors `-3.14`, `-V:3.14`, `--version:3.14` are dropped; when that replaces another version than forkpoint's own, the run gets a warning naming `--no-rewrite` (`runner.rewrite_notice`, D43). |
| D29 | git-mode line keys | SPEC 5.2 "edited lines never falsely match" vs SPEC 8.3 (edited loop header must pair) | **Modified-line pairing** (`align/srcmap.py` docstring): inside a replace hunk, lines that start the same statement kind at the same indentation are paired (LCS of `(indent, first token)`) and get the key `("Lmod", file, a_line)` on both sides; they stay *changed* (CODE origins apply). Unpaired changed lines keep `("Lnew", file, hash)`. SPEC 1.3's example is a `range(0, n)` → `range(1, n)` edit; the 8.3 test's `range(1, n+1)` → `range(1, n)` gives EXTRA_ITERATION in A for the **last** iteration. |
| D30 | stream order | "A-major" | The aligned stream is **call-tree (pre-order) order**, A-major: a CallPair is followed by the callee's whole body. That is time order only for non-suspending frames; generator bodies appear in one block after their CallPair. "First" divergence everywhere means the smallest **time key** `tkey = (a.seq, b.seq, id)` (absent seq = +inf; the absent side of a one-sided divergence carries its anchor's seq), never "smallest id". ExtraIteration has an `anchor` (datatypes). |
| D31 | taint, regions, headline | SPEC 5.3 rules 2 and 4, "Regions" | **Taint by inputs** (rule 4): a VALUE divergence is `downstream` iff a local of its frame already differs just *before* the step (args: in the caller before the calling step; return/yield: in the frame, or its args differed). **Regions open only** at behavioral divergences other than EXIT (or, if there are none, at non-downstream VALUE divergences); other VALUE divergences outside a region get `region: null`. **Rule 2** (VALUE fork reaching output) is decided by `cause.walk.build_chains` from the output fork's causal chain; classify's choice is provisional. Normative text: `align/classify.py` and `cause/walk.py` docstrings. |
| D32 | exceptions | "Raise on one side only … also an unwind of different depth" | **One EXCEPTION divergence per exception** (origin X only; propagation X, Return-vs-Unwind FrameEnds, the skipped steps' gaps and lost writes are attached to it, `detail.frames`/`detail.skipped`). No CONTROL or VALUE is emitted for steps an exception skipped. |
| D33 | INPUT origins | `open(...)` and reads "on a name bound from open" | Reads are matched by the **typetag** of the object read (`sources.FILE_TYPETAGS`, csv `reader`/`DictReader`); the source name comes from the literal path, else the `name='…'` field of the object's display (`sources.match(..., displays=)`). `detail.source_line` is filled by the walker for line-oriented reads only (section 5.7). |
| D34 | report windows/density | — | All timeline positions are **seqs**: `density` buckets are keyed by A **seq** (not step index); windows are cut from `ClassifyResult.order` (an `AlignedOrder` recorded by classify), so the aligner never runs twice. `Window.init` covers frames entered inside the window (their Call args). |
| D35 | determinism | byte-identical `.fpdiff.json` except `created` | Holds for **`forkpoint diff`** on the same two trace files (the determinism test must use it). Reports of `run`/`flaky`/`git` also contain run-dependent values; compare them with these keys removed: `created`, `runs.*.duration_ms`, `runs.*.processes[*].pid`, `runs.*.git.worktree`, `runs.*.cwd`/`root` when temp dirs are involved. |
| D36 | settrace fallback (stage 11) | "fallback for child Python < 3.12" | `boot/sitecustomize.py` selects the recorder with the child env var **`FORKPOINT_RECORDER`** = `auto` (default: `record/recorder.py` when `sys.monitoring` exists, else `record/settrace_rec.py`) \| `monitoring` \| `settrace` (forces the fallback on any version; used by `tests/test_settrace_rec.py`). It is passed through from the user's environment (it is not an Options field). A settrace trace has the same format with header **`"recorder": "settrace"`** and **`"tool": null`**; it has **no `H` events** (EXCEPTION_HANDLED is not observable). Same-line `line` events and 3.12+ artificial StopIteration events are dropped so the events equal the PEP 669 recorder's (tested on every fixture). The recording modules (`fingerprint`, `filters`, `writer`, `stdio_tap`) use `from __future__ import annotations` so the fallback imports on Python 3.8+; on < 3.11 qualnames come from the file's AST. |
| D37 | per-thread alignment (stage 11) | "alignment then runs per thread ordinal" | Helper module **`align/threads.py`** (stage 11): `thread_keys(trace)`, `thread_key(trace, ordinal)`, `root_groups(trace)`, `ordered_roots(trace)`, `root_thread_key(trace, fid)`, `pair_threads(ta, tb)`. Thread identity is scheduling-independent: `("main",)` for ordinal 0, else `("thread", file, qual of the thread's first root, rank)`. `ordered_roots` is a drop-in for `trace.roots` as the virtual root's children (equal to it for single-thread traces); wiring it into `align/aligner.py` is stage 3's call. |
| D38 | explain (stage 12) | SPEC 7 | Implemented as in the `explain.py` docstring. `ExplainError.exit_code` is 2 for missing SDK / credentials, refusals and unusable reports or answers, **3** when the API call itself fails (network, rate limit, server error, cut-off answer). `fallbacks="default"` + beta `server-side-fallback-2026-07-01` are sent only for models with server-side fallback (`explain.FALLBACK_MODELS` prefixes: Opus 5.x, Fable 5.x, Mythos 5.x, Sonnet 5.5); `result["model"]` is the model that answered. `--dry-run` prints `payload_text(build_payload(report, redact=))`, which is byte-identical to the user message. `forkpoint explain` accepts a report dir, a `.fpdiff.json` or the `.html` next to it. |
| D39 | classify / report (stage 4) | — | Refinements inside D30-D32 (no new fields or JSON keys): SystemExit/GeneratorExit never make an EXCEPTION (absorbed; a one-sided `sys.exit` is the CONTROL with `detail.raises` + EXIT); exception gaps also absorb in-gap calls; inside a CONTROL gap the absent side of EXTRA/MISSING_CALL, unmatched loops and escaping raises copies the CONTROL's Loc so the CONTROL is the fork by `tkey`; a rejoin may be in a later sibling iteration; `taken: "after"` on an `if` gives cond false; `Comparator.equal`: two list encs with different hashes are unequal when either display is truncated. The terminal layout lives in `report/termbox.py` (term.py's render/subway delegate to it); wording helpers shared by narrate and term are in `report/phrases.py`. |
| D40 | flaky / git (stages 6-7) | — | Refinements, no new fields or JSON keys (normative text in the `modes/flaky.py`, `modes/gitmode.py`, `align/srcmap.py` and `term.Progress` docstrings). **Flaky:** `seed_for(i)` = `i*1187 mod 9973` (i < 9973), else `10000+i`; with `--parallel K` the stop rule is evaluated on the longest contiguous prefix of finished runs, so the pair equals the sequential one, and runs still in flight are killed (pids from their trace files); regexes use `re.MULTILINE` over `stdout + "\n" + stderr`; order fail-regex, timeout, pass-regex, exit code; the hunt stops early when nothing could be recorded (exit 3); Ctrl-C diffs the pair found so far, else exit 130; with `--json` "never failed/passed" is a JSON object on stdout (`mode`, `found`, `message`, `runs`, `passes`, `fails`, `errors`). Progress goes to **stderr**. **Git:** default root = worktree root (file names are repo-relative), `trace.source_root` = the side's root; sources are pinned with `preload_sources` before analysis; absolute command arguments inside the repo are re-based onto each worktree; exit 2 for not-a-repo / bare / unknown rev / `--root` outside the repo, 3 for git missing or failing. **SrcMap:** files not given to `build` map by identity; names compare with `normcase`; lines split on `\n`/`\r\n`/`\r` only. |
| D41 | examples / demo (stage 10) | — | Refinements found while building `examples/` (no new fields or JSON keys; normative text in the `cause/walk.py`, `cause/sources.py`, `align/classify.py`, `report/narrate.py`, `report/termbox.py` and `demo.py` docstrings). **Walk:** at `x = f(...)` the walk follows `f`'s differing return before differing arguments (SPEC 5.4 "jump into callee return"); argument names bound by the step itself (one-line comprehension variables, `[g(s) for s in xs]`) fall back to the line's uses; a run of in-place mutations that only carry an existing difference (`rows.append(row)` in a loop, `obj.field.append` after `obj = C(...)`) is ONE link at the write where the difference entered; when the newest write of a name ran on one side only and the other side's latest write is another statement, the link is one-sided (side `a`/`b`) at that write; INPUT `source_line` counts `next(rd)` header reads (5.7). **Classify:** `identical_prefix` and the order of behavioral fork candidates (headline rule a) use `observed_a`: a VALUE `delta` / an EXCEPTION on a step that called functions is observed at the step's end (next own event of its frame), so `assertEqual(f(x), y)` failing after a callee's EXTRA_ITERATION makes the EXTRA_ITERATION the fork; `tkey` itself is unchanged. **Display:** `visible_ws` also marks leading/trailing spaces of quoted items inside container/record displays (`{'region': 'EU␠'}`); the terminal shows two long values that share a prefix from just before their first difference. **Demo:** each demo runs with its example dir as cwd (restored afterwards), `--root` is ignored, the dedupe demo ignores a user `PYTHONHASHSEED` (with a note), `demo all` skips git (note) when git is missing. |
| D42 | integration (final round) | — | No new fields or JSON keys. **Exit codes:** `run`/`git` exit **3** with "nothing to compare" (and each child's exit code + last stderr lines) when no run recorded a single step (`pipeline.nothing_recorded`), instead of reporting "no divergence". **Output encoding:** `--json` and `explain` (incl. `--dry-run`) reconfigure stdout to UTF-8 (`winterm.utf8_streams()`), so redirected output is UTF-8, not the ANSI code page. `FORCE_COLOR` now applies when stdout is not a TTY (`--no-color`/`NO_COLOR` still win). **Terminal box** (`report/termbox.py`): the "Also" list leaves out divergences inside the fork's region or whose step is a link/origin of the fork chain; a row whose group chain ends at the fork's origin (same origin kind, file, line) gets "(same origin)" and the header then says "N more differences" instead of "independent"; two values with equal displays but different hashes show "(differs later)" for B; a chain longer than 8 links keeps its first 4 and last 4 links (the "… N more steps" line sits in the middle); the origin label wraps (≤ 3 lines) instead of being cut; flaky "Reproduce fail" prefixes `FORKPOINT_RUN_INDEX=<n>` when the fork's origin is that variable; a run line whose command does not fit elides the shared middle of the two commands (`python prog.py …"qty":0}]'`) when an end cut would hide where they differ. `forkpoint record --gzip` without `-o` writes `trace.fptrace.gz`. **Viewer:** inside a changed segment only leading/trailing whitespace (or an all-whitespace segment) is marked `␠`; output lines paired by position but sharing < 50 % of their characters are shown as whole A-only/B-only rows instead of a char diff; `out:*` chain tabs add the column when several chains start on the same output line; a chain tab never shows ":0"; run chips keep the first differing command argument visible (the shared prefix is elided); a run killed by `--timeout` shows "timed out" (chip and timeline end) instead of the kill's exit code; timeline markers of one kind closer than 3 px on a track are drawn once and extra/missing/exception labels keep ≥ 110 px apart (thousands of extra iterations no longer paint a solid bar). `viewdata` says "1 iteration"; kind counts use thousands separators ("1,884 EXTRA ITERATION"). `examples/regression/make_repo.py --help` prints usage. Tests: `tests/test_integration.py`. |
| D43 | review fixes: modes, terminal, security | — | Optional detail keys only (documented in 5.6). **Git code-only gaps** (`classify.code_only`): a gap whose unmatched steps (and call sites / loop steps) all run lines that exist in one revision only (`Lnew` keys: an added docstring, a moved function, a renamed local) is no CONTROL; effects surface as later VALUE / EXTRA_CALL divergences whose chains end at CODE. A two-sided gap that one side opens with a branch statement of its own (an added `if ...: return`) is a CONTROL at THAT statement: `detail.branch_side` = the side, the other side's `branch_seq` is null and its branch line is its anchor's; the walk ends such a chain at CODE (`sources.code_origin` labels one-sided lines "added in B: …" / "removed in B: …"; any chain terminal on a changed line is CODE). An edited condition (`score >= 90` -> `score > 90`) adds `detail.test_b` and lists the condition's inputs in `vars` even when equal. `EXTRA_ITERATION detail.header_value` is display text (`wh=<Warehouse name='north'>`, `classify.header_display`); the alignment key stays `regions.header_value`. **Terminal** (`report/termbox.py`): all text passes `printable()` (C0/DEL as control pictures, `␛` -> `^[` in ASCII; C1, bidi overrides, U+2028/9 as `<U+XXXX>`), so program output, file names, argv and exception messages cannot emit escape sequences or break the box; a flaky run's PASS/FAIL is its verdict (label), not its exit code; "Reproduce fail" is written for the user's shell (`shell_flavor`: posix off Windows and in Git Bash/MSYS, `cmd` when PROMPT is inherited, else PowerShell `$env:NAME='v'; cmd`; `FORKPOINT_SHELL`=posix\|powershell\|cmd overrides; it is not an Options field), keeps whitespace inside arguments, adds `FORKPOINT_RUN_INDEX` when a reported source reads it, and for RANDOM / TIME / IDENTITY (except `hash()`) origins prints "not pinned by PYTHONHASHSEED: …" instead of a command (or a "may still pass" note when the run index is in it). `term.Progress`: the bar width depends on total and width only. **Runner:** `split_command` on Windows follows the C runtime / CommandLineToArgvW rules (`--name="a b"` -> `--name=a b`, `\"`, `""`), a word starting with `'` is single-quoted; `rewrite_notice` adds a RunResult warning when a requested interpreter version (`py -3.12`, `-V:TAG`, `python3.12`) is replaced by another one. **Flaky:** no pair because every run failed, or no run executed any code under the root (0 steps; the hunt then stops after 2 runs) -> exit 3 with the child's exit code and last stderr lines ("never failed" stays 0). **Explain `--redact`:** verdict/narrative are regenerated from a shape-redacted report and scrubbed of value displays; comments become `# <comment>`; command arguments inside the run's root/cwd are root-relative in every digest, a script outside them keeps its file name only with --redact. **Demo:** examples inside a library dir (wheel install under sys.prefix/share) run from a temporary copy. Tests: `test_termbox.py`, `test_gitmode_codeonly.py`, `test_runner_argv.py`, `test_flaky_nopair.py`, `test_explain_redact.py`, `test_support.py` (temp dirs with read-only git objects are removed), `test_demo_install.py`. |
| D44 | review fixes: analysis, recorder | — | No new fields or JSON keys; `_Cont.kind` gains `'default'` (internal). Normative text in the `align/classify.py`, `align/aligner.py`, `cause/walk.py`, `cause/sources.py`, `cause/defuse.py`, `record/fingerprint.py`, `modes/runner.py` docstrings. **Classify:** propagation X events of the same exception are resolved after the origin raises are paired, so an exception raised in both runs and caught by a caller is no divergence (D32 now holds across frames); `BENIGN_EXCEPTIONS` adds StopIteration / StopAsyncIteration (iterator and generator protocol); `observed_a` of an EXIT is infinite, so an EXCEPTION / CONTROL at the last step is the fork; a CONTROL side that falls off the end of its function (no first step, no rejoin, the frame returns) gets `seq` = `branch_seq` and `taken` "after"/"exit" (rendered "…, leaves f"); `case` pattern lines map to their `match` statement. **Aligner:** iterations of equal count whose sorted carried header values are equal but were not all paired by LCS (a permuted loop) are paired by index. **Defuse:** a `case` uses the `match` subject (uses / test_uses). **Walk:** an unmatched return continues at the branch that chose the return statement (link on the `return` line, past with/finally exits); differing-order returns are followed into the callee; a read where only the file objects differ ends at INPUT; self-updates of loop-carried values collapse; the controller is the earliest unmatched enclosing loop header; closures follow `nonlocal` writes of sibling functions; a parameter not passed on both sides continues at its default (`def` line, kind `'default'`); `from m import X` continues at `X`'s write in `m`; `max_len` default 24 (was 12). **Sources:** SET_ORDER also covers inline sets (literals, comprehensions, `set()`/`frozenset()`, and calls returning a set) consumed in order. **Recorder:** objects of `threading`, `_thread`, `multiprocessing`, `concurrent.futures`, `asyncio` hash as their repr with digit runs masked (`#`); a variable whose repr/hash raises is recorded as `<unrepr-able T>` and the frame keeps being recorded; recorder internal errors become a report warning. **Record / diff:** `record` of a run with 0 steps and a nonzero exit or timeout exits 3 ("nothing was recorded", with the cause: timeout, abrupt end without footer, or the child's stderr); the footer exit code of a single process is the runner's exit code; `diff` of two empty traces exits 3. **Runner:** PYTHONUTF8 is no longer forced; stdin that is a regular file, or a pipe with data within 0.25 s that reaches EOF within 10 s, is read once and fed to every run (`<run_dir>/stdin.bin`); a terminal, NUL or idle pipe gives DEVNULL; `RunResult.stdout`/`stderr` are decoded with universal newlines. **Output:** after `--max-steps` truncation the stdout/stderr tap keeps recording (`O` events, frame 0, no step), so the report compares the real output; a chain from such an `O` event ends at UNKNOWN labelled "written after the recording stopped (--max-steps)" at the last recorded step instead of an invented origin; `sys.stdout.buffer` is a tee (`stdio_tap.TeeBuffer`): bytes written to it or through a `TextIOWrapper` built on it are recorded (decoded as UTF-8, else the stream encoding; `\r\n` -> `\n` on Windows); `os.write(1, ...)` and output of unrecorded threads are recorded since D45. Tests: `test_analysis_fixes.py`. |
| D45 | review fixes: recorder, scale (round 3) | — | No new JSON keys; optional origin `detail.thread` (true). **Execution indexes** (`Trace.frame_ei`, D23) are bounded and cached per fid: a run of ≥ `EI_RUN` (3) identical consecutive segments is written once as `seg×n` (`main>f@7#1>f@6#1×4999`), and a stack of more than `EI_HEAD + EI_TAIL + 1` (3 + 8 + 1) runs keeps its first 3 and last 8 runs around one `…(N frames)…` segment; a frame's own loop suffixes are appended to its parent's index. Window `stacks` hold the frames with a step plus at most `viewdata.STACK_ANCESTORS` (200) ancestors above each of them (the viewer's stack list walks ≤ 200 parents and stops at a missing one). `datatypes.iter_tree_steps` is iterative (classify no longer hits the recursion limit on a deep one-sided subtree). Deep recursion is linear: depth 5,000 gives ~5 MB / ~2 s (was 455 MB / 47 s), depth 50,000 ~52 MB (100k downstream VALUE divergences) / ~15 s for `run` (was > 5 min, 2 GB); `tests/test_recorder_robustness.py` (perf case under FORKPOINT_SLOW=1). **Child module name**: D24. **User `__repr__`**: `fingerprint._Ctx.repr_of` keeps a cross-encode cache (enabled only inside a recording process; amended in D51: entries are bound to their object by a weak reference, and only Python-level `__repr__` results are reused across observations): the text is reused while the object's change signature (`quick_state`, taken after the call) is unchanged, or within one observation (`next_epoch()`, once per delta) for objects without a signature (slotted instances, instances holding other instances). So a `__repr__` runs at most once per distinct observed state of a signable object, whatever the number of frames, names and containers referencing it; one that mutates its own instance settles after one call. Remaining contract: `__repr__` still runs once per new state (side effects beyond its own instance are not undone) and once per observation for unsignable or non-weak-referenceable objects; a recycled id never reuses another object's text (D51). **Exits**: `os._exit` is wrapped in the child (`stdio_tap.install(..., on_exit)`): the recorder writes its buffer and the footer (`exit` = the status) first, so the trace is complete (not in a forked child, whose pid differs). When a thread's shadow stack becomes empty (back in library code: a Pool worker between tasks, a thread target that returned) the writer is flushed, so a process terminated from outside (`Pool.terminate()`) keeps every finished task (cost ~10% when library code calls user functions in a tight loop; never inside a normal main program, whose `<module>` frame stays on the stack). Text still buffered in `sys.stdout` at `os._exit` is recorded although it never reached the fd. **Output**: `os.write` is wrapped: bytes to fd 1/2 are decoded (UTF-8, else the stream encoding; `\r\n` -> `\n` on Windows) and recorded as stream 1/2; with `--threads main`, writes of unrecorded threads are queued (atomic list append) and written by the main thread as `O` events with **frame 0** (at its next event, its next own output, or at stop), so the output diff is complete; their causal chains start at frame 0 (no step). Only the main thread writes the trace in threads=main mode (a flush requested by another thread is ignored). **Thread origins** (`cause/walk.py`): an ENV match on `sys.argv` is dropped when both runs' headers have the same argument (`index`) or the same argv; when a terminal has no other origin and, with threads=all, a `T` switch lies between the step and its frame's next own event, the origin is UNKNOWN labelled `walk.THREAD_LABEL` ("unknown origin: changed by another thread while this step ran (thread scheduling differs between the runs)", `detail.thread`); a chain ending at a root Call (thread target, callback, atexit) gets the callee's def line instead of `?:0` and says that the scheduling code is not recorded. |
| D46 | review fixes: analysis (round 3) | — | Optional additions only: `summary.internal_only` (true; omitted when false), `options.strict` (true; omitted when false), `Options.strict` / `--strict` / `FORKPOINT_STRICT`, origin detail keys `contents_differ` (FS_ORDER), `instance` / `typetag` (RANDOM), `library` (UNKNOWN, library output), `aliased` (UNKNOWN, shared object); `_Cont.kind` gains `'origin_obj'` (internal). Normative text in the `align/srcmap.py`, `align/aligner.py`, `align/classify.py`, `align/normalize.py`, `cause/sources.py`, `cause/defuse.py`, `cause/walk.py`, `report/model.py`, `report/build.py`, `report/narrate.py`, `report/termbox.py` docstrings. **Two different scripts** (`run`/`diff`): `SrcMap.for_runs(ta, tb)` pairs files recorded under different names (`paired_files`: the two entry scripts, then one-sided user files with >= 50 % equal lines that are each other's best match; `similarity`), `SrcMap.build(sources, renames)` keys them by the A name (`FileMap.b_file` = B's name), `SrcMap.canon(side, file)` gives the A name; the aligner keys Calls by it, so the fork is a CONTROL whose chain ends at CODE ("line changed, A: `if len(w) > 3:` → B: `if len(w) >= 3:`"). `pipeline.analyze` and `serve` build it when no srcmap is given (identity when nothing is renamed). **CODE label**: "line changed, A: `<old>` → B: `<new>`" (was "`new` (was `old`)"). **Classify:** a one-side gap that only re-visits changed lines of one change hunk adjacent to its frame's own step (a call re-wrapped over several lines; 3.12+ emits a LINE event each time evaluation moves between lines) is code-only (`code_cont`); OUTPUT is observed at its step's end like a delta (`observed_a`). A fork on a line inside a multi-line comprehension that has `if` filters is reported at the (first) filter line: `branch_line` = filter line, `test` = the filters joined with ` and `, `taken`/`cond` null (the filter's value per element is not recorded). A side with no step left in the region whose loop continues (back-edge) gets the next frame step ("A → line 3 (past the block)") instead of "?". Remaining: reformatting a whole one-line comprehension into many lines still yields a CONTROL (its calls get other call-site keys). **Sources:** callees resolve through the module's imports (`DefUse.imports(file)` = {local: dotted}; `sources.match(..., aliases)`, `match_source(..., aliases)`, `resolve_alias`): `from random import choice as pick`, `import time as t`, `from time import time`; RANDOM also matches methods of generator instances by typetag (`RANDOM_TYPETAGS`: Random, SystemRandom, RandomState, numpy Generator) — label "random number generator (RNG.random(), a Random instance)". **Seeds:** `sources.seed_call(node, aliases, instance)`; a RANDOM origin whose generator was seeded (`random.seed(x)`, `X.seed(x)`, `X = random.Random(x)`) with a value that differs continues through the seed (link at the seed call, then its argument names), or at the seed statement when it is itself another origin (`random.seed(time.time())` -> TIME). **FS_ORDER:** when both listings are recorded and differ as multisets (other entries, not only another order), `detail.contents_differ` = true and the label is "file-system contents differ (os.listdir() lists other entries)". **Library output:** an `O` event written while its step ran no direct writer call (`print`, `write`, `writelines`, `pprint`, `display`, `echo`, `secho`) is attributed to the user statement whose library call wrote it (`unittest.main()`): the walk follows the first user callback the library called whose end differs (Return vs Unwind, or another return value), else the line's differing uses, else ends at UNKNOWN "written by library code called from `<stmt>`; the library's own steps are not recorded" (`detail.library`). `--mask-time` also masks clock times (`12:34:56`, `0:00:01.25`) and durations (a number followed by s/sec/seconds/ms/us/µs/ns/min…: "Ran 3 tests in 0.004s"). **Shared mutable objects:** a name that changes during a step that neither references it nor passes it (`ok = a.add(x)` also changes `b.members`) is followed as an alias: a link at the callee's mutating step (note "(also changes `n`: a shared mutable object)"), then the statement that bound `n`; there the walk continues at a mutable default the call left unpassed on both sides (`'default'`; only when every candidate call site of the callee in the statement leaves it unpassed), else at the binding's differing inputs, else at an origin on that line, else ends at UNKNOWN "`n` shares a mutable object with a value changed by `<stmt>` (aliasing; object identity is not recorded)" (`detail.aliased`). Remaining: object identity is not recorded, so sharing is inferred only when a step changes a name it does not reference; a shared object mutated through a name the step does reference is followed as an ordinary write. **Internal-only differences:** when every divergence is a VALUE and none is a return value of a root-level frame (`ei` without `>`), `summary.internal_only` is true: the verdict reads "Runs behave identically (same steps, output and exit code); N internal value(s) differ, e.g. …", the narrative says the exit status, the terminal box shows a "Runs behave identically" headline and the differing values with their origins, the viewer shows the ok icon, and the exit code is 0 unless `--strict` (`DiffReport.exit_code`). **Verdict:** values are cut to `narrate.VERDICT_VALUE_WIDTH` (60) characters; step counts use thousands separators. Tests: `tests/test_analysis_round3.py`. |
| D47 | review fixes: analysis, git, CLI (round 4) | — | Optional additions only: divergence detail keys `code_only` (EXTRA_CALL / MISSING_CALL / EXTRA_ITERATION, true; omitted when false) and `unwound` (EXCEPTION raised on both sides, `{"a": n, "b": m}` frames unwound), `sources.json` entry key `b_file` (git: B's name of a renamed file). Normative text in the `align/classify.py`, `align/aligner.py`, `cause/walk.py`, `modes/gitmode.py`, `report/build.py`, `report/termbox.py`, `cli.py` and `pipeline.py` docstrings. **Performance:** classify indexes pending iterations / iteration pairs by frame, so a frame end touches only its own entries (a loop calling a function was quadratic: 3 min -> 18 s on 15k iterations), and the drain of deferred exception propagations is one pass over the stack of open frames with per-key counts (was O(entries x depth): 100 s -> < 4 s for a 1,250-deep unwind). **Aligner:** when fewer than half of two loops' iterations pair by (shape, header value) and both sides carry distinct non-empty header values, a value-only LCS pairs them (a linear search that returns at another element: CONTROL at the `if`, not EXTRA iterations); shape-only pairing replaces it only when it pairs strictly more. In git mode a Call's key uses the srcmap key of the callee's `def` line when that line is `Lmod`-paired (a renamed function), and outside identity mode a `-` run followed by a `+` run pairs calls of the same callee identity (qual whatever the file; `<module>` by file) by LCS (moved calls, renamed modules). **Classify:** taint (`downstream`, refines D31) follows the statement's inputs: a `delta` VALUE is downstream when one of the step's uses/mutates differed before it, falling back to "anything in the frame differed before" when the step called recorded functions or its source is unknown. A two-sided gap that runs the same contiguous change hunk on each side (blank/comment lines allowed, the unchanged lines before them correspond) is code-only; a one-sided call / loop whose call site or header line changed (Lnew or Lmod) gets `detail.code_only`, is skipped by headline rule (a) and only chosen after rule (b). **Internal-only (extends D46):** code-only EXTRA_CALL / MISSING_CALL / EXTRA_ITERATION also count as internal; the verdict then reads "Runs behave identically (same output and exit code); only the code differs: N calls or loops exist in one revision only[, M internal values differ]" and the box shows the kind titles of the heads; "Differences that reach no output, exit code or top-level return:" heads the list. **Git renames:** `gitmode.file_renames` = `git diff -M --name-status` R entries (root-relative) plus `srcmap.paired_files` over one-sided files; they are passed to `SrcMap.build(sources, renames)`, stored as `b_file` in `sources.json` (and read back by `view --serve`), and the module names of renamed files are added to the analysis' `mask_re` (`gitmode.rename_masks`) so reprs naming the module compare equal. **Walk:** a name bound in a `for` header follows the callee called in the header (`_callee_return(..., loop_header=True)`): a list it returned, or the value a generator yielded for this iteration (`_received_yields`); `await` follows the awaited coroutine's return (also through `asyncio.gather` / tasks); a coroutine or generator frame's caller is its creation step; aliases of a mutated object are skipped back to the object's binding (`lst` in `for k, lst in self.items.items()`); a global mutated in one run only links to that run's write (side `a`/`b`) and its controlling condition; with `--float-tol` a walk that finds no differing name retries with exact comparison; an exception raised on both sides and suppressed in one by a context manager follows the `__exit__` call whose return differs (`_handler_return`); `csv.DictReader` without `fieldnames` counts its header row in `source_line`, and reader objects whose only change is their own position (`line_num`) are not taken as the binding write; a one-sided EXTRA/MISSING call or iteration whose call site / header changed ends at CODE on that line unless the controller chain already ends at CODE; a root Call is shown at the callee's `def` line (a coroutine at its creation line), and when both callers are root calls the chain ends at UNKNOWN "unknown origin: f() was called by code that is not recorded (outside --root, library code ...)", or "run X recorded no steps: ..." when the other run has none; `max_len` default 32 (was 24). **Report:** timeline segments are built from the AlignedOrder sorted by A seq when it is not in time order (coroutines, generators; `build._time_ordered`); the terminal box adds "N more stdout lines differ (l1, l2, …)" under the first differing output line and, when the differing middle of that line is text from each run's own command line, the next differing pair and "Hint: … add --mask-re \"a|b\" to compare the rest."; EXCEPTION briefs say how they differ ("A raises X, B raises Y", "KeyError unwinds 1 frame in B only", "X in both: msg vs msg"); a CONTROL arm without a branch word shows "line N" instead of "?". **CLI:** an invalid `--mask-re`, `--fail-if-output`, `--pass-if-output` regex or a non-numeric `--process` pattern is a usage error (exit 2, "forkpoint: error: invalid --mask-re regex …") before anything is recorded. **Runs:** when one run recorded 0 steps and the other did not, the first report warning is "run B recorded 0 steps: its command ran no code under the project root (exit N); stderr: <last line>" (`pipeline.add_empty_run_warnings`); the exit code stays 1 (the runs differ). **Remaining:** container values compared with `--float-tol` still use the frozen normalize rule (containers compare by display), so a list of floats differing below the tolerance is still a VALUE ("(same origin)" groups them); a coroutine's `ei` nests under the nearest recorded frame (the event loop is library code), not under the coroutine that awaited it; in git mode a refactor that renames a function AND moves its call into another statement whose line is itself `Lmod`-paired can still give a code-only EXTRA_CALL fork (exit 1 when the output differs). Tests: `tests/test_analysis_round4.py`. |
| D48 | fixer round (recorder growth, viewer scroll, exception wording) | — | Optional additions only: footer `uncaught` (3.2), EXCEPTION `detail.fate` / `detail.caught_in` (5.6), `encode_tracked(..., hints=)` (internal keyword). **Recorder:** the EQUAL tier is amortized (D10, rewritten): growing lists / dicts / sets cost amortized O(1) per step (t(8000)/t(4000) 1.8-2.0 for the `test_perf` append loop, was 2.7-3.1; a set-add + push/pop loop of 8,000 steps 10.4 s → 0.9 s); a same-length change in the middle of a container of 257..10,000 elements is seen within ceil(n / budget) observations (lists of ≤ 2,048 elements: at once). **Viewer:** centering a cursor line in the source pane snaps the scroll offset to a line boundary (`lineBoundary`), and a pane that changes size (ResizeObserver, window `resize`) brings its cursor lines back into view and re-snaps, so the first visible line is never cut (the browser clamped scrollTop when a pane grew, e.g. the viewport change of a headless screenshot); a manual scroll is left alone. **Exception wording:** `classify` records where each one-sided exception ended (`_ExcTable.fate`: the last frame it reached handled it → `caught`; it unwound that frame → it left the recorded code: `uncaught` when the footer names its type and it is the last such exception leaving a root frame of the main thread, else `library`). The terminal brief says "caught in the same function", "unwinds 2 frames, caught in main()", "propagates out of the recorded code (unwinds 1 frame), caught by library code" (an assertion in a unittest test, a thread target) or "uncaught: unwinds 4 frames and ends the program with a traceback" (`phrases.exc_fate`; was "uncaught: unwinds N frames" for every exception that left its frame); the verdict and the viewer say the same; reports without `fate` only say how far it unwinds. Tests: `tests/test_fingerprint_growth.py`, `tests/test_perf.py` (slow), `tests/test_viewer_srcscroll.py`, `tests/test_exception_fate.py`. |
| D49 | fixer round 5 (numeric, OO, CLI and viewer findings) | — | No new JSON keys or signatures; new report warnings, wording and internal helpers only. **Walk** (`cause/walk.py` docstring "Fixer round 5"): constructors are followed into `__init__` (`_ctor_self`), `except E as e` to its raise (`_caught_raise`), class attributes into the class body (`_class_attr`), the receiver of a method called through a variable to its binding (internal `_Cont` kind `bound`), call sites also by the callee's resolved value (`m(r, n)`), parameter defaults to the binding `def` run; `_order_differs` compares top-level dict keys; a cut instance display takes field types from the class source. **Sources:** `value_aliases` (an RNG / clock module, builtin or bound `Random` method held by a parameter, default or variable is RANDOM / TIME), `elem_type` (a set reached by subscript or `defaultdict(set)` is SET_ORDER); `defuse` keeps names read by lambda defaults. **Classify:** a CONTROL whose A arm is empty and whose A Loc is the branch step is observed when that step ends (`observed_a`), so the `if` inside `f` beats the `try`/`except` around `return f(x)`; the EXIT Loc is the step of the outer frame an exception from unrecorded code propagated into (`exit_step`: `parse_args` in `main`, not `build_parser`'s return; `sys.exit(main())` keeps the `return`); the low-match warning is skipped when the exit codes differ and the ratio without the longer run's unmatched tail is >= 0.40 (`ended_early`). **Recorder:** nested change signatures (`SIG_DEPTH` 6, `SIG_BUDGET` 20,000), builtin containers of plain scalars encode through `repr` (same result), lists of small scalar tuples hash incrementally (D10, section 10). **Comparator:** `--mask-time` accepts `,123` millis (logging asctime); with `--float-tol` two ints compare exactly and printed lines equal up to float literals within the tolerance are equal (`lines_equal`); the viewer's chain cards compare exactly. **Runs:** `record` pins `PYTHONHASHSEED=0` like `run` (`--vary-hashseed` disables), `diff` warns when the traces were not recorded with the same fixed seed; a child run from a Windows console gets `PYTHONIOENCODING=utf-8` unless the user set an encoding variable, and a UnicodeEncodeError crash adds a hint warning; a chain ending at the whole environment (or, outside flaky, at `FORKPOINT_RUN_INDEX`) adds "the runs see FORKPOINT_RUN_INDEX=1 (A) and 2 (B) ..." (D14 unchanged); `--process REGEX` also searches `sys.orig_argv` (`-m jobs.worker`). **CLI:** `run -- "A" "B"` is accepted; unquoted commands, a wrong word count after `--` or a bare interpreter as a command are usage errors (exit 2) that show the quoted form. **Terminal:** "Runs agree for N steps, then values differ; later FORK" (verdict: "...; later they branch ...") when another divergence precedes the fork (`narrate.first_difference`; a narrow box puts "later FORK" on its own line); a cut-short notice (`narrate.cut_note`) under the run lines; "(same origin)" only from the chain of one of the row's own divergences; "stderr differs too" with the last differing stderr line below a stdout difference; values (and output lines) that differ only in combining marks or invisible format characters are spelled with `\uXXXX` (`looks_alike` / `spell_invisible`); chain locations shorten the directory (`…/access.py:21`), never the line; an UNKNOWN origin's reproduce line notes it may not reproduce. **Viewer:** at a fork entry each run is shown at the divergence's own step (header seqs, loop pills); command pills mark the differing characters of the first differing argument; the output line-number column fits the longest number; right-to-left words are isolated (`<bdi>`) so neighbouring numbers keep their order. Tests: `tests/test_fixer_round5.py`, `tests/test_fixer_round5_ui.py`. |
| D50 | fixer round 6 (recorder, git refactors, flaky findings) | — | No new JSON keys or frozen signatures. Optional additions: `SrcMap.is_moved(file, side, line)` and `SrcMap.has_moves(file, side)` (moved blocks), `_Branches.stmt_containing` / `same_suite` (classify, internal), ChainOrigin `detail` keys `env_fallback` (sources: the unset variable whose fallback is the origin), `patched` (UNKNOWN: a patched clock / RNG) and SET_ORDER `how` values `"yield from"` and `"held"` (detail dicts are free-form, 4.). **Recorder** (`record/recorder.py` docstring "Fixer round 6"): Python signal handlers that fire inside a callback are queued and run right after it (their exception reaches the program; `signal.getsignal` returns the user's handler); the real recursion limit is the program's + `RECURSION_HEADROOM` (120), `sys.get/setrecursionlimit` show/take the program's value and a deeper call raises the program's RecursionError at PY_START; output written while a thread is inside a callback (`__del__` run by the GC, a handler) is queued as frame-0 `O` events, only output of the recorder's own `repr()` of user objects is swallowed (`fingerprint.in_user_repr`); a user `__repr__` of an instance holding a held lock (Lock / RLock owned elsewhere / Condition / exhausted Semaphore, in `__dict__` or in globals the `__repr__` names) is not called: `<Type field=...>` (`fingerprint.repr_would_block`, not cached). **Output tap** (`record/stdio_tap.py`): `TeeStream.detach()` returns the tapped buffer, and `open(1|2, "w"/"wb")` (also `io.open`, `sys.stdout.fileno()`) returns a tapped stream; `pipeline.untapped_output_warning`: "run X: N of M stdout lines reached the terminal without passing through a stream forkpoint records ..." when the captured stdout has more lines than the recorded output (single process, complete, not timed out); `nothing_recorded` says "no run wrote a recorded step before it was ended" when every run timed out or ended abruptly (also in git mode, which now adds the empty-run warnings). **Git** (`align/srcmap.py` "Pairing refinements", `align/aligner.py`, `align/classify.py`): changed lines pair by (indent, first token) heads scoped to their enclosing `def` (def/class heads by name); runs of >= 2 identical deleted/inserted statement lines with the same indentation are MOVED blocks (unchanged keys, `is_moved`); a replace hunk that holds a loop on either side is flattened and its calls LCS-paired (`_dissolve_hunks`); a gap of steps on changed lines of one statement block (straight-line statements rewritten together, `same_suite`; not an `if` and its body) is code-only, and so is a reorder gap (same keys, a moved step) and a `def`/`class` line of a file with moved blocks that also ran elsewhere in the matched frame; a matched step pair on an edited statement whose continuation steps differ in number compares the values after the statement's last continuation step (a black reformat is not a VALUE); taint ignores names bound on one side only. **Walk** (`cause/walk.py` "Fixer round 6"): `gen.throw` -> the throwing statement; unrecorded-runner calls -> the differing value that names the callee; threads=all spawn sites and worker returns; patched clocks; `buf.getvalue()` -> the statements that wrote into the buffer; set-order-only inputs; `--mask-time` / `--float-tol` unmasking; git pass-through of rewritten statements, first differing element-wise callee, one-sided output writers, the frame's first changed line. **Sources:** an env read with a fallback (`os.environ.get("V", random.randrange(9))`, `os.getenv("V", time.time())`, `os.environ.get("V") or random...`) whose variable is unset in the analysing process (`sources.env_is_set`) matches the fallback's TIME / RANDOM / IDENTITY rule; `yield from <set>` is SET_ORDER. **Report:** the terminal chain links and ORIGIN show "(B: line N)" / "B: file:N" when B's statement is elsewhere; EXTRA / MISSING CALL say "A calls it at another point" when the other run has the opposite unmatched call of the same function (`phrases.calls_elsewhere`); a single extra iteration with an opposite one of the same loop instance says "(B visits the items in another order)" (`phrases.iteration_reordered`). **Flaky:** `--parallel K > 1` snapshots the working directory (files, at most 5,000, skipping `.forkpoint`, VCS and cache dirs) and warns, on stderr and in the report, when files were created / changed / removed during the hunt (`shared_write_warning`); the never-passed / nothing-recorded message shows the child's failure lines (unittest `FAIL:`/`ERROR:`, pytest `FAILED`/`E`, exception lines) plus its last 3 lines, at most 12 (`_child_error`). Tests: `tests/test_fixer_round6.py`, `tests/test_fixer_round6_git.py`. |
| D51 | fixer round 7 (walk, runs, terminal and viewer findings) | — | No frozen JSON keys or signatures change. Optional additions: origin detail keys ENV `indexes` (all constant `sys.argv` indexes read by the statement, when more than one) and INPUT `fs_state` (true: `os.path.exists` / `isfile` / `isdir` / `getsize` / `getmtime`, `Path.exists()` ... read the file-system state; label "file-system state of X (...)"); IterPair `how` `"index"` for iterations paired by `_branch_repairs`. Normative text in the `cause/walk.py` ("Fixer round 7"), `cause/sources.py`, `align/aligner.py`, `pipeline.py`, `modes/flaky.py`, `modes/runner.py`, `report/termbox.py` and `report/viewdata.py` docstrings. **Walk:** methods that mutate a carried object without writing the attributes the statement reads are stepped over (internal `_Cont.attrs`); class-body / dataclass field defaults and `default_factory=` are followed (`sources.FACTORY_KEYWORDS`); generator expressions and chained generators are followed yield by yield; a path-only difference at `open(p)` / `Path(p).read_text()` is INPUT (`sources.path_names`, `PATH_OPENERS`); `sys.argv[i]` names the differing index. **build_chains** (refines 5.7): the re-selected VALUE fork's chain is the output chain's suffix; with no VALUE on the output chain the earliest OUTPUT divergence is the fork (the "provisional fork stays" rule is gone); one extra `group:<id>` chain per Also row (kind, group) that has none (at most `max_groups`). **Aligner:** a `while` loop (no header values) whose iterations differ in shape but write the same first value is re-paired by index (`_branch_repairs`, at most 8), so a branch taken in one run only is a CONTROL, not EXTRA ITERATION. **Runs:** `run` warns first when run A created / changed / removed files in the working directory before run B started ("... did not start from the same file-system state ..."; `pipeline.cwd_snapshot`, `pipeline.state_write_warning`); sequential `flaky` does the same for the runs before the failing run of the pair, and its "Reproduce fail" line adds "(reproduces only with the same files in the working directory ...)"; when exactly one `run` command records no Python process the other is compared with an empty trace (`pipeline.one_sided_start_failure`, `pipeline.empty_trace`; exit 1, first warning "run X recorded no Python process (...)"; both failing stays exit 3); leading `NAME=value` words of a command set that run's environment variables (`runner.split_env_prefix`; `original_cmd` keeps them; they win over inherited ones and `env_extra`); flaky's "never passed" message adds the failure lines a program printed on stdout ("stdout:") when stderr names no failure. **Terminal:** the Also list leaves out a VALUE written by a statement whose own call contains the fork (`_encloses_fork`); an EXCEPTION raised in one run only is shown at that run's line (`phrases.fork_line`); a single space between words of a differing output segment is not marked `␠` (only at the line's edges or 2+); `shell_flavor` first looks for the nearest shell among the ancestor processes (`ancestor_shell`: cmd.exe, powershell.exe / pwsh.exe, bash ...), then the variables (D43). **Viewer:** a fork whose region starts earlier (its head is an exception that surfaced in an enclosing statement) is drawn once, at the region's split; EXCEPTION stations are anchored at the Raise of their statement (`viewdata._raise_seq`), not the statement's start; when A's and B's cursor lines do not fit in a source pane together the pane centres the line of the run that has a step there; no font ligatures on any element. **Repr cache identity** (acceptance review, amends D45; normative text: `record/fingerprint.py` module docstring and the `_REPR_CACHE` comment): an entry is `(type, signature, epoch, text, weakref or None)` keyed by `id`; it is reused only when its weak reference is alive and is the encoded object (CPython recycles the ids of freed objects: the old id + type + field-identity match once showed a closed file's name for a new `TextIOWrapper` and put the wrong file into INPUT origins). Across observations only results of a Python-level `__repr__` (`fingerprint._py_repr`) are reused, while the signature is unchanged; C-level reprs (file objects, default `<T object at 0x…>`) are recomputed once per observation, and objects without weakref support reuse only within one observation (same id and type). **Instance change signatures** (second acceptance review, amends D10): `quick_state` of an instance is `("@", weakref, (type, keys, values, subs))` and holds only for that very object, so a name rebound to a NEW object with equal field references (a `with open(p) as fh` loop in one frame, `f = functools.partial(pow, n)`) is re-encoded instead of keeping the first object's text; instances of types with a C-level `__repr__` other than object's (`fingerprint._c_repr`: io objects, partial) get no signature and are re-encoded on each observation, since their text shows state outside `__dict__`; nor do instances with C-level storage inherited from a builtin or extension base (`__basicsize__` larger than a pure-Python class's, `fingerprint._PLAIN_SIZE`: subclasses of deque, bytearray, array, StringIO, even with a Python `__repr__`), whose contents change in place outside `__dict__` (third acceptance review). Remaining, documented in README Limitations: a Python `__repr__` whose text depends on state outside its object (class attributes, module globals) is not re-run when only that outside state changes. **Output and exception order** (acceptance review): optional divergence detail keys `written` (OUTPUT: `{"a","b"}` seqs of the `O` events holding the first differing character, `classify.written_seq`, when they are not the writing steps a/b) and `observed` (any kind: the A seq at which the divergence becomes visible, `_Classifier.observed_a`, when it is not `a.seq`: an OUTPUT when written, an EXCEPTION at its raise, a VALUE delta of a step that made calls at the step's end), optional Station key `at` (`{"a","b"}`, 'out' ticks: where the map draws them, the O events' seqs; `a`/`b` stay the writing steps, the chain keys and click targets). `narrate.first_difference` orders by `observed` (`narrate.observed_seq`), so `print(price(10))` whose output differs because of a branch inside `price` reads "Runs agree for N steps, then FORK", not "then output differs; later FORK" (likewise the git demo's failing `assertEqual(invoice_total(...))`, raised after the fork); when something is observed first it is named: "`limit` differs", "stdout differs", "B raises KeyError", "B calls load(), A does not", "A runs an extra loop iteration", "the runs branch differently at f.py:3", "f() returns a different value" (was "values differ" / "output differs" / "the runs differ"); code-only divergences (`code_only`) never precede the fork. The OUTPUT `div` station sits at `written`; the exit station sorts last. The terminal map draws a region-less 'fork' segment (steps of one run outside every divergence region: in git mode, statements that exist in one revision only) as trunk, and the viewer draws it as that run's detour labelled "B only · N steps" without a region band. The viewer's CODE origin card shows the A / B line texts once (the label quotes them). **Chain polish** (third acceptance review): `build_chains` collapses consecutive links with the same side, file, line, variable, path and values into the newer one (`walk.collapse_repeats`, after the fork re-selection; `t[i] = sum(<genexpr>)` is two steps of one statement); the viewer's "Causal chain" tab counts the cards of the chain shown (links + origin), not the chains the picker offers (those are in the picker's tooltip and optgroup counts); the two run chips share the header row fairly (each grows from 0 to its content width) and a chip's meta ellipsizes before its command. Tests: `tests/test_fixer_round7.py`, `tests/test_fixer_round7_ui.py`, `tests/test_repr_cache_identity.py`, `tests/test_fixer_round8.py`, `tests/test_fixer_round9.py`. |
| D52 | first CI round: Linux and macOS | — | No new JSON keys or frozen signatures. **Forked children** (`os.fork`, multiprocessing's fork and forkserver start methods): an `os.register_at_fork` hook (`Recorder._fork_child`, same in `SettraceRecorder`) makes the child record into **its own trace** and never into the parent's: the inherited writer is abandoned unwritten (`TraceWriter.abandon`: the inherited descriptor is pointed at the null device, so no finalizer or gzip trailer reaches the parent's file). The child takes its header at the fork (`ppid` is the parent even if it exits first) and claims the next ordinal and creates its file at the first flush (`TraceWriter(opener=...)`), so a child that execs first (`os.execv`) leaves no file and no gap in the ordinals. The forking thread's running frames of recorded code (from the real Python stack) are declared again at the start of the child's trace (`C` events, new fids, parent links, their locals at the fork), so the child's call tree is connected; the settrace recorder also installs its trace function on the forking thread (a thread it did not trace with threads=main). The child has a fresh step budget (a parent truncated by `--max-steps` does not truncate it). Per-process containers are reset in place (signal wrappers keep deferring handlers out of recorder callbacks). In a child, a return into library code under the inherited frames flushes the writer like an empty shadow stack does (D45; fork-started Pool workers keep their finished tasks when terminated; the same cost as for spawned workers when library code calls user code in a loop there). A fork that `subprocess` is about to exec (a `preexec_fn`: CPython runs the at-fork hooks only then) and a recorder started with an explicit trace path record nothing in the child and create no file. Before, a forked child kept the parent's recorder and wrote into the parent's trace. **Thread numbers** (threads=all): the OS reuses an ended thread's ident (pthreads); a new thread under a reused ident gets the next `T` ordinal (it used to continue the old thread's number). It is told apart by its `threading.Thread` object (`threading._active`) and, for threads without one (`_thread.start_new_thread`), by a thread-local mark; as a thread-local is already gone while its thread ends, code run then (finalizers) keeps the number of the earlier Thread while that one is still alive. **Paths**: the built-in temp mask also covers `/private/tmp/...` and `/private/var/folders/...` (macOS spellings, `/tmp` and `/var` are symlinks); `explain` makes argument paths relative also through symlinks (realpath of both sides). **Threads** (D44): a `threading.Thread` (subclasses included) hashes as its class, name (digit runs `#`), started or not, daemon flag, target/args/kwargs (remembered from the first look that finds them: `run()` deletes them when the thread ends) and the fields a subclass adds, read from its `__dict__`, not its repr: after `start()` returned, whether it is still running or already finished is scheduling (on 3.12 a running thread's repr would even block on its state lock and fall back to a field dump, so `running` and `stopped` hashed differently); the display is unchanged. **Cleanup**: `gitmode.rmtree` makes a read-only directory writable before removing its entries (POSIX). Tests: `tests/test_fork.py`, `tests/test_threads.py`, `tests/test_explain_redact.py`, `tests/test_normalize.py`, `tests/test_support.py`. |

---

## 1. Conventions (apply everywhere)

* **Sides**: `'a'` / `'b'` in code; `"A"` / `"B"` as keys in report `runs`, `codes`, `files`, `output.*`; `'both'` for matched things.
* **seq**: 0-based index of an *event line* in a trace (`trace.events[seq].seq == seq`). Seqs of A and B are unrelated; `AlignmentIndex` maps between them.
* **fid**: frame id, unique per process, starts at 1, 0 means "no frame". **cid**: code id.
* **Lines** are 1-based source lines. **Columns** in reports are 1-based characters (not bytes).
* **Files** are root-relative paths with `/` separators (absolute with `/` if outside the root). Compare with `os.path.normcase` on Windows. Read sources only through `Trace.source_text` (tokenize.open, which handles PEP 263 and CRLF and honours `trace.source_root`).
* **enc** (value encoding): either a `str` (the full repr of a short scalar) or `[display, hash12, typetag]`. `None`/`null` is never an enc; it means unbound/deleted. Helpers: `tracefile.model.enc_display/enc_hash/enc_type/enc_identical`. Normalized comparison happens only through `align.normalize.Comparator`.
* **Determinism**: every analysis function must be a pure function of its inputs (no time, randomness, set iteration, builtin `hash()` of strings, or id() in outputs), so the same traces produce a byte-identical `.fpdiff.json` except `created` (`forkpoint diff`; for run/flaky/git also exclude the run-dependent RunInfo keys of D35).
* **Time order**: "first/earliest" divergence = smallest `tkey` (D30), never list position.
* **Errors**: user-facing failures raise `modes.runner.RecordingError` (exit 3), `modes.gitmode.GitError` (exit 2/3) or `explain.ExplainError` (exit 2), or return the exit code. Never print raw tracebacks unless `-v`.
* **Standard library only** in the core. `anthropic` is imported lazily, and only inside `forkpoint/explain.py`.
* **Exit codes**: 0 no divergence, 1 divergence found, 2 usage error, 3 recording/run failure (also an unexpected internal error), 130 Ctrl-C.

---

## 2. Pipeline and call graph

```
cli.main(argv)                                    forkpoint/cli.py
 ├─ doctor(options)
 ├─ record → pipeline.record_mode(cmd, output, options)
 ├─ run    → pipeline.run_mode(cmd_a, cmd_b, options)
 │     modes.runner.record_run(cmd, options, run_dir, run_index=1|2, env_extra={"PYTHONHASHSEED":"0"})
 │     modes.runner.select_process(result, options.process)  → ProcessTrace (raises RecordingError)
 │     tracefile.reader.read_trace(path) → Trace     (x2)
 │     pipeline.run_info_from(result, proc, trace, "A"|"B") → RunInfo
 │     pipeline.analyze(ta, tb, mode, options, run_a, run_b, srcmap=None) → DiffReport
 │        align.normalize.Comparator.from_options(options)
 │        tracefile.varindex.VarIndex(trace)                          (x2)
 │        align.aligner.align(ta, tb, srcmap) → Iterator[AlignedPair] (lazy)
 │        align.classify.classify(pairs, ta, tb, comparator=…, varindex_a/b=…, exit_a/b=…, srcmap=…)
 │              → ClassifyResult (divergences, regions, provisional fork, index: AlignmentIndex,
 │                order: AlignedOrder, output forks …)
 │        cause.walk.CausalWalker(ta, tb, result.index, comparator, varindex_a/b, srcmap)
 │        cause.walk.build_chains(result, walker) → {key: CausalChain}
 │              (may re-select a VALUE fork: result.fork is read AFTER this call)
 │        report.build.build_output_diff
 │        report.build.build_timeline(…, chains=chains, comparator=comparator)
 │              = build_segments + build_density + total + build_stations/build_windows
 │        report.build.build_codes / collect_files / report_options
 │        report.narrate.verdict(report), narrate(report)
 │     pipeline.maybe_explain(report, options)   (explain.explain_report(report, model=, redact=) when --explain)
 │     pipeline.emit(report, options, out_dir) → 0|1
 │        DiffReport.save(out_dir/"report.fpdiff.json")
 │        report.html.write_html(report, out_dir/"report.html")
 │        report.term.print_report(report, options, caps=, report_path=, opened=)  (or JSON with --json)
 │        webbrowser.open(...)  when opened (not --no-open / --json, HTML written)
 ├─ diff   → pipeline.diff_mode(path_a, path_b, options)
 ├─ flaky  → modes.flaky.main(cmd, options)   (hunt → select_pair → analyze(mode="flaky") → maybe_explain → emit)
 ├─ git    → modes.gitmode.main(rev_a, rev_b, cmd, options) (worktrees → record → SrcMap.build → analyze(mode="git", srcmap) → maybe_explain → emit)
 ├─ view   → report.server.view_main(path, options)
 ├─ explain→ explain.main(path, options)
 └─ demo   → demo.main(which, options)   (drives run/flaky/git modes on examples/)
```

Every piece is implemented. (During the staged build, unfinished pieces degraded gracefully
while they raised `NotImplementedError`; those fallbacks were removed in 1.0.0.
`pipeline.fallback_verdict` and `report.server.index_and_order` remain as public helpers.)
Tests may call the pieces directly.

Out dir layout (`options.out_dir(mode)`, default `.forkpoint/<YYYY-MM-DD_HHMM>_<mode>/`):
`report.fpdiff.json`, `report.html`, and with `--keep-traces` also `a.fptrace`, `b.fptrace` (RunInfo.trace holds these names; run, flaky and git modes) and, in git mode, `sources.json` = `{file: {"A": text|null, "B": text|null, "b_file"?: B's name of a renamed file (D47)}}` (the SrcMap.build input; needed by `view --serve`). Raw recordings live in a `tempfile.mkdtemp(prefix="fp-…")` dir that is removed afterwards. Relative `run_dir`/`--out` paths are resolved against the cwd before the child starts.

---

## 3. Recording (stages 1-2, implemented)

### 3.1 Child injection (`modes/runner.py`)

`record_run(cmd, options, run_dir, *, run_index=1, label="A", env_extra=None, cwd=None, root=None) -> RunResult`
never raises for child failures. `run_dir` is resolved to an absolute path first. RunResult fields: `cmd`
(after rewrite), `original_cmd`, `cwd`, `root`, `run_dir`, `run_index`, `label`, `exit_code` (None when
unknown or spawn failed), `timed_out`, `duration` (s), `env_extra`, `processes: list[ProcessTrace]` (sorted
by ordinal), `stdout`, `stderr`, `hint` (set when 0 processes were recorded), `error` (spawn failure),
**`warnings`** (list of str, e.g. `"process p0 (…) recorded 0 steps: …"` when the primary trace has a footer
with 0 steps, typically a root/cwd mismatch), and the properties `seed` and `recorded`.
`pipeline.warn_runs(options, *results)` prints the warnings to stderr unless `-q`/`--json`.
`ProcessTrace(ordinal, pid, path, argv, header)`. `trace_steps(path) -> int|None` reads only the footer
(file tail) and returns its `steps`.
`select_process(result, selector=None)`: `None` gives ordinal 0, digits give that ordinal, anything else is a
regex searched in `" ".join(argv)` (an invalid regex raises `RecordingError`, not `re.error`). It raises
`RecordingError("0 processes recorded", hint)`.
Also: `split_command(str)`, `rewrite_python(cmd)` (D28), `python_flags(cmd)`, `injection_hint(cmd)`,
`build_env(options, traces_dir, root, run_index, env_extra, base_env)`, `kill_tree(proc)`, `list_traces(dir)`.

Paths: the recorder canonicalizes code file names and the root with `os.path.normcase(os.path.realpath())`
(cached per file name) before deciding "user code" and computing root-relative names, so a cwd reached
through a junction, a symlink or an 8.3 short name (`C:\Users\RISHIK~1`) records normally.

The child environment: PYTHONPATH = `<pkg>/record/boot` + os.pathsep + existing value; FORKPOINT_OUT = `<run_dir>/traces`;
FORKPOINT_ROOT; FORKPOINT_OPTS (`Options.recorder_opts()` JSON with keys `max_steps, repr_len, max_elems,
max_depth, max_vars, include, exclude, threads, gzip`); FORKPOINT_PKG; FORKPOINT_RUN_INDEX. PYTHONUTF8 is **not** set (D44): the child keeps the user's value.
`env_extra` is applied **before** the injection (a value of None deletes the variable).
**Encoding:** since D44 the child runs in the same UTF-8 mode as an unrecorded run (`open()` without
`encoding=` and the console use the ANSI code page unless the user sets PYTHONUTF8); the trace writer is
ASCII-only, and `stdout.txt` / `stderr.txt` are decoded as UTF-8, else the ANSI code page / locale encoding.
The header still records `utf8_mode` and `native_encoding` (the encoding the program would use without UTF-8 mode).

Child footprint: the boot module and the recorder import only C/frozen modules (`_thread`, `_blake2`,
`_operator`, `_json`, `_frozen_importlib*`, `io`, `itertools`, `atexit`) plus the record modules (as `_forkpoint_rec.record.*`, D45), so
`sys.modules` of the program contains ~14 extra entries (was 66); `json`, `hashlib`, `re`, `importlib.util`,
`sysconfig`, `fnmatch`, `gzip` are not preloaded (gzip/fnmatch are imported lazily when used).

### 3.2 Trace file format (`.fptrace`, JSON Lines; gzip if the magic bytes say so)

Line 1, the header (key `k` comes first):
```json
{"k":"hdr","fp":1,"py":"3.14.3","impl":"cpython","argv":["fx_branch.py","5"],"orig_argv":["C:\\Python314\\python.exe","fx_branch.py","5"],
 "exe":"C:/Python314/python.exe","cwd":"C:/…/fixtures","root":"C:/…/fixtures","pid":30100,"ppid":36960,"ordinal":0,
 "env":{"PYTHONHASHSEED":"0","FORKPOINT_RUN_INDEX":"1"},"t0":1797455120.7,"opts":{…},"tool":3,"threads":"main","platform":"win32",
 "utf8_mode":1,"native_encoding":"cp1252"}
```
`py` comes from `sys.version_info`; `tool` is the monitoring tool id used (D26; `null` and `"recorder": "settrace"` for the settrace fallback, D36); `native_encoding` is the
console/ANSI encoding the program would have used without PYTHONUTF8 (Windows: `os.device_encoding(1)` or
`cp<ACP>`; elsewhere the locale encoding). Readers must ignore unknown header keys.
Code record (written lazily, before the first event that uses the cid; it takes no seq):
`{"k":"code","id":3,"file":"fx_branch.py","qual":"classify","first":19,"last":24,"name":"classify","abs":"C:/…/fx_branch.py"}`

Events (arrays, one seq each):

| event | meaning |
|---|---|
| `["C", fid, parent_fid, cid, callsite_line, args_delta]` (+ `"lib"`) | frame start. Parent 0 and line 0 for root frames. `"lib"` means the nearest recorded ancestor is not the immediate caller. args_delta = initial locals |
| `["L", fid, line, delta]` | LINE: `line` is about to run; delta = effects of the **previous** step of this frame |
| `["R", fid, line, ret_enc, delta]` | return (delta = effects of the last step) |
| `["Y", fid, line, value_enc, delta]` | yield (the frame stays alive and keeps its fid) |
| `["Z", fid, line]` | resume (PY_RESUME, or PY_THROW into a suspended generator) |
| `["X", fid, line, exc_type_name, msg]` | RAISE in this frame, **or propagation into it** (one X per frame on the way up); msg truncated to repr_len |
| `["H", fid, line]` | EXCEPTION_HANDLED in this frame |
| `["U", fid, line]` | PY_UNWIND: the frame exits via an exception |
| `["O", fid, "1"\|"2", text]` | stdout/stderr text (coalesced per frame and stream); fid 0 = no recorded frame (for example a traceback printed after unwinding) |
| `["T", thread_ordinal]` | threads=all only: the following events belong to this thread |

Cap record (object line, no seq, at most once per frame): `{"k":"cap","fid":7,"max_vars":64}`: frame 7 has
more data names than `max_vars`; later names are not recorded. The reader sets `Frame.vars_capped = True`.
Names that hold modules, functions, builtins and classes (imports, defs) do **not** count toward the cap, so
the cap keeps data variables. A name skipped because of the cap is never reported as deleted later.

Footer: `{"k":"end","exit":0,"steps":10,"events":17,"truncated":false,"ms":4,"errors":0}` (+ `"error"`: the first
internal error message; + optional `"uncaught"` (D48): the type name of the exception that ended the program with a
traceback: the one the excepthook was called with, else the one that unwound the `__main__` module frame while no
SystemExit was pending; absent when the program ended normally, by SystemExit or by `os._exit`). **No footer** means the process was killed or crashed, so `Trace.complete=False`.
`exit` (always an int) is derived from: the excepthook was called → 1; else the last SystemExit that was raised
or re-raised (RAISE, RERAISE, PY_UNWIND) and not handled afterwards, its code coerced (`None` → 0, `bool` →
int, other non-int → 1); else the `__main__` module frame unwound with an exception (also under `-m pkg`,
where its caller is `<frozen runpy>`) → 1; else 0. RAISE/RERAISE/EXCEPTION_HANDLED/PY_UNWIND stay subscribed
after `--max-steps` truncation, so truncated traces keep the right exit code; stdout/stderr writes after the
truncation are still recorded as `O` events with frame 0 and no step (D44); truncation also releases every
frame reference the recorder held (finalizers run on time).

Writer: events are buffered and flushed every `flush_every` (2048) lines, or every 64 lines once 0.1 s have
passed since the last flush, and on every flush of the program's stdout/stderr (the tap's flush hook), so
`print(..., flush=True); os._exit(n)` keeps the output event. Since D45 `os._exit(n)` itself is wrapped: the
recorder writes its buffer and the footer (`exit` = n) first; the writer is also flushed whenever a thread's shadow
stack becomes empty (Pool workers between tasks). Floats NaN/Infinity are written as JSON
`NaN`/`Infinity` (Python's json reads them).

`delta` maps a name to its enc for new or changed names, or to `null` for deleted names. Module and class-body frames (code
without CO_OPTIMIZED) skip names starting with `__`. Each frame tracks at most `max_vars` (64) data names (cap record above).
Values whose identity is unchanged and which are identity-stable are skipped, and so are containers and instances whose
change signature is unchanged (D10).

Output tap: `sys.stdout`/`sys.stderr` (and `sys.__stdout__`/`sys.__stderr__` when they are the same object) are
replaced by a `TeeStream`, an `io.TextIOBase` subclass created per stream whose class name is the original's
(`TextIOWrapper`), delegating `encoding`, `errors`, `newlines`, `buffer`, `fileno`, `isatty`, `flush` … explicitly and
everything else (`name`, `mode`, `line_buffering`, `reconfigure` …) through `__getattr__`; `uninstall` restores the originals. Programs that check
`isinstance(sys.stdout, io.TextIOBase)` or `sys.stdout is sys.__stdout__` behave as without forkpoint.
User `__repr__` code run by the recorder may raise any `BaseException` (even SystemExit); it is caught (only
KeyboardInterrupt propagates) and the value is encoded as `<unrepr-able T>`.

### 3.3 Observed CPython 3.12–3.14 behaviour (spike, verified by tests/test_recorder.py)

* `sys._getframe(1)` inside a callback **is** the monitored frame. FrameLocalsProxy `.items()` works.
* Generator frames keep `id(frame)` across yields; PY_START fires once, after which PY_RESUME fires. A generator closed early
  fires PY_THROW, then `X GeneratorExit`, then `U`.
* `for` loop: the header line gets a step before **every** iteration **plus one final step** when the iterator is exhausted. Then the
  `else:` body runs (the `else:` keyword line itself gets no step). `while`: the same. `break` produces no final header step.
* A loop written **on one line** produces **one** step for all its iterations. A multi-line comprehension alternates between
  the `for`-clause line and the element line, starting with the `for` line. Its variable appears in locals while it runs and
  is deleted (`null`) afterwards. The element line can be **above** the `for` line and the opening line (`out = [`) gets
  steps too: `{\n k: k\n for k in xs\n}` on lines 13-16 gives `15 13 15 14 15 14 15 14 15 13` (setup header step,
  opening line, 3 × (header, element), exhaustion header step, opening line). `LoopInfo.span_first` and the comprehension
  SETUP rule (`align/regions.py`) handle this. When the opening line is also the element line (`out = [x * 2` /
  `for x in xs]`), 3.12 and 3.13 give the result store one more step on that line after the exhaustion header step
  (3.14 does not); `regions._is_store_step` keeps the last iteration an exit check on every version.
* settrace fallback: while a generator is suspended, `f_lasti` points at `YIELD_VALUE` on 3.12 and 3.14 but at the
  following `RESUME` on 3.13; `settrace_rec.end_kind` accepts both.
* `with` blocks: the `with` line gets a second step when the block exits (`__exit__`).
* An exception in a callee: X in the callee, then U in the callee, then X in each caller frame it propagates into.
* Example (`fx_branch.py 5`): classify steps `[20, 23, 24]`; with 15: `[20, 21, 24]`; `Call.args == {"x": "5"}`.

### 3.4 Trace model (`tracefile/model.py`, `reader.py`, `varindex.py`) — implemented

`read_trace(path) -> Trace` (tolerant: a partial last line, a truncated gzip, a corrupt middle (parsing stops there), unknown kinds,
unknown fids). `read_header(path)`, `iter_records(path, errors)`, `load_records(records, path)`.

Back-attribution: the delta of an `L`/`R`/`Y` event of frame f is merged into **the previous Step of f** (or into
`f.call.args` if f has no step yet). Therefore `Step.delta` = **effects of executing that step**. A header step's delta is
the loop variable assignment (`{"i": "4"}`). The non-step events of f (X/H/U/R/Y/Z/O) after a step go to that step's
`extras`. `Output.step` = the latest Step of the output's frame at write time.

Classes: `Event(seq, fid, line)`, `Step(delta, extras)`, `Call(parent, cid, args, via_lib)` (**its fid is the NEW frame** and its
line is the call site), `Return(value)`, `Raise(exc_type, msg)`, `Handled`, `Unwind`, `Yield(value)`, `Resume`,
`Output(stream, text, step, offset)`, `ThreadSwitch`. `Frame(fid, parent, code, call, depth, ordinal, thread, items, events,
children, end)`: **`items` = own Steps + child Calls in seq order** (the input for regions and the aligner); `events` = own
events (not child calls); `end` = Return|Unwind|None. Properties: `steps`, `first_seq`, `last_seq`.
`Trace(path, header, footer, complete, codes, frames, roots, events, steps, step_seqs, outputs, stdout, stderr,
errors, source_root)` with `root`, `exit_code`, `truncated`, `n_steps`, `argv`, `event(seq)`, `frame(fid)`,
`frame_of(seq)`, `code_of(fid)`, `file_line(seq)`, `step_at_or_before(seq)`, `step_index(seq)`, `stack(fid)`,
`frame_label(frame)`, `frame_ei(fid, loops={fid: [(h, i)]})`, `abs_path`, `source_text`, `source_lines`,
`source_line`, `files()`, `preload_sources({file: text})` (pins texts so `source_text` never reads the disk; used by
the server in git mode). `Frame.vars_capped` is True when the frame hit `max_vars` (cap record).

`VarIndex(trace)`: `names(fid)`, `timeline(fid, name)`, `value_at(fid, name, seq)` (the value just **before** event seq),
`value_after(fid, name, seq)`, `last_write(fid, name, before_seq) -> Step|Call|None`, `writes`, `locals_at`,
`locals_after`, `is_param`. Writes are *observed changes*. A mutation made by a callee shows up in the caller on the step that
contains the call, and also inside the callee if it holds a reference.

---

## 4. Shared types (`forkpoint/datatypes.py`) — implemented, frozen

Region tree: `LoopInfo(file, header, body_first, body_last, last, kind, span_first=0)` with `first` (= span_first or
header) and `contains(line)` (the loop extent [first, last]), `IterationNode(index, children,
header_step, header_value, shape, exit_check)`, `LoopNode(loop, iterations)`, `FrameTree(frame, children)`; helpers
`iter_tree_steps(items, trace, into_calls=False)`, `subtree_size(item, trace) -> (steps, calls)`.

Aligned stream: `AlignCtx(fa, fb, loops, parent, depth)` with `loop_suffix(side)`;
`StepPair(a, b, ctx)`, `CallPair(a, b, ctx, child)`, `FrameEnd(a: Frame, b: Frame, ctx)`, `LoopPair(a, b, ctx)`,
`IterPair(a, b, ctx, how)`, `ExtraIteration(side, iteration, loop, other, ctx, anchor=None)`, `LoopEnd(a, b, ctx)`,
`Unmatched(side, item, ctx, anchor)`. Each has `op` ('=', '-' or '+'), `kind`, `a_seq`, `b_seq`.
`ExtraIteration.anchor` = (a_seq, b_seq): per side the `last_seq` of the previous matched iteration of the loop, or
the seq just before the loop's first event (clipped at 0) before the first matched one.
`AlignmentIndex(n_events_a, n_events_b)` with `add`, `add_pair`, `b_of`, `a_of`, `other(side, seq)`, `matched_steps`,
`from_pairs`. `AlignedOrder` (implemented): the aligned order of all Steps as two `array('q')` columns, recorded by
classify (`ClassifyResult.order`); `append(a, b)`, `len`, indexing/iteration as `(a|None, b|None)`,
`positions(side) -> {seq: position}`, `window(side, lo, hi) -> [[a|None, b|None], ...]`.

Classification: `DivergenceKind` (VALUE, CONTROL, EXTRA_CALL, MISSING_CALL, EXTRA_ITERATION, EXCEPTION, OUTPUT, EXIT),
`BEHAVIORAL_KINDS`, `Loc(seq, fid, file, line, ei, qual)`, `VarDiff(name, a, b, path, downstream)`,
`Divergence(id, kind, a, b, side, vars, region, group, downstream, detail, note)` with `ref()`, `Rejoin(a, b, line, file,
b_line=None, b_file=None)`, `Region(id, a, b, fork, fork_line, file, rejoin, divergences, b_line=None, b_file=None)`,
`OutputFork(stream, line, col, offset_a, offset_b, a_seq, b_seq, a_text, b_text)`, `ClassifyResult(...)` (adds
`order: AlignedOrder|None`; `counts` keys in DivergenceKind order, only n > 0) with `match_ratio` and `fork_divergence`.

Causal: `Origin` (TIME, RANDOM, SET_ORDER, FS_ORDER, ENV, INPUT, IDENTITY, CODE, UNKNOWN), `ORIGIN_LABELS`,
`OriginMatch(origin, label, detail)`, `Edge` (data, control, param, return), `ChainStep(side, seq, file, line, var, a, b,
edge, note, path, b_line=None, b_file=None)`, `ChainOrigin(origin, label, file, line, side, seq, detail, b_line=None,
b_file=None)`, `CausalChain(key, steps, origin, truncated)`.

Every type with JSON form has `to_json()` / `from_json()`; those are the ONLY serializers used by the report.
`b_line`/`b_file` are emitted only when set (git mode, B's location differs from A's). Every `seq` dict of a
ChainStep/ChainOrigin is normalized to exactly `{"a": int|null, "b": int|null}` (`datatypes.norm_seq`).

---

## 5. Module contracts (see each module's docstring for the full normative text)

### 5.1 `align/myers.py` (stage 3)
`diff(a, b, *, d_cap=2000) -> list[(tag, i, j, n)]` run-length hunks (`=`, `-`, `+`) tiling both sequences.
Within a change, the `-` hunk comes before the `+` hunk. It is an LCS when D ≤ d_cap; otherwise it uses patience anchors (elements unique on both sides, by LIS), recursion, and then index pairing.
`lcs_pairs`, `patience_anchors`; `ops(script)` (implemented) expands the hunks into per-element ops.
Tests: `tests/test_myers.py` (brute-force DP on 500 random cases; D-cap fallback still gives a valid common subsequence).

### 5.2 `align/srcmap.py` (stage 7)
`SrcMap.identity()` (implemented: `line_key` returns the line). `SrcMap.build({file: (text_a|None, text_b|None)})`
diffs the files line by line (trailing whitespace stripped). It provides `a_to_b`, `b_to_a`, `is_changed`, `text`,
`modified_pair(file, side, line)` and `line_key(side, file, line)`: a mapped line is the **A line number**; a changed
line paired inside a replace hunk is `("Lmod", file, a_line)` on both sides (D29); any other changed line is
`("Lnew", file, digest(text))` (deterministic digest, never builtin `hash`). Stage 7 tests must cover: a shifted
unchanged line maps; an edited `for` header pairs (Lmod) and still `is_changed`; an inserted line never matches.
Optional additions (D50): `is_moved(file, side, line)` (the line belongs to a block of >= 2 identical statement lines
that changed place: it maps like an unchanged line, `is_changed` False) and `has_moves(file, side)`.

### 5.3 `align/regions.py` (stage 3)
`find_loops(source, file) -> [LoopInfo]` (For/AsyncFor/While, plus list/set/dict comprehensions as `kind='comp'` with
header = the line of the first `for` clause, body = the element/`if`/inner-`for` lines (possibly above the header) and
`span_first = min(node.lineno, body_first, header)`; generator expressions are their own frames), `LoopTable(file, loops)`
(implemented: `at_header`, where the outermost loop wins on a shared header line, and `enclosing` over the extent
[first, last]), `loop_table(trace, file)` (cached by path and source hash), `header_value(step)`,
`build_frame_tree(frame, loops) -> FrameTree`, `frame_tree(trace, fid)` (implemented wrapper). The stack machine is
specified in the module docstring: a step outside the extent [first, last] closes a loop; a comprehension's first
header step with an empty delta is a SETUP step placed before the LoopNode. **exit_check**: an iteration that contains
only its header step plus steps on lines outside [body_first, body_last] (else clause, comprehension opening line) and
after which the loop closes. Header value: sorted `name=display` pairs (hash12 for list encs, `<deleted>` for a
deleted name) joined by `", "`, for example `"i=4"`. Stage-3 refinements (module docstring): the frame's end closes
open loops, but only a Return makes the last iteration an exit_check; a lone first iteration of a one-line loop (header
line inside the body range) is opaque, never exit_check; a SETUP step's delta is empty or only deletes names;
`loop_table` sets `LoopTable.genexprs` and a generator expression's loop opens only in its own `<genexpr>` frame;
comprehension header = line of the first clause's target.

### 5.4 `align/aligner.py` (stage 3)
`Aligner(trace_a, trace_b, *, srcmap=None, d_cap=2000)` with `key(side, item, frame_file)`, `tree(side, fid)`,
`pairs()`, `align_frames(fid_a, fid_b, ctx)`; `align(...) = Aligner(...).pairs()`.
Keys: Step `("L", line_key)`; Call `("C", callee.file, callee.qual, line_key(caller file, callsite))`; Loop
`("LOOP", line_key(header))`. The virtual root's children are the root Calls. Iteration pairing: pass 1 uses
(shape, header_value); pass 2 uses shape only if pass 1 matched < 50% of min(len) (and is kept only if it matches more);
leftovers inside one gap are paired by index (every gap, including before the first/after the last match: exit_check
iterations pair only with each other; a leading gap is right-aligned). `Unmatched.anchor` is None at the start of a
frame or iteration body. The driver is iterative (no recursion per frame; deep recursion in the program is safe).
**Stream grammar and ordering (binding):**
```
body(ctx) := item*
item      := StepPair
           | CallPair  body(child_ctx)  FrameEnd
           | LoopPair  ( IterPair body(iter_ctx) | ExtraIteration )*  LoopEnd
           | Unmatched
```
The stream is **call-tree order**, A-major (D30): a CallPair is followed by the callee's whole body, which is not time
order for generators. Within a gap, all side-a items come before all side-b items, each side in seq order.
`Unmatched.anchor` = the (a_seq, b_seq) of the last `=` item in the same ctx, or None; `ExtraIteration.anchor` per
section 4. ExtraIteration, LoopPair and LoopEnd carry the loop's enclosing ctx; IterPair carries its own iteration ctx.
The virtual root's children are ALL root Calls of each trace (atexit/finalizer callbacks and thread roots are extra roots).
Lazy and deterministic (shapes hashed with blake2b, not builtin `hash`).
Tests: `tests/test_aligner_synthetic.py` (must include 2-3 root Calls per side, one of them one-sided),
`tests/test_aligner_fixtures.py` (recorded fixture pairs) and `tests/test_regions.py` (hand-built traces via
`tracefile.reader.load_records`, plus one recorded program). `tests/tracebuild.py` provides `TB` (hand-built traces
with the recorder's delta convention), `render(tree items)` and `tokens(pairs)` / `check_stream(testcase, pairs, ta, tb)`
(grammar, ctx rules, anchors, gap order, every step and call covered exactly once) for later stages' tests.

### 5.5 `align/normalize.py` (stage 4)
`Comparator(masks, mask_re, mask_time, builtin_masks, float_tol)`, `from_options`, `ignored(name)` (implemented),
`mask_text`, `equal(enc_a, enc_b)`, `equal_text`, `diff_deltas(da, db) -> [names]`,
`first_text_diff(a, b) -> (line, col, offset_a, offset_b) | None` (the masked positions are mapped back to raw offsets).
Built-in masks: **implemented** in `builtin_masks(tempdir=None)` / `apply_builtin_masks(s)` (the single definition
`mask_text` must use, tested in `tests/test_normalize.py`): addresses `0x[0-9a-fA-F]{6,}` → `0x…`, `\bid=\d+` →
`id=…`, and temp paths → `…`: `tempfile.gettempdir()` and its realpath in the **raw** (`C:\T\x`), **repr-escaped**
(`C:\\T\\x`, as inside a str display) and **forward-slash** (`C:/T/x`) spellings, case-insensitive on Windows,
plus the following path characters; generic `/tmp/…`, `/var/folders/…` (each also under macOS's `/private/`, where `/tmp` and `/var` resolve) and `…AppData<sep>Local<sep>Temp<sep>…`.
Float rule: `abs(a-b) <= max(tol, tol*max(|a|,|b|))`.

### 5.6 `align/classify.py` (stage 4)
`classify(pairs, ta, tb, *, comparator, varindex_a, varindex_b, exit_a, exit_b, srcmap) -> ClassifyResult`;
`output_fork(ta, tb, comparator, stream='1'|'2') -> OutputFork|None`; `exec_index(trace, fid, ctx, side)` and
`loc_of(trace, seq, ctx, side)` are **implemented** (use them for every `Loc`). The rules per kind, regions, taint
suppression, headline selection and warnings are in the module docstring (normative; summarized in D30-D32):
pass 1 consumes the stream once (builds `index` and `order`, emits divergences; OUTPUT and EXIT are appended after the
stream), pass 2 computes `downstream` by inputs, regions (openers = behavioral kinds except EXIT, else non-downstream
VALUEs), the provisional headline by `tkey`, `group_heads`, `counts` and warnings. Divergence `detail` schema:

| kind | `a` / `b` Loc | `detail` keys |
|---|---|---|
| VALUE | the matched Steps (or Calls for `where=args`, or Return events for `where=return`) | `where`: `"delta"\|"args"\|"return"\|"yield"` |
| CONTROL | the first unmatched step on each side (a side without one gets the rejoin step's Loc, or a Loc with seq None at the branch line) | `branch_line`, `branch_seq: {"a","b"}`, `a_lines`, `b_lines` (first ≤ 20 lines of each gap), `na`, `nb` (steps per side, callee subtrees included), `test` (the condition's source text, or ""), **`taken`** `{"a","b"}`: `"then"\|"elif"\|"else"\|"body"\|"exit"\|"case <k>"\|"handler <Type>"\|"try"\|"after"\|null`, **`cond`** `{"a","b"}`: bool or null (then/body → true, else/elif/exit → false), `at_start` (true when the gap opens a frame/iteration body: anchor None), optional `branch_side` (`"a"\|"b"`, git mode: the branch statement exists in that revision only, D43), optional `test_b` (git mode: B's condition text when it was edited, D43), `raises` (one-sided raises inside the gap: `[{"side","type","msg","seq"}]`, may be absent). `taken`/`cond` are computed by classify via `ast` of the branch statement on each side's source. |
| EXTRA_CALL / MISSING_CALL | the present side: the call site Loc (seq = the Call seq); the other side: `loc_of(anchor seq)` | `qual`, `file` (callee), `callsite`, `steps`, `calls` (subtree size), optional `code_only` (git: the call site changed, D47) |
| EXTRA_ITERATION | the present side: the iteration's header step; the other side: `loc_of(ExtraIteration.anchor seq)` (whole unmatched loop: `Unmatched.anchor`) | `header`, `index` (1-based), `header_value` (display text of the header's variables, D43), `count` (iterations, for a whole unmatched loop), `steps`, optional `code_only` (git: the header line changed, D47) |
| EXCEPTION | both steps of the matched pair whose extras hold the origin X (escaping raise in a CONTROL gap: the raising step, other side `loc_of(anchor)`) | `a`, `b`: `{"type","msg"}` or null; `escaped`: bool; `frames` (frames unwound on the raising side); `skipped` `{"a": n, "b": n}` (steps the other side ran that the unwinding side skipped); optional `unwound` `{"a": n, "b": m}` (both sides raise: frames unwound on each side, D47); optional `fate` `{side: "caught"\|"library"\|"uncaught"}` per raising side (D48: recorded code handled it / it propagated out of the recorded code and library code caught it / it ended the program with a traceback) and `caught_in` `{side: qual}` (caught by a recorded caller, not the raising frame) |
| OUTPUT | the steps that wrote the first differing char | `stream`, `line`, `col`, `a_text`, `b_text` |
| EXIT | the last Step of each trace | `a`, `b` (exit codes), `a_truncated`, `b_truncated`, `a_complete`, `b_complete` |

`group` = `"file:line"` (CONTROL: the branch line; at_start CONTROL: `"<callee file>:<def line>"`; EXTRA_*: the call
site / header line; VALUE: the step line).

### 5.7 `cause/defuse.py`, `cause/sources.py`, `cause/walk.py` (stage 5)
`DefUse(source_provider).at(file, line) -> StmtInfo(file, line, uses, paths, defs, def_paths, mutates, calls,
branch, branch_kind, test_uses, returns, text, node)`; `params(file, first_line, qual)`;
`arg_names_for_param(call, params, param)`; `CallSite(callee, args, kwargs, starred, line, col)`.
`sources.match(node, typetags) -> OriginMatch|None`, `match_source(source, line, typetags)`, `code_origin(...)`
(implemented). The pattern table and its priority order are in the docstring.
`sources.match(node, typetags, displays=None)` / `match_source(source, line, typetags, displays=None)`: INPUT reads are
recognized by the typetag of the object read (`FILE_TYPETAGS`, csv `CSV_TYPETAGS`), the source name from a literal path or
the `name='…'` field of the object's display (D33).
`CausalWalker(ta, tb, index, comparator, *, varindex_a, varindex_b, srcmap, max_len=32)` (32 since round 4 (D47), 24 since round 2; was 12) with
`walk_divergence(div, key)`, `walk_output(side, step_seq, key=None)`, `walk_from(a_seq, b_seq, names, key, control=False)`;
`build_chains(result, walker, max_groups=20, max_outputs=200) -> {key: CausalChain}` (insertion order: `fork`,
`group:*`, `out:*`; `out:*` keys come from `report.build.differing_output_steps`, both sides). In git mode each side uses
its own sources (`trace.source_text`), and a write on a changed line (`srcmap.is_changed`) ends at a CODE origin.
**First link** (module docstring table, binding): `value_at` is the value *before* an event, so a walk never starts by
comparing the divergent step's own writes. The first ChainStep is the start step itself (VALUE delta: edge `data`, var
= first differing var, a/b = its values; args: edge `param`; return/yield: edge `return`; CONTROL: the branch step,
edge `control`; output: the writing step, edge `data`), and the walk continues with that step's *uses* compared before
it. A start whose uses are all equal ends at an origin candidate for the start step (never an empty chain).
**VALUE fork re-selection** (SPEC 5.3 rule 2) happens in `build_chains`: when classify's fork is a VALUE and an output
fork exists, the fork becomes the earliest (tkey) non-downstream VALUE divergence whose step lies on the output fork's
chain, and its `fork` chain is that chain from the value's step on; when no such VALUE exists the earliest OUTPUT
divergence becomes the fork (D51); `result.fork`/`group_heads` are updated in place before `fork` is walked.
**INPUT `source_line`**: for line-oriented reads (readline, next, iteration, csv rows) = the 1-based count of steps of the
origin's frame on the origin's line up to the origin step, plus (D41) one-line reads of the same reader variable on other
non-loop lines of the frame since the reader was last bound (`header = next(rd)`); whole-file reads → null.
**Origin `detail` keys** (additive, informational; the `label` is always self-contained): ENV `name` (+ `index` for
`sys.argv[i]`, + `indexes` when the statement reads several constant indexes, D51); SET_ORDER `name`, `typetag`, `how`;
TIME/RANDOM/FS_ORDER/IDENTITY `call`; INPUT `source` (B's when the runs read different files, A's then in `a_source`),
`source_line`, `reader` (+ `fs_state` true when the statement reads the file-system state, `os.path.exists` etc., D51). A walk that raises inside
`build_chains` is skipped and adds the warning `causal walk for <key> failed: <Type>: <msg>` to `result.warnings`.

### 5.8 `report/build.py` (stage 4; windows stage 8)
One owner per function (module docstring table): stage 4 `build_output_diff(ta, tb, result, comparator) -> OutputDiff`,
`build_segments(ta, tb, result)`, `collect_files(ta, tb, report, budget)`; stage 8 `build_stations(ta, tb, result)` and
`build_windows(ta, tb, result, va, vb, chains, *, comparator=None, radius=250, steps_cap=60000)`; implemented:
`differing_output_steps(ta, tb, comparator) -> [(side, step_seq)]` (shared with build_chains: every output-writing
step whose masked line differs, both sides), `build_density(ta, result, buckets=200)` (buckets keyed by A **seq**),
`build_timeline(ta, tb, result, va, vb, *, chains=None, comparator=None, radius, steps_cap)` (glue: segments +
density + total + stations/windows), `build_codes`, `report_options`.
Everything works from `result.index`, `result.regions`, `result.divergences` and **`result.order`** (the AlignedOrder
recorded by classify); nothing re-runs the aligner. Windows get a point for every chain step/origin of every chain and
every `differing_output_steps` entry; `Window.init` holds, per frame in `stacks`, the locals just before that frame's
first step inside the window (Call args for frames entered inside it).

### 5.9 `report/narrate.py` (stage 4/5)
Implemented: `visible_ws(s, all_spaces=False)` (marks leading and trailing spaces inside quotes as `␠`, and tabs, newlines and NBSP
everywhere), `show_value(enc)`, `char_diff(a, b)`, `verdict(report)`, `narrate(report) -> [str]` and
`chain_sentence(chain, report)` (`narrate` starts with the fork chain's sentence).
The output must be stable (it is golden-tested).

### 5.10 `report/term.py` (stage 4; Progress stage 6)
`render(report, *, width=80, ascii=False, color=False, report_path=None, opened=False) -> str` (pure; golden tests at
width 80 in the ascii and color variants), `subway(report, width, ascii, color)`, `print_report(report, options, *, caps,
file, report_path, opened=False)` (stage 4); `Progress(total, caps, file).update(done, passes, fails, note)`, `.finish(note)`
(stage 6). Colors and the layout are in the docstring; the layout includes the CONTROL `taken`/`cond` line, an **Explain
block** when `report.explain` is set, "Reproduce fail: PYTHONHASHSEED=<seed> <original_cmd or cmd>" (flaky) and
"Report: <path>" + " (opened in browser)" only when `opened` (pipeline.emit decides before printing).
`winterm.enable(ascii, color) -> TermCaps(color, unicode, vt, width)` with `.box` (UNICODE_BOX / ASCII_BOX) is implemented.

### 5.11 `report/html.py` (stage 8), `report/viewer/*`, `report/server.py` (stage 9)
`embed_json(report)` (implemented: escapes `</` as `<\/`, `<!--` as `<\u0021--`, plus U+2028 and U+2029; tested),
`render_html(report) -> str`, `write_html(report, path) -> Path`. Template placeholders in `viewer/viewer.html`:
`FP_TITLE`, `/*FP_CSS*/`, `FP_DATA`, `/*FP_JS*/`, each present exactly once and nowhere else (not in comments).
Substitution: each replaced once **at its template position** (the template is cut at the four placeholder positions
before any value is inserted, so inserted text, e.g. a title naming a file `FP_DATA.py`, is never substituted again;
FP_TITLE is html-escaped). Exactly one `<script type="application/json" id="fp-data">`. No external resources.
`viewer.js` must pass `node --check`. Palette: A `#F5A524`, B `#22D3EE`, trunk `#E8E6E3`, fork `#F43F5E`.
Viewer behaviour relied on by `tests/test_viewer_ux.py` (no report keys involved): URL-hash values that do not fit
the report (unknown seqs/divergence/chain/tab, malformed `%`-escapes, prototype keys such as `__proto__`) are ignored
with a toast and the cursor falls back to the fork; the side panel is rebuilt only when its content changes (a cursor
move just moves the "on" marks) and lists divergences in pages of 200; bidi control characters (U+061C, U+200E/F,
U+202A-202E, U+2066-2069) are never inserted raw (marker spans in HTML, `[U+202E RLO]` in plain-text contexts);
`window.forkpoint.flush()` runs a queued cursor render synchronously (automation hook, next to `step`, `goDiv`, ...).
Server: `resolve_report(path)`, `serve(path, port=0, open_browser=True, block=True) -> (server, url)`,
`view_main(path, options)`. Endpoints (exact shapes in the module docstring): `/`, `/api/report`,
`/api/steps?side=&from=&to=` → `{"side","from","to","steps","stacks","init","pairs"}` (≤ 20,000 steps; Window rules for
one side; `pairs` = `ClassifyResult.order.window(side, from, to)`), `/api/walk?side=&seq=` →
`{"key": "walk:<side>:<seq>", "chain": [CausalChain JSON]}` (`walk_from` starting AT that step, or `walk_output` if it
wrote differing output). The server loads the kept traces and re-runs align+classify once (cached) for the
AlignmentIndex/AlignedOrder; in git mode it requires `sources.json` (both revisions' texts → `Trace.preload_sources` and
`SrcMap.build`). Missing traces/sources → 404 `{"error": "traces not kept", "hint": "re-run with --keep-traces …"}`;
bad parameters → 400 `{"error": …}`.
Stage-9 refinements (server.py docstring, normative, no key changes): one `/api/steps` response also spans at most
60,000 aligned positions in `pairs` (`MAX_PAIRS_PER_REQUEST`); when either cap applies `to` is lowered to the last
returned seq and the client continues at `to + 1`. Unknown paths → 404
`{"error": "not found"}`; non-GET/HEAD → 405; a Host header other than `127.0.0.1`/`localhost` on the port → 403. The
viewer, when served, loads steps past a window edge in 400-step chunks and merges them into that window (init from the
window holding each frame's first step); offline it says which steps were skipped. Viewer data budgets: windows ≤ 60,000
steps per side (`WINDOW_STEPS_CAP`), files ≤ 2 MB (`FILES_BUDGET`), chains `max_len` 32 (D47) / 20 groups / 200 outputs;
the top bar shows "steps embedded N / M" when the windows do not cover both runs.

### 5.12 `modes/flaky.py` (stage 6), `modes/gitmode.py` (stage 7)
Flaky: `seed_for(i)`, `classify_outcome(result, options)`, `select_pair(runs)`, `hunt(cmd, options, work_dir,
progress=None) -> FlakyResult`, `main(cmd, options)`. `FlakyRun(index, result, outcome, seed, steps)` with `label`
`#i PASS|FAIL`; `FlakyResult(runs, pass_run, fail_run, interrupted)`. B = the first fail; A = the pass with the closest step
count. "never failed in N runs" gives exit 0. Then analyze → `pipeline.maybe_explain` → emit.
Git: `GitError(message, exit_code)`, `Worktree(rev, sha, path)`, `git(args, cwd, check)`, `find_repo`, `add_worktree`,
`remove_worktree`, `main(rev_a, rev_b, cmd, options)`. RunInfo.git = `{"rev","sha","worktree"}`; set
`trace.source_root` to the worktree. Then analyze(srcmap) → `pipeline.maybe_explain` → emit; with `--keep-traces` also
`a.fptrace`/`b.fptrace` and `sources.json`. Cleanup happens in `finally`.

### 5.13 `explain.py` (stage 12), `demo.py` (stage 10), `record/settrace_rec.py` (stage 11)
See their docstrings (and D36-D38). `explain.RESULT_SCHEMA` is fixed (nullable fields use `anyOf`, never `"type": [..., "null"]`;
tested). `ExplainError(message, exit_code=2)`. `build_payload(report, redact)`, `parse_result(message, model)`,
`explain_report(report, client=None, model, redact)`, `main(path, options, client=None)`. Callers: `forkpoint explain`
and `pipeline.maybe_explain(report, options)` → `explain_report(report, model=options.model, redact=options.redact)`
(`--redact` is a shared option next to `--explain`). **Read the claude-api skill README before writing the client code.**
`demo.DEMOS`, `demo.EXAMPLES_DIR`, `demo.main(which, options)`: per-demo out dirs via
`dataclasses.replace(options, out=str(base / name))`; reports carry the driven mode (never `"demo"`); the race demo must
fail deterministically (FORKPOINT_RUN_INDEX parity), see the docstring.

---

## 6. Options (`config.Options`) — implemented

Fields (the CLI dest names are identical): root, include, exclude, mask, mask_re, mask_time, builtin_masks, float_tol,
max_steps (2,000,000), repr_len (120), max_elems (64), max_depth (3), max_vars (64), threads ("main"), gzip, process,
timeout (300), no_rewrite, vary_hashseed, out, keep_traces, no_open, json, ascii, no_color, quiet, verbose, width,
explain, model ("claude-opus-5-5"), dry_run, redact, runs (30), parallel (1), fail_if_output, pass_if_output, repo,
keep_worktrees, serve, port (0), strict (False; D46). Methods: `from_env`, `merge_namespace`, `root_dir(cwd)`, `recorder_opts()`,
`out_dir(mode)`, `to_dict()`. Precedence: defaults < env < CLI; CLI lists extend env lists.

---

## 7. `.fpdiff.json` schema (exact; produced by `DiffReport.to_json`, consumed by the viewer)

Key order as listed. `Loc` = `{"seq": int|null, "fid": int|null, "file": str, "line": int, "ei": str, "qual": str}`.
`Enc` = string | [display, hash12, typetag] | null.

```jsonc
{
 "fp": 1,
 "tool": {"name": "forkpoint", "version": "1.0.0"},
 "mode": "run" | "diff" | "flaky" | "git",            // demos report the mode they drive
 "created": "2026-12-17T14:12:00+00:00",            // excluded from determinism checks
 "runs": {
   "A": {"cmd": [str], "original_cmd": [str]|null,     // original_cmd: as typed, only when the python rewrite changed it
         "exit": int|null, "steps": int, "seed": str|null, "label": str,
         "git": null | {"rev": str, "sha": str, "worktree": str},
         "cwd": str, "root": str, "process": int, "processes": [{"ordinal": int, "pid": int, "argv": [str]}],
         "truncated": bool, "complete": bool, "timed_out": bool, "duration_ms": int|null,   // run-dependent (D35)
         "trace": str|null,                           // kept trace file name relative to the report dir
         "env": {"PYTHONHASHSEED"?: str, "FORKPOINT_RUN_INDEX"?: str}},
   "B": { …same… }
 },
 "files": {"<file>": {"A": str|null, "B": str|null}},  // B null = same as A (run/flaky); total ≤ 2 MB
 "codes": {"A": {"<cid>": {"file": str, "qual": str, "first": int, "last": int}}, "B": {…}},
 "summary": {
   "identical_prefix": int,
   "fork": null | {"id": int, "kind": str, "group": str, "side": str, "a": Loc|null, "b": Loc|null},
   "root": null | ChainOrigin,                        // origin of the fork chain
   "output_fork": null | OutputFork,                  // stdout first, else stderr
   "verdict": str, "narrative": [str],
   "counts": {"<KIND>": int},                         // only kinds with count > 0, in DivergenceKind order
   "match_ratio": float,                              // rounded to 6 decimals
   "matched_steps": int, "regions": int, "warnings": [str],
   "internal_only"?: true                             // D46: only VALUE differences that reach no output/exit/top-level return
 },
 "divergences": [ {"id": int, "kind": str, "side": "a"|"b"|"both", "a": Loc|null, "b": Loc|null,
                   "vars": [{"name": str, "a": Enc, "b": Enc, "path"?: str, "downstream"?: true}],
                   "region": int|null, "group": str, "downstream": bool, "detail": {…per kind, section 5.6…},
                   "note": str} ],
 "regions": [ {"id": int, "a": [int, int]|null, "b": [int, int]|null, "fork": int, "fork_line": int, "file": str,
               "rejoin": null | {"a": int, "b": int, "line": int, "file": str, "b_line"?: int, "b_file"?: str},
               "divergences": [int], "b_line"?: int, "b_file"?: str} ],     // b_*: git mode, only when B differs
 "chains": {
   "fork" | "group:<id>" | "out:<a|b>:<seq>": [
      {"side": "a"|"b"|"both", "seq": {"a": int|null, "b": int|null}, "file": str, "line": int,
       "var": str|null, "a": Enc, "b": Enc, "edge": "data"|"control"|"param"|"return", "note": str, "path"?: str,
       "b_line"?: int, "b_file"?: str},
      …,
      {"origin": "<ORIGIN>", "label": str, "file": str, "line": int, "side": str,
       "seq": {"a": int|null, "b": int|null}, "detail": {…},
       "b_line"?: int, "b_file"?: str},                          // optional, always after the steps
      {"truncated": true}                                         // optional, always last
   ]
 },
 "timeline": {
   "segments": [ {"t": "same", "n": int, "a": [int,int]|null, "b": [int,int]|null, "label": str}
               | {"t": "fork"|"end", "region": int|null, "na": int, "nb": int, "a": [int,int]|null,
                  "b": [int,int]|null, "label": str} ],
   "stations": [ {"t": "call"|"fork"|"div"|"exc"|"extra"|"missing"|"out"|"exit", "a": int|null, "b": int|null,
                  "label": str, "div": int|null} ],
   "windows": [ {"from": {"a": int, "b": int}, "to": {"a": int, "b": int},
                 "steps": {"a": [StepRow], "b": [StepRow]},
                 "stacks": {"a": {"<fid>": {"parent": int, "cid": int, "line": int, "ei": str, "first": int, "last": int}}, "b": {…}},
                 "init": {"a": {"<fid>": {"<name>": Enc}}, "b": {…}},
                 "pairs": [[int|null, int|null]]} ],
   "total": {"a": int, "b": int},
   "density": [[int, int]]                       // [bucket_start_a_SEQ, n_divergences], ≤ 200 equal buckets over A's events
 },
 "output": {
   "stdout": {"A": str, "B": str, "first_diff": OutputFork|null,
              "spans": {"A": [[start, end, step_seq]], "B": [...]}, "truncated": {"A": bool, "B": bool}},
   "stderr": { …same… }
 },
 "explain": null | {"model": str, "summary": str, "hypothesis": str, "fix": str,
                    "confidence": "low"|"medium"|"high", "steps": [{"seq": {"a": int|null, "b": int|null}, "why": str}]},
 "options": {"mask": [...], "mask_re": [...], "mask_time": bool, "builtin_masks": bool, "float_tol": float,
             "max_steps": int, "repr_len": int, "max_elems": int, "max_depth": int, "threads": str,
             "process": str|null, "include": [...], "exclude": [...], "root": str|null,
             "strict"?: true}                                   // D46: only when --strict was given
}
```
`OutputFork` = `{"stream": "stdout"|"stderr", "line": int, "col": int, "offset_a": int, "offset_b": int,
"a_seq": int|null, "b_seq": int|null, "a_text": str, "b_text": str}`.
`StepRow` = `[seq, fid, line, delta]` or `[seq, fid, line, delta, extras]`, where `delta` = `{name: Enc}` (the step's effects)
and `extras` is a list of `["X", type, msg] | ["R", enc] | ["Y", enc] | ["U"] | ["H"] | ["Z"] | ["O", "1"|"2", text]`.
Viewer rules: the locals of a frame at step s = `init` of the window for that frame (its locals just before its first
step inside the window; for a frame entered inside the window, its Call args), plus the deltas of that frame's window steps
with seq < s, applied in order (a `null` value deletes the name). `pairs` is the aligned order of the window's steps. A `files[f].B === null` means "use A". The viewer must cope with empty
`windows`/`stations` (stage 4 output) by showing only the summary, the divergences and the chains.

JSON text: `DiffReport.to_json_str()` gives compact separators and `ensure_ascii=False`. In HTML it goes through `html.embed_json`.

---

## 8. Tests and fixtures

* Runner: `python -m unittest discover -s tests -t .` (tests is a package; `tests/support.py` provides `TempDirMixin`,
  `record_fixture(name, *args, tmp, options, env_extra, cwd, label) -> (RunResult, Trace)` (cwd and root =
  tests/fixtures), `pid_alive`, `frame_by_qual`, `step_lines`). In-process CLI tests call `cli.main([...])`.
  Integration tests for later stages should use `pipeline.analyze` on recorded fixture traces, and `cli.main(["run", …,
  "--no-open", "--out", tmp])` for end-to-end runs.
* Existing suites: test_fingerprint, test_tracefile, test_runner, test_recorder, test_recorder_regressions (exit codes,
  H drop, junction/8.3/symlink cwd, 0-step warning, var cap, hostile repr, truncation finalizers, debugger slot, threads,
  os._exit output, tap transparency, preloaded modules), test_perf (FORKPOINT_SLOW=1; D27), test_perf_align
  (FORKPOINT_SLOW=1; 2×1M synthetic steps: aligner < 30 s / < 1.5 GB, window budget, /api/steps latency), test_server
  (endpoints, errors, CLI, headless-browser lazy loading), test_cli, test_report_model,
  test_datatypes, test_normalize (built-in masks), test_build (implemented build helpers), test_pipeline (degradation,
  explain pass-through, RunInfo), test_imports (every module imports; no `anthropic`; viewer assets present; `node --check`).
* Determinism test (SPEC 8.4) must use `forkpoint diff` on two fixed traces (D35).
* Fixtures (`tests/fixtures/`, generated by `tests/fixtures/make_fixtures.py`: **edit fixtures there and rerun it**, so that
  header line numbers stay correct). Each header documents A vs B and the expected result with exact lines:

| fixture | A | B | key lines |
|---|---|---|---|
| fx_branch.py | `5` | `15` | if 20; then 21 (B); else 23 (A); rejoin 24; argv 28; classify called at 29 |
| fx_extra_iter.py | `4` | `5` | argv 17; header 19; B iteration 5, `i=4` |
| fx_extra_iter_front.py | `1` | `0` | argv 16; header 18; B iteration 1, `i=0` |
| fx_exception.py | `2` | `0` | div 15 (ZeroDivisionError in B, the fork; ONE EXCEPTION, D32); argv 20; counts VALUE 2, EXCEPTION 1, OUTPUT 2, EXIT 1; 1 region; exit 0 vs 1 |
| fx_extra_call.py | `off` | `on` | if 21; call log_warning 22; rejoin 23; argv 27; B writes to stderr |
| fx_value.py | `a` | `b` | open 27; readline 28 (the fork, re-selected by build_chains; classify's provisional fork is `variant` 34); rate 29; argv 34; chdir 35; call 37; tax 38; print 40; stdout line 2 col 8; origin INPUT rate.cfg, source_line 1 |
| fx_hashorder.py | seed s1 | seed s2 | set 12; `first = next(iter(names))` 13 (SET_ORDER); stdout line 1 col 8 |
| fx_recursion.py | `memo` | `plain` | memo test 16; hit 17; recursion 21; fork = CONTROL at 22 (`if memo is not None`, in fib(1)): A 23, B 24; 10 EXTRA_CALL subtrees = 52 extra fib frames (15 vs 67) |
| fx_generator.py | `3` | `4` | gen loop 16 (the fork: EXTRA_ITERATION in B, iteration 4, i=3, by tkey); yield 17; argv 21; consumer loop 24 (also EXTRA_ITERATION in B, iteration 4, v=3) |
| fx_noise.py | — | — | same command; 0 divergences with default masks, > 0 with `--no-builtin-masks` |
| fx_reconverge.py | `fast` | `slow` | if 17; then 18 (A); else 20 (B); rejoin 21; argv 25 (VALUE, region null); loop 28; exactly 1 region |
| fx_attr.py | `30` | `45` | mutate `entry.expires` 22; argv 26; touch call 28 (VALUE on entry) |
| fx_flaky.py | run index ≠ 3 | run index 3 | env 16; if 17; fail 18 (sys.exit(1)) |

---

## 9. Rules for parallel agents

1. **Do not change** public signatures, dataclass fields or JSON keys in `datatypes.py`, `report/model.py`,
   `tracefile/*`, `config.py` or the other frozen modules. Adding *optional* fields with defaults is allowed only together with
   an update to this document (section 4 or 7) and `to_json`/`from_json`.
2. Ownership is **per function** (exactly one owner each; "implemented" = frozen, change only to fix bugs):

   | stage | owns |
   |---|---|
   | 3 | `align/myers.py`, `align/regions.py` (find_loops, loop_table, header_value, build_frame_tree), `align/aligner.py` |
   | 4 | `align/normalize.py` (Comparator methods; `builtin_masks` is implemented), `align/classify.py` (classify, output_fork), `report/build.py`: build_output_diff, build_segments, collect_files; `report/narrate.py`: verdict, narrate; `report/term.py`: render, subway, print_report |
   | 5 | `cause/defuse.py`, `cause/sources.py`, `cause/walk.py` (incl. VALUE fork re-selection in build_chains), `narrate.chain_sentence` |
   | 6 | `modes/flaky.py`, `term.Progress` |
   | 7 | `align/srcmap.py`, `modes/gitmode.py` |
   | 8 | `report/html.py` (render_html, write_html), `report/viewer/*`, `report/build.py`: build_stations, build_windows |
   | 9 | `report/server.py`, performance budgets (window caps, recorder) |
   | 10 | `examples/*`, `demo.py`, README |
   | 11 | `record/settrace_rec.py`, per-thread alignment helpers (`align/threads.py`, D37); the recorder selection in `record/boot/sitecustomize.py` (D36) |
   | 12 | `explain.py` |
   | implemented (all) | `report.build`: differing_output_steps, build_density, build_timeline, build_codes, report_options; `datatypes.*`; `html.embed_json`; `narrate` utils; `pipeline.py`/`cli.py` glue (change only to fix glue bugs, never signatures) |
3. Recorder and trace format changes (stages 9 and 11) must stay backward compatible with readers (`fp: 1`).
4. New tests go in new files named `tests/test_<module>.py`. Keep fixtures small and regenerate them with
   `make_fixtures.py`.
5. Never let analysis code read a source file directly. Use `Trace.source_text`, so that git-mode worktrees and
   `source_root` keep working.

## 10. Known risks (for the people building later stages)

* **Recorder overhead** (D27, D49). About 6 µs per LINE event of scalar-only code (34× on a 300k-event tight loop);
  15-20 µs for statements that make calls and 30-70 µs for statements that change containers (every changed value is
  re-fingerprinted), so numeric loops over lists run 50-300× slower. Growing containers are linear thanks to
  incremental hashing (lists of small scalar tuples too, D49). SPEC 8.3's "< 25×" is not reached; the test bound is
  40× for the scalar loop. Remaining levers: the per-code `--include` scope and `max_steps`. Nested containers get
  nested change signatures up to `SIG_DEPTH` (6) levels within `SIG_BUDGET` (20,000) references (D49); beyond that a
  value is re-fingerprinted on every step of its frame, bounded by ELEM_BUDGET (20,000).
* **User `__repr__` is executed** for instance displays (SPEC 3.3), at most once per observed state of a signable, weak-referenceable object, else once per recorded step that shows it (D45, D51).
  Its stdout is swallowed, but other side effects (mutations, I/O) are not.
* One-line loops and comprehensions are opaque to iteration alignment (a single LINE event).
* A RAISE is recorded in every frame the exception propagates through. Classification must not count the propagation
  X events as separate EXCEPTION divergences (dedupe rule D32, classify docstring).
* Exit codes in footers follow section 3.2 (tested); the runner's `exit_code` (`RunInfo.exit`) still wins when known.
* Change detection limits (D10): EQUAL-tier containers (257..10,000 elements) see in-place changes that keep the length
  and the 16 end elements only at the next amortized full comparison (within ceil(n / budget) observations: lists
  budget 2,048, dicts and sets 256), and miss replacement by an equal scalar of another type; SAMPLED-tier
  containers (> 10,000 elements) miss in-place changes of unsampled elements; their hashes are sample-based (D11).
* The child runs with the recorder imported as `_forkpoint_rec` (D24/D45); a program's own `forkpoint` module is
  unaffected.
