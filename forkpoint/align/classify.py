"""Divergence detection & classification, regions, headline fork.
SPEC 5.3, refined here (this docstring is normative; docs/INTERFACES.md 5.6).

Git refinements of fixer round 6 (D50): a gap whose non-new steps re-visit
changed lines of the neighbour step's statement OR of its statement block
(straight-line statements rewritten together; ``code_cont``,
``_Branches.same_suite``; an ``if`` header and its body are different
blocks, so an edited ``if`` + body stays a CONTROL) is code-only; a
two-sided gap running the same keys in another order with a moved step
(``reorder_gap``), and steps of a gap with moved code that the other run
executed elsewhere in the matched frame (``ran_elsewhere``; ``def`` /
``class`` lines of a file with moved blocks count as moved,
``_def_in_reordered_file``), are code-only too. A matched step pair on an
edited statement whose continuation steps differ in number compares the
values after the statement's last continuation step (``stmt_ends``), so a
statement reformatted over several lines is not a VALUE. Taint
(``differs_before`` / ``inputs_differ``) ignores names bound on one side
only.

FROZEN INTERFACE. Types: forkpoint.datatypes (Divergence, DivergenceKind,
Loc, VarDiff, Region, Rejoin, OutputFork, ClassifyResult, AlignmentIndex,
AlignedOrder).

classify() consumes the aligned stream ONCE (it may be a lazy generator) in
order. Stream order is CALL-TREE order (see align/aligner.py "Stream
order"), not time order. Every rule below that says "first"/"earliest"
uses the TIME KEY of a divergence::

    tkey(d) = (a_pos, b_pos, d.id)
    a_pos   = d.a.seq if d.a and d.a.seq is not None else +inf
    b_pos   = d.b.seq if d.b and d.b.seq is not None else +inf

(the absent side of a one-sided divergence carries its anchor's seq in its
Loc, so a_pos is finite for almost every divergence).

Pass 1 (while consuming the stream)
===================================
1. ``result.index``: AlignmentIndex.add_pair for every item.
   ``result.order``: AlignedOrder.append for every Step (StepPair -> both
   seqs; the Steps of an Unmatched Step/Call/LoopNode or ExtraIteration ->
   one side each, ``iter_tree_steps(..., into_calls=True)`` order).
2. divergences, appended in stream order (ids = list index), then OUTPUT
   (stdout, then stderr) and EXIT appended after the stream is exhausted:

   VALUE        StepPair whose back-attributed deltas differ
                (comparator.diff_deltas(a.delta, b.delta)) -> where='delta';
                CallPair whose args differ -> where='args'; FrameEnd whose
                Return values differ -> where='return'; differing Yield
                values in matched step extras -> where='yield'.
                a/b = the two Steps (args: the Call events; return: the
                Return events; yield: the steps).
                vars = VarDiff per differing name, in diff_deltas order
                (attribute paths: when both values are instances, ``path``
                may name the differing field if derivable from the displays;
                else None). One divergence per pair (all names in ``vars``).
   CONTROL      inside one ctx, a gap of Unmatched items containing at least
                one Unmatched *Step* (possibly also Unmatched Calls/Loops).
                The branch point is the gap's anchor (Unmatched.anchor), i.e.
                the last '=' item before the gap in that ctx; the rejoin is
                the next '=' StepPair in the same ctx (none -> no rejoin).
                a/b = first unmatched step on each side; a side without one
                gets the Loc of its rejoin step, or (no rejoin) a Loc with
                seq None at the branch point's line.
                group = 'file:branch_line'. One CONTROL per gap; the
                Unmatched Calls inside the gap ALSO produce EXTRA/MISSING_CALL
                and Unmatched loops/iterations EXTRA_ITERATION.
                ANCHOR None (gap at the very start of a frame or iteration
                body): the branch point is the ctx's opening item -- the
                CallPair of the frame (branch_line = call-site line in the
                caller, branch_seq = the two Call seqs, detail.at_start =
                True, group = '<callee file>:<code.first>') or, for an
                iteration body, the IterPair's header steps. In the virtual
                root ctx (root Calls differ) no CONTROL is emitted.
                GIT CODE-ONLY GAPS are not CONTROL (``code_only``): every
                unmatched step / loop step of the gap runs a line that
                exists in one revision only (``Lnew``) and every call site
                is a changed line (``Lnew`` or an edited ``Lmod`` line): a
                docstring, a moved def, a renamed local, an import of
                another module; or the gap runs the same change hunk on
                both sides (``hunk_gap``: a loop rewritten as a
                comprehension), D47. When a two-sided
                gap is opened on one side by such a code-new BRANCH
                statement (``new_branch``: an added early return), that
                statement is the side's branch point (branch_seq of the
                other side None, ``detail.branch_side``), D43.
                EXCEPTION GAPS are not CONTROL: a gap whose one side is
                empty and whose other side's frame ended by Unwind directly
                after the branch-point step (the exception left the frame) is
                absorbed by that EXCEPTION divergence (rule below).
   EXTRA_CALL / MISSING_CALL
                Unmatched Call (side b -> EXTRA_CALL, side a -> MISSING_CALL).
                The present side's Loc is the call site in the caller; the
                other side's Loc is loc_of(anchor seq) (insertion point).
   EXTRA_ITERATION
                ExtraIteration (side = its side; absent side Loc =
                loc_of(ExtraIteration.anchor seq)) and Unmatched LoopNode
                (all its non-exit_check iterations are extra; one divergence
                for the whole loop with detail.count). exit_check-only extra
                iterations are NOT reported.
   EXCEPTION    ONE divergence per exception, not per frame (dedupe rule):
                * The *origin* X of an exception is an X event that is not a
                  propagation. A propagation X is an X in frame f whose
                  previous event in the trace (seq - 1, ignoring O/T events)
                  is the U of a frame whose parent is f, with the same
                  exc_type. Only origin X events create EXCEPTION
                  divergences: an origin X present in one matched step's
                  extras but not in the other's, or differing
                  exc_type/msg (masked) at a matched step.
                * Everything the same propagation causes is attached to that
                  divergence instead of producing new ones: propagation X
                  events, FrameEnd pairs where one frame Returned and the
                  other Unwound, exception gaps (above) in every frame the
                  exception crossed, and the delta difference of every
                  matched step whose extras contain an X of this exception
                  on exactly one side (the raising/propagating step lost its
                  writes) -- no VALUE is emitted for those steps. detail.frames = number of frames it
                  unwound on the raising side, detail.skipped = {"a": n,
                  "b": n} steps of the other side that the unwinding side
                  never executed in those frames. Optional (D48)
                  detail.fate = {side: "caught" | "library" | "uncaught"}
                  for each raising side (``_ExcTable.fate``: recorded code
                  handled it / it left the recorded code and library code
                  caught it / it ended the program: the trace footer's
                  ``uncaught`` names its type) and detail.caught_in =
                  {side: qual} when a recorded caller caught it.
                * A Raise inside a CONTROL gap (one side only) is listed in
                  that CONTROL's detail.raises and is an EXCEPTION
                  divergence only if it escapes the gap's frame.
                * a/b: both sides' steps of the matched StepPair whose extras
                  hold the origin X (so both Locs have a seq and the tkey is
                  exact); for an escaping raise inside a CONTROL gap, the
                  raising step and, on the other side, loc_of(the gap's
                  anchor seq).
   OUTPUT       stdout (stream '1') / stderr ('2') texts differ under masks:
                one divergence per stream, at the first difference
                (``output_fork``); a/b = Loc of OutputFork.a_seq/b_seq (the
                writing step). detail.written = {"a","b"}: seqs of the O
                events holding the differing character (``written_seq``),
                when they are not a/b (``print(f(x))`` writes after f ran).
   EXIT         exit_a != exit_b (runner exit codes; fallback trace
                footers), or exactly one trace truncated / incomplete.
                a/b = last Step of each trace.

   ``detail`` schema per kind: docs/INTERFACES.md section 5.6 (normative).
   CONTROL detail also carries ``taken`` and ``cond`` (computed here via
   ``ast`` of the branch statement, source from ``trace.source_text``):

     taken  {"a": T, "b": T}, T = which arm the side's first gap step (or,
            for an empty side, its rejoin step) lies in, relative to the
            branch statement on that side's source:
            'then' | 'elif' | 'else'      (If; 'elif' = an If nested as the
                                           sole statement of orelse)
            'body' | 'exit'               (For/While: body vs leaving the loop)
            'case <k>' (0-based)          (Match)
            'handler <Type>' | 'try'      (Try)
            'after'                       (step is after the statement)
            None                          (unknown: no source / not a branch)
     cond   {"a": bool|None, "b": bool|None}: the truth value of the branch
            test implied by ``taken``: then/body -> True, else/exit/elif ->
            False (for 'elif' the If's own test was False), otherwise None.
     test   the test expression's source text (``ast.get_source_segment``)
            or "" -- term.render prints "because `test` was True (A) vs
            False (B)" from test + cond.

Pass 2 (after the stream is exhausted)
======================================
3. taint (rule 4, "downstream") -- defined by INPUTS, never by the
   divergence's own writes (Step.delta is the effect of executing the step,
   so "the last writer of the differing variable" would be the step itself):

   * where='delta' at matched steps (sa, sb) of frames (fa, fb): downstream
     iff some local name n of fa/fb (not comparator.ignored) differs JUST
     BEFORE the step: ``not comparator.equal(va.value_at(fa, n, sa.seq),
     vb.value_at(fb, n, sb.seq))``. (Conservative: a differing local that
     the line does not read also counts; no DefUse needed.)
   * where='args': downstream iff the caller frame has such a differing local
     just before the caller's step that contains the Call (its latest Step
     before the Call seq).
   * where='return'/'yield': downstream iff the returning/yielding frame has
     a differing local just before the returning/yielding step, or its
     arguments differed (a VALUE where='args' on its CallPair).
   * Only VALUE divergences can be downstream. VarDiff.downstream = the
     divergence's downstream flag (all vars alike).

4. regions (SPEC 5.3 "Regions", refined):
   * Openers: divergences whose kind is in BEHAVIORAL_KINDS except EXIT; if
     the result has no such divergence, the non-downstream VALUE divergences
     instead. Walking the divergences in stream order, an opener opens a new
     region when no region is open; otherwise it joins the open one.
   * An open region absorbs every following divergence (stream order) until
     its rejoin: the next matched equal StepPair (no divergence on it) in the
     region's opening ctx or an enclosing ctx. Divergences inside unmatched
     subtrees or deeper ctxs belong to the open region.
   * VALUE divergences outside any open region get region=None (e.g. the argv
     VALUE before fx_reconverge's CONTROL).
   * OUTPUT and EXIT divergences belong to the last region; if there is no
     region they get region=None.
   * Region a/b = [min seq, max seq] of the region's divergent events per
     side (None when a side has none); fork = first divergence id;
     fork_line/file = its A line/file (CONTROL: the branch line), with
     b_line/b_file set when B's differ (git mode). Rejoin.b_line likewise.

5. headline (classify's choice; build_chains may refine rule (b)):
   (a) fork = the divergence in BEHAVIORAL_KINDS with the smallest tkey;
       refinement: candidates are ordered by (observed_a, tkey),
       so an EXCEPTION raised at the END of a step that first called
       functions (``assertEqual(f(x), y)``) does not precede a CONTROL /
       EXTRA_* divergence inside those callees that caused it; likewise a
       CONTROL whose A arm is empty and whose A Loc is the branch step (B
       leaves ``return f(x)`` through an ``except`` that A skips) is observed
       when that step ends, so the ``if`` inside f that raised is the fork
       (D49);
   (b) else the non-downstream VALUE divergence with the smallest tkey whose
       taint plausibly reaches an observable: a later OUTPUT divergence
       exists, or it is where='return' of a root-level frame, or an EXIT
       divergence exists. This is a PROVISIONAL choice: when the fork is a
       VALUE divergence and an output fork exists, cause.walk.build_chains
       re-selects it from the output's causal chain (see its docstring) and
       updates result.fork / group_heads in place;
   (c) else the first VALUE (smallest tkey); else OUTPUT; else None.
   identical_prefix = number of StepPairs with no divergence whose A seq is
   smaller than the smallest a_pos over all divergences (all StepPairs when
   there is none). Refinement: the a_pos of a VALUE 'delta'
   divergence on a step that made calls is the step's END (the next own event
   of its frame, ``observed_a``), because the delta is only observed after
   the callees ran; their equal steps count as agreeing. tkey is unchanged.
   An OUTPUT is observed at detail.written's A seq (when its text was
   written), an EXCEPTION at its raise. Every divergence whose observed A
   time is not its A Loc seq gets detail.observed = that seq (finite only;
   ``narrate.first_difference`` orders the headline's "then X; later FORK"
   by it, D51).
   group_heads = [fork] + the other non-downstream divergences' ids, at most
   one per ``group`` key (the smallest tkey wins), ordered by tkey.

6. counts: {kind name: n} over all divergences (downstream included), only
   n > 0, keys in DivergenceKind declaration order.
   warnings: match_ratio < 0.40 -> "runs are structurally very different;
   first fork is still exact, later regions are approximate" (not when the
   exit codes differ and the ratio without the longer run's unmatched tail
   is >= 0.40: one run just stopped early, ``ended_early``, D49); truncated
   traces -> "trace A truncated at N steps" (A before B).

``Loc.ei`` uses ``exec_index``.

Refinements (implementation decisions inside the rules above)
============================================================
* SystemExit, GeneratorExit, StopIteration and StopAsyncIteration
  (``BENIGN_EXCEPTIONS``; the last two since round 2) never make an
  EXCEPTION divergence: their effects (unwound frames, skipped steps, lost
  writes) are absorbed silently; a one-sided ``sys.exit`` shows up as the
  CONTROL that led to it (``detail.raises``) plus EXIT.
* Exception gaps (a side whose frame ends by an Unwind right after the
  anchor) are attached to the EXCEPTION; calls inside such a gap are
  absorbed too (no EXTRA/MISSING_CALL for work the unwinding side skipped).
* Inside a CONTROL gap, the absent side of an EXTRA_CALL / MISSING_CALL,
  unmatched loop or escaping EXCEPTION gets the CONTROL's Loc for that side,
  so the CONTROL precedes its consequences by ``tkey`` and stays the fork.
* A CONTROL's rejoin StepPair may also be in a LATER sibling iteration of
  the same loop (the gap ran to the end of its iteration).
* ``taken == "after"`` on an ``if`` without ``else`` gives cond False.
* CONTROL detail may carry ``raises``; ``taken`` may be ``"else"`` /
  ``"finally"`` for ``try`` statements.
"""

from __future__ import annotations

import ast
from bisect import bisect_left, bisect_right
from typing import Iterable, Optional

from forkpoint.align.normalize import Comparator
from forkpoint.datatypes import (  # noqa: F401  (re-exports)
    BEHAVIORAL_KINDS, AlignCtx, AlignedPair, AlignmentIndex, ClassifyResult, Divergence,
    DivergenceKind, Loc, OutputFork, Region, Rejoin, VarDiff,
)
from forkpoint.tracefile.model import Trace
from forkpoint.tracefile.varindex import VarIndex


def exec_index(trace: Trace, fid: int, ctx: Optional[AlignCtx] = None, side: str = "a") -> str:
    """Execution index string (SPEC 4.2): ``trace.frame_ei(fid)`` with the
    innermost frame's loop suffixes from ``ctx.loop_suffix(side)`` when ctx
    belongs to that frame (ctx.fa/fb == fid). Example
    'main>pick_canonical@61#2[38:3]'."""
    loops = None
    if ctx is not None:
        own = ctx.fa if side == "a" else ctx.fb
        if own == fid:
            suffix = ctx.loop_suffix(side)
            if suffix:
                loops = {fid: suffix}
    return trace.frame_ei(fid, loops)


def loc_of(trace: Trace, seq: Optional[int], ctx: Optional[AlignCtx] = None, side: str = "a") -> Optional[Loc]:
    """Loc for an event seq (Call -> call site in the parent frame). None if
    seq is None."""
    if seq is None:
        return None
    from forkpoint.tracefile.model import Call

    ev = trace.events[seq]
    if isinstance(ev, Call):
        fid = ev.parent
        fr = trace.frames.get(fid)
        file = fr.code.file if fr else "?"
        qual = fr.code.qual if fr else ""
        line = ev.line
    else:
        fid = ev.fid
        code = trace.code_of(fid)
        file, qual, line = code.file, code.qual, ev.line
    ei = exec_index(trace, fid, ctx, side) if fid in trace.frames else ""
    return Loc(seq=seq, fid=fid or None, file=file, line=line, ei=ei, qual=qual)



def exit_step(trace: Trace, scan: int = 2000) -> Optional[int]:
    """Seq of the step where a run ended, for the EXIT Loc: its last step,
    unless an exception then propagated into an OUTER recorded frame from
    code that is not recorded (``args = parser.parse_args()`` raising
    SystemExit inside argparse after ``build_parser()`` returned): then the
    last step of the first frame it propagated into (``main:18``, not
    ``build_parser``'s ``return p``). A SystemExit whose status is the value
    the last frame returned (``sys.exit(main())``) keeps the last step (the
    ``return 1``). None for a run without steps (D49)."""
    from forkpoint.tracefile.model import Raise, Return, Step, Unwind, enc_display

    if not trace.steps:
        return None
    last = trace.steps[-1]
    evs = trace.events
    ret = None
    for ev in evs[last.seq + 1:last.seq + 1 + scan]:
        if type(ev) is Return and ev.fid == last.fid:
            ret = ev
        if type(ev) is Raise or type(ev) is Unwind:
            if ev.fid == last.fid:
                break
            if type(ev) is Raise and ev.exc_type == "SystemExit" and ret is not None and \
                    enc_display(ret.value) == (ev.msg or "None"):
                break  # ``sys.exit(main())``: the status is what the last frame returned

            fr = trace.frames.get(ev.fid)
            if fr is None:
                break
            fe = fr.events
            i = bisect_right(fe, ev.seq - 1, key=lambda e: e.seq) - 1
            while i >= 0 and type(fe[i]) is not Step:
                i -= 1
            return fe[i].seq if i >= 0 else last.seq
    return last.seq


# =========================================================================
# helpers
# =========================================================================
INF = float("inf")

#: exceptions that are part of normal termination / the iteration and coroutine
#: protocols: they never become EXCEPTION divergences (sys.exit is reported by
#: EXIT; a generator closed early by the consumer's CONTROL / EXTRA_ITERATION;
#: StopIteration / StopAsyncIteration end a loop / ``async for`` or carry a
#: Future's result into ``await`` -- the loop's EXTRA_ITERATION or the value's
#: VALUE reports the difference). Their effects (lost writes, unwound frames,
#: skipped steps) are absorbed silently.
BENIGN_EXCEPTIONS = frozenset({"SystemExit", "GeneratorExit", "StopIteration", "StopAsyncIteration"})

LOW_MATCH_WARNING = "runs are structurally very different; first fork is still exact, later regions are approximate"
MAX_GAP_LINES = 20
MAX_RAISES = 10

_K = DivergenceKind
_PAST_END = 1 << 30  # probe line "after the end of every statement" (a side that falls off the frame)
_OPENER_KINDS = frozenset(BEHAVIORAL_KINDS) - {DivergenceKind.EXIT}
_MISSING = object()


def tkey(d: Divergence) -> tuple:
    """Time key of a divergence: (a_pos, b_pos, id) (module docstring)."""
    a = d.a.seq if d.a is not None and d.a.seq is not None else INF
    b = d.b.seq if d.b is not None and d.b.seq is not None else INF
    return (a, b, d.id)


def header_display(step, fallback: str = "") -> str:
    """Human text of the variables a loop header step wrote, for
    EXTRA_ITERATION ``detail.header_value``: ``"name=<display>"`` pairs
    sorted by name (``wh=<Warehouse name='north'>``). Unlike
    ``regions.header_value`` (the alignment key, which uses the content hash
    of containers and instances) it shows each value's display."""
    from forkpoint.tracefile.model import enc_display

    if step is None or not getattr(step, "delta", None):
        return fallback
    parts = []
    for name in sorted(step.delta):
        enc = step.delta[name]
        parts.append(f"{name}=" + ("<deleted>" if enc is None else enc_display(enc)))
    return ", ".join(parts)


def _other(side: str) -> str:
    return "b" if side == "a" else "a"


class _ExcTable:
    """Per-trace exception bookkeeping for the dedupe rule: the origin X of
    every X event, the origin of every U event, frames unwound per origin;
    for ``fate``: the last frame each exception reached (``last_frame``) and
    the last frame it unwound (``left``, at seq ``left_seq``)."""

    __slots__ = ("origin", "uorigin", "unwound", "last_frame", "left", "left_seq", "trace", "_unc")

    def __init__(self, trace: Trace) -> None:
        from forkpoint.tracefile.model import Output, Raise, ThreadSwitch, Unwind

        self.origin: dict = {}
        self.uorigin: dict = {}
        self.unwound: dict = {}
        self.last_frame: dict = {}
        self.left: dict = {}
        self.left_seq: dict = {}
        self.trace = trace
        self._unc = _MISSING
        last_x: dict = {}
        events = trace.events
        frames = trace.frames
        skip = (Output, ThreadSwitch)
        for ev in events:
            t = type(ev)
            if t is Raise:
                org = ev.seq
                j = ev.seq - 1
                while j >= 0 and type(events[j]) in skip:
                    j -= 1
                if j >= 0 and type(events[j]) is Unwind:
                    u = events[j]
                    child = frames.get(u.fid)
                    cx = last_x.get(u.fid)
                    if child is not None and child.parent == ev.fid and cx is not None \
                            and events[cx].exc_type == ev.exc_type:
                        org = self.origin.get(cx, cx)
                self.origin[ev.seq] = org
                self.last_frame[org] = ev.fid
                last_x[ev.fid] = ev.seq
            elif t is Unwind:
                cx = last_x.get(ev.fid)
                if cx is not None:
                    org = self.origin.get(cx, cx)
                    self.uorigin[ev.seq] = org
                    self.unwound[org] = self.unwound.get(org, 0) + 1
                    self.left[org] = ev.fid
                    self.left_seq[org] = ev.seq

    def is_origin(self, x) -> bool:
        return self.origin.get(x.seq, x.seq) == x.seq

    def _uncaught_origin(self):
        """The origin whose exception ended the program with a traceback: the
        trace footer names its type (``uncaught``, written by the recorder
        when the excepthook ran or the ``__main__`` module frame unwound);
        it is the last exception of that type that left a root frame of the
        main thread (no recorded caller)."""
        if self._unc is _MISSING:
            self._unc = None
            tr = self.trace
            name = (tr.footer or {}).get("uncaught") if isinstance(tr.footer, dict) else None
            if name:
                best = -1
                for org, fid in self.left.items():
                    fr = tr.frames.get(fid)
                    if fid != self.last_frame.get(org) or fr is None or fr.parent or fr.thread:
                        continue
                    if name in ("?", tr.events[org].exc_type) and self.left_seq[org] > best:
                        best, self._unc = self.left_seq[org], org
        return self._unc

    def fate(self, org: int):
        """``(fate, fid)`` of the exception raised at origin seq ``org``:
        ``"caught"`` when recorded code handled it (in frame ``fid``: the
        raising frame or a recorded caller), ``"uncaught"`` when it ended the
        program with a traceback, else ``"library"``: it propagated out of
        the recorded code (from frame ``fid``) and library code caught it
        (unittest running a test, a callback, a thread's runner)."""
        lf = self.last_frame.get(org)
        if lf is None:
            return None, None
        if self.left.get(org) != lf:
            return "caught", lf
        if self._uncaught_origin() == org:
            return "uncaught", lf
        return "library", lf


def _raises(step) -> list:
    from forkpoint.tracefile.model import Raise

    ex = step.extras
    return [e for e in ex if type(e) is Raise] if ex else []


def _yields(step) -> list:
    from forkpoint.tracefile.model import Yield

    ex = step.extras
    return [e for e in ex if type(e) is Yield] if ex else []


def _item_span(trace: Trace, item) -> Optional[tuple]:
    """(first seq, last seq) of a tree item, callee frames included."""
    from forkpoint.datatypes import IterationNode, LoopNode
    from forkpoint.tracefile.model import Call, Step

    if isinstance(item, Step):
        return (item.seq, item.seq)
    if isinstance(item, Call):
        fr = trace.frames.get(item.fid)
        return (item.seq, fr.last_seq if fr is not None else item.seq)
    if isinstance(item, (LoopNode, IterationNode)):
        lo = item.first_seq
        if lo < 0:
            return None
        children = item.iterations if isinstance(item, LoopNode) else item.children
        hi = item.last_seq
        if children:
            sp = _item_span(trace, children[-1])
            if sp is not None:
                hi = max(hi, sp[1])
        return (lo, hi)
    return None


def _inert(text: str) -> bool:
    """A blank or comment-only source line (never executed)."""
    t = (text or "").strip()
    return not t or t.startswith("#")


def _own_steps(item) -> list:
    """Steps of the item's own frame (loops expanded, callees excluded)."""
    from forkpoint.datatypes import iter_tree_steps

    return list(iter_tree_steps([item]))


# ---------------------------------------------------------------- branches (ast)
def _branch_rank(n) -> tuple:
    """Sort key among branch candidates on one line: statements before
    comprehension filters, then the shortest span."""
    if isinstance(n, ast.comprehension):
        return (1, 0)
    return (0, (n.end_lineno or n.lineno) - n.lineno)


_COMPOUND_STMTS = tuple(t for t in (getattr(ast, n, None) for n in (
    "If", "For", "AsyncFor", "While", "With", "AsyncWith", "Try", "TryStar", "FunctionDef", "AsyncFunctionDef",
    "ClassDef", "Match")) if t is not None)


class _Branches:
    """Branch statements of source texts (CONTROL detail.taken/cond/test)."""

    def __init__(self) -> None:
        self._cache: dict = {}
        self._arms: dict = {}  # (id(parsed text), branch_line, probe) -> arm() result
        self._spans: dict = {}  # text -> {first line: (first, last)} of multi-line simple statements
        self._contain: dict = {}  # text -> [(first, last)] of every statement (compound: header only)
        self._suites: dict = {}  # text -> [(first, last, suite id)] of every statement (compound: header only)

    def _parse(self, text: str):
        hit = self._cache.get(text)
        if hit is not None:
            return hit
        by_line: dict = {}
        tries: list = []
        comps: list = []  # (first line, last line, comprehension generator with ``if`` filters)
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            tree = None
        try_types = tuple(t for t in (getattr(ast, "Try", None), getattr(ast, "TryStar", None)) if t)
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    for g in node.generators:
                        if g.ifs:
                            comps.append((node.lineno, node.end_lineno or node.lineno, g))
                            by_line.setdefault(g.ifs[0].lineno, []).append(g)
                if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match)):
                    by_line.setdefault(node.lineno, []).append(node)
                if isinstance(node, ast.Match):
                    # a ``case`` pattern line is a branch point too (the case that did not match):
                    # it tests the match's subject
                    for case in node.cases:
                        if case.pattern.lineno != node.lineno:
                            by_line.setdefault(case.pattern.lineno, []).append(node)
                elif isinstance(node, try_types):
                    tries.append(node)
        hit = (by_line, tries, text.split("\n"), text, comps)
        self._cache[text] = hit
        return hit

    def stmt_span(self, text: Optional[str], line: int) -> Optional[tuple]:
        """(first, last) line of the multi-line SIMPLE statement (not a
        compound one) that starts at ``line``, else None."""
        if text is None or not line:
            return None
        spans = self._spans.get(text)
        if spans is None:
            spans = {}
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.stmt) and not isinstance(node, _COMPOUND_STMTS):
                        end = node.end_lineno or node.lineno
                        if end > node.lineno:
                            spans[node.lineno] = (node.lineno, end)
            self._spans[text] = spans
        return spans.get(line)

    def stmt_containing(self, text: Optional[str], line: int) -> Optional[tuple]:
        """(first, last) line of the innermost statement containing ``line``
        -- a simple statement, or the HEADER of a compound one (``if``
        condition lines up to its body) -- else None (no source / no parse)."""
        if text is None or not line:
            return None
        hit = self._contain.get(text)
        if hit is None:
            hit = []
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if not isinstance(node, ast.stmt):
                        continue
                    end = node.end_lineno or node.lineno
                    if isinstance(node, _COMPOUND_STMTS):
                        body = getattr(node, "body", None) or []
                        first_body = min((b.lineno for b in body), default=end + 1)
                        deco = getattr(node, "decorator_list", None) or []
                        start = min([node.lineno] + [d.lineno for d in deco])
                        end = max(start, first_body - 1)
                        hit.append((start, end))
                    else:
                        hit.append((node.lineno, end))
            self._contain[text] = hit
        best = None
        for lo, hi in hit:
            if lo <= line <= hi and (best is None or hi - lo < best[1] - best[0]):
                best = (lo, hi)
        return best

    def same_suite(self, text: Optional[str], x: int, y: int) -> bool:
        """True when the innermost statements containing lines ``x`` and
        ``y`` (compound statements: their header) belong to the same
        statement list (block): straight-line siblings, not an ``if``
        header and a statement of its body. False without a parse."""
        if text is None or not x or not y:
            return False
        rows = self._suites.get(text)
        if rows is None:
            rows = []
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                tree = None
            if tree is not None:
                sid = 0
                for node in ast.walk(tree):
                    suites = []
                    for f in ("body", "orelse", "finalbody"):
                        v = getattr(node, f, None)
                        if isinstance(v, list) and v and isinstance(v[0], ast.stmt):
                            suites.append(v)
                    for h in getattr(node, "handlers", None) or []:
                        suites.append(h.body)
                    for c in getattr(node, "cases", None) or []:
                        suites.append(c.body)
                    for suite in suites:
                        sid += 1
                        for st in suite:
                            end = st.end_lineno or st.lineno
                            if isinstance(st, _COMPOUND_STMTS):
                                body = getattr(st, "body", None) or []
                                first_body = min((b.lineno for b in body), default=end + 1)
                                end = max(st.lineno, first_body - 1)
                            rows.append((st.lineno, end, sid))
            self._suites[text] = rows

        def suite(ln):
            best = None
            for lo, hi, sid in rows:
                if lo <= ln <= hi and (best is None or hi - lo < best[1] - best[0]):
                    best = (lo, hi, sid)
            return None if best is None else best[2]

        sx = suite(x)
        return sx is not None and sx == suite(y)

    def is_branch(self, text: Optional[str], line: int) -> bool:
        """True when a branch statement (or a comprehension filter) starts at ``line``."""
        return bool(text is not None and line and self._parse(text)[0].get(line))

    def comp_filter(self, text: Optional[str], lines) -> Optional[int]:
        """Line of the ``if`` filter of the innermost comprehension whose span
        contains every line in ``lines`` (a CONTROL gap inside a multi-line
        comprehension: the filter decided whether the element was built),
        else None."""
        if text is None:
            return None
        lines = [ln for ln in lines if ln]
        if not lines:
            return None
        best = None
        for lo, hi, g in self._parse(text)[4]:
            if all(lo <= ln <= hi for ln in lines) and (best is None or hi - lo < best[1] - best[0]):
                best = (lo, hi, g)
        return best[2].ifs[0].lineno if best is not None else None

    @staticmethod
    def _span(stmts) -> Optional[tuple]:
        if not stmts:
            return None
        return (stmts[0].lineno, max((s.end_lineno or s.lineno) for s in stmts))

    @staticmethod
    def _in(span, line) -> bool:
        return span is not None and span[0] <= line <= span[1]

    def arm(self, text: Optional[str], branch_line: int, probe: Optional[int]) -> tuple:
        """(taken, cond, test, test_names) for one side: which arm of the
        branch statement at ``branch_line`` the line ``probe`` lies in."""
        if text is None or not branch_line:
            return None, None, "", []
        parsed = self._parse(text)
        key = (id(parsed), branch_line, probe)
        hit = self._arms.get(key)
        if hit is None:
            hit = self._arms[key] = self._arm(parsed, branch_line, probe)
        return hit[0], hit[1], hit[2], list(hit[3])

    def _arm(self, parsed, branch_line: int, probe: Optional[int]) -> tuple:
        by_line, tries, lines, src, _comps = parsed
        cands = by_line.get(branch_line)
        if cands:
            node = min(cands, key=_branch_rank)
            if isinstance(node, ast.comprehension):
                # a comprehension filter: which side kept the element is not visible in the line
                # events (both sides may run the same lines), so taken / cond stay unknown
                test = " and ".join(" ".join((ast.get_source_segment(src, c) or "").split()) for c in node.ifs)
                names = []
                for c in node.ifs:
                    for n in ast.walk(c):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in names:
                            names.append(n.id)
                return None, None, test, names
            if isinstance(node, (ast.If, ast.While)):
                test_node = node.test
            elif isinstance(node, ast.Match):
                test_node = node.subject
            else:
                test_node = None
            test, names = "", []
            if test_node is not None:
                test = " ".join((ast.get_source_segment(src, test_node) or "").split())
                for n in ast.walk(test_node):
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in names:
                        names.append(n.id)
            taken = self._taken(node, probe, lines) if probe else None
            cond = None
            if isinstance(node, ast.If):
                cond = {"then": True, "elif": False, "else": False, "after": False}.get(taken)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                cond = {"body": True, "exit": False}.get(taken)
            return taken, cond, test, names
        best = None  # a statement inside a try body: which clause did the side reach?
        for t in tries:
            if self._in(self._span(t.body), branch_line) or t.lineno == branch_line:
                if best is None or t.lineno >= best.lineno:
                    best = t
        if best is not None and probe:
            return self._taken_try(best, probe, src), None, "", []
        return None, None, "", []

    def _taken(self, node, probe: int, lines: list) -> Optional[str]:
        end = node.end_lineno or node.lineno
        if isinstance(node, ast.If):
            if self._in(self._span(node.body), probe) and probe != node.lineno:
                return "then"
            orelse = node.orelse
            if len(orelse) == 1 and isinstance(orelse[0], ast.If):
                el = orelse[0]
                txt = lines[el.lineno - 1].lstrip() if 0 < el.lineno <= len(lines) else ""
                if txt.startswith("elif") and el.lineno <= probe <= (el.end_lineno or el.lineno):
                    return "elif"
            if self._in(self._span(orelse), probe):
                return "else"
            # past the end, or back to an enclosing loop's header (the next iteration): no arm ran
            return "after" if probe > end or probe < node.lineno else None
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            if self._in(self._span(node.body), probe) and probe != node.lineno:
                return "body"
            if self._in(self._span(node.orelse), probe) or probe > end:
                return "exit"
            return None
        if isinstance(node, ast.Match):
            for k, case in enumerate(node.cases):
                if self._in(self._span(case.body), probe) or getattr(case.pattern, "lineno", -1) == probe:
                    return f"case {k}"
            return "after" if probe > end else None
        return None

    def _taken_try(self, node, probe: int, src: str) -> Optional[str]:
        for h in node.handlers:
            if h.lineno <= probe <= (h.end_lineno or h.lineno):
                typ = (ast.get_source_segment(src, h.type) or "") if h.type is not None else ""
                return f"handler {' '.join(typ.split()) or 'BaseException'}"
        if self._in(self._span(node.body), probe):
            return "try"
        if self._in(self._span(node.orelse), probe):
            return "else"
        if self._in(self._span(node.finalbody), probe):
            return "finally"
        return "after" if probe > (node.end_lineno or node.lineno) else None


# ---------------------------------------------------------------- regions (online)
def _accepts(s_ctx: AlignCtx, c_ctx: AlignCtx, extra: Optional[tuple]) -> bool:
    """Can an equal StepPair in ctx ``s_ctx`` rejoin a region opened in
    ``c_ctx``? Yes when it lies in the same frame pair (or an ancestor frame
    pair) at the same loop path, an enclosing loop level, or a LATER
    ITERATION of the same loop (a later sibling iteration has rejoined).
    ``extra`` is one more loop level appended to c_ctx.loops (an
    ExtraIteration opens its region at the loop's own level)."""
    c = c_ctx
    while c is not None:
        if c.fa == s_ctx.fa and c.fb == s_ctx.fb:
            loops = c.loops + (extra,) if extra is not None else c.loops
            m = len(s_ctx.loops)
            if m > len(loops):
                return False
            if m == 0:
                return True
            if s_ctx.loops[:m - 1] != loops[:m - 1]:
                return False
            sl, cl = s_ctx.loops[m - 1], loops[m - 1]
            return sl[0] == cl[0] and sl[2] == cl[2]
        c = c.parent
        extra = None
    return False


class _Regions:
    """Online region builder for one opener rule (stream order)."""

    __slots__ = ("opener", "regions", "open")

    def __init__(self, opener) -> None:
        self.opener = opener
        self.regions: list = []  # [div ids, ctx, extra, rejoin StepPair or None]
        self.open: Optional[list] = None

    def on_div(self, did: int, d: Divergence, ctx, extra) -> None:
        if self.open is not None:
            self.open[0].append(did)
        elif ctx is not None and self.opener(d):
            self.open = [[did], ctx, extra, None]
            self.regions.append(self.open)

    def on_equal_step(self, p) -> None:
        op = self.open
        if op is not None and _accepts(p.ctx, op[1], op[2]):
            op[3] = p
            self.open = None


class _Ctrl:
    """A CONTROL divergence whose empty-side Loc and ``taken`` wait for its
    rejoin (the next StepPair of the same ctx)."""

    __slots__ = ("did", "ctx", "anchor", "first", "branch_seq", "branch_line", "file", "deps")

    def __init__(self, did, ctx, anchor, first, branch_seq, branch_line, file) -> None:
        self.did = did
        self.ctx = ctx
        self.anchor = anchor
        self.first = first  # {side: Step | None}
        self.branch_seq = branch_seq  # {side: seq | None}
        self.branch_line = branch_line  # {side: line}
        self.file = file  # {side: file}
        self.deps: list = []  # (div id, side): divergences whose Loc of that side copies this one's


def _attr_path(name: str, a, b) -> Optional[str]:
    """'entry.expires' when both encs are instance displays ``<Type f=v ...>``
    and a field differs (the first differing field); else None."""
    if not (isinstance(a, list) and isinstance(b, list)):
        return None
    fa, fb = _fields(str(a[0]) if a else ""), _fields(str(b[0]) if b else "")
    if fa is None or fb is None:
        return None
    for k in list(fa) + [k for k in fb if k not in fa]:
        if fa.get(k) != fb.get(k):
            return f"{name}.{k}"
    return None


def _fields(disp: str) -> Optional[dict]:
    """Parse ``<Type a=1 b='x y'>`` -> {'a': '1', 'b': "'x y'"}; None when
    the display has another shape or was truncated."""
    if not (disp.startswith("<") and disp.endswith(">")) or "…" in disp.replace("0x…", ""):
        return None
    body = disp[1:-1]
    sp = body.find(" ")
    if sp <= 0:
        return None
    body = body[sp + 1:]
    out: dict = {}
    i, n = 0, len(body)
    while i < n:
        eq = body.find("=", i)
        if eq < 0:
            return None
        key = body[i:eq].strip()
        if not key.isidentifier():
            return None
        j = eq + 1
        depth = 0
        quote = None
        while j < n:
            c = body[j]
            if quote:
                if c == "\\":
                    j += 1
                elif c == quote:
                    quote = None
            elif c in "'\"":
                quote = c
            elif c in "([{<":
                depth += 1
            elif c in ")]}>":
                depth -= 1
            elif c == " " and depth <= 0:
                break
            j += 1
        out[key] = body[eq + 1:j]
        i = j + 1
    return out or None


# =========================================================================
# classify
# =========================================================================
class _Classifier:
    def observed_a(self, d: Divergence):
        """A-axis time at which a divergence becomes visible: a VALUE
        ``delta``, an OUTPUT or an EXCEPTION sits on a step that may have called
        functions first; its delta / raise is only observed when the step
        finishes, i.e. at the next own event of its frame (for an EXCEPTION
        that is the raise). Used for identical_prefix and to order the
        behavioral candidates of headline rule (a). A CONTROL whose A arm
        is empty and whose A Loc is the branch step is observed at that
        step's end too (D49). An EXIT is observed
        only when the run is over (+inf), so an EXCEPTION or CONTROL on the
        last step wins over it. Every other divergence uses its tkey A
        position."""
        a = tkey(d)[0]
        if a == INF:
            return a
        if d.kind is _K.EXIT:
            # the exit code exists only once the run is over: an EXCEPTION or CONTROL at the last
            # step (whose Loc EXIT shares) is observed first and is the cause
            return INF
        if d.kind is _K.VALUE:
            if (d.detail or {}).get("where", "delta") != "delta":
                return a
        elif d.kind is _K.CONTROL:
            # A's arm is empty (A's Loc is the branch step itself: ``return f(x)``
            # inside ``try`` that B leaves through its ``except``): the
            # difference only shows when that step ends, after the callees ran;
            # a CONTROL / EXCEPTION inside them is observed first (D49)
            # (the branch seq may be the callee's Call event: the step's frame is
            # the Loc's fid)
            bs = ((d.detail or {}).get("branch_seq") or {}).get("a")
            if bs != a or (d.detail or {}).get("a_lines") or d.a.fid is None:
                return a
            fr = self.t["a"].frames.get(d.a.fid)
            if fr is None:
                return a
            evs = fr.events
            i = bisect_right(evs, a, key=lambda e: e.seq)
            return evs[i].seq if i < len(evs) else max(a, fr.last_seq)
        elif d.kind is _K.OUTPUT:
            # an OUTPUT is observed when its differing text was written (the O event's
            # seq: ``print(f(x))`` writes after f ran); without one, at its step's end
            w = ((d.detail or {}).get("written") or {}).get("a")
            if isinstance(w, int) and w >= a:
                return w
        elif d.kind is not _K.EXCEPTION:
            return a
        ta = self.t["a"]
        ev = ta.events[a] if 0 <= a < len(ta.events) else None
        fr = ta.frames.get(ev.fid) if ev is not None else None
        if fr is None:
            return a
        evs = fr.events
        i = bisect_right(evs, a, key=lambda e: e.seq)
        return evs[i].seq if i < len(evs) else max(a, fr.last_seq)

    def __init__(self, ta: Trace, tb: Trace, comparator: Comparator, va: VarIndex, vb: VarIndex,
                 exit_a, exit_b, srcmap) -> None:
        from forkpoint.datatypes import AlignedOrder

        self.t = {"a": ta, "b": tb}
        self.v = {"a": va, "b": vb}
        self.cmp = comparator
        self.exit = {"a": exit_a if exit_a is not None else ta.exit_code,
                     "b": exit_b if exit_b is not None else tb.exit_code}
        self.srcmap = srcmap
        self.divs: list = []
        self.span: list = []  # per divergence: {"a": [lo, hi] | None, "b": ...}
        self.index = AlignmentIndex(len(ta.events), len(tb.events))
        self.order = AlignedOrder()
        self.matched = 0
        self.div_steps: set = set()  # A seqs of StepPairs that carry a divergence
        self.gap: list = []
        self.gap_ctx = None
        self.pending: dict = {}  # id(ctx) -> (ctx, [_Ctrl]) waiting for their rejoin StepPair
        self.callpairs: dict = {}  # id(child ctx) -> CallPair
        self.frame_ctx: dict = {}  # (fa, fb) -> the frame-body ctx (CallPair.child)
        self.iterpairs: dict = {}  # id(iteration ctx) -> IterPair
        self.iter_by_frame: dict = {}  # (fa, fb) -> [id(iteration ctx)] (pruned at the frame's end)
        self.pend_by_frame: dict = {}  # (fa, fb) -> {id(ctx): None} of ``pending`` (insertion order)
        self.args_differ: set = set()  # id(child ctx) whose CallPair had an args VALUE
        self.exc = {"a": None, "b": None}
        self.exc_divs: dict = {}  # (side, origin X seq) -> div id
        self.deferred: list = []  # (ctx, a propagations, b propagations) of one step, waiting for ``drain``
        self.deferred_keys: dict = {}  # (fa, fb) -> number of ``deferred`` entries of that frame
        self.exc_meta: dict = {}  # div id -> {"keys": [...], "skipped": {"a","b"}}
        self.partner: dict = {}  # (side, origin) -> (other side, origin) of the same matched raise
        self.origin_info: dict = {}  # (side, origin) -> ("pair", StepPair) | ("one", step, ctx, ctrl, anchor)
        self.ctrl_of_div: dict = {}  # div id -> _Ctrl
        self.branches = _Branches()
        self.names_cache: dict = {}
        self.du: dict = {}  # side -> cause.defuse.DefUse (taint by the statement's inputs)
        self.step_seqs: dict = {}  # (side, fid) -> [step seqs]
        self.r_beh = _Regions(lambda d: d.kind in _OPENER_KINDS)
        self.r_val = _Regions(lambda d: d.kind is _K.VALUE and not d.downstream)

    # ------------------------------------------------------------ basics
    def exc_table(self, side: str) -> _ExcTable:
        t = self.exc[side]
        if t is None:
            t = self.exc[side] = _ExcTable(self.t[side])
        return t

    def frame_step_seqs(self, side: str, fid: int) -> list:
        key = (side, fid)
        s = self.step_seqs.get(key)
        if s is None:
            from forkpoint.tracefile.model import Step

            fr = self.t[side].frames.get(fid)
            s = [it.seq for it in fr.items if type(it) is Step] if fr is not None else []
            self.step_seqs[key] = s
        return s

    def last_step_before(self, side: str, fid: int, seq: int) -> Optional[int]:
        s = self.frame_step_seqs(side, fid)
        i = bisect_left(s, seq) - 1
        return s[i] if i >= 0 else None

    def add_div(self, d: Divergence, ctx=None, extra=None) -> int:
        d.id = len(self.divs)
        self.divs.append(d)
        self.span.append({"a": None, "b": None})
        self.r_beh.on_div(d.id, d, ctx, extra)
        self.r_val.on_div(d.id, d, ctx, extra)
        return d.id

    def extend(self, did: int, side: str, lo: Optional[int], hi: Optional[int] = None) -> None:
        if lo is None:
            return
        hi = lo if hi is None else hi
        cur = self.span[did][side]
        if cur is None:
            self.span[did][side] = [lo, hi]
        else:
            cur[0] = min(cur[0], lo)
            cur[1] = max(cur[1], hi)

    def loc(self, side: str, seq: Optional[int], ctx=None) -> Optional[Loc]:
        if seq is None:
            return None
        return loc_of(self.t[side], seq, ctx, side)

    def call_loc(self, side: str, call, ctx=None) -> Loc:
        """Loc of a Call: its call site; for a root Call (no caller) the
        callee's def line."""
        t = self.t[side]
        if call.parent:
            return loc_of(t, call.seq, ctx, side)
        code = t.code_of(call.fid)
        return Loc(seq=call.seq, fid=call.fid, file=code.file, line=code.first,
                   ei=t.frame_ei(call.fid), qual=code.qual)

    def frame_ctx_of(self, ctx):
        return self.frame_ctx.get((ctx.fa, ctx.fb), ctx)

    def differs_before(self, fa: int, fb: int, seq_a: int, seq_b: int) -> bool:
        """Taint by inputs: some unmasked local of the frame pair differs just
        before the given events."""
        key = (fa, fb)
        names = self.names_cache.get(key)
        if names is None:
            seen = dict.fromkeys(self.v["a"].names(fa))
            seen.update(dict.fromkeys(self.v["b"].names(fb)))
            names = [n for n in seen if not self.cmp.ignored(n)]
            self.names_cache[key] = names
        va, vb, eq = self.v["a"], self.v["b"], self.cmp.equal
        git = self.git_names
        for n in names:
            x, y = va.value_at(fa, n, seq_a), vb.value_at(fb, n, seq_b)
            if not eq(x, y) and not (git and (x is None or y is None)):
                return True
        return False

    @property
    def git_names(self) -> bool:
        """git mode: a local bound in one revision only (a renamed, inlined or
        new variable) is code, not a differing input, for taint."""
        sm = self.srcmap
        return sm is not None and not getattr(sm, "is_identity", False)

    def defuse(self, side: str):
        du = self.du.get(side)
        if du is None:
            from forkpoint.cause.defuse import DefUse

            du = self.du[side] = DefUse(self.t[side].source_text)
        return du

    def step_calls(self, side: str, st) -> bool:
        """The step called a recorded function (a child Call of its frame
        before the frame's next own event; bounded scan)."""
        from forkpoint.tracefile.model import Call

        evs = self.t[side].events
        fid = st.fid
        for i in range(st.seq + 1, min(len(evs), st.seq + 64)):
            e = evs[i]
            if type(e) is Call:
                if e.parent == fid:
                    return True
                continue
            if e.fid == fid:
                return False
        return False

    def inputs_differ(self, sa, sb, fa: int, fb: int, vars_: list) -> bool:
        """Taint of a where='delta' VALUE: one of the step's INPUTS differs
        just before it -- a name its statement reads or mutates (DefUse) or
        a differing variable that already differed. A step that called
        recorded functions (they may read any state) or whose source is
        unknown falls back to the frame-local rule (``differs_before``)."""
        if self.step_calls("a", sa) or self.step_calls("b", sb):
            return self.differs_before(fa, fb, sa.seq, sb.seq)
        names = set()
        for side, st in (("a", sa), ("b", sb)):
            t = self.t[side]
            info = self.defuse(side).at(t.code_of(st.fid).file, st.line)
            if info.node is None:
                return self.differs_before(fa, fb, sa.seq, sb.seq)
            names |= info.uses | info.mutates
        for v in vars_:
            names.add(v.name.split(".", 1)[0])
        va, vb, eq, ign = self.v["a"], self.v["b"], self.cmp.equal, self.cmp.ignored
        git = self.git_names
        for n in sorted(names):
            if ign(n):
                continue
            x, y = va.value_at(fa, n, sa.seq), vb.value_at(fb, n, sb.seq)
            if not eq(x, y) and not (git and (x is None or y is None)):
                return True
        return False

    # ------------------------------------------------------------ driver
    def run(self, pairs) -> ClassifyResult:
        from forkpoint.datatypes import (CallPair, ExtraIteration, FrameEnd, IterPair, StepPair, Unmatched)

        for p in pairs:
            tp = type(p)
            if self.deferred:  # where the stream is now: entering a callee / back in the caller
                self.drain(p.child if tp is CallPair else p.ctx.parent if tp is FrameEnd else p.ctx)
            if tp is Unmatched:
                if self.gap and p.ctx is not self.gap_ctx:
                    self.flush()
                self.on_unmatched(p)
                continue
            if self.gap:
                self.flush()
            if tp is StepPair:
                self.on_step(p)
            elif tp is CallPair:
                self.on_call(p)
            elif tp is FrameEnd:
                self.on_frame_end(p)
            elif tp is IterPair:
                k = id(p.ctx)
                if k not in self.iterpairs:
                    self.iter_by_frame.setdefault((p.ctx.fa, p.ctx.fb), []).append(k)
                self.iterpairs[k] = p
            elif tp is ExtraIteration:
                self.on_extra_iter(p)
            # LoopPair / LoopEnd carry nothing to classify
        if self.gap:
            self.flush()
        self.drain(None)
        for _ctx, recs in list(self.pending.values()):
            for rec in recs:
                self.finish_ctrl(rec, None)
        self.pending.clear()
        self.pend_by_frame.clear()
        return self.finish()

    # ------------------------------------------------------------ StepPair
    def on_step(self, p) -> None:
        sa, sb = p.a, p.b
        self.index.add(sa.seq, sb.seq, is_step=True)
        self.order.append(sa.seq, sb.seq)
        self.matched += 1
        divergent = absorb = False
        extras = sa.extras or sb.extras
        if extras:
            xa, xb = _raises(sa), _raises(sb)
            if xa or xb:
                divergent, absorb = self.step_exceptions(p, xa, xb)
        da, db = sa.delta, sb.delta
        ends = self.stmt_ends(sa, sb)
        if ends is not None:
            # git: an edited statement that one revision writes over several lines (a call
            # re-wrapped by a formatter): its effect is complete only after the continuation
            # steps that follow the matched one, so compare the values after them
            vars_ = self.stmt_value_diffs(sa, sb, p.ctx, ends)
            if vars_:
                divergent = True
                if not absorb:
                    self.value_div("delta", vars_, sa.seq, sb.seq, p.ctx,
                                   self.inputs_differ(sa, sb, p.ctx.fa, p.ctx.fb, vars_))
            da = db = None
        if da is not db and (da or db) and da != db:
            names = self.cmp.diff_deltas(da, db)
            if names:
                fa, fb = p.ctx.fa, p.ctx.fb
                va, vb = self.v["a"], self.v["b"]
                vars_ = []
                for n in names:
                    x, y = da.get(n, _MISSING), db.get(n, _MISSING)
                    if x is _MISSING or y is _MISSING:
                        # one side's step did not record the name: compare the values after the step
                        # (re-binding an identical value is not recorded as a change)
                        x = va.value_after(fa, n, sa.seq)
                        y = vb.value_after(fb, n, sb.seq)
                        if self.cmp.equal(x, y):
                            continue
                    vars_.append(VarDiff(n, x, y, _attr_path(n, x, y)))
                if vars_:
                    divergent = True
                    if not absorb:
                        self.value_div("delta", vars_, sa.seq, sb.seq, p.ctx,
                                       self.inputs_differ(sa, sb, fa, fb, vars_))
        if extras:
            ya, yb = _yields(sa), _yields(sb)
            if ya or yb:
                for i in range(max(len(ya), len(yb))):
                    x = ya[i].value if i < len(ya) else None
                    y = yb[i].value if i < len(yb) else None
                    if not self.cmp.equal(x, y):
                        divergent = True
                        ds = self.differs_before(p.ctx.fa, p.ctx.fb, sa.seq, sb.seq) or \
                            id(self.frame_ctx_of(p.ctx)) in self.args_differ
                        self.value_div("yield", [VarDiff("yield", x, y)], sa.seq, sb.seq, p.ctx, ds)
                        break
        if divergent:
            self.div_steps.add(sa.seq)
        else:
            self.r_beh.on_equal_step(p)
            self.r_val.on_equal_step(p)
        if self.pending:
            ent = self.pending.pop(id(p.ctx), None)
            if ent is not None:
                fk = self.pend_by_frame.get((p.ctx.fa, p.ctx.fb))
                if fk is not None:
                    fk.pop(id(p.ctx), None)
                for rec in ent[1]:
                    self.finish_ctrl(rec, p)

    def value_div(self, where: str, vars_: list, seq_a, seq_b, ctx, downstream: bool) -> int:
        for v in vars_:
            v.downstream = downstream
        la, lb = self.loc("a", seq_a, ctx), self.loc("b", seq_b, ctx)
        group = f"{la.file}:{la.line}" if la is not None else ""
        d = Divergence(0, _K.VALUE, la, lb, "both", vars_, None, group, downstream, {"where": where})
        did = self.add_div(d, ctx)
        self.extend(did, "a", seq_a)
        self.extend(did, "b", seq_b)
        return did

    # ------------------------------------------------------------ exceptions
    def exc_div(self, key: tuple, ctx) -> int:
        """Get or create the EXCEPTION divergence of exception ``key`` =
        (side, origin X seq); the partner raise (same matched step, other
        side) shares it."""
        did = self.exc_divs.get(key)
        if did is not None:
            return did
        pk = self.partner.get(key)
        if pk is not None and pk in self.exc_divs:
            did = self.exc_divs[pk]
            self.exc_divs[key] = did
            self.exc_meta[did]["keys"].append(key)
            return did
        d = Divergence(0, _K.EXCEPTION, None, None, "both", [], None, "", False, {})
        did = self.add_div(d, ctx)
        self.exc_divs[key] = did
        keys = [key]
        if pk is not None:
            self.exc_divs[pk] = did
            keys.append(pk)
        self.exc_meta[did] = {"keys": keys, "skipped": {"a": 0, "b": 0}}
        return did

    def exc_type(self, key: tuple) -> str:
        return self.t[key[0]].events[key[1]].exc_type

    def step_exceptions(self, p, xa: list, xb: list) -> tuple:
        """Origin / propagation X events in a matched step pair's extras.
        Returns (divergent, absorb_delta)."""
        ea, eb = self.exc_table("a"), self.exc_table("b")
        oa = [x for x in xa if ea.is_origin(x)]
        ob = [x for x in xb if eb.is_origin(x)]
        for x in oa:
            self.origin_info[("a", x.seq)] = ("pair", p)
        for x in ob:
            self.origin_info[("b", x.seq)] = ("pair", p)
        divergent = absorb = False
        for i in range(max(len(oa), len(ob))):
            x = oa[i] if i < len(oa) else None
            y = ob[i] if i < len(ob) else None
            if x is not None and y is not None:
                self.partner[("a", x.seq)] = ("b", y.seq)
                self.partner[("b", y.seq)] = ("a", x.seq)
                if x.exc_type == y.exc_type and self.cmp.equal_text(x.msg, y.msg):
                    continue
                divergent = absorb = True
                if x.exc_type in BENIGN_EXCEPTIONS and y.exc_type in BENIGN_EXCEPTIONS:
                    continue
                did = self.exc_div(("a", x.seq), p.ctx)
                self.exc_div(("b", y.seq), p.ctx)
                self.extend(did, "a", p.a.seq)
                self.extend(did, "b", p.b.seq)
            else:
                side, z = ("a", x) if x is not None else ("b", y)
                divergent = absorb = True
                if z.exc_type in BENIGN_EXCEPTIONS:
                    continue
                did = self.exc_div((side, z.seq), p.ctx)
                self.extend(did, side, (p.a if side == "a" else p.b).seq)
        pa = [(ea.origin.get(x.seq, x.seq), x.seq) for x in xa if not ea.is_origin(x)]
        pb = [(eb.origin.get(x.seq, x.seq), x.seq) for x in xb if not eb.is_origin(x)]
        if pa or pb:
            # A propagation X sits in the extras of the caller's step, which the call-tree ordered
            # stream emits BEFORE the callee's body (where the origin raise is). The origin raises
            # are paired (``self.partner``) only when the stream reaches them, so the decision
            # "same exception on both sides" is deferred until the stream is back in this frame
            # (``drain``); the EXCEPTION, if any, is then created at its origin, in time order.
            # Provisionally (for this step's divergent/absorb flags) two propagations are the same
            # exception when their origin raises have the same type and message.
            ta, tb = self.t["a"], self.t["b"]
            left = [(ta.events[o].exc_type, ta.events[o].msg) for o, _ in pa]
            for o, _ in pb:
                xb_ = tb.events[o]
                for i, (typ, msg) in enumerate(left):
                    if typ == xb_.exc_type and self.cmp.equal_text(msg, xb_.msg):
                        del left[i]
                        break
                else:
                    left.append(None)
            if left:
                divergent = absorb = True
            self.deferred.append((p.ctx, pa, pb))
            fk = (p.ctx.fa, p.ctx.fb)
            self.deferred_keys[fk] = self.deferred_keys.get(fk, 0) + 1
        return divergent, absorb

    def resolve_propagation(self, ctx, pa: list, pb: list) -> None:
        """Attach the propagation X events of one matched step (deferred by
        ``step_exceptions``) to their EXCEPTION, except those whose origin
        raise is paired with an origin propagating through the same step on
        the other side (the same exception on both sides)."""
        used: set = set()
        origins_b = {o for o, _ in pb}
        for o, xs in pa:
            pk = self.partner.get(("a", o))
            if pk is not None and pk[1] in origins_b and pk[1] not in used:
                used.add(pk[1])
                if ("a", o) in self.exc_divs:  # the paired raises differ: attach the propagation
                    self.extend(self.exc_divs[("a", o)], "a", xs)
                continue
            if self.exc_type(("a", o)) not in BENIGN_EXCEPTIONS:
                self.extend(self.exc_div(("a", o), ctx), "a", xs)
        for o, xs in pb:
            if o in used:
                if ("b", o) in self.exc_divs:
                    self.extend(self.exc_divs[("b", o)], "b", xs)
                continue
            if self.exc_type(("b", o)) not in BENIGN_EXCEPTIONS:
                self.extend(self.exc_div(("b", o), ctx), "b", xs)

    def drain(self, ctx) -> None:
        """Resolve deferred propagations whose frame is not a strict ancestor
        of ``ctx`` (None: all).

        The stream is pre-order and every drain resolves what is not an
        ancestor any more, so the kept entries always lie on the path from
        the root to the current position, outermost first. Hence: walk up
        from ``ctx`` to the nearest frame that has a deferred entry, keep the
        entries up to that frame's last one and resolve the rest (in list
        order). The walk stops at the first deferred frame, so it is short
        (a per-entry walk to the root made deep unwinds cubic)."""
        dq = self.deferred
        if ctx is None:
            self.deferred = []
            self.deferred_keys = {}
            for ent in dq:
                self.resolve_propagation(*ent)
            return
        own = (ctx.fa, ctx.fb)
        keys = self.deferred_keys
        found = None
        c = ctx.parent
        while c is not None:
            k = (c.fa, c.fb)
            if k != own and k in keys:
                found = k
                break
            c = c.parent
        cut = 0
        if found is not None:
            for i in range(len(dq) - 1, -1, -1):
                e = dq[i][0]
                if (e.fa, e.fb) == found:
                    cut = i + 1
                    break
        if cut == len(dq):
            return
        self.deferred = dq[:cut]
        for ent in dq[cut:]:
            fk = (ent[0].fa, ent[0].fb)
            n = keys[fk] - 1
            if n:
                keys[fk] = n
            else:
                del keys[fk]
        for ent in dq[cut:]:
            self.resolve_propagation(*ent)

    # ------------------------------------------------------------ CallPair / FrameEnd
    def on_call(self, p) -> None:
        self.index.add(p.a.seq, p.b.seq)
        self.callpairs[id(p.child)] = p
        self.frame_ctx[(p.child.fa, p.child.fb)] = p.child
        aa, ab = p.a.args, p.b.args
        if aa is ab or aa == ab:
            return
        names = self.cmp.diff_deltas(aa, ab)
        if not names:
            return
        ca, cb = p.a.parent, p.b.parent
        ds = False
        if ca and cb:
            sa = self.last_step_before("a", ca, p.a.seq)
            sb = self.last_step_before("b", cb, p.b.seq)
            ds = self.differs_before(ca, cb, p.a.seq if sa is None else sa, p.b.seq if sb is None else sb)
        vars_ = [VarDiff(n, aa.get(n), ab.get(n), _attr_path(n, aa.get(n), ab.get(n)), ds) for n in names]
        self.args_differ.add(id(p.child))
        la, lb = self.call_loc("a", p.a, p.ctx), self.call_loc("b", p.b, p.ctx)
        d = Divergence(0, _K.VALUE, la, lb, "both", vars_, None, f"{la.file}:{la.line}", ds, {"where": "args"})
        did = self.add_div(d, p.ctx)
        self.extend(did, "a", p.a.seq)
        self.extend(did, "b", p.b.seq)

    def on_frame_end(self, p) -> None:
        from forkpoint.tracefile.model import Return, Unwind

        self.index.add_pair(p)
        ea, eb = p.a.end, p.b.end
        ctx = p.ctx
        if type(ea) is Return and type(eb) is Return:
            if not self.cmp.equal(ea.value, eb.value):
                fa, fb = ctx.fa, ctx.fb
                sa = self.last_step_before("a", fa, ea.seq)
                sb = self.last_step_before("b", fb, eb.seq)
                ds = id(ctx) in self.args_differ or (
                    sa is not None and sb is not None and self.differs_before(fa, fb, sa, sb))
                self.value_div("return", [VarDiff("return", ea.value, eb.value)], ea.seq, eb.seq, ctx, ds)
        elif type(ea) is Unwind or type(eb) is Unwind:
            for side, e, o in (("a", ea, eb), ("b", eb, ea)):
                if type(e) is Unwind and type(o) is not Unwind:
                    org = self.exc_table(side).uorigin.get(e.seq)
                    if org is not None and self.exc_type((side, org)) not in BENIGN_EXCEPTIONS:
                        self.extend(self.exc_div((side, org), ctx), side, e.seq)
        fkey = (ctx.fa, ctx.fb)
        # the frame body (and its iteration bodies) is over: no rejoin any more.
        # Both maps are indexed by frame, so a frame end costs O(its own entries)
        # (scanning every entry made a loop calling a function quadratic).
        fk = self.pend_by_frame.pop(fkey, None)
        if fk:
            for k in list(fk):
                ent = self.pending.pop(k, None)
                if ent is not None:
                    for rec in ent[1]:
                        self.finish_ctrl(rec, None)
        self.callpairs.pop(id(ctx), None)
        self.args_differ.discard(id(ctx))
        self.frame_ctx.pop(fkey, None)
        ks = self.iter_by_frame.pop(fkey, None)
        if ks:
            for k in ks:
                self.iterpairs.pop(k, None)

    # ------------------------------------------------------------ one-sided items
    def on_unmatched(self, u) -> None:
        from forkpoint.datatypes import iter_tree_steps
        from forkpoint.tracefile.model import Step

        it = u.item
        app = self.order.append
        if type(it) is Step:
            steps = (it,)
        else:
            steps = iter_tree_steps([it], self.t[u.side], into_calls=True)
        if u.side == "a":
            for st in steps:
                app(st.seq, None)
        else:
            for st in steps:
                app(None, st.seq)
        self.gap.append(u)
        self.gap_ctx = u.ctx

    def scan_origins(self, side: str, items: list, ctx, ctrl, anchor) -> list:
        """Record the origin raises of one-sided items; create an EXCEPTION
        for each (non-benign) raise that escapes the ctx's frame. Returns
        the one-sided raises as [{"side","type","msg","seq"}]."""
        from forkpoint.datatypes import iter_tree_steps
        from forkpoint.tracefile.model import Unwind

        t = self.t[side]
        et = self.exc_table(side)
        out = []
        fid = ctx.fa if side == "a" else ctx.fb
        for st in iter_tree_steps(items, t, into_calls=True):
            if not st.extras:
                continue
            for x in _raises(st):
                if not et.is_origin(x):
                    continue
                key = (side, x.seq)
                self.origin_info[key] = ("one", st, ctx, ctrl, anchor)
                out.append({"side": side, "type": x.exc_type, "msg": x.msg, "seq": x.seq})
                if x.exc_type in BENIGN_EXCEPTIONS:
                    continue
                fr = t.frames.get(fid) if fid else None
                if fr is None:  # root ctx: the raise must escape its root frame
                    fr = t.frames.get(st.fid)
                    while fr is not None and fr.parent:
                        fr = t.frames.get(fr.parent)
                escapes = fr is not None and type(fr.end) is Unwind and et.uorigin.get(fr.end.seq) == x.seq
                if escapes:
                    self.extend(self.exc_div(key, ctx), side, st.seq)
        return out

    def flush(self) -> None:
        from forkpoint.datatypes import LoopNode, subtree_size
        from forkpoint.tracefile.model import Call, Step, Unwind

        items, ctx = self.gap, self.gap_ctx
        self.gap = []
        self.gap_ctx = None
        anchor = items[0].anchor
        by = {"a": [u.item for u in items if u.side == "a"], "b": [u.item for u in items if u.side == "b"]}
        root = not ctx.fa and not ctx.fb
        # ---- exception gap: one side is empty because its frame was left by an exception
        if not root and (not by["a"] or not by["b"]):
            s = "a" if by["a"] else "b"
            e = _other(s)
            fid_e = ctx.fa if e == "a" else ctx.fb
            fr = self.t[e].frames.get(fid_e)
            if fr is not None and type(fr.end) is Unwind:
                anc = anchor[0 if e == "a" else 1] if anchor is not None else None
                steps = self.frame_step_seqs(e, fid_e)
                org = self.exc_table(e).uorigin.get(fr.end.seq)
                if org is not None and (not steps or (anc is not None and steps[-1] <= anc)):
                    self.scan_origins(s, by[s], ctx, None, anchor)
                    if self.exc_type((e, org)) in BENIGN_EXCEPTIONS:
                        return
                    did = self.exc_div((e, org), ctx)
                    self.exc_meta[did]["skipped"][s] += sum(subtree_size(it, self.t[s])[0] for it in by[s])
                    for it in by[s]:
                        sp = _item_span(self.t[s], it)
                        if sp:
                            self.extend(did, s, *sp)
                    return
        # ---- CONTROL (created first: it is the cause of everything else in the gap)
        ctrl = None
        co = self.code_only(by, ctx)
        if not root and any(type(u.item) is Step or (isinstance(u.item, LoopNode) and _own_steps(u.item))
                            for u in items) and not co:
            ctrl = self.control(by, ctx, anchor)
        raises = []
        for side in ("a", "b"):
            if by[side]:
                raises.extend(self.scan_origins(side, by[side], ctx, ctrl, anchor))
        if ctrl is not None and raises:
            raises.sort(key=lambda r: (r["side"], r["seq"]))
            self.divs[ctrl.did].detail["raises"] = raises[:MAX_RAISES]
        for u in items:
            if type(u.item) is Call:
                self.call_div(u, ctx, anchor, ctrl, co)
            elif isinstance(u.item, LoopNode):
                self.loop_div(u, ctx, anchor, ctrl, co)

    def absent_loc(self, did: int, side: str, ctx, anchor, ctrl) -> Optional[Loc]:
        """Loc of the side that lacks a one-sided item: inside a CONTROL gap
        the CONTROL's Loc of that side (filled when the CONTROL is
        finalized), else loc_of(anchor seq), else the ctx's opening item."""
        if ctrl is not None:
            ctrl.deps.append((did, side))
            return None
        if anchor is not None:
            return self.loc(side, anchor[0 if side == "a" else 1], ctx)
        return self.opening_loc(side, ctx)

    def opening_loc(self, side: str, ctx) -> Optional[Loc]:
        if ctx.loops:
            ip = self.iterpairs.get(id(ctx))
            if ip is not None:
                itn = ip.a if side == "a" else ip.b
                if itn.header_step is not None:
                    return self.loc(side, itn.header_step.seq, ctx)
        cp = self.callpairs.get(id(self.frame_ctx_of(ctx)))
        if cp is not None:
            return self.call_loc(side, cp.a if side == "a" else cp.b, cp.ctx)
        return None

    def changed_line(self, side: str, file: str, line: int) -> bool:
        """git / renamed-file mode: the line exists in one revision only or
        was edited (srcmap ``is_changed``)."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False) or not line:
            return False
        try:
            return bool(sm.is_changed(file, side, line))
        except Exception:  # noqa: BLE001
            return False

    def call_div(self, u, ctx, anchor, ctrl, code_gap: bool = False) -> None:
        from forkpoint.datatypes import subtree_size

        side, call = u.side, u.item
        t = self.t[side]
        code = t.code_of(call.fid)
        steps, calls = subtree_size(call, t)
        here = self.call_loc(side, call, ctx)
        kind = _K.EXTRA_CALL if side == "b" else _K.MISSING_CALL
        d = Divergence(0, kind, None, None, side, [], None, f"{here.file}:{here.line}", False,
                       {"qual": code.qual, "file": code.file, "callsite": call.line, "steps": steps, "calls": calls})
        parent = t.frames.get(call.parent)
        if code_gap or (parent is not None and self.changed_line(side, parent.code.file, call.line)):
            # git: the call site exists in one revision only / was edited (an added import, a call to a
            # renamed or moved function): a code difference, not behaviour by itself (D47)
            d.detail["code_only"] = True
        did = self.add_div(d, ctx)
        other = self.absent_loc(did, _other(side), ctx, anchor, ctrl)
        d.a, d.b = (here, other) if side == "a" else (other, here)
        sp = _item_span(t, call)
        if sp:
            self.extend(did, side, *sp)

    @staticmethod
    def iter_ctx(ctx, side: str, header: int, index: int) -> AlignCtx:
        """ctx of a one-sided iteration (for its Loc.ei loop suffix)."""
        ent = (header, index, header, 0) if side == "a" else (header, 0, header, index)
        return AlignCtx(ctx.fa, ctx.fb, ctx.loops + (ent,), ctx.parent, ctx.depth)

    def loop_div(self, u, ctx, anchor, ctrl, code_gap: bool = False) -> None:
        from forkpoint.datatypes import subtree_size

        side, node = u.side, u.item
        real = [itn for itn in node.iterations if not itn.exit_check]
        if not real:
            return
        first = real[0]
        hs = first.header_step
        seq = hs.seq if hs is not None else first.first_seq
        here = self.loc(side, seq, self.iter_ctx(ctx, side, node.loop.header, first.index))
        d = Divergence(0, _K.EXTRA_ITERATION, None, None, side, [], None, f"{here.file}:{node.loop.header}", False,
                       {"header": node.loop.header, "index": first.index, "header_value": header_display(hs, first.header_value),
                        "count": len(real), "steps": subtree_size(node, self.t[side])[0]})
        if code_gap or self.changed_line(side, here.file, node.loop.header):
            d.detail["code_only"] = True  # git: a loop that exists in one revision only (D47)
        did = self.add_div(d, ctx)
        other = self.absent_loc(did, _other(side), ctx, anchor, ctrl)
        d.a, d.b = (here, other) if side == "a" else (other, here)
        sp = _item_span(self.t[side], node)
        if sp:
            self.extend(did, side, *sp)

    def on_extra_iter(self, p) -> None:
        from forkpoint.datatypes import iter_tree_steps, subtree_size

        side, itn = p.side, p.iteration
        t = self.t[side]
        app = self.order.append
        for st in iter_tree_steps([itn], t, into_calls=True):
            if side == "a":
                app(st.seq, None)
            else:
                app(None, st.seq)
        anchor = p.anchor
        if itn.exit_check:  # not reported (a final header evaluation)
            self.scan_origins(side, [itn], p.ctx, None, anchor)
            return
        hs = itn.header_step
        seq = hs.seq if hs is not None else itn.first_seq
        hdr = p.loop.loop.header
        here = self.loc(side, seq, self.iter_ctx(p.ctx, side, hdr, itn.index))
        o = _other(side)
        other = self.loc(o, anchor[0 if o == "a" else 1], p.ctx) if anchor is not None else None
        d = Divergence(0, _K.EXTRA_ITERATION, None, None, side, [], None, f"{here.file}:{hdr}", False,
                       {"header": hdr, "index": itn.index, "header_value": header_display(hs, itn.header_value),
                        "steps": subtree_size(itn, t)[0]})
        d.a, d.b = (here, other) if side == "a" else (other, here)
        hb = p.other.loop.header
        extra = (hdr, 0, hb, 0) if side == "a" else (hb, 0, hdr, 0)
        did = self.add_div(d, p.ctx, extra)
        sp = _item_span(t, itn)
        if sp:
            self.extend(did, side, *sp)
        self.scan_origins(side, [itn], p.ctx, None, anchor)

    # ------------------------------------------------------------ CONTROL
    # ------------------------------------------------------- git mode: code-only gaps
    def code_new(self, side: str, step) -> bool:
        """git mode: ``step`` runs a line that exists on its side only (added,
        removed, moved or edited beyond modified-line pairing: an ``Lnew``
        key). Always False with the identity SrcMap (run/flaky/diff)."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return False
        try:
            key = sm.line_key(side, self.t[side].code_of(step.fid).file, step.line)
        except AttributeError:
            return False
        return isinstance(key, tuple) and bool(key) and key[0] == "Lnew"

    def code_moved(self, side: str, step) -> bool:
        """git mode: the step runs a line of a moved block (a function moved
        within its file: at module level its ``def`` now runs in another
        order). Such a step in a gap is code, not a branch."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return False
        try:
            return bool(sm.is_moved(self.t[side].code_of(step.fid).file, side, step.line))
        except AttributeError:
            return False

    def ran_elsewhere(self, side: str, step, ctx) -> bool:
        """git mode: the step's line is a moved-block line or an unchanged
        line that the other run also executed in the matched frame (at
        another position): with moved code, the same statements run in
        another order."""
        if ctx is None:
            return False
        sm = self.srcmap
        o = _other(side)
        ofid = ctx.fb if side == "a" else ctx.fa
        if not ofid:
            return False
        t, ot = self.t[side], self.t[o]
        f = t.code_of(step.fid).file
        if sm.is_changed(f, side, step.line):
            return False
        other_line = sm.a_to_b(f, step.line) if side == "a" else sm.b_to_a(f, step.line)
        if other_line is None:
            return False
        evs = ot.events
        return any(evs[q].line == other_line for q in self.frame_step_seqs(o, ofid))

    def _def_in_reordered_file(self, side: str, step) -> bool:
        """git mode: a ``def`` / ``class`` / decorator line of a file with a
        moved block. When two functions swap places either one may be the
        "moved" block for the line diff, while the aligner can pair the
        other: the unchanged one's ``def`` then runs at another position."""
        t = self.t[side]
        f = t.code_of(step.fid).file
        if not self.srcmap.has_moves(f, side):
            return False
        text = (self.srcmap.text(f, side, step.line) or "").lstrip()
        return text.startswith(("def ", "async def ", "class ", "@"))

    def code_only(self, by: dict, ctx=None) -> bool:
        """True when a gap is explained by the code alone: every unmatched
        step (also inside unmatched loops) and every unmatched call's call
        site runs a line that exists in one revision only. Such a gap is a
        CODE difference (a docstring, a moved function, a renamed local, an
        added statement), not a branch taken differently: no CONTROL is
        emitted; behavioural effects show up as later VALUE / EXTRA_CALL /
        EXCEPTION divergences whose chains end at the CODE origin."""
        from forkpoint.datatypes import LoopNode
        from forkpoint.tracefile.model import Call, Step

        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return False
        if self.hunk_gap(by) or self.reorder_gap(by):
            return True
        moved = any(type(it) is Step and (self.code_moved(side, it) or self._def_in_reordered_file(side, it))
                    for side in ("a", "b") for it in by[side])
        for side in ("a", "b"):
            t = self.t[side]
            cont = None  # lazily: the side's gap steps continue a re-wrapped statement
            for it in by[side]:
                if type(it) is Step:
                    if not self.code_new(side, it) and not self.code_moved(side, it) \
                            and not (moved and self.ran_elsewhere(side, it, ctx)):
                        if cont is None:
                            cont = self.code_cont(side, [
                                x for x in by[side] if type(x) is Step and not self.code_new(side, x)
                                and not self.code_moved(side, x)])
                        if not cont:
                            return False
                elif type(it) is Call:
                    parent = t.frames.get(it.parent)
                    if parent is None:
                        return False
                    # an added line, or an edited one (``Lmod``: ``from a import f`` -> ``from b
                    # import f`` imports another module, a call to a renamed helper)
                    if not self.changed_line(side, parent.code.file, it.line):
                        return False
                elif isinstance(it, LoopNode):
                    own = _own_steps(it)
                    if not own or not all(self.code_new(side, st) for st in own):
                        return False
                else:
                    return False
        return True

    def reorder_gap(self, by: dict) -> bool:
        """git mode: a two-sided gap whose steps run the SAME lines in another
        order, at least one of them from a moved block (functions moved
        within their module: their ``def`` statements run in the new order).
        Code that was reordered, not a branch taken differently."""
        from forkpoint.tracefile.model import Step

        if not by["a"] or not by["b"]:
            return False
        sm = self.srcmap
        keys = {}
        moved = False
        for side in ("a", "b"):
            t = self.t[side]
            ks = []
            for it in by[side]:
                if type(it) is not Step:
                    return False
                f = t.code_of(it.fid).file
                ks.append((sm.canon(side, f), sm.line_key(side, f, it.line)))
                moved = moved or self.code_moved(side, it)
            keys[side] = sorted(ks, key=repr)
        return moved and keys["a"] == keys["b"]

    def hunk_gap(self, by: dict) -> bool:
        """git: a two-sided gap that runs exactly one change hunk on each
        side, the SAME hunk of the diff (a loop rewritten as a comprehension,
        a statement split in two, a renamed local): every unmatched step
        (loops expanded) and call site of each side is on a changed line of
        one frame, the side's changed lines form one contiguous range, and
        the unchanged lines just before the two ranges correspond. Code that
        was rewritten, not a branch taken differently (D47)."""
        from forkpoint.datatypes import LoopNode
        from forkpoint.tracefile.model import Call, Step

        if not by["a"] or not by["b"]:
            return False
        sm = self.srcmap
        prev = {}
        file = None
        for side in ("a", "b"):
            t = self.t[side]
            lines = set()
            fid = None
            for it in by[side]:
                if type(it) is Step:
                    steps = [it]
                elif isinstance(it, LoopNode):
                    steps = _own_steps(it)
                elif type(it) is Call:
                    steps = []
                    if fid is not None and it.parent != fid:
                        return False
                    fid = it.parent
                    lines.add(it.line)
                else:
                    return False
                for st in steps:
                    if fid is not None and st.fid != fid:
                        return False
                    fid = st.fid
                    lines.add(st.line)
            if fid is None or not lines:
                return False
            f = t.code_of(fid).file
            if file is not None and sm.canon(side, f) != file:
                return False
            file = sm.canon(side, f)
            lo, hi = min(lines), max(lines)
            if hi - lo > 200 or not all(sm.is_changed(f, side, ln) or _inert(sm.text(f, side, ln))
                                        for ln in range(lo, hi + 1)):
                return False
            p = lo - 1
            while p > 0 and (sm.is_changed(f, side, p) or _inert(sm.text(f, side, p))):
                p -= 1
            prev[side] = (f, p)
        (fa, pa), (_, pb) = prev["a"], prev["b"]
        if pa == 0 or pb == 0:
            return pa == pb == 0
        return sm.a_to_b(fa, pa) == pb

    def stmt_ends(self, sa, sb) -> Optional[tuple]:
        """git mode: (end seq A, end seq B) of a matched step pair on an edited
        line when at least one side's statement spans several lines and is
        continued by further steps of its frame (3.12+ reports a LINE event
        each time evaluation moves to another line of the statement); None
        when neither side continues (the steps' own deltas are compared)."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return None
        fa_ = self.t["a"].code_of(sa.fid).file
        fb_ = self.t["b"].code_of(sb.fid).file
        if not (sm.is_changed(fa_, "a", sa.line) or sm.is_changed(fb_, "b", sb.line)):
            return None
        ea, eb = self._stmt_end("a", sa, fa_), self._stmt_end("b", sb, fb_)
        if ea == sa.seq and eb == sb.seq:
            return None
        # the same number of continuation steps on both sides: they are matched pairwise
        # and compared one by one
        na = bisect_left(self.frame_step_seqs("a", sa.fid), ea) - bisect_left(self.frame_step_seqs("a", sa.fid), sa.seq)
        nb = bisect_left(self.frame_step_seqs("b", sb.fid), eb) - bisect_left(self.frame_step_seqs("b", sb.fid), sb.seq)
        if na == nb:
            return None
        return ea, eb

    def _stmt_end(self, side: str, st, file: str) -> int:
        t = self.t[side]
        span = self.branches.stmt_span(t.source_text(file), st.line)
        if span is None:
            return st.seq
        seqs = self.frame_step_seqs(side, st.fid)
        k = bisect_left(seqs, st.seq)
        end = st.seq
        k += 1
        while k < len(seqs):
            ln = t.events[seqs[k]].line
            if not (span[0] <= ln <= span[1]):
                break
            end = seqs[k]
            k += 1
        return end

    def stmt_value_diffs(self, sa, sb, ctx, ends: tuple) -> list:
        """VarDiffs of the names a (multi-line) statement changed, compared
        after its last continuation step on each side (``stmt_ends``)."""
        ea, eb = ends
        fa, fb = ctx.fa, ctx.fb
        names: set = set()
        for side, st, end in (("a", sa, ea), ("b", sb, eb)):
            t = self.t[side]
            seqs = self.frame_step_seqs(side, st.fid)
            k = bisect_left(seqs, st.seq)
            while k < len(seqs) and seqs[k] <= end:
                names.update((t.events[seqs[k]].delta or {}).keys())
                k += 1
        va, vb = self.v["a"], self.v["b"]
        out = []
        for n in sorted(names):
            if self.cmp.ignored(n):
                continue
            x = va.value_after(fa, n, ea)
            y = vb.value_after(fb, n, eb)
            if not self.cmp.equal(x, y):
                out.append(VarDiff(n, x, y, _attr_path(n, x, y)))
        return out

    def code_cont(self, side: str, steps: list) -> bool:
        """git / renamed-file mode: one side's gap steps only re-visit lines of
        a statement whose text was edited, e.g. a call re-wrapped over
        several lines (``letter(sum(m) / len(m))`` -> ``letter(\n sum(m) /
        len(m)\n)``: 3.12+ reports a LINE event each time evaluation moves
        between its lines). True when every step is in one frame on a
        changed line (``Lnew`` or ``Lmod``) and the frame's own step just
        before or just after the gap is on a changed line of the SAME change
        hunk (every line in between is changed too) and either the gap's
        lines continue the neighbour's statement or they are statements of
        the neighbour's own block (straight-line code rewritten together). A
        gap that runs the edited body of a branch (``if x: y = f(2)``) is not
        one: the ``if`` header and its body are different blocks."""
        if not steps:
            return False
        sm = self.srcmap
        t = self.t[side]
        fid = steps[0].fid
        if any(st.fid != fid for st in steps):
            return False
        file = t.code_of(fid).file
        lines = {st.line for st in steps}
        if not all(sm.is_changed(file, side, ln) for ln in lines):
            return False
        seqs = self.frame_step_seqs(side, fid)
        first, last = min(st.seq for st in steps), max(st.seq for st in steps)
        text = t.source_text(file)
        for k in (bisect_left(seqs, first) - 1, bisect_right(seqs, last)):
            if 0 <= k < len(seqs):
                nl = t.events[seqs[k]].line
                lo, hi = min(min(lines), nl), max(max(lines), nl)
                if hi - lo <= 200 and all(sm.is_changed(file, side, ln) for ln in range(lo, hi + 1)):
                    # ... and the lines are one statement (its continuation lines), not an
                    # edited ``if`` and its edited body
                    span = self.branches.stmt_containing(text, nl)
                    if span is None or all(span[0] <= ln <= span[1] for ln in lines):
                        return True
                    # ... or straight-line statements of one block rewritten together
                    # (``xs = [...]; print(f(xs))`` -> ``print(f([...]))``)
                    if all(self.branches.same_suite(text, nl, ln) for ln in lines):
                        return True
        return False

    def new_branch(self, side: str, steps: list) -> Optional[int]:
        """git mode: index in ``steps`` (one side's gap steps) of the branch
        statement that exists on that side only and opens the gap: the last
        step of the gap's leading run of code-new steps whose statement is a
        branch with the next gap step inside one of its arms (an added early
        return, a new ``if``). None when the gap does not start that way."""
        t = self.t[side]
        best = None
        for i, st in enumerate(steps):
            if not self.code_new(side, st):
                break
            nxt = steps[i + 1] if i + 1 < len(steps) else None
            if nxt is None or nxt.fid != st.fid:
                continue
            file = t.code_of(st.fid).file
            taken = self.branches.arm(t.source_text(file), st.line, nxt.line)[0]
            if taken is not None and taken != "after":
                best = i
        return best

    def control(self, by: dict, ctx, anchor) -> _Ctrl:
        from forkpoint.datatypes import LoopNode, subtree_size
        from forkpoint.tracefile.model import Step

        first, lines, new_branch = {}, {}, {}
        for side in ("a", "b"):
            own = []
            for it in by[side]:
                if type(it) is Step:
                    own.append(it)
                elif isinstance(it, LoopNode):
                    own.extend(_own_steps(it))
            first[side] = own[0] if own else None
            lines[side] = [s.line for s in own[:MAX_GAP_LINES]]
            nb_ = self.new_branch(side, own) if by[_other(side)] else None
            if nb_ is not None:  # git mode: the gap opens at a branch statement this side alone has
                new_branch[side] = own[nb_]
                own = own[nb_ + 1:]
                first[side] = own[0] if own else None
                lines[side] = [s.line for s in own[:MAX_GAP_LINES]]
        ta, tb = self.t["a"], self.t["b"]
        at_start = anchor is None
        branch_seq = {"a": None, "b": None}
        bl = {"a": ("", 0), "b": ("", 0)}
        if not at_start:
            branch_seq = {"a": anchor[0], "b": anchor[1]}
            bl = {s: self.t[s].file_line(branch_seq[s]) for s in ("a", "b") if branch_seq[s] is not None}
            bl.setdefault("a", ("", 0))
            bl.setdefault("b", ("", 0))
            group = f"{bl['a'][0]}:{bl['a'][1]}"
        else:
            ip = self.iterpairs.get(id(ctx)) if ctx.loops else None
            if ip is not None and ip.a.header_step is not None and ip.b.header_step is not None:
                branch_seq = {"a": ip.a.header_step.seq, "b": ip.b.header_step.seq}
                bl = {s: self.t[s].file_line(branch_seq[s]) for s in ("a", "b")}
                group = f"{bl['a'][0]}:{bl['a'][1]}"
            else:
                cp = self.callpairs.get(id(self.frame_ctx_of(ctx)))
                if cp is not None:
                    branch_seq = {"a": cp.a.seq, "b": cp.b.seq}
                    bl = {"a": ta.file_line(cp.a.seq) if cp.a.parent else ("", 0),
                          "b": tb.file_line(cp.b.seq) if cp.b.parent else ("", 0)}
                code = ta.code_of(ctx.fa)
                group = f"{code.file}:{code.first}"
        if not at_start and not new_branch and bl["a"][1] and bl["b"][1]:
            # a gap inside a multi-line comprehension: its ``if`` filter is the branch point
            # (the anchor is just the last line evaluated before the element was kept/skipped)
            moved = {}
            for s_ in ("a", "b"):
                text = self.t[s_].source_text(bl[s_][0])
                if self.branches.is_branch(text, bl[s_][1]):
                    break
                fl = self.branches.comp_filter(text, [bl[s_][1]] + lines[s_][:3])
                if fl is None:
                    break
                moved[s_] = (bl[s_][0], fl)
            else:
                bl = moved
                group = f"{bl['a'][0]}:{bl['a'][1]}"
                # the branch step: the latest step on the filter line at or before the anchor
                bs = {}
                for s_ in ("a", "b"):
                    fs = self.frame_step_seqs(s_, ctx.fa if s_ == "a" else ctx.fb)
                    k = bisect_right(fs, branch_seq[s_]) - 1
                    for q in range(k, max(-1, k - 50), -1):
                        if self.t[s_].events[fs[q]].line == bl[s_][1]:
                            bs[s_] = fs[q]
                            break
                if len(bs) == 2:
                    branch_seq = bs
        branch_side = None
        if new_branch:
            # the branch statement exists in one revision only: it is the branch point on that
            # side; a side without such a statement keeps its anchor's line but has no branch seq
            branch_seq = {s: (new_branch[s].seq if s in new_branch else None) for s in ("a", "b")}
            bl = {s: (self.t[s].file_line(new_branch[s].seq) if s in new_branch else bl[s]) for s in ("a", "b")}
            if len(new_branch) == 1:
                branch_side = next(iter(new_branch))
            group = f"{bl[branch_side or 'a'][0]}:{bl[branch_side or 'a'][1]}"
        na = sum(subtree_size(it, ta)[0] for it in by["a"])
        nb = sum(subtree_size(it, tb)[0] for it in by["b"])
        detail = {"branch_line": bl[branch_side or "a"][1], "branch_seq": branch_seq, "a_lines": lines["a"],
                  "b_lines": lines["b"], "na": na, "nb": nb, "test": "", "taken": {"a": None, "b": None},
                  "cond": {"a": None, "b": None}, "at_start": at_start}
        if branch_side is not None:
            detail["branch_side"] = branch_side
        d = Divergence(0, _K.CONTROL, None, None, "both", [], None, group, False, detail)
        did = self.add_div(d, ctx)
        for side in ("a", "b"):
            for it in by[side]:
                sp = _item_span(self.t[side], it)
                if sp:
                    self.extend(did, side, *sp)
        rec = _Ctrl(did, ctx, anchor, first, branch_seq, {"a": bl["a"][1], "b": bl["b"][1]},
                    {"a": bl["a"][0] or ta.code_of(ctx.fa).file, "b": bl["b"][0] or tb.code_of(ctx.fb).file})
        self.ctrl_of_div[did] = rec
        ent = self.pending.get(id(ctx))
        if ent is None:
            self.pending[id(ctx)] = (ctx, [rec])
            self.pend_by_frame.setdefault((ctx.fa, ctx.fb), {})[id(ctx)] = None
        else:
            ent[1].append(rec)
        return rec

    def finish_ctrl(self, rec: _Ctrl, rejoin) -> None:
        """Fill a CONTROL's Locs, taken/cond/test and condition vars once its
        rejoin StepPair (or None) is known. A side that runs no further step
        of the frame after the branch (it falls off the end: no own step, no
        rejoin, the frame returns) gets the branch step's seq and line, and
        ``taken`` "after" (``if``/``match``/``try``) or "exit" (loops)."""
        from forkpoint.tracefile.model import Return

        d = self.divs[rec.did]
        ctx = rec.ctx
        det = d.detail
        test, names = "", []
        tests: dict = {}
        for side in ("a", "b"):
            t = self.t[side]
            st = rec.first[side]
            if st is not None:
                loc, probe = self.loc(side, st.seq, ctx), st.line
            elif rejoin is not None:
                rs = rejoin.a if side == "a" else rejoin.b
                loc, probe = self.loc(side, rs.seq, ctx), rs.line
            else:
                fid = ctx.fa if side == "a" else ctx.fb
                code = t.code_of(fid)
                fr = t.frames.get(fid)
                probe = None
                seq = None
                nxt = None
                base = rec.anchor[0 if side == "a" else 1] if rec.anchor is not None else rec.branch_seq[side]
                if ctx.loops and base is not None:
                    # the gap ends an iteration body: this side went on with the loop (its next
                    # header step), it did not leave the function
                    fs = self.frame_step_seqs(side, fid)
                    k = bisect_right(fs, base)
                    nxt = fs[k] if k < len(fs) else None
                if nxt is not None:
                    seq = nxt
                    probe = t.events[nxt].line
                elif fr is not None and type(fr.end) is Return and rec.branch_seq[side] is not None:
                    # nothing more of this frame ran on this side: it went past the branch statement
                    # and fell off the end of the frame. Its time is the branch step's (the anchor,
                    # D30), so this CONTROL orders before the EXIT / OUTPUT it causes.
                    seq = rec.branch_seq[side]
                    probe = _PAST_END
                if nxt is not None:
                    loc = self.loc(side, nxt, ctx)
                else:
                    loc = Loc(seq=seq, fid=fid or None, file=code.file, line=rec.branch_line[side],
                              ei=exec_index(t, fid, ctx, side) if fid in t.frames else "", qual=code.qual)
            if side == "a":
                d.a = loc
            else:
                d.b = loc
            taken = cond = None
            if not det["at_start"] or ctx.loops:
                taken, cond, tx, nm = self.branches.arm(t.source_text(rec.file[side]), rec.branch_line[side], probe)
                tests[side] = (tx, nm)
                if not test:
                    test, names = tx, nm
            det["taken"][side] = taken
            det["cond"][side] = cond
        det["test"] = test
        # git mode: the condition itself was edited (`score >= 90` -> `score > 90`): B's text too,
        # and its inputs are shown even when their values are equal (the code made the difference)
        tb_ = tests.get("b", ("", []))
        edited = bool(test and tb_[0] and " ".join(tb_[0].split()) != " ".join(test.split()))
        if edited:
            det["test_b"] = tb_[0]
            names = list(dict.fromkeys(list(names) + list(tb_[1])))
        sa, sb = rec.branch_seq["a"], rec.branch_seq["b"]
        if names and sa is not None and sb is not None and ctx.fa and ctx.fb:
            va, vb = self.v["a"], self.v["b"]
            for n in names:  # the branch condition's inputs that differ just before the branch step
                if self.cmp.ignored(n):
                    continue
                x, y = va.value_at(ctx.fa, n, sa), vb.value_at(ctx.fb, n, sb)
                if (x is not None or y is not None) and (edited or not self.cmp.equal(x, y)):
                    d.vars.append(VarDiff(n, x, y))
        for did, side in rec.deps:
            if side == "a":
                self.divs[did].a = d.a
            else:
                self.divs[did].b = d.b

    # ------------------------------------------------------------ pass 2
    def finish_exceptions(self) -> None:
        for did, meta in self.exc_meta.items():
            d = self.divs[did]
            keys = meta["keys"]
            key, info = keys[0], None
            for k in keys:
                if k in self.origin_info:
                    key, info = k, self.origin_info[k]
                    break
            side0 = key[0]
            xs = {"a": None, "b": None}
            for side, x in keys:
                ev = self.t[side].events[x]
                xs[side] = {"type": ev.exc_type, "msg": ev.msg}
            if info is not None and info[0] == "pair":
                p = info[1]
                d.a, d.b = self.loc("a", p.a.seq, p.ctx), self.loc("b", p.b.seq, p.ctx)
                for side, st in (("a", p.a), ("b", p.b)):
                    if xs[side] is None:  # the same raise happened there too (it only propagated differently)
                        et = self.exc_table(side)
                        for x in _raises(st):
                            if et.is_origin(x):
                                xs[side] = {"type": x.exc_type, "msg": x.msg}
                                break
            elif info is not None:
                _, st, ctx, ctrl, anchor = info
                here = self.loc(side0, st.seq, ctx)
                o = _other(side0)
                if ctrl is not None:
                    cd = self.divs[ctrl.did]
                    other = cd.a if o == "a" else cd.b
                elif anchor is not None:
                    other = self.loc(o, anchor[0 if o == "a" else 1], ctx)
                else:
                    other = self.opening_loc(o, ctx) if (ctx.fa or ctx.fb) else None
                d.a, d.b = (here, other) if side0 == "a" else (other, here)
            else:
                st = self.t[side0].step_at_or_before(key[1])
                here = self.loc(side0, st.seq if st is not None else key[1])
                if side0 == "a":
                    d.a = here
                else:
                    d.b = here
            frames = max(self.exc_table(s).unwound.get(x, 0) for s, x in keys)
            d.detail = {"a": xs["a"], "b": xs["b"], "escaped": frames > 0, "frames": frames,
                        "skipped": dict(meta["skipped"])}
            # optional: where each raising side's exception ended (caught by recorded code,
            # by library code after leaving the recorded code, or uncaught: the program ended)
            fate, caught_in = {}, {}
            for s_, x in keys:
                if s_ in fate:
                    continue
                f_, fid = self.exc_table(s_).fate(x)
                if f_ is None:
                    continue
                fate[s_] = f_
                fr = self.t[s_].frames.get(fid)
                if f_ == "caught" and fr is not None and fid != self.t[s_].events[x].fid:
                    caught_in[s_] = fr.code.qual
            if fate:
                d.detail["fate"] = fate
            if caught_in:
                d.detail["caught_in"] = caught_in
            if xs["a"] and xs["b"]:
                # optional: frames unwound per side (the same exception handled at another depth)
                uw = {"a": 0, "b": 0}
                for s_, x in keys:
                    uw[s_] = max(uw[s_], self.exc_table(s_).unwound.get(x, 0))
                d.detail["unwound"] = uw
            here = (d.a if side0 == "a" else d.b) or d.a or d.b
            d.group = f"{here.file}:{here.line}" if here is not None else "exception"

    def ended_early(self, res: ClassifyResult, tail: list) -> bool:
        """The low match ratio only reflects one run stopping early: the exit
        codes differ (an EXIT divergence explains it) and, leaving out the
        longer run's steps after the last matched pair (what the shorter run
        never got to), the match ratio is >= 0.40 (an argparse usage error
        that exits after 30 of 320 steps; D49)."""
        if not any(d.kind is _K.EXIT for d in tail):
            return False
        oa, ob = self.order.a, self.order.b
        last = -1
        for i in range(len(oa) - 1, -1, -1):
            if oa[i] >= 0 and ob[i] >= 0:
                last = i
                break
        extra_a = sum(1 for i in range(last + 1, len(oa)) if oa[i] >= 0 and ob[i] < 0)
        extra_b = sum(1 for i in range(last + 1, len(ob)) if ob[i] >= 0 and oa[i] < 0)
        denom = max(res.steps_a - extra_a, res.steps_b - extra_b)
        return denom > 0 and res.matched_steps / denom >= 0.40

    def finish(self) -> ClassifyResult:
        ta, tb = self.t["a"], self.t["b"]
        self.finish_exceptions()
        res = ClassifyResult(index=self.index, order=self.order)
        res.matched_steps = self.matched
        res.steps_a, res.steps_b = ta.n_steps, tb.n_steps
        # ---- OUTPUT (stdout, then stderr) and EXIT, after the stream
        tail: list = []
        res.output_fork = output_fork(ta, tb, self.cmp, "1")
        res.stderr_fork = output_fork(ta, tb, self.cmp, "2")
        for of in (res.output_fork, res.stderr_fork):
            if of is not None:
                det = {"stream": of.stream, "line": of.line, "col": of.col, "a_text": of.a_text, "b_text": of.b_text}
                st = "1" if of.stream == "stdout" else "2"
                wa, wb = written_seq(ta, st, of.offset_a), written_seq(tb, st, of.offset_b)
                if (wa is not None and wa != of.a_seq) or (wb is not None and wb != of.b_seq):
                    # when the differing text was written (the O event): the Loc is the
                    # writing statement, which starts before the calls it makes
                    # (``print(f(x))`` writes after f ran)
                    det["written"] = {"a": wa, "b": wb}
                tail.append(Divergence(0, _K.OUTPUT, self.loc("a", of.a_seq), self.loc("b", of.b_seq), "both", [],
                                       None, f"{of.stream}:{of.line}", False, det))
        ex_a, ex_b = self.exit["a"], self.exit["b"]
        if ex_a != ex_b or ta.truncated != tb.truncated or ta.complete != tb.complete:
            tail.append(Divergence(0, _K.EXIT, self.loc("a", exit_step(ta)), self.loc("b", exit_step(tb)),
                                   "both", [], None, "exit",
                                   False, {"a": ex_a, "b": ex_b, "a_truncated": ta.truncated,
                                           "b_truncated": tb.truncated, "a_complete": ta.complete,
                                           "b_complete": tb.complete}))
        divs = self.divs
        for d in tail:
            d.id = len(divs)
            divs.append(d)
            self.span.append({"a": None, "b": None})
        res.divergences = divs
        res.regions = self.build_regions(tail)
        # ---- headline (provisional for rule (b); cause.walk.build_chains may refine it)
        keyed = sorted(divs, key=tkey)
        fork = min((d for d in keyed if d.kind in BEHAVIORAL_KINDS and not (d.detail or {}).get("code_only")),
                   key=lambda d: (self.observed_a(d), tkey(d)), default=None)
        if fork is None:
            observable = bool(tail)
            fork = next((d for d in keyed if d.kind is _K.VALUE and not d.downstream and (
                observable or (d.detail.get("where") == "return" and self.root_level(d)))), None)
        if fork is None:  # git: calls / loops that exist in one revision only come after behaviour
            fork = min((d for d in keyed if d.kind in BEHAVIORAL_KINDS),
                       key=lambda d: (self.observed_a(d), tkey(d)), default=None)
        if fork is None:
            fork = next((d for d in keyed if d.kind is _K.VALUE), None)
        if fork is None:
            fork = next((d for d in keyed if d.kind is _K.OUTPUT), None)
        res.fork = fork.id if fork is not None else None
        # ---- identical prefix: equal StepPairs before the earliest divergence (by A seq;
        #      a VALUE on a step that made calls is observed when the step ends)
        first_a = min((self.observed_a(d) for d in divs), default=INF)
        div_steps = self.div_steps
        res.identical_prefix = sum(1 for x, y in zip(self.order.a, self.order.b)
                                   if 0 <= x < first_a and y >= 0 and x not in div_steps)
        # ---- detail.observed: the A time a divergence becomes visible, when that is not its
        #      Loc's step (narrate.first_difference orders the headline's "then X; later FORK" by it)
        for d in divs:
            o = self.observed_a(d)
            if o != INF and d.a is not None and d.a.seq is not None and o != d.a.seq:
                if d.detail is None:
                    d.detail = {}
                d.detail["observed"] = int(o)
        # ---- group heads
        heads: list = []
        seen: set = set()
        if fork is not None:
            heads.append(fork.id)
            seen.add(fork.group)
        for d in keyed:
            if d is fork or d.downstream or d.group in seen:
                continue
            seen.add(d.group)
            heads.append(d.id)
        res.group_heads = heads
        # ---- counts / warnings
        for k in DivergenceKind:
            c = sum(1 for d in divs if d.kind is k)
            if c:
                res.counts[k.value] = c
        if (res.steps_a or res.steps_b) and res.match_ratio < 0.40 and not self.ended_early(res, tail):
            res.warnings.append(LOW_MATCH_WARNING)
        for label, t in (("A", ta), ("B", tb)):
            if t.truncated:
                res.warnings.append(f"trace {label} truncated at {t.n_steps:,} steps")
        for label, t in (("A", ta), ("B", tb)):
            if not t.complete and t.header:
                res.warnings.append(f"trace {label} is incomplete (no footer: the process was killed or crashed)")
        for label, t in (("A", ta), ("B", tb)):
            foot = t.footer or {}
            n_err = foot.get("errors") or 0
            if isinstance(n_err, int) and n_err > 0:
                first = str(foot.get("error") or "")[:120]
                res.warnings.append(f"trace {label}: the recorder hit {n_err:,} internal error"
                                    f"{'s' if n_err != 1 else ''}" + (f" (first: {first})" if first else "")
                                    + "; some values or events may be missing")
        return res

    def build_regions(self, tail: list) -> list:
        ta, tb = self.t["a"], self.t["b"]
        divs = self.divs
        rb = self.r_beh if any(d.kind in _OPENER_KINDS for d in divs) else self.r_val
        regions: list = []
        for ri, (ids, _ctx, _extra, rejoin) in enumerate(rb.regions):
            fork = divs[ids[0]]
            span = {"a": None, "b": None}
            for did in ids:
                for side in ("a", "b"):
                    sp = self.span[did][side]
                    if sp is not None:
                        cur = span[side]
                        span[side] = list(sp) if cur is None else [min(cur[0], sp[0]), max(cur[1], sp[1])]
            rec = self.ctrl_of_div.get(fork.id)
            if rec is not None:
                fl, ff = rec.branch_line["a"], rec.file["a"]
                fbl, fbf = rec.branch_line["b"], rec.file["b"]
            elif fork.side in ("a", "b"):  # one-sided: where the extra thing is (not the insertion point)
                here = fork.a if fork.side == "a" else fork.b
                fl, ff = (here.line, here.file) if here is not None else (0, "")
                if fork.kind is _K.EXTRA_ITERATION:
                    fl = fork.detail.get("header", fl)
                fbl, fbf = fl, ff
            else:
                la, lb = fork.a or fork.b, fork.b or fork.a
                fl, ff = (la.line, la.file) if la is not None else (0, "")
                fbl, fbf = (lb.line, lb.file) if lb is not None else (fl, ff)
            rj = None
            if rejoin is not None:
                fa_, la_ = ta.file_line(rejoin.a.seq)
                fb_, lb_ = tb.file_line(rejoin.b.seq)
                rj = Rejoin(rejoin.a.seq, rejoin.b.seq, la_, fa_, lb_ if lb_ != la_ else None,
                            fb_ if fb_ != fa_ else None)
            regions.append(Region(ri, span["a"], span["b"], fork.id, fl, ff or "", rj, list(ids),
                                  fbl if fbl != fl else None, fbf if fbf and fbf != ff else None))
            for did in ids:
                divs[did].region = ri
        if regions:
            last = regions[-1]
            for d in tail:
                d.region = last.id
                last.divergences.append(d.id)
        return regions

    def root_level(self, d: Divergence) -> bool:
        loc = d.a or d.b
        if loc is None or loc.fid is None:
            return False
        fr = self.t["a" if d.a is not None else "b"].frames.get(loc.fid)
        return fr is not None and fr.parent == 0


def classify(
    pairs: Iterable[AlignedPair],
    trace_a: Trace,
    trace_b: Trace,
    *,
    comparator: Comparator,
    varindex_a: Optional[VarIndex] = None,
    varindex_b: Optional[VarIndex] = None,
    exit_a: Optional[int] = None,
    exit_b: Optional[int] = None,
    srcmap=None,
) -> ClassifyResult:
    """Classify an aligned stream (see module docstring). ``exit_a/exit_b``
    are the runner's real exit codes (None -> use trace footers)."""
    return _Classifier(trace_a, trace_b, comparator, varindex_a or VarIndex(trace_a),
                       varindex_b or VarIndex(trace_b), exit_a, exit_b, srcmap).run(pairs)


def written_seq(trace: Trace, stream: str, off: int) -> Optional[int]:
    """Seq of the Output event (``O``) of ``stream`` ('1' / '2') whose text
    covers character ``off`` of the stream: WHEN it was written, unlike
    ``Output.step`` (the writing frame's current step, which for
    ``print(f(x))`` starts before f runs). None when no event covers it."""
    for o in trace.outputs:
        if o.stream == stream and o.offset <= off < o.offset + len(o.text):
            return o.seq
    return None


def output_fork(trace_a: Trace, trace_b: Trace, comparator: Comparator, stream: str = "1") -> Optional[OutputFork]:
    """First masked difference of one stream ('1' stdout, '2' stderr) as an
    OutputFork (a_seq/b_seq from the Output event covering the offset:
    Output.step or Output.seq), or None if equal."""
    text_a = trace_a.stdout if stream == "1" else trace_a.stderr
    text_b = trace_b.stdout if stream == "1" else trace_b.stderr
    r = comparator.first_text_diff(text_a, text_b)
    if r is None:
        return None
    line, col, off_a, off_b = r

    def writer(trace: Trace, text: str, off: int) -> Optional[int]:
        if off >= len(text):
            return None
        for o in trace.outputs:
            if o.stream == stream and o.offset <= off < o.offset + len(o.text):
                return o.step if o.step is not None else o.seq
        return None

    la, lb = text_a.split("\n"), text_b.split("\n")
    return OutputFork(stream="stdout" if stream == "1" else "stderr", line=line, col=col, offset_a=off_a,
                      offset_b=off_b, a_seq=writer(trace_a, text_a, off_a), b_seq=writer(trace_b, text_b, off_b),
                      a_text=la[line - 1] if line <= len(la) else "", b_text=lb[line - 1] if line <= len(lb) else "")
