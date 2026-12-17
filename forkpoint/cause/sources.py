"""Catalogue of nondeterminism / input origins. SPEC 5.4 table.

FROZEN INTERFACE. Origin and OriginMatch live in forkpoint.datatypes.

``match(node, typetags, displays)`` inspects the ast of an origin statement
(the header part, as given by cause.defuse.StmtInfo.node) plus what is known
about the values the statement READS (value_at before the origin step):
``typetags`` = {name: typetag} from list encs (``type(v).__name__``, e.g.
{'names': 'set', 'fh': 'TextIOWrapper'}) and ``displays`` = {name: display
string} for the same names (``enc_display``; plain-str encs have a display
but no typetag). It returns the FIRST matching origin in this priority
order:

  CODE (only via ``code_origin``; never from match)
  ENV        os.environ[...], os.environ.get(...), os.getenv(...), sys.argv
             (any subscript/slice/use of sys.argv), argparse parse_args()
             detail {"name": "sys.argv"} or {"name": "<VAR>"} when literal
  TIME       time.time/perf_counter/monotonic/time_ns/process_time (+ _ns),
             datetime.now/utcnow/today (datetime.datetime.* too), date.today
  RANDOM     random.<anything>(), secrets.*, uuid.uuid1/uuid4, os.urandom,
             and draws from a generator INSTANCE recognized by its typetag
             (``RNG = random.Random(); RNG.random()``: typetags[RNG] in
             RANDOM_TYPETAGS -- Random, SystemRandom, RandomState -- or a
             numpy ``Generator(...)`` display); detail adds "instance" and
             "typetag". A seeded instance draws equal values on both sides,
             so the walk only gets here when the draws differ; the walker
             then continues through a differing seed (cause/walk.py)
  SET_ORDER  iteration over / next(iter(x)) / x.pop() / list(x) / tuple(x) /
             str.join(x) / for-target over x / ``yield from x``, where x's typetag is 'set' or
             'frozenset' (or a dict whose value was built from a set --
             typetag 'dict' + a set-typed name used in the same statement),
             and the statement does NOT wrap it in sorted(...)
  FS_ORDER   os.listdir, os.scandir, os.walk, glob.glob/iglob,
             Path.iterdir/glob/rglob (attribute names) not wrapped in sorted()
  INPUT      open(...); input(); sys.stdin (any use); json.load/loads of a
             reader; Path.read_text/read_bytes; and READS FROM A FILE-LIKE
             OBJECT identified by typetag (the statement does not need to
             show where the object came from):
               x.read()/readline()/readlines()/next(x)/for-target over x /
               csv.reader(x)/csv.DictReader(x), where typetags[x] is one of
               FILE_TYPETAGS (TextIOWrapper, BufferedReader, BufferedRandom,
               FileIO, GzipFile, BZ2File, LZMAFile, ZipExtFile,
               SpooledTemporaryFile), or rows of x where typetags[x] is
               'reader' or 'DictReader' (csv).
             detail {"source": S, "source_line": N|None, "reader": name}
               S = the literal path argument of open()/Path(...) when the
                   statement has one; else the ``name='...'`` (or
                   ``name="..."``) field parsed from displays[x] (a file
                   object's repr, e.g. "<_io.TextIOWrapper name='rate.cfg'
                   mode='r' encoding='utf-8'>" -> 'rate.cfg'); else None.
               source_line (filled by the WALKER, not by match): for
                   line-oriented reads (readline(), next(x), for-target over
                   x, csv rows) = the 1-based number of steps of the origin's
                   frame on the origin's line up to and including the origin
                   step (first readline -> 1; iteration k of `for row in rd`
                   -> k). For whole-file reads (read(), readlines(),
                   json.load, read_text) = None. One-line reads
                   of the SAME reader variable on other (non-loop) lines of
                   the frame since the reader was last bound are counted
                   too, so ``header = next(rd)`` + row 3 of ``for row in
                   rd`` -> 4 (the file line of that row). Reads of one
                   object from other frames or other loops are not counted
                   (documented approximation).
  IDENTITY   id(...), hash(...), os.getpid(), object.__repr__ addresses
  (no match) -> None; the walker then labels the terminal UNKNOWN.

Each match carries a human label, e.g. 'set iteration order (string hash
randomization)', 'command-line argument sys.argv[1]', 'read from data/bad.csv'.

Import aliases (round 3): callee names are resolved through the module's
imports (``match(..., aliases=)``, from ``DefUse.imports``) before the rules
run, so ``import time as t; t.time_ns()``, ``from random import choice as
pick; pick(xs)`` and ``from time import time; time()`` are recognized.
Value aliases (fixer round 5): names whose recorded value (``displays``) is a
module, a C function or a bound generator method are resolved through that
value first (:func:`value_aliases`), so an RNG or clock reached through a
parameter (``draw(random)`` -> ``rng.random()``), a default argument
(``clock=time.perf_counter`` -> ``clock()``) or a variable (``pick =
random.choice; pick(xs)``) is RANDOM / TIME like the direct call.

Refinements (no API change; detail dicts are free-form):
  * ENV detail for a literal ``sys.argv[i]`` also has "index": i.
  * Fixer round 6: an env read with a FALLBACK (``os.environ.get("SEED",
    random.randrange(1000))``, ``os.getenv("T", time.time())``,
    ``os.environ.get("SEED") or random.randrange(1000)``) whose variable is
    unset (:func:`env_is_set`) matches the fallback's origin (TIME / RANDOM
    / IDENTITY) instead of ENV; detail adds "env_fallback": VAR.
  * TIME / RANDOM / FS_ORDER / IDENTITY details carry "call" (the dotted
    callee); SET_ORDER detail {"name", "typetag", "how"} ("for", "iter()",
    "pop()", "comprehension", "formatting", ...; dict rule adds "set").
  * ``typetags`` keys may also be dotted attribute paths (``self.names``):
    the walker guesses a field's typetag from the instance display
    ``<Registry names={...}>``, so iterating ``self.names`` is SET_ORDER.
  * INPUT: open(path_variable) takes the path from the variable's str
    display; the walker adds "a_source" (and moves B's file to "source")
    when the two runs read different files, and labels with
    :func:`input_label` ("read from data/ok.csv (A) vs data/bad.csv (B),
    line 4"). :func:`is_line_read` tells the walker when to fill
    source_line.
  * Order-free consumers (sorted, set, frozenset, len, sum, min, max, any,
    all) never make a SET_ORDER / FS_ORDER origin.
  * Round 2: SET_ORDER also covers a set made INLINE and consumed in order
    (``for p in set(xs)``, ``for p in {"a", "b"}``, ``list(set(xs))[0]``,
    ``enumerate(set(xs))``, a set comprehension) and a call whose recorded
    return value is a set: the walker adds typetags keyed ``'<name>()'``
    for the statement's callees (``for t in normalize(x)``); detail
    "name" is then the expression (``'set()'``, ``'normalize()'``,
    ``'{…}'``).
"""

from __future__ import annotations

import ast
import os
import re
from typing import Mapping, Optional

from forkpoint.cause.defuse import _base_name
from forkpoint.datatypes import ORIGIN_LABELS, Origin, OriginMatch  # noqa: F401


#: typetags of file-like objects whose reads are INPUT origins
FILE_TYPETAGS = frozenset({
    "TextIOWrapper", "BufferedReader", "BufferedRandom", "FileIO", "GzipFile", "BZ2File", "LZMAFile",
    "ZipExtFile", "SpooledTemporaryFile",
})
#: typetags of csv readers (rows are INPUT)
CSV_TYPETAGS = frozenset({"reader", "DictReader"})


def match(node: Optional[ast.AST], typetags: Optional[Mapping[str, str]] = None,
          displays: Optional[Mapping[str, str]] = None,
          aliases: Optional[Mapping[str, str]] = None) -> Optional[OriginMatch]:
    """Classify an origin statement (see module docstring). None if no hit.
    ``aliases`` = the module's import aliases ({local name: dotted name},
    ``cause.defuse.DefUse.imports``): callee names are resolved through
    them, so ``pick(...)`` after ``from random import choice as pick`` is
    ``random.choice`` and ``t.time_ns()`` after ``import time as t`` is
    ``time.time_ns``."""
    if node is None:
        return None
    stmts = list(node.body) if isinstance(node, ast.Module) else [node]
    al = dict(aliases or {})
    al.update(value_aliases(displays))  # the runtime value of a name wins over the module's imports
    ctx = _Ctx(stmts, dict(typetags or {}), dict(displays or {}), al)
    if not ctx.nodes:
        return None
    for rule in (_env, _time, _random, _set_order, _fs_order, _input, _identity):
        hit = rule(ctx)
        if hit is not None:
            return hit
    return None


def match_source(source: str, line: int, typetags: Optional[Mapping[str, str]] = None,
                 displays: Optional[Mapping[str, str]] = None,
                 aliases: Optional[Mapping[str, str]] = None) -> Optional[OriginMatch]:
    """Convenience for tests: parse ``source``, take the statement header at
    ``line`` (same rule as cause.defuse) and call :func:`match` (``aliases``
    default to the source's own imports)."""
    from forkpoint.cause.defuse import DefUse

    du = DefUse(lambda _f: source)
    info = du.at("<source>", line)
    return match(info.node, typetags, displays, du.imports("<source>") if aliases is None else aliases)


def resolve_alias(name: str, aliases: Optional[Mapping[str, str]]) -> str:
    """``name`` (a dotted callee) with its first part replaced by the import
    it is an alias of: ('t.time_ns', {'t': 'time'}) -> 'time.time_ns',
    ('pick', {'pick': 'random.choice'}) -> 'random.choice'."""
    if not name or not aliases:
        return name
    head, dot, rest = name.partition(".")
    target = aliases.get(head)
    if not target or target == head:
        return name
    return target + (dot + rest if dot else "")


_MODULE_DISP = re.compile(r"^<module '([\w.]+)'")
_BUILTIN_FUNC_DISP = re.compile(r"^<built-in function (\w+)>$")
_BOUND_RNG_DISP = re.compile(r"^<bound method (?:Random|SystemRandom)\.(\w+) of <random\.\w+ object")
_NP_RNG_DISP = re.compile(r"^<built-in method (\w+) of numpy\.random\.[\w.]*(?:Generator|RandomState) object")
_TYPE_METHOD_DISP = re.compile(r"^<built-in method (now|utcnow|today) of type object")


def value_aliases(displays: Optional[Mapping[str, str]]) -> dict:
    """Aliases ({local name: dotted name}) read off the RUNTIME VALUES of the
    names a statement reads, so a clock or generator reached through a
    parameter, a default argument or a variable is recognized like a direct
    call: ``rng`` holding ``<module 'random' ...>`` -> 'random' (``draw(random)``
    then ``rng.random()``), ``clock`` holding ``<built-in function
    perf_counter>`` -> 'time.perf_counter' (``clock=time.perf_counter``),
    ``pick`` holding ``<bound method Random.choice of <random.Random ...>>``
    -> 'random.choice', numpy generator methods -> 'numpy.random.<m>',
    ``<built-in method now of type object>`` -> 'datetime.datetime.now'.
    Plain user functions (``<function f at 0x…>``) are never aliased."""
    out: dict = {}
    for name, disp in (displays or {}).items():
        if not disp or not isinstance(disp, str) or "." in name:
            continue
        m = _MODULE_DISP.match(disp)
        if m:
            out[name] = m.group(1)
            continue
        m = _BUILTIN_FUNC_DISP.match(disp)
        if m:
            fn = m.group(1)
            out[name] = _BUILTIN_HOME.get(fn, fn)
            continue
        m = _BOUND_RNG_DISP.match(disp)
        if m:
            out[name] = "random." + m.group(1)
            continue
        m = _NP_RNG_DISP.match(disp)
        if m:
            out[name] = "numpy.random." + m.group(1)
            continue
        m = _TYPE_METHOD_DISP.match(disp)
        if m:
            out[name] = "datetime.datetime." + m.group(1)
    return out


def is_line_read(node: Optional[ast.AST], reader: Optional[str] = None) -> bool:
    """True when the statement reads ONE line / row of a file-like object or
    csv reader (``x.readline()``, ``next(x)``, ``for row in x``, a
    comprehension over x, ``input()``, ``sys.stdin.readline()``): the walker
    then fills INPUT ``detail.source_line``. Whole-file reads (``read()``,
    ``readlines()``, ``json.load``, ``read_text``) are not line reads."""
    if node is None:
        return False
    from forkpoint.cause.defuse import header_nodes

    for part in header_nodes(node):
        if not isinstance(part, ast.AST):
            continue
        for sub in ast.walk(part):
            if isinstance(sub, ast.Call):
                f = sub.func
                if isinstance(f, ast.Attribute) and f.attr == "readline" and (
                        reader is None or _base(f.value) == reader or _dotted(f.value) == "sys.stdin"):
                    return True
                if _dotted(f) == "next" and sub.args and (reader is None or _base(sub.args[0]) == reader):
                    return True
                if _dotted(f) == "input":
                    return True
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return reader is None or _base(node.iter) == reader or _is_reader_call(node.iter)
    for part in header_nodes(node):
        if not isinstance(part, ast.AST):
            continue
        for sub in ast.walk(part):
            if isinstance(sub, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                for g in sub.generators:
                    if reader is None or _base(g.iter) == reader:
                        return True
    return False


def input_label(detail: Mapping) -> str:
    """Human label of an INPUT origin from its detail (source, source_line,
    a_source when the two runs read different files)."""
    src, a_src = detail.get("source"), detail.get("a_source")
    line = detail.get("source_line")
    at = f" line {line}" if line else ""
    if src and a_src and a_src != src:
        return f"read from {a_src} (A) vs {src} (B){',' if at else ''}{at}"
    if src == "<stdin>":
        return f"read from standard input{at}"
    if src == "<input()>":
        return "user input (input())"
    fs = detail.get("fs_state")
    if fs:
        what = f" of {src}" if src else ""
        return f"file-system state{what} ({fs}() differs between the runs: a file created, removed or changed)"
    if src:
        return f"read from {src}{at}"
    return ORIGIN_LABELS[Origin.INPUT] + (f" (line {line})" if line else "")


# ---------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------
TIME_FUNCS = frozenset({
    "time.time", "time.time_ns", "time.perf_counter", "time.perf_counter_ns", "time.monotonic",
    "time.monotonic_ns", "time.process_time", "time.process_time_ns", "time.thread_time", "time.thread_time_ns",
    "time.localtime", "time.gmtime", "time.ctime", "time.asctime", "time.strftime",
})
#: bare names (``from time import perf_counter``) accepted as TIME
TIME_BARE = frozenset({"perf_counter", "perf_counter_ns", "monotonic", "monotonic_ns", "time_ns",
                       "process_time", "process_time_ns"})
DATETIME_ATTRS = frozenset({"now", "utcnow", "today"})
RANDOM_BARE = frozenset({"randint", "randrange", "uniform", "shuffle", "choice", "choices", "sample",
                         "getrandbits", "gauss", "randbytes", "uuid1", "uuid4", "urandom", "token_hex",
                         "token_bytes", "token_urlsafe"})
#: typetags of random-generator instances whose draws are RANDOM origins
#: (``random.Random()``, ``random.SystemRandom()``, numpy ``RandomState``; a
#: numpy ``Generator`` when its display says so)
RANDOM_TYPETAGS = frozenset({"Random", "SystemRandom", "RandomState"})
#: generator-instance methods that do not draw a value
RNG_STATE_METHODS = frozenset({"seed", "getstate", "setstate", "__init__", "bit_generator", "spawn"})
FS_FUNCS = frozenset({"os.listdir", "os.scandir", "os.walk", "glob.glob", "glob.iglob", "listdir", "scandir"})
FS_ATTRS = frozenset({"iterdir", "glob", "rglob"})
IDENTITY_FUNCS = frozenset({"id", "hash", "os.getpid", "getpid", "os.getppid", "threading.get_ident",
                            "threading.get_native_id", "_thread.get_ident"})
SET_TYPETAGS = frozenset({"set", "frozenset"})
DICT_TYPETAGS = frozenset({"dict", "defaultdict", "OrderedDict", "Counter"})
#: calls that read the file system's STATE (fixer round 7): a file that exists in one run only
#: (a cache written by an earlier run) is an input of the statement
FS_STATE_FUNCS = frozenset({"os.path.exists", "os.path.isfile", "os.path.isdir", "os.path.islink", "os.path.lexists",
                            "os.path.getsize", "os.path.getmtime", "os.path.getctime", "os.path.getatime",
                            "os.stat", "os.lstat", "os.access", "path.exists", "path.isfile", "path.isdir",
                            "path.getsize", "path.getmtime", "exists", "isfile", "isdir"})
#: Path methods that read the file system's state
FS_STATE_ATTRS = frozenset({"exists", "is_file", "is_dir", "is_symlink", "stat", "lstat"})
#: calls that read a file object's content
READ_METHODS = frozenset({"read", "readline", "readlines", "read1", "readinto"})
WHOLE_READS = frozenset({"read_text", "read_bytes"})
#: callables that consume an iterable in its iteration order
ORDER_CONSUMERS = frozenset({"list", "tuple", "iter", "next", "enumerate", "zip", "dict.fromkeys", "reversed",
                             "str", "repr", "format", "print", "map", "filter", "deque", "collections.deque",
                             "itertools.islice", "islice", "json.dumps"})
#: module of a C function shown as ``<built-in function NAME>`` (value_aliases)
_BUILTIN_HOME = {f.rsplit(".", 1)[-1]: f for f in sorted(TIME_FUNCS)}
_BUILTIN_HOME.update({"urandom": "os.urandom", "getrandom": "os.getrandom", "listdir": "os.listdir",
                      "scandir": "os.scandir", "getpid": "os.getpid", "getppid": "os.getppid",
                      "get_ident": "threading.get_ident", "get_native_id": "threading.get_native_id"})
_NAME_FIELD = re.compile(r"""\bname=(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")""")


#: keyword arguments whose value is called to make a default (dataclasses.field, attrs.field / attr.ib)
FACTORY_KEYWORDS = ("default_factory", "factory")


class _Ctx:
    __slots__ = ("parts", "tt", "disp", "nodes", "parents", "aliases")

    def __init__(self, stmts: list, tt: dict, disp: dict, aliases: Optional[dict] = None) -> None:
        from forkpoint.cause.defuse import header_nodes

        self.tt, self.disp = tt, disp
        self.aliases = aliases or {}
        self.parts: list = []
        self.nodes: list = []
        self.parents: dict = {}
        for st in stmts:
            parts = [p for p in header_nodes(st) if isinstance(p, ast.AST)]
            if isinstance(st, (ast.For, ast.AsyncFor)):
                self.nodes.append(st)  # the loop itself (iteration over st.iter), not its body
            for p in parts:
                if p is not st:
                    self.parents[id(p)] = st
            self.parts += parts
        for p in self.parts:
            for n in ast.walk(p):
                self.nodes.append(n)
                for c in ast.iter_child_nodes(n):
                    self.parents[id(c)] = n
        # a default factory passed by reference is called when the default is made
        # (``field(default_factory=time.time)``, ``attrs.field(factory=uuid.uuid4)``): match it
        # as a call of that function
        for n in list(self.nodes):
            if isinstance(n, ast.Call):
                for k in n.keywords:
                    if k.arg in FACTORY_KEYWORDS and isinstance(k.value, (ast.Name, ast.Attribute)):
                        call = ast.Call(func=k.value, args=[], keywords=[])
                        ast.copy_location(call, k.value)
                        self.parents[id(call)] = n
                        self.nodes.append(call)

    def calls(self):
        for n in self.nodes:
            if isinstance(n, ast.Call):
                yield n, self.name(n.func)

    def name(self, e: ast.AST) -> str:
        """Dotted name of ``e`` resolved through the module's import aliases."""
        return resolve_alias(_dotted(e), self.aliases)

    def in_sorted(self, n: ast.AST) -> bool:
        """True if ``n`` is (inside) an argument of sorted(...)/set(...)/
        frozenset(...)/len()/sum()/min()/max()/any()/all() -- order-free uses."""
        p = self.parents.get(id(n))
        while p is not None:
            if isinstance(p, ast.Call) and _dotted(p.func) in ("sorted", "set", "frozenset", "len", "sum", "min",
                                                              "max", "any", "all", "sorted_set"):
                return True
            p = self.parents.get(id(p))
        return False


def _dotted(e: ast.AST) -> str:
    parts = []
    while isinstance(e, ast.Attribute):
        parts.append(e.attr)
        e = e.value
    if isinstance(e, ast.Name):
        parts.append(e.id)
        return ".".join(reversed(parts))
    if isinstance(e, ast.Call):  # datetime.now().x / Path(...).iterdir
        inner = _dotted(e.func)
        if inner:
            parts.append(inner + "()")
            return ".".join(reversed(parts))
    return ""


_base = _base_name  # name at the bottom of an attribute/subscript chain ('' if none)


def _literal(e: Optional[ast.AST]) -> Optional[str]:
    if isinstance(e, ast.Constant) and isinstance(e.value, (str, bytes)):
        v = e.value
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else v
    return None


def _unquote(disp: Optional[str]) -> Optional[str]:
    """"'rate.cfg'" -> 'rate.cfg' for a plain str repr display."""
    if not disp or len(disp) < 2 or disp[0] not in "'\"" or disp[-1] != disp[0] or "…" in disp:
        return None
    try:
        v = ast.literal_eval(disp)
    except (ValueError, SyntaxError):
        return None
    return v if isinstance(v, str) else None


def _is_reader_call(e: ast.AST) -> bool:
    return isinstance(e, ast.Call) and _dotted(e.func) in ("csv.reader", "csv.DictReader", "reader", "DictReader",
                                                            "open", "io.open")


# --------------------------------------------------------------------- ENV
def _argv_index(c: _Ctx, n: ast.AST) -> tuple:
    """(is a sys.argv read, its constant index or None) for node ``n``."""
    d = c.name(n) if isinstance(n, ast.Attribute) else ""
    if not (d in ("sys.argv",) or (isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
                                   and n.value.id == "argv")):
        return False, None
    sub = c.parents.get(id(n)) if d else n
    if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant) and isinstance(sub.slice.value, int):
        return True, sub.slice.value
    return True, None


def _env(c: _Ctx) -> Optional[OriginMatch]:
    for n in c.nodes:
        d = c.name(n) if isinstance(n, ast.Attribute) else ""
        hit, idx = _argv_index(c, n)
        if hit:
            if idx is not None:
                detail = {"name": "sys.argv", "index": idx}
                # every constant index the statement reads, in source order (``f(sys.argv[2],
                # float(sys.argv[1]))``): the walker reports the one whose argument differs
                idxs = []
                for m in c.nodes:
                    h, i = _argv_index(c, m)
                    if h and i is not None and i not in idxs:
                        idxs.append(i)
                if len(idxs) > 1:
                    detail["indexes"] = idxs
                return OriginMatch(Origin.ENV, f"command-line argument sys.argv[{idx}]", detail)
            return OriginMatch(Origin.ENV, "command-line arguments (sys.argv)", {"name": "sys.argv"})
        if d in ("os.environ", "environ") or (isinstance(n, ast.Name) and n.id == "environ"):
            var = _env_var(c, n)
            return _env_fallback(c, n, var) or _env_var_match(var)
    for call, name in c.calls():
        if name in ("os.getenv", "getenv", "os.environ.get", "environ.get", "os.getenvb"):
            var = _literal(call.args[0]) if call.args else None
            return _env_fallback(c, call, var) or _env_var_match(var)
        if name.endswith((".parse_args", ".parse_known_args", ".parse_intermixed_args")):
            return OriginMatch(Origin.ENV, "command-line arguments (argparse)", {"name": "sys.argv"})
    return None


def _env_var(c: _Ctx, n: ast.AST) -> Optional[str]:
    p = c.parents.get(id(n))
    if isinstance(p, ast.Subscript):
        return _literal(p.slice)
    if isinstance(p, ast.Attribute) and p.attr in ("get", "setdefault", "pop"):
        call = c.parents.get(id(p))
        if isinstance(call, ast.Call) and call.args:
            return _literal(call.args[0])
    return None


def env_is_set(var: str) -> bool:
    """Whether ``var`` is set for the recorded runs. The runs inherit
    forkpoint's own environment (plus PYTHONHASHSEED / FORKPOINT_RUN_INDEX),
    so this checks the analysing process's environment."""
    return var in ("PYTHONHASHSEED", "FORKPOINT_RUN_INDEX") or var in os.environ


def _env_fallback(c: _Ctx, n: ast.AST, var: Optional[str]) -> Optional[OriginMatch]:
    """The origin of an env read's FALLBACK when the variable is unset:
    ``os.environ.get("SEED", random.randrange(1000))``, ``os.getenv("SEED",
    time.time())`` or ``os.environ.get("SEED") or random.randrange(1000)``.
    With the variable unset both runs read the same (absent) value and the
    fallback is what differs: its origin (RANDOM, TIME, ...) is returned with
    detail "env_fallback": VAR. None when there is no such fallback, the
    variable is set, or the fallback matches no other rule."""
    if not var or env_is_set(var):
        return None
    call = n if isinstance(n, ast.Call) else None
    if call is None:
        p = c.parents.get(id(n))
        if isinstance(p, ast.Attribute) and p.attr == "get":
            q = c.parents.get(id(p))
            call = q if isinstance(q, ast.Call) and q.func is p else None
    fallback = None
    if call is not None:
        if len(call.args) > 1:
            fallback = call.args[1]
        else:
            fallback = next((k.value for k in call.keywords if k.arg in ("default", "failobj")), None)
    if fallback is None:
        # ``os.environ.get("SEED") or <fallback>``: the operands after the env read
        child, p = (call or n), c.parents.get(id(call or n))
        while p is not None and not isinstance(p, ast.BoolOp) and isinstance(p, (ast.Call, ast.Attribute,
                                                                                ast.Subscript)):
            child, p = p, c.parents.get(id(p))
        if isinstance(p, ast.BoolOp) and isinstance(p.op, ast.Or) and child in p.values:
            rest = p.values[p.values.index(child) + 1:]
            if rest:
                fallback = rest[0] if len(rest) == 1 else ast.BoolOp(op=ast.Or(), values=rest)
    if fallback is None:
        return None
    sub = _Ctx([ast.Expr(value=fallback)], c.tt, c.disp, c.aliases)
    for rule in (_time, _random, _identity):
        hit = rule(sub)
        if hit is not None:
            detail = dict(hit.detail)
            detail["env_fallback"] = var
            return OriginMatch(hit.origin, f"{hit.label}, the fallback of unset environment variable {var}",
                               detail)
    return None


def _env_var_match(var: Optional[str]) -> OriginMatch:
    if var:
        return OriginMatch(Origin.ENV, f"environment variable {var}", {"name": var})
    return OriginMatch(Origin.ENV, "environment variables (os.environ)", {"name": "os.environ"})


# --------------------------------------------------------------------- TIME
def _time(c: _Ctx) -> Optional[OriginMatch]:
    for call, name in c.calls():
        last = name.rsplit(".", 1)[-1]
        hit = (name in TIME_FUNCS or name in TIME_BARE
               or (last in DATETIME_ATTRS and ("datetime" in name or name.startswith("date.")
                                               or ".date." in name)))
        if hit:
            return OriginMatch(Origin.TIME, f"wall-clock / timer value ({name}())", {"call": name})
    return None


# --------------------------------------------------------------------- RANDOM
def _random(c: _Ctx) -> Optional[OriginMatch]:
    for call, name in c.calls():
        if not name:
            continue
        head, _, last = name.partition(".")
        hit = False
        if head == "random" and last and last not in ("Random", "seed", "getstate", "setstate"):
            hit = True
        elif head in ("secrets",) and last:
            hit = True
        elif name in ("uuid.uuid1", "uuid.uuid4", "os.urandom", "os.getrandom") or name in RANDOM_BARE:
            hit = True
        elif name.startswith(("np.random.", "numpy.random.")):
            hit = not name.endswith((".seed", ".default_rng", ".RandomState"))
        elif name == "random":  # from random import random
            hit = True
        if hit:
            return OriginMatch(Origin.RANDOM, f"random number generator ({name}())", {"call": name})
    for call, name in c.calls():  # methods of a generator INSTANCE (``RNG = random.Random()``)
        f = call.func
        if not isinstance(f, ast.Attribute) or f.attr in RNG_STATE_METHODS:
            continue
        obj = _dotted(f.value)
        tag = c.tt.get(obj) if obj else None
        if tag in RANDOM_TYPETAGS or (tag == "Generator" and (c.disp.get(obj) or "").startswith("Generator(")):
            return OriginMatch(Origin.RANDOM, f"random number generator ({obj}.{f.attr}(), a {tag} instance)",
                               {"call": f"{obj}.{f.attr}", "instance": obj, "typetag": tag})
    return None


# --------------------------------------------------------------------- SET_ORDER
def _set_expr(c: _Ctx, n: ast.AST) -> Optional[str]:
    """Source text of an expression that evaluates to a set: a set literal or
    comprehension, ``set(...)`` / ``frozenset(...)``, or a call whose
    recorded return value is a set (typetag key ``'<name>()'``)."""
    if isinstance(n, (ast.Set, ast.SetComp)):
        return "{…}"
    if isinstance(n, ast.Call):
        fn = _dotted(n.func)
        last = fn.rsplit(".", 1)[-1] if fn else (n.func.attr if isinstance(n.func, ast.Attribute) else "")
        if fn in ("set", "frozenset") or (last and c.tt.get(last + "()") in SET_TYPETAGS):
            return f"{fn or last}()"
    return None


def _set_order(c: _Ctx) -> Optional[OriginMatch]:
    for n in c.nodes:  # a set made inline and consumed in order: ``for p in set(xs)``, ``list({..})[0]``
        expr = _set_expr(c, n)
        if expr is not None:
            how = _order_use(c, n)
            if how:
                return OriginMatch(Origin.SET_ORDER, ORIGIN_LABELS[Origin.SET_ORDER],
                                   {"name": expr, "typetag": "set", "how": how})
    for n in c.nodes:  # ``for v in groups[g]``: an element of a container whose values are sets
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
            base = _dotted(n.value)
            if base and elem_type(c.disp.get(base)) in SET_TYPETAGS:
                how = _order_use(c, n)
                if how:
                    return OriginMatch(Origin.SET_ORDER, ORIGIN_LABELS[Origin.SET_ORDER],
                                       {"name": f"{base}[…]", "typetag": elem_type(c.disp.get(base)), "how": how})
    sets = {k for k, v in c.tt.items() if v in SET_TYPETAGS}
    if not sets:
        return None
    dicts = {k for k, v in c.tt.items() if v in DICT_TYPETAGS}
    for n in c.nodes:
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
            name = n.id
        elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load) and _dotted(n) in c.tt:
            name = _dotted(n)  # self.names with a typetag guessed from the instance display
        else:
            continue
        if name in sets:
            how = _order_use(c, n)
            if how:
                return OriginMatch(Origin.SET_ORDER, ORIGIN_LABELS[Origin.SET_ORDER],
                                   {"name": name, "typetag": c.tt[name], "how": how})
        elif name in dicts:
            how = _order_use(c, n)
            if how:
                src = sorted(sets)[0]
                return OriginMatch(Origin.SET_ORDER, ORIGIN_LABELS[Origin.SET_ORDER],
                                   {"name": name, "typetag": c.tt[name], "how": how, "set": src})
    return None


_FACTORY_DISP = re.compile(r"^defaultdict\(<class '(\w+)'>")


def elem_type(display: Optional[str]) -> Optional[str]:
    """Typetag shared by every visible ELEMENT of a container display (the
    values of a dict, the items of a list / tuple), from the display text
    only (works on truncated displays): ``{'k': {'a', 'b'}}`` -> 'set',
    ``defaultdict(<class 'set'>, {...})`` -> 'set' (the factory), ``[{1, 2},
    set()]`` -> 'set'; None when unknown or mixed. Used for ``for v in
    groups[g]`` (SET_ORDER through a subscript)."""
    if not display or not isinstance(display, str):
        return None
    m = _FACTORY_DISP.match(display)
    if m:
        return m.group(1)
    d = display
    if d.startswith(("OrderedDict(", "Counter(")):
        d = d[d.index("(") + 1:]
    if not d or d[0] not in "[({":
        return None
    is_map = d[0] == "{"
    kinds: list = []
    depth, q, start, esc = 0, None, (None if is_map else 1), False
    for i, ch in enumerate(d):
        if q:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == q:
                q = None
            continue
        if ch in "'\"":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                break
        elif depth == 1 and ch == ":" and is_map:
            start = i + 1
        elif depth == 1 and ch == "," and not is_map:
            start = i + 1
        if start is not None and i + 1 == start:
            rest = d[start:].lstrip()
            if rest and not rest.startswith("…"):
                k = _value_kind(rest)
                if k is None and "…" in rest.split(",", 1)[0]:
                    k = "…"  # the display was cut inside this value
                kinds.append(k or "?")
            if is_map:
                start = None
    kinds = [k for k in kinds if k != "…"]
    if kinds and kinds[0] != "?" and all(k == kinds[0] for k in kinds):
        return kinds[0]
    return None


def _value_kind(rest: str) -> Optional[str]:
    """Typetag of the value display that starts ``rest`` (set / frozenset /
    dict / list / tuple), None if unknown."""
    if rest.startswith("set()"):
        return "set"
    if rest.startswith("frozenset("):
        return "frozenset"
    if rest.startswith("["):
        return "list"
    if rest.startswith("("):
        return "tuple"
    if rest.startswith("{"):
        depth, q = 0, None
        for ch in rest[1:]:
            if q:
                if ch == q:
                    q = None
            elif ch in "'\"":
                q = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    return "set" if len(rest) > 2 and rest[1] != "}" else "dict"
                depth -= 1
            elif depth == 0 and ch == ":":
                return "dict"
            elif depth == 0 and ch == ",":
                return "set"
    return None


def _order_use(c: _Ctx, n: ast.Name) -> Optional[str]:
    """How the statement consumes ``n`` in iteration order (None if it does
    not, or only inside sorted(...))."""
    if c.in_sorted(n):
        return None
    p = c.parents.get(id(n))
    # for x in s / comprehension over s
    if isinstance(p, (ast.For, ast.AsyncFor)) and p.iter is n:
        return "for"
    if isinstance(p, ast.comprehension) and p.iter is n:
        return "comprehension"
    if isinstance(p, ast.YieldFrom) and p.value is n:
        return "yield from"  # the generator yields the set's items in iteration order
    if isinstance(p, ast.Attribute) and p.value is n and p.attr in ("pop", "popitem", "keys", "values", "items",
                                                                     "copy"):
        call = c.parents.get(id(p))
        if p.attr in ("pop", "popitem"):
            return f"{p.attr}()"
        # s.keys() etc. only matter when consumed in order
        if isinstance(call, ast.Call):
            return _consumed(c, call)
    if isinstance(p, ast.Call) and n in p.args:
        fn = _dotted(p.func)
        if fn in ORDER_CONSUMERS or (isinstance(p.func, ast.Attribute) and p.func.attr in ("join", "extend",
                                                                                            "writelines")):
            return f"{fn or p.func.attr}()"
    if isinstance(p, ast.Starred):
        return "unpacking"
    if isinstance(p, ast.FormattedValue):
        return "formatting"
    if isinstance(p, ast.Assign) and p.value is n and any(isinstance(t, (ast.Tuple, ast.List))
                                                          for t in p.targets):
        return "unpacking"
    return None


def _consumed(c: _Ctx, call: ast.Call) -> Optional[str]:
    p = c.parents.get(id(call))
    if isinstance(p, (ast.For, ast.AsyncFor)) and p.iter is call:
        return "for"
    if isinstance(p, ast.comprehension) and p.iter is call:
        return "comprehension"
    if isinstance(p, ast.YieldFrom) and p.value is call:
        return "yield from"
    if isinstance(p, ast.Call) and call in p.args and _dotted(p.func) in ORDER_CONSUMERS:
        return f"{_dotted(p.func)}()"
    return None


# --------------------------------------------------------------------- FS_ORDER
def _fs_order(c: _Ctx) -> Optional[OriginMatch]:
    for call, name in c.calls():
        last = name.rsplit(".", 1)[-1] if name else (call.func.attr if isinstance(call.func, ast.Attribute) else "")
        hit = name in FS_FUNCS or (isinstance(call.func, ast.Attribute) and last in FS_ATTRS
                                   and name not in ("glob.has_magic",))
        if hit and not c.in_sorted(call):
            shown = name or f".{last}"
            return OriginMatch(Origin.FS_ORDER, f"file-system listing order ({shown}())", {"call": shown})
    return None


# --------------------------------------------------------------------- INPUT
def _input(c: _Ctx) -> Optional[OriginMatch]:
    files = {k for k, v in c.tt.items() if v in FILE_TYPETAGS}
    csvs = {k for k, v in c.tt.items() if v in CSV_TYPETAGS}
    for n in c.nodes:
        if isinstance(n, ast.Attribute) and _dotted(n) == "sys.stdin":
            return _in({"source": "<stdin>", "source_line": None, "reader": "sys.stdin"})
    for call, name in c.calls():
        last = name.rsplit(".", 1)[-1]
        if name == "input":
            return _in({"source": "<input()>", "source_line": None, "reader": None})
        if name in ("open", "io.open", "codecs.open", "gzip.open", "bz2.open", "lzma.open", "Path.open",
                    "builtins.open") or (isinstance(call.func, ast.Attribute) and call.func.attr == "open"
                                         and isinstance(call.func.value, ast.Call)):
            return _in({"source": _path_arg(c, call), "source_line": None, "reader": None})
        if isinstance(call.func, ast.Attribute) and call.func.attr in WHOLE_READS:
            return _in({"source": _path_arg(c, call.func.value) if isinstance(call.func.value, ast.Call) else
                        _src_of(c, _base(call.func.value)), "source_line": None,
                        "reader": _base(call.func.value) or None})
        # x.read()/readline()/readlines()
        if isinstance(call.func, ast.Attribute) and call.func.attr in READ_METHODS:
            r = _base(call.func.value)
            if r in files:
                return _in({"source": _src_of(c, r), "source_line": None, "reader": r})
        # next(x), csv.reader(x), json.load(x), anything(x) reading a file object
        for arg in call.args:
            r = arg.id if isinstance(arg, ast.Name) else ""
            if r and (r in files or (r in csvs and last in ("next",))):
                return _in({"source": _src_of(c, r), "source_line": None, "reader": r})
    for n in c.nodes:
        it = None
        if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            it = n.iter
        if isinstance(it, ast.Name) and (it.id in files or it.id in csvs):
            return _in({"source": _src_of(c, it.id), "source_line": None, "reader": it.id})
    for call, name in c.calls():
        # ``os.path.exists(path)``, ``Path(p).is_file()``: the statement reads the file system's state
        if name in FS_STATE_FUNCS:
            return _in({"source": _path_arg(c, call), "source_line": None, "reader": None, "fs_state": name})
        f = call.func
        if isinstance(f, ast.Attribute) and f.attr in FS_STATE_ATTRS and not call.args:
            src = _path_arg(c, f.value) if isinstance(f.value, ast.Call) else None
            if src is None and isinstance(f.value, ast.Name):
                src = _path_display(c.disp.get(f.value.id))
            if src is not None or isinstance(f.value, ast.Call):
                return _in({"source": src, "source_line": None, "reader": None, "fs_state": "Path." + f.attr})
    return None


def _path_display(disp: Optional[str]) -> Optional[str]:
    """'cache.json' from a Path display (``WindowsPath('cache.json')``), else None."""
    if not disp:
        return None
    m = re.match(r"(?:Pure)?(?:Windows|Posix)?Path\((['\"])(.*)\1\)$", disp)
    return m.group(2) if m else None


#: callables whose first argument names the file a statement reads (``open(p)``, ``Path(p).read_text()``)
PATH_OPENERS = frozenset({"open", "io.open", "codecs.open", "gzip.open", "bz2.open", "lzma.open", "builtins.open",
                          "Path", "pathlib.Path", "PurePath", "pathlib.PurePath", "PosixPath", "WindowsPath",
                          "pathlib.PosixPath", "pathlib.WindowsPath"})


def path_names(node: Optional[ast.AST], aliases: Optional[Mapping[str, str]] = None) -> frozenset:
    """Names a statement uses only to NAME the file it reads: those in the
    path argument of ``open(...)`` / ``Path(...)`` and the receiver of
    ``p.read_text()`` / ``p.read_bytes()`` / ``p.open()`` (fixer round 7: a
    statement that reads a file whose path differs is an INPUT origin, like
    one that reads a differing file object)."""
    if node is None:
        return frozenset()
    stmts = list(node.body) if isinstance(node, ast.Module) else [node]
    c = _Ctx(stmts, {}, {}, dict(aliases or {}))
    out: set = set()
    for call, name in c.calls():
        args = list(call.args[:1]) + [k.value for k in call.keywords if k.arg in ("file", "filename")]
        if name in PATH_OPENERS or name.rsplit(".", 1)[-1] in ("Path", "PurePath"):
            for a in args:
                out.update(x.id for x in ast.walk(a) if isinstance(x, ast.Name))
        elif isinstance(call.func, ast.Attribute) and (call.func.attr in WHOLE_READS or call.func.attr == "open"):
            v = call.func.value
            if isinstance(v, ast.Name):
                out.add(v.id)
    return frozenset(out)


def _in(detail: dict) -> OriginMatch:
    return OriginMatch(Origin.INPUT, input_label(detail), detail)


def _path_arg(c: _Ctx, call: ast.AST) -> Optional[str]:
    """The literal path of open('p') / Path('p'); a str variable's value from
    its display; else None."""
    if not isinstance(call, ast.Call):
        return None
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Call) and not call.args:
        return _path_arg(c, call.func.value)  # Path('x').open()
    arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg in ("file", "filename")),
                                              None)
    lit = _literal(arg)
    if lit is not None:
        return lit
    if isinstance(arg, ast.Name):
        return _unquote(c.disp.get(arg.id)) or _src_of(c, arg.id)
    if isinstance(arg, ast.Call):
        return _path_arg(c, arg)
    return None


def _src_of(c: _Ctx, name: str) -> Optional[str]:
    """Source name from the ``name='…'`` field of a file object's display."""
    disp = c.disp.get(name) if name else None
    if not disp:
        return None
    m = _NAME_FIELD.search(disp)
    if not m:
        return None
    raw = m.group(1) if m.group(1) is not None else m.group(2)
    try:
        return ast.literal_eval("'" + raw.replace("'", "\\'") + "'") if "\\" in raw else raw
    except (ValueError, SyntaxError):
        return raw


# --------------------------------------------------------------------- IDENTITY
def _identity(c: _Ctx) -> Optional[OriginMatch]:
    for call, name in c.calls():
        if name in IDENTITY_FUNCS:
            label = {"id": "object identity (id())", "hash": "hash value (hash())"}.get(
                name, f"process / thread identity ({name}())")
            return OriginMatch(Origin.IDENTITY, label, {"call": name})
    for n in c.nodes:
        if isinstance(n, ast.Name) and " at 0x" in (c.disp.get(n.id) or ""):
            p = c.parents.get(id(n))
            if isinstance(p, ast.FormattedValue) or (isinstance(p, ast.Call) and _dotted(p.func) in
                                                     ("repr", "str", "format", "print")):
                return OriginMatch(Origin.IDENTITY, "object address in a default repr()", {"name": n.id})
    return None


#: constructors of generator instances (their arguments are the seed)
RNG_CONSTRUCTORS = frozenset({"random.Random", "numpy.random.RandomState", "numpy.random.default_rng",
                              "np.random.RandomState", "np.random.default_rng", "Random", "RandomState",
                              "default_rng"})
#: module-level seeding functions (the global generator)
SEED_FUNCS = frozenset({"random.seed", "numpy.random.seed", "np.random.seed"})


def seed_call(node: Optional[ast.AST], aliases: Optional[Mapping[str, str]] = None,
              instance: Optional[str] = None) -> Optional[ast.Call]:
    """The call that SEEDS a random generator in statement ``node``, or None:
    for the module generator (``instance`` None) ``random.seed(x)`` (also
    numpy's); for an instance name ``X``: ``X.seed(x)`` or the constructor
    in ``X = random.Random(x)`` / ``numpy.random.default_rng(x)``. Names are
    resolved through ``aliases``. Used by the walker to continue a RANDOM
    origin through a seed that differs between the runs."""
    if node is None:
        return None
    stmts = list(node.body) if isinstance(node, ast.Module) else [node]
    c = _Ctx(stmts, {}, {}, dict(aliases or {}))
    for call, name in c.calls():
        if instance is None:
            if name in SEED_FUNCS:
                return call
            continue
        f = call.func
        if isinstance(f, ast.Attribute) and f.attr == "seed" and _dotted(f.value) == instance:
            return call
        if name in RNG_CONSTRUCTORS or name.endswith((".Random", ".SystemRandom")):
            p = c.parents.get(id(call))
            targets = p.targets if isinstance(p, ast.Assign) else [p.target] if isinstance(
                p, (ast.AnnAssign, ast.NamedExpr)) else []
            if any(_dotted(t) == instance for t in targets):
                return call
    return None


def code_origin(file: str, line_a: Optional[int], text_a: str, line_b: Optional[int], text_b: str) -> OriginMatch:
    """CODE origin (git mode, or run/diff of two different scripts): label
    'line changed, A: `<text_a>` → B: `<text_b>`' (old version first, in
    reading order; 'added in B: `<text_b>`' / 'removed in B: `<text_a>`'
    when the line exists on one side only) detail {"a_text", "b_text",
    "a_line", "b_line", "file"}."""
    a, b = text_a.strip(), text_b.strip()
    if a and not b:
        label = f"removed in B: `{a}`"
    elif b and not a:
        label = f"added in B: `{b}`"
    else:
        label = f"line changed, A: `{a}` → B: `{b}`"
    return OriginMatch(
        origin=Origin.CODE,
        label=label,
        detail={"a_text": a, "b_text": b, "a_line": line_a, "b_line": line_b, "file": file},
    )
