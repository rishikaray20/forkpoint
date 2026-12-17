"""Myers O(ND) diff with a D cap and patience-anchor fallback.

FROZEN INTERFACE.

A *script* is a list of run-length hunks ``(tag, i, j, n)``:

* ``('=', i, j, n)``  a[i:i+n] == b[j:j+n] element-wise (matched)
* ``('-', i, j, n)``  a[i:i+n] deleted (only in A); j = current position in b
* ``('+', i, j, n)``  b[j:j+n] inserted (only in B); i = current position in a

Invariants of every script returned by :func:`diff`:

1. Hunks tile both sequences in order: concatenating '='/'-' ranges gives
   ``range(len(a))`` and '='/'+' ranges gives ``range(len(b))``.
2. ``n >= 1`` for every hunk; adjacent hunks never share a tag.
3. Between two '=' hunks (or at either end) the '-' hunk, if any, comes
   BEFORE the '+' hunk.
4. The '=' hunks form a common subsequence; when the edit distance D <=
   ``d_cap`` it is a LONGEST common subsequence (Myers' greedy forward
   algorithm; ties resolved like the classic algorithm: prefer deletions
   first, i.e. the "A-major" path).
5. When D would exceed ``d_cap``: fall back to patience anchoring -- elements
   occurring exactly once in both a and b are matched by LIS over their
   positions; recurse into the gaps between anchors (with the same d_cap);
   gaps with no unique anchors are index-paired: equal elements at the same
   offset within the gap become '=', others become '-' then '+'. The result
   is still a valid common subsequence (not necessarily longest).
6. Deterministic. Elements only need ``__eq__`` and ``__hash__``.

Complexity: O((N+M)·D) time with D <= d_cap, O(N+M) extra memory for the
linear-space variant or O(D^2) for the trace-back variant (implementer's
choice; must handle len(a)=len(b)=1e6 with small D in well under 30 s).
"""

from __future__ import annotations

from bisect import bisect_left
from typing import Hashable, Optional, Sequence

Hunk = tuple  # (tag: str, i: int, j: int, n: int)

DEFAULT_D_CAP = 2000

# Longest run compared with one slice comparison while following a snake.
_GALLOP_MAX = 4096


def diff(a: Sequence[Hashable], b: Sequence[Hashable], *, d_cap: int = DEFAULT_D_CAP) -> list[Hunk]:
    """Return the edit script of a -> b (see module docstring).
    ``diff([], [])`` == []; identical inputs give a single '=' hunk."""
    a = a if isinstance(a, list) else list(a)
    b = b if isinstance(b, list) else list(b)
    return _hunks(_match(a, b, d_cap), len(a), len(b))


def lcs_pairs(a: Sequence[Hashable], b: Sequence[Hashable], *, d_cap: int = DEFAULT_D_CAP) -> list[tuple[int, int]]:
    """All matched index pairs (i, j) of ``diff(a, b)``, increasing in both."""
    a = a if isinstance(a, list) else list(a)
    b = b if isinstance(b, list) else list(b)
    return _match(a, b, d_cap)


def patience_anchors(a: Sequence[Hashable], b: Sequence[Hashable]) -> list[tuple[int, int]]:
    """Pairs (i, j) of elements unique in both sequences whose positions form
    the longest increasing subsequence (patience sorting). Increasing in both."""
    return _patience(a, 0, len(a), b, 0, len(b))


# ---------------------------------------------------------------- internals
def _patience(a, alo: int, ahi: int, b, blo: int, bhi: int) -> list[tuple[int, int]]:
    """patience_anchors restricted to a[alo:ahi] / b[blo:bhi] (absolute indexes)."""
    count_a: dict = {}
    pos_a: dict = {}
    for i in range(alo, ahi):
        x = a[i]
        count_a[x] = count_a.get(x, 0) + 1
        pos_a[x] = i
    count_b: dict = {}
    pos_b: dict = {}
    for j in range(blo, bhi):
        x = b[j]
        if x in count_a:
            count_b[x] = count_b.get(x, 0) + 1
            pos_b[x] = j
    cands = [(pos_a[x], j) for x, j in pos_b.items() if count_b[x] == 1 and count_a[x] == 1]
    if not cands:
        return []
    cands.sort()
    # LIS over the b positions (all distinct): patience sorting with back links
    tails: list[int] = []  # smallest tail j of an increasing run of length k+1
    tail_idx: list[int] = []
    back = [-1] * len(cands)
    for n, (_, j) in enumerate(cands):
        k = bisect_left(tails, j)
        if k == len(tails):
            tails.append(j)
            tail_idx.append(n)
        else:
            tails[k] = j
            tail_idx[k] = n
        back[n] = tail_idx[k - 1] if k > 0 else -1
    out = []
    n = tail_idx[-1]
    while n >= 0:
        out.append(cands[n])
        n = back[n]
    out.reverse()
    return out


def _snake(a, b, x: int, y: int, n: int, m: int) -> int:
    """Advance (x, y) along equal elements; returns the new x (y moves alike).
    Long runs are compared slice-wise (galloping) so identical stretches of
    millions of elements cost C-speed comparisons, not a Python loop."""
    if x >= n or y >= m or a[x] != b[y]:
        return x
    x += 1
    y += 1
    step = 8
    while x < n and y < m:
        e = min(n - x, m - y, step)
        if a[x:x + e] == b[y:y + e]:
            x += e
            y += e
            if step < _GALLOP_MAX:
                step <<= 1
        elif e <= 8:
            while x < n and y < m and a[x] == b[y]:
                x += 1
                y += 1
            return x
        else:
            step = e >> 1
    return x


def _common_suffix(a, alo: int, ahi: int, b, blo: int, bhi: int) -> int:
    k = 0
    lim = min(ahi - alo, bhi - blo)
    step = 8
    while k < lim:
        e = min(lim - k, step)
        if a[ahi - k - e:ahi - k] == b[bhi - k - e:bhi - k]:
            k += e
            if step < _GALLOP_MAX:
                step <<= 1
        elif e <= 8:
            while k < lim and a[ahi - k - 1] == b[bhi - k - 1]:
                k += 1
            return k
        else:
            step = e >> 1
    return k


def _myers(a: list, b: list, cap: int) -> Optional[list[tuple[int, int]]]:
    """Greedy forward Myers on whole lists: the matched pairs of one LCS, or
    None when the edit distance exceeds ``cap``. Trace-back variant: keeps
    one V snapshot per D (O(D^2) memory, bounded by the cap)."""
    n, m = len(a), len(b)
    lim = min(cap, n + m)
    off = lim + 1
    v = [0] * (2 * lim + 3)
    snaps: list[list[int]] = []
    found = -1
    for d in range(lim + 1):
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and v[off + k - 1] < v[off + k + 1]):
                x = v[off + k + 1]  # down: insertion of b[y]
            else:
                x = v[off + k - 1] + 1  # right: deletion of a[x]
            y = x - k
            if x < n and y < m and a[x] == b[y]:
                x = _snake(a, b, x, y, n, m)
            v[off + k] = x
            if x >= n and x - k >= m:
                found = d
                break
        snaps.append(v[off - d:off + d + 1])
        if found >= 0:
            break
    if found < 0:
        return None
    pairs: list[tuple[int, int]] = []
    x, y = n, m
    for d in range(found, 0, -1):
        vp = snaps[d - 1]  # round d-1, index = k + d - 1
        k = x - y
        if k == -d or (k != d and vp[k - 1 + d - 1] < vp[k + 1 + d - 1]):
            pk = k + 1
            px = vp[pk + d - 1]
            sx = px
        else:
            pk = k - 1
            px = vp[pk + d - 1]
            sx = px + 1
        while x > sx:
            x -= 1
            y -= 1
            pairs.append((x, y))
        x, y = px, px - pk
    while x > 0 and y > 0:
        x -= 1
        y -= 1
        pairs.append((x, y))
    pairs.reverse()
    return pairs


def _match(a: list, b: list, cap: int) -> list[tuple[int, int]]:
    """Matched pairs of the script (module docstring, invariants 4 and 5).

    Work list of tasks processed LIFO so pairs come out in increasing order:
    ``("r", alo, ahi, blo, bhi)`` a range to diff, ``("p", pairs)`` literal
    pairs to emit. No recursion, so pathological inputs cannot hit the
    interpreter's recursion limit."""
    out: list[tuple[int, int]] = []
    tasks: list = [("r", 0, len(a), 0, len(b))]
    while tasks:
        t = tasks.pop()
        if t[0] == "p":
            out.extend(t[1])
            continue
        _, alo, ahi, blo, bhi = t
        # common prefix
        if alo < ahi and blo < bhi and a[alo] == b[blo]:
            x = _snake(a, b, alo, blo, ahi, bhi)
            out.extend(zip(range(alo, x), range(blo, blo + (x - alo))))
            blo += x - alo
            alo = x
        # common suffix (emitted after the middle)
        k = _common_suffix(a, alo, ahi, b, blo, bhi) if alo < ahi and blo < bhi else 0
        if k:
            ahi -= k
            bhi -= k
            tasks.append(("p", list(zip(range(ahi, ahi + k), range(bhi, bhi + k)))))
        if alo >= ahi or blo >= bhi:
            continue
        # only elements present on both sides can ever match: drop the others
        # (keeps every LCS, and makes D of the remaining problem smaller)
        sa = set(a[alo:ahi])
        common = sa.intersection(b[blo:bhi])
        if not common:
            continue
        ia = [i for i in range(alo, ahi) if a[i] in common]
        ib = [j for j in range(blo, bhi) if b[j] in common]
        ea = [a[i] for i in ia]
        eb = [b[j] for j in ib]
        res = _myers(ea, eb, cap)
        if res is not None:
            out.extend((ia[p], ib[q]) for p, q in res)
            continue
        # D > cap: patience anchors (unique on both sides), then the gaps
        anchors = _patience(ea, 0, len(ea), eb, 0, len(eb))
        if not anchors:
            # index pairing of the range: equal elements at the same offset
            out.extend((alo + d, blo + d) for d in range(min(ahi - alo, bhi - blo))
                       if a[alo + d] == b[blo + d])
            continue
        sub: list = []
        pa, pb = alo, blo
        for p, q in anchors:
            i, j = ia[p], ib[q]
            sub.append(("r", pa, i, pb, j))
            sub.append(("p", [(i, j)]))
            pa, pb = i + 1, j + 1
        sub.append(("r", pa, ahi, pb, bhi))
        tasks.extend(reversed(sub))
    return out


def _hunks(pairs: list[tuple[int, int]], n: int, m: int) -> list[Hunk]:
    """Run-length hunks from increasing matched pairs ('-' before '+')."""
    out: list[Hunk] = []
    i = j = 0
    eq_i = eq_j = eq_n = 0
    for pi, pj in pairs:
        if pi == i and pj == j and eq_n:
            eq_n += 1
        else:
            if eq_n:
                out.append(("=", eq_i, eq_j, eq_n))
            if pi > i:
                out.append(("-", i, j, pi - i))
            if pj > j:
                out.append(("+", pi, j, pj - j))
            eq_i, eq_j, eq_n = pi, pj, 1
        i, j = pi + 1, pj + 1
    if eq_n:
        out.append(("=", eq_i, eq_j, eq_n))
    if n > i:
        out.append(("-", i, j, n - i))
    if m > j:
        out.append(("+", n, j, m - j))
    return out


def ops(script: list[Hunk]) -> list[tuple[str, int, int]]:
    """Expand hunks into one op per element: ('=', i, j) | ('-', i, j) | ('+', i, j)
    where for '-' j is the insertion position in b and for '+' i the position in a."""
    out: list[tuple[str, int, int]] = []
    for tag, i, j, n in script:
        for k in range(n):
            if tag == "=":
                out.append(("=", i + k, j + k))
            elif tag == "-":
                out.append(("-", i + k, j))
            else:
                out.append(("+", i, j + k))
    return out
