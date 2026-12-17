"""Layout engine of the boxed terminal report.

``report.term.render`` / ``subway`` are thin wrappers around this module, so
the public module stays small. Everything here is a pure function of the
report and of (width, ascii, color): no environment, no terminal queries.
The only exception is the flaky "Reproduce fail" command, which is quoted
the way the current OS shell expects (modes/flaky.py).

Building blocks:
  * ``Pen`` holds width/ascii/color and turns styled spans into text:
    ASCII translation happens when a span is added (so widths are measured
    on what is printed), ANSI escapes only when the line is emitted.
  * ``Line`` is a list of (text, style) spans that can be fitted (elided
    with '…' and padded) to an exact cell width.
  * ``sections(report, pen)`` yields the box content top to bottom;
    ``subway_lines(report, pen, width)`` draws the two-line map.
"""

from __future__ import annotations

import math
import os
import re
import shlex
import subprocess
import textwrap
import unicodedata
from typing import Iterable, Optional

from forkpoint.datatypes import Divergence, DivergenceKind
from forkpoint.report import phrases as P
from forkpoint.report.model import DiffReport
from forkpoint.tracefile.model import enc_identical

_K = DivergenceKind

#: SGR parameters per style name (A amber, B cyan, fork red, dim)
STYLES = {
    "a": "38;5;214",
    "b": "38;5;51",
    "a_bold": "1;38;5;214",
    "b_bold": "1;38;5;51",
    "a_mark": "7;38;5;214",
    "b_mark": "7;38;5;51",
    "fork": "31",
    "fork_bold": "1;31",
    "dim": "2",
    "bold": "1",
}

#: ASCII replacements for every non-ASCII character the report itself uses
ASCII_MAP = {
    "→": "->", "←": "<-", "⟶": "=>", "·": "-", "…": "...", "␠": "_", "␣": "_", "␉": "\\t", "␤": "\\n", "␍": "\\r",
    "═": "=", "━": "-", "─": "-", "╦": "+", "╗": "+", "╚": "\\", "╝": "/", "┄": ".",
    "╭": "+", "╮": "+", "╰": "+", "╯": "+", "│": "|", "▲": "^", "×": "x",
}

#: control pictures (U+2400 block) used for C0 controls and DEL; ASCII mode
#: prints them in caret notation (cat -v): ␛ -> ^[, ␇ -> ^G, ␡ -> ^?
for _c in range(0x20):
    ASCII_MAP.setdefault(chr(0x2400 + _c), "^" + chr(0x40 + _c))
ASCII_MAP.setdefault("\u2421", "^?")
del _c

#: invisible characters that reorder or hide text (bidi embeddings/overrides/
#: isolates/marks, line/paragraph separators): shown as <U+XXXX>
_HIDDEN = frozenset([0x061C, 0x200E, 0x200F, 0x2028, 0x2029, *range(0x202A, 0x202F), *range(0x2066, 0x206A)])
_VISIBLE_WS = {"\t": "␉", "\n": "␤", "\r": "␍"}


def printable(s: str) -> str:
    """``s`` with every character a terminal would interpret made visible:
    C0 controls and DEL as control pictures (ESC -> '␛', BEL -> '␇'; tab,
    newline, CR as '␉' '␤' '␍'), C1 controls and bidi / line-separator
    characters as ``<U+XXXX>``. Text from the program under test (output,
    exception messages, file names, argv) reaches the box through here, so
    it can neither run escape sequences (clear screen, set the window title,
    OSC 8 links) nor reorder or break the box. Idempotent."""
    if s.isprintable() and s.isascii():
        return s
    out = []
    for c in s:
        o = ord(c)
        if o < 0x20:
            out.append(_VISIBLE_WS.get(c) or chr(0x2400 + o))
        elif o == 0x7F:
            out.append("\u2421")
        elif 0x80 <= o < 0xA0 or o in _HIDDEN:
            out.append(f"<U+{o:04X}>")
        else:
            out.append(c)
    return "".join(out)


CHAIN_MAX = 8
ALSO_MAX = 3
VARS_MAX = 4
EXPLAIN_LINES = 4


def cells(s: str) -> int:
    """Terminal cell width of ``s`` (wide East Asian chars count 2,
    combining marks 0)."""
    n = 0
    for c in s:
        if unicodedata.combining(c):
            continue
        n += 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
    return n


class Pen:
    """Rendering parameters plus the helpers that depend on them."""

    def __init__(self, width: int, ascii: bool, color: bool) -> None:
        self.width = width
        self.ascii = ascii
        self.color = color
        self.ell = self.tr("…")

    def tr(self, s: str) -> str:
        s = printable(s)
        if not self.ascii:
            return s
        out = []
        for c in s:
            if c < "\x80":
                out.append(c)
            else:
                out.append(ASCII_MAP.get(c, "?"))
        return "".join(out)

    def paint(self, text: str, style: Optional[str]) -> str:
        if not self.color or not style or not text:
            return text
        return f"\x1b[{STYLES[style]}m{text}\x1b[0m"

    def elide(self, s: str, n: int) -> str:
        """``s`` (already translated) cut to at most ``n`` cells with an
        ellipsis at the end."""
        s = self.tr(s)
        if cells(s) <= n:
            return s
        e = cells(self.ell)
        if n <= e:
            return self.ell[:max(0, n)]
        out, w = [], 0
        for c in s:
            cw = cells(c)
            if w + cw > n - e:
                break
            out.append(c)
            w += cw
        return "".join(out) + self.ell

    def elide_left(self, s: str, n: int) -> str:
        """Keep the END of ``s`` (paths): '…\\out\\report.html'."""
        s = self.tr(s)
        if cells(s) <= n:
            return s
        e = cells(self.ell)
        out, w = [], 0
        for c in reversed(s):
            cw = cells(c)
            if w + cw > n - e:
                break
            out.append(c)
            w += cw
        return self.ell + "".join(reversed(out))


class Line:
    """A sequence of styled spans."""

    def __init__(self, pen: Pen, *spans: tuple) -> None:
        self.pen = pen
        self.spans: list[tuple[str, Optional[str]]] = []
        for sp in spans:
            self.add(*sp)

    def add(self, text: str, style: Optional[str] = None) -> "Line":
        if text:
            self.spans.append((self.pen.tr(text), style))
        return self

    def raw(self, text: str, style: Optional[str] = None) -> "Line":
        """Add already-translated text (control characters are still made
        visible, see ``printable``)."""
        if text:
            self.spans.append((self.pen.tr(text), style))
        return self

    @property
    def width(self) -> int:
        return sum(cells(t) for t, _ in self.spans)

    def is_blank(self) -> bool:
        return not "".join(t for t, _ in self.spans).strip()

    def fit(self, n: int) -> str:
        """Exactly ``n`` cells: elided with '…' when too long, padded with
        spaces when short; escapes added when the pen has color."""
        pen = self.pen
        spans = self.spans
        if self.width > n:
            e = cells(pen.ell)
            budget = max(0, n - e)
            cut: list[tuple[str, Optional[str]]] = []
            w = 0
            for text, style in spans:
                take = []
                for c in text:
                    cw = cells(c)
                    if w + cw > budget:
                        break
                    take.append(c)
                    w += cw
                if take:
                    cut.append(("".join(take), style))
                if len(take) < len(text):
                    break
            last_style = cut[-1][1] if cut else None
            if last_style and last_style.endswith("_mark"):
                last_style = last_style[0]
            cut.append((pen.ell[: n - w] if n - w < e else pen.ell, last_style))
            spans = cut
        out = "".join(pen.paint(t, s) for t, s in spans)
        pad = n - sum(cells(t) for t, _ in spans)
        return out + " " * max(0, pad)


# =========================================================================
# helpers
# =========================================================================
def _wrap(pen: Pen, text: str, width: int, indent: str = "", style: Optional[str] = None,
          max_lines: Optional[int] = None, first: Optional[Line] = None) -> list[Line]:
    """Word-wrapped lines; ``first`` (a Line prefix) is put before the first
    line, continuation lines get ``indent``."""
    text = pen.tr(" ".join(str(text).split()))
    lead = first.width if first is not None else len(indent)
    avail = max(10, width - lead)
    parts = textwrap.wrap(text, avail, break_long_words=True, break_on_hyphens=False) or [""]
    if max_lines is not None and len(parts) > max_lines:
        parts = parts[:max_lines]
        last = pen.elide(parts[-1], max(1, avail - cells(pen.ell)))
        parts[-1] = last if last.endswith(pen.ell) else last + pen.ell
    lines = []
    for i, part in enumerate(parts):
        if i == 0 and first is not None:
            ln = first
        else:
            ln = Line(pen).add(indent)
        lines.append(ln.raw(part, style))
    return lines


def _val(enc, pen: Pen, n: int) -> str:
    from forkpoint.report.narrate import show_value

    if enc is None:
        return pen.elide("(unset)", n)
    return pen.elide(show_value(enc), n)


def looks_alike(a: str, b: str) -> bool:
    """Two different strings a terminal shows the same way: equal after NFC
    normalization once invisible format characters (zero-width space / joiner,
    BOM, soft hyphen: category Cf) are dropped (``'josé'`` precomposed vs
    ``'jose\\u0301'`` decomposed)."""
    def look(x: str) -> str:
        return unicodedata.normalize("NFC", "".join(c for c in x if unicodedata.category(c) != "Cf"))

    return a != b and look(a) == look(b)


def spell_invisible(s: str) -> str:
    """``s`` with combining marks and invisible format characters written as
    ``\\uXXXX`` escapes, so two strings that only differ in them (NFC vs
    NFD, a zero-width space) look different (D49)."""
    return "".join(f"\\u{ord(c):04x}" if unicodedata.combining(c) or unicodedata.category(c) == "Cf" else c
                   for c in s)


def _vals(a, b, pen: Pen, n: int) -> tuple:
    """Both values cut to ``n`` cells. When neither fits and they share a
    long prefix (lists of records, dicts), both are shown from a little
    before their first difference, so the elided text still shows it:
    ``…'region': 'EU', …`` vs ``…'region': 'EU␠', …``."""
    from forkpoint.report.narrate import show_value

    if a is None or b is None:
        return _val(a, pen, n), _val(b, pen, n)
    sa, sb = pen.tr(show_value(a)), pen.tr(show_value(b))
    if sa != sb and looks_alike(sa, sb):
        sa, sb = spell_invisible(sa), spell_invisible(sb)
    if sa == sb and not enc_identical(a, b):
        # displays are cut at --repr-len: the difference lies past the shown text
        return pen.elide(sa, n), pen.elide("(differs later)", n)
    if cells(sa) <= n and cells(sb) <= n:
        return sa, sb
    m = min(len(sa), len(sb))
    k = 0
    while k < m and sa[k] == sb[k]:
        k += 1
    if k >= m or k < max(4, n // 2):
        return pen.elide(sa, n), pen.elide(sb, n)
    start = max(1, k - max(3, n // 3))
    return pen.elide(pen.ell + sa[start:], n), pen.elide(pen.ell + sb[start:], n)


def _side_style(side: str) -> str:
    return "a" if side in ("a", "A") else "b"


def _exit_text(run) -> str:
    if run is None:
        return "exit ?"
    if run.timed_out:
        return "timed out"
    return f"exit {run.exit}" if run.exit is not None else "exit ?"


def _status(run) -> tuple:
    if run.timed_out:
        return "TIMEOUT", "fork_bold"
    if run.exit is None:
        return "?", "dim"
    return ("PASS", "bold") if run.exit == 0 else ("FAIL", "fork_bold")


def headline_fork(report: DiffReport) -> Optional[Divergence]:
    if not report.divergences:
        return None
    return report.fork or report.divergences[0]


# =========================================================================
# sections
# =========================================================================
def run_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    runs = [("A", report.runs.get("A")), ("B", report.runs.get("B"))]
    runs = [(k, r) for k, r in runs if r is not None]
    seeds = {r.seed for _, r in runs}
    show_seed = any(s is not None for s in seeds) and (report.mode == "flaky" or len(seeds) > 1)
    cols = []
    for key, r in runs:
        label = (r.label or "").strip()
        status, sstyle = _status(r)
        for word in ("PASS", "FAIL"):
            if label.endswith(" " + word):
                label = label[: -len(word) - 1]
                if not r.timed_out:
                    # flaky labels carry the run's verdict, which may come from
                    # --fail-if-output / --pass-if-output rather than the exit code
                    status, sstyle = (word, "bold") if word == "PASS" else (word, "fork_bold")
        if label in ("A", "B"):
            label = ""
        flags = []
        if r.truncated:
            flags.append("truncated")
        if not r.complete and not r.truncated:
            flags.append("incomplete")
        cols.append({
            "tag": f"Run {key}", "label": label, "status": (status, sstyle), "exit": _exit_text(r),
            "seed": (f"seed {r.seed}" if r.seed is not None else "seed -") if show_seed else "",
            "steps": P.plural(r.steps, "step"), "flags": " ".join(flags),
            "cmd": P.cmd_text(r.original_cmd or r.cmd), "key": key,
        })
    wid = {k: max((cells(pen.tr(c[k])) for c in cols), default=0)
           for k in ("label", "exit", "seed", "steps")}
    wid["status"] = max((len(c["status"][0]) for c in cols), default=0)
    lines = []
    for c in cols:
        st = _side_style(c["key"])
        ln = Line(pen).add(c["tag"], st + "_bold").add("  ")
        if wid["label"]:
            ln.add(c["label"].ljust(wid["label"]), "dim").add("  ")
        ln.add(c["status"][0], c["status"][1]).add(" " * (wid["status"] - len(c["status"][0]) + 2))
        ln.add(c["exit"].ljust(wid["exit"])).add("   ")
        if wid["seed"]:
            ln.add(c["seed"].ljust(wid["seed"])).add("   ")
        ln.add(c["steps"].rjust(wid["steps"]))
        if c["flags"]:
            ln.add("  ").add(c["flags"], "fork")
        if c["cmd"]:
            room = iw - ln.width - 3
            if room >= 8:
                other = next((o["cmd"] for o in cols if o is not c), "")
                ln.add("   ").raw(_fit_cmd(pen, pen.tr(c["cmd"]), pen.tr(other), room), "dim")
        lines.append(ln)
    return lines


def _fit_cmd(pen: Pen, cmd: str, other: str, room: int) -> str:
    """The command cut to ``room`` cells. When it does not fit and the two
    commands differ past what an end cut would keep, the middle of the shared
    part is elided instead, so the differing argument stays visible:
    ``python prog.py …"qty":0}]'`` vs ``python prog.py …"qty":5}]' x``."""
    if cells(cmd) <= room or not other or cmd == other or room < 24:
        return pen.elide(cmd, room)
    k = 0
    while k < min(len(cmd), len(other)) and cmd[k] == other[k]:
        k += 1
    if k <= room - 8:  # an end cut keeps the difference (and a little of it)
        return pen.elide(cmd, room)
    words = cmd.split(" ")
    head = " ".join(words[:2]) if len(words) > 2 else ""  # program + script
    if cells(head) > room // 2 or k <= len(head):
        head = ""
    lead = (head + " " if head else "") + pen.ell
    start = max(len(head) + 1 if head else 0, k - 8)
    return lead + pen.elide(cmd[start:], room - cells(lead))


def _arm(pen: Pen, loc, taken, branch_seq=None) -> str:
    word = P.taken_word(taken)
    if loc is None or loc.seq is None or (branch_seq is not None and loc.seq == branch_seq):
        # no Loc, or the side's Loc is the branch step itself: it ran nothing more in the frame
        f = P.func(loc.qual) if loc is not None else ""
        return (f"{word}, " if word else "") + f"leaves {f or 'the frame'}"
    return f"line {loc.line}" + (f" ({word})" if word else "")


def fork_lines(report: DiffReport, fork: Divergence, pen: Pen, iw: int) -> list[Line]:
    """Headline + location + kind line (+ because / vars)."""
    arrow = "→"
    from forkpoint.report.narrate import first_difference

    n = report.summary.identical_prefix
    head = Line(pen)
    early = first_difference(report, fork) if fork.kind is not _K.OUTPUT else None
    pre: list = []
    if early:
        first = f"Runs agree for {P.plural(n, 'step')}, then {early};" if n else \
            f"{early[0].upper()}{early[1:]} from the very first step;"
        if cells(first) + len(" later FORK") <= iw:
            head.add(first + " later ").add("FORK", "fork_bold")
        else:  # narrow box: keep FORK visible on a line of its own
            pre = [Line(pen).raw(pen.elide(first, iw))]
            head.add("later ").add("FORK", "fork_bold")
    elif n:
        head.add(f"Runs agree for {P.plural(n, 'step')}, then ").add("FORK", "fork_bold")
    else:
        head.add("Runs differ from the very first step: ").add("FORK", "fork_bold")
    lines = pre + [head]
    det = fork.detail or {}
    kind = fork.kind
    if kind not in (_K.OUTPUT, _K.EXIT):
        file, line, bline = P.fork_line(fork)
        loc = P.present_loc(fork)
        ln = Line(pen).add("  ").add(f"{file}:{line}", "bold")
        if bline:
            ln.add(f" (B: line {bline})", "dim")
        if kind is _K.CONTROL and det.get("branch_side") in ("a", "b"):
            # git mode: the branch statement exists in that revision only
            ln.add(f" ({det['branch_side'].upper()} only)", "dim")
        inf = P.in_func(loc)
        if inf:
            ln.add(f"  {inf}")
        lp = P.innermost_loop(loc.ei if loc is not None else "")
        if lp is not None:
            ln.add(f"  · loop @{lp[0]}, iteration {lp[1]}", "dim")
        lines.append(ln)
    title = P.KIND_TITLES.get(kind.value, kind.value)
    kl = Line(pen).add("  ").add(title, "fork_bold").add("  ")
    if kind is _K.CONTROL:
        tk = det.get("taken") or {}
        bs = det.get("branch_seq") or {}
        arm_a = f"A {arrow} {_arm(pen, fork.a, tk.get('a'), bs.get('a'))}"
        arm_b = f"B {arrow} {_arm(pen, fork.b, tk.get('b'), bs.get('b'))}"
        indent = kl.width
        kl.add(arm_a, "a")
        if kl.width + 4 + cells(pen.tr(arm_b)) <= iw:
            kl.add("    ").add(arm_b, "b")
            lines.append(kl)
        else:  # narrow: B's arm under A's
            lines.extend([kl, Line(pen).add(" " * indent).add(arm_b, "b")])
        test = det.get("test") or ""
        cond = det.get("cond") or {}
        ca, cb = cond.get("a"), cond.get("b")
        test_b = det.get("test_b") or ""
        if test and test_b and ca is not None and cb is not None and ca != cb:
            # git mode: the condition itself was edited; each side's own text with its value
            room = iw - 2 - len("because  ``") - len(f" was  {ca} (A)")
            w = max(cells(pen.tr(test)), cells(pen.tr(test_b)))
            for i, (key, txt, val) in enumerate((("A", test, ca), ("B", test_b, cb))):
                shown = pen.elide(txt, max(8, room))
                pad = " " * max(0, min(w, max(8, room)) - cells(shown))
                bl = Line(pen).add("  because  " if i == 0 else " " * len("  because  "))
                bl.add("`" + shown + "`", "bold").add(pad + " was  ").add(f"{val} ({key})", _side_style(key))
                lines.append(bl)
        elif test and ca is not None and cb is not None and ca != cb:
            tail = f" was  {ca} (A)  vs  {cb} (B)"
            room = iw - 2 - len("because  ``") - cells(pen.tr(tail))
            bl = Line(pen).add("  because  ").add("`" + pen.elide(test, max(8, room)) + "`", "bold")
            bl.add(" was  ").add(f"{ca} (A)", "a").add("  vs  ").add(f"{cb} (B)", "b")
            lines.append(bl)
        vars_ = list(fork.vars or [])
        if not (len(vars_) == 1 and test.strip() == vars_[0].name):
            lines.extend(var_lines(vars_, pen, iw, indent="    "))
    elif kind is _K.VALUE:
        where = det.get("where")
        loc = P.present_loc(fork)
        f = P.func(loc.qual) if loc is not None else ""
        what = {"return": f"return value of {f or 'a function'}",
                "yield": f"value yielded by {f or 'a generator'}",
                "args": "arguments of the call"}.get(where)
        vars_ = list(fork.vars or [])
        if what is None and len(vars_) == 1:
            v = vars_[0]
            name = v.path or v.name
            kl.add(f"`{name}`", "bold").add("  ")
            room = max(8, (iw - kl.width - len("  vs  ")) // 2)
            va, vb = _vals(v.a, v.b, pen, room)
            kl.raw(va, "a").add("  vs  ").raw(vb, "b")
            lines.append(kl)
        else:
            if what:
                kl.add(what)
            lines.append(kl)
            lines.extend(var_lines(vars_, pen, iw, indent="    "))
    elif kind in (_K.EXTRA_CALL, _K.MISSING_CALL):
        who, other = ("B", "A") if kind is _K.EXTRA_CALL else ("A", "B")
        callee = P.func(det.get("qual", "")) or "a function"
        kl.add(f"{who} calls {callee}", _side_style(who))
        steps = det.get("steps")
        never = f"{other} calls it at another point" if P.calls_elsewhere(report, fork) else f"{other} never calls it"
        extra = f"  ({P.plural(steps, 'step')}; {never})" if steps else f"  ({never})"
        _opt(kl, extra, iw)
        lines.append(kl)
    elif kind is _K.EXTRA_ITERATION:
        who = P.side_name(fork.side)
        cnt = det.get("count")
        hv = det.get("header_value")
        if cnt and cnt > 1:
            kl.add(f"{who} runs the loop {P.plural(cnt, 'time')}", _side_style(who))
            _opt(kl, f"  ({'B' if who == 'A' else 'A'} skips it)", iw)
        else:
            kl.add(f"{who} runs iteration {det.get('index', '?')}" + (f" ({hv})" if hv else ""), _side_style(who))
            other = 'B' if who == 'A' else 'A'
            _opt(kl, f"  ({other} visits the items in another order)" if P.iteration_reordered(report, fork)
                 else f"  ({other} does not)", iw)
        lines.append(kl)
    elif kind is _K.EXCEPTION:
        xa, xb = det.get("a"), det.get("b")
        if xa and xb:
            lines.append(kl)
            for key, info in (("A", xa), ("B", xb)):
                lines.append(Line(pen).add(f"    {key}  ").raw(pen.elide(P.exc_text(info), iw - 7), _side_style(key)))
            if xa.get("type") == xb.get("type") and xa.get("msg") == xb.get("msg"):
                lines.extend(_wrap(pen, _both_raise(det), iw, "    ", "dim", first=Line(pen).add("    ")))
        else:
            who, info = ("A", xa) if xa else ("B", xb)
            kl.add(f"{who} raises ", _side_style(who))
            kl.raw(pen.elide(P.exc_text(info), max(10, iw - kl.width)), _side_style(who) + "_bold")
            lines.append(kl)
            txt = P.exc_fate(det, "a" if who == "A" else "b")
            skipped = det.get("skipped") or {}
            sk = skipped.get("a" if who == "A" else "b") or 0
            other = "B" if who == "A" else "A"
            osk = skipped.get("b" if who == "A" else "a") or 0
            if osk:
                txt += f", skipping {P.plural(osk, 'step')} that {other} runs"
            elif sk:
                txt += f", skipping {P.plural(sk, 'step')}"
            lines.extend(_wrap(pen, txt, iw, "    ", "dim", first=Line(pen).add("    ")))
    elif kind is _K.EXIT:
        from forkpoint.report.narrate import _exit_word

        kl.add(f"A {_exit_word(det, 'a')}", "a").add("  vs  ").add(f"B {_exit_word(det, 'b')}", "b")
        lines.append(kl)
    elif kind is _K.OUTPUT:
        kl.add(f"{det.get('stream', 'stdout')} line {det.get('line')}, col {det.get('col')}")
        lines.append(kl)
    return lines


def _opt(ln: Line, text: str, iw: int, style: str = "dim") -> Line:
    """Append optional (dim) text only when it fits the line."""
    if ln.width + cells(ln.pen.tr(text)) <= iw:
        ln.add(text, style)
    return ln


def var_lines(vars_, pen: Pen, iw: int, indent: str) -> list[Line]:
    vars_ = list(vars_ or [])
    if not vars_:
        return []
    shown = vars_[:VARS_MAX]
    names = [pen.tr(v.path or v.name) for v in shown]
    nw = min(max(cells(n) for n in names), max(6, iw // 4))
    out = []
    for v, name in zip(shown, names):
        ln = Line(pen).add(indent).raw(pen.elide(name, nw).ljust(nw), "bold").add("  ")
        room = max(8, (iw - ln.width - len("  vs  ")) // 2)
        va, vb = _vals(v.a, v.b, pen, room)
        ln.raw(va, "a").add("  vs  ").raw(vb, "b")
        out.append(ln)
    if len(vars_) > VARS_MAX:
        out.append(Line(pen).add(indent).add(f"… {P.plural(len(vars_) - VARS_MAX, 'more variable')}", "dim"))
    return out


def _fit_loc(pen: Pen, loc: str, n: int) -> str:
    """``dir/sub/file.py:21`` in at most ``n`` cells, padded: the directory
    part is shortened first (``…/file.py:21``), then the start of the file
    name; the line number always stays (D49)."""
    loc = pen.tr(loc)
    if cells(loc) <= n:
        return loc + " " * (n - cells(loc))
    path, sep, line = loc.rpartition(":")
    if not sep or not line.isdigit():
        path, line = loc, ""
    base = path.replace("\\", "/").rsplit("/", 1)[-1]
    tail = f"{base}:{line}" if line else base
    short = pen.ell + "/" + tail
    out = short if cells(short) <= n else pen.elide_left(tail, n)
    return out + " " * max(0, n - cells(out))


def _b_where(file, line, b_file, b_line) -> str:
    """'B: line 14' / 'B: other.py:14' when B's statement is elsewhere
    (git mode: lines moved by the change), else ''."""
    if b_file and b_file != file:
        return f"B: {b_file}:{b_line if b_line else line}"
    if b_line and b_line != line:
        return f"B: line {b_line}"
    return ""


def chain_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    chain = report.chains.get("fork") if report.chains else None
    if chain is None or (not chain.steps and chain.origin is None):
        return []
    lines = [Line(pen).add("Causal chain ", "bold").add("(newest → oldest)", "dim")]
    steps = list(chain.steps)
    # a long chain keeps both ends: the fork side and the links next to the origin
    if len(steps) > CHAIN_MAX:
        head = CHAIN_MAX // 2
        shown = steps[:head] + [None] + steps[len(steps) - (CHAIN_MAX - head):]
    else:
        shown = steps
    locs = [f"{s.file}:{s.line}" if s is not None else "" for s in shown]
    cap = max(12, iw // 3)
    lw = max((cells(_fit_loc(pen, x, cap).rstrip()) for x in locs), default=0)
    for s, loc in zip(shown, locs):
        if s is None:
            lines.append(Line(pen).add(f"  … {P.plural(len(steps) - CHAIN_MAX, 'more step')}", "dim"))
            continue
        ln = Line(pen).add("  ").raw(_fit_loc(pen, loc, lw), "dim").add("  ")
        if s.side in ("a", "b"):
            ln.add(f"({s.side.upper()} only) ", _side_style(s.side))
        else:
            bw = _b_where(s.file, s.line, getattr(s, "b_file", None), getattr(s, "b_line", None))
            if bw:
                ln.add(f"({bw}) ", "dim")  # git mode: the statement is at another line in B
        if s.var and (s.a is not None or s.b is not None):
            name = s.path or s.var
            ln.add(name, "bold").add("  ")
            room = max(8, (iw - ln.width - len("  vs  ")) // 2)
            va, vb = _vals(s.a, s.b, pen, room)
            ln.raw(va, "a").add("  vs  ").raw(vb, "b")
        elif s.note:
            ln.add(s.note)
        elif s.var:
            ln.add(s.var, "bold")
        lines.append(ln)
    o = chain.origin
    if o is not None:
        # wrapped, not elided: a CODE origin's label carries both versions of the line
        first = Line(pen).add("  ⟶ ").add("ORIGIN:", "fork_bold").add(" ")
        olines = _wrap(pen, o.label, iw, indent="      ", max_lines=3, first=first)
        if o.file:
            bw = _b_where(o.file, o.line, getattr(o, "b_file", None), getattr(o, "b_line", None)) \
                if o.side == "both" else ""
            where = f"  ({o.file}:{o.line}" + (f", {bw})" if bw else ")")
            if olines[-1].width + cells(pen.tr(where)) <= iw:
                olines[-1].add(where, "dim")
            else:
                olines.append(Line(pen).add("      ").add(where.strip(), "dim"))
        lines.extend(olines)
    elif chain.truncated:
        lines.append(Line(pen).add("  ⟶ chain cut short (origin not reached)", "dim"))
    return lines


def brief(d: Divergence) -> str:
    """One-line summary of a divergence for the 'Also' list."""
    file, line, _ = P.fork_line(d)
    det = d.detail or {}
    where = f"{file}:{line}"
    if d.kind is _K.VALUE:
        v = d.vars[0] if d.vars else None
        from forkpoint.report.narrate import show_value

        if v is None:
            return f"{where}  {det.get('where', 'value')}"
        return f"{where}  `{v.path or v.name}` {show_value(v.a)} vs {show_value(v.b)}"
    if d.kind is _K.CONTROL:
        tk = det.get("taken") or {}

        def arm(side: str, loc) -> str:
            w = P.taken_word(tk.get(side))
            if w:
                return w
            # no branch statement / condition known (git: rewritten code): the line it went to
            return f"line {loc.line}" if loc is not None and loc.line else "?"

        return f"{where}  A → {arm('a', d.a)}, B → {arm('b', d.b)}"
    if d.kind in (_K.EXTRA_CALL, _K.MISSING_CALL):
        who = "B" if d.kind is _K.EXTRA_CALL else "A"
        return f"{where}  {who} calls {P.func(det.get('qual', '')) or '?'}"
    if d.kind is _K.EXTRA_ITERATION:
        return f"{where}  {P.side_name(d.side)} iteration {det.get('index', '?')}"
    if d.kind is _K.EXCEPTION:
        xa, xb = det.get("a"), det.get("b")
        if xa and xb:
            return f"{where}  {_both_raise(det)}"
        who, info = ("A", xa) if xa else ("B", xb)
        return f"{where}  {who} raises {(info or {}).get('type', '?')}"
    return where


def _both_raise(det: dict) -> str:
    """What differs about an exception raised in both runs: its type, its
    message, or how far it unwinds (caught at another depth / suppressed by a
    context manager in one run)."""
    xa, xb = det.get("a") or {}, det.get("b") or {}
    ta, tb = xa.get("type", "?"), xb.get("type", "?")
    if ta != tb:
        return f"A raises {ta}, B raises {tb}"
    uw = det.get("unwound") or {}
    ua, ub = uw.get("a"), uw.get("b")
    if ua is not None and ub is not None and ua != ub:
        more, less = ("A", "B") if ua > ub else ("B", "A")
        n = max(ua, ub)
        if min(ua, ub):
            return f"{ta}: unwinds {P.plural(n, 'frame')} in {more}, {P.num(min(ua, ub))} in {less}"
        return f"{ta} unwinds {P.plural(n, 'frame')} in {more} only"
    if xa.get("msg") != xb.get("msg"):
        return f"{ta} in both: {xa.get('msg', '')!s} vs {xb.get('msg', '')!s}"
    return f"{ta} in both, handled differently"


def _on_chain(d: Divergence, chain) -> bool:
    """True when the divergence's own step is a link (or the origin) of
    `chain`: it is then part of the fork's story, not independent of it."""
    if chain is None:
        return False
    links = list(chain.steps) + ([chain.origin] if chain.origin is not None else [])
    sa = d.a.seq if d.a is not None else None
    sb = d.b.seq if d.b is not None else None
    for s in links:
        seq = s.seq or {}
        if (sa is not None and seq.get("a") == sa) or (sb is not None and seq.get("b") == sb):
            return True
    return False


def _encloses_fork(d: Divergence, fork: Divergence) -> bool:
    """True when `d` is a VALUE written by a statement whose own call (made
    on the same line) contains the fork: the delta is observed when the call
    returns, after the fork, so it is the fork's consequence (`w` 0.0 vs
    <unbound> at `w = wait_for(...)` when B never returned), even though the
    statement's step comes first in the trace (fixer round 7)."""
    if d.kind != _K.VALUE or (d.detail or {}).get("where") != "delta":
        return False
    for ld, lf in ((d.a, fork.a), (d.b, fork.b)):
        if ld is None or lf is None or not ld.ei or not lf.ei:
            continue
        rest = lf.ei[len(ld.ei) + 1:] if lf.ei.startswith(ld.ei + ">") else None
        if rest is not None and ld.fid is not None and f"@{ld.line}#" in rest.split(">", 1)[0]:
            return True
    return False


def _same_origin(c1, c2) -> bool:
    o1 = c1.origin if c1 is not None else None
    o2 = c2.origin if c2 is not None else None
    return (o1 is not None and o2 is not None and o1.origin == o2.origin
            and o1.file == o2.file and o1.line == o2.line)


def internal_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    """Internal-only report (summary.internal_only: same control flow, output
    and exit code; only internal values differ): the headline, then one row
    per differing value (with its chain's origin when known)."""
    from forkpoint.report.narrate import internal_heads

    heads = internal_heads(report)
    strict = bool((report.options or {}).get("strict"))
    code = [h for h in heads if (h.detail or {}).get("code_only")]
    first = Line(pen).add("Runs behave identically", "bold")
    first.add(": same output and exit code" if code else ": same steps, output and exit code", "dim")
    lines = [first]
    tail = "exit 1 (--strict)" if strict else "exit 0; --strict makes it 1"
    if code:
        nv = len(heads) - len(code)
        what = P.plural(len(code), "call or loop exists", "calls or loops exist") + " in one revision only"
        if nv:
            what += f", {P.plural(nv, 'internal value differs', 'internal values differ')}"
        lines.extend(_wrap(pen, f"Only the code differs: {what} ({tail}):", iw, style="dim"))
    else:
        lines.extend(_wrap(pen, f"{P.plural(len(heads), 'internal value differs', 'internal values differ')}, "
                                f"reaching no output, exit code or top-level return ({tail}):", iw, style="dim"))
    chains = report.chains or {}
    kw = max(len(P.KIND_TITLES.get(h.kind.value, h.kind.value)) for h in heads[:ALSO_MAX]) if heads else 5
    for d in heads[:ALSO_MAX]:
        ch = chains.get("fork") if report.fork is not None and d.id == report.fork.id else chains.get(f"group:{d.id}")
        ln = Line(pen).add("  ").raw(pen.tr(P.KIND_TITLES.get(d.kind.value, d.kind.value).ljust(kw)), "bold").add("  ")
        ln.raw(pen.elide(brief(d), max(10, iw - ln.width)))
        lines.append(ln)
        if ch is not None and ch.origin is not None:
            lines.extend(_wrap(pen, f"← {ch.origin.label}", iw, indent="         ", style="dim", max_lines=2,
                               first=Line(pen).add("         ")))
    if len(heads) > ALSO_MAX:
        lines.append(Line(pen).add(f"  … {P.num(len(heads) - ALSO_MAX)} more", "dim"))
    return lines


def also_lines(report: DiffReport, fork: Divergence, pen: Pen, iw: int) -> list[Line]:
    """Independent differences: not downstream, not the fork, not inside the
    fork's region (those are its consequences) and not a link of the fork's
    causal chain (the origin assignment itself is the story, not 'also')."""
    chains = report.chains or {}
    fchain = chains.get("fork")
    heads = [d for d in report.divergences
             if not d.downstream and d.id != fork.id and d.kind not in (_K.OUTPUT, _K.EXIT)
             and not (fork.region is not None and d.region == fork.region)
             and not _on_chain(d, fchain) and not _encloses_fork(d, fork)]
    if not heads:
        return []
    # one row per (kind, group): a recursive or looping difference repeats
    groups: dict = {}
    for d in heads:
        groups.setdefault((d.kind, d.group), []).append(d)
    rows = list(groups.values())
    # chains are walked once per group (file:line) head: a row uses the chain
    # of one of its own divergences only. Another divergence of the same
    # file:line (a different variable, e.g. the argument `path` next to the
    # `vals` the fork chain passes through) has its own, unwalked history and
    # is not labeled "(same origin)" because of its neighbour's chain.
    head_chain: dict = {}
    for key, ch in chains.items():
        if key.startswith("group:"):
            try:
                head_chain.setdefault(int(key[6:]), ch)
            except ValueError:
                pass

    def row_chain(r):
        return next((head_chain[d.id] for d in r if d.id in head_chain), None)

    shared = any(_same_origin(row_chain(r), fchain) for r in rows)
    what = "more difference" if shared else "more independent difference"
    lines = [Line(pen).add("Also", "bold").add(f"  {P.plural(len(heads), what)}", "dim")]
    tw = max(cells(pen.tr(P.KIND_TITLES.get(r[0].kind.value, r[0].kind.value))) for r in rows[:ALSO_MAX])
    for r in rows[:ALSO_MAX]:
        d = r[0]
        t = pen.tr(P.KIND_TITLES.get(d.kind.value, d.kind.value)).ljust(tw)
        ln = Line(pen).add("  ").raw(t, "bold").add("  ")
        times = f"  ×{len(r)}" if len(r) > 1 else ""
        if _same_origin(row_chain(r), fchain):
            times += "  (same origin)"
        ln.raw(pen.elide(brief(d), max(10, iw - ln.width - cells(pen.tr(times)))))
        if times:
            ln.add(times, "dim")
        lines.append(ln)
    if len(rows) > ALSO_MAX:
        rest = sum(len(r) for r in rows[ALSO_MAX:])
        lines.append(Line(pen).add(f"  … {rest} more", "dim"))
    return lines


def output_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    """'Output differs at stdout line 2, col 8' + an A/B char diff of the
    two lines (whitespace in the differing part made visible); when stdout
    is the first differing stream and stderr differs too, "stderr differs
    too at line N, col C" and the A/B rows of its LAST differing line
    follow (``_last_stderr_diff``, D49)."""
    of = report.summary.output_fork_obj
    if of is None:
        if not any(d.kind is _K.OUTPUT for d in report.divergences):
            return [Line(pen).add("Output identical (stdout and stderr).", "dim")]
        return []
    lines = [Line(pen).add("Output differs", "bold").add(f" at {of.stream} line {of.line}, col {of.col}")]
    lines.extend(_stream_rows(report, of, pen, iw))
    lines.extend(_more_output_lines(report, of, pen, iw))
    if of.stream == "stdout":
        # stderr differs too (an argparse usage error, a traceback): its first
        # differing line, which is often what explains the stdout difference (D49)
        ef = _last_stderr_diff(report)
        if ef is not None:
            lines.append(Line(pen).add("stderr differs too", "bold").add(f" at line {ef.line}, col {ef.col}"))
            lines.extend(_stream_rows(report, ef, pen, iw))
    return lines


def _last_stderr_diff(report: DiffReport):
    """The LAST differing stderr line (an error message / a traceback's
    exception line comes last: ``logtool: error: argument --slow: invalid
    float value: '1OO'`` below the usage line) as an object with stream,
    line, col, a_text, b_text; None when stderr does not differ."""
    from types import SimpleNamespace

    if not any(d.kind is _K.OUTPUT and (d.detail or {}).get("stream") == "stderr" for d in report.divergences):
        return None
    stream = getattr(report.output, "stderr", None)
    if stream is None:
        return None
    mask = _output_mask(report)
    la, lb = (stream.A or "").rstrip("\n").split("\n"), (stream.B or "").rstrip("\n").split("\n")
    for k in range(max(len(la), len(lb)) - 1, -1, -1):
        xa, xb = (la[k] if k < len(la) else ""), (lb[k] if k < len(lb) else "")
        if xa != xb and mask(xa) != mask(xb):
            col = 0
            while col < min(len(xa), len(xb)) and xa[col] == xb[col]:
                col += 1
            return SimpleNamespace(stream="stderr", line=k + 1, col=col + 1, a_text=xa, b_text=xb)
    return None


def _stream_rows(report: DiffReport, of, pen: Pen, iw: int) -> list[Line]:
    """The A / B rows (+ caret without color) of one differing output line."""
    from forkpoint.report.narrate import visible_ws

    lines: list = []
    prefix = 6  # '  A │ '
    avail = max(16, iw - prefix)
    a, b = of.a_text, of.b_text
    if looks_alike(a, b):  # NFC vs NFD output: spell the marks out
        a, b = spell_invisible(a), spell_invisible(b)
    col0 = max(0, of.col - 1)
    longest = max(len(a), len(b))
    start = 0
    if longest > avail:
        start = max(0, min(col0 - avail // 3, longest - avail))
    ell = "…"
    left = start > 0
    room = avail - (1 if left else 0)
    wa, wb = a[start:start + room], b[start:start + room]
    ra = len(a) > start + room
    rb = len(b) > start + room
    if ra:
        wa = wa[:-1]
    if rb:
        wb = wb[:-1]
    ops = _line_diff(wa, wb)
    bar = "│"
    for key, keep, text, cut_r in (("A", "-", wa, ra), ("B", "+", wb, rb)):
        st = _side_style(key)
        ln = Line(pen).add("  ").add(key, st + "_bold").add(f" {bar} ", "dim")
        if left:
            ln.add(ell, "dim")
        if not text and not (a if key == "A" else b):
            ln.add(_missing_line(report, of, key), "dim")
        pos = 0
        for op, seg in ops:
            if op == "=":
                ln.add(visible_ws(seg) if "\t" in seg or "\r" in seg else seg)
            elif op == keep:
                # an edge space is marked only at the line's start / end (trailing whitespace),
                # not where it is the ordinary gap between two words
                ln.add(_mark_ws(seg, at_start=pos == 0 and not left, at_end=pos + len(seg) >= len(text) and not cut_r),
                       st + "_mark" if pen.color else st)
            if op in ("=", keep):
                pos += len(seg)
        if cut_r:
            ln.add(ell, "dim")
        lines.append(ln)
    if not pen.color:
        before = (a if len(a) >= col0 else b)[start:col0]
        caret = prefix + (cells(pen.ell) if left else 0) + cells(pen.tr(before))
        if caret < iw:
            lines.append(Line(pen).add(" " * caret).add("^"))
    return lines


def _output_mask(report: DiffReport):
    """``mask_text`` of a Comparator built from the report's options (the
    same masks the analysis used)."""
    from forkpoint.align.normalize import Comparator

    o = report.options or {}
    try:
        cmp = Comparator(masks=o.get("mask") or (), mask_re=o.get("mask_re") or (),
                         mask_time=bool(o.get("mask_time", False)),
                         builtin_masks=bool(o.get("builtin_masks", True)),
                         float_tol=float(o.get("float_tol") or 0.0))
    except Exception:  # noqa: BLE001 (an unusable option only loses the masking)
        return lambda x: x
    return cmp.mask_text


#: differing line numbers listed after "N more lines differ"
MORE_LINES_LISTED = 5


def _more_output_lines(report: DiffReport, of, pen: Pen, iw: int) -> list[Line]:
    """Below the first differing output line: how many other lines of the
    stream differ (the first one is often a log line naming the input file,
    the interesting ones come later), the next differing pair, and a
    ``--mask-re`` hint when the first difference is text taken from the
    differing command-line arguments (``read 6 items from nov.csv`` vs
    ``dec.csv``)."""
    stream = getattr(report.output, of.stream, None)
    if stream is None:
        return []
    mask = _output_mask(report)
    la, lb = stream.A.split("\n"), stream.B.split("\n")
    others = []
    for k in range(max(len(la), len(lb))):
        if k + 1 == of.line:
            continue
        xa, xb = (la[k] if k < len(la) else ""), (lb[k] if k < len(lb) else "")
        if xa != xb and mask(xa) != mask(xb):
            others.append(k + 1)
    out = []
    if others:
        nums = ", ".join(str(n) for n in others[:MORE_LINES_LISTED]) + (", …" if len(others) > MORE_LINES_LISTED
                                                                         else "")
        word = "line differs" if len(others) == 1 else "lines differ"
        out.append(Line(pen).add(f"  {len(others):,} more {of.stream} {word} ({nums})", "dim"))
    hint = _mask_hint(report, of.a_text, of.b_text)
    if hint is not None:
        if others:
            k = others[0] - 1
            for key, txt in (("A", la[k] if k < len(la) else ""), ("B", lb[k] if k < len(lb) else "")):
                ln = Line(pen).add("  ").add(key, _side_style(key) + "_bold").add(" │ ", "dim")
                ln.add(pen.elide(printable(txt), max(8, iw - 6)))
                out.append(ln)
        out.extend(_wrap(pen, f"Hint: the first difference is the command-line argument itself; "
                              f"add --mask-re \"{hint}\" to compare the rest.", iw, "  ", "dim",
                         first=Line(pen).add("  ")))
    return out


def _mask_hint(report: DiffReport, a: str, b: str) -> Optional[str]:
    """A ``--mask-re`` alternation for the differing middle of two output
    lines when each side's middle occurs in its own run's command line only
    (a file name the program prints), else None."""
    import re

    if not a or not b or a == b:
        return None
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    j = 0
    while j < min(len(a), len(b)) - i and a[len(a) - 1 - j] == b[len(b) - 1 - j]:
        j += 1
    ma, mb = a[i:len(a) - j].strip(), b[i:len(b) - j].strip()
    if len(ma) < 2 or len(mb) < 2 or not ma.isprintable() or not mb.isprintable():
        return None
    ra, rb = report.runs.get("A"), report.runs.get("B")
    if ra is None or rb is None:
        return None
    ca, cb = " ".join(ra.original_cmd or ra.cmd or []), " ".join(rb.original_cmd or rb.cmd or [])
    if ma in ca and mb in cb and ma not in cb and mb not in ca:
        return re.escape(ma) + "|" + re.escape(mb)
    return None


def _missing_line(report: DiffReport, of, key: str) -> str:
    """Why one side shows no text at the output fork."""
    stream = getattr(report.output, of.stream, None)
    text = getattr(stream, key, "") if stream is not None else ""
    if not text:
        return f"(no {of.stream} output)"
    if text.count("\n") + (0 if text.endswith("\n") else 1) < of.line:
        return f"(no line {of.line})"
    return "(empty line)"


def _line_diff(a: str, b: str) -> list:
    """Char diff ops of two output lines; when the lines are mostly
    different, everything after the common prefix is one change (a
    scattered char diff of unrelated text is unreadable)."""
    import difflib

    from forkpoint.report.narrate import char_diff

    if difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.5:
        return char_diff(a, b)
    k = 0
    while k < min(len(a), len(b)) and a[k] == b[k]:
        k += 1
    return [op for op in (("=", a[:k]), ("-", a[k:]), ("+", b[k:])) if op[1]]


def _mark_ws(seg: str, at_start: bool = True, at_end: bool = True) -> str:
    """Whitespace of a differing output segment made visible: tabs/CR/NBSP
    everywhere, spaces only at its edges ('EU ' -> 'EU␠') or when the
    segment is nothing but spaces. ``at_start`` / ``at_end``: whether the
    segment starts / ends the line; a single edge space inside the line is
    the ordinary gap between two words and stays a space (fixer round 7:
    'ok in␠3 batch(es)'); two or more are marked."""
    from forkpoint.report.narrate import WS_MARKS, visible_ws

    if not seg.strip(" "):
        return WS_MARKS[" "] * len(seg)
    core = seg.strip(" ")
    lead = len(seg) - len(seg.lstrip(" "))
    trail = len(seg) - len(seg.rstrip(" "))
    ml = WS_MARKS[" "] * lead if (at_start or lead > 1) else " " * lead
    mt = WS_MARKS[" "] * trail if (at_end or trail > 1) else " " * trail
    return ml + visible_ws(core) + mt


def summary_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    s = report.summary
    lines = []
    if report.divergences:
        n = len(report.divergences)
        txt = f"{P.plural(n, 'divergence')} ({P.counts_text(s.counts)})"
        pct = f"{_pct(s.match_ratio)} of steps aligned"
        short = f"{_pct(s.match_ratio)} aligned"
        if cells(pen.tr(f"  {txt} · {pct}")) <= iw:
            lines.append(Line(pen).add(f"  {txt} · {pct}", "dim"))
        elif cells(pen.tr(f"  {txt} · {short}")) <= iw:
            lines.append(Line(pen).add(f"  {txt} · {short}", "dim"))
        else:
            lines.extend(_wrap(pen, txt, iw, indent="  ", style="dim", first=Line(pen).add("  ")))
            lines.append(Line(pen).add(f"  {pct}", "dim"))
    for w in s.warnings:
        lines.extend(_wrap(pen, w, iw, indent="  ", first=Line(pen).add("! ", "fork_bold")))
    return lines


def _pct(r: float) -> str:
    """0.9 -> '90%'; never rounds a partial match up to 100% or down to 0%."""
    p = 100 * r
    q = round(p)
    if q == 100 and p < 100:
        q = 99
    if q == 0 and p > 0:
        q = 1
    return f"{q}%"


def explain_lines(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    ex = report.explain
    if not ex:
        return []
    model = ex.get("model") or "Claude"
    conf = ex.get("confidence")
    head = Line(pen).add("Claude", "bold").add(f" ({model}" + (f", confidence {conf}" if conf else "") + ")", "dim")
    lines = [head]
    if ex.get("summary"):
        lines.extend(_wrap(pen, ex["summary"], iw, indent="  ", max_lines=EXPLAIN_LINES,
                           first=Line(pen).add("  ")))
    for key, title in (("hypothesis", "Hypothesis: "), ("fix", "Fix: ")):
        if ex.get(key):
            lines.extend(_wrap(pen, ex[key], iw, indent="  ", max_lines=EXPLAIN_LINES,
                               first=Line(pen).add("  ").add(title, "bold")))
    return lines


#: root origins whose value neither PYTHONHASHSEED nor FORKPOINT_RUN_INDEX pins
#: (an unseeded RNG, the clock, object addresses): rerunning the "failing"
#: environment does not reliably fail
UNPINNED_ORIGINS = frozenset({"RANDOM", "TIME", "IDENTITY"})

#: a PowerShell argument that needs no quotes (no $ ` ' " , ; & @ ( ) { } < > | # or spaces)
_BARE_PS = re.compile(r"[A-Za-z0-9_\-./:\\+%=]+\Z")


_SHELL_EXES = {"cmd.exe": "cmd", "powershell.exe": "powershell", "pwsh.exe": "powershell",
               "bash.exe": "posix", "sh.exe": "posix", "zsh.exe": "posix", "dash.exe": "posix",
               "fish.exe": "posix", "mintty.exe": "posix"}


def _process_names() -> dict:
    """{pid: (parent pid, lower-case exe name)} of the running processes
    (Windows Toolhelp snapshot; {} when it is not available)."""
    try:
        import ctypes
        from ctypes import wintypes

        class _Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Entry)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == wintypes.HANDLE(-1).value:
            return {}
        out: dict = {}
        try:
            e = _Entry()
            e.dwSize = ctypes.sizeof(_Entry)
            ok = k32.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), str(e.szExeFile).lower())
                ok = k32.Process32NextW(snap, ctypes.byref(e))
        finally:
            k32.CloseHandle(snap)
        return out
    except Exception:  # noqa: BLE001 - a guess only; the variables decide then
        return {}


def ancestor_shell(procs: Optional[dict] = None, pid: Optional[int] = None) -> Optional[str]:
    """The flavor of the nearest shell among this process's ancestors
    (cmd.exe, powershell.exe / pwsh.exe, bash / sh ...), skipping launchers
    (py.exe, python.exe, forkpoint.exe, conhost ...), or None. ``procs`` is
    ``_process_names()``-shaped (tests pass their own); a PROMPT variable
    alone cannot tell PowerShell started from cmd.exe (it inherits PROMPT)
    from cmd itself (fixer round 7)."""
    if procs is None:
        procs = _process_names()
    cur = os.getpid() if pid is None else pid
    seen = set()
    for _ in range(16):
        if cur in seen or cur not in procs:
            return None
        seen.add(cur)
        parent = procs[cur][0]
        if parent not in procs or parent == cur:
            return None
        name = procs[parent][1]
        if name in _SHELL_EXES:
            return _SHELL_EXES[name]
        if name in ("explorer.exe", "services.exe", "wininit.exe", "svchost.exe"):
            return None
        cur = parent
    return None


def shell_flavor(environ=None, osname: Optional[str] = None, ancestors: Optional[dict] = None,
                 pid: Optional[int] = None) -> str:
    """The shell the user most likely types into: ``FORKPOINT_SHELL`` =
    posix | powershell | cmd overrides the guess; 'posix' off Windows; on
    Windows the nearest shell among forkpoint's ancestor processes
    (``ancestor_shell``: PowerShell started from cmd.exe inherits PROMPT but is
    PowerShell), else 'posix' in Git Bash / MSYS / Cygwin (MSYSTEM or a SHELL
    variable), 'cmd' when cmd.exe's PROMPT variable is inherited, else
    'powershell' (the Windows default). The process walk runs for the real
    environment (``environ`` None) or when ``ancestors`` (a
    ``_process_names()``-shaped dict, for tests, walked from ``pid``) is
    given."""
    env = os.environ if environ is None else environ
    forced = str(env.get("FORKPOINT_SHELL") or "").strip().lower()
    if forced in ("posix", "powershell", "cmd"):
        return forced
    if (osname or os.name) != "nt":
        return "posix"
    if environ is None or ancestors is not None:
        found = ancestor_shell(ancestors, pid)
        if found:
            return found
    if env.get("MSYSTEM") or env.get("SHELL"):
        return "posix"
    if env.get("PROMPT"):
        return "cmd"
    return "powershell"


def shell_words(env: list, cmd: list, flavor: str) -> list:
    """The words of a command line that runs ``cmd`` with the variables
    ``env`` ([(name, value)]) in ``flavor``'s syntax:
    posix ``NAME=v cmd``; powershell ``$env:NAME='v'; cmd``;
    cmd ``set "NAME=v" && cmd``. Arguments are quoted for that shell
    (whitespace inside them is kept)."""
    cmd = [str(c) for c in cmd]
    if flavor == "powershell":
        def q(a: str) -> str:
            return a if _BARE_PS.match(a) else "'" + a.replace("'", "''") + "'"
        words = [f"$env:{k}='{str(v).replace(chr(39), chr(39) * 2)}';" for k, v in env]
        parts = [q(a) for a in cmd]
        if parts and parts[0].startswith("'"):
            parts.insert(0, "&")  # a quoted program name needs the call operator
        return words + parts
    if flavor == "cmd":
        words = []
        for k, v in env:
            words += [f'set "{k}={v}"', "&&"]
        return words + [subprocess.list2cmdline([a]) for a in cmd]
    return [f"{k}={shlex.quote(str(v))}" for k, v in env] + [shlex.quote(a) for a in cmd]


#: text of the warning ``pipeline.state_write_warning`` writes (a run left files another run read)
STATE_WARNING_MARK = "did not start from the same file-system state"


def reproduce_line(report: DiffReport, pen: Pen, iw: int) -> list[Line]:
    """'Reproduce fail:' + the failing run's command with its environment
    (PYTHONHASHSEED, plus FORKPOINT_RUN_INDEX when the fork's origin is that
    variable or a reported source file reads it) in the user's shell syntax.
    When the root origin is one the variables do not pin (RANDOM, TIME,
    IDENTITY) the line says so instead of offering a command that may pass;
    with FORKPOINT_RUN_INDEX in the command it adds a 'may still pass' note.
    An UNKNOWN origin keeps the command with a 'may not reproduce' note: the walk found nothing that the seed provably pins."""
    if report.mode != "flaky":
        return []
    rb = report.runs.get("B")
    if rb is None:
        return []
    cmd = [str(c) for c in (rb.original_cmd or rb.cmd or [])]
    root = report.summary.root or {}
    kind = root.get("origin")
    env = []
    if rb.seed is not None:
        env.append(("PYTHONHASHSEED", str(rb.seed)))
    from forkpoint.modes.runner import split_env_prefix

    assigns, cmd = split_env_prefix(cmd)  # ``NAME=value cmd``: in the shell's own syntax
    env.extend((k, v) for k, v in assigns.items() if k != "PYTHONHASHSEED" or rb.seed is None)
    idx = (rb.env or {}).get("FORKPOINT_RUN_INDEX")
    if idx and ((kind == "ENV" and (root.get("detail") or {}).get("name") == "FORKPOINT_RUN_INDEX")
                or _reads_run_index(report)):
        # the program reads the run index forkpoint injected: reproducing needs it too
        env.append(("FORKPOINT_RUN_INDEX", str(idx)))
    first = Line(pen).add("Reproduce fail:  ", "bold")
    label = str(root.get("label") or kind or "").strip()
    if kind == "IDENTITY" and (root.get("detail") or {}).get("call") == "hash":
        kind = None  # hash() of str/bytes follows PYTHONHASHSEED
    if kind in UNPINNED_ORIGINS and not any(k == "FORKPOINT_RUN_INDEX" for k, _ in env):
        what = "PYTHONHASHSEED" if rb.seed is not None else "the environment"
        return _wrap(pen, f"not pinned by {what}: the failure depends on the {label}", iw, indent="  ",
                     first=first)
    words = shell_words(env, cmd, shell_flavor())
    lines = _wrap_words(pen, words, iw, indent="  ", first=first)
    state = (root.get("detail") or {}).get("fs_state") or any(
        STATE_WARNING_MARK in str(w) for w in (report.summary.warnings or ()))
    if state:
        # run #1 left a file (a cache) that run #2 read: the seed is not what made it fail
        lines.extend(_wrap(pen, "(reproduces only with the same files in the working directory: an earlier run "
                                "left files there that the failing run read; see the warning)", iw, indent="  ",
                           style="dim", first=Line(pen).add("  ")))
    elif kind in UNPINNED_ORIGINS:
        lines.extend(_wrap(pen, f"(may still pass: the failure also depends on the {label})", iw, indent="  ",
                           style="dim", first=Line(pen).add("  ")))
    elif kind == "UNKNOWN":
        # no known origin: nothing says the seed pins the failure (an RNG / clock the walk did not see)
        lines.extend(_wrap(pen, "(may not reproduce: the origin is unknown, so the seed may not pin the failure)",
                           iw, indent="  ", style="dim", first=Line(pen).add("  ")))
    return lines


def _reads_run_index(report: DiffReport) -> bool:
    for texts in (report.files or {}).values():
        for t in (texts or {}).values():
            if isinstance(t, str) and "FORKPOINT_RUN_INDEX" in t:
                return True
    return False


def _wrap_words(pen: Pen, words: list, width: int, indent: str = "", first: Optional[Line] = None) -> list[Line]:
    """Like ``_wrap`` for a command line: breaks only between ``words`` and
    keeps the whitespace inside them (a copied argument stays exact); a word
    longer than a line is split."""
    ln = first if first is not None else Line(pen).add(indent)
    lines = [ln]
    fresh = True
    for w in words:
        w = pen.tr(w)
        sep = "" if fresh else " "
        if ln.width + cells(sep + w) <= width:
            ln.raw(sep + w)
            fresh = False
            continue
        if not fresh:
            ln = Line(pen).add(indent)
            lines.append(ln)
        while ln.width + cells(w) > width:
            room = max(1, width - ln.width)
            k, used = 0, 0
            while k < len(w) and used + cells(w[k]) <= room:
                used += cells(w[k])
                k += 1
            k = max(1, k)
            ln.raw(w[:k])
            w = w[k:]
            ln = Line(pen).add(indent)
            lines.append(ln)
        ln.raw(w)
        fresh = False
    return lines


def report_line(pen: Pen, iw: int, report_path, opened: bool) -> list[Line]:
    if report_path is None:
        return []
    tail = " (opened in browser)" if opened else ""
    ln = Line(pen).add("Report: ", "bold")
    room = max(10, iw - ln.width - cells(tail))
    ln.raw(pen.elide_left(str(report_path), room))
    if tail:
        ln.add(tail, "dim")
    return [ln]


# =========================================================================
# subway
# =========================================================================
def _pieces(report: DiffReport) -> list[list]:
    """[kind, steps, region, rejoins] with kind 'same' | 'fork'. A 'fork'
    segment without a region (steps of one run that belong to no divergence:
    in git mode, statements that exist in one revision only) is drawn as
    trunk: the map does not open a fork where nothing diverges (D51)."""
    out: list[list] = []
    for s in report.timeline.segments:
        if s.t == "same" or (s.t == "fork" and s.region is None):
            n = s.n if s.t == "same" else max(s.na, s.nb)
            if out and out[-1][0] == "same":
                out[-1][1] += n
            else:
                out.append(["same", n, None, True])
        elif s.t == "fork":
            if out and out[-1][0] == "fork":
                out.append(["same", 0, None, True])  # a 1-cell joint between adjacent regions
            out.append(["fork", max(s.na, s.nb), s.region, True])
        elif s.t == "end":
            if out and out[-1][0] == "fork":
                out[-1][1] += max(s.na, s.nb)
                out[-1][3] = False
            else:
                out.append(["fork", max(s.na, s.nb), s.region, False])
    if not out:
        fork = headline_fork(report)
        steps = max((r.steps for r in report.runs.values()), default=0)
        if fork is None:
            out.append(["same", steps, None, True])
        else:
            n = report.summary.identical_prefix
            out.append(["same", n, None, True])
            if fork.kind not in (_K.OUTPUT, _K.EXIT):
                out.append(["fork", max(1, steps - n), fork.region, False])
    if out and out[-1][0] == "fork" and out[-1][3]:
        rid = out[-1][2]
        region = report.regions[rid] if rid is not None and 0 <= rid < len(report.regions) else None
        out[-1][3] = region is not None and region.rejoin is not None
    return out


def _min_w(p: list) -> int:
    if p[0] == "same":
        return 1 if p[1] == 0 else 2
    if p[0] == "gap":
        return 3
    if p[0] == "split":
        return 2
    return 5 if p[3] else 4


def _weight(p: list) -> float:
    if p[0] in ("gap", "split") or (p[0] == "same" and p[1] == 0):
        return 0.0
    return math.log1p(p[1]) + (1.0 if p[0] == "fork" else 0.0)


def _track(n: int, label: str, ch: str) -> tuple:
    """(left, label, right) of a track ``n`` cells wide."""
    lab = f" {label} " if n >= 5 else label if n >= 1 else ""
    left = (n - len(lab)) // 2
    return ch * left, lab, ch * (n - left - len(lab))


def subway_lines(report: DiffReport, pen: Pen, width: int) -> tuple:
    """(line 1, line 2) of the subway map, each a Line of at most ``width``
    cells (line 2 may be blank)."""
    ra, rb = report.runs.get("A"), report.runs.get("B")
    ea, eb = _exit_text(ra), _exit_text(rb)
    pieces = _pieces(report)
    split_end = pieces[-1][0] == "fork" and not pieces[-1][3]
    if not split_end and ea != eb:
        pieces.append(["split", 0, None, False])
        split_end = True
    tail_a = f" {ea}"
    tail_b = f" {eb}"
    tailw = max(len(tail_a), len(tail_b)) if split_end else len(tail_a)
    head = "A,B "
    avail = max(4, width - len(head) - tailw)

    if sum(_min_w(p) for p in pieces) > avail:
        last = pieces[-2:] if pieces[-1][0] == "split" and len(pieces) > 1 else pieces[-1:]
        body = pieces[: len(pieces) - len(last)]
        need = sum(_min_w(p) for p in last) + 3
        keep = []
        for p in body:
            if need + _min_w(p) > avail:
                break
            keep.append(p)
            need += _min_w(p)
        if len(keep) < len(body):
            pieces = keep + [["gap", 0, None, True]] + last
    mins = [_min_w(p) for p in pieces]
    extra = max(0, avail - sum(mins))
    weights = [_weight(p) for p in pieces]
    total = sum(weights)
    widths = list(mins)
    if extra and total > 0:
        shares = [extra * w / total for w in weights]
        add = [int(s) for s in shares]
        rest = extra - sum(add)
        order = sorted(range(len(pieces)), key=lambda i: -(shares[i] - add[i]))
        for i in order[:rest]:
            add[i] += 1
        widths = [m + a for m, a in zip(mins, add)]
    elif extra:
        widths[0] += extra

    fork = headline_fork(report)
    fork_region = fork.region if fork is not None else None
    trunk, ta, tb = "═", "━", "─"
    l1 = Line(pen).add("A", "a_bold").add(",", "dim").add("B", "b_bold").add(" ")
    l2 = Line(pen).add("    ")
    for p, w in zip(pieces, widths):
        kind = p[0]
        if kind == "same":
            l1.add(trunk * w)
            l2.add(" " * w)
        elif kind == "gap":
            l1.add("┄" * w, "dim")
            l2.add(" " * w)
        elif kind == "split":
            l1.add("╦", "fork_bold" if fork is not None and fork.kind is _K.EXIT else None).add(ta * (w - 1), "a")
            l2.add("╚").add(tb * (w - 1), "b")
        else:
            jstyle = "fork_bold" if p[2] is not None and p[2] == fork_region else None
            inner = w - (2 if p[3] else 1)
            a1, al, a2 = _track(inner, "A", ta)
            b1, bl, b2 = _track(inner, "B", tb)
            l1.add("╦", jstyle).add(a1, "a").add(al, "a_bold").add(a2, "a")
            l2.add("╚", jstyle).add(b1, "b").add(bl, "b_bold").add(b2, "b")
            if p[3]:
                l1.add("╗")
                l2.add("╝")
    if split_end:
        l1.add(tail_a, "a")
        l2.add(tail_b, "b")
    else:
        l1.add(tail_a)
    return l1, l2


# =========================================================================
# the box
# =========================================================================
def sections(report: DiffReport, pen: Pen, iw: int, report_path, opened: bool) -> list[list[Line]]:
    """Content blocks (blank lines are put between non-empty blocks)."""
    from forkpoint.report.narrate import verdict

    from forkpoint.report.narrate import cut_note

    blocks: list[list[Line]] = [run_lines(report, pen, iw)]
    cut = cut_note(report)
    if cut:  # said up front: everything below only covers the recorded prefix
        blocks.append(_wrap(pen, cut, iw, indent="  ", first=Line(pen).add("! ", "fork_bold")))
    fork = headline_fork(report)
    if fork is not None and report.summary.internal_only:
        blocks.append(internal_lines(report, pen, iw))
        blocks.append(output_lines(report, pen, iw))
    elif fork is None:
        text = report.summary.verdict or verdict(report)
        first = Line(pen).add("No divergence", "bold").add(": ")
        body = text.split(": ", 1)[1] if text.startswith("No divergence: ") else text
        blocks.append(_wrap(pen, body, iw, indent="", first=first))
    else:
        blocks.append(fork_lines(report, fork, pen, iw))
        blocks.append(chain_lines(report, pen, iw))
        blocks.append(also_lines(report, fork, pen, iw))
        tail = []
        rj = P.rejoin_sentence(report)
        if rj:
            tail.extend(_wrap(pen, rj, iw))
        tail.extend(output_lines(report, pen, iw))
        blocks.append(tail)
    l1, l2 = subway_lines(report, pen, iw)
    blocks.append([l1] + ([] if l2.is_blank() else [l2]))
    blocks.append(summary_lines(report, pen, iw))
    blocks.append(explain_lines(report, pen, iw))
    blocks.append(reproduce_line(report, pen, iw) + report_line(pen, iw, report_path, opened))
    return [b for b in blocks if b]


def render_box(report: DiffReport, width: int, ascii: bool, color: bool, report_path, opened: bool) -> str:
    width = max(40, int(width))
    pen = Pen(width, ascii, color)
    iw = width - 4
    title_core = f" forkpoint · {report.mode} "
    title = Line(pen).add("╭─", "dim").add(" forkpoint", "bold").add(f" · {report.mode} ", "dim")
    title.add("─" * max(0, width - 3 - cells(pen.tr(title_core))) + "╮", "dim")
    out = [title.fit(width)]
    v = pen.paint(pen.tr("│"), "dim")
    for i, block in enumerate(sections(report, pen, iw, report_path, opened)):
        if i:
            out.append(f"{v} {' ' * iw} {v}")
        for ln in block:
            out.append(f"{v} {ln.fit(iw)} {v}")
    out.append(Line(pen).add("╰" + "─" * (width - 2) + "╯", "dim").fit(width))
    return "\n".join(out) + "\n"


def iter_subway(report: DiffReport, width: int, ascii: bool, color: bool) -> Iterable[str]:
    pen = Pen(width, ascii, color)
    l1, l2 = subway_lines(report, pen, width)
    return [l1.fit(width), l2.fit(width)]
