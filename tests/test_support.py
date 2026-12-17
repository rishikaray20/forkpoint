"""tests/support.py (review finding 65): the per-test temp dir is removed even
when it holds read-only files (git object files on Windows), instead of being
left behind silently by ``shutil.rmtree(..., ignore_errors=True)``."""

from __future__ import annotations

import os
import stat
import unittest

from tests.support import TempDirMixin, rmtree


class _Probe(TempDirMixin, unittest.TestCase):
    made: list = []

    def test_make_read_only_tree(self):
        d = self.tmp / "bare.git" / "objects" / "07"
        d.mkdir(parents=True)
        f = d / "abc"
        f.write_text("x", encoding="utf-8")
        os.chmod(f, stat.S_IREAD)
        os.chmod(d, stat.S_IREAD | stat.S_IEXEC) if os.name != "nt" else None
        type(self).made.append(self.tmp)


class TestTempDirCleanup(unittest.TestCase):
    def test_read_only_files_are_removed(self):
        _Probe.made.clear()
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(_Probe).run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(len(_Probe.made), 1)
        self.assertFalse(_Probe.made[0].exists(), f"{_Probe.made[0]} was left behind")

    def test_rmtree_of_missing_dir_is_quiet(self):
        import tempfile
        from pathlib import Path

        p = Path(tempfile.mkdtemp(prefix="fp-t-"))
        rmtree(p)
        rmtree(p)
        self.assertFalse(p.exists())


def load_tests(loader, tests, pattern):  # _Probe runs only through TestTempDirCleanup
    return loader.loadTestsFromTestCase(TestTempDirCleanup)


if __name__ == "__main__":
    unittest.main()
