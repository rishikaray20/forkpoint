"""Comparison of encoded values and texts under masks. SPEC 5.3.

FROZEN INTERFACE.

Two encs are equal (``Comparator.equal``) iff
  1. both are list encs and their hash12 are equal, or
  2. their display strings are equal after masking (``mask_text``), or
  3. both display strings parse as Python floats (``float(s)``; ints too) and
     ``abs(a-b) <= max(abs_tol, rel_tol * max(|a|, |b|))`` with
     abs_tol = rel_tol = float_tol (default 0 -> exact). NaN == NaN here.
     Fixer round 5: two INT displays (``16105`` vs ``16849``) are never
     equal by tolerance -- --float-tol is for floats (an int vs a float
     still uses it).
Texts (``equal_text``, ``lines_equal``, ``first_text_diff``, so the OUTPUT
comparison too): with --float-tol, two lines whose masked texts differ only
in float literals that are pairwise equal by rule 3 (``mean
0.20000000000000004`` vs ``mean 0.19999999999999998``) are equal.
A missing value (None = unbound) equals only another None.
A plain-string enc vs a list enc: compared by display (rule 2/3) -- this
happens when one side's repr exceeded repr_len.

Masks applied by ``mask_text`` (in this order), each match replaced by '…':
  * user ``--mask-re`` regexes (Python ``re``, applied in given order)
  * built-in (unless builtin_masks=False):
      - addresses        ``0x[0-9a-fA-F]{6,}``  (-> '0x…')
      - id values        ``\\bid=\\d+``          (-> 'id=…')
      - temp paths       (-> '…') see ``builtin_masks()`` (IMPLEMENTED, the
                         single source of truth): the temp dir
                         (tempfile.gettempdir() and its realpath) in THREE
                         spellings -- raw ``C:\\T\\x``, repr-escaped
                         ``C:\\\\T\\\\x`` (how it appears inside a str
                         repr / display) and forward-slash ``C:/T/x`` --
                         case-insensitive on Windows, plus any following
                         path chars (``[^\\s'"<>|,;)\\]}]*``); and the generic
                         ``/tmp/...``, ``/var/folders/...`` (also with the
                         macOS ``/private`` prefix: /tmp and /var are
                         symlinks there) and
                         ``...AppData<sep>Local<sep>Temp<sep>...`` (any of the
                         three separator spellings) patterns.
  * with mask_time: ISO-8601 timestamps (``\\d{4}-\\d{2}-\\d{2}[T ]\\d{2}:\\d{2}(:\\d{2}(\\.\\d+)?)?(Z|[+-]\\d{2}:?\\d{2})?``),
    epoch-looking numbers in [1e9, 3e9] (with optional fraction), clock
    times / timedeltas (``12:34:56``, ``0:00:01.25``) and DURATIONS: a
    number followed by a time unit (``0.07s``, ``in 0.07s``, ``0.123
    seconds``, ``12 ms``, ``3.5 sec``, ``250us``/``µs``, ``40ns``, ``2 min``),
    so test-runner summaries (pytest ``1 passed in 0.07s``, unittest ``Ran 3
    tests in 0.002s``) compare equal.
``--mask NAME`` (``ignored(name)``) makes the variable invisible to every
comparison (classify and walk skip it); dotted paths match the base name.

Texts (stdout/stderr) are compared line by line with masks applied per line
(``first_text_diff``).
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from functools import lru_cache
from typing import Iterable, Optional

from forkpoint.config import Options
from forkpoint.tracefile.model import Enc


#: characters that may follow a temp-dir prefix inside one path
_PATH_TAIL = r"""[^\s'"<>|,;)\]}]*"""
_SEP = r"(?:\\\\|\\|/)"  # repr-escaped '\\', raw '\', or '/'


def _spellings(path: str) -> list[str]:
    """Raw, repr-escaped and forward-slash spellings of a path (deduped)."""
    raw = path.rstrip("\\/")
    fwd = raw.replace("\\", "/")
    esc = fwd.replace("/", "\\\\")
    back = fwd.replace("/", "\\")
    out: list[str] = []
    for v in (esc, back, fwd):  # longest spelling first
        if v and v not in out:
            out.append(v)
    return out


@lru_cache(maxsize=8)
def builtin_masks(tempdir: Optional[str] = None) -> tuple:
    """The built-in masks as ((compiled_regex, replacement), ...), applied in
    this order: addresses, id values, temp paths. ``tempdir`` defaults to
    tempfile.gettempdir(); its realpath is masked too when it differs (8.3
    short names, junctions). This function is the contract's source of truth."""
    flags = re.IGNORECASE if sys.platform == "win32" else 0
    tdirs = [tempdir or tempfile.gettempdir()]
    try:
        real = os.path.realpath(tdirs[0])
        if real != tdirs[0]:
            tdirs.append(real)
    except (OSError, ValueError):
        pass
    alts: list[str] = []
    for t in tdirs:
        for sp in _spellings(t):
            if len(sp) >= 3 and re.escape(sp) not in alts:
                alts.append(re.escape(sp))
    masks = [
        (re.compile(r"0x[0-9a-fA-F]{6,}"), "0x…"),
        (re.compile(r"\bid=\d+"), "id=…"),
    ]
    if alts:
        masks.append((re.compile("(?:" + "|".join(alts) + ")" + _PATH_TAIL, flags), "…"))
    masks.append((re.compile(r"(?<![\w.])(?:/private)?/(?:tmp|var/folders)/" + _PATH_TAIL), "…"))
    masks.append((re.compile(r"[A-Za-z]:" + _SEP + r"(?:[^\s'\"<>|]*?)AppData" + _SEP + "Local" + _SEP + "Temp"
                             + _SEP + _PATH_TAIL, re.IGNORECASE), "…"))
    return tuple(masks)


def apply_builtin_masks(s: str, tempdir: Optional[str] = None) -> str:
    """``s`` with every built-in mask applied (helper for mask_text)."""
    for rx, rep in builtin_masks(tempdir):
        s = rx.sub(rep, s)
    return s


#: ISO-8601 timestamps (``--mask-time``); also the logging module's default asctime, whose
#: milliseconds follow a comma (``2026-12-17 10:39:29,701``)
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+|,\d{3}(?!\d))?)?"
                     r"(?:Z|[+-]\d{2}:?\d{2})?")
#: epoch-looking numbers (``--mask-time``); the value must lie in [1e9, 3e9]
_EPOCH_RE = re.compile(r"(?<![\w.])([123]\d{9})(\.\d+)?(?![\w.])")
#: durations (``--mask-time``): a number with a time unit (``0.07s``, ``0.123 seconds``, ``12 ms``)
_DURATION_RE = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s?(?:s|secs?|seconds?|ms|msecs?|milliseconds?|us|µs|μs|microseconds?|ns|"
    r"nanoseconds?|mins?|minutes?)(?![\w])")
#: clock times / timedeltas (``--mask-time``): ``12:34:56``, ``0:00:01.25``
_CLOCK_RE = re.compile(r"(?<![\w:.])\d{1,2}:\d{2}:\d{2}(?:\.\d+|,\d{3}(?!\d))?(?![\w:])")
#: an int display (--float-tol never applies to two ints)
_INT_RE = re.compile(r"[-+]?\d+")
#: a number inside a text line (--float-tol on output)
_NUM_RE = re.compile(r"(?<![\w.])[-+]?(?:\d+\.\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?|\d+[eE][-+]?\d+|\d+)"
                     r"(?!\w)(?!\.\d)")
#: a display truncated by the recorder contains '…' other than an address mask
_ADDR_ELLIPSIS = "0x…"
#: size of the per-Comparator mask_text memo (displays repeat a lot)
_MEMO_MAX = 50_000


def _epoch_sub(m: "re.Match") -> str:
    v = float(m.group(0))
    return "…" if 1e9 <= v <= 3e9 else m.group(0)


def _as_float(s: str) -> Optional[float]:
    """float(s) for numeric displays (ints too); None for anything else
    (quoted strings, containers, 'True', ...)."""
    if not s or len(s) > 64:
        return None
    c = s[0]
    if not (c.isdigit() or c in "+-." or c in "iInN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _truncated(display: str) -> bool:
    """True when the recorder cut the display (repr_len / max_elems /
    max_depth): it then contains '…' that is not an address mask."""
    return "…" in display.replace(_ADDR_ELLIPSIS, "")


class Comparator:
    """Value/text comparison under the configured masks."""

    def __init__(self, *, masks: Iterable[str] = (), mask_re: Iterable[str] = (), mask_time: bool = False,
                 builtin_masks: bool = True, float_tol: float = 0.0) -> None:
        self.masks = frozenset(masks)
        self.mask_re = list(mask_re)
        self.mask_time = mask_time
        self.builtin_masks = builtin_masks
        self.float_tol = float(float_tol)
        self._compiled: Optional[list] = None
        self._memo: dict = {}

    @classmethod
    def from_options(cls, options: Options) -> "Comparator":
        return cls(masks=options.mask, mask_re=options.mask_re, mask_time=options.mask_time,
                   builtin_masks=options.builtin_masks, float_tol=options.float_tol)

    def ignored(self, name: str) -> bool:
        """True if variable ``name`` (or the base of a dotted path) is masked."""
        return name in self.masks or name.split(".", 1)[0] in self.masks

    # ------------------------------------------------------------ masking
    def _rules(self) -> list:
        """[(compiled regex, replacement str | callable)] in application order.
        An invalid ``--mask-re`` raises ValueError naming the pattern."""
        if self._compiled is None:
            rules: list = []
            for pat in self.mask_re:
                try:
                    rules.append((re.compile(pat), "…"))
                except re.error as e:
                    raise ValueError(f"invalid --mask-re {pat!r}: {e}") from None
            if self.builtin_masks:
                rules.extend(builtin_masks())
            if self.mask_time:
                rules.append((_ISO_RE, "…"))
                rules.append((_CLOCK_RE, "…"))
                rules.append((_DURATION_RE, "…"))
                rules.append((_EPOCH_RE, _epoch_sub))
            self._compiled = rules
        return self._compiled

    def mask_text(self, s: str) -> str:
        """Apply all text masks (see module docstring)."""
        memo = self._memo
        hit = memo.get(s)
        if hit is not None:
            return hit
        out = s
        for rx, rep in self._rules():
            out = rx.sub(rep, out)
        if len(memo) >= _MEMO_MAX:
            memo.clear()
        memo[s] = out
        return out

    def _mask_mapped(self, s: str) -> tuple[str, list]:
        """``mask_text(s)`` plus, per char of the result, the raw index in
        ``s`` it came from (replacement chars map to the start of their match)."""
        text, idx = s, list(range(len(s)))
        for rx, rep in self._rules():
            parts: list = []
            pidx: list = []
            pos = 0
            changed = False
            for m in rx.finditer(text):
                a, b = m.span()
                r = rep(m) if callable(rep) else m.expand(rep) if "\\" in rep else rep
                if r == m.group(0):
                    continue
                changed = True
                parts.append(text[pos:a])
                pidx.extend(idx[pos:a])
                start = idx[a] if a < len(idx) else (idx[-1] + 1 if idx else 0)
                parts.append(r)
                pidx.extend([start] * len(r))
                pos = b
            if changed:
                parts.append(text[pos:])
                pidx.extend(idx[pos:])
                text, idx = "".join(parts), pidx
        return text, idx

    # ------------------------------------------------------------ values
    def equal(self, a: Optional[Enc], b: Optional[Enc]) -> bool:
        """Normalized equality of two encs (see module docstring).

        Refinement: a display the recorder truncated (it contains '…' that is
        not an address mask) only shows a prefix of the value, so when BOTH
        encs carry hashes and either display is truncated, the hashes alone
        decide (two long lists that differ past the display limit are not
        equal just because their visible prefixes are)."""
        if a is None or b is None:
            return a is None and b is None
        if a is b:
            return True
        la, lb = isinstance(a, list), isinstance(b, list)
        if la and lb:
            ha = a[1] if len(a) > 1 else None
            hb = b[1] if len(b) > 1 else None
            if ha is not None and ha == hb:
                return True
        da = a if not la else (str(a[0]) if a else "")
        db = b if not lb else (str(b[0]) if b else "")
        if la and lb and (_truncated(da) or _truncated(db)):
            return False
        if da == db:
            return True
        if self.mask_text(da) == self.mask_text(db):
            return True
        fa = _as_float(da)
        if fa is None:
            return False
        fb = _as_float(db)
        if fb is None:
            return False
        return self._close(da, db, fa, fb)

    def _close(self, da: str, db: str, fa: float, fb: float) -> bool:
        """Rule 3 for two numeric displays (ints: exact)."""
        if _INT_RE.fullmatch(da) and _INT_RE.fullmatch(db):
            try:
                return int(da) == int(db)
            except ValueError:
                return False
        if fa != fa and fb != fb:  # NaN == NaN here
            return True
        if fa == fb:
            return True
        tol = self.float_tol
        if tol <= 0:
            return False
        try:
            return abs(fa - fb) <= max(tol, tol * max(abs(fa), abs(fb)))
        except OverflowError:
            return False

    def equal_text(self, a: str, b: str) -> bool:
        """mask_text(a) == mask_text(b) (with --float-tol: ``lines_equal``
        per line)."""
        if a == b:
            return True
        ma, mb = self.mask_text(a), self.mask_text(b)
        if ma == mb:
            return True
        return self.float_tol > 0 and self._numbers_close(ma, mb)

    def lines_equal(self, a: str, b: str) -> bool:
        """Two output lines are equal: masked texts equal, or (--float-tol)
        equal except for float literals that are within the tolerance."""
        return self.equal_text(a, b)

    def _numbers_close(self, ma: str, mb: str) -> bool:
        """Masked texts that differ only in numbers equal by rule 3."""
        pa, pb = _NUM_RE.split(ma), _NUM_RE.split(mb)
        if len(pa) != len(pb):
            return False
        na, nb = _NUM_RE.findall(ma), _NUM_RE.findall(mb)
        if pa != pb or len(na) != len(nb):
            return False
        for x, y in zip(na, nb):
            if x == y:
                continue
            fx, fy = _as_float(x), _as_float(y)
            if fx is None or fy is None or not self._close(x, y, fx, fy):
                return False
        return True

    def diff_deltas(self, da: dict, db: dict) -> list[str]:
        """Names (not ignored) whose values differ between two deltas/arg dicts
        (a name present in one dict only counts as differing). Sorted by
        first appearance: da's order, then db-only names in db's order."""
        if da is db or (not da and not db):
            return []
        out: list[str] = []
        masks = self.masks
        for name, va in da.items():
            if masks and self.ignored(name):
                continue
            if name not in db or not self.equal(va, db[name]):
                out.append(name)
        for name in db:
            if name not in da and not (masks and self.ignored(name)):
                out.append(name)
        return out

    # ------------------------------------------------------------ texts
    def first_text_diff(self, a: str, b: str) -> Optional[tuple[int, int, int, int]]:
        """First difference of two texts under masks, or None if equal.

        Split both on '\\n' (keeping line starts); find the first line index k
        where mask_text(line_a) != mask_text(line_b) (a missing line counts as
        ''). Within that line, compare the masked strings char by char to find
        the first differing masked position p, and map p back to raw offsets
        on each side (each masked char remembers the raw index it came from;
        '…' maps to the start of its match; p beyond the end maps to the line
        end). Returns (line_no_1based, col_1based_in_A, offset_a, offset_b)
        where offsets are 0-based char offsets into the full texts.
        """
        if a == b:
            return None
        la, lb = a.split("\n"), b.split("\n")
        start_a = start_b = 0
        for k in range(max(len(la), len(lb))):
            ra = la[k] if k < len(la) else ""
            rb = lb[k] if k < len(lb) else ""
            sa = start_a if k < len(la) else len(a)
            sb = start_b if k < len(lb) else len(b)
            if ra != rb and not self.equal_text(ra, rb):
                ma, ia = self._mask_mapped(ra)
                mb, ib = self._mask_mapped(rb)
                p = 0
                n = min(len(ma), len(mb))
                while p < n and ma[p] == mb[p]:
                    p += 1
                off_a = ia[p] if p < len(ia) else len(ra)
                off_b = ib[p] if p < len(ib) else len(rb)
                return (k + 1, off_a + 1, sa + off_a, sb + off_b)
            if k < len(la):
                start_a += len(ra) + 1
            if k < len(lb):
                start_b += len(rb) + 1
        return None
