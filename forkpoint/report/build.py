"""Assemble the non-divergence parts of a DiffReport from traces and the
ClassifyResult: output diff, timeline (segments, stations, windows, density),
code tables, embedded source files, option provenance.

Frozen interface (docs/INTERFACES.md section 5.8):

  =========================  ============================================
  function                   produces
  =========================  ============================================
  build_output_diff          ``report.output`` (per-stream line diff)
  differing_output_steps     the steps that wrote differing output
  build_segments             timeline segments (same / fork / rejoin)
  build_density              divergence density buckets (keyed by A seq)
  build_stations             timeline stations (``report.viewdata``)
  build_windows              step windows for the viewer (``report.viewdata``)
  build_timeline             segments + density + total + stations + windows
  collect_files              embedded source files
  build_codes                code tables per run
  report_options             option provenance
  =========================  ============================================

Inputs: everything comes from the traces, the ClassifyResult (its
``index``, ``regions``, ``divergences`` and ``order`` = AlignedOrder, so the
aligner never has to run again), the VarIndexes and, for windows, the
chains (``{key: CausalChain}``) -- ``pipeline.analyze`` calls build_timeline
AFTER build_chains.

All functions are pure (no I/O except reading sources through
``Trace.source_text``) and deterministic.
"""

from __future__ import annotations

from typing import Optional

from forkpoint.align.normalize import Comparator
from forkpoint.config import Options
from forkpoint.datatypes import ClassifyResult
from forkpoint.report.model import (
    FILES_BUDGET, OUTPUT_TEXT_CAP, WINDOW_RADIUS, WINDOW_STEPS_CAP, DiffReport, OutputDiff, Timeline,
)
from forkpoint.tracefile.model import Trace
from forkpoint.tracefile.varindex import VarIndex


def build_output_diff(trace_a: Trace, trace_b: Trace, result: ClassifyResult,
                      comparator: Comparator) -> OutputDiff:
    """stdout/stderr texts of both runs with spans and first differences.

    - ``A``/``B`` = trace.stdout / trace.stderr capped at OUTPUT_TEXT_CAP chars
      (``truncated`` flags set accordingly).
    - ``spans[side]`` = [[start, end, step_seq], ...] from trace.outputs of that
      stream: start = Output.offset, end = start + len(text), step_seq =
      Output.step if not None else Output.seq. Spans beyond the cap are dropped.
    - ``first_diff`` = result.output_fork.to_json() for stdout and
      result.stderr_fork.to_json() for stderr (None when equal).
    Adjacent spans written by the same step are merged.
    """
    od = OutputDiff()
    for stream, sd, fork in (("1", od.stdout, result.output_fork), ("2", od.stderr, result.stderr_fork)):
        for side, t in (("A", trace_a), ("B", trace_b)):
            text = t.stdout if stream == "1" else t.stderr
            setattr(sd, side, text[:OUTPUT_TEXT_CAP])
            sd.truncated[side] = len(text) > OUTPUT_TEXT_CAP
            spans: list = []
            for o in t.outputs:
                if o.stream != stream or not o.text or o.offset >= OUTPUT_TEXT_CAP:
                    continue
                start, end = o.offset, min(o.offset + len(o.text), OUTPUT_TEXT_CAP)
                seq = o.step if o.step is not None else o.seq
                if spans and spans[-1][1] == start and spans[-1][2] == seq:
                    spans[-1][1] = end
                else:
                    spans.append([start, end, seq])
            sd.spans[side] = spans
        sd.first_diff = fork.to_json() if fork is not None else None
    return od


def differing_output_steps(trace_a: Trace, trace_b: Trace, comparator: Comparator) -> list:
    """The output-writing steps whose text differs, as [(side, step_seq)].

    Shared by cause.walk.build_chains ('out:<side>:<seq>' chain keys) and
    build_windows (one window point per entry), so both agree exactly.
    For each stream ('1' stdout, then '2' stderr) both texts are split into
    lines (``str.split('\\n')``; a missing line counts as ''); line k differs
    when ``not comparator.lines_equal(line_a, line_b)`` (masked texts differ,
    beyond --float-tol for numbers).
    Line k covers the char range [start_k, start_k + len(line_k) + 1) (its
    newline included). Then for each differing k in ascending order, for
    side 'a' then 'b', every Output event of that side and stream whose span
    [offset, offset + len(text)) intersects line k's range contributes
    ``Output.step`` (or ``Output.seq`` when it has no step), ascending.
    Each (side, seq) appears once (first occurrence wins).
    """
    out: list = []
    seen: set = set()
    for stream in ("1", "2"):
        texts = {"a": trace_a.stdout if stream == "1" else trace_a.stderr,
                 "b": trace_b.stdout if stream == "1" else trace_b.stderr}
        lines = {side: t.split("\n") for side, t in texts.items()}
        la, lb = lines["a"], lines["b"]
        diff_lines = [k for k in range(max(len(la), len(lb)))
                      if not comparator.lines_equal(la[k] if k < len(la) else "", lb[k] if k < len(lb) else "")]
        if not diff_lines:
            continue
        per_side: dict = {}
        for side, t in (("a", trace_a), ("b", trace_b)):
            starts, pos = [], 0
            for ln in lines[side]:
                starts.append(pos)
                pos += len(ln) + 1
            per_line: dict = {}
            for o in t.outputs:
                if o.stream != stream or not o.text:
                    continue
                lo, hi = o.offset, o.offset + len(o.text)
                for k in diff_lines:
                    if k >= len(starts):
                        break
                    ks = starts[k]
                    if lo < ks + len(lines[side][k]) + 1 and ks < hi:
                        per_line.setdefault(k, set()).add(o.step if o.step is not None else o.seq)
            per_side[side] = per_line
        for k in diff_lines:
            for side in ("a", "b"):
                for seq in sorted(per_side[side].get(k, ())):
                    if (side, seq) not in seen:
                        seen.add((side, seq))
                        out.append((side, seq))
    return out


def build_segments(trace_a: Trace, trace_b: Trace, result: ClassifyResult) -> list:
    """Timeline segments (list[report.model.Segment]) from ``result.order``
    and ``result.regions``: walking the AlignedOrder, a maximal run of
    entries outside every region's [a]/[b] seq span forms a 'same' segment
    (n = number of entries, a/b = [first_seq, last_seq] per side, label =
    ei of the outermost frame entered in it); the entries inside a region's
    spans form its 'fork' segment (na/nb = entries with an A / B seq); if
    the last region has no rejoin, the remaining entries form an 'end'
    segment with that region id. Sum of 'same'.n + fork/end na == steps A
    (likewise nb for B).

    Details: an entry belongs to a region when its A seq lies in the
    region's ``a`` span or its B seq in its ``b`` span (overlapping spans:
    the smallest region id wins). A one-sided entry outside every region
    still cannot be 'same' (it is not shared): it forms a 'fork' segment
    with ``region`` None. 'fork' labels are ``"<KIND> <file>:<line>"`` of
    the region's fork divergence; 'end' labels are ``"no rejoin"``."""
    from forkpoint.report.model import Segment

    order = result.order
    if order is None or not len(order):
        return []
    look_a = _RegionLookup(result.regions, "a")
    look_b = _RegionLookup(result.regions, "b")
    by_id = {r.id: r for r in result.regions}
    last = result.regions[-1] if result.regions else None
    end_from = None  # position after which a non-rejoining last region owns everything
    col_a, col_b = _time_ordered(order.a, order.b)
    n = len(col_a)
    rids: list = [None] * n
    for i in range(n):
        x, y = col_a[i], col_b[i]
        ra = look_a(x) if x >= 0 else None
        rb = look_b(y) if y >= 0 else None
        rids[i] = ra if rb is None else rb if ra is None else min(ra, rb)
    if last is not None and last.rejoin is None:
        for i in range(n - 1, -1, -1):
            if rids[i] == last.id:
                end_from = i + 1
                break

    def label_for(rid) -> str:
        r = by_id.get(rid)
        if r is None:
            return "one-sided steps"
        d = result.divergences[r.fork] if 0 <= r.fork < len(result.divergences) else None
        kind = d.kind.value if d is not None else "FORK"
        return f"{kind} {r.file}:{r.fork_line}" if r.file else kind

    segs: list = []
    cur_key = None
    acc: dict = {}

    def close() -> None:
        if cur_key is None:
            return
        t, rid = cur_key
        a = [acc["a0"], acc["a1"]] if acc["a0"] is not None else None
        b = [acc["b0"], acc["b1"]] if acc["b0"] is not None else None
        if t == "same":
            fid = acc["fid"]
            segs.append(Segment("same", n=acc["n"], a=a, b=b, label=trace_a.frame_ei(fid) if fid else ""))
        else:
            segs.append(Segment(t, na=acc["na"], nb=acc["nb"], a=a, b=b, region=rid,
                                label="no rejoin" if t == "end" else label_for(rid)))

    events_a = trace_a.events
    frames_a = trace_a.frames
    prev_fid = -1
    for i in range(n):
        x, y = col_a[i], col_b[i]
        if end_from is not None and i >= end_from:
            key = ("end", last.id)
        elif rids[i] is not None:
            key = ("fork", rids[i])
        elif x >= 0 and y >= 0:
            key = ("same", None)
        else:
            key = ("fork", None)
        if key != cur_key:
            close()
            cur_key = key
            acc = {"n": 0, "na": 0, "nb": 0, "a0": None, "a1": None, "b0": None, "b1": None, "fid": 0, "depth": 1 << 30}
            prev_fid = -1
        acc["n"] += 1
        if x >= 0:
            acc["na"] += 1
            acc["a0"] = x if acc["a0"] is None else min(acc["a0"], x)
            acc["a1"] = x if acc["a1"] is None else max(acc["a1"], x)
            if key[0] == "same":
                fid = events_a[x].fid
                if fid != prev_fid:
                    prev_fid = fid
                    fr = frames_a.get(fid)
                    if fr is not None and fr.depth < acc["depth"]:
                        acc["depth"], acc["fid"] = fr.depth, fid
        if y >= 0:
            acc["nb"] += 1
            acc["b0"] = y if acc["b0"] is None else min(acc["b0"], y)
            acc["b1"] = y if acc["b1"] is None else max(acc["b1"], y)
    close()
    return segs


def _time_ordered(col_a, col_b) -> tuple:
    """The AlignedOrder columns in time order. The aligned stream is
    call-tree order (D30): the body of a generator / coroutine frame comes in
    one block after its CallPair although it ran interleaved with its
    caller (``await asyncio.gather(...)``), which would draw the timeline out
    of order. Entries are stably sorted by A seq (a one-sided B entry keeps
    the A seq of the entry before it); already ordered columns (no
    suspending frame) are returned unchanged."""
    keys = []
    last = -1
    ordered = True
    for x in col_a:
        if x >= 0:
            if x < last:
                ordered = False
            last = x
        keys.append(last)
    if ordered:
        return col_a, col_b
    perm = sorted(range(len(keys)), key=keys.__getitem__)
    return [col_a[i] for i in perm], [col_b[i] for i in perm]


class _RegionLookup:
    """seq -> smallest id of the regions whose span (one side) contains it."""

    def __init__(self, regions: list, side: str) -> None:
        import heapq

        iv = sorted((r.a if side == "a" else r.b)[0:2] + [r.id] for r in regions
                    if (r.a if side == "a" else r.b))
        points = sorted({p for lo, hi, _ in iv for p in (lo, hi + 1)})
        self.starts: list = []
        self.rids: list = []
        heap: list = []
        j = 0
        for pt in points:
            while j < len(iv) and iv[j][0] <= pt:
                heapq.heappush(heap, (iv[j][2], iv[j][1]))
                j += 1
            while heap and heap[0][1] < pt:
                heapq.heappop(heap)
            rid = heap[0][0] if heap else None  # ended intervals below the top have larger ids
            self.starts.append(pt)
            self.rids.append(rid)

    def __call__(self, seq: int):
        from bisect import bisect_right

        i = bisect_right(self.starts, seq) - 1
        return self.rids[i] if i >= 0 else None


def build_density(trace_a: Trace, result: ClassifyResult, *, buckets: int = 200) -> list:
    """Minimap histogram keyed by A SEQ (like every other position in the
    report): ``[[bucket_start_a_seq, n_divergences], ...]`` with at most
    ``buckets`` equal-width buckets over [0, len(trace_a.events)); bucket
    width = ceil(n_events / buckets) (>= 1). A divergence counts in the
    bucket of its A position: ``d.a.seq`` (for one-sided B divergences that
    is the anchor seq); divergences with no A seq are skipped. Every bucket
    is listed (zeros included). [] when trace A has no events."""
    n = len(trace_a.events)
    if n <= 0:
        return []
    width = max(1, -(-n // max(1, buckets)))
    counts = [0] * (-(-n // width))
    for d in result.divergences:
        seq = d.a.seq if d.a is not None else None
        if seq is not None and 0 <= seq < n:
            counts[seq // width] += 1
    return [[i * width, c] for i, c in enumerate(counts)]


def build_stations(trace_a: Trace, trace_b: Trace, result: ClassifyResult) -> list:
    """Timeline stations (list[report.model.Station]), sorted by
    (a if not None else the A anchor, b): 'call' for frames at depth <= 1
    (label = qual), 'fork' for the headline fork, 'div' for other group
    heads, 'exc' for EXCEPTION divergences (at the origin X's step), 'extra'
    / 'missing' for EXTRA_CALL+EXTRA_ITERATION / MISSING_CALL, 'out' for
    Output events (both sides, at most 500, earliest first), 'exit' at the
    last step of each side. Implemented in ``report.viewdata`` (labels, anchors and caps: its module docstring)."""
    from forkpoint.report import viewdata

    return viewdata.build_stations(trace_a, trace_b, result)


def build_windows(trace_a: Trace, trace_b: Trace, result: ClassifyResult, varindex_a: VarIndex,
                  varindex_b: VarIndex, chains: dict, *, comparator: Optional[Comparator] = None,
                  radius: int = WINDOW_RADIUS, steps_cap: int = WINDOW_STEPS_CAP) -> list:
    """Viewer windows (list[report.model.Window]).

    Points of interest, in priority order: the headline fork; the other
    group heads; every chain step and origin seq of every chain in
    ``chains``; the output fork's a_seq/b_seq; every (side, seq) of
    ``differing_output_steps`` (needs ``comparator``; skipped when None).
    Each point becomes the AlignedOrder position of its seq (``result.order
    .positions(side)``); a window covers positions [p - radius, p + radius]
    of the AlignedOrder; overlapping/adjacent windows are merged; windows
    are added nearest-to-fork first until ``steps_cap`` steps per side are
    used. Per window: from/to = the min/max seq per side among its entries;
    steps = StepRows of those entries; pairs = the entries in aligned order
    (``[[a|null, b|null], ...]``); stacks/init per report.model.Window
    (init per frame = locals just before that frame's FIRST step inside the
    window, so frames entered inside the window get their Call args).
    Implemented in ``report.viewdata`` (two point tiers:
    the points above, then every other divergence with the remaining
    budget; non-Step seqs map to the latest Step at or before them)."""
    from forkpoint.report import viewdata

    return viewdata.build_windows(trace_a, trace_b, result, varindex_a, varindex_b, chains,
                                  comparator=comparator, radius=radius, steps_cap=steps_cap)


def build_timeline(trace_a: Trace, trace_b: Trace, result: ClassifyResult,
                   varindex_a: VarIndex, varindex_b: VarIndex, *, chains: Optional[dict] = None,
                   comparator: Optional[Comparator] = None,
                   radius: int = WINDOW_RADIUS, steps_cap: int = WINDOW_STEPS_CAP) -> Timeline:
    """Subway-map data = build_segments + build_stations + build_windows +
    build_density + total ({"a": trace_a.n_steps, "b": trace_b.n_steps}).
    """
    tl = Timeline(total={"a": trace_a.n_steps, "b": trace_b.n_steps})
    tl.segments = build_segments(trace_a, trace_b, result)
    tl.density = build_density(trace_a, result)
    tl.stations = build_stations(trace_a, trace_b, result)
    tl.windows = build_windows(trace_a, trace_b, result, varindex_a, varindex_b, chains or {},
                               comparator=comparator, radius=radius, steps_cap=steps_cap)
    return tl


def build_codes(trace_a: Trace, trace_b: Trace) -> dict:
    """{"A": {"<cid>": {"file","qual","first","last"}}, "B": {...}} for every
    code record of each trace (cid keys are strings, sorted numerically)."""
    out: dict = {}
    for side, t in (("A", trace_a), ("B", trace_b)):
        out[side] = {str(cid): {"file": c.file, "qual": c.qual, "first": c.first, "last": c.last}
                     for cid, c in sorted(t.codes.items())}
    return out


def collect_files(trace_a: Trace, trace_b: Trace, report: DiffReport, *,
                  budget: int = FILES_BUDGET) -> dict:
    """{file: {"A": text|None, "B": text|None}} for every file referenced by
    report divergences (a/b Loc.file), chain steps/origins, regions and the
    code records of frames appearing in timeline windows -- in that priority
    order until ``budget`` characters are used. "B" is None when B's text is
    identical to A's (run/flaky mode); in git mode both are filled when they
    differ. Sources come from Trace.source_text (respects source_root).
    A file that does not fit in the remaining budget is skipped (smaller
    files after it may still fit). Unreadable files are not listed."""
    order: dict = {}

    def add(file) -> None:
        if file and isinstance(file, str) and file not in ("?",) and not file.startswith("<"):
            order.setdefault(file, None)

    for d in report.divergences:
        for loc in (d.a, d.b):
            if loc is not None:
                add(loc.file)
        if isinstance(d.detail, dict) and d.detail.get("file"):
            add(d.detail.get("file"))
    for ch in report.chains.values():
        for st in ch.steps:
            add(st.file)
            add(st.b_file)
        if ch.origin is not None:
            add(ch.origin.file)
            add(ch.origin.b_file)
    for r in report.regions:
        add(r.file)
        add(r.b_file)
        if r.rejoin is not None:
            add(r.rejoin.file)
            add(r.rejoin.b_file)
    codes = report.codes or {}
    for w in report.timeline.windows:
        for side, key in (("a", "A"), ("b", "B")):
            for row in (w.stacks.get(side) or {}).values():
                c = (codes.get(key) or {}).get(str(row.get("cid")))
                if c:
                    add(c.get("file"))
    out: dict = {}
    used = 0
    for f in order:
        ta, tb = trace_a.source_text(f), trace_b.source_text(f)
        if ta is None and tb is None:
            continue
        b = None if tb == ta else tb
        size = len(ta or "") + len(b or "")
        if used + size > budget:
            continue
        used += size
        out[f] = {"A": ta, "B": b}
    return out


def report_options(options: Options) -> dict:
    """Subset of options recorded for provenance: mask, mask_re, mask_time,
    builtin_masks, float_tol, max_steps, repr_len, max_elems, max_depth,
    threads, process, include, exclude, root."""
    keys = ("mask", "mask_re", "mask_time", "builtin_masks", "float_tol", "max_steps", "repr_len",
            "max_elems", "max_depth", "threads", "process", "include", "exclude", "root")
    d = options.to_dict()
    out = {k: d.get(k) for k in keys}
    if d.get("strict"):
        out["strict"] = True  # (only when set: older reports and goldens stay byte-identical)
    return out


def internal_only(divergences) -> bool:
    """True when the runs BEHAVE identically and only internal values differ:
    every divergence is a VALUE (no CONTROL, EXTRA_*/MISSING_CALL,
    EXCEPTION, OUTPUT or EXIT, so control flow, output and exit code are
    equal) -- in git mode also a ``code_only`` EXTRA_CALL / MISSING_CALL /
    EXTRA_ITERATION (a call or loop whose line exists in one revision only:
    a refactor, D47) -- and none is the return value of a root-level frame (the
    ``<module>``, a thread or atexit root: its exec index has no ``>``).
    Such a report exits 0 unless ``--strict`` (``DiffReport.exit_code``) and
    is worded "Runs behave identically; N internal values differ" (narrate,
    term, viewer). False when there is no divergence at all."""
    from forkpoint.datatypes import DivergenceKind as K

    divs = list(divergences)
    if not divs:
        return False
    for d in divs:
        if (d.detail or {}).get("code_only") and d.kind in (K.EXTRA_CALL, K.MISSING_CALL, K.EXTRA_ITERATION):
            continue  # git: a call / loop that exists in one revision only (D47)
        if d.kind is not K.VALUE:
            return False
        if (d.detail or {}).get("where") == "return":
            loc = d.a or d.b
            if loc is None or ">" not in (loc.ei or ""):
                return False
    return True
