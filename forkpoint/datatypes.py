"""Shared, FROZEN data types for the analysis pipeline.

Producers / consumers:

======================  ===================  ==================================
type                    produced by          consumed by
======================  ===================  ==================================
LoopInfo                align/regions.py     regions, aligner, classify, walk
LoopNode/IterationNode  align/regions.py     aligner (+ classify via pairs)
FrameTree               align/regions.py     aligner
AlignedPair variants    align/aligner.py     classify, pipeline (timeline)
AlignmentIndex          align/aligner.py*    classify, walk, pipeline, server
AlignedOrder            align/classify.py    report.build (timeline), server
Loc, VarDiff            align/classify.py    report, term, narrate, viewer
Divergence(+Kind)       align/classify.py    walk, report, term, narrate, html
Region, Rejoin          align/classify.py    report, term, viewer
OutputFork              align/classify.py    walk (output fork), report
ClassifyResult          align/classify.py    pipeline
Origin, OriginMatch     cause/sources.py     walk
Edge, ChainStep,        cause/walk.py        report, narrate, term, explain
ChainOrigin,                                 viewer
CausalChain
======================  ===================  ==================================

(*) built while the aligned stream is consumed, see AlignmentIndex.

All JSON (de)serialization of these types used by the .fpdiff.json report is
implemented HERE (``to_json`` / ``from_json``), so report/model.py and the
viewer agree on one schema (docs/INTERFACES.md section "fpdiff.json").

Compatibility rules: do not rename/remove fields; additive optional
fields with defaults are allowed if INTERFACES.md is updated.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterator, Optional, Union

from forkpoint.tracefile.model import Call, Enc, Frame, Step, Trace

Side = str  # 'a' | 'b' | 'both'
SIDES = ("a", "b")


# =========================================================================
# Region tree (align/regions.py)
# =========================================================================
@dataclass(frozen=True, slots=True)
class LoopInfo:
    """A loop found in a source file by ast.

    header      line of the loop statement (``for``/``while`` keyword line;
                for comprehensions the line of the comprehension expression's
                first ``for`` clause)
    body_first  first line of the body. For comprehensions: the smallest line
                of the element expression(s) (``elt``, or ``key``/``value``)
                and of every ``if`` clause and inner ``for`` clause -- this
                can be ABOVE ``header`` (``[f(x)\n for x in xs]``)
    body_last   last line of the body (``else`` clause excluded); for
                comprehensions the largest line of the same parts
    last        last line of the whole statement (node.end_lineno, includes
                ``else``)
    kind        'for' | 'async for' | 'while' | 'comp'
    span_first  first line of the loop's extent. 0 (the default) means
                ``header`` (always the case for for/while). For comprehensions
                it is ``min(node.lineno, body_first, header)`` where node is
                the ListComp/SetComp/DictComp node. A step on a line outside
                [``first``, last] closes the loop (``first`` property).
    """

    file: str
    header: int
    body_first: int
    body_last: int
    last: int
    kind: str = "for"
    span_first: int = 0

    @property
    def first(self) -> int:
        """First line of the loop extent: span_first or header."""
        return self.span_first or self.header

    def contains(self, line: int) -> bool:
        """True if ``line`` lies in [first, last] (the loop extent)."""
        return self.first <= line <= self.last


@dataclass(slots=True, eq=False)
class IterationNode:
    """One iteration of a loop inside one frame.

    index         1-based iteration number within its LoopNode
    children      Step | Call | LoopNode items in seq order. The first child
                  is normally the header Step that started the iteration.
    header_step   the Step on the header line that started this iteration
                  (None for a synthetic first iteration entered mid-body)
    header_value  canonical text of the variables written by the header step,
                  ``"name=<display|hash>"`` pairs sorted by name and joined
                  by ``", "`` (e.g. ``"i=4"``); "" if the header wrote nothing
    shape         hash of the children's alignment keys; filled lazily by the
                  aligner (key function depends on the srcmap); None until then
    exit_check    True for the trailing pseudo-iteration made of the final
                  header evaluation that ended the loop (for: iterator
                  exhausted; while: condition false) -- i.e. the header step
                  (plus any ``else:`` clause lines) with no body step. A for
                  loop with N real iterations therefore usually has N+1
                  IterationNodes; the last has exit_check=True. Loops left by
                  ``break``/``return``/exception have no exit_check iteration.
                  Iteration counts shown to humans exclude exit_check ones.
    """

    index: int
    children: list = field(default_factory=list)
    header_step: Optional[Step] = None
    header_value: str = ""
    shape: Optional[str] = None
    exit_check: bool = False

    @property
    def first_seq(self) -> int:
        return _first_seq(self.children)

    @property
    def last_seq(self) -> int:
        return _last_seq(self.children)


@dataclass(slots=True, eq=False)
class LoopNode:
    """A loop execution (from entering the header to leaving the extent [first, last])."""

    loop: LoopInfo
    iterations: list = field(default_factory=list)  # list[IterationNode]

    @property
    def header(self) -> int:
        return self.loop.header

    @property
    def first_seq(self) -> int:
        return self.iterations[0].first_seq if self.iterations else -1

    @property
    def last_seq(self) -> int:
        return self.iterations[-1].last_seq if self.iterations else -1


@dataclass(slots=True, eq=False)
class FrameTree:
    """Region tree of one frame: its item sequence with loops folded."""

    frame: Frame
    children: list = field(default_factory=list)  # Step | Call | LoopNode


TreeItem = Union[Step, Call, LoopNode]


def _first_seq(items: list) -> int:
    for it in items:
        if isinstance(it, LoopNode):
            s = it.first_seq
            if s >= 0:
                return s
        else:
            return it.seq
    return -1


def _last_seq(items: list) -> int:
    for it in reversed(items):
        if isinstance(it, LoopNode):
            s = it.last_seq
            if s >= 0:
                return s
        else:
            return it.seq
    return -1


def iter_tree_steps(items: list, trace: Trace | None = None, *, into_calls: bool = False) -> Iterator[Step]:
    """Yield every Step under a list of tree items (Steps, Calls, LoopNodes,
    IterationNodes) in seq order. With ``into_calls`` and a trace, also the
    steps of callee frames (recursively, from trace.frames). Iterative: a
    deep call tree (deep recursion in the program) never hits the Python
    recursion limit."""
    stack = [iter(items)]
    while stack:
        for it in stack[-1]:
            if isinstance(it, Step):
                yield it
            elif isinstance(it, LoopNode):
                stack.append(iter([c for itn in it.iterations for c in itn.children]))
                break
            elif isinstance(it, IterationNode):
                stack.append(iter(it.children))
                break
            elif isinstance(it, Call) and into_calls and trace is not None:
                fr = trace.frames.get(it.fid)
                if fr is not None:
                    stack.append(iter(fr.items))
                    break
        else:
            stack.pop()


def subtree_size(item: Any, trace: Trace) -> tuple[int, int]:
    """(steps, calls) contained in a tree item including callee frames.
    A Call counts itself as one call."""
    steps = calls = 0
    stack = [item]
    while stack:
        it = stack.pop()
        if isinstance(it, Step):
            steps += 1
        elif isinstance(it, Call):
            calls += 1
            fr = trace.frames.get(it.fid)
            if fr is not None:
                stack.extend(fr.items)
        elif isinstance(it, LoopNode):
            stack.extend(it.iterations)
        elif isinstance(it, IterationNode):
            stack.extend(it.children)
    return steps, calls


# =========================================================================
# Aligned stream (align/aligner.py)
# =========================================================================
@dataclass(slots=True, eq=False)
class AlignCtx:
    """Where a pair lives: the matched frame pair and the loop-iteration path
    inside it. One ctx object is shared by all items of one frame body or one
    iteration body (do not mutate).

    fa, fb   fids of the matched frames (0, 0 for the virtual process root,
             whose children are the root frames' Calls)
    loops    loop path inside this frame pair, outermost first:
             tuple of (header_a, iter_a, header_b, iter_b); iteration numbers
             are 1-based; for an unmatched (extra) iteration the other side's
             entries are 0
    parent   ctx of the enclosing frame pair (None for the root ctx)
    depth    frame nesting depth (root ctx = 0)
    """

    fa: int
    fb: int
    loops: tuple = ()
    parent: Optional["AlignCtx"] = None
    depth: int = 0

    def loop_suffix(self, side: str) -> list[tuple[int, int]]:
        """[(header, iteration)] for one side (entries with iteration 0 skipped)."""
        out = []
        for ha, ia, hb, ib in self.loops:
            h, i = (ha, ia) if side == "a" else (hb, ib)
            if i:
                out.append((h, i))
        return out


@dataclass(slots=True, eq=False)
class StepPair:
    """'=' : matched Steps (same key)."""

    a: Step
    b: Step
    ctx: AlignCtx
    op = "="
    kind = "step"

    @property
    def a_seq(self) -> int:
        return self.a.seq

    @property
    def b_seq(self) -> int:
        return self.b.seq


@dataclass(slots=True, eq=False)
class CallPair:
    """'=' : matched Calls (same callee file/qual and mapped call-site line).
    ``ctx`` is the CALLER's ctx. The callee bodies follow immediately in the
    stream with ctx ``child`` and are closed by a FrameEnd."""

    a: Call
    b: Call
    ctx: AlignCtx
    child: AlignCtx
    op = "="
    kind = "call"

    @property
    def a_seq(self) -> int:
        return self.a.seq

    @property
    def b_seq(self) -> int:
        return self.b.seq


@dataclass(slots=True, eq=False)
class FrameEnd:
    """Closes a CallPair: both callee frames are fully aligned. ``a``/``b``
    are the Frames (use ``frame.end`` for Return/Unwind). ``ctx`` is the
    callee ctx (same object as the CallPair's ``child``)."""

    a: Frame
    b: Frame
    ctx: AlignCtx
    op = "="
    kind = "frame_end"

    @property
    def a_seq(self) -> int:
        return self.a.last_seq

    @property
    def b_seq(self) -> int:
        return self.b.last_seq


@dataclass(slots=True, eq=False)
class LoopPair:
    """'=' : matched loop executions (same mapped header). Followed by the
    loop's IterPair / ExtraIteration items and closed by LoopEnd."""

    a: LoopNode
    b: LoopNode
    ctx: AlignCtx
    op = "="
    kind = "loop"

    @property
    def a_seq(self) -> int:
        return self.a.first_seq

    @property
    def b_seq(self) -> int:
        return self.b.first_seq


@dataclass(slots=True, eq=False)
class IterPair:
    """'=' : matched iterations. ``ctx`` is the iteration ctx (its ``loops``
    ends with this iteration). ``how`` = 'value' (pass 1: shape+header value),
    'shape' (pass 2) or 'index' (leftover pairing inside one gap). The
    iteration's body items follow with this ctx."""

    a: IterationNode
    b: IterationNode
    ctx: AlignCtx
    how: str = "value"
    op = "="
    kind = "iter"

    @property
    def a_seq(self) -> int:
        return self.a.first_seq

    @property
    def b_seq(self) -> int:
        return self.b.first_seq


@dataclass(slots=True, eq=False)
class ExtraIteration:
    """An iteration present on one side only (whole subtree unmatched).
    ``side`` 'a' -> op '-', 'b' -> op '+'. ``loop`` is that side's LoopNode,
    ``other`` the matched LoopNode on the other side. ``ctx`` is the LOOP's
    ctx (the enclosing one, not an iteration ctx).

    anchor  (a_seq, b_seq): the insertion point. Each component is the
            ``last_seq`` of the previous matched iteration (IterPair) of this
            loop on that side, or, before the first matched iteration, the
            seq of the event just before the loop's first event on that side
            (the LoopPair's first seq - 1 clipped at 0). Never None for a
            stream produced by the aligner; None only for hand-built pairs.
    """

    side: str
    iteration: IterationNode
    loop: LoopNode
    other: LoopNode
    ctx: AlignCtx
    anchor: Optional[tuple] = None
    kind = "extra_iter"

    @property
    def op(self) -> str:
        return "-" if self.side == "a" else "+"

    @property
    def index(self) -> int:
        return self.iteration.index

    @property
    def header_value(self) -> str:
        return self.iteration.header_value

    @property
    def a_seq(self) -> Optional[int]:
        return self.iteration.first_seq if self.side == "a" else None

    @property
    def b_seq(self) -> Optional[int]:
        return self.iteration.first_seq if self.side == "b" else None


@dataclass(slots=True, eq=False)
class LoopEnd:
    """Closes a LoopPair. ``ctx`` is the loop's (enclosing) ctx."""

    a: LoopNode
    b: LoopNode
    ctx: AlignCtx
    op = "="
    kind = "loop_end"

    @property
    def a_seq(self) -> int:
        return self.a.last_seq

    @property
    def b_seq(self) -> int:
        return self.b.last_seq


@dataclass(slots=True, eq=False)
class Unmatched:
    """'-' (side 'a') or '+' (side 'b'): an item present on one side only.
    ``item`` is a Step, a Call (whole callee subtree unmatched) or a LoopNode
    (whole loop unmatched). ``ctx`` is the enclosing ctx.

    anchor  (a_seq, b_seq) of the last '=' item emitted before this gap in the
            same ctx (StepPair/CallPair/LoopEnd/IterPair...), or None at the
            start of a frame/iteration body. It is the insertion point.
    """

    side: str
    item: Any
    ctx: AlignCtx
    anchor: Optional[tuple] = None
    kind = "unmatched"

    @property
    def op(self) -> str:
        return "-" if self.side == "a" else "+"

    @property
    def seq(self) -> int:
        it = self.item
        return it.first_seq if isinstance(it, LoopNode) else it.seq

    @property
    def a_seq(self) -> Optional[int]:
        return self.seq if self.side == "a" else None

    @property
    def b_seq(self) -> Optional[int]:
        return self.seq if self.side == "b" else None


AlignedPair = Union[StepPair, CallPair, FrameEnd, LoopPair, IterPair, ExtraIteration, LoopEnd, Unmatched]
MATCHED_KINDS = ("step", "call", "frame_end", "loop", "iter", "loop_end")


class AlignmentIndex:
    """Bidirectional seq map of matched Steps and Calls (and FrameEnd's
    Return/Unwind events when both exist). Built incrementally with ``add``
    while consuming the aligned stream (classify does this), or in one go with
    ``from_pairs``. Unmatched seqs map to -1 / None."""

    __slots__ = ("a2b", "b2a", "matched_steps")

    def __init__(self, n_events_a: int, n_events_b: int) -> None:
        self.a2b = array("q", [-1]) * max(0, n_events_a)
        self.b2a = array("q", [-1]) * max(0, n_events_b)
        self.matched_steps = 0

    def add(self, a_seq: int, b_seq: int, *, is_step: bool = False) -> None:
        if 0 <= a_seq < len(self.a2b) and 0 <= b_seq < len(self.b2a):
            self.a2b[a_seq] = b_seq
            self.b2a[b_seq] = a_seq
            if is_step:
                self.matched_steps += 1

    def add_pair(self, p: Any) -> None:
        """Record a StepPair / CallPair / FrameEnd (other kinds ignored)."""
        if isinstance(p, StepPair):
            self.add(p.a.seq, p.b.seq, is_step=True)
        elif isinstance(p, CallPair):
            self.add(p.a.seq, p.b.seq)
        elif isinstance(p, FrameEnd):
            ea, eb = p.a.end, p.b.end
            if ea is not None and eb is not None:
                self.add(ea.seq, eb.seq)

    def b_of(self, a_seq: int) -> Optional[int]:
        if 0 <= a_seq < len(self.a2b):
            v = self.a2b[a_seq]
            return v if v >= 0 else None
        return None

    def a_of(self, b_seq: int) -> Optional[int]:
        if 0 <= b_seq < len(self.b2a):
            v = self.b2a[b_seq]
            return v if v >= 0 else None
        return None

    def other(self, side: str, seq: int) -> Optional[int]:
        return self.b_of(seq) if side == "a" else self.a_of(seq)

    @classmethod
    def from_pairs(cls, pairs, n_events_a: int, n_events_b: int) -> "AlignmentIndex":
        idx = cls(n_events_a, n_events_b)
        for p in pairs:
            idx.add_pair(p)
        return idx


class AlignedOrder:
    """The aligned order of STEPS, recorded by classify while it consumes the
    aligned stream (``ClassifyResult.order``), so later steps (timeline
    segments/windows, server /api/steps ``pairs``) never need to re-run the
    aligner.

    One entry per Step in stream order: (a_seq, b_seq) for a StepPair,
    (seq, None) / (None, seq) for a one-sided Step. One-sided subtrees
    (Unmatched Call / LoopNode, ExtraIteration) contribute their Steps in that
    side's seq order (callee frames included, ``iter_tree_steps(...,
    into_calls=True)``) at the position of the item in the stream. Steps of
    matched frames appear where their CallPair / IterPair bodies are in the
    stream (call-tree order, see aligner "Stream order").

    Stored as two ``array('q')`` columns (-1 = None): about 16 bytes per step.
    """

    __slots__ = ("a", "b")

    def __init__(self) -> None:
        self.a = array("q")
        self.b = array("q")

    def append(self, a_seq: Optional[int], b_seq: Optional[int]) -> None:
        self.a.append(-1 if a_seq is None else a_seq)
        self.b.append(-1 if b_seq is None else b_seq)

    def __len__(self) -> int:
        return len(self.a)

    def __getitem__(self, i: int) -> tuple:
        x, y = self.a[i], self.b[i]
        return (x if x >= 0 else None, y if y >= 0 else None)

    def __iter__(self) -> Iterator[tuple]:
        for x, y in zip(self.a, self.b):
            yield (x if x >= 0 else None, y if y >= 0 else None)

    def positions(self, side: str) -> dict:
        """{seq: position} for one side (built on demand; O(n))."""
        col = self.a if side == "a" else self.b
        return {s: i for i, s in enumerate(col) if s >= 0}

    def window(self, side: str, lo: int, hi: int) -> list:
        """[[a_seq|None, b_seq|None], ...] in aligned order, for the entries
        whose ``side`` seq lies in [lo, hi], plus the one-sided entries of
        the other side lying between the first and last such entry."""
        col = self.a if side == "a" else self.b
        first = last = -1
        for i, s in enumerate(col):
            if lo <= s <= hi:
                if first < 0:
                    first = i
                last = i
        if first < 0:
            return []
        return [list(self[i]) for i in range(first, last + 1)]


# =========================================================================
# Classification (align/classify.py)
# =========================================================================
class DivergenceKind(str, Enum):
    VALUE = "VALUE"  # matched step/call/return whose normalized values differ
    CONTROL = "CONTROL"  # gap of unmatched steps after a matched branch point
    EXTRA_CALL = "EXTRA_CALL"  # call subtree present only in B
    MISSING_CALL = "MISSING_CALL"  # call subtree present only in A
    EXTRA_ITERATION = "EXTRA_ITERATION"  # loop iteration on one side only (see side)
    EXCEPTION = "EXCEPTION"  # raise on one side only / different type or msg
    OUTPUT = "OUTPUT"  # stdout/stderr text differs
    EXIT = "EXIT"  # exit codes differ / truncated / crashed

    def __str__(self) -> str:  # json.dumps-friendly
        return self.value


#: kinds that can be the headline fork (spec 5.3 rule 1), in no particular order
BEHAVIORAL_KINDS = frozenset(
    {
        DivergenceKind.CONTROL,
        DivergenceKind.EXCEPTION,
        DivergenceKind.EXTRA_CALL,
        DivergenceKind.MISSING_CALL,
        DivergenceKind.EXTRA_ITERATION,
        DivergenceKind.EXIT,
    }
)


@dataclass(slots=True)
class Loc:
    """One side's location of a divergence / chain element.

    seq   event seq in that side's trace (None when the side has no event,
          e.g. the absent side of an EXTRA_CALL uses the insertion point)
    fid   frame id (None if unknown)
    file  root-relative file ('/' separators)
    line  1-based line (0 if unknown)
    ei    execution index string, e.g. 'main>pick_canonical@61#2[38:3]'
    qual  qualified name of the function containing the location
    """

    seq: Optional[int]
    fid: Optional[int]
    file: str
    line: int
    ei: str = ""
    qual: str = ""

    def to_json(self) -> dict:
        return {"seq": self.seq, "fid": self.fid, "file": self.file, "line": self.line,
                "ei": self.ei, "qual": self.qual}

    @classmethod
    def from_json(cls, d: Optional[dict]) -> Optional["Loc"]:
        if d is None:
            return None
        return cls(seq=d.get("seq"), fid=d.get("fid"), file=d.get("file", ""), line=d.get("line", 0),
                   ei=d.get("ei", ""), qual=d.get("qual", ""))


@dataclass(slots=True)
class VarDiff:
    """A differing variable. ``a``/``b`` are encs (None = unbound on that side).
    ``path`` is an attribute path when the difference is inside an object
    (e.g. 'entry.expires'), else None. ``downstream`` = taint-suppressed."""

    name: str
    a: Optional[Enc]
    b: Optional[Enc]
    path: Optional[str] = None
    downstream: bool = False

    def to_json(self) -> dict:
        d = {"name": self.name, "a": self.a, "b": self.b}
        if self.path is not None:
            d["path"] = self.path
        if self.downstream:
            d["downstream"] = True
        return d

    @classmethod
    def from_json(cls, d: dict) -> "VarDiff":
        return cls(name=d["name"], a=d.get("a"), b=d.get("b"), path=d.get("path"),
                   downstream=bool(d.get("downstream", False)))


@dataclass(slots=True)
class Divergence:
    """One detected divergence (spec 5.3).

    id          0-based, in A-major stream order
    kind        DivergenceKind
    a, b        locations (see INTERFACES.md "Divergence locations per kind")
    side        'a' | 'b' | 'both' -- which run has the extra/different thing
                (EXTRA_CALL: 'b', MISSING_CALL: 'a', EXTRA_ITERATION: side of
                the extra iteration, others 'both')
    vars        differing variables (VALUE; CONTROL: the branch condition's
                inputs that differ, if known)
    region      Region.id containing it (None if not in a region)
    group       'file:line' grouping key (CONTROL: branch line; VALUE: the step
                line; EXTRA_CALL: call-site line; ...)
    downstream  True when taint-suppressed (spec 5.3 rule 4)
    detail      kind-specific dict (schema in INTERFACES.md)
    note        short human text (optional)
    """

    id: int
    kind: DivergenceKind
    a: Optional[Loc]
    b: Optional[Loc]
    side: str = "both"
    vars: list = field(default_factory=list)  # list[VarDiff]
    region: Optional[int] = None
    group: str = ""
    downstream: bool = False
    detail: dict = field(default_factory=dict)
    note: str = ""

    def ref(self) -> dict:
        """DivergenceRef JSON used in summary.fork."""
        return {"id": self.id, "kind": self.kind.value, "group": self.group, "side": self.side,
                "a": self.a.to_json() if self.a else None, "b": self.b.to_json() if self.b else None}

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "side": self.side,
            "a": self.a.to_json() if self.a else None,
            "b": self.b.to_json() if self.b else None,
            "vars": [v.to_json() for v in self.vars],
            "region": self.region,
            "group": self.group,
            "downstream": self.downstream,
            "detail": self.detail,
            "note": self.note,
        }

    @classmethod
    def from_json(cls, d: dict) -> "Divergence":
        return cls(
            id=d["id"], kind=DivergenceKind(d["kind"]), a=Loc.from_json(d.get("a")),
            b=Loc.from_json(d.get("b")), side=d.get("side", "both"),
            vars=[VarDiff.from_json(v) for v in d.get("vars", [])], region=d.get("region"),
            group=d.get("group", ""), downstream=bool(d.get("downstream", False)),
            detail=d.get("detail") or {}, note=d.get("note", ""),
        )


def _put_b(d: dict, b_line: Optional[int], b_file: Optional[str]) -> None:
    """Add the optional B-side location keys (only when set)."""
    if b_line is not None:
        d["b_line"] = b_line
    if b_file is not None:
        d["b_file"] = b_file


def norm_seq(seq: Optional[dict]) -> dict:
    """Normalize a seq dict to exactly ``{"a": int|None, "b": int|None}``."""
    seq = seq or {}
    return {"a": seq.get("a"), "b": seq.get("b")}


@dataclass(slots=True)
class Rejoin:
    """Where the two runs agree again after a region: the first matched
    Step pair after the region."""

    a: int  # seq in A
    b: int  # seq in B
    line: int  # line in A
    file: str = ""  # file in A
    b_line: Optional[int] = None  # line in B when it differs from ``line`` (git mode), else None
    b_file: Optional[str] = None  # file in B when it differs from ``file``, else None

    def to_json(self) -> dict:
        d = {"a": self.a, "b": self.b, "line": self.line, "file": self.file}
        _put_b(d, self.b_line, self.b_file)
        return d

    @classmethod
    def from_json(cls, d: Optional[dict]) -> Optional["Rejoin"]:
        if d is None:
            return None
        return cls(a=d["a"], b=d["b"], line=d.get("line", 0), file=d.get("file", ""),
                   b_line=d.get("b_line"), b_file=d.get("b_file"))


@dataclass(slots=True)
class Region:
    """Consecutive divergences linked by containment (spec 5.3 "Regions").

    a, b        [first_seq, last_seq] of the divergent span on each side
                (None when that side has no divergent events, e.g. pure
                EXTRA_CALL in B has a=None)
    fork        id of the region's first divergence
    fork_line   line of the fork in A (branch line for CONTROL)
    file        file of the fork in A
    rejoin      Rejoin or None if the runs never agree again
    divergences ids of all divergences in the region (in order)
    b_line, b_file  B's fork line / file when they differ from A's (git
                mode; None otherwise)
    """

    id: int
    a: Optional[list]
    b: Optional[list]
    fork: int
    fork_line: int
    file: str = ""
    rejoin: Optional[Rejoin] = None
    divergences: list = field(default_factory=list)
    b_line: Optional[int] = None
    b_file: Optional[str] = None

    def to_json(self) -> dict:
        d = {"id": self.id, "a": self.a, "b": self.b, "fork": self.fork, "fork_line": self.fork_line,
             "file": self.file, "rejoin": self.rejoin.to_json() if self.rejoin else None,
             "divergences": list(self.divergences)}
        _put_b(d, self.b_line, self.b_file)
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Region":
        return cls(id=d["id"], a=d.get("a"), b=d.get("b"), fork=d.get("fork", -1),
                   fork_line=d.get("fork_line", 0), file=d.get("file", ""),
                   rejoin=Rejoin.from_json(d.get("rejoin")), divergences=list(d.get("divergences", [])),
                   b_line=d.get("b_line"), b_file=d.get("b_file"))


@dataclass(slots=True)
class OutputFork:
    """First differing character of a stream (1-based line/col, counted on
    the A text; col counts characters, not bytes; lines split on '\\n').

    offset_a/offset_b  0-based char offset of the first difference in each text
    a_seq/b_seq        seq of the Step that wrote the differing character
                       (Output.step) or of the O event if it has no step; None
                       when the text on that side ended before the difference
    a_text/b_text      the full differing line on each side (no newline)
    """

    stream: str  # 'stdout' | 'stderr'
    line: int
    col: int
    offset_a: int
    offset_b: int
    a_seq: Optional[int] = None
    b_seq: Optional[int] = None
    a_text: str = ""
    b_text: str = ""

    def to_json(self) -> dict:
        return {"stream": self.stream, "line": self.line, "col": self.col, "offset_a": self.offset_a,
                "offset_b": self.offset_b, "a_seq": self.a_seq, "b_seq": self.b_seq,
                "a_text": self.a_text, "b_text": self.b_text}

    @classmethod
    def from_json(cls, d: Optional[dict]) -> Optional["OutputFork"]:
        if d is None:
            return None
        return cls(stream=d.get("stream", "stdout"), line=d["line"], col=d["col"],
                   offset_a=d.get("offset_a", 0), offset_b=d.get("offset_b", 0), a_seq=d.get("a_seq"),
                   b_seq=d.get("b_seq"), a_text=d.get("a_text", ""), b_text=d.get("b_text", ""))


@dataclass
class ClassifyResult:
    """Everything classify() derives from the aligned stream.

    divergences     all divergences, ids == list index, A-major order
    regions         all regions, ids == list index
    fork            id of the headline fork divergence (spec 5.3 selection), or None
    group_heads     ids of divergences that head a group (not downstream),
                    in order; the fork is always first when present
    identical_prefix number of matched equal Step pairs strictly before the
                    earliest divergence of any kind
    matched_steps   number of StepPairs
    steps_a/steps_b total Steps per trace
    counts          {kind name: count} over ALL divergences (downstream
                    included); only kinds with count > 0, keys inserted in
                    DivergenceKind declaration order (VALUE, CONTROL,
                    EXTRA_CALL, MISSING_CALL, EXTRA_ITERATION, EXCEPTION,
                    OUTPUT, EXIT)
    output_fork     first stdout difference (else stderr), or None
    stderr_fork     first stderr difference, or None
    index           AlignmentIndex built while classifying
    warnings        human-readable warnings (e.g. low match ratio, truncation)
    order           AlignedOrder of all Steps (see AlignedOrder), recorded
                    while classifying; None only for hand-built results
    """

    divergences: list = field(default_factory=list)
    regions: list = field(default_factory=list)
    fork: Optional[int] = None
    group_heads: list = field(default_factory=list)
    identical_prefix: int = 0
    matched_steps: int = 0
    steps_a: int = 0
    steps_b: int = 0
    counts: dict = field(default_factory=dict)
    output_fork: Optional[OutputFork] = None
    stderr_fork: Optional[OutputFork] = None
    index: Optional[AlignmentIndex] = None
    warnings: list = field(default_factory=list)
    order: Optional[AlignedOrder] = None

    @property
    def match_ratio(self) -> float:
        denom = max(self.steps_a, self.steps_b)
        return 1.0 if denom == 0 else self.matched_steps / denom

    @property
    def fork_divergence(self) -> Optional[Divergence]:
        return None if self.fork is None else self.divergences[self.fork]


# =========================================================================
# Causal analysis (cause/)
# =========================================================================
class Origin(str, Enum):
    TIME = "TIME"
    RANDOM = "RANDOM"
    SET_ORDER = "SET_ORDER"
    FS_ORDER = "FS_ORDER"
    ENV = "ENV"
    INPUT = "INPUT"
    IDENTITY = "IDENTITY"
    CODE = "CODE"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:
        return self.value


#: default human labels (sources.py may produce more specific ones)
ORIGIN_LABELS = {
    Origin.TIME: "wall-clock / timer value",
    Origin.RANDOM: "random number generator",
    Origin.SET_ORDER: "set iteration order (string hash randomization)",
    Origin.FS_ORDER: "file-system listing order",
    Origin.ENV: "environment / command-line input",
    Origin.INPUT: "input data",
    Origin.IDENTITY: "object identity / hash value",
    Origin.CODE: "changed source code",
    Origin.UNKNOWN: "unknown origin (inputs equal, no known nondeterminism source)",
}


@dataclass(slots=True)
class OriginMatch:
    """Result of sources.match(): what kind of origin a statement is.
    ``detail`` examples: ENV {"name": "sys.argv"} / {"name": "HOME"};
    INPUT {"source": "data/bad.csv", "source_line": 4}; CODE {"a_text","b_text"}."""

    origin: Origin
    label: str
    detail: dict = field(default_factory=dict)


class Edge(str, Enum):
    DATA = "data"  # var written at an earlier step in the same frame (incl. global/attr)
    CONTROL = "control"  # control dependence: the branch condition's inputs
    PARAM = "param"  # var is a parameter: continue at the caller's call site
    RETURN = "return"  # value came from a callee's return

    def __str__(self) -> str:
        return self.value


@dataclass(slots=True)
class ChainStep:
    """One link of a causal chain (newest -> oldest).

    side   'both' when the step is matched in both runs; 'a'/'b' when it only
           exists on one side
    seq    {"a": seq|None, "b": seq|None} (always both keys; normalized by
           to_json/from_json)
    file, line  location (A's file/line; for side 'b' only, B's)
    b_file, b_line  B's file/line when side == 'both' and they differ from
           A's (git mode: shifted lines); None otherwise
    var    the variable carried along this edge (None for pure control edges)
    path   attribute path when the difference is inside an object ('entry.expires')
    a, b   the variable's value on each side (encs) at this step (after it ran)
    edge   how we got here from the previous (newer) link
    note   short human text, e.g. 'best = next(iter(candidates))' (source line)
    """

    side: str
    seq: dict
    file: str
    line: int
    var: Optional[str] = None
    a: Optional[Enc] = None
    b: Optional[Enc] = None
    edge: Edge = Edge.DATA
    note: str = ""
    path: Optional[str] = None
    b_line: Optional[int] = None
    b_file: Optional[str] = None

    def to_json(self) -> dict:
        d = {"side": self.side, "seq": norm_seq(self.seq), "file": self.file, "line": self.line,
             "var": self.var, "a": self.a, "b": self.b, "edge": self.edge.value, "note": self.note}
        if self.path is not None:
            d["path"] = self.path
        _put_b(d, self.b_line, self.b_file)
        return d

    @classmethod
    def from_json(cls, d: dict) -> "ChainStep":
        return cls(side=d.get("side", "both"), seq=norm_seq(d.get("seq")), file=d.get("file", ""),
                   line=d.get("line", 0), var=d.get("var"), a=d.get("a"), b=d.get("b"),
                   edge=Edge(d.get("edge", "data")), note=d.get("note", ""), path=d.get("path"),
                   b_line=d.get("b_line"), b_file=d.get("b_file"))


@dataclass(slots=True)
class ChainOrigin:
    """Terminal of a chain: where the difference entered the program.

    file, line      A's location (B's when side == 'b')
    seq             {"a": int|None, "b": int|None} (always both keys)
    b_file, b_line  B's location when side == 'both' and it differs (git mode)
    """

    origin: Origin
    label: str
    file: str
    line: int
    side: str = "both"
    seq: dict = field(default_factory=dict)
    detail: dict = field(default_factory=dict)
    b_line: Optional[int] = None
    b_file: Optional[str] = None

    def to_json(self) -> dict:
        d = {"origin": self.origin.value, "label": self.label, "file": self.file, "line": self.line,
             "side": self.side, "seq": norm_seq(self.seq), "detail": self.detail}
        _put_b(d, self.b_line, self.b_file)
        return d

    @classmethod
    def from_json(cls, d: Optional[dict]) -> Optional["ChainOrigin"]:
        if d is None:
            return None
        return cls(origin=Origin(d["origin"]), label=d.get("label", ""), file=d.get("file", ""),
                   line=d.get("line", 0), side=d.get("side", "both"), seq=norm_seq(d.get("seq")),
                   detail=d.get("detail") or {}, b_line=d.get("b_line"), b_file=d.get("b_file"))


@dataclass(slots=True)
class CausalChain:
    """A causal chain from a start point back to an origin.

    key     'fork' | 'group:<divergence id>' | 'out:<a|b>:<step seq>'
    steps   newest -> oldest
    origin  terminal (None if the walk hit max_len / found nothing)
    truncated  True when the walk stopped at max_len

    JSON form (inside report "chains"): a LIST of step objects followed, if
    there is an origin, by one origin object (the only element that has an
    "origin" key). ``truncated`` is encoded as a final {"truncated": true}
    element only when True.
    """

    key: str
    steps: list = field(default_factory=list)  # list[ChainStep]
    origin: Optional[ChainOrigin] = None
    truncated: bool = False

    def to_json(self) -> list:
        out: list = [s.to_json() for s in self.steps]
        if self.origin is not None:
            out.append(self.origin.to_json())
        if self.truncated:
            out.append({"truncated": True})
        return out

    @classmethod
    def from_json(cls, key: str, items: list) -> "CausalChain":
        ch = cls(key=key)
        for it in items:
            if "origin" in it:
                ch.origin = ChainOrigin.from_json(it)
            elif it.get("truncated") and "side" not in it:
                ch.truncated = True
            else:
                ch.steps.append(ChainStep.from_json(it))
        return ch


__all__ = [
    "Side", "SIDES", "LoopInfo", "IterationNode", "LoopNode", "FrameTree", "TreeItem",
    "iter_tree_steps", "subtree_size", "AlignCtx", "StepPair", "CallPair", "FrameEnd", "LoopPair",
    "IterPair", "ExtraIteration", "LoopEnd", "Unmatched", "AlignedPair", "MATCHED_KINDS",
    "AlignmentIndex", "AlignedOrder", "norm_seq", "DivergenceKind", "BEHAVIORAL_KINDS", "Loc", "VarDiff", "Divergence", "Rejoin",
    "Region", "OutputFork", "ClassifyResult", "Origin", "ORIGIN_LABELS", "OriginMatch", "Edge",
    "ChainStep", "ChainOrigin", "CausalChain",
]
