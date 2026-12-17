"""Shared wording helpers for the offline narration (``report.narrate``) and
the terminal report (``report.term``).

Everything here is a pure function of report data (no width, no color), so
sentences are stable for golden tests. Values are shown with
``narrate.show_value`` conventions (visible leading/trailing whitespace).
"""

from __future__ import annotations

import os
import re
from typing import Optional

from forkpoint.datatypes import Divergence, DivergenceKind, Loc

_K = DivergenceKind
_LOOP_RE = re.compile(r"\[(\d+):(\d+)\]")

#: human names of divergence kinds (headings)
KIND_TITLES = {
    "VALUE": "VALUE",
    "CONTROL": "CONTROL",
    "EXTRA_CALL": "EXTRA CALL",
    "MISSING_CALL": "MISSING CALL",
    "EXTRA_ITERATION": "EXTRA ITERATION",
    "EXCEPTION": "EXCEPTION",
    "OUTPUT": "OUTPUT",
    "EXIT": "EXIT",
}


def num(n: int) -> str:
    """1234 -> '1,234'."""
    return f"{int(n):,}"


def plural(n: int, word: str, words: Optional[str] = None) -> str:
    """'1 step' / '2 steps' (with thousands separators)."""
    return f"{num(n)} {word if n == 1 else (words or word + 's')}"


def side_name(side: str) -> str:
    return "A" if side == "a" else "B" if side == "b" else "both"


def func(qual: str) -> str:
    """'classify' -> 'classify()'; module code -> 'module level'."""
    if not qual or qual == "?":
        return ""
    if qual == "<module>" or qual.endswith(".<module>"):
        return "module level"
    return f"{qual}()"


def calls_elsewhere(report, d: Divergence) -> bool:
    """EXTRA / MISSING CALL ``d``: True when the other run also calls the same
    function at another point (an unmatched call of the same ``qual`` with
    the opposite kind: the calls were reordered, e.g. shuffled tests), so
    "never calls it" would be false."""
    want = {_K.EXTRA_CALL: _K.MISSING_CALL, _K.MISSING_CALL: _K.EXTRA_CALL}.get(d.kind)
    qual = (d.detail or {}).get("qual")
    if want is None or not qual:
        return False
    return any(o.kind is want and (o.detail or {}).get("qual") == qual
               for o in (getattr(report, "divergences", None) or ()))


def _loop_instance(ei: str) -> str:
    """'f>g@3#1[16:4][18:1]' -> 'f>g@3#1[16:4]' (the loop that ran the iteration)."""
    return re.sub(r"\[\d+:\d+\]$", "", ei or "")


def iteration_reordered(report, d: Divergence) -> bool:
    """EXTRA_ITERATION ``d``: True when the other run has a single extra
    iteration of the SAME loop instance too (the loop visited its items in
    another order -- a set -- and the aligner matched the other iterations),
    so "the other run does not" would mislead."""
    if d.kind is not _K.EXTRA_ITERATION or d.side not in ("a", "b"):
        return False
    det = d.detail or {}
    if (det.get("count") or 1) > 1:
        return False
    mine = getattr(d, d.side, None)
    if mine is None:
        return False
    inst = _loop_instance(mine.ei)
    other = "b" if d.side == "a" else "a"
    for o in getattr(report, "divergences", None) or ():
        if o is d or o.kind is not _K.EXTRA_ITERATION or o.side != other:
            continue
        od = o.detail or {}
        loc = getattr(o, other, None)
        if loc is None or (od.get("count") or 1) > 1 or od.get("header") != det.get("header"):
            continue
        if _loop_instance(loc.ei) == inst:
            return True
    return False


def where(loc: Optional[Loc], line: Optional[int] = None) -> str:
    """'file.py:20' (``line`` overrides the Loc's line)."""
    if loc is None:
        return "?"
    ln = loc.line if line is None else line
    return f"{loc.file}:{ln}" if ln else loc.file


def in_func(loc: Optional[Loc]) -> str:
    """'in classify()' / 'at module level' / ''."""
    if loc is None:
        return ""
    f = func(loc.qual)
    if not f:
        return ""
    return f"at {f}" if f == "module level" else f"in {f}"


def innermost_loop(ei: str) -> Optional[tuple]:
    """(header line, iteration) of the innermost loop suffix of the LAST
    execution-index segment, e.g. 'main>f@3#1[38:3]' -> (38, 3)."""
    if not ei:
        return None
    last = ei.rsplit(">", 1)[-1]
    found = _LOOP_RE.findall(last)
    if not found:
        return None
    h, i = found[-1]
    return int(h), int(i)


def present_loc(d: Divergence) -> Optional[Loc]:
    """The Loc where the divergent thing is (present side of one-sided kinds)."""
    if d.side == "a":
        return d.a or d.b
    if d.side == "b":
        return d.b or d.a
    return d.a or d.b


def fork_line(d: Divergence) -> tuple:
    """(file, line, B line or None) of a divergence's headline location
    (CONTROL: the branch line; one-sided kinds: the present side)."""
    if d.kind is _K.CONTROL:
        loc = d.a or d.b
        bl = d.detail.get("branch_line") or (loc.line if loc else 0)
        return (loc.file if loc else "?", bl, None)
    if d.kind is _K.EXTRA_ITERATION:
        loc = present_loc(d)
        return (loc.file if loc else "?", d.detail.get("header") or (loc.line if loc else 0), None)
    if d.kind is _K.EXCEPTION:
        # raised in one run only: where that run raised it (the other run's Loc is the step it
        # ran instead, a line where nothing is raised)
        det = d.detail or {}
        one = d.b if (det.get("b") and not det.get("a")) else (d.a if (det.get("a") and not det.get("b")) else None)
        if one is not None:
            return (one.file, one.line, None)
    loc = present_loc(d)
    if loc is None:
        return ("?", 0, None)
    other = d.b if d.side == "both" else None
    bl = other.line if other is not None and other.line != loc.line and other.file == loc.file else None
    return (loc.file, loc.line, bl)


def taken_word(taken: Optional[str]) -> str:
    """Short text for CONTROL detail.taken."""
    if not taken:
        return ""
    if taken.startswith("handler "):
        return "except " + taken[len("handler "):]
    return {"then": "then", "else": "else", "elif": "elif", "after": "past the block", "body": "loop body",
            "exit": "after the loop", "try": "try body", "finally": "finally"}.get(taken, taken)


def exc_text(info: Optional[dict]) -> str:
    """{'type','msg'} -> 'ZeroDivisionError: division by zero'."""
    if not info:
        return ""
    t, m = info.get("type") or "Exception", info.get("msg") or ""
    return f"{t}: {m}" if m else t


def exc_fate(det: dict, side: str) -> str:
    """How the exception of a one-sided EXCEPTION divergence ended, from its
    detail (``fate`` / ``caught_in`` / ``frames``, classify docstring):

    * ``"caught in the same function"`` / ``"unwinds 2 frames, caught in main()"``
      (recorded code handled it);
    * ``"propagates out of the recorded code (unwinds 1 frame), caught by library
      code"`` (unittest running a test, a callback's caller, a thread's runner);
    * ``"uncaught: unwinds 3 frames and ends the program with a traceback"``.

    Reports without ``fate`` (older ones) only say how far it unwinds."""
    frames = det.get("frames") or 0
    unw = plural(frames, "frame")
    fate = (det.get("fate") or {}).get(side)
    if fate == "uncaught":
        return f"uncaught: unwinds {unw} and ends the program with a traceback"
    if fate == "library":
        return f"propagates out of the recorded code (unwinds {unw}), caught by library code"
    if fate == "caught" and frames:
        where = func((det.get("caught_in") or {}).get(side, ""))
        return f"unwinds {unw}, caught in {where}" if where else f"unwinds {unw}, caught by recorded code"
    if fate == "caught" or not det.get("escaped"):
        return "caught in the same function"
    return f"unwinds {unw}" if frames else "escapes the function"


def cmd_text(cmd: list) -> str:
    """A command line for humans: a python executable path is shown as
    'python'; arguments with spaces are double-quoted."""
    if not cmd:
        return ""
    parts = list(cmd)
    base = os.path.basename(str(parts[0]).replace("\\", "/")).lower()
    if base.startswith("python") and ("/" in str(parts[0]) or "\\" in str(parts[0])):
        parts[0] = "python"
    out = []
    for p in parts:
        p = str(p)
        out.append(f'"{p}"' if (not p or any(c.isspace() for c in p)) else p)
    return " ".join(out)


def excerpt(text: str, col: int, width: int) -> tuple:
    """A window of ``text`` (one line) of at most ``width`` chars around the
    1-based column ``col``: (window, new col, cut_left, cut_right)."""
    if len(text) <= width:
        return text, col, False, False
    width = max(8, width)
    start = max(0, min(col - 1 - width // 3, len(text) - width))
    end = start + width
    left, right = start > 0, end < len(text)
    win = text[start:end]
    return win, col - start, left, right


def counts_text(counts: dict) -> str:
    """{'VALUE': 4, 'CONTROL': 1} -> '4 VALUE, 1 CONTROL'."""
    return ", ".join(f"{num(n)} {KIND_TITLES.get(k, k)}" for k, n in counts.items())


def region_steps(report, region_id: int) -> tuple:
    """Divergent steps of a region per side from the timeline segments
    (fork + end segments), or (None, None) when the timeline has none."""
    na = nb = 0
    found = False
    for s in report.timeline.segments:
        if s.t in ("fork", "end") and s.region == region_id:
            na += s.na
            nb += s.nb
            found = True
    return (na, nb) if found else (None, None)


def rejoin_sentence(report) -> str:
    """'Rejoins at f.py:24 after 3 divergent steps in B only. 2 more
    divergence regions.' / 'The runs never rejoin after the fork.' for the
    headline fork's region; '' when the fork has no region."""
    fork = report.fork
    if fork is None or fork.region is None or not 0 <= fork.region < len(report.regions):
        return ""
    region = report.regions[fork.region]
    others = len(report.regions) - 1
    more = f" {plural(others, 'more divergence region')}." if others > 0 else ""
    if region.rejoin is None:
        return f"The runs never rejoin after the fork.{more}"
    na, nb = region_steps(report, region.id)
    if na is None:
        after = ""
    elif na == nb:
        after = f" after {plural(na, 'divergent step')}"
    elif na == 0 or nb == 0:
        after = f" after {plural(na or nb, 'divergent step')} in {'B' if na == 0 else 'A'} only"
    else:
        after = f" after {plural(na, 'divergent step')} in A and {num(nb)} in B"
    rj = region.rejoin
    return f"Rejoins at {rj.file}:{rj.line}{after}.{more}"
