"""Hand-built traces for analysis tests (stage 3+).

``TB`` emits .fptrace records with the recorder's delta convention: the delta
written on an ``L``/``R``/``Y`` event is the effect of the PREVIOUS step of the
same frame. Tests describe each step with the effect OF that step
(``tb.step(fid, line, {"i": "0"})``) and the builder shifts it, so after
``reader.load_records`` ``Step.delta`` is exactly what the test passed.

Also ``render(items)``: a compact text form of region trees, e.g.
``"2 [3: 3 4 | 3 4 | *3 6] 7"`` (a LoopNode with header 3, iterations
separated by ``|``, ``*`` marks an exit_check iteration, ``C<line>`` a Call).
"""

from __future__ import annotations

from forkpoint.datatypes import IterationNode, LoopNode
from forkpoint.tracefile.model import Call, Step
from forkpoint.tracefile.reader import load_records


class TB:
    def __init__(self, root: str = "/proj", argv=None) -> None:
        self.recs: list = [{"k": "hdr", "fp": 1, "py": "3.14.3", "argv": argv or ["m.py"], "root": root,
                            "cwd": root, "ordinal": 0, "pid": 1}]
        self._cid = 0
        self._fid = 0
        self._pending: dict = {}
        self.n_events = 0

    # ------------------------------------------------------------ records
    def code(self, qual: str, file: str = "m.py", first: int = 1, last: int = 999, name: str | None = None) -> int:
        self._cid += 1
        self.recs.append({"k": "code", "id": self._cid, "file": file, "qual": qual, "first": first, "last": last,
                          "name": name if name is not None else qual.rsplit(".", 1)[-1]})
        return self._cid

    def _ev(self, rec: list) -> int:
        self.recs.append(rec)
        self.n_events += 1
        return self.n_events - 1

    def call(self, cid: int, parent: int = 0, line: int = 0, args: dict | None = None, lib: bool = False) -> int:
        self._fid += 1
        rec = ["C", self._fid, parent, cid, line, dict(args or {})]
        if lib:
            rec.append("lib")
        self._ev(rec)
        self._pending[self._fid] = {}
        return self._fid

    def step(self, fid: int, line: int, delta: dict | None = None) -> int:
        seq = self._ev(["L", fid, line, self._pending.get(fid, {})])
        self._pending[fid] = dict(delta or {})
        return seq

    def steps(self, fid: int, *lines) -> None:
        """Several steps; an item may be ``line`` or ``(line, delta)``."""
        for x in lines:
            if isinstance(x, tuple):
                self.step(fid, x[0], x[1])
            else:
                self.step(fid, x)

    def ret(self, fid: int, line: int, value="None") -> int:
        return self._ev(["R", fid, line, value, self._pending.pop(fid, {})])

    def yld(self, fid: int, line: int, value="None") -> int:
        seq = self._ev(["Y", fid, line, value, self._pending.get(fid, {})])
        self._pending[fid] = {}
        return seq

    def resume(self, fid: int, line: int) -> int:
        return self._ev(["Z", fid, line])

    def raise_(self, fid: int, line: int, exc: str = "ValueError", msg: str = "") -> int:
        return self._ev(["X", fid, line, exc, msg])

    def unwind(self, fid: int, line: int) -> int:
        return self._ev(["U", fid, line])

    def out(self, fid: int, text: str, stream: str = "1") -> int:
        return self._ev(["O", fid, stream, text])

    def trace(self, sources: dict | None = None, *, footer: bool = True, exit_code: int = 0):
        recs = list(self.recs)
        if footer:
            recs.append({"k": "end", "exit": exit_code, "steps": sum(1 for r in recs if isinstance(r, list)
                                                                      and r[0] == "L"),
                         "events": self.n_events, "truncated": False})
        t = load_records(recs, path="<built>")
        if sources:
            t.preload_sources(sources)
        return t


def render(items) -> str:
    out = []
    for it in items:
        if isinstance(it, Step):
            out.append(str(it.line))
        elif isinstance(it, Call):
            out.append(f"C{it.line}")
        elif isinstance(it, LoopNode):
            its = [("*" if itn.exit_check else "") + render(itn.children) for itn in it.iterations]
            out.append(f"[{it.header}: " + " | ".join(its) + "]")
        elif isinstance(it, IterationNode):
            out.append(render(it.children))
        else:
            out.append("?")
    return " ".join(out)


# ---------------------------------------------------------------- aligned streams
def tokens(pairs, ta, tb) -> list:
    """Compact text form of an aligned stream (one token per item)."""
    from forkpoint.datatypes import (CallPair, ExtraIteration, FrameEnd, IterPair, LoopEnd, LoopPair, StepPair,
                                     Unmatched)

    def qual(t, call):
        fr = t.frames.get(call.fid)
        return fr.code.qual if fr is not None else "?"

    out = []
    for p in pairs:
        if isinstance(p, StepPair):
            out.append(f"=L{p.a.line}" if p.a.line == p.b.line else f"=L{p.a.line}/{p.b.line}")
        elif isinstance(p, CallPair):
            out.append(f"=C {qual(ta, p.a)}")
        elif isinstance(p, FrameEnd):
            out.append(f"=end {p.a.code.qual}")
        elif isinstance(p, LoopPair):
            out.append(f"=loop {p.a.header}")
        elif isinstance(p, IterPair):
            out.append(f"=iter {p.a.index}/{p.b.index} {p.how}")
        elif isinstance(p, ExtraIteration):
            star = "*" if p.iteration.exit_check else ""
            out.append(f"{p.op}iter {p.index}{star} {p.header_value}".rstrip())
        elif isinstance(p, LoopEnd):
            out.append("=endloop")
        elif isinstance(p, Unmatched):
            it = p.item
            t = ta if p.side == "a" else tb
            if isinstance(it, Step):
                out.append(f"{p.op}L{it.line}")
            elif isinstance(it, Call):
                out.append(f"{p.op}C {qual(t, it)}")
            else:
                out.append(f"{p.op}loop {it.header}")
        else:
            out.append(f"?{type(p).__name__}")
    return out


def _calls_under(t, items) -> list:
    """Seqs of every Call inside tree items (callee frames included)."""
    from forkpoint.datatypes import IterationNode, LoopNode

    out = []
    todo = list(items)
    while todo:
        x = todo.pop()
        if isinstance(x, LoopNode):
            todo.extend(x.iterations)
        elif isinstance(x, IterationNode):
            todo.extend(x.children)
        elif isinstance(x, Call):
            out.append(x.seq)
            fr = t.frames.get(x.fid)
            if fr is not None:
                todo.extend(fr.items)
    return out


def check_stream(tc, pairs, ta, tb) -> list:
    """Assert the binding properties of an aligned stream (aligner module
    docstring) on ``tc`` (a TestCase) and return the pairs as a list:

    * grammar: body := item*; CallPair body FrameEnd; LoopPair (IterPair body |
      ExtraIteration)* LoopEnd; ctx rules (IterPair has its own ctx, loop items
      the enclosing one, FrameEnd the callee ctx);
    * every Step and every Call of both traces appears exactly once (matched,
      or inside an unmatched subtree / extra iteration);
    * Unmatched.anchor = last '=' item of the same ctx (None at a body start);
    * within a gap all side-a items precede side-b items, seq-ordered per side;
    * ExtraIteration anchors follow datatypes.ExtraIteration.
    """
    from forkpoint.datatypes import (CallPair, ExtraIteration, FrameEnd, IterPair, LoopEnd, LoopPair, StepPair,
                                     Unmatched, iter_tree_steps)

    pairs = list(pairs)
    steps = {"a": [], "b": []}
    calls = {"a": [], "b": []}

    def one_sided(side, item):
        t = ta if side == "a" else tb
        steps[side].extend(s.seq for s in iter_tree_steps([item], t, into_calls=True))
        calls[side].extend(_calls_under(t, [item]))

    root = pairs[0].ctx if pairs else None
    stack: list = [("body", root)] if root is not None else []
    if root is not None:
        tc.assertEqual((root.fa, root.fb, root.depth, root.parent, root.loops), (0, 0, 0, None, ()))
    last_eq: dict = {}  # id(body ctx) -> anchor of the last '=' item
    gap: dict = {}  # id(body ctx) -> (side, seq) of the previous Unmatched of the current gap
    for n, p in enumerate(pairs):
        where = f"item {n} {tokens([p], ta, tb)}"
        # find the open construct this item belongs to
        while True:
            tc.assertTrue(stack, f"{where}: after the end of the stream")
            top = stack[-1]
            if top[0] == "body":
                if p.ctx is top[1] and isinstance(p, (StepPair, CallPair, LoopPair, Unmatched)):
                    break
                tc.assertIsNot(top[1], root, f"{where}: not valid in the root body")
                stack.pop()  # the (frame or iteration) body is over
                continue
            break
        kind = top[0]
        if kind == "end":
            tc.assertIsInstance(p, FrameEnd, f"{where}: expected FrameEnd")
            cp = top[2]
            tc.assertIs(p.ctx, cp.child)
            tc.assertEqual((p.a.fid, p.b.fid), (cp.a.fid, cp.b.fid))
            stack.pop()
            continue
        if kind == "loop":
            lp, st = top[2], top[3]
            if isinstance(p, IterPair):
                tc.assertIs(p.ctx.parent, lp.ctx.parent)
                tc.assertEqual((p.ctx.fa, p.ctx.fb, p.ctx.depth), (lp.ctx.fa, lp.ctx.fb, lp.ctx.depth))
                tc.assertEqual(p.ctx.loops, lp.ctx.loops + ((lp.a.header, p.a.index, lp.b.header, p.b.index),))
                tc.assertTrue(any(x is p.a for x in lp.a.iterations) and any(x is p.b for x in lp.b.iterations))
                tc.assertIn(p.how, ("value", "shape", "index"))
                st["anchor"] = (p.a.last_seq, p.b.last_seq)
                stack.append(("body", p.ctx))
            elif isinstance(p, ExtraIteration):
                tc.assertIs(p.ctx, lp.ctx)
                own, other = (lp.a, lp.b) if p.side == "a" else (lp.b, lp.a)
                tc.assertIs(p.loop, own)
                tc.assertIs(p.other, other)
                tc.assertTrue(any(x is p.iteration for x in own.iterations))
                tc.assertEqual(p.anchor, st["anchor"], f"{where}: ExtraIteration anchor")
                one_sided(p.side, p.iteration)
            else:
                tc.assertIsInstance(p, LoopEnd, f"{where}: expected IterPair/ExtraIteration/LoopEnd")
                tc.assertIs(p.ctx, lp.ctx)
                tc.assertTrue(p.a is lp.a and p.b is lp.b)
                # every iteration of both loops was emitted exactly once
                stack.pop()
                last_eq[id(p.ctx)] = (p.a.last_seq, p.b.last_seq)
            continue
        ctx = p.ctx  # body item
        if isinstance(p, Unmatched):
            tc.assertEqual(p.anchor, last_eq.get(id(ctx)), f"{where}: Unmatched anchor")
            prev = gap.get(id(ctx))
            if prev is not None:
                tc.assertFalse(prev[0] == "b" and p.side == "a", f"{where}: side a after side b in one gap")
                if prev[0] == p.side:
                    tc.assertGreater(p.seq, prev[1], f"{where}: gap not in seq order")
            gap[id(ctx)] = (p.side, p.seq)
            one_sided(p.side, p.item)
            continue
        gap.pop(id(ctx), None)
        if isinstance(p, StepPair):
            steps["a"].append(p.a.seq)
            steps["b"].append(p.b.seq)
            last_eq[id(ctx)] = (p.a.seq, p.b.seq)
        elif isinstance(p, CallPair):
            calls["a"].append(p.a.seq)
            calls["b"].append(p.b.seq)
            last_eq[id(ctx)] = (p.a.seq, p.b.seq)
            tc.assertIs(p.child.parent, ctx)
            tc.assertEqual((p.child.fa, p.child.fb, p.child.depth, p.child.loops),
                           (p.a.fid, p.b.fid, ctx.depth + 1, ()))
            stack.append(("end", p.child, p))
            stack.append(("body", p.child))
        elif isinstance(p, LoopPair):
            anchor0 = (max(p.a.first_seq - 1, 0), max(p.b.first_seq - 1, 0))
            stack.append(("loop", ctx, p, {"anchor": anchor0}))
    while len(stack) > 1 and stack[-1][0] == "body":
        stack.pop()
    tc.assertTrue(len(stack) <= 1, f"unclosed constructs at the end: {[s[0] for s in stack]}")
    for side, t in (("a", ta), ("b", tb)):
        tc.assertEqual(sorted(steps[side]), list(t.step_seqs), f"steps of side {side} not covered exactly once")
        all_calls = sorted(fr.call.seq for fr in t.frames.values() if fr.call.seq >= 0)
        tc.assertEqual(sorted(calls[side]), all_calls, f"calls of side {side} not covered exactly once")
    return pairs
