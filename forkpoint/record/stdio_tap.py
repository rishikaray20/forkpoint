"""Tee for sys.stdout / sys.stderr that reports every write to the recorder.

``TeeStream(orig, stream_id, emit, gate, on_flush)`` writes to ``orig``
first, then calls ``emit(stream_id, text)`` where stream_id is "1" (stdout)
or "2" (stderr). Writes made while ``gate()`` is True are swallowed (not
written, not emitted). ``flush()`` flushes ``orig`` and then calls
``on_flush()`` (the recorder flushes its trace buffer, so a trace survives a
following ``os._exit``). The recorder's emit produces ``["O", fid,
stream_id, text]`` events. Errors in ``emit``/``on_flush`` are swallowed.

To stay as invisible as possible to the program:

* TeeStream subclasses ``io.TextIOBase`` (``isinstance(sys.stdout,
  io.TextIOBase)`` stays True) and every other attribute (encoding, errors,
  buffer, fileno, isatty, reconfigure, closed, ...) is delegated to ``orig``;
* the per-stream class carries the original class's ``__name__`` /
  ``__qualname__`` / ``__module__`` (``type(sys.stdout).__name__`` is still
  'TextIOWrapper'), but ``type(sys.stdout) is io.TextIOWrapper`` is False;
* when ``sys.__stdout__`` / ``sys.__stderr__`` is the stream being wrapped it
  is replaced too, so ``sys.stdout is sys.__stdout__`` keeps its value (and
  code that "restores" ``sys.__stdout__`` stays recorded).

``sys.stdout.buffer`` is a ``TeeBuffer`` around the original buffer: bytes
written to it (directly, or through a ``TextIOWrapper`` the program builds
on it, e.g. ``io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")``) are
decoded incrementally with the stream's encoding (errors="replace") and
emitted like text writes. Its ``raw`` / ``detach`` / other attributes are
the original buffer's.

``os.write`` is wrapped too: bytes written to fd 1 / fd 2 (``os.write(1,
b"...")``, ``os.write(sys.stdout.fileno(), ...)``) are decoded like buffer
writes (one incremental decoder per fd) and emitted as stream "1" / "2". The
Python stream objects never call ``os.write`` (their I/O is in C), so nothing
is counted twice. ``os._exit`` is wrapped when ``install`` gets ``on_exit``:
``on_exit(status)`` runs first (the recorder writes its buffer and footer),
then the real ``os._exit``.

``open`` is wrapped too (``_wrap_open``): a stream opened on fd 1 / fd 2 for
writing (``open(sys.stdout.fileno(), "w", closefd=False)``, ``os.fdopen(1,
"w")``) writes through a TeeBuffer. ``TeeStream.detach()`` returns the
TeeBuffer, so ``io.TextIOWrapper(sys.stdout.detach(), encoding="utf-8")``
stays recorded.

Limitations: writes that bypass both (C extensions or child processes
writing to the fd, ``nt.write`` / ``posix.write`` called directly) are not
seen.
"""

from __future__ import annotations

import io
import os
import sys


class TeeStream(io.TextIOBase):
    def __init__(self, orig, stream_id: str, emit, gate=None, on_flush=None) -> None:
        object.__setattr__(self, "_orig", orig)
        object.__setattr__(self, "_sid", stream_id)
        object.__setattr__(self, "_emit", emit)
        object.__setattr__(self, "_gate", gate)
        object.__setattr__(self, "_on_flush", on_flush)

    def write(self, s):
        gate = self._gate
        if gate is not None:
            try:
                if gate():  # write caused by the recorder itself (user __repr__ during fingerprinting)
                    return len(s) if isinstance(s, str) else 0
            except Exception:
                pass
        n = self._orig.write(s)
        if isinstance(s, str) and s:
            try:
                self._emit(self._sid, s)
            except Exception:
                pass
        return n

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        r = self._orig.flush()
        cb = self._on_flush
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        return r

    # explicit delegation of everything io.TextIOBase defines itself
    def isatty(self):
        return self._orig.isatty()

    def fileno(self):
        return self._orig.fileno()

    def readable(self):
        return self._orig.readable()

    def writable(self):
        return self._orig.writable()

    def seekable(self):
        return self._orig.seekable()

    def read(self, *a):
        return self._orig.read(*a)

    def readline(self, *a):
        return self._orig.readline(*a)

    def readlines(self, *a):
        return self._orig.readlines(*a)

    def seek(self, *a):
        return self._orig.seek(*a)

    def tell(self):
        return self._orig.tell()

    def truncate(self, *a):
        return self._orig.truncate(*a)

    def detach(self):
        # the common "re-wrap stdout" idiom (``io.TextIOWrapper(sys.stdout.detach(),
        # encoding="utf-8")``) gets the tee'd buffer, so its writes stay recorded
        tb = self.buffer
        self._orig.detach()
        return tb

    def close(self):
        return self._orig.close()

    def __del__(self):  # never close the wrapped stream on garbage collection
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __iter__(self):
        return iter(self._orig)

    def __next__(self):
        return next(self._orig)

    @property
    def closed(self):
        return self._orig.closed

    @property
    def encoding(self):
        return self._orig.encoding

    @property
    def errors(self):
        return self._orig.errors

    @property
    def newlines(self):
        return self._orig.newlines

    @property
    def buffer(self):
        orig = self._orig
        b = orig.buffer
        tb = _buffers.get(self._sid)
        if tb is None or tb._orig is not b:
            tb = TeeBuffer(b, self._sid, self._emit, self._gate, self._on_flush,
                           getattr(orig, "encoding", None) or "utf-8")
            _buffers[self._sid] = tb
        return tb

    def __getattr__(self, name):
        return getattr(self._orig, name)

    def __setattr__(self, name, value):
        setattr(self._orig, name, value)

    def __repr__(self):
        return repr(self._orig)


class TeeBuffer(io.BufferedIOBase):
    """Byte-level tee of a stream's ``buffer`` (see the module docstring)."""

    def __init__(self, orig, stream_id: str, emit, gate, on_flush, encoding: str) -> None:
        object.__setattr__(self, "_orig", orig)
        object.__setattr__(self, "_sid", stream_id)
        object.__setattr__(self, "_emit", emit)
        object.__setattr__(self, "_gate", gate)
        object.__setattr__(self, "_on_flush", on_flush)
        object.__setattr__(self, "_enc", encoding)
        object.__setattr__(self, "_dec", None)

    def _decode(self, b: bytes) -> str:
        """UTF-8 (strict) until a chunk is not UTF-8, then the stream's
        encoding with errors="replace"; Windows \r\n -> \n like a text write."""
        import codecs

        dec = self._dec
        if dec is None:
            dec = codecs.getincrementaldecoder("utf-8")()
            object.__setattr__(self, "_dec", dec)
        try:
            text = dec.decode(b)
        except UnicodeDecodeError:
            try:
                dec = codecs.getincrementaldecoder(self._enc)(errors="replace")
            except LookupError:
                dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            object.__setattr__(self, "_dec", dec)
            text = dec.decode(b)
        if _CRLF and "\r\n" in text:
            text = text.replace("\r\n", "\n")
        return text

    def write(self, b):
        gate = self._gate
        if gate is not None:
            try:
                if gate():
                    return len(b)
            except Exception:
                pass
        n = self._orig.write(b)
        if b:
            try:
                text = self._decode(bytes(b))
                if text:
                    self._emit(self._sid, text)
            except Exception:
                pass
        return n

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        r = self._orig.flush()
        cb = self._on_flush
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        return r

    def readable(self):
        return self._orig.readable()

    def writable(self):
        return self._orig.writable()

    def seekable(self):
        return self._orig.seekable()

    def isatty(self):
        return self._orig.isatty()

    def fileno(self):
        return self._orig.fileno()

    def read(self, *a):
        return self._orig.read(*a)

    def read1(self, *a):
        return self._orig.read1(*a)

    def readinto(self, b):
        return self._orig.readinto(b)

    def readline(self, *a):
        return self._orig.readline(*a)

    def seek(self, *a):
        return self._orig.seek(*a)

    def tell(self):
        return self._orig.tell()

    def truncate(self, *a):
        return self._orig.truncate(*a)

    def detach(self):
        return self._orig.detach()

    def close(self):
        return self._orig.close()

    def __del__(self):  # never close the wrapped buffer on garbage collection
        pass

    @property
    def closed(self):
        return self._orig.closed

    @property
    def raw(self):
        return self._orig.raw

    def __getattr__(self, name):
        return getattr(self._orig, name)

    def __setattr__(self, name, value):
        setattr(self._orig, name, value)

    def __repr__(self):
        return repr(self._orig)


class _FdDecoder:
    """Incremental bytes -> text for os.write to fd 1/2 (same rules as
    TeeBuffer._decode)."""

    def __init__(self, encoding: str) -> None:
        self._enc = encoding
        self._dec = None

    def decode(self, b: bytes) -> str:
        import codecs

        dec = self._dec
        if dec is None:
            dec = self._dec = codecs.getincrementaldecoder("utf-8")()
        try:
            text = dec.decode(b)
        except UnicodeDecodeError:
            try:
                dec = codecs.getincrementaldecoder(self._enc)(errors="replace")
            except LookupError:
                dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            self._dec = dec
            text = dec.decode(b)
        if _CRLF and "\r\n" in text:
            text = text.replace("\r\n", "\n")
        return text


def _wrap_open(emit, gate, on_flush) -> None:
    """Wrap ``open`` (``builtins.open`` and ``io.open``, which ``os.fdopen``
    uses): opening file descriptor 1 or 2 for writing (``open(sys.stdout.
    fileno(), "w", encoding="utf-8", closefd=False)``) returns a stream whose
    bytes pass through a TeeBuffer, so they are recorded as stream "1" / "2".
    Everything else is the original ``open``."""
    if "open" in _installed:
        return
    import builtins

    orig_open = builtins.open
    io_open = io.open

    def open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True,
             opener=None):
        if (type(file) is not int or (file != 1 and file != 2) or type(mode) is not str
                or not any(c in mode for c in "wa+x") or opener is not None):
            return orig_open(file, mode, buffering, encoding, errors, newline, closefd, opener)
        sid = "1" if file == 1 else "2"
        stream = sys.__stdout__ if file == 1 else sys.__stderr__
        enc = getattr(stream, "encoding", None) or "utf-8"
        if "b" in mode:
            f = orig_open(file, mode, buffering, encoding, errors, newline, closefd, opener)
            return TeeBuffer(f, sid, emit, gate, on_flush, enc)
        if buffering == 0:  # invalid for text: the original raises the usual error
            return orig_open(file, mode, buffering, encoding, errors, newline, closefd, opener)
        # validate the text arguments exactly as open() does, then rebuild the text layer
        # on a tee'd binary stream
        probe = orig_open(file, mode, buffering, encoding, errors, newline, False, opener)
        try:
            line_buffering = probe.line_buffering
            enc_text = probe.encoding
            errors_text = probe.errors
        finally:
            probe.close()
        bmode = mode.replace("t", "") + "b"
        raw = orig_open(file, bmode, -1 if buffering == 1 else buffering, None, None, None, closefd, opener)
        return io.TextIOWrapper(TeeBuffer(raw, sid, emit, gate, on_flush, enc_text or enc), enc_text,
                                errors_text, newline, line_buffering)

    for a in ("__name__", "__qualname__", "__doc__", "__module__"):
        try:
            setattr(open, a, getattr(orig_open, a))
        except Exception:
            pass
    builtins.open = open
    if io.open is io_open:
        io.open = open
    _installed["open"] = (open, orig_open, io_open)


def _wrap_os(emit, gate, on_exit) -> None:
    """Install the os.write (fd 1/2) tap and the os._exit hook (see the module
    docstring); the originals are kept in ``_installed["os"]``."""
    if "os" in _installed:
        return
    orig_write = os.write
    orig_exit = os._exit
    decs: dict = {}

    def write(fd, data, /):
        if fd != 1 and fd != 2:
            return orig_write(fd, data)
        if gate is not None:
            try:
                if gate():  # a user __repr__ run by the recorder: swallowed like stream writes
                    return len(data)
            except Exception:
                pass
        n = orig_write(fd, data)
        try:
            dec = decs.get(fd)
            if dec is None:
                stream = sys.__stdout__ if fd == 1 else sys.__stderr__
                enc = getattr(stream, "encoding", None) or "utf-8"
                dec = decs[fd] = _FdDecoder(enc)
            text = dec.decode(bytes(memoryview(data)[:n]))
            if text:
                emit("1" if fd == 1 else "2", text)
        except Exception:
            pass
        return n

    def _exit(status, /):
        if on_exit is not None:
            try:
                on_exit(status)
            except BaseException:  # noqa: BLE001 - the process must still exit
                pass
        orig_exit(status)

    for f, o in ((write, orig_write), (_exit, orig_exit)):
        for a in ("__name__", "__qualname__", "__doc__", "__module__"):
            try:
                setattr(f, a, getattr(o, a))
            except Exception:
                pass
    os.write = write
    if on_exit is not None:
        os._exit = _exit
    _installed["os"] = (write, orig_write, _exit if on_exit is not None else None, orig_exit)


_classes: dict = {}
_installed: dict = {}
_buffers: dict = {}  # stream id -> TeeBuffer (one per original buffer)
_CRLF = sys.platform == "win32"


def _tee_class(orig) -> type:
    t = type(orig)
    cls = _classes.get(t)
    if cls is None:
        cls = type(t.__name__, (TeeStream,), {"__qualname__": getattr(t, "__qualname__", t.__name__),
                                               "__module__": getattr(t, "__module__", "io")})
        _classes[t] = cls
    return cls


def install(emit, gate=None, on_flush=None, on_exit=None) -> None:
    """Wrap sys.stdout and sys.stderr (when not None) and ``os.write`` for
    fds 1/2; with ``on_exit`` also ``os._exit``. Idempotent.
    ``gate()`` returning True swallows the write entirely (used while the
    recorder is running user ``__repr__`` code: such output is a side effect
    of recording, not of the program). ``on_flush()`` runs after every
    stream flush; ``on_exit(status)`` before ``os._exit`` ends the process."""
    _wrap_os(emit, gate, on_exit)
    _wrap_open(emit, gate, on_flush)
    for attr, sid in (("stdout", "1"), ("stderr", "2")):
        orig = getattr(sys, attr, None)
        if orig is None or isinstance(orig, TeeStream):
            continue
        tee = _tee_class(orig)(orig, sid, emit, gate, on_flush)
        dunder = f"__{attr}__"
        replaced_dunder = getattr(sys, dunder, None) is orig
        setattr(sys, attr, tee)
        if replaced_dunder:
            setattr(sys, dunder, tee)
        _installed[attr] = (tee, orig, replaced_dunder)


def uninstall() -> None:
    """Restore the original streams (and os.write / os._exit) if our
    wrappers are still installed."""
    opened = _installed.pop("open", None)
    if opened is not None:
        import builtins

        mine, orig_open, io_open = opened
        if builtins.open is mine:
            builtins.open = orig_open
        if io.open is mine:
            io.open = io_open
    wrapped = _installed.pop("os", None)
    if wrapped is not None:
        write, orig_write, exit_, orig_exit = wrapped
        if os.write is write:
            os.write = orig_write
        if exit_ is not None and os._exit is exit_:
            os._exit = orig_exit
    for attr, (tee, orig, replaced_dunder) in [(k, v) for k, v in _installed.items() if k in ("stdout", "stderr")]:
        if getattr(sys, attr, None) is tee:
            setattr(sys, attr, orig)
        dunder = f"__{attr}__"
        if replaced_dunder and getattr(sys, dunder, None) is tee:
            setattr(sys, dunder, orig)
        _installed.pop(attr, None)
