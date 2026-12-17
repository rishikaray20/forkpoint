"""Stream parser: .fptrace / .fptrace.gz -> Trace.

Tolerant by design:
* a missing footer (killed / crashed process) gives ``complete=False``;
* a partial last line or a truncated gzip stream stops parsing at the last
  good event (a warning is appended to ``trace.errors``);
* events for an unknown fid get a synthetic Frame with UNKNOWN_CODE;
* unknown event kinds are kept as plain ``Event`` objects (forward compat).

Delta back-attribution (SPEC 3.2): when an event carrying a delta (L, R, Y)
arrives for frame f, the delta is merged into the *previous Step of f* (or into
``f.call.args`` when f has no step yet). Non-step events of f (X/H/U/R/Y/Z/O)
are appended to the previous Step's ``extras``. Output events are attributed
to the latest Step of their frame.
"""

from __future__ import annotations

import gzip
import io
import json
import zlib
from typing import Iterator

from forkpoint.tracefile.model import (
    EMPTY_DELTA, EMPTY_LIST, UNKNOWN_CODE, Call, CodeInfo, Event, Frame, Handled,
    Output, Raise, Resume, Return, Step, ThreadSwitch, Trace, Unwind, Yield,
)

_loads = json.loads


def _open_text(path: str):
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace", newline="\n")
    return open(path, "r", encoding="utf-8", errors="replace", newline="\n")


def iter_records(path: str, errors: list | None = None) -> Iterator[dict | list]:
    """Yield parsed JSON records (dict for object lines, list for events) in
    file order. Stops quietly at a truncated/corrupt tail, appending a message
    to ``errors`` if given."""
    try:
        fh = _open_text(path)
    except OSError as e:
        if errors is not None:
            errors.append(f"cannot open: {e}")
        return
    with fh:
        lineno = 0
        while True:
            try:
                raw = fh.readline()
            except (EOFError, OSError, zlib.error) as e:
                if errors is not None:
                    errors.append(f"truncated stream after line {lineno}: {type(e).__name__}")
                return
            if not raw:
                return
            lineno += 1
            if not raw.endswith("\n"):
                # partial last line (writer killed mid-flush)
                try:
                    rec = _loads(raw)
                except ValueError:
                    if errors is not None:
                        errors.append(f"partial line {lineno} at EOF ignored")
                    return
                yield rec
                return
            s = raw.strip()
            if not s:
                continue
            try:
                rec = _loads(s)
            except ValueError:
                if errors is not None:
                    errors.append(f"corrupt line {lineno}; stopped reading")
                return
            yield rec


def read_header(path: str) -> dict | None:
    """Fast: return the header object (first line) or None."""
    for rec in iter_records(path):
        if isinstance(rec, dict) and rec.get("k") == "hdr":
            return rec
        return None
    return None


class _FState:
    __slots__ = ("frame", "last_step", "counts")

    def __init__(self, frame: Frame) -> None:
        self.frame = frame
        self.last_step: Step | None = None
        self.counts: dict = {}


def _merge_into(target, d: dict) -> None:
    if not d:
        return
    if isinstance(target, Step):
        if target.delta is EMPTY_DELTA:
            target.delta = d
        else:
            target.delta = {**target.delta, **d}
    else:  # Call
        if not target.args:
            target.args = d
        else:
            target.args = {**target.args, **d}


def _extra(st: _FState, ev: Event) -> None:
    s = st.last_step
    if s is None:
        return
    if s.extras is EMPTY_LIST:
        s.extras = [ev]
    else:
        s.extras.append(ev)


def load_records(records, path: str = "") -> Trace:
    """Build a Trace from an iterable of parsed records (dicts/lists)."""
    t = Trace(path=path)
    states: dict[int, _FState] = {}
    events = t.events
    steps = t.steps
    step_seqs = t.step_seqs
    out_len = {"1": 0, "2": 0}
    out_parts: dict[str, list] = {"1": [], "2": []}
    thread = 0
    root_counts: dict = {}

    def state_for(fid: int) -> _FState:
        st = states.get(fid)
        if st is None:  # event for a frame whose Call we never saw
            call = Call(seq=-1, fid=fid, line=0, parent=0, cid=-1, args={})
            fr = Frame(fid=fid, parent=0, code=UNKNOWN_CODE, call=call, thread=thread)
            t.frames[fid] = fr
            t.roots.append(fid)
            st = states[fid] = _FState(fr)
        return st

    for rec in records:
        if isinstance(rec, dict):
            k = rec.get("k")
            if k == "hdr":
                t.header = rec
            elif k == "code":
                c = CodeInfo(
                    id=rec.get("id", -1), file=rec.get("file", "?"), qual=rec.get("qual", "?"),
                    first=rec.get("first", 0), last=rec.get("last", 0),
                    name=rec.get("name", ""), abs=rec.get("abs"),
                )
                t.codes[c.id] = c
            elif k == "end":
                t.footer = rec
                t.complete = True
            elif k == "cap":
                fr = t.frames.get(rec.get("fid"))
                if fr is not None:
                    fr.vars_capped = True
            continue
        if not isinstance(rec, list) or not rec:
            continue
        seq = len(events)
        kind = rec[0]
        try:
            if kind == "L":
                fid = rec[1]
                st = state_for(fid)
                prev = st.last_step
                d = rec[3] if len(rec) > 3 else None
                if d:
                    _merge_into(prev if prev is not None else st.frame.call, d)
                ev = Step(seq=seq, fid=fid, line=rec[2], delta=EMPTY_DELTA, extras=EMPTY_LIST)
                st.last_step = ev
                st.frame.items.append(ev)
                st.frame.events.append(ev)
                steps.append(ev)
                step_seqs.append(seq)
            elif kind == "C":
                fid, parent, cid, line = rec[1], rec[2], rec[3], rec[4]
                args = rec[5] if len(rec) > 5 and rec[5] else {}
                via = len(rec) > 6 and rec[6] == "lib"
                ev = Call(seq=seq, fid=fid, line=line, parent=parent, cid=cid, args=args, via_lib=via)
                code = t.codes.get(cid, UNKNOWN_CODE)
                pst = states.get(parent) if parent else None
                if pst is not None:
                    key = (cid, line)
                    n = pst.counts.get(key, 0) + 1
                    pst.counts[key] = n
                    depth = pst.frame.depth + 1
                else:
                    key = (cid, line)
                    n = root_counts.get(key, 0) + 1
                    root_counts[key] = n
                    depth = 0
                fr = Frame(fid=fid, parent=parent if pst is not None else 0, code=code, call=ev,
                           depth=depth, ordinal=n, thread=thread)
                t.frames[fid] = fr
                states[fid] = _FState(fr)
                if pst is not None:
                    pst.frame.items.append(ev)
                    pst.frame.children.append(fid)
                else:
                    t.roots.append(fid)
            elif kind == "R" or kind == "Y":
                fid = rec[1]
                st = state_for(fid)
                d = rec[4] if len(rec) > 4 else None
                if d:
                    _merge_into(st.last_step if st.last_step is not None else st.frame.call, d)
                val = rec[3] if len(rec) > 3 else "None"
                if kind == "R":
                    ev = Return(seq=seq, fid=fid, line=rec[2], value=val)
                    st.frame.end = ev
                else:
                    ev = Yield(seq=seq, fid=fid, line=rec[2], value=val)
                st.frame.events.append(ev)
                _extra(st, ev)
            elif kind == "X":
                fid = rec[1]
                st = state_for(fid)
                ev = Raise(seq=seq, fid=fid, line=rec[2], exc_type=rec[3] if len(rec) > 3 else "",
                           msg=rec[4] if len(rec) > 4 else "")
                st.frame.events.append(ev)
                _extra(st, ev)
            elif kind in ("H", "U", "Z"):
                fid = rec[1]
                st = state_for(fid)
                cls = Handled if kind == "H" else Unwind if kind == "U" else Resume
                ev = cls(seq=seq, fid=fid, line=rec[2])
                if kind == "U":
                    st.frame.end = ev
                st.frame.events.append(ev)
                _extra(st, ev)
            elif kind == "O":
                fid, sid, text = rec[1], str(rec[2]), rec[3] if len(rec) > 3 else ""
                if sid not in out_len:
                    out_len[sid] = 0
                    out_parts[sid] = []
                st = states.get(fid) if fid else None
                step = st.last_step if st is not None else None
                ev = Output(seq=seq, fid=fid, line=step.line if step else 0, stream=sid, text=text,
                            step=step.seq if step else None, offset=out_len[sid])
                out_len[sid] += len(text)
                out_parts[sid].append(text)
                t.outputs.append(ev)
                if st is not None:
                    st.frame.events.append(ev)
                    _extra(st, ev)
            elif kind == "T":
                thread = rec[1]
                ev = ThreadSwitch(seq=seq, fid=0, line=thread)
            else:
                ev = Event(seq=seq, fid=rec[1] if len(rec) > 1 and isinstance(rec[1], int) else 0, line=0)
        except (IndexError, TypeError, KeyError) as e:
            t.errors.append(f"malformed event at seq {seq}: {type(e).__name__}")
            ev = Event(seq=seq, fid=0, line=0)
        events.append(ev)
    t.stdout = "".join(out_parts.get("1", []))
    t.stderr = "".join(out_parts.get("2", []))
    return t


def read_trace(path: str) -> Trace:
    """Parse a .fptrace or .fptrace.gz file (gzip detected by magic bytes)."""
    errors: list = []
    t = load_records(iter_records(path, errors), path=str(path))
    t.errors.extend(errors)
    if not t.complete and not any("truncated" in e or "partial" in e for e in t.errors):
        t.errors.append("no footer (process killed or still running)")
    return t
