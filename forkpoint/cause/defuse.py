"""Static def/use facts per (file, line). SPEC 5.4.

FROZEN INTERFACE.

For a (file, line) the *statement* is the innermost ``ast.stmt`` whose line
range [lineno, end_lineno] contains ``line``; for compound statements
(if/elif/while/for/with/try/match/def/class) only the HEADER part counts
(test / iter+target / items / subject / decorators+defaults) -- never the body.
``elif`` is an If nested in orelse whose lineno is the elif line.

StmtInfo fields:
  uses        names loaded (ast.Name Load) in the statement (header part);
              for ``a.b.c`` loads both 'a' is in uses and 'a.b.c' in paths;
              subscript bases count as uses ('row' for ``row[2]``)
  paths       dotted attribute paths loaded ('entry.expires', 'self.x.y')
  defs        names stored: Assign/AnnAssign/AugAssign targets (Name, and
              the base names of tuple/list/starred targets), For targets,
              with-as, except-as, walrus (NamedExpr), import aliases,
              def/class names, del targets (as defs with deletion)
  def_paths   attribute stores: 'entry.expires' for ``entry.expires = ...``
              (the base 'entry' goes to ``mutates``, not ``defs``);
              subscript stores (``memo[n] = x``) put the base 'memo' in
              ``mutates`` only
  mutates     names whose object is mutated in place: subscript/attribute
              store bases, AugAssign on subscript/attribute, and method calls
              in MUTATING_METHODS on a Name (append, extend, insert, pop,
              remove, clear, update, add, discard, setdefault, sort, reverse,
              popitem, __setitem__)
  calls       CallSite per ast.Call in the statement, in source order
  branch      True if the line is an if/elif/while test, assert, match subject,
              or contains a ternary (IfExp) / comprehension ``if`` filter, or
              is a ``for`` header (loop continuation is a branch)
  branch_kind 'if' | 'elif' | 'while' | 'assert' | 'match' | 'ternary' | 'comp' | 'for' | None
  test_uses   names used by the branch condition only (If.test, While.test,
              Assert.test, Match.subject, IfExp.test, comprehension ifs,
              For.iter); a ``case`` line tests the enclosing match's
              subject: its names are in the case's uses and test_uses
  returns     True if the statement is a Return (or a Yield expression stmt)
  text        the statement's source text (header part for compound stmts),
              single line, whitespace-collapsed, <= 200 chars
  node        the ast node (header node) -- not serialized

CallSite fields:
  callee   dotted callee text ('foo', 'self.helper', 'random.choice'; '' if
           not a Name/Attribute chain)
  args     tuple of frozenset[str]: names used by each positional argument
  kwargs   tuple of (keyword, frozenset[str]) in source order (keyword None
           for ``**mapping``)
  starred  True if any ``*args``/``**kw`` is present (mapping unreliable)
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Callable, Optional

MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "pop", "remove", "clear", "update", "add", "discard",
    "setdefault", "sort", "reverse", "popitem", "__setitem__", "appendleft", "extendleft", "popleft",
})


@dataclass(frozen=True)
class CallSite:
    callee: str
    args: tuple = ()
    kwargs: tuple = ()
    starred: bool = False
    line: int = 0
    col: int = 0


@dataclass(frozen=True)
class StmtInfo:
    file: str
    line: int
    uses: frozenset = frozenset()
    paths: frozenset = frozenset()
    defs: frozenset = frozenset()
    def_paths: frozenset = frozenset()
    mutates: frozenset = frozenset()
    calls: tuple = ()
    branch: bool = False
    branch_kind: Optional[str] = None
    test_uses: frozenset = frozenset()
    returns: bool = False
    text: str = ""
    node: Optional[ast.AST] = field(default=None, compare=False, hash=False, repr=False)


EMPTY_STMT = StmtInfo(file="", line=0)

SourceProvider = Callable[[str], Optional[str]]  # file -> source text or None


class DefUse:
    """Parses each file once (``ast.parse`` of ``source(file)``) and caches
    StmtInfo per line. Unknown file / syntax error / no statement at line ->
    a StmtInfo with only file/line set (all sets empty)."""

    def __init__(self, source: SourceProvider) -> None:
        self.source = source
        self._files: dict = {}  # file -> _FileIndex | None
        self._cache: dict = {}  # (file, line) -> StmtInfo

    # ------------------------------------------------------------ parsing
    def _index(self, file: str) -> Optional["_FileIndex"]:
        if file in self._files:
            return self._files[file]
        idx = None
        try:
            text = self.source(file)
        except Exception:  # noqa: BLE001 - a broken provider means "unknown"
            text = None
        if text is not None:
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                tree = None
            if tree is not None:
                idx = _FileIndex(text, tree)
        self._files[file] = idx
        return idx

    def at(self, file: str, line: int) -> StmtInfo:
        key = (file, line)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        info = None
        idx = self._index(file)
        if idx is not None:
            nodes = idx.nodes_at(line)
            if nodes:
                info = _build_info(file, line, nodes, idx)
        if info is None:
            info = StmtInfo(file=file, line=line)
        self._cache[key] = info
        return info

    def imports(self, file: str) -> dict:
        """Import aliases of a module: {local name: dotted imported name} from
        every ``import``/``from ... import`` statement of the file (any
        depth), e.g. ``import time as t`` -> {"t": "time"}, ``from random
        import choice as pick`` -> {"pick": "random.choice"}. A name bound by
        two different imports is left out (ambiguous); star imports and
        relative imports are ignored. {} for an unknown file. Used by
        ``cause.sources.match(..., aliases=)`` to recognize origins called
        through an alias."""
        idx = self._index(file)
        if idx is None:
            return {}
        hit = getattr(idx, "_imports", None)
        if hit is not None:
            return hit
        out: dict = {}
        bad: set = set()

        def bind(local: str, target: str) -> None:
            if local in bad:
                return
            if out.get(local, target) != target:
                bad.add(local)
                out.pop(local, None)
                return
            out[local] = target

        for node in ast.walk(idx.tree):
            if isinstance(node, ast.Import):
                for al in node.names:
                    if al.asname:
                        bind(al.asname, al.name)
                    else:
                        head = al.name.split(".", 1)[0]
                        bind(head, head)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for al in node.names:
                    if al.name != "*":
                        bind(al.asname or al.name, f"{node.module}.{al.name}")
        idx._imports = out
        return out

    def params(self, file: str, first_line: int, qual: str) -> list[str]:
        """Parameter names (posonly, args, *vararg, kwonly, **kwarg in
        signature order) of the def/lambda starting at ``first_line`` whose
        name matches the last component of ``qual``."""
        idx = self._index(file)
        if idx is None:
            return []
        name = (qual or "").rsplit(".", 1)[-1]
        best = None
        for node in idx.functions:
            if isinstance(node, ast.Lambda):
                if name != "<lambda>":
                    continue
                starts = {node.lineno}
            else:
                if node.name != name:
                    continue
                starts = {node.lineno} | {d.lineno for d in node.decorator_list}
            if first_line in starts:
                best = node
                break
        if best is None:
            return []
        a = best.args
        out = [x.arg for x in a.posonlyargs] + [x.arg for x in a.args]
        if a.vararg is not None:
            out.append(a.vararg.arg)
        out += [x.arg for x in a.kwonlyargs]
        if a.kwarg is not None:
            out.append(a.kwarg.arg)
        return out

    @staticmethod
    def arg_names_for_param(call: CallSite, params: list[str], param: str) -> frozenset:
        """Names used by the argument expression bound to ``param`` at this
        call site (positional index or keyword); for bound methods the caller
        passes params without 'self'. Empty frozenset if unknown."""
        if call is None or param not in params:
            return frozenset()
        for kw, names in call.kwargs:
            if kw == param:
                return frozenset(names)
        i = params.index(param)
        if i < len(call.args):
            if call.starred:
                # a *args before position i shifts everything: only trust the
                # mapping when no starred argument precedes it
                if any(n is _STARRED for n in call.args[:i + 1]):
                    return frozenset()
            arg = call.args[i]
            return frozenset() if arg is _STARRED else frozenset(arg)
        return frozenset()


# =====================================================================
# implementation
# =====================================================================
class _Starred(frozenset):
    """Marker for a ``*expr`` positional argument (its names are unknown in
    terms of parameter mapping)."""


_STARRED = _Starred()
_COMPOUND = (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try, ast.Match,
             ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
if hasattr(ast, "TryStar"):
    _COMPOUND = _COMPOUND + (ast.TryStar,)
_TRY = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
TEXT_MAX = 200


class _FileIndex:
    """Per-file statement index: line -> header nodes."""

    __slots__ = ("text", "lines", "tree", "starts", "spans", "functions", "_elif", "subject", "_imports")

    def __init__(self, text: str, tree: ast.AST) -> None:
        self.text = text
        self.lines = text.splitlines()
        self.tree = tree
        self.starts: dict = {}  # line -> [header-bearing nodes starting there]
        self.spans: list = []  # (lineno, end_lineno, depth, node) for every stmt-like node
        self.functions: list = []
        self._elif: set = set()
        self.subject: dict = {}  # id(match_case) -> the enclosing Match's subject expression
        self._imports = None  # DefUse.imports() cache
        self._scan(tree, 0)

    def _add(self, node: ast.AST, depth: int, start: int, end: int) -> None:
        self.starts.setdefault(start, []).append(node)
        self.spans.append((start, end, depth, node))

    def _scan(self, node: ast.AST, depth: int) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCS):
                self.functions.append(child)
            if isinstance(child, ast.stmt):
                start = child.lineno
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    # decorators belong to the def's header (and co_firstlineno)
                    self._add(child, depth, child.lineno, _header_end(child))
                    for d in child.decorator_list:
                        self._add(_Deco(d, child), depth, d.lineno, d.end_lineno or d.lineno)
                else:
                    self._add(child, depth, start, child.end_lineno or start)
                if isinstance(child, ast.If):
                    for sub in child.orelse[:1]:
                        if isinstance(sub, ast.If) and len(child.orelse) == 1 and self._is_elif(sub):
                            self._elif.add(id(sub))
                if isinstance(child, _TRY):
                    for h in child.handlers:
                        hl = h.type.end_lineno if h.type is not None else h.lineno
                        self._add(h, depth + 1, h.lineno, hl or h.lineno)
                if isinstance(child, ast.Match):
                    for c in child.cases:
                        self.subject[id(c)] = child.subject
                        end = (c.guard or c.pattern).end_lineno or c.pattern.lineno
                        self._add(c, depth + 1, c.pattern.lineno, end)
                self._scan(child, depth + 1)
            elif isinstance(child, (ast.expr, ast.excepthandler, ast.match_case, ast.arguments,
                                    ast.withitem, ast.keyword, ast.comprehension, ast.pattern)):
                self._scan(child, depth)

    def _is_elif(self, node: ast.If) -> bool:
        ln = self.lines[node.lineno - 1] if 0 < node.lineno <= len(self.lines) else ""
        return ln[node.col_offset:node.col_offset + 4] == "elif"

    def is_elif(self, node: ast.AST) -> bool:
        return id(node) in self._elif

    def nodes_at(self, line: int) -> list:
        """Header nodes of the statement(s) for a line: every statement /
        handler / case STARTING on the line (in source order), else the
        innermost one whose header spans the line, else the innermost
        statement containing it."""
        nodes = self.starts.get(line)
        if nodes:
            return nodes
        best = None
        for start, end, depth, node in self.spans:
            if start <= line <= end and (best is None or depth > best[0] or
                                          (depth == best[0] and start >= best[1])):
                best = (depth, start, node)
        if best is not None:
            node = best[2]
            if isinstance(node, _COMPOUND) and not _header_spans(node, line):
                return []  # a blank/comment line inside a block body
            return [node]
        return []

    def segment(self, l1: int, c1: int, l2: int, c2: int) -> str:
        if not (0 < l1 <= len(self.lines)):
            return ""
        if l1 == l2:
            return _cut(self.lines[l1 - 1], c1, c2)
        parts = [_cut(self.lines[l1 - 1], c1, None)]
        for ln in range(l1 + 1, min(l2, len(self.lines) + 1)):
            parts.append(_strip_comment(self.lines[ln - 1]))
        if l2 <= len(self.lines):
            parts.append(_cut(self.lines[l2 - 1], 0, c2))
        return " ".join(parts)


class _Deco:
    """A decorator line of a def/class (its header part)."""

    __slots__ = ("expr", "owner", "lineno", "end_lineno")

    def __init__(self, expr: ast.expr, owner: ast.stmt) -> None:
        self.expr, self.owner = expr, owner
        self.lineno, self.end_lineno = expr.lineno, expr.end_lineno


def _cut(line: str, c1: int, c2) -> str:
    """Slice a source line by ast columns (UTF-8 byte offsets)."""
    b = line.encode("utf-8")
    seg = b[c1:] if c2 is None else b[c1:c2]
    return seg.decode("utf-8", "replace")


def _strip_comment(line: str) -> str:
    """Drop a trailing ``# comment`` (quote-aware, single line)."""
    q = None
    i = 0
    while i < len(line):
        c = line[i]
        if q:
            if c == "\\":
                i += 1
            elif c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "#":
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def header_nodes(node: ast.AST) -> list:
    """The parts of a statement that run on its header line(s): for compound
    statements only the test / iter + target / items / subject / decorators +
    defaults (never the body); simple statements are returned whole. Also
    accepts ExceptHandler, match_case, a decorator marker and an ``ast.Module``
    wrapping several statements (one line holding several statements)."""
    if node is None:
        return []
    if isinstance(node, ast.Module):
        out: list = []
        for s in node.body:
            out += header_nodes(s)
        return out
    if isinstance(node, _Deco):
        return [node.expr]
    if isinstance(node, (ast.If, ast.While)):
        return [node.test]
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [node.target, node.iter]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return list(node.items)
    if isinstance(node, ast.Match):
        return [node.subject]
    if isinstance(node, _TRY):
        return []
    if isinstance(node, ast.excepthandler):
        return [node.type] if node.type is not None else []
    if isinstance(node, ast.match_case):
        return [node.pattern] + ([node.guard] if node.guard is not None else [])
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        a = node.args
        return list(node.decorator_list) + list(a.defaults) + [d for d in a.kw_defaults if d is not None]
    if isinstance(node, ast.ClassDef):
        return list(node.decorator_list) + list(node.bases) + list(node.keywords)
    return [node]


def _pos_nodes(node: ast.AST) -> list:
    """Header parts that carry source positions (withitems are unpacked)."""
    out = []
    for p in header_nodes(node):
        if isinstance(p, ast.withitem):
            out.append(p.context_expr)
            if p.optional_vars is not None:
                out.append(p.optional_vars)
        elif hasattr(p, "lineno"):
            out.append(p)
    return out


def _header_end(node: ast.AST) -> int:
    """Last line of a statement's header part."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        body = node.body
        return body[0].lineno - 1 if body and body[0].lineno > node.lineno else node.lineno
    if not isinstance(node, _COMPOUND):
        return getattr(node, "end_lineno", None) or node.lineno
    ends = [getattr(p, "end_lineno", None) or p.lineno for p in _pos_nodes(node)]
    return max([node.lineno] + ends)


def _header_spans(node: ast.AST, line: int) -> bool:
    return node.lineno <= line <= _header_end(node)


def _dotted(e: ast.AST) -> str:
    """'a.b.c' for an Attribute chain on a Name; '' otherwise."""
    parts = []
    while isinstance(e, ast.Attribute):
        parts.append(e.attr)
        e = e.value
    if isinstance(e, ast.Name):
        parts.append(e.id)
        return ".".join(reversed(parts))
    return ""


def _names(node: ast.AST) -> list:
    """Names loaded anywhere inside ``node`` (source order, unique), minus
    names bound by nested comprehensions / lambdas inside it. A lambda's
    DEFAULT expressions are evaluated in the enclosing scope, so their names
    are kept even when a parameter has the same name (``lambda s, lab=lab:
    lab`` uses the outer ``lab``)."""
    if node is None:
        return []
    bound: set = set()
    found: list = []
    seen: set = set()
    outer: list = []  # names read by lambda defaults (enclosing scope)
    for sub in _walk(node):
        if isinstance(sub, ast.Lambda):
            for d in list(sub.args.defaults) + [k for k in sub.args.kw_defaults if k is not None]:
                for x in _names(d):
                    if x not in outer:
                        outer.append(x)
        if isinstance(sub, _COMPS):
            for g in sub.generators:
                for t in _walk(g.target):
                    if isinstance(t, ast.Name):
                        bound.add(t.id)
        elif isinstance(sub, ast.Lambda):
            a = sub.args
            for x in a.posonlyargs + a.args + a.kwonlyargs + [a.vararg, a.kwarg]:
                if x is not None:
                    bound.add(x.arg)
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in seen:
            seen.add(sub.id)
            found.append(sub.id)
    return [n for n in found if n not in bound or n in outer]


def _walk(node: ast.AST):
    """ast.walk in source order (depth-first, children in field order)."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        kids = list(ast.iter_child_nodes(n))
        stack.extend(reversed(kids))


def _target_names(t: ast.AST, defs: list, def_paths: list, mutates: list) -> None:
    if isinstance(t, ast.Name):
        defs.append(t.id)
    elif isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            _target_names(e, defs, def_paths, mutates)
    elif isinstance(t, ast.Starred):
        _target_names(t.value, defs, def_paths, mutates)
    elif isinstance(t, ast.Attribute):
        d = _dotted(t)
        if d:
            def_paths.append(d)
            mutates.append(d.split(".", 1)[0])
        else:
            base = _base_name(t)
            if base:
                mutates.append(base)
    elif isinstance(t, ast.Subscript):
        base = _base_name(t)
        if base:
            mutates.append(base)


def _base_name(e: ast.AST) -> str:
    while isinstance(e, (ast.Attribute, ast.Subscript, ast.Starred)):
        e = e.value
    return e.id if isinstance(e, ast.Name) else ""


def _callsite(c: ast.Call) -> CallSite:
    args = []
    starred = False
    for a in c.args:
        if isinstance(a, ast.Starred):
            starred = True
            args.append(_STARRED)
        else:
            args.append(frozenset(_names(a)))
    kwargs = []
    for k in c.keywords:
        if k.arg is None:
            starred = True
        kwargs.append((k.arg, frozenset(_names(k.value))))
    return CallSite(callee=_dotted(c.func), args=tuple(args), kwargs=tuple(kwargs), starred=starred,
                    line=c.lineno, col=c.col_offset)


def _paths(node: ast.AST) -> list:
    out = []
    for sub in _walk(node):
        if isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Load):
            d = _dotted(sub)
            if d:
                out.append(d)
    return out


def _stmt_text(node: ast.AST, idx: _FileIndex) -> str:
    if isinstance(node, _Deco):
        e = node.expr
        return "@" + idx.segment(e.lineno, e.col_offset, e.end_lineno, e.end_col_offset)
    if isinstance(node, ast.excepthandler):
        if node.type is None:
            return "except:"
        t = node.type
        txt = "except " + idx.segment(t.lineno, t.col_offset, t.end_lineno, t.end_col_offset)
        return txt + (f" as {node.name}:" if node.name else ":")
    if isinstance(node, ast.match_case):
        last = node.guard or node.pattern
        return "case " + idx.segment(node.pattern.lineno, node.pattern.col_offset, last.end_lineno,
                                     last.end_col_offset) + ":"
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        end = _header_end(node)
        lines = [_strip_comment(idx.lines[i - 1]) for i in range(node.lineno, end + 1) if 0 < i <= len(idx.lines)]
        txt = " ".join(x.strip() for x in lines)
        if node.body and node.body[0].lineno == node.lineno:  # one-line def: cut at the body
            b0 = node.body[0]
            txt = _strip_comment(idx.segment(node.lineno, node.col_offset, b0.lineno, b0.col_offset)).strip()
        return txt
    if isinstance(node, _COMPOUND):
        parts = _pos_nodes(node)
        if not parts:
            return "try:" if type(node).__name__ in ("Try", "TryStar") else ""
        last = max(parts, key=lambda p: (p.end_lineno or 0, p.end_col_offset or 0))
        return idx.segment(node.lineno, node.col_offset, last.end_lineno, last.end_col_offset) + ":"
    seg = idx.segment(node.lineno, node.col_offset, node.end_lineno or node.lineno,
                      node.end_col_offset if node.end_col_offset is not None else None)
    return seg


def _collapse(s: str) -> str:
    s = " ".join(s.split())
    return s if len(s) <= TEXT_MAX else s[:TEXT_MAX - 1] + "…"


def _build_info(file: str, line: int, nodes: list, idx: _FileIndex) -> StmtInfo:
    uses: list = []
    paths: list = []
    defs: list = []
    def_paths: list = []
    mutates: list = []
    calls: list = []
    test_uses: list = []
    branch_kind = None
    returns = False
    texts = []
    for node in nodes:
        texts.append(_stmt_text(node, idx))
        parts = header_nodes(node)
        kind = None
        if isinstance(node, ast.If):
            kind = "elif" if idx.is_elif(node) else "if"
            test_uses += _names(node.test)
        elif isinstance(node, ast.While):
            kind = "while"
            test_uses += _names(node.test)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            kind = "for"
            test_uses += _names(node.iter)
            _target_names(node.target, defs, def_paths, mutates)
        elif isinstance(node, ast.Assert):
            kind = "assert"
            test_uses += _names(node.test)
        elif isinstance(node, ast.Match):
            kind = "match"
            test_uses += _names(node.subject)
        elif isinstance(node, ast.match_case):
            kind = "match"
            subj = idx.subject.get(id(node))
            if subj is not None:  # a case tests the match subject (evaluated on the match line)
                uses += _names(subj)
                paths += _paths(subj)
                test_uses += _names(subj)
            if node.guard is not None:
                test_uses += _names(node.guard)
            for sub in _walk(node.pattern):
                nm = getattr(sub, "name", None)
                if isinstance(sub, (ast.MatchAs, ast.MatchStar)) and nm:
                    defs.append(nm)
                elif isinstance(sub, ast.MatchMapping) and sub.rest:
                    defs.append(sub.rest)
        elif isinstance(node, ast.excepthandler):
            if node.name:
                defs.append(node.name)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for it in node.items:
                if it.optional_vars is not None:
                    _target_names(it.optional_vars, defs, def_paths, mutates)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                _target_names(t, defs, def_paths, mutates)
            if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                uses.append(node.target.id)  # x += 1 reads x
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                _target_names(t, defs, def_paths, mutates)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                if a.name == "*":
                    continue
                defs.append(a.asname or a.name.split(".", 1)[0])
        elif isinstance(node, ast.Return):
            returns = True
        if branch_kind is None and kind is not None:
            branch_kind = kind
        for p in parts:
            uses += _names(p)
            paths += _paths(p)
            for sub in _walk(p):
                if isinstance(sub, ast.Call):
                    calls.append(sub)
                    f = sub.func
                    if isinstance(f, ast.Attribute) and f.attr in MUTATING_METHODS:
                        b = _base_name(f.value)
                        if b:
                            mutates.append(b)
                elif isinstance(sub, ast.NamedExpr):
                    defs.append(sub.target.id)
                elif isinstance(sub, (ast.Yield, ast.YieldFrom)):
                    returns = True
                elif isinstance(sub, ast.IfExp):
                    test_uses += _names(sub.test)
                    branch_kind = branch_kind or "ternary"
                elif isinstance(sub, _COMPS):
                    for g in sub.generators:
                        for cond in g.ifs:
                            test_uses += _names(cond)
                            branch_kind = branch_kind or "comp"
    calls.sort(key=lambda c: (c.lineno, c.col_offset))
    node = nodes[0] if len(nodes) == 1 else ast.Module(body=[n for n in nodes if isinstance(n, ast.AST)],
                                                       type_ignores=[])
    return StmtInfo(
        file=file, line=line, uses=frozenset(uses), paths=frozenset(paths), defs=frozenset(defs),
        def_paths=frozenset(def_paths), mutates=frozenset(mutates),
        calls=tuple(_callsite(c) for c in calls), branch=branch_kind is not None, branch_kind=branch_kind,
        test_uses=frozenset(test_uses) & frozenset(uses), returns=returns, text=_collapse("; ".join(t for t in texts if t)),
        node=node,
    )
