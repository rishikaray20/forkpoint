"""In-memory model of one recorded process (.fptrace), produced by reader.py.

Vocabulary
----------
seq      0-based index of an *event line* in the file (object lines such as
         code records and the footer have no seq). ``trace.events[seq]`` is
         the event with that seq.
fid      frame id, unique per process, 1-based. 0 means "no frame".
cid      code id (index into ``trace.codes``).
enc      a value encoding (record/fingerprint.py): either a ``str`` (full repr
         of a short scalar) or a 3-list ``[display, hash12, typetag]``.
         ``None`` is never an enc; in deltas ``None`` means "deleted".
step     one LINE event (``Step``). "Steps" in counts/footers are LINE events.

Delta semantics (SPEC 3.2): the delta recorded on an event is the effect of
the previous step of the same frame. The reader *re-attributes* it so that
``Step.delta`` holds the effects OF that step (what changed because the step
ran), ``Call.args`` holds the initial locals (parameters) plus anything that
changed before the frame's first step.
"""

from __future__ import annotations

import os
import tokenize
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import ClassVar, Union

Enc = Union[str, list]
Delta = dict  # dict[str, Enc | None]

#: Shared empty delta / extras. NEVER mutate these; replace instead.
EMPTY_DELTA: dict = {}
EMPTY_LIST: list = []


# ------------------------------------------------------------------ enc helpers
def enc_display(enc: Enc | None) -> str:
    """Human display string of an enc ('<unbound>' for None)."""
    if enc is None:
        return "<unbound>"
    if isinstance(enc, str):
        return enc
    return str(enc[0]) if enc else ""


def enc_hash(enc: Enc | None) -> str | None:
    """hash12 of a list enc, None for plain-string encs."""
    if isinstance(enc, list) and len(enc) >= 2:
        return enc[1]
    return None


def enc_type(enc: Enc | None) -> str | None:
    """typetag of a list enc; for string encs a best-effort guess
    ('str', 'bytes', 'int', 'float', 'bool', 'NoneType', 'complex') from the repr."""
    if enc is None:
        return None
    if isinstance(enc, list):
        return enc[2] if len(enc) >= 3 else None
    s = enc
    if s in ("True", "False"):
        return "bool"
    if s == "None":
        return "NoneType"
    if s[:1] in ("'", '"'):
        return "str"
    if s[:2] in ("b'", 'b"'):
        return "bytes"
    if s.endswith("j"):
        return "complex"
    try:
        int(s)
        return "int"
    except ValueError:
        pass
    try:
        float(s)
        return "float"
    except ValueError:
        return None


def enc_identical(a: Enc | None, b: Enc | None) -> bool:
    """Exact (un-normalized) equality: same hash if both hashed, else same display."""
    if a is None or b is None:
        return a is b
    ha, hb = enc_hash(a), enc_hash(b)
    if ha is not None and hb is not None:
        return ha == hb
    return enc_display(a) == enc_display(b)


#: Execution indexes stay bounded for deep stacks (``Trace.frame_ei``): a run
#: of >= EI_RUN identical consecutive segments (plain recursion) is written
#: once as ``seg×n``; a stack of more than EI_HEAD + EI_TAIL + 1 such runs keeps
#: the first EI_HEAD and last EI_TAIL runs around one ``…(N frames)…`` segment.
EI_RUN = 3
EI_HEAD = 3
EI_TAIL = 8


def _run_seg(label: str, n: int) -> str:
    return f"{label}×{n}" if n >= EI_RUN else ">".join([label] * n)


def _compress_segs(segs: list) -> str:
    """RLE + elision of a full segment list (reference for the cached path)."""
    runs: list = []  # [label, count]
    for s in segs:
        if runs and runs[-1][0] == s:
            runs[-1][1] += 1
        else:
            runs.append([s, 1])
    if len(runs) > EI_HEAD + EI_TAIL + 1:
        hidden = sum(n for _s, n in runs[EI_HEAD:-EI_TAIL])
        parts = [_run_seg(s, n) for s, n in runs[:EI_HEAD]] + [f"…({hidden} frames)…"] + \
                [_run_seg(s, n) for s, n in runs[-EI_TAIL:]]
    else:
        parts = [_run_seg(s, n) for s, n in runs]
    return ">".join(parts)


# ------------------------------------------------------------------ records
@dataclass(slots=True)
class CodeInfo:
    """A code object record ``{"k":"code",...}``."""

    id: int
    file: str  # root-relative, '/' separators (absolute '/' path if outside root)
    qual: str  # co_qualname, e.g. 'Cache.get', '<module>', 'f.<locals>.g'
    first: int  # co_firstlineno
    last: int  # max line number in the code object
    name: str = ""  # co_name
    abs: str | None = None  # absolute path at record time ('/' separators)


UNKNOWN_CODE = CodeInfo(id=-1, file="?", qual="?", first=0, last=0, name="?")


@dataclass(slots=True, eq=False)
class Event:
    """Base class. ``line`` meaning depends on the kind (see subclasses)."""

    seq: int
    fid: int
    line: int
    kind: ClassVar[str] = "?"


@dataclass(slots=True, eq=False)
class Step(Event):
    """LINE event: line ``line`` of frame ``fid`` is about to execute.

    delta  effects of executing this step (back-attributed); EMPTY_DELTA if none.
    extras non-step events of the same frame that happened after this step and
           before the frame's next step, in seq order (Raise, Handled, Unwind,
           Return, Yield, Resume, Output). Child Calls are NOT in extras.
    """

    delta: dict = field(default_factory=dict)
    extras: list = field(default_factory=list)
    kind: ClassVar[str] = "L"


@dataclass(slots=True, eq=False)
class Call(Event):
    """CALL (frame start). ``fid`` is the NEW (child) frame; ``line`` is the
    call-site line in the parent (0 for root frames).

    parent  parent fid (0 for root frames)
    cid     code id of the callee
    args    initial locals (parameters) + pre-first-step changes, name -> enc
    via_lib True when the nearest user ancestor is not the immediate caller
            (the call went through library code, e.g. sorted(key=...))
    """

    parent: int = 0
    cid: int = 0
    args: dict = field(default_factory=dict)
    via_lib: bool = False
    kind: ClassVar[str] = "C"


@dataclass(slots=True, eq=False)
class Return(Event):
    """PY_RETURN of frame ``fid`` at ``line``; ``value`` is the return enc."""

    value: Enc = "None"
    kind: ClassVar[str] = "R"


@dataclass(slots=True, eq=False)
class Raise(Event):
    """RAISE in (or propagation into) frame ``fid`` at ``line``."""

    exc_type: str = ""
    msg: str = ""
    kind: ClassVar[str] = "X"


@dataclass(slots=True, eq=False)
class Handled(Event):
    """EXCEPTION_HANDLED in frame ``fid`` at ``line``."""

    kind: ClassVar[str] = "H"


@dataclass(slots=True, eq=False)
class Unwind(Event):
    """PY_UNWIND: frame ``fid`` exits via exception at ``line``."""

    kind: ClassVar[str] = "U"


@dataclass(slots=True, eq=False)
class Yield(Event):
    """PY_YIELD of generator/coroutine frame ``fid`` at ``line``."""

    value: Enc = "None"
    kind: ClassVar[str] = "Y"


@dataclass(slots=True, eq=False)
class Resume(Event):
    """PY_RESUME (or PY_THROW) of a suspended frame ``fid`` at ``line``."""

    kind: ClassVar[str] = "Z"


@dataclass(slots=True, eq=False)
class Output(Event):
    """A write to stdout ('1') or stderr ('2'). ``line`` is the line of the
    attributed step (0 if none).

    step    seq of the attributed step (latest step of frame ``fid`` at write
            time) or None
    offset  character offset of ``text`` in the concatenated stream text
            (trace.stdout / trace.stderr)
    """

    stream: str = "1"
    text: str = ""
    step: int | None = None
    offset: int = 0
    kind: ClassVar[str] = "O"


@dataclass(slots=True, eq=False)
class ThreadSwitch(Event):
    """``["T", tid]``: following events belong to thread ordinal ``tid``
    (threads=all only). fid is 0 and line is the thread ordinal."""

    kind: ClassVar[str] = "T"


Item = Union[Step, Call]


@dataclass(slots=True, eq=False)
class Frame:
    """One execution of one code object.

    items     this frame's Steps and its CHILD Calls interleaved, in seq order
              (the item sequence used by align/regions.py)
    events    every event whose fid is this frame (Steps, Return, Raise,
              Handled, Unwind, Yield, Resume, Output), in seq order; NOT the
              child Calls. ``call`` is not included either.
    children  child fids in call order
    end       the Return or Unwind that ended the frame (None if still running
              when the trace ended)
    ordinal   1-based count of calls from the same parent frame with the same
              (code id, call-site line), used for execution indexes
              (``qual@line#ordinal``)
    thread    thread ordinal (0 = main)
    vars_capped  True when the recorder hit max_vars in this frame (a
              ``{"k":"cap"}`` record): names beyond the cap were never
              recorded, so this frame's locals are incomplete
    """

    fid: int
    parent: int
    code: CodeInfo
    call: Call
    depth: int = 0
    ordinal: int = 1
    thread: int = 0
    items: list = field(default_factory=list)
    events: list = field(default_factory=list)
    children: list = field(default_factory=list)
    end: Event | None = None
    vars_capped: bool = False

    @property
    def steps(self) -> list:
        return [e for e in self.items if isinstance(e, Step)]

    @property
    def first_seq(self) -> int:
        return self.call.seq

    @property
    def last_seq(self) -> int:
        if self.end is not None:
            return self.end.seq
        if self.events:
            return self.events[-1].seq
        return self.call.seq


@dataclass(eq=False)
class Trace:
    """A fully loaded .fptrace.

    header    the ``hdr`` object (keys: fp, py, argv, orig_argv, exe, cwd,
              root, pid, ppid, ordinal, env, t0, opts, tool, threads, platform)
    footer    the ``end`` object or None when the file is truncated
    complete  True iff the footer was read
    events    all events, ``events[i].seq == i``
    steps     all Steps in seq order (``step_seqs`` holds their seqs, sorted)
    frames    fid -> Frame
    roots     fids of frames with parent 0, in order
    outputs   all Output events in order
    stdout / stderr  concatenated output text per stream
    errors    reader warnings (e.g. "truncated line at EOF")
    """

    path: str = ""
    header: dict = field(default_factory=dict)
    footer: dict | None = None
    complete: bool = False
    codes: dict = field(default_factory=dict)
    frames: dict = field(default_factory=dict)
    roots: list = field(default_factory=list)
    events: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    step_seqs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    errors: list = field(default_factory=list)
    source_root: str | None = None  # overrides header root for source lookup
    _src_cache: dict = field(default_factory=dict, repr=False)
    _ei_cache: dict = field(default_factory=dict, repr=False)  # fid -> ei (no loop suffixes)
    _ei_meta: dict = field(default_factory=dict, repr=False)  # fid -> (label, run_len, run_parent, nruns)
    _ei_head: dict = field(default_factory=dict, repr=False)  # fid -> first EI_HEAD runs

    # ----------------------------------------------------------- basics
    @property
    def root(self) -> str:
        return self.source_root or self.header.get("root") or self.header.get("cwd") or "."

    @property
    def exit_code(self) -> int | None:
        return None if self.footer is None else self.footer.get("exit")

    @property
    def truncated(self) -> bool:
        return bool(self.footer and self.footer.get("truncated"))

    @property
    def n_steps(self) -> int:
        return len(self.steps)

    @property
    def argv(self) -> list:
        return list(self.header.get("argv") or [])

    def event(self, seq: int) -> Event:
        return self.events[seq]

    def frame(self, fid: int) -> Frame:
        return self.frames[fid]

    def frame_of(self, seq: int) -> Frame | None:
        """Frame an event belongs to (for a Call: the NEW frame)."""
        return self.frames.get(self.events[seq].fid)

    def code_of(self, fid: int) -> CodeInfo:
        fr = self.frames.get(fid)
        return fr.code if fr is not None else UNKNOWN_CODE

    def file_line(self, seq: int) -> tuple[str, int]:
        """(file, line) of an event; for a Call the call-site in the parent."""
        ev = self.events[seq]
        if isinstance(ev, Call):
            parent = self.frames.get(ev.parent)
            return (parent.code.file if parent else "?", ev.line)
        return (self.code_of(ev.fid).file, ev.line)

    def step_at_or_before(self, seq: int) -> Step | None:
        """Latest Step with step.seq <= seq (any frame)."""
        i = bisect_right(self.step_seqs, seq) - 1
        return self.steps[i] if i >= 0 else None

    def step_index(self, seq: int) -> int:
        """Index into ``steps`` of the Step with this seq (ValueError if none)."""
        i = bisect_right(self.step_seqs, seq) - 1
        if i < 0 or self.step_seqs[i] != seq:
            raise ValueError(f"seq {seq} is not a step")
        return i

    def stack(self, fid: int) -> list:
        """Frames from the root down to ``fid`` (inclusive)."""
        out = []
        fr = self.frames.get(fid)
        while fr is not None:
            out.append(fr)
            fr = self.frames.get(fr.parent) if fr.parent else None
        out.reverse()
        return out

    def frame_label(self, fr: Frame) -> str:
        """One execution-index segment WITHOUT loop suffixes:
        root module frame -> 'main'; other module frames -> 'mod:<stem>';
        root non-module frames -> qual; others -> 'qual@callsite#ordinal'."""
        qual = fr.code.qual
        if qual == "<module>":
            if fr.parent == 0:
                return "main"
            stem = os.path.splitext(os.path.basename(fr.code.file))[0]
            qual = f"mod:{stem}"
        if fr.parent == 0:
            return qual
        return f"{qual}@{fr.call.line}#{fr.ordinal}"

    def frame_ei(self, fid: int, loops: dict | None = None) -> str:
        """Execution index string for a frame: segments joined by '>'.
        ``loops`` optionally maps fid -> list of (header_line, iteration)
        appended as ``[h:i]`` suffixes to that frame's segment.

        Deep stacks stay bounded in length (otherwise a deep recursion makes
        the indexes, and every report holding them, quadratic in the depth):
        a run of ``EI_RUN`` or more identical consecutive segments is written
        ``seg×n`` (``main>f@7#1>f@6#1×4999``), and a stack of more than
        ``EI_HEAD + EI_TAIL + 1`` runs keeps its first ``EI_HEAD`` and last
        ``EI_TAIL`` runs around one ``…(N frames)…`` segment. A frame with
        its own loop suffixes is appended to its parent's index. Indexes are
        computed iteratively and cached per fid (amortized O(EI_TAIL))."""
        if loops:
            if any(k != fid for k in loops):  # suffixes on ancestors: exact, uncached
                segs = []
                for fr in self.stack(fid):
                    s = self.frame_label(fr)
                    if fr.fid in loops:
                        s += "".join(f"[{h}:{i}]" for h, i in loops[fr.fid])
                    segs.append(s)
                return _compress_segs(segs)
            fr = self.frames.get(fid)
            if fr is None:
                return ""
            own = self.frame_label(fr) + "".join(f"[{h}:{i}]" for h, i in loops[fid])
            if fr.parent and fr.parent in self.frames:
                return self.frame_ei(fr.parent) + ">" + own
            return own
        ei = self._ei_cache.get(fid)
        if ei is None:
            ei = self._ei_build(fid)
            self._ei_cache[fid] = ei
        return ei

    def _ei_info(self, fid: int):
        """(label, run_len, run_parent, nruns) of a frame, memoized
        iteratively: ``run_parent`` is the parent of the first frame of the
        run of identical labels ending at fid (0 at the root)."""
        meta = self._ei_meta
        m = meta.get(fid)
        if m is not None:
            return m
        chain = []
        f = fid
        while f and f not in meta:
            fr = self.frames.get(f)
            if fr is None:
                break
            chain.append(fr)
            f = fr.parent
        for fr in reversed(chain):
            lab = self.frame_label(fr)
            pm = meta.get(fr.parent) if fr.parent else None
            if pm is not None and pm[0] == lab:
                meta[fr.fid] = (lab, pm[1] + 1, pm[2], pm[3])
            else:
                meta[fr.fid] = (lab, 1, fr.parent if pm is not None else 0, (pm[3] if pm is not None else 0) + 1)
        return meta.get(fid)

    def _ei_head_of(self, fid: int) -> tuple:
        """(text, depth of its last frame) of the first EI_HEAD runs (all
        complete) above and including fid, for a frame with more than
        EI_HEAD runs (memoized per run end)."""
        heads = self._ei_head
        meta = self._ei_meta
        chain = []
        f = fid
        while f and f not in heads and meta[f][3] > EI_HEAD:
            chain.append(f)
            f = meta[f][2]
        if f in heads:
            h = heads[f]
        else:  # f ends run number EI_HEAD
            parts = []
            g = f
            while g:
                m = meta[g]
                parts.append(_run_seg(m[0], m[1]))
                g = m[2]
            parts.reverse()
            h = (">".join(parts), self.frames[f].depth)
            heads[f] = h
        for x in chain:
            heads[x] = h
        return h

    def _ei_build(self, fid: int) -> str:
        m = self._ei_info(fid)
        if m is None:
            return ""
        meta = self._ei_meta
        nruns = m[3]
        if nruns <= EI_HEAD + EI_TAIL + 1:
            parts = []
            f = fid
            while f:
                mm = meta[f]
                parts.append(_run_seg(mm[0], mm[1]))
                f = mm[2]
            parts.reverse()
            return ">".join(parts)
        tail = []
        f = fid
        for _ in range(EI_TAIL):
            mm = meta[f]
            tail.append(_run_seg(mm[0], mm[1]))
            f = mm[2]
        tail.reverse()
        # f is the deepest hidden frame; the hidden frames end where the head ends
        head, head_depth = self._ei_head_of(f)
        hidden = self.frames[f].depth - head_depth
        return f"{head}>…({hidden} frames)…>" + ">".join(tail)

    # ----------------------------------------------------------- sources
    def abs_path(self, file: str) -> str:
        """Absolute path of a trace file name under ``self.root``."""
        if os.path.isabs(file) or (len(file) > 1 and file[1] == ":"):
            return file
        return os.path.join(self.root, *file.split("/"))

    def source_text(self, file: str) -> str | None:
        """Source text of a trace file (read with tokenize.open, so PEP 263
        encodings and CRLF are handled; newlines normalized to '\\n').
        None if unreadable. Cached."""
        if file in self._src_cache:
            return self._src_cache[file]
        text = None
        if not file.startswith("<"):
            try:
                with tokenize.open(self.abs_path(file)) as fh:
                    text = fh.read()
            except (OSError, SyntaxError, UnicodeDecodeError, LookupError):
                text = None
        self._src_cache[file] = text
        return text

    def preload_sources(self, texts: dict) -> None:
        """Pin source texts ({file: text|None}) so ``source_text`` returns them
        instead of reading the disk (server / git mode after the worktrees
        are removed; texts with '\\r\\n' are normalized to '\\n')."""
        for f, t in texts.items():
            self._src_cache[f] = t.replace("\r\n", "\n") if isinstance(t, str) else None

    def source_lines(self, file: str) -> list:
        """Lines of the source (no line endings); [] if unreadable.
        ``lines[n-1]`` is line n."""
        t = self.source_text(file)
        return t.splitlines() if t is not None else []

    def source_line(self, file: str, line: int) -> str:
        lines = self.source_lines(file)
        return lines[line - 1] if 0 < line <= len(lines) else ""

    def files(self) -> list:
        """Distinct file names of all recorded code objects (sorted)."""
        return sorted({c.file for c in self.codes.values()})
