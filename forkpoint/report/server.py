"""``forkpoint view PATH [--serve] [--port 0]``. SPEC 6, 4.2.

FROZEN INTERFACE.

PATH may be a report directory, a report.html or a .fpdiff.json.
Without --serve: open report.html (``webbrowser.open(Path(p).resolve().as_uri())``)
unless --no-open; print its path; exit 0.

With --serve: ``http.server.ThreadingHTTPServer`` bound to 127.0.0.1:port
(0 = ephemeral), serving:

  GET /                    report.html (re-rendered from the .fpdiff.json)
  GET /api/report          the .fpdiff.json document
  GET /api/steps?side=a|b&from=SEQ&to=SEQ
                           a one-side Window-shaped object:
                           {"side": "a", "from": SEQ, "to": SEQ,
                            "steps": [StepRow...], "stacks": {"<fid>": FrameRow},
                            "init": {"<fid>": {name: enc}},
                            "pairs": [[a|null, b|null], ...]}
                           steps = the side's Steps with from <= seq <= to
                           (at most MAX_STEPS_PER_REQUEST; ``to`` is lowered to
                           the last returned seq); stacks/init per
                           report.model.Window rules for this side; pairs =
                           ClassifyResult.order.window(side, from, to). Needs
                           the kept trace of that side (RunInfo.trace).
  GET /api/walk?side=a|b&seq=STEP_SEQ
                           {"key": "walk:<side>:<seq>", "chain": [...]} where
                           chain is the CausalChain JSON list of
                           ``walker.walk_from(a, b, None, key)`` with (a, b) =
                           (seq, index.b_of(seq)) for side a, (index.a_of(seq),
                           seq) for side b: the first link is that step (edge
                           'data'), names = the uses of its line (cause/walk.py
                           "First link"). If the step wrote output whose text
                           differs, walk_output(side, seq) is used instead.
                           Needs both kept traces.
  anything else            404 {"error": "not found"}

Analysis state for the API (built lazily on the first /api/steps or
/api/walk request, then cached): both traces from RunInfo.trace (paths
relative to the report dir); in git mode (report.mode == 'git')
``sources.json`` next to the report (written by gitmode with --keep-traces)
is REQUIRED: both traces get ``Trace.preload_sources`` of their side's texts
and the SrcMap is ``SrcMap.build({f: (A, B)})``; otherwise SrcMap is None.
Then align + classify (same Comparator options as report.options) give the
AlignmentIndex and AlignedOrder, and a CausalWalker is created.

Errors are JSON with an HTTP status: missing kept traces (or, in git mode,
sources.json) -> 404 {"error": "traces not kept", "hint": "re-run with
--keep-traces to enable step browsing and live walks"}; bad/missing query
parameters or a seq that is not a Step of that side -> 400 {"error": ...}.

The viewer detects serve mode by ``location.protocol`` being http(s) and
calls these endpoints lazily. Ctrl-C stops the server (exit 0).

Refinements (normative, compatible with the contract above)
-----------------------------------------------------------
* /api/steps budget: besides MAX_STEPS_PER_REQUEST steps, the ``pairs`` of
  one response span at most MAX_PAIRS_PER_REQUEST aligned positions (a long
  one-sided stretch of the OTHER run, e.g. a 1M-step extra call, would
  otherwise make one response unbounded). When either cap applies, ``to`` is
  lowered to the last returned seq, so a client continues at ``to + 1``.
  ``to`` is never raised; a range with no Steps returns ``steps: []`` and
  ``pairs: []``. ``pairs`` equals ``order.window(side, from, to)`` for the
  returned (possibly lowered) ``to``; it is computed from the cached
  ``order.positions(side)`` in O(returned steps), not by scanning the order.
* /api/walk caches its chains; a step not in [0, n_events) or not a Step
  event -> 400.
* Analysis fallback: when ``align.classify.classify`` returns no ``index``
  or ``order``, they are built from the aligned stream with classify's
  pass-1 rule (``index_and_order``). Any analysis failure -> 500
  {"error": ...}; the outcome (state or error) is cached.
* Other errors: unknown path -> 404 {"error": "not found"}; methods other
  than GET/HEAD -> 405; a Host header that is not 127.0.0.1/localhost on the
  served port -> 403 (DNS-rebinding guard). /favicon.ico -> 204. Every API
  response is ``application/json; charset=utf-8`` with ``Cache-Control:
  no-store``; request logging is silent.
* The analysis is pre-warmed in a background thread when ``serve`` blocks
  (the CLI path), so the first lazy request does not pay for align+classify.
"""

from __future__ import annotations

import json
import sys
import threading
import webbrowser
from bisect import bisect_left, bisect_right
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from forkpoint.config import EXIT_OK, EXIT_RUN_FAILED, EXIT_USAGE, Options

MAX_STEPS_PER_REQUEST = 20_000
#: aligned positions spanned by the ``pairs`` of one /api/steps response
MAX_PAIRS_PER_REQUEST = 60_000

TRACES_NOT_KEPT = "traces not kept"
KEEP_HINT = "re-run with --keep-traces to enable step browsing and live walks"
HOST = "127.0.0.1"


class ApiError(Exception):
    """An HTTP error with a JSON body {"error": ..., "hint"?: ...}."""

    def __init__(self, status: int, error: str, hint: Optional[str] = None) -> None:
        super().__init__(error)
        self.status = int(status)
        self.error = error
        self.hint = hint

    def body(self) -> dict:
        d = {"error": self.error}
        if self.hint:
            d["hint"] = self.hint
        return d


# =========================================================================
# report paths
# =========================================================================
def _strip_fpdiff(name: str) -> str:
    low = name.lower()
    for suf in (".fpdiff.json", ".json", ".html", ".htm"):
        if low.endswith(suf):
            return name[: -len(suf)]
    return name


def _html_beside(json_path: Path) -> Optional[Path]:
    for cand in (json_path.with_name(_strip_fpdiff(json_path.name) + ".html"),
                 json_path.with_name("report.html")):
        if cand.is_file():
            return cand
    return None


def resolve_report(path: str | Path) -> tuple[Path, Optional[Path]]:
    """(fpdiff_json_path, report_html_path_or_None) for a dir / .html / .json.

    A directory uses its ``report.fpdiff.json`` (else its only
    ``*.fpdiff.json``); a ``.html`` uses ``<stem>.fpdiff.json`` (else
    ``report.fpdiff.json``) beside it; any other file is the JSON itself.
    The HTML is ``<stem>.html`` (else ``report.html``) beside the JSON, when
    it exists. Raises FileNotFoundError (with a user-facing message) when no
    report JSON can be found."""
    p = Path(path)
    if p.is_dir():
        j = p / "report.fpdiff.json"
        if not j.is_file():
            found = sorted(p.glob("*.fpdiff.json"))
            if len(found) != 1:
                raise FileNotFoundError(f"no report.fpdiff.json in {p}" if not found
                                        else f"several *.fpdiff.json in {p}; name one of them")
            j = found[0]
        return j, _html_beside(j)
    if not p.exists():
        raise FileNotFoundError(f"no such report: {p}")
    if p.suffix.lower() in (".html", ".htm"):
        stem = _strip_fpdiff(p.name)
        for cand in (p.with_name(stem + ".fpdiff.json"), p.with_name("report.fpdiff.json")):
            if cand.is_file():
                return cand, p
        raise FileNotFoundError(f"no .fpdiff.json next to {p}")
    return p, _html_beside(p)


# =========================================================================
# analysis state for the lazy API
# =========================================================================
def index_and_order(pairs, trace_a, trace_b):
    """(AlignmentIndex, AlignedOrder) from an aligned stream, with classify's
    pass-1 rule: StepPair -> both seqs; the Steps of an Unmatched Step /
    Call / LoopNode and of an ExtraIteration -> one side each, in that
    side's tree order (callee frames included). Fallback used while
    classify is not available."""
    from forkpoint.datatypes import AlignedOrder, AlignmentIndex, ExtraIteration, StepPair, Unmatched

    index = AlignmentIndex(len(trace_a.events), len(trace_b.events))
    order = AlignedOrder()
    for p in pairs:
        if isinstance(p, StepPair):
            index.add_pair(p)
            order.append(p.a.seq, p.b.seq)
        elif isinstance(p, Unmatched):
            _one_sided(order, p.side, p.item, trace_a if p.side == "a" else trace_b)
        elif isinstance(p, ExtraIteration):
            _one_sided(order, p.side, p.iteration, trace_a if p.side == "a" else trace_b)
        else:
            index.add_pair(p)
    return index, order


def _one_sided(order, side: str, item, trace) -> None:
    """Append the Steps under ``item`` (iterative ``iter_tree_steps(...,
    into_calls=True)``, safe for deep recursion)."""
    from forkpoint.datatypes import IterationNode, LoopNode
    from forkpoint.tracefile.model import Call, Step

    stack = [iter([item])]
    while stack:
        it = next(stack[-1], None)
        if it is None:
            stack.pop()
            continue
        if isinstance(it, Step):
            if side == "a":
                order.append(it.seq, None)
            else:
                order.append(None, it.seq)
        elif isinstance(it, LoopNode):
            stack.append(iter(it.iterations))
        elif isinstance(it, IterationNode):
            stack.append(iter(it.children))
        elif isinstance(it, Call):
            fr = trace.frames.get(it.fid)
            if fr is not None:
                stack.append(iter(fr.items))


def _comparator_for(report):
    from forkpoint.align.normalize import Comparator

    o = report.options or {}
    return Comparator(masks=o.get("mask") or (), mask_re=o.get("mask_re") or (),
                      mask_time=bool(o.get("mask_time", False)),
                      builtin_masks=bool(o.get("builtin_masks", True)),
                      float_tol=float(o.get("float_tol") or 0.0))


class Analysis:
    """Traces + AlignmentIndex + AlignedOrder + walker of one report (the
    state behind /api/steps and /api/walk). Thread-safe (one lock)."""

    def __init__(self, trace_a, trace_b, index, order, comparator, *, srcmap=None) -> None:
        from forkpoint.tracefile.varindex import VarIndex

        self.traces = {"a": trace_a, "b": trace_b}
        self.index = index
        self.order = order
        self.comparator = comparator
        self.srcmap = srcmap
        self.vindex = {"a": VarIndex(trace_a), "b": VarIndex(trace_b)}
        self._pos: dict = {}
        self._walker = None
        self._out_steps: Optional[set] = None
        self._chains: dict = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ building
    @classmethod
    def load(cls, report, base_dir: Path) -> "Analysis":
        """Read the kept traces of ``report`` (relative to ``base_dir``) and
        align + classify them. Raises ApiError (404 traces not kept, 500)."""
        from forkpoint.tracefile.reader import read_trace

        paths = {}
        for side in ("A", "B"):
            run = report.runs.get(side)
            name = getattr(run, "trace", None)
            if not name:
                raise ApiError(404, TRACES_NOT_KEPT, KEEP_HINT)
            p = Path(base_dir) / name
            if not p.is_file():
                raise ApiError(404, TRACES_NOT_KEPT, f"{name} is missing next to the report; {KEEP_HINT}")
            paths[side] = p
        srcmap = None
        sources = None
        if report.mode == "git":
            sp = Path(base_dir) / "sources.json"
            if not sp.is_file():
                raise ApiError(404, TRACES_NOT_KEPT, f"sources.json is missing next to the report; {KEEP_HINT}")
            try:
                sources = json.loads(sp.read_text(encoding="utf-8"))
                if not isinstance(sources, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as e:
                raise ApiError(500, f"cannot read sources.json: {e}") from None
        try:
            ta, tb = read_trace(str(paths["A"])), read_trace(str(paths["B"]))
        except OSError as e:
            raise ApiError(500, f"cannot read the kept traces: {e}") from None
        if sources is not None:
            ta.preload_sources({f: (v or {}).get("A") for f, v in sources.items()})
            tb.preload_sources({f: (v or {}).get("B") for f, v in sources.items()})
            from forkpoint.align.srcmap import SrcMap

            srcmap = SrcMap.build({f: ((v or {}).get("A"), (v or {}).get("B")) for f, v in sources.items()},
                                  {f: v["b_file"] for f, v in sources.items() if (v or {}).get("b_file")})
        else:
            from forkpoint.align.srcmap import SrcMap

            srcmap = SrcMap.for_runs(ta, tb)  # two different scripts: the same map analyze() used
        comparator = _comparator_for(report)
        index, order = cls._align(ta, tb, comparator, report, srcmap)
        return cls(ta, tb, index, order, comparator, srcmap=srcmap)

    @staticmethod
    def _align(ta, tb, comparator, report, srcmap):
        from forkpoint.align.aligner import align
        from forkpoint.align.classify import classify
        from forkpoint.tracefile.varindex import VarIndex

        ra, rb = report.runs.get("A"), report.runs.get("B")
        result = classify(align(ta, tb, srcmap=srcmap), ta, tb, comparator=comparator,
                          varindex_a=VarIndex(ta), varindex_b=VarIndex(tb),
                          exit_a=getattr(ra, "exit", None), exit_b=getattr(rb, "exit", None),
                          srcmap=srcmap)
        if result.index is not None and result.order is not None:
            return result.index, result.order
        return index_and_order(align(ta, tb, srcmap=srcmap), ta, tb)

    # ------------------------------------------------------------ queries
    def positions(self, side: str) -> dict:
        with self._lock:
            pos = self._pos.get(side)
            if pos is None:
                pos = self._pos[side] = self.order.positions(side)
            return pos

    def steps(self, side: str, frm: int, to: int) -> dict:
        """The /api/steps response (see the module docstring)."""
        from forkpoint.report.viewdata import _side_frames, step_row

        t = self.traces[side]
        all_seqs = t.step_seqs
        i, j = bisect_left(all_seqs, frm), bisect_right(all_seqs, to)
        pos = self.positions(side)
        chosen: list = []
        lo = hi = -1
        for k in range(i, min(j, i + MAX_STEPS_PER_REQUEST)):
            s = all_seqs[k]
            p = pos.get(s)
            if p is not None:
                nlo = p if lo < 0 else min(lo, p)
                nhi = p if hi < 0 else max(hi, p)
                if chosen and nhi - nlo + 1 > MAX_PAIRS_PER_REQUEST:
                    break
                lo, hi = nlo, nhi
            chosen.append(s)
        if len(chosen) < j - i:
            to = chosen[-1]
        pairs: list = []
        if lo >= 0:
            ca, cb = self.order.a, self.order.b
            for q in range(lo, hi + 1):
                x, y = ca[q], cb[q]
                pairs.append([x if x >= 0 else None, y if y >= 0 else None])
        with self._lock:
            rows = [step_row(t.events[s]) for s in chosen]
            if chosen:
                stacks, init = _side_frames(t, chosen, chosen[0], self.vindex[side])
            else:
                stacks, init = {}, {}
        return {"side": side, "from": frm, "to": to, "steps": rows, "stacks": stacks, "init": init,
                "pairs": pairs}

    def walk(self, side: str, seq: int) -> dict:
        """The /api/walk response (see the module docstring)."""
        from forkpoint.tracefile.model import Step

        t = self.traces[side]
        if not (0 <= seq < len(t.events)) or not isinstance(t.events[seq], Step):
            raise ApiError(400, f"seq {seq} is not a step of run {side.upper()}")
        key = f"walk:{side}:{seq}"
        with self._lock:
            hit = self._chains.get(key)
            if hit is not None:
                return {"key": key, "chain": hit}
            walker = self._get_walker()
            if (side, seq) in self._output_steps():
                chain = walker.walk_output(side, seq, key=key)
            elif side == "a":
                chain = walker.walk_from(seq, self.index.b_of(seq), None, key)
            else:
                chain = walker.walk_from(self.index.a_of(seq), seq, None, key)
            body = chain.to_json()
            self._chains[key] = body
            return {"key": key, "chain": body}

    def _get_walker(self):
        if self._walker is None:
            from forkpoint.cause.walk import CausalWalker

            ta, tb = self.traces["a"], self.traces["b"]
            self._walker = CausalWalker(ta, tb, self.index, self.comparator, varindex_a=self.vindex["a"],
                                        varindex_b=self.vindex["b"], srcmap=self.srcmap)
        return self._walker

    def _output_steps(self) -> set:
        if self._out_steps is None:
            from forkpoint.report.build import differing_output_steps

            self._out_steps = set(differing_output_steps(self.traces["a"], self.traces["b"], self.comparator))
        return self._out_steps


class ReportState:
    """One served report: its JSON, HTML and (lazily) the Analysis."""

    def __init__(self, json_path: Path, html_path: Optional[Path] = None) -> None:
        from forkpoint.report.model import DiffReport

        self.json_path = Path(json_path)
        self.html_path = Path(html_path) if html_path else None
        self.base_dir = self.json_path.parent
        try:
            self.json_bytes = self.json_path.read_bytes()
            self.report = DiffReport.from_json_str(self.json_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise ValueError(f"{self.json_path} is not a forkpoint report ({type(e).__name__}: {e})") from None
        self._html: Optional[bytes] = None
        self._analysis: Optional[Analysis] = None
        self._error: Optional[ApiError] = None
        self._lock = threading.Lock()

    @property
    def traces_kept(self) -> bool:
        return all(getattr(self.report.runs.get(s), "trace", None) for s in ("A", "B"))

    def html(self) -> bytes:
        if self._html is None:
            from forkpoint.report import html as fphtml

            self._html = fphtml.render_html(self.report).encode("utf-8")
        return self._html

    def analysis(self) -> Analysis:
        with self._lock:
            if self._analysis is not None:
                return self._analysis
            if self._error is not None:
                raise self._error
            try:
                self._analysis = Analysis.load(self.report, self.base_dir)
            except ApiError as e:
                self._error = e
                raise
            except Exception as e:  # noqa: BLE001 - reported to the client, cached
                self._error = ApiError(500, f"analysis failed: {type(e).__name__}: {e}")
                raise self._error from None
            return self._analysis

    def prewarm(self) -> None:
        try:
            self.analysis()
        except ApiError:
            pass


# =========================================================================
# HTTP
# =========================================================================
def _int_param(q: dict, name: str) -> int:
    vals = q.get(name)
    if not vals or vals[-1].strip() == "":
        raise ApiError(400, f"missing query parameter {name!r}")
    try:
        v = int(vals[-1].strip(), 10)
    except ValueError:
        raise ApiError(400, f"query parameter {name!r} must be an integer, got {vals[-1]!r}") from None
    if v < 0:
        raise ApiError(400, f"query parameter {name!r} must be >= 0, got {v}")
    return v


def _side_param(q: dict) -> str:
    vals = q.get("side")
    if not vals:
        raise ApiError(400, "missing query parameter 'side' (a or b)")
    s = vals[-1].strip().lower()
    if s not in ("a", "b"):
        raise ApiError(400, f"query parameter 'side' must be 'a' or 'b', got {vals[-1]!r}")
    return s


class _Handler(BaseHTTPRequestHandler):
    def version_string(self) -> str:
        return "forkpoint"

    # quiet: no per-request log lines on stderr
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass

    @property
    def state(self) -> ReportState:
        return self.server.state  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, ctype: str, *, head: bool = False, no_store: bool = True) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, status: int, obj, *, head: bool = False) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", head=head)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        port = self.server.server_address[1]
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        self._dispatch(head=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch(head=True)

    def _not_allowed(self) -> None:
        self._json(405, {"error": "method not allowed"})

    do_POST = do_PUT = do_DELETE = do_PATCH = _not_allowed  # noqa: N815

    def _dispatch(self, head: bool) -> None:
        try:
            if not self._host_ok():
                raise ApiError(403, "forbidden host")
            u = urlsplit(self.path)
            route = u.path.rstrip("/") or "/"
            q = parse_qs(u.query, keep_blank_values=True)
            if route in ("/", "/index.html", "/report.html"):
                self._send(200, self.state.html(), "text/html; charset=utf-8", head=head)
            elif route == "/api/report":
                self._send(200, self.state.json_bytes, "application/json; charset=utf-8", head=head)
            elif route == "/api/steps":
                side = _side_param(q)
                frm, to = _int_param(q, "from"), _int_param(q, "to")
                if to < frm:
                    raise ApiError(400, f"'to' ({to}) must be >= 'from' ({frm})")
                self._json(200, self.state.analysis().steps(side, frm, to), head=head)
            elif route == "/api/walk":
                side = _side_param(q)
                seq = _int_param(q, "seq")
                self._json(200, self.state.analysis().walk(side, seq), head=head)
            elif route == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                raise ApiError(404, "not found")
        except ApiError as e:
            self._json(e.status, e.body(), head=head)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:  # noqa: BLE001 - never kill the server thread
            try:
                self._json(500, {"error": f"internal error: {type(e).__name__}: {e}"}, head=head)
            except OSError:
                pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # never share a port with another server (Windows semantics)

    def __init__(self, port: int, state: ReportState) -> None:
        self.state = state
        self.thread: Optional[threading.Thread] = None
        super().__init__((HOST, port), _Handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind calls socket.getfqdn(), a reverse DNS lookup
        # that can stall for seconds on Windows; the name is never used here.
        import socketserver

        socketserver.TCPServer.server_bind(self)
        self.server_name = HOST
        self.server_port = self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.server_address[1]}/"

    def stop(self) -> None:
        """Stop serving (from another thread) and close the socket."""
        if self.thread is not None:
            self.shutdown()
            self.thread.join(5)
        self.server_close()


def serve(path: str | Path, *, port: int = 0, open_browser: bool = True, block: bool = True):
    """Start the server; returns (server, url). With block=True runs
    serve_forever until KeyboardInterrupt, then closes.

    With block=False the server runs in a daemon thread (``server.thread``);
    stop it with ``server.stop()`` (shutdown + close). Raises
    FileNotFoundError / ValueError for a missing or invalid report and
    OSError when the port cannot be bound."""
    json_path, html_path = resolve_report(path)
    state = ReportState(json_path, html_path)
    server = _Server(int(port or 0), state)
    url = server.url
    if not block:
        server.thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                         name="forkpoint-view", daemon=True)
        server.thread.start()
        if open_browser:
            _open(url)
        return server, url
    if state.traces_kept:
        threading.Thread(target=state.prewarm, name="forkpoint-prewarm", daemon=True).start()
    if open_browser:
        _open(url)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return server, url


def _open(target: str) -> bool:
    try:
        return bool(webbrowser.open(target))
    except Exception:  # noqa: BLE001 - no browser is not an error
        return False


def _err(msg: str) -> None:
    sys.stderr.write(f"forkpoint view: {msg}\n")


def view_main(path: str, options: Options) -> int:
    """Entry point used by cli.py for ``forkpoint view``.

    Without --serve: a report whose HTML is missing (written before the
    viewer existed) gets ``<stem>.html`` rendered next to its JSON first.
    Exit codes: 0 ok (also after Ctrl-C in serve mode), 2 no/invalid report,
    3 the port cannot be bound."""
    p = Path(path)
    if not options.serve:
        if p.is_file() and p.suffix.lower() in (".html", ".htm"):
            html_path: Optional[Path] = p
        else:
            try:
                json_path, html_path = resolve_report(p)
            except FileNotFoundError as e:
                _err(str(e))
                return EXIT_USAGE
            if html_path is None:  # report written without HTML: render it now
                try:
                    state = ReportState(json_path)
                    from forkpoint.report import html as fphtml

                    html_path = fphtml.write_html(state.report, json_path.with_name(
                        _strip_fpdiff(json_path.name) + ".html"))
                except ValueError as e:
                    _err(str(e))
                    return EXIT_USAGE
        html_path = html_path.resolve()
        if not options.quiet:
            sys.stdout.write(f"Report: {html_path}\n")
        if not options.no_open:
            _open(html_path.as_uri())
        return EXIT_OK

    try:
        server, url = serve(p, port=options.port or 0, open_browser=False, block=False)
    except FileNotFoundError as e:
        _err(str(e))
        return EXIT_USAGE
    except ValueError as e:
        _err(str(e))
        return EXIT_USAGE
    except OSError as e:
        _err(f"cannot listen on {HOST}:{options.port or 0}: {e.strerror or e}")
        return EXIT_RUN_FAILED
    state: ReportState = server.state
    if not options.quiet:
        sys.stdout.write(f"Serving {state.json_path.resolve()}\n  at {url}  (Ctrl-C to stop)\n")
        if not state.traces_kept:
            sys.stdout.write("  Step browsing beyond the embedded windows and live causal walks need the\n"
                             "  traces: re-run the diff with --keep-traces.\n")
        sys.stdout.flush()
    if state.traces_kept:
        threading.Thread(target=state.prewarm, name="forkpoint-prewarm", daemon=True).start()
    if not options.no_open:
        _open(url)
    try:
        while server.thread is not None and server.thread.is_alive():
            server.thread.join(0.5)
    except KeyboardInterrupt:
        if not options.quiet:
            sys.stdout.write("\nforkpoint view: stopped\n")
    finally:
        server.stop()
    return EXIT_OK


__all__ = ["resolve_report", "serve", "view_main", "MAX_STEPS_PER_REQUEST", "MAX_PAIRS_PER_REQUEST",
           "ApiError", "Analysis", "ReportState", "index_and_order", "TRACES_NOT_KEPT", "KEEP_HINT"]
