"""Loop discovery (ast) and per-frame region trees.

FROZEN INTERFACE. Types live in forkpoint.datatypes (LoopInfo, LoopNode,
IterationNode, FrameTree).

Loop discovery
--------------
``find_loops(source, file)`` parses the source (already decoded text) with
``ast`` and returns one LoopInfo per ``For``/``AsyncFor``/``While`` node and
per comprehension (ListComp/SetComp/DictComp/GeneratorExp -- generator
expressions are separate code objects/frames, so for them the loop is found
in the genexpr's own frame; list/set/dict comprehensions are inlined into the
enclosing frame since 3.12) sorted by (header, last). Syntax errors -> [].

Observed LINE-event behaviour on CPython 3.12-3.14 (from the recorder spike;
tests/test_recorder.py documents it):

* ``for``: the header line gets a step before every iteration AND one final
  step when the iterator is exhausted (then the ``else:`` body, if any, runs;
  the ``else:`` keyword line itself has no step).
* ``while``: header step before every iteration and one final step for the
  false test.
* ``break``: no final header step.
* a loop or comprehension written entirely on ONE line produces a single step
  for all iterations (no per-iteration events) -> it yields one LoopNode with
  one iteration (or none: see build_frame_tree) and is effectively opaque.
* multi-line comprehension ``[k*k\\n for k in r]``: steps alternate between
  the ``for`` clause line and the element line, starting with the ``for`` line;
  the comprehension variable appears in f_locals while running and is deleted
  (delta null) afterwards. The element line may be ABOVE the ``for`` line, and
  the comprehension's opening line (``out = [``) gets steps too. Measured on
  3.14 (header = the ``for`` line H, element line E, opening line O):

      out = [x * 2            (O = E = 5)
             for x in xs]     (H = 6)      -> 6 5 6 5 6 5 6 5 6 | next
      out = {                 (O = 13)
          k: k                (E = 14)
          for k in xs         (H = 15)
      }                                    -> 15 13 15 14 15 14 15 14 15 13 | next

  i.e. a SETUP header step (evaluates the iterable, binds nothing), the
  opening line (builds the empty container), then per element a header step
  (binds the target) + element steps, a final header step (exhausted) and
  (when O is not an element line) the opening line again (stores the result).
  On 3.12 and 3.13 the opening line gets that final store step even when it
  is an element line (``6 5 6 5 6 5 6 5 6 5``): a last iteration whose header
  step bound nothing followed by exactly one step on that line is still the
  exit check (``*6 5``, ``_is_store_step``).

Region tree (stack machine over one frame's ``items``, SPEC 5.1)
-----------------------------------------------------------------
* A Step on a loop header line ``h`` (LoopTable.at_header) while not inside
  Loop(h) opens Loop(h) and starts iteration 1 (header_step = that step).
* A Step on ``h`` while inside Loop(h) starts the next iteration.
* A Step on a line outside the loop extent [LoopInfo.first, last] closes
  Loop(h) (and every inner loop, innermost first) before the step is placed
  in the enclosing level. (``first`` = span_first for comprehensions, which
  covers element/opening lines above the ``for`` line; = header otherwise.)
* Comprehension SETUP: for kind 'comp', when the loop's first header step has
  an empty delta (it bound no target) and another header step of the same
  loop follows before the loop closes, that first header step and the steps
  up to the next header step are NOT an iteration: they are placed in the
  enclosing level just before the LoopNode, and iteration 1 starts at the
  next header step. (Only the first header step can be a setup step.)
* A Call is placed at the current innermost level (it never closes loops).
* An iteration that contains only its header step plus steps on lines
  outside [body_first, body_last] (the ``else`` clause of a for/while; the
  opening line of a comprehension) and after which the loop closes is marked
  ``exit_check=True``.
  Refinements: (a) "the loop closes" includes the end of the
  frame's items, but only when the frame ended with a Return (an Unwind or a
  frame still running / truncated did not leave the loop by its header);
  (b) a FIRST iteration consisting of just its header step whose header line
  lies inside [body_first, body_last] (a one-line loop or comprehension:
  one step for all iterations) is opaque and NOT exit_check; (c) Calls in the
  iteration do not count (header test calls, else-clause calls), nested
  LoopNodes count like a step on their header line.
* SETUP "empty delta" means the step bound no value: its delta is empty or
  only deletes names (an inlined comprehension clears a shadowed outer
  variable of the same name).
* Generator expressions: ``loop_table`` records which LoopInfos are genexprs
  (``LoopTable.genexprs``, a frozenset; absent on hand-made tables). Their
  loop opens only in a ``<genexpr>`` frame: the enclosing frame evaluates the
  iterable on the ``for`` line, which must not open a loop there.
* Comprehension header: ``comprehension`` nodes carry no position, so the
  header is the line of the first clause's target (the ``for`` line in every
  ordinary layout; CPython reports FOR_ITER on the iterable's line, which is
  the same line unless the clause is split over several lines).
* ``header_value`` of an iteration: from ``header_step.delta`` (the effect of
  the header step, e.g. ``{"i": "4"}``): sorted ``name=display`` pairs joined
  by ", " where display is the enc's display string, or its hash12 when the
  enc is a list (so long values compare by content), or ``<deleted>`` for a
  deleted name. "" when no delta. (The recorder skips identity-unchanged
  values, so iterating over the same object twice gives "" the second time.)
* Steps outside any loop are direct FrameTree children.
* ``LoopTable.at_header`` keys loops by header line; ``enclosing(line)`` uses
  the extent [first, last]. find_loops fills span_first for comprehensions
  (0 for for/while). The element-above-header shapes above are tested
  (tests/test_regions.py), including the expected trees: setup steps at the
  enclosing level, N real iterations, one exit_check iteration.

Caching: ``loop_table`` caches by (absolute path or trace root + file,
hash of the source text) so git-mode A/B revisions never share entries.
"""

from __future__ import annotations

import ast
import hashlib
import weakref
from typing import Optional

from forkpoint.datatypes import FrameTree, IterationNode, LoopInfo, LoopNode  # noqa: F401
from forkpoint.tracefile.model import Call, Frame, Return, Step, Trace


class LoopTable:
    """Loops of one source file revision.

    loops       all LoopInfo sorted by (header, last)
    """

    def __init__(self, file: str, loops: list) -> None:
        self.file = file
        self.loops: list[LoopInfo] = sorted(loops, key=lambda l: (l.header, l.last))
        self._by_header: dict[int, LoopInfo] = {}
        for lp in self.loops:
            # when two loops share a header line (nested comprehension on one
            # line, `for` + comprehension) the OUTERMOST (largest span) wins
            cur = self._by_header.get(lp.header)
            if cur is None or (lp.last - lp.header) > (cur.last - cur.header):
                self._by_header[lp.header] = lp

    def at_header(self, line: int) -> Optional[LoopInfo]:
        """The loop whose header is ``line`` (None if none)."""
        return self._by_header.get(line)

    def enclosing(self, line: int) -> list:
        """Loops whose extent [first, last] contains ``line``, outermost first."""
        return sorted((lp for lp in self.loops if lp.first <= line <= lp.last),
                      key=lambda lp: (lp.first, -lp.last))


def find_loops(source: str, file: str = "") -> list[LoopInfo]:
    """All loops of a source text (see module docstring)."""
    return _scan(source, file)[0]


_COMP_TYPES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _scan(source: str, file: str) -> tuple[list[LoopInfo], frozenset]:
    """(loops sorted by (header, last), the subset that are generator
    expressions). Syntax errors -> ([], frozenset())."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return [], frozenset()
    loops: list[LoopInfo] = []
    genexprs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            if not node.body:
                continue
            kind = "while" if isinstance(node, ast.While) else "async for" if isinstance(node, ast.AsyncFor) else "for"
            body_first = node.body[0].lineno
            body_last = max(getattr(s, "end_lineno", None) or s.lineno for s in node.body)
            loops.append(LoopInfo(file=file, header=node.lineno, body_first=body_first, body_last=body_last,
                                  last=node.end_lineno or body_last, kind=kind))
        elif isinstance(node, _COMP_TYPES):
            gens = node.generators
            if not gens:
                continue
            # the first `for` clause: comprehension nodes carry no position,
            # its target sits on the `for` keyword line in any sane layout
            header = gens[0].target.lineno
            parts: list = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            parts.extend(gens[0].ifs)
            for g in gens[1:]:
                parts.append(g.target)
                parts.append(g.iter)
                parts.extend(g.ifs)
            body_first = min(p.lineno for p in parts)
            body_last = max(getattr(p, "end_lineno", None) or p.lineno for p in parts)
            last = max(node.end_lineno or header, header, body_last)
            info = LoopInfo(file=file, header=header, body_first=body_first, body_last=body_last, last=last,
                            kind="comp", span_first=min(node.lineno, body_first, header))
            loops.append(info)
            if isinstance(node, ast.GeneratorExp):
                genexprs.add(info)
    loops.sort(key=lambda lp: (lp.header, lp.last, lp.first, lp.kind))
    return loops, frozenset(genexprs)


# (absolute path, blake2b of the source text) -> LoopTable; shared by traces
_TABLES: dict = {}
# trace -> {file: (source text object, LoopTable)}; avoids re-hashing sources
_PER_TRACE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_EMPTY_GENEXPRS: frozenset = frozenset()


def loop_table(trace: Trace, file: str) -> LoopTable:
    """Cached LoopTable for ``file`` as seen by ``trace`` (via
    trace.source_text). Missing source -> empty table."""
    try:
        per = _PER_TRACE.get(trace)
        if per is None:
            per = _PER_TRACE[trace] = {}
    except TypeError:  # not weak-referenceable (exotic stand-in): no per-trace cache
        per = {}
    text = trace.source_text(file)
    hit = per.get(file)
    if hit is not None and hit[0] is text:
        return hit[1]
    if text is None:
        table = LoopTable(file, [])
        table.genexprs = _EMPTY_GENEXPRS
    else:
        digest = hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()
        ck = (trace.abs_path(file), digest)
        table = _TABLES.get(ck)
        if table is None:
            loops, gx = _scan(text, file)
            table = LoopTable(file, loops)
            table.genexprs = gx
            _TABLES[ck] = table
    per[file] = (text, table)
    return table


def header_value(step: Optional[Step]) -> str:
    """Canonical header value text of a header step (see module docstring)."""
    if step is None or not step.delta:
        return ""
    parts = []
    for name in sorted(step.delta):
        enc = step.delta[name]
        if enc is None:
            disp = "<deleted>"
        elif isinstance(enc, list):
            disp = str(enc[1]) if len(enc) > 1 else (str(enc[0]) if enc else "")
        else:
            disp = enc
        parts.append(f"{name}={disp}")
    return ", ".join(parts)


class _Open:
    """An open loop on the stack machine: the node and the list it lives in."""

    __slots__ = ("node", "parent")

    def __init__(self, node: LoopNode, parent: list) -> None:
        self.node = node
        self.parent = parent


def _binds_nothing(step: Step) -> bool:
    """True when a header step bound no target (comprehension SETUP step):
    its delta is empty or only deletes names (an inlined comprehension
    clears a shadowed outer variable of the same name)."""
    return not any(v is not None for v in step.delta.values())


def _is_exit_check(itn: IterationNode, lp: LoopInfo) -> bool:
    hs = itn.header_step
    if hs is None:
        return False
    lo, hi = lp.body_first, lp.body_last
    if itn.index == 1 and lo <= lp.header <= hi:
        # the header line is also a body line (one-line loop / comprehension):
        # a lone first step may have run every iteration -> opaque, not an exit
        return False
    if _is_store_step(itn, lp):
        return True
    for ch in itn.children:
        if ch is hs:
            continue
        t = type(ch)
        if t is LoopNode:
            if lo <= ch.loop.header <= hi:
                return False
        elif t is not Step:
            continue  # Calls (header test calls, else-clause calls) do not count
        elif lo <= ch.line <= hi:
            return False
    return True


def _is_store_step(itn: IterationNode, lp: LoopInfo) -> bool:
    """CPython 3.12/3.13: after the final (exhausted) header step of a
    comprehension whose opening line is also an element line (``out = [x * 2``
    / ``for x in xs]``), storing the result gets one more step on that line;
    3.14 attributes the store to the final header step. So a last iteration
    made of a header step that bound nothing plus exactly one step on the
    opening line is the exit check, not an element evaluation."""
    if lp.kind != "comp" or lp.span_first != lp.body_first or not _binds_nothing(itn.header_step):
        return False
    rest = [ch for ch in itn.children if ch is not itn.header_step and type(ch) is not Call]
    return len(rest) == 1 and type(rest[0]) is Step and rest[0].line == lp.span_first


def _close(op: _Open, exits: bool) -> None:
    node = op.node
    its = node.iterations
    if node.loop.kind == "comp" and len(its) >= 2:
        first = its[0]
        hs = first.header_step
        if hs is not None and _binds_nothing(hs):
            # SETUP: evaluating the iterable (+ the opening line) is not an
            # iteration; it goes to the enclosing level before the LoopNode
            parent = op.parent
            pos = len(parent) - 1
            if parent[pos] is not node:  # defensive; the open loop is always last
                pos = next(i for i in range(len(parent) - 1, -1, -1) if parent[i] is node)
            parent[pos:pos] = first.children
            del its[0]
            for n, itn in enumerate(its, 1):
                itn.index = n
    if exits and its and _is_exit_check(its[-1], node.loop):
        its[-1].exit_check = True


def build_frame_tree(frame: Frame, loops: LoopTable) -> FrameTree:
    """Region tree of one frame (see module docstring). Pure function of
    ``frame.items`` and ``loops``; children/iterations keep seq order."""
    tree = FrameTree(frame=frame, children=[])
    at_header = loops.at_header
    genexprs = getattr(loops, "genexprs", None) or _EMPTY_GENEXPRS
    in_genexpr = frame.code.name == "<genexpr>" or frame.code.qual.endswith("<genexpr>")
    stack: list[_Open] = []
    cur = tree.children  # the list new items go to
    for it in frame.items:
        if type(it) is not Step:
            cur.append(it)  # Calls stay at the innermost level, never close loops
            continue
        line = it.line
        if stack and not stack[-1].node.loop.contains(line):
            while stack and not stack[-1].node.loop.contains(line):
                _close(stack.pop(), True)
            cur = stack[-1].node.iterations[-1].children if stack else tree.children
        lp = at_header(line)
        if lp is not None and lp in genexprs and not in_genexpr:
            # the enclosing frame evaluates a generator expression's iterable
            # on its `for` line; the loop itself runs in the genexpr's frame
            lp = None
        if lp is None:
            cur.append(it)
            continue
        idx = len(stack) - 1
        while idx >= 0 and stack[idx].node.loop != lp:
            idx -= 1
        if idx >= 0:
            while len(stack) > idx + 1:
                _close(stack.pop(), True)
            node = stack[idx].node
        else:
            node = LoopNode(loop=lp, iterations=[])
            cur.append(node)
            stack.append(_Open(node, cur))
        itn = IterationNode(index=len(node.iterations) + 1, children=[it], header_step=it,
                            header_value=header_value(it))
        node.iterations.append(itn)
        cur = itn.children
    # the frame's items are exhausted: loops still open end with the frame.
    # Only a normal Return makes their last header evaluation an exit check
    # (unwound or still running/truncated frames left the loop otherwise).
    exits = isinstance(frame.end, Return)
    while stack:
        _close(stack.pop(), exits)
    return tree


def frame_tree(trace: Trace, fid: int) -> FrameTree:
    """Convenience: ``build_frame_tree(trace.frames[fid], loop_table(trace, file))``."""
    fr = trace.frames[fid]
    return build_frame_tree(fr, loop_table(trace, fr.code.file))
