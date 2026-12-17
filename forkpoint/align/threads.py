"""Per-thread alignment helpers for ``--threads all`` traces (D7).

With ``threads=all`` every recorded thread contributes its own root frames
(``Frame.thread`` = thread ordinal). Ordinals are handed out in the order in
which threads first produce an event, so they depend on scheduling: run A may
call a thread "1" that run B calls "2". Aligning the virtual root's children
(``trace.roots``) in plain seq order would then pair roots of different
threads whenever the threads interleave differently.

These helpers give every thread a scheduling-independent identity, so the
aligner (``align/aligner.py``) can align per thread:

``thread_key(trace, ordinal)``
    ``("main",)`` for ordinal 0 (the main thread, which also runs atexit
    callbacks and most finalizers). Any other thread:
    ``("thread", file, qual, n)`` with ``file``/``qual`` of the thread's
    FIRST root frame (its target function) and ``n`` the 1-based rank among
    the trace's threads with the same (file, qual), ranked by ordinal.
``root_groups(trace)``
    ``[(thread_key, [root fid, ...])]``: the roots grouped per thread, each
    group in seq order; main first, then the other threads sorted by key.
``ordered_roots(trace)``
    The flattened groups: a drop-in replacement for ``trace.roots`` as the
    virtual root's children. For single-thread traces it equals
    ``trace.roots``.
``pair_threads(ta, tb)``
    ``[(thread_key, ordinal_a | None, ordinal_b | None)]`` for the union of
    keys (main first, then sorted keys).

All functions are pure and deterministic (sorting uses only str/int keys).
"""

from __future__ import annotations

from forkpoint.tracefile.model import Trace

MAIN_KEY = ("main",)


def _thread_firsts(trace: Trace) -> dict:
    """thread ordinal -> first root fid of that thread (roots in seq order)."""
    firsts: dict = {}
    for fid in trace.roots:
        fr = trace.frames.get(fid)
        if fr is None:
            continue
        firsts.setdefault(fr.thread, fid)
    return firsts


def thread_keys(trace: Trace) -> dict:
    """thread ordinal -> thread key (see module docstring)."""
    firsts = _thread_firsts(trace)
    keys: dict = {}
    rank: dict = {}
    for ordinal in sorted(firsts):
        if ordinal == 0:
            keys[0] = MAIN_KEY
            continue
        code = trace.frames[firsts[ordinal]].code
        ident = (str(code.file), str(code.qual))
        rank[ident] = rank.get(ident, 0) + 1
        keys[ordinal] = ("thread", ident[0], ident[1], rank[ident])
    return keys


def thread_key(trace: Trace, ordinal: int) -> tuple:
    """The key of thread ``ordinal`` (``MAIN_KEY`` for 0; a thread without
    root frames gets ``("thread", "", "", ordinal)``)."""
    if ordinal == 0:
        return MAIN_KEY
    return thread_keys(trace).get(ordinal, ("thread", "", "", ordinal))


def _sort_key(key: tuple) -> tuple:
    return (0,) if key == MAIN_KEY else (1,) + tuple(key[1:])


def root_groups(trace: Trace) -> list:
    """[(thread_key, [root fids in seq order])], main first, then by key."""
    keys = thread_keys(trace)
    groups: dict = {}
    for fid in trace.roots:
        fr = trace.frames.get(fid)
        ordinal = fr.thread if fr is not None else 0
        groups.setdefault(keys.get(ordinal, ("thread", "", "", ordinal)), []).append(fid)
    return [(k, groups[k]) for k in sorted(groups, key=_sort_key)]


def ordered_roots(trace: Trace) -> list:
    """Root fids grouped per thread (see ``root_groups``)."""
    return [fid for _k, fids in root_groups(trace) for fid in fids]


def root_thread_key(trace: Trace, fid: int) -> tuple:
    """The thread key of root frame ``fid``."""
    fr = trace.frames.get(fid)
    return thread_key(trace, fr.thread if fr is not None else 0)


def pair_threads(ta: Trace, tb: Trace) -> list:
    """[(thread_key, ordinal_a|None, ordinal_b|None)] for the union of the
    two traces' thread keys, main first."""
    ka = {k: o for o, k in thread_keys(ta).items()}
    kb = {k: o for o, k in thread_keys(tb).items()}
    return [(k, ka.get(k), kb.get(k)) for k in sorted(set(ka) | set(kb), key=_sort_key)]
