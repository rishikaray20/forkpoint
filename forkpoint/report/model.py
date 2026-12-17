"""DiffReport <-> .fpdiff.json (frozen schema).

The schema is documented field by field in docs/INTERFACES.md, section
"fpdiff.json". The viewer (report/viewer/viewer.js) consumes exactly this.

Determinism: ``to_json_str`` output is a pure function of the report content
(dict insertion order is fixed by construction; no sets are serialized), so two
identical analyses produce byte-identical files except for ``created``.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from forkpoint import FORMAT_VERSION, __version__
from forkpoint.datatypes import CausalChain, ChainOrigin, Divergence, OutputFork, Region

#: cap on the total size of embedded source files ("files")
FILES_BUDGET = 2 * 1024 * 1024
#: cap on each embedded stdout/stderr text (characters)
OUTPUT_TEXT_CAP = 1024 * 1024
#: viewer windows: +-WINDOW_RADIUS steps around points of interest
WINDOW_RADIUS = 250
#: viewer windows: max embedded steps per side (all windows together)
WINDOW_STEPS_CAP = 60_000


@dataclass
class RunInfo:
    """One run (A or B) as shown in the report header.

    cmd        argv actually executed (after python rewrite)
    original_cmd  argv as the user typed it (before the python rewrite) when
               it differs from ``cmd``, else None; reproduce lines
               (term "Reproduce fail:") print original_cmd or cmd
    exit       real process exit code from the runner (fallback: trace footer); None unknown
    steps      Steps in the diffed (primary) process trace
    seed       PYTHONHASHSEED used for the run (str) or None
    label      chip text, e.g. '#4 PASS', 'A', 'HEAD~1'
    git        None, or {"rev": str, "sha": str, "worktree": str}
    cwd, root  child cwd and project root ('/' separators)
    process    ordinal of the diffed process
    processes  [{"ordinal": int, "pid": int, "argv": [str]}] all recorded processes
    truncated  trace hit --max-steps
    complete   trace footer present
    timed_out  run killed by --timeout
    duration_ms wall time of the run (NOT deterministic, see INTERFACES 1)
    trace      path of the kept trace relative to the report dir (a.fptrace) or None
    env        selected env of the child (PYTHONHASHSEED, FORKPOINT_RUN_INDEX)
    """

    cmd: list = field(default_factory=list)
    original_cmd: Optional[list] = None
    exit: Optional[int] = None
    steps: int = 0
    seed: Optional[str] = None
    label: str = ""
    git: Optional[dict] = None
    cwd: str = ""
    root: str = ""
    process: int = 0
    processes: list = field(default_factory=list)
    truncated: bool = False
    complete: bool = True
    timed_out: bool = False
    duration_ms: Optional[int] = None
    trace: Optional[str] = None
    env: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "cmd": list(self.cmd), "original_cmd": list(self.original_cmd) if self.original_cmd else None,
            "exit": self.exit, "steps": self.steps, "seed": self.seed,
            "label": self.label, "git": self.git, "cwd": self.cwd, "root": self.root,
            "process": self.process, "processes": list(self.processes), "truncated": self.truncated,
            "complete": self.complete, "timed_out": self.timed_out, "duration_ms": self.duration_ms,
            "trace": self.trace, "env": dict(self.env),
        }

    @classmethod
    def from_json(cls, d: dict) -> "RunInfo":
        return cls(
            cmd=list(d.get("cmd") or []), original_cmd=list(d["original_cmd"]) if d.get("original_cmd") else None,
            exit=d.get("exit"), steps=d.get("steps", 0), seed=d.get("seed"),
            label=d.get("label", ""), git=d.get("git"), cwd=d.get("cwd", ""), root=d.get("root", ""),
            process=d.get("process", 0), processes=list(d.get("processes") or []),
            truncated=bool(d.get("truncated", False)), complete=bool(d.get("complete", True)),
            timed_out=bool(d.get("timed_out", False)), duration_ms=d.get("duration_ms"),
            trace=d.get("trace"), env=dict(d.get("env") or {}),
        )


@dataclass
class Summary:
    """Headline numbers and sentences.

    identical_prefix  matched equal steps before the earliest divergence
    fork              DivergenceRef (Divergence.ref()) of the headline fork, or None
    root              ChainOrigin JSON of the fork chain's origin, or None
    output_fork       OutputFork JSON (first stdout diff, else stderr), or None
    verdict           one-sentence verdict (narrate.verdict)
    narrative         extra template sentences (narrate.narrate), may be []
    counts            {kind: count} over all divergences, keys in DivergenceKind order,
                      only kinds with count > 0
    match_ratio       matched steps / max(steps A, steps B), 0..1
    matched_steps     number of matched step pairs
    regions           number of regions
    warnings          e.g. "runs are structurally very different; ..." (< 40% matched)
    internal_only     True when the runs behave identically and only internal values differ
                      (``report.build.internal_only``); serialized only when True
    """

    identical_prefix: int = 0
    fork: Optional[dict] = None
    root: Optional[dict] = None
    output_fork: Optional[dict] = None
    verdict: str = ""
    narrative: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    match_ratio: float = 1.0
    matched_steps: int = 0
    regions: int = 0
    warnings: list = field(default_factory=list)
    internal_only: bool = False

    def to_json(self) -> dict:
        d = {
            "identical_prefix": self.identical_prefix, "fork": self.fork, "root": self.root,
            "output_fork": self.output_fork, "verdict": self.verdict, "narrative": list(self.narrative),
            "counts": dict(self.counts), "match_ratio": round(float(self.match_ratio), 6),
            "matched_steps": self.matched_steps, "regions": self.regions, "warnings": list(self.warnings),
        }
        if self.internal_only:
            d["internal_only"] = True
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Summary":
        return cls(
            identical_prefix=d.get("identical_prefix", 0), fork=d.get("fork"), root=d.get("root"),
            output_fork=d.get("output_fork"), verdict=d.get("verdict", ""),
            narrative=list(d.get("narrative") or []), counts=dict(d.get("counts") or {}),
            match_ratio=float(d.get("match_ratio", 1.0)), matched_steps=d.get("matched_steps", 0),
            regions=d.get("regions", 0), warnings=list(d.get("warnings") or []),
            internal_only=bool(d.get("internal_only", False)),
        )

    @property
    def root_origin(self) -> Optional[ChainOrigin]:
        return ChainOrigin.from_json(self.root)

    @property
    def output_fork_obj(self) -> Optional[OutputFork]:
        return OutputFork.from_json(self.output_fork)


@dataclass
class Segment:
    """A timeline segment (subway map).

    t='same': ``n`` matched steps; ``a``/``b`` = [first_seq, last_seq]; ``label``
              = ei of the outermost frame entered in the segment (e.g. 'main>load')
    t='fork': a region; ``region`` = Region.id; ``na``/``nb`` = divergent steps
              per side; ``a``/``b`` = [first_seq, last_seq] or None
    t='end':  trailing part where the runs never rejoined (no region rejoin);
              ``na``/``nb`` as for fork, ``region`` = the last region id
    """

    t: str
    n: int = 0
    na: int = 0
    nb: int = 0
    a: Optional[list] = None
    b: Optional[list] = None
    label: str = ""
    region: Optional[int] = None

    def to_json(self) -> dict:
        d: dict = {"t": self.t}
        if self.t == "same":
            d.update({"n": self.n, "a": self.a, "b": self.b, "label": self.label})
        else:
            d.update({"region": self.region, "na": self.na, "nb": self.nb, "a": self.a, "b": self.b,
                      "label": self.label})
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Segment":
        return cls(t=d["t"], n=d.get("n", 0), na=d.get("na", 0), nb=d.get("nb", 0), a=d.get("a"),
                   b=d.get("b"), label=d.get("label", ""), region=d.get("region"))


@dataclass
class Station:
    """A marker on the subway map.

    t      'call' (function entry, depth <= 1, labeled) | 'fork' (the headline fork)
           | 'div' (other group head) | 'exc' (exception, diamond)
           | 'extra' (EXTRA_CALL / EXTRA_ITERATION, square) | 'missing' (MISSING_CALL)
           | 'out' (output write, tick) | 'exit'
    a, b   seq on each side (None if absent on that side)
    label  short text (qual name, exception type, ...)
    div    divergence id when the station represents one, else None
    at     optional {"a", "b"}: where the map draws the station when that is
           not a/b ('out': the seqs of the O events, written after the
           calls the writing statement made; D51); omitted when None
    """

    t: str
    a: Optional[int] = None
    b: Optional[int] = None
    label: str = ""
    div: Optional[int] = None
    at: Optional[dict] = None

    def to_json(self) -> dict:
        d = {"t": self.t, "a": self.a, "b": self.b, "label": self.label, "div": self.div}
        if self.at is not None:
            d["at"] = self.at
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Station":
        return cls(t=d["t"], a=d.get("a"), b=d.get("b"), label=d.get("label", ""), div=d.get("div"),
                   at=d.get("at") if isinstance(d.get("at"), dict) else None)


@dataclass
class Window:
    """Full step data for a seq range of both runs (viewer data budget).

    frm, to  {"a": seq, "b": seq} inclusive bounds (JSON keys "from"/"to")
    steps    {"a": [StepRow], "b": [StepRow]}; StepRow = [seq, fid, line, delta]
             or [seq, fid, line, delta, extras] where delta is the step's
             back-attributed effect {name: enc|null} and extras is a list of
             ["X", type, msg] | ["R", enc] | ["Y", enc] | ["U"] | ["H"] | ["Z"]
             | ["O", "1"|"2", text]
    stacks   {"a": {"<fid>": FrameRow}, "b": {...}} for every frame with a step
             in the window and all its ancestors. FrameRow = {"parent": fid,
             "cid": code id, "line": call-site line, "ei": str,
             "first": call seq, "last": last seq}
    init     {"a": {"<fid>": {name: enc}}, "b": {...}} for EVERY frame in
             ``stacks``: the frame's locals just before its FIRST step inside
             the window (``VarIndex.locals_at(fid, that step's seq)``); for
             a frame ENTERED inside the window that is its Call args; for an
             ancestor with no step in the window, its locals just before the
             window's ``from`` seq. Viewer rule: locals of frame f at step s
             = init[f] + the deltas of f's window steps with seq < s.
    pairs    aligned order inside the window: [[a_seq|null, b_seq|null], ...]
             (StepPairs give both; unmatched steps give one side), a slice of
             ClassifyResult.order
    """

    frm: dict = field(default_factory=dict)
    to: dict = field(default_factory=dict)
    steps: dict = field(default_factory=lambda: {"a": [], "b": []})
    stacks: dict = field(default_factory=lambda: {"a": {}, "b": {}})
    init: dict = field(default_factory=lambda: {"a": {}, "b": {}})
    pairs: list = field(default_factory=list)

    def to_json(self) -> dict:
        return {"from": dict(self.frm), "to": dict(self.to), "steps": self.steps, "stacks": self.stacks,
                "init": self.init, "pairs": self.pairs}

    @classmethod
    def from_json(cls, d: dict) -> "Window":
        return cls(frm=dict(d.get("from") or {}), to=dict(d.get("to") or {}),
                   steps=d.get("steps") or {"a": [], "b": []}, stacks=d.get("stacks") or {"a": {}, "b": {}},
                   init=d.get("init") or {"a": {}, "b": {}}, pairs=list(d.get("pairs") or []))


@dataclass
class Timeline:
    """Subway-map data. ``total`` = {"a": steps, "b": steps}; ``density`` =
    minimap histogram: list of [bucket_start_a_seq, divergences_in_bucket]
    over A's full EVENT SEQ range (<= 200 equal buckets; report.build.
    build_density). Every position in a timeline is a seq."""

    segments: list = field(default_factory=list)  # list[Segment]
    stations: list = field(default_factory=list)  # list[Station]
    windows: list = field(default_factory=list)  # list[Window]
    total: dict = field(default_factory=lambda: {"a": 0, "b": 0})
    density: list = field(default_factory=list)

    def to_json(self) -> dict:
        return {"segments": [s.to_json() for s in self.segments],
                "stations": [s.to_json() for s in self.stations],
                "windows": [w.to_json() for w in self.windows], "total": dict(self.total),
                "density": list(self.density)}

    @classmethod
    def from_json(cls, d: dict) -> "Timeline":
        return cls(segments=[Segment.from_json(s) for s in d.get("segments", [])],
                   stations=[Station.from_json(s) for s in d.get("stations", [])],
                   windows=[Window.from_json(w) for w in d.get("windows", [])],
                   total=dict(d.get("total") or {"a": 0, "b": 0}), density=list(d.get("density") or []))


@dataclass
class StreamDiff:
    """One output stream of both runs.

    A, B        full text (capped at OUTPUT_TEXT_CAP chars; see truncated)
    first_diff  OutputFork JSON or None when equal (after masks)
    spans       {"A": [[start, end, step_seq], ...], "B": [...]}: half-open
                char ranges [start, end) of the text written by each O event,
                with the seq of the attributed Step (or of the O event when it
                has no step). Adjacent writes of one step may be merged.
    truncated   {"A": bool, "B": bool}
    """

    A: str = ""
    B: str = ""
    first_diff: Optional[dict] = None
    spans: dict = field(default_factory=lambda: {"A": [], "B": []})
    truncated: dict = field(default_factory=lambda: {"A": False, "B": False})

    def to_json(self) -> dict:
        return {"A": self.A, "B": self.B, "first_diff": self.first_diff, "spans": self.spans,
                "truncated": dict(self.truncated)}

    @classmethod
    def from_json(cls, d: Optional[dict]) -> "StreamDiff":
        d = d or {}
        return cls(A=d.get("A", ""), B=d.get("B", ""), first_diff=d.get("first_diff"),
                   spans=d.get("spans") or {"A": [], "B": []},
                   truncated=d.get("truncated") or {"A": False, "B": False})


@dataclass
class OutputDiff:
    stdout: StreamDiff = field(default_factory=StreamDiff)
    stderr: StreamDiff = field(default_factory=StreamDiff)

    def to_json(self) -> dict:
        return {"stdout": self.stdout.to_json(), "stderr": self.stderr.to_json()}

    @classmethod
    def from_json(cls, d: Optional[dict]) -> "OutputDiff":
        d = d or {}
        return cls(stdout=StreamDiff.from_json(d.get("stdout")), stderr=StreamDiff.from_json(d.get("stderr")))


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class DiffReport:
    """The complete result of one diff; serialized as .fpdiff.json and embedded
    in report.html. See INTERFACES.md "fpdiff.json" for every key.

    mode        'run' | 'diff' | 'flaky' | 'git' (demos report the mode they drive)
    runs        {"A": RunInfo, "B": RunInfo}
    files       {file: {"A": source|None, "B": source|None}} for files touched by
                divergences / chains / windows (total <= FILES_BUDGET chars;
                in run/flaky mode B is null when identical to A -> viewer uses A)
    codes       {"A": {"<cid>": {"file","qual","first","last"}}, "B": {...}}
    chains      {key: CausalChain} (keys: 'fork', 'group:<id>', 'out:<a|b>:<seq>')
    explain     None or {"model","summary","hypothesis","fix","confidence","steps"}
    options     Options.to_dict() subset relevant to the analysis (provenance)
    """

    mode: str = "run"
    runs: dict = field(default_factory=lambda: {"A": RunInfo(label="A"), "B": RunInfo(label="B")})
    summary: Summary = field(default_factory=Summary)
    divergences: list = field(default_factory=list)  # list[Divergence]
    regions: list = field(default_factory=list)  # list[Region]
    chains: dict = field(default_factory=dict)  # dict[str, CausalChain]
    timeline: Timeline = field(default_factory=Timeline)
    output: OutputDiff = field(default_factory=OutputDiff)
    files: dict = field(default_factory=dict)
    codes: dict = field(default_factory=lambda: {"A": {}, "B": {}})
    explain: Optional[dict] = None
    options: dict = field(default_factory=dict)
    created: str = field(default_factory=_now_iso)
    fp: int = FORMAT_VERSION
    tool: dict = field(default_factory=lambda: {"name": "forkpoint", "version": __version__})

    # ---------------------------------------------------------------- helpers
    @property
    def fork(self) -> Optional[Divergence]:
        ref = self.summary.fork
        if not ref:
            return None
        i = ref.get("id")
        return self.divergences[i] if isinstance(i, int) and 0 <= i < len(self.divergences) else None

    @property
    def has_divergence(self) -> bool:
        return bool(self.divergences)

    @property
    def exit_code(self) -> int:
        """CLI exit code for this report: 1 if any divergence, else 0; but 0
        when the runs behave identically and only internal values differ
        (``summary.internal_only``), unless the report was made with
        ``--strict`` (``options["strict"]``)."""
        if not self.divergences:
            return 0
        if self.summary.internal_only and not (self.options or {}).get("strict"):
            return 0
        return 1

    def chain(self, key: str) -> Optional[CausalChain]:
        return self.chains.get(key)

    # ------------------------------------------------------------------- json
    def to_json(self) -> dict:
        return {
            "fp": self.fp,
            "tool": dict(self.tool),
            "mode": self.mode,
            "created": self.created,
            "runs": {k: v.to_json() for k, v in self.runs.items()},
            "files": self.files,
            "codes": self.codes,
            "summary": self.summary.to_json(),
            "divergences": [d.to_json() for d in self.divergences],
            "regions": [r.to_json() for r in self.regions],
            "chains": {k: c.to_json() for k, c in self.chains.items()},
            "timeline": self.timeline.to_json(),
            "output": self.output.to_json(),
            "explain": self.explain,
            "options": self.options,
        }

    @classmethod
    def from_json(cls, d: dict) -> "DiffReport":
        if not isinstance(d, dict) or "runs" not in d:
            raise ValueError("not a forkpoint .fpdiff.json document")
        return cls(
            fp=d.get("fp", FORMAT_VERSION),
            tool=d.get("tool") or {"name": "forkpoint", "version": __version__},
            mode=d.get("mode", "run"),
            created=d.get("created", ""),
            runs={k: RunInfo.from_json(v) for k, v in (d.get("runs") or {}).items()},
            files=d.get("files") or {},
            codes=d.get("codes") or {"A": {}, "B": {}},
            summary=Summary.from_json(d.get("summary") or {}),
            divergences=[Divergence.from_json(x) for x in d.get("divergences", [])],
            regions=[Region.from_json(x) for x in d.get("regions", [])],
            chains={k: CausalChain.from_json(k, v) for k, v in (d.get("chains") or {}).items()},
            timeline=Timeline.from_json(d.get("timeline") or {}),
            output=OutputDiff.from_json(d.get("output")),
            explain=d.get("explain"),
            options=d.get("options") or {},
        )

    def to_json_str(self, *, indent: Optional[int] = None) -> str:
        """Deterministic JSON text (UTF-8 safe, non-ASCII kept)."""
        if indent is None:
            return json.dumps(self.to_json(), ensure_ascii=False, separators=(",", ":"), default=_default)
        return json.dumps(self.to_json(), ensure_ascii=False, indent=indent, default=_default)

    @classmethod
    def from_json_str(cls, s: str) -> "DiffReport":
        return cls.from_json(json.loads(s))

    def save(self, path: str | Path, *, indent: Optional[int] = None) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.to_json_str(indent=indent), encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: str | Path) -> "DiffReport":
        return cls.from_json_str(Path(path).read_text(encoding="utf-8"))


def _default(o: Any):
    if hasattr(o, "to_json"):
        return o.to_json()
    if hasattr(o, "value"):
        return o.value
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


__all__ = ["RunInfo", "Summary", "Segment", "Station", "Window", "Timeline", "StreamDiff", "OutputDiff",
           "DiffReport", "FILES_BUDGET", "OUTPUT_TEXT_CAP", "WINDOW_RADIUS", "WINDOW_STEPS_CAP"]
