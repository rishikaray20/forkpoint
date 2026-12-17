"""Terminal rendering: boxed report, char diffs, ASCII subway, progress bar.
SPEC 1.1 shows the target look.

FROZEN INTERFACE: ``render``, ``subway``, ``print_report`` and ``Progress``.

``render(report, width=80, ascii=False, color=False)`` returns the complete
box as a string (lines joined by '\\n', trailing newline). It is a pure
function of its arguments (golden-tested at width 80 in both ascii and
color variants, tests/test_term.py). Box layout, top to bottom:

  ╭─ forkpoint ───╮ title line
  Run A / Run B lines: label, PASS/FAIL (the flaky verdict in the label,
            else exit==0?), exit code, seed, steps
  "Runs agree for N steps, then FORK" (or "No divergence ..." box; "Runs
            agree for N steps, then `limit` differs; later FORK" when another
            divergence is observed before the fork, narrate.first_difference,
            D49, D51)
  fork location: file:line in qual() · loop @H, iteration I   (from ei)
  kind line, e.g. "CONTROL  A → line 42 (then)    B → line 44 (else)"
            (CONTROL: detail.taken per side)
  "because  `<detail.test>` was  True (A)  vs  False (B)" from detail.cond,
            only when test != "" and both cond values are not None
  "Causal chain (newest → oldest)" + one line per ChainStep + "⟶ ORIGIN: label"
            (only when report.chains has 'fork'; > 8 links: the first 4 and
            the last 4 with "… N more steps" between; equal displays with
            different hashes show "(differs later)"; the origin label wraps)
  "Also  N more independent differences": non-downstream divergences other
            than OUTPUT/EXIT, outside the fork's region and not on the fork
            chain, nor a value written by the statement whose call contains
            the fork, one row per (kind, group); "(same origin)" when the
            chain of one of the row's own divergences (a group head, or the
            row's first divergence, walked by build_chains) ends at the fork's
            origin (the header then drops "independent"), D42 / D49 / D51
  rejoin / regions sentence; output-fork line
  subway (two lines) via ``subway()``
  Explain block, only when report.explain is not None:
            "Claude (<model>, confidence <c>)" then wrapped lines of
            summary, "Hypothesis: ...", "Fix: ..." (each elided to <= 4 lines)
  "Reproduce fail:  PYTHONHASHSEED=<seed> <cmd>" (mode 'flaky' only; <cmd> =
            runs B original_cmd or cmd, see modes/flaky.py; plus
            FORKPOINT_RUN_INDEX=<n> when the fork's origin is that variable or
            a reported source reads it; written in the user's shell syntax,
            termbox.shell_flavor: POSIX, PowerShell ``$env:NAME='v'; cmd`` or
            cmd ``set "NAME=v" && cmd``; for RANDOM / TIME / IDENTITY origins
            "not pinned by PYTHONHASHSEED: …" instead of a command, D43)
  "Report: <report_path>" + " (opened in browser)" when ``opened`` is True
            (the line is omitted when report_path is None)
  ╰───╯

Colors (only when color=True): A amber (ANSI 38;5;214), B cyan (38;5;51),
fork red (31), dim (2) for secondary text; NO escapes when color=False.
ascii=True uses winterm.ASCII_BOX and replaces '→'/'⟶'/'·'/'␠' by
'->'/'=>'/'-'/'_'. Every line is padded/truncated to exactly ``width``
columns (wide chars not expected; values are elided with '…'). Control
characters and bidi overrides in any text (program output, file names,
argv, messages) are made visible (``termbox.printable``), never written.
"""

from __future__ import annotations

from typing import Optional, TextIO

from forkpoint.config import Options
from forkpoint.report.model import DiffReport
from forkpoint.winterm import TermCaps


def render(report: DiffReport, *, width: int = 80, ascii: bool = False, color: bool = False,
           report_path: Optional[str] = None, opened: bool = False) -> str:
    """The full boxed report (see module docstring). ``opened``: the caller
    is opening report_path in a browser (pipeline.emit decides)."""
    from forkpoint.report import termbox

    return termbox.render_box(report, width, ascii, color, report_path, opened)


def subway(report: DiffReport, width: int, *, ascii: bool = False, color: bool = False) -> list[str]:
    """Two-line ASCII/Unicode subway map of the timeline segments
    (shared trunk '═' / '=', A track '━' and B track '─', exits at the end).
    Each returned line is exactly ``width`` cells (the second may be blank
    when the runs never split)."""
    from forkpoint.report import termbox

    return list(termbox.iter_subway(report, width, ascii, color))


def print_report(report: DiffReport, options: Options, *, caps: Optional[TermCaps] = None,
                 file: Optional[TextIO] = None, report_path=None, opened: bool = False) -> None:
    """Render with width = options.width or caps.width, ascii = options.ascii
    or not caps.unicode, color = caps.color and not options.no_color,
    report_path and opened passed through, and write to ``file`` (default
    sys.stdout).

    Width: options.width (at least 40) or the terminal width clamped to
    40..100. When the stream cannot encode the box (legacy code page), it is
    re-rendered in ASCII."""
    import sys

    from forkpoint import winterm

    if caps is None:
        caps = winterm.enable(ascii=options.ascii, color=False if options.no_color else None)
    out = file if file is not None else sys.stdout
    if options.width:
        width = max(40, int(options.width))
    else:
        width = min(100, max(40, int(caps.width or 80)))
    ascii = bool(options.ascii or not caps.unicode)
    color = bool(caps.color and not options.no_color)
    text = render(report, width=width, ascii=ascii, color=color, report_path=report_path, opened=opened)
    try:
        out.write(text)
    except UnicodeEncodeError:
        out.write(render(report, width=width, ascii=True, color=color, report_path=report_path, opened=opened))
    try:
        out.flush()
    except Exception:
        pass


class Progress:
    """One-line progress bar for flaky mode, redrawn with '\\r' on a TTY and
    printed once per update otherwise:
    ' runs  ■■■■■■■■■■■■□  13/30   pass 12  fail 1   → pair found, stopping'

    The bar has one cell per run (scaled down when ``total`` does not fit):
    passes '■' (green), fails '□' (red), runs that could not be recorded
    '?', pending runs '·' (dim). The bar has the same width on every line
    of a hunt (it depends on ``total`` and the width only; room for the
    counts and the pair note is reserved). ASCII fallback ('#', 'X', '?', '.', '->')
    when ``caps`` says the console cannot show Unicode or the stream cannot
    encode it. Colors only when ``caps.color`` and ``file`` is a TTY. Writes
    to ``file`` (default sys.stderr, so stdout stays clean for the report).
    On a TTY the line is redrawn in place and kept shorter than the
    terminal (no wrapping); ``finish`` ends it with a newline.
    """

    _UNI = {"pass": "■", "fail": "□", "error": "?", "todo": "·", "arrow": "→"}
    _ASC = {"pass": "#", "fail": "X", "error": "?", "todo": ".", "arrow": "->"}
    _SGR = {"pass": "32", "fail": "31;1", "error": "33", "todo": "2", "note": "2"}

    def __init__(self, total: int, *, caps: Optional[TermCaps] = None, file: Optional[TextIO] = None) -> None:
        self.total = total
        self.caps = caps
        self.file = file
        self._state = (0, 0, 0, "")
        self._printed: Optional[tuple] = None  # last state written
        self._drawn = 0  # visible length of the line on screen (TTY)
        self._finished = False

    # ------------------------------------------------------------ helpers
    def _out(self) -> TextIO:
        import sys

        return self.file if self.file is not None else sys.stderr

    def _tty(self) -> bool:
        try:
            return bool(self._out().isatty())
        except Exception:
            return False

    def _unicode(self) -> bool:
        if self.caps is not None and not self.caps.unicode:
            return False
        enc = getattr(self._out(), "encoding", None) or "ascii"
        try:
            "■□·→".encode(enc)
        except (UnicodeEncodeError, LookupError):
            return False
        return True

    def _width(self) -> int:
        if self.caps is not None and self.caps.width:
            return max(40, int(self.caps.width))
        from forkpoint import winterm

        return winterm.terminal_width()

    def line(self, done: int, passes: int, fails: int, note: str = "", *, color: bool = False,
             unicode: bool = True, width: int = 80) -> str:
        """The progress line for these counts (pure; used by update/finish
        and the tests). Its visible length is at most ``width - 1``."""
        ch = self._UNI if unicode else self._ASC
        total = max(int(self.total or 0), int(done), 1)
        done = max(0, int(done))
        passes, fails = max(0, int(passes)), max(0, int(fails))
        errors = max(0, done - passes - fails)
        counts = f"{done}/{total}".rjust(2 * len(str(total)) + 1)
        stats = f"pass {passes}  fail {fails}" + (f"  error {errors}" if errors else "")
        tail = f"  {counts}   {stats}"
        note_txt = f"   {ch['arrow']} {note}" if note else ""
        # The bar width depends only on total and width, never on the counts
        # or the note, so it stays the same on every line of a hunt: room for
        # the widest pass/fail counts and the longest note is reserved up front
        # (down to a 10-cell bar); an 'error N' field or a longer note is cut.
        widest = f"  {counts}   pass {total}  fail {total}"
        reserve = len(f"   {ch['arrow']} pair: #{total} PASS vs #{total} FAIL")
        room = width - 1 - len(" runs  ") - len(widest)
        cells = min(total, max(10, room - reserve), max(1, room))
        over = len(" runs  ") + cells + len(tail) - (width - 1)
        if over > 0:  # only an 'error N' field on a very narrow line: the bar gives way
            cells = max(1, cells - over)
        if cells >= total:
            np_, nf, ne = passes, fails, errors
        else:  # scale, keeping at least one cell for any non-zero count
            def sc(n: int) -> int:
                return 0 if n == 0 else max(1, round(n * cells / total))
            np_, nf, ne = sc(passes), sc(fails), sc(errors)
            while np_ + nf + ne > cells:
                big = max(("p", np_), ("f", nf), ("e", ne), key=lambda t: t[1])[0]
                if big == "p":
                    np_ -= 1
                elif big == "f":
                    nf -= 1
                else:
                    ne -= 1
        nt = max(0, cells - np_ - nf - ne)

        def paint(kind: str, text: str) -> str:
            if not color or not text:
                return text
            return f"\x1b[{self._SGR[kind]}m{text}\x1b[0m"

        bar = (paint("pass", ch["pass"] * np_) + paint("fail", ch["fail"] * nf)
               + paint("error", ch["error"] * ne) + paint("todo", ch["todo"] * nt))
        visible = len(" runs  ") + cells + len(tail)
        if note_txt and visible + len(note_txt) > width - 1:
            keep = width - 1 - visible
            note_txt = (note_txt[: keep - 1] + "…" if unicode else note_txt[: keep - 3] + "...") if keep > 6 else ""
        stats_txt = f"pass {paint('pass', str(passes)) if passes else passes}  " \
                    f"fail {paint('fail', str(fails)) if fails else fails}" + (f"  error {errors}" if errors else "")
        return " runs  " + bar + f"  {counts}   " + stats_txt + paint("note", note_txt)

    @staticmethod
    def _visible_len(s: str) -> int:
        import re

        return len(re.sub(r"\x1b\[[0-9;]*m", "", s))

    def _write(self, final: bool) -> None:
        out = self._out()
        tty = self._tty()
        color = bool(tty and self.caps is not None and self.caps.color)
        text = self.line(*self._state, color=color, unicode=self._unicode(), width=self._width())
        try:
            if tty:
                n = self._visible_len(text)
                pad = " " * max(0, self._drawn - n)
                out.write("\r" + text + pad + ("\n" if final else ""))
                self._drawn = 0 if final else n
            else:
                if self._printed != self._state:
                    out.write(text + "\n")
            self._printed = self._state
            out.flush()
        except Exception:
            pass

    # ------------------------------------------------------------- public
    def update(self, done: int, passes: int, fails: int, note: str = "") -> None:
        if self._finished:
            return
        self._state = (int(done), int(passes), int(fails), note or "")
        self._write(final=False)

    def finish(self, note: str = "") -> None:
        if self._finished:
            return
        d, p, f, old = self._state
        self._state = (d, p, f, note if note else old)
        self._write(final=True)
        self._finished = True
