"""pipeline.py glue: graceful degradation, explain pass-through, RunInfo."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from forkpoint import explain, pipeline
from forkpoint.config import Options
from forkpoint.datatypes import Divergence, DivergenceKind, Loc
from forkpoint.report.model import DiffReport, Summary
from forkpoint.tracefile.reader import load_records
from tests.support import TempDirMixin


def report_with_fork() -> DiffReport:
    r = DiffReport(mode="run", created="2026-12-17T00:00:00+00:00")
    d = Divergence(0, DivergenceKind.CONTROL, Loc(5, 1, "m.py", 7), Loc(5, 1, "m.py", 9))
    r.divergences = [d]
    r.summary = Summary(fork=d.ref())
    return r


class TestDegrade(TempDirMixin, unittest.TestCase):
    def test_fallback_verdict(self):
        self.assertEqual(pipeline.fallback_verdict(DiffReport()), "No divergence.")
        self.assertEqual(pipeline.fallback_verdict(report_with_fork()),
                         "1 divergence(s); first fork: CONTROL at m.py:7.")

    def test_emit_writes_json_and_html(self):
        r = report_with_fork()
        r.summary.verdict = "V"
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch("webbrowser.open") as wb:
            code = pipeline.emit(r, Options(no_open=True), self.tmp / "out")
        self.assertEqual(code, 1)
        self.assertTrue((self.tmp / "out" / "report.fpdiff.json").is_file())
        self.assertTrue((self.tmp / "out" / "report.html").is_file())
        self.assertIn("report.html", buf.getvalue())
        wb.assert_not_called()

    def test_maybe_explain_passes_redact_and_model(self):
        r = DiffReport()
        with mock.patch.object(explain, "explain_report", return_value={"model": "m"}) as m:
            pipeline.maybe_explain(r, Options(explain=True, redact=True, model="x-model"))
        m.assert_called_once_with(r, model="x-model", redact=True)
        self.assertEqual(r.explain, {"model": "m"})


class TestRunInfo(unittest.TestCase):
    def test_original_cmd_only_when_rewritten(self):
        t = load_records([{"k": "hdr", "fp": 1, "argv": ["m.py"]}])
        res = mock.Mock(cmd=["C:/Python314/python.exe", "m.py"], original_cmd=["python", "m.py"], exit_code=0,
                        seed=None, cwd=Path("."), processes=[], timed_out=False, duration=0.5)
        info = pipeline.run_info_from(res, None, t, "A")
        self.assertEqual(info.original_cmd, ["python", "m.py"])
        self.assertEqual(info.to_json()["original_cmd"], ["python", "m.py"])
        res.original_cmd = list(res.cmd)
        self.assertIsNone(pipeline.run_info_from(res, None, t, "A").original_cmd)


class TestExplainSchema(unittest.TestCase):
    def test_no_type_arrays(self):
        def walk(node):
            if isinstance(node, dict):
                self.assertNotIsInstance(node.get("type"), list, json.dumps(node))
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(explain.RESULT_SCHEMA)


if __name__ == "__main__":
    unittest.main()
