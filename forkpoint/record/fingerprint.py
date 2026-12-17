"""Value fingerprints: value -> compact JSON-able encoding ("enc").

``encode(v)`` returns either

* a ``str`` -- the full ``repr(v)`` when ``v`` is a scalar (None, bool, int,
  float, complex, str, bytes) and the repr is at most ``repr_len`` chars; or
* a ``list`` ``[display, hash12, typetag]`` where ``display`` is a bounded,
  address-scrubbed repr (truncated with '…' to ``repr_len``), ``hash12`` is
  ``blake2b(canonical(v), digest_size=6).hexdigest()`` (12 hex chars) and
  ``typetag`` is ``type(v).__name__`` (e.g. 'set', 'dict', 'Entry').

Display and hash have DIFFERENT bounds (docs/INTERFACES.md D11):

* ``display`` is bounded by ``repr_len`` characters, ``max_elems`` elements
  per container and ``max_depth`` nesting levels.
* the hash covers the WHOLE content of every container with at most
  ``LARGE_CONTAINER`` (10,000) elements, nested up to ``HASH_DEPTH`` (12)
  levels, within a per-value budget of ``ELEM_BUDGET`` (20,000) visited
  elements. So two values that differ anywhere (element 150 of a list, key 99
  of a dict, depth 5) hash differently. Only bigger values are approximate:
  containers with more than LARGE_CONTAINER elements are hashed from their
  length plus a sample (first/last/strided elements; for sets that sample is
  iteration-order dependent), and a value whose content exceeds the budget
  hashes the exhausted parts as '…'.

``canonical(v)`` is the deterministic string that is hashed:

* scalars: ``repr`` (floats ``repr``; ints beyond the str-digit limit ``hex``;
  str/bytes longer than 2048 chars by digest);
* list/tuple (and subclasses): ``name[n]<digest of the element canonicals
  in order>``;
* dict: ``name{n}<sum of item digests>`` -- order-invariant, so equal dicts
  hash equal whatever their insertion order;
* set/frozenset: ``name{n}<sum of element digests>`` -- order-invariant, so
  equal contents hash equal regardless of PYTHONHASHSEED;
* instances whose type has no custom ``__repr__`` and which carry
  python-level state (``__dict__``/``__slots__``) become
  ``ClassName{field:canonical,...}`` (fields sorted);
* everything else (including instances with a custom ``__repr__``):
  ``repr()`` with ``0x[0-9a-f]{6,}`` replaced by ``0x…``;
* objects of the threading / _thread / multiprocessing / concurrent.futures
  / asyncio modules (thread idents, pids and OS handles in their repr or
  state differ between two runs of the same program): ``repr()`` with every
  digit run replaced by ``#`` (round 2; the display is unchanged);
* ``threading.Thread`` instances (subclasses included): their class, name
  (digit runs as ``#``), whether ``start()`` has run, the daemon flag,
  its target/args/kwargs (remembered from the first look, since ``run()``
  deletes them when the thread ends) and the fields a subclass adds. Not their repr: once ``start()`` returned,
  whether the thread is still running or already finished is scheduling,
  not behaviour (and on 3.12 the repr of a running thread would block on
  its state lock, so it would fall back to a field dump).

``repr()`` of an object is called at most ONCE per encode; display and hash
use the same result. Inside a recording process (``enable_repr_cache``) a
module-level cache (``_REPR_CACHE``, see ``_Ctx.repr_of``), keyed by ``id``,
also reuses texts across encodes, but only for the very object they were
made for: every entry holds a weak reference to its object, and an entry
whose referent is dead or another object is ignored (CPython recycles the
ids of freed objects). Within one observation (``next_epoch``) an entry is
reused if its weak reference is alive and is the object (objects without
weakref support: same id, type and observation). Across observations only
results of a Python-level ``__repr__`` (``_py_repr``: user code with
possible side effects) are reused, while the weak reference is alive and the
object's change signature (``quick_state``, taken after the call) is
unchanged; C-level reprs (``TextIOWrapper``, default ``<object at 0x…>``)
are recomputed once per observation, since they can show state the
signature does not cover. So a user ``__repr__`` runs at most once per
distinct observed state of a weak-referenceable signable object, and at
most once per observation otherwise.

Display rules: exact list/tuple/dict/set render repr-like. Container
SUBCLASSES whose type defines its own ``__repr__`` (namedtuple, Counter,
OrderedDict, defaultdict ...) use that repr when they have at most
``max_elems`` elements (bigger ones render structurally as ``Name(...)``).
Plain instances without a custom repr render as ``<Entry expires=1.0 key='a'>``.

Never raises: any exception (any ``BaseException`` except
``KeyboardInterrupt``, so a user ``__repr__`` raising SystemExit cannot end
the program) yields ``['<unrepr-able T>', hash, 'T']``.

Change tracking for the recorder (``quick_state`` / ``state_unchanged`` /
``encode_tracked``): a cheap identity signature decides whether a value can
have changed since its last encoding, and appends / removals at the end of
flat lists, new keys in flat dicts and additions to flat sets are hashed
incrementally, so a loop that grows a container is linear, not quadratic.
Containers of 257..10,000 elements (EQUAL tier) are checked at their ends on
every observation and completely at an amortized budget per observation, so
a change in their middle may be seen a few observations late (bounded; see
quick_state and docs/INTERFACES.md D10).
"""

from __future__ import annotations

import sys as _sys
from itertools import compress, islice

try:  # C modules only: recording must preload as little as possible into the program
    from _blake2 import blake2b
except ImportError:  # pragma: no cover
    from hashlib import blake2b
from _operator import is_ as _is, is_not as _is_not
from _thread import get_ident as _get_ident
from _weakref import ref as _wref

ELLIPSIS = "…"
#: containers with more elements than this are hashed from a sample
LARGE_CONTAINER = 10_000
#: elements (scalars and nodes) visited per value when hashing
ELEM_BUDGET = 20_000
#: kept for backward compatibility (older docs name the budget NODE_BUDGET)
NODE_BUDGET = ELEM_BUDGET
#: nesting depth covered by the hash
HASH_DEPTH = 12
#: elements taken from each end (and strided) for containers > LARGE_CONTAINER
SAMPLE = 16
_LONG_STR_CANON = 2048  # strings longer than this are canonicalized by digest
_MASK64 = (1 << 64) - 1
_SEP = "\x1f"

_SCALAR_TYPES = frozenset({type(None), bool, int, float, complex, str, bytes})
#: types whose encoding never changes while the object identity is unchanged
_STABLE_TYPES = frozenset(
    {
        type(_sys),  # module
        type(lambda: 0),  # function
        type(len),  # builtin function
        type((lambda: 0).__code__),  # code
        type,
        type(Ellipsis),
        type(NotImplemented),
        range,
    }
)
_BASE_REPRS = {list: list.__repr__, tuple: tuple.__repr__, dict: dict.__repr__, set: set.__repr__,
               frozenset: frozenset.__repr__}
_CONTAINERS = (dict, list, tuple, set, frozenset)


_HEX = frozenset("0123456789abcdefABCDEF")


def scrub(s: str) -> str:
    """Replace memory addresses (0x + 6 or more hex digits) by '0x…'
    (same result as ``re.sub(r"0x[0-9a-fA-F]{6,}", "0x…", s)``, without
    importing ``re`` into the recorded program)."""
    i = s.find("0x")
    if i < 0:
        return s
    out = []
    pos = 0
    n = len(s)
    hexd = _HEX
    while i >= 0:
        j = i + 2
        while j < n and s[j] in hexd:
            j += 1
        if j - i - 2 >= 6:
            out.append(s[pos:i])
            out.append("0x" + ELLIPSIS)
            pos = j
            i = s.find("0x", j)
        else:
            i = s.find("0x", i + 2)
    if not out:
        return s
    out.append(s[pos:])
    return "".join(out)


def hash12(text: str) -> str:
    return blake2b(text.encode("utf-8", "surrogatepass"), digest_size=6).hexdigest()


def _dig(text: str) -> int:
    return int.from_bytes(blake2b(text.encode("utf-8", "surrogatepass"), digest_size=8).digest(), "little")


def is_identity_stable(v: object) -> bool:
    """True when v's encoding cannot change while ``id(v)`` is unchanged
    (immutable scalars, small tuples of scalars, functions, classes, modules).
    The recorder skips re-encoding such values when their identity is unchanged."""
    t = type(v)
    if t in _SCALAR_TYPES or t in _STABLE_TYPES:
        return True
    if t is tuple and len(v) <= 8:  # type: ignore[arg-type]
        return all(type(x) in _SCALAR_TYPES for x in v)  # type: ignore[union-attr]
    return False


def _typename(v: object) -> str:
    try:
        return type(v).__name__
    except BaseException:  # noqa: BLE001
        return "?"


def _scalar_repr(v: object) -> str:
    if type(v) is int:
        try:
            return repr(v)
        except ValueError:  # exceeds int max str digits
            return f"<int {v.bit_length()} bits>"  # type: ignore[union-attr]
    return repr(v)


def _scalar_canon(v: object) -> str:
    t = type(v)
    if t is int:
        try:
            return repr(v)
        except ValueError:
            return hex(v)  # type: ignore[arg-type]
    if t is str and len(v) > _LONG_STR_CANON:  # type: ignore[arg-type]
        return f"str#{len(v)}#" + hash12(v)  # type: ignore[arg-type]
    if t is bytes and len(v) > _LONG_STR_CANON:  # type: ignore[arg-type]
        return f"bytes#{len(v)}#" + blake2b(v, digest_size=6).hexdigest()  # type: ignore[arg-type]
    return repr(v)


def _has_custom_repr(t: type) -> bool:
    try:
        return t.__repr__ is not object.__repr__
    except BaseException:  # noqa: BLE001
        return True


def _own_container_repr(t: type) -> bool:
    """True for a container subclass whose type defines its own __repr__."""
    for base, r in _BASE_REPRS.items():
        if issubclass(t, base):
            try:
                return t.__repr__ is not r
            except BaseException:  # noqa: BLE001
                return False
    return False


def _has_slots(t: type) -> bool:
    try:
        return any("__slots__" in k.__dict__ for k in t.__mro__[:-1])
    except BaseException:  # noqa: BLE001
        return True


#: threads currently running user code on behalf of the recorder (a user
#: ``__repr__`` / ``__str__``): output written meanwhile is a side effect of
#: recording and is swallowed by the stdio tap (``in_user_repr``)
_REPR_THREADS: set = set()


def in_user_repr() -> bool:
    """True while the calling thread runs a user ``__repr__`` for the recorder."""
    return bool(_REPR_THREADS) and _get_ident() in _REPR_THREADS


def user_repr(fn, v):
    """``fn(v)`` (``repr`` / ``str`` of a program object) marked as recorder
    work, so its writes are swallowed (D8). Exceptions propagate."""
    tid = _get_ident()
    nested = tid in _REPR_THREADS
    if not nested:
        _REPR_THREADS.add(tid)
    try:
        return fn(v)
    finally:
        if not nested:
            _REPR_THREADS.discard(tid)


_LOCK_TYPES: tuple = ()
_RLOCK_TYPES: tuple = ()
try:  # C types only (no ``threading`` import into the recorded program)
    import _thread as _thr

    _LOCK_TYPES = (type(_thr.allocate_lock()),)
    _RLOCK_TYPES = (_thr.RLock,) if hasattr(_thr, "RLock") else ()
except Exception:  # pragma: no cover
    pass


def _lock_busy(x: object) -> bool:
    """True when ``x`` is a lock the calling thread could block on: a held
    non-reentrant lock (``threading.Lock``: the owner is unknown, it may be
    this thread), an ``RLock`` held by another thread, or a Condition /
    Semaphore wrapping one of those."""
    t = type(x)
    try:
        if t in _LOCK_TYPES:
            return bool(x.locked())
        if t in _RLOCK_TYPES:
            return bool(x._is_owned()) is False and _rlock_held(x)
        mod = getattr(t, "__module__", None)
        if mod == "threading":
            inner = getattr(x, "_lock", None) if t.__name__ == "Condition" else None
            if inner is not None and inner is not x:
                return _lock_busy(inner)
            if t.__name__ in ("Semaphore", "BoundedSemaphore"):
                return getattr(x, "_value", 1) <= 0
    except BaseException:  # noqa: BLE001
        return False
    return False


def _rlock_held(x) -> bool:
    try:
        r = repr(x)  # C repr: "<locked _thread.RLock object owner=... count=1 at 0x...>"
        return r.startswith("<locked")
    except BaseException:  # noqa: BLE001
        return False


def repr_would_block(v: object) -> bool:
    """True when running ``v``'s own ``__repr__`` could deadlock the program:
    a lock held right now is stored on the instance (``self._lock`` taken by
    the method being recorded, and again by ``__repr__``), or is a global the
    ``__repr__`` function names. Such objects are displayed by their fields
    instead (``<Stats _lock=<locked …> hits=1 misses=0>``)."""
    try:
        d = object.__getattribute__(v, "__dict__")
    except BaseException:  # noqa: BLE001
        d = None
    try:
        if isinstance(d, dict):
            for x in dict.values(d):
                if _lock_busy(x):
                    return True
        fn = getattr(type(v).__repr__, "__func__", type(v).__repr__)
        code = getattr(fn, "__code__", None)
        g = getattr(fn, "__globals__", None)
        if code is not None and isinstance(g, dict):
            for name in code.co_names:
                x = g.get(name)
                if x is not None and _lock_busy(x):
                    return True
    except BaseException:  # noqa: BLE001
        return False
    return False


def _instance_fields(v: object) -> list[tuple[str, object]] | None:
    """Python-level state of an instance (sorted), or None if it has none."""
    out: dict[str, object] = {}
    try:
        d = object.__getattribute__(v, "__dict__")
        if isinstance(d, dict):
            for k, val in dict.items(d):
                out[str(k)] = val
    except Exception:
        pass
    try:
        for klass in type(v).__mro__:
            slots = klass.__dict__.get("__slots__", ())
            if isinstance(slots, str):
                slots = (slots,)
            for s in slots:
                if s in ("__dict__", "__weakref__") or s in out:
                    continue
                try:
                    out[s] = object.__getattribute__(v, s)
                except Exception:
                    pass
    except Exception:
        pass
    if not out:
        return None
    return sorted(out.items())


#: modules whose objects carry per-process identities (thread idents, pids, OS handles) in their
#: repr / state: their hash is their repr with every digit run replaced by '#', so two runs of the
#: same program compare equal (``<Thread(Thread-1, stopped 2836)>``, ``<Process ... pid=408>``)
_RUNTIME_MODULES = ("threading", "_thread", "multiprocessing", "concurrent.futures", "asyncio")


def _is_runtime(t: type) -> bool:
    try:
        mod = t.__module__
    except BaseException:  # noqa: BLE001
        return False
    if type(mod) is not str:
        return False
    for p in _RUNTIME_MODULES:
        if mod == p or mod.startswith(p + "."):
            return True
    return False


_THREAD_BASE: list = []  # [frozenset of the fields every Thread instance has], filled lazily
_THREAD_CALL: dict = {}  # id(thread) -> (weakref, canon of target/args/kwargs)


def _is_thread(t: type, th) -> bool:
    try:
        return issubclass(t, th.Thread)
    except BaseException:  # noqa: BLE001
        return False


def _thread_canon(v: object, th, depth: int, ctx) -> str | None:
    """A thread as the program made it: class, name, started or not, daemon, and
    the fields a subclass adds. Read from its ``__dict__``, so no property or
    lock is touched; None (use the generic path) if it does not look like one."""
    try:
        d = object.__getattribute__(v, "__dict__")
        if not isinstance(d, dict):
            return None
        ev = dict.get(d, "_started")
        flag = None if ev is None else object.__getattribute__(ev, "__dict__").get("_flag")
        if type(flag) is not bool:
            return None
        name = dict.get(d, "_name")
        if not _THREAD_BASE:
            _THREAD_BASE.append(frozenset(th.Thread(name="fp", daemon=True).__dict__))
        base = _THREAD_BASE[0]
        extra = sorted((str(n), val) for n, val in dict.items(d) if n not in base)
        parts = [f"{n}:{_canon(val, depth + 1, ctx)}" for n, val in extra] if depth < HASH_DEPTH else []
        # target/args/kwargs: Thread.run() deletes them when the thread ends, so
        # they are remembered from the first look that still finds them
        call = ""
        k = id(v)
        if "_target" in d:
            call = (f"call:{_canon(dict.get(d, '_target'), depth + 1, ctx)}"
                    f"({_canon(dict.get(d, '_args'), depth + 1, ctx)},"
                    f"{_canon(dict.get(d, '_kwargs'), depth + 1, ctx)})")
            if len(_THREAD_CALL) >= 4096:
                _THREAD_CALL.clear()
            _THREAD_CALL[k] = (_wref(v), call)
        else:
            ent = _THREAD_CALL.get(k)
            if ent is not None and ent[0]() is v:
                call = ent[1]
        state = "started" if flag else "initial"
        daemon = " daemon" if dict.get(d, "_daemonic") is True else ""
        return (f"{_typename(v)}<thread {_digits_out(name) if type(name) is str else '?'} "
                f"{state}{daemon}>" + call + ("{" + ",".join(parts) + "}" if parts else ""))
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return None


def _digits_out(s: str) -> str:
    out = []
    prev = False
    for ch in s:
        d = "0" <= ch <= "9"
        if d:
            if not prev:
                out.append("#")
        else:
            out.append(ch)
        prev = d
    return "".join(out)


def _is_plain_instance(v: object) -> bool:
    t = type(v)
    if t in _SCALAR_TYPES or t in _STABLE_TYPES:
        return False
    if isinstance(v, (dict, list, tuple, set, frozenset, BaseException)):
        return False
    mod = getattr(t, "__module__", "builtins")
    return mod != "builtins"


#: Cross-encode repr cache (round 3; identity-checked since the acceptance
#: review): id(obj) -> (type, signature, epoch, text, weakref or None).
#: ``signature`` is quick_state AFTER the repr call, taken only for a type with a
#: Python-level __repr__ (``_py_repr``) and an object with a live weak reference;
#: it is None otherwise. An entry is reused only when its type is the object's
#: type and its weak reference (when it has one) still points at THIS object --
#: ids are recycled once an object dies, so id + type + field identities alone
#: once served a closed file's name for a new file -- and then either within the
#: same epoch (one recorder observation: ``next_epoch()`` is called once per
#: delta) or, across epochs, while the signature is unchanged. So a user
#: ``__repr__`` runs at most once per distinct observed state of a signable,
#: weak-referenceable object, and at most once per observation otherwise
#: (C-level reprs, unsignable or non-weakrefable objects), whatever the number of
#: frames / containers / names that reference the object. Bounded (cleared when
#: REPR_CACHE_MAX entries). Never reuse by id without the identity check.
_REPR_CACHE: dict = {}
REPR_CACHE_MAX = 8192
_EPOCH = [0]
#: the cache is used only inside a recording process (``enable_repr_cache``),
#: where every encoded object stays alive during its observation; a plain
#: ``encode`` call elsewhere never consults it (no id-reuse surprises)
_REPR_ON = [False]


#: type -> True when its __repr__ is written in Python (user code that may have
#: side effects). Only those reprs are reused across observations.
_PY_REPR: dict = {}


def _py_repr(t: type) -> bool:
    b = _PY_REPR.get(t)
    if b is None:
        b = _PY_REPR[t] = getattr(getattr(t, "__repr__", None), "__code__", None) is not None
    return b


#: instance size of a pure-Python class (managed __dict__ / weakref); a bigger
#: instance has C-level storage inherited from a builtin or extension base
_PLAIN_SIZE = type("_PlainProbe", (), {}).__basicsize__


def _c_repr(t: type) -> bool:
    """True when t's __repr__ is implemented in C and is not object's default
    (an io object, functools.partial): its text may show state outside __dict__."""
    r = getattr(t, "__repr__", None)
    return r is not object.__repr__ and getattr(r, "__code__", None) is None


def _alive_ref(v: object):
    """A weak reference to v, or None when v does not support weak references."""
    try:
        return _wref(v)
    except TypeError:
        return None


def enable_repr_cache(on: bool = True) -> None:
    _REPR_ON[0] = bool(on)
    _REPR_CACHE.clear()


def next_epoch() -> None:
    """Start a new observation for the repr cache (the recorder calls this
    once per event that encodes values)."""
    _EPOCH[0] += 1


class _Blocked(Exception):
    """repr_of: the object's own __repr__ would wait for a held lock."""


def _fields_text(v: object, ctx) -> str:
    """Display of an instance by its fields (used instead of a __repr__ that
    would block): ``<Stats _lock=<locked _thread.lock …> hits=1 misses=0>``."""
    flds = _instance_fields(v) or []
    out = _Out(240)
    out.add("<" + _typename(v))
    for k, val in flds[:16]:
        if not out.add(f" {k}="):
            break
        if _is_plain_instance(val):
            out.add("<" + _typename(val) + ">")
        else:
            _disp(val, out, 3, 16, 2, ctx)
    out.add(">")
    return scrub("".join(out.parts))


class _Ctx:
    """Per-encode state: hash budget, cycle path, repr cache (repr once)."""

    __slots__ = ("left", "path", "reprs")

    def __init__(self) -> None:
        self.left = ELEM_BUDGET
        self.path: set = set()
        self.reprs: dict = {}

    def repr_of(self, v: object) -> str:
        k = id(v)
        r = self.reprs.get(k)
        if r is None:
            t = type(v)
            on = _REPR_ON[0]
            ent = _REPR_CACHE.get(k) if on else None
            # an entry is reused only for the very object it was made for: ids are
            # recycled once an object dies, so identity is checked through a weak
            # reference (entries for objects without weakref support live one epoch)
            if ent is not None and ent[0] is t and (ent[4] is None or ent[4]() is v) and (
                    ent[2] == _EPOCH[0] or (ent[1] is not None and state_unchanged(ent[1], v))):
                r = ent[3]
            else:
                try:
                    if _is_plain_instance(v) and repr_would_block(v):
                        raise _Blocked
                    r = scrub(user_repr(repr, v))
                    if type(r) is not str:
                        r = f"<unrepr-able {_typename(v)}>"
                except KeyboardInterrupt:
                    raise
                except _Blocked:
                    r = _fields_text(v, self)
                    self.reprs[k] = r
                    return r  # never cached: the lock is released later
                except BaseException:  # noqa: BLE001 - user __repr__ may raise anything
                    r = f"<unrepr-able {_typename(v)}>"
                if not on:
                    self.reprs[k] = r
                    return r
                if len(_REPR_CACHE) >= REPR_CACHE_MAX:
                    _REPR_CACHE.clear()
                # the signature is taken AFTER the call, so a __repr__ that mutates its
                # object (a counter) settles instead of being called again on every step
                # Across observations only Python-level __repr__ results are reused
                # (the side-effect concern); C reprs can show state the signature
                # does not cover (an io object's name) and are recomputed. Reuse
                # also needs a live weak reference proving it is the same object.
                ref = _alive_ref(v)
                sig = quick_state(v) if (ref is not None and _py_repr(t)) else None
                _REPR_CACHE[k] = (t, sig, _EPOCH[0], r, ref)
            self.reprs[k] = r
        return r


# ----------------------------------------------------------------- canonical
def canonical(v: object, max_elems: int = 64, max_depth: int = 3) -> str:
    """Deterministic canonical string of v (see module docstring). The
    ``max_elems``/``max_depth`` arguments bound the DISPLAY only and are
    accepted for backward compatibility."""
    try:
        return _canon(v, 0, _Ctx())
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return f"<unrepr-able {_typename(v)}>"


def _seq_parts(it, depth: int, ctx: _Ctx) -> list:
    parts = []
    app = parts.append
    left = ctx.left
    for x in it:
        tx = type(x)
        if tx is float or tx is bool or x is None:
            left -= 1
            app(repr(x) if left >= 0 else ELLIPSIS)
        elif tx in _SCALAR_TYPES:
            left -= 1
            app(_scalar_canon(x) if left >= 0 else ELLIPSIS)
        else:
            ctx.left = left
            app(_canon(x, depth, ctx))
            left = ctx.left
    ctx.left = left
    return parts


def _feed(h, parts: list) -> None:
    if parts:
        h.update((_SEP.join(parts) + _SEP).encode("utf-8", "surrogatepass"))


def _canon(v, depth: int, ctx: _Ctx) -> str:
    t = type(v)
    if t in _SCALAR_TYPES:
        ctx.left -= 1
        return _scalar_canon(v) if ctx.left >= 0 else ELLIPSIS
    ctx.left -= 1
    if ctx.left < 0:
        return ELLIPSIS
    name = _typename(v)
    if isinstance(v, _CONTAINERS):
        if isinstance(v, dict):
            n = dict.__len__(v)
        elif isinstance(v, list):
            n = list.__len__(v)
        elif isinstance(v, tuple):
            n = tuple.__len__(v)
        elif isinstance(v, set):
            n = set.__len__(v)
        else:
            n = frozenset.__len__(v)
        if depth >= HASH_DEPTH:
            return f"{name}#{n}{ELLIPSIS}"
        if id(v) in ctx.path:
            return "<cycle>"
        ctx.path.add(id(v))
        try:
            return _canon_container(v, name, n, depth + 1, ctx)
        finally:
            ctx.path.discard(id(v))
    th = _sys.modules.get("threading")
    if th is not None and _is_thread(t, th):
        c = _thread_canon(v, th, depth, ctx)
        if c is not None:
            return c
    if _is_runtime(t):
        return _digits_out(ctx.repr_of(v))
    if _is_plain_instance(v) and not _has_custom_repr(t) and depth < HASH_DEPTH:
        flds = _instance_fields(v)
        if flds is not None:
            if id(v) in ctx.path:
                return "<cycle>"
            ctx.path.add(id(v))
            try:
                parts = [f"{k}:{_canon(val, depth + 1, ctx)}" for k, val in flds]
                return name + "{" + ",".join(parts) + "}"
            finally:
                ctx.path.discard(id(v))
    r = ctx.repr_of(v)
    if len(r) > _LONG_STR_CANON:
        return f"repr#{len(r)}#" + hash12(r)
    return r


def _sample_seq(v, n: int) -> list:
    step = max(1, n // SAMPLE)
    get = list.__getitem__ if isinstance(v, list) else tuple.__getitem__
    return list(get(v, slice(0, SAMPLE))) + list(get(v, slice(n - SAMPLE, n))) + list(get(v, slice(0, n, step)))


def _canon_container(v, name: str, n: int, d1: int, ctx: _Ctx) -> str:
    if isinstance(v, (list, tuple)):
        h = blake2b(digest_size=8)
        if n > LARGE_CONTAINER:  # approximate: length + sample
            _feed(h, _seq_parts(_sample_seq(v, n), d1, ctx))
            return f"{name}[{n}~]{h.hexdigest()}"
        _feed(h, _seq_parts(list.__iter__(v) if isinstance(v, list) else tuple.__iter__(v), d1, ctx))
        return f"{name}[{n}]{h.hexdigest()}"
    if isinstance(v, dict):
        if n > LARGE_CONTAINER:  # approximate: insertion-order sample
            items = list(islice(dict.items(v), SAMPLE)) + list(islice(reversed(dict.items(v)), SAMPLE))
            h = blake2b(digest_size=8)
            _feed(h, [f"{_canon(k, d1, ctx)}\x1e{_canon(x, d1, ctx)}" for k, x in items])
            return f"{name}{{{n}~}}{h.hexdigest()}"
        total = 0
        for k, x in dict.items(v):
            total += _dig(f"{_canon(k, d1, ctx)}\x1e{_canon(x, d1, ctx)}")
        if ctx.left < 0:  # exhausted inside: placeholder (order-independent decision)
            ctx.left = -1
            return f"{name}{{{n}}}{ELLIPSIS}"
        return f"{name}{{{n}}}{total & _MASK64:016x}"
    # set / frozenset
    it = set.__iter__(v) if isinstance(v, set) else frozenset.__iter__(v)
    if n > LARGE_CONTAINER:  # approximate and iteration-order dependent
        h = blake2b(digest_size=8)
        _feed(h, _seq_parts(islice(it, SAMPLE), d1, ctx))
        return f"{name}{{{n}~}}{h.hexdigest()}"
    total = 0
    for x in it:
        total += _dig(_canon(x, d1, ctx))
    if ctx.left < 0:
        ctx.left = -1
        return f"{name}{{{n}}}{ELLIPSIS}"
    return f"{name}{{{n}}}{total & _MASK64:016x}"


# ----------------------------------------------------------------- display
class _Out:
    __slots__ = ("parts", "length", "limit")

    def __init__(self, limit: int) -> None:
        self.parts: list[str] = []
        self.length = 0
        self.limit = limit

    def add(self, s: str) -> bool:
        self.parts.append(s)
        self.length += len(s)
        return self.length <= self.limit

    @property
    def full(self) -> bool:
        return self.length > self.limit


def display(v: object, repr_len: int = 120, max_elems: int = 64, max_depth: int = 3) -> str:
    """Bounded, address-scrubbed repr-like display string (<= repr_len chars,
    '…' marks truncation)."""
    try:
        return _display(v, repr_len, max_elems, max_depth, _Ctx())
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return f"<unrepr-able {_typename(v)}>"


_PLAIN_SCALARS = frozenset({int, float, bool, type(None)})
_PLAIN_CONTAINERS = frozenset({list, tuple, dict, set, frozenset})
#: elements a plain value (``_plain``) may have in all for the repr() fast path
_PLAIN_MAX = 512


def _plain(v, depth: int, max_elems: int, max_depth: int, slen: int, budget: list, path: list) -> bool:
    """True when ``_disp`` would show ``v`` exactly as ``repr(v)`` does (cut
    the same way): ints / floats / bools / None, str / bytes of at most
    ``slen`` characters, and exact builtin containers of such values with at
    most ``max_elems`` elements, displayed whole at their depth (< max_depth),
    without cycles, ``_PLAIN_MAX`` elements in all."""
    t = type(v)
    if t in _PLAIN_SCALARS:
        return True
    if t is str or t is bytes:
        return len(v) <= slen  # type: ignore[arg-type]
    if t not in _PLAIN_CONTAINERS:
        return False
    n = len(v)  # type: ignore[arg-type]
    if not n:
        return True
    if n > max_elems or depth >= max_depth:
        return False
    budget[0] -= n
    if budget[0] < 0:
        return False
    for p in path:
        if p is v:
            return False
    path.append(v)
    try:
        if t is dict:
            for k, x in dict.items(v):  # type: ignore[arg-type]
                if not (_plain(k, depth + 1, max_elems, max_depth, slen, budget, path)
                        and _plain(x, depth + 1, max_elems, max_depth, slen, budget, path)):
                    return False
            return True
        if set(map(type, v)) <= _PLAIN_SCALARS:  # type: ignore[call-overload]
            return True
        for x in v:  # type: ignore[attr-defined]
            if not _plain(x, depth + 1, max_elems, max_depth, slen, budget, path):
                return False
        return True
    finally:
        path.pop()


def _plain_canon(v) -> str:
    """``_canon(v, 0, _Ctx())`` for a value ``_plain`` accepted (no budget
    exhaustion, no cycles, no instances): the same text, without the
    per-element Python dispatch."""
    t = type(v)
    if t is float or t is bool or v is None:
        return repr(v)
    if t is int or t is str or t is bytes:
        return _scalar_canon(v)
    n = len(v)
    name = t.__name__
    if t is list or t is tuple:
        parts = None
        if set(map(type, v)) <= _PLAIN_SCALARS:
            try:
                parts = list(map(repr, v))
            except ValueError:  # an int beyond the str-digits limit: _scalar_canon's hex()
                parts = None
        if parts is None:
            parts = list(map(_plain_canon, v))
        h = blake2b(digest_size=8)
        _feed(h, parts)
        return f"{name}[{n}]{h.hexdigest()}"
    if t is dict:
        total = 0
        for k, x in dict.items(v):
            total += _dig(f"{_plain_canon(k)}\x1e{_plain_canon(x)}")
        return f"{name}{{{n}}}{total & _MASK64:016x}"
    total = 0
    for x in v:
        total += _dig(_plain_canon(x))
    return f"{name}{{{n}}}{total & _MASK64:016x}"


def _display(v, repr_len: int, max_elems: int, max_depth: int, ctx: _Ctx) -> str:
    if type(v) in _PLAIN_CONTAINERS:
        # fast path (fixer round 5): builtin containers of plain scalars display as their repr()
        try:
            if _plain(v, 0, max_elems, max(1, max_depth), repr_len, [_PLAIN_MAX], []):
                s = repr(v)
                return s if len(s) <= repr_len else s[: max(1, repr_len - 1)] + ELLIPSIS
        except (ValueError, RecursionError):  # an int beyond the str-digits limit
            pass
    out = _Out(repr_len + 1)
    _disp(v, out, 0, max_elems, max(1, max_depth), ctx)
    s = "".join(out.parts)
    if len(s) > repr_len:
        s = s[: max(1, repr_len - 1)] + ELLIPSIS
    return s


def _clen(v) -> int:
    if isinstance(v, dict):
        return dict.__len__(v)
    if isinstance(v, list):
        return list.__len__(v)
    if isinstance(v, tuple):
        return tuple.__len__(v)
    if isinstance(v, set):
        return set.__len__(v)
    return frozenset.__len__(v)


def _disp(v, out: _Out, depth: int, max_elems: int, max_depth: int, ctx: _Ctx) -> None:
    if out.full:
        return
    t = type(v)
    if t in _SCALAR_TYPES:
        if (t is str or t is bytes) and len(v) > out.limit:
            out.add(repr(v[: out.limit]))
        else:
            out.add(_scalar_repr(v))
        return
    if isinstance(v, _CONTAINERS):
        if t not in _BASE_REPRS and _own_container_repr(t) and _clen(v) <= max_elems:
            out.add(ctx.repr_of(v))  # namedtuple / Counter / OrderedDict ...: their own repr
            return
        if id(v) in ctx.path:
            out.add("[...]" if isinstance(v, list) else "{...}")
            return
        if depth >= max_depth and _clen(v):
            out.add(("[" if isinstance(v, list) else "(" if isinstance(v, tuple) else "{") + ELLIPSIS
                    + ("]" if isinstance(v, list) else ")" if isinstance(v, tuple) else "}"))
            return
        ctx.path.add(id(v))
        try:
            _disp_container(v, out, depth, max_elems, max_depth, ctx)
        finally:
            ctx.path.discard(id(v))
        return
    if _is_plain_instance(v) and not _has_custom_repr(t):
        flds = _instance_fields(v)
        if flds is not None and depth <= 2 and id(v) not in ctx.path:
            ctx.path.add(id(v))
            try:
                out.add("<" + _typename(v))
                for k, val in flds[:max_elems]:
                    if not out.add(f" {k}="):
                        return
                    _disp(val, out, depth + 1, max_elems, max_depth, ctx)
                out.add(">")
            finally:
                ctx.path.discard(id(v))
            return
    out.add(ctx.repr_of(v))


def _disp_container(v, out: _Out, depth: int, max_elems: int, max_depth: int, ctx: _Ctx) -> None:
    t = type(v)
    exact = t in _BASE_REPRS
    prefix = "" if exact and t is not frozenset else _typename(v) + "("
    suffix = "" if not prefix else ")"
    n = _clen(v)
    if isinstance(v, (set, frozenset)) and n == 0:
        out.add(_typename(v) + "()")
        return
    if isinstance(v, dict):
        open_, close = "{", "}"
        items = dict.items(v)
    elif isinstance(v, list):
        open_, close = "[", "]"
        items = list.__iter__(v)
    elif isinstance(v, tuple):
        open_, close = "(", ",)" if n == 1 else ")"
        items = tuple.__iter__(v)
    else:
        open_, close = "{", "}"
        items = set.__iter__(v) if isinstance(v, set) else frozenset.__iter__(v)
    out.add(prefix + open_)
    for i, item in enumerate(items):
        if i:
            out.add(", ")
        if i >= max_elems or out.full:
            out.add(ELLIPSIS)
            break
        if isinstance(v, dict):
            k, val = item
            if type(k) in _SCALAR_TYPES and type(val) in _SCALAR_TYPES and type(k) is not str \
                    and type(val) is not str:
                out.add(f"{_scalar_repr(k)}: {_scalar_repr(val)}")
                continue
            _disp(k, out, depth + 1, max_elems, max_depth, ctx)
            out.add(": ")
            _disp(val, out, depth + 1, max_elems, max_depth, ctx)
        elif type(item) is int or type(item) is float or item is None or type(item) is bool:
            out.add(_scalar_repr(item))
        else:
            _disp(item, out, depth + 1, max_elems, max_depth, ctx)
    out.add(close + suffix)


# ------------------------------------------------------------------ encode
def _encode_scalar(v, t, repr_len: int):
    if t is int:
        try:
            r = repr(v)
        except ValueError:  # beyond sys.get_int_max_str_digits()
            return [_scalar_repr(v), hash12(hex(v)), "int"]
        if len(r) <= repr_len:
            return r
        return [r[: max(1, repr_len - 1)] + ELLIPSIS, hash12(r), "int"]
    long_sb = (t is str or t is bytes) and len(v) > repr_len
    r = repr(v[: repr_len + 2]) if long_sb else _scalar_repr(v)
    if len(r) <= repr_len and not long_sb:
        return r
    disp = r if len(r) <= repr_len else r[: max(1, repr_len - 1)] + ELLIPSIS
    return [disp, hash12(_scalar_canon(v)), t.__name__]


def _unrepr(v) -> list:
    name = _typename(v)
    s = f"<unrepr-able {name}>"
    return [s, hash12(s), name]


def encode(v: object, repr_len: int = 120, max_elems: int = 64, max_depth: int = 3):
    """Encode a value for the trace. Never raises. See module docstring."""
    try:
        t = type(v)
        if t in _SCALAR_TYPES:
            return _encode_scalar(v, t, repr_len)
        if t in _PLAIN_CONTAINERS:
            # fast path (fixer round 5): builtin containers of plain scalars (equal results)
            try:
                if _plain(v, 0, max_elems, max(1, max_depth), repr_len, [_PLAIN_MAX], []):
                    disp = repr(v)
                    if len(disp) > repr_len:
                        disp = disp[: max(1, repr_len - 1)] + ELLIPSIS
                    return [disp, hash12(_plain_canon(v)), t.__name__]
            except (ValueError, RecursionError):
                pass
        ctx = _Ctx()
        disp = _display(v, repr_len, max_elems, max_depth, ctx)
        ctx.path.clear()
        canon = _canon(v, 0, ctx)
        return [disp, hash12(canon), _typename(v)]
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001 - the recorder must never crash the program
        return _unrepr(v)


# ------------------------------------------------------------ change tracking
#: containers up to this size are checked by element identity on every event
EXACT_LIMIT = 256
#: EQUAL tier: elements compared at each end (lists/tuples, dicts) on every observation
EDGE = 16
#: EQUAL tier, amortized full verification (docs/INTERFACES.md D10): every
#: observation adds this many elements of credit; when the credit reaches the
#: container's length, all elements are compared (and the credit restarts at
#: 0). So every element is verified at least every ceil(n / budget)
#: observations at an amortized cost of ``budget`` element comparisons per
#: observation. Dicts and sets (~14 ns per element) get VERIFY_BUDGET; lists
#: and tuples (one C pointer comparison, ~1 ns) LIST_VERIFY_BUDGET, so lists
#: of up to 2,048 elements are still verified completely on every observation.
VERIFY_BUDGET = 256
LIST_VERIFY_BUDGET = 2048
#: incrementally hashed lists keep a copy of their blake2b state every
#: _CHECKPOINT elements, so removing elements at the end (pop, del xs[k:])
#: re-hashes fewer than _CHECKPOINT elements
_CHECKPOINT = 64
#: set growth by at most this many elements is first explained with the
#: frame's other locals (``hints``): ``seen.add(x)`` costs O(locals), not O(n)
_HINT_MAX = 8
#: hint types whose equality implies the same type (no 1 == 1.0 == True mix-up)
_HINT_TYPES = frozenset({str, bytes, int, type(None)})


def _stable_elem(x) -> bool:
    tx = type(x)
    return tx in _SCALAR_TYPES or tx in _STABLE_TYPES or is_identity_stable(x)


_FAST_STABLE = _SCALAR_TYPES | _STABLE_TYPES


def _all_stable(items) -> bool:
    """``all(map(_stable_elem, items))``, with a C-speed fast path: when every
    element's type is a scalar / stable type (the common case for big flat
    containers) no Python call per element is needed."""
    if set(map(type, items)) <= _FAST_STABLE:
        return True
    return all(map(_stable_elem, items))


_SIG_SUB_TYPES = (list, dict, set, frozenset, tuple)


class _Eq:
    """EQUAL-tier change signature (see quick_state). Mutable: it carries the
    verification credit, and the incremental encoder updates it in place
    (the recorder keeps one signature per variable and replaces it with the
    one ``encode_tracked`` returns). ``items``: own list copy (list), own set
    copy (set), the object itself (tuple / frozenset: immutable); ``keys`` /
    ``vals``: own list copies (dict)."""

    __slots__ = ("t", "items", "keys", "vals", "credit", "dirty")

    def __init__(self, t: type, items=None, keys=None, vals=None) -> None:
        self.t = t
        self.items = items
        self.keys = keys
        self.vals = vals
        self.credit = 0
        self.dirty = False  # a full comparison failed: the next incremental step re-verifies everything


#: nesting levels a change signature follows (containers of containers ...)
SIG_DEPTH = 6
#: element references a nested change signature may hold in all (EXACT parts count
#: their length, EQUAL / SAMPLED parts their per-observation work); beyond it the value
#: has no signature and is re-encoded when observed (bounded by ELEM_BUDGET)
SIG_BUDGET = 20_000


def quick_state(v: object, _nested=False, _budget=None):
    """Cheap change signature of a value (or None when none is possible).
    Three tiers (docs/INTERFACES.md D10):

    * EXACT, ``(type, items, subs)`` / ``(type, keys, values, subs)``: flat
      list/tuple/set/frozenset/dict with at most EXACT_LIMIT (256) elements,
      or an instance's ``__dict__`` (custom ``__repr__`` or not): references to
      every element, compared by identity on every observation. Elements must
      be identity-stable (scalars, functions, classes, modules); at the top
      level an element may also be an exact builtin container with its own
      nested signature.
    * EQUAL, an ``_Eq`` object: flat containers with up to LARGE_CONTAINER
      (10,000) identity-stable elements. Every observation compares the length
      and (lists/tuples, dicts: keys and values) the first and last EDGE (16)
      elements; a full comparison of all elements (list ``==`` of the element
      references: identity shortcut per element) runs whenever the
      verification credit (LIST_VERIFY_BUDGET = 2,048 elements per observation
      for lists, VERIFY_BUDGET = 256 for dicts and sets) reaches the length,
      so the cost is amortized O(budget) per observation, not O(n). Tuples and
      frozensets are immutable: the same object is unchanged. Limitations: a
      change that keeps the length and the end elements (``xs[5000] = 0``,
      ``counts[w] += 1`` for an old key, a set's ``discard(a); add(b)``) is seen
      at the next full comparison, that is within ceil(n / budget)
      observations of the variable (lists of <= 2,048 elements: at once);
      replacing an element by an EQUAL scalar of another type (1 -> 1.0 /
      True, 0.0 -> -0.0) is not seen until it changes again.
    * SAMPLED, ``("~", type, n, sample)`` / ``("~d", type, n, keys, values)``:
      bigger exact list/tuple/dict/set: the length plus the identities of a
      sample of elements (first/last 16, 32 strided; sets: first 32). In-place
      changes of unsampled elements are not detected.

    ``state_unchanged(state, v)`` True means the value's encoding cannot have
    changed (modulo the documented limitations). Holding references to
    identity-stable elements has no observable effect on the program.

    Nesting (fixer round 5): containers nested in containers get their own
    signatures (any tier) up to SIG_DEPTH levels, within SIG_BUDGET element
    references in all, so ``{"chunk": k, "counts": {3,000 entries}}`` or a
    list of such dicts is checked in O(budget) per observation instead of
    being re-encoded on every step (which made recording quadratic).
    Instances are signed at the top level only, as ``("@", weakref, (type,
    keys, values, subs))``: the signature holds only for the very object it
    was taken from (a new object with equal fields, e.g. a file object
    rebound in a loop, is a change), and instances whose type has a C-level
    ``__repr__`` other than object's (io objects, functools.partial) or a C
    base with its own storage (a deque / bytearray / array / StringIO
    subclass, even with a Python ``__repr__``) get no signature at all,
    because their text shows state outside ``__dict__``."""
    t = type(v)
    if _budget is None:
        _budget = [SIG_BUDGET]
    try:
        if t is list or t is tuple or t is set or t is frozenset:
            n = len(v)  # type: ignore[arg-type]
            if n > LARGE_CONTAINER:
                sample = _sample(v, t, n)
                if not _all_stable(sample):
                    return None
                _budget[0] -= len(sample)
                return ("~", t, n, sample) if _budget[0] >= 0 else None
            if n > EXACT_LIMIT:
                items = list(v) if t is list else set(v) if t is set else v  # type: ignore[call-overload]
                if not _all_stable(items):
                    return None
                if _nested:
                    _budget[0] -= 2 * EDGE + VERIFY_BUDGET
                    if _budget[0] < 0:
                        return None
                return _Eq(t, items)
            items = tuple(v)  # type: ignore[arg-type]
            _budget[0] -= n
            if _budget[0] < 0:
                return None
            subs = _subs(items, _nested, _budget)
            if subs is None:
                return None
            return (t, items, subs)
        if t is dict:
            d = v
        elif not _nested and _is_plain_instance(v) and not _has_slots(t):
            if _c_repr(t) or t.__basicsize__ > _PLAIN_SIZE:
                # its text comes from C-level state the fields do not show: a C repr
                # (io objects, partial), or a C base with its own storage (subclasses
                # of deque, bytearray, array, StringIO) whose contents change in place
                return None
            d = object.__getattribute__(v, "__dict__")
            if type(d) is not dict:
                return None
            ref = _alive_ref(v)
            if ref is None:
                return None
            inner = quick_state(d, False, _budget) if len(d) <= EXACT_LIMIT else None
            if inner is None or type(inner) is not tuple:
                return None
            # an instance's text depends on WHICH object it is (another object with
            # equal fields may display differently): bind the signature to v
            return ("@", ref, (t,) + inner[1:])
        else:
            return None
        n = len(d)  # type: ignore[arg-type]
        if n > LARGE_CONTAINER:
            if t is not dict:
                return None
            ks, vs = _dsample(d)
            if not _all_stable(ks) or not _all_stable(vs):
                return None
            _budget[0] -= len(ks) + len(vs)
            return ("~d", t, n, ks, vs) if _budget[0] >= 0 else None
        if n > EXACT_LIMIT and t is dict:
            lks = list(d)  # type: ignore[call-overload]
            lvs = list(dict.values(d))  # type: ignore[arg-type]
            if not _all_stable(lks) or not _all_stable(lvs):
                return None
            if _nested:
                _budget[0] -= 4 * EDGE + VERIFY_BUDGET
                if _budget[0] < 0:
                    return None
            return _Eq(dict, keys=lks, vals=lvs)
        _budget[0] -= 2 * n
        if _budget[0] < 0:
            return None
        ks = tuple(dict.keys(d))  # type: ignore[arg-type]
        if not _all_stable(ks):
            return None
        vs = tuple(dict.values(d))  # type: ignore[arg-type]
        subs = _subs(vs, _nested, _budget)
        if subs is None:
            return None
        return (t, ks, vs, subs)
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return None


def _sample(v, t, n: int) -> tuple:
    if t is set or t is frozenset:
        return tuple(islice(v, 32))
    step = max(1, n // 32)
    return tuple(v[:16]) + tuple(v[-16:]) + tuple(v[::step])


def _dsample(d) -> tuple:
    ks = tuple(islice(dict.keys(d), 16)) + tuple(islice(reversed(dict.keys(d)), 16))
    vs = tuple(islice(dict.values(d), 16)) + tuple(islice(reversed(dict.values(d)), 16))
    return ks, vs


def _subs(items: tuple, nested, budget=None):
    """() when every element is identity-stable; elements that are builtin
    containers get nested signatures ((index, sig), ...) up to SIG_DEPTH
    levels (``nested`` = the current depth, False/0 at the top); None when
    some element cannot be signed or the budget is spent."""
    if _all_stable(items):
        return ()
    depth = int(nested) + 1
    if depth > SIG_DEPTH:
        return None
    if budget is None:
        budget = [SIG_BUDGET]
    subs = []
    for i, x in enumerate(items):
        if _stable_elem(x):
            continue
        if type(x) not in _SIG_SUB_TYPES:
            return None
        s = quick_state(x, depth, budget)
        if s is None:
            return None
        subs.append((i, s))
    return tuple(subs)


def _eq_unchanged(s: _Eq, v) -> bool:
    """EQUAL tier: length + end elements on every call, everything when the
    verification credit is due (quick_state)."""
    t = s.t
    if type(v) is not t:
        return False
    if t is tuple or t is frozenset:
        items = s.items
        return items is v or items == v
    if t is dict:
        ks = s.keys
        n = len(v)  # type: ignore[arg-type]
        if n != len(ks):
            return False
        vs = s.vals
        if list(islice(v, EDGE)) != ks[:EDGE] or list(islice(reversed(v), EDGE)) != ks[:-EDGE - 1:-1] \
                or list(islice(dict.values(v), EDGE)) != vs[:EDGE] \
                or list(islice(reversed(dict.values(v)), EDGE)) != vs[:-EDGE - 1:-1]:  # type: ignore[arg-type]
            return False
        s.credit += VERIFY_BUDGET
        if s.credit < n:
            return True
        s.credit = 0
        if ks == list(v) and vs == list(dict.values(v)):  # type: ignore[call-overload, arg-type]
            return True
        s.dirty = True
        return False
    items = s.items
    n = len(v)  # type: ignore[arg-type]
    if n != len(items):
        return False
    if t is list:
        if v[:EDGE] != items[:EDGE] or v[-EDGE:] != items[-EDGE:]:  # type: ignore[index]
            return False
        s.credit += LIST_VERIFY_BUDGET
    else:
        s.credit += VERIFY_BUDGET
    if s.credit < n:
        return True
    s.credit = 0
    if items == v:  # list == list / set == set: identity shortcut per element
        return True
    s.dirty = True
    return False


def state_unchanged(state, v: object) -> bool:
    """Fast path (C-level comparisons, bounded allocation): True when ``v``
    still has the elements recorded in ``state`` (a quick_state result), so
    its encoding cannot have changed (see quick_state for the tiers; an
    EQUAL-tier state is updated in place: verification credit)."""
    if state is None:
        return False
    try:
        if type(state) is _Eq:
            return _eq_unchanged(state, v)
        tag = state[0]
        if tag == "@":  # instance: the same object, with the same fields
            return state[1]() is v and state_unchanged(state[2], v)
        if type(tag) is str:
            t = state[1]
            if type(v) is not t:
                return False
            n = state[2]
            if len(v) != n:  # type: ignore[arg-type]
                return False
            if tag == "~":
                sample = state[3]
                cur = _sample(v, t, n)
                return len(cur) == len(sample) and all(map(_is, sample, cur))
            cks, cvs = _dsample(v)
            return all(map(_is, state[3], cks)) and all(map(_is, state[4], cvs))
        t = tag
        if type(v) is not t:
            return False
        if len(state) == 3:
            items, subs = state[1], state[2]
            if len(v) != len(items) or not all(map(_is, items, v)):  # type: ignore[arg-type]
                return False
            return all(state_unchanged(s, items[i]) for i, s in subs) if subs else True
        ks, vs, subs = state[1], state[2], state[3]
        d = v if t is dict else object.__getattribute__(v, "__dict__")
        if not (len(d) == len(ks) and all(map(_is, ks, dict.keys(d)))  # type: ignore[arg-type]
                and all(map(_is, vs, dict.values(d)))):  # type: ignore[arg-type]
            return False
        return all(state_unchanged(s, vs[i]) for i, s in subs) if subs else True
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return False


def _same_refs(a, b) -> bool:
    return len(a) == len(b) and all(map(_is, a, b))


def same_state(a, b) -> bool:
    """True when two quick_state results reference identical elements."""
    if a is None or b is None:
        return False
    if type(a) is _Eq or type(b) is _Eq:
        if type(a) is not type(b) or a.t is not b.t:
            return False
        if a.t is dict:
            return _same_refs(a.keys, b.keys) and _same_refs(a.vals, b.vals)
        if a.t is set or a.t is frozenset:
            return a.items is b.items or (len(a.items) == len(b.items) and a.items == b.items)
        return _same_refs(a.items, b.items)
    if len(a) != len(b) or a[0] is not b[0]:
        return False
    if a[0] == "@":
        return a[1]() is b[1]() is not None and same_state(a[2], b[2])
    if type(a[0]) is str:
        if a[1] is not b[1]:
            return False
        for pa, pb in zip(a[2:], b[2:]):
            if type(pa) is int:
                if pa != pb:
                    return False
            elif not _same_refs(pa, pb):
                return False
        return True
    for pa, pb in zip(a[1:-1], b[1:-1]):
        if not _same_refs(pa, pb):
            return False
    sa, sb = a[-1], b[-1]
    return len(sa) == len(sb) and all(i == j and same_state(s, u) for (i, s), (j, u) in zip(sa, sb))


def _flat_parts(sig):
    """(type, items) or (type, keys, values) of an exact/equal signature of a
    flat list/dict/set/frozenset whose elements are all plain scalars, else None."""
    if type(sig) is _Eq:
        t = sig.t
        if t is dict:
            return (t, sig.keys, sig.vals) if _all_scalars(sig.keys) and _all_scalars(sig.vals) else None
        if t is tuple:
            return None
        if t is list:
            return (t, sig.items) if _list_elems_ok(sig.items) else None
        return (t, sig.items) if _all_scalars(sig.items) else None
    tag = sig[0]
    if type(tag) is str or sig[-1] or tag is tuple:
        return None
    if len(sig) == 3:
        if tag is list:
            return (tag, sig[1]) if _list_elems_ok(sig[1]) else None
        return (tag, sig[1]) if _all_scalars(sig[1]) else None
    if tag is not dict:
        return None
    return (tag, sig[1], sig[2]) if _all_scalars(sig[1]) and _all_scalars(sig[2]) else None


def _list_sig(v):
    return _Eq(list, list(v)) if len(v) > EXACT_LIMIT else (list, tuple(v), ())


def _dict_sig(ks: list, vs: list):
    return _Eq(dict, keys=ks, vals=vs) if len(ks) > EXACT_LIMIT else (dict, tuple(ks), tuple(vs), ())


def _set_sig(v):
    t = type(v)
    if len(v) > EXACT_LIMIT:
        return _Eq(t, set(v) if t is set else v)
    return (t, tuple(v), ())


def _all_scalars(items) -> bool:
    return set(map(type, items)) <= _SCALAR_TYPES


_SCALARS_AND_TUPLE = _SCALAR_TYPES | {tuple}


def _list_elems_ok(items) -> bool:
    """Elements an incrementally hashed list may hold (fixer round 5): plain
    scalars, or small tuples of plain scalars (identity-stable: ``pts.append((x,
    y))``), within the hash budget (ELEM_BUDGET nodes, so the result equals
    ``encode``)."""
    types = set(map(type, items))
    if types <= _SCALAR_TYPES:
        return True
    if not types <= _SCALARS_AND_TUPLE:
        return False
    for x in items:
        if type(x) is tuple and not (len(x) <= 8 and set(map(type, x)) <= _SCALAR_TYPES):
            return False
    return _list_nodes(items) < ELEM_BUDGET


def _list_nodes(items) -> int:
    """Hash budget nodes of a list of scalars / scalar tuples (itself included)."""
    return 1 + len(items) + sum(len(x) for x in items if type(x) is tuple)


def _elem_canons(items) -> list:
    """Canonical texts of list elements (plain scalars / scalar tuples), as
    ``_seq_parts`` makes them."""
    if set(map(type, items)) <= _SCALAR_TYPES:
        return [_scalar_canon(x) for x in items]
    return [_plain_canon(x) if type(x) is tuple else _scalar_canon(x) for x in items]


def _shown(max_elems: int, repr_len: int) -> int:
    """Upper bound of the elements a display can show (every element after
    the first takes at least 3 characters: ', x'), at least EDGE."""
    return max(EDGE, min(max_elems, repr_len // 3 + 2) + 1)


def _feed_list(h, cps: list, parts: list, n0: int) -> None:
    """Feed the canonicals of elements n0.. of a list, appending a copy of the
    hash state to ``cps`` at every multiple of _CHECKPOINT (cps[j] = state
    after j * _CHECKPOINT elements; len(cps) == n // _CHECKPOINT + 1)."""
    i, c, total = 0, n0, len(parts)
    while i < total:
        k = min(total - i, _CHECKPOINT - c % _CHECKPOINT)
        _feed(h, parts[i:i + k])
        i += k
        c += k
        if c % _CHECKPOINT == 0:
            cps.append(h.copy())


def _flat_encode(v, parts, repr_len: int, max_elems: int, max_depth: int):
    """Encode an exact list/dict/set/frozenset of plain scalars (len <=
    LARGE_CONTAINER) and build its incremental hashing state. The result is
    identical to ``encode(v)``."""
    t = parts[0]
    disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
    if t is list:
        items = parts[1]
        h = blake2b(digest_size=8)
        cps = [h.copy()]
        _feed_list(h, cps, _elem_canons(items), 0)
        return [disp, hash12(f"list[{len(items)}]{h.hexdigest()}"), "list"], ("list", h, disp, cps,
                                                                              _list_nodes(items))
    if t is dict:
        ks, vs = parts[1], parts[2]
        digs = [_dig(f"{_scalar_canon(k)}\x1e{_scalar_canon(x)}") for k, x in zip(ks, vs)]
        total = sum(digs) & _MASK64
        return [disp, hash12(f"dict{{{len(ks)}}}{total:016x}"), "dict"], ("dict", digs, total, disp)
    snap = parts[1] if type(parts[1]) is set else set(parts[1])  # an EQUAL set signature shares its copy
    total = sum(_dig(_scalar_canon(x)) for x in snap) & _MASK64
    name = t.__name__
    head = list(islice(v, _shown(max_elems, repr_len)))  # type: ignore[call-overload]
    return [disp, hash12(f"{name}{{{len(snap)}}}{total:016x}"), name], ("set", snap, total, disp, head)


def _truncated(disp: str) -> bool:
    """A display cut by repr_len ('…' at the end) or max_elems ('…]', '…}')."""
    return disp.endswith(ELLIPSIS) or disp.endswith(ELLIPSIS + "]") or disp.endswith(ELLIPSIS + "}")


_HEAD = 64


def _big_list(v, prev_inc, repr_len: int, max_elems: int, max_depth: int):
    """Encode a list longer than LARGE_CONTAINER, reusing the previous
    (truncated) display when the first _HEAD elements are unchanged."""
    head = tuple(v[:_HEAD])  # type: ignore[index]
    if prev_inc is not None and prev_inc[0] == "big" and len(prev_inc[2]) == len(head) and \
            all(map(_is, prev_inc[2], head)):
        disp = prev_inc[1]
    else:
        disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
    ctx = _Ctx()
    enc = [disp, hash12(_canon(v, 0, ctx)), "list"]
    inc = ("big", disp, head) if _truncated(disp) and _all_scalars(head) else None
    return enc, inc


def _incremental(v, t, prev_sig, inc, repr_len: int, max_elems: int, max_depth: int, hints=None):
    """Encode v from the previous state when the change is an append or a
    removal at the end (list), new keys / changed values (dict) or additions
    / removals (set). None when not applicable. Equal to ``encode(v)`` except
    for an EQUAL-tier change not verified yet (quick_state: the end elements
    are checked on every call, everything when the verification credit is
    due). Every check happens before ``inc`` is updated in place (the caller
    replaces it)."""
    kind = inc[0]
    n = len(v)  # type: ignore[arg-type]
    if n > LARGE_CONTAINER:
        return None
    eq = type(prev_sig) is _Eq
    if eq:
        if prev_sig.t is not t:
            return None
    elif prev_sig[0] is not t or prev_sig[-1]:  # another type, a SAMPLED tag or nested signatures
        return None
    if kind == "list":
        return _inc_list(v, n, prev_sig, eq, inc, repr_len, max_elems, max_depth)
    if kind == "dict":
        return _inc_dict(v, n, prev_sig, eq, inc, repr_len, max_elems, max_depth)
    return _inc_set(v, t, n, prev_sig, eq, inc, repr_len, max_elems, max_depth, hints)


def _inc_list(v, n: int, sig, eq: bool, inc, repr_len: int, max_elems: int, max_depth: int):
    h, disp, cps = inc[1], inc[2], inc[3]
    nodes = inc[4] if len(inc) > 4 else None
    items = sig.items if eq else sig[1]
    n0 = len(items)
    if nodes is None:
        return None
    if n == n0:
        return None  # in-place change: full re-encode
    m = min(n, n0)  # the common prefix
    if eq:
        hd = min(m, _shown(max_elems, repr_len))
        lo = max(0, m - EDGE)
        if v[:hd] != items[:hd] or v[lo:m] != items[lo:m]:  # type: ignore[index]
            return None
        sig.credit += LIST_VERIFY_BUDGET
        full = sig.dirty or sig.credit >= n0
    else:
        if not all(map(_is, items, v)):  # type: ignore[arg-type]  (zip: the first m elements)
            return None
        full = False
    if n > n0:
        new = v[n0:]  # type: ignore[index]
        if _all_scalars(new):
            nodes += len(new)
        elif _list_elems_ok(new):
            nodes += _list_nodes(new) - 1
        else:
            return None
        if nodes >= ELEM_BUDGET:
            return None  # the full encoding's hash budget would cut the canonical text
        if eq:
            items.extend(new)
            if full:
                sig.credit = 0
                sig.dirty = False
                if items != v:
                    return None
        _feed_list(h, cps, _elem_canons(new), n0)
        if not _truncated(disp):  # appends never change a truncated display (its head is verified)
            disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
    else:  # removal at the end (pop, del xs[k:]): rewind to the last checkpoint
        if eq:
            del items[n:]
            if full:
                sig.credit = 0
                sig.dirty = False
                if items != v:
                    return None
        nodes = 1 + n if nodes == 1 + n0 else _list_nodes(v)
        j = n // _CHECKPOINT
        del cps[j + 1:]
        h = cps[j].copy()
        _feed(h, _elem_canons(v[j * _CHECKPOINT:n]))  # type: ignore[index]
        disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
    enc = [disp, hash12(f"list[{n}]{h.hexdigest()}"), "list"]
    if eq and n > EXACT_LIMIT:
        new_sig = sig
    else:
        new_sig = _list_sig(items if eq else v)
    return enc, new_sig, ("list", h, disp, cps, nodes)


def _inc_dict(v, n: int, sig, eq: bool, inc, repr_len: int, max_elems: int, max_depth: int):
    digs, total, disp = inc[1], inc[2], inc[3]
    ks, vs = (sig.keys, sig.vals) if eq else (sig[1], sig[2])
    n0 = len(ks)
    if n < n0:
        return None  # a key was deleted: full re-encode
    k = n - n0
    hd = min(n0, _shown(max_elems, repr_len))
    full = True
    if eq:
        if list(islice(v, hd)) != ks[:hd]:  # type: ignore[call-overload]
            return None
        tk = list(islice(reversed(v), k + EDGE))  # type: ignore[call-overload]
        tk.reverse()
        if tk[:EDGE] != ks[n0 - EDGE:]:
            return None
        sig.credit += VERIFY_BUDGET
        full = sig.dirty or sig.credit >= n0
        if not full:
            hv = list(islice(dict.values(v), hd))  # type: ignore[arg-type]
            tv = list(islice(reversed(dict.values(v)), k + EDGE))  # type: ignore[arg-type]
            tv.reverse()
            upd = []
            if hv != vs[:hd]:  # C-level first: usually equal
                upd = [(i, hv[i]) for i in compress(range(hd), map(_is_not, hv, vs))]
            base = n0 - EDGE
            if tv[:EDGE] != vs[base:]:
                upd += [(base + j, tv[j]) for j in compress(range(EDGE), map(_is_not, tv, vs[base:]))
                        if base + j >= hd]
            newk, newv = tk[EDGE:], tv[EDGE:]
    if full:
        nks = list(v)  # type: ignore[call-overload]
        if eq:
            if ks != nks[:n0]:
                return None
        elif not all(map(_is, ks, nks)):
            return None
        nvs = list(dict.values(v))  # type: ignore[arg-type]
        upd = [(i, nvs[i]) for i in compress(range(n0), map(_is_not, vs, nvs))]
        newk, newv = nks[n0:], nvs[n0:]
    if not _all_scalars(newk) or not _all_scalars(newv) or not _all_scalars([x for _, x in upd]):
        return None
    for i, x in upd:
        d = _dig(f"{_scalar_canon(ks[i])}\x1e{_scalar_canon(x)}")
        total += d - digs[i]
        digs[i] = d
    for key, x in zip(newk, newv):
        d = _dig(f"{_scalar_canon(key)}\x1e{_scalar_canon(x)}")
        total += d
        digs.append(d)
    total &= _MASK64
    # insertion order: new keys never change a truncated display, value changes only in its head
    if not _truncated(disp) or any(i < hd for i, _ in upd):
        disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
    enc = [disp, hash12(f"dict{{{n}}}{total:016x}"), "dict"]
    new_inc = ("dict", digs, total, disp)
    if not eq:
        return enc, _dict_sig(nks, nvs), new_inc
    if full:
        sig.keys, sig.vals = nks, nvs
        sig.credit = 0
        sig.dirty = False
    else:
        for i, x in upd:
            vs[i] = x
        ks.extend(newk)
        vs.extend(newv)
    return enc, sig, new_inc


def _inc_set(v, t, n: int, sig, eq: bool, inc, repr_len: int, max_elems: int, max_depth: int, hints=None):
    """Sets have no order to exploit. An EQUAL-tier set that grew by at most
    _HINT_MAX elements, all of them values of the frame's locals (``hints``,
    (name, value) pairs; str/bytes/int/None), is updated from them in
    O(locals) (amortized verification as in quick_state). Otherwise the new /
    removed elements are found exactly with one C-level set difference
    against an own snapshot (stored hashes, ~10 ns per element)."""
    snap, total, disp, head = inc[1], inc[2], inc[3], inc[4]
    n0 = len(snap)
    k = n - n0
    verified = True
    if eq and hints is not None and 0 < k <= _HINT_MAX and not sig.dirty \
            and sig.credit + VERIFY_BUDGET < n0:
        found = set()
        for _, c in hints:
            if type(c) in _HINT_TYPES and c in v and c not in snap:
                found.add(c)
        if len(found) == k:
            new, gone, verified = found, (), False
            sig.credit += VERIFY_BUDGET
    if verified:
        if n >= n0:
            new = v - snap  # type: ignore[operator]
            gone = snap - v if len(new) != k else ()  # type: ignore[operator]
        else:
            gone = snap - v  # type: ignore[operator]
            new = v - snap if len(gone) != -k else ()  # type: ignore[operator]
    if not _all_scalars(new):
        return None
    for x in gone:
        total -= _dig(_scalar_canon(x))
    for x in new:
        total += _dig(_scalar_canon(x))
    total &= _MASK64
    snap.difference_update(gone)
    snap.update(new)
    shown = _shown(max_elems, repr_len)
    cur = list(islice(v, min(len(head), n)))  # type: ignore[call-overload]
    if not _truncated(disp) or cur != head:  # iteration order: an addition may land in the head
        disp = _display(v, repr_len, max_elems, max_depth, _Ctx())
        head = list(islice(v, shown))  # type: ignore[call-overload]
    name = t.__name__
    enc = [disp, hash12(f"{name}{{{n}}}{total:016x}"), name]
    new_inc = ("set", snap, total, disp, head)
    if eq and n > EXACT_LIMIT:
        if t is set:
            if sig.items is not snap:
                sig.items.difference_update(gone)
                sig.items.update(new)
        else:
            sig.items = v
        if verified:
            sig.credit = 0
            sig.dirty = False
        return enc, sig, new_inc
    return enc, _set_sig(v), new_inc


def encode_tracked(v: object, prev_sig=None, prev_inc=None, repr_len: int = 120, max_elems: int = 64,
                   max_depth: int = 3, hints=None):
    """Encode a (non identity-stable) value for the recorder and return
    ``(enc, sig, inc)``: ``sig`` = quick_state for the next
    ``state_unchanged`` check (taken AFTER encoding for instances, so a
    ``__repr__`` that mutates its object settles), ``inc`` = incremental
    hashing state for flat containers of plain scalars (None otherwise).
    ``enc`` equals ``encode(v, ...)``, except that an EQUAL-tier change the
    amortized verification has not reached yet (quick_state, D10) is
    reflected at the latest at the next full comparison. Appends, removals
    at the end and new dict keys cost amortized O(1) per call; set additions
    of values held by the frame's locals (``hints``: the frame's (name, value)
    pairs, optional) too, other set changes one C-level set difference.
    Never raises."""
    try:
        t = type(v)
        if t is list and len(v) > LARGE_CONTAINER:  # type: ignore[arg-type]
            enc, inc = _big_list(v, prev_inc, repr_len, max_elems, max_depth)
            return enc, quick_state(v), inc
        if t is list or t is dict or t is set or t is frozenset:
            if prev_inc is not None and prev_sig is not None and prev_inc[0] != "big":
                try:
                    r = _incremental(v, t, prev_sig, prev_inc, repr_len, max_elems, max_depth, hints)
                except KeyboardInterrupt:
                    raise
                except BaseException:  # noqa: BLE001
                    r = None
                if r is not None:
                    return r
            sig = quick_state(v)
            if sig is not None:
                parts = _flat_parts(sig)
                if parts is not None:
                    enc, inc = _flat_encode(v, parts, repr_len, max_elems, max_depth)
                    return enc, sig, inc
            return encode(v, repr_len, max_elems, max_depth), sig, None
        enc = encode(v, repr_len, max_elems, max_depth)
        return enc, quick_state(v), None
    except KeyboardInterrupt:
        raise
    except BaseException:  # noqa: BLE001
        return _unrepr(v), None, None
