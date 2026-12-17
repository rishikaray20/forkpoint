"""Buffered JSON-Lines writer for .fptrace files (format: docs/SPEC.md 4.1,
docs/INTERFACES.md "Trace file format").

* Line 1 is the header object ``{"k":"hdr",...}``.
* Object lines (``{"k":"code",...}``, ``{"k":"cap",...}``, the footer
  ``{"k":"end",...}``) do NOT consume a sequence number.
* Every array line is an event; its ``seq`` is its 0-based index among event
  lines (``TraceWriter.seq`` is the seq the *next* event will get).
* Output is ASCII-only JSON (``ensure_ascii=True`` semantics) so lone
  surrogates and any console encoding are safe.
* Lines are buffered and flushed when ``flush_every`` lines are pending, when
  at least ``flush_interval`` seconds (default 0.1) passed since the last
  flush (checked every 64 lines), on ``flush()`` (the recorder calls it when
  the program flushes stdout/stderr, so a trace stays close to the last
  observable point even after ``os._exit``) and on ``close()``. A killed
  process therefore leaves a valid prefix (possibly with a partial last line),
  which the reader tolerates (``complete=False``).
* gzip output (``path`` ending in ``.gz`` or ``gzip=True``) uses
  Z_SYNC_FLUSH on every flush so truncated files stay readable.

The child imports nothing heavy for this module: the C ``_json`` string
escaper is used directly (no ``json`` package) and ``gzip`` is imported only
for gzip output.

The writer never raises after construction: I/O errors disable it silently
(``self.failed`` is set).

A forked child (see ``Recorder._fork_child``) gets a *lazy* writer: ``opener``
is called on the first flush and returns ``(path, header)``; only then is the
file created, header first. A child that execs or dies before anything is
flushed leaves no file. ``abandon()`` drops a writer inherited across fork
without writing a byte.
"""

from __future__ import annotations

import os
from time import monotonic as _monotonic

try:  # C accelerated string escaper (ASCII output)
    from _json import encode_basestring_ascii as _esc  # type: ignore
except ImportError:  # pragma: no cover
    from json.encoder import py_encode_basestring_ascii as _esc  # type: ignore

_INF = float("inf")


def _float(v: float) -> str:
    if v != v:
        return "NaN"
    if v == _INF:
        return "Infinity"
    if v == -_INF:
        return "-Infinity"
    return float.__repr__(v)


def _dump_val(v) -> str:
    t = type(v)
    if t is str:
        return _esc(v)
    if t is int:
        return int.__repr__(v)
    if v is None:
        return "null"
    if t is list or t is tuple:
        return "[" + ",".join(_dump_val(x) for x in v) + "]"
    if t is dict:
        if not v:
            return "{}"
        return "{" + ",".join(_esc(k if type(k) is str else str(k)) + ":" + _dump_val(x) for k, x in v.items()) + "}"
    if t is bool:
        return "true" if v else "false"
    if t is float:
        return _float(v)
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return int.__repr__(v)
    if isinstance(v, str):
        return _esc(str(v))
    return _esc(repr(v))


def dumps(obj) -> str:
    """Compact ASCII JSON for the value shapes the recorder writes (dict,
    list, str, int, float, bool, None; anything else via repr)."""
    return _dump_val(obj)


def dump_event(arr: list) -> str:
    """Fast JSON serialization of an event array (same output as
    json.dumps(arr, ensure_ascii=True, separators=(',', ':')) for the value
    shapes the recorder emits)."""
    return "[" + ",".join(_dump_val(x) for x in arr) + "]"


class TraceWriter:
    def __init__(self, path: str, *, gzip: bool | None = None, flush_every: int = 2048,
                 flush_interval: float = 0.1, opener=None) -> None:
        self.path = path
        if gzip is None:
            gzip = bool(path) and path.endswith(".gz")
        self.gzip = gzip
        self._opener = opener  # lazy: () -> (path, header dict), called on the first flush
        self._f = None if opener is not None else self._open(path)
        self._buf: list[str] = []
        self._flush_every = flush_every
        self._interval = flush_interval
        self._last_flush = _monotonic()
        self.seq = 0
        self.closed = False
        self.failed: str | None = None

    def _open(self, path: str):
        if self.gzip:
            import gzip as _gzip

            return _gzip.open(path, "wb", compresslevel=1)
        return open(path, "wb")

    def abandon(self) -> None:
        """Forked child: give up this writer (inherited from the parent, which
        owns the file and the buffered lines) without writing a byte. The
        inherited descriptor is pointed at the null device first, so not even
        a finalizer (a gzip trailer at shutdown) can reach the parent's file."""
        self._buf = []
        self.closed = True
        f = self._f
        if f is None:
            return
        try:
            fd = f.fileno()
            nul = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(nul, fd)
            finally:
                os.close(nul)
        except Exception:
            pass

    # -- raw lines ---------------------------------------------------------
    def _line(self, s: str) -> None:
        if self.closed:
            return
        buf = self._buf
        buf.append(s)
        n = len(buf)
        if n >= self._flush_every or (not n & 63 and _monotonic() - self._last_flush >= self._interval):
            self.flush()

    def header(self, obj: dict) -> None:
        obj = {"k": "hdr", **{k: v for k, v in obj.items() if k != "k"}}
        self._line(dumps(obj))
        if self._opener is None:
            self.flush()

    def obj(self, obj: dict) -> None:
        """Write a non-event object line (e.g. a code record)."""
        self._line(dumps(obj))

    def code(self, cid: int, file: str, qual: str, first: int, last: int, **extra) -> None:
        rec = {"k": "code", "id": cid, "file": file, "qual": qual, "first": first, "last": last}
        rec.update(extra)
        self._line(dumps(rec))

    def event(self, arr: list) -> int:
        """Write one event line; returns its seq."""
        s = self.seq
        self.seq += 1
        self._line(dump_event(arr))
        return s

    def line_event(self, fid: int, line: int, delta: dict) -> None:
        """Fast path for ``event(["L", fid, line, delta])``."""
        self.seq += 1
        if self.closed:
            return
        buf = self._buf
        buf.append(f'["L",{fid},{line},{_dump_val(delta) if delta else "{}"}]')
        n = len(buf)
        if n >= self._flush_every or (not n & 63 and _monotonic() - self._last_flush >= self._interval):
            self.flush()

    def flush(self) -> None:
        self._last_flush = _monotonic()
        if not self._buf or self.closed:
            return
        if self._f is None:
            try:
                path, hdr = self._opener()
                self.path = path
                self._f = self._open(path)
            except Exception as e:  # no ordinal, unwritable directory...
                self.failed = repr(e)
                self.closed = True
                self._buf.clear()
                return
            self._buf.insert(0, dumps({"k": "hdr", **{k: v for k, v in hdr.items() if k != "k"}}))
        data = ("\n".join(self._buf) + "\n").encode("ascii", "replace")
        self._buf.clear()
        try:
            self._f.write(data)
            self._f.flush()
        except Exception as e:  # disk full, closed handle at shutdown...
            self.failed = repr(e)
            self.closed = True

    def close(self, footer: dict | None = None) -> None:
        if self.closed:
            return
        if footer is not None:
            f = {"k": "end", **{k: v for k, v in footer.items() if k != "k"}}
            self._buf.append(dumps(f))
        self.flush()
        self.closed = True
        if self._f is None:
            return
        try:
            self._f.close()
        except Exception as e:
            self.failed = repr(e)
