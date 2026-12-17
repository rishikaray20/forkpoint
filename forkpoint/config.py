"""Options shared by every command: defaults, FORKPOINT_* environment merge,
CLI namespace merge, and helpers that derive child/recorder settings.

Precedence (lowest to highest): dataclass defaults < FORKPOINT_* env < CLI flags.

Environment variables that are *injected into recorded children* by the runner
(FORKPOINT_OUT, FORKPOINT_ROOT, FORKPOINT_OPTS, FORKPOINT_PKG,
FORKPOINT_RUN_INDEX) are never read as options.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

DEFAULT_MODEL = "claude-opus-5-5"

#: Env vars set by the runner for the child; never treated as user options.
CHILD_ENV_VARS = frozenset(
    {"FORKPOINT_OUT", "FORKPOINT_ROOT", "FORKPOINT_OPTS", "FORKPOINT_PKG", "FORKPOINT_RUN_INDEX"}
)

#: Exit codes (spec section 6).
EXIT_OK = 0  # no divergence
EXIT_DIVERGED = 1  # divergence found
EXIT_USAGE = 2  # usage error
EXIT_RUN_FAILED = 3  # recording or run failure


@dataclass
class Options:
    """All user-facing options. Every subcommand receives one of these.

    Field names equal the argparse ``dest`` names used by cli.py, so
    ``Options.merge_namespace`` can copy them 1:1.
    """

    # --- user-code selection (recorder filters) ---
    root: str | None = None  # project root; default = cwd (worktree in git mode)
    include: list[str] = field(default_factory=list)  # globs forced to be user code
    exclude: list[str] = field(default_factory=list)  # globs never user code

    # --- comparison / normalization (align/normalize.py) ---
    mask: list[str] = field(default_factory=list)  # variable names ignored everywhere
    mask_re: list[str] = field(default_factory=list)  # regexes replaced by '…' in displays
    mask_time: bool = False  # also mask ISO timestamps, epoch-like floats, clock times and durations
    builtin_masks: bool = True  # addresses, id=, temp paths (--no-builtin-masks disables)
    float_tol: float = 0.0  # used as both abs_tol and rel_tol; 0 = exact
    strict: bool = False  # exit 1 also when only internal values differ (no behavioral difference)

    # --- recorder caps (passed to the child in FORKPOINT_OPTS) ---
    max_steps: int = 2_000_000
    repr_len: int = 120
    max_elems: int = 64
    max_depth: int = 3
    max_vars: int = 64
    threads: str = "main"  # "main" | "all"
    gzip: bool = False  # child writes .fptrace.gz

    # --- process / run control ---
    process: str | None = None  # "N" (ordinal) or argv regex; default ordinal 0
    timeout: float = 300.0  # seconds per run; whole tree is killed on expiry
    no_rewrite: bool = False  # disable python-command rewrite
    vary_hashseed: bool = False  # run / record: do NOT pin PYTHONHASHSEED=0

    # --- output ---
    out: str | None = None  # report dir; default .forkpoint/<YYYY-MM-DD_HHMM>_<mode>/
    keep_traces: bool = False
    no_open: bool = False  # do not open report.html in a browser
    json: bool = False  # print the fpdiff JSON to stdout instead of the box
    ascii: bool = False
    no_color: bool = False
    quiet: bool = False
    verbose: int = 0
    width: int | None = None  # terminal width override (tests use 80)

    # --- explain (optional Claude integration) ---
    explain: bool = False
    model: str = DEFAULT_MODEL
    dry_run: bool = False
    redact: bool = False

    # --- flaky mode ---
    runs: int = 30  # -n
    parallel: int = 1
    fail_if_output: str | None = None
    pass_if_output: str | None = None

    # --- git mode ---
    repo: str | None = None
    keep_worktrees: bool = False

    # --- view ---
    serve: bool = False
    port: int = 0

    # ------------------------------------------------------------------ env
    _ENV_MAP = {
        # env var suffix -> field name
        "ROOT_DIR": "root",
        "INCLUDE": "include",
        "EXCLUDE": "exclude",
        "MASK": "mask",
        "MASK_RE": "mask_re",
        "MASK_TIME": "mask_time",
        "BUILTIN_MASKS": "builtin_masks",
        "FLOAT_TOL": "float_tol",
        "STRICT": "strict",
        "MAX_STEPS": "max_steps",
        "REPR_LEN": "repr_len",
        "MAX_ELEMS": "max_elems",
        "MAX_DEPTH": "max_depth",
        "MAX_VARS": "max_vars",
        "THREADS": "threads",
        "GZIP": "gzip",
        "PROCESS": "process",
        "TIMEOUT": "timeout",
        "NO_REWRITE": "no_rewrite",
        "VARY_HASHSEED": "vary_hashseed",
        "OUT_DIR": "out",
        "KEEP_TRACES": "keep_traces",
        "NO_OPEN": "no_open",
        "ASCII": "ascii",
        "NO_COLOR": "no_color",
        "QUIET": "quiet",
        "VERBOSE": "verbose",
        "WIDTH": "width",
        "MODEL": "model",
    }

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Options":
        """Defaults overlaid with FORKPOINT_<NAME> environment variables.

        Lists are split on os.pathsep (';' on Windows, ':' elsewhere) for
        include/exclude and on ',' for mask; MASK_RE takes a single regex.
        Booleans accept 1/true/yes/on. Invalid values are ignored.
        Note: the project root env var is FORKPOINT_ROOT_DIR and the output dir
        is FORKPOINT_OUT_DIR, because FORKPOINT_ROOT/FORKPOINT_OUT are child
        injection variables.
        """
        env = os.environ if environ is None else environ
        opts = cls()
        types = {f.name: f.type for f in fields(cls)}
        for suffix, name in cls._ENV_MAP.items():
            raw = env.get("FORKPOINT_" + suffix)
            if raw is None or raw == "":
                continue
            default = getattr(opts, name)
            try:
                value: Any
                if isinstance(default, bool):
                    value = raw.strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(default, list):
                    if name == "mask_re":
                        value = [raw]
                    elif name == "mask":
                        value = [p for p in raw.split(",") if p]
                    else:
                        value = [p for p in raw.split(os.pathsep) if p]
                elif isinstance(default, int) and not isinstance(default, bool):
                    value = int(raw)
                elif isinstance(default, float):
                    value = float(raw)
                elif "int" in str(types.get(name)):
                    value = int(raw)
                else:
                    value = raw
            except ValueError:
                continue
            setattr(opts, name, value)
        return opts

    def merge_namespace(self, ns: Any) -> "Options":
        """Copy every attribute of an argparse Namespace whose name is an
        Options field and whose value is not None. List-valued options from
        the CLI *extend* the env/default lists (duplicates dropped). Returns self."""
        names = {f.name for f in fields(self)}
        for key, value in vars(ns).items():
            if key not in names or value is None:
                continue
            current = getattr(self, key)
            if isinstance(current, list) and isinstance(value, list):
                setattr(self, key, current + [v for v in value if v not in current])
            else:
                setattr(self, key, value)
        return self

    # ---------------------------------------------------------- derived
    def root_dir(self, cwd: str | os.PathLike | None = None) -> str:
        """Absolute project root (``--root`` or the given/current cwd)."""
        base = Path(cwd) if cwd is not None else Path.cwd()
        if self.root:
            p = Path(self.root)
            if not p.is_absolute():
                p = base / p
            return str(p.resolve())
        return str(base.resolve())

    def recorder_opts(self) -> dict:
        """The JSON object placed in FORKPOINT_OPTS for the child recorder.
        Keys: max_steps, repr_len, max_elems, max_depth, max_vars, include,
        exclude, threads, gzip. (Contract: record/recorder.py reads exactly these.)"""
        return {
            "max_steps": int(self.max_steps),
            "repr_len": int(self.repr_len),
            "max_elems": int(self.max_elems),
            "max_depth": int(self.max_depth),
            "max_vars": int(self.max_vars),
            "include": list(self.include),
            "exclude": list(self.exclude),
            "threads": self.threads,
            "gzip": bool(self.gzip),
        }

    def out_dir(self, mode: str, *, create: bool = True, now: _dt.datetime | None = None) -> Path:
        """The report directory: ``--out`` or ``.forkpoint/<YYYY-MM-DD_HHMM>_<mode>/``
        under the cwd. When the default dir already exists a numeric suffix
        (``_2``, ``_3`` …) is appended. Created when ``create``."""
        if self.out:
            p = Path(self.out)
        else:
            stamp = (now or _dt.datetime.now()).strftime("%Y-%m-%d_%H%M")
            base = Path.cwd() / ".forkpoint" / f"{stamp}_{mode}"
            p = base
            n = 2
            while p.exists():
                p = base.with_name(f"{base.name}_{n}")
                n += 1
        if create:
            p.mkdir(parents=True, exist_ok=True)
        return p

    def to_dict(self) -> dict:
        """JSON-safe dict of all options (embedded in reports for provenance)."""
        return json.loads(json.dumps(asdict(self), default=str))
