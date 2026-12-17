"""Viewer data for the subway map: stations and step windows.

``report.build.build_stations`` and ``report.build.build_windows`` delegate
here, so ``build.py`` keeps one small body per function. Everything
works from the traces, the ClassifyResult (``index``, ``divergences``,
``group_heads``, ``order``) and the VarIndexes; nothing re-runs the aligner.
All functions are pure and deterministic (no set iteration in outputs).

Stations (``build_stations``)
-----------------------------
One marker list for the map, sorted by ``(A key, B key, type rank, div,
label)`` where the A key is ``a`` or, for a B-only station, the A anchor
(the A seq of the latest matched event at or before ``b``; for divergences
the absent side's Loc seq, which classify fills with the anchor). The B key
is built the same way. Types:

  call     frames at depth <= 1 (both sides; matched Calls share one
           station), label = qual (``main`` / ``mod:<stem>`` for module
           frames); at most MAX_CALL_STATIONS, earliest first
  fork     the headline fork (label ``KIND group``)
  div      other group heads whose kind has no own marker (VALUE, CONTROL,
           OUTPUT; an OUTPUT sits at its write, ``detail.written``)
  exc      every EXCEPTION divergence (label = exception type)
  extra    EXTRA_CALL (label ``qual()``) and EXTRA_ITERATION (``iteration
           N``) divergences
  missing  MISSING_CALL divergences
  out      steps that wrote output (both sides; a matched step pair that
           wrote on both sides shares one station), label = the first
           text line (<= 24 chars); at most MAX_OUT_STATIONS, earliest first.
           ``a``/``b`` are the writing steps (chain keys ``out:<side>:<seq>``,
           click targets); ``at`` = {"a","b"} seqs of the first O event of
           each, when they differ: the map places and orders the tick there
           (``print(f(x))`` writes after f ran; D51)
  exit     the last step of each side, label ``exit 0`` or ``exit 0 | 1``

Divergence stations carry ``div``; the absent side of a one-sided
divergence (side 'a' or 'b') is None. div/exc/extra/missing stations are
capped at MAX_DIV_STATIONS (earliest first; the fork is always kept).

Windows (``build_windows``)
---------------------------
Points of interest come in two tiers. Tier 1 (the contract): the fork, the
other group heads, every chain step/origin seq, the output forks, every
``differing_output_steps`` entry. Tier 2: every other divergence. A point
(side, seq) maps to the AlignedOrder position of that Step, or of the
latest Step of that side at or before ``seq`` when ``seq`` is not a Step
(Call, Return, Raise and Output seqs). Each point covers positions
[p - radius, p + radius]; overlapping or adjacent intervals merge. Tier-1
intervals are taken nearest-to-fork first while the per-side step budget
(``steps_cap``) lasts -- an interval that does not fit is trimmed around
the point nearest the fork -- then tier-2 intervals (minus what is already
covered) the same way with the remaining budget. Selected intervals are
sorted by position and merged again, so windows are disjoint and in
aligned order.

Per window: ``pairs`` = the entries; ``steps`` = StepRows of each side's
entries in seq order (``extras`` only when the step has any; Output texts
capped at OUT_TEXT_CAP chars); ``from``/``to`` = min/max seq per side (a
side without entries uses the nearest seq of that side before the window,
else after it, else 0, for both bounds); ``stacks`` = every frame with a
step in the window plus its ancestors, at most ``STACK_ANCESTORS`` (200)
levels above a frame with a step (deep recursion; the viewer's stack list
stops at a missing parent) (FrameRow ``ei`` without loop suffixes, bounded
by ``Trace.frame_ei``); ``init`` per report.model.Window.
"""

from __future__ import annotations

import os
from bisect import bisect_right
from typing import Optional

from forkpoint.datatypes import ClassifyResult, DivergenceKind
from forkpoint.report.model import Station, Window
from forkpoint.tracefile.model import Step, Trace

MAX_CALL_STATIONS = 1000
MAX_OUT_STATIONS = 500
MAX_DIV_STATIONS = 1000
OUT_TEXT_CAP = 2000
LABEL_LEN = 24

_RANK = {"call": 0, "fork": 1, "div": 2, "exc": 3, "extra": 4, "missing": 5, "out": 6, "exit": 7}
_OWN_MARKER = {
    DivergenceKind.EXCEPTION: "exc",
    DivergenceKind.EXTRA_CALL: "extra",
    DivergenceKind.EXTRA_ITERATION: "extra",
    DivergenceKind.MISSING_CALL: "missing",
}


# =========================================================================
# helpers
# =========================================================================
def _short(text: str, n: int = LABEL_LEN) -> str:
    text = text.replace("\r", "").replace("\t", " ")
    first = text.split("\n", 1)[0]
    if not first.strip() and text.strip():
        first = text.strip().split("\n", 1)[0]
    first = first.strip()
    return first if len(first) <= n else first[: n - 1] + "…"


def _frame_name(trace: Trace, fr) -> str:
    qual = fr.code.qual
    if qual == "<module>":
        if fr.parent == 0:
            return "main"
        return "mod:" + os.path.splitext(os.path.basename(fr.code.file))[0]
    return qual


class _Anchors:
    """Latest matched seq of the OTHER side at or before a seq of one side,
    from the AlignmentIndex arrays (built lazily, O(n) once)."""

    def __init__(self, result: ClassifyResult) -> None:
        self.index = result.index
        self._cache: dict = {}

    def other(self, side: str, seq: Optional[int]) -> int:
        if seq is None or self.index is None:
            return -1
        arr = self._cache.get(side)
        if arr is None:
            src = self.index.a2b if side == "a" else self.index.b2a
            arr, last = [], -1
            for v in src:
                if v >= 0:
                    last = v
                arr.append(last)
            self._cache[side] = arr
        if not arr:
            return -1
        return arr[min(max(seq, 0), len(arr) - 1)]


def _loc_seq(loc) -> Optional[int]:
    return None if loc is None else loc.seq


def _raise_seq(trace: Trace, loc) -> Optional[int]:
    """The seq of the Raise that put an EXCEPTION divergence's exception into
    its statement (``loc`` is the statement's step, which starts before the
    calls it makes: ``assertEqual(c.total(), ...)`` starts before the fork
    inside ``total``), so the timeline marker sits where the exception
    happened, not at the statement's start (fixer round 7). ``loc.seq`` when
    the statement has no recorded raise."""
    if loc is None:
        return None
    fr = trace.frames.get(loc.fid) if trace is not None else None
    if fr is None:
        return loc.seq
    for e in list(fr.events):
        if e.seq < loc.seq:
            continue
        if isinstance(e, Step) and e.seq > loc.seq:
            break  # the next statement: the exception came from elsewhere
        if e.kind == "X":
            return e.seq
        for x in getattr(e, "extras", None) or ():
            if getattr(x, "kind", "") == "X" and x.seq >= loc.seq:
                return x.seq
    return loc.seq


# =========================================================================
# stations
# =========================================================================
def build_stations(trace_a: Trace, trace_b: Trace, result: ClassifyResult) -> list:
    """See the module docstring. Returns list[report.model.Station]."""
    anchors = _Anchors(result)
    index = result.index
    items: list = []  # (key, Station)

    def keyed(st: Station, ka: Optional[int] = None, kb: Optional[int] = None) -> tuple:
        if ka is None:
            ka = st.a if st.a is not None else anchors.other("b", st.b)
        if kb is None:
            kb = st.b if st.b is not None else anchors.other("a", st.a)
        key = (ka if ka is not None else -1, kb if kb is not None else -1, _RANK[st.t],
               st.div if st.div is not None else -1, st.label)
        return key, st

    # -- calls (depth <= 1) -------------------------------------------------
    calls: list = []
    n = 0
    for fid in sorted(trace_a.frames):
        fr = trace_a.frames[fid]
        if fr.depth > 1:
            continue
        b = index.b_of(fr.call.seq) if index is not None else None
        calls.append(Station("call", fr.call.seq, b, _frame_name(trace_a, fr)))
        n += 1
        if n >= MAX_CALL_STATIONS:
            break
    n = 0
    for fid in sorted(trace_b.frames):
        fr = trace_b.frames[fid]
        if fr.depth > 1:
            continue
        if index is not None and index.a_of(fr.call.seq) is not None:
            continue
        calls.append(Station("call", None, fr.call.seq, _frame_name(trace_b, fr)))
        n += 1
        if n >= MAX_CALL_STATIONS:
            break
    call_items = [keyed(st) for st in calls]
    call_items.sort(key=lambda kv: kv[0])
    items.extend(call_items[:MAX_CALL_STATIONS])

    # -- divergences ------------------------------------------------------
    divs = result.divergences
    fork_id = result.fork
    div_items: list = []

    def div_station(t: str, d, label: str) -> None:
        sa, sb = _loc_seq(d.a), _loc_seq(d.b)
        if t == "exc":
            sa, sb = _raise_seq(trace_a, d.a), _raise_seq(trace_b, d.b)
        elif d.kind == DivergenceKind.OUTPUT:
            # at the write (the O event), not at the start of the writing statement:
            # ``print(f(x))`` writes after f ran (classify ``detail.written``)
            w = (d.detail or {}).get("written") or {}
            sa = w.get("a") if isinstance(w.get("a"), int) else sa
            sb = w.get("b") if isinstance(w.get("b"), int) else sb
        a = sa if d.side in ("a", "both") else None
        b = sb if d.side in ("b", "both") else None
        div_items.append(keyed(Station(t, a, b, label, d.id), sa, sb))

    def kind_label(d) -> str:
        det = d.detail or {}
        if d.kind == DivergenceKind.EXCEPTION:
            for s in ("b", "a"):
                x = det.get(s)
                if isinstance(x, dict) and x.get("type"):
                    return _short(str(x["type"]))
            return "exception"
        if d.kind in (DivergenceKind.EXTRA_CALL, DivergenceKind.MISSING_CALL):
            q = det.get("qual") or ""
            return _short(q.rsplit(".", 1)[-1] + "()") if q else d.kind.value.lower()
        if d.kind == DivergenceKind.EXTRA_ITERATION:
            if det.get("count"):
                return _short(f"{det['count']} iteration{'' if det['count'] == 1 else 's'}")
            if det.get("index"):
                return _short(f"iteration {det['index']}")
            return "iteration"
        return _short(f"{d.kind.value} {d.group}".strip())

    if fork_id is not None and 0 <= fork_id < len(divs):
        fd = divs[fork_id]
        div_station("fork", fd, _short(f"{fd.kind.value} {fd.group}".strip()))
    heads = set(result.group_heads or [])
    for d in divs:
        own = _OWN_MARKER.get(d.kind)
        if own is not None:
            div_station(own, d, kind_label(d))
        elif d.id in heads and d.id != fork_id and d.kind != DivergenceKind.EXIT:
            div_station("div", d, kind_label(d))
    div_items.sort(key=lambda kv: kv[0])
    kept = [kv for kv in div_items if kv[1].t == "fork"]
    rest = [kv for kv in div_items if kv[1].t != "fork"]
    items.extend(kept + rest[: max(0, MAX_DIV_STATIONS - len(kept))])

    # -- outputs ----------------------------------------------------------
    def writers(trace: Trace) -> list:
        seen: dict = {}
        for o in trace.outputs:
            if not o.text:
                continue
            step = o.step if o.step is not None else o.seq
            key = (step, o.stream)
            if key not in seen:
                seen[key] = (o.text, o.seq)
        return [(step, stream, text, seq) for (step, stream), (text, seq) in seen.items()]

    def out_station(a, b, text, wa_, wb_) -> tuple:
        st = Station("out", a, b, _short(text))
        if (wa_ is not None and wa_ != a) or (wb_ is not None and wb_ != b):
            st.at = {"a": wa_ if a is not None else None, "b": wb_ if b is not None else None}
        ka = wa_ if a is not None else None
        kb = wb_ if b is not None else None
        if ka is None:
            ka = anchors.other("b", wb_)
        if kb is None:
            kb = anchors.other("a", wa_)
        return keyed(st, ka, kb)

    wa, wb = writers(trace_a), writers(trace_b)
    b_seq = {(s, st): seq for s, st, _, seq in wb}
    used_b: set = set()
    out_items: list = []
    for step, stream, text, seq in wa:
        b = index.b_of(step) if index is not None else None
        if b is not None and (b, stream) in b_seq:
            used_b.add((b, stream))
        else:
            b = None
        out_items.append(out_station(step, b, text, seq, b_seq.get((b, stream)) if b is not None else None))
    for step, stream, text, seq in wb:
        if (step, stream) in used_b:
            continue
        out_items.append(out_station(None, step, text, None, seq))
    out_items.sort(key=lambda kv: kv[0])
    items.extend(out_items[:MAX_OUT_STATIONS])

    # -- exit -------------------------------------------------------------
    la = trace_a.steps[-1].seq if trace_a.steps else None
    lb = trace_b.steps[-1].seq if trace_b.steps else None
    if la is not None or lb is not None:
        exit_div = next((d for d in divs if d.kind == DivergenceKind.EXIT), None)
        ea, eb = trace_a.exit_code, trace_b.exit_code
        if exit_div is not None:
            ea = exit_div.detail.get("a", ea)
            eb = exit_div.detail.get("b", eb)
        fa = "?" if ea is None else str(ea)
        fb = "?" if eb is None else str(eb)
        label = f"exit {fa}" if fa == fb else f"exit {fa} | {fb}"
        # sorted after everything the runs did, output written after the last step included
        items.append(keyed(Station("exit", la, lb, label, exit_div.id if exit_div is not None else None),
                           max(la if la is not None else -1, len(trace_a.events)),
                           max(lb if lb is not None else -1, len(trace_b.events))))

    items.sort(key=lambda kv: kv[0])
    return [st for _, st in items]


# =========================================================================
# windows
# =========================================================================
def _extra_row(ev) -> Optional[list]:
    k = ev.kind
    if k == "X":
        return ["X", ev.exc_type, ev.msg]
    if k == "R":
        return ["R", ev.value]
    if k == "Y":
        return ["Y", ev.value]
    if k in ("U", "H", "Z"):
        return [k]
    if k == "O":
        return ["O", ev.stream, ev.text[:OUT_TEXT_CAP]]
    return None


def step_row(step: Step) -> list:
    """StepRow of a Step: [seq, fid, line, delta] (+ extras when any)."""
    row = [step.seq, step.fid, step.line, dict(step.delta)]
    if step.extras:
        ex = [r for r in (_extra_row(e) for e in step.extras) if r is not None]
        if ex:
            row.append(ex)
    return row


class _PosMap:
    """(side, seq) -> AlignedOrder position (nearest Step at or before)."""

    def __init__(self, order, trace_a: Trace, trace_b: Trace) -> None:
        self.pos = {"a": order.positions("a"), "b": order.positions("b")}
        self.traces = {"a": trace_a, "b": trace_b}

    def __call__(self, side: str, seq: Optional[int]) -> Optional[int]:
        if seq is None or seq < 0:
            return None
        pos = self.pos[side]
        p = pos.get(seq)
        if p is not None:
            return p
        t = self.traces[side]
        seqs = t.step_seqs
        i = bisect_right(seqs, seq) - 1
        if i >= 0:  # nearest Step at or before seq (every Step is in the order)
            p = pos.get(seqs[i])
            if p is not None:
                return p
        j = bisect_right(seqs, seq)
        if j < len(seqs):  # before the first Step: the first one after
            return pos.get(seqs[j])
        return None


def _merge(intervals: list) -> list:
    out: list = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1] + 1:
            if hi > out[-1][1]:
                out[-1][1] = hi
        else:
            out.append([lo, hi])
    return out


def _subtract(intervals: list, taken: list) -> list:
    """intervals minus the (sorted, disjoint) taken intervals."""
    out: list = []
    for lo, hi in intervals:
        cur = lo
        for tlo, thi in taken:
            if thi < cur or tlo > hi:
                continue
            if tlo > cur:
                out.append([cur, tlo - 1])
            cur = max(cur, thi + 1)
            if cur > hi:
                break
        if cur <= hi:
            out.append([cur, hi])
    return out


def _select(intervals: list, center: int, col_a, col_b, budget: dict) -> list:
    """Take intervals nearest-to-``center`` first while the per-side budget
    lasts; trim an interval that does not fit around its point nearest the
    center. ``budget`` is updated in place."""
    def dist(iv):
        lo, hi = iv
        return 0 if lo <= center <= hi else (lo - center if lo > center else center - hi)

    chosen: list = []
    for lo, hi in sorted(intervals, key=lambda iv: (dist(iv), iv[0])):
        if budget["a"] <= 0 and budget["b"] <= 0:
            break
        na = sum(1 for i in range(lo, hi + 1) if col_a[i] >= 0)
        nb = sum(1 for i in range(lo, hi + 1) if col_b[i] >= 0)
        if na <= budget["a"] and nb <= budget["b"]:
            chosen.append([lo, hi])
            budget["a"] -= na
            budget["b"] -= nb
            continue
        # trim: grow outward from the position nearest the center
        c = min(max(center, lo), hi)
        ua = 1 if col_a[c] >= 0 else 0
        ub = 1 if col_b[c] >= 0 else 0
        if ua > budget["a"] or ub > budget["b"]:
            continue
        l = h = c
        grew = True
        while grew:
            grew = False
            for nxt in (h + 1, l - 1):
                if nxt < lo or nxt > hi:
                    continue
                da = 1 if col_a[nxt] >= 0 else 0
                db = 1 if col_b[nxt] >= 0 else 0
                if ua + da > budget["a"] or ub + db > budget["b"]:
                    continue
                ua += da
                ub += db
                if nxt > h:
                    h = nxt
                else:
                    l = nxt
                grew = True
        chosen.append([l, h])
        budget["a"] -= ua
        budget["b"] -= ub
    return chosen


def _points(trace_a: Trace, trace_b: Trace, result: ClassifyResult, chains: dict, comparator) -> tuple:
    tier1: list = []
    tier2: list = []
    divs = result.divergences

    def add_div(lst: list, d) -> None:
        if d.a is not None and d.a.seq is not None:
            lst.append(("a", d.a.seq))
        if d.b is not None and d.b.seq is not None:
            lst.append(("b", d.b.seq))

    if result.fork is not None and 0 <= result.fork < len(divs):
        add_div(tier1, divs[result.fork])
    for gid in result.group_heads or []:
        if 0 <= gid < len(divs):
            add_div(tier1, divs[gid])
    for chain in (chains or {}).values():
        links = list(chain.steps)
        if chain.origin is not None:
            links.append(chain.origin)
        for link in links:
            seq = link.seq or {}
            for side in ("a", "b"):
                s = seq.get(side)
                if s is not None:
                    tier1.append((side, s))
    for of in (result.output_fork, result.stderr_fork):
        if of is not None:
            if of.a_seq is not None:
                tier1.append(("a", of.a_seq))
            if of.b_seq is not None:
                tier1.append(("b", of.b_seq))
    if comparator is not None:
        from forkpoint.report.build import differing_output_steps

        tier1.extend(differing_output_steps(trace_a, trace_b, comparator))
    for d in divs:
        add_div(tier2, d)
    return tier1, tier2


def build_windows(trace_a: Trace, trace_b: Trace, result: ClassifyResult, varindex_a, varindex_b,
                  chains: dict, *, comparator=None, radius: int = 250, steps_cap: int = 60_000) -> list:
    """See the module docstring. Returns list[report.model.Window]."""
    order = result.order
    if order is None or len(order) == 0:
        return []
    n = len(order)
    col_a, col_b = order.a, order.b
    posmap = _PosMap(order, trace_a, trace_b)
    tier1, tier2 = _points(trace_a, trace_b, result, chains, comparator)

    def to_positions(points: list) -> list:
        out, seen = [], set()
        for side, seq in points:
            p = posmap(side, seq)
            if p is not None and p not in seen:
                seen.add(p)
                out.append(p)
        return out

    p1 = to_positions(tier1)
    p2 = to_positions(tier2)
    if not p1 and not p2:
        return []
    center = (p1 or p2)[0]
    radius = max(0, int(radius))
    budget = {"a": max(0, int(steps_cap)), "b": max(0, int(steps_cap))}

    def spans(ps: list) -> list:
        return _merge([[max(0, p - radius), min(n - 1, p + radius)] for p in ps])

    chosen = _select(spans(p1), center, col_a, col_b, budget)
    taken = _merge([list(iv) for iv in chosen])
    if p2 and (budget["a"] > 0 or budget["b"] > 0):
        rest = _subtract(spans(p2), taken)
        chosen += _select(rest, center, col_a, col_b, budget)
    final = _merge(chosen)
    return [_window(trace_a, trace_b, varindex_a, varindex_b, col_a, col_b, lo, hi) for lo, hi in final]


#: ancestors kept in a window's ``stacks`` above each frame with a step
STACK_ANCESTORS = 200


def _side_frames(trace: Trace, seqs: list, frm: int, vindex) -> tuple:
    """stacks and init for one side of a window."""
    first_step: dict = {}
    for s in seqs:
        fid = trace.events[s].fid
        if fid not in first_step:
            first_step[fid] = s
    fids: dict = {}
    # ancestors up to STACK_ANCESTORS levels above each frame with a step (the
    # viewer walks at most 200 parents), so a deep recursion does not put every
    # frame of the stack into every window; ``left`` only grows per frame
    left_of: dict = {}
    for fid in first_step:
        f, left = fid, STACK_ANCESTORS
        while f and left >= 0 and left_of.get(f, -1) < left:
            fr = trace.frames.get(f)
            if fr is None:
                break
            fids[f] = fr
            left_of[f] = left
            f = fr.parent
            left -= 1
    # Trace.frame_ei is cached per fid and bounded in length (deep stacks are
    # elided), so the stacks of a deep recursion stay linear in size
    ei = trace.frame_ei

    stacks: dict = {}
    init: dict = {}
    for fid in sorted(fids):
        fr = fids[fid]
        stacks[str(fid)] = {"parent": fr.parent, "cid": fr.code.id, "line": fr.call.line, "ei": ei(fid),
                            "first": fr.first_seq, "last": fr.last_seq}
        at = first_step.get(fid, frm)
        init[str(fid)] = vindex.locals_at(fid, at) if vindex is not None else dict(fr.call.args)
    return stacks, init


def _window(trace_a: Trace, trace_b: Trace, va, vb, col_a, col_b, lo: int, hi: int) -> Window:
    pairs: list = []
    sa: list = []
    sb: list = []
    for i in range(lo, hi + 1):
        a, b = col_a[i], col_b[i]
        pairs.append([a if a >= 0 else None, b if b >= 0 else None])
        if a >= 0:
            sa.append(a)
        if b >= 0:
            sb.append(b)
    sa.sort()
    sb.sort()

    def bound(seqs: list, col) -> tuple:
        if seqs:
            return seqs[0], seqs[-1]
        for i in range(lo - 1, -1, -1):
            if col[i] >= 0:
                return col[i], col[i]
        for i in range(hi + 1, len(col)):
            if col[i] >= 0:
                return col[i], col[i]
        return 0, 0

    fa, ta_ = bound(sa, col_a)
    fb, tb_ = bound(sb, col_b)
    rows_a = [step_row(trace_a.events[s]) for s in sa]
    rows_b = [step_row(trace_b.events[s]) for s in sb]
    stacks_a, init_a = _side_frames(trace_a, sa, fa, va)
    stacks_b, init_b = _side_frames(trace_b, sb, fb, vb)
    return Window(frm={"a": fa, "b": fb}, to={"a": ta_, "b": tb_}, steps={"a": rows_a, "b": rows_b},
                  stacks={"a": stacks_a, "b": stacks_b}, init={"a": init_a, "b": init_b}, pairs=pairs)


__all__ = ["build_stations", "build_windows", "step_row", "MAX_CALL_STATIONS", "MAX_OUT_STATIONS",
           "MAX_DIV_STATIONS", "OUT_TEXT_CAP"]
