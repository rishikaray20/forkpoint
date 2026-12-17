"""Regenerate the hand-made sample reports used by the viewer tests.

    python tests/data/make_sample_report.py

Writes ``sample_report.fpdiff.json`` (diff mode: the same invoice program on
two months of data; CONTROL fork with an INPUT origin, VALUE, EXCEPTION,
MISSING_CALL, EXTRA_ITERATION, OUTPUT on stdout and stderr) and
``sample_report_git.fpdiff.json`` (git mode: the fixed revision maps shifted
lines, CONTROL fork with a CODE origin, b_line/b_file set).

The traces are REAL recordings (forkpoint's recorder), but the alignment and
the divergence/chain lists are hand-made here (a naive difflib alignment on
(function, mapped line) keys plus hand-written divergences that follow
docs/INTERFACES.md sections 5.6 and 7), so the samples do not depend on the
analysis stages. Stations and windows come from report.build.

Paths in the sample are sanitized (no temp dirs). ``created`` is fixed.
"""

from __future__ import annotations

import difflib
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from forkpoint.config import Options  # noqa: E402
from forkpoint.datatypes import (  # noqa: E402
    AlignedOrder, AlignmentIndex, CausalChain, ChainOrigin, ChainStep, ClassifyResult, Divergence,
    DivergenceKind as K, Edge, Loc, Origin, OutputFork, Region, Rejoin, VarDiff,
)
from forkpoint.modes.runner import record_run, select_process  # noqa: E402
from forkpoint.report import build  # noqa: E402
from forkpoint.report.model import (  # noqa: E402
    DiffReport, OutputDiff, RunInfo, Segment, StreamDiff, Summary, Timeline,
)
from forkpoint.tracefile.model import Call, Return, Step, Trace, enc_display  # noqa: E402
from forkpoint.tracefile.reader import read_trace  # noqa: E402
from forkpoint.tracefile.varindex import VarIndex  # noqa: E402

SHOP = '''\
"""Invoice totals for a list of customers (forkpoint sample program)."""
import sys

EU_RATE = 0.20


def load(path):
    with open(path, encoding="utf-8") as fh:
        return [line.rstrip("\\n").split(";") for line in fh]


def rate_for(region):
    if region == "EU":
        return EU_RATE
    return 0.0


def parse_amount(text):
    return float(text)


def total(rows):
    out = 0.0
    for name, region, amount in rows:
        try:
            net = parse_amount(amount)
        except ValueError as e:
            print(f"skip {name}: {e}", file=sys.stderr)
            continue
        out += net * (1 + rate_for(region))
    return round(out, 2)


def main():
    rows = load(sys.argv[1])
    t = total(rows)
    print("customers:", len(rows))
    print("total:", t)


main()
'''

# the "fixed" revision for the git sample: two lines inserted above, the
# comparison strips whitespace
SHOP_FIXED = SHOP.replace(
    'EU_RATE = 0.20\n',
    'EU_RATE = 0.20\n# Regions come from a hand-edited spreadsheet export,\n# so compare them leniently.\n',
).replace('    if region == "EU":', '    if region.strip() == "EU":')

NOV = "Acme;EU;120.00\nGlobex;US;80.00\nInitech;EU;45.50\nUmbrella;EU;15.00\n"
DEC = "Acme;EU;120.00\nGlobex;US;80.00\nInitech;EU ;45.50\nUmbrella;EU;n/a\nHooli;US;30.00\n"

CREATED = "2026-12-17T14:12:00+00:00"


# ---------------------------------------------------------------- recording
def record(tmp: Path, tag: str, src: str, data: str) -> Trace:
    root = tmp / tag
    (root / "data").mkdir(parents=True)
    (root / "shop.py").write_text(src, encoding="utf-8")
    (root / "data" / "invoices.csv").write_text(data, encoding="utf-8")
    res = record_run([sys.executable, "shop.py", "data/invoices.csv"], Options(timeout=60), tmp / ("run_" + tag),
                     cwd=str(root), root=str(root), env_extra={"PYTHONHASHSEED": "0"})
    tr = read_trace(select_process(res).path)
    tr.preload_sources({"shop.py": src})
    return tr


# ---------------------------------------------------------------- alignment
def line_map(src_a: str, src_b: str) -> dict:
    """B line -> A line (unchanged lines, and lines inside replace hunks
    paired by position, like the srcmap's modified-line pairing)."""
    la, lb = src_a.splitlines(), src_b.splitlines()
    out = {}
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, la, lb, autojunk=False).get_opcodes():
        if op == "equal" or op == "replace":
            for k in range(min(i2 - i1, j2 - j1)):
                out[j1 + k + 1] = i1 + k + 1
    return out


def naive_align(ta: Trace, tb: Trace, bmap: dict | None = None):
    def keys(t: Trace, m: dict | None):
        """(qual, mapped line, iteration of total()'s loop) -- iteration
        pairing by index, like the aligner does for leftovers."""
        steps = t.steps
        out = []
        it = 0
        for k, s in enumerate(steps):
            qual = t.code_of(s.fid).qual
            line = m.get(s.line, -s.line) if m is not None else s.line
            if qual == "total" and line == 24:
                nxt = next((x for x in steps[k + 1:] if x.fid == s.fid), None)
                mapped = None if nxt is None else (m.get(nxt.line, -1) if m is not None else nxt.line)
                it = "exit" if mapped == 31 else it + 1 if isinstance(it, int) else it
            depth_it = it if qual in ("total", "rate_for", "parse_amount") else 0
            out.append((qual, line, depth_it))
        return out

    ka, kb = keys(ta, None), keys(tb, bmap)
    order = AlignedOrder()
    index = AlignmentIndex(len(ta.events), len(tb.events))
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        if op == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                order.append(ta.steps[i].seq, tb.steps[j].seq)
                index.add(ta.steps[i].seq, tb.steps[j].seq, is_step=True)
        else:
            for i in range(i1, i2):
                order.append(ta.steps[i].seq, None)
            for j in range(j1, j2):
                order.append(None, tb.steps[j].seq)
    # Calls whose first steps matched, and their Return events
    for fa in ta.frames.values():
        if not fa.steps:
            continue
        b0 = index.b_of(fa.steps[0].seq)
        if b0 is None:
            continue
        fb = tb.frames.get(tb.events[b0].fid)
        if fb is None or fb.code.qual != fa.code.qual:
            continue
        index.add(fa.call.seq, fb.call.seq)
        if isinstance(fa.end, Return) and isinstance(fb.end, Return):
            index.add(fa.end.seq, fb.end.seq)
    return order, index


# ---------------------------------------------------------------- lookups
def step(t: Trace, qual: str, line: int, nth: int = 1) -> Step:
    n = 0
    for s in t.steps:
        if s.line == line and t.code_of(s.fid).qual == qual:
            n += 1
            if n == nth:
                return s
    raise LookupError(f"no step {qual}:{line} #{nth}")


def call(t: Trace, qual: str, nth: int = 1) -> Call:
    n = 0
    for fid in sorted(t.frames):
        fr = t.frames[fid]
        if fr.code.qual == qual:
            n += 1
            if n == nth:
                return fr.call
    raise LookupError(f"no call {qual} #{nth}")


def loops_of(t: Trace, fid: int, upto_seq: int) -> list:
    """[(header, iteration)] for total()'s loop at line 24 (sample only)."""
    fr = t.frames[fid]
    if fr.code.qual != "total":
        return []
    header = 24 if "leniently" not in (t.source_text("shop.py") or "") else 26
    n = sum(1 for s in fr.steps if s.line == header and s.seq <= upto_seq)
    return [(header, n)] if n else []


def loc(t: Trace, seq: int | None) -> Loc | None:
    if seq is None:
        return None
    ev = t.events[seq]
    if isinstance(ev, Call):
        fid = ev.parent
        line = ev.line
    else:
        fid = ev.fid
        line = ev.line
    fr = t.frames[fid]
    lp = loops_of(t, fid, seq)
    return Loc(seq=seq, fid=fid, file=fr.code.file, line=line, ei=t.frame_ei(fid, {fid: lp} if lp else None),
               qual=fr.code.qual)


def delta_of(ev, name):
    if isinstance(ev, Call):
        return ev.args.get(name)
    return ev.delta.get(name)


def src_line(t: Trace, line: int) -> str:
    return t.source_line("shop.py", line).strip()


def link(ta: Trace, tb: Trace, va: VarIndex, vb: VarIndex, sa: int | None, sb: int | None, var: str | None,
         edge: Edge, *, value_after: bool = True, side: str = "both") -> ChainStep:
    ea = ta.events[sa] if sa is not None else None
    eb = tb.events[sb] if sb is not None else None

    def value(t, v, ev):
        if ev is None or var is None:
            return None
        fid = ev.fid if not isinstance(ev, Call) else ev.fid
        return v.value_after(fid, var, ev.seq) if value_after else v.value_at(fid, var, ev.seq)

    a, b = value(ta, va, ea), value(tb, vb, eb)
    ref = ea if ea is not None else eb
    tref = ta if ea is not None else tb
    if isinstance(ref, Call):
        line = ref.line
    else:
        line = ref.line
    st = ChainStep(side=side, seq={"a": sa, "b": sb}, file="shop.py", line=line, var=var, a=a, b=b, edge=edge,
                   note=src_line(tref, line))
    if ea is not None and eb is not None and eb.line != ea.line:
        st.b_line = eb.line
    return st


# ---------------------------------------------------------------- report glue
def run_info(t: Trace, label: str, cwd: str, git: dict | None = None) -> RunInfo:
    return RunInfo(cmd=["python", "shop.py", "data/invoices.csv"], original_cmd=None, exit=t.exit_code,
                   steps=t.n_steps, seed="0", label=label, git=git, cwd=cwd, root=cwd if git is None else cwd,
                   process=0, processes=[{"ordinal": 0, "pid": 4242 if label in ("A", "HEAD~1") else 4243,
                                          "argv": ["shop.py", "data/invoices.csv"]}],
                   truncated=t.truncated, complete=t.complete, timed_out=False,
                   duration_ms=118 if label in ("A", "HEAD~1") else 124, trace=None,
                   env={"PYTHONHASHSEED": "0", "FORKPOINT_RUN_INDEX": "1" if label in ("A", "HEAD~1") else "2"})


def segments(ta: Trace, tb: Trace, order: AlignedOrder, regions: list) -> list:
    """build_segments rule (INTERFACES 5.8), for the sample."""
    def inside(a, b):
        for r in regions:
            if a is not None and r.a and r.a[0] <= a <= r.a[1]:
                return r.id
            if b is not None and r.b and r.b[0] <= b <= r.b[1]:
                return r.id
        return None

    segs: list = []
    cur = None
    for a, b in order:
        rid = inside(a, b)
        kind = "same" if rid is None else ("fork", rid)
        if cur is None or cur[0] != kind:
            cur = [kind, []]
            segs.append(cur)
        cur[1].append((a, b))
    out = []
    for kind, ents in segs:
        sa = [a for a, _ in ents if a is not None]
        sb = [b for _, b in ents if b is not None]
        ra = [min(sa), max(sa)] if sa else None
        rb = [min(sb), max(sb)] if sb else None
        if kind == "same":
            first = ents[0][0] if ents[0][0] is not None else ents[0][1]
            t = ta if ents[0][0] is not None else tb
            fid = t.events[first].fid
            label = t.frame_ei(t.stack(fid)[min(1, len(t.stack(fid)) - 1)].fid)
            out.append(Segment("same", n=len(ents), a=ra, b=rb, label=label))
        else:
            rid = kind[1]
            r = regions[rid]
            out.append(Segment("fork" if r.rejoin else "end", na=len(sa), nb=len(sb), a=ra, b=rb,
                               label=f"{r.file}:{r.fork_line}", region=rid))
    return out


def output_diff(ta: Trace, tb: Trace, forks: dict) -> OutputDiff:
    def spans(t: Trace, stream: str) -> list:
        return [[o.offset, o.offset + len(o.text), o.step if o.step is not None else o.seq]
                for o in t.outputs if o.stream == stream and o.text]

    od = OutputDiff()
    for name, stream in (("stdout", "1"), ("stderr", "2")):
        sd = StreamDiff(A=ta.stdout if stream == "1" else ta.stderr, B=tb.stdout if stream == "1" else tb.stderr,
                        first_diff=forks.get(name), spans={"A": spans(ta, stream), "B": spans(tb, stream)})
        setattr(od, name, sd)
    return od


def assemble(mode: str, ta: Trace, tb: Trace, runs: dict, result: ClassifyResult, chains: dict,
             files: dict, verdict: str, narrative: list) -> DiffReport:
    va, vb = VarIndex(ta), VarIndex(tb)
    rep = DiffReport(mode=mode, runs=runs, created=CREATED)
    rep.divergences = result.divergences
    rep.regions = result.regions
    rep.chains = chains
    fork = result.fork_divergence
    of = result.output_fork or result.stderr_fork
    fork_chain = chains.get("fork")
    rep.summary = Summary(identical_prefix=result.identical_prefix, fork=fork.ref() if fork else None,
                          root=fork_chain.origin.to_json() if fork_chain and fork_chain.origin else None,
                          output_fork=of.to_json() if of else None, verdict=verdict, narrative=narrative,
                          counts=result.counts, match_ratio=result.match_ratio, matched_steps=result.matched_steps,
                          regions=len(result.regions), warnings=list(result.warnings))
    rep.output = output_diff(ta, tb, {"stdout": result.output_fork.to_json() if result.output_fork else None,
                                      "stderr": result.stderr_fork.to_json() if result.stderr_fork else None})
    tl = Timeline(total={"a": ta.n_steps, "b": tb.n_steps})
    tl.segments = segments(ta, tb, result.order, result.regions)
    tl.density = build.build_density(ta, result)
    tl.stations = build.build_stations(ta, tb, result)
    tl.windows = build.build_windows(ta, tb, result, va, vb, chains)
    rep.timeline = tl
    rep.codes = build.build_codes(ta, tb)
    rep.files = files
    rep.options = build.report_options(Options())
    return rep


def counts(divs: list) -> dict:
    out = {}
    for k in K:
        n = sum(1 for d in divs if d.kind == k)
        if n:
            out[k.value] = n
    return out


def first_diff(ta: Trace, tb: Trace, stream: str) -> OutputFork | None:
    a = ta.stdout if stream == "1" else ta.stderr
    b = tb.stdout if stream == "1" else tb.stderr
    if a == b:
        return None
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    line = a[:i].count("\n") + 1
    col = i - (a.rfind("\n", 0, i) + 1) + 1

    def writer(t: Trace, text: str, off: int):
        for o in t.outputs:
            if o.stream == stream and o.offset <= off < o.offset + len(o.text):
                return o.step if o.step is not None else o.seq
        return None

    def line_text(s: str, off: int) -> str:
        start = s.rfind("\n", 0, off) + 1 if off <= len(s) else len(s)
        end = s.find("\n", start)
        return s[start:end if end >= 0 else len(s)]

    return OutputFork(stream="stdout" if stream == "1" else "stderr", line=line, col=col, offset_a=i, offset_b=i,
                      a_seq=writer(ta, a, i), b_seq=writer(tb, b, i), a_text=line_text(a, i) if a else "",
                      b_text=line_text(b, i) if b else "")


# ================================================================ diff sample
def diff_sample(tmp: Path) -> DiffReport:
    ta = record(tmp, "nov", SHOP, NOV)
    tb = record(tmp, "dec", SHOP, DEC)
    va, vb = VarIndex(ta), VarIndex(tb)
    order, index = naive_align(ta, tb)

    def both(qual, line, nth=1):
        return step(ta, qual, line, nth).seq, step(tb, qual, line, nth).seq

    def vd(sa, sb, *names, downstream=False, args=False):
        ea, eb = ta.events[sa], tb.events[sb]
        return [VarDiff(n, delta_of(ea, n) if delta_of(ea, n) is not None else va.value_after(ea.fid, n, sa),
                        delta_of(eb, n) if delta_of(eb, n) is not None else vb.value_after(eb.fid, n, sb),
                        downstream=downstream) for n in names]

    D = []

    def add(kind, a, b, **kw):
        d = Divergence(len(D), kind, a, b, **kw)
        D.append(d)
        return d

    s_rows = both("main", 35)
    add(K.VALUE, loc(ta, s_rows[0]), loc(tb, s_rows[1]), vars=vd(*s_rows, "rows"), group="shop.py:35",
        detail={"where": "delta"})
    ret_a, ret_b = call(ta, "load").fid, call(tb, "load").fid
    ra_, rb_ = ta.frames[ret_a].end, tb.frames[ret_b].end
    add(K.VALUE, loc(ta, ra_.seq), loc(tb, rb_.seq), vars=[VarDiff("<return>", ra_.value, rb_.value)],
        group="shop.py:9", detail={"where": "return"})
    s_t = both("main", 36)
    add(K.VALUE, loc(ta, s_t[0]), loc(tb, s_t[1]), vars=vd(*s_t, "t", downstream=True), group="shop.py:36",
        downstream=True, detail={"where": "delta"})
    ca, cb = call(ta, "total"), call(tb, "total")
    add(K.VALUE, loc(ta, ca.seq), loc(tb, cb.seq),
        vars=[VarDiff("rows", ca.args["rows"], cb.args["rows"], downstream=True)], group="shop.py:36",
        downstream=True, detail={"where": "args"})
    h3 = both("total", 24, 3)
    add(K.VALUE, loc(ta, h3[0]), loc(tb, h3[1]), vars=vd(*h3, "region", downstream=True), group="shop.py:24",
        downstream=True, detail={"where": "delta"})
    o3 = both("total", 30, 3)
    add(K.VALUE, loc(ta, o3[0]), loc(tb, o3[1]), vars=vd(*o3, "out", downstream=True), group="shop.py:30",
        downstream=True, detail={"where": "delta"})
    rc_a, rc_b = call(ta, "rate_for", 3), call(tb, "rate_for", 3)
    add(K.VALUE, loc(ta, rc_a.seq), loc(tb, rc_b.seq),
        vars=[VarDiff("region", rc_a.args["region"], rc_b.args["region"], downstream=True)], group="shop.py:30",
        downstream=True, detail={"where": "args"})
    br = both("rate_for", 13, 3)
    ga, gb = step(ta, "rate_for", 14, 2).seq, step(tb, "rate_for", 15, 2).seq
    fork = add(K.CONTROL, loc(ta, ga), loc(tb, gb), vars=[VarDiff("region", "'EU'", "'EU '")], region=0,
               group="shop.py:13",
               detail={"branch_line": 13, "branch_seq": {"a": br[0], "b": br[1]}, "a_lines": [14], "b_lines": [15],
                       "na": 1, "nb": 1, "test": 'region == "EU"', "taken": {"a": "then", "b": "after"},
                       "cond": {"a": True, "b": None}, "at_start": False},
               note="A returns EU_RATE, B falls through to return 0.0")
    rfa, rfb = ta.frames[rc_a.fid].end, tb.frames[rc_b.fid].end
    add(K.VALUE, loc(ta, rfa.seq), loc(tb, rfb.seq), vars=[VarDiff("<return>", rfa.value, rfb.value, downstream=True)],
        region=0, group="shop.py:14", downstream=True, detail={"where": "return"})
    h4 = both("total", 24, 4)
    add(K.VALUE, loc(ta, h4[0]), loc(tb, h4[1]), vars=vd(*h4, "amount", downstream=True), region=0,
        group="shop.py:24", downstream=True, detail={"where": "delta"})
    pa = both("parse_amount", 19, 4)
    xb = next(e for e in tb.events[pa[1]].extras if e.kind == "X")
    exc = add(K.EXCEPTION, loc(ta, pa[0]), loc(tb, pa[1]), region=1, group="shop.py:19",
              detail={"a": None, "b": {"type": xb.exc_type, "msg": xb.msg}, "escaped": True, "frames": 1,
                      "skipped": {"a": 0, "b": 0}},
              note="float('n/a') raises in B only")
    t26 = both("total", 26, 4)
    gap_a = step(ta, "total", 30, 4).seq
    gap_b = step(tb, "total", 27, 1).seq
    add(K.CONTROL, loc(ta, gap_a), loc(tb, gap_b), region=1, group="shop.py:26",
        detail={"branch_line": 26, "branch_seq": {"a": t26[0], "b": t26[1]}, "a_lines": [30], "b_lines": [27, 28, 29],
                "na": 3, "nb": 3, "test": "", "taken": {"a": "try", "b": "handler ValueError"},
                "cond": {"a": None, "b": None}, "at_start": False,
                "raises": [{"side": "b", "type": xb.exc_type, "msg": xb.msg, "seq": xb.seq}]})
    mc = call(ta, "rate_for", 4)
    add(K.MISSING_CALL, loc(ta, mc.seq), loc(tb, t26[1]), side="a", region=1, group="shop.py:30",
        detail={"qual": "rate_for", "file": "shop.py", "callsite": 30, "steps": 2, "calls": 0})
    h5 = step(tb, "total", 24, 5)
    hooli_steps = [s for s in tb.steps if h5.seq <= s.seq < step(tb, "total", 24, 6).seq]
    add(K.EXTRA_ITERATION, loc(ta, gap_a), loc(tb, h5.seq), side="b", region=1, group="shop.py:24",
        detail={"header": 24, "index": 5, "header_value": "amount='30.00', name='Hooli', region='US'",
                "steps": len(hooli_steps)})
    tfa, tfb = ta.frames[ca.fid].end, tb.frames[cb.fid].end
    add(K.VALUE, loc(ta, tfa.seq), loc(tb, tfb.seq), vars=[VarDiff("<return>", tfa.value, tfb.value, downstream=True)],
        group="shop.py:31", downstream=True, detail={"where": "return"})
    of_out = first_diff(ta, tb, "1")
    of_err = first_diff(ta, tb, "2")
    add(K.OUTPUT, loc(ta, of_out.a_seq), loc(tb, of_out.b_seq), region=1, group="shop.py:37",
        detail={"stream": "stdout", "line": of_out.line, "col": of_out.col, "a_text": of_out.a_text,
                "b_text": of_out.b_text})
    add(K.OUTPUT, loc(ta, of_err.a_seq), loc(tb, of_err.b_seq), region=1, group="shop.py:28",
        detail={"stream": "stderr", "line": of_err.line, "col": of_err.col, "a_text": of_err.a_text,
                "b_text": of_err.b_text})

    rj0 = both("total", 25, 4)
    exit_a = step(ta, "total", 24, 5).seq
    exit_b = step(tb, "total", 24, 6).seq
    regions = [
        Region(0, [ga, h4[0]], [gb, h4[1]], fork.id, 13, "shop.py", Rejoin(rj0[0], rj0[1], 25, "shop.py"),
               [7, 8, 9]),
        Region(1, [pa[0], step(ta, "rate_for", 14, 3).seq + 1], [pa[1], hooli_steps[-1].seq], exc.id, 19, "shop.py",
               Rejoin(exit_a, exit_b, 24, "shop.py"), [10, 11, 12, 13, 15, 16]),
    ]
    for r in regions:
        for i in r.divergences:
            D[i].region = r.id

    # ------------------------------------------------------------ chains
    def L(sa, sb, var, edge, **kw):
        return link(ta, tb, va, vb, sa, sb, var, edge, **kw)

    comp = both("load", 9)
    origin_in = lambda n: ChainOrigin(Origin.INPUT, f"input data: data/invoices.csv line {n}", "shop.py", 9, "both",
                                      {"a": comp[0], "b": comp[1]},
                                      {"source": "data/invoices.csv", "source_line": n})
    fork_chain = CausalChain("fork", [
        L(br[0], br[1], "region", Edge.CONTROL, value_after=False),
        L(o3[0], o3[1], "region", Edge.PARAM, value_after=False),
        L(h3[0], h3[1], "region", Edge.DATA),
        L(s_t[0], s_t[1], "rows", Edge.PARAM, value_after=False),
        L(s_rows[0], s_rows[1], "rows", Edge.DATA),
        L(comp[0], comp[1], None, Edge.RETURN),
    ], origin_in(3))
    fork_chain.steps[1].note = src_line(ta, 30)
    exc_chain = CausalChain("group:10", [
        L(pa[0], pa[1], "text", Edge.DATA, value_after=False),
        L(t26[0], t26[1], "amount", Edge.PARAM, value_after=False),
        L(h4[0], h4[1], "amount", Edge.DATA),
        L(s_t[0], s_t[1], "rows", Edge.PARAM, value_after=False),
        L(s_rows[0], s_rows[1], "rows", Edge.DATA),
    ], origin_in(4))
    rows_chain = CausalChain("group:0", [
        L(s_rows[0], s_rows[1], "rows", Edge.DATA),
        L(comp[0], comp[1], None, Edge.RETURN),
    ], origin_in(3))
    p37 = both("main", 37)
    p38 = both("main", 38)
    out_rows = lambda key: CausalChain(key, [
        L(p37[0], p37[1], "rows", Edge.DATA, value_after=False),
        L(s_rows[0], s_rows[1], "rows", Edge.DATA),
    ], origin_in(5))
    out_total = lambda key: CausalChain(key, [
        L(p38[0], p38[1], "t", Edge.DATA, value_after=False),
        L(s_t[0], s_t[1], "t", Edge.DATA),
        L(o3[0], o3[1], "out", Edge.DATA),
        L(rfa.seq, rfb.seq, None, Edge.RETURN),
        L(br[0], br[1], "region", Edge.CONTROL, value_after=False),
        L(h3[0], h3[1], "region", Edge.DATA),
    ], origin_in(3))
    skip = step(tb, "total", 28).seq
    err_chain = CausalChain(f"out:b:{skip}", [
        L(None, skip, "e", Edge.DATA, value_after=False, side="b"),
        L(pa[0], pa[1], "text", Edge.DATA, value_after=False),
        L(t26[0], t26[1], "amount", Edge.PARAM, value_after=False),
        L(h4[0], h4[1], "amount", Edge.DATA),
    ], origin_in(4))
    chains = {"fork": fork_chain, "group:0": rows_chain, "group:10": exc_chain}
    for key, mk in ((f"out:a:{p37[0]}", out_rows), (f"out:b:{p37[1]}", out_rows),
                    (f"out:a:{p38[0]}", out_total), (f"out:b:{p38[1]}", out_total)):
        chains[key] = mk(key)
        if mk is out_total:
            chains[key].steps[3].note = src_line(ta, 14) + "  vs  " + src_line(tb, 15)
    chains[err_chain.key] = err_chain

    result = ClassifyResult(divergences=D, regions=regions, fork=fork.id,
                            group_heads=[7, 0, 1, 10, 11, 12, 13, 15, 16], identical_prefix=9,
                            matched_steps=index.matched_steps, steps_a=ta.n_steps, steps_b=tb.n_steps,
                            counts=counts(D), output_fork=of_out, stderr_fork=of_err, index=index, warnings=[],
                            order=order)
    runs = {"A": run_info(ta, "A", "C:/srv/shop/2026-11"), "B": run_info(tb, "B", "C:/srv/shop/2026-12")}
    verdict = ("Runs agree for 9 steps; the first behavioral fork is at shop.py:13 in rate_for(): "
               "A takes the then-branch, B falls through to return 0.0.")
    narrative = [
        "B fell through at shop.py:13 because `region` was 'EU\u2420' (B) instead of 'EU' (A). `region` came from "
        "`rows` at shop.py:24, read from data/invoices.csv line 3.",
        "Rejoins at shop.py:25 after 1 divergent step. 1 more divergence region.",
        "B raised ValueError at shop.py:19 in parse_amount(): could not convert string to float: 'n/a'.",
        "Output differs at stdout line 1 col 12: 'customers: 4' vs 'customers: 5'.",
    ]
    rep = assemble("diff", ta, tb, runs, result, chains, {"shop.py": {"A": SHOP, "B": None}}, verdict, narrative)
    return rep


# ================================================================ git sample
def git_sample(tmp: Path) -> DiffReport:
    ta = record(tmp, "old", SHOP, DEC)
    tb = record(tmp, "new", SHOP_FIXED, DEC)
    va, vb = VarIndex(ta), VarIndex(tb)
    bmap = line_map(SHOP, SHOP_FIXED)
    order, index = naive_align(ta, tb, bmap)
    D = []

    def add(kind, a, b, **kw):
        d = Divergence(len(D), kind, a, b, **kw)
        D.append(d)
        return d

    br = step(ta, "rate_for", 13, 3).seq, step(tb, "rate_for", 15, 3).seq
    ga, gb = step(ta, "rate_for", 15, 2).seq, step(tb, "rate_for", 16, 2).seq
    fork = add(K.CONTROL, loc(ta, ga), loc(tb, gb), region=0, group="shop.py:13",
               detail={"branch_line": 13, "branch_seq": {"a": br[0], "b": br[1]}, "a_lines": [15], "b_lines": [16],
                       "na": 1, "nb": 1, "test": 'region == "EU"', "taken": {"a": "after", "b": "then"},
                       "cond": {"a": None, "b": True}, "at_start": False},
               note="the condition changed between revisions")
    rfa = ta.frames[call(ta, "rate_for", 3).fid].end
    rfb = tb.frames[call(tb, "rate_for", 3).fid].end
    add(K.VALUE, loc(ta, rfa.seq), loc(tb, rfb.seq), vars=[VarDiff("<return>", rfa.value, rfb.value, downstream=True)],
        region=0, group="shop.py:15", downstream=True, detail={"where": "return"})
    o3 = step(ta, "total", 30, 3).seq, step(tb, "total", 32, 3).seq
    add(K.VALUE, loc(ta, o3[0]), loc(tb, o3[1]),
        vars=[VarDiff("out", ta.events[o3[0]].delta.get("out"), tb.events[o3[1]].delta.get("out"))],
        region=0, group="shop.py:30", detail={"where": "delta"})
    p38 = step(ta, "main", 38).seq, step(tb, "main", 40).seq
    of_out = first_diff(ta, tb, "1")
    add(K.OUTPUT, loc(ta, of_out.a_seq), loc(tb, of_out.b_seq), region=0, group="shop.py:38",
        detail={"stream": "stdout", "line": of_out.line, "col": of_out.col, "a_text": of_out.a_text,
                "b_text": of_out.b_text})
    rj = step(ta, "total", 24, 4).seq, step(tb, "total", 26, 4).seq
    regions = [Region(0, [ga, ga + 1], [gb, gb + 1], fork.id, 13, "shop.py", Rejoin(rj[0], rj[1], 24, "shop.py",
                                                                                     b_line=26),
                      [0, 1, 2, 3], b_line=15)]

    def L(sa, sb, var, edge, **kw):
        return link(ta, tb, va, vb, sa, sb, var, edge, **kw)

    fork_chain = CausalChain("fork", [L(br[0], br[1], "region", Edge.CONTROL, value_after=False)],
                             ChainOrigin(Origin.CODE, "changed source code", "shop.py", 13, "both",
                                         {"a": br[0], "b": br[1]},
                                         {"a_text": 'if region == "EU":', "b_text": 'if region.strip() == "EU":'},
                                         b_line=15))
    out_chain = lambda key: CausalChain(key, [
        L(p38[0], p38[1], "t", Edge.DATA, value_after=False),
        L(o3[0], o3[1], "out", Edge.DATA),
        L(rfa.seq, rfb.seq, None, Edge.RETURN),
        L(br[0], br[1], "region", Edge.CONTROL, value_after=False),
    ], ChainOrigin(Origin.CODE, "changed source code", "shop.py", 13, "both", {"a": br[0], "b": br[1]},
                   {"a_text": 'if region == "EU":', "b_text": 'if region.strip() == "EU":'}, b_line=15))
    chains = {"fork": fork_chain, f"out:a:{p38[0]}": out_chain(f"out:a:{p38[0]}"),
              f"out:b:{p38[1]}": out_chain(f"out:b:{p38[1]}")}
    result = ClassifyResult(divergences=D, regions=regions, fork=0, group_heads=[0, 2, 3], identical_prefix=40,
                            matched_steps=index.matched_steps, steps_a=ta.n_steps, steps_b=tb.n_steps,
                            counts=counts(D), output_fork=of_out, stderr_fork=None, index=index, warnings=[],
                            order=order)
    runs = {"A": run_info(ta, "HEAD~1", "C:/work/shop", {"rev": "HEAD~1", "sha": "3f9c2e1a7b4d",
                                                         "worktree": "C:/Temp/fp-wt-a"}),
            "B": run_info(tb, "HEAD", "C:/work/shop", {"rev": "HEAD", "sha": "a71d0c95e2f8",
                                                       "worktree": "C:/Temp/fp-wt-b"})}
    verdict = ("Runs agree for 40 steps, then HEAD takes a different branch at shop.py:13 (HEAD: line 15) "
               "in rate_for(): the condition was edited.")
    narrative = ["B took the `then` branch at shop.py:15 because the line changed: "
                 "`if region == \"EU\":` became `if region.strip() == \"EU\":`.",
                 f"Output differs at stdout line {of_out.line} col {of_out.col}."]
    return assemble("git", ta, tb, runs, result, chains, {"shop.py": {"A": SHOP, "B": SHOP_FIXED}}, verdict,
                    narrative)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="fp-sample-"))
    try:
        rep = diff_sample(tmp)
        rep.save(HERE / "sample_report.fpdiff.json", indent=1)
        rep2 = git_sample(tmp)
        rep2.save(HERE / "sample_report_git.fpdiff.json", indent=1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for name in ("sample_report.fpdiff.json", "sample_report_git.fpdiff.json"):
        r = DiffReport.load(HERE / name)
        print(name, len(r.divergences), "divergences,", len(r.timeline.windows), "windows,",
              len(r.timeline.stations), "stations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
