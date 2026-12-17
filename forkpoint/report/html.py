"""Self-contained report.html: viewer assets inlined + report JSON embedded.
SPEC 1.2, 8.1 test_html.

FROZEN INTERFACE.

Document structure produced by ``render_html``:
  * viewer/viewer.html is the template; it contains the placeholders
    ``/*FP_CSS*/`` (inside <style>), ``/*FP_JS*/`` (inside the final
    <script>) and ``FP_DATA`` (the body of
    ``<script type="application/json" id="fp-data">FP_DATA</script>``) and
    ``FP_TITLE`` (inside <title>).
  * exactly ONE ``<script type="application/json" id="fp-data">`` element whose
    text ``json.loads`` back to ``report.to_json()``.
  * Substitution rule (binding): each placeholder is replaced EXACTLY ONCE,
    at its position in the TEMPLATE: the template is cut at the four
    placeholder positions (found in the template text before anything is
    inserted) and the values ``FP_TITLE`` (html.escape'd title),
    ``/*FP_CSS*/``, ``/*FP_JS*/`` and ``FP_DATA`` are spliced in. Inserted
    text is never searched again, so a title, CSS, JS or report data that
    happens to contain a placeholder name (a fork file ``FP_DATA.py``, a
    branch named ``/*FP_JS*/``) is never substituted. The template must
    contain each placeholder exactly once and nowhere else (not in comments).
  * embed_json escapes every ``</`` as ``<\\/``, every ``<!--`` as
    ``<\\u0021--`` (a ``<!--`` inside a script element switches the HTML
    tokenizer to the "script data escaped" state, where a later ``<script``
    can swallow the real ``</script>``), and U+2028/U+2029 as
    ``\\u2028``/``\\u2029``. ``json.loads`` of the escaped text still
    round-trips because ``\\/`` and ``\\u0021`` are valid JSON string escapes
    (``<`` never occurs outside strings in JSON).
  * no external resources (no CDN, fonts, network); works from file://.
"""

from __future__ import annotations

from pathlib import Path

from forkpoint.report.model import DiffReport

VIEWER_DIR = Path(__file__).resolve().parent / "viewer"


def embed_json(report: DiffReport) -> str:
    """JSON text safe to place inside a <script> element."""
    s = report.to_json_str()
    return (s.replace("</", "<\\/").replace("<!--", "<\\u0021--")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


PLACEHOLDERS = ("FP_TITLE", "/*FP_CSS*/", "/*FP_JS*/", "FP_DATA")


def _asset(name: str) -> str:
    return (VIEWER_DIR / name).read_text(encoding="utf-8")


def report_title(report: DiffReport) -> str:
    """Browser tab title: 'forkpoint · <mode> · <A label> vs <B label>'
    plus ' · fork <file:line>' when there is a fork (plain text; render_html
    escapes it)."""
    def label(side: str) -> str:
        run = report.runs.get(side)
        if run is None:
            return side
        return run.label or side

    parts = ["forkpoint", report.mode, f"{label('A')} vs {label('B')}"]
    fork = report.summary.fork
    if fork:
        loc = fork.get("a") or fork.get("b") or {}
        if loc.get("file"):
            parts.append(f"fork {loc['file']}:{loc.get('line', 0)}")
    elif not report.divergences:
        parts.append("identical")
    return " \u00b7 ".join(p for p in parts if p)


def render_html(report: DiffReport) -> str:
    """Complete HTML document (see module docstring)."""
    import html as _html

    template = _asset("viewer.html")
    for ph in PLACEHOLDERS:
        if template.count(ph) != 1:
            raise ValueError(f"viewer.html must contain {ph} exactly once")
    # Inline text must not close its element early: a stray "</style" or
    # "</script" in the assets would end the element (the data is escaped
    # by embed_json).
    css = _asset("viewer.css").replace("</", "<\\/")
    js = _asset("viewer.js").replace("</script", "<\\/script").replace("<!--", "<\\u0021--")
    values = {"FP_TITLE": _html.escape(report_title(report)), "/*FP_CSS*/": css,
              "/*FP_JS*/": js, "FP_DATA": embed_json(report)}
    # Cut the template at the placeholder positions first, then splice: a
    # value is never searched for the later placeholders (a title holding
    # "FP_DATA" must not receive the report data).
    spots = sorted((template.index(ph), ph) for ph in PLACEHOLDERS)
    parts, pos = [], 0
    for at, ph in spots:
        parts.append(template[pos:at])
        parts.append(values[ph])
        pos = at + len(ph)
    parts.append(template[pos:])
    return "".join(parts)


def write_html(report: DiffReport, path: str | Path) -> Path:
    """Write render_html(report) as UTF-8 to ``path``; returns the Path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_html(report), encoding="utf-8", newline="\n")
    return p
