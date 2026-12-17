"""Shared helpers for the test suite."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures"

if str(REPO) not in sys.path:  # allow `python tests/test_x.py`
    sys.path.insert(0, str(REPO))

from forkpoint.config import Options  # noqa: E402
from forkpoint.modes.runner import record_run, select_process  # noqa: E402
from forkpoint.tracefile.reader import read_trace  # noqa: E402


def rmtree(path) -> None:
    """Delete a temp dir even when it holds read-only files (git object
    files on Windows, which ``shutil.rmtree(..., ignore_errors=True)``
    silently leaves behind)."""
    from forkpoint.modes.gitmode import rmtree as _rmtree

    _rmtree(path)


class TempDirMixin:
    """Gives each test a fresh short temp dir in ``self.tmp`` (removed after,
    read-only files included)."""

    def setUp(self):  # noqa: D401
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="fp-t-"))
        self.addCleanup(rmtree, self.tmp)


def record_fixture(name: str, *args: str, tmp: Path, options: Options | None = None,
                   env_extra: dict | None = None, cwd: Path | None = None, label: str = "run"):
    """Record tests/fixtures/<name> with args; returns (RunResult, Trace) for
    the primary process. cwd defaults to tests/fixtures, root = tests/fixtures."""
    opts = options or Options(timeout=120)
    res = record_run([sys.executable, name, *args], opts, tmp / label,
                     cwd=cwd or FIXTURES, root=str(FIXTURES), env_extra=env_extra)
    proc = select_process(res)
    return res, read_trace(proc.path)


def pid_alive(pid: int) -> bool:
    """True if a process with this pid is still running (no side effects)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def frame_by_qual(trace, qual: str):
    """First frame whose code qual equals ``qual``."""
    for fr in trace.frames.values():
        if fr.code.qual == qual:
            return fr
    raise AssertionError(f"no frame {qual!r}; have {sorted({f.code.qual for f in trace.frames.values()})}")


def step_lines(frame) -> list[int]:
    return [s.line for s in frame.steps]


__all__ = ["REPO", "FIXTURES", "TempDirMixin", "rmtree", "record_fixture", "pid_alive", "frame_by_qual", "step_lines",
           "unittest", "Options"]
