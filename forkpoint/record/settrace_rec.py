"""sys.settrace fallback recorder for child Pythons < 3.12.

FROZEN INTERFACE: same module-level API and the SAME output format as
record/recorder.py (header/code/events/footer, delta semantics, caps,
filters, stdio tap). ``boot/sitecustomize.py`` selects it when
``sys.monitoring`` is unavailable, or when the child environment has
``FORKPOINT_RECORDER=settrace`` (``monitoring`` forces the PEP 669 recorder,
``auto``/unset picks by version). The header says which recorder wrote the
trace: ``"recorder": "settrace"`` and ``"tool": null`` (no monitoring tool id).

Mapping from settrace events: 'call' -> C (or Z when the frame is a resumed
generator/coroutine: ``id(frame)`` is known and its record is suspended),
'line' -> L, 'return' -> R, Y (the frame stopped at a yield instruction) or
U (the frame is leaving because of an exception: it is not at a return or
yield instruction), 'exception' -> X. EXCEPTION_HANDLED is not observable:
no H events are produced by this recorder.

Making settrace look like sys.monitoring (verified against the PEP 669
recorder by tests/test_settrace_rec.py):

* settrace reports a 'line' event on every backward jump, even to the same
  line (a one-line loop ``for i in r: t += i`` gives one event per
  iteration); PEP 669 LINE fires only when the line changes. A 'line' event
  whose line equals the frame's previous L line is therefore dropped (its
  delta is carried by the frame's next event, exactly like LINE).
* On 3.12+ settrace also reports the *artificial* StopIteration of a
  generator that returns into ``for`` / ``yield from`` / ``await``
  (PEP 669 STOP_ITERATION: no exception object exists), which
  sys.monitoring's RAISE does not. Those 'exception' events are recognised
  by their instruction (END_FOR / END_SEND / POP_ITER) and dropped. A REAL
  StopIteration caught by ``for`` (a user ``__next__`` raising it, a
  generator returning a non-None value) is a RAISE in both recorders and is
  kept (``X`` in the consumer frame).

Exit code (footer ``exit``), as close to recorder.py as settrace allows: the
excepthook was called -> 1; else the last SystemExit seen by a recorded
frame (X) unless that frame later returned normally (it handled it); else
the ``__main__`` module frame unwound -> 1; else 0. A SystemExit caught by
*library* code is invisible here, so the footer may say non-zero where the
process exited 0; the runner's exit code (RunInfo.exit) wins when known.

Known differences from the PEP 669 recorder (all symmetric between A and
B, since both runs of a diff use the same Python):

* no ``H`` events; on Python <= 3.10 a bare ``raise`` inside ``except``
  emits a second ``X`` in the re-raising frame (3.11+ compiles it to
  RERAISE, which neither recorder reports);
* comprehensions are their own frames on <= 3.11 (PEP 709 inlined them in
  3.12), exactly as in the uninstrumented program;
* a program that installs its own ``sys.settrace`` (coverage, pdb) replaces
  this recorder's hook: recording of that thread stops there;
* threads=all uses ``threading.settrace`` (threads started through the
  ``threading`` module after start-up are recorded) and imports
  ``threading`` into the program.

Qualified names: ``code.co_qualname`` on 3.11+; on older Pythons the qualname
is computed once per file from its AST (functions, classes, lambdas and
comprehensions keyed by (first line, name)), falling back to ``co_name``.

Python support: 3.8+ (the recording modules it imports use
``from __future__ import annotations`` and only 3.8-era runtime APIs).
"""

from __future__ import annotations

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
from .fingerprint import enable_repr_cache
from .writer import TraceWriter

FORMAT_VERSION = 1
RECORDER_NAME = "settrace"
_get_ident = _thread.get_ident
_CO_OPTIMIZED = 0x0001
#: CO_GENERATOR | CO_COROUTINE | CO_ASYNC_GENERATOR: frames that can suspend
_GEN_FLAGS = 0x0020 | 0x0080 | 0x0200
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


# ------------------------------------------------------------------ opcodes
class _Ops:
    """Opcode sets used to classify 'return' and 'exception' events (loaded
    lazily: ``opcode`` is only imported when a frame first returns)."""

    loaded = False
    ret: frozenset = frozenset()
    yld: frozenset = frozenset()
    yield_from: frozenset = frozenset()
    resume: frozenset = frozenset()
    stopiter: frozenset = frozenset()

    @classmethod
    def load(cls) -> None:
        if cls.loaded:
            return
        cls.loaded = True
        try:
            import opcode

            m = opcode.opmap

            def ids(*names):
                return frozenset(m[n] for n in names if n in m)

            cls.ret = ids("RETURN_VALUE", "RETURN_CONST", "INSTRUMENTED_RETURN_VALUE", "INSTRUMENTED_RETURN_CONST")
            cls.yld = ids("YIELD_VALUE", "INSTRUMENTED_YIELD_VALUE", "YIELD_FROM")
            cls.yield_from = ids("YIELD_FROM")  # <= 3.10: f_lasti points just before it while suspended
            cls.resume = ids("RESUME", "INSTRUMENTED_RESUME")  # 3.13: f_lasti is past the YIELD_VALUE
            # 3.12+: STOP_ITERATION (no exception object) is reported at these instructions
            cls.stopiter = ids("END_FOR", "END_SEND", "POP_ITER", "INSTRUMENTED_END_FOR", "INSTRUMENTED_END_SEND",
                               "INSTRUMENTED_POP_ITER")
        except Exception:  # pragma: no cover - opcode always exists in CPython
            pass


def _op_at(code, offset: int):
    """The opcode at byte ``offset`` of ``code`` (None if out of range)."""
    try:
        if offset < 0:
            return None
        return code.co_code[offset]
    except Exception:
        return None


def end_kind(frame, arg, exc_pending: bool = False) -> str:
    """Classify a settrace 'return' event: ``"R"`` (return), ``"Y"`` (yield /
    await suspension) or ``"U"`` (unwinding because of an exception).
    ``exc_pending``: an exception was reported in this frame since its last
    'line' event (on 3.12 an exception thrown into a generator, e.g. by
    ``close()``, unwinds with f_lasti still at the YIELD_VALUE)."""
    _Ops.load()
    code = frame.f_code
    lasti = frame.f_lasti
    op = _op_at(code, lasti)
    if op is None:
        return "R" if arg is not None else "U"
    if op in _Ops.ret:
        return "R"
    if code.co_flags & _GEN_FLAGS:
        if (op in _Ops.yld or (_Ops.yield_from and _op_at(code, lasti + 2) in _Ops.yield_from)
                or (op in _Ops.resume and _op_at(code, lasti - 2) in _Ops.yld)):
            return "U" if arg is None and exc_pending else "Y"
    return "U" if arg is None else "R"


def is_artificial_stop(frame, etype) -> bool:
    """True for the StopIteration a ``for`` / ``yield from`` / ``async for``
    consumes internally (not a RAISE for sys.monitoring). ``etype`` is the
    exception type of the 'exception' event."""
    try:
        if not issubclass(etype, (StopIteration, StopAsyncIteration)):
            return False
    except TypeError:
        return False
    _Ops.load()
    return _op_at(frame.f_code, frame.f_lasti) in _Ops.stopiter


# ---------------------------------------------------------------- qualnames
def qual_table(source: str) -> dict:
    """{(first_line, name): qualname} for every function, class, lambda and
    comprehension of ``source`` (code objects' ``co_firstlineno`` includes
    decorators). Used on Pythons without ``co_qualname`` (< 3.11).
    Approximation: default values and the first iterable of a comprehension
    are attributed to the inner scope."""
    import ast

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}
    out: dict = {}
    scoped = {ast.ListComp: "<listcomp>", ast.SetComp: "<setcomp>", ast.DictComp: "<dictcomp>",
              ast.GeneratorExp: "<genexpr>", ast.Lambda: "<lambda>"}
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def walk(node, prefix: str) -> None:
        if isinstance(node, defs):
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            out.setdefault((first, node.name), prefix + node.name)
            outer = list(node.decorator_list)
            if isinstance(node, ast.ClassDef):
                outer += list(node.bases) + [k.value for k in node.keywords]
                inner = prefix + node.name + "."
            else:
                outer.append(node.args)
                if node.returns is not None:
                    outer.append(node.returns)
                inner = prefix + node.name + ".<locals>."
            for sub in outer:
                walk(sub, prefix)
            for stmt in node.body:
                walk(stmt, inner)
            return
        name = scoped.get(type(node))
        if name is not None:
            out.setdefault((node.lineno, name), prefix + name)
            prefix = prefix + name + ".<locals>."
        for child in ast.iter_child_nodes(node):
            walk(child, prefix)

    walk(tree, "")
    return out


def _last_line(code) -> int:
    last = code.co_firstlineno
    try:
        lines = getattr(code, "co_lines", None)
        if lines is not None:
            for _s, _e, ln in lines():
                if ln is not None and ln > last:
                    last = ln
        else:  # <= 3.9: decode co_lnotab
            tab = code.co_lnotab
            line = code.co_firstlineno
            for i in range(1, len(tab), 2):
                inc = tab[i]
                if inc >= 0x80:
                    inc -= 0x100
                line += inc
                if line > last:
                    last = line
    except Exception:
        pass
    return last


# ------------------------------------------------------------------ helpers
class _FrameRec:
    """Shadow-stack entry for one recorded frame."""

    __slots__ = ("fid", "frame", "code", "cid", "last", "optimized", "counted", "skipped", "lline", "xpend")

    def __init__(self, fid, frame, code, cid):
        self.fid = fid
        self.frame = frame  # None while a generator is suspended
        self.code = code
        self.cid = cid
        self.last = {}  # name -> (obj_if_stable_else_None, stable, enc, sig_or_None, inc_or_None)
        self.optimized = bool(code.co_flags & _CO_OPTIMIZED)
        self.counted = set()
        self.skipped = None
        self.lline = None  # line of the last L event (dedupe of same-line 'line' events)
        self.xpend = False  # an X was reported since the last 'line' event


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
    """Atomically claim the next process ordinal (same scheme as recorder.py)."""
    n = 0
    while n < 100_000:
        p = os.path.join(out_dir, "ordinal-%d.claim" % n)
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


def _native_encoding():
    try:
        enc = os.device_encoding(1)
        if enc:
            return enc
        import _winapi  # builtin on Windows

        return "cp%d" % _winapi.GetACP()
    except Exception:
        return None


def _uncounted(v) -> bool:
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


def _parse_opts(text: str) -> dict:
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


# ----------------------------------------------------------------- recorder
class SettraceRecorder:
    """Records the current process with ``sys.settrace`` (see module doc)."""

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
        self._main = _get_ident()
        self._busy: set = set()
        self._off = True
        self._stopped = False
        self._truncated = False
        self.tool = None
        self._user: dict = {}  # code -> bool
        self._cids: dict = {}
        self._quals: dict = {}  # filename -> qual table (Python < 3.11)
        self._by_id: dict = {}
        self._main_stack: list = []
        self._stacks: dict = {self._main: self._main_stack}
        self._tord: dict = {self._main: 0}
        self._next_tord = 1
        self._owner: dict = {}  # tid -> threading.Thread that first ran under it (threads=all)
        self._tl = _thread._local()  # .s = this thread's own shadow stack (threads=all)
        self._lock = _thread.allocate_lock() if self._all_threads else None
        self._emit_tid = self._main
        self._next_fid = 1
        self._next_cid = 1
        self._steps = 0
        self._errors = 0
        self._first_error = None
        self._pending_exit = None
        self._exit_fid = None  # frame that last saw the pending SystemExit
        self._excepthook_hit = False
        self._main_unwound = False
        self._uncaught_hook: str | None = None  # type name of the exception the excepthook got
        self._uncaught_main: str | None = None  # ... that unwound the __main__ module frame
        self._last_exc: str | None = None  # type name of the last exception event (for the above)
        self._orig_excepthook = None
        self._t0 = time.time()
        self._w = None
        self._pend = None  # pending (coalescing) O event
        self._pend_tid = None
        self._threading = None
        self._foreign: list = []  # threads=main: (stream, text) of unrecorded threads (recorder.py)
        self._pid = os.getpid()

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._w = TraceWriter(self.path, gzip=bool(self.opts.get("gzip")) or self.path.endswith(".gz"))
        self._w.header(self._header())
        self._orig_excepthook = sys.excepthook
        sys.excepthook = self._excepthook
        enable_repr_cache(True)  # user __repr__ at most once per observed object state
        stdio_tap.install(self._on_output, self._in_recorder, self._on_stream_flush, self._on_os_exit)
        self._off = False
        if self._all_threads:
            import threading

            self._threading = threading
            threading.settrace(self._global)
        sys.settrace(self._global)

    def _header(self) -> dict:
        """The trace header (line 1) for this process."""
        env = {k: os.environ[k] for k in ("PYTHONHASHSEED", "FORKPOINT_RUN_INDEX") if k in os.environ}
        vi = sys.version_info
        hdr = {
            "fp": FORMAT_VERSION,
            "py": "%d.%d.%d" % (vi.major, vi.minor, vi.micro),
            "impl": sys.implementation.name,
            "argv": list(getattr(sys, "argv", []) or []),
            "orig_argv": list(getattr(sys, "orig_argv", []) or []),
            "exe": (sys.executable or "").replace("\\", "/"),
            "cwd": os.getcwd().replace("\\", "/"),
            "root": self.filter.root_display,
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "ordinal": self.ordinal,
            "env": env,
            "t0": self._t0,
            "opts": self.opts,
            "tool": None,
            "recorder": RECORDER_NAME,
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
        self._exit_fid = None
        self._last_exc = None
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
        if sys.gettrace() != self._global:  # threads=main: the forking thread was not traced
            sys.settrace(self._global)
        self._busy.add(tid)  # a __repr__ run by _delta must not re-enter the recorder
        try:
            for f in live:
                self._new_frame(f, f.f_code, self._main_stack, tid)
                f.f_trace = self._local  # traced from now on (also a thread that had no trace function)
                f.f_trace_lines = True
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
        try:
            if sys.gettrace() == self._global:
                sys.settrace(None)
        except Exception:
            pass
        if self._threading is not None:
            try:
                self._threading.settrace(None)
            except Exception:
                pass
        stdio_tap.uninstall()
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

    def exit_code(self) -> int:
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
                self._first_error = ("%s: %s" % (type(e).__name__, e))[:300]
            except BaseException:  # noqa: BLE001
                self._first_error = "error"

    def _excepthook(self, etype, value, tb):
        self._excepthook_hit = True
        self._uncaught_hook = getattr(etype, "__name__", None) or "?"
        hook = self._orig_excepthook or sys.__excepthook__
        return hook(etype, value, tb)

    def _write(self, arr: list, tid: int) -> None:
        w = self._w
        if self._all_threads and tid != self._emit_tid:
            w.event(["T", self._tord.get(tid, 0)])
            self._emit_tid = tid
        w.event(arr)

    def _flush_pend_locked(self) -> None:
        """Write the pending O event, then the output of unrecorded threads
        (threads=main; frame 0, coalesced per stream). Caller holds the lock
        (threads=all) or is the main thread."""
        if self._pend is not None:
            self._write(self._pend, self._pend_tid)
            self._pend = None
        fo = self._foreign
        if fo:
            n = len(fo)
            items = fo[:n]
            del fo[:n]
            ev = None
            for sid, text in items:
                if ev is not None and ev[2] == sid and len(ev[3]) < 8192:
                    ev[3] += text
                    continue
                if ev is not None:
                    self._w.event(ev)
                ev = ["O", 0, sid, text]
            if ev is not None:
                self._w.event(ev)

    def _emit(self, arr: list, tid: int) -> None:
        lock = self._lock
        if lock is None:
            if self._pend is not None or self._foreign:
                self._flush_pend_locked()
            self._w.event(arr)
            return
        with lock:
            if self._pend is not None:
                self._flush_pend_locked()
            self._write(arr, tid)

    def _flush_pending(self) -> None:
        if self._w is None or (self._pend is None and not self._foreign):
            return
        lock = self._lock
        if lock is None:
            self._flush_pend_locked()
            return
        with lock:
            self._flush_pend_locked()

    def _on_stream_flush(self) -> None:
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
                            self._flush_pend_locked()  # the old thread's pending output keeps its number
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
            u = bool(self.filter.is_user(code.co_filename))
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
            u = False
        self._user[code] = u
        return u

    def _qualname(self, code) -> str:
        q = getattr(code, "co_qualname", None)
        if q:
            return q
        name = code.co_name
        if name == "<module>":
            return name
        fn = code.co_filename
        table = self._quals.get(fn)
        if table is None:
            try:
                import tokenize

                with tokenize.open(fn) as fh:
                    table = qual_table(fh.read())
            except Exception:
                table = {}
            self._quals[fn] = table
        return table.get((code.co_firstlineno, name), name)

    def _cid_for(self, code) -> int:
        cid = self._cids.get(code)
        if cid is not None:
            return cid
        cid = self._next_cid
        self._next_cid += 1
        self._cids[code] = cid
        fn = code.co_filename
        self._w.code(
            cid,
            self.filter.relpath(fn),
            self._qualname(code),
            code.co_firstlineno,
            _last_line(code),
            name=code.co_name,
            abs=os.path.abspath(fn).replace("\\", "/") if not fn.startswith("<") else fn,
        )
        return cid

    def _new_frame(self, f, code, stack, tid) -> _FrameRec:
        parent = stack[-1] if stack else None
        rec = _FrameRec(0, f, code, 0)
        d = self._delta(rec)
        lock = self._lock
        if lock is not None:
            lock.acquire()
        try:
            if self._pend is not None or self._foreign:
                self._flush_pend_locked()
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
            self._write(ev, tid)
            if rec.skipped is not None:
                self._w.obj({"k": "cap", "fid": fid, "max_vars": self._max_vars})
        finally:
            if lock is not None:
                lock.release()
        stack.append(rec)
        self._by_id[id(f)] = rec
        return rec

    def _rec_of(self, f, stack):
        """The record of the running frame ``f`` (None if unknown)."""
        if stack and stack[-1].frame is f:
            return stack[-1]
        rec = self._by_id.get(id(f))
        if rec is None or rec.frame is not f:
            return None
        if rec in stack:
            while stack and stack[-1] is not rec:  # frames that left without a 'return' event
                dead = stack.pop()
                if dead.frame is not None:
                    self._by_id.pop(id(dead.frame), None)
                    dead.frame = None
        else:
            stack.append(rec)
        return rec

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
        """No recorded frame runs in this thread any more: write everything
        buffered (see recorder.Recorder._idle_flush)."""
        w = self._w
        if w is None or w.closed:
            return
        lock = self._lock
        if lock is None:
            if _get_ident() != self._main:
                return
            self._flush_pend_locked()
            w.flush()
            return
        with lock:
            self._flush_pend_locked()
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
                        seen += 1
                        continue
                elif not opt and (type(name) is not str or name.startswith("__")):
                    continue
                elif not _uncounted(v):
                    if len(rec.counted) >= self._max_vars or (rec.skipped is not None and name in rec.skipped):
                        if rec.skipped is None:
                            rec.skipped = set()
                            if rec.fid:
                                self._w.obj({"k": "cap", "fid": rec.fid, "max_vars": self._max_vars})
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
        self._flush_pending()
        self._release_frames()

    # ------------------------------------------------------------ trace hooks
    def _global(self, frame, event, arg):
        """Global trace function: 'call' of every new frame (or resume)."""
        if self._stopped:
            return None
        code = frame.f_code
        u = self._user.get(code)
        if u is None:
            u = self._classify(code)
        if not u:
            return None
        if self._off:
            if self._truncated:  # keep only exception/return tracking for the exit code
                frame.f_trace_lines = False
                return self._local
            return None
        tid = _get_ident()
        if tid in self._busy:
            return None
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is None:
                return None
            rec = self._by_id.get(id(frame))
            if rec is not None and rec.frame is None and rec.code is code and code.co_flags & _GEN_FLAGS:
                rec.frame = frame  # a suspended generator / coroutine resumes (next, send, throw, close)
                stack.append(rec)
                self._emit(["Z", rec.fid, frame.f_lineno or 0], tid)
            else:
                self._new_frame(frame, code, stack, tid)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
        return self._local

    def _local(self, frame, event, arg):
        """Local trace function of a recorded frame."""
        if self._off:
            if self._stopped:
                return None
            if self._truncated:
                frame.f_trace_lines = False
                self._exit_events(frame, event, arg, None)
                return self._local
            return None
        tid = _get_ident()
        if tid in self._busy:
            return self._local
        self._busy.add(tid)
        try:
            stack = self._main_stack if tid == self._main else self._ctx(tid)
            if stack is None:
                return None
            rec = self._rec_of(frame, stack)
            if rec is None:
                return None
            if event == "line":
                rec.xpend = False
                line = frame.f_lineno
                if line == rec.lline:
                    return self._local  # same-line backward jump: no LINE in sys.monitoring
                rec.lline = line
                d = self._delta(rec)
                if self._lock is None and self._pend is None and not self._foreign:
                    self._w.line_event(rec.fid, line, d)
                else:
                    self._emit(["L", rec.fid, line, d], tid)
                self._steps += 1
                if self._steps >= self._max_steps:
                    self._truncate()
            elif event == "return":
                kind = end_kind(frame, arg, rec.xpend)
                if kind == "U":
                    self._exit_events(frame, event, arg, rec)
                    self._emit(["U", rec.fid, frame.f_lineno or 0], tid)
                    rec.xpend = False
                    self._pop(rec, stack, frame)
                else:
                    if rec.fid == self._exit_fid:
                        self._pending_exit = self._exit_fid = None  # the frame handled the SystemExit
                    d = self._delta(rec)
                    self._emit([kind, rec.fid, frame.f_lineno or 0, self._enc(arg), d], tid)
                    self._pop(rec, stack, frame, keep=kind == "Y")
            elif event == "exception":
                etype, exc = arg[0], arg[1]
                if not is_artificial_stop(frame, etype):
                    rec.xpend = True
                    if isinstance(exc, SystemExit):
                        self._pending_exit = _exit_value(exc)
                        self._exit_fid = rec.fid
                    self._emit(["X", rec.fid, frame.f_lineno or 0, getattr(etype, "__name__", "?"),
                                self._msg(exc)], tid)
        except KeyboardInterrupt:
            raise
        except BaseException as e:  # noqa: BLE001
            self._error(e)
        finally:
            self._busy.discard(tid)
        return self._local

    def _exit_events(self, frame, event, arg, rec) -> None:
        """Exit-code bookkeeping (also after truncation)."""
        try:
            if event == "exception":
                exc = arg[1] if isinstance(arg, tuple) and len(arg) > 1 else None
                if exc is not None:
                    self._last_exc = type(exc).__name__
                if isinstance(exc, SystemExit):
                    self._pending_exit = _exit_value(exc)
                    self._exit_fid = ("id", id(frame)) if rec is None else rec.fid
            elif event == "return":
                kind = end_kind(frame, arg)
                key = ("id", id(frame)) if rec is None else rec.fid
                if kind != "U":
                    if key == self._exit_fid:
                        self._pending_exit = self._exit_fid = None
                elif frame.f_code.co_name == "<module>" and frame.f_globals.get("__name__") == "__main__":
                    b = frame.f_back
                    if b is None or b.f_code.co_filename.replace("\\", "/").endswith(("/runpy.py", "<frozen runpy>")):
                        self._main_unwound = True
                        self._uncaught_main = self._last_exc or "?"
        except KeyboardInterrupt:
            raise
        except BaseException:  # noqa: BLE001
            pass

    def _msg(self, exc) -> str:
        if exc is None:
            return ""
        try:
            msg = str(exc)
            if type(msg) is not str:
                msg = "<unprintable>"
        except KeyboardInterrupt:
            raise
        except BaseException:  # noqa: BLE001
            msg = "<unprintable>"
        if len(msg) > self._repr_len:
            msg = msg[: self._repr_len - 1] + "…"
        return msg

    def _on_os_exit(self, status) -> None:
        """os._exit(status): write the buffer and the footer first (not in a
        forked child, which shares the parent's buffer)."""
        if os.getpid() != self._pid or self._stopped:
            return
        try:
            code = int(status)
        except BaseException:  # noqa: BLE001
            code = 1
        self.stop(code)

    def _in_recorder(self) -> bool:
        return _get_ident() in self._busy

    def _on_output(self, sid: str, text: str) -> None:
        # output after --max-steps truncation is still recorded (frame 0)
        if self._off and (self._stopped or not self._truncated):
            return
        tid = _get_ident()
        if tid in self._busy:
            return
        self._busy.add(tid)
        try:
            stack = self._ctx(tid)
            if stack is None:  # threads=main, another thread: frame 0, written by the main thread
                self._foreign.append((sid, text))
            else:
                fid = stack[-1].fid if stack else 0
                lock = self._lock
                if lock is not None:
                    lock.acquire()
                try:
                    if self._foreign and lock is None:
                        self._flush_pend_locked()
                    p = self._pend
                    if p is not None and p[1] == fid and p[2] == sid and self._pend_tid == tid and len(p[3]) < 8192:
                        p[3] += text
                    else:
                        if p is not None:
                            self._write(p, self._pend_tid)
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


# ---------------------------------------------------------------- module API
_REC = None


def active():
    """The running settrace recorder in this process, if any."""
    return _REC


def start(out_dir: str | None = None, root: str | None = None, opts: dict | None = None, *,
          path: str | None = None):
    """Start recording this process with sys.settrace. Idempotent. Same
    arguments, environment variables and output file naming as
    :func:`forkpoint.record.recorder.start`. Returns the recorder or None
    when there is nothing to do."""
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
        os.makedirs(out_dir, exist_ok=True)
        ordinal = claim_ordinal(out_dir)
        ext = ".fptrace.gz" if opts.get("gzip") else ".fptrace"
        path = os.path.join(out_dir, "p%d-%d%s" % (ordinal, os.getpid(), ext))
    rec = SettraceRecorder(path, root, opts, ordinal)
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
