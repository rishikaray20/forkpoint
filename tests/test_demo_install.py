"""demo.py from a non-editable install (review finding 75).

A wheel installs the examples under ``sys.prefix/share/forkpoint/examples``,
which the recorder treats as library code (nothing would be recorded). The
demo then runs from a temporary copy of the examples, removed afterwards; a
source checkout runs in place.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

from forkpoint import demo
from forkpoint.record import filters


class TestRecordableExamples(unittest.TestCase):
    def test_source_checkout_runs_in_place(self):
        self.assertFalse(demo._inside_library(demo.EXAMPLES_DIR))
        with demo._recordable(demo.EXAMPLES_DIR) as ex:
            self.assertEqual(ex, demo.EXAMPLES_DIR)

    def test_prefix_share_dir_counts_as_library(self):
        share = Path(sys.prefix) / "share" / "forkpoint" / "examples"
        if sys.platform == "win32":
            # site.getsitepackages() lists sys.prefix itself on Windows, so the
            # recorder treats all of it (share included) as library code; on
            # POSIX only lib/pythonX.Y/site-packages is, and the examples there
            # are recorded in place
            self.assertTrue(demo._inside_library(share))
        # whatever the platform, the demo copies exactly when the recorder
        # would treat the installed examples as library code
        self.assertEqual(demo._inside_library(share),
                         any(filters.CodeFilter._under(filters._canon(str(share)), d) for d in filters.library_dirs()))
        self.assertTrue(demo._inside_library(Path(sys.prefix) / "Lib" / "site-packages" / "x"))

    def test_installed_examples_are_copied(self):
        lib = filters._canon(str(demo.EXAMPLES_DIR.parent))
        with mock.patch.object(filters, "library_dirs", return_value=[lib]):
            self.assertTrue(demo._inside_library(demo.EXAMPLES_DIR))
            with demo._recordable(demo.EXAMPLES_DIR) as ex:
                self.assertNotEqual(ex, demo.EXAMPLES_DIR)
                self.assertTrue((ex / "dedupe" / "run_report.py").is_file())
                self.assertTrue((ex / "regression" / "make_repo.py").is_file())
                self.assertFalse(filters.CodeFilter._under(filters._canon(str(ex)), lib))
                copy = ex
            self.assertFalse(copy.exists())

    def test_main_uses_the_copy(self):
        seen = {}

        def fake(ex, options):
            seen["ex"] = ex
            return 0

        lib = filters._canon(str(demo.EXAMPLES_DIR.parent))
        with mock.patch.object(filters, "library_dirs", return_value=[lib]), \
                mock.patch.dict(demo._RUNNERS, {"invoice": fake}):
            import tempfile

            from forkpoint.config import Options

            out = tempfile.mkdtemp(prefix="fp-t-")
            try:
                self.assertEqual(demo.main("invoice", Options(quiet=True, out=out)), 0)
            finally:
                from tests.support import rmtree
                rmtree(out)
        self.assertNotEqual(seen["ex"], demo.EXAMPLES_DIR)
        self.assertFalse(seen["ex"].exists())


if __name__ == "__main__":
    unittest.main()
