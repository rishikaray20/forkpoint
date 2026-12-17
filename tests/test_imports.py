"""Every module of the frozen layout imports cleanly with the standard library
only, and the core never imports the optional `anthropic` SDK."""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
import unittest

from tests.support import REPO

MODULES = [
    "forkpoint", "forkpoint.__main__", "forkpoint.cli", "forkpoint.config", "forkpoint.winterm",
    "forkpoint.datatypes", "forkpoint.pipeline", "forkpoint.explain", "forkpoint.demo",
    "forkpoint.record.recorder", "forkpoint.record.settrace_rec", "forkpoint.record.fingerprint",
    "forkpoint.record.stdio_tap", "forkpoint.record.writer", "forkpoint.record.filters",
    "forkpoint.tracefile.model", "forkpoint.tracefile.reader", "forkpoint.tracefile.varindex",
    "forkpoint.align.myers", "forkpoint.align.srcmap", "forkpoint.align.regions", "forkpoint.align.aligner",
    "forkpoint.align.normalize", "forkpoint.align.classify",
    "forkpoint.cause.defuse", "forkpoint.cause.sources", "forkpoint.cause.walk",
    "forkpoint.modes.runner", "forkpoint.modes.flaky", "forkpoint.modes.gitmode",
    "forkpoint.report.model", "forkpoint.report.build", "forkpoint.report.narrate", "forkpoint.report.term",
    "forkpoint.report.html", "forkpoint.report.server",
]

VIEWER_FILES = ["viewer.html", "viewer.css", "viewer.js"]


class TestImports(unittest.TestCase):
    def test_all_modules_import(self):
        for name in MODULES:
            with self.subTest(module=name):
                importlib.import_module(name)

    def test_core_does_not_import_anthropic(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            + "".join(f"import {m};" for m in MODULES if m != "forkpoint.__main__")
            + "print('anthropic' in sys.modules)"
        )
        r = subprocess.run([sys.executable, "-c", code, str(REPO)], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "False")

    def test_viewer_assets_exist(self):
        d = REPO / "forkpoint" / "report" / "viewer"
        for f in VIEWER_FILES:
            self.assertTrue((d / f).is_file(), f)
        html = (d / "viewer.html").read_text(encoding="utf-8")
        for placeholder in ("FP_TITLE", "/*FP_CSS*/", "FP_DATA", "/*FP_JS*/"):
            self.assertIn(placeholder, html)
        self.assertEqual(html.count('id="fp-data"'), 1)

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_viewer_js_syntax(self):
        r = subprocess.run(["node", "--check", str(REPO / "forkpoint" / "report" / "viewer" / "viewer.js")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_python_m_forkpoint(self):
        r = subprocess.run([sys.executable, "-m", "forkpoint", "--version"], capture_output=True, text=True,
                           cwd=str(REPO), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("forkpoint", r.stdout)


if __name__ == "__main__":
    unittest.main()
