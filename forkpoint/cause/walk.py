"""Backward causal walk (data + control dependence). SPEC 5.4.

FROZEN INTERFACE. Types (ChainStep, ChainOrigin, CausalChain, Edge, Origin)
live in forkpoint.datatypes.

Inputs available to the walker:
  * both traces, their VarIndex (value_at / value_after / last_write)
  * AlignmentIndex (a_seq <-> b_seq for matched Steps/Calls)
  * Comparator (normalized equality, masks)
  * DefUse over each side's sources (trace.source_text) -- in git mode the
    two sides have different sources; use the side's own DefUse
  * SrcMap (git mode CODE origins: a write line that is changed ->
    sources.code_origin)

First link (binding; ``VarIndex.value_at`` is the value BEFORE an event,
``value_after`` the value after it, and Step.delta is the step's effect):

  =================  ==============================  =========================
  start              first ChainStep                 then continue with
  =================  ==============================  =========================
  VALUE where=delta  the divergent step pair itself:  the uses of that step's
                     edge 'data', var = first         line (DefUse.at().uses),
                     differing var, a/b = its         compared with value_at
                     VarDiff values (value_after)     at the step (before it)
  VALUE where=args   the CallPair: edge 'param',      arg_names_for_param at
                     var = first differing param,     the caller's call site
                     seq = the Call seqs, line =
                     call-site line
  VALUE where=return the Return events: edge          names used by the
   / yield           'return', var None, a/b = the    return/yield expression
                     returned values                  at that step
  CONTROL            the branch-point step pair:      DefUse test_uses of the
                     edge 'control', var None,        branch line, compared
                     a/b None, note = test text       with value_at(branch
                                                      step) (before it)
  EXCEPTION          the raising step: edge 'data',   the raising line's uses
                     var None                         (value_at before it)
  EXTRA_CALL/        the anchor / branch step that    the controlling branch
  MISSING_CALL/      let it happen: edge 'control'    or loop header's
  EXTRA_ITERATION                                     test_uses
  output step        the writing step: edge 'data',   the uses of the writing
  (walk_output)      var None, note = source line     line (print/format/write
                                                      arguments)
  walk_from          the step at (a_seq, b_seq):      ``names`` if given, else
                     edge 'control' if control=True   the line's uses
                     else 'data'
  =================  ==============================  =========================

  The edge of every LATER link names how it was reached from the previous
  (newer) link. A start whose names are all equal before the step (e.g. a
  value produced by a call whose arguments are equal) ends immediately at an
  ORIGIN candidate for the start step itself (sources.match, else UNKNOWN):
  the chain is then [first link] + origin, never empty.

Walk (SPEC pseudo-code), from the first link with its names:
  * diffs = names whose value_at (A vs B, normalized) differ at the link
    (before it), in order of first difference; masked names are skipped.
  * per differing name n (frame fa/fb):
      - written in this frame (last_write on both sides before the point):
        if every use at the write line is equal across runs (and no callee
        return on that line differs) -> ORIGIN candidate at the write line
        (sources.match on its ast + typetags; no hit -> UNKNOWN);
        else append ChainStep(edge 'data', var=n, a/b = value_after the
        write) and continue from the write step with its uses;
        if the write line has a call whose return fed n -> jump into the
        callee's Return step (edge 'return') and continue with the names
        used by its return expression.
      - n is a parameter (VarIndex.is_param) -> ChainStep(edge 'param') and
        continue at the caller's call site with defuse.arg_names_for_param.
      - attribute path a.b (from VarDiff.path / defuse paths) -> find the
        last step where the fingerprint of a changed (object mutation, also
        in callees via 'mutates') -> 'data' edge with path set.
      - module global -> search the module frame's timeline (root frame /
        the frame whose code is the module of the function).
  * stop at max_len (default 32; 24 before round 4 and 12 before round 2, too short for chains
    through a loop and two helper calls) links -> truncated=True.
  * terminal classification: sources.match(stmt.node, typetags, displays)
    -> ChainOrigin, where typetags/displays describe the values the origin
    statement READS (value_at before the origin step, side A; side B when the
    chain is one-sided on B). INPUT: the walker sets
    detail.source_line (see cause/sources.py "source_line").
  * one-sided steps (inside a CONTROL gap) use side 'a'/'b' and seq of the
    other side None.

Refinements found with the bundled examples (INTERFACES D41):
  * at a write step ``x = f(...)`` reached for ``x``, a matched callee whose
    return differs is followed (edge 'return') BEFORE differing arguments;
  * argument names that have no value before the call-site step on either
    side (one-line comprehension variables) fall back to the line's uses;
  * ``_carry_start``: a matched in-place mutation of ``x`` whose value
    already differed before it steps back through earlier matched writes to
    the one where the difference entered (one link for a loop of appends);
  * a newest write that ran on one side only, when the other side's latest
    write is another statement, is linked one-sided at that write;
  * INPUT source_line counts header reads of the same reader (``_line_count``).

Fixer round 5 (INTERFACES D49):
  * ``x = Cls(...)`` (also ``[Cls(i) for ...]``, ``xs.append(Cls(i))``):
    when no matched callee return differs, the walk follows the latest
    matched ``__init__`` whose ``self`` differs at its end into its writes
    (``_ctor_self``);
  * a name bound by ``except E as e`` links to the raising step (the
    deepest frame's Raise with the same type and message), then its uses
    (``_caught_raise``);
  * no differing name at a step: a class attribute read as ``Cfg.LIMIT`` /
    ``self.LIMIT`` follows the class body that assigned it
    (``_class_attr``);
  * the receiver of a method called through a variable
    (``handler = getattr(self, ...); handler(x)``) links the binding
    statement (``_Cont`` kind 'bound', ``_bound_receiver``);
  * a call site is also matched by the callee's resolved value: a plain
    name holding ``<function q at ...>`` / ``<bound method q of ...>`` calls
    q (``m(r, n)`` in middleware closures; a bound method drops ``self``);
  * a parameter default whose default expression's names differ continues
    at the ``def``-line run that bound it (``lambda s, lab=lab: ...``);
  * ``_order_differs`` compares the TOP-level keys of dict displays (an
    order difference inside a nested set is not an insertion order);
  * when an instance display is cut before a field, its type comes from
    the class's own ``self.attr = <expr>`` assignments
    (``_static_field_type``), so ``for x in self.pending`` over a set is
    SET_ORDER;
  * sources.match also aliases VALUES: a parameter / variable / default
    holding the ``random`` / ``time`` module, a builtin such as
    ``<built-in function time>`` or a bound ``Random`` method is matched as
    that module's function (``sources.value_aliases``); a set reached by
    subscript (``for v in groups[g]``, ``defaultdict(set)``) is SET_ORDER
    (``sources.elem_type``).

Fixer round 6 (INTERFACES D50):
  * an exception thrown into a generator (``gen.throw(exc)``: the yield
    step's next events are a Resume and a Raise with no step between) is
    walked from the resumer's statement that threw it (``_thrower``);
  * a ROOT call that runs on one side only at this point (a test runner
    calling the tests of a shuffled suite) is linked to the latest earlier
    differing value whose display names the callee (``_dispatch_data``);
  * threads=all: a thread / pool worker's parameters continue at the
    statement of another thread that names the function without calling it
    (``Thread(target=worker, args=...)``, ``ex.submit(lookup, x)``:
    ``_spawn_site``), and a value read from a library call that waited for
    a worker (``f.result()``) is linked to that worker's return when the
    value shows it (``_worker_return``);
  * a TIME / RANDOM call that ran recorded code the walk came out of is a
    PATCHED source (``time.time = FrozenClock(t)``): the walk continues at
    the statement that built the patching object (``<Class>.__init__``), else
    ends UNKNOWN "... is patched ..." (``_patched_source``);
  * ``buf.getvalue()`` on a StringIO / BytesIO continues at the latest
    statement since ``buf`` was bound whose inputs or callee returns differ
    (``redirect_stdout(buf)`` + ``print``: ``_buffer_writer``);
  * inputs that differ only in a set's iteration order are followed last;
    when they are the only ones, a statement that consumes them in order
    is SET_ORDER (fields of such objects are assumed set-typed), else the
    callee that consumed them is followed; an UNKNOWN end at a step whose
    written value differs only in a set's order is SET_ORDER (``how``
    "held");
  * with --mask-time / --float-tol, a step whose inputs are equal only under
    the mask or tolerance switches the rest of that chain to exact
    comparisons (``_unmask``) instead of ending UNKNOWN (an
    ``int(time.time())`` window key);
  * git: a statement rewritten together with its neighbours (``xs = [...];
    print(f(xs))`` -> ``print(f([...]))``) is passed through (a CODE origin
    is kept as the fallback, ``_code_pass``) when the walk can continue at a
    differing callee return of the two frames (``_frame_callee_return``);
    element-wise callee calls are explained from the FIRST differing one
    (``_differing_return``); an output written by an unmatched step in each
    run is walked from both (``_output_counterpart``); an UNKNOWN end inside
    a function whose code changed is the function's first changed line
    (``_frame_code_origin``).

Fixer round 7 (INTERFACES D51):
  * an object carried through method calls that mutate it (``inv.apply(row)``
    -> ``self.receive`` / ``self.reserve``; a VM's ``handler(ins.arg)``) is
    followed past calls that cannot have written the attributes the
    statement reads (``_carried_call`` / ``_may_write``: the value is
    unchanged by the call, or no store in the callees reaches those
    attributes), instead of ending at the first mutating call; only those
    attributes are compared (``_attr_reads``, ``_fields_read_equal``) and
    followed (``_Cont.attrs``): a ``uuid4()`` field of the same object that
    differs too is not the cause of a differing ``batch.started``;
  * a dataclass / class-body field default (``capacity: int = 3``, a
    ``default_factory=``) is followed into the class body
    (``_class_default``; decorated classes included), so git mode ends at
    CODE on the changed declaration and run mode at the factory's TIME /
    RANDOM call;
  * a value received from a generator expression or a generator that
    yields what it pulled from another one (``(r for r in recs if ...)``,
    a grouping generator) is followed hop by hop to the producer's yield
    (``_yield_link`` / ``_comp_item``), and a ``for`` header over a
    generator to the first differing (or one-sided) yield
    (``_iter_source``);
  * ``Path(p).read_text()`` / ``open(p)`` whose only differing input is the
    path is the file read (``sources.path_names``), and
    ``os.path.exists(p)`` / ``Path.exists()`` is the file-system state
    (INPUT ``detail.fs_state``);
  * a statement reading several ``sys.argv`` items names the one that
    differs (``_other_argv``, ENV ``detail.indexes``);
  * VALUE fork re-selection: the fork's chain is the output chain from the
    re-selected value on (``_chain_suffix``), and when no differing value
    lies on the output's chain the OUTPUT divergence is the fork
    (``_copy_chain``);
  * ``build_chains`` also walks one chain per Also row (kind, group) that
    has none (the fork's branch again in a later iteration), so the row can
    say "(same origin)";
  * consecutive links that look the same (side, file, line, variable, path
    and both values equal; e.g. ``t[i] = sum(<genexpr>)`` is two steps of
    one statement, before and after the generator ran) collapse into the
    newer one (``collapse_repeats``, applied by ``build_chains`` to every
    chain after the fork re-selection, which still sees every step).

Chain keys: 'fork' (headline fork), 'group:<divergence id>' (each group head,
max 20), 'out:<a|b>:<step seq>' (each output-writing step whose text differs,
from ``report.build.differing_output_steps``, max 200; both sides' steps get
their own key).

Git mode: a ChainStep / ChainOrigin with side 'both' whose B line or file
differs from A's sets b_line / b_file.
"""

from __future__ import annotations

import ast
import re
from bisect import bisect_left
from typing import Iterable, Optional

from forkpoint.align.normalize import Comparator
from forkpoint.datatypes import (  # noqa: F401  (re-exports)
    AlignmentIndex, CausalChain, ChainOrigin, ChainStep, ClassifyResult, Divergence, Edge, Origin,
)
from forkpoint.tracefile.model import (Call, Output, Raise, Resume, Return, Step, Trace, enc_display, enc_identical,
                                       enc_type)
from forkpoint.tracefile.varindex import VarIndex

DEFAULT_MAX_LEN = 32
#: label of an UNKNOWN origin at a step during which another thread ran (threads=all)
THREAD_LABEL = ("unknown origin: changed by another thread while this step ran "
                "(thread scheduling differs between the runs)")
MAX_GROUP_CHAINS = 20
MAX_OUTPUT_CHAINS = 200

#: bounds that keep one walk cheap on huge traces
_SCAN_CAP = 20000  # frame items scanned when looking for a controlling step
_HOP_CAP = 256  # frames climbed when looking for a controlling step
_ITER_CAP = 400  # walk iterations per chain (collapsed recursion hops included)
#: typetags of mutable containers (a default argument of these types is shared between calls)
_MUTABLE_TYPETAGS = frozenset({"list", "dict", "set", "bytearray", "defaultdict", "OrderedDict", "Counter", "deque"})
#: calls that write output themselves (any other output attributed to a step was written by library code)
_DIRECT_WRITERS = frozenset({"print", "write", "writelines", "pprint", "pp", "display", "echo", "secho"})
#: compound statements (their body lines are separate statements)
_COMPOUND = tuple(t for t in (getattr(ast, n, None) for n in (
    "If", "For", "AsyncFor", "While", "With", "AsyncWith", "Try", "TryStar", "FunctionDef", "AsyncFunctionDef",
    "ClassDef", "Match")) if t is not None)
#: dict-like typetags whose hash ignores insertion order (an order-only difference is followed)
_ORDERED_MAPS = frozenset({"dict", "defaultdict", "OrderedDict", "Counter"})


class _Cont:
    """How the walk continues after a link.

    kind 'uses'   compare ``names`` (None = the uses of the line) just before
                  the step pair (a, b); ``var`` = the variable this link wrote
                  (callee-mutation rule); ``exclude`` = A-side Call seqs never
                  to re-enter (the callee the walk came out of)
    kind 'ctl'    one-sided event (side, seq): continue at its controlling step
    kind 'origin' end at an origin candidate for the events (a, b)
    kind 'default' the parameter ``var`` of the Calls (a, b) was not passed:
                  follow mutations of the default object, else the def line
    kind 'origin_obj' end at the ready-made ChainOrigin ``obj``
    kind 'bound'  the receiver param of a method called through the variable
                  ``var`` (a bound method) at the call-site steps (a, b):
                  continue at the binding of ``var``
    """

    __slots__ = ("kind", "a", "b", "names", "var", "exclude", "side", "seq", "obj", "attrs")

    def __init__(self, kind: str, a=None, b=None, names=None, var=None, exclude=frozenset(), side=None,
                 seq=None, obj=None, attrs=None) -> None:
        self.kind, self.a, self.b, self.names, self.var = kind, a, b, names, var
        self.exclude, self.side, self.seq = exclude, side, seq
        self.obj = obj  # kind 'origin_obj': a ready ChainOrigin
        self.attrs = attrs  # kind 'uses': the attributes of ``var`` the walk follows (fixer round 7)


def _uses(a, b, names=None, var=None, exclude=frozenset(), attrs=None) -> _Cont:
    return _Cont("uses", a, b, names, var, exclude, attrs=attrs)


def _ctl(side: str, seq: int) -> _Cont:
    return _Cont("ctl", side=side, seq=seq)


def _literal_items(disp: str) -> Optional[list]:
    """The items of a list / tuple / set display (``['a.txt', 'b.txt']``),
    or None when the display is cut (``…``) or not a literal."""
    if not disp or "…" in disp or disp[:1] not in "[({":
        return None
    try:
        v = ast.literal_eval(disp)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    if isinstance(v, (list, tuple, set, frozenset)):
        return list(v)
    if isinstance(v, dict):
        return list(v.items())
    return None


class CausalWalker:
    """Backward walker over two aligned traces."""

    def __init__(self, trace_a: Trace, trace_b: Trace, index: AlignmentIndex, comparator: Comparator, *,
                 varindex_a: Optional[VarIndex] = None, varindex_b: Optional[VarIndex] = None,
                 srcmap=None, max_len: int = DEFAULT_MAX_LEN) -> None:
        self.trace_a = trace_a
        self.trace_b = trace_b
        self.index = index
        self.comparator = comparator
        self.va = varindex_a or VarIndex(trace_a)
        self.vb = varindex_b or VarIndex(trace_b)
        self.srcmap = srcmap
        self.max_len = max_len
        #: output fork used by EXIT walks (build_chains sets it; else computed lazily)
        self.output_fork = None
        self._of_done = False
        self._items_cache: dict = {}
        self._steps_cache: dict = {}
        self._names_cache: dict = {}
        self._modules: dict = {}
        self._du_cache: dict = {}
        self._switches: dict = {}  # side -> seqs of T (thread switch) events
        self._code_pass: list = []  # git: changed lines a walk passed through (``_run``)

    # ================================================================ public
    def walk_divergence(self, div: Divergence, key: str) -> CausalChain:
        """Chain explaining one divergence (CONTROL uses control dependence;
        VALUE its vars; EXCEPTION the raising line's uses; EXTRA_CALL/
        MISSING_CALL/EXTRA_ITERATION the branch/loop condition that let it
        happen; EXIT/OUTPUT delegate to walk_output of the output fork)."""
        from forkpoint.datatypes import DivergenceKind as K

        det = div.detail or {}
        sa = div.a.seq if div.a is not None else None
        sb = div.b.seq if div.b is not None else None
        if div.kind is K.VALUE:
            return self._walk_value(div, key, sa, sb)
        if div.kind is K.CONTROL:
            bs = det.get("branch_seq") or {}
            ba, bb = bs.get("a"), bs.get("b")
            if ba is not None and bb is not None:
                return self._start_control(key, ba, bb, det.get("test") or "")
            if (ba is None) != (bb is None) and self._changed_at("a" if ba is not None else "b",
                                                                   ba if ba is not None else bb):
                # git mode: a branch statement that exists in one revision only (an added early
                # return): the branch itself is the CODE origin
                pa, pb = ba, bb
                return self._finish(key, [self._link(pa, pb, Edge.CONTROL)], self._code_origin(pa, pb), False)
            for side, seq in (("a", sa), ("b", sb)):
                if self._is_step(side, seq) and self.index.other(side, seq) is None:
                    return self._run(key, None, _ctl(side, seq))
            return self.walk_from(sa, sb, None, key, control=True)
        if div.kind is K.EXCEPTION:
            raiser = "b" if det.get("b") and not det.get("a") else "a"
            seq, other = (sb, sa) if raiser == "b" else (sa, sb)
            if seq is None:
                return self.walk_from(sa, sb, None, key)
            q = self._thrower(raiser, seq)
            if q is not None:
                # thrown INTO a generator (``gen.throw(exc)``) at its yield: the cause is the
                # statement that threw it, in the code that resumed the generator
                o = self.index.other(raiser, q)
                pa, pb = (q, o) if raiser == "a" else (o, q)
                if pa is not None and pb is not None and not (self._is_step("a", pa) and self._is_step("b", pb)):
                    pa, pb = (q, None) if raiser == "a" else (None, q)
                return self._start_at(key, pa, pb, Edge.DATA)
            if other is not None and self.index.other(raiser, seq) == other:
                xa, xb = det.get("a") or {}, det.get("b") or {}
                if xa and xb and xa.get("type") == xb.get("type"):
                    # the same exception on both sides, handled differently (a context manager's
                    # __exit__ suppresses it in one run only): follow the handler call whose
                    # result differs
                    res = self._handler_return(sa, sb)
                    if res is not None:
                        links, cont = res
                        return self._run(key, links[0], cont)
                return self._start_at(key, sa, sb, Edge.DATA)
            pa, pb = (seq, None) if raiser == "a" else (None, seq)
            return self._start_at(key, pa, pb, Edge.DATA)
        if div.kind in (K.EXTRA_CALL, K.MISSING_CALL, K.EXTRA_ITERATION):
            side = div.side if div.side in ("a", "b") else ("b" if div.kind is K.EXTRA_CALL else "a")
            seq = sb if side == "b" else sa
            if seq is None:
                return self.walk_from(sa, sb, None, key, control=True)
            ctl = self._controller(side, seq, self_check=div.kind is K.EXTRA_ITERATION)
            if ctl is None:
                pa, pb = (seq, None) if side == "a" else (None, seq)
                if self._is_step(side, seq):
                    chain = self._finish(key, [self._link(pa, pb, Edge.CONTROL)], self._origin(pa, pb), False)
                else:
                    hit = self._dispatch_data(side, seq)
                    if hit is not None:
                        # a root call made by unrecorded code (a test runner iterating a suite): the
                        # recorded value that lists the callee in another order is its cause
                        qa, qb, name = hit
                        return self._start_at(key, qa, qb, Edge.DATA, names=[name], var=name)
                    chain = CausalChain(key=key, origin=self._unknown_origin(side, seq))
            else:
                chain = self._start_control(key, ctl[0], ctl[1], "")
            if chain.origin is not None and chain.origin.origin is Origin.CODE:
                return chain  # the controlling condition itself changed (both lines known)
            code = self._code_only_site(side, seq)
            if code is not None:
                # git: the call site / loop exists in one revision only (an added import, a loop
                # rewritten as a comprehension): the changed line is the CODE origin
                pa, pb = (code, None) if side == "a" else (None, code)
                return self._finish(key, [self._link(pa, pb, Edge.CONTROL)], self._code_origin(pa, pb), False)
            return chain
        # OUTPUT: the step that wrote the first differing character; EXIT: the output fork's
        if div.kind is K.OUTPUT:
            if sa is not None:
                return self.walk_output("a", sa, key)
            if sb is not None:
                return self.walk_output("b", sb, key)
        of = self._output_fork()
        if of is not None:
            if of.a_seq is not None:
                return self.walk_output("a", of.a_seq, key)
            if of.b_seq is not None:
                return self.walk_output("b", of.b_seq, key)
        return self.walk_from(sa, sb, None, key)

    def walk_output(self, side: str, step_seq: int, key: Optional[str] = None) -> CausalChain:
        """Chain for the output written by a step (side 'a'|'b', its seq):
        start names = uses of the step's print/format/write arguments.
        key defaults to 'out:<side>:<step_seq>'."""
        key = key or f"out:{side}:{step_seq}"
        t = self._t(side)
        seq = step_seq
        if not self._is_step(side, seq):
            ev = t.events[seq] if 0 <= seq < len(t.events) else None
            if (t.truncated and isinstance(ev, Output) and not ev.fid and ev.step is None
                    and seq > (t.steps[-1].seq if t.steps else -1)):
                # written after --max-steps stopped the recording: the code that produced it
                # was not recorded, so no recorded step is its cause (located at the last step)
                o = self._unknown_origin(side, t.steps[-1].seq if t.steps else seq)
                o.label = "written after the recording stopped (--max-steps); its cause was not recorded"
                return CausalChain(key=key, origin=o)
            # an O event without a step (e.g. a traceback printed after unwinding): the last step before it
            st = t.step_at_or_before(seq) if 0 <= seq < len(t.events) else None
            if st is None:
                return CausalChain(key=key, origin=self._unknown_origin(side, seq))
            seq = st.seq
        other = self.index.other(side, seq)
        if other is None:
            # git mode: the writing statement was refactored, so the aligner could not pair it
            # (``for o in orders: invoices.append(...)`` + ``print(render(invoices))`` became
            # ``print(render([... for o in orders]))``): pair it with the statement that wrote
            # the same output line in the other run, so the walk follows the data both used
            other = self._output_counterpart(side, seq)
        pa, pb = (seq, other) if side == "a" else (other, seq)
        if seq == step_seq and self._library_writes(side, seq):
            # (an O event outside any recorded frame -- a traceback printed while unwinding -- walks
            # from the last step instead: the step that raised)
            return self._library_output(key, side, seq, pa, pb)
        return self._start_at(key, pa, pb, Edge.DATA)

    def _output_counterpart(self, side: str, seq: int) -> Optional[int]:
        """Git mode: the unmatched step of the other run that wrote the same
        output line (by position in the stream) as the unmatched writing step
        ``seq``, when the two steps run in matched frames and at least one of
        them is on a changed line. None otherwise."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return None
        t, ot = self._t(side), self._t("b" if side == "a" else "a")
        oside = "b" if side == "a" else "a"
        mine = [o for o in t.outputs if o.step == seq]
        if not mine:
            return None
        o = mine[0]
        text = t.stdout if o.stream == "1" else t.stderr
        otext = ot.stdout if o.stream == "1" else ot.stderr
        line_no = text.count("\n", 0, o.offset)
        pos = 0
        for _ in range(line_no):
            pos = otext.find("\n", pos)
            if pos < 0:
                return None
            pos += 1
        cand = None
        for oo in ot.outputs:
            if oo.stream == o.stream and oo.offset <= pos < oo.offset + max(1, len(oo.text)):
                cand = oo
                break
        if cand is None or cand.step is None or not self._is_step(oside, cand.step):
            return None
        oseq = cand.step
        if self.index.other(oside, oseq) is not None:
            return None
        fa = t.frames.get(t.events[seq].fid)
        fb = ot.frames.get(ot.events[oseq].fid)
        if fa is None or fb is None or self.index.other(side, fa.call.seq) != fb.call.seq:
            return None
        if not (self._changed_at(side, seq) or self._changed_at(oside, oseq)):
            return None
        return oseq

    def _library_writes(self, side: str, seq: int) -> bool:
        """True when the output attributed to step ``seq`` was written by
        unrecorded (library) code the statement called: the statement has no
        direct write of its own (``print``, ``.write``/``.writelines``,
        ``os.write``, ``pprint``)."""
        info = self._info(side, seq)
        if info.node is None:
            return False
        from forkpoint.cause.defuse import header_nodes

        for part in header_nodes(info.node):
            if not isinstance(part, ast.AST):
                continue
            for n in ast.walk(part):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                if name in _DIRECT_WRITERS:
                    return False
        return True

    def _library_output(self, key: str, side: str, seq: int, pa, pb) -> CausalChain:
        """Chain for output written by library code (unittest's dots, a test
        runner's summary, logging): the link is the user statement that called
        the library; when a callback of the user's code that the library ran
        during that statement ended differently (an exception vs a return, or
        another return value: a failing test), the walk continues inside it;
        else, when the statement passes differing data to the library, the
        ordinary walk of its uses; else the origin is UNKNOWN labelled
        "written by library code called from <statement>" (detail
        ``library: true``; the library's own steps are not recorded)."""
        file, line = self._t(side).file_line(seq)
        text = self._du(side).at(file, line).text
        first = self._link(pa, pb, Edge.DATA)
        if pa is not None and pb is not None:
            for ca, cb in self._callee_pairs(pa, pb):
                fra, frb = self.trace_a.frames.get(ca.fid), self.trace_b.frames.get(cb.fid)
                if fra is None or frb is None:
                    continue
                ra, rb = fra.end, frb.end
                if type(ra) is type(rb) and (not isinstance(ra, Return)
                                             or self.comparator.equal(ra.value, rb.value)):
                    continue
                qa = self._step_before("a", fra.fid, ra.seq if ra is not None else fra.last_seq + 1)
                qb = self._step_before("b", frb.fid, rb.seq if rb is not None else frb.last_seq + 1)
                if qa is None or qb is None:
                    continue
                link = self._link(qa, qb, Edge.RETURN, va=getattr(ra, "value", None), vb=getattr(rb, "value", None))
                chain = self._run(key, first, self._return_cont(qa, qb))
                chain.steps.insert(1, link)
                if len(chain.steps) > self.max_len:
                    del chain.steps[self.max_len:]
                    chain.truncated, chain.origin = True, None
                return chain
            if self._differing(pa, pb, self._line_uses(pa, pb)):
                # the statement hands differing data to the library (``logging.info(msg)``)
                return self._start_at(key, pa, pb, Edge.DATA)
        elif self._is_step(side, seq):
            return self._start_at(key, pa, pb, Edge.DATA)  # one-sided: its control dependence
        o = ChainOrigin(origin=Origin.UNKNOWN, label=f"written by library code called from `{text}`; the library's "
                                                     f"own steps are not recorded",
                        file=file, line=line, side="both" if pa is not None and pb is not None else side,
                        seq={"a": pa, "b": pb}, detail={"library": True})
        if pa is not None and pb is not None:
            fb, lb = self.trace_b.file_line(pb)
            if lb != line:
                o.b_line = lb
            if fb != file:
                o.b_file = fb
        return self._finish(key, [first], o, False)

    def walk_from(self, a_seq: Optional[int], b_seq: Optional[int], names: Optional[Iterable[str]], key: str,
                  *, control: bool = False) -> CausalChain:
        """Generic walk from a (possibly one-sided) point with explicit names."""
        if a_seq is None and b_seq is None:
            raise ValueError("walk_from needs at least one seq")
        pa = a_seq if self._is_step("a", a_seq) else None
        pb = b_seq if self._is_step("b", b_seq) else None
        if pa is None and pb is None:
            # not Steps (Call / Return events): the latest steps at or before them
            sa = self.trace_a.step_at_or_before(a_seq) if a_seq is not None else None
            sb = self.trace_b.step_at_or_before(b_seq) if b_seq is not None else None
            pa = sa.seq if sa is not None else None
            pb = sb.seq if sb is not None else None
            if pa is None and pb is None:
                side = "a" if a_seq is not None else "b"
                return CausalChain(key=key, origin=self._unknown_origin(side, a_seq if side == "a" else b_seq))
        names = None if names is None else sorted(set(names))
        return self._start_at(key, pa, pb, Edge.CONTROL if control else Edge.DATA, names=names)

    # ============================================================ starts
    def _start_at(self, key: str, pa, pb, edge: Edge, names=None, var=None, va=None, vb=None,
                  path=None) -> CausalChain:
        first = self._link(pa, pb, edge, var=var, va=va, vb=vb, path=path)
        if pa is not None and pb is not None:
            cont = _uses(pa, pb, names, var)
        else:
            cont = _ctl("a" if pa is not None else "b", pa if pa is not None else pb)
        return self._run(key, first, cont)

    def _start_control(self, key: str, pa: int, pb: int, test: str) -> CausalChain:
        """A control link at a branch step pair, then the branch condition's
        inputs (Call events -- a CONTROL at the start of a frame -- use the
        callers' call-site steps)."""
        if not (self._is_step("a", pa) and self._is_step("b", pb)):
            pa, pb = self._caller_step_pair(pa, pb)
            if pa is None or pb is None:
                if pa is None and pb is None:
                    return CausalChain(key=key, origin=self._unknown_origin("a", 0))
                return self.walk_from(pa, pb, None, key, control=True)
        first = self._link(pa, pb, Edge.CONTROL)
        return self._run(key, first, _uses(pa, pb, self._test_names(pa, pb)))

    def _walk_value(self, div: Divergence, key: str, sa, sb) -> CausalChain:
        det = div.detail or {}
        where = det.get("where", "delta")
        v = div.vars[0] if div.vars else None
        if sa is None or sb is None:
            return self.walk_from(sa, sb, None, key)
        ta, tb = self.trace_a, self.trace_b
        ea, eb = ta.events[sa], tb.events[sb]
        if where == "args" and isinstance(ea, Call) and isinstance(eb, Call):
            name = v.name if v is not None else None
            first = self._link(sa, sb, Edge.PARAM, var=name, va=v.a if v else None, vb=v.b if v else None,
                               path=(v.path or self._path(name, v.a, v.b)) if v else None)
            return self._run(key, first, _Cont("param", ea.seq, eb.seq, var=name))
        if where == "return" and isinstance(ea, Return) and isinstance(eb, Return):
            qa = self._return_step("a", ea.fid, ea.seq)
            qb = self._return_step("b", eb.fid, eb.seq)
            first = self._return_link(ea, eb, qa, qb)
            if qa is None or qb is None:
                return self._finish(key, [first], self._origin(sa, sb), False)
            return self._run(key, first, self._return_cont(qa, qb))
        if not (self._is_step("a", sa) and self._is_step("b", sb)):
            return self.walk_from(sa, sb, None, key)
        if where == "yield":
            first = self._link(sa, sb, Edge.RETURN, va=v.a if v else None, vb=v.b if v else None)
            return self._run(key, first, _uses(sa, sb))
        if v is None:
            return self._start_at(key, sa, sb, Edge.DATA)
        return self._start_at(key, sa, sb, Edge.DATA, var=v.name, va=v.a, vb=v.b,
                              path=v.path or self._path(v.name, v.a, v.b))

    # ============================================================ the walk
    def _run(self, key: str, first: Optional[ChainStep], cont: _Cont) -> CausalChain:
        saved = getattr(self, "_code_pass", None)
        saved_cmp = self.comparator
        self._code_pass = []
        try:
            chain = self._run_inner(key, first, cont)
            o = chain.origin
            if self._code_pass and o is not None and o.origin is Origin.UNKNOWN:
                # git mode: the walk passed changed lines whose inputs already differed and then
                # found no cause: the oldest changed line passed is the best explanation
                chain.origin = self._code_pass[-1]
            elif o is not None and o.origin is Origin.UNKNOWN and not o.detail:
                code = self._frame_code_origin(o)
                if code is not None:
                    chain.origin = code
            return chain
        finally:
            self._code_pass = saved
            self.comparator = saved_cmp

    def _run_inner(self, key: str, first: Optional[ChainStep], cont: _Cont) -> CausalChain:
        steps: list = [first] if first is not None else []
        seen: set = set()
        origin = None
        truncated = False
        for _ in range(_ITER_CAP):
            sig = (cont.kind, cont.a, cont.b, cont.side, cont.seq, cont.var,
                   tuple(cont.names) if cont.names is not None else None)
            if sig in seen:  # a cycle (defensive): end at the current point
                origin = self._origin_for(cont)
                break
            seen.add(sig)
            res = self._advance(cont)
            if isinstance(res, ChainOrigin):
                res = self._through_seed(res)
            if isinstance(res, ChainOrigin):
                origin = res
                break
            links, cont = res
            for ln in links:
                if steps and self._same_hop(steps[-1], ln):
                    continue  # recursion: one link per repeated call site
                if len(steps) >= self.max_len:
                    truncated = True
                    break
                steps.append(ln)
            if truncated:
                break
        else:
            truncated = True
        return self._finish(key, steps, origin, truncated)

    @staticmethod
    def _same_hop(prev: ChainStep, ln: ChainStep) -> bool:
        return (prev.edge is Edge.PARAM and ln.edge is Edge.PARAM and prev.file == ln.file
                and prev.line == ln.line and prev.var == ln.var and prev.side == ln.side)

    @staticmethod
    def _finish(key: str, steps: list, origin, truncated: bool) -> CausalChain:
        return CausalChain(key=key, steps=steps, origin=None if truncated else origin, truncated=truncated)

    def _origin_for(self, cont: _Cont) -> ChainOrigin:
        if cont.kind == "ctl":
            pa, pb = (cont.seq, None) if cont.side == "a" else (None, cont.seq)
            return self._origin(pa, pb)
        return self._origin(cont.a, cont.b)

    def _advance(self, c: _Cont):
        """One walk step: (new links, next continuation) or a ChainOrigin."""
        if c.kind == "origin":
            return self._origin(c.a, c.b)
        if c.kind == "origin_obj":
            return c.obj
        if c.kind == "param":  # continue a param link: a closure variable, else the callers' call sites
            ca, cb = self.trace_a.events[c.a], self.trace_b.events[c.b]
            if c.var is not None:
                free = self._free_var(c.var, ca, cb)
                if free is not None:
                    return free
            return [], self._param_cont(ca, cb, c.var)
        if c.kind == "bound":  # the receiver of a method called through a variable
            res = self._bound_receiver(c.var, c.a, c.b)
            return res if isinstance(res, tuple) else ([], res)
        if c.kind == "default":  # a parameter that got its default value
            return self._default_value(c.var, self.trace_a.events[c.a], self.trace_b.events[c.b])
        if c.kind == "ctl":
            side, seq = c.side, c.seq
            pa, pb = (seq, None) if side == "a" else (None, seq)
            if self._changed_at(side, seq):
                return self._code_origin(pa, pb)
            ctl = self._controller(side, seq)
            if ctl is None:
                return self._origin(pa, pb)
            qa, qb = ctl
            raised = self._raise_in(qa, qb)
            if raised is not None:  # the gap exists because a callee raised on one side only
                qa, qb = raised
                return [self._link(qa, qb, Edge.CONTROL)], _uses(qa, qb)
            return [self._link(qa, qb, Edge.CONTROL)], _uses(qa, qb, self._test_names(qa, qb))
        pa, pb = c.a, c.b
        if self._changed_at("a", pa) or self._changed_at("b", pb):
            # git mode: a changed statement is the origin when it made the difference itself
            # (its inputs are equal); when values that already differed flow through it (a
            # refactored line on the data path of an older change), the walk passes through and
            # keeps it as the fallback origin (``_run``: used when the walk ends at UNKNOWN)
            res = None
            if pa is not None and pb is not None and c.kind == "uses":
                # a refactored statement: a callee both revisions call on it (paired by the
                # aligner) and whose result differs carries the difference (the names a
                # refactor renames or inlines are no evidence either way)
                res = self._callee_return(pa, pb, c.exclude, loop_header=self._is_for_header(pa))
                if res is None and self._names_rewritten(pa, pb):
                    # the statement's names do not correspond (a loop of appends became a
                    # comprehension): the matched calls the frames made for it
                    res = self._frame_callee_return(pa, pb, c.exclude)
            if res is None:
                res = self._advance_uses(c)
            code = self._code_origin(pa, pb)
            if isinstance(res, ChainOrigin) or not self._passes_through(pa, pb, res):
                return code
            self._code_pass.append(code)
            return res
        return self._advance_uses(c)

    def _names_rewritten(self, pa: int, pb: int) -> bool:
        """True when the two statements of a changed step pair read different
        sets of names (one revision reads a name the other does not)."""
        ua = set(self._info("a", pa).uses or ())
        ub = set(self._info("b", pb).uses or ())
        return ua != ub

    @staticmethod
    def _passes_through(pa, pb, res) -> bool:
        """True when the walk can leave a changed step pair on two-sided
        evidence: both steps are known and the next links / continuation are
        matched on both sides (a differing name bound in both runs, a paired
        callee whose result differs). A name that only one revision has (a
        renamed or inlined local) or a one-sided write is no evidence that the
        difference is older than the change."""
        if pa is None or pb is None:
            return False
        links, cont = res
        if any(getattr(ln, "side", "both") != "both" for ln in links):
            return False
        return cont.kind != "ctl" and (cont.kind != "uses" or (cont.a is not None and cont.b is not None))

    def _advance_uses(self, c: _Cont):
        """``_advance`` for kind 'uses' (after the git-mode changed-line check)."""
        pa, pb = c.a, c.b
        # 1. a variable this step changed only through a callee (object mutation)
        if c.var is not None:
            res = self._callee_mutation(pa, pb, c.var, c.exclude)
            if res is not None:
                return res
        # 1a. ``from mod import var``: the value is mod's global, written in mod's module frame
        if c.var is not None:
            res = self._import_source(pa, pb, c.var)
            if res is not None:
                return res
        # 1b. ``var = f(...)``: the value IS the callee's return -- follow it into
        #     the callee even when arguments differ too (SPEC 5.4: "jump into
        #     callee return step"); the callee leads back out through its
        #     parameters when the arguments are the real cause.
        if c.var is not None and c.var in self._info("a", pa).defs:
            skip = self._unrelated_field_calls(pa, c.attrs)
            res = self._callee_return(pa, pb, c.exclude, loop_header=self._is_for_header(pa), skip=skip)
            if res is not None:
                return res
            # ``t = Ticket(0)``: the new object is what ``__init__`` made of ``self``
            res = self._ctor_self(pa, pb, c.exclude)
            if res is not None:
                return res
            if c.attrs:
                # ``batch = Batch(...)`` reached for ``batch.started``: the dataclass field's
                # declaration (``started: float = field(default_factory=time.time)``)
                res = self._class_default(pa, pb, c.attrs)
                if res is not None:
                    return res
            # ``except AppError as e:``: the exception object comes from the raise that got here
            res = self._caught_raise(pa, pb, c.var)
            if res is not None:
                return res
            # ``for v in gen()`` / ``v = next(it)``: the value is a generator's differing yield;
            # ``res = await asyncio.gather(*tasks)``: a differing return of an awaited coroutine
            res = self._resumed_yield(pa, pb) or self._awaited_return(pa, pb)
            if res is not None:
                return res
        # 2. the step's inputs that differ just before it ran
        names = c.names if c.names is not None else self._line_uses(pa, pb)
        diffs = self._differing(pa, pb, names)
        if not diffs and c.names is not None and self._all_unbound(pa, pb, c.names):
            # argument names bound by the step itself (``[f(s) for s in xs]``:
            # ``s`` is a comprehension variable): their inputs are the line's uses
            diffs = self._differing(pa, pb, [n for n in self._line_uses(pa, pb) if n not in c.names])
        if not diffs and self.comparator.float_tol:
            # --float-tol: the inputs are equal only within the tolerance, yet this step's value (or
            # branch) differs: the sub-tolerance difference is the cause, follow it exactly
            diffs = self._differing(pa, pb, names, exact=True)
        if diffs:
            if self._reads_other_file(pa, pb, diffs):
                return self._origin(pa, pb)
            if len(diffs) > 1:
                # inputs that differ only in a set's iteration order last: a value derived from
                # them (``tags = ", ".join(product.tags)``) leads to where the order was consumed
                oo = {d[1] for d in diffs if self._order_only_name(pa, pb, d[1])}
                if oo and len(oo) < len(diffs):
                    diffs = [d for d in diffs if d[1] not in oo] + [d for d in diffs if d[1] in oo]
            if self._order_only(pa, pb, diffs):
                o = self._origin(pa, pb, assume_sets=frozenset(d[1] for d in diffs))
                if o.origin is Origin.SET_ORDER:
                    return o  # this statement consumes the set in order (``", ".join(item.tags)``)
                # the inputs hold the same items in another iteration order (an object holding a
                # set: ``label(p)`` with ``p.tags`` a set): where they were built is not the
                # cause, the callee that consumed them in order is (``", ".join(item.tags)``)
                res = self._callee_return(pa, pb, c.exclude, loop_header=self._is_for_header(pa))
                if res is not None:
                    return res
            return self._follow(pa, pb, diffs[0])
        # 2b. a class attribute read through the class or an instance (``Cfg.LIMIT``, ``self.LIMIT``)
        res = self._class_attr(pa, pb)
        if res is not None:
            return res
        # 3. a callee on this line returned (or a generator it resumed yielded) something different,
        #    or a constructor built a different object (``items.append(Ticket(i))``)
        res = self._callee_return(pa, pb, c.exclude, loop_header=self._is_for_header(pa))
        if res is None:
            res = self._ctor_self(pa, pb, c.exclude)
        if res is None:
            # ``cache = LRU()`` of a @dataclass (its generated ``__init__`` is not recorded): a
            # field default that differs in the class body (``capacity: int = 3``)
            res = self._class_default(pa, pb)
        if res is not None:
            return res
        res = self._resumed_yield(pa, pb) or self._awaited_return(pa, pb)
        if res is None and self._is_for_header(pa):
            # ``for user, grp in groupby(recs, ...)``: a library iterator read ahead from a
            # generator; the items the frame's generators delivered so far
            res = self._iter_source(pa, pb)
        if res is not None:
            return res
        res = (self._patched_source(pa, pb, c.exclude) or self._worker_return(pa, pb)
               or self._buffer_writer(pa, pb))
        if res is not None:
            return res
        o = self._origin(pa, pb)
        if o.origin is Origin.UNKNOWN:
            name = self._order_only_write(pa, pb)
            if name is not None:
                # the value differs only in the iteration order of a set it holds (an object
                # built from a set: ``self.tags = tags``), not in its items
                from forkpoint.datatypes import ORIGIN_LABELS

                o.origin = Origin.SET_ORDER
                o.label = ORIGIN_LABELS[Origin.SET_ORDER]
                o.detail = {"name": name, "typetag": "set", "how": "held"}
                return o
        if o.origin is Origin.UNKNOWN and self._unmask():
            # --mask-time / --float-tol: the inputs are equal only under the mask or tolerance,
            # yet the step's value differs: the masked difference (``int(time.time())`` used
            # as a key) is the cause; the rest of this walk compares values exactly
            return self._advance_uses(c)
        return o

    def _patched_source(self, pa: int, pb: int, exclude):
        """A clock / generator call (``time.time()``, ``random.random()``) that
        ran RECORDED code at this step -- the walk came out of that callee
        (``exclude``) through one of its parameters: the function was patched
        (``time.time = FrozenClock(t)``, ``random.random = fake``), so the
        line is not a TIME / RANDOM origin. The patched object's state is the
        cause: continue at the statement that constructed it (the latest
        ``<Class>.__init__`` call on each side, its uses: ``FrozenClock(frozen)``)
        or end UNKNOWN with a label that says the source is patched. None
        when the step is not such a call."""
        from forkpoint.cause import sources

        if not exclude or pa is None or pb is None:
            return None
        ta, tb = self.trace_a, self.trace_b
        ev = ta.events[pa]
        info = self._du("a").at(ta.code_of(ev.fid).file, ev.line)
        if info is None or info.node is None:
            return None
        tt, disp = self._reads("a", ev.fid, info, pa)
        m = sources.match(info.node, tt, disp, self._du("a").imports(info.file))
        if m is None or m.origin not in (Origin.TIME, Origin.RANDOM):
            return None
        callee = None
        for cs in exclude:
            ca = ta.events[cs] if isinstance(cs, int) and 0 <= cs < len(ta.events) else None
            if isinstance(ca, Call) and ca.parent == ev.fid:
                callee = ca
                break
        if callee is None:
            return None
        code = ta.code_of(callee.fid)
        what = (m.detail or {}).get("call") or "the clock / generator"
        if code.name == "__call__" and "." in code.qual:
            init = code.qual.rsplit(".", 1)[0] + ".__init__"
            qa, qb = self._latest_call_step("a", init, pa), self._latest_call_step("b", init, pb)
            if qa is not None and qb is not None:
                return [self._link(qa, qb, Edge.DATA)], _uses(qa, qb)
        fb, lb = tb.file_line(pb)
        o = ChainOrigin(origin=Origin.UNKNOWN,
                        label=(f"unknown origin: {what}() is patched in these runs (it ran {code.qual}()), "
                               "so the line is not a real clock / random source; the patched object "
                               "differs between the runs"),
                        file=info.file, line=ev.line, side="both", seq={"a": pa, "b": pb},
                        detail={"patched": what})
        if lb != o.line:
            o.b_line = lb
        if fb != o.file:
            o.b_file = fb
        return o

    def _latest_call_step(self, side: str, qual: str, before: int) -> Optional[int]:
        """Caller step of the latest Call of code ``qual`` before seq
        ``before`` (at most _SCAN_CAP events back), else None."""
        t = self._t(side)
        lo = max(-1, before - _SCAN_CAP)
        for i in range(before - 1, lo, -1):
            e = t.events[i]
            if isinstance(e, Call) and t.code_of(e.fid).qual == qual:
                return self._caller_step(side, e)
        return None

    def _unmask(self) -> bool:
        """Switch the walk to exact comparisons (no --mask-time, no
        --float-tol; user --mask / --mask-re stay). False when there is
        nothing to unmask or the walk already compares exactly. ``_run``
        restores the comparator when its chain is done."""
        cmp = self.comparator
        if not (cmp.mask_time or cmp.float_tol):
            return False
        self.comparator = self._exact_cmp()
        return True

    # ------------------------------------------------------------ following a name
    def _differing(self, pa: int, pb: int, names, exact: bool = False) -> list:
        """[(age, name, owner_a, owner_b)] for names whose values differ just
        before the step pair, the oldest difference first. ``exact``: compare
        without --float-tol."""
        fa, fb = self.trace_a.events[pa].fid, self.trace_b.events[pb].fid
        out = []
        cmp = self.comparator
        if exact:
            cmp = self._exact_cmp()
        for n in sorted(set(names)):
            if cmp.ignored(n):
                continue
            oa, ea = self._resolve("a", fa, n, pa)
            ob, eb = self._resolve("b", fb, n, pb)
            if ea is None and eb is None:
                continue
            if cmp.equal(ea, eb) and not self._order_differs(ea, eb):
                continue
            if self._fields_read_equal(pa, pb, n, ea, eb):
                continue
            wa = self.va.last_write(oa, n, pa) if oa else None
            wb = self.vb.last_write(ob, n, pb) if ob else None
            age = wa.seq if wa is not None else (self.index.a_of(wb.seq) if wb is not None else None)
            out.append((age if age is not None else float("inf"), n, oa, ob))
        out.sort(key=lambda x: (x[0], x[1]))
        return out

    def _fields_read_equal(self, pa: int, pb: int, n: str, ea, eb) -> bool:
        """True when the statement reads ``n`` only through data attributes
        (``batch.rows``, ``_attr_reads``) and every one of them shows the same
        value in both runs' displays of ``n`` (``Batch(..., rows=60)``): the
        fields that differ (``batch_id=``) are not what this statement uses.
        False when a field is not shown (a cut display) (fixer round 7)."""
        if not (isinstance(ea, list) and isinstance(eb, list)):
            return False
        attrs = self._attr_reads(pa, pb, n)
        if not attrs:
            return False
        da, db = str(enc_display(ea)), str(enc_display(eb))
        for at in attrs:
            xa, xb = _field_text(da, at), _field_text(db, at)
            if xa is None or xb is None or xa != xb:
                return False
        return True

    def _exact_cmp(self) -> Comparator:
        """The walker's comparator without --float-tol and --mask-time (cached)."""
        c = getattr(self, "_exact", None)
        if c is None:
            b = self.comparator
            c = self._exact = Comparator(masks=b.masks, mask_re=b.mask_re, mask_time=False,
                                         builtin_masks=b.builtin_masks, float_tol=0.0)
        return c

    def _reads_other_file(self, pa: int, pb: int, diffs: list) -> bool:
        """True when the step pair READS a file-like object / csv reader
        (sources INPUT) and the only inputs that differ are such readers (a
        different file opened on each side: ``name='a/app.cfg'`` vs
        ``name='b/app.cfg'``). The read is then the origin (INPUT "read from
        a/app.cfg (A) vs b/app.cfg (B), line 3") instead of the path that
        selected the file."""
        from forkpoint.cause import sources

        readers = sources.FILE_TYPETAGS | sources.CSV_TYPETAGS
        fa, fb = self.trace_a.events[pa].fid, self.trace_b.events[pb].fid
        ev = self.trace_a.events[pa]
        info = self._du("a").at(self.trace_a.code_of(ev.fid).file, ev.line)
        only_readers = True
        for _age, n, _oa, _ob in diffs:
            ea = self._resolve("a", fa, n, pa)[1]
            eb = self._resolve("b", fb, n, pb)[1]
            if not all(isinstance(e, list) and len(e) >= 3 and e[2] in readers for e in (ea, eb)):
                only_readers = False
                break
        path_only = False
        if not only_readers:
            # ``json.loads(Path(path).read_text())`` / ``open(path)``: the statement reads the file
            # named by the differing path (fixer round 7: INPUT, as when a differing file object is read)
            names = sources.path_names(info.node, self._du("a").imports(info.file))
            ib = self._info("b", pb)
            names_b = sources.path_names(ib.node, self._du("b").imports(ib.file))
            path_only = bool(names) and all(d[1] in names and d[1] in names_b for d in diffs)
            if not path_only:
                return False
        tt, disp = self._reads("a", ev.fid, info, pa)
        m = sources.match(info.node, tt, disp, self._du("a").imports(info.file))
        if m is None or m.origin is not Origin.INPUT:
            return False
        return path_only or bool(m.detail.get("reader"))

    def _all_unbound(self, pa: int, pb: int, names) -> bool:
        """True when none of ``names`` has a value just before the step pair on
        either side (they are bound by the step itself, e.g. comprehension
        variables of a one-line comprehension)."""
        fa, fb = self.trace_a.events[pa].fid, self.trace_b.events[pb].fid
        for n in names:
            if self._resolve("a", fa, n, pa)[1] is not None or self._resolve("b", fb, n, pb)[1] is not None:
                return False
        return bool(names)

    @staticmethod
    def _order_differs(ea, eb) -> bool:
        """Equal (order-invariant) hashes of a dict whose displays list the
        top-level keys in another order: the insertion order differs (also
        for cut displays, by their complete visible keys; a nested set's
        order alone is not the dict's order)."""
        if not (isinstance(ea, list) and isinstance(eb, list)) or len(ea) < 3 or len(eb) < 3:
            return False
        if ea[2] not in _ORDERED_MAPS or eb[2] != ea[2] or ea[1] != eb[1]:
            return False
        da, db = str(ea[0]), str(eb[0])
        if da == db:
            return False
        ka, kb = _top_keys(da), _top_keys(db)
        if "…" in da or "…" in db:
            # cut displays (dict values that are containers): the equal hash says the contents
            # are equal, so complete visible keys in another order are another insertion order
            if ka is None or kb is None:
                return False
            n = min(len(ka), len(kb)) - 1  # the last visible key may be cut
            return n > 0 and ka[:n] != kb[:n]
        if sorted(da) != sorted(db):
            return False
        # the same keys in the same order: only a NESTED value's order differs (a set
        # inside the dict), which is not the dict's insertion order
        return ka is None or kb is None or ka != kb

    def _follow(self, pa: int, pb: int, diff: tuple):
        _age, n, oa, ob = diff
        wa = self.va.last_write(oa, n, pa) if oa else None
        wb = self.vb.last_write(ob, n, pb) if ob else None
        return self._follow_writes(n, oa, ob, wa, wb, attrs=self._attr_reads(pa, pb, n))

    def _follow_writes(self, n: str, oa, ob, wa, wb, attrs=None):
        """Link for the latest writes of ``n`` (owner frames oa/ob): a param
        edge to the callers, a data edge at the matched write step pair, or
        (when the newest write ran on one side only) a data edge plus the
        control dependence of that write. ``attrs``: the attributes of ``n``
        the reading statement uses (``_attr_reads``), or None."""
        wa, wb = self._skip_alias_writes(n, oa, ob, wa, wb)
        wa, wb = self._skip_refactored_writes(n, oa, ob, wa, wb)
        call_a = isinstance(wa, Call)
        call_b = isinstance(wb, Call)
        if call_a and call_b and oa == wa.fid and ob == wb.fid:
            free = self._free_var(n, wa, wb)
            if free is not None:
                return free
            link = self._link(wa.seq, wb.seq, Edge.PARAM, var=n, va=wa.args.get(n), vb=wb.args.get(n),
                              path=self._path(n, wa.args.get(n), wb.args.get(n)))
            return [link], self._param_cont(wa, wb, n)
        sa = wa.seq if wa is not None and not call_a else None
        sb = wb.seq if wb is not None and not call_b else None
        ma = self.index.b_of(sa) if sa is not None else None
        mb = self.index.a_of(sb) if sb is not None else None
        pair = None
        newer = None  # (side, seq) of a newest write that ran on one side only
        if sa is not None and sb is not None:
            if ma == sb:
                pair = (sa, sb)
            elif ma is not None and mb is not None:
                pair = (sa, ma) if sa >= mb else (mb, sb)
            elif ma is not None:  # B's write is unmatched: is it newer on B's axis?
                if sb > ma:
                    newer = ("b", sb)
                else:
                    pair = (sa, ma)
            elif mb is not None:
                if sa > mb:
                    newer = ("a", sa)
                else:
                    pair = (mb, sb)
            else:
                newer = ("a", sa) if self._newer_a(sa, sb) else ("b", sb)
        elif sa is not None:
            if ma is not None:
                pair = (sa, ma)
            else:
                newer = ("a", sa)
        elif sb is not None:
            if mb is not None:
                pair = (mb, sb)
            else:
                newer = ("b", sb)
        else:
            # params of frames that are not matched to each other, or unbound on one side
            ca = wa if call_a else None
            cb = wb if call_b else None
            if ca is not None and cb is not None:
                link = self._link(ca.seq, cb.seq, Edge.PARAM, var=n, va=ca.args.get(n), vb=cb.args.get(n))
                return [link], self._param_cont(ca, cb, n)
            c1 = ca or cb
            if c1 is None:
                return self._unknown_origin("a", 0)
            side = "a" if ca is not None else "b"
            return [], _ctl(side, c1.seq)
        if pair is not None:
            qa, qb = self._carry_start(n, oa, ob, *pair, attrs=attrs)
            va = self.va.value_after(oa, n, qa) if oa else None
            vb = self.vb.value_after(ob, n, qb) if ob else None
            path = self._path(n, va, vb)
            if attrs and len(attrs) == 1 and isinstance(va, list) and isinstance(vb, list):
                # the walk follows one field (``batch.started``): show that field
                (at,) = attrs
                xa, xb = _field_text(str(enc_display(va)), at), _field_text(str(enc_display(vb)), at)
                if xa is not None and xb is not None and xa != xb:
                    path, va, vb = f"{n}.{at}", xa, xb
            link = self._link(qa, qb, Edge.DATA, var=n, va=va, vb=vb, path=path)
            return [link], _uses(qa, qb, None, n, attrs=attrs)
        va = self.va.value_after(oa, n, sa) if oa and sa is not None else None
        vb = self.vb.value_after(ob, n, sb) if ob and sb is not None else None
        # the newest write ran on one side only: when the other side's latest
        # write is another statement, the link shows the newest write alone
        la, lb = sa, sb
        if sa is not None and sb is not None and self.trace_a.file_line(sa) != self.trace_b.file_line(sb):
            la, lb = (sa, None) if newer[0] == "a" else (None, sb)
        link = self._link(la, lb, Edge.DATA, var=n, va=va, vb=vb, path=self._path(n, va, vb))
        return [link], _ctl(*newer)

    def _skip_refactored_writes(self, n: str, oa, ob, wa, wb) -> tuple:
        """git mode: when the latest writes of ``n`` are unmatched on both
        sides (the statements were rewritten: ``for s in xs: out.append(f(s))``
        -> ``out.extend([f(s) for s in xs])``) and ``n`` already differed
        before them, they only carry an older difference: step back to the
        previous writes on both sides, until a write is matched or ``n`` was
        equal before it."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False) or not oa or not ob:
            return wa, wb
        idx = self.index
        eq = self.comparator.equal
        for _ in range(_SCAN_CAP):
            if not (isinstance(wa, Step) and isinstance(wb, Step)):
                break
            ua, ub = idx.b_of(wa.seq) is None, idx.a_of(wb.seq) is None
            if not ua and not ub:
                break
            # the value just before an unmatched write, against the other run's value at the
            # corresponding point (before its unmatched write, or after its matched one)
            xa = self.va.value_at(oa, n, wa.seq) if ua else self.va.value_after(oa, n, wa.seq)
            xb = self.vb.value_at(ob, n, wb.seq) if ub else self.vb.value_after(ob, n, wb.seq)
            if eq(xa, xb):
                break
            pa_ = self.va.last_write(oa, n, wa.seq) if ua else wa
            pb_ = self.vb.last_write(ob, n, wb.seq) if ub else wb
            if pa_ is None or pb_ is None:
                break
            wa, wb = pa_, pb_
        return wa, wb

    def _skip_alias_writes(self, n: str, oa, ob, wa, wb) -> tuple:
        """Step back over writes of ``n`` by statements that do not reference
        it (the object changed through another name: ``lst.append(0)`` on a
        list held in ``self.items``) when ``n`` already differed before them:
        such a write carries an existing difference, it is not where the
        difference entered (that is an earlier write, a parameter, ...). The
        aliasing rule (a link at the mutating step) still applies when ``n``
        was equal before the write."""
        if not oa or not ob:
            return wa, wb
        for _ in range(_SCAN_CAP):
            if not (isinstance(wa, Step) and isinstance(wb, Step)):
                break
            if self._references("a", wa.seq, n) or self._references("b", wb.seq, n):
                break
            ea, eb = self.va.value_at(oa, n, wa.seq), self.vb.value_at(ob, n, wb.seq)
            if ea is None or eb is None or (self.comparator.equal(ea, eb) and not self._order_differs(ea, eb)):
                break
            pa_, pb_ = self.va.last_write(oa, n, wa.seq), self.vb.last_write(ob, n, wb.seq)
            if pa_ is None or pb_ is None:
                break
            wa, wb = pa_, pb_
        return wa, wb

    def _references(self, side: str, seq: int, n: str) -> bool:
        info = self._info(side, seq)
        root = n.split(".", 1)[0]
        return any(root in s for s in (info.defs, info.uses, info.mutates))

    def _carry_start(self, n: str, oa, ob, qa: int, qb: int, attrs=None) -> tuple:
        """Skip writes that only carry an existing difference: when the matched
        write pair mutates ``n`` in place (``rows.append(row)`` in a loop) or
        updates it from itself (``remaining -= size``, ``total = total + x``:
        a loop-carried value) and ``n`` already differed before it, step back
        through the earlier matched writes to the one where the difference
        entered (a loop of N appends / N updates is one link, not N; an object
        built by ``x = C(...)`` and then mutated is linked at its construction
        when it differed from there).

        Fixer round 7: a write that changed ``n`` through CALLS (a method that
        mutates ``self``: ``inv.apply(row)``, ``handler(ins.arg)``) is carried
        too (``_carried_call``) when it cannot touch the attributes the reading
        statement uses (``attrs``), or when its other inputs are equal: it did
        the same thing to an object that already differed, so the difference
        entered earlier (an Inventory whose methods update ``self.stock`` is
        followed back to the one ``receive`` call whose quantity differs, not
        through every earlier method call)."""
        if not oa or not ob:
            return qa, qb
        for _ in range(_SCAN_CAP):
            info = self._info("a", qa)
            carried = n in info.defs and n in info.uses  # ``remaining -= size``, ``x = x + y``
            if not carried and (n in info.defs or n not in info.mutates):
                if n in info.defs or n in self._info("b", qb).defs or not self._carried_call(n, oa, ob, qa, qb,
                                                                                              attrs):
                    break
            ea, eb = self.va.value_at(oa, n, qa), self.vb.value_at(ob, n, qb)
            if ea is None or eb is None or (self.comparator.equal(ea, eb) and not self._order_differs(ea, eb)):
                break
            wa, wb = self.va.last_write(oa, n, qa), self.vb.last_write(ob, n, qb)
            if not (isinstance(wa, Step) and isinstance(wb, Step)) or self.index.b_of(wa.seq) != wb.seq:
                break
            qa, qb = wa.seq, wb.seq
        return qa, qb

    def _carried_call(self, n: str, oa, ob, qa: int, qb: int, attrs) -> bool:
        """``_carry_start`` for a matched step pair that changed ``n`` without
        assigning it or mutating it syntactically (the change came from a
        callee, or from an alias): True when the step cannot write one of
        ``attrs`` (``_may_write``, both runs), or when every other input of
        the statement is equal before it (bound methods of ``n`` itself
        excluded: their display is ``n``'s). The caller checks that ``n``
        already differed before the step."""
        if attrs and not self._may_write("a", qa, n, oa, attrs) and not self._may_write("b", qb, n, ob, attrs):
            return True
        ea = self.va.value_at(oa, n, qa)
        others = [m for m in self._line_uses(qa, qb) if m != n]
        fa, fb = self.trace_a.events[qa].fid, self.trace_b.events[qb].fid
        keep = []
        for m in others:
            ma, mb = self._resolve("a", fa, m, qa)[1], self._resolve("b", fb, m, qb)[1]
            if self._method_of(ma, ea) and self._method_of(mb, self.vb.value_at(ob, n, qb)):
                continue
            keep.append(m)
        return not self._differing(qa, qb, keep)

    @staticmethod
    def _method_of(m, obj) -> bool:
        """True when the value ``m`` is a bound method whose receiver display
        starts like the display of ``obj`` (``handler`` holding
        ``<bound method Machine.op_PUSH of Machine(prog=...)>`` for
        ``self``)."""
        if enc_type(m) != "method" or obj is None:
            return False
        dm, do = str(enc_display(m)), str(enc_display(obj))
        i = dm.find(" of ")
        if i < 0 or not do:
            return False
        recv = dm[i + 4:]
        k = min(len(recv), len(do), 40)
        k = len(recv[:k].split("…", 1)[0])
        k = min(k, len(do[:k].split("…", 1)[0]))
        return k >= 3 and recv[:k] == do[:k]

    def _attr_reads(self, pa: int, pb: int, n: str) -> Optional[frozenset]:
        """The attributes of ``n`` the statement at the step pair reads when it
        uses ``n`` ONLY as ``n.attr`` data reads (``self.stock.get(sku)``,
        ``self.prog[self.pc]`` -> {'stock'} / {'prog', 'pc'}); None when it
        uses ``n`` bare, calls a method of ``n`` (unknown reads) or the source
        is unknown."""
        out: set = set()
        for side, seq in (("a", pa), ("b", pb)):
            node = self._info(side, seq).node
            if node is None:
                return None
            parents = {}
            subs = list(_header_walk(node))
            for par in subs:
                for ch in ast.iter_child_nodes(par):
                    parents[id(ch)] = par
            found = False
            for sub in subs:
                if not (isinstance(sub, ast.Name) and sub.id == n):
                    continue
                found = True
                par = parents.get(id(sub))
                if not (isinstance(par, ast.Attribute) and par.value is sub and isinstance(sub.ctx, ast.Load)):
                    return None
                gp = parents.get(id(par))
                if isinstance(gp, ast.Call) and gp.func is par:
                    return None  # ``n.method()``: what the method reads is unknown
                out.add(par.attr)
            if not found:
                return None
        return frozenset(out) or None

    def _may_write(self, side: str, seq: int, n: str, owner, attrs, depth: int = 0, budget=None) -> bool:
        """Can the step ``seq`` (its statement, and the recorded callees that
        received ``n``'s object) write one of ``n``'s attributes ``attrs``?
        Conservative: True when unsure (no source, a call that takes ``n``
        but has no recorded callee, the scan budget spent)."""
        if budget is None:
            budget = [2000]
        budget[0] -= 1
        if budget[0] < 0 or depth > 4:
            return True
        t = self._t(side)
        ev = t.events[seq]
        before = self._v(side).value_at(owner, n, seq) if owner else None
        after = self._v(side).value_after(owner, n, seq) if owner else None
        if before is not None and enc_identical(before, after):
            return False  # the step left the object as it was
        info = self._info(side, seq)
        node = info.node
        if node is None:
            return True
        for root, first in _store_bases(node):
            if root == n and (first is None or first in attrs):
                return True
        took = False
        for c in self._calls_in_step(side, ev.fid, seq):
            for p, enc in c.args.items():
                if not (enc_identical(enc, before) or enc_identical(enc, after)):
                    continue
                took = True
                for st in self._step_seqs(side, c.fid):
                    if self._may_write(side, st, p, c.fid, attrs, depth + 1, budget):
                        return True
                break
        if took:
            return False
        # ``n`` reaches a call that has no recorded callee (``setattr(n, ...)``, a filtered method):
        # unknown; a statement that does not mention ``n`` changed it through an alias: unknown
        return _escapes(node, n) or n not in (info.uses | info.mutates | info.defs)

    def _newer_a(self, sa: int, sb: int) -> bool:
        """Both writes unmatched: is A's the later one (by the nearest matched
        steps before them)?"""
        pa = self._matched_before("a", sa)
        pb = self._matched_before("b", sb)
        ka = pa if pa is not None else -1
        kb = self.index.a_of(pb) if pb is not None else -1
        return ka >= (kb if kb is not None else -1)

    def _matched_before(self, side: str, seq: int) -> Optional[int]:
        t = self._t(side)
        i = bisect_left(t.step_seqs, seq) - 1
        lo = max(-1, i - _SCAN_CAP)
        while i > lo:
            s = t.step_seqs[i]
            if self.index.other(side, s) is not None:
                return s
            i -= 1
        return None

    def _param_cont(self, ca, cb, name: Optional[str]) -> _Cont:
        """Continue at the callers' call-site steps with the names used by the
        argument bound to ``name`` (unknown mapping: every use of the line)."""
        if name and self._defaulted("a", ca, name) and self._defaulted("b", cb, name):
            return _Cont("default", ca.seq, cb.seq, var=name)
        qa = self._caller_step("a", ca)
        qb = self._caller_step("b", cb)
        if qa is None or qb is None:
            if qa is None and qb is None:
                if not ca.parent and not cb.parent:
                    site_a, site_b = self._spawn_site("a", ca), self._spawn_site("b", cb)
                    if site_a is not None and site_b is not None and self.index.b_of(site_a) == site_b:
                        # threads=all: a thread / pool worker started by a recorded statement that
                        # names the function (``Thread(target=worker, args=...)``,
                        # ``ex.submit(lookup, it, markup)``): its arguments come from there
                        return _uses(site_a, site_b)
                    # root calls: the caller (outside --root, library code, a thread) is not recorded
                    return _Cont("origin_obj", obj=self._unknown_origin("a", ca.seq))
                return _Cont("origin", ca.seq, cb.seq)
            return _ctl("a" if qa is not None else "b", qa if qa is not None else qb)
        if self.index.b_of(qa) != qb and (self.index.b_of(qa) is None or self.index.a_of(qb) is None) \
                and not (self.index.b_of(ca.seq) == cb.seq and self._changed_at("a", qa)
                         and self._changed_at("b", qb)):
            # the call sites themselves ran on one side only (git mode: two rewritten call sites
            # of a matched call are the same statement in each revision)
            side, seq = ("a", qa) if self.index.b_of(qa) is None else ("b", qb)
            return _ctl(side, seq)
        names = (self._arg_names("a", ca, name) | self._arg_names("b", cb, name)) if name else frozenset()
        if not names and name:
            bound = self._bound_method_var("a", ca, name, qa)
            if bound is not None and bound == self._bound_method_var("b", cb, name, qb):
                # ``handler = getattr(self, "on_" + kind); handler(ev)``: the receiver (``self``) was
                # bound where the method object was made: continue at that binding
                return _Cont("bound", qa, qb, var=bound, exclude=frozenset({ca.seq}))
        return _uses(qa, qb, sorted(names) if names else None, None, frozenset({ca.seq}))

    def _class_attr(self, pa: int, pb: int):
        """A step that reads a CLASS attribute (``Cfg.LIMIT``; ``self.LIMIT``
        defined in the class body of the instance's class or a base) whose
        value differs between the runs: the attribute is a local of the class
        body's frame; follow its write there (``LIMIT = int(os.environ...)``).
        None when no such attribute differs."""
        info = self._info("a", pa)
        for p in sorted(info.paths):
            base, _, attr = p.partition(".")
            if not attr or "." in attr:
                continue
            fa = self._class_frame("a", pa, base, attr)
            fb = self._class_frame("b", pb, base, attr) if fa is not None else None
            if fa is None or fb is None:
                continue
            ea = self.va.value_after(fa, attr, self._frame_last(self.trace_a, fa))
            eb = self.vb.value_after(fb, attr, self._frame_last(self.trace_b, fb))
            if ea is None or eb is None or self.comparator.equal(ea, eb):
                continue
            wa = self.va.last_write(fa, attr, self._frame_last(self.trace_a, fa) + 1)
            wb = self.vb.last_write(fb, attr, self._frame_last(self.trace_b, fb) + 1)
            if wa is None or wb is None:
                continue
            return self._follow_writes(attr, fa, fb, wa, wb)
        return None

    def _unrelated_field_calls(self, pa: int, attrs) -> frozenset:
        """A-side Call seqs, among the calls step ``pa`` made, of functions
        defined on a CLASS-body statement that binds only names outside
        ``attrs`` (``batch_id: str = field(default_factory=lambda: ...)``
        when the walk follows ``batch.started``): their results fill other
        fields of the object being built."""
        if not attrs:
            return frozenset()
        ta = self.trace_a
        out = set()
        bodies = None
        for c in self._calls_in_step("a", ta.events[pa].fid, pa):
            code = ta.code_of(c.fid)
            owner, _, last = code.qual.rpartition(".")
            if not owner or "<" in owner or last != "<lambda>":
                continue
            if bodies is None:
                bodies = {q.rsplit(".", 1)[-1] for q in self._class_bodies("a")} | set(self._class_bodies("a"))
            if owner not in bodies and owner.rsplit(".", 1)[-1] not in bodies:
                continue
            defs = self._du("a").at(code.file, code.first).defs
            if defs and not (defs & set(attrs)):
                out.add(c.seq)
        return frozenset(out)

    def _class_default(self, pa: int, pb: int, attrs=None):
        """A step whose inputs are equal built an object that differs, and no
        recorded ``__init__`` explains it (a ``@dataclass`` / NamedTuple: the
        generated ``__init__`` has no source and is not recorded; a
        ``field(default_factory=Cfg)`` builds a nested one): the difference
        is a class-level default. Among the class bodies that ran before the
        step, of the classes the differing values show (``LRU(cfg=
        CacheConfig(capacity=3, ...))`` -> LRU, CacheConfig), follow the
        binding whose final value differs between the runs, preferring one
        shown as a field (``capacity=``) of the value. None when there is
        none (fixer round 7)."""
        ta, tb = self.trace_a, self.trace_b
        ea, eb = ta.events[pa], tb.events[pb]
        if not (isinstance(ea, Step) and isinstance(eb, Step)):
            return None
        shown = []
        for n in sorted(set(ea.delta or ()) & set(eb.delta or ())):
            va, vb = ea.delta.get(n), eb.delta.get(n)
            if va is None or vb is None or self.comparator.equal(va, vb):
                continue
            shown += [str(enc_display(va)), str(enc_display(vb))]
        if not shown:
            return None
        text = " ".join(shown)
        classes = set(re.findall(r"(?<![\w.])([A-Za-z_]\w*)\(", text)) | set(re.findall(r"<([A-Za-z_]\w*)[ >]", text))
        if not classes:
            return None
        ba, bb = self._class_bodies("a"), self._class_bodies("b")
        best = None
        declared = None  # (seq, attr, wa, wb): the declaration of a followed field (``attrs``)
        for q in sorted(set(ba) & set(bb)):
            if q.rsplit(".", 1)[-1] not in classes:
                continue
            fa = max((f for f in ba[q] if f < pa), default=None)
            fb = max((f for f in bb[q] if f < pb), default=None)
            if fa is None or fb is None:
                continue
            end_a, end_b = self._frame_last(ta, fa), self._frame_last(tb, fb)
            for attr in sorted(self._names("a", fa) & self._names("b", fb)):
                if attr.startswith("__") or (attrs and attr not in attrs):
                    continue
                wa = self.va.last_write(fa, attr, end_a + 1)
                wb = self.vb.last_write(fb, attr, end_b + 1)
                if not (isinstance(wa, Step) and isinstance(wb, Step)):
                    continue
                xa = self.va.value_after(fa, attr, end_a)
                xb = self.vb.value_after(fb, attr, end_b)
                if xa is None or xb is None or self.comparator.equal(xa, xb):
                    if attrs and _has_factory(self._info("a", wa.seq).node):
                        if declared is None or wa.seq < declared[0]:
                            declared = (wa.seq, attr, wa, wb)
                    continue
                field = re.search(r"[<\s(,]" + re.escape(attr) + r"=", text) is not None
                rank = (0 if field else 1, wa.seq)
                if best is None or rank < best[0]:
                    best = (rank, attr, fa, fb, wa, wb)
        if best is None:
            if declared is not None:
                # the field's value is made by its default factory when the object is built
                # (``field(default_factory=time.time)``): the declaration is the origin candidate
                _s, attr, wa, wb = declared
                return [self._link(wa.seq, wb.seq, Edge.DATA, var=attr)], _Cont("origin", wa.seq, wb.seq)
            return None
        _r, attr, fa, fb, wa, wb = best
        return self._follow_writes(attr, fa, fb, wa, wb)

    def _class_frame(self, side: str, seq: int, base: str, attr: str) -> Optional[int]:
        """The class-body frame that defined ``attr`` for the object named
        ``base`` at step ``seq``: ``base`` holds a class (``<class
        'mod.Cfg'>``) -> that class's body; an instance whose display does not
        show ``attr`` as a field -> its class's body, else the only class body
        (a base class) that binds ``attr``. Only bodies that ran before seq."""
        t = self._t(side)
        _o, enc = self._resolve(side, t.events[seq].fid, base, seq)
        if not isinstance(enc, list) or len(enc) < 3:
            return None
        disp, tag = str(enc[0]), enc[2]
        bodies = self._class_bodies(side)
        if tag == "type":
            want = [q for q in bodies if disp.endswith(("." + q + "'>", "'" + q + "'>"))]
        else:
            if re.search(r"[<\s(,]" + re.escape(attr) + r"=", disp):
                return None  # an instance field, not a class attribute
            want = [q for q in bodies if q.rsplit(".", 1)[-1] == tag]
        cands = [f for q in want for f in bodies[q] if f < seq and attr in self._names(side, f)]
        if not cands and tag != "type":  # inherited: the only class body that binds attr
            cands = [f for fs in bodies.values() for f in fs if f < seq and attr in self._names(side, f)]
            if len({self._t(side).frames[f].code.qual for f in cands}) != 1:
                return None
        if not cands:
            return None
        return max(cands)

    def _class_bodies(self, side: str) -> dict:
        """{qual: [frame fid, ...]} of class-body frames (a code without
        arguments whose first line is a ``class`` statement of that name)."""
        cache = getattr(self, "_cls_cache", None)
        if cache is None:
            cache = self._cls_cache = {}
        out = cache.get(side)
        if out is None:
            out = {}
            t = self._t(side)
            du = self._du(side)
            is_cls: dict = {}
            for fr in t.frames.values():
                code = fr.code
                if code.qual == "<module>" or "<" in code.qual or fr.call is None or fr.call.args:
                    continue
                ok = is_cls.get(id(code))
                if ok is None:
                    node = du.at(code.file, code.first).node
                    owner = getattr(node, "owner", None)  # a decorated class starts at its decorator
                    if isinstance(owner, ast.ClassDef) and owner.decorator_list:
                        node = owner
                    ok = is_cls[id(code)] = isinstance(node, ast.ClassDef) and \
                        node.name == code.qual.rsplit(".", 1)[-1]
                if ok:
                    out.setdefault(code.qual, []).append(fr.fid)
            cache[side] = out
        return out

    def _bound_method_var(self, side: str, call, param: str, site: int) -> Optional[str]:
        """The variable holding the bound method that made ``call`` when
        ``param`` is the method's receiver (its first parameter) and the call
        site calls a plain name whose value is a bound method (``handler(x)``
        after ``handler = getattr(self, name)``); else None."""
        t = self._t(side)
        fr = t.frames.get(call.fid)
        if fr is None:
            return None
        quals = fr.code.qual.split(".")
        if len(quals) < 2 or quals[-2] == "<locals>":
            return None
        params = self._du(side).params(fr.code.file, fr.code.first, fr.code.qual)
        if not params or params[0] != param:
            return None
        cands = []
        for cs in self._info(side, site).calls:
            if cs.callee and "." not in cs.callee and cs.callee not in cands:
                _o, enc = self._resolve(side, t.events[site].fid, cs.callee, site)
                if enc_type(enc) == "method":
                    cands.append(cs.callee)
        return cands[0] if len(cands) == 1 else None

    def _bound_receiver(self, n: str, pa: int, pb: int):
        """Continue a 'bound' continuation: link the latest binding of the
        bound-method variable ``n`` before the call-site steps (pa, pb) and
        continue with that statement's uses (the receiver expression)."""
        fa, fb = self.trace_a.events[pa].fid, self.trace_b.events[pb].fid
        oa, _ea = self._resolve("a", fa, n, pa)
        ob, _eb = self._resolve("b", fb, n, pb)
        wa = self.va.last_write(oa, n, pa) if oa else None
        wb = self.vb.last_write(ob, n, pb) if ob else None
        if not (isinstance(wa, Step) and isinstance(wb, Step)) or self.index.b_of(wa.seq) != wb.seq:
            return _uses(pa, pb)
        va, vb = self.va.value_after(oa, n, wa.seq), self.vb.value_after(ob, n, wb.seq)
        return [self._link(wa.seq, wb.seq, Edge.DATA, var=n, va=va, vb=vb)], _uses(wa.seq, wb.seq)

    def _arg_names(self, side: str, call, param: str) -> frozenset:
        from forkpoint.cause.defuse import DefUse

        site = self._call_site(side, call)
        if site is None:
            return frozenset()
        cs, ps = site
        return DefUse.arg_names_for_param(cs, ps, param)

    def _call_site(self, side: str, call):
        """(CallSite, params as bound by the call site) of a recorded Call, or
        None when the call site is not found (library call, no source)."""
        res = self._call_sites(side, call)
        if res is None:
            return None
        sites, ps, cs = res
        return cs, ps

    def _call_sites(self, side: str, call):
        """(candidate CallSites, params, the CallSite chosen by call rank) of a
        recorded Call, or None. The candidates are all textual sites of the
        callee in the statement when fewer calls of it ran in the step than
        the statement has sites (``Team("b") if f else Team("b", [])``: which
        one ran is not recorded); else just the chosen one."""
        t = self._t(side)
        parent = t.frames.get(call.parent)
        callee = t.frames.get(call.fid)
        if parent is None or callee is None:
            return None
        du = self._du(side)
        info = du.at(parent.code.file, call.line)
        site_step = None
        if call.parent:
            q = self._step_before(side, call.parent, call.seq)
            site_step = self._creation_step(side, call, q) if q is not None else None
            if site_step is not None:  # a coroutine / generator created by another statement
                sf = t.frames.get(t.events[site_step].fid)
                if sf is not None:
                    info = du.at(sf.code.file, t.events[site_step].line)
        if call.via_lib and site_step is None:
            return None
        code = callee.code
        params = du.params(code.file, code.first, code.qual)
        if not params:
            return None
        name = code.name or code.qual.rsplit(".", 1)[-1]
        quals = code.qual.split(".")
        cls = quals[-2] if len(quals) >= 2 and quals[-2] != "<locals>" else None
        ctor = name in ("__init__", "__new__", "__call__")
        sites = []
        for cs in info.calls:
            last = cs.callee.rsplit(".", 1)[-1] if cs.callee else ""
            if last == name or (cls and ctor and last == cls):
                sites.append(cs)
        bound = False
        if not sites and call.parent:
            # called through a variable (``m(sample)`` with ``m`` a lambda, ``handler(x)`` with a
            # bound method): the site whose callee's recorded value is this code's function
            q = self._step_before(side, call.parent, call.seq)
            for cs in info.calls:
                if not cs.callee or "." in cs.callee or q is None:
                    continue
                _o, enc = self._resolve(side, call.parent, cs.callee, q)
                disp = enc_display(enc) if enc is not None else ""
                if enc_type(enc) in ("function", "method") and (
                        disp.startswith((f"<function {code.qual} at", f"<bound method {code.qual} of"))):
                    sites.append(cs)
                    bound = bound or enc_type(enc) == "method"
        if not sites:
            return None
        cs = sites[min(self._call_rank(side, call), len(sites) - 1)]
        ps = list(params)
        if cls and ps and ps[0] in ("self", "cls") and ("." in cs.callee or ctor):
            ps = ps[1:]
        elif bound and ps:
            ps = ps[1:]  # a bound method: the call site passes no receiver
        if len(sites) > 1 and site_step is None:
            step = self._step_before(side, call.parent, call.seq)
            ran = sum(1 for c in self._calls_in_step(side, call.parent, step) if c.cid == call.cid)
            if ran < len(sites):
                return sites, ps, cs
        return [cs], ps, cs

    def _defaulted(self, side: str, call, param: str) -> bool:
        """True when the call site provably passes no argument for ``param``
        (the parameter got its default value)."""
        res = self._call_sites(side, call)
        if res is None:
            return False
        sites, ps, _cs = res
        if param not in ps:
            return False
        for cs in sites:  # every candidate site when the one that ran is ambiguous
            if cs.starred or any(kw == param or kw is None for kw, _names in cs.kwargs):
                return False
            if ps.index(param) < len(cs.args):
                return False
        return True

    def _default_value(self, n: str, ca, cb):
        """Continue a 'param' link whose parameter was not passed (its default
        was used): the default object may have been mutated by an earlier
        call of the same function (``memo={}`` filled by ``memo[k] = v``):
        follow the latest such write; else the def statement that evaluated
        the default (a CODE origin in git mode when it changed)."""
        writes = []
        for side, call in (("a", ca), ("b", cb)):
            t, vi = self._t(side), self._v(side)
            fr = t.frames.get(call.fid)
            best, owner = None, None
            if fr is not None:
                for f in t.frames.values():
                    if f.code is not fr.code or f.call.seq >= call.seq or n not in self._names(side, f.fid):
                        continue
                    w = vi.last_write(f.fid, n, min(f.last_seq + 1, call.seq))
                    if not isinstance(w, Step):
                        continue
                    info = self._info(side, w.seq)
                    if n in info.defs or n not in info.mutates:
                        continue  # a rebinding inside the function does not touch the default object
                    if best is None or w.seq > best.seq:
                        best, owner = w, f.fid
            writes.append((owner, best))
        (oa, wa), (ob, wb) = writes
        if wa is not None or wb is not None:
            return self._follow_writes(n, oa, ob, wa, wb)
        da, db = self._def_step("a", ca), self._def_step("b", cb)
        if da is None and db is None:
            return self._origin(ca.seq, cb.seq)
        if self._changed_at("a", da) or self._changed_at("b", db):
            return self._code_origin(da, db)
        if da is not None and db is not None:
            # the default expression reads values that differ (``lambda s, lab=lab: lab`` in a
            # loop): the default was bound from them when the def / lambda ran -- in a loop, the
            # run of the def line whose plain-name default had the value the call received
            da = self._def_step_binding("a", ca, n, da)
            db = self._def_step_binding("b", cb, n, db)
            names = sorted(self._default_names("a", da, ca, n) | self._default_names("b", db, cb, n))
            if names and self._differing(da, db, names):
                return [], _uses(da, db, names)
        return self._origin(da, db)

    def _def_step_binding(self, side: str, call, n: str, last: int) -> int:
        """Among the runs of the def line up to ``last`` (newest first, within
        _SCAN_CAP steps), the one whose default for ``n`` -- a plain name --
        had the value ``call`` received; ``last`` when none matches or the
        default is not a plain name."""
        names = self._default_names(side, last, call, n)
        got = call.args.get(n)
        if len(names) != 1 or got is None:
            return last
        x = next(iter(names))
        t = self._t(side)
        line, fid = t.events[last].line, t.events[last].fid
        steps = self._step_seqs(side, fid)
        i = bisect_left(steps, last)
        lo = max(-1, i - _SCAN_CAP)
        while i > lo:
            q = steps[i] if i < len(steps) else None
            i -= 1
            if q is None or t.events[q].line != line:
                continue
            _o, enc = self._resolve(side, fid, x, q)
            if enc is not None and enc_identical(enc, got):
                return q
        return last

    def _default_names(self, side: str, def_seq: int, call, n: str) -> frozenset:
        """Names read by the default expression of parameter ``n`` of the
        function / lambda called by ``call``, in its def statement (step
        ``def_seq``); empty when not found."""
        t = self._t(side)
        fr = t.frames.get(call.fid)
        if fr is None:
            return frozenset()
        code = fr.code
        node = self._info(side, def_seq).node
        if node is None:
            return frozenset()
        name = code.name or code.qual.rsplit(".", 1)[-1]
        for sub in ast.walk(node):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name != name:
                continue
            if not isinstance(sub, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(sub, ast.Lambda) and name != "<lambda>":
                continue
            a = sub.args
            pos = list(a.posonlyargs) + list(a.args)
            pairs = list(zip(pos[len(pos) - len(a.defaults):], a.defaults)) + \
                [(k, d) for k, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
            for arg, default in pairs:
                if arg.arg == n:
                    return frozenset(x.id for x in ast.walk(default)
                                     if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load))
        return frozenset()

    def _def_step(self, side: str, call) -> Optional[int]:
        """The step that executed the ``def`` statement of the called function
        (and evaluated its defaults): the latest step on the def line of the
        callee's file before the call."""
        t = self._t(side)
        fr = t.frames.get(call.fid)
        if fr is None:
            return None
        code = fr.code
        i = bisect_left(t.step_seqs, call.seq) - 1
        lo = max(-1, i - 4 * _SCAN_CAP)
        while i > lo:
            st = t.steps[i]
            if st.line == code.first and t.code_of(st.fid).file == code.file:
                return st.seq
            i -= 1
        return None

    def _call_rank(self, side: str, call) -> int:
        """0-based rank of ``call`` among the calls of the same code made by
        its parent during the same parent step."""
        step = self._step_before(side, call.parent, call.seq)
        k = 0
        for c in self._calls_in_step(side, call.parent, step):
            if c.seq >= call.seq:
                break
            if c.cid == call.cid:
                k += 1
        return k

    # ------------------------------------------------------------ callees
    def _callee_pairs(self, pa: int, pb: int, exclude=frozenset()) -> list:
        """Matched child Call pairs made during the step pair, in call order."""
        ta, tb = self.trace_a, self.trace_b
        fa, fb = ta.events[pa].fid, tb.events[pb].fid
        calls_b = {c.seq for c in self._calls_in_step("b", fb, pb)}
        out = []
        for c in self._calls_in_step("a", fa, pa):
            if c.seq in exclude:
                continue
            other = self.index.b_of(c.seq)
            if other is not None and other in calls_b:
                out.append((c, tb.events[other]))
        return out

    def _callee_return(self, pa: int, pb: int, exclude=frozenset(), loop_header: bool = False, skip=frozenset()):
        """Follow the last matched callee of the step pair whose return value
        differs. ``loop_header``: the step is a ``for`` header (iteration k > 1
        does not call anything; its value comes from the iterable the first
        header step built, e.g. ``for v in numbers(path)`` returning a list).
        ``skip``: A-side Call seqs to ignore (``_unrelated_field_calls``)."""
        pairs = self._callee_pairs(pa, pb, exclude)
        if skip:
            pairs = [(ca, cb) for ca, cb in pairs if ca.seq not in skip]
        if not pairs and loop_header:
            pairs = self._first_header_callees(pa, pb, exclude)
        if exclude:
            # continuing at a call site from a callee's parameter (``exclude`` = that call):
            # the argument was evaluated before the callee started, so later callees of the
            # statement (coroutines the call drove, ``asyncio.run(main(x))``) cannot be its source
            first = min(exclude)
            pairs = [(ca, cb) for ca, cb in pairs if ca.seq < first]
        return self._differing_return(pairs)

    def _differing_return(self, pairs: list):
        """Follow, among matched callee pairs (call order), the LAST whose
        return value differs (``f(g(x))``: ``f``'s return is the statement's
        value) -- but when earlier calls of the SAME function differ too
        (``[price(o) for o in orders]``, ``g([f(a), f(b)])``: element-wise
        calls), the first of them, so the walk explains the first differing
        element, as the output shows it first. None when no return differs."""
        diff = []
        for ca, cb in pairs:
            fra, frb = self.trace_a.frames.get(ca.fid), self.trace_b.frames.get(cb.fid)
            if fra is None or frb is None:
                continue
            ra, rb = fra.end, frb.end
            if not (isinstance(ra, Return) and isinstance(rb, Return)):
                continue
            if self.comparator.equal(ra.value, rb.value) and not self._order_differs(ra.value, rb.value):
                continue  # (a dict returned with another insertion order differs: its hash does not)
            diff.append((ca, cb, fra, frb, ra, rb))
        if not diff:
            return None
        pick = diff[-1]
        code = pick[2].code
        for d in diff:
            if d[2].code is code or (d[2].code.file == code.file and d[2].code.qual == code.qual):
                pick = d
                break
        ca, cb, fra, frb, ra, rb = pick
        qa = self._return_step("a", fra.fid, ra.seq)
        qb = self._return_step("b", frb.fid, rb.seq)
        link = self._return_link(ra, rb, qa, qb)
        if qa is None or qb is None:
            return [link], _Cont("origin", ca.seq, cb.seq)
        return [link], self._return_cont(qa, qb)

    def _frame_callee_return(self, pa: int, pb: int, exclude=frozenset()):
        """git mode, at a rewritten statement pair whose names do not
        correspond (``print(render(invoices))`` after a loop of
        ``invoices.append(invoice(o))`` -> ``print(render([invoice(o) for o
        in orders]))``): the matched calls the two frames made up to this
        statement (before the call in ``exclude`` when the walk came out of
        it) whose return differs (``_differing_return``). None if none."""
        ta, tb = self.trace_a, self.trace_b
        fa, fb = ta.events[pa].fid, tb.events[pb].fid
        fra, frb = ta.frames.get(fa), tb.frames.get(fb)
        if fra is None or frb is None:
            return None
        if exclude:
            lim_a = min(exclude)
            ob = [self.index.b_of(x) for x in exclude]
            ob = [x for x in ob if x is not None]
            lim_b = min(ob) if ob else None
        else:
            lim_a = lim_b = None

        def calls(fr, side, seq, lim):
            if lim is None:
                ends = [c.seq for c in self._calls_in_step(side, fr.fid, seq)]
                lim = (max(ends) + 1) if ends else seq
            return [it for it in fr.items if isinstance(it, Call) and it.seq < lim]

        ca_all = calls(fra, "a", pa, lim_a)
        cb_set = {c.seq for c in calls(frb, "b", pb, lim_b)}
        pairs = []
        for c in ca_all:
            o = self.index.b_of(c.seq)
            if o is not None and o in cb_set:
                pairs.append((c, tb.events[o]))
        return self._differing_return(pairs)

    def _ctor_self(self, pa: int, pb: int, exclude=frozenset()):
        """``x = C(...)`` (also inside a comprehension, ``[C(i) for i in r]``):
        the value is the object ``C.__init__`` built from its first parameter
        (``self``), not a return value. Follow the latest matched ``__init__``
        callee whose ``self`` differs at its end into its writes of ``self``
        (``self.created = time.time()``); None when there is none."""
        ta, tb = self.trace_a, self.trace_b
        for ca, cb in reversed(self._callee_pairs(pa, pb, exclude)):
            fra, frb = ta.frames.get(ca.fid), tb.frames.get(cb.fid)
            if fra is None or frb is None or fra.code.name != "__init__" or frb.code.name != "__init__":
                continue
            if not ca.args or not cb.args:
                continue
            p = next(iter(ca.args))
            if p not in cb.args:
                continue
            end_a, end_b = self._frame_last(ta, ca.fid), self._frame_last(tb, cb.fid)
            ea, eb = self.va.value_after(ca.fid, p, end_a), self.vb.value_after(cb.fid, p, end_b)
            if ea is None or eb is None or self.comparator.equal(ea, eb):
                continue
            wa = self.va.last_write(ca.fid, p, end_a + 1)
            wb = self.vb.last_write(cb.fid, p, end_b + 1)
            if isinstance(wa, Call) and isinstance(wb, Call):
                continue
            return self._follow_writes(p, ca.fid, cb.fid, wa, wb)
        return None

    def _caught_raise(self, pa: int, pb: int, n: str):
        """``except E as n:`` reached for ``n``: link the raising step of the
        exception the handler caught (on each side) and continue with the
        raising line's uses (``raise AppError("bad " + kind)``); None when the
        step is not such a handler or a raise is not found."""
        node = self._info("a", pa).node
        if not isinstance(node, ast.ExceptHandler) or node.name != n:
            return None
        qa, qb = self._raise_step("a", pa), self._raise_step("b", pb)
        if qa is None or qb is None:
            return None
        return [self._link(qa, qb, Edge.DATA)], _uses(qa, qb)

    def _raise_step(self, side: str, seq: int) -> Optional[int]:
        """The step that RAISED the exception caught by the handler step
        ``seq``: scanning back from it, the deepest frame's Raise of the same
        exception (type and message) as the latest Raise in the handler's
        frame; then that frame's step at the raise. None if not found."""
        from forkpoint.tracefile.model import Raise

        t = self._t(side)
        fid = t.events[seq].fid
        key = None
        best = None
        lo = max(-1, seq - _SCAN_CAP)
        i = seq - 1
        while i > lo:
            ev = t.events[i]
            i -= 1
            if isinstance(ev, Raise):
                if key is None:
                    if ev.fid != fid:
                        continue
                    key = (ev.exc_type, ev.msg)
                    best = ev
                elif (ev.exc_type, ev.msg) == key:
                    fr, fb = t.frames.get(ev.fid), t.frames.get(best.fid)
                    if fr is not None and fb is not None and fr.depth >= fb.depth:
                        best = ev
            elif key is not None and isinstance(ev, Step) and ev.fid == fid:
                break  # back before the statement the exception came out of
        if best is None:
            return None
        return self._step_before(side, best.fid, best.seq + 1)

    def _code_only_site(self, side: str, seq: int) -> Optional[int]:
        """git: the step of a one-sided Call's call site (or a one-sided loop
        header step) when its line is changed in the srcmap, else None."""
        t = self._t(side)
        if not (0 <= seq < len(t.events)):
            return None
        ev = t.events[seq]
        q = self._caller_step(side, ev) if isinstance(ev, Call) else seq
        if q is None or not self._is_step(side, q) or not self._changed_at(side, q):
            return None
        return q

    def _handler_return(self, pa: int, pb: int):
        """After a matched raising step pair: the first matched call the
        raising frame made later (``__exit__`` of a ``with``, a cleanup
        helper) whose return value differs, followed into its return
        statement; None when there is none."""
        ta, tb = self.trace_a, self.trace_b
        fa, fb = ta.events[pa].fid, tb.events[pb].fid
        fr = ta.frames.get(fa)
        if fr is None:
            return None
        seqs = self._item_seqs("a", fa)
        i = bisect_left(seqs, pa)
        for it in fr.items[i:i + _SCAN_CAP]:
            if not isinstance(it, Call):
                continue
            ob = self.index.b_of(it.seq)
            if ob is None or tb.events[ob].fid != it.fid and not isinstance(tb.events[ob], Call):
                continue
            cb = tb.events[ob]
            if not isinstance(cb, Call) or cb.parent != fb:
                continue
            fra, frb = ta.frames.get(it.fid), tb.frames.get(cb.fid)
            if fra is None or frb is None:
                continue
            ra, rb = fra.end, frb.end
            if not (isinstance(ra, Return) and isinstance(rb, Return)):
                continue
            if self.comparator.equal(ra.value, rb.value):
                continue
            qa = self._return_step("a", fra.fid, ra.seq)
            qb = self._return_step("b", frb.fid, rb.seq)
            link = self._return_link(ra, rb, qa, qb)
            if qa is None or qb is None:
                return [link], _Cont("origin", it.seq, cb.seq)
            return [link], self._return_cont(qa, qb)
        return None

    def _first_header_callees(self, pa: int, pb: int, exclude=frozenset()) -> list:
        """Matched Call pairs of the loop's first header step (``_step_calls``
        fallback) for a ``for`` header step pair that made no call."""
        ta, tb = self.trace_a, self.trace_b
        ea, eb = ta.events[pa], tb.events[pb]
        ca = self._step_calls("a", ea.fid, pa, True)
        cb = {c.seq for c in self._step_calls("b", eb.fid, pb, True)}
        out = []
        for c in ca:
            if c.seq in exclude:
                continue
            other = self.index.b_of(c.seq)
            if other is not None and other in cb:
                out.append((c, tb.events[other]))
        return out

    def _is_for_header(self, pa: int) -> bool:
        node = self._info("a", pa).node
        return isinstance(node, (ast.For, ast.AsyncFor))

    def _received_yields(self, side: str, seq: int) -> list:
        """Yield events delivered to the step ``seq`` of frame f: yields of
        generator frames started by f (``Call.parent == f``: ``for v in
        gen()``, ``next(it)``, ``list(gen())``) between the step and f's
        next own event, in order (bounded scan)."""
        from forkpoint.tracefile.model import Yield

        t = self._t(side)
        ev = t.events[seq]
        fid = ev.fid
        out = []
        evs = t.events
        hi = min(len(evs), seq + 1 + _SCAN_CAP)
        for i in range(seq + 1, hi):
            e = evs[i]
            if e.fid == fid and not isinstance(e, Call):
                break
            if type(e) is Yield:
                fr = t.frames.get(e.fid)
                if fr is not None and fr.parent == fid:
                    out.append(e)
        return out

    def _awaited_returns(self, side: str, seq: int) -> list:
        """Return events of coroutine / generator frames created by the
        step's frame (``tasks = [fetch(i) ...]``) that finished while the
        step ran (``res = await asyncio.gather(*tasks)``: the event loop ran
        them while this frame was suspended), in order (bounded scan)."""
        from forkpoint.tracefile.model import Resume, Yield

        t = self._t(side)
        fid = t.events[seq].fid
        evs = t.events
        out = []
        hi = min(len(evs), seq + 1 + _SCAN_CAP)
        for i in range(seq + 1, hi):
            e = evs[i]
            if e.fid == fid and isinstance(e, (Step, Return)) and not isinstance(e, Call):
                break  # the frame's next step / its end (its own await Yield / Resume are skipped)
            if type(e) is Return and e.fid != fid:
                fr = t.frames.get(e.fid)
                if fr is None or not fr.call.parent or not any(type(x) in (Yield, Resume) for x in fr.events[:64]):
                    continue
                cs = self._caller_step(side, fr.call)
                if cs is not None and evs[cs].fid == fid:
                    out.append(e)
        return out

    def _awaited_return(self, pa: int, pb: int):
        """Follow the first coroutine whose return value differs among those
        the step awaited (``_awaited_returns``; paired by their matched Call
        events)."""
        ra = self._awaited_returns("a", pa)
        if not ra:
            return None
        rb = {self.trace_b.frames[r.fid].call.seq: r for r in self._awaited_returns("b", pb)}
        for xa in ra:
            cb = self.index.b_of(self.trace_a.frames[xa.fid].call.seq)
            xb = rb.get(cb) if cb is not None else None
            if xb is None or self.comparator.equal(xa.value, xb.value):
                continue
            qa = self._return_step("a", xa.fid, xa.seq)
            qb = self._return_step("b", xb.fid, xb.seq)
            link = self._return_link(xa, xb, qa, qb)
            if qa is None or qb is None:
                return [link], _Cont("origin", xa.seq, xb.seq)
            return [link], self._return_cont(qa, qb)
        return None

    def _resumed_yield(self, pa: int, pb: int):
        """The step pair received values from generators it resumed (a ``for``
        over a generator, ``next(g)``, ``list(g)``): follow the first yield
        pair whose values differ into the generator, at its ``yield``
        statement (the yielded expression's uses, or the branch that chose
        the yield when only one side ran it)."""
        ya, yb = self._received_yields("a", pa), self._received_yields("b", pb)
        for xa, xb in zip(ya, yb):
            if self.comparator.equal(xa.value, xb.value) and not self._order_differs(xa.value, xb.value):
                continue
            return self._yield_link(xa, xb)
        return None

    def _yield_link(self, xa, xb):
        """Link a differing Yield pair and continue in the generators at their
        ``yield`` statements; a generator expression's item is followed into
        the generator it iterates (``_comp_item``)."""
        links = []
        for _ in range(8):
            ia, ib = self._comp_item("a", xa), self._comp_item("b", xb)
            if ia is None or ib is None or (self.comparator.equal(ia.value, ib.value)
                                            and not self._order_differs(ia.value, ib.value)):
                break
            links.append(self._link(xa.seq, xb.seq, Edge.RETURN, va=xa.value, vb=xb.value))
            xa, xb = ia, ib
        qa = self._step_before("a", xa.fid, xa.seq)
        qb = self._step_before("b", xb.fid, xb.seq)
        links.append(self._link(xa.seq, xb.seq, Edge.RETURN, va=xa.value, vb=xb.value))
        if qa is None or qb is None:
            return links, _Cont("origin", xa.seq, xb.seq)
        return links, self._return_cont(qa, qb)

    def _child_yields(self, side: str, fid: int, before: int) -> list:
        """Yield events, before seq ``before``, of the generator frames frame
        ``fid`` started (``Call.parent == fid``), in time order (bounded)."""
        from forkpoint.tracefile.model import Yield

        t = self._t(side)
        kids = getattr(self, "_kids_cache", None)
        if kids is None:
            kids = self._kids_cache = {}
        km = kids.get(side)
        if km is None:
            km = kids[side] = {}
            for fr in t.frames.values():
                if fr.parent:
                    km.setdefault(fr.parent, []).append(fr.fid)
        out = []
        for k in km.get(fid, ()):
            fr = t.frames.get(k)
            if fr is None:
                continue
            for e in fr.events:
                if e.seq >= before:
                    break
                if type(e) is Yield:
                    out.append(e)
            if len(out) > _SCAN_CAP:
                break
        out.sort(key=lambda e: e.seq)
        return out

    def _iter_source(self, pa: int, pb: int):
        """A ``for`` header step pair over an iterator that a library object
        fed from the frame's generators (``groupby(recs, ...)`` reads ahead,
        ``zip``, ``chain``): the items those generators delivered before the
        header, paired in order; follow the first pair that differs, else the
        first item only one run received (its generator ran one more
        iteration). None when there is none (fixer round 7)."""
        ta, tb = self.trace_a, self.trace_b
        ya = self._child_yields("a", ta.events[pa].fid, pa)
        yb = self._child_yields("b", tb.events[pb].fid, pb)
        if not ya and not yb:
            return None
        for xa, xb in zip(ya, yb):
            if self.comparator.equal(xa.value, xb.value) and not self._order_differs(xa.value, xb.value):
                continue
            return self._yield_link(xa, xb)
        if len(ya) == len(yb):
            return None
        side, x = ("a", ya[len(yb)]) if len(ya) > len(yb) else ("b", yb[len(ya)])
        for _ in range(8):
            inner = self._comp_item(side, x)
            if inner is None:
                break
            x = inner
        q = self._step_before(side, x.fid, x.seq)
        link = self._link(x.seq if side == "a" else None, x.seq if side == "b" else None, Edge.RETURN,
                          va=x.value if side == "a" else None, vb=x.value if side == "b" else None)
        if q is None:
            return None
        return [link], _ctl(side, q)

    def _comp_item(self, side: str, y):
        """For a Yield ``y`` of a generator EXPRESSION frame (``(r for r in
        recs if ...)``: one line, no step per item), the Yield of the
        generator it iterates that delivered the item: the latest Yield of
        another frame since the genexpr's previous own event (fixer round 7).
        None for other frames, or when the genexpr iterates no recorded
        generator (a list)."""
        from forkpoint.tracefile.model import Yield

        t = self._t(side)
        code = t.code_of(y.fid)
        if code.name != "<genexpr>" and not code.qual.endswith("<genexpr>"):
            return None
        evs = t.events
        lo = max(-1, y.seq - _SCAN_CAP)
        for i in range(y.seq - 1, lo, -1):
            e = evs[i]
            if e.fid == y.fid:
                return None
            if type(e) is Yield:
                return e
        return None

    def _return_link(self, ra, rb, qa, qb) -> ChainStep:
        """'return' link at the Return events (seqs), shown at the line of
        the return statement that ran (``_return_step``; the Return event's
        own line is the last line executed, e.g. a ``with`` header's exit)."""
        link = self._link(ra.seq, rb.seq, Edge.RETURN, va=ra.value, vb=rb.value)
        if qa is not None:
            fa, la = self.trace_a.file_line(qa)
            if la != link.line and fa == link.file:
                link.line = la
                link.note = self._du("a").at(fa, la).text
            if qb is not None:
                fb, lb = self.trace_b.file_line(qb)
                link.b_line = lb if lb != link.line else None
        return link

    def _return_step(self, side: str, fid: int, ret_seq: int) -> Optional[int]:
        """The step that ran the ``return`` statement of a frame ending at
        ``ret_seq``: its last step, unless that is cleanup run after the
        return statement (a ``with`` exit, a ``finally`` body): then the
        latest earlier step whose statement returns (a few steps back)."""
        last = self._step_before(side, fid, ret_seq)
        if last is None:
            return None
        if self._info(side, last).returns:
            return last
        steps = self._step_seqs(side, fid)
        i = bisect_left(steps, last) - 1
        for _ in range(8):
            if i < 0:
                break
            q = steps[i]
            if self._info(side, q).returns:
                return q
            i -= 1
        return last

    def _return_cont(self, qa: int, qb: int) -> _Cont:
        """Continuation after a 'return' link whose last steps are (qa, qb):
        the returned expression's uses when both sides ran the same return
        statement (a matched step pair); when they returned from different
        statements (``return 0`` in A, ``return 5`` in B), the value differs
        because of the branch that chose the statement: its control
        dependence, from the side whose return step is unmatched."""
        if self.index.b_of(qa) == qb:
            return _uses(qa, qb)
        if self.index.b_of(qa) is None and self.index.a_of(qb) is None and self._changed_at("a", qa) \
                and self._changed_at("b", qb):
            # git mode: both returns are rewritten statements (a reformatted ``return {...}``):
            # they are the same return of a matched call in each revision
            return _uses(qa, qb)
        if self.index.b_of(qa) is None:
            return _ctl("a", qa)
        if self.index.a_of(qb) is None:
            return _ctl("b", qb)
        return _uses(qa, qb)

    def _callee_mutation(self, pa: int, pb: int, n: str, exclude=frozenset()):
        """``n`` changed during this step but the line does not assign it: find
        the callee that mutated the object (a parameter bound to the same
        object whose value changed inside the callee) and continue at the
        callee's write."""
        ta, tb = self.trace_a, self.trace_b
        ea, eb = ta.events[pa], tb.events[pb]
        info = self._du("a").at(ta.code_of(ea.fid).file, ea.line)
        if n in info.defs:
            return None
        _oa, before_a = self._resolve("a", ea.fid, n, pa)
        _ob, before_b = self._resolve("b", eb.fid, n, pb)
        if before_a is None or before_b is None:
            return None
        for ca, cb in self._callee_pairs(pa, pb, exclude):
            for p, enc in ca.args.items():
                if not (enc_identical(enc, before_a) and enc_identical(cb.args.get(p), before_b)):
                    continue
                end_a = self._frame_last(ta, ca.fid)
                end_b = self._frame_last(tb, cb.fid)
                if self.comparator.equal(self.va.value_after(ca.fid, p, end_a),
                                         self.vb.value_after(cb.fid, p, end_b)):
                    continue
                wa = self.va.last_write(ca.fid, p, end_a + 1)
                wb = self.vb.last_write(cb.fid, p, end_b + 1)
                if isinstance(wa, Call) and isinstance(wb, Call):
                    continue
                return self._follow_writes(p, ca.fid, cb.fid, wa, wb)
        res = self._global_mutation(pa, pb, n, _oa, _ob)
        if res is None:
            res = self._alias_mutation(pa, pb, n, _oa, _ob)
        return res

    def _alias_mutation(self, pa: int, pb: int, n: str, oa, ob):
        """``n`` changed during the step on one side although neither the
        statement nor any argument of its calls is ``n`` (``ok = a.add(x)``
        also changes ``b``): ``n`` shares a mutable object with something a
        callee mutated (aliasing; e.g. a mutable default argument ``members=[]``
        shared by two instances). Value fingerprints carry no object identity,
        so the sharing itself is not recorded; the walk links the callee's
        mutating step, then the statement that bound ``n`` and, when the call
        there left a parameter with a mutable default (a container typetag)
        unpassed, continues at that default ('default' continuation: the def
        line, a CODE origin in git mode). Else the origin is UNKNOWN labelled
        as a shared mutable object."""
        ta, tb = self.trace_a, self.trace_b
        changed = [side for side, seq, ev in (("a", pa, ta.events[pa]), ("b", pb, tb.events[pb]))
                   if isinstance(ev, Step) and n in (ev.delta or {})]
        if len(changed) != 1:
            return None
        side = changed[0]
        seq = pa if side == "a" else pb
        info = self._info(side, seq)
        if n in info.uses or n in info.defs or n in info.mutates:
            return None
        mut = self._mutating_step(side, seq)
        if mut is None:
            return None
        other = self.index.other(side, mut)
        ma, mb = (mut, other) if side == "a" else (other, mut)
        va = self.va.value_after(oa, n, pa) if oa else None
        vb = self.vb.value_after(ob, n, pb) if ob else None
        link = self._link(ma, mb, Edge.DATA, var=n, va=va, vb=vb, path=self._path(n, va, vb))
        link.note = (link.note + "  " if link.note else "") + f"(also changes `{n}`: a shared mutable object)"
        links = [link]
        owner = oa if side == "a" else ob
        w = self._v(side).last_write(owner, n, seq) if owner else None
        if isinstance(w, Step):
            wo = self.index.other(side, w.seq)
            wa, wb = (w.seq, wo) if side == "a" else (wo, w.seq)
            if wa is not None and wb is not None:
                links.append(self._link(wa, wb, Edge.DATA))
                for ca, cb in self._callee_pairs(wa, wb):
                    for p, enc in sorted(ca.args.items()):
                        mutable = enc_type(enc) in _MUTABLE_TYPETAGS or enc_type(cb.args.get(p)) in _MUTABLE_TYPETAGS
                        if mutable and self._defaulted("a", ca, p) and self._defaulted("b", cb, p):
                            return links, _Cont("default", ca.seq, cb.seq, var=p)
                if self._differing(wa, wb, self._line_uses(wa, wb)):
                    # the binding chose another object (``b = a if flag else []``): its inputs
                    return links, _uses(wa, wb)
                if self._stmt_origin(side, w.seq):
                    # ``b = Team() if os.environ.get(..) else Team(x, [])``: a source on the line chose
                    return links, _Cont("origin", wa, wb)
        ev = self._t(side).events[seq]
        file = self._t(side).code_of(ev.fid).file
        o = ChainOrigin(origin=Origin.UNKNOWN, label=f"`{n}` shares a mutable object with a value changed by "
                                                     f"`{info.text}` (aliasing; object identity is not recorded)",
                        file=file, line=ev.line, side=side, seq={"a": pa if side == "a" else None,
                                                                  "b": pb if side == "b" else None},
                        detail={"aliased": n})
        return links, _Cont("origin_obj", obj=o)

    def _mutating_step(self, side: str, seq: int) -> Optional[int]:
        """The last step, in the subtrees of the calls step ``seq`` made (at
        most 2 levels deep), whose statement mutates an object in place
        (DefUse ``mutates``: ``self.members.append(x)``, ``d[k] = v``)."""
        t = self._t(side)
        fid = t.events[seq].fid
        best = None
        todo = [(c, 0) for c in self._calls_in_step(side, fid, seq)]
        seen = 0
        while todo and seen < _SCAN_CAP:
            call, depth = todo.pop()
            fr = t.frames.get(call.fid)
            if fr is None:
                continue
            for it in fr.items:
                seen += 1
                if isinstance(it, Call):
                    if depth < 2:
                        todo.append((it, depth + 1))
                elif self._info(side, it.seq).mutates and (best is None or it.seq > best):
                    best = it.seq
        return best

    def _global_mutation(self, pa: int, pb: int, n: str, oa, ob):
        """``n`` (a module global, e.g. a cache dict) changed during a step that
        made calls: find the last step in the calls' subtrees that assigns or
        mutates the global ``n`` (a name that is not a local of that frame)."""
        va = self.va.value_after(oa, n, pa) if oa else None
        vb = self.vb.value_after(ob, n, pb) if ob else None
        best = self._global_writer("a", pa, n)
        if best is None:
            # only B's calls wrote it (a write inside a branch B alone took): a one-sided link,
            # then the control dependence of that write
            best_b = self._global_writer("b", pb, n)
            if best_b is None:
                return None
            other = self.index.a_of(best_b)
            if other is None:
                link = self._link(None, best_b, Edge.DATA, var=n, va=va, vb=vb, path=self._path(n, va, vb))
                return [link], _ctl("b", best_b)
            best = other
        other = self.index.b_of(best)
        if other is None:
            link = self._link(best, None, Edge.DATA, var=n, va=va, vb=vb, path=self._path(n, va, vb))
            return [link], _ctl("a", best)
        link = self._link(best, other, Edge.DATA, var=n, va=va, vb=vb, path=self._path(n, va, vb))
        names = sorted(set(self._line_uses(best, other)) - {n})
        return [link], _uses(best, other, names)

    def _import_source(self, pa: int, pb: int, n: str):
        """At ``from mod import X [as n]``: follow ``X``'s latest write in
        ``mod``'s recorded module frame (a constant edited in another module,
        an ENV read at import time); None when the step is not such an
        import or the module was not recorded."""
        node = self._info("a", pa).node
        if not isinstance(node, ast.ImportFrom) or not node.module:
            return None
        orig = next((al.name for al in node.names if (al.asname or al.name) == n), None)
        if orig is None:
            return None
        found = []
        for side in ("a", "b"):
            t, vi = self._t(side), self._v(side)
            self._module_frame(side, "")  # builds the {file: module fid} map
            want = node.module.replace(".", "/")
            mod = None
            for file, fid in sorted(self._modules[side].items()):
                stem = file[:-3] if file.endswith(".py") else file
                if stem.endswith("/__init__"):
                    stem = stem[:-len("/__init__")]
                if stem == want or stem.endswith("/" + want):
                    mod = fid
                    break
            fr = t.frames.get(mod) if mod is not None else None
            w = vi.last_write(mod, orig, fr.last_seq + 1) if fr is not None and orig in self._names(side, mod) else None
            found.append((mod, w))
        (ma, wa), (mb, wb) = found
        if wa is None and wb is None:
            return None
        return self._follow_writes(orig, ma, mb, wa, wb)

    def _global_writer(self, side: str, seq: int, n: str) -> Optional[int]:
        t = self._t(side)
        du = self._du(side)
        frames = [c.fid for c in self._calls_in_step(side, t.events[seq].fid, seq)]
        best = None
        budget = _SCAN_CAP
        while frames and budget > 0:
            fr = t.frames.get(frames.pop())
            if fr is None:
                continue
            local = self._names(side, fr.fid)
            for it in fr.items:
                budget -= 1
                if isinstance(it, Call):
                    frames.append(it.fid)
                elif n not in local and (best is None or it.seq > best):
                    info = du.at(fr.code.file, it.line)
                    if n in info.mutates or n in info.defs or any(p.split(".", 1)[0] == n for p in info.def_paths):
                        best = it.seq
        return best

    def _free_var(self, n: str, ca, cb):
        """``n`` bound at frame entry but not a parameter of the callee: a
        closure (free) variable. Follow it in the enclosing function's latest
        frame that ended before the call; None if ``n`` is a real parameter."""
        out = []
        for side, call in (("a", ca), ("b", cb)):
            t = self._t(side)
            fr = t.frames.get(call.fid)
            if fr is None or ".<locals>." not in fr.code.qual:
                return None
            code = fr.code
            if n in self._du(side).params(code.file, code.first, code.qual):
                return None
            outer_qual = code.qual.rsplit(".<locals>.", 1)[0]
            outer = None
            for f in t.frames.values():
                if f.code.qual == outer_qual and f.code.file == code.file and f.call.seq < call.seq and \
                        n in self._names(side, f.fid) and (outer is None or f.call.seq > outer.call.seq):
                    outer = f
            if outer is None:
                return None
            out.append(self._cell_writer(side, n, outer, call))
        (fa, wa), (fb, wb) = out
        if wa is None and wb is None:
            return None
        return self._follow_writes(n, fa, fb, wa, wb)

    def _cell_writer(self, side: str, n: str, outer, call) -> tuple:
        """(owner fid, writer event) of the latest write of the closure cell
        ``n`` before ``call``: in the enclosing frame ``outer`` itself or in
        any closure of it that ran before the call and rebinds ``n``
        (``nonlocal n``: a sibling ``refill()`` or an earlier call of the same
        closure). A closure frame's own entry binding is not a write."""
        t = self._t(side)
        vi = self._v(side)
        code = outer.code
        prefix = code.qual + ".<locals>."
        best = vi.last_write(outer.fid, n, min(outer.last_seq + 1, call.seq))
        owner = outer.fid
        for f in t.frames.values():
            if f is outer or f.code.file != code.file or not f.code.qual.startswith(prefix):
                continue
            if not (outer.call.seq < f.call.seq < call.seq) or n not in self._names(side, f.fid):
                continue
            w = vi.last_write(f.fid, n, min(f.last_seq + 1, call.seq))
            if w is None or isinstance(w, Call):
                continue
            if best is None or w.seq > best.seq:
                best, owner = w, f.fid
        return owner, best

    @staticmethod
    def _frame_last(t: Trace, fid: int) -> int:
        fr = t.frames.get(fid)
        return fr.last_seq if fr is not None else 0

    # ------------------------------------------------------------ control dependence
    def _controller(self, side: str, seq: int, *, self_check: bool = True):
        """(a_seq, b_seq) of the step pair that decided whether the one-sided
        event ``seq`` ran: the earliest unmatched enclosing loop header between
        it and the nearest matched step (the first extra iteration; paired with
        the other run's next evaluation of that header), else the nearest matched
        step before it in its frame, climbing to the callers. None if none."""
        t = self._t(side)
        if not (0 <= seq < len(t.events)):
            return None
        ev = t.events[seq]
        if isinstance(ev, Call):
            fid, q, line = ev.parent, ev.seq, ev.line
        else:
            fid, q, line = ev.fid, ev.seq, ev.line
        include_self = self_check and isinstance(ev, Step)
        for _hop in range(_HOP_CAP):
            fr = t.frames.get(fid)
            if fr is None:
                return None
            items = fr.items
            seqs = self._item_seqs(side, fid)
            pos = bisect_left(seqs, q)
            i = pos if include_self and pos < len(seqs) and seqs[pos] == q else pos - 1
            include_self = False
            matched = None
            header = None
            lo = max(-1, i - _SCAN_CAP)
            while i > lo:
                it = items[i]
                if isinstance(it, Step):
                    if self.index.other(side, it.seq) is not None:
                        matched = it
                        break
                    if self._encloses_loop(side, fr.code.file, it.line, line):
                        # the EARLIEST unmatched enclosing header of the unmatched stretch: the first
                        # extra iteration decided all later ones (one control link, not one per iteration)
                        header = it
                i -= 1
            if header is not None:
                pair = self._pair_header(side, fr, header, matched)
                if pair is not None:
                    return pair
            if matched is not None:
                other = self.index.other(side, matched.seq)
                return (matched.seq, other) if side == "a" else (other, matched.seq)
            # nothing matched before it in this frame: the caller decided
            call = fr.call
            if not call.parent:
                return None
            if self.index.other(side, call.seq) is not None:
                st = self._step_before(side, call.parent, call.seq)
                if st is not None:
                    other = self.index.other(side, st)
                    if other is not None:
                        return (st, other) if side == "a" else (other, st)
            fid, q, line = call.parent, call.seq, call.line
        return None

    def _raise_in(self, pa: int, pb: int):
        """When a callee made during the step pair unwound (exception) on one
        side but returned on the other, descend to the raising step pair (the
        deepest matched last step of the unwinding frames); else None."""
        from forkpoint.tracefile.model import Unwind

        found = None
        for _depth in range(_HOP_CAP):
            nxt = None
            for ca, cb in self._callee_pairs(pa, pb):
                fra, frb = self.trace_a.frames.get(ca.fid), self.trace_b.frames.get(cb.fid)
                if fra is None or frb is None:
                    continue
                if isinstance(fra.end, Unwind) != isinstance(frb.end, Unwind):
                    nxt = (fra, frb)
                    break
            if nxt is None:
                break
            fra, frb = nxt
            # the raising step = the unwinding frame's last step, paired with its partner
            if isinstance(fra.end, Unwind):
                la = self._step_before("a", fra.fid, fra.last_seq + 1)
                lb = self.index.b_of(la) if la is not None else None
            else:
                lb = self._step_before("b", frb.fid, frb.last_seq + 1)
                la = self.index.a_of(lb) if lb is not None else None
            if la is None or lb is None:
                break
            pa, pb = la, lb
            found = (pa, pb)
        return found

    def _encloses_loop(self, side: str, file: str, header_line: int, line: int) -> bool:
        """True if ``header_line`` is a for/while header whose statement
        contains ``line``."""
        info = self._du(side).at(file, header_line)
        if info.branch_kind not in ("for", "while") or info.node is None:
            return False
        node = info.node
        start = getattr(node, "lineno", header_line)
        end = getattr(node, "end_lineno", None) or header_line
        return start <= line <= end

    def _pair_header(self, side: str, fr, header, matched):
        """Pair an unmatched loop-header step with the other run's next
        evaluation of the same header (after the partner of ``matched``)."""
        osd = "b" if side == "a" else "a"
        ocall = self.index.other(side, fr.call.seq)
        if ocall is None:
            return None
        ot = self._t(osd)
        ofid = ot.events[ocall].fid
        ofr = ot.frames.get(ofid)
        hline = self._map_line(side, fr.code.file, header.line)
        if ofr is None or hline is None:
            return None
        oseqs = self._item_seqs(osd, ofid)
        start = 0
        if matched is not None:
            m_other = self.index.other(side, matched.seq)
            if m_other is not None:
                start = bisect_left(oseqs, m_other) + 1
        items = ofr.items
        for j in range(start, min(len(items), start + _SCAN_CAP)):
            it = items[j]
            if isinstance(it, Step) and it.line == hline:
                return (header.seq, it.seq) if side == "a" else (it.seq, header.seq)
        return None

    def _map_line(self, side: str, file: str, line: int) -> Optional[int]:
        """The other side's line for ``line`` (git mode: srcmap; else equal)."""
        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False):
            return line
        m = sm.a_to_b(file, line) if side == "a" else sm.b_to_a(file, line)
        if m is None:
            m = sm.modified_pair(file, side, line)
        return m

    # ------------------------------------------------------------ origins
    def _origin(self, pa, pb, assume_sets=frozenset()) -> ChainOrigin:
        """Terminal at the step pair (or one-sided step): sources.match on the
        statement and the values it reads, else UNKNOWN."""
        from forkpoint.cause import sources

        side = "a" if pa is not None else "b"
        seq = pa if pa is not None else pb
        if seq is None:
            return self._unknown_origin("a", 0)
        if self._is_step(side, seq) and (self._changed_at("a", pa) or self._changed_at("b", pb)):
            return self._code_origin(pa, pb)  # git mode: the statement itself changed
        t = self._t(side)
        if not self._is_step(side, seq):
            st = t.step_at_or_before(seq) if 0 <= seq < len(t.events) else None
            if st is None:
                return self._unknown_origin(side, seq)
            ev = st
        else:
            ev = t.events[seq]
        file = t.code_of(ev.fid).file
        info = self._du(side).at(file, ev.line)
        tt, disp = self._reads(side, ev.fid, info, ev.seq)
        for p in info.paths:
            # fields of objects whose displays differ only in a set's order (``_order_only``)
            if p.partition(".")[0] in assume_sets and p not in tt:
                tt[p] = "set"
        m = sources.match(info.node, tt, disp, self._du(side).imports(file))
        if m is not None and m.origin is Origin.ENV and self._argv_equal(m.detail):
            m = self._other_argv(m)  # the first argument read is equal: another one the statement reads?
        if m is not None and m.origin is Origin.ENV and self._argv_equal(m.detail):
            m = None  # sys.argv is not the origin: the runs had the same command-line arguments
        if (m is None or m.origin is Origin.UNKNOWN) and (self._thread_ran("a", pa) or self._thread_ran("b", pb)):
            # threads=all: another thread ran while this step ran (its effects are the
            # step's delta): the difference comes from thread scheduling, not from this line
            origin, label, detail = Origin.UNKNOWN, THREAD_LABEL, {"thread": True}
        elif m is None:
            origin, label, detail = Origin.UNKNOWN, _unknown_label(info), {}
        else:
            origin, label, detail = m.origin, m.label, dict(m.detail)
            if origin is Origin.INPUT:
                detail, label = self._input_detail(side, ev, info, detail, pa, pb)
            elif origin is Origin.FS_ORDER and pa is not None and pb is not None \
                    and self._listing_contents_differ(pa, pb, info):
                # the two listings hold different entries, not the same entries in another order
                detail["contents_differ"] = True
                label = f"file-system contents differ ({detail.get('call') or 'listing'}() lists other entries)"
        both = pa is not None and pb is not None
        o = ChainOrigin(origin=origin, label=label, file=file, line=ev.line, side="both" if both else side,
                        seq={"a": pa, "b": pb}, detail=detail)
        if both:
            fb, lb = self.trace_b.file_line(pb)
            if lb != o.line:
                o.b_line = lb
            if fb != o.file:
                o.b_file = fb
        return o

    def _through_seed(self, o: ChainOrigin):
        """A RANDOM origin whose generator was SEEDED with a value that differs
        between the runs (``random.seed(int(time.time() * 1000))``, ``RNG =
        random.Random(seed)``): the draw is not the real origin, the seed is.
        Returns (links, continuation) that continue the walk at the seeding
        statement (a 'data' link, then the seed's inputs), else ``o``."""
        if o.origin is not Origin.RANDOM or o.side != "both":
            return o
        sa, sb = (o.seq or {}).get("a"), (o.seq or {}).get("b")
        det = o.detail or {}
        inst = det.get("instance")
        call = det.get("call") or ""
        if sa is None or sb is None or (inst is None and not call.startswith(("random.", "numpy.random.",
                                                                               "np.random."))):
            return o  # secrets / uuid / os.urandom cannot be seeded
        qa = self._seed_step("a", sa, inst)
        if qa is None:
            return o
        qb = self.index.other("a", qa)
        if qb is None or not self._is_step("b", qb):
            qb = self._seed_step("b", sb, inst)
        if qb is None:
            return o
        names = self._seed_names("a", qa, inst)
        if names and self._differing(qa, qb, names):
            return [self._link(qa, qb, Edge.DATA)], _uses(qa, qb, names)
        # an inline seed expression (``random.seed(int(time.time() * 1000))``): the seeding
        # statement is itself an origin of another kind (TIME, ENV, IDENTITY ...)
        if self._stmt_origin("a", qa, exclude=(Origin.RANDOM,)):
            return [self._link(qa, qb, Edge.DATA)], _Cont("origin", qa, qb)
        return o  # seeded alike (or from the OS): the draws themselves are the origin

    def _stmt_origin(self, side: str, seq: int, exclude=()) -> bool:
        """True when the statement of step ``seq`` itself matches a known
        origin (sources.match; not UNKNOWN nor a kind in ``exclude``)."""
        from forkpoint.cause import sources

        t = self._t(side)
        ev = t.events[seq]
        info = self._du(side).at(t.code_of(ev.fid).file, ev.line)
        if info is None or info.node is None:
            return False
        tt, disp = self._reads(side, ev.fid, info, seq)
        m = sources.match(info.node, tt, disp, self._du(side).imports(info.file))
        return m is not None and m.origin is not Origin.UNKNOWN and m.origin not in exclude

    def _seed_step(self, side: str, seq: int, inst: Optional[str]) -> Optional[int]:
        """Latest step before ``seq`` (any frame, at most _SCAN_CAP steps back)
        that seeds the module generator (inst None) or the instance ``inst``."""
        from forkpoint.cause import sources

        t = self._t(side)
        i = bisect_left(t.step_seqs, seq) - 1
        lo = max(-1, i - _SCAN_CAP)
        words = ("seed",) if inst is None else ("seed", "Random", "RandomState", "default_rng")
        du = self._du(side)
        while i > lo:
            st = t.steps[i]
            i -= 1
            file = t.code_of(st.fid).file
            text = t.source_line(file, st.line)
            if not any(w in text for w in words):
                continue
            info = du.at(file, st.line)
            if sources.seed_call(info.node, du.imports(file), inst) is not None:
                return st.seq
        return None

    def _seed_names(self, side: str, seq: int, inst: Optional[str]) -> list:
        """Names read by the seeding call's arguments at step ``seq``."""
        from forkpoint.cause import sources

        t = self._t(side)
        file, line = t.file_line(seq)
        du = self._du(side)
        call = sources.seed_call(du.at(file, line).node, du.imports(file), inst)
        if call is None:
            return []
        out = []
        for arg in list(call.args) + [k.value for k in call.keywords]:
            for n in ast.walk(arg):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in out:
                    out.append(n.id)
        return sorted(out)

    def _listing_contents_differ(self, pa: int, pb: int, info) -> bool:
        """FS_ORDER origin step pair: True when the listings it produced (the
        names it binds, or the value it returns) hold different ENTRIES on
        the two sides (compared sorted), False when only their order differs
        or when the displays are too long / not literal to tell."""
        ea_list, eb_list = [], []
        ta, tb = self.trace_a, self.trace_b
        sa, sb = ta.events[pa], tb.events[pb]
        if isinstance(info.node, (ast.For, ast.AsyncFor)):
            # ``for f in os.listdir(d)``: the entries are the loop targets bound on the header line
            # from the origin step on (a different number of iterations is a different listing)
            got = []
            for side, ev, vx in (("a", sa, self.va), ("b", sb, self.vb)):
                vals = []
                for n in sorted(info.defs):
                    for w in vx.writes(ev.fid, n):
                        if w.seq >= ev.seq and getattr(w, "line", None) == ev.line and isinstance(w, Step):
                            vals.append((n, enc_display(w.delta.get(n))))
                        if len(vals) > _SCAN_CAP:
                            return False
                got.append(sorted(vals))
            return got[0] != got[1]
        for n in sorted(info.defs):
            ea_list.append(self.va.value_after(sa.fid, n, pa))
            eb_list.append(self.vb.value_after(sb.fid, n, pb))
        ra = next((x.value for x in getattr(sa, "extras", ()) if isinstance(x, Return)), None)
        rb = next((x.value for x in getattr(sb, "extras", ()) if isinstance(x, Return)), None)
        if ra is not None or rb is not None:
            ea_list.append(ra)
            eb_list.append(rb)
        for ea, eb in zip(ea_list, eb_list):
            if ea is None or eb is None or self.comparator.equal(ea, eb):
                continue
            la, lb = _literal_items(enc_display(ea)), _literal_items(enc_display(eb))
            if la is None or lb is None:
                continue
            if sorted(la, key=repr) != sorted(lb, key=repr):
                return True
        return False

    def _input_detail(self, side: str, ev, info, detail: dict, pa, pb) -> tuple:
        from forkpoint.cause import sources

        reader = detail.get("reader")
        if sources.is_line_read(info.node, reader):
            detail["source_line"] = self._line_count(side, ev, reader)
        if not detail.get("source") and reader:
            detail["source"] = self._reader_source(side, ev.fid, reader, ev.seq)
        if pa is not None and pb is not None and side == "a":
            # the other run may read another file (ok.csv vs bad.csv): name both
            evb = self.trace_b.events[pb]
            if isinstance(evb, Step):
                ib = self._du("b").at(self.trace_b.code_of(evb.fid).file, evb.line)
                tt, disp = self._reads("b", evb.fid, ib, pb)
                mb = sources.match(ib.node, tt, disp, self._du("b").imports(ib.file))
                src_b = mb.detail.get("source") if mb is not None and mb.origin is Origin.INPUT else None
                rb = mb.detail.get("reader") if mb is not None else None
                if not src_b and rb:
                    src_b = self._reader_source("b", evb.fid, rb, pb)
                if src_b and detail.get("source") and src_b != detail["source"]:
                    detail["a_source"] = detail["source"]
                    detail["source"] = src_b
        return detail, sources.input_label(detail)

    def _reader_source(self, side: str, fid: int, reader: str, seq: int, depth: int = 0) -> Optional[str]:
        """Where a reader object (csv reader, file) came from: follow its last
        write back (at most 3 hops) to an open('path') / name='path'."""
        from forkpoint.cause import sources

        if depth > 3:
            return None
        w = self._binding_write(side, fid, reader, seq)
        if w is None or not self._is_step(side, w.seq):
            return None
        t = self._t(side)
        info = self._du(side).at(t.code_of(fid).file, w.line)
        tt, disp = self._reads(side, fid, info, w.seq)
        m = sources.match(info.node, tt, disp, self._du(side).imports(info.file))
        if m is not None and m.origin is Origin.INPUT:
            if m.detail.get("source"):
                return m.detail["source"]
            r = m.detail.get("reader")
            if r and r != reader:
                return self._reader_source(side, fid, r, w.seq, depth + 1)
        for n in sorted(info.uses):
            if n != reader and tt.get(n) in (sources.FILE_TYPETAGS | sources.CSV_TYPETAGS):
                return self._reader_source(side, fid, n, w.seq, depth + 1)
        return None

    def _binding_write(self, side: str, fid: int, name: str, seq: int):
        """The latest write of ``name`` before ``seq`` by a statement that
        BINDS it (``reader = csv.DictReader(fh)``), skipping writes that only
        changed the object's state (a DictReader's ``line_num`` changes on
        every ``for row in reader`` step); the latest write when none binds
        it within the scan bound."""
        vx = self._v(side)
        w = first = vx.last_write(fid, name, seq)
        t = self._t(side)
        file = t.code_of(fid).file
        binds: dict = {}
        for _ in range(_SCAN_CAP):
            if w is None or not self._is_step(side, w.seq):
                return w if w is not None else first
            b = binds.get(w.line)
            if b is None:
                b = binds[w.line] = name in self._du(side).at(file, w.line).defs
            if b:
                return w
            w = vx.last_write(fid, name, w.seq)
        return first

    def _line_count(self, side: str, ev, reader: Optional[str] = None) -> int:
        """1-based number of line reads up to ev: the steps of ev's frame on
        ev's line, plus (when the reader variable is known) the steps on other
        lines of the frame that read one line / row of the same reader
        (``header = next(reader)`` before ``for row in reader``), counted from
        the reader's last binding (a reader reused for several files restarts)."""
        fr = self._t(side).frames.get(ev.fid)
        if fr is None:
            return 1
        start = -1
        other_lines: dict = {}
        header = 0
        if reader:
            w = self._binding_write(side, ev.fid, reader, ev.seq)
            if w is not None:
                start = w.seq
                if self._is_step(side, w.seq) and _dictreader_reads_header(
                        self._du(side).at(fr.code.file, w.line).node):
                    header = 1  # csv.DictReader(fh) consumed the header row itself
        n = 0
        for it in fr.items:
            if it.seq > ev.seq:
                break
            if not isinstance(it, Step) or it.seq <= start:
                continue
            if it.line == ev.line:
                n += 1
            elif reader:
                ok = other_lines.get(it.line)
                if ok is None:
                    from forkpoint.cause import sources

                    node = self._du(side).at(fr.code.file, it.line).node
                    ok = other_lines[it.line] = (not isinstance(node, (ast.For, ast.AsyncFor))
                                                 and sources.is_line_read(node, reader))
                if ok:
                    n += 1
        return max(1, n) + header

    def _reads(self, side: str, fid: int, info, seq: int) -> tuple:
        """typetags / displays of the values a statement reads (before seq)."""
        tt, disp = {}, {}
        for n in sorted(info.uses):
            _o, enc = self._resolve(side, fid, n, seq)
            if enc is None:
                continue
            if isinstance(enc, list) and len(enc) >= 3:
                tt[n] = enc[2]
            disp[n] = enc_display(enc)
        for p in sorted(info.paths):
            base, _, attr = p.partition(".")
            if attr and "." not in attr and base in disp:
                tag = _field_type(disp[base], attr)
                if tag is None and base in tt:
                    # the instance display was cut before the field: what the class assigns to it
                    tag = self._static_field_type(side, tt[base], attr)
                if tag:
                    tt[p] = tag
        if info.calls:
            # the values returned by the statement's recorded callees, keyed '<name>()' (sources:
            # ``for t in normalize(x)`` iterates a set when normalize() returned one)
            for c in self._step_calls(side, fid, seq, isinstance(info.node, (ast.For, ast.AsyncFor))):
                fr = self._t(side).frames.get(c.fid)
                end = fr.end if fr is not None else None
                if isinstance(end, Return) and isinstance(end.value, list) and len(end.value) >= 3:
                    tt.setdefault(fr.code.qual.rsplit(".", 1)[-1] + "()", end.value[2])
        return tt, disp

    def _static_field_type(self, side: str, cls: str, attr: str) -> Optional[str]:
        """Typetag of instance attribute ``attr`` of class ``cls`` from the
        class's source: every ``self.<attr> = <expr>`` (or annotated
        assignment) in its methods assigns a set / frozenset / dict / list /
        tuple display, comprehension or constructor call of one kind -> that
        kind; None when unknown or mixed. Used when the instance display was
        cut before the field (``--repr-len``)."""
        cache = self.__dict__.setdefault("_sft_cache", {})
        key = (side, cls, attr)
        if key in cache:
            return cache[key]
        t = self._t(side)
        files = sorted({c.file for c in t.codes.values() if c.qual.startswith(cls + ".")})
        kinds = set()
        for file in files:
            src = t.source_text(file)
            try:
                tree = ast.parse(src or "")
            except (SyntaxError, ValueError):
                continue
            for cdef in ast.walk(tree):
                if not (isinstance(cdef, ast.ClassDef) and cdef.name == cls):
                    continue
                for sub in ast.walk(cdef):
                    if isinstance(sub, ast.Assign):
                        targets, value = sub.targets, sub.value
                    elif isinstance(sub, (ast.AnnAssign, ast.AugAssign)) and sub.value is not None:
                        targets, value = [sub.target], sub.value
                        if isinstance(sub, ast.AugAssign):
                            continue
                    else:
                        continue
                    for tg in targets:
                        if isinstance(tg, ast.Attribute) and tg.attr == attr and isinstance(tg.value, ast.Name) \
                                and tg.value.id == "self":
                            kinds.add(_expr_kind(value))
        tag = next(iter(kinds)) if len(kinds) == 1 else None
        cache[key] = tag
        return tag

    def _step_calls(self, side: str, fid: int, seq: int, loop_header: bool) -> list:
        """Calls made by the step; for a ``for`` header step that made none
        (iteration k > 1 does not re-evaluate the iterable), the calls of the
        loop's first header step (the nearest earlier step of the same line
        in the frame that made calls)."""
        calls = self._calls_in_step(side, fid, seq)
        if calls or not loop_header:
            return calls
        t = self._t(side)
        line = t.events[seq].line
        steps = self._step_seqs(side, fid)
        i = bisect_left(steps, seq) - 1
        lo = max(-1, i - _SCAN_CAP)
        while i > lo:
            q = steps[i]
            if t.events[q].line == line:
                calls = self._calls_in_step(side, fid, q)
                if calls:
                    return calls
            i -= 1
        return []

    def _code_origin(self, pa, pb) -> ChainOrigin:
        from forkpoint.cause import sources

        fa, la = self.trace_a.file_line(pa) if pa is not None else (None, None)
        fb, lb = self.trace_b.file_line(pb) if pb is not None else (None, None)
        if pa is not None and pb is None:
            fb, lb = fa, self._map_line("a", fa, la)
        elif pb is not None and pa is None:
            fa, la = fb, self._map_line("b", fb, lb)
        ta = self._src_text("a", fa, la)
        tb = self._src_text("b", fb, lb)
        file = (fa if pa is not None else fb) or ""
        m = sources.code_origin(file, la, ta, lb, tb)
        both = pa is not None and pb is not None
        o = ChainOrigin(origin=Origin.CODE, label=m.label, file=file,
                        line=(la if pa is not None else lb) or 0,
                        side="both" if both else ("a" if pa is not None else "b"),
                        seq={"a": pa, "b": pb}, detail=m.detail)
        if both:
            if lb != la:
                o.b_line = lb
            if fb != fa:
                o.b_file = fb
        return o

    def _src_text(self, side: str, file: Optional[str], line: Optional[int]) -> str:
        if not file or not line:
            return ""
        sm = self.srcmap
        if sm is not None and not getattr(sm, "is_identity", False):
            txt = sm.text(file, side, line)
            if txt:
                return txt
        return self._t(side).source_line(file, line)

    def _argv_equal(self, detail: dict) -> bool:
        """True when an ENV match on ``sys.argv`` (``detail``) cannot explain a
        difference: both runs had the same argument (``index``) or the same
        whole argument list."""
        if (detail or {}).get("name") != "sys.argv":
            return False
        aa, ab = self.trace_a.header.get("argv"), self.trace_b.header.get("argv")
        if not isinstance(aa, list) or not isinstance(ab, list):
            return False
        idx = detail.get("index")
        if isinstance(idx, int):
            ga = aa[idx] if -len(aa) <= idx < len(aa) else None
            gb = ab[idx] if -len(ab) <= idx < len(ab) else None
            return ga == gb
        return aa == ab

    def _other_argv(self, m):
        """An ENV match on ``sys.argv[i]`` whose argument is equal in both runs,
        on a statement that reads several constant indexes (detail
        ``indexes``): the match for the first index whose argument differs
        (``classify(sys.argv[2], float(sys.argv[1]))`` -> sys.argv[1]), else
        ``m`` unchanged (fixer round 7)."""
        from forkpoint.datatypes import OriginMatch

        for i in (m.detail or {}).get("indexes") or ():
            d = dict(m.detail)
            d["index"] = i
            if not self._argv_equal(d):
                return OriginMatch(Origin.ENV, f"command-line argument sys.argv[{i}]", d)
        return m

    def _thread_ran(self, side: str, seq: Optional[int]) -> bool:
        """threads=all: another thread emitted events while the step at seq
        ran (between it and its frame's next own event), i.e. a ``T`` switch
        lies inside that span."""
        if seq is None:
            return False
        t = self._t(side)
        if t.header.get("threads") != "all" or not (0 <= seq < len(t.events)):
            return False
        switches = self._switches.get(side)
        if switches is None:
            from forkpoint.tracefile.model import ThreadSwitch

            switches = self._switches[side] = [e.seq for e in t.events if type(e) is ThreadSwitch]
        if not switches:
            return False
        ev = t.events[seq]
        fr = t.frames.get(ev.fid)
        if fr is None:
            return False
        evs = fr.events
        i = bisect_left(evs, seq + 1, key=lambda e: e.seq)
        end = evs[i].seq if i < len(evs) else len(t.events)
        j = bisect_left(switches, seq + 1)
        return j < len(switches) and switches[j] < end

    def _frame_code_origin(self, o: ChainOrigin) -> Optional[ChainOrigin]:
        """git mode: an UNKNOWN origin with equal inputs at a step whose
        function (or class body / ``__annotate__``) contains changed lines
        on its side: the code computed the value differently, so the first
        changed statement line of the function is the CODE origin (a changed
        annotation ``lines: list`` -> ``lines: list[Line]`` makes the
        ``__annotate__`` return value differ without any recorded step
        reading a differing name). None otherwise."""
        from forkpoint.cause import sources
        from forkpoint.datatypes import ORIGIN_LABELS

        sm = self.srcmap
        if sm is None or getattr(sm, "is_identity", False) or o.label != ORIGIN_LABELS[Origin.UNKNOWN]:
            return None
        seqs = o.seq or {}
        side = "a" if seqs.get("a") is not None else "b"
        seq = seqs.get(side)
        if seq is None:
            return None
        t = self._t(side)
        if not 0 <= seq < len(t.events):
            return None
        fr = t.frames.get(t.events[seq].fid)
        if fr is None:
            return None
        code = fr.code
        file = code.file
        for line in range(max(1, code.first), max(code.first, code.last) + 1):
            if not sm.is_changed(file, side, line):
                continue
            txt = sm.text(file, side, line)
            if not txt.strip() or txt.strip().startswith("#"):
                continue
            other = sm.modified_pair(file, side, line)
            oside = "b" if side == "a" else "a"
            otxt = sm.text(file, oside, other) if other else ""
            la, lb = (line, other) if side == "a" else (other, line)
            ta_, tb_ = (txt, otxt) if side == "a" else (otxt, txt)
            m = sources.code_origin(sm.canon(side, file), la, ta_, lb, tb_)
            res = ChainOrigin(origin=Origin.CODE, label=m.label, file=sm.canon(side, file), line=la or lb or 0,
                              side=side if other is None else "both", seq=dict(seqs), detail=m.detail)
            if other is not None and la is not None and lb is not None and lb != la:
                res.b_line = lb
            return res
        return None

    def _order_only(self, pa: int, pb: int, diffs: list) -> bool:
        """True when every differing input's two displays are permutations of
        each other's characters and show a set / dict (``{...}``): the same
        items in another iteration order, not other values."""
        return bool(diffs) and all(self._order_only_name(pa, pb, d[1]) for d in diffs)

    def _order_only_write(self, pa: int, pb: int) -> Optional[str]:
        """A name the step pair wrote whose two values hold the same items in
        another order (displays that are permutations of each other with a
        ``{...}``, equal hashes or not), else None."""
        ea, eb = self.trace_a.events[pa], self.trace_b.events[pb]
        da, db = ea.delta or {}, eb.delta or {}
        for n in sorted(set(da) & set(db)):
            xa, xb = enc_display(da[n]), enc_display(db[n])
            if xa and xb and xa != xb and "{" in xa and "…" not in xa and "…" not in xb \
                    and sorted(xa) == sorted(xb):
                return n
        return None

    def _order_only_name(self, pa: int, pb: int, n: str) -> bool:
        fa, fb = self.trace_a.events[pa].fid, self.trace_b.events[pb].fid
        da = enc_display(self._resolve("a", fa, n, pa)[1])
        db = enc_display(self._resolve("b", fb, n, pb)[1])
        if not da or not db or da == db or "{" not in da or "…" in da or "…" in db:
            return False
        return sorted(da) == sorted(db)

    def _buffer_writer(self, pa: int, pb: int):
        """``captured = buf.getvalue()`` on an in-memory stream (StringIO /
        BytesIO, whose display does not show its contents) that differs: the
        text was written into it by earlier statements of the frame since
        ``buf`` was bound (``with redirect_stdout(buf): print(...)``,
        ``buf.write(x)``, ``print(x, file=buf)``). Continue at the latest
        matched step pair in between whose inputs, or a callee's return,
        differ. None when the step does not read such a buffer."""
        ta = self.trace_a
        ev = ta.events[pa]
        info = self._info("a", pa)
        if info is None or info.node is None:
            return None
        tt, _disp = self._reads("a", ev.fid, info, pa)
        bufs = [n for n, tag in tt.items() if tag in ("StringIO", "BytesIO")]
        if not bufs:
            return None
        names = set()
        for node in ast.walk(info.node):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("getvalue", "read", "getbuffer", "readlines", "readline") \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in bufs:
                names.add(node.func.value.id)
        if not names:
            return None
        w = None
        for n in names:
            o, _e = self._resolve("a", ev.fid, n, pa)
            lw = self.va.last_write(o, n, pa) if o else None
            if lw is not None and (w is None or lw.seq > w):
                w = lw.seq
        if w is None:
            return None
        seqs = [q for q in self._step_seqs("a", ev.fid) if w < q < pa]
        for qa in reversed(seqs):
            qb = self.index.b_of(qa)
            if qb is None or not self._is_step("b", qb):
                continue
            if self._differing(qa, qb, self._line_uses(qa, qb)) or self._callee_return(qa, qb) is not None:
                return [self._link(qa, qb, Edge.DATA)], _uses(qa, qb)
        return None

    def _spawn_site(self, side: str, call) -> Optional[int]:
        """threads=all, a root call that ran in a thread other than the main
        one: the latest earlier step of another thread whose statement
        REFERS to the function by name without calling it (``target=worker``,
        ``ex.submit(lookup, ...)``, ``pool.map(work, xs)``) -- the statement
        that handed the function and its arguments to the thread. None when
        there is none (or the trace records the main thread only)."""
        t = self._t(side)
        if t.header.get("threads") != "all" or call.parent:
            return None
        fr = t.frames.get(call.fid)
        if fr is None or not fr.thread:
            return None
        name = fr.code.name or ""
        if not name or name.startswith("<"):
            return None
        word = re.compile(r"(?<![\w.])" + re.escape(name) + r"(?![\w])(?!\s*\()")
        k = bisect_left(t.step_seqs, call.seq) - 1
        lo = max(-1, k - _SCAN_CAP)
        while k > lo:
            q = t.step_seqs[k]
            k -= 1
            ev = t.events[q]
            sf = t.frames.get(ev.fid)
            if sf is None or sf.thread == fr.thread:
                continue
            info = self._du(side).at(t.code_of(ev.fid).file, ev.line)
            if info is not None and info.text and word.search(info.text):
                return q
        return None

    def _worker_return(self, pa: int, pb: int):
        """threads=all: a step whose value came out of a library call that
        waited for another thread (``[f.result() for f in futs]``,
        ``q.get()``): the return of a root call of another thread (a pool
        worker, a thread target) that ended before the step finished and
        whose value is (an element of) the value the step wrote. The first
        such pair, matched by function and order, whose returns differ is
        followed like a callee return. None otherwise."""
        ta, tb = self.trace_a, self.trace_b
        if ta.header.get("threads") != "all" or tb.header.get("threads") != "all":
            return None
        cand = {}
        for side, seq in (("a", pa), ("b", pb)):
            t = self._t(side)
            ev = t.events[seq]
            fr = t.frames.get(ev.fid)
            if fr is None:
                return None
            evs = fr.events
            i = bisect_left(evs, seq + 1, key=lambda e: e.seq)
            end = evs[i].seq if i < len(evs) else len(t.events)
            shown = set()
            for enc in (ev.delta or {}).values():
                d = enc_display(enc)
                if d:
                    shown.add(d)
                    for it in _literal_items(d) or ():
                        shown.add(repr(it))
            if not shown:
                return None
            got = []
            for f in t.frames.values():
                if f.parent or f.thread == fr.thread or not isinstance(f.end, Return) or f.end.seq >= end:
                    continue
                if enc_display(f.end.value) in shown:
                    got.append(f)
            got.sort(key=lambda f: f.end.seq)
            cand[side] = got
        by_code: dict = {}
        for f in cand["a"]:
            by_code.setdefault(f.code.qual, [[], []])[0].append(f)
        for f in cand["b"]:
            by_code.setdefault(f.code.qual, [[], []])[1].append(f)
        for f in cand["a"]:
            la, lb = by_code[f.code.qual]
            k = la.index(f)
            if k >= len(lb):
                continue
            g = lb[k]
            ra, rb = f.end, g.end
            if self.comparator.equal(ra.value, rb.value):
                continue
            qa = self._return_step("a", f.fid, ra.seq)
            qb = self._return_step("b", g.fid, rb.seq)
            link = self._return_link(ra, rb, qa, qb)
            if qa is None or qb is None:
                return None
            return [link], _uses(qa, qb)
        return None

    def _thrower(self, side: str, seq: int) -> Optional[int]:
        """Step ``seq`` (a generator's ``yield`` step) whose exception was
        thrown in: the frame's next events are a Resume and, before any
        further step of the frame, a Raise (``gen.throw(exc)``). Returns the
        resumer's step (the latest step of another frame before the
        Resume), else None."""
        t = self._t(side)
        if not self._is_step(side, seq):
            return None
        fid = t.events[seq].fid
        resume = None
        for i in range(seq + 1, min(len(t.events), seq + 1 + _SCAN_CAP)):
            e = t.events[i]
            if e.fid != fid:
                continue
            if isinstance(e, Step):
                return None
            if isinstance(e, Resume):
                resume = e
            elif isinstance(e, Raise):
                break
        else:
            return None
        if resume is None:
            return None
        k = bisect_left(t.step_seqs, resume.seq) - 1
        lo = max(-1, k - _SCAN_CAP)
        while k > lo:
            q = t.step_seqs[k]
            if t.events[q].fid != fid:
                return q
            k -= 1
        return None

    def _dispatch_data(self, side: str, seq: int) -> Optional[tuple]:
        """A ROOT call (no recorded caller: library code such as a test runner
        or an event loop called it) that runs on one side only at this point:
        the latest earlier step pair whose written value names the callee
        (its display mentions the function's name as a word, e.g. the
        shuffled list ``[<ConfigTests testMethod=test_b>, ...]`` a
        ``load_tests`` hook returned) and differs between the runs -- the
        unrecorded code dispatched on that value. Returns (seq_a, seq_b,
        name) or None."""
        t = self._t(side)
        ev = t.events[seq] if 0 <= seq < len(t.events) else None
        if not isinstance(ev, Call) or ev.parent:
            return None
        fname = t.code_of(ev.fid).name or ""
        if not fname or fname.startswith("<"):
            return None
        word = re.compile(r"(?<![\w])" + re.escape(fname) + r"(?![\w])")
        other = "b" if side == "a" else "a"
        to = self._t(other)
        vo = self.vb if other == "b" else self.va
        i = bisect_left(t.step_seqs, seq) - 1
        lo = max(-1, i - _SCAN_CAP)
        while i > lo:
            s = t.step_seqs[i]
            i -= 1
            st = t.events[s]
            if not st.delta:
                continue
            q = self.index.other(side, s)
            if q is None or not self._is_step(other, q):
                continue
            for n, enc in st.delta.items():
                disp = enc_display(enc)
                if not disp or not word.search(disp):
                    continue
                eo = vo.value_after(to.events[q].fid, n, q)
                if eo is None or self.comparator.equal(enc, eo) and not self._order_differs(enc, eo):
                    continue
                return (s, q, n) if side == "a" else (q, s, n)
        return None

    def _unknown_origin(self, side: str, seq: Optional[int]) -> ChainOrigin:
        from forkpoint.datatypes import ORIGIN_LABELS

        t = self._t(side)
        file, line = "", 0
        label = ORIGIN_LABELS[Origin.UNKNOWN]
        if seq is not None and 0 <= seq < len(t.events):
            ev = t.events[seq]
            if isinstance(ev, Call) and not ev.parent:
                # a root call (thread target, callback, atexit): no recorded caller, so
                # no '?:0' location: the callee's def line, and say why the walk ends
                code = t.code_of(ev.fid)
                fr = t.frames.get(ev.fid)
                file, line = code.file, code.first
                other = self._t("b" if side == "a" else "a")
                if not other.n_steps:
                    o_name = "B" if side == "a" else "A"
                    label = (f"run {o_name} recorded no steps: its command did not run any code under the "
                             "project root (a missing script, a failed start or --root); see its stderr")
                elif fr is not None and fr.thread:
                    label = (f"unknown origin: {code.qual}() was called in another thread; the code that "
                             "started it is not recorded, so the walk stops here")
                else:
                    label = (f"unknown origin: {code.qual}() was called by code that is not recorded "
                             "(outside --root, library code such as an importer or a test runner, a "
                             "callback or atexit), so the walk stops here")
            else:
                file, line = t.file_line(seq)
        return ChainOrigin(origin=Origin.UNKNOWN, label=label, file=file, line=line,
                           side=side, seq={"a": seq if side == "a" else None, "b": seq if side == "b" else None})

    def _changed_at(self, side: str, seq: Optional[int]) -> bool:
        sm = self.srcmap
        if seq is None or sm is None or getattr(sm, "is_identity", False):
            return False
        file, line = self._t(side).file_line(seq)
        return bool(sm.is_changed(file, side, line))

    def _output_fork(self):
        if self.output_fork is None and not self._of_done:
            self._of_done = True
            from forkpoint.align.classify import output_fork

            self.output_fork = (output_fork(self.trace_a, self.trace_b, self.comparator, "1")
                                or output_fork(self.trace_a, self.trace_b, self.comparator, "2"))
        return self.output_fork

    # ============================================================ helpers
    def _t(self, side: str) -> Trace:
        return self.trace_a if side == "a" else self.trace_b

    def _v(self, side: str) -> VarIndex:
        return self.va if side == "a" else self.vb

    def _du(self, side: str):
        """The side's DefUse (shared when both runs read the same sources)."""
        from forkpoint.cause.defuse import DefUse

        du = self._du_cache.get(side)
        if du is None:
            shared = ((self.srcmap is None or getattr(self.srcmap, "is_identity", False))
                      and self.trace_a.root == self.trace_b.root and self._du_cache)
            du = next(iter(self._du_cache.values())) if shared else DefUse(self._t(side).source_text)
            self._du_cache[side] = du
        return du

    def _is_step(self, side: str, seq: Optional[int]) -> bool:
        t = self._t(side)
        return seq is not None and 0 <= seq < len(t.events) and isinstance(t.events[seq], Step)

    def _item_seqs(self, side: str, fid: int) -> list:
        key = (side, fid)
        s = self._items_cache.get(key)
        if s is None:
            fr = self._t(side).frames.get(fid)
            s = [it.seq for it in fr.items] if fr is not None else []
            self._items_cache[key] = s
        return s

    def _step_seqs(self, side: str, fid: int) -> list:
        key = (side, fid)
        s = self._steps_cache.get(key)
        if s is None:
            fr = self._t(side).frames.get(fid)
            s = [it.seq for it in fr.items if isinstance(it, Step)] if fr is not None else []
            self._steps_cache[key] = s
        return s

    def _step_before(self, side: str, fid: int, seq: int) -> Optional[int]:
        """Seq of the latest Step of frame ``fid`` with seq < ``seq``."""
        s = self._step_seqs(side, fid)
        i = bisect_left(s, seq) - 1
        return s[i] if i >= 0 else None

    def _caller_step(self, side: str, call) -> Optional[int]:
        """The step whose statement made the call: the parent frame's step
        before the Call; for a generator / coroutine frame whose recorded
        parent statement does not call it (its Call event is its first
        resumption: ``asyncio.run`` driving a coroutine created by
        ``tasks = [fetch(i, d) ...]``), the latest earlier step whose
        statement does (``_creation_step``)."""
        if not call.parent:
            return None
        q = self._step_before(side, call.parent, call.seq)
        if q is None:
            return q
        alt = self._creation_step(side, call, q)
        return alt if alt is not None else q

    def _callee_names(self, side: str, call) -> tuple:
        code = self._t(side).code_of(call.fid)
        name = code.name or code.qual.rsplit(".", 1)[-1]
        quals = code.qual.split(".")
        cls = quals[-2] if len(quals) >= 2 and quals[-2] != "<locals>" else None
        return name, cls, name in ("__init__", "__new__", "__call__")

    def _calls_callee(self, side: str, seq: int, name: str, cls, ctor: bool) -> bool:
        for cs in self._info(side, seq).calls:
            last = cs.callee.rsplit(".", 1)[-1] if cs.callee else ""
            if last == name or (cls and ctor and last == cls):
                return True
        return False

    def _creation_step(self, side: str, call, q: int) -> Optional[int]:
        """For a suspendable frame (it yields / awaits) whose caller step ``q``
        does not call it textually: the latest step before the Call whose
        statement calls the function (where the generator / coroutine object
        was created and its arguments bound), else None."""
        from forkpoint.tracefile.model import Resume, Yield

        t = self._t(side)
        fr = t.frames.get(call.fid)
        if fr is None or not any(type(e) in (Yield, Resume) for e in fr.events[:64]):
            return None
        name, cls, ctor = self._callee_names(side, call)
        if self._calls_callee(side, q, name, cls, ctor):
            return None
        steps = t.step_seqs
        i = bisect_left(steps, call.seq) - 1
        lo = max(-1, i - _SCAN_CAP)
        while i > lo:
            s_ = steps[i]
            if self._calls_callee(side, s_, name, cls, ctor):
                return s_
            i -= 1
        return None

    def _caller_step_pair(self, a, b) -> tuple:
        """Call events -> the callers' call-site steps (Steps stay)."""
        out = []
        for side, seq in (("a", a), ("b", b)):
            t = self._t(side)
            if seq is None or not (0 <= seq < len(t.events)):
                out.append(None)
            elif isinstance(t.events[seq], Call):
                out.append(self._caller_step(side, t.events[seq]))
            else:
                out.append(seq if self._is_step(side, seq) else None)
        return tuple(out)

    def _calls_in_step(self, side: str, fid: int, step_seq: Optional[int]) -> list:
        """Child Calls frame ``fid`` made while executing the step."""
        if step_seq is None:
            return []
        fr = self._t(side).frames.get(fid)
        if fr is None:
            return []
        seqs = self._item_seqs(side, fid)
        i = bisect_left(seqs, step_seq) + 1
        items = fr.items
        out = []
        while i < len(items) and isinstance(items[i], Call):
            out.append(items[i])
            i += 1
        span = self._stmt_span(side, step_seq)
        if span is not None:
            # a statement over several lines (``report = {\n k: f(v)\n for ...}``): 3.12+ reports a
            # step each time evaluation moves to another of its lines, so the calls it made follow
            # the earlier steps of the same execution (the frame's steps back to the first one
            # outside the statement)
            lo, hi = span
            earlier = []
            j = bisect_left(seqs, step_seq) - 1
            stop = max(-1, j - _SCAN_CAP)
            while j > stop:
                it = items[j]
                if isinstance(it, Call):
                    earlier.append(it)
                elif not lo <= it.line <= hi:
                    break
                j -= 1
            out = list(reversed(earlier)) + out
        return out

    def _stmt_span(self, side: str, step_seq: int) -> Optional[tuple]:
        """(first, last) line of the SIMPLE statement a step runs when it spans
        several lines (compound statements: None; their bodies are separate
        steps), else None."""
        info = self._info(side, step_seq)
        node = info.node
        if node is None or not isinstance(node, ast.stmt) or isinstance(node, _COMPOUND):
            return None
        lo, hi = node.lineno, getattr(node, "end_lineno", None) or node.lineno
        return (lo, hi) if hi > lo else None

    def _resolve(self, side: str, fid: int, name: str, seq: int) -> tuple:
        """(owner fid, value just before seq) of a name used in frame fid:
        the frame's own local, an enclosing function's local (closure), or a
        module global; (None, None) if unknown (builtins)."""
        vi = self._v(side)
        if name in self._names(side, fid):
            return fid, vi.value_at(fid, name, seq)
        t = self._t(side)
        fr = t.frames.get(fid)
        if fr is None:
            return None, None
        qual = fr.code.qual
        if ".<locals>." in qual:
            for anc in reversed(t.stack(fid)[:-1]):
                if qual.startswith(anc.code.qual + ".<locals>.") and name in self._names(side, anc.fid):
                    return anc.fid, vi.value_at(anc.fid, name, seq)
        mod = self._module_frame(side, fr.code.file)
        if mod is not None and mod != fid and name in self._names(side, mod):
            return mod, vi.value_at(mod, name, seq)
        return None, None

    def _names(self, side: str, fid: int) -> frozenset:
        key = (side, fid)
        s = self._names_cache.get(key)
        if s is None:
            s = frozenset(self._v(side).names(fid))
            self._names_cache[key] = s
        return s

    def _module_frame(self, side: str, file: str) -> Optional[int]:
        mods = self._modules.get(side)
        if mods is None:
            mods = {}
            for fr in self._t(side).frames.values():
                if fr.code.qual == "<module>" and fr.code.file not in mods:
                    mods[fr.code.file] = fr.fid
            self._modules[side] = mods
        return mods.get(file)

    def _info(self, side: str, seq: int):
        t = self._t(side)
        ev = t.events[seq]
        return self._du(side).at(t.code_of(ev.fid).file, ev.line)

    def _line_uses(self, pa: int, pb: int) -> list:
        return sorted(self._info("a", pa).uses | self._info("b", pb).uses)

    def _test_names(self, pa: int, pb: int) -> list:
        """The branch condition's inputs (test_uses), else the line's uses."""
        ia, ib = self._info("a", pa), self._info("b", pb)
        if ia.test_uses or ib.test_uses:
            return sorted(ia.test_uses | ib.test_uses)
        return sorted(ia.uses | ib.uses)

    def _file_line(self, side: str, seq: int) -> tuple:
        """trace.file_line, except a root Call (no recorded caller) is shown
        at the callee's def line instead of '?:0'."""
        t = self._t(side)
        if 0 <= seq < len(t.events):
            ev = t.events[seq]
            if isinstance(ev, Call) and not ev.parent:
                code = t.code_of(ev.fid)
                return code.file, code.first
            if isinstance(ev, Call):
                q = self._step_before(side, ev.parent, ev.seq)
                cs = self._creation_step(side, ev, q) if q is not None else None
                if cs is not None:  # a coroutine / generator: where it was created
                    return t.file_line(cs)
        return t.file_line(seq)

    def _link(self, pa, pb, edge: Edge, *, var=None, va=None, vb=None, path=None, note=None) -> ChainStep:
        side = "both" if pa is not None and pb is not None else ("a" if pa is not None else "b")
        fa, la = self._file_line("a", pa) if pa is not None else (None, None)
        fb, lb = self._file_line("b", pb) if pb is not None else (None, None)
        file, line = (fa, la) if pa is not None else (fb, lb)
        if note is None:
            note = self._du("a" if pa is not None else "b").at(file, line).text if file and line else ""
        st = ChainStep(side=side, seq={"a": pa, "b": pb}, file=file or "", line=line or 0, var=var, a=va, b=vb,
                       edge=edge, note=note or "", path=path)
        if side == "both":
            if lb != la:
                st.b_line = lb
            if fb != fa:
                st.b_file = fb
        return st

    @staticmethod
    def _path(name: Optional[str], a, b) -> Optional[str]:
        """'entry.expires' when both values are instance displays and a field
        differs (classify's VarDiff.path rule)."""
        if not name:
            return None
        from forkpoint.align.classify import _attr_path

        try:
            return _attr_path(name, a, b)
        except Exception:  # noqa: BLE001 - a display we cannot parse
            return None


def _top_keys(display: str) -> Optional[list]:
    """The key texts of a dict display's top level, in display order
    (``{'a': {1, 2}, 'b': 3}`` -> ["'a'", "'b'"]; ``defaultdict(<class
    'set'>, {...})`` and ``Counter({...})`` too), or None when not a dict
    display."""
    d = display
    i = d.find("{")
    if i < 0 or (i > 0 and not d.endswith(")")):
        return None
    d = d[i:]
    keys, depth, q, esc, start = [], 0, None, False, 1
    for j, ch in enumerate(d):
        if q:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == q:
                q = None
            continue
        if ch in "'\"":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                break
        elif depth == 1 and ch == ":" and start is not None:
            keys.append(d[start:j].strip())
            start = None
        elif depth == 1 and ch == ",":
            start = j + 1
    return keys


def _field_text(display: str, attr: str) -> Optional[str]:
    """The text of field ``attr`` in an instance display, ``<Type a=1 b=2>``
    or a dataclass / namedtuple repr ``Type(a=1, b='x')`` (top level only);
    None when the field is not shown or its value is cut (``…``)."""
    d = display
    if d.startswith("<"):
        sp = d.find(" ")
        if sp < 0:
            return None
        body, sep, close = d[sp + 1:], " ", ">"
    else:
        m = re.match(r"[A-Za-z_][\w.]*\(", d)
        if not m:
            return None
        body, sep, close = d[m.end():], ",", ")"
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i] == " ":
            i += 1
        eq = body.find("=", i)
        if eq < 0:
            return None
        key = body[i:eq]
        if not key.isidentifier():
            return None
        j, depth, quote = eq + 1, 0, None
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
                if depth == 0:
                    break
                depth -= 1
            elif c == sep and depth == 0:
                break
            j += 1
        val = body[eq + 1:j]
        if j >= n and not val.endswith("…"):
            return None  # ran off the end: the display was cut
        if key == attr:
            return None if "…" in val.replace("0x…", "") else val
        if j < n and body[j] == close:
            return None
        i = j + 1
    return None


def _store_bases(node: ast.AST) -> list:
    """(root name, first attribute or None) of every object a statement
    writes in place: assignment / del / for / with targets that are
    attributes or subscripts (``self.stock[k] = v`` -> ('self', 'stock'),
    ``d[k] = v`` -> ('d', None)) and mutating method calls
    (``self.stack.append(x)`` -> ('self', 'stack'))."""
    from forkpoint.cause.defuse import MUTATING_METHODS, header_nodes

    def chain(e):
        attrs = []
        while isinstance(e, (ast.Attribute, ast.Subscript, ast.Starred)):
            if isinstance(e, ast.Attribute):
                attrs.append(e.attr)
            e = e.value
        if not isinstance(e, ast.Name):
            return None
        return e.id, (attrs[-1] if attrs else None)

    out = []
    targets = []
    if isinstance(node, (ast.For, ast.AsyncFor)):
        targets.append(node.target)
    for sub in _header_walk(node, header_nodes):
        if isinstance(sub, ast.Assign):
            targets += sub.targets
        elif isinstance(sub, (ast.AugAssign, ast.AnnAssign)):
            targets.append(sub.target)
        elif isinstance(sub, ast.Delete):
            targets += sub.targets
        elif isinstance(sub, ast.withitem) and sub.optional_vars is not None:
            targets.append(sub.optional_vars)
        elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr in MUTATING_METHODS:
            c = chain(sub.func.value)
            if c is not None:
                out.append(c)
    while targets:
        t = targets.pop()
        if isinstance(t, (ast.Tuple, ast.List)):
            targets.extend(t.elts)
        elif isinstance(t, ast.Starred):
            targets.append(t.value)
        elif isinstance(t, (ast.Attribute, ast.Subscript)):
            c = chain(t)
            if c is not None:
                out.append(c)
    return out


def _has_factory(node) -> bool:
    """True when the statement passes a default factory (``field(
    default_factory=time.time)``)."""
    from forkpoint.cause import sources

    if node is None:
        return False
    for sub in _header_walk(node):
        if isinstance(sub, ast.Call) and any(k.arg in sources.FACTORY_KEYWORDS for k in sub.keywords):
            return True
    return False


def _header_walk(node: ast.AST, header_nodes=None):
    """ast.walk over the parts of a statement that run on its header
    (``defuse.header_nodes``: never a compound statement's body)."""
    if header_nodes is None:
        from forkpoint.cause.defuse import header_nodes
    for part in header_nodes(node):
        yield from ast.walk(part)


def _escapes(node: ast.AST, n: str) -> bool:
    """True when the statement passes the object ``n`` to a call: as an
    argument (``setattr(n, ...)``, ``f(n)``) or as the receiver of a method
    call (``n.load(...)``)."""
    for sub in _header_walk(node):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == n:
            return True
        for a in list(sub.args) + [k.value for k in sub.keywords]:
            if isinstance(a, ast.Starred):
                a = a.value
            if isinstance(a, ast.Name) and a.id == n:
                return True
    return False


def _expr_kind(e: ast.AST) -> Optional[str]:
    """Container kind an expression evaluates to, from its syntax only."""
    if isinstance(e, (ast.Set, ast.SetComp)):
        return "set"
    if isinstance(e, (ast.Dict, ast.DictComp)):
        return "dict"
    if isinstance(e, (ast.List, ast.ListComp)):
        return "list"
    if isinstance(e, ast.Tuple):
        return "tuple"
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in (
            "set", "frozenset", "dict", "list", "tuple", "defaultdict", "OrderedDict", "Counter"):
        return e.func.id
    return None


def _field_type(display: str, attr: str) -> Optional[str]:
    """Best-effort typetag of an instance field from the instance display
    ``<Type attr={...} ...>`` (works on truncated displays): 'set',
    'frozenset', 'dict', 'list' or 'tuple'; None if unknown."""
    import re

    m = re.search(r"[<\s(,]" + re.escape(attr) + r"=", display)
    if not m:
        return None
    rest = display[m.end():]
    if rest.startswith("set()"):
        return "set"
    if rest.startswith("frozenset("):
        return "frozenset"
    if rest.startswith("["):
        return "list"
    if rest.startswith("("):
        return "tuple"
    if rest.startswith("{"):
        depth, q = 0, None
        for c in rest[1:]:
            if q:
                if c == q:
                    q = None
            elif c in "'\"":
                q = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    return "set"
                depth -= 1
            elif depth == 0 and c == ":":
                return "dict"
            elif depth == 0 and c == ",":
                return "set"
        return None
    return None


def _dictreader_reads_header(node) -> bool:
    """The statement builds a ``csv.DictReader`` without ``fieldnames``: it
    reads the first row as the header, so data row k is file line k + 1."""
    if node is None:
        return False
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if name == "DictReader":
            return len(sub.args) < 2 and not any(k.arg == "fieldnames" for k in sub.keywords)
    return False


def _unknown_label(info) -> str:
    from forkpoint.datatypes import ORIGIN_LABELS

    calls = [c.callee for c in (info.calls if info is not None else ()) if c.callee]
    if len(calls) == 1 and info.defs:
        return f"unknown origin: {calls[0]}() returned different values for equal inputs"
    return ORIGIN_LABELS[Origin.UNKNOWN]


def _copy_chain(ch: CausalChain, start: int, key: str) -> CausalChain:
    """A copy of ``ch`` from step ``start`` on, under ``key``."""
    return CausalChain(key=key, steps=[ChainStep.from_json(st.to_json()) for st in ch.steps[start:]],
                       origin=ChainOrigin.from_json(ch.origin.to_json()) if ch.origin is not None else None,
                       truncated=ch.truncated)


def _same_link(prev: ChainStep, st: ChainStep) -> bool:
    """Would ``st`` repeat ``prev`` on screen (same place, variable and values)?"""
    return (prev.side == st.side and prev.file == st.file and prev.line == st.line
            and prev.b_file == st.b_file and prev.b_line == st.b_line and prev.var == st.var
            and prev.path == st.path and prev.a == st.a and prev.b == st.b)


def collapse_repeats(ch: CausalChain) -> CausalChain:
    """Drop each link that repeats the link just before it (``_same_link``):
    a statement recorded as several steps (``totals[i] = sum(<genexpr>)``:
    one step before the generator runs, one after) is one link. Keeps the
    newer (first) link. Mutates and returns ``ch``."""
    out: list = []
    for st in ch.steps:
        if out and _same_link(out[-1], st):
            continue
        out.append(st)
    if len(out) != len(ch.steps):
        ch.steps[:] = out
    return ch


def _chain_suffix(ch: CausalChain, div: Divergence) -> Optional[CausalChain]:
    """The output chain ``ch`` from the link at the re-selected VALUE fork
    ``div``'s step on (fixer round 7): the headline then explains the value
    exactly as the output's chain does (the walk from the divergence alone
    does not know which of the object's fields the output uses). None when
    the link names another variable than the divergence."""
    sa = div.a.seq if div.a is not None else None
    sb = div.b.seq if div.b is not None else None
    names = {v.name for v in (div.vars or ())}
    for i, st in enumerate(ch.steps):
        if (sa is not None and st.seq.get("a") == sa) or (sb is not None and st.seq.get("b") == sb):
            if names and st.var not in names:
                return None
            if st.path and st.var and st.path.startswith(st.var + ".") and div.vars:
                # the output uses one field of the object (``batch.started``): the headline
                # shows that field, not the object's first differing field (``batch_id``)
                for k, v in enumerate(div.vars):
                    if v.name == st.var:
                        v.path, v.a, v.b = st.path, st.a, st.b
                        div.vars.insert(0, div.vars.pop(k))
                        break
            return _copy_chain(ch, i, "fork")
    return None


def build_chains(result: ClassifyResult, walker: CausalWalker, *, max_groups: int = MAX_GROUP_CHAINS,
                 max_outputs: int = MAX_OUTPUT_CHAINS) -> dict:
    """Precompute chains. Returns an insertion-ordered dict:
    'fork' (if result.fork is not None), then 'group:<id>' for
    result.group_heads (excluding the fork, at most max_groups, in order),
    then 'out:<side>:<seq>' for ``report.build.differing_output_steps(
    walker.trace_a, walker.trace_b, walker.comparator)`` (at most
    max_outputs, in that order).

    VALUE fork re-selection (SPEC 5.3 rule 2, owned HERE because it needs the
    walk): when ``result.fork`` is a VALUE divergence and an output fork
    exists (result.output_fork or result.stderr_fork), first walk the output
    chain of the step that wrote the first differing character
    (walk_output('a', OutputFork.a_seq), or side 'b' when a_seq is None);
    the fork becomes the non-downstream VALUE divergence with the smallest
    tkey whose step (either side's seq) appears in that chain's steps, and
    its 'fork' chain is the output chain's suffix from that step; if none
    appears, the earliest OUTPUT divergence becomes the fork with the
    output chain as its chain (fixer round 7: a value that never reaches
    the output is not the headline). Then set
    ``result.fork``, move it to the front of ``result.group_heads`` (dropping
    any other head with the same group), and walk 'fork' from it. The output
    chain is cached and reused for its 'out:*' key. Mutates ``result``;
    pipeline.analyze reads result.fork AFTER calling this.

    Robustness: a walk that fails unexpectedly is skipped (its key is
    missing) and a warning "causal walk for <key> failed: ..." is appended to
    ``result.warnings``; a bug in the walk never breaks the report."""
    from forkpoint.align.classify import tkey
    from forkpoint.datatypes import DivergenceKind as K
    from forkpoint.report.build import differing_output_steps

    chains: dict = {}
    cache: dict = {}
    of = result.output_fork or result.stderr_fork
    walker.output_fork = of
    walker._of_done = True

    def safe(key: str, fn, *args):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001 - never let one walk break the report
            result.warnings.append(f"causal walk for {key} failed: {type(e).__name__}: {e}")
            return None

    divs = result.divergences
    fork = result.fork_divergence
    fork_chain = None
    if fork is not None and fork.kind is K.VALUE and of is not None:
        side, seq = ("a", of.a_seq) if of.a_seq is not None else ("b", of.b_seq)
        if seq is not None:
            key = f"out:{side}:{seq}"
            ch = safe(key, walker.walk_output, side, seq, key)
            if ch is not None:
                cache[key] = ch
                on_a = {s.seq.get("a") for s in ch.steps} - {None}
                on_b = {s.seq.get("b") for s in ch.steps} - {None}
                cands = [d for d in divs if d.kind is K.VALUE and not d.downstream and (
                    (d.a is not None and d.a.seq in on_a) or (d.b is not None and d.b.seq in on_b))]
                new = min(cands, key=tkey) if cands else None
                if new is None:
                    # no differing value on the output's chain (the values that differ never reach
                    # the output, e.g. a uuid stored in an object that is printed only in part):
                    # the OUTPUT divergence itself is the fork (README: a VALUE is the fork only
                    # when it reaches the output)
                    outs = [d for d in divs if d.kind is K.OUTPUT]
                    new = min(outs, key=tkey) if outs else None
                    if new is not None:
                        fork_chain = _copy_chain(ch, 0, "fork")
                else:
                    fork_chain = _chain_suffix(ch, new)
                if new is not None:
                    result.fork = new.id
                    result.group_heads = [new.id] + [h for h in result.group_heads
                                                     if h != new.id and divs[h].group != new.group]
                    fork = new
    if fork is not None:
        ch = fork_chain if fork_chain is not None else safe("fork", walker.walk_divergence, fork, "fork")
        if ch is not None:
            chains["fork"] = ch
    n = 0
    for h in result.group_heads:
        if fork is not None and h == fork.id:
            continue
        if n >= max_groups:
            break
        n += 1
        key = f"group:{h}"
        ch = safe(key, walker.walk_divergence, divs[h], key)
        if ch is not None:
            chains[key] = ch
    # fixer round 7: one chain per (kind, group) row of the report's "Also" list that has none yet
    # (the fork's own branch again in later iterations, in other regions: the group's head is the
    # fork, so they had no chain and were shown as independent differences)
    rows: dict = {}
    for d in divs:
        if d.downstream or (fork is not None and d.id == fork.id) or d.kind in (K.OUTPUT, K.EXIT):
            continue
        if fork is not None and fork.region is not None and d.region == fork.region:
            continue
        rows.setdefault((d.kind.value, d.group), []).append(d)
    extra = 0
    for key_ in sorted(rows, key=lambda k: min(tkey(d) for d in rows[k])):
        r = rows[key_]
        if any(f"group:{d.id}" in chains for d in r):
            continue
        if extra >= max_groups:
            break
        extra += 1
        d = min(r, key=tkey)
        key = f"group:{d.id}"
        ch = safe(key, walker.walk_divergence, d, key)
        if ch is not None:
            chains[key] = ch
    for side, seq in differing_output_steps(walker.trace_a, walker.trace_b, walker.comparator)[:max_outputs]:
        key = f"out:{side}:{seq}"
        ch = cache.get(key)
        if ch is None:
            ch = safe(key, walker.walk_output, side, seq, key)
        if ch is not None:
            chains[key] = ch
    for ch in chains.values():
        collapse_repeats(ch)
    return chains
