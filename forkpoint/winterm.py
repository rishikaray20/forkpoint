"""Console setup: UTF-8 output, Windows VT (ANSI) mode, NO_COLOR, ASCII fallback.

Usage::

    caps = winterm.enable(ascii=opts.ascii, color=not opts.no_color)
    if caps.color: ...           # emit ANSI escapes
    box = caps.box               # box-drawing character set (unicode or ascii)

`enable()` is idempotent and never raises.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
STD_OUTPUT_HANDLE = -11


@dataclass(frozen=True)
class BoxChars:
    """Characters used for boxed terminal output."""

    tl: str
    tr: str
    bl: str
    br: str
    h: str
    v: str
    hh: str  # heavy horizontal (divergent track)
    dh: str  # double horizontal (shared trunk)
    filled: str
    empty: str
    arrow: str


UNICODE_BOX = BoxChars("╭", "╮", "╰", "╯", "─", "│", "━", "═", "■", "□", "→")
ASCII_BOX = BoxChars("+", "+", "+", "+", "-", "|", "=", "=", "#", ".", "->")


@dataclass(frozen=True)
class TermCaps:
    """What the current stdout can render."""

    color: bool
    unicode: bool
    vt: bool
    width: int

    @property
    def box(self) -> BoxChars:
        return UNICODE_BOX if self.unicode else ASCII_BOX


_CACHED: TermCaps | None = None


def _enable_vt() -> bool:
    """Enable ANSI escape processing on a Windows console. True on success
    (or when not on Windows)."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not h or h == wintypes.HANDLE(-1).value:
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            return False  # not a console (redirected) -> escapes not interpreted
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(h, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def _reconfigure_utf8() -> bool:
    ok = True
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            ok = False
    return ok


def utf8_streams() -> bool:
    """Reconfigure stdout/stderr to UTF-8 (errors="replace"), as ``enable``
    does; for machine-readable output (--json) written to a pipe or file."""
    return _reconfigure_utf8()


def is_console(stream) -> bool:
    """True when ``stream`` (a file object) is a Windows console (a real
    console handle: GetConsoleMode succeeds; NUL is not one). Always False
    off Windows and for closed / redirected streams."""
    if os.name != "nt" or stream is None:
        return False
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        h = msvcrt.get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        return bool(ctypes.WinDLL("kernel32", use_last_error=True).GetConsoleMode(h, ctypes.byref(mode)))
    except Exception:
        return False


def _isatty() -> bool:
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except Exception:
        return False


def terminal_width(default: int = 80) -> int:
    try:
        import shutil

        return max(40, shutil.get_terminal_size((default, 24)).columns)
    except Exception:
        return default


def enable(*, ascii: bool = False, color: bool | None = None, force: bool = False) -> TermCaps:
    """Prepare the console and return its capabilities.

    - Reconfigures stdout/stderr to UTF-8 with errors="replace".
    - On Windows enables VT processing via SetConsoleMode; if that fails while
      stdout is a TTY, falls back to ASCII box characters and no color.
    - Honours NO_COLOR (any non-empty value disables color) and FORCE_COLOR.
    - ``color=None`` means auto: color only when stdout is a TTY.
    """
    global _CACHED
    if _CACHED is not None and not force and not ascii and color is None:
        return _CACHED
    utf8 = _reconfigure_utf8()
    tty = _isatty()
    vt = _enable_vt() if tty else False
    requested = color
    if color is None:
        color = tty and vt
    if os.environ.get("NO_COLOR"):
        color = False
    elif os.environ.get("FORCE_COLOR") and requested is not False:  # --no-color still wins
        color = True
    use_unicode = utf8 and not ascii
    if os.name == "nt" and tty and not vt:
        use_unicode = False
        color = False
    caps = TermCaps(color=bool(color), unicode=use_unicode, vt=vt, width=terminal_width())
    if not ascii:
        _CACHED = caps
    return caps


def status() -> dict:
    """Diagnostic snapshot used by `forkpoint doctor`."""
    return {
        "stdout_encoding": getattr(sys.stdout, "encoding", None),
        "isatty": _isatty(),
        "vt": _enable_vt() if _isatty() else None,
        "no_color": bool(os.environ.get("NO_COLOR")),
        "width": terminal_width(),
    }
