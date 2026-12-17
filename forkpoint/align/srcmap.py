"""Line mapping between two versions of the same files (git mode).

FROZEN INTERFACE.

For every file present at both revisions, a Myers diff (align.myers.diff,
over the lines' text with trailing whitespace stripped) maps unchanged lines
A<->B. Lines inside '-'/'+' hunks are *changed*: ``a_to_b``/``b_to_a`` return
None for them and ``is_changed`` is True.

Modified-line pairing ("Lmod")
------------------------------
A *replace hunk* is a '-' hunk immediately followed by a '+' hunk (myers puts
'-' first within a change). Inside each replace hunk, lines are PAIRED so an
edited statement (``range(1, n+1)`` -> ``range(1, n)``) still aligns with
its old version:

* head(line) = (indentation width, first token) where the first token is the
  regex ``[A-Za-z_]\\w*|\\S`` matched after the indentation ('' for blank
  lines; blank and comment-only lines are never paired);
* the pairs are the LCS of the two hunks' head sequences
  (``align.myers.diff`` over the heads, '=' hunks), i.e. ordered, 1:1, and
  only between lines that start the same kind of statement at the same
  indentation (``for`` with ``for``, ``total`` with ``total``...).

Pairing refinements (fixer round 6): lines of a *moved block* (a run of at
least ``MOVE_MIN`` identical statement lines that the diff shows deleted in
one place and inserted in another, e.g. a function moved within the file)
map like unchanged lines (``a_to_b`` / ``b_to_a``, not changed). A ``def`` /
``class`` line pairs only with a ``def`` / ``class`` of the same name, unless
its name exists in its own revision only (a renamed function still pairs
with the other revision's new name), so reordered functions are never
reported as one function edited into another.

A paired line is still *changed* (``is_changed`` True, no ``a_to_b``
mapping, CODE origins apply to it), but ``modified_pair`` returns its
partner and its alignment key is ``("Lmod", file, a_line)`` on BOTH sides,
so the aligner matches the edited loop header / statement and the
divergence shows up inside it (EXTRA_ITERATION, VALUE...) instead of as a
whole unmatched loop. Unpaired changed lines keep the ``Lnew`` key and never
match. (This resolves SPEC 5.2 "edited lines never falsely match" vs the
SPEC 8.3 git test, whose edited loop header must still pair.)

Alignment keys (used by align/aligner.py, see ``SrcMap.line_key``):

* run/flaky/diff mode: ``SrcMap.identity()`` -> key of (side, file, line) is
  just ``line``
* git mode, A line ``l``: ``l`` if mapped; ``("Lmod", file, l)`` if paired;
  else ``("Lnew", file, hash(text))``.
* git mode, B line ``m``: ``b_to_a(file, m)`` if mapped; ``("Lmod", file,
  modified_pair(file, 'b', m))`` if paired; else ``("Lnew", file, hash(text))``.
* A file present at only one revision: all its lines are unmapped and
  unpaired.

``hash(text)`` here means a deterministic digest of the stripped line text
(e.g. ``hashlib.blake2b(text.encode(), digest_size=8).hexdigest()``), never
the builtin ``hash`` (which is salted per process).

so that shifted unchanged lines match, edited statements pair with their old
version, and inserted/deleted lines never falsely match.

Details of this implementation:

* Lines are split on '\n', '\r\n' and '\r' only (like the tokenizer; a
  form feed is not a line break); trailing whitespace is ignored when
  comparing, so a CRLF checkout of the same text maps 1:1.
* File names are compared with ``os.path.normcase`` on '/'-normalized names
  (case-insensitive on Windows).
* A file that is not in the map at all (never given to ``build``) is
  treated as unchanged: identity mapping, key = the line itself.
* A line number past the end of a side's text (or in a file absent on that
  side) has no counterpart; its ``Lnew`` key also includes the side and line
  so two unknown lines never match each other.

Renamed files (round 3, run/diff modes)
---------------------------------------
``SrcMap.build(sources, renames={a_file: b_file})`` maps a file that has
another NAME in B (``python impl_old.py`` vs ``python impl_new.py``): the
FileMap is keyed by A's name, ``FileMap.b_file`` holds B's, and lookups by
either name find it (``a_to_b``/``b_to_a``/``is_changed``/``line_key``/
``text``). ``canon(side, file)`` returns A's name for B's renamed file; the
aligner uses it for callee files in Call keys, so the two entry scripts'
``<module>`` frames (and their functions) pair. ``for_runs(trace_a,
trace_b)`` builds such a map for two runs of different scripts (None when
the runs record the same files): the entry scripts (root ``<module>``
files) are paired when each is recorded on one side only, and other
one-sided user files are paired with a one-sided file of the other side
when their texts are clearly the same file (>= 50 % equal lines, mutual
best match).
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Hashable, Optional

_TOKEN_RE = re.compile(r"[A-Za-z_]\w*|\S")
_TAB = 8


def split_lines(text: Optional[str]) -> list:
    """Lines of ``text`` without line endings ('\n', '\r\n', '\r'); [] for None."""
    if not text:
        return []
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = t.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def head(line: str):
    """(indentation width, first token) of a line, or None for blank and
    comment-only lines (they are never paired)."""
    body = line.lstrip(" \t\f")
    if not body.strip() or body.startswith("#"):
        return None
    indent = len(line[: len(line) - len(body)].replace("\f", "").expandtabs(_TAB))
    m = _TOKEN_RE.match(body)
    return (indent, m.group(0) if m else "")


#: a moved block maps like unchanged lines when it holds at least this many statement lines
MOVE_MIN = 2
#: passes of moved-block detection (each finds blocks in one relative order)
MOVE_PASSES = 8
_DEF_RE = re.compile(r"\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)")


def _def_names(lines: list) -> frozenset:
    """Names of the functions / classes a text defines (any indentation)."""
    out = set()
    for ln in lines:
        m = _DEF_RE.match(ln)
        if m:
            out.add(m.group(1))
    return frozenset(out)


def _pair_head(line: str, other_defs: frozenset):
    """``head`` for modified-line pairing: a ``def`` / ``class`` line whose
    name the other revision also defines carries that name, so it pairs only
    with the same function (reordered functions never pair with each other);
    a name the other revision lacks (a rename) pairs by indentation alone."""
    h = head(line)
    if h is None or h[1] not in ("def", "class", "async"):
        return h
    m = _DEF_RE.match(line)
    if m is None:
        return h
    name = m.group(1)
    return (h[0], "def", name if name in other_defs else None)


def _scoped(h, scope: Optional[str], other_defs: frozenset):
    """A pairing head extended with the enclosing function when the other
    revision defines a function of that name: statements of ``tax_for`` pair
    only with statements of ``tax_for`` (never with a ``return`` of another
    function that happens to sit in the same change hunk)."""
    if h is None:
        return _Unpaired()
    return h + ((scope if scope in other_defs else None),)


def line_digest(text: str) -> str:
    """Deterministic digest of a line's text (trailing whitespace ignored)."""
    return hashlib.blake2b(text.rstrip().encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()


def _norm(file: str) -> str:
    return os.path.normcase(str(file).replace("\\", "/"))


class _Unpaired:
    """A head that equals nothing (blank / comment lines inside a hunk)."""

    __slots__ = ()

    def __eq__(self, other):
        return self is other

    def __hash__(self):
        return id(self)


@dataclass
class FileMap:
    """Mapping for one file. Dicts are 1-based line -> 1-based line."""

    file: str
    a_to_b: dict = field(default_factory=dict)
    b_to_a: dict = field(default_factory=dict)
    a_lines: list = field(default_factory=list)  # A text lines (no newline); [] if absent at A
    b_lines: list = field(default_factory=list)  # B text lines; [] if absent at B
    a_mod: dict = field(default_factory=dict)  # A line -> paired B line (replace hunks, "Lmod")
    b_mod: dict = field(default_factory=dict)  # B line -> paired A line
    b_file: Optional[str] = None  # B's name of the file when it differs (renamed file), else None
    a_moved: set = field(default_factory=set)  # A lines of moved blocks (mapped, but not in place)
    b_moved: set = field(default_factory=set)  # B lines of moved blocks

    @classmethod
    def build(cls, file: str, text_a: Optional[str], text_b: Optional[str],
              b_file: Optional[str] = None) -> "FileMap":
        from forkpoint.align.myers import diff

        fm = cls(file, a_lines=split_lines(text_a), b_lines=split_lines(text_b),
                 b_file=b_file if b_file and _norm(b_file) != _norm(file) else None)
        if text_a is None or text_b is None:
            return fm
        ka = [s.rstrip() for s in fm.a_lines]
        kb = [s.rstrip() for s in fm.b_lines]
        script = diff(ka, kb)
        replaced = []  # replace hunks: (0-based A start, count, 0-based B start, count)
        deleted: list = []  # 0-based A lines of '-' hunks
        inserted: list = []  # 0-based B lines of '+' hunks
        pending_del = None  # the '-' hunk just before, for replace hunks
        for tag, i, j, n in script:
            if tag == "=":
                for k in range(n):
                    fm.a_to_b[i + k + 1] = j + k + 1
                    fm.b_to_a[j + k + 1] = i + k + 1
                pending_del = None
            elif tag == "-":
                pending_del = (i, n)
                deleted.extend(range(i, i + n))
            else:  # '+'
                inserted.extend(range(j, j + n))
                if pending_del is not None:
                    replaced.append((pending_del[0], pending_del[1], j, n))
                pending_del = None
        fm._moves(deleted, inserted)
        defs_a = _def_names(fm.a_lines)
        defs_b = _def_names(fm.b_lines)
        for i0, na, j0, nb in replaced:
            fm._pair([i0 + k for k in range(na) if i0 + k + 1 not in fm.a_to_b],
                     [j0 + k for k in range(nb) if j0 + k + 1 not in fm.b_to_a], defs_a, defs_b)
        return fm

    def _moves(self, deleted: list, inserted: list) -> None:
        """Moved blocks: runs of identical lines that the diff shows as
        deleted in one place and inserted in another (a function moved
        within the file) map like unchanged lines when the run holds at least
        MOVE_MIN statement lines (blank and comment lines do not count)."""
        from forkpoint.align.myers import diff

        # same indentation required: a statement moved into another block (an extracted
        # function) runs in another frame or loop and must not pair with its old self.
        # Several passes: an LCS keeps one order, so blocks that swapped places are found
        # one per pass.
        for _pass in range(MOVE_PASSES):
            if not deleted or not inserted:
                return
            da = [self.a_lines[i].rstrip() for i in deleted]
            db = [self.b_lines[j].rstrip() for j in inserted]
            found = False
            for tag, i, j, n in diff(da, db):
                if tag != "=":
                    continue
                if sum(1 for k in range(n) if head(da[i + k]) is not None) < MOVE_MIN:
                    continue
                found = True
                for k in range(n):
                    la, lb = deleted[i + k] + 1, inserted[j + k] + 1
                    self.a_to_b[la] = lb
                    self.b_to_a[lb] = la
                    self.a_moved.add(la)
                    self.b_moved.add(lb)
            if not found:
                return
            deleted = [i for i in deleted if i + 1 not in self.a_moved]
            inserted = [j for j in inserted if j + 1 not in self.b_moved]

    def _pair(self, rows_a: list, rows_b: list, defs_a: frozenset = frozenset(),
              defs_b: frozenset = frozenset()) -> None:
        """Modified-line pairing inside one replace hunk (0-based rows of each
        side that are still changed). A ``def`` / ``class`` line pairs only
        with the same name, unless its name is defined in its own revision
        only (a renamed function pairs with another renamed one)."""
        from forkpoint.align.myers import diff

        sa, sb = self._scopes("a"), self._scopes("b")
        ha = [_scoped(_pair_head(self.a_lines[k], defs_b), sa[k], defs_b) for k in rows_a]
        hb = [_scoped(_pair_head(self.b_lines[k], defs_a), sb[k], defs_a) for k in rows_b]
        for tag, i, j, n in diff(ha, hb):
            if tag != "=":
                continue
            for k in range(n):
                la, lb = rows_a[i + k] + 1, rows_b[j + k] + 1
                self.a_mod[la] = lb
                self.b_mod[lb] = la

    def lines(self, side: str) -> list:
        return self.a_lines if side == "a" else self.b_lines

    def _scopes(self, side: str) -> list:
        """Per 0-based row: the name of the innermost enclosing ``def`` /
        ``class`` (by indentation), or None at module level (cached)."""
        cache = self.__dict__.setdefault("_scope_cache", {})
        hit = cache.get(side)
        if hit is not None:
            return hit
        out = []
        stack: list = []  # (indent, name)
        for ln in self.lines(side):
            h = head(ln)
            if h is not None:
                while stack and stack[-1][0] >= h[0]:
                    stack.pop()
            out.append(stack[-1][1] if stack else None)
            if h is not None:
                m = _DEF_RE.match(ln)
                if m:
                    stack.append((h[0], m.group(1)))
        cache[side] = out
        return out


class SrcMap:
    """Per-file line maps for two revisions (A = old/REV_A, B = new/REV_B)."""

    def __init__(self, files: Optional[dict] = None, *, identity: bool = False) -> None:
        self.files: dict[str, FileMap] = files or {}
        self.is_identity = identity
        self._by_norm: dict[str, FileMap] = {_norm(f): fm for f, fm in self.files.items()}
        self._renamed_b: dict[str, FileMap] = {}  # normalized B name -> FileMap of a renamed file
        for fm in self.files.values():
            if fm.b_file:
                self._renamed_b[_norm(fm.b_file)] = fm
                self._by_norm.setdefault(_norm(fm.b_file), fm)

    @classmethod
    def identity(cls) -> "SrcMap":
        """No-op map (run/flaky/diff modes): every line maps to itself."""
        return cls(identity=True)

    @classmethod
    def build(cls, sources: dict, renames: Optional[dict] = None) -> "SrcMap":
        """``sources``: {file: (text_a | None, text_b | None)} -> SrcMap.
        Texts are full file contents ('\\n' newlines; CRLF tolerated).
        ``renames``: {A file: B file} for files whose name differs in B
        (``sources`` is then keyed by the A name; see "Renamed files")."""
        renames = renames or {}
        files = {}
        for f in sorted(sources):
            pair = sources[f]
            ta, tb = (pair if pair is not None else (None, None))
            files[f] = FileMap.build(f, ta, tb, b_file=renames.get(f))
        return cls(files)

    @classmethod
    def for_runs(cls, trace_a, trace_b) -> Optional["SrcMap"]:
        """A SrcMap for two runs whose scripts have different NAMES (run/diff
        modes; see "Renamed files"), or None when nothing is renamed (the
        identity map then applies)."""
        renames = paired_files(trace_a, trace_b)
        if not renames:
            return None
        return cls.build({fa: (trace_a.source_text(fa), trace_b.source_text(fb)) for fa, fb in renames.items()},
                         renames)

    def canon(self, side: str, file: str) -> str:
        """The A name of a file (B's renamed file -> A's name; else ``file``)."""
        if side == "b" and self._renamed_b and not self.is_identity:
            fm = self._renamed_b.get(_norm(file))
            if fm is not None:
                return fm.file
        return file

    # ------------------------------------------------------------ lookup
    def _fm(self, file: str) -> Optional[FileMap]:
        fm = self.files.get(file)
        if fm is None:
            fm = self._by_norm.get(_norm(file))
        return fm

    def b_to_a(self, file: str, line_b: int) -> Optional[int]:
        """A line for B's ``line_b``; None if changed/absent. Identity: line_b."""
        if self.is_identity:
            return line_b
        fm = self._fm(file)
        if fm is None:
            return line_b
        return fm.b_to_a.get(line_b)

    def a_to_b(self, file: str, line_a: int) -> Optional[int]:
        """B line for A's ``line_a``; None if changed/absent. Identity: line_a."""
        if self.is_identity:
            return line_a
        fm = self._fm(file)
        if fm is None:
            return line_a
        return fm.a_to_b.get(line_a)

    def is_changed(self, file: str, side: str, line: int) -> bool:
        """True if (side, file, line) has no counterpart on the other side."""
        if self.is_identity:
            return False
        fm = self._fm(file)
        if fm is None:
            return False
        return line not in (fm.a_to_b if side == "a" else fm.b_to_a)

    def is_moved(self, file: str, side: str, line: int) -> bool:
        """True if (side, file, line) belongs to a moved block: it maps to an
        identical line of the other side, but the block changed place (its
        statements may run in another order, e.g. functions defined in
        another order at module level)."""
        if self.is_identity:
            return False
        fm = self._fm(file)
        if fm is None:
            return False
        return line in (fm.a_moved if side == "a" else fm.b_moved)

    def has_moves(self, file: str, side: str = "a") -> bool:
        """True if ``file`` (named as on ``side``) has a moved block."""
        if self.is_identity:
            return False
        fm = self._fm(file) if side == "a" else self._fm(self.canon("b", file))
        return fm is not None and bool(fm.a_moved or fm.b_moved)

    def modified_pair(self, file: str, side: str, line: int) -> Optional[int]:
        """The paired line on the OTHER side for a changed line inside a
        replace hunk (see "Modified-line pairing"), else None. Identity: None."""
        if self.is_identity:
            return None
        fm = self._fm(file)
        if fm is None:
            return None
        return (fm.a_mod if side == "a" else fm.b_mod).get(line)

    def text(self, file: str, side: str, line: int) -> str:
        """Source text of a line on one side ('' if unknown)."""
        fm = self._fm(file)
        if fm is None:
            return ""
        lines = fm.lines(side)
        return lines[line - 1] if 1 <= line <= len(lines) else ""

    def line_key(self, side: str, file: str, line: int) -> Hashable:
        """Alignment key component for a line (see module docstring).
        Identity map: returns ``line`` unchanged."""
        if self.is_identity:
            return line
        fm = self._fm(file)
        if fm is None:
            return line
        if side == "a":
            if line in fm.a_to_b:
                return line
            if line in fm.a_mod:
                return ("Lmod", fm.file, line)
        else:
            mapped = fm.b_to_a.get(line)
            if mapped is not None:
                return mapped
            paired = fm.b_mod.get(line)
            if paired is not None:
                return ("Lmod", fm.file, paired)
        lines = fm.lines(side)
        if 1 <= line <= len(lines):
            return ("Lnew", fm.file, line_digest(lines[line - 1]))
        return ("Lnew", fm.file, f"{side}:{line}")


# ---------------------------------------------------------------- renamed files (run/diff modes)
#: at most this many one-sided files per side are compared by content
_PAIR_CAP = 40
#: share of equal lines needed to pair two one-sided files
_PAIR_MIN = 0.5


def _user_files(trace) -> list:
    return sorted({f for f in trace.files() if f and not f.startswith("<")})


def _entry_file(trace) -> Optional[str]:
    """File of the first root ``<module>`` frame (the entry script)."""
    for fid in getattr(trace, "roots", None) or []:
        fr = trace.frames.get(fid)
        if fr is not None and fr.code.qual == "<module>" and fr.code.file and not fr.code.file.startswith("<"):
            return fr.code.file
    return None


def similarity(text_a: Optional[str], text_b: Optional[str]) -> float:
    """Share of equal lines (myers '=' over stripped lines) of two texts:
    2 * equal / (len_a + len_b); 0.0 when either is missing/empty."""
    from forkpoint.align.myers import diff

    la, lb = [x.strip() for x in split_lines(text_a)], [x.strip() for x in split_lines(text_b)]
    if not la or not lb:
        return 0.0
    eq = sum(n for tag, _i, _j, n in diff(la, lb) if tag == "=")
    return 2.0 * eq / (len(la) + len(lb))


def paired_files(trace_a, trace_b) -> dict:
    """{A file: B file} for user files recorded under different names in the
    two runs: the entry scripts when both are one-sided, then one-sided
    files whose texts are >= 50 % equal lines and each other's best match.
    {} when the runs record the same files."""
    fa_all, fb_all = _user_files(trace_a), _user_files(trace_b)
    na = {_norm(f) for f in fa_all}
    nb = {_norm(f) for f in fb_all}
    only_a = [f for f in fa_all if _norm(f) not in nb]
    only_b = [f for f in fb_all if _norm(f) not in na]
    if not only_a or not only_b:
        return {}
    out: dict = {}
    ea, eb = _entry_file(trace_a), _entry_file(trace_b)
    if ea in only_a and eb in only_b:
        out[ea] = eb
        only_a.remove(ea)
        only_b.remove(eb)
    if only_a and only_b and len(only_a) <= _PAIR_CAP and len(only_b) <= _PAIR_CAP:
        score = {(x, y): similarity(trace_a.source_text(x), trace_b.source_text(y)) for x in only_a for y in only_b}
        best_a = {x: max(only_b, key=lambda y: (score[(x, y)], y)) for x in only_a}
        best_b = {y: max(only_a, key=lambda x: (score[(x, y)], x)) for y in only_b}
        for x in only_a:
            y = best_a[x]
            if best_b[y] == x and score[(x, y)] >= _PAIR_MIN:
                out[x] = y
    return out
