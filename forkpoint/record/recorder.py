"""sys.monitoring recorder (PEP 669, Python >= 3.12). Runs inside the child.

Spike results (Python 3.14.3, Windows) that this implementation relies on:

* ``sys._getframe(1)`` inside a callback (plain function or bound method,
  invoked directly by the interpreter) IS the monitored frame
  (``f.f_code is code`` held for PY_START/LINE/PY_RETURN/PY_YIELD/PY_RESUME/
  RAISE/PY_UNWIND/EXCEPTION_HANDLED). We still verify ``f.f_code is code`` and
  fall back to walking ``f_back`` (equivalent to inspect.currentframe().f_back).
* ``frame.f_locals`` is a ``FrameLocalsProxy`` for function frames (3.13+);
  ``.items()`` gives current values including cell/free vars. For module (and
  class-body) frames it is the namespace dict itself.
* Generator frames keep the same ``id(frame)`` across PY_YIELD / PY_RESUME;
  PY_START fires only once per generator (first ``next``), later entries fire
  PY_RESUME. Closing/throwing fires PY_THROW then PY_UNWIND.
* RAISE fires once for the raising frame and again for every frame the
  exception propagates into (including library frames).
* Returning ``sys.monitoring.DISABLE`` from a RAISE callback silently disables
  RAISE delivery for later raises; therefore only PY_START ever returns DISABLE.
* EXCEPTION_HANDLED also fires for implicit cleanup handlers (``finally``,
  ``with`` exit, the cleanup around a bare ``raise``) that then RERAISE.
* LINE fires when the line number changes or on a backward jump to a
  *different* line. A loop written on ONE line (``for i in r: x += i``) or a
  one-line comprehension produces a single LINE event for all iterations;
  multi-line loops/comprehensions produce one LINE event per line per iteration.

Event emission (format in docs/INTERFACES.md, "Trace file format"):

``["C", fid, parent_fid, code_id, callsite_line, args_delta]`` (+ ``"lib"``)
``["L", fid, line, delta]``    ``["R", fid, line, ret_enc, delta]``
``["Y", fid, line, value_enc, delta]``  ``["Z", fid, line]``
``["X", fid, line, exc_type, msg]``  ``["H", fid, line]``  ``["U", fid, line]``
``["O", fid, "1"|"2", text]`` (consecutive writes of one frame to one stream
are coalesced into one event)  ``["T", thread_ordinal]`` (threads=all only)
Object line ``{"k":"cap","fid":fid,"max_vars":N}`` (no seq): the frame has
more data names than ``max_vars``; names beyond the cap are not recorded.

``delta`` maps variable name -> enc for names that are new or whose encoding
changed since the previous observation of that frame, and name -> null for
deleted names. A delta carried by an event is the effect of the *previous*
step of the same frame (the reader re-attributes it).

``H`` events are held back until the frame's next event: an H immediately
followed by a RERAISE of the same frame (implicit cleanup handler, ``except:
...; raise``) is dropped, because the exception was not handled after all.

Exit code (footer ``exit``): the excepthook was called -> 1; else the last
SystemExit that was raised / re-raised (RAISE, RERAISE or PY_UNWIND) and not
handled afterwards (``bool`` codes coerced to int, non-int codes -> 1); else
the ``__main__`` module frame unwound with an exception -> 1; else 0. These
exception events stay subscribed after ``--max-steps`` truncation, so the
exit code stays right in truncated traces. Optional footer ``uncaught``
(D48): the type name of the exception that ended the program with a
traceback (the excepthook's, else the one that unwound ``__main__``), so the
analysis can tell it from an exception that library code caught.

Threads: by default only the main thread is recorded. With threads=all each
thread has its own shadow stack (no shared "current thread" cache) and the
pair "emit ``T`` if the emitting thread changed + emit the event" is atomic
(one lock; no user code runs while it is held). With threads=main the
output of other threads (stdout/stderr writes, ``os.write(1/2)``) is still
recorded: queued by those threads and written by the main thread as ``O``
events of frame 0 (only the main thread ever writes the trace).

Exits and kills (D45): ``os._exit`` is wrapped (``stdio_tap``) so the buffer
and the footer are written first; the buffer is also flushed whenever a
thread's shadow stack becomes empty (a multiprocessing Pool worker between
tasks), so a process terminated from outside keeps its finished work.

Tool id: the first free of (3, 4, 5, DEBUGGER_ID) so a program that uses
the debugger slot itself (debugpy, pdb on 3.14 ...) keeps working; the id
used is in the header (``tool``).

The recorder never lets an exception escape into the target program: every
callback catches ``BaseException`` (except KeyboardInterrupt, which is the
user's Ctrl-C); errors are counted and reported in the footer.

Fixer round 6 (INTERFACES D50):

* Signals: ``signal.signal`` is wrapped so a Python-level handler that the
  interpreter runs while the main thread is inside a callback is QUEUED and
  run right after the callback returns (outside the re-entrancy guard, with
  the program's current frame), so its exception (``sys.exit(3)``, a user
  exception) reaches the program instead of being swallowed as a recorder
  error. ``signal.getsignal`` / the previous handler returned by
  ``signal.signal`` give back the user's own function.
* Recursion: the real limit is the program's limit + ``RECURSION_HEADROOM``
  (120) so the callbacks never run out of stack; ``sys.getrecursionlimit`` /
  ``setrecursionlimit`` show and take the program's value, and a call deeper
  than the program's limit is refused at PY_START with the RecursionError
  the program would have seen (same depth as without forkpoint).
* Output written while a thread is inside a callback (a ``__del__`` run by
  the cycle collector, a signal handler) is queued and written as frame-0
  ``O`` events at the next flush, not dropped; only the output of the
  recorder's own ``repr()`` calls of user objects is swallowed
  (``fingerprint.in_user_repr``).
* A user ``__repr__`` of an instance holding a lock that is held (by any
  thread, or an RLock owned elsewhere) is not called: the instance is shown
  as ``<Type field=... ...>`` (``fingerprint.repr_would_block``), so a
  ``__repr__`` that takes the program's lock cannot deadlock the recorder.
"""

import _thread
import atexit
import os
import sys
import time

# relative imports only: in the recorded program this package is loaded as
# ``_forkpoint_rec`` (boot/sitecustomize.py), never as ``forkpoint``
from . import stdio_tap
from .filters import CodeFilter
from .fingerprint import encode, encode_tracked, hash12, is_identity_stable, next_epoch, state_unchanged
from .fingerprint import enable_repr_cache, in_user_repr, user_repr
from .writer import TraceWriter

FORMAT_VERSION = 1
_M = sys.monitoring
_E = _M.events
_DISABLE = _M.DISABLE
_getframe = sys._getframe
_get_ident = _thread.get_ident
_CO_OPTIMIZED = 0x0001

GLOBAL_EVENTS = (_E.PY_START | _E.RAISE | _E.RERAISE | _E.EXCEPTION_HANDLED | _E.PY_UNWIND | _E.PY_THROW)
#: events kept after --max-steps truncation (exit-code tracking only)
TRUNCATED_EVENTS = _E.RAISE | _E.RERAISE | _E.EXCEPTION_HANDLED | _E.PY_UNWIND
LOCAL_EVENTS = _E.LINE | _E.PY_RETURN | _E.PY_YIELD | _E.PY_RESUME
TOOL_CANDIDATES = (3, 4, 5, _M.DEBUGGER_ID)
#: extra frames the recorder's callbacks get above the program's recursion limit
RECURSION_HEADROOM = 120
#: names bound to these are not counted against max_vars (imports, defs, classes)
_UNCOUNTED_TYPES = frozenset({type(sys), type(lambda: 0), type(len), type})

DEFAULT_OPTS = {
    "max_steps": 2_000_000,
    "repr_len": 120,
    "max_elems": 64,
    "max_depth": 3,
    "max_vars": 64,
    "include": [],
    "exclude": [],
    "threads": "main",
    "gzip": False,
}


class _FrameRec:
    """Shadow-stack entry for one recorded frame."""

    __slots__ = ("fid", "frame", "code", "cid", "last", "optimized", "counted", "skipped", "depth")

    def __init__(self, fid, frame, code, cid):
        self.fid = fid
        self.frame = frame  # None while a generator is suspended
        self.code = code
        self.cid = cid
        # name -> (obj_if_stable_else_None, stable, enc, sig_or_None, inc_or_None)
        self.last = {}
        self.optimized = bool(code.co_flags & _CO_OPTIMIZED)
        self.counted = set()  # tracked names that count against max_vars
        self.skipped = None  # set of names dropped by the max_vars cap (never tracked later)
        self.depth = 0  # Python stack depth of the frame when it started (0: unknown)


def _thread_obj(tid):
    """The ``threading.Thread`` registered for a thread ident, or None."""
    th = sys.modules.get("threading")
    active = getattr(th, "_active", None) if th is not None else None
    return active.get(tid) if active is not None else None


def _forked_for_exec() -> bool:
    """True in the at-fork hook of a child that ``subprocess`` is about to
    exec (CPython runs the hooks there only when a ``preexec_fn`` is given)."""
    f = sys._getframe(1)
    n = 0
    while f is not None and n < 16:
        c = f.f_code
        if c.co_name == "_execute_child" and c.co_filename.replace("\\", "/").endswith("/subprocess.py"):
            return True
        f = f.f_back
        n += 1
    return False


def claim_ordinal(out_dir: str) -> int:
    """Atomically claim the next process ordinal in out_dir (0, 1, 2 ...) by
    exclusive creation of ``ordinal-<n>.claim`` files."""
    n = 0
    while n < 100_000:
        p = os.path.join(out_dir, f"ordinal-{n}.claim")
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            n += 1
            continue
        try:
            os.write(fd, str(os.getpid()).encode())
        finally:
            os.close(fd)
        return n
    raise RuntimeError("could not claim a process ordinal")


def _native_encoding() -> str | None:
    """Encoding sys.stdout would have had without PYTHONUTF8=1 (Windows):
    the console code page when fd 1 is a console, else the ANSI code page."""
    try:
        enc = os.device_encoding(1)
        if enc:
            return enc
        import _winapi  # builtin on Windows

        return f"cp{_winapi.GetACP()}"
    except Exception:
        return None


def _uncounted(v) -> bool:
    """Imports, defs and classes do not count against max_vars."""
    return type(v) in _UNCOUNTED_TYPES or issubclass(type(v), type)  # never v.__class__ (a proxy may raise)


def _exit_value(exc) -> int:
    code = getattr(exc, "code", None)
    if code is None:
        return 0
    if type(code) is bool:
        return int(code)
    if isinstance(code, int):
        return int(code)
    return 1


class Recorder:
    def __init__(self, path: str, root: str, opts: dict | None = None, ordinal: int = 0) -> None:
        o = dict(DEFAULT_OPTS)
        o.update(opts or {})
        self.opts = o
        self.path = path
        self.root = os.path.abspath(root)
        self.ordinal = ordinal
        self._out_dir = None  # where a forked child puts its own trace (module start())
        self._fork_base = 0  # forked child: number of inherited frames at the bottom of the main stack
        self.filter = CodeFilter(self.root, o.get("include") or (), o.get("exclude") or ())
        self._max_steps = int(o["max_steps"])
        self._max_vars = int(o["max_vars"])
        rl, me, md = int(o["repr_len"]), int(o["max_elems"]), int(o["max_depth"])
        self._repr_len, self._max_elems, self._max_depth = rl, me, md
        self._enc = lambda v: encode(v, rl, me, md)
        self._all_threads = o.get("threads") == "all"
        self._main = _get_ident()  # start() runs in the main thread (sitecustomize)
        self._busy: set[int] = set()
        self._off = True
        self._stopped = False
        self.tool: int | None = None
        self._user: dict = {}  # code -> bool
        self._cids: dict = {}  # code -> cid
        self._local_codes: list = []
        self._by_id: dict[int, _FrameRec] = {}
        self._main_stack: list = []
        self._stacks: dict[int, list] = {self._main: self._main_stack}
        self._tord: dict[int, int] = {self._main: 0}
        self._next_tord = 1
        self._owner: dict = {}  # tid -> threading.Thread that first ran under it (threads=all)
        self._tl = _thread._local()  # .s = this thread's own shadow stack (threads=all)
        self._lock = _thread.allocate_lock() if self._all_threads else None
        self._emit_tid = self._main  # thread of the last written event (threads=all)
        self._next_fid = 1
        self._next_cid = 1
        self._steps = 0
        self._truncated = False
        self._errors = 0
        self._first_error: str | None = None
        self._pending_exit: int | None = None
        self._excepthook_hit = False
        self._main_unwound = False
        self._uncaught_hook: str | None = None  # type name of the exception the excepthook got
        self._uncaught_main: str | None = None  # ... that unwound the __main__ module frame
        self._orig_excepthook = None
        self._t0 = time.time()
        self._w: TraceWriter | None = None
        self._pend: list | None = None  # pending (coalescing) O event
        self._pend_tid: int | None = None
        self._pend_h: list | None = None  # held-back H event
        self._pend_h_tid: int | None = None
        # threads=main: (stream, text) written by threads that are not recorded;
        # appended by those threads (list.append is atomic), written as O events
        # with frame 0 by the main thread (the only writer of the trace)
        self._foreign: list = []
        self._pid = os.getpid()
        # signal handlers deferred while their thread was inside a callback
        self._sigq: list = []
        # recursion limit: the program's own value (the real one has
        # RECURSION_HEADROOM more frames for the recorder's callbacks)
        self._rl_user = 0
        self._rl_saved = None
        self._refused: set = set()  # id(frame) of calls refused for recursion depth
        self._sig_saved = None

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        tool = None
        for cand in TOOL_CANDIDATES:
            try:
                _M.use_tool_id(cand, "forkpoint")
                tool = cand
                break
            except ValueError:
                continue
        if tool is None:
            raise RuntimeError("no free sys.monitoring tool id")
        self.tool = tool
        self._w = TraceWriter(self.path, gzip=bool(self.opts.get("gzip")) or self.path.endswith(".gz"))
        self._w.header(self._header())
        cb = _M.register_callback
        cb(tool, _E.PY_START, self._on_start)
        cb(tool, _E.LINE, self._on_line)
        cb(tool, _E.PY_RETURN, self._on_return)
        cb(tool, _E.PY_YIELD, self._on_yield)
        cb(tool, _E.PY_RESUME, self._on_resume)
        cb(tool, _E.PY_THROW, self._on_throw)
        cb(tool, _E.RAISE, self._on_raise)
        cb(tool, _E.RERAISE, self._on_reraise)
        cb(tool, _E.PY_UNWIND, self._on_unwind)
        cb(tool, _E.EXCEPTION_HANDLED, self._on_handled)
        self._orig_excepthook = sys.excepthook
        sys.excepthook = self._excepthook
        enable_repr_cache(True)  # user __repr__ at most once per observed object state
        stdio_tap.install(self._on_output, in_user_repr, self._on_stream_flush, self._on_os_exit)
        self._wrap_signals()
        self._wrap_recursion_limit()
        self._off = False
        _M.set_events(tool, GLOBAL_EVENTS)

    def _disable_events(self, keep: int = 0) -> None:
        tool = self.tool
        if tool is None:
            return
        try:
            _M.set_events(tool, keep)
        except Exception:
            pass
        for code in self._local_codes:
            try:
                _M.set_local_events(tool, code, 0)
            except Exception:
                pass

    def _header(self) -> dict:
        """The trace header (line 1) for this process."""
        env = {k: os.environ[k] for k in ("PYTHONHASHSEED", "FORKPOINT_RUN_INDEX") if k in os.environ}
        vi = sys.version_info
        hdr = {
            "fp": FORMAT_VERSION,
            "py": f"{vi.major}.{vi.minor}.{vi.micro}",
            "impl": sys.implementation.name,
            "argv": list(getattr(sys, "argv", []) or []),
            "orig_argv": list(getattr(sys, "orig_argv", []) or []),
            "exe": sys.executable.replace("\\", "/"),
            "cwd": os.getcwd().replace("\\", "/"),
            "root": self.filter.root_display,
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "ordinal": self.ordinal,
            "env": env,
            "t0": self._t0,
            "opts": self.opts,
            "tool": self.tool,
            "threads": "all" if self._all_threads else "main",
            "platform": sys.platform,
            "utf8_mode": bool(sys.flags.utf8_mode),
        }
        if os.name == "nt":
            enc = _native_encoding()
            if enc:
                hdr["native_encoding"] = enc
        return hdr

    def _fork_child(self) -> None:
        """In the child of ``os.fork()`` (``os.register_at_fork``; also the
        workers of multiprocessing's fork and forkserver start methods). The
        child continues the parent's program but must never write into the
        parent's trace: the inherited writer is abandoned unwritten and the
        child records into its own trace, with a header taken now (``ppid``
        is the parent even if it exits first); the next ordinal is claimed
        and the file created at the first flush (a child that execs first
        leaves neither). The running recorded frames of the
        forking thread are declared again at the start of the child's trace
        (new frame ids, parent links, their locals now), so its call tree is
        connected; the child has a fresh step budget. A fork that
        ``subprocess`` is about to exec (``preexec_fn``) and a recorder
        started with an explicit path record nothing in the child."""
        if self._stopped or self._w is None:
            return
        self._w.abandon()
        out_dir = self._out_dir
        if not out_dir or _forked_for_exec():
            self.stop()
            return
        tid = _get_ident()  # the forking thread is the child's only thread
        live = self._live_user_frames()
        # reset in place: closures (the signal wrappers) hold these containers
        self._pid = os.getpid()
        self._main = tid
        self._busy.clear()
        self._cids.clear()
        self._by_id.clear()
        self._main_stack.clear()
        self._stacks.clear()
        self._stacks[tid] = self._main_stack
        self._tord.clear()
        self._tord[tid] = 0
        self._owner.clear()
        self._tl = _thread._local()
        self._next_tord = 1
        self._lock = _thread.allocate_lock() if self._all_threads else None  # the parent's may be held
        self._emit_tid = tid
        self._next_fid = 1
        self._next_cid = 1
        self._steps = 0
        self._errors = 0
        self._first_error = None
        self._pending_exit = None
        self._excepthook_hit = False
        self._main_unwound = False
        self._uncaught_hook = None
        self._uncaught_main = None
        self._pend = None
        self._pend_tid = None
        self._foreign.clear()
        self._pend_h = None
        self._pend_h_tid = None
        self._sigq.clear()
        self._refused.clear()
        gz = bool(self.opts.get("gzip")) or self.path.endswith(".gz")
        self._t0 = time.time()
        hdr = self._header()  # now: ppid is the parent even if it exits before the first flush
        pid = self._pid

        def opener():
            # the ordinal is claimed at the first flush, so a child that execs
            # first (os.execv, subprocess) leaves no gap in the ordinals
            self.ordinal = hdr["ordinal"] = claim_ordinal(out_dir)
            self.path = os.path.join(out_dir, "p%d-%d%s" % (self.ordinal, pid, ".fptrace.gz" if gz else ".fptrace"))
            return self.path, hdr

        self._w = TraceWriter(None, gzip=gz, opener=opener)
        if self._truncated:  # the parent ran out of steps; the child has its own budget
            self._truncated = False
            self._off = False
            try:
                _M.set_events(self.tool, GLOBAL_EVENTS)
                for code in self._local_codes:
                    _M.set_local_events(self.tool, code, LOCAL_EVENTS)
            except Exception:
                pass
        self._busy.add(tid)  # a __repr__ run by _delta must not re-enter the recorder
        try:
            for f in live:
                self._new_frame(f, f.f_code, self._main_stack, tid)
        finally:
            self._busy.discard(tid)
        self._fork_base = len(self._main_stack)

    def _live_user_frames(self) -> list:
        """The calling thread's running frames of recorded (user) code,
        outermost first."""
        out = []
        f = sys._getframe(1)
        while f is not None:
            code = f.f_code
            u = self._user.get(code)
            if u is None:
                u = self._classify(code)
            if u:
                out.append(f)
            f = f.f_back
        out.reverse()
        return out

    def stop(self, exit_code: int | None = None) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._off = True
        self._disable_events()
        tool = self.tool
        if tool is not None:
            try:
                clear = getattr(_M, "clear_tool_id", None)
                if clear is not None:
                    clear(tool)
                else:
                    for ev in (_E.PY_START, _E.LINE, _E.PY_RETURN, _E.PY_YIELD, _E.PY_RESUME, _E.PY_THROW,
                               _E.RAISE, _E.RERAISE, _E.PY_UNWIND, _E.EXCEPTION_HANDLED):
                        _M.register_callback(tool, ev, None)
                _M.free_tool_id(tool)
            except Exception:
                pass
        stdio_tap.uninstall()
        self._unwrap_signals()
        self._unwrap_recursion_limit()
        self._flush_pending()
        if sys.excepthook == self._excepthook and self._orig_excepthook is not None:
            sys.excepthook = self._orig_excepthook
        uncaught = None
        if exit_code is None:
            exit_code = self.exit_code()
            uncaught = self.uncaught()
        footer = {
            "exit": exit_code,
            "steps": self._steps,
            "events": self._w.seq if self._w else 0,
            "truncated": self._truncated,
            "ms": int((time.time() - self._t0) * 1000),
            "errors": self._errors,
        }
        if self._first_error:
            footer["error"] = self._first_error
        if uncaught:
            footer["uncaught"] = uncaught
        if self._w is not None:
            self._w.close(footer)
        self._release_frames()

    def exit_code(self) -> int | None:
        if self._excepthook_hit:
            return 1
        if self._pending_exit is not None:
            return self._pending_exit
        if self._main_unwound:
            return 1
        return 0

    def uncaught(self) -> str | None:
        """Type name of the exception that ended the program with a traceback
        (footer ``uncaught``, optional): the one the excepthook was called
        with, else the one that unwound the ``__main__`` module frame (when
        no SystemExit is pending, as in exit_code)."""
        if self._excepthook_hit:
            return self._uncaught_hook or "?"
        if self._pending_exit is None and self._main_unwound:
            return self._uncaught_main or "?"
        return None

    # ------------------------------------------------------------- helpers
    def _error(self, e: BaseException) -> None:
        self._errors += 1
        if self._first_error is None:
            try:
                self._first_error = f"{type(e).__name__}: {e}"[:300]
            except BaseException:  # noqa: BLE001
                self._first_error = "error"

    def _excepthook(self, etype, value, tb):
        self._excepthook_hit = True
        self._uncaught_hook = getattr(etype, "__name__", None) or "?"
        hook = self._orig_excepthook or sys.__excepthook__
        return hook(etype, value, tb)

    # -- emission ------------------------------------------------------------
    def _write(self, arr: list, tid: int) -> None:
        """Write one event, preceded by a T switch when the thread changed
        (threads=all). Caller holds the lock (threads=all)."""
        w = self._w
        if self._all_threads and tid != self._emit_tid:
            w.event(["T", self._tord.get(tid, 0)])  # type: ignore[union-attr]
            self._emit_tid = tid
        w.event(arr)  # type: ignore[union-attr]

    def _flush_pending_locked(self) -> None:
        if self._pend is not None:
            self._write(self._pend, self._pend_tid)  # type: ignore[arg-type]
            self._pend = None
        if self._foreign:
            self._drain_foreign()
        if self._pend_h is not None:
            self._write(self._pend_h, self._pend_h_tid)  # type: ignore[arg-type]
            self._pend_h = None

    def _drain_foreign(self) -> None:
        """Write the output of unrecorded threads (threads=main) as O events
        of frame 0, consecutive writes to one stream coalesced. Main thread
        only (or at stop)."""
        fo = self._foreign
        n = len(fo)
        items = fo[:n]
        del fo[:n]
        ev = None
        for sid, text in items:
            if ev is not None and ev[2] == sid and len(ev[3]) < 8192:
                ev[3] += text
                continue
            if ev is not None:
                self._w.event(ev)  # type: ignore[union-attr]
            ev = ["O", 0, sid, text]
        if ev is not None:
            self._w.event(ev)  # type: ignore[union-attr]

    def _emit(self, arr: list, tid: int) -> None:
        lock = self._lock
        if lock is None:
            if self._pend is not None or self._pend_h is not None or self._foreign:
                self._flush_pending_locked()
            self._w.event(arr)  # type: ignore[union-attr]
            return
        with lock:
            if self._pend is not None or self._pend_h is not None or self._foreign:
                self._flush_pending_locked()
            self._write(arr, tid)

    def _flush_pending(self) -> None:
        if self._w is None:
            return
        lock = self._lock
        if lock is None:
            self._flush_pending_locked()
            return
        with lock:
            self._flush_pending_locked()

    def _on_stream_flush(self) -> None:
        """The program flushed stdout/stderr: push our buffered events out too."""
        if self._w is None or self._w.closed:
            return
        tid = _get_ident()
        if tid in self._busy:
            return
        if self._lock is None and tid != self._main:
            return  # threads=main: only the main thread writes the trace (no lock)
        self._busy.add(tid)
        try:
            self._flush_pending()
            lock = self._lock
            if lock is None:
                self._w.flush()
            else:
                with lock:
                    self._w.flush()
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()

    def _ctx(self, tid: int):
        """Shadow stack for the calling thread, or None if not recorded.

        Stacks are keyed by thread ident, and the OS reuses an ident once its
        thread has ended (pthreads hand a joined thread's ident to the next
        thread): a new thread under an old ident is told apart by its
        ``threading.Thread`` object (``_reused``) and gets a fresh stack and
        the next thread number."""
        if tid == self._main:
            return self._main_stack
        if not self._all_threads:
            return None
        stack = self._stacks.get(tid)
        if stack is None or self._reused(tid):
            with self._lock:  # type: ignore[union-attr]
                stack = self._stacks.get(tid)
                if stack is None or self._reused(tid):
                    if stack is not None:  # a new thread under a reused ident
                        if self._w is not None:
                            self._flush_pending_locked()  # the old thread's pending output keeps its number
                        if self._emit_tid == tid:
                            self._emit_tid = None
                    stack = []
                    self._tord[tid] = self._next_tord
                    self._next_tord += 1
                    self._stacks[tid] = stack
                    self._owner[tid] = _thread_obj(tid)
                    self._tl.s = stack
        return stack

    def _reused(self, tid: int) -> bool:
        """True when the thread running under ``tid`` is not the one that
        first ran under it (the OS reuses an ended thread's ident).

        Two signals: the ``threading.Thread`` registered for the ident, and
        a thread-local mark set when the stack was made. A different Thread
        object is a new thread. Without one (``_thread.start_new_thread``, or
        a Thread past ``threading``'s own bookkeeping while it ends), the mark
        decides, except that a thread-local is already gone while its thread
        ends: then the earlier Thread, if it is still alive, is ending (its
        finalizers keep its number), and otherwise a new thread has started."""
        old = self._owner.get(tid)
        cur = _thread_obj(tid)
        if cur is not None and cur is old:
            return False
        marked = getattr(self._tl, "s", None) is self._stacks.get(tid)
        if cur is not None:
            if old is None and marked:  # registered late (a dummy thread): the same thread
                self._owner[tid] = cur
                return False
            return True
        if marked:
            return False
        if old is not None:
            try:
                return not old.is_alive()
            except Exception:
                return True
        return True

    def _classify(self, code) -> bool:
        try:
            u = self.filter.is_user(code.co_filename)
            if u:
                _M.set_local_events(self.tool, code, LOCAL_EVENTS)
                self._local_codes.append(code)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
            u = False
        self._user[code] = u
        return u

    def _cid_for(self, code) -> int:
        """Code id; writes the code record on first use (caller holds the lock
        in threads=all mode)."""
        cid = self._cids.get(code)
        if cid is not None:
            return cid
        cid = self._next_cid
        self._next_cid += 1
        self._cids[code] = cid
        last = code.co_firstlineno
        try:
            for _s, _e, ln in code.co_lines():
                if ln is not None and ln > last:
                    last = ln
        except Exception:
            pass
        fn = code.co_filename
        self._w.code(  # type: ignore[union-attr]
            cid,
            self.filter.relpath(fn),
            getattr(code, "co_qualname", code.co_name),
            code.co_firstlineno,
            last,
            name=code.co_name,
            abs=os.path.abspath(fn).replace("\\", "/") if not fn.startswith("<") else fn,
        )
        return cid

    @staticmethod
    def _find_frame(code):
        f = _getframe(2)
        for _ in range(8):
            if f is None:
                return None
            if f.f_code is code:
                return f
            f = f.f_back
        return None

    @staticmethod
    def _depth_of(f, parent) -> int:
        """Python stack depth of frame ``f`` (the number of frames on the
        ``f_back`` chain, ``f`` included: what the recursion limit counts).
        O(1) when the parent record is the caller, else a walk to it (or to
        the bottom of the stack for root frames)."""
        if parent is not None and parent.depth:
            pf = parent.frame
            if pf is not None:
                g = f.f_back
                k = 1
                while g is not None and k < 64:
                    if g is pf:
                        return parent.depth + k
                    g = g.f_back
                    k += 1
        n = 0
        g = f
        while g is not None:
            n += 1
            g = g.f_back
        return n

    def _new_frame(self, f, code, stack, tid, depth: int = 0) -> _FrameRec:
        parent = stack[-1] if stack else None
        rec = _FrameRec(0, f, code, 0)
        rec.depth = depth or self._depth_of(f, parent)
        d = self._delta(rec)
        lock = self._lock
        if lock is not None:
            lock.acquire()
        try:
            if self._pend is not None or self._pend_h is not None or self._foreign:
                self._flush_pending_locked()
            rec.cid = cid = self._cid_for(code)
            rec.fid = fid = self._next_fid
            self._next_fid += 1
            if parent is not None and parent.frame is not None:
                pf = parent.frame
                ev = ["C", fid, parent.fid, cid, pf.f_lineno or 0, d]
                if f.f_back is not pf:
                    ev.append("lib")
            else:
                ev = ["C", fid, 0, cid, 0, d]
            if lock is None:
                self._w.event(ev)  # type: ignore[union-attr]
            else:
                self._write(ev, tid)
            if rec.skipped is not None:
                self._w.obj({"k": "cap", "fid": fid, "max_vars": self._max_vars})  # type: ignore[union-attr]
        finally:
            if lock is not None:
                lock.release()
        stack.append(rec)
        self._by_id[id(f)] = rec
        return rec

    def _resolve(self, f, code, stack, tid) -> _FrameRec:
        """Map a frame to its record when it is not the shadow-stack top."""
        if f.f_code is not code:
            g = self._find_frame(code)
            if g is not None:
                f = g
        if stack and stack[-1].frame is f:
            return stack[-1]
        rec = self._by_id.get(id(f))
        if rec is not None and (rec.frame is f or rec.frame is None) and rec.code is f.f_code:
            if rec.frame is f and rec in stack:
                while stack and stack[-1] is not rec:  # frames that exited unseen
                    dead = stack.pop()
                    if dead.frame is not None:
                        self._by_id.pop(id(dead.frame), None)
                        dead.frame = None
            else:
                rec.frame = f
                stack.append(rec)
            return rec
        return self._new_frame(f, code, stack, tid)

    def _pop(self, rec: _FrameRec, stack: list, f, keep: bool = False) -> None:
        if stack and stack[-1] is rec:
            stack.pop()
        else:
            try:
                stack.remove(rec)
            except ValueError:
                pass
        if not keep:
            self._by_id.pop(id(f), None)
        rec.frame = None
        if not stack:
            self._idle_flush()
        elif len(stack) <= self._fork_base and stack is self._main_stack and f.f_back is not stack[-1].frame:
            # forked child: back in library code under the frames it inherited
            # (a fork-started Pool worker between tasks)
            self._idle_flush()

    def _idle_flush(self) -> None:
        """No recorded frame is running in this thread any more (back in
        library code: a multiprocessing Pool worker between tasks, a thread
        whose target returned, the end of the program): write everything
        buffered, so a process terminated from outside (Pool.terminate(),
        TerminateProcess) keeps its events. In the main program this happens
        about once (the ``<module>`` frame is on the stack until the end)."""
        w = self._w
        if w is None or w.closed:
            return
        lock = self._lock
        if lock is None:
            if _get_ident() != self._main:
                return
            self._flush_pending_locked()
            w.flush()
            return
        with lock:
            self._flush_pending_locked()
            w.flush()

    def _delta(self, rec: _FrameRec) -> dict:
        f = rec.frame
        last = rec.last
        out: dict = {}
        next_epoch()  # one observation for the repr cache (fingerprint._Ctx.repr_of)
        try:
            items = list(f.f_locals.items())
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
            return out
        opt = rec.optimized
        seen = 0
        for name, v in items:
            try:
                prev = last.get(name)
                if prev is not None:
                    if prev[1]:
                        if prev[0] is v:
                            seen += 1
                            continue
                    elif prev[3] is not None and state_unchanged(prev[3], v):
                        seen += 1  # same elements by identity: encoding cannot have changed
                        continue
                elif not opt and (type(name) is not str or name.startswith("__")):
                    continue
                elif not _uncounted(v):
                    if len(rec.counted) >= self._max_vars or (rec.skipped is not None and name in rec.skipped):
                        if rec.skipped is None:
                            rec.skipped = set()
                            if rec.fid:  # announce once per frame (new frames: after their C event)
                                self._w.obj({"k": "cap", "fid": rec.fid, "max_vars": self._max_vars})  # type: ignore[union-attr]
                        rec.skipped.add(name)
                        continue
                    rec.counted.add(name)
                if is_identity_stable(v):
                    e = self._enc(v)
                    entry = (v, True, e, None, None)
                else:
                    e, sig, inc = encode_tracked(v, prev[3] if prev is not None else None,
                                                 prev[4] if prev is not None else None,
                                                 self._repr_len, self._max_elems, self._max_depth, items)
                    entry = (None, False, e, sig, inc)
                if prev is None or prev[2] != e:
                    out[name] = e
                last[name] = entry
                seen += 1
                continue
            except KeyboardInterrupt:
                raise
            except BaseException as err:  # noqa: BLE001 - one hostile value must not stop the frame
                self._error(err)
                txt = f"<unrepr-able {type(v).__name__}>"
                e = [txt, hash12(txt), type(v).__name__]
                prev = last.get(name)
                if prev is None or prev[2] != e:
                    out[name] = e
                last[name] = (v, True, e, None, None)
                seen += 1
        if seen < len(last):
            current = {n for n, _ in items}
            for n in [n for n in last if n not in current]:
                out[n] = None
                rec.counted.discard(n)
                del last[n]
        return out

    def _release_frames(self) -> None:
        """Drop every reference to program frames (their locals must not be
        kept alive after truncation / stop)."""
        for stack in list(self._stacks.values()):
            for rec in stack:
                rec.frame = None
                rec.last = {}
            stack.clear()
        for rec in list(self._by_id.values()):
            rec.frame = None
            rec.last = {}
        self._by_id.clear()
        enable_repr_cache(False)  # drop cached signatures (they reference program objects)

    def _truncate(self) -> None:
        self._truncated = True
        self._off = True
        self._disable_events(TRUNCATED_EVENTS)
        self._release_frames()

    # ------------------------------------------------------------ callbacks
    def _on_start(self, code, offset):
        u = self._user.get(code)
        tid = _get_ident()
        if u is None:
            if self._off or tid in self._busy:
                return None
            u = self._classify(code)
        if not u:
            return _DISABLE
        if self._off or tid in self._busy:
            return None
        self._busy.add(tid)
        too_deep = False
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                if f.f_code is not code:
                    f = self._find_frame(code)
                if f is not None:
                    depth = self._depth_of(f, stack[-1] if stack else None)
                    if depth > self._rl_user > 0:
                        # the recorder runs with RECURSION_HEADROOM extra frames, so its
                        # callbacks never hit the limit; the program's own frames keep
                        # the program's limit: this call would have failed natively
                        too_deep = True
                        self._refused.add(id(f))
                    else:
                        self._new_frame(f, code, stack, tid, depth)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        if too_deep:
            raise RecursionError("maximum recursion depth exceeded")
        return None

    def _on_line(self, code, line):
        if self._off:
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._main_stack if tid == self._main else self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                d = self._delta(rec)
                if self._lock is None and self._pend is None and self._pend_h is None and not self._foreign:
                    self._w.line_event(rec.fid, line, d)  # type: ignore[union-attr]
                else:
                    self._emit(["L", rec.fid, line, d], tid)
                self._steps += 1
                if self._steps >= self._max_steps:
                    self._truncate()
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _on_return(self, code, offset, retval):
        if self._off:
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                d = self._delta(rec)
                self._emit(["R", rec.fid, f.f_lineno or 0, self._enc(retval), d], tid)
                self._pop(rec, stack, f)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _on_yield(self, code, offset, value):
        if self._off:
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                d = self._delta(rec)
                self._emit(["Y", rec.fid, f.f_lineno or 0, self._enc(value), d], tid)
                self._pop(rec, stack, f, keep=True)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _resume_common(self, code) -> None:
        tid = _get_ident()
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is None:
                return
            f = _getframe(2)
            if f.f_code is not code:
                f = self._find_frame(code)
                if f is None:
                    return
            rec = self._by_id.get(id(f))
            if rec is None or rec.code is not code or (rec.frame is not None and rec.frame is not f):
                self._new_frame(f, code, stack, tid)
                return
            if rec.frame is None or rec not in stack:
                rec.frame = f
                stack.append(rec)
            self._emit(["Z", rec.fid, f.f_lineno or 0], tid)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()

    def _on_resume(self, code, offset):
        if self._off or _get_ident() in self._busy:
            return None
        self._resume_common(code)
        return None

    def _on_throw(self, code, offset, exc):
        if self._off or not self._user.get(code) or _get_ident() in self._busy:
            return None
        self._resume_common(code)
        return None

    def _on_raise(self, code, offset, exc):
        if isinstance(exc, SystemExit):
            self._pending_exit = _exit_value(exc)
        if self._off or not self._user.get(code):
            return None
        if self._refused and id(_getframe(1)) in self._refused:
            return None  # the RecursionError of a call refused at its start (_on_start)
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                try:
                    msg = user_repr(str, exc)
                    if type(msg) is not str:
                        msg = "<unprintable>"
                except KeyboardInterrupt:
                    raise
                except BaseException:  # noqa: BLE001
                    msg = "<unprintable>"
                if len(msg) > self._repr_len:
                    msg = msg[: self._repr_len - 1] + "…"
                self._emit(["X", rec.fid, f.f_lineno or 0, type(exc).__name__, msg], tid)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _on_reraise(self, code, offset, exc):
        if isinstance(exc, SystemExit):
            self._pending_exit = _exit_value(exc)
        if self._off or not self._user.get(code):
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        # an H held back for this frame was an implicit cleanup handler: drop it
        h = self._pend_h
        if h is not None and self._pend_h_tid == tid:
            stack = self._ctx(tid)
            if stack and stack[-1].frame is _getframe(1) and stack[-1].fid == h[1]:
                lock = self._lock
                if lock is None:
                    self._pend_h = None
                else:
                    with lock:
                        if self._pend_h is h:
                            self._pend_h = None
        return None

    def _on_unwind(self, code, offset, exc):
        is_exit = isinstance(exc, SystemExit)
        if is_exit:
            self._pending_exit = _exit_value(exc)
        elif code.co_name == "<module>":
            try:
                g = _getframe(1)
                if g.f_code is code and g.f_globals.get("__name__") == "__main__":
                    b = g.f_back  # top level of the program (or runpy for -m), not an exec() caught later
                    if b is None or b.f_code.co_filename.replace("\\", "/").endswith(("/runpy.py", "<frozen runpy>")):
                        self._main_unwound = True
                        self._uncaught_main = type(exc).__name__
            except BaseException:  # noqa: BLE001
                pass
        if self._off or not self._user.get(code):
            return None
        if self._refused:
            fid_ = id(_getframe(1))
            if fid_ in self._refused:
                self._refused.discard(fid_)
                return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                self._emit(["U", rec.fid, f.f_lineno or 0], tid)
                self._pop(rec, stack, f)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _on_handled(self, code, offset, exc):
        if isinstance(exc, SystemExit):
            self._pending_exit = None  # re-noted by RERAISE / PY_UNWIND if the handler re-raises
        if self._off or not self._user.get(code):
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is not None:
                f = _getframe(1)
                rec = stack[-1] if stack and stack[-1].frame is f else self._resolve(f, code, stack, tid)
                ev = ["H", rec.fid, f.f_lineno or 0]
                lock = self._lock
                if lock is None:
                    if self._pend is not None or self._pend_h is not None or self._foreign:
                        self._flush_pending_locked()
                    self._pend_h, self._pend_h_tid = ev, tid
                else:
                    with lock:
                        if self._pend is not None or self._pend_h is not None or self._foreign:
                            self._flush_pending_locked()
                        self._pend_h, self._pend_h_tid = ev, tid
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()
        return None

    def _on_os_exit(self, status) -> None:
        """``os._exit(status)`` is about to end the process without atexit:
        write everything buffered and the footer (exit = status), so the trace
        is complete. Not in a forked child (it shares the parent's buffer)."""
        if os.getpid() != self._pid or self._stopped:
            return
        try:
            code = int(status)
        except BaseException:  # noqa: BLE001
            code = 1
        self.stop(code)

    # -- recursion limit headroom ------------------------------------------
    def _wrap_recursion_limit(self) -> None:
        """Give the recorder's callbacks RECURSION_HEADROOM frames above the
        program's recursion limit, so a program recursing up to its limit
        neither makes a callback fail (lost events) nor gets a RecursionError
        earlier than without the recorder. ``sys.getrecursionlimit`` /
        ``setrecursionlimit`` show and take the program's value; a recorded
        call deeper than that value raises RecursionError at its start
        (``_on_start``), as the call would natively. Unrecorded (library)
        frames may go up to RECURSION_HEADROOM frames deeper than natively."""
        try:
            get, set_ = sys.getrecursionlimit, sys.setrecursionlimit
            user = get()
            set_(user + RECURSION_HEADROOM)
        except Exception:
            return
        rec = self

        def getrecursionlimit():
            return rec._rl_user

        def setrecursionlimit(limit, /):
            set_(limit)  # validates (TypeError / ValueError / too low at this depth)
            rec._rl_user = int(limit)
            try:
                set_(int(limit) + RECURSION_HEADROOM)
            except Exception:
                pass

        for f, o in ((getrecursionlimit, get), (setrecursionlimit, set_)):
            for a in ("__name__", "__qualname__", "__doc__", "__module__"):
                try:
                    setattr(f, a, getattr(o, a))
                except Exception:
                    pass
        self._rl_user = user
        sys.getrecursionlimit = getrecursionlimit
        sys.setrecursionlimit = setrecursionlimit
        self._rl_saved = (get, set_, getrecursionlimit, setrecursionlimit)

    def _unwrap_recursion_limit(self) -> None:
        saved = self._rl_saved
        if saved is None:
            return
        self._rl_saved = None
        get, set_, mine_get, mine_set = saved
        if sys.getrecursionlimit is mine_get:
            sys.getrecursionlimit = get
        if sys.setrecursionlimit is mine_set:
            sys.setrecursionlimit = set_
        try:
            set_(self._rl_user)
        except Exception:
            pass
        self._rl_user = 0

    # -- signal handlers (deferred out of recorder callbacks) --------------
    def _wrap_signals(self) -> None:
        """Wrap Python signal handlers the program installs (``_signal.signal``,
        which ``signal.signal`` calls): a handler that would run while this
        thread is inside a recorder callback (the interpreter runs pending
        signal handlers at any bytecode boundary, including ours) is queued
        and run when the callback ends (``_run_signals``), so its exception
        (``sys.exit(3)``, a custom ``raise``) reaches the program, its own
        steps and output are recorded, and nothing it does is swallowed as a
        recorder error. ``getsignal`` and the previous-handler result of
        ``signal`` return the program's own handler."""
        try:
            import _signal
        except Exception:
            return
        orig_signal = getattr(_signal, "signal", None)
        orig_get = getattr(_signal, "getsignal", None)
        if orig_signal is None or orig_get is None or getattr(orig_signal, "_fp_wrapped", False):
            return
        rec = self
        busy = self._busy

        def unwrap(h):
            return getattr(h, "_fp_orig", h) if getattr(h, "_fp_sig", False) else h

        def wrap(h):
            if not callable(h) or getattr(h, "_fp_sig", False):
                return h

            def _fp_handler(signum, frame):
                if _get_ident() in busy:
                    rec._sigq.append((h, signum))
                    return None
                return h(signum, frame)

            _fp_handler._fp_sig = True
            _fp_handler._fp_orig = h
            return _fp_handler

        def signal(signalnum, handler, /):
            return unwrap(orig_signal(signalnum, wrap(handler)))

        def getsignal(signalnum, /):
            return unwrap(orig_get(signalnum))

        for f, o in ((signal, orig_signal), (getsignal, orig_get)):
            for a in ("__name__", "__qualname__", "__doc__", "__module__"):
                try:
                    setattr(f, a, getattr(o, a))
                except Exception:
                    pass
        signal._fp_wrapped = True
        _signal.signal = signal
        _signal.getsignal = getsignal
        self._sig_saved = (_signal, signal, orig_signal, getsignal, orig_get)

    def _unwrap_signals(self) -> None:
        saved = self._sig_saved
        if saved is None:
            return
        self._sig_saved = None
        mod, signal, orig_signal, getsignal, orig_get = saved
        if getattr(mod, "signal", None) is signal:
            mod.signal = orig_signal
        if getattr(mod, "getsignal", None) is getsignal:
            mod.getsignal = orig_get
        # handlers stay wrapped (they still work); deferred ones run now
        self._run_signals()

    def _run_signals(self) -> None:
        """Run signal handlers deferred while this thread was inside a
        callback. Called at the end of a callback, outside ``_busy``: an
        exception a handler raises propagates into the program at the
        monitored instruction, as it would have without the recorder."""
        q = self._sigq
        if not q or _get_ident() != self._main or _get_ident() in self._busy:
            return
        while q:
            h, signum = q.pop(0)
            stack = self._main_stack
            frame = stack[-1].frame if stack and stack[-1].frame is not None else None
            h(signum, frame)

    def _in_recorder(self) -> bool:
        """True while this thread is inside a recorder callback."""
        return _get_ident() in self._busy

    def _on_output(self, sid: str, text: str) -> None:
        # after --max-steps truncation the output is still recorded (frame 0),
        # so the report compares the real stdout/stderr, not a prefix of it
        if self._off and (self._stopped or not self._truncated):
            return
        tid = _get_ident()
        if tid in self._busy:
            # program code that ran inside a recorder callback without being
            # asked to (a __del__ finalizer run by the garbage collector, a
            # signal handler): its output is the program's, recorded as frame
            # 0 output at the next event (writing now could interleave with the
            # event being built)
            self._foreign.append((sid, text))
            return
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is None:
                # threads=main, output of another thread: recorded too (frame 0),
                # so the output comparison is complete; written by the main thread
                self._foreign.append((sid, text))
            else:
                # consecutive writes by the same frame to the same stream are
                # coalesced into one O event (print() issues several writes)
                fid = stack[-1].fid if stack else 0
                lock = self._lock
                if lock is not None:
                    lock.acquire()
                try:
                    if self._foreign and lock is None:
                        self._flush_pending_locked()  # earlier output of other threads first
                    if self._pend_h is not None:
                        self._write(self._pend_h, self._pend_h_tid)  # type: ignore[arg-type]
                        self._pend_h = None
                    p = self._pend
                    if p is not None and p[1] == fid and p[2] == sid and self._pend_tid == tid and len(p[3]) < 8192:
                        p[3] += text
                    else:
                        if p is not None:
                            self._write(p, self._pend_tid)  # type: ignore[arg-type]
                        self._pend = ["O", fid, sid, text]
                        self._pend_tid = tid
                finally:
                    if lock is not None:
                        lock.release()
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
            if self._sigq:
                self._run_signals()


# ---------------------------------------------------------------- module API
_REC: Recorder | None = None


def active() -> Recorder | None:
    """The running recorder in this process, if any."""
    return _REC


def _parse_opts(text: str) -> dict:
    """FORKPOINT_OPTS JSON -> dict, using the C scanner (no ``json`` package
    import in the target program); falls back to ``json`` if unavailable."""
    if not text:
        return {}
    try:
        import _json  # type: ignore

        class _Ctx:
            strict = True
            object_hook = None
            object_pairs_hook = None
            parse_float = float
            parse_int = int
            parse_constant = float
            memo: dict = {}

        val, _end = _json.make_scanner(_Ctx())(text.strip(), 0)
        return val if isinstance(val, dict) else {}
    except Exception:
        try:
            import json

            val = json.loads(text)
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}


def start(out_dir: str | None = None, root: str | None = None, opts: dict | None = None,
          *, path: str | None = None) -> Recorder | None:
    """Start recording this process. Idempotent.

    With no arguments, reads FORKPOINT_OUT (directory; required unless
    ``path`` is given), FORKPOINT_ROOT (default: cwd) and FORKPOINT_OPTS
    (JSON, keys of DEFAULT_OPTS). The trace is written to
    ``<out_dir>/p<ordinal>-<pid>.fptrace[.gz]`` where ordinal is claimed
    atomically (0 = first recorded process). ``path`` overrides the file
    (ordinal 0). Registers ``atexit`` -> :func:`stop`. Returns None when
    there is nothing to do.
    """
    global _REC
    if _REC is not None:
        return _REC
    env = os.environ
    out_dir = out_dir or env.get("FORKPOINT_OUT") or None
    if path is None and not out_dir:
        return None
    root = root or env.get("FORKPOINT_ROOT") or os.getcwd()
    if opts is None:
        opts = _parse_opts(env.get("FORKPOINT_OPTS") or "")
    ordinal = 0
    explicit = path is not None
    if path is None:
        os.makedirs(out_dir, exist_ok=True)  # type: ignore[arg-type]
        ordinal = claim_ordinal(out_dir)  # type: ignore[arg-type]
        ext = ".fptrace.gz" if opts.get("gzip") else ".fptrace"
        path = os.path.join(out_dir, f"p{ordinal}-{os.getpid()}{ext}")  # type: ignore[arg-type]
    rec = Recorder(path, root, opts, ordinal)
    rec._out_dir = None if explicit else out_dir
    rec.start()
    _REC = rec
    atexit.register(stop)
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=_after_fork)
    return rec


def _after_fork() -> None:
    """os.register_at_fork hook: a forked child records into its own trace."""
    rec = _REC
    if rec is not None:
        try:
            rec._fork_child()
        except Exception:
            pass


def stop(exit_code: int | None = None) -> None:
    """Stop recording and write the footer. Safe to call more than once."""
    rec = _REC
    if rec is None:
        return
    try:
        rec.stop(exit_code)
    except Exception:
        pass
