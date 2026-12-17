"""Per-frame variable timelines with bisect lookups.

For frame ``fid`` and variable ``name`` the timeline is the sorted list of
writes ``(seq, enc_or_None)`` where ``seq`` is the seq of the *writer*:

* the frame's Call event for initial values (parameters, see Call.args);
* a Step whose back-attributed ``delta`` contains ``name``.

``None`` as a value means the name was deleted (or is unbound).

Semantics (all "seq" arguments are event seqs of the same trace):

``value_at(fid, name, seq)``     value visible just BEFORE event ``seq``
                                 executes = last write with writer seq < seq.
``value_after(fid, name, seq)``  value just AFTER event ``seq`` = last write
                                 with writer seq <= seq.
``last_write(fid, name, before_seq)`` the writer event (Step or Call) of the
                                 most recent write with seq < before_seq, or None.

Caveat: writes are *observed changes*. Re-assigning an equal value is not a
write; a mutation of a shared object made by a callee is attributed to the
caller's step that contained the call.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right

from forkpoint.tracefile.model import Call, Enc, Event, Step, Trace

_MISSING = object()


class _Timeline:
    __slots__ = ("seqs", "values")

    def __init__(self) -> None:
        self.seqs: list[int] = []
        self.values: list = []


class VarIndex:
    """Lazily built per-frame variable timelines for one Trace."""

    def __init__(self, trace: Trace) -> None:
        self.trace = trace
        self._frames: dict[int, dict[str, _Timeline]] = {}

    def _build(self, fid: int) -> dict[str, _Timeline]:
        tl = self._frames.get(fid)
        if tl is not None:
            return tl
        tl = {}
        fr = self.trace.frames.get(fid)
        if fr is not None:
            def add(seq: int, d: dict) -> None:
                for name, enc in d.items():
                    t = tl.get(name)
                    if t is None:
                        t = tl[name] = _Timeline()
                    t.seqs.append(seq)
                    t.values.append(enc)

            if fr.call.args:
                add(fr.call.seq, fr.call.args)
            for it in fr.items:
                if isinstance(it, Step) and it.delta:
                    add(it.seq, it.delta)
        self._frames[fid] = tl
        return tl

    # -------------------------------------------------------------- queries
    def names(self, fid: int) -> list[str]:
        """All variable names ever written in the frame (first-write order)."""
        return list(self._build(fid).keys())

    def timeline(self, fid: int, name: str) -> list[tuple[int, Enc | None]]:
        t = self._build(fid).get(name)
        return list(zip(t.seqs, t.values)) if t else []

    def value_at(self, fid: int, name: str, seq: int) -> Enc | None:
        t = self._build(fid).get(name)
        if not t:
            return None
        i = bisect_left(t.seqs, seq) - 1
        return t.values[i] if i >= 0 else None

    def value_after(self, fid: int, name: str, seq: int) -> Enc | None:
        t = self._build(fid).get(name)
        if not t:
            return None
        i = bisect_right(t.seqs, seq) - 1
        return t.values[i] if i >= 0 else None

    def is_bound_at(self, fid: int, name: str, seq: int) -> bool:
        return self.value_at(fid, name, seq) is not None

    def last_write(self, fid: int, name: str, before_seq: int) -> Event | None:
        """Writer (Step or Call) of the latest write with seq < before_seq."""
        t = self._build(fid).get(name)
        if not t:
            return None
        i = bisect_left(t.seqs, before_seq) - 1
        if i < 0:
            return None
        return self.trace.events[t.seqs[i]] if t.seqs[i] >= 0 else self.trace.frames[fid].call

    def writes(self, fid: int, name: str) -> list[Event]:
        """All writer events for ``name`` in order."""
        t = self._build(fid).get(name)
        if not t:
            return []
        fr = self.trace.frames[fid]
        return [self.trace.events[s] if s >= 0 else fr.call for s in t.seqs]

    def locals_at(self, fid: int, seq: int) -> dict[str, Enc]:
        """Snapshot {name: enc} of all bound variables just before ``seq``."""
        out = {}
        for name, t in self._build(fid).items():
            i = bisect_left(t.seqs, seq) - 1
            if i >= 0 and t.values[i] is not None:
                out[name] = t.values[i]
        return out

    def locals_after(self, fid: int, seq: int) -> dict[str, Enc]:
        """Snapshot of all bound variables just after ``seq``."""
        out = {}
        for name, t in self._build(fid).items():
            i = bisect_right(t.seqs, seq) - 1
            if i >= 0 and t.values[i] is not None:
                out[name] = t.values[i]
        return out

    def is_param(self, fid: int, name: str) -> bool:
        """True if ``name`` was bound at frame entry (Call.args)."""
        fr = self.trace.frames.get(fid)
        return bool(fr is not None and name in fr.call.args)


__all__ = ["VarIndex", "Call", "Step"]
