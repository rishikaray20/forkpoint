"""forkpoint view / view --serve (stage 9): report resolution, the HTTP
server and its lazy endpoints (/api/steps, /api/walk), JSON errors and the
CLI wiring. Servers run on port 0 in a background thread (``serve(...,
block=False)``) and are always stopped."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.support import REPO, TempDirMixin, record_fixture

from forkpoint import cli
from forkpoint.config import Options
from forkpoint.report import server
from forkpoint.report.model import DiffReport, RunInfo
from forkpoint.report.viewdata import step_row
from forkpoint.tracefile.model import Step
from forkpoint.tracefile.varindex import VarIndex

SAMPLE = REPO / "tests" / "data" / "sample_report.fpdiff.json"
SAMPLE_GIT = REPO / "tests" / "data" / "sample_report_git.fpdiff.json"



class Client:
    """Tiny HTTP client: (status, headers, parsed JSON or bytes)."""

    def __init__(self, url: str) -> None:
        self.url = url

    def get(self, path: str, *, method: str = "GET", headers: dict | None = None, raw: bool = False):
        req = urllib.request.Request(self.url + path.lstrip("/"), method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                status, hdrs, body = r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            status, hdrs, body = e.code, dict(e.headers), e.read()
            e.close()
        if raw or not body:
            return status, hdrs, body
        if "json" in hdrs.get("Content-Type", ""):
            return status, hdrs, json.loads(body.decode("utf-8"))
        return status, hdrs, body


class ServerMixin:
    def start(self, path) -> Client:
        srv, url = server.serve(path, port=0, open_browser=False, block=False)
        self.addCleanup(srv.stop)
        self.srv = srv
        return Client(url)


# =========================================================================
# resolve_report
# =========================================================================
class TestResolveReport(TempDirMixin, unittest.TestCase):
    def test_dir_html_json(self):
        d = self.tmp / "rep"
        d.mkdir()
        j = d / "report.fpdiff.json"
        shutil.copyfile(SAMPLE, j)
        self.assertEqual(server.resolve_report(d), (j, None))
        (d / "report.html").write_text("<html></html>", encoding="utf-8")
        self.assertEqual(server.resolve_report(d), (j, d / "report.html"))
        self.assertEqual(server.resolve_report(str(d / "report.html")), (j, d / "report.html"))
        self.assertEqual(server.resolve_report(j), (j, d / "report.html"))

    def test_custom_names(self):
        j = self.tmp / "run1.fpdiff.json"
        shutil.copyfile(SAMPLE, j)
        h = self.tmp / "run1.html"
        h.write_text("x", encoding="utf-8")
        self.assertEqual(server.resolve_report(self.tmp), (j, h))  # the only *.fpdiff.json
        self.assertEqual(server.resolve_report(h), (j, h))
        self.assertEqual(server.resolve_report(j), (j, h))

    def test_errors(self):
        with self.assertRaisesRegex(FileNotFoundError, "no such report"):
            server.resolve_report(self.tmp / "nope.fpdiff.json")
        with self.assertRaisesRegex(FileNotFoundError, "no report.fpdiff.json"):
            server.resolve_report(self.tmp)
        h = self.tmp / "lonely.html"
        h.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(FileNotFoundError, "no .fpdiff.json next to"):
            server.resolve_report(h)
        shutil.copyfile(SAMPLE, self.tmp / "x.fpdiff.json")
        shutil.copyfile(SAMPLE, self.tmp / "y.fpdiff.json")
        with self.assertRaisesRegex(FileNotFoundError, "several"):
            server.resolve_report(self.tmp)


# =========================================================================
# serving a report WITHOUT kept traces (the sample report)
# =========================================================================
class TestServeSample(ServerMixin, TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.dir = self.tmp / "rep"
        self.dir.mkdir()
        shutil.copyfile(SAMPLE, self.dir / "report.fpdiff.json")
        self.c = self.start(self.dir)

    def test_binds_loopback_only(self):
        host, port = self.srv.server_address[:2]
        self.assertEqual(host, "127.0.0.1")
        self.assertGreater(port, 0)
        self.assertTrue(self.c.url.startswith(f"http://127.0.0.1:{port}/"))

    def test_index_is_rerendered_html(self):
        st, hdrs, body = self.c.get("/", raw=True)
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs["Content-Type"])
        doc = body.decode("utf-8")
        m = re.search(r'<script type="application/json" id="fp-data">(.*?)</script>', doc, re.S)
        self.assertIsNotNone(m)
        self.assertEqual(json.loads(m.group(1)), json.loads(SAMPLE.read_text(encoding="utf-8")))
        self.assertEqual(self.c.get("/index.html", raw=True)[2], body)
        self.assertEqual(int(hdrs["Content-Length"]), len(body))

    def test_api_report(self):
        st, hdrs, body = self.c.get("/api/report", raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(body, SAMPLE.read_bytes())

    def test_traces_not_kept(self):
        for path in ("/api/steps?side=a&from=0&to=10", "/api/walk?side=b&seq=3"):
            with self.subTest(path=path):
                st, hdrs, body = self.c.get(path)
                self.assertEqual(st, 404)
                self.assertEqual(hdrs["Content-Type"], "application/json; charset=utf-8")
                self.assertEqual(body, {"error": "traces not kept",
                                        "hint": "re-run with --keep-traces to enable step browsing and live walks"})

    def test_bad_parameters_are_400(self):
        cases = {
            "/api/steps": "missing query parameter 'side'",
            "/api/steps?side=c&from=0&to=1": "'side' must be 'a' or 'b'",
            "/api/steps?side=a&to=1": "missing query parameter 'from'",
            "/api/steps?side=a&from=0": "missing query parameter 'to'",
            "/api/steps?side=a&from=x&to=1": "must be an integer",
            "/api/steps?side=a&from=-1&to=1": "must be >= 0",
            "/api/steps?side=a&from=9&to=3": "must be >= 'from'",
            "/api/steps?side=a&from=1.5&to=3": "must be an integer",
            "/api/walk?side=a": "missing query parameter 'seq'",
            "/api/walk?seq=4": "missing query parameter 'side'",
            "/api/walk?side=b&seq=": "missing query parameter 'seq'",
        }
        for path, msg in cases.items():
            with self.subTest(path=path):
                st, _, body = self.c.get(path)
                self.assertEqual(st, 400)
                self.assertIn(msg, body["error"])

    def test_not_found_and_methods(self):
        st, _, body = self.c.get("/nope")
        self.assertEqual((st, body), (404, {"error": "not found"}))
        st, _, body = self.c.get("/api/stepsX?side=a")
        self.assertEqual((st, body), (404, {"error": "not found"}))
        st, _, body = self.c.get("/../report.fpdiff.json")
        self.assertEqual(st, 404)
        st, _, body = self.c.get("/api/report", method="POST")
        self.assertEqual((st, body), (405, {"error": "method not allowed"}))
        st, _, _ = self.c.get("/favicon.ico", raw=True)
        self.assertEqual(st, 204)

    def test_head(self):
        st, hdrs, body = self.c.get("/api/report", method="HEAD", raw=True)
        self.assertEqual(st, 200)
        self.assertEqual(body, b"")
        self.assertEqual(int(hdrs["Content-Length"]), SAMPLE.stat().st_size)

    def test_foreign_host_rejected(self):
        st, _, body = self.c.get("/api/report", headers={"Host": "evil.example:80"})
        self.assertEqual((st, body), (403, {"error": "forbidden host"}))
        port = self.srv.server_address[1]
        st, _, _ = self.c.get("/api/report", headers={"Host": f"localhost:{port}"}, raw=True)
        self.assertEqual(st, 200)

    def test_concurrent_requests(self):
        import concurrent.futures as cf

        with cf.ThreadPoolExecutor(8) as ex:
            res = list(ex.map(lambda _: self.c.get("/api/steps?side=a&from=0&to=5")[0], range(16)))
        self.assertEqual(res, [404] * 16)


class TestServeGitSample(ServerMixin, TempDirMixin, unittest.TestCase):
    def test_git_mode_needs_sources_json(self):
        d = self.tmp / "g"
        d.mkdir()
        rep = DiffReport.load(SAMPLE_GIT)
        rep.runs["A"].trace, rep.runs["B"].trace = "a.fptrace", "b.fptrace"
        rep.save(d / "report.fpdiff.json")
        (d / "a.fptrace").write_text("", encoding="utf-8")
        (d / "b.fptrace").write_text("", encoding="utf-8")
        c = self.start(d)
        st, _, body = c.get("/api/steps?side=a&from=0&to=3")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"], "traces not kept")
        self.assertIn("sources.json", body["hint"])
        self.assertIn("--keep-traces", body["hint"])


# =========================================================================
# serving a report WITH kept traces (recorded fixtures)
# =========================================================================
def make_report_dir(dest: Path, ta, tb, *, mode: str = "run", options: dict | None = None) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ta.path, dest / "a.fptrace")
    shutil.copyfile(tb.path, dest / "b.fptrace")
    rep = DiffReport(mode=mode, runs={"A": RunInfo(label="A", trace="a.fptrace", exit=ta.exit_code),
                                      "B": RunInfo(label="B", trace="b.fptrace", exit=tb.exit_code)})
    rep.options = options or {}
    rep.save(dest / "report.fpdiff.json")
    return dest


class FixtureServer(ServerMixin, unittest.TestCase):
    FIXTURE = ("fx_branch.py", "5", "15")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ctmp = Path(tempfile.mkdtemp(prefix="fp-srv-"))
        name, a, b = cls.FIXTURE
        _, cls.ta = record_fixture(name, a, tmp=cls.ctmp, label="ra")
        _, cls.tb = record_fixture(name, b, tmp=cls.ctmp, label="rb")
        cls.dir = make_report_dir(cls.ctmp / "rep", cls.ta, cls.tb)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.ctmp, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.c = self.start(self.dir)

    def analysis(self) -> server.Analysis:
        return self.srv.state.analysis()

    def steps(self, side, frm, to):
        st, _, body = self.c.get(f"/api/steps?side={side}&from={frm}&to={to}")
        self.assertEqual(st, 200, body)
        return body


class TestStepsEndpoint(FixtureServer):
    def check_window(self, body, side, frm, to):
        t = self.ta if side == "a" else self.tb
        an = self.analysis()
        self.assertEqual(list(body), ["side", "from", "to", "steps", "stacks", "init", "pairs"])
        self.assertEqual((body["side"], body["from"]), (side, frm))
        want = [s for s in t.step_seqs if frm <= s <= body["to"]]
        self.assertEqual([r[0] for r in body["steps"]], want)
        self.assertEqual(body["steps"], json.loads(json.dumps([step_row(t.events[s]) for s in want])))
        # pairs == ClassifyResult.order.window(side, from, to)
        self.assertEqual(body["pairs"], an.order.window(side, frm, body["to"]))
        col = 0 if side == "a" else 1
        self.assertEqual(sorted(p[col] for p in body["pairs"] if p[col] is not None), want)
        # stacks: every frame with a step plus all ancestors
        fids = {t.events[s].fid for s in want}
        need = set()
        for f in fids:
            while f:
                need.add(f)
                f = t.frames[f].parent
        self.assertEqual(set(map(int, body["stacks"])), need)
        for fid, row in body["stacks"].items():
            fr = t.frames[int(fid)]
            self.assertEqual(row["parent"], fr.parent)
            self.assertEqual(row["cid"], fr.code.id)
            self.assertEqual((row["first"], row["last"]), (fr.first_seq, fr.last_seq))
            self.assertNotIn("#", row["ei"].split(">")[0])
        # init: locals just before each frame's first step in the range
        vi = VarIndex(t)
        self.assertEqual(set(body["init"]), set(body["stacks"]))
        for fid in body["init"]:
            first = next((s for s in want if t.events[s].fid == int(fid)), want[0] if want else frm)
            self.assertEqual(body["init"][fid], json.loads(json.dumps(vi.locals_at(int(fid), first))))

    def test_full_range_both_sides(self):
        for side, t in (("a", self.ta), ("b", self.tb)):
            with self.subTest(side=side):
                body = self.steps(side, 0, len(t.events) + 100)
                self.assertEqual(body["to"], len(t.events) + 100)  # never raised or lowered when not capped
                self.check_window(body, side, 0, len(t.events) + 100)
                self.assertEqual(len(body["steps"]), t.n_steps)

    def test_sub_ranges(self):
        t = self.ta
        seqs = t.step_seqs
        for lo, hi in ((seqs[2], seqs[5]), (seqs[3] + 1, seqs[-2]), (seqs[-1], seqs[-1])):
            with self.subTest(lo=lo, hi=hi):
                self.check_window(self.steps("a", lo, hi), "a", lo, hi)

    def test_frame_entered_inside_range_gets_call_args(self):
        # classify(x) is entered inside the range: its init is its Call args
        t = self.ta
        fr = next(f for f in t.frames.values() if f.code.qual == "classify")
        body = self.steps("a", fr.first_seq, fr.last_seq)
        self.assertEqual(body["init"][str(fr.fid)], {"x": "5"})
        self.assertIn(str(fr.parent), body["stacks"])  # ancestor without steps in range

    def test_empty_range(self):
        t = self.ta
        n = len(t.events)
        body = self.steps("a", n + 5, n + 10)
        self.assertEqual((body["steps"], body["pairs"], body["stacks"], body["init"], body["to"]),
                         ([], [], {}, {}, n + 10))
        call_seq = next(e.seq for e in t.events if not isinstance(e, Step))
        body = self.steps("a", call_seq, call_seq)
        self.assertEqual(body["steps"], [])

    def test_step_cap_lowers_to(self):
        seqs = self.ta.step_seqs
        with mock.patch.object(server, "MAX_STEPS_PER_REQUEST", 3):
            body = self.steps("a", 0, 10 ** 6)
        self.assertEqual([r[0] for r in body["steps"]], seqs[:3])
        self.assertEqual(body["to"], seqs[2])
        self.check_window(body, "a", 0, seqs[2])
        # the client continues at to + 1
        with mock.patch.object(server, "MAX_STEPS_PER_REQUEST", 3):
            body2 = self.steps("a", body["to"] + 1, 10 ** 6)
        self.assertEqual([r[0] for r in body2["steps"]], seqs[3:6])

    def test_pairs_cap_lowers_to(self):
        # B has a one-sided step between A's steps (the branch): a pairs cap
        # of 1 position returns one A step per request and never drops a step
        with mock.patch.object(server, "MAX_PAIRS_PER_REQUEST", 1):
            got, frm = [], 0
            for _ in range(200):
                body = self.steps("a", frm, 10 ** 6)
                self.assertLessEqual(len(body["pairs"]), 1)
                got += [r[0] for r in body["steps"]]
                if body["to"] == 10 ** 6:  # not capped: done
                    break
                frm = body["to"] + 1
        self.assertEqual(got, self.ta.step_seqs)

    def test_cached_analysis(self):
        a1 = self.analysis()
        self.steps("b", 0, 5)
        self.assertIs(self.analysis(), a1)


class TestWalkEndpoint(FixtureServer):
    def test_not_a_step(self):
        t = self.ta
        call_seq = next(e.seq for e in t.events if not isinstance(e, Step))
        for path in (f"/api/walk?side=a&seq={call_seq}", f"/api/walk?side=a&seq={len(t.events)}",
                     f"/api/walk?side=b&seq={10 ** 9}"):
            with self.subTest(path=path):
                st, _, body = self.c.get(path)
                self.assertEqual(st, 400)
                self.assertIn("is not a step of run", body["error"])

    def test_walk(self):
        seq = self.ta.step_seqs[-2]
        st, hdrs, body = self.c.get(f"/api/walk?side=a&seq={seq}")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["key"], f"walk:a:{seq}")
        self.assertIsInstance(body["chain"], list)
        self.assertEqual(self.c.get(f"/api/walk?side=a&seq={seq}")[2], body)  # cached, deterministic


class TestMissingTrace(ServerMixin, TempDirMixin, unittest.TestCase):
    def test_missing_b_trace(self):
        d = self.tmp / "rep"
        d.mkdir()
        rep = DiffReport(mode="run", runs={"A": RunInfo(trace="a.fptrace"), "B": RunInfo(trace="b.fptrace")})
        rep.save(d / "report.fpdiff.json")
        (d / "a.fptrace").write_text("", encoding="utf-8")
        c = self.start(d)
        st, _, body = c.get("/api/steps?side=a&from=0&to=1")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"], "traces not kept")
        self.assertIn("b.fptrace is missing", body["hint"])

    def test_corrupt_report_json(self):
        (self.tmp / "report.fpdiff.json").write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "is not a forkpoint report"):
            server.serve(self.tmp, open_browser=False, block=False)


# =========================================================================
# index_and_order (fallback while classify is missing) vs the contract
# =========================================================================
class TestIndexAndOrder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctmp = Path(tempfile.mkdtemp(prefix="fp-srv-"))
        _, cls.ta = record_fixture("fx_extra_call.py", "off", tmp=cls.ctmp, label="ra")
        _, cls.tb = record_fixture("fx_extra_call.py", "on", tmp=cls.ctmp, label="rb")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.ctmp, ignore_errors=True)

    def test_every_step_once(self):
        from forkpoint.align.aligner import align

        index, order = server.index_and_order(align(self.ta, self.tb), self.ta, self.tb)
        self.assertEqual(sorted(s for s in order.a if s >= 0), self.ta.step_seqs)
        self.assertEqual(sorted(s for s in order.b if s >= 0), self.tb.step_seqs)
        self.assertTrue(any(a < 0 for a in order.a))  # B's extra call is one-sided
        for i in range(len(order)):
            a, b = order[i]
            if a is not None and b is not None:
                self.assertEqual(index.b_of(a), b)
                self.assertEqual(index.a_of(b), a)

    def test_matches_classify(self):
        from forkpoint.align.aligner import align
        from forkpoint.align.classify import classify
        from forkpoint.align.normalize import Comparator

        res = classify(align(self.ta, self.tb), self.ta, self.tb, comparator=Comparator(),
                       varindex_a=VarIndex(self.ta), varindex_b=VarIndex(self.tb), exit_a=0, exit_b=0,
                       srcmap=None)
        _, order = server.index_and_order(align(self.ta, self.tb), self.ta, self.tb)
        self.assertEqual(list(order), list(res.order))

    def test_deep_one_sided_subtree(self):
        # iterative: a one-sided call chain deeper than the recursion limit
        from tests.tracebuild import TB
        from forkpoint.datatypes import AlignCtx, AlignedOrder, Unmatched

        tb = TB()
        cid = tb.code("f")
        fids = [tb.call(cid)]
        depth = sys.getrecursionlimit() + 200
        for _ in range(depth):
            tb.step(fids[-1], 2)
            fids.append(tb.call(cid, parent=fids[-1], line=2))
        tb.step(fids[-1], 3)
        for f in reversed(fids):
            tb.ret(f, 3)
        t = tb.trace()
        order = AlignedOrder()
        server._one_sided(order, "b", t.frames[1].call, t)
        self.assertEqual(list(order.b), t.step_seqs)
        self.assertTrue(all(a == -1 for a in order.a))
        del AlignCtx, Unmatched


# =========================================================================
# view_main / CLI
# =========================================================================
class TestViewMain(TempDirMixin, unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch("webbrowser.open") as wb:
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue(), wb

    def test_open_existing_html(self):
        d = self.tmp / "rep"
        d.mkdir()
        shutil.copyfile(SAMPLE, d / "report.fpdiff.json")
        (d / "report.html").write_text("<html></html>", encoding="utf-8")
        code, out, err, wb = self.run_cli("view", str(d))
        self.assertEqual(code, 0, err)
        self.assertIn(str((d / "report.html").resolve()), out)
        wb.assert_called_once_with((d / "report.html").resolve().as_uri())
        code, out, err, wb = self.run_cli("view", str(d / "report.fpdiff.json"), "--no-open")
        self.assertEqual(code, 0)
        wb.assert_not_called()

    def test_renders_missing_html(self):
        shutil.copyfile(SAMPLE, self.tmp / "report.fpdiff.json")
        code, out, err, wb = self.run_cli("view", str(self.tmp), "--no-open")
        self.assertEqual(code, 0, err)
        html = self.tmp / "report.html"
        self.assertTrue(html.is_file())
        self.assertIn('id="fp-data"', html.read_text(encoding="utf-8"))
        self.assertIn("Report:", out)

    def test_lone_html(self):
        h = self.tmp / "x.html"
        h.write_text("<html></html>", encoding="utf-8")
        code, out, err, wb = self.run_cli("view", str(h), "--no-open")
        self.assertEqual(code, 0, err)

    def test_missing(self):
        code, out, err, wb = self.run_cli("view", str(self.tmp / "nope"), "--no-open")
        self.assertEqual(code, 2)
        self.assertIn("forkpoint view: no such report", err)
        code, out, err, wb = self.run_cli("view", str(self.tmp), "--serve", "--no-open")
        self.assertEqual(code, 2)
        self.assertIn("no report.fpdiff.json", err)

    def test_bad_json(self):
        (self.tmp / "report.fpdiff.json").write_text("[1, 2", encoding="utf-8")
        code, out, err, wb = self.run_cli("view", str(self.tmp), "--serve", "--no-open")
        self.assertEqual(code, 2)
        self.assertIn("is not a forkpoint report", err)

    def test_port_in_use(self):
        shutil.copyfile(SAMPLE, self.tmp / "report.fpdiff.json")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        port = s.getsockname()[1]
        code, out, err, wb = self.run_cli("view", str(self.tmp), "--serve", "--port", str(port), "--no-open")
        self.assertEqual(code, 3)
        self.assertIn(f"cannot listen on 127.0.0.1:{port}", err)


class TestViewServeProcess(TempDirMixin, unittest.TestCase):
    """End to end: ``python -m forkpoint view DIR --serve`` in a child process."""

    def test_serve_subprocess(self):
        shutil.copyfile(SAMPLE, self.tmp / "report.fpdiff.json")
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        p = subprocess.Popen([sys.executable, "-m", "forkpoint", "view", str(self.tmp), "--serve", "--no-open"],
                             cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            url, lines, t0 = None, [], time.time()
            while url is None and time.time() - t0 < 60:
                line = p.stdout.readline()
                if not line:
                    break
                lines.append(line)
                m = re.search(r"http://127\.0\.0\.1:\d+/", line)
                if m:
                    url = m.group(0)
            self.assertIsNotNone(url, "".join(lines) + p.stderr.read() if p.poll() is not None else "".join(lines))
            self.assertTrue(any("--keep-traces" in x for x in lines + [p.stdout.readline(), p.stdout.readline()]))
            st, _, body = Client(url).get("/api/report", raw=True)
            self.assertEqual((st, body), (200, SAMPLE.read_bytes()))
            st, _, body = Client(url).get("/api/steps?side=a&from=0&to=1")
            self.assertEqual(st, 404)
        finally:
            p.kill()
            p.wait(30)
            p.stdout.close()
            p.stderr.close()


# =========================================================================
# end to end: forkpoint run --keep-traces, then serve the real report
# =========================================================================
class TestServeRealReport(ServerMixin, TempDirMixin, unittest.TestCase):
    def test_run_keep_traces_then_serve(self):
        from tests.support import FIXTURES

        out = self.tmp / "rep"
        script = (FIXTURES / "fx_branch.py").as_posix()
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = cli.main(["run", f"python {script} 5", f"python {script} 15", "--keep-traces", "--no-open",
                             "--root", FIXTURES.as_posix(), "--out", str(out), "-q"])
        self.assertEqual(code, 1, buf.getvalue())
        self.assertTrue((out / "a.fptrace").is_file())
        rep = DiffReport.load(out / "report.fpdiff.json")
        self.assertEqual((rep.runs["A"].trace, rep.runs["B"].trace), ("a.fptrace", "b.fptrace"))
        c = self.start(out / "report.html")
        st, _, doc = c.get("/", raw=True)
        self.assertEqual(st, 200)
        # the served steps agree with the embedded windows
        self.assertTrue(rep.timeline.windows)
        for w in rep.timeline.windows:
            for side in ("a", "b"):
                body = self.steps(c, side, w.frm[side], w.to[side])
                self.assertEqual(body["steps"], w.steps[side])
                self.assertEqual(body["stacks"], w.stacks[side])
                self.assertEqual(body["init"], w.init[side])
                n = len(body["pairs"])
                starts = [i for i in range(len(w.pairs) - n + 1) if w.pairs[i:i + n] == body["pairs"]]
                self.assertTrue(starts, (body["pairs"], w.pairs))
        # the analysis re-ran classify (not the fallback): its order is the report's
        an = self.srv.state.analysis()
        self.assertEqual(an.index.matched_steps, rep.summary.matched_steps)
        st, _, body = c.get(f"/api/walk?side=b&seq={rep.fork.b.seq}")
        self.assertIn(st, (200, 501))
        if st == 200:
            self.assertEqual(body["key"], f"walk:b:{rep.fork.b.seq}")

    def steps(self, c, side, frm, to):
        st, _, body = c.get(f"/api/steps?side={side}&from={frm}&to={to}")
        self.assertEqual(st, 200, body)
        return body


# =========================================================================
# the viewer in serve mode (headless Chrome/Edge): lazy loading past windows
# =========================================================================
SERVE_PROBE = """<script>
window.__fpErrs = [];
window.addEventListener('error', function (e) { window.__fpErrs.push(String(e.message)); });
(function () { var ce = console.error; console.error = function () {
  window.__fpErrs.push(Array.prototype.join.call(arguments, ' ')); return ce.apply(console, arguments); }; })();
(function wait() {
  if (document.documentElement.getAttribute('data-ready') !== '1') { setTimeout(wait, 30); return; }
  var fp = window.forkpoint, M0 = fp.model, log = {e0: M0.entries.length, w0: M0.windows.length,
    a0: M0.idx.a.size, served: M0.served, b0: (document.querySelector('.stat.budget') || {}).textContent || null};
  var n = 0;
  (function tick() {
    fp.step(DIR);
    if (++n < STEPS) { setTimeout(tick, 25); return; }
    setTimeout(function () {
      var M = fp.model, seqs = [];
      M.idx.a.forEach(function (_, s) { seqs.push(s); });
      log.e1 = M.entries.length; log.w1 = M.windows.length; log.a1 = M.idx.a.size; log.b1 = M.idx.b.size;
      log.noTraces = !!M.noTraces; log.errs = window.__fpErrs; log.cur = M.entries[fp.state.e] || null;
      log.budget = (document.querySelector('.stat.budget') || {}).textContent || null;
      log.toast = (document.getElementById('fp-toast') || {}).textContent || '';
      log.dupA = seqs.length !== new Set(seqs).size;
      // locals per step as the viewer computes them (init + deltas of the frame's earlier window steps)
      log.locals = {a: {}, b: {}};
      ['a', 'b'].forEach(function (s) {
        M.windows.forEach(function (W) {
          W.rows[s].forEach(function (r, seq) {
            var fid = r[1], base = W.init[s][String(fid)] || {}, v = {}, k;
            for (k in base) { v[k] = base[k]; }
            (W.byFid[s].get(fid) || []).forEach(function (q) { if (q[0] <= seq) { var dd = q[3] || {}; for (var j in dd) { v[j] = dd[j]; } } });
            for (k in v) { if (v[k] === null) { delete v[k]; } }
            log.locals[s][seq] = [fid, v];
          });
        });
      });
      var p = document.createElement('pre'); p.id = 'fp-probe'; p.textContent = JSON.stringify(log);
      document.body.appendChild(p);
    }, 600);
  })();
})();
</script>"""


def find_browser():
    from tests.test_html import find_chrome

    return find_chrome()


@unittest.skipUnless(find_browser(), "Chrome/Edge not available")
class TestServedViewer(ServerMixin, TempDirMixin, unittest.TestCase):
    def browse(self, client, steps: int, direction: int = 1) -> dict:
        """Load the viewer (served: a Client; offline: a DiffReport opened
        from file://), step ``steps`` times, return the probe's log."""
        import html as html_mod

        probe = SERVE_PROBE.replace("STEPS", str(steps)).replace("DIR", str(direction))
        if isinstance(client, Client):
            st = self.srv.state
            st._html = st.html().replace(b"<body>", b"<body>" + probe.encode(), 1)
            url = client.url
        else:
            from forkpoint.report import html as fphtml

            page = self.tmp / "offline.html"
            page.write_text(fphtml.render_html(client).replace("<body>", "<body>" + probe, 1), encoding="utf-8")
            url = page.as_uri()
        r = subprocess.run([find_browser(), "--headless=new", "--disable-gpu", "--no-first-run",
                            "--window-size=1400,900", "--virtual-time-budget=15000",
                            "--user-data-dir=" + str(self.tmp / "prof"), "--dump-dom", url],
                           capture_output=True, text=True, encoding="utf-8", timeout=120)
        m = re.search(r'<pre id="fp-probe">(.*?)</pre>', r.stdout, re.S)
        self.assertIsNotNone(m, r.stderr[-1500:])
        return json.loads(html_mod.unescape(m.group(1)))

    def test_steps_load_past_window_edges(self):
        self.check_edges(1)

    def test_steps_load_before_window_start(self):
        self.check_edges(-1)

    def windowed_report(self, fractions, radius: int):
        """fx_recursion memo/plain with one VALUE divergence at each fraction
        of A's steps and windows of +-radius positions; returns (dir, ta, tb, wins)."""
        from forkpoint.align.aligner import align
        from forkpoint.datatypes import ClassifyResult, Divergence, DivergenceKind, Loc
        from forkpoint.report.build import build_windows
        from forkpoint.report.model import Summary, Timeline

        _, ta = record_fixture("fx_recursion.py", "memo", tmp=self.tmp, label="ra")
        _, tb = record_fixture("fx_recursion.py", "plain", tmp=self.tmp, label="rb")
        index, order = server.index_and_order(align(ta, tb), ta, tb)
        divs = []
        for k, frac in enumerate(fractions):
            mid = next(a for a, b in order if a is not None and b is not None
                       and a > ta.step_seqs[int(len(ta.step_seqs) * frac)])
            ev = ta.events[mid]
            divs.append(Divergence(id=k, kind=DivergenceKind.VALUE, a=Loc(mid, ev.fid, "fx_recursion.py", ev.line),
                                   b=Loc(index.b_of(mid), tb.events[index.b_of(mid)].fid, "fx_recursion.py", ev.line),
                                   side="both", vars=[], region=None, group=f"fx_recursion.py:{ev.line}",
                                   downstream=False, detail={"where": "delta"}, note=""))
        res = ClassifyResult(divergences=divs, fork=0, group_heads=list(range(len(divs))), index=index, order=order,
                             steps_a=ta.n_steps, steps_b=tb.n_steps)
        wins = build_windows(ta, tb, res, VarIndex(ta), VarIndex(tb), {}, radius=radius)
        d_dir = make_report_dir(self.tmp / "rep", ta, tb)
        rep = DiffReport.load(d_dir / "report.fpdiff.json")
        rep.divergences = divs
        rep.summary = Summary(fork=divs[0].ref(), counts={"VALUE": len(divs)})
        rep.timeline = Timeline(total={"a": ta.n_steps, "b": tb.n_steps}, windows=wins)
        rep.save(d_dir / "report.fpdiff.json")
        return d_dir, ta, tb, wins

    def test_offline_window_edges(self):
        d_dir, ta, tb, wins = self.windowed_report([0.2, 0.8], radius=2)
        self.assertEqual(len(wins), 2)
        rep = DiffReport.load(d_dir / "report.fpdiff.json")
        res = self.browse(rep, 3)
        self.assertEqual(res["errs"], [])
        self.assertFalse(res["served"])
        self.assertIn("steps embedded", res["b0"])
        self.assertIn("Jumped over steps not embedded in this report (A #", res["toast"])
        self.assertIn("serve a --keep-traces report to browse them", res["toast"])
        self.assertEqual(res["cur"]["w"], 1)  # landed in the second window
        self.assertEqual(res["e1"], res["e0"])  # nothing loaded offline

    def check_edges(self, direction: int):
        d_dir, ta, tb, wins = self.windowed_report([1 / 3], radius=3)
        self.assertEqual(len(wins), 1)
        c = self.start(d_dir)
        res = self.browse(c, 40, direction)
        self.assertEqual(res["errs"], [])
        self.assertTrue(res["served"])
        self.assertFalse(res["noTraces"])
        self.assertEqual(res["w0"], 1)
        self.assertLessEqual(res["e0"], 7)
        self.assertIn("steps embedded", res["b0"] or "")
        # stepping past the window's end loaded the following steps into the same window
        self.assertEqual(res["w1"], 1)
        if direction > 0:
            self.assertGreater(res["a1"], res["a0"] + 30)
        else:  # everything before the window (fewer than one CHUNK of steps) is loaded
            self.assertEqual(res["a1"], sum(1 for x in ta.step_seqs if x <= wins[0].to["a"]))
            self.assertGreater(res["a1"], res["a0"] + 15)
        self.assertFalse(res["dupA"])
        self.assertIsNotNone(res["cur"])
        if direction > 0:
            self.assertGreater(res["cur"]["i"], 30)
        else:
            self.assertLessEqual(res["cur"]["i"], max(0, res["e1"] - 31))
        # the merged window keeps "init + earlier deltas" exact across the seam
        for side, t in (("a", ta), ("b", tb)):
            vi = VarIndex(t)
            got = res["locals"][side]
            self.assertGreater(len(got), 20)
            for seq, (fid, loc) in got.items():
                self.assertEqual(loc, json.loads(json.dumps(vi.locals_after(fid, int(seq)))), (side, seq))

    def test_traces_not_kept(self):
        d = self.tmp / "rep"
        d.mkdir()
        shutil.copyfile(SAMPLE, d / "report.fpdiff.json")
        c = self.start(d)
        n = len(DiffReport.load(SAMPLE).timeline.windows[0].pairs)
        res = self.browse(c, n + 3)
        self.assertEqual(res["errs"], [])
        self.assertTrue(res["noTraces"])
        self.assertEqual(res["e1"], res["e0"])
        self.assertIsNone(res["budget"])  # the sample embeds every step
        self.assertIn("traces not kept", res["toast"])

if __name__ == "__main__":
    unittest.main()
