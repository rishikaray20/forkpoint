"""Scale budgets (SPEC 8.3 test_perf, stage 9). Slow: skipped unless
FORKPOINT_SLOW=1.

* the aligner handles 2 x 1M synthetic steps in < 30 s and < 1.5 GB of
  memory (FORKPOINT_PERF_ALIGN_S / FORKPOINT_PERF_ALIGN_MB override the
  bounds). Memory is the aligner's own: process peak after aligning minus
  the process size before it (conservative: an earlier, higher peak only
  makes the number larger).
* on the same traces: the viewer windows respect their budget (<= 60,000
  steps per side however many points of interest there are), the
  /api/steps endpoint answers a 20,000-step request quickly, and classify
  (when implemented) also stays within the time budget.

Every measurement runs in a fresh child process (``python -m
tests.test_perf_align N``) so memory numbers are not polluted by the test
runner. The synthetic program (``SOURCE``) is a function called ~10,000
times from a loop, with an inner loop of ~30 iterations and a branch; B
differs from A by an extra inner iteration every 1,000 calls, a flipped
branch every 997 calls and a different argument every 1,500 calls, so the
alignment has real work to do (gaps, iteration pairing, value diffs).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

from tests.support import REPO

SLOW = os.environ.get("FORKPOINT_SLOW") == "1"
FILE = "big.py"
SOURCE = """\
def work(i, k):
    acc = 0
    for j in range(k):
        acc += j
        if acc % 7 == 0:
            acc -= 1
    return acc


def main(n, k):
    total = 0
    for i in range(n):
        total += work(i, k)
    return total


main(N_CALLS, K_ITERS)
"""
K = 30


class _Gen:
    """Streams .fptrace records with the recorder's delta convention (the
    delta on an L/R event is the effect of the frame's previous step)."""

    def __init__(self) -> None:
        self.pending: dict = {}
        self.fid = 0
        self.n_steps = 0

    def call(self, parent: int, cid: int, line: int, args: dict) -> tuple:
        self.fid += 1
        self.pending[self.fid] = {}
        return self.fid, ["C", self.fid, parent, cid, line, args]

    def step(self, fid: int, line: int, effect: dict | None = None) -> list:
        rec = ["L", fid, line, self.pending[fid]]
        self.pending[fid] = effect or {}
        self.n_steps += 1
        return rec

    def ret(self, fid: int, line: int, value: str) -> list:
        return ["R", fid, line, value, self.pending.pop(fid)]


def synth_records(n_calls: int, side: str):
    """Records of one synthetic run (side 'a' or 'b')."""
    g = _Gen()
    yield {"k": "hdr", "fp": 1, "py": "3.14.3", "argv": [FILE], "root": "/synth", "cwd": "/synth",
           "ordinal": 0, "pid": 1}
    yield {"k": "code", "id": 1, "file": FILE, "qual": "<module>", "first": 1, "last": 17, "name": "<module>"}
    yield {"k": "code", "id": 2, "file": FILE, "qual": "main", "first": 10, "last": 14, "name": "main"}
    yield {"k": "code", "id": 3, "file": FILE, "qual": "work", "first": 1, "last": 7, "name": "work"}
    m, rec = g.call(0, 1, 0, {})
    yield rec
    yield g.step(m, 1, {"work": ["<function work>", "000000000001", "function"]})
    yield g.step(m, 10, {"main": ["<function main>", "000000000002", "function"]})
    yield g.step(m, 17)
    f, rec = g.call(m, 2, 17, {"n": str(n_calls), "k": str(K)})
    yield rec
    total = 0
    yield g.step(f, 11, {"total": "0"})
    for i in range(n_calls):
        yield g.step(f, 12, {"i": str(i)})
        yield g.step(f, 13)  # its effect (total) is known after the call returns
        k = K + 1 if (side == "b" and i % 1000 == 500) else K
        arg = i + 1 if (side == "b" and i % 1500 == 7) else i
        w, rec = g.call(f, 3, 13, {"i": str(arg), "k": str(k)})
        yield rec
        acc = 0
        yield g.step(w, 2, {"acc": "0"})
        flip = side == "b" and i % 997 == 3
        for j in range(k):
            yield g.step(w, 3, {"j": str(j)})
            acc += j
            yield g.step(w, 4, {"acc": str(acc)})
            branch = (acc % 7 == 0) != (flip and j == 10)
            yield g.step(w, 5)
            if branch:
                acc -= 1
                yield g.step(w, 6, {"acc": str(acc)})
        yield g.step(w, 3)  # exhaustion header step
        yield g.step(w, 7)
        yield g.ret(w, 7, str(acc))
        total += acc
        g.pending[f] = {"total": str(total)}  # effect of main's step 13
    yield g.step(f, 12)  # exhaustion
    yield g.step(f, 14)
    yield g.ret(f, 14, str(total))
    yield g.ret(m, 17, "None")
    yield {"k": "end", "exit": 0, "steps": g.n_steps, "events": 0, "truncated": False, "ms": 0, "errors": 0}


def calls_for(steps: int) -> int:
    per_call = 96  # measured ~97: main 12/13, work 2, 3 per iteration, ~2 branch steps, exit 3 + 7
    return max(1, -(-steps // per_call))


FLAT_SOURCE = """\
def main(n):
    acc = 0
    for i in range(n):
        acc += i
        if i % M == 0:
            acc -= 1
    return acc


main(N_ITERS)
"""


def flat_records(n_iters: int, side: str):
    """One frame, one loop of ``n_iters`` iterations; the branch is taken
    every 3rd iteration in A and every 5th in B, so ~half the iterations
    differ in shape: the iteration diff exceeds Myers' D cap and goes
    through the patience fallback."""
    g = _Gen()
    mod = 3 if side == "a" else 5
    yield {"k": "hdr", "fp": 1, "py": "3.14.3", "argv": [FILE], "root": "/synth", "cwd": "/synth",
           "ordinal": 0, "pid": 1}
    yield {"k": "code", "id": 1, "file": FILE, "qual": "<module>", "first": 1, "last": 10, "name": "<module>"}
    yield {"k": "code", "id": 2, "file": FILE, "qual": "main", "first": 1, "last": 7, "name": "main"}
    m, rec = g.call(0, 1, 0, {})
    yield rec
    yield g.step(m, 1, {"main": ["<function main>", "000000000002", "function"]})
    yield g.step(m, 10)
    f, rec = g.call(m, 2, 10, {"n": str(n_iters)})
    yield rec
    acc = 0
    yield g.step(f, 2, {"acc": "0"})
    for i in range(n_iters):
        yield g.step(f, 3, {"i": str(i)})
        acc += i
        yield g.step(f, 4, {"acc": str(acc)})
        yield g.step(f, 5)
        if i % mod == 0:
            acc -= 1
            yield g.step(f, 6, {"acc": str(acc)})
    yield g.step(f, 3)
    yield g.step(f, 7)
    yield g.ret(f, 7, str(acc))
    yield g.ret(m, 10, "None")
    yield {"k": "end", "exit": 0, "steps": g.n_steps, "events": 0, "truncated": False, "ms": 0, "errors": 0}


def synth_trace(steps: int, side: str, variant: str = "calls"):
    from forkpoint.tracefile.reader import load_records

    if variant == "flat":
        n = max(1, -(-steps * 10 // 32))  # B: 3.2 steps per iteration, A: 3.33
        t = load_records(flat_records(n, side), path=f"<flat-{side}>")
        t.preload_sources({FILE: FLAT_SOURCE.replace("N_ITERS", str(n))})
        return t
    src = SOURCE.replace("N_CALLS", str(calls_for(steps))).replace("K_ITERS", str(K))
    t = load_records(synth_records(calls_for(steps), side), path=f"<synth-{side}>")
    t.preload_sources({FILE: src})
    return t


# ---------------------------------------------------------------- memory
def rss_mb() -> tuple[float, float]:
    """(current, peak) resident memory of this process in MB."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32")
        psapi = ctypes.WinDLL("psapi")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.WorkingSetSize / 2 ** 20, pmc.PeakWorkingSetSize / 2 ** 20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_mb = peak / 2 ** 20 if sys.platform == "darwin" else peak / 1024
    try:
        with open("/proc/self/statm") as fh:
            cur = int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2 ** 20
    except OSError:
        cur = peak_mb
    return cur, peak_mb


# ---------------------------------------------------------------- child
def measure(steps: int, variant: str = "calls", html_out: str | None = None) -> dict:
    """Runs in the child process: build traces, align (+ classify when
    available), windows, one /api/steps request. Returns the numbers."""
    import gc

    from forkpoint.align.aligner import align
    from forkpoint.report import server

    out: dict = {"steps": steps, "variant": variant}
    t0 = time.perf_counter()
    ta, tb = synth_trace(steps, "a", variant), synth_trace(steps, "b", variant)
    out["load_s"] = round(time.perf_counter() - t0, 2)
    out["steps_a"], out["steps_b"] = ta.n_steps, tb.n_steps
    gc.collect()
    cur0, _ = rss_mb()
    t0 = time.perf_counter()
    n_pairs = 0
    index, order = server.index_and_order(_count(align(ta, tb), out), ta, tb)
    out["align_s"] = round(time.perf_counter() - t0, 2)
    _, peak1 = rss_mb()
    out["align_mb"] = round(peak1 - cur0, 1)
    out["process_peak_mb"] = round(peak1, 1)
    out["matched_steps"] = index.matched_steps if hasattr(index, "matched_steps") else None
    out["order_len"] = len(order)
    del n_pairs

    # classify, when stage 4 has landed
    try:
        from forkpoint.align.classify import classify
        from forkpoint.align.normalize import Comparator
        from forkpoint.tracefile.varindex import VarIndex

        t0 = time.perf_counter()
        res = classify(align(ta, tb), ta, tb, comparator=Comparator(), varindex_a=VarIndex(ta),
                       varindex_b=VarIndex(tb), exit_a=0, exit_b=0, srcmap=None)
        out["classify_s"] = round(time.perf_counter() - t0, 2)
        out["divergences"] = len(res.divergences)
    except ImportError:
        out["classify_s"] = None

    # viewer windows: one divergence every 1,000 A steps (far more points than the budget)
    from forkpoint.datatypes import ClassifyResult, Divergence, DivergenceKind, Loc
    from forkpoint.report.build import build_windows
    from forkpoint.report.model import Window
    from forkpoint.tracefile.varindex import VarIndex

    divs = []
    for k, seq in enumerate(ta.step_seqs[:: 1000]):
        bseq = index.b_of(seq)
        divs.append(Divergence(id=k, kind=DivergenceKind.VALUE, a=Loc(seq, ta.events[seq].fid, FILE, 1),
                               b=Loc(bseq, None, FILE, 1) if bseq is not None else None, side="both", vars=[],
                               region=None, group=f"{FILE}:{k}", downstream=False, detail={}, note=""))
    res = ClassifyResult(divergences=divs, fork=len(divs) // 2, group_heads=[len(divs) // 2], index=index,
                         order=order, steps_a=ta.n_steps, steps_b=tb.n_steps)
    t0 = time.perf_counter()
    wins = build_windows(ta, tb, res, VarIndex(ta), VarIndex(tb), {})
    out["windows_s"] = round(time.perf_counter() - t0, 2)
    out["windows"] = len(wins)
    out["window_steps_a"] = sum(len(w.steps["a"]) for w in wins)
    out["window_steps_b"] = sum(len(w.steps["b"]) for w in wins)
    out["windows_json_mb"] = round(len(json.dumps([Window.to_json(w) for w in wins])) / 2 ** 20, 1)

    # one capped /api/steps request (positions are built on the first one)
    an = server.Analysis(ta, tb, index, order, None)
    t0 = time.perf_counter()
    body = an.steps("a", 0, 10 ** 9)
    out["api_first_s"] = round(time.perf_counter() - t0, 2)
    t0 = time.perf_counter()
    body = an.steps("b", tb.step_seqs[len(tb.step_seqs) // 2], 10 ** 9)
    out["api_steps_s"] = round(time.perf_counter() - t0, 2)
    out["api_steps"] = len(body["steps"])
    out["api_json_mb"] = round(len(json.dumps(body)) / 2 ** 20, 1)

    # the whole report page (stations + windows + density) renders within budget
    from forkpoint.report import html as fphtml
    from forkpoint.report.build import build_density, build_stations
    from forkpoint.report.model import DiffReport, Summary, Timeline

    t0 = time.perf_counter()
    rep = DiffReport(mode="diff")
    rep.divergences = divs
    rep.summary = Summary(fork=divs[res.fork].ref(), counts={"VALUE": len(divs)})
    rep.timeline = Timeline(total={"a": ta.n_steps, "b": tb.n_steps}, windows=wins,
                            stations=build_stations(ta, tb, res), density=build_density(ta, res))
    rep.files = {FILE: {"A": ta.source_text(FILE), "B": None}}
    page = fphtml.render_html(rep)
    out["html_s"] = round(time.perf_counter() - t0, 2)
    out["html_mb"] = round(len(page.encode("utf-8")) / 2 ** 20, 1)
    out["stations"] = len(rep.timeline.stations)
    if html_out:
        with open(html_out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(page)
    return out


def _count(pairs, out: dict):
    n = 0
    for p in pairs:
        n += 1
        yield p
    out["stream_items"] = n


def run_child(steps: int, variant: str = "calls", html_out: str | None = None) -> dict:
    extra = [html_out] if html_out else []
    r = subprocess.run([sys.executable, "-m", "tests.test_perf_align", str(steps), variant, *extra], cwd=REPO,
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise AssertionError(f"perf child failed ({r.returncode}):\n{r.stderr[-3000:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


@unittest.skipUnless(SLOW, "set FORKPOINT_SLOW=1 to run performance tests")
class TestAlignerScale(unittest.TestCase):
    ALIGN_S = float(os.environ.get("FORKPOINT_PERF_ALIGN_S", "30"))
    ALIGN_MB = float(os.environ.get("FORKPOINT_PERF_ALIGN_MB", "1536"))

    def check(self, res: dict) -> None:
        sys.stderr.write(f"\n[perf] {json.dumps(res)}\n")
        self.assertGreaterEqual(res["steps_a"], 1_000_000)
        self.assertGreaterEqual(res["steps_b"], 1_000_000)
        self.assertGreaterEqual(res["order_len"], max(res["steps_a"], res["steps_b"]))
        self.assertLess(res["align_s"], self.ALIGN_S)
        self.assertLess(res["align_mb"], self.ALIGN_MB)
        # viewer budget: <= 60,000 embedded steps per side, and the budget is used
        self.assertLessEqual(res["window_steps_a"], 60_000)
        self.assertLessEqual(res["window_steps_b"], 60_000)
        self.assertGreater(max(res["window_steps_a"], res["window_steps_b"]), 50_000)
        self.assertLess(res["windows_s"], 60)
        self.assertLess(res["windows_json_mb"], 16)
        # lazy endpoint: one request = at most 20,000 steps, answered fast
        self.assertEqual(res["api_steps"], 20_000)
        self.assertLess(res["api_steps_s"], 5)
        self.assertLess(res["api_first_s"], 10)
        # the report page
        self.assertLess(res["html_s"], 30)
        self.assertLess(res["html_mb"], 24)

    def test_2x1m_steps_calls(self):
        """~10,000 calls with inner loops, sparse differences; the 1M-step
        report page also boots in a headless browser when one is installed."""
        import tempfile

        from tests.test_html import find_chrome

        with tempfile.TemporaryDirectory(prefix="fp-perf-") as tmp:
            page = os.path.join(tmp, "big.html")
            self.check(run_child(1_000_000, "calls", page))
            if find_chrome():
                self.boot(page, tmp)

    def boot(self, page: str, tmp: str) -> None:
        import html as html_mod
        import re
        from pathlib import Path

        from tests.test_html import PROBE, find_chrome

        doc = Path(page).read_text(encoding="utf-8").replace("<body>", "<body>" + PROBE.replace("1200", "4000"), 1)
        Path(page).write_text(doc, encoding="utf-8", newline="\n")
        t0 = time.perf_counter()
        r = subprocess.run([find_chrome(), "--headless=new", "--disable-gpu", "--no-first-run", "--window-size=1400,900",
                            "--virtual-time-budget=10000", "--user-data-dir=" + os.path.join(tmp, "prof"),
                            "--dump-dom", Path(page).as_uri()], capture_output=True, text=True, encoding="utf-8",
                           timeout=300)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        res = json.loads(html_mod.unescape(m.group(1)))
        sys.stderr.write(f"[perf] browser boot {time.perf_counter() - t0:.1f}s {res}\n")
        self.assertEqual(res["errs"], [])
        self.assertEqual(res["ready"], "1")
        self.assertGreater(res["stations"], 0)

    def test_2x1m_steps_flat(self):
        """one 300k-iteration loop, half the iterations differ (Myers D cap -> patience)."""
        self.check(run_child(1_000_000, "flat"))


class TestSynthTrace(unittest.TestCase):
    """Always runs (small): the synthetic generator yields a valid, alignable trace."""

    def test_small_synth(self):
        from forkpoint.align.aligner import align
        from forkpoint.report import server

        ta, tb = synth_trace(30_000, "a"), synth_trace(30_000, "b")
        self.assertTrue(ta.complete)
        self.assertGreater(ta.n_steps, 25_000)
        self.assertGreater(tb.n_steps, ta.n_steps)  # B's extra iterations and flipped branches
        work = [f for f in ta.frames.values() if f.code.qual == "work"]
        self.assertEqual(len(work), calls_for(30_000))
        self.assertEqual(work[0].call.args, {"i": "0", "k": str(K)})
        index, order = server.index_and_order(align(ta, tb), ta, tb)
        self.assertEqual(sorted(s for s in order.a if s >= 0), ta.step_seqs)
        self.assertEqual(sorted(s for s in order.b if s >= 0), tb.step_seqs)
        matched = sum(1 for a, b in order if a is not None and b is not None)
        self.assertGreater(matched / ta.n_steps, 0.97)

    def test_window_budget_small(self):
        """build_windows never embeds more than steps_cap steps per side,
        however many points of interest there are (fast version of the
        1M-step budget check)."""
        from forkpoint.align.aligner import align
        from forkpoint.datatypes import ClassifyResult, Divergence, DivergenceKind, Loc
        from forkpoint.report import server
        from forkpoint.report.build import build_windows
        from forkpoint.tracefile.varindex import VarIndex

        ta, tb = synth_trace(20_000, "a"), synth_trace(20_000, "b")
        index, order = server.index_and_order(align(ta, tb), ta, tb)
        divs = [Divergence(id=k, kind=DivergenceKind.VALUE, a=Loc(s, None, FILE, 1), b=None, side="a", vars=[],
                           region=None, group=f"g{k}", downstream=False, detail={}, note="")
                for k, s in enumerate(ta.step_seqs[::150])]
        res = ClassifyResult(divergences=divs, fork=0, group_heads=[0], index=index, order=order)
        for cap in (1, 500, 4_000):
            with self.subTest(cap=cap):
                wins = build_windows(ta, tb, res, VarIndex(ta), VarIndex(tb), {}, radius=40, steps_cap=cap)
                na = sum(len(w.steps["a"]) for w in wins)
                nb = sum(len(w.steps["b"]) for w in wins)
                self.assertLessEqual(na, cap)
                self.assertLessEqual(nb, cap)
                self.assertGreaterEqual(max(na, nb), cap * 0.9)
                # the fork's step is always embedded
                self.assertTrue(any(divs[0].a.seq in [r[0] for r in w.steps["a"]] for w in wins))


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1].isdigit():
        print(json.dumps(measure(int(sys.argv[1]))))
    elif len(sys.argv) in (3, 4) and sys.argv[1].isdigit():
        print(json.dumps(measure(int(sys.argv[1]), *sys.argv[2:])))
    else:
        unittest.main()
