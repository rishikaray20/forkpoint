"""Offline template narration. SPEC 5.4 "Narration".

FROZEN INTERFACE: ``verdict``, ``narrate`` and ``chain_sentence``.
``narrate`` calls ``chain_sentence(report.chains['fork'], report)`` for its
first sentence when that chain exists.

Conventions for every sentence produced here:
  * values are shown with ``show_value(enc)``: the display string with
    visible whitespace (``visible_ws``), e.g. ``'EU␠'``;
  * locations as ``file:line``; functions as ``name()``;
  * run sides as "A" and "B"; nothing depends on terminal width or color.

Examples (exact wording is the narrate agent's choice, but MUST be stable
for golden tests):
  verdict, CONTROL fork:
    "Runs agree for 18,204 steps, then B takes a different branch at
     dedupe.py:41 in pick_canonical()."
  chain sentence:
    "B took the `else` branch at invoice.py:27 because `region` was 'EU␠' (B)
     instead of 'EU' (A). `region` came from `row[2]` at invoice.py:14, read
     from data/bad.csv line 4."
  no divergence:
    "No divergence: both runs executed the same 1,234 steps with equal values."
"""

from __future__ import annotations

import re

from typing import Optional

from forkpoint.datatypes import CausalChain, DivergenceKind
from forkpoint.report.model import DiffReport
from forkpoint.tracefile.model import Enc, enc_display

#: visible-whitespace substitutions (proofreader marks)
WS_MARKS = {" ": "␠", "\t": "␉", "\n": "␤", "\r": "␍", " ": "␣"}


def visible_ws(s: str, *, all_spaces: bool = False) -> str:
    """Make whitespace visible. By default only LEADING and TRAILING spaces
    inside quotes plus tabs/newlines/CR/NBSP everywhere are marked (so
    'EU ' -> 'EU␠' but 'Acme Corp' stays readable); ``all_spaces`` marks
    every space."""
    if all_spaces:
        return "".join(WS_MARKS.get(c, c) for c in s)
    out = []
    for c in s:
        if c in WS_MARKS and c != " ":
            out.append(WS_MARKS[c])
        else:
            out.append(c)
    s2 = "".join(out)
    # mark leading/trailing spaces inside a quoted repr: 'EU ' -> 'EU␠'
    if len(s2) >= 2 and s2[0] in "'\"" and s2[-1] == s2[0]:
        q, body = s2[0], s2[1:-1]
        stripped_l = body.lstrip(" ")
        lead = len(body) - len(stripped_l)
        core = stripped_l.rstrip(" ")
        trail = len(stripped_l) - len(core)
        return q + WS_MARKS[" "] * lead + core + WS_MARKS[" "] * trail + q
    if " '" in s2 or "' " in s2 or ' "' in s2 or '" ' in s2:
        # a container / record display: the same marks inside each quoted item
        # (``{'region': 'EU '}`` -> ``{'region': 'EU␠'}``)
        return _QUOTED.sub(lambda m: visible_ws(m.group(0)), s2)
    return s2


_QUOTED = re.compile(r"'(?:[^'\\\n]|\\.)*'" + r'|"(?:[^"\\\n]|\\.)*"')


def show_value(enc: Optional[Enc]) -> str:
    """Display string of an enc with visible whitespace."""
    return visible_ws(enc_display(enc))


def char_diff(a: str, b: str) -> list[tuple[str, str]]:
    """Character-level diff as ops [('=', text) | ('-', text_only_in_a) |
    ('+', text_only_in_b)], coalesced, using difflib.SequenceMatcher with
    autojunk=False."""
    import difflib

    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    out: list[tuple[str, str]] = []

    def push(tag: str, text: str) -> None:
        if not text:
            return
        if out and out[-1][0] == tag:
            out[-1] = (tag, out[-1][1] + text)
        else:
            out.append((tag, text))

    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            push("=", a[i1:i2])
        else:
            push("-", a[i1:i2])
            push("+", b[j1:j2])
    return out


def verdict(report: DiffReport) -> str:
    """One-sentence verdict for summary.verdict.

    "No divergence: ..." when the runs are equal; otherwise "Runs agree for
    N steps, then <what happens at the headline fork>." (or "Runs diverge
    at the first step: ..."), worded per fork kind. When another divergence
    precedes the fork (``first_difference``): "Runs agree for N steps, then
    `limit` differs; later [they] <what>." (D49, D51)"""
    from forkpoint.report import phrases as P

    steps_a = report.runs["A"].steps if "A" in report.runs else 0
    if not report.divergences:
        steps_b = report.runs["B"].steps if "B" in report.runs else steps_a
        if report.mode == "git" and (steps_b != steps_a or report.summary.match_ratio < 1):
            # code-only differences (a docstring, a moved function, a renamed local): no behaviour
            return (f"No divergence: the shared steps have equal values; the runs differ only in statements "
                    f"that exist in one revision ({P.plural(steps_a, 'step')} in A, {P.num(steps_b)} in B).")
        if cut_note(report):
            return (f"No divergence in the recorded steps: both runs executed the same "
                    f"{P.plural(steps_a, 'step')} with equal values before they were cut short.")
        return f"No divergence: both runs executed the same {P.plural(steps_a, 'step')} with equal values."
    if report.summary.internal_only:
        heads = internal_heads(report)
        d = next((h for h in heads if h.kind is DivergenceKind.VALUE), heads[0])
        v = d.vars[0] if d.vars else None
        eg = ""
        if v is not None:
            file, line, _bl = P.fork_line(d)
            eg = (f", e.g. `{v.path or v.name}` at {file}:{line}: {_short(v.a, VERDICT_VALUE_WIDTH)} (A) vs "
                  f"{_short(v.b, VERDICT_VALUE_WIDTH)} (B)")
        code = [h for h in heads if (h.detail or {}).get("code_only")]
        vals = [h for h in heads if h.kind is DivergenceKind.VALUE]
        if code:
            what = P.plural(len(code), "call or loop exists", "calls or loops exist") + " in one revision only"
            if vals:
                what += f" and {P.plural(len(vals), 'internal value differs', 'internal values differ')}"
            return f"Runs behave identically (same output and exit code); only the code differs: {what}."
        return (f"Runs behave identically (same steps, output and exit code); "
                f"{P.plural(len(heads), 'internal value differs', 'internal values differ')}{eg}.")
    fork = report.fork or report.divergences[0]
    n = report.summary.identical_prefix
    what = _fork_clause(fork, report)
    early = first_difference(report, fork)
    if early and fork.kind is not DivergenceKind.OUTPUT:
        they = "they " if what.startswith(("branch ", "exit ")) else ""
        if n == 0:
            return f"{early[0].upper()}{early[1:]} from the first step; later {they}{what}."
        return f"Runs agree for {P.plural(n, 'step')}, then {early}; later {they}{what}."
    if fork.kind is DivergenceKind.EXIT:
        lead = f"Runs agree for {P.plural(n, 'step')} but" if n else "The runs"
        return f"{lead} {what}."
    if fork.kind is DivergenceKind.OUTPUT:
        return f"Runs execute the same steps, but {what}."
    if n == 0:
        return f"Runs diverge at the first step: {what}."
    return f"Runs agree for {P.plural(n, 'step')}, then {what}."


def observed_seq(d) -> Optional[int]:
    """A-axis time at which divergence ``d`` becomes visible:
    ``detail.observed`` when classify set it (an OUTPUT is seen when its
    text was written, an EXCEPTION at its raise, a VALUE delta of a step
    that made calls at the step's end), else its A Loc seq; None without
    an A position."""
    o = (d.detail or {}).get("observed") if isinstance(d.detail, dict) else None
    if isinstance(o, int) and not isinstance(o, bool):
        return o
    return d.a.seq if d.a is not None and d.a.seq is not None else None


def first_difference(report: DiffReport, fork) -> Optional[str]:
    """A short concrete phrase for the divergence that becomes visible
    before the headline fork in A's time order (``observed_seq``: output
    counts when it was written, an exception when it was raised, not when
    the statement that wrote / raised it started): "`limit` differs",
    "stdout differs", "B raises KeyError", "A calls load(), B does not"...
    Then the identical prefix ends there, not at the fork, and "Runs agree
    for N steps, then <fork>" would place the fork at step N+1 (an argument
    parsed differently long before the branch it causes). None when the fork
    is the first difference, or when what precedes it is not informative
    (code that exists in one revision only, ``detail.code_only``): the
    headline is then just the fork (D49, D51)."""
    if fork is None:
        return None
    pos = observed_seq(fork)
    bs = ((fork.detail or {}).get("branch_seq") or {}).get("a") if fork.kind is DivergenceKind.CONTROL else None
    if isinstance(bs, int) and (pos is None or bs < pos):
        pos = bs
    if fork.kind is DivergenceKind.EXIT or pos is None:
        pos = float("inf")
    first = None
    first_at = None
    for d in report.divergences:
        if d.id == fork.id or d.kind is DivergenceKind.EXIT or (d.detail or {}).get("code_only"):
            continue
        at = observed_seq(d)
        if at is None:
            continue
        if at < pos and (first is None or at < first_at):
            first, first_at = d, at
    if first is None:
        return None
    return _early_phrase(first)


def _early_phrase(d) -> str:
    """'`limit` differs' / 'stdout differs' / 'B raises KeyError' ... for
    ``first_difference`` (short: it shares the headline with the fork)."""
    from forkpoint.report import phrases as P

    K = DivergenceKind
    det = d.detail or {}
    if d.kind is K.OUTPUT:
        return f"{det.get('stream') or 'output'} differs"
    if d.kind is K.EXCEPTION:
        xa, xb = det.get("a"), det.get("b")
        ta, tb = (xa or {}).get("type"), (xb or {}).get("type")
        if xa and xb:
            return "the runs raise different exceptions" if P.exc_text(xa) != P.exc_text(xb) else \
                "an exception propagates differently"
        who, t = ("A", ta) if xa else ("B", tb)
        return f"{who} raises {_cut(t or 'an exception', 30)}"
    if d.kind in (K.EXTRA_CALL, K.MISSING_CALL):
        who, other = ("B", "A") if d.kind is K.EXTRA_CALL else ("A", "B")
        callee = P.func(det.get("qual", "")) or "a function"
        return f"{who} calls {_cut(callee, 30)}, {other} does not"
    if d.kind is K.EXTRA_ITERATION:
        cnt = det.get("count")
        return f"{P.side_name(d.side)} runs " + ("extra loop iterations" if cnt and cnt > 1 else "an extra loop iteration")
    if d.kind is K.CONTROL:
        file, line, _bl = P.fork_line(d)
        return f"the runs branch differently at {file}:{line}"
    v = d.vars[0] if d.vars else None
    if v is None:
        return "values differ"
    where = det.get("where")
    if where in ("return", "yield"):
        f = P.func(d.a.qual if d.a else "") or "a function"
        return f"{f} {'returns' if where == 'return' else 'yields'} a different value"
    name = _cut(v.path or v.name, 30)
    if where == "args":
        return f"a call passes a different `{name}`"
    return f"`{name}` differs"


def cut_note(report: DiffReport) -> Optional[str]:
    """A sentence for runs that did not finish (killed by --timeout, stopped
    at --max-steps, or without a trace footer), None when both finished:
    only the recorded prefix is compared, so a difference at the end of the
    shorter run may only be where it was cut, and "identical" means
    "identical as far as recorded"."""
    from forkpoint.report import phrases as P

    cut = []
    for key in ("A", "B"):
        r = report.runs.get(key)
        if r is None:
            continue
        if r.timed_out:
            cut.append(f"{key} timed out after {P.plural(r.steps, 'step')}")
        elif r.truncated:
            cut.append(f"{key} stopped at the step limit ({P.plural(r.steps, 'step')})")
        elif not r.complete:
            cut.append(f"{key} ended without a trace footer after {P.plural(r.steps, 'step')}")
    if not cut:
        return None
    who = "Both runs were" if len(cut) == 2 else "Run " + cut[0][0] + " was"
    return (f"{who} cut short ({'; '.join(cut)}): only the recorded steps are compared, and a difference at "
            f"the end of the shorter run may only be where it was cut.")


def internal_heads(report: DiffReport) -> list:
    """The divergences listed for an internal-only report (summary.internal_only):
    the non-downstream VALUE divergences, one per group (file:line), in report
    order (all divergences when every one is downstream)."""
    out, seen = [], set()
    for d in report.divergences:
        if d.downstream or d.group in seen:
            continue
        seen.add(d.group)
        out.append(d)
    return out or list(report.divergences[:1])


def _fork_clause(d, report: DiffReport) -> str:
    """'take different branches at f.py:20 in classify() (A: else, B: then)'."""
    from forkpoint.report import phrases as P

    K = DivergenceKind
    file, line, bline = P.fork_line(d)
    at = f"{file}:{line}" + (f" (B: line {bline})" if bline else "")
    loc = P.present_loc(d)
    inf = P.in_func(loc)
    at_in = f"{at} {inf}".rstrip()
    det = d.detail or {}
    if d.kind is K.CONTROL:
        tk = det.get("taken") or {}
        bs = (d.detail or {}).get("branch_seq") or {}
        arm_a = _arm(d.a, tk.get("a"), d.a.qual if d.a else "", bs.get("a"))
        arm_b = _arm(d.b, tk.get("b"), d.b.qual if d.b else "", bs.get("b"))
        if arm_a.startswith("goes to ") and arm_b.startswith("goes to "):
            arm_b = arm_b[len("goes "):]
        return f"branch differently at {at_in}: A {arm_a}, B {arm_b}"
    if d.kind in (K.EXTRA_CALL, K.MISSING_CALL):
        who, other = ("B", "A") if d.kind is K.EXTRA_CALL else ("A", "B")
        callee = P.func(det.get("qual", "")) or "a function"
        if P.calls_elsewhere(report, d):
            return f"{who} calls {callee} from {at_in}, where {other} does not (it calls it at another point)"
        return f"{who} calls {callee} from {at_in}, which {other} does not"
    if d.kind is K.EXTRA_ITERATION:
        who = P.side_name(d.side)
        hv = det.get("header_value")
        cnt = det.get("count")
        if cnt and cnt > 1:
            return f"{who} runs a loop at {at_in} ({P.plural(cnt, 'iteration')}) that the other run skips"
        it = f"iteration {det.get('index', '?')}" + (f", {_cut(hv, VERDICT_VALUE_WIDTH)}" if hv else "")
        if P.iteration_reordered(report, d):
            return f"the loop at {at_in} visits its items in another order ({who}: {it})"
        return f"{who} runs an extra iteration of the loop at {at_in} ({it})"
    if d.kind is K.EXCEPTION:
        xa, xb = det.get("a"), det.get("b")
        ea, eb = _cut(P.exc_text(xa), VERDICT_VALUE_WIDTH), _cut(P.exc_text(xb), VERDICT_VALUE_WIDTH)
        if xa and xb and P.exc_text(xa) != P.exc_text(xb):
            return f"the runs raise different exceptions at {at_in}: {ea} (A) vs {eb} (B)"
        if xa and xb:
            return f"both raise {ea} at {at_in}, but it propagates differently"
        who, info = ("A", ea) if xa else ("B", eb)
        frames = det.get("frames") or 0
        fate = (det.get("fate") or {}).get(who.lower())  # where it ended (optional detail)
        unw = P.plural(frames, "frame")
        if fate == "uncaught":
            return f"{who} raises {info} at {at_in}, uncaught: it unwinds {unw} and ends the program with a traceback"
        if fate == "library":
            return (f"{who} raises {info} at {at_in}, which propagates out of the recorded code (unwinding {unw}) "
                    "and is caught by library code")
        if fate == "caught" and frames:
            where = P.func((det.get("caught_in") or {}).get(who.lower(), "")) or "recorded code"
            return f"{who} raises {info} at {at_in}, caught in {where} after unwinding {unw}"
        unwinds = f", unwinding {P.plural(frames, 'frame')}" if det.get("escaped") and frames else \
            " (caught in the same function)" if not det.get("escaped") else ""
        return f"{who} raises {info} at {at_in}{unwinds}"
    if d.kind is K.EXIT:
        return f"exit differently: {_exit_word(det, 'a')} (A) vs {_exit_word(det, 'b')} (B)"
    if d.kind is K.OUTPUT:
        return f"their {det.get('stream', 'stdout')} differs at line {det.get('line')} col {det.get('col')}"
    # VALUE
    where = det.get("where")
    v = d.vars[0] if d.vars else None
    if where == "return":
        val = f": {_short(v.a, VERDICT_VALUE_WIDTH)} (A) vs {_short(v.b, VERDICT_VALUE_WIDTH)} (B)" if v else ""
        return f"{P.func(loc.qual) if loc else 'a function'} returns different values at {at}{val}"
    if where == "yield":
        val = f": {_short(v.a, VERDICT_VALUE_WIDTH)} (A) vs {_short(v.b, VERDICT_VALUE_WIDTH)} (B)" if v else ""
        return f"{P.func(loc.qual) if loc else 'a generator'} yields different values at {at}{val}"
    if v is None:
        return f"values differ at {at_in}"
    name = v.path or v.name
    more = f" (and {P.plural(len(d.vars) - 1, 'more variable')})" if len(d.vars) > 1 else ""
    if where == "args":
        return (f"a call from {at_in} passes a different `{name}`: {_short(v.a, VERDICT_VALUE_WIDTH)} (A) vs "
                f"{_short(v.b, VERDICT_VALUE_WIDTH)} (B){more}")
    return (f"`{name}` differs at {at_in}: {_short(v.a, VERDICT_VALUE_WIDTH)} (A) vs "
            f"{_short(v.b, VERDICT_VALUE_WIDTH)} (B){more}")


def _arm(loc, taken, qual: str, branch_seq=None) -> str:
    """'goes to line 23 (else)' / 'leaves fib()' / 'goes past the block and
    leaves main()' for one CONTROL side (a Loc equal to the branch step: the
    side ran nothing more in the frame)."""
    from forkpoint.report import phrases as P

    word = P.taken_word(taken)
    if loc is None or loc.seq is None or (branch_seq is not None and loc.seq == branch_seq):
        return (f"goes {word} and " if word else "") + f"leaves {P.func(qual) or 'the frame'}"
    return f"goes to line {loc.line}" + (f" ({word})" if word else "")


def _exit_word(det: dict, side: str) -> str:
    code = det.get(side)
    if det.get(f"{side}_truncated"):
        return f"truncated (exit {code})"
    if det.get(f"{side}_complete") is False:
        return "crashed (no footer)"
    return f"exit {code}" if code is not None else "exit unknown"


def narrate(report: DiffReport) -> list[str]:
    """Additional sentences: the fork chain sentence (if a chain exists),
    the rejoin sentence ('Rejoins at report.py:77 after 7 divergent steps.
    2 more divergence regions.'), the output sentence ('Output differs at
    stdout line 9 col 14: ...'), exit codes when they differ.

    Order: chain sentence, rejoin/regions, output, exit, totals. Empty when
    there is no divergence."""
    from forkpoint.report import phrases as P

    K = DivergenceKind
    out: list[str] = []
    if not report.divergences:
        return out
    chain = report.chains.get("fork") if report.chains else None
    if chain is not None:
        sent = chain_sentence(chain, report)
        if sent:
            out.append(sent)
    fork = report.fork
    if report.summary.internal_only:
        items = []
        for d in internal_heads(report)[:8]:
            v = d.vars[0] if d.vars else None
            file, line, _bl = P.fork_line(d)
            items.append(f"`{v.path or v.name}` at {file}:{line}" if v is not None else f"{file}:{line}")
        more = len(internal_heads(report)) - len(items)
        out.append("Differences that reach no output, exit code or top-level return: "
                   + ", ".join(items) + (f" and {P.num(more)} more" if more > 0 else "")
                   + (". The exit status is 1 (--strict)." if (report.options or {}).get("strict")
                      else ". The exit status is 0 (--strict makes it 1)."))
    rj = P.rejoin_sentence(report) if not report.summary.internal_only else ""
    if rj:
        out.append(rj)
    of = report.summary.output_fork_obj
    if of is not None:
        out.append(_output_sentence(of))
    elif not any(d.kind is K.OUTPUT for d in report.divergences):
        out.append("Output (stdout and stderr) is identical in both runs.")
    ra, rb = report.runs.get("A"), report.runs.get("B")
    exit_div = next((d for d in report.divergences if d.kind is K.EXIT), None)
    if exit_div is not None and (fork is None or fork.id != exit_div.id):
        out.append(f"Exit status differs: {_exit_word(exit_div.detail, 'a')} (A) vs "
                   f"{_exit_word(exit_div.detail, 'b')} (B).")
    elif exit_div is None and ra is not None and rb is not None and ra.exit is not None and ra.exit == rb.exit:
        out.append(f"Both runs exit with code {ra.exit}.")
    n = len(report.divergences)
    down = sum(1 for d in report.divergences if d.downstream)
    tail = f", {_num_downstream(down)}" if down else ""
    out.append(f"{P.plural(n, 'divergence')} in total ({P.counts_text(report.summary.counts)}){tail}.")
    return out


def _num_downstream(n: int) -> str:
    from forkpoint.report import phrases as P

    return f"{P.num(n)} of them downstream of an earlier difference"


def _output_sentence(of) -> str:
    from forkpoint.report import phrases as P

    a, col, la, ra = P.excerpt(of.a_text, of.col, 48)
    b, _, lb, rb = P.excerpt(of.b_text, of.col, 48)
    ta = ("…" if la else "") + visible_ws(repr(a)) + ("…" if ra else "")
    tb = ("…" if lb else "") + visible_ws(repr(b)) + ("…" if rb else "")
    return f"Output differs at {of.stream} line {of.line} col {of.col}: {ta} (A) vs {tb} (B)."


def chain_sentence(chain: CausalChain, report: DiffReport) -> str:
    """Sentence explaining a causal chain from start to origin.

    Two parts: what happens at the chain's start (the headline fork for the
    'fork' chain, the group head for 'group:<id>', else the first link) plus
    "because `v` is X (A) vs Y (B)" from the first later link that carries a
    differing variable; then "Origin (file:line, `statement`): <label>."
    (or a note that the chain was cut short). Examples:

      "The branch at fx_branch.py:20 goes differently (`x > 10` is False in
       A, True in B) because `x` is 5 (A) vs 15 (B). Origin (fx_branch.py:28,
       `x = int(sys.argv[1])`): command-line argument sys.argv[1]."
      "`line` is 'rate=0.20␤' (A) vs 'rate=0.25␤' (B) at fx_value.py:28.
       Origin (fx_value.py:28, `line = fh.readline()`): read from rate.cfg
       line 1."

    Pure function of the report (stable for golden tests); "" for an empty
    chain."""
    steps = list(chain.steps)
    if not steps and chain.origin is None:
        return ""
    div = _chain_div(chain, report)
    first = steps[0] if steps else None
    lead_var = None
    if div is not None and div.kind is DivergenceKind.VALUE and div.vars:
        lead_var = div.vars[0].name
    elif first is not None and first.var:
        lead_var = first.var
    why = next((s for s in steps[1:] if s.var and (s.a is not None or s.b is not None) and s.var != lead_var),
               None)
    opening = _chain_opening(div, first)
    parts = []
    if opening:
        because = f" because `{why.path or why.var}` is {_short(why.a)} (A) vs {_short(why.b)} (B)" if why else ""
        parts.append(f"{opening}{because}.")
    o = chain.origin
    if o is not None:
        stmt = _origin_stmt(chain, report)
        where = [f"{o.file}:{o.line}"] if o.file and o.line else []
        if stmt:
            where.append(f"`{stmt}`")
        parts.append("Origin" + (f" ({', '.join(where)})" if where else "") + f": {o.label}.")
    elif chain.truncated:
        parts.append(f"The chain was cut after {len(steps)} steps before reaching its origin.")
    return " ".join(parts)


def _chain_div(chain: CausalChain, report: DiffReport):
    """The divergence a chain explains ('fork' / 'group:<id>'), else None."""
    if chain.key == "fork":
        return report.fork
    if chain.key.startswith("group:"):
        try:
            i = int(chain.key.split(":", 1)[1])
        except ValueError:
            return None
        return next((d for d in report.divergences if d.id == i), None)
    return None


#: longest value display in the one-line verdict (longer ones are cut with "…")
VERDICT_VALUE_WIDTH = 60


def _cut(s: str, width: int) -> str:
    """``s`` bounded to ``width`` characters (cut with "…")."""
    s = str(s or "")
    return s if len(s) <= width else s[:width - 1] + "…"


def _short(enc, width: int = 40) -> str:
    s = show_value(enc)
    return s if len(s) <= width else s[:width - 1] + "…"


def _chain_opening(d, first) -> str:
    """What happens at the start of a chain, without the 'because' part."""
    from forkpoint.report import phrases as P

    K = DivergenceKind
    if d is not None and d.kind not in (K.OUTPUT, K.EXIT):
        det = d.detail or {}
        file, line, _bl = P.fork_line(d)
        at = f"{file}:{line}"
        if d.kind is K.CONTROL:
            cond = det.get("cond") or {}
            test = det.get("test") or ""
            ca, cb = cond.get("a"), cond.get("b")
            test_b = det.get("test_b") or ""
            if test and test_b and ca is not None and cb is not None and ca != cb:
                how = f" (`{test}` is {ca} in A, the edited `{test_b}` is {cb} in B)"
            elif test and ca is not None and cb is not None and ca != cb:
                how = f" (`{test}` is {ca} in A, {cb} in B)"
            else:
                tk = det.get("taken") or {}
                wa, wb = P.taken_word(tk.get("a")), P.taken_word(tk.get("b"))
                how = f" (A: {wa}, B: {wb})" if wa and wb else ""
            return f"The branch at {at} goes differently{how}"
        if d.kind in (K.EXTRA_CALL, K.MISSING_CALL):
            who = "B" if d.kind is K.EXTRA_CALL else "A"
            return f"{who} calls {P.func(det.get('qual', '')) or 'a function'} from {at}"
        if d.kind is K.EXTRA_ITERATION:
            who = P.side_name(d.side)
            cnt = det.get("count")
            if cnt and cnt > 1:
                return f"{who} runs the loop at {at} ({P.plural(cnt, 'iteration')}) that the other run skips"
            return f"{who} runs an extra iteration of the loop at {at}"
        if d.kind is K.EXCEPTION:
            xa, xb = det.get("a"), det.get("b")
            if xa and xb:
                return f"The runs raise {P.exc_text(xa)} (A) vs {P.exc_text(xb)} (B) at {at}"
            who, info = ("A", xa) if xa else ("B", xb)
            return f"{who} raises {(info or {}).get('type') or 'an exception'} at {at}"
        # VALUE
        v = d.vars[0] if d.vars else None
        where = det.get("where")
        if v is None:
            return f"Values differ at {at}"
        name = v.path or v.name
        if where == "args":
            return f"`{name}` is passed as {_short(v.a)} (A) vs {_short(v.b)} (B) at {at}"
        if where in ("return", "yield"):
            verb = "returns" if where == "return" else "yields"
            loc = P.present_loc(d)
            who = P.func(loc.qual) if loc is not None else ""
            return f"{who or 'The function'} {verb} {_short(v.a)} (A) vs {_short(v.b)} (B) at {at}"
        return f"`{name}` is {_short(v.a)} (A) vs {_short(v.b)} (B) at {at}"
    if first is None:
        return ""
    at = f"{first.file}:{first.line}"
    only = f" (in {first.side.upper()} only)" if first.side in ("a", "b") else ""
    if first.var and (first.a is not None or first.b is not None):
        return f"`{first.path or first.var}` is {_short(first.a)} (A) vs {_short(first.b)} (B) at {at}"
    note = f" (`{first.note}`)" if first.note else ""
    if first.edge.value == "control":
        return f"The branch at {at}{note} goes differently"
    if d is not None and d.kind in (DivergenceKind.OUTPUT, DivergenceKind.EXIT) or first.edge.value == "data":
        return f"The output written at {at}{note}{only} differs"
    return f"The step at {at}{note}{only} differs"


def _origin_stmt(chain: CausalChain, report: DiffReport) -> str:
    """Source text of the origin statement (from the chain's last link when it
    is on the origin line, else from the report's embedded files)."""
    o = chain.origin
    for s in reversed(chain.steps):
        if s.file == o.file and s.line == o.line and s.note:
            return s.note
    src = (report.files.get(o.file) or {}).get("A") if report.files else None
    if isinstance(src, str) and o.line:
        lines = src.splitlines()
        if 0 < o.line <= len(lines):
            text = lines[o.line - 1].strip()
            if "#" in text:  # drop a trailing comment (best effort, outside quotes)
                q = None
                for i, c in enumerate(text):
                    if q:
                        if c == q:
                            q = None
                    elif c in "'\"":
                        q = c
                    elif c == "#":
                        text = text[:i].rstrip()
                        break
            return text if len(text) <= 80 else text[:79] + "…"
    return ""
