"""Recursive call-tree + loop-region alignment. SPEC 5.2.

FROZEN INTERFACE. All pair types live in forkpoint.datatypes and are
re-exported here.

Keys (``Aligner.key``), with ``m(side, file, line) = srcmap.line_key(...)``
(identity in run/flaky/diff mode -> the line itself):

* Step  -> ``("L", m(side, code.file, step.line))``
* Call  -> ``("C", callee.file, callee.qual, m(side, caller.file, call.line))``
  (callee.file is ``srcmap.canon(side, file)``: B's renamed file -> A's name)
  (root Calls have call.line 0 -> key component 0)
* Loop  -> ``("LOOP", m(side, file, loop.header))``

Algorithm (SPEC 5.2 pseudo-code):

* The virtual process root (fa=fb=0) has as children the root Calls of each
  trace (``trace.roots`` -> ``trace.frames[fid].call``, in seq order); they
  are aligned with align_seq like any other children (key ``("C", file,
  qual, 0)``). Usually both traces have exactly one root, the ``<module>`` of
  ``__main__``, which therefore matches. MULTIPLE roots are normal, though:
  atexit callbacks, weakref/finalizer callbacks and ``__del__`` run after the
  module frame ends, threads (threads=all) start their own roots, and
  ``-m pkg`` adds runpy frames that are filtered out (their callee becomes a
  root). Covered by a synthetic test (tests/test_aligner_synthetic.py)
  with 2-3 root Calls per side, one of them present on one side only
  (-> Unmatched at the root ctx, anchor None or the previous root CallPair).
* align_frame(FA, FB) = align_seq(tree(FA).children, tree(FB).children, ctx)
* align_seq: script = myers.diff(keys(xs), keys(ys), d_cap). For each hunk:
  '=' Step -> StepPair; '=' Call -> CallPair, then recursively the callee
  bodies (child ctx), then FrameEnd; '=' Loop -> LoopPair, align_iterations,
  LoopEnd; '-'/'+' -> Unmatched(side, item, ctx, anchor).
* align_iterations(la, lb): pass 1 myers over (shape, header_value) of the
  iterations; if matched < 50 % of min(len(la), len(lb)): pass 1b myers over
  header_value only, used when it matches more and the (carried) values are
  non-empty and distinct on each side (a linear search that returns on
  another item pairs the iterations of the same item, so the difference is a
  CONTROL inside it, not an EXTRA_ITERATION); then pass 2 myers over shape
  only (replaces the earlier result only when it matches more); leftovers inside one gap (between two matched iterations) are
  paired by index (how='index'); each matched pair -> IterPair followed by
  align_seq of the iteration children with the iteration ctx; unmatched
  iterations -> ExtraIteration(side, ..., anchor) (anchor rule:
  datatypes.ExtraIteration). ``shape`` = hash of the tuple of child keys
  (computed with the side's key function, cached on the node); use a
  deterministic digest (blake2b of the repr of the key tuple), never the
  builtin ``hash`` of strings (salted per process).
  Round 2: when both loops have the same number of iterations and the same
  multiset of header values but pass 1 does not match them all (a permuted
  dict / set / argv list), the iterations are paired by position
  (how='index'): an order difference, not extra iterations on both sides.
  Refinements: pass 2 replaces pass 1 only when it matches MORE
  iterations (its pairs get how='shape'). Leftover pairing applies to every
  gap, also before the first / after the last matched iteration: exit_check
  iterations pair only with each other (never with a real iteration); the
  other leftovers pair by index, left-aligned, except in a LEADING gap
  (before the first matched iteration) where they are right-aligned (next to
  the match: an extra iteration at the front stays the first one). Emission
  order inside a gap: index pairs, then side-a ExtraIterations, then side-b
  (leading gap: ExtraIterations first, then the pairs); an exit_check pair
  comes last.
* git mode: a Call's callee is keyed by (canonical file, qual), except when
  the callee's def line (``code.first``) is an edited line paired by the
  srcmap (``Lmod``): then by that pair key, so a renamed function
  (``def add_item(...)`` -> ``def add(...)``) still pairs (D47).
* git mode, replace hunks (a '-' run then a '+' run of one body): calls of
  the same callee identity are paired by LCS whatever their call site
  (``_pair_moved_calls``, D47). When the hunk holds an unmatched LoopNode (a
  loop rewritten as a comprehension: ``for o in orders: out.append(f(o))``
  -> ``g([f(o) for o in orders])``), its iterations are dissolved into their
  items first (``_dissolve``), so the calls inside the loop pair with the
  calls of the rewritten code (``f`` with ``f``, ``g`` with ``g``); the
  loop's own steps stay unmatched (code-only lines).
* Unmatched.anchor is None at the start of a frame body AND of an iteration
  body (the IterPair is not an anchor inside its own body).
* Implementation: the stream is produced by an explicit stack of
  generators (no Python recursion per frame), keys are interned to ints for
  the diffs, frame trees are cached per (side, fid) and released at the
  frame pair's FrameEnd.

Stream order (what classify can rely on):

1. CALL-TREE order, A-major. The stream is a pre-order walk of the aligned
   call trees: a CallPair is followed by the WHOLE body of the callee, then
   its FrameEnd, then the caller's next item. This is the order of the A
   trace's events only for ordinary (non-suspending) calls. It is NOT time
   order when frames suspend: a generator / coroutine frame's items (all
   resumes) appear in one block after its CallPair, although in time they
   interleave with the consumer's loop. Consumers that need time order must
   sort by seq (classify uses the tkey, see align/classify.py).
   B-only items appear at their insertion point. Within one gap (between two
   '=' items of the same ctx, or at a body start/end) ALL side-'a' items come
   before ALL side-'b' items, each side in seq order.
2. Grammar::

      body(ctx)  := item*
      item       := StepPair
                  | CallPair body(child_ctx) FrameEnd
                  | LoopPair ( IterPair body(iter_ctx) | ExtraIteration )* LoopEnd
                  | Unmatched
3. Every '=' item and every Unmatched carries the ctx of the body it is in;
   IterPair carries the ctx of ITS OWN body (iteration ctx), ExtraIteration /
   LoopPair / LoopEnd carry the loop's enclosing ctx.
4. ``Unmatched.anchor`` = (a_seq, b_seq) of the last '=' item emitted in the
   same ctx before the gap (for a CallPair: the CallPair's seqs; for a loop:
   the LoopEnd's), or None at the start of a body.
5. The generator is lazy: memory is bounded by the depth of the call tree
   times the size of one frame's item list (do not materialize the stream).
6. Deterministic for identical inputs.
"""

from __future__ import annotations

import hashlib
from typing import Hashable, Iterator, Optional

from forkpoint.align import myers
from forkpoint.align.myers import DEFAULT_D_CAP
from forkpoint.align.regions import frame_tree
from forkpoint.align.srcmap import SrcMap
from forkpoint.datatypes import (  # noqa: F401  (re-exports)
    AlignCtx, AlignedPair, AlignmentIndex, CallPair, ExtraIteration, FrameEnd, FrameTree, IterPair,
    IterationNode, LoopEnd, LoopNode, LoopPair, StepPair, Unmatched,
)
from forkpoint.tracefile.model import UNKNOWN_CODE, Call, Step, Trace

ROOT_CTX_FIDS = (0, 0)


class _Sub:
    """Marker yielded by the internal generators: "run this generator to
    completion here". The driver keeps an explicit stack of generators, so a
    deep recursion in the recorded program never becomes a deep recursion of
    the aligner (no RecursionError, constant Python stack depth)."""

    __slots__ = ("gen",)

    def __init__(self, gen) -> None:
        self.gen = gen


def _drive(gen) -> Iterator[AlignedPair]:
    stack = [gen]
    while stack:
        try:
            x = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if type(x) is _Sub:
            stack.append(x.gen)
        else:
            yield x


def _shape_digest(keys: tuple) -> str:
    return hashlib.blake2b(repr(keys).encode("utf-8", "backslashreplace"), digest_size=8).hexdigest()


class Aligner:
    """Aligns two traces. One instance per (trace_a, trace_b) pair.

    trace_a, trace_b  loaded traces (primary processes)
    srcmap            SrcMap (None -> SrcMap.identity())
    d_cap             Myers D cap (default 2000)
    """

    def __init__(self, trace_a: Trace, trace_b: Trace, *, srcmap: Optional[SrcMap] = None,
                 d_cap: int = DEFAULT_D_CAP) -> None:
        self.trace_a = trace_a
        self.trace_b = trace_b
        self.srcmap = srcmap or SrcMap.identity()
        self.d_cap = d_cap
        self._identity = bool(getattr(self.srcmap, "is_identity", False))
        self._trees: dict = {}  # (side, fid) -> FrameTree (dropped at FrameEnd)
        # Keys are interned to small ints for the diffs (cheap equality).
        self._ids: dict = {}
        self._keys: list = []  # id -> key
        self._line_ids: dict = {}  # (side, file) -> {line: id of ("L", line_key)}
        self._call_ids: dict = {}  # (side, cid, file, line) -> id
        self._loop_ids: dict = {}  # (side, file, header) -> id
        self._shapes: dict = {}  # tuple of child key ids -> shape digest
        self._iter_keys: dict = {}  # (shape, header_value) -> id

    # ------------------------------------------------------------ keys
    def _trace(self, side: str) -> Trace:
        return self.trace_a if side == "a" else self.trace_b

    def _lk(self, side: str, file: str, line: int) -> Hashable:
        if self._identity:
            return line
        return self.srcmap.line_key(side, file, line)

    def _callee(self, side: str, call: Call):
        t = self._trace(side)
        fr = t.frames.get(call.fid)
        if fr is not None and fr.call is call:
            return fr.code
        return t.codes.get(call.cid, UNKNOWN_CODE)

    def key(self, side: str, item, frame_file: str) -> Hashable:
        """Alignment key of a Step / Call / LoopNode on ``side`` ('a'|'b')
        inside a frame whose code file is ``frame_file`` (see module docstring)."""
        if isinstance(item, Step):
            return ("L", self._lk(side, frame_file, item.line))
        if isinstance(item, Call):
            code = self._callee(side, item)
            site = self._lk(side, frame_file, item.line) if item.line else 0
            if self._identity:
                return ("C", code.file, code.qual, site)
            file = self.srcmap.canon(side, code.file)
            qual = code.qual
            if code.first:
                dk = self.srcmap.line_key(side, code.file, code.first)
                if isinstance(dk, tuple) and dk and dk[0] == "Lmod":
                    # git: the def line was edited (a renamed function, a changed signature): the
                    # paired def lines identify the function on both sides, whatever its name
                    qual = dk
            return ("C", file, qual, site)
        if isinstance(item, LoopNode):
            return ("LOOP", self._lk(side, frame_file, item.loop.header))
        raise TypeError(f"cannot key {type(item).__name__}")

    def _intern(self, key: Hashable) -> int:
        ids = self._ids
        k = ids.get(key)
        if k is None:
            k = ids[key] = len(ids)
            self._keys.append(key)
        return k

    def _kid(self, side: str, item, file: str) -> int:
        """Interned id of ``key(side, item, file)`` (memoized per line/code)."""
        t = type(item)
        if t is Step:
            lines = self._line_ids.get((side, file))
            if lines is None:
                lines = self._line_ids[(side, file)] = {}
            k = lines.get(item.line)
            if k is None:
                k = lines[item.line] = self._intern(self.key(side, item, file))
            return k
        if t is LoopNode:
            ck = (side, file, item.loop.header)
            k = self._loop_ids.get(ck)
            if k is None:
                k = self._loop_ids[ck] = self._intern(self.key(side, item, file))
            return k
        ck = (side, item.cid, file, item.line)
        k = self._call_ids.get(ck)
        if k is None:
            k = self._call_ids[ck] = self._intern(self.key(side, item, file))
        return k

    def _kids(self, side: str, items: list, file: str) -> list:
        """Interned key ids of a list of tree items (Step ids looked up inline)."""
        lines = self._line_ids.get((side, file))
        if lines is None:
            lines = self._line_ids[(side, file)] = {}
        kid = self._kid
        out = []
        append = out.append
        for x in items:
            k = lines.get(x.line) if type(x) is Step else None
            append(kid(side, x, file) if k is None else k)
        return out

    def _shape(self, side: str, itn: IterationNode, file: str) -> str:
        if itn.shape is None:
            ids = tuple(self._kids(side, itn.children, file))
            s = self._shapes.get(ids)
            if s is None:
                keys = self._keys
                s = self._shapes[ids] = _shape_digest(tuple([keys[i] for i in ids]))
            itn.shape = s
        return itn.shape

    # ------------------------------------------------------------ trees
    def tree(self, side: str, fid: int) -> FrameTree:
        """Cached region tree of a frame (align.regions.frame_tree)."""
        ck = (side, fid)
        tr = self._trees.get(ck)
        if tr is None:
            tr = self._trees[ck] = frame_tree(self._trace(side), fid)
        return tr

    # ------------------------------------------------------------ stream
    def pairs(self) -> Iterator[AlignedPair]:
        """The full aligned stream starting at the virtual root (see module
        docstring for the grammar and ordering guarantees)."""
        ctx = AlignCtx(ROOT_CTX_FIDS[0], ROOT_CTX_FIDS[1], (), None, 0)
        ta, tb = self.trace_a, self.trace_b
        xs = [ta.frames[f].call for f in ta.roots if f in ta.frames]
        ys = [tb.frames[f].call for f in tb.roots if f in tb.frames]
        return _drive(self._seq(xs, ys, "", "", ctx))

    def align_frames(self, fid_a: int, fid_b: int, ctx: AlignCtx) -> Iterator[AlignedPair]:
        """Aligned body of two matched frames (without the enclosing
        CallPair/FrameEnd). Used by pairs() and by tests."""
        return _drive(self._frame_body(fid_a, fid_b, ctx))

    def _frame_body(self, fa: int, fb: int, ctx: AlignCtx):
        tra, trb = self.tree("a", fa), self.tree("b", fb)
        yield _Sub(self._seq(tra.children, trb.children, tra.frame.code.file, trb.frame.code.file, ctx))

    def _callee_id(self, side: str, call: Call, file: str) -> Hashable:
        """git: identity of a callee for ``_pair_moved_calls``: its qualified
        name (or edited-def pair key), whatever file it lives in (a function
        moved to another module keeps its name); module frames by file."""
        k = self.key(side, call, file)
        if k[2] == "<module>":
            return ("M", k[1])
        return ("F", k[2])

    def _pair_moved_calls(self, script: list, xs: list, ys: list, file_a: str, file_b: str) -> list:
        """git mode: inside a replace hunk ('-' run then '+' run), calls of the
        SAME function from edited call sites (``print(render(rows))`` ->
        ``report = render(entries)``: other site keys), also when the function
        moved to another module, are paired as '=' (LCS over ``_callee_id``,
        call site ignored), so the callee
        bodies are still aligned and a real change inside them is found
        (D47). Steps and other items stay unmatched."""
        out: list = []
        k = 0
        while k < len(script):
            tag, i, j, n = script[k]
            if tag == "-" and k + 1 < len(script) and script[k + 1][0] == "+" \
                    and any(type(x) is Call for x in xs[i:i + n]):
                _t2, _i2, j2, m = script[k + 1]
                ida = [self._callee_id("a", x, file_a) if type(x) is Call else ("-", q)
                       for q, x in enumerate(xs[i:i + n])]
                idb = [self._callee_id("b", y, file_b) if type(y) is Call else ("+", q)
                       for q, y in enumerate(ys[j2:j2 + m])]
                pairs = myers.lcs_pairs(ida, idb, d_cap=self.d_cap)
                if pairs:
                    pi = pj = 0
                    for a_, b_ in pairs:
                        if a_ > pi:
                            out.append(("-", i + pi, j2 + pj, a_ - pi))
                        if b_ > pj:
                            out.append(("+", i + a_, j2 + pj, b_ - pj))
                        out.append(("=", i + a_, j2 + b_, 1))
                        pi, pj = a_ + 1, b_ + 1
                    if pi < n:
                        out.append(("-", i + pi, j2 + pj, n - pi))
                    if pj < m:
                        out.append(("+", i + n, j2 + pj, m - pj))
                    k += 2
                    continue
            out.append(script[k])
            k += 1
        return out

    @staticmethod
    def _flatten(items: list) -> list:
        """Items with every LoopNode replaced by its iterations' children
        (recursively)."""
        out: list = []
        stack = [iter(items)]
        while stack:
            for x in stack[-1]:
                if isinstance(x, LoopNode):
                    stack.append(iter([c for it in x.iterations for c in it.children]))
                    break
                out.append(x)
            else:
                stack.pop()
        return out

    def _dissolve_hunks(self, script: list, xs: list, ys: list, file_a: str, file_b: str):
        """git mode: for each replace hunk still unmatched after
        ``_pair_moved_calls`` whose runs hold a LoopNode, flatten both runs
        (``_flatten``) and pair their calls by callee identity (LCS). Returns
        (xs', ys', script') over the rebuilt item lists (script entries are
        contiguous, so they are re-based in order); unchanged when no hunk
        gains a pair."""
        changed = False
        nx: list = []
        ny: list = []
        out: list = []
        k = 0
        while k < len(script):
            tag, i, j, n = script[k]
            if tag == "-" and k + 1 < len(script) and script[k + 1][0] == "+":
                _t2, _i2, j2, m = script[k + 1]
                run_a, run_b = xs[i:i + n], ys[j2:j2 + m]
                if any(isinstance(x, LoopNode) for x in run_a) or any(isinstance(y, LoopNode) for y in run_b):
                    fa_, fb_ = self._flatten(run_a), self._flatten(run_b)
                    ida = [self._callee_id("a", x, file_a) if type(x) is Call else ("-", q)
                           for q, x in enumerate(fa_)]
                    idb = [self._callee_id("b", y, file_b) if type(y) is Call else ("+", q)
                           for q, y in enumerate(fb_)]
                    pairs = myers.lcs_pairs(ida, idb, d_cap=self.d_cap)
                    if pairs:
                        changed = True
                        bi, bj = len(nx), len(ny)
                        nx.extend(fa_)
                        ny.extend(fb_)
                        qa = qb = 0
                        for a_, b_ in pairs:
                            if a_ > qa:
                                out.append(("-", bi + qa, bj + qb, a_ - qa))
                            if b_ > qb:
                                out.append(("+", bi + a_, bj + qb, b_ - qb))
                            out.append(("=", bi + a_, bj + b_, 1))
                            qa, qb = a_ + 1, b_ + 1
                        if qa < len(fa_):
                            out.append(("-", bi + qa, bj + qb, len(fa_) - qa))
                        if qb < len(fb_):
                            out.append(("+", bi + len(fa_), bj + qb, len(fb_) - qb))
                        k += 2
                        continue
            out.append((tag, len(nx), len(ny), n))
            if tag != "+":
                nx.extend(xs[i:i + n])
            if tag != "-":
                ny.extend(ys[j:j + n])
            k += 1
        if not changed:
            return xs, ys, script
        return nx, ny, out

    def _frame(self, ca: Call, cb: Call, ctx: AlignCtx):
        fa, fb = ca.fid, cb.fid
        tra, trb = self.tree("a", fa), self.tree("b", fb)
        yield _Sub(self._seq(tra.children, trb.children, tra.frame.code.file, trb.frame.code.file, ctx))
        yield FrameEnd(tra.frame, trb.frame, ctx)
        # the frame pair is done: release its trees (memory stays bounded by
        # the depth of the call tree)
        self._trees.pop(("a", fa), None)
        self._trees.pop(("b", fb), None)

    def _seq(self, xs: list, ys: list, file_a: str, file_b: str, ctx: AlignCtx):
        """align_seq: one body (frame or iteration) of matched ctx."""
        ka = self._kids("a", xs, file_a)
        kb = self._kids("b", ys, file_b)
        if ka == kb:  # the common case (identical iterations / frames): no diff needed
            script = [("=", 0, 0, len(ka))] if ka else []
        else:
            script = myers.diff(ka, kb, d_cap=self.d_cap)
            if not self._identity:
                script = self._pair_moved_calls(script, xs, ys, file_a, file_b)
        del ka, kb
        if not self._identity and any(tag == "-" for tag, *_r in script):
            xs, ys, script = self._dissolve_hunks(script, xs, ys, file_a, file_b)
        anchor = None
        for tag, i, j, n in script:
            if tag == "=":
                for t in range(n):
                    x, y = xs[i + t], ys[j + t]
                    tx = type(x)
                    if tx is Step:
                        yield StepPair(x, y, ctx)
                        anchor = (x.seq, y.seq)
                    elif tx is LoopNode:
                        yield LoopPair(x, y, ctx)
                        yield _Sub(self._loop(x, y, file_a, file_b, ctx))
                        anchor = (x.last_seq, y.last_seq)
                    else:
                        child = AlignCtx(x.fid, y.fid, (), ctx, ctx.depth + 1)
                        yield CallPair(x, y, ctx, child)
                        yield _Sub(self._frame(x, y, child))
                        anchor = (x.seq, y.seq)
            elif tag == "-":
                for x in xs[i:i + n]:
                    yield Unmatched("a", x, ctx, anchor)
            else:
                for y in ys[j:j + n]:
                    yield Unmatched("b", y, ctx, anchor)

    # ------------------------------------------------------------ loops
    def _iteration_script(self, ia: list, ib: list, file_a: str, file_b: str):
        """(list of '=' index pairs (i, j, how), in order). Value-aware pass
        first, shape-only second pass when the first matched < 50 %."""
        sa = [self._shape("a", it, file_a) for it in ia]
        sb = [self._shape("b", it, file_b) for it in ib]
        ik = self._iter_keys

        def vid(shape: str, it: IterationNode) -> int:
            ck = (shape, it.header_value)
            k = ik.get(ck)
            if k is None:
                k = ik[ck] = len(ik)
            return k

        ka = [vid(s, it) for s, it in zip(sa, ia)]
        kb = [vid(s, it) for s, it in zip(sb, ib)]
        p1 = myers.lcs_pairs(ka, kb, d_cap=self.d_cap)
        how = "value"
        if len(p1) < len(ia) == len(ib) and sorted(_carried_values(ia)) == sorted(_carried_values(ib)):
            # the same iterations in another order (a permuted dict/set/argv): an order difference,
            # paired by position (VALUE / CONTROL per iteration), not extra iterations on both sides
            return [(i, i) for i in range(len(ia)) if ia[i].exit_check == ib[i].exit_check], "index"
        if 2 * len(p1) < min(len(ia), len(ib)):
            pv = _value_pairs(ia, ib, self.d_cap)
            if pv is not None and len(pv) > len(p1):
                # the loop variable identifies the iterations (distinct values on each side): an
                # iteration that ran another path (a search that returns on another item) pairs with
                # the iteration of the same item, so the difference is a CONTROL inside it
                p1 = pv
            p2 = myers.lcs_pairs(sa, sb, d_cap=self.d_cap)
            if len(p2) > len(p1):
                p1, how = p2, "shape"
        if not any(it.header_value for it in ia) and not any(it.header_value for it in ib):
            p1 = self._branch_repairs(ia, ib, sa, sb, ka if how == "value" else sa, kb if how == "value" else sb,
                                      p1)
        return p1, how

    #: re-pairings per loop (``_branch_repairs``)
    _MAX_REPAIRS = 8

    def _branch_repairs(self, ia: list, ib: list, sa: list, sb: list, ka: list, kb: list, pairs: list) -> list:
        """A ``while`` loop (no loop variable) whose iterations an LCS of shapes
        pairs past a one-sided run of iterations (an interpreter loop: A's JZ
        iteration jumps, B's falls through; the LCS pairs B's iteration with a
        LATER JZ iteration of A, and A's 15 iterations in between become
        extra): when the first iteration of the one-sided run and the other
        side's matched iteration are the same step of the program -- the same
        first statement writing the same value (``ins = Instr(op='JZ',
        ...)``) -- but differ in shape, they are paired (how 'index': a
        CONTROL inside the iteration) and the rest of the loop is aligned
        again. An iteration that starts differently (another instruction
        inserted on one side) stays an extra iteration (fixer round 7).
        Returns (i, j) pairs; re-paired ones are (i, j, 'index')."""
        out: list = []
        pi = pj = 0
        rest = list(pairs)
        repairs = 0
        k = 0
        while k < len(rest):
            i, j = rest[k][0], rest[k][1]
            one_sided = (i > pi) != (j > pj)
            if one_sided and repairs < self._MAX_REPAIRS:
                x, y = (ia[pi], ib[j]) if i > pi else (ia[i], ib[pj])
                xi, yj = (pi, j) if i > pi else (i, pj)
                if (not x.exit_check and not y.exit_check and sa[xi] != sb[yj]
                        and _first_write(x) is not None and _first_write(x) == _first_write(y)):
                    repairs += 1
                    out.append((xi, yj, "index"))
                    pi, pj = xi + 1, yj + 1
                    tail = myers.lcs_pairs(ka[pi:], kb[pj:], d_cap=self.d_cap)
                    rest = [(a + pi, b + pj) for a, b in tail]
                    k = 0
                    continue
            out.append(rest[k])
            pi, pj = i + 1, j + 1
            k += 1
        return out

    def _loop(self, la: LoopNode, lb: LoopNode, file_a: str, file_b: str, ctx: AlignCtx):
        """align_iterations: IterPair bodies / ExtraIterations, then LoopEnd."""
        ia, ib = la.iterations, lb.iterations
        matched, how = self._iteration_script(ia, ib, file_a, file_b)
        last = [max(la.first_seq - 1, 0), max(lb.first_seq - 1, 0)]  # anchors per side
        ha, hb = la.loop.header, lb.loop.header

        def pair(x: IterationNode, y: IterationNode, h: str):
            ictx = AlignCtx(ctx.fa, ctx.fb, ctx.loops + ((ha, x.index, hb, y.index),), ctx.parent, ctx.depth)
            yield IterPair(x, y, ictx, h)
            yield _Sub(self._seq(x.children, y.children, file_a, file_b, ictx))
            last[0], last[1] = x.last_seq, y.last_seq

        def extra(side: str, it: IterationNode):
            if side == "a":
                return ExtraIteration("a", it, la, lb, ctx, (last[0], last[1]))
            return ExtraIteration("b", it, lb, la, ctx, (last[0], last[1]))

        def gap(xa: list, xb: list, leading: bool):
            """Leftover iterations between matched ones. Exit checks pair only
            with each other; the others pair by index (a leading gap is
            right-aligned, next to the first matched iteration); the rest
            become ExtraIterations, side a before side b."""
            ea = xa[-1] if xa and xa[-1].exit_check else None
            eb = xb[-1] if xb and xb[-1].exit_check else None
            if ea is not None:
                xa = xa[:-1]
            if eb is not None:
                xb = xb[:-1]
            n = min(len(xa), len(xb))
            if leading:
                pa, pb, ra, rb = xa[len(xa) - n:], xb[len(xb) - n:], xa[:len(xa) - n], xb[:len(xb) - n]
            else:
                pa, pb, ra, rb = xa[:n], xb[:n], xa[n:], xb[n:]
            both_exit = ea is not None and eb is not None
            if not both_exit:
                if ea is not None:
                    ra.append(ea)
                if eb is not None:
                    rb.append(eb)
            if not leading:
                for x, y in zip(pa, pb):
                    yield from pair(x, y, "index")
            for it in ra:
                yield extra("a", it)
            for it in rb:
                yield extra("b", it)
            if leading:
                for x, y in zip(pa, pb):
                    yield from pair(x, y, "index")
            if both_exit:
                yield from pair(ea, eb, "index")

        pi = pj = 0
        for m in matched:
            i, j = m[0], m[1]
            if i > pi or j > pj:
                yield from gap(ia[pi:i], ib[pj:j], pi == 0 and pj == 0)
            yield from pair(ia[i], ib[j], m[2] if len(m) > 2 else how)
            pi, pj = i + 1, j + 1
        if pi < len(ia) or pj < len(ib):
            yield from gap(ia[pi:], ib[pj:], False)
        yield LoopEnd(la, lb, ctx)


def _first_write(it: IterationNode) -> Optional[tuple]:
    """Sorted (name, value) pairs written by the first step of an iteration
    body that wrote something (``ins = self.prog[self.pc]``; list encs by
    their hash), or None."""
    for c in it.children:
        if type(c) is Step and c.delta and c is not it.header_step:
            return tuple(sorted((k, v[1] if isinstance(v, list) and len(v) > 1 else v) for k, v in c.delta.items()))
    return None


def _value_pairs(ia: list, ib: list, d_cap: int) -> Optional[list]:
    """LCS pairs of the iterations by loop-variable value alone (exit checks
    pair only with each other), or None when the values do not identify the
    iterations: an empty value, or a value repeated on one side."""
    keys = []
    for iters in (ia, ib):
        out, seen, prev = [], set(), ""
        for it in iters:
            if it.exit_check:
                out.append(("exit",))
                continue
            prev = it.header_value or prev
            if not prev or prev in seen:
                return None
            seen.add(prev)
            out.append(("v", prev))
        keys.append(out)
    return myers.lcs_pairs(keys[0], keys[1], d_cap=d_cap)


def _carried_values(iters: list) -> list:
    """Header values of real iterations with "" (the recorder skips a loop
    variable rebound to the identical object: the same value as the previous
    iteration) replaced by the previous value."""
    out, prev = [], ""
    for it in iters:
        if it.exit_check:
            continue
        prev = it.header_value or prev
        out.append(prev)
    return out


def align(trace_a: Trace, trace_b: Trace, *, srcmap: Optional[SrcMap] = None,
          d_cap: int = DEFAULT_D_CAP) -> Iterator[AlignedPair]:
    """Convenience: ``Aligner(trace_a, trace_b, srcmap=srcmap, d_cap=d_cap).pairs()``."""
    return Aligner(trace_a, trace_b, srcmap=srcmap, d_cap=d_cap).pairs()
