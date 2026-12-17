"""Optional Claude explanation of a divergence. SPEC 7.

FROZEN INTERFACE.

Rules (SPEC 7, binding for the implementer):
  * ``anthropic`` is imported LAZILY inside functions of this module only;
    nothing else in forkpoint imports it. Missing SDK -> ExplainError with
    message 'pip install "forkpoint[explain]"' and exit code 2.
  * Before writing the client code the implementer MUST read the claude-api
    skill's python/claude-api/README.md and must not guess SDK signatures.
  * Model DEFAULT_MODEL ('claude-opus-5-5', --model overrides), official
    Python SDK, adaptive thinking, output_config.effort="medium" set
    explicitly, output_config.format = JSON schema RESULT_SCHEMA, streaming
    with get_final_message(), server-side fallbacks fallbacks="default" with
    beta 'server-side-fallback-2026-07-01'. Check stop_reason first:
    'refusal' -> ExplainError('the model declined to explain this report').
  * Auth: SDK zero-arg client (ANTHROPIC_API_KEY or `ant auth login`).
    Missing credentials -> one-line hint, exit 2.
  * Payload (privacy): ONLY the digest built by build_payload. --dry-run
    prints exactly that JSON and makes no request. --redact replaces string
    literals and values with type shapes.
  * Tests never hit the network: the client is injectable (``client=``).
  * Callers: ``forkpoint explain`` (``main``) and, for run/diff/flaky/git with
    --explain, ``pipeline.maybe_explain(report, options)``, which calls
    ``explain_report(report, model=options.model, redact=options.redact)``
    between analyze and emit. Failures never abort the diff there.

Result dict (stored as DiffReport.explain):
  {"model": str, "summary": str, "hypothesis": str, "fix": str,
   "confidence": "low"|"medium"|"high", "steps": [{"seq": {"a","b"}, "why"}]}

Implementation notes:

* The request (``request_params``): ``client.beta.messages.stream(model=...,
  max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, messages=[one user message
  whose text is payload_text(build_payload(...))], thinking={"type":
  "adaptive"}, output_config={"effort": "medium", "format": {"type":
  "json_schema", "schema": RESULT_SCHEMA}})`` plus, for models with
  server-side fallback (``FALLBACK_MODELS`` prefixes), ``betas=[FALLBACK_BETA],
  fallbacks="default"``; then ``stream.get_final_message()``.
* ``model`` in the result is the model that actually answered (a fallback
  may serve the request), falling back to the requested model.
* The text read is the text after the last ``fallback`` content block (a
  mid-stream fallback keeps the declined partial before it).
* Exit codes of ExplainError: 2 for missing SDK / credentials, refusals,
  unusable reports and unusable answers; 3 when the API call itself fails
  (network, rate limit, server error), like other run failures.
* The digest (``build_payload``) is a pure, deterministic function of the
  report: it contains the verdict, counts, the fork divergence, the fork's
  causal chain and origin, the first output difference, up to
  OTHER_DIVERGENCES other divergences (locations and variable names only),
  the run commands (interpreter reduced to its file name; no cwd, root or
  environment besides PYTHONHASHSEED / FORKPOINT_RUN_INDEX) and exit codes,
  and +-SOURCE_CONTEXT source lines around every fork/chain/origin line
  (from ``report.files``; lines of interest marked ``>>``). Every value is
  truncated to VALUE_TRUNC characters. No traces, no full stdout/stderr.
* ``--redact``: every value becomes a type shape (``<str len=5>``, ``<int>``,
  ``<dict>``), output texts and exception messages become ``<str len=N>``,
  string literals in source lines become ``"<str>"`` and comments
  ``# <comment>``, the verdict and narrative are regenerated from a copy of
  the report whose values are shapes (``_redacted_doc``) and every prose
  field (verdict, narrative, notes, labels, warnings) is scrubbed of the
  report's value displays (``scrub_values``); quoted strings in prose become
  ``<str>``, and command arguments other than the script and ``-`` options
  become ``<arg>`` (a script outside the run's root/cwd keeps its file name
  only). In every digest, arguments that are paths inside the run's root or
  cwd are made relative to it.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import textwrap
from pathlib import Path
from typing import Any, Optional

from forkpoint.config import DEFAULT_MODEL, Options
from forkpoint.report.model import DiffReport

#: JSON schema of the structured model output (summary, hypothesis,
#: suggested_fix, confidence, cited_steps) -- mapped to the result dict above.
#: Nullable fields use ``anyOf`` (not ``"type": [..., "null"]`` arrays), the
#: form structured outputs accept.
RESULT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "hypothesis": {"type": "string"},
        "suggested_fix": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "cited_steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"a": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                               "b": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                               "why": {"type": "string"}},
                "required": ["a", "b", "why"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "hypothesis", "suggested_fix", "confidence", "cited_steps"],
    "additionalProperties": False,
}

VALUE_TRUNC = 120
SOURCE_CONTEXT = 12

#: digest format version (bump when the payload shape changes)
PAYLOAD_VERSION = 1
#: other divergences listed in the digest (locations and names only)
OTHER_DIVERGENCES = 8
#: cap on source lines in the digest (all snippets together)
SOURCE_LINES_CAP = 400
#: streaming request: thinking tokens count toward max_tokens
MAX_TOKENS = 32000
EFFORT = "medium"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
#: model id prefixes with server-side refusal fallbacks (fallbacks="default")
FALLBACK_MODELS = ("claude-opus-5", "claude-fable-5", "claude-mythos-5", "claude-sonnet-5-5")

INSTALL_HINT = 'Claude explanations need the anthropic SDK: pip install "forkpoint[explain]"'
CREDENTIALS_HINT = ("no Anthropic credentials found: run `ant auth login` (or set ANTHROPIC_API_KEY), "
                    "then try again")

SYSTEM_PROMPT = """\
You are a senior Python debugger. forkpoint recorded two runs of the same program \
(run A and run B), aligned them step by step and found where they first diverged. \
The user message is forkpoint's JSON digest of that report: the verdict, the first \
divergence ("fork"), its causal chain from the divergence back to where the \
difference entered the program ("chain", newest first, then "origin"), the first \
output difference, the commands and exit codes, and numbered source lines around \
the relevant lines (lines of interest are marked ">>").

Explain why the runs diverged, for a developer who has the code open:
- summary: two or three sentences on what differs between the runs and where it starts.
- hypothesis: the most likely root cause, tied to the origin and the chain. Say so \
when the digest is not enough to be sure.
- suggested_fix: a concrete change (name the file and line; a short code snippet is \
welcome). If the divergence is expected behaviour, say what to mask or pin instead.
- confidence: low, medium or high.
- cited_steps: the steps of the digest that support your explanation, using the \
"seq" numbers it gives for run A ("a") and run B ("b"); null for a side without one.

Values may be truncated; with "redacted": true they are replaced by type shapes such \
as <str len=5>. Base the explanation only on the digest."""


class ExplainError(Exception):
    """User-facing failure (missing SDK, no credentials, refusal, bad report)."""

    def __init__(self, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ===================================================================== payload
def _trunc(s: str, n: int = VALUE_TRUNC) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


_NUM = re.compile(r"[+-]?(\d[\d_]*\.?\d*([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?|inf|nan)j?")
_QUOTED = re.compile(r"""[rRbBuUfF]{0,2}("[^"\\\n]*(?:\\.[^"\\\n]*)*"|'[^'\\\n]*(?:\\.[^'\\\n]*)*')""")


def shape(enc: Any) -> Any:
    """Type shape of an enc (``--redact``): ``<str len=5>``, ``<int>``,
    ``<float>``, ``<bool>``, ``None``, ``<bytes len=3>``, ``<list>``
    (containers/instances: their typetag)."""
    if enc is None:
        return None
    if isinstance(enc, list):
        tag = enc[2] if len(enc) > 2 and isinstance(enc[2], str) and enc[2] else "object"
        return f"<{tag}>"
    s = str(enc)
    if s == "None":
        return "None"
    if s in ("True", "False"):
        return "<bool>"
    m = re.fullmatch(r"([rRbBuU]{0,2})('|\")(.*)\2", s, re.S)
    if m:
        kind = "bytes" if "b" in m.group(1).lower() else "str"
        try:
            import ast

            n = len(ast.literal_eval(s))
        except Exception:
            n = len(m.group(3))
        return f"<{kind} len={n}>"
    if re.fullmatch(r"[+-]?\d[\d_]*", s):
        return "<int>"
    if _NUM.fullmatch(s):
        return "<complex>" if s.endswith("j") else "<float>"
    return "<value>"


def _value(enc: Any, redact: bool) -> Any:
    """An enc in the digest: the (truncated) repr, or ``{"repr", "type"}``
    for containers/instances; its shape with ``redact``."""
    if redact:
        return shape(enc)
    if enc is None:
        return None
    if isinstance(enc, list):
        disp = enc[0] if enc and isinstance(enc[0], str) else str(enc)
        tag = enc[2] if len(enc) > 2 else ""
        return {"repr": _trunc(disp), "type": tag}
    return _trunc(str(enc))


def _text_shape(s: Any) -> Any:
    return f"<str len={len(s)}>" if isinstance(s, str) else s


def redact_prose(s: str) -> str:
    """Quoted strings in free text -> ``<str>``."""
    return _QUOTED.sub("<str>", s)


def _prose(s: Any, redact: bool) -> Any:
    if not isinstance(s, str):
        return s
    return _trunc(redact_prose(s) if redact else s, 400)


def redact_source(text: str) -> str:
    """Replace every string literal (incl. f-strings and docstrings) by
    ``"<str>"`` and the text of every comment by ``# <comment>``, keeping the
    line structure (multi-line literals keep their
    newlines so line numbers stay valid). Falls back to a per-line regex when
    the text does not tokenize."""
    import tokenize

    lines = text.splitlines(keepends=True)
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln))

    def off(pos):
        r, c = pos
        return starts[r - 1] + c if r - 1 < len(starts) else len(text)

    spans = []
    fs_names = {getattr(tokenize, n) for n in ("FSTRING_START", "TSTRING_START") if hasattr(tokenize, n)}
    fe_names = {getattr(tokenize, n) for n in ("FSTRING_END", "TSTRING_END") if hasattr(tokenize, n)}
    try:
        depth, fstart = 0, None
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in fs_names:
                if depth == 0:
                    fstart = tok.start
                depth += 1
            elif tok.type in fe_names:
                depth -= 1
                if depth == 0 and fstart is not None:
                    spans.append((off(fstart), off(tok.end)))
            elif tok.type == tokenize.STRING and depth == 0:
                spans.append((off(tok.start), off(tok.end)))
            elif tok.type == tokenize.COMMENT and depth == 0:
                # comments are free text (credentials, names, tickets): only the marker stays
                spans.append((off(tok.start), off(tok.end), "# <comment>" if tok.string.strip("#").strip() else "#"))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return "".join(_QUOTED.sub('"<str>"', ln) for ln in lines)
    out, pos = [], 0
    for span in spans:
        a, b = span[0], span[1]
        out.append(text[pos:a])
        out.append(span[2] if len(span) > 2 else '"<str>"' + "\n" * text.count("\n", a, b))
        pos = b
    out.append(text[pos:])
    return "".join(out)


#: detail keys whose string values are program data (not source text or analysis words)
_DATA_KEYS = ("msg", "a_text", "b_text", "text", "header_value", "value")


def _redact_detail(obj: Any, key: str = "") -> Any:
    if isinstance(obj, dict):
        return {k: _redact_detail(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_detail(v, key) for v in obj]
    if isinstance(obj, str):
        if key in _DATA_KEYS:
            return _text_shape(obj)
        return _trunc(redact_prose(obj))
    return obj


def _trunc_detail(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _trunc_detail(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_trunc_detail(v) for v in obj]
    if isinstance(obj, str):
        return _trunc(obj)
    return obj


def _loc(loc: Optional[dict]) -> Optional[dict]:
    if not loc:
        return None
    return {"seq": loc.get("seq"), "file": loc.get("file", ""), "line": loc.get("line", 0),
            "qual": loc.get("qual", ""), "ei": loc.get("ei", "")}


def _rel_arg(arg: str, bases: list) -> str:
    """An absolute path inside one of ``bases`` (root, cwd) made relative to
    it ('/'-separated), so the digest carries no user / directory names."""
    norm = arg.replace("\\", "/")
    if not re.match(r"^([A-Za-z]:/|/)", norm):
        return arg

    def spellings(p: str) -> list:
        # as typed, then resolved: the bases are real paths (getcwd, realpath'd
        # root) while an argument may go through a symlink (/var -> /private/var
        # on macOS, a junction or 8.3 name on Windows)
        out = [p]
        try:
            r = os.path.realpath(p).replace("\\", "/").rstrip("/")
            if r and r not in out:
                out.append(r)
        except (OSError, ValueError):
            pass
        return out

    key = lambda p: os.path.normcase(p).replace("\\", "/")  # noqa: E731
    for cand in spellings(norm):
        for base in bases:
            b = str(base or "").replace("\\", "/").rstrip("/")
            if not b:
                continue
            for bb in spellings(b):
                if key(cand).startswith(key(bb) + "/"):
                    return cand[len(bb) + 1:]
    return arg


_ENV_WORD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


def _cmd(cmd: list, redact: bool, bases: Optional[list] = None) -> list:
    words = [str(w) for w in (cmd or [])]
    out = []
    while words and _ENV_WORD.match(words[0]):  # leading NAME=value words (run's environment)
        name, value = _ENV_WORD.match(words.pop(0)).groups()  # type: ignore[union-attr]
        out.append(f"{name}=<value>" if redact else _trunc(f"{name}={value}"))
    for i, arg in enumerate(words):
        if i == 0:
            arg = re.split(r"[\\/]", arg)[-1]  # interpreter: file name only (no user paths)
        else:
            arg = _rel_arg(arg, bases or [])
            if redact and i == 1 and arg.endswith(".py") and re.match(r"^([A-Za-z]:[\\/]|[\\/])", arg):
                arg = re.split(r"[\\/]", arg)[-1]  # a script outside root/cwd: its name only
            elif redact and arg.startswith("-") and "=" in arg:
                arg = arg.split("=", 1)[0] + "=<value>"  # --token=secret: keep the option name only
            elif redact and not arg.startswith("-") and not (i == 1 and arg.endswith(".py")):
                arg = "<arg>"
        out.append(_trunc(arg))
    return out


def _run(run: Optional[dict], redact: bool) -> dict:
    run = run or {}
    env = {k: v for k, v in (run.get("env") or {}).items() if k in ("PYTHONHASHSEED", "FORKPOINT_RUN_INDEX")}
    bases = [run.get("root"), run.get("cwd")]
    return {"label": run.get("label", ""),
            "cmd": _cmd(run.get("original_cmd") or run.get("cmd") or [], redact, bases),
            "exit": run.get("exit"), "steps": run.get("steps", 0), "seed": run.get("seed"),
            "truncated": bool(run.get("truncated")), "complete": bool(run.get("complete", True)),
            "timed_out": bool(run.get("timed_out")), "env": env}


def _divergence(d: dict, redact: bool, *, full: bool) -> dict:
    out = {"id": d.get("id"), "kind": d.get("kind"), "side": d.get("side"), "a": _loc(d.get("a")),
           "b": _loc(d.get("b")), "group": d.get("group", "")}
    if full:
        out["vars"] = []
        for v in d.get("vars") or []:
            item = {"name": v.get("name"), "a": _value(v.get("a"), redact), "b": _value(v.get("b"), redact)}
            if v.get("path"):
                item["path"] = v["path"]
            out["vars"].append(item)
        out["downstream"] = bool(d.get("downstream"))
        detail = d.get("detail") or {}
        out["detail"] = _redact_detail(detail) if redact else _trunc_detail(detail)
        out["note"] = _prose(d.get("note", ""), redact)
    else:
        out["vars"] = [v.get("name") for v in d.get("vars") or []]
    return out


def _chain(items: list, redact: bool) -> tuple:
    steps, origin, truncated = [], None, False
    for it in items or []:
        if "origin" in it:
            origin = {"origin": it.get("origin"), "label": _prose(it.get("label", ""), redact),
                      "file": it.get("file", ""), "line": it.get("line", 0), "side": it.get("side"),
                      "seq": it.get("seq"),
                      "detail": _redact_detail(it.get("detail") or {}) if redact else _trunc_detail(
                          it.get("detail") or {})}
            for k in ("b_line", "b_file"):
                if k in it:
                    origin[k] = it[k]
        elif it.get("truncated"):
            truncated = True
        else:
            st = {"side": it.get("side"), "seq": it.get("seq"), "file": it.get("file", ""),
                  "line": it.get("line", 0), "var": it.get("var"), "a": _value(it.get("a"), redact),
                  "b": _value(it.get("b"), redact), "edge": it.get("edge"), "note": _prose(it.get("note", ""), redact)}
            for k in ("path", "b_line", "b_file"):
                if k in it:
                    st[k] = it[k]
            steps.append(st)
    return steps, origin, truncated


def _interest(doc: dict, fork: Optional[dict], chain_items: list) -> dict:
    """{(file, rev): set(lines)}; rev 'A' or 'B' (B only when B's text differs)."""
    out: dict = {}

    def add(file, line, rev):
        if file and isinstance(line, int) and line > 0:
            out.setdefault((file, rev), set()).add(line)

    if fork:
        for side, rev in (("a", "A"), ("b", "B")):
            loc = fork.get(side) or {}
            add(loc.get("file"), loc.get("line"), rev)
    for it in chain_items or []:
        if it.get("truncated"):
            continue
        side = it.get("side")
        if side == "b":
            add(it.get("file"), it.get("line"), "B")
        else:
            add(it.get("file"), it.get("line"), "A")
            if side == "both":
                add(it.get("b_file") or it.get("file"), it.get("b_line") or it.get("line"), "B")
    return out


def _sources(doc: dict, interest: dict, redact: bool) -> list:
    files = doc.get("files") or {}
    snippets = []
    budget = SOURCE_LINES_CAP
    # B lines of a file whose B text is null (same as A) are shown in the A snippet
    merged: dict = {}
    for (file, rev), lines in interest.items():
        texts = files.get(file) or {}
        if rev == "B" and texts.get("B") is None:
            rev = "A"
        merged.setdefault((file, rev), set()).update(lines)
    for (file, rev) in sorted(merged):
        texts = files.get(file) or {}
        text = texts.get(rev)
        if text is None:
            continue
        if redact:
            text = redact_source(text)
        src = text.splitlines()
        marks = merged[(file, rev)]
        ranges = []
        for ln in sorted(marks):
            lo, hi = max(1, ln - SOURCE_CONTEXT), min(len(src), ln + SOURCE_CONTEXT)
            if ranges and lo <= ranges[-1][1] + 1:
                ranges[-1][1] = max(ranges[-1][1], hi)
            else:
                ranges.append([lo, hi])
        width = len(str(len(src)))
        for lo, hi in ranges:
            if budget <= 0:
                break
            hi = min(hi, lo + budget - 1)
            body = "\n".join(f"{'>>' if n in marks else '  '}{n:>{width}} | {_trunc(src[n - 1], 240)}"
                             for n in range(lo, hi + 1))
            budget -= hi - lo + 1
            label = "both" if rev == "A" and texts.get("B") is None else rev
            snippets.append({"file": file, "rev": label, "first": lo, "last": hi, "text": body})
    return snippets


def _redacted_doc(doc: dict) -> dict:
    """A copy of a report JSON with every runtime value replaced by its type
    shape (vars, chain values, exception messages, output texts, loop header
    values), from which the prose is regenerated for ``--redact``."""
    import copy

    d = copy.deepcopy(doc)
    for div in d.get("divergences") or []:
        for v in div.get("vars") or []:
            for k in ("a", "b"):
                if v.get(k) is not None:
                    v[k] = shape(v[k])
        if isinstance(div.get("detail"), dict):
            div["detail"] = _redact_detail(div["detail"])
    for items in (d.get("chains") or {}).values():
        for it in items or []:
            for k in ("a", "b"):
                if it.get(k) is not None and "origin" not in it:
                    it[k] = shape(it[k])
            if isinstance(it.get("detail"), dict):
                it["detail"] = _redact_detail(it["detail"])
    summ = d.get("summary") or {}
    of = summ.get("output_fork")
    if isinstance(of, dict):
        for k in ("a_text", "b_text"):
            of[k] = _text_shape(of.get(k, ""))
    if isinstance(summ.get("root"), dict) and isinstance(summ["root"].get("detail"), dict):
        summ["root"]["detail"] = _redact_detail(summ["root"]["detail"])
    for stream in (d.get("output") or {}).values():
        if isinstance(stream, dict):
            for k in ("A", "B"):
                if isinstance(stream.get(k), str):
                    stream[k] = _text_shape(stream[k])
    return d


def _runtime_values(doc: dict) -> list:
    """Display strings of the runtime values in a report (longest first):
    what the ``--redact`` prose must not contain."""
    vals: set = set()

    def add(enc: Any) -> None:
        if isinstance(enc, list):
            enc = enc[0] if enc and isinstance(enc[0], str) else None
        if not isinstance(enc, str) or enc in ("None", "True", "False"):
            return
        enc = enc.strip()
        if len(enc) >= 3:
            vals.add(enc)
        m = re.fullmatch(r"[rRbBuU]{0,2}(['\"])(.*)\1", enc, re.S)
        if m and len(m.group(2)) >= 3:
            vals.add(m.group(2))

    def walk_detail(obj: Any, key: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk_detail(v, k)
        elif isinstance(obj, list):
            for v in obj:
                walk_detail(v, key)
        elif isinstance(obj, str) and key in _DATA_KEYS:
            add(obj)

    for div in doc.get("divergences") or []:
        for v in div.get("vars") or []:
            add(v.get("a"))
            add(v.get("b"))
        walk_detail(div.get("detail") or {})
    for items in (doc.get("chains") or {}).values():
        for it in items or []:
            if "origin" not in it:
                add(it.get("a"))
                add(it.get("b"))
            walk_detail(it.get("detail") or {})
    return sorted(vals, key=lambda v: (-len(v), v))


def scrub_values(text: str, values: list) -> str:
    """Every whole-token occurrence of a runtime value display in ``text``
    replaced by its shape (``48213908`` -> ``<int>``)."""
    for v in values:
        if v in text:
            pat = re.compile(r"(?<![\w.])" + re.escape(v) + r"(?![\w])")
            text = pat.sub(str(shape(v)).replace("\\", "\\\\"), text)
    return text


def _redacted_prose(report: DiffReport, doc: dict) -> tuple:
    """(verdict, narrative) regenerated from the redacted report copy, or
    None when that is not possible (the stored prose is scrubbed instead)."""
    try:
        from forkpoint.report import narrate

        red = DiffReport.from_json(_redacted_doc(doc))
        return narrate.verdict(red), list(narrate.narrate(red))
    except Exception:
        return None


def build_payload(report: DiffReport, *, redact: bool = False) -> dict:
    """The digest sent to the model: verdict, fork divergence, chain steps
    (file:line, var names, values truncated to VALUE_TRUNC chars), +-SOURCE_CONTEXT
    source lines around each chain/fork line (from report.files), run commands
    and exit codes. No traces, no full stdout. Deterministic."""
    doc = report.to_json()
    summ = doc.get("summary") or {}
    divs = doc.get("divergences") or []
    fork_ref = summ.get("fork")
    fork = None
    if isinstance(fork_ref, dict) and isinstance(fork_ref.get("id"), int) and 0 <= fork_ref["id"] < len(divs):
        fork = divs[fork_ref["id"]]
    elif divs:
        fork = divs[0]
    chain_items = (doc.get("chains") or {}).get("fork") or []
    steps, origin, truncated = _chain(chain_items, redact)
    if origin is None and summ.get("root"):
        _s, origin, _t = _chain([summ["root"]], redact)
    others = [d for d in divs if fork is None or d.get("id") != fork.get("id")]
    others.sort(key=lambda d: (bool(d.get("downstream")), d.get("id", 0)))
    ofork = summ.get("output_fork")
    if ofork:
        of = {"stream": ofork.get("stream"), "line": ofork.get("line"), "col": ofork.get("col"),
              "a_seq": ofork.get("a_seq"), "b_seq": ofork.get("b_seq"),
              "a_text": _text_shape(ofork.get("a_text", "")) if redact else _trunc(ofork.get("a_text", "")),
              "b_text": _text_shape(ofork.get("b_text", "")) if redact else _trunc(ofork.get("b_text", ""))}
    else:
        of = None
    runs = doc.get("runs") or {}
    payload = {
        "forkpoint_digest": PAYLOAD_VERSION,
        "mode": doc.get("mode"),
        "redacted": bool(redact),
        "runs": {"A": _run(runs.get("A"), redact), "B": _run(runs.get("B"), redact)},
        "verdict": _prose(summ.get("verdict", ""), redact),
        "narrative": [_prose(s, redact) for s in summ.get("narrative") or []],
        "counts": dict(summ.get("counts") or {}),
        "identical_prefix": summ.get("identical_prefix", 0),
        "match_ratio": summ.get("match_ratio"),
        "warnings": [_prose(s, redact) for s in summ.get("warnings") or []],
        "fork": _divergence(fork, redact, full=True) if fork else None,
        "chain": steps,
        "chain_truncated": truncated,
        "origin": origin,
        "output_fork": of,
        "other_divergences": [_divergence(d, redact, full=False) for d in others[:OTHER_DIVERGENCES]],
        "more_divergences": max(0, len(others) - OTHER_DIVERGENCES),
        "sources": _sources(doc, _interest(doc, fork, chain_items), redact),
    }
    if redact:
        # prose quotes runtime values ("`pin` is 48213907 (A) vs 48213908 (B)"): regenerate it
        # from type shapes, then scrub any value display still present in free text
        values = _runtime_values(doc)
        if divs and summ.get("verdict"):
            rebuilt = _redacted_prose(report, doc)
            if rebuilt is not None:
                payload["verdict"] = _prose(rebuilt[0], True)
                if summ.get("narrative"):
                    payload["narrative"] = [_prose(x, True) for x in rebuilt[1]]
        _scrub_payload(payload, values)
    return payload


def _scrub_payload(obj: Any, values: list, key: str = "") -> Any:
    """Apply ``scrub_values`` in place to the prose of a redacted payload."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and k in ("verdict", "note", "label"):
                obj[k] = scrub_values(v, values)
            elif k in ("narrative", "warnings") and isinstance(v, list):
                obj[k] = [scrub_values(x, values) if isinstance(x, str) else x for x in v]
            elif isinstance(v, (dict, list)) and k != "sources":
                _scrub_payload(v, values, k)
    elif isinstance(obj, list):
        for v in obj:
            _scrub_payload(v, values, key)
    return obj


def payload_text(payload: dict) -> str:
    """The exact text of the user message (and of ``--dry-run``)."""
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ===================================================================== request
def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def uses_fallbacks(model: str) -> bool:
    return any(model.startswith(p) for p in FALLBACK_MODELS)


def request_params(report: DiffReport, *, model: str = DEFAULT_MODEL, redact: bool = False) -> dict:
    """Keyword arguments of ``client.beta.messages.stream``."""
    params = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": payload_text(build_payload(report, redact=redact))}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": RESULT_SCHEMA}},
    }
    if uses_fallbacks(model):
        params["betas"] = [FALLBACK_BETA]
        params["fallbacks"] = "default"
    return params


def parse_result(message: Any, model: str) -> dict:
    """Validate the final message (stop_reason, JSON content) -> result dict."""
    stop = _get(message, "stop_reason")
    if stop == "refusal":
        details = _get(message, "stop_details")
        cat = _get(details, "category") if details is not None else None
        raise ExplainError("the model declined to explain this report" + (f" ({cat})" if cat else ""))
    if stop == "max_tokens":
        raise ExplainError("the explanation was cut off (max_tokens); try again", 3)
    blocks = list(_get(message, "content") or [])
    last_fb = max((i for i, b in enumerate(blocks) if _get(b, "type") == "fallback"), default=-1)
    text = "".join(_get(b, "text") or "" for b in blocks[last_fb + 1:] if _get(b, "type") == "text").strip()
    if not text:
        raise ExplainError("the model returned no explanation")
    try:
        data = json.loads(text)
    except ValueError:
        raise ExplainError("the model's answer is not valid JSON") from None
    if not isinstance(data, dict):
        raise ExplainError("the model's answer is not a JSON object")
    for key in ("summary", "hypothesis", "suggested_fix"):
        if not isinstance(data.get(key), str):
            raise ExplainError(f"the model's answer lacks {key!r}")
    conf = data.get("confidence")
    if conf not in ("low", "medium", "high"):
        raise ExplainError(f"the model's answer has an invalid confidence {conf!r}")
    steps = []
    for item in data.get("cited_steps") or []:
        if not isinstance(item, dict):
            continue
        a, b = item.get("a"), item.get("b")
        a = a if isinstance(a, int) and not isinstance(a, bool) else None
        b = b if isinstance(b, int) and not isinstance(b, bool) else None
        if a is None and b is None:
            continue
        steps.append({"seq": {"a": a, "b": b}, "why": str(item.get("why") or "")})
    served = _get(message, "model")
    return {"model": served if isinstance(served, str) and served else model,
            "summary": data["summary"].strip(), "hypothesis": data["hypothesis"].strip(),
            "fix": data["suggested_fix"].strip(), "confidence": conf, "steps": steps}


def _make_client():
    try:
        import anthropic  # optional dependency, imported lazily (SPEC 7)
    except ImportError:
        raise ExplainError(INSTALL_HINT) from None
    return anthropic.Anthropic()


def _api_error(e: BaseException, model: str) -> ExplainError:
    """Map an SDK exception (matched by class name, so fakes work) to a
    one-line ExplainError."""
    names = {c.__name__ for c in type(e).__mro__}
    msg = str(getattr(e, "message", "") or e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    if isinstance(e, TypeError) and "authentication" in str(e).lower():
        return ExplainError(CREDENTIALS_HINT)
    if "AuthenticationError" in names:
        return ExplainError("Anthropic credentials were rejected: run `ant auth login` "
                            "(or set a valid ANTHROPIC_API_KEY)")
    if "PermissionDeniedError" in names:
        return ExplainError(f"your Anthropic credentials may not use {model}: {msg}")
    if "NotFoundError" in names:
        return ExplainError(f"unknown model {model!r} (use --model): {msg}")
    if "BadRequestError" in names:
        return ExplainError(f"the request was rejected: {msg}")
    if "RateLimitError" in names:
        return ExplainError("rate limited by the Anthropic API; try again later", 3)
    if "APIConnectionError" in names or "APITimeoutError" in names:
        return ExplainError(f"could not reach the Anthropic API: {msg}", 3)
    if "APIStatusError" in names or "APIError" in names:
        return ExplainError(f"Anthropic API error: {msg}", 3)
    return ExplainError(f"explain request failed: {type(e).__name__}: {msg}", 3)


def explain_report(report: DiffReport, *, client: Any = None, model: str = DEFAULT_MODEL,
                   redact: bool = False) -> dict:
    """Ask Claude; return the result dict. ``client`` None -> lazily
    ``anthropic.Anthropic()``. Raises ExplainError."""
    model = model or DEFAULT_MODEL
    if not report.divergences:
        raise ExplainError("the runs did not diverge: nothing to explain")
    params = request_params(report, model=model, redact=redact)
    if client is None:
        client = _make_client()
    try:
        with client.beta.messages.stream(**params) as stream:
            message = stream.get_final_message()
    except ExplainError:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as e:  # noqa: BLE001 - SDK errors -> one line, never a traceback
        raise _api_error(e, model) from e
    return parse_result(message, model)


# ======================================================================== CLI
def resolve_report_path(path: str) -> Path:
    """A report dir, a ``.fpdiff.json`` or the ``.html`` next to one."""
    p = Path(path)
    if p.is_dir():
        p = p / "report.fpdiff.json"
    elif p.suffix.lower() in (".html", ".htm"):
        p = p.with_name(p.name[: -len(p.suffix)] + ".fpdiff.json")
    return p


def _html_path(json_path: Path) -> Path:
    name = json_path.name
    stem = name[: -len(".fpdiff.json")] if name.endswith(".fpdiff.json") else json_path.stem
    return json_path.with_name(stem + ".html")


def format_explanation(result: dict, width: int = 80) -> str:
    """Plain-text block printed by ``forkpoint explain``."""
    width = max(40, width)
    out = [f"Claude ({result.get('model', '?')}, confidence {result.get('confidence', '?')})"]
    sub = width - 14

    def block(label: str, text: str) -> None:
        paras = [p for p in (text or "").splitlines()] or [""]
        first = True
        for para in paras:
            wrapped = textwrap.wrap(para, sub) or [""]
            for w in wrapped:
                out.append(f"  {label if first else '':<11} {w}")
                first = False

    block("Summary", result.get("summary", ""))
    block("Hypothesis", result.get("hypothesis", ""))
    block("Fix", result.get("fix", ""))
    for st in result.get("steps") or []:
        seq = st.get("seq") or {}
        where = " / ".join(f"{k.upper()} seq {seq[k]}" for k in ("a", "b") if seq.get(k) is not None)
        block("Evidence", f"{where}: {st.get('why', '')}")
    return "\n".join(out)


def main(path: str, options: Options, *, client: Optional[Any] = None) -> int:
    """``forkpoint explain PATH.fpdiff.json [--dry-run] [--redact] [--model M]``:
    loads the report, prints the payload (--dry-run) or the explanation,
    writes it back into the .fpdiff.json and re-renders report.html next to it."""
    p = resolve_report_path(path)
    if not p.is_file():
        sys.stderr.write(f"forkpoint explain: no report at {p} (give a report dir or a .fpdiff.json)\n")
        return 2
    try:
        report = DiffReport.load(p)
    except (ValueError, KeyError, TypeError, OSError) as e:
        sys.stderr.write(f"forkpoint explain: cannot read {p}: {e}\n")
        return 2
    redact = bool(options.redact)
    if options.dry_run:
        text = payload_text(build_payload(report, redact=redact))
        _write_stdout(text + "\n")
        return 0
    try:
        result = explain_report(report, client=client, model=options.model or DEFAULT_MODEL, redact=redact)
    except ExplainError as e:
        sys.stderr.write(f"forkpoint explain: {e}\n")
        return e.exit_code
    report.explain = result
    report.save(p)
    html_path = _html_path(p)
    html_written = False
    try:
        from forkpoint.report.html import write_html

        write_html(report, html_path)
        html_written = True
    except Exception as e:  # noqa: BLE001 - the explanation is saved; the HTML is a bonus
        sys.stderr.write(f"forkpoint explain: could not re-render {html_path}: {e}\n")
    if not options.quiet:
        width = options.width or _term_width()
        saved = f"Saved to {p}" + (f" and {html_path.name}" if html_written else "")
        _write_stdout(format_explanation(result, width) + "\n" + saved + "\n")
    if html_written and not options.no_open and not options.quiet:
        try:
            import webbrowser

            webbrowser.open(html_path.resolve().as_uri())
        except Exception:  # noqa: BLE001
            pass
    return 0


def _term_width() -> int:
    try:
        return min(100, os.get_terminal_size().columns)
    except OSError:
        return 80


def _write_stdout(text: str) -> None:
    from forkpoint import winterm

    winterm.utf8_streams()  # a redirected stdout defaults to the ANSI code page on Windows
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:  # a legacy console code page
        sys.stdout.write(text.encode("ascii", "replace").decode("ascii"))
    sys.stdout.flush()
