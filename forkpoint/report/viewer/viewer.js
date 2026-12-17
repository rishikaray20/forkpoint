/* forkpoint viewer: a self-contained, dependency-free differential debugger UI.
 *
 * Data contract: the JSON in the fp-data script element is a .fpdiff.json
 * document (docs/INTERFACES.md section 7). Nothing is fetched from the
 * network, except the optional lazy endpoints of `forkpoint view --serve`
 * (only when the page itself is served over http).
 *
 * Structure: utilities, value helpers, char/line diff, Python highlighter,
 * model (windows, entries, indexes), navigation state, renderers (top bar,
 * subway map, minimap, source, locals, stacks, side panel, output), keyboard,
 * URL hash, serve-mode loaders, init. A small debug/automation hook is exposed
 * as window.forkpoint.
 */
(function () {
  "use strict";

  var SVGNS = "http://www.w3.org/2000/svg";
  var KIND_COLOR = {
    VALUE: "#FB7185", CONTROL: "#F43F5E", EXTRA_CALL: "#22D3EE", MISSING_CALL: "#F5A524",
    EXTRA_ITERATION: "#22D3EE", EXCEPTION: "#FB923C", OUTPUT: "#C084FC", EXIT: "#CBD5E1"
  };
  var KIND_LABEL = {
    VALUE: "VALUE", CONTROL: "CONTROL", EXTRA_CALL: "EXTRA CALL", MISSING_CALL: "MISSING CALL",
    EXTRA_ITERATION: "EXTRA ITERATION", EXCEPTION: "EXCEPTION", OUTPUT: "OUTPUT", EXIT: "EXIT"
  };
  var ORIGIN_TEXT = {
    TIME: "Wall-clock or timer value", RANDOM: "Random number generator", SET_ORDER: "Set iteration order",
    FS_ORDER: "File-system listing order", ENV: "Environment / command line", INPUT: "Input data",
    IDENTITY: "Object identity / hash", CODE: "Changed source code", UNKNOWN: "Unknown origin"
  };
  var COL = { a: "#F5A524", b: "#22D3EE", trunk: "#E8E6E3", fork: "#F43F5E", div: "#FB7185", chain: "#C084FC", bg: "#0B0F14" };

  // ======================================================================
  // utilities
  // ======================================================================
  function h(tag, attrs, kids) {
    var el = document.createElement(tag);
    setAttrs(el, attrs);
    append(el, kids);
    return el;
  }
  function sv(tag, attrs, kids) {
    var el = document.createElementNS(SVGNS, tag);
    setAttrs(el, attrs);
    append(el, kids);
    return el;
  }
  function setAttrs(el, attrs) {
    if (!attrs) { return; }
    for (var k in attrs) {
      if (!Object.prototype.hasOwnProperty.call(attrs, k)) { continue; }
      var v = attrs[k];
      if (v === null || v === undefined || v === false) { continue; }
      if (k === "text") { el.textContent = ""; append(el, String(v)); }
      else if (k === "class") { el.setAttribute("class", v); }
      else if (k === "title" || k === "aria-label") { el.setAttribute(k, bidiText(String(v))); }
      else if (k.slice(0, 2) === "on" && typeof v === "function") { el.addEventListener(k.slice(2), v); }
      else if (k === "style" && typeof v === "object") { for (var s in v) { el.style.setProperty(s.replace(/[A-Z]/g, function (c) { return "-" + c.toLowerCase(); }), v[s]); } }
      else { el.setAttribute(k, v === true ? "" : String(v)); }
    }
  }
  function append(el, kids) {
    if (kids === null || kids === undefined || kids === false) { return; }
    if (Array.isArray(kids)) { for (var i = 0; i < kids.length; i++) { append(el, kids[i]); } return; }
    if (typeof kids === "string" || typeof kids === "number") {
      // SVG text cannot hold HTML marker spans: spell bidi controls out there
      el.appendChild(el.namespaceURI === SVGNS ? document.createTextNode(bidiText(String(kids))) : tnode(String(kids)));
      return;
    }
    el.appendChild(kids);
  }
  // Bidirectional formatting characters (Trojan Source, CVE-2021-42574):
  // inserted as they are, they reorder the text around them, so the code or
  // output shown would differ from what ran. They are never inserted raw: in
  // HTML each one becomes a marker span (a zero-width space keeps text
  // offsets intact for the output char picker; CSS draws the name), and in
  // plain-text contexts (SVG, titles) its code point is spelled out.
  var BIDI_RE = /[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/;
  var BIDI_RE_G = /[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g;
  var BIDI_NAME = {
    "\u061c": "ALM", "\u200e": "LRM", "\u200f": "RLM", "\u202a": "LRE", "\u202b": "RLE", "\u202c": "PDF",
    "\u202d": "LRO", "\u202e": "RLO", "\u2066": "LRI", "\u2067": "RLI", "\u2068": "FSI", "\u2069": "PDI"
  };
  function cpOf(c) { return "U+" + ("000" + c.charCodeAt(0).toString(16).toUpperCase()).slice(-4); }
  function bidiText(s) {
    return BIDI_RE.test(s) ? s.replace(BIDI_RE_G, function (c) { return "[" + cpOf(c) + " " + BIDI_NAME[c] + "]"; }) : s;
  }
  /** Text node for s, or a fragment with a marker span per bidi control. */
  // Right-to-left words (Hebrew, Arabic, ...) are isolated (<bdi>), so
  // the numbers and punctuation next to them keep their place: without it
  // "محمد  1  80.0  0" (a table row) is drawn as one RTL run "0  80.0  1
  // محمد" and the columns look swapped; a terminal shows the logical order.
  var RTL_RUN = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFC](?:[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFC\u064B-\u065F\u200C\u200D ]*[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFC])?/g;
  function tnode(s) {
    RTL_RUN.lastIndex = 0;
    if (!RTL_RUN.test(s)) { return tnodeBidi(s); }
    RTL_RUN.lastIndex = 0;
    var frag = document.createDocumentFragment(), last = 0, m;
    while ((m = RTL_RUN.exec(s)) !== null) {
      if (m.index > last) { frag.appendChild(tnodeBidi(s.slice(last, m.index))); }
      var iso = document.createElement("bdi");
      iso.appendChild(tnodeBidi(m[0]));
      frag.appendChild(iso);
      last = m.index + m[0].length;
    }
    if (last < s.length) { frag.appendChild(tnodeBidi(s.slice(last))); }
    return frag;
  }
  function tnodeBidi(s) {
    if (!BIDI_RE.test(s)) { return document.createTextNode(s); }
    var frag = document.createDocumentFragment(), buf = "";
    for (var i = 0; i < s.length; i++) {
      var c = s[i];
      if (!BIDI_NAME[c]) { buf += c; continue; }
      if (buf) { frag.appendChild(document.createTextNode(buf)); buf = ""; }
      var mk = document.createElement("span");
      mk.className = "bidi";
      mk.setAttribute("data-cp", BIDI_NAME[c]);
      mk.setAttribute("title", cpOf(c) + " bidirectional control character (" + BIDI_NAME[c] + "): invisible in most editors, it reorders the text that follows; shown here as a marker");
      mk.textContent = "\u200b";
      frag.appendChild(mk);
    }
    if (buf) { frag.appendChild(document.createTextNode(buf)); }
    return frag;
  }
  /** Narrative text with `inline code` spans (the terminal's Markdown-ish
   *  backticks) rendered as code chips instead of literal backticks. */
  function richText(s) {
    s = s === null || s === undefined ? "" : String(s);
    var parts = s.split("`");
    if (parts.length < 3) { return tnode(s); }
    var frag = document.createDocumentFragment();
    for (var i = 0; i < parts.length; i++) {
      var odd = i % 2 === 1;
      if (odd && i === parts.length - 1) { frag.appendChild(tnode("`" + parts[i])); break; } // unpaired backtick
      if (odd) { frag.appendChild(h("code", { class: "ic" }, parts[i])); }
      else if (parts[i]) { frag.appendChild(tnode(parts[i])); }
    }
    return frag;
  }
  function clear(el) { while (el && el.firstChild) { el.removeChild(el.firstChild); } return el; }
  function $(id) { return document.getElementById(id); }
  function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }
  function fmtInt(n) { return (n === null || n === undefined) ? "?" : Number(n).toLocaleString("en-US"); }
  function plural(n, w) { return fmtInt(n) + " " + w + (n === 1 ? "" : "s"); }
  function shortText(s, n) { s = String(s); return s.length > n ? s.slice(0, n - 1) + "\u2026" : s; }
  function isNum(x) { return typeof x === "number" && isFinite(x); }
  function own(o, k) { return !!o && Object.prototype.hasOwnProperty.call(o, k) && !!o[k]; }
  function bisectRight(arr, x, key) {
    var lo = 0, hi = arr.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (key(arr[mid]) <= x) { lo = mid + 1; } else { hi = mid; } }
    return lo;
  }
  function icon(name, size, color) {
    size = size || 14;
    var p = {
      fork: "M3 12h6l4-6h8M9 12l4 6h8",
      root: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zm0 5a4 4 0 1 0 0 8 4 4 0 0 0 0-8z",
      out: "M4 5h16v11H4zM8 20h8M12 16v4",
      key: "M3 7h18v10H3zM7 11h.01M11 11h.01M15 11h.01M7 14h10",
      search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM21 21l-5-5",
      check: "M5 12l4 4 10-10",
      split: "M4 4h7v16H4zM13 4h7v16h-7z",
      up: "M12 19V5M6 11l6-6 6 6",
      warn: "M12 3l10 18H2zM12 10v5M12 18h.01"
    }[name] || "";
    return sv("svg", { width: size, height: size, viewBox: "0 0 24 24", fill: "none", stroke: color || "currentColor",
      "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" },
      sv("path", { d: p }));
  }
  function upper(side) { return side === "a" ? "A" : "B"; }
  function other(side) { return side === "a" ? "b" : "a"; }

  // ======================================================================
  // value helpers (enc = string | [display, hash12, typetag] | null)
  // ======================================================================
  var WS = { " ": "\u2420", "\t": "\u2409", "\n": "\u2424", "\r": "\u240d", "\u00a0": "\u2423" };
  function encDisplay(e) {
    if (e === null || e === undefined) { return "<unbound>"; }
    if (typeof e === "string") { return e; }
    if (Array.isArray(e)) { return e.length ? String(e[0]) : ""; }
    return String(e);
  }
  function encHash(e) { return Array.isArray(e) && e.length >= 2 ? e[1] : null; }
  function encType(e) {
    if (e === null || e === undefined) { return null; }
    if (Array.isArray(e)) { return e.length >= 3 ? e[2] : null; }
    var s = String(e);
    if (s === "True" || s === "False") { return "bool"; }
    if (s === "None") { return "NoneType"; }
    if (s[0] === "'" || s[0] === "\"") { return "str"; }
    if (s.slice(0, 2) === "b'" || s.slice(0, 2) === "b\"") { return "bytes"; }
    if (/^-?\d+$/.test(s)) { return "int"; }
    if (/^-?(\d+\.\d*|\.\d+|\d+)(e[+-]?\d+)?$/i.test(s) || /^-?(inf|nan)$/.test(s)) { return "float"; }
    if (/j$/.test(s)) { return "complex"; }
    return null;
  }
  function numOf(e) {
    var t = encType(e);
    if (t !== "int" && t !== "float") { return null; }
    var v = parseFloat(encDisplay(e));
    return isNaN(v) ? null : v;
  }
  /** Equal values; ``exact`` ignores --float-tol (causal-chain links: the walk follows exact differences). */
  function encSame(a, b, exact) {
    if (a === null || a === undefined || b === null || b === undefined) { return (a === null || a === undefined) && (b === null || b === undefined); }
    var ha = encHash(a), hb = encHash(b);
    if (ha !== null && hb !== null) { return ha === hb; }
    if (encDisplay(a) === encDisplay(b)) { return true; }
    var tol = !exact && M && M.R && M.R.options ? Number(M.R.options.float_tol || 0) : 0;
    if (tol > 0 && !(encType(a) === "int" && encType(b) === "int")) {  /* --float-tol: ints compare exactly */
      var x = numOf(a), y = numOf(b);
      if (x !== null && y !== null) { return Math.abs(x - y) <= Math.max(tol, tol * Math.max(Math.abs(x), Math.abs(y))); }
    }
    return false;
  }
  function visibleWs(s, allSpaces) {
    var out = "";
    for (var i = 0; i < s.length; i++) {
      var c = s[i];
      out += (WS[c] && (allSpaces || c !== " ")) ? WS[c] : c;
    }
    if (!allSpaces && out.length >= 2 && (out[0] === "'" || out[0] === "\"") && out[out.length - 1] === out[0]) {
      var q = out[0], body = out.slice(1, -1);
      var l = body.length - body.replace(/^ +/, "").length;
      var core = body.replace(/^ +/, "");
      var r = core.length - core.replace(/ +$/, "").length;
      core = core.replace(/ +$/, "");
      out = q + new Array(l + 1).join(WS[" "]) + core + new Array(r + 1).join(WS[" "]) + q;
    }
    return out;
  }
  /** Text node(s) for a value, whitespace made visible (marks dimmed). */
  function wsNodes(text, allSpaces) {
    var vis = visibleWs(text, allSpaces);
    var frag = document.createDocumentFragment();
    var buf = "";
    for (var i = 0; i < vis.length; i++) {
      var c = vis[i];
      if (c === "\u2420" || c === "\u2409" || c === "\u2424" || c === "\u240d" || c === "\u2423") {
        if (buf) { frag.appendChild(tnode(buf)); buf = ""; }
        frag.appendChild(h("span", { class: "ws", text: c }));
      } else { buf += c; }
    }
    if (buf) { frag.appendChild(tnode(buf)); }
    return frag;
  }
  function fmtNum(x) {
    if (!isFinite(x)) { return String(x); }
    var ax = Math.abs(x);
    if (ax !== 0 && (ax < 1e-4 || ax >= 1e9)) { return x.toExponential(3); }
    return String(Math.round(x * 1e6) / 1e6);
  }

  // ======================================================================
  // diff (Myers O(ND), with prefix/suffix trimming and a D cap)
  // ======================================================================
  /** ops over two sequences: [{t:'='|'-'|'+', i, j, n}] (i/j = start index in a/b). */
  function diffSeq(a, b, eq, cap) {
    eq = eq || function (x, y) { return x === y; };
    cap = cap || 400;
    var n = a.length, m = b.length, pre = 0, suf = 0;
    while (pre < n && pre < m && eq(a[pre], b[pre])) { pre++; }
    while (suf < n - pre && suf < m - pre && eq(a[n - 1 - suf], b[m - 1 - suf])) { suf++; }
    var ops = [];
    function push(t, i, j, k) {
      if (k <= 0) { return; }
      var last = ops[ops.length - 1];
      if (last && last.t === t && last.i + (t === "+" ? 0 : last.n) === i && last.j + (t === "-" ? 0 : last.n) === j) { last.n += k; return; }
      ops.push({ t: t, i: i, j: j, n: k });
    }
    push("=", 0, 0, pre);
    var A0 = pre, A1 = n - suf, B0 = pre, B1 = m - suf;
    var N = A1 - A0, Mm = B1 - B0;
    if (N === 0 || Mm === 0) {
      push("-", A0, B0, N);
      push("+", A1, B0, Mm);
    } else {
      var maxD = Math.min(N + Mm, cap), off = maxD + 1, v = new Int32Array(2 * maxD + 3), trace = [], found = -1;
      v[off + 1] = 0;
      for (var d = 0; d <= maxD && found < 0; d++) {
        trace.push(v.slice());
        for (var k = -d; k <= d; k += 2) {
          var x;
          if (k === -d || (k !== d && v[off + k - 1] < v[off + k + 1])) { x = v[off + k + 1]; } else { x = v[off + k - 1] + 1; }
          var y = x - k;
          while (x < N && y < Mm && eq(a[A0 + x], b[B0 + y])) { x++; y++; }
          v[off + k] = x;
          if (x >= N && y >= Mm) { found = d; break; }
        }
      }
      if (found < 0) {
        push("-", A0, B0, N);
        push("+", A1, B0, Mm);
      } else {
        var path = [], x2 = N, y2 = Mm;
        for (var dd = found; dd > 0; dd--) {
          var vv = trace[dd], kk = x2 - y2, pk;
          if (kk === -dd || (kk !== dd && vv[off + kk - 1] < vv[off + kk + 1])) { pk = kk + 1; } else { pk = kk - 1; }
          var px = vv[off + pk], py = px - pk;
          while (x2 > px && y2 > py) { path.push(["=", x2 - 1, y2 - 1]); x2--; y2--; }
          if (x2 === px) { path.push(["+", x2, y2 - 1]); y2--; } else { path.push(["-", x2 - 1, y2]); x2--; }
        }
        while (x2 > 0 && y2 > 0) { path.push(["=", x2 - 1, y2 - 1]); x2--; y2--; }
        path.reverse();
        // group: within a change, deletions before insertions
        var pendD = [], pendI = [];
        var flush = function () {
          for (var q = 0; q < pendD.length; q++) { push("-", A0 + pendD[q][0], B0 + pendD[q][1], 1); }
          for (var r = 0; r < pendI.length; r++) { push("+", A0 + pendI[r][0], B0 + pendI[r][1], 1); }
          pendD = []; pendI = [];
        };
        for (var p = 0; p < path.length; p++) {
          var st = path[p];
          if (st[0] === "=") { flush(); push("=", A0 + st[1], B0 + st[2], 1); }
          else if (st[0] === "-") { pendD.push([st[1], st[2]]); }
          else { pendI.push([st[1], st[2]]); }
        }
        flush();
      }
    }
    push("=", n - suf, m - suf, suf);
    return ops;
  }
  /** [[tag, text]] char diff of two strings ('=', '-', '+'), coalesced. */
  function charDiff(a, b) {
    if (a.length > 4000 || b.length > 4000) {
      var p = 0; while (p < a.length && p < b.length && a[p] === b[p]) { p++; }
      var s = 0; while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) { s++; }
      return [["=", a.slice(0, p)], ["-", a.slice(p, a.length - s)], ["+", b.slice(p, b.length - s)], ["=", a.slice(a.length - s)]]
        .filter(function (x) { return x[1]; });
    }
    var ops = diffSeq(a, b, null, 600), out = [];
    ops.forEach(function (o) {
      out.push([o.t, o.t === "+" ? b.substr(o.j, o.n) : a.substr(o.i, o.n)]);
    });
    return out;
  }
  /** Whitespace marks for a changed segment: spaces at its edges (and a
   *  segment that is only whitespace) are what a reader could miss; spaces
   *  between words of an inserted/deleted text ('Acme Corp') stay plain. */
  function segWsNodes(text) {
    var m = /^(\s*)([\s\S]*?)(\s*)$/.exec(text);
    if (!m[2]) { return wsNodes(text, true); }
    var frag = document.createDocumentFragment();
    if (m[1]) { frag.appendChild(wsNodes(m[1], true)); }
    frag.appendChild(wsNodes(m[2], false));
    if (m[3]) { frag.appendChild(wsNodes(m[3], true)); }
    return frag;
  }
  /** True when a char diff of two lines is worth showing inline: at least
   *  half of the characters are shared (else they are different lines that
   *  merely sit at the same position, and a char diff is noise). */
  function similarLines(cd, a, b) {
    if (!a.length || !b.length || a.length + b.length <= 24) { return true; }
    var same = 0;
    cd.forEach(function (o) { if (o[0] === "=") { same += o[1].length; } });
    return 2 * same >= 0.5 * (a.length + b.length);
  }
  /** Two nodes (A, B) showing a proofreader char diff of two value displays. */
  function diffNodes(da, db) {
    var ops = charDiff(da, db), na = h("span", { class: "val" }), nb = h("span", { class: "val" });
    // keep whole-value whitespace marking (quotes) for the equal parts
    ops.forEach(function (o) {
      if (o[0] === "=") {
        na.appendChild(wsNodes(o[1], false));
        nb.appendChild(wsNodes(o[1], false));
      } else if (o[0] === "-") {
        na.appendChild(h("span", { class: "d-del" }, segWsNodes(o[1])));
      } else {
        nb.appendChild(h("span", { class: "d-ins" }, segWsNodes(o[1])));
      }
    });
    return [na, nb];
  }
  function deltaBadge(ea, eb) {
    var x = numOf(ea), y = numOf(eb);
    if (x === null || y === null || x === y) { return null; }
    var d = y - x, txt = "\u0394 " + (d > 0 ? "+" : "") + fmtNum(d);
    if (x !== 0) { var pct = d / Math.abs(x) * 100; txt += "  (" + (pct > 0 ? "+" : "") + (Math.abs(pct) < 0.01 ? pct.toExponential(1) : fmtNum(Math.round(pct * 100) / 100)) + "%)"; }
    return h("span", { class: "badge", title: "B \u2212 A" }, txt);
  }

  // ======================================================================
  // Python syntax highlighting (line based, tracks triple-quoted strings)
  // ======================================================================
  var KW = {};
  ("False None True and as assert async await break class continue def del elif else except finally for from " +
    "global if import in is lambda nonlocal not or pass raise return try while with yield match case").split(" ")
    .forEach(function (k) { KW[k] = 1; });
  var BI = {};
  ("abs all any ascii bin bool breakpoint bytearray bytes callable chr classmethod compile complex delattr dict dir " +
    "divmod enumerate eval exec filter float format frozenset getattr globals hasattr hash help hex id input int " +
    "isinstance issubclass iter len list locals map max memoryview min next object oct open ord pow print property " +
    "range repr reversed round set setattr slice sorted staticmethod str sum super tuple type vars zip " +
    "Exception ValueError KeyError TypeError IndexError RuntimeError ZeroDivisionError AttributeError OSError " +
    "StopIteration NotImplementedError SystemExit KeyboardInterrupt AssertionError").split(" ")
    .forEach(function (k) { BI[k] = 1; });
  var TOKRE = /(#.*$)|((?:[rRbBuUfF]{1,2})?(?:'''|"""))|((?:[rRbBuUfF]{1,2})?(?:'(?:[^'\\\n]|\\.)*'?|"(?:[^"\\\n]|\\.)*"?))|(\b0[xXoObB][\da-fA-F_]+\b|\b\d[\d_]*\.?[\d_]*(?:[eE][+-]?\d+)?j?|\.\d+(?:[eE][+-]?\d+)?)|(@[\w.]+)|([A-Za-z_\u00c0-\uffff][\w\u00c0-\uffff]*)/g;
  function highlightLines(lines) {
    var out = [], triple = null, prevWord = "";
    for (var li = 0; li < lines.length; li++) {
      var line = lines[li], frag = document.createDocumentFragment(), pos = 0;
      var add = function (text, cls) {
        if (!text) { return; }
        if (cls) { frag.appendChild(h("span", { class: cls, text: text })); } else { frag.appendChild(tnode(text)); }
      };
      if (triple) {
        var end = line.indexOf(triple);
        if (end < 0) { add(line, "tok-str"); out.push(frag); continue; }
        add(line.slice(0, end + 3), "tok-str");
        pos = end + 3;
        triple = null;
      }
      TOKRE.lastIndex = pos;
      var m;
      while ((m = TOKRE.exec(line)) !== null) {
        if (m.index > pos) { add(line.slice(pos, m.index)); }
        if (m[1]) { add(m[1], "tok-com"); }
        else if (m[2]) {
          var q = m[2].slice(-3), close = line.indexOf(q, m.index + m[2].length);
          if (close < 0) { add(line.slice(m.index), "tok-str"); triple = q; pos = line.length; TOKRE.lastIndex = line.length; break; }
          add(line.slice(m.index, close + 3), "tok-str");
          TOKRE.lastIndex = close + 3;
          pos = close + 3;
          continue;
        }
        else if (m[3]) { add(m[3], "tok-str"); }
        else if (m[4]) { add(m[4], "tok-num"); }
        else if (m[5]) { add(m[5], "tok-dec"); }
        else if (m[6]) {
          var w = m[6];
          if (prevWord === "def" || prevWord === "class") { add(w, "tok-fn"); }
          else if (KW[w]) { add(w, "tok-kw"); }
          else if (w === "self" || w === "cls") { add(w, "tok-self"); }
          else if (BI[w] && line[m.index - 1] !== ".") { add(w, "tok-bi"); }
          else { add(w); }
          prevWord = w;
          pos = TOKRE.lastIndex;
          continue;
        }
        prevWord = "";
        pos = TOKRE.lastIndex;
        if (m[0].length === 0) { TOKRE.lastIndex++; }
      }
      if (pos < line.length) { add(line.slice(pos)); }
      out.push(frag);
    }
    return out;
  }

  // ======================================================================
  // model
  // ======================================================================
  var M = null;
  var S = {
    e: -1, det: null, chain: null, tab: "chain", split: false, varFilter: "all", stream: "stdout",
    kinds: {}, outPick: null, search: null
  };

  function loadReport() {
    var el = $("fp-data");
    if (!el) { return { error: "no report data element" }; }
    try { return JSON.parse(el.textContent); } catch (e) { return { error: "report data is not valid JSON: " + e.message }; }
  }

  function buildModel(R) {
    var m = { R: R };
    m.mode = R.mode || "run";
    m.runs = R.runs || {};
    m.summary = R.summary || {};
    m.divs = (R.divergences || []).slice();
    // keyed lookups use prototype-free maps: keys can come from the URL hash
    m.divById = Object.create(null);
    m.divs.forEach(function (d) { m.divById[d.id] = d; });
    m.regions = R.regions || [];
    m.regionById = Object.create(null);
    m.regions.forEach(function (r) { m.regionById[r.id] = r; });
    m.chains = Object.create(null);
    var rc = R.chains || {};
    Object.keys(rc).forEach(function (k) { m.chains[k] = parseChain(rc[k]); });
    m.codes = R.codes || { A: {}, B: {} };
    m.files = R.files || {};
    m.tl = R.timeline || {};
    m.output = R.output || {};
    m.stations = (m.tl.stations || []).length ? m.tl.stations : synthStations(m);
    m.isGit = m.mode === "git";
    m.served = /^https?:$/.test(location.protocol);
    // divergences in time order (tkey)
    var INF = Number.MAX_SAFE_INTEGER;
    m.tkey = function (d) {
      return [d.a && isNum(d.a.seq) ? d.a.seq : INF, d.b && isNum(d.b.seq) ? d.b.seq : INF, d.id];
    };
    m.divOrder = m.divs.slice().sort(function (x, y) { return cmpKey(m.tkey(x), m.tkey(y)); });
    m.controls = m.divOrder.filter(function (d) { return d.kind === "CONTROL"; });
    m.fork = m.summary.fork && m.divById[m.summary.fork.id] ? m.divById[m.summary.fork.id] : null;
    rebuildWindows(m, (m.tl.windows || []).slice());
    m.segments = normSegments(m);
    m.nEventsA = estimateEvents(m);
    return m;
  }
  /** Stations derived from the divergences when the report has none. */
  function synthStations(m) {
    var own = { EXCEPTION: "exc", EXTRA_CALL: "extra", EXTRA_ITERATION: "extra", MISSING_CALL: "missing" }, out = [];
    var forkId = m.summary.fork ? m.summary.fork.id : null;
    m.divs.forEach(function (d) {
      var a = d.a && d.side !== "b" ? d.a.seq : null, b = d.b && d.side !== "a" ? d.b.seq : null;
      if (d.id === forkId) { out.push({ t: "fork", a: a, b: b, label: d.kind, div: d.id }); }
      if (own[d.kind]) { out.push({ t: own[d.kind], a: a, b: b, label: d.kind === "EXCEPTION" ? (((d.detail || {}).b || (d.detail || {}).a || {}).type || "exception") : ((d.detail || {}).qual || "iteration"), div: d.id }); }
      else if (d.id !== forkId && !d.downstream && d.kind !== "EXIT" && out.length < 400) { out.push({ t: "div", a: a, b: b, label: d.kind, div: d.id }); }
    });
    return out;
  }
  function cmpKey(x, y) { for (var i = 0; i < x.length; i++) { if (x[i] !== y[i]) { return x[i] < y[i] ? -1 : 1; } } return 0; }

  function parseChain(items) {
    var c = { steps: [], origin: null, truncated: false };
    (items || []).forEach(function (it) {
      if (it && Object.prototype.hasOwnProperty.call(it, "origin")) { c.origin = it; }
      else if (it && it.truncated && !it.side) { c.truncated = true; }
      else if (it) { c.steps.push(it); }
    });
    return c;
  }

  function rebuildWindows(m, wins) {
    m.windows = wins.map(prepWindow);
    m.entries = [];
    m.idx = { a: new Map(), b: new Map() };
    m.windows.forEach(function (W, wi) {
      W.i = wi;
      W.e0 = m.entries.length;
      W.pairs.forEach(function (p, pi) {
        var a = p[0] === undefined ? null : p[0], b = p[1] === undefined ? null : p[1];
        var e = { w: wi, p: pi, a: a, b: b, i: m.entries.length };
        m.entries.push(e);
        if (a !== null && !m.idx.a.has(a)) { m.idx.a.set(a, e.i); }
        if (b !== null && !m.idx.b.has(b)) { m.idx.b.set(b, e.i); }
      });
      W.e1 = m.entries.length;
    });
    m.sorted = { a: [], b: [] };
    ["a", "b"].forEach(function (s) {
      m.idx[s].forEach(function (ei, seq) { m.sorted[s].push([seq, ei]); });
      m.sorted[s].sort(function (x, y) { return x[0] - y[0]; });
    });
    // entry -> divergences located there
    m.entryDivs = {};
    m.divEntry = {};
    m.divs.forEach(function (d) {
      var e = entryForDiv(m, d);
      m.divEntry[d.id] = e;
      if (e >= 0) { (m.entryDivs[e] = m.entryDivs[e] || []).push(d.id); }
    });
  }

  function prepWindow(w) {
    var W = {
      from: w.from || {}, to: w.to || {}, pairs: w.pairs || [], stacks: (w.stacks || {}),
      init: (w.init || {}), rows: { a: new Map(), b: new Map() }, byFid: { a: new Map(), b: new Map() },
      cov: { a: new Map(), b: new Map() }, raw: w
    };
    ["a", "b"].forEach(function (s) {
      var rows = (w.steps && w.steps[s]) || [];
      W.stacks[s] = W.stacks[s] || {};
      W.init[s] = W.init[s] || {};
      rows.forEach(function (r) {
        W.rows[s].set(r[0], r);
        var fid = r[1];
        if (!W.byFid[s].has(fid)) { W.byFid[s].set(fid, []); }
        W.byFid[s].get(fid).push(r);
      });
      W.byFid[s].forEach(function (list) { list.sort(function (x, y) { return x[0] - y[0]; }); });
    });
    return W;
  }
  function windowCoverage(W, s) {
    // lines executed per file inside this window (lazy)
    if (W.covDone && W.covDone[s]) { return W.cov[s]; }
    W.covDone = W.covDone || {};
    W.rows[s].forEach(function (r) {
      var f = fileOfFid(W, s, r[1]);
      if (!f) { return; }
      if (!W.cov[s].has(f)) { W.cov[s].set(f, new Set()); }
      W.cov[s].get(f).add(r[2]);
    });
    W.covDone[s] = true;
    return W.cov[s];
  }

  function codeOf(side, cid) {
    var t = M.codes[upper(side)] || {};
    return t[String(cid)] || null;
  }
  function fileOfFid(W, side, fid) {
    var st = W.stacks[side][String(fid)];
    if (!st) { return null; }
    var c = codeOf(side, st.cid);
    return c ? c.file : null;
  }
  function fileText(side, file) {
    if (!file) { return null; }
    var f = M.files[file];
    if (!f) { return null; }
    if (side === "b") { return f.B !== null && f.B !== undefined ? f.B : f.A; }
    return f.A !== null && f.A !== undefined ? f.A : f.B;
  }

  /** nearest entry at or before seq on a side, within one window's seq range */
  function entryNear(m, side, seq, after) {
    var arr = m.sorted[side];
    if (!arr.length || !isNum(seq)) { return -1; }
    if (m.idx[side].has(seq)) { return m.idx[side].get(seq); }
    var i = bisectRight(arr, seq, function (x) { return x[0]; }) - 1;
    var cand = [];
    if (i >= 0) { cand.push(arr[i]); }
    if (after && i + 1 < arr.length) { cand.push(arr[i + 1]); }
    for (var k = 0; k < cand.length; k++) {
      var e = m.entries[cand[k][1]], W = m.windows[e.w];
      if (W && isNum(W.from[side]) && isNum(W.to[side]) && seq >= W.from[side] && seq <= W.to[side] + 2) { return e.i; }
    }
    return -1;
  }
  function entryForDiv(m, d) {
    var order = [];
    if (d.side === "b") { order = ["b", "a"]; } else { order = ["a", "b"]; }
    for (var k = 0; k < order.length; k++) {
      var s = order[k], L = d[s];
      if (L && isNum(L.seq) && m.idx[s].has(L.seq)) { return m.idx[s].get(L.seq); }
    }
    for (var j = 0; j < order.length; j++) {
      var s2 = order[j], L2 = d[s2];
      if (L2 && isNum(L2.seq)) { var e = entryNear(m, s2, L2.seq, false); if (e >= 0) { return e; } }
    }
    return -1;
  }

  function normSegments(m) {
    var segs = (m.tl.segments || []).filter(function (s) { return s && s.t; }).map(function (s) {
      return { t: s.t, n: s.n || 0, na: s.na || 0, nb: s.nb || 0, a: s.a || null, b: s.b || null, label: s.label || "", region: s.region };
    });
    if (segs.length) { return segs; }
    // no segments in the report: synthesize from regions, same / fork alternating
    var total = m.tl.total || { a: 0, b: 0 }, out = [], lastA = 0, lastB = 0;
    m.regions.slice().sort(function (x, y) { return ((x.a || [0])[0]) - ((y.a || [0])[0]); }).forEach(function (r) {
      var a0 = r.a ? r.a[0] : lastA, b0 = r.b ? r.b[0] : lastB;
      out.push({ t: "same", n: Math.max(1, a0 - lastA), a: [lastA, a0], b: [lastB, b0], label: "" });
      var a1 = r.a ? r.a[1] : a0, b1 = r.b ? r.b[1] : b0;
      out.push({ t: r.rejoin ? "fork" : "end", na: r.a ? Math.max(1, a1 - a0) : 0, nb: r.b ? Math.max(1, b1 - b0) : 0,
        a: r.a, b: r.b, region: r.id, label: r.file + ":" + r.fork_line });
      lastA = r.rejoin ? r.rejoin.a : a1; lastB = r.rejoin ? r.rejoin.b : b1;
    });
    if (!out.length || out[out.length - 1].t === "fork") {
      out.push({ t: "same", n: Math.max(1, total.a || 1), a: [lastA, Math.max(lastA, (m.nEventsA || 0))], b: [lastB, lastB], label: "" });
    }
    return out;
  }
  function estimateEvents(m) {
    var n = 0, den = m.tl.density || [];
    if (den.length >= 2) { n = den[den.length - 1][0] + (den[1][0] - den[0][0]); }
    else if (den.length === 1) { n = den[0][0] + 1; }
    var bump = function (x) { if (isNum(x) && x + 1 > n) { n = x + 1; } };
    m.segments && m.segments.forEach(function (s) { if (s.a) { bump(s.a[1]); } });
    m.stations.forEach(function (s) { bump(s.a); });
    m.divs.forEach(function (d) { if (d.a) { bump(d.a.seq); } });
    m.windows.forEach(function (W) { bump(W.to.a); });
    return Math.max(1, n);
  }

  // ======================================================================
  // cursor and locations
  // ======================================================================
  /** Where a side currently is: {file, line, seq, fid, qual, ei, idle, W, row} or null. */
  function sideLoc(side) {
    if (S.e >= 0 && M.entries[S.e]) {
      var e = M.entries[S.e], W = M.windows[e.w], seq = e[side], idle = false, par = false;
      if (seq === null) { seq = gapPartner(W, e.p, side); par = seq !== null; }
      if (seq === null) {
        idle = true;
        for (var p = e.p - 1; p >= 0 && seq === null; p--) { seq = W.pairs[p][side === "a" ? 0 : 1]; if (seq === undefined) { seq = null; } }
        for (var p2 = e.p + 1; p2 < W.pairs.length && seq === null; p2++) { seq = W.pairs[p2][side === "a" ? 0 : 1]; if (seq === undefined) { seq = null; } }
      }
      if (seq === null) { return null; }
      if (!idle && !par) {
        // A divergence located at this entry by the other run's step (a
        // CONTROL fork: A's step is aligned with B's step after B's extra
        // branch steps) shows this run at the divergence's own step, so the
        // position, header and loop pills match the fork the report names.
        var fs = forkSeqAt(W, e, side);
        if (fs !== null && fs !== seq) { seq = fs; par = true; }
      }
      var row = W.rows[side].get(seq);
      if (!row) { return { seq: seq, idle: idle, W: W }; }
      var st = W.stacks[side][String(row[1])] || {}, code = codeOf(side, st.cid) || {};
      var ei = st.ei || "";
      var dl = divLocAt(side, seq);
      if (dl && dl.ei) { ei = dl.ei; }
      return { file: code.file, line: row[2], seq: seq, fid: row[1], qual: code.qual || "?", ei: ei, idle: idle, par: par, W: W, row: row };
    }
    if (S.det) {
      var L = S.det[side];
      if (!L) { return null; }
      return { file: L.file, line: L.line, seq: L.seq, fid: L.fid, qual: L.qual || "", ei: L.ei || "", idle: false, W: null, row: null, det: true };
    }
    return null;
  }
  /** Inside a CONTROL gap (one-sided steps on both sides), the k-th step of
   *  the other branch, so both branches are shown at once. Other one-sided
   *  steps (extra calls/iterations, unwinding) leave the other run waiting. */
  function gapPartner(W, p, side) {
    var col = side === "a" ? 0 : 1, oc = 1 - col, P = W.pairs, have = other(side);
    var both = function (q) { return isNum(P[q][0]) && isNum(P[q][1]); };
    var g0 = p, g1 = p;
    while (g0 - 1 >= 0 && !both(g0 - 1)) { g0--; }
    while (g1 + 1 < P.length && !both(g1 + 1)) { g1++; }
    var Lh = [], Lm = [];
    for (var q = g0; q <= g1; q++) {
      if (isNum(P[q][oc])) { Lh.push(P[q][oc]); }
      if (isNum(P[q][col])) { Lm.push(P[q][col]); }
    }
    if (!Lm.length) { return null; }
    var ih = Lh.indexOf(P[p][oc]);
    for (var i = 0; i < M.controls.length; i++) {
      var d = M.controls[i], dh = d[have] && d[have].seq, dm = d[side] && d[side].seq;
      if (!isNum(dh) || !isNum(dm)) { continue; }
      var i0 = Lh.indexOf(dh), j0 = Lm.indexOf(dm);
      if (i0 < 0 || j0 < 0) { continue; }
      var det = d.detail || {};
      var nh = (have === "a" ? det.na : det.nb) || (Lh.length - i0), nm = (side === "a" ? det.na : det.nb) || (Lm.length - j0);
      if (ih >= i0 && ih < i0 + nh) { return Lm[Math.min(j0 + (ih - i0), j0 + nm - 1, Lm.length - 1)]; }
    }
    return null;
  }
  function forkSeqAt(W, e, side) {
    var ids = M.entryDivs[e.i] || [], o = other(side);
    for (var i = 0; i < ids.length; i++) {
      var d = M.divById[ids[i]], L = d && d[side], Lo = d && d[o];
      if (L && Lo && isNum(L.seq) && Lo.seq === e[o] && L.seq !== e[side] && W.rows[side].get(L.seq)) { return L.seq; }
    }
    return null;
  }
  function divLocAt(side, seq) {
    var ids = M.entryDivs[S.e] || [];
    for (var i = 0; i < ids.length; i++) {
      var d = M.divById[ids[i]], L = d && d[side];
      if (L && L.seq === seq && L.ei) { return L; }
    }
    return null;
  }
  function curSeq(side) {
    var L = sideLoc(side);
    return L ? L.seq : null;
  }
  /** Locals of a frame just AFTER a step (init + deltas with seq <= step). */
  function localsAfter(W, side, fid, seq) {
    var base = W.init[side][String(fid)] || {}, vars = Object.create(null), order = [];
    Object.keys(base).forEach(function (k) { vars[k] = base[k]; order.push(k); });
    var written = Object.create(null);
    (W.byFid[side].get(fid) || []).forEach(function (r) {
      if (r[0] > seq) { return; }
      var d = r[3] || {};
      Object.keys(d).forEach(function (k) {
        if (!Object.prototype.hasOwnProperty.call(vars, k) || vars[k] === null) { if (order.indexOf(k) < 0) { order.push(k); } }
        vars[k] = d[k];
        if (r[0] === seq) { written[k] = true; }
      });
    });
    var out = [];
    order.forEach(function (k) { if (vars[k] !== null && vars[k] !== undefined) { out.push(k); } });
    return { names: out, vars: vars, written: written };
  }

  // ======================================================================
  // navigation
  // ======================================================================
  var renderQueued = false;
  function setEntry(i, opts) {
    if (!M.entries.length) { return; }
    S.e = clamp(i, 0, M.entries.length - 1);
    S.det = null;
    afterMove(opts);
  }
  function setDetached(det, opts) {
    S.e = -1;
    S.det = det;
    afterMove(opts);
  }
  function afterMove(opts) {
    opts = opts || {};
    if (!opts.keepChain) { autoChain(); }
    scheduleRender(opts);
  }
  var queuedOpts = null;
  function scheduleRender(opts) {
    if (opts && opts.sync) { renderQueued = false; queuedOpts = null; renderCursor(opts); return; }
    if (renderQueued) { if (opts && opts.flash) { queuedOpts.flash = true; } return; }
    renderQueued = true;
    queuedOpts = Object.assign({}, opts || {});
    requestAnimationFrame(flushRender);
  }
  /** Run a queued cursor render now (no-op when none is queued). */
  function flushRender() {
    if (!renderQueued) { return; }
    var o = queuedOpts || {};
    renderQueued = false; queuedOpts = null;
    renderCursor(o);
  }
  /** Prefer the chain whose links include the current position. */
  function autoChain() {
    var ids = M.entryDivs[S.e] || [];
    if (S.det && S.det.div !== undefined && S.det.div !== null) { ids = [S.det.div]; }
    for (var i = 0; i < ids.length; i++) {
      var d = M.divById[ids[i]];
      if (M.fork && d.id === M.fork.id && M.chains.fork) { S.chain = "fork"; return; }
      if (M.chains["group:" + d.id]) { S.chain = "group:" + d.id; return; }
    }
  }
  function goDiv(d, opts) {
    if (!d) { return; }
    var e = M.divEntry[d.id];
    if (e >= 0) { S.e = e; S.det = null; }
    else {
      S.e = -1;
      S.det = { a: d.a, b: d.b, div: d.id };
      if (M.served) { loadAround(d.a && isNum(d.a.seq) ? "a" : "b", (d.a && isNum(d.a.seq)) ? d.a.seq : (d.b && d.b.seq)); }
    }
    if (M.fork && d.id === M.fork.id && M.chains.fork) { S.chain = "fork"; }
    else if (M.chains["group:" + d.id]) { S.chain = "group:" + d.id; }
    scheduleRender(Object.assign({ flash: true }, opts || {}));
  }
  function goSeqs(seq, locs, opts) {
    // seq = {a, b}; locs = {a: Loc-ish, b: Loc-ish} for the detached fallback
    var e = -1;
    if (seq && isNum(seq.a) && M.idx.a.has(seq.a)) { e = M.idx.a.get(seq.a); }
    else if (seq && isNum(seq.b) && M.idx.b.has(seq.b)) { e = M.idx.b.get(seq.b); }
    else if (seq && isNum(seq.a)) { e = entryNear(M, "a", seq.a, true); }
    if (e < 0 && seq && isNum(seq.b)) { e = entryNear(M, "b", seq.b, true); }
    if (e >= 0) { S.e = e; S.det = null; }
    else {
      S.e = -1;
      S.det = { a: locs && locs.a ? Object.assign({ seq: seq && seq.a }, locs.a) : null,
        b: locs && locs.b ? Object.assign({ seq: seq && seq.b }, locs.b) : null, div: null };
      if (M.served && seq) { loadAround(isNum(seq.a) ? "a" : "b", isNum(seq.a) ? seq.a : seq.b); }
    }
    scheduleRender(Object.assign({ flash: true }, opts || {}));
  }
  function linkLocs(link) {
    var la = null, lb = null;
    if (link.side !== "b") { la = { file: link.file, line: link.line }; }
    if (link.side !== "a") { lb = { file: link.b_file || link.file, line: isNum(link.b_line) ? link.b_line : link.line }; }
    return { a: la, b: lb };
  }
  function goLink(link) {
    goSeqs(link.seq || {}, linkLocs(link), { keepChain: true });
  }
  function step(dir, big) {
    if (!M.entries.length) { return divStep(dir); }
    if (S.e < 0) {
      // from a detached position: go to the nearest entry
      var target = curKey();
      var best = -1;
      for (var i = 0; i < M.entries.length; i++) {
        var en = M.entries[i], k = [isNum(en.a) ? en.a : Infinity, isNum(en.b) ? en.b : Infinity];
        if (dir > 0 ? cmpKey(k, target) > 0 : cmpKey(k, target) < 0) { if (dir > 0) { best = i; break; } best = i; }
      }
      if (best < 0) { best = dir > 0 ? 0 : M.entries.length - 1; }
      setEntry(best);
      return;
    }
    var cur = M.entries[S.e], W = M.windows[cur.w], target = S.e + dir * (big ? 10 : 1);
    if (W && (dir > 0 ? target >= W.e1 : target < W.e0)) {
      // leaving a step window: load the steps beyond it (serve mode) or say what is skipped
      if (M.served && !M.noTraces) {
        if (extendWindow(W, dir, big)) { return; }
        // nothing left to load on this side of the window
        if (!M.windows[W.i + dir]) { toast(dir > 0 ? "This is the last step of the runs." : "This is the first step of the runs."); }
      } else { noteWindowEdge(W, dir); }
    }
    setEntry(target);
  }
  /** Toast for crossing a window edge without loading: the steps in between are not embedded. */
  function noteWindowEdge(W, dir) {
    var N = M.windows[W.i + dir], tot = M.tl.total || {};
    var hint = M.served ? (M.noTraces ? " (traces not kept)" : "") : "; serve a --keep-traces report to browse them";
    if (!N) {
      if (isNum(tot.a) && (M.idx.a.size < tot.a || M.idx.b.size < tot.b)) {
        toast((dir > 0 ? "Last" : "First") + " embedded step: the " + (dir > 0 ? "rest of the runs is" : "steps before are") + " not embedded" + hint + ".");
      }
      return;
    }
    var P = dir > 0 ? W : N, Q = dir > 0 ? N : W, parts = [];
    ["a", "b"].forEach(function (s) {
      if (isNum(P.to[s]) && isNum(Q.from[s]) && Q.from[s] > P.to[s] + 1) { parts.push(upper(s) + " #" + fmtInt(P.to[s] + 1) + "–#" + fmtInt(Q.from[s] - 1)); }
    });
    toast("Jumped over steps not embedded in this report" + (parts.length ? " (" + parts.join(", ") + ")" : "") + hint + ".");
  }
  function curKey() {
    if (S.e >= 0) { var e = M.entries[S.e]; return [isNum(e.a) ? e.a : (sideLoc("a") || {}).seq || 0, isNum(e.b) ? e.b : (sideLoc("b") || {}).seq || 0]; }
    if (S.det) { return [S.det.a && isNum(S.det.a.seq) ? S.det.a.seq : 0, S.det.b && isNum(S.det.b.seq) ? S.det.b.seq : 0]; }
    return [-1, -1];
  }
  function currentDiv() {
    if (S.det && S.det.div !== null && S.det.div !== undefined) { return M.divById[S.det.div]; }
    var ids = M.entryDivs[S.e] || [];
    return ids.length ? M.divById[ids[0]] : null;
  }
  function divStep(dir) {
    var list = visibleDivs();
    if (!list.length) { toast("No divergences in this report."); return; }
    var cur = currentDiv(), k = curKey(), target = null;
    if (cur) {
      var i = M._vis.pos.has(cur.id) ? M._vis.pos.get(cur.id) : -1;
      if (i >= 0) { target = list[clamp(i + dir, 0, list.length - 1)]; if (target === cur) { toast(dir > 0 ? "This is the last divergence." : "This is the first divergence."); return; } }
    }
    if (!target) {
      for (var j = 0; j < list.length; j++) {
        var tk = M.tkey(list[j]).slice(0, 2), c = cmpKey(tk, k);
        if (dir > 0 && c > 0) { target = list[j]; break; }
        if (dir < 0 && c < 0) { target = list[j]; }
      }
    }
    if (!target) { target = dir > 0 ? list[list.length - 1] : list[0]; }
    goDiv(target);
  }
  /** Divergences in time order minus the kinds filtered out (memoized per filter). */
  function visibleDivs() {
    var key = kindsKey();
    if (!M._vis || M._vis.key !== key || M._vis.n !== M.divOrder.length) {
      var list = M.divOrder.filter(function (d) { return !S.kinds[d.kind]; }), pos = new Map();
      list.forEach(function (d, i) { pos.set(d.id, i); });
      M._vis = { key: key, n: M.divOrder.length, list: list, pos: pos };
    }
    return M._vis.list;
  }
  function goFork() { if (M.fork) { goDiv(M.fork); } else { toast("No fork: the runs never diverge."); } }
  function goRoot() {
    var r = M.summary.root;
    if (!r) {
      var fc = M.chains.fork;
      if (fc && fc.origin) { r = fc.origin; }
    }
    if (!r) { toast(M.fork ? "The fork has no causal chain origin in this report." : "No root cause: no divergence."); return; }
    S.chain = M.chains.fork ? "fork" : S.chain;
    S.tab = "chain";
    goSeqs(r.seq || {}, linkLocs(r), { keepChain: true });
  }
  function goOutputFork() {
    var of = M.summary.output_fork;
    if (!of) { toast("The outputs of A and B are identical."); return; }
    S.stream = of.stream || "stdout";
    var key = isNum(of.a_seq) && M.chains["out:a:" + of.a_seq] ? "out:a:" + of.a_seq
      : isNum(of.b_seq) && M.chains["out:b:" + of.b_seq] ? "out:b:" + of.b_seq : null;
    if (key) { S.chain = key; S.tab = "chain"; }
    S.outPick = { stream: S.stream, side: isNum(of.a_seq) ? "a" : "b", off: isNum(of.a_seq) ? of.offset_a : of.offset_b };
    renderOutput();
    var link = key ? M.chains[key].steps[0] : null;
    goSeqs({ a: of.a_seq, b: of.b_seq }, link ? linkLocs(link) : null, { keepChain: !!key });
  }
  function cycleChain() {
    var keys = Object.keys(M.chains);
    if (!keys.length) { toast("This report has no causal chains."); return; }
    var i = keys.indexOf(S.chain);
    S.chain = keys[(i + 1) % keys.length];
    S.tab = "chain";
    var c = M.chains[S.chain];
    var first = c.steps[0] || c.origin;
    if (first) { goLink(first); } else { renderSide(); }
  }

  // ======================================================================
  // top bar
  // ======================================================================
  function logo() {
    return sv("svg", { width: 26, height: 26, viewBox: "0 0 26 26", "aria-hidden": "true" }, [
      sv("rect", { x: 0.5, y: 0.5, width: 25, height: 25, rx: 7, fill: "#121A22", stroke: "#26313C" }),
      sv("path", { d: "M4 13h5c3 0 4-5.5 8-5.5h5", fill: "none", stroke: COL.a, "stroke-width": 2.2, "stroke-linecap": "round" }),
      sv("path", { d: "M4 13h5c3 0 4 5.5 8 5.5h5", fill: "none", stroke: COL.b, "stroke-width": 2.2, "stroke-linecap": "round" }),
      sv("circle", { cx: 9.2, cy: 13, r: 2.6, fill: COL.fork, stroke: "#121A22", "stroke-width": 1.4 })
    ]);
  }
  function runChip(side) {
    var r = M.runs[upper(side)] || {};
    var label = r.label || upper(side);
    var meta = [];
    var ex = r.exit;
    var exOther = (M.runs[upper(other(side))] || {}).exit;
    // a run killed by --timeout has no exit code of its own (the terminal says "timed out" too)
    meta.push(r.timed_out ? h("span", { class: "exit-bad", title: "killed after --timeout" + (isNum(ex) ? " (exit " + ex + ")" : "") }, "timed out")
      : h("span", { class: ex === 0 ? "exit-ok" : (ex === null || ex === undefined ? "" : "exit-bad") },
        "exit " + (ex === null || ex === undefined ? "?" : ex)));
    meta.push(h("i", { class: "sep" }));
    meta.push(h("span", null, plural(r.steps || 0, "step")));
    if (r.seed !== null && r.seed !== undefined && (M.mode === "flaky" || String(r.seed) !== String((M.runs[upper(other(side))] || {}).seed))) {
      meta.push(h("i", { class: "sep" })); meta.push(h("span", null, "seed " + r.seed));
    }
    if (r.git) { meta.push(h("i", { class: "sep" })); meta.push(h("span", { class: "mono", title: r.git.sha }, String(r.git.sha || "").slice(0, 8))); }
    var flags = [];
    if (r.truncated) { flags.push(h("span", { class: "flag", title: "trace hit --max-steps" }, "truncated")); }
    if (r.complete === false) { flags.push(h("span", { class: "flag", title: "the trace has no footer: the process was killed or crashed" }, "incomplete")); }

    var cmd = (r.original_cmd || r.cmd || []).join(" ");
    var title = [upper(side) + ": " + label, "cmd: " + cmd, r.cwd ? "cwd: " + r.cwd : "", r.git ? "rev " + r.git.rev + " (" + r.git.sha + ")" : "",
      isNum(r.duration_ms) ? "duration " + fmtInt(r.duration_ms) + " ms" : ""].filter(Boolean).join("\n");
    void exOther;
    return h("div", { class: "run " + side, title: title }, [
      h("span", { class: "run-tag" }, upper(side)),
      label !== upper(side) ? h("span", { class: "run-label" }, label) : null,
      h("span", { class: "run-meta" }, meta), flags,
      cmd ? cmdNode(side) : null
    ]);
  }
  /** The command of one run; when the two commands differ, the arguments from
   *  the first differing one on never shrink, so the ellipsis eats the shared
   *  prefix ("python invoice.py data/ok.csv" vs ".../bad.csv"). */
  function cmdNode(side) {
    var mine = (M.runs[upper(side)] || {}), theirs = (M.runs[upper(other(side))] || {});
    var ca = (mine.original_cmd || mine.cmd || []).map(String), cb = (theirs.original_cmd || theirs.cmd || []).map(String);
    var k = 0;
    while (k < ca.length && k < cb.length && ca[k] === cb[k]) { k++; }
    if (k === 0 || (k >= ca.length && ca.length === cb.length)) { return h("span", { class: "run-cmd" }, ca.join(" ")); }
    // the first differing argument marks the characters that differ ("100" vs "1OO")
    var diffArg = null;
    if (k < ca.length && k < cb.length) {
      var dn = side === "a" ? diffNodes(ca[k], cb[k])[0] : diffNodes(cb[k], ca[k])[1];
      diffArg = h("span", { class: "cmd-arg" }, Array.prototype.slice.call(dn.childNodes));
    }
    var rest = ca.slice(diffArg ? k + 1 : k).join(" ");
    return h("span", { class: "run-cmd split" }, [h("span", { class: "cmd-pre" }, ca.slice(0, k).join(" ") + "\u00a0"),
      h("span", { class: "cmd-diff" }, diffArg ? [diffArg, rest ? " " + rest : null] : rest)]);
  }
  function renderTop() {
    var top = clear($("fp-top"));
    var s = M.summary, hasDiv = M.divs.length > 0;
    var verdict = s.verdict || (hasDiv ? "The runs diverge." : "No divergence: both runs executed the same steps with equal values.");
    var row1 = h("div", { class: "tb-row" }, [
      h("div", { class: "brand", title: "forkpoint " + ((M.R.tool || {}).version || "") }, [logo(), h("span", { class: "brand-name" }, "forkpoint")]),
      h("span", { class: "mode", title: "report mode" }, M.mode),
      h("div", { class: "verdict-icon" + (hasDiv && !s.internal_only ? "" : " ok"), title: s.internal_only ? "The runs behave identically: only internal values differ" : null },
        icon(hasDiv && !s.internal_only ? "fork" : "check", 15)),
      h("div", { class: "verdict", title: verdict + "\n(click to show it all)", onclick: function () { this.classList.toggle("open"); } }, richText(verdict)),
      h("div", { class: "jumps" }, [
        jumpBtn("Fork", "f", COL.fork, goFork, !M.fork, "Jump to the first divergence (the fork)"),
        jumpBtn("Root", "r", COL.chain, goRoot, !(s.root || (M.chains.fork && M.chains.fork.origin)), "Jump to the origin of the fork's causal chain"),
        jumpBtn("Output", "o", "#E8E6E3", goOutputFork, !s.output_fork, "Jump to the first differing output character"),
        h("button", { class: "btn icon", title: "Search variables, lines, functions (/)", onclick: openSearch }, icon("search", 15)),
        h("button", { class: "btn icon", title: "Keyboard shortcuts (?)", onclick: openHelp }, icon("key", 15))
      ])
    ]);
    var counts = h("div", { class: "counts" });
    var c = s.counts || {};
    Object.keys(c).forEach(function (k) {
      counts.appendChild(h("button", { class: "count", style: { cursor: "pointer", background: "transparent" }, title: "Show " + k + " divergences",
        onclick: function () { S.tab = "divs"; S.kinds = {}; Object.keys(c).forEach(function (o) { if (o !== k) { S.kinds[o] = true; } }); renderSide(); } },
      [h("i", { style: { background: KIND_COLOR[k] || "#999" } }), (KIND_LABEL[k] || k).toLowerCase(), h("b", null, fmtInt(c[k]))]));
    });
    if (hasDiv) {
      counts.appendChild(h("span", { class: "stat", title: "matched step pairs / max(steps A, steps B)" },
        ["matched ", h("b", null, Math.round((s.match_ratio || 0) * 1000) / 10 + "%")]));
      counts.appendChild(h("span", { class: "stat", title: "matched equal steps before the first divergence" },
        ["identical prefix ", h("b", null, fmtInt(s.identical_prefix || 0))]));
    }
    var budget = budgetStat();
    if (budget) { counts.appendChild(budget); }
    var row2 = h("div", { class: "tb-row tb-runs" }, [h("div", { class: "chips" }, [runChip("a"), runChip("b")]), counts]);
    append(top, [row1, row2]);
    // banner: warnings
    var warn = (s.warnings || []).slice();
    if (!(M.tl.windows || []).length && hasDiv) {
      warn.push("This report embeds no step windows, so the source, variables and stack follow the divergence locations only.");
    }
    var banner = $("fp-banner");
    clear(banner);
    if (warn.length) {
      banner.hidden = false;
      banner.appendChild(icon("warn", 14, "#FBBF24"));
      warn.forEach(function (w, i) { banner.appendChild(h("span", null, (i ? " \u00b7 " : "") + w)); });
    } else { banner.hidden = true; }
  }
  /** "steps embedded N / M" when the step windows do not cover both runs
   *  (viewer data budget: +-250 steps around points of interest, at most
   *  60,000 per run); null when everything is embedded. */
  function budgetStat() {
    var tot = M.tl.total || {};
    if (!isNum(tot.a) || !isNum(tot.b) || !(M.tl.windows || []).length) { return null; }
    var na = M.idx.a.size, nb = M.idx.b.size;
    if (na >= tot.a && nb >= tot.b) { return null; }
    var how = !M.served ? "Run forkpoint view --serve on a report made with --keep-traces to browse every step."
      : M.noTraces ? "This report was made without --keep-traces, so no more steps can be loaded."
        : "Steps outside the windows are loaded from the kept traces as you move (← → past a window edge).";
    return h("span", { class: "stat budget", title: "Full step data is embedded only around divergences, chain links and differing output (±250 steps each, at most 60,000 steps per run): A " +
      fmtInt(na) + " of " + fmtInt(tot.a) + ", B " + fmtInt(nb) + " of " + fmtInt(tot.b) + ". " + how },
    ["steps embedded ", h("b", null, fmtInt(na + nb) + " / " + fmtInt(tot.a + tot.b))]);
  }
  function jumpBtn(label, key, color, fn, disabled, title) {
    return h("button", { class: "btn", onclick: fn, disabled: disabled, title: title + " (" + key + ")" },
      [h("span", { class: "dot", style: { background: color } }), label, h("kbd", null, key)]);
  }

  // ======================================================================
  // subway map
  // ======================================================================
  var MAP = { H: 172, yc: 104, off: 30, braid: 1.6, L: 58, R: 124, curve: 24 };
  var mapState = null;

  function mapLayout(width) {
    var segs = M.segments, n = segs.length;
    var weights = segs.map(function (s) {
      return s.t === "same" ? 1 + Math.log2(1 + Math.max(0, s.n)) : 3.2 + 1.6 * Math.log2(1 + Math.max(s.na, s.nb, 1));
    });
    var inner = Math.max(200, width - MAP.L - MAP.R), tot = weights.reduce(function (x, y) { return x + y; }, 0) || 1;
    var widths = weights.map(function (w, i) { return Math.max(w * inner / tot, segs[i].t === "same" ? 26 : 92); });
    var sum = widths.reduce(function (x, y) { return x + y; }, 0);
    if (sum < inner) { var k = inner / sum; widths = widths.map(function (w) { return w * k; }); sum = inner; }
    var W = MAP.L + sum + MAP.R, x = MAP.L, lay = { W: W, segs: [], anchors: { a: [], b: [] } };
    for (var i = 0; i < n; i++) {
      var s = segs[i], x0 = x, x1 = x + widths[i];
      var c = Math.min(MAP.curve, (x1 - x0) / 3);
      var g = { s: s, x0: x0, x1: x1, c: c, i: i };
      lay.segs.push(g);
      ["a", "b"].forEach(function (side) {
        var r = s[side];
        if (!r || !isNum(r[0])) { return; }
        var ns = s.t === "same" ? s.n : (side === "a" ? s.na : s.nb);
        var lo, hi;
        if (s.t === "same") { lo = x0 + 3; hi = x1 - 3; } else { lo = x0 + c + 4; hi = (s.t === "end" ? x1 - 10 : x1 - c - 4); }
        if (r[0] === r[1] || ns <= 1) { lay.anchors[side].push([r[0], (lo + hi) / 2]); if (r[1] !== r[0]) { lay.anchors[side].push([r[1], (lo + hi) / 2 + 0.01]); } }
        else { lay.anchors[side].push([r[0], lo]); lay.anchors[side].push([r[1], hi]); }
      });
      x = x1;
    }
    ["a", "b"].forEach(function (side) { lay.anchors[side].sort(function (p, q) { return p[0] - q[0] || p[1] - q[1]; }); });
    lay.xEnd = x;
    return lay;
  }
  function xOf(lay, side, seq) {
    var an = lay.anchors[side];
    if (!isNum(seq)) { return null; }
    if (!an.length) {
      var oth = lay.anchors[other(side)];
      if (!oth.length) { return MAP.L; }
      an = oth;
    }
    if (seq <= an[0][0]) { return an[0][1]; }
    if (seq >= an[an.length - 1][0]) { return an[an.length - 1][1]; }
    var i = bisectRight(an, seq, function (p) { return p[0]; });
    var p0 = an[i - 1], p1 = an[i];
    if (p1[0] === p0[0]) { return p0[1]; }
    return p0[1] + (p1[1] - p0[1]) * (seq - p0[0]) / (p1[0] - p0[0]);
  }
  function trunkY(side) { return MAP.yc + (side === "a" ? -MAP.braid : MAP.braid); }
  function splitY(side) { return MAP.yc + (side === "a" ? -MAP.off : MAP.off); }
  function sideSplits(g, side) {
    if (g.s.t === "same") { return false; }
    return (side === "a" ? g.s.na : g.s.nb) > 0;
  }
  function smooth(t) { t = clamp(t, 0, 1); return t * t * (3 - 2 * t); }
  function yOf(lay, side, x) {
    for (var i = 0; i < lay.segs.length; i++) {
      var g = lay.segs[i];
      if (x < g.x0 - 0.01 || x > g.x1 + 0.01) { continue; }
      if (!sideSplits(g, side)) { return g.s.t === "same" ? trunkY(side) : MAP.yc + (side === "a" ? -4 : 4); }
      var y0 = trunkY(side), y1 = splitY(side);
      if (x < g.x0 + g.c) { return y0 + (y1 - y0) * smooth((x - g.x0) / g.c); }
      if (g.s.t === "fork" && x > g.x1 - g.c) { return y0 + (y1 - y0) * smooth((g.x1 - x) / g.c); }
      return y1;
    }
    var last = lay.segs[lay.segs.length - 1];
    if (last && last.s.t === "end" && x > last.x1 && sideSplits(last, side)) { return splitY(side); }
    return trunkY(side);
  }
  function segPath(g, side) {
    var y0 = trunkY(side), y1 = splitY(side), x0 = g.x0, x1 = g.x1, c = g.c;
    if (!sideSplits(g, side)) {
      if (g.s.t === "same") { return "M" + x0 + " " + y0 + "H" + x1; }
      var yn = MAP.yc + (side === "a" ? -4 : 4);
      return "M" + x0 + " " + y0 + "C" + (x0 + c / 2) + " " + y0 + " " + (x0 + c / 2) + " " + yn + " " + (x0 + c) + " " + yn +
        (g.s.t === "fork" ? "H" + (x1 - c) + "C" + (x1 - c / 2) + " " + yn + " " + (x1 - c / 2) + " " + y0 + " " + x1 + " " + y0 : "H" + x1);
    }
    var d = "M" + x0 + " " + y0 + "C" + (x0 + c / 2) + " " + y0 + " " + (x0 + c / 2) + " " + y1 + " " + (x0 + c) + " " + y1;
    if (g.s.t === "fork") { d += "H" + (x1 - c) + "C" + (x1 - c / 2) + " " + y1 + " " + (x1 - c / 2) + " " + y0 + " " + x1 + " " + y0; }
    else { d += "H" + x1; }
    return d;
  }

  // ---- map labels: collision-free placement -------------------------------
  // Every label (exit, FORK badge, exception / extra / missing, region,
  // rotated call labels, step counts, "start") is queued with a priority and
  // its outline (a rotated rectangle for the -38 degree call labels), then
  // placed in priority order; a label that would overlap one already placed
  // is dropped (its station keeps the tooltip).
  var measureCtx = null, measureFonts = null, measureMemo = {};
  function textWidth(text, fam, size) {
    var key = fam + size + "\u0000" + text;
    if (measureMemo[key] !== undefined) { return measureMemo[key]; }
    if (!measureCtx) {
      var cs = getComputedStyle(document.documentElement);
      measureFonts = { ui: cs.getPropertyValue("--fp-ui") || "sans-serif", mono: cs.getPropertyValue("--fp-mono") || "monospace" };
      try { measureCtx = document.createElement("canvas").getContext("2d"); } catch (err) { measureCtx = null; }
    }
    var w;
    if (measureCtx) { measureCtx.font = (fam === "mono" ? "600 " : "") + size + "px " + measureFonts[fam]; w = measureCtx.measureText(text).width; }
    else { w = text.length * size * (fam === "mono" ? 0.62 : 0.56); }
    measureMemo[key] = w;
    return w;
  }
  function polyOf(pts) {
    var bb = [Infinity, Infinity, -Infinity, -Infinity];
    pts.forEach(function (q) { bb[0] = Math.min(bb[0], q[0]); bb[1] = Math.min(bb[1], q[1]); bb[2] = Math.max(bb[2], q[0]); bb[3] = Math.max(bb[3], q[1]); });
    return { pts: pts, bb: bb };
  }
  /** Separating-axis test for two convex polygons (overlap deeper than 0.5 px). */
  function polysOverlap(p, q) {
    if (p.bb[2] <= q.bb[0] || q.bb[2] <= p.bb[0] || p.bb[3] <= q.bb[1] || q.bb[3] <= p.bb[1]) { return false; }
    var polys = [p.pts, q.pts];
    for (var k = 0; k < 2; k++) {
      var P = polys[k];
      for (var i = 0; i < P.length; i++) {
        var a = P[i], b = P[(i + 1) % P.length], nx = a[1] - b[1], ny = b[0] - a[0], len = Math.sqrt(nx * nx + ny * ny) || 1;
        nx /= len; ny /= len;
        var r = [polys[0], polys[1]].map(function (Q) {
          var lo = Infinity, hi = -Infinity;
          Q.forEach(function (v) { var d = v[0] * nx + v[1] * ny; if (d < lo) { lo = d; } if (d > hi) { hi = d; } });
          return [lo, hi];
        });
        if (r[0][1] - r[1][0] <= 0.5 || r[1][1] - r[0][0] <= 0.5) { return false; }
      }
    }
    return true;
  }
  /** Outline of an SVG text: anchor point (x, y), font, anchor, rotation (deg, about (x, y)). */
  function textPoly(x, y, text, fam, size, anchor, rot) {
    var w = textWidth(text, fam, size) * 1.05, x0 = anchor === "middle" ? x - w / 2 : anchor === "end" ? x - w : x;
    // vertical extent = the font box (what the glyphs and getBBox occupy), not just the cap height
    var pts = [[x0 - 1, y - size * 0.98], [x0 + w + 1, y - size * 0.98], [x0 + w + 1, y + size * 0.32], [x0 - 1, y + size * 0.32]];
    if (rot) {
      var t = rot * Math.PI / 180, c = Math.cos(t), sn = Math.sin(t);
      pts = pts.map(function (q) { var dx = q[0] - x, dy = q[1] - y; return [x + dx * c - dy * sn, y + dx * sn + dy * c]; });
    }
    return polyOf(pts);
  }
  function labelQueue() {
    var q = [];
    return {
      text: function (prio, el, x, y, text, fam, size, anchor, rot) { q.push({ prio: prio, n: q.length, el: el, poly: textPoly(x, y, text, fam, size, anchor, rot || 0) }); },
      box: function (prio, el, x0, y0, x1, y1) { q.push({ prio: prio, n: q.length, el: el, poly: polyOf([[x0 - 2, y0 - 1], [x1 + 2, y0 - 1], [x1 + 2, y1 + 1], [x0 - 2, y1 + 1]]) }); },
      place: function (parent) {
        q.sort(function (a, b) { return a.prio - b.prio || a.n - b.n; });
        var grid = new Map(), CELL = 64, placed = [];
        q.forEach(function (it) {
          var k0 = Math.floor(it.poly.bb[0] / CELL), k1 = Math.floor(it.poly.bb[2] / CELL), k;
          for (k = k0; k <= k1; k++) {
            var cell = grid.get(k);
            if (cell) { for (var i = 0; i < cell.length; i++) { if (polysOverlap(cell[i], it.poly)) { return; } } }
          }
          for (k = k0; k <= k1; k++) { if (!grid.has(k)) { grid.set(k, []); } grid.get(k).push(it.poly); }
          it.el._poly = it.poly;
          placed.push(it);
          parent.appendChild(it.el);
        });
        return placed.length;
      }
    };
  }
  function renderMap() {
    var host = clear($("fp-subway"));
    var head = h("div", { class: "map-h" }, [
      h("span", { class: "card-t" }, "Timeline"),
      h("div", { class: "legend" }, [
        legendItem(sv("path", { d: "M1 4h16", stroke: COL.a, "stroke-width": 2.4 }), "A"),
        legendItem(sv("path", { d: "M1 4h16", stroke: COL.b, "stroke-width": 2.4 }), "B"),
        legendItem([sv("path", { d: "M1 2.5h16", stroke: COL.trunk, "stroke-width": 1.6 }), sv("path", { d: "M1 5.5h16", stroke: COL.trunk, "stroke-width": 1.6 })], "agree"),
        legendItem(sv("circle", { cx: 9, cy: 4, r: 3.6, fill: COL.fork }), "fork"),
        legendItem(sv("circle", { cx: 9, cy: 4, r: 3, fill: COL.bg, stroke: COL.div, "stroke-width": 1.6 }), "divergence"),
        legendItem(sv("rect", { x: 5.5, y: 0.5, width: 7, height: 7, fill: "#FB923C", transform: "rotate(45 9 4)" }), "exception"),
        legendItem(sv("rect", { x: 5.5, y: 0.5, width: 7, height: 7, fill: "none", stroke: COL.trunk, "stroke-width": 1.4 }), "extra / missing"),
        legendItem(sv("path", { d: "M9 0v8", stroke: "#A7B0BA", "stroke-width": 1.6 }), "output"),
        legendItem(sv("circle", { cx: 9, cy: 4, r: 3, fill: COL.bg, stroke: COL.trunk, "stroke-width": 1.6 }), "call")
      ]),
      h("div", { class: "pos", id: "fp-pos" })
    ]);
    var scroll = h("div", { class: "mapscroll" });
    append(host, [head, scroll]);
    var width = Math.max(720, scroll.clientWidth || host.clientWidth || 1200);
    var lay = mapLayout(width);
    var svg = sv("svg", { class: "map", width: lay.W, height: MAP.H, viewBox: "0 0 " + lay.W + " " + MAP.H, role: "img",
      "aria-label": "Subway map of both runs: shared trunk while they agree, split tracks where they diverge" });
    var defs = sv("defs");
    svg.appendChild(defs);
    // z-order: the playhead line runs under the labels (which have a halo),
    // its dots and handle sit on top of the stations
    var gBands = sv("g"), gTrack = sv("g"), gPh = sv("g", { class: "playhead" }), gLabels = sv("g"), gSt = sv("g"), gPhTop = sv("g", { class: "playhead" });
    append(svg, [gBands, gTrack, gPh, gLabels, gSt]);
    var labels = labelQueue(), bands = new Map();

    // start terminus + lead-in
    var x0 = lay.segs.length ? lay.segs[0].x0 : MAP.L, xs = 26;
    ["a", "b"].forEach(function (side) {
      gTrack.appendChild(sv("path", { d: "M" + xs + " " + trunkY(side) + "H" + x0, stroke: COL.trunk, "stroke-width": 2, fill: "none", opacity: 0.9 }));
    });
    gSt.appendChild(sv("circle", { cx: xs, cy: MAP.yc, r: 6, fill: COL.bg, stroke: COL.trunk, "stroke-width": 2.2 }));
    labels.text(7, sv("text", { x: xs, y: MAP.yc + 24, "text-anchor": "middle", class: "st-label dim" }, "start"), xs, MAP.yc + 24, "start", "ui", 10.5, "middle");

    // segments
    lay.segs.forEach(function (g, gi) {
      var s = g.s;
      if (s.t !== "same" && !isNum(s.region)) {
        // steps of one run that belong to no divergence (git: statements that exist in
        // one revision only): a detour of that run's lane, not a divergence region
        var who = s.na && !s.nb ? "A only" : s.nb && !s.na ? "B only" : "one run only", nn = Math.max(s.na, s.nb);
        labels.text(4, sv("text", { x: (g.x0 + g.x1) / 2, y: 19, "text-anchor": "middle", class: "seg-n" }, [
          sv("title", null, plural(nn, "step") + " that ran in " + (who === "one run only" ? "one run" : "run " + who.charAt(0)) +
            " only and belong to no divergence (in git mode: code that exists in one revision only)"), who + " \u00b7 " + plural(nn, "step")]),
        (g.x0 + g.x1) / 2, 19, who + " \u00b7 " + plural(nn, "step"), "mono", 10, "middle");
      } else if (s.t !== "same") {
        var reg = M.regionById[s.region];
        var band = sv("rect", { x: g.x0, y: 6, width: g.x1 - g.x0, height: MAP.H - 12, rx: 8, class: "region-band", "data-region": s.region });
        gBands.appendChild(band);
        if (!bands.has(s.region)) { bands.set(s.region, []); }
        bands.get(s.region).push(band);
        var rl = reg ? (reg.file + ":" + reg.fork_line + (isNum(reg.b_line) && reg.b_line !== reg.fork_line ? " \u2192 " + reg.b_line : "")) : s.label;
        var rMain = (s.t === "end" ? "never rejoins \u00b7 " : "") + shortText(rl || "region", 28), rA = "A " + fmtInt(s.na), rB = "\u00b7 B " + fmtInt(s.nb) + " steps";
        labels.text(4, sv("text", { x: (g.x0 + g.x1) / 2, y: 19, "text-anchor": "middle", class: "region-label" }, [
          sv("title", null, "Divergence region at " + (rl || "?") + ": A ran " + plural(s.na, "step") + " and B ran " + plural(s.nb, "step") + " before the runs " + (s.t === "end" ? "ended (they never rejoin)" : "rejoined")),
          rMain, sv("tspan", { class: "seg-n", dx: 8, style: "fill:" + COL.a }, rA), sv("tspan", { class: "seg-n", dx: 5, style: "fill:" + COL.b }, rB)]),
        (g.x0 + g.x1) / 2, 19, rMain + "  " + rA + "  " + rB, "mono", 10.5, "middle");
      }
      ["a", "b"].forEach(function (side) {
        var col = s.t === "same" ? COL.trunk : COL[side];
        var stroke = col;
        if (s.t !== "same") {
          var gid = "g" + gi + side;
          var c0 = (g.c / (g.x1 - g.x0)), grad = sv("linearGradient", { id: gid, gradientUnits: "userSpaceOnUse", x1: g.x0, x2: g.x1, y1: 0, y2: 0 }, [
            sv("stop", { offset: 0, "stop-color": COL.trunk }), sv("stop", { offset: clamp(c0, 0, 0.5), "stop-color": col }),
            sv("stop", { offset: s.t === "fork" ? clamp(1 - c0, 0.5, 1) : 1, "stop-color": col }), sv("stop", { offset: 1, "stop-color": s.t === "fork" ? COL.trunk : col })]);
          defs.appendChild(grad);
          stroke = "url(#" + gid + ")";
        }
        var splits = sideSplits(g, side);
        if (s.t !== "same" && splits) {
          gTrack.appendChild(sv("path", { d: segPath(g, side), stroke: COL[side], "stroke-width": 9, fill: "none", opacity: 0.08, "stroke-linecap": "round" }));
        }
        gTrack.appendChild(sv("path", { d: segPath(g, side), stroke: stroke, "stroke-width": s.t === "same" ? 2 : 2.6, fill: "none",
          "stroke-linecap": "round", opacity: s.t !== "same" && !splits ? 0.55 : 1 }));
      });
      // counts
      if (s.t === "same" && g.x1 - g.x0 > 70 && s.n > 0) {
        labels.text(6, sv("text", { x: (g.x0 + g.x1) / 2, y: MAP.yc + 17, "text-anchor": "middle", class: "seg-n" }, plural(s.n, "step")), (g.x0 + g.x1) / 2, MAP.yc + 17, plural(s.n, "step"), "mono", 10, "middle");
      }
    });
    // lead-out to exit
    var xe = lay.xEnd, last = lay.segs[lay.segs.length - 1], xt = xe + 34;
    ["a", "b"].forEach(function (side) {
      var y = last && last.s.t === "end" && sideSplits(last, side) ? splitY(side) : trunkY(side);
      gTrack.appendChild(sv("path", { d: "M" + xe + " " + y + "H" + xt, stroke: last && last.s.t === "end" ? COL[side] : COL.trunk, "stroke-width": 2, fill: "none" }));
    });
    drawExit(gSt, labels, lay, xt, last);

    // stations
    drawStations(gSt, labels, lay);
    labels.place(gLabels);
    svg.appendChild(gPhTop);
    scroll.appendChild(svg);

    // minimap
    var mm = renderMinimap(host, width);
    mapState = { lay: lay, svg: svg, ph: gPh, phTop: gPhTop, scroll: scroll, mm: mm, entX: null, bands: bands, bandReg: undefined };
    computeEntryXs();
    wireMap(svg);
    updatePlayhead();
  }
  function legendItem(node, label) {
    return h("span", null, [sv("svg", { width: 18, height: 8, viewBox: "0 0 18 8" }, node), label]);
  }
  function drawExit(gSt, labels, lay, xt, last) {
    var ra = M.runs.A || {}, rb = M.runs.B || {};
    var ea = ra.exit, eb = rb.exit;
    var split = last && last.s.t === "end";
    var label = function (e, r) { return r && r.timed_out ? "timed out" : "exit " + (e === null || e === undefined ? "?" : e); };
    if (!split && ea === eb && !ra.timed_out && !rb.timed_out) {
      gSt.appendChild(sv("rect", { x: xt - 4, y: MAP.yc - 9, width: 8, height: 18, rx: 4, fill: COL.trunk }));
      labels.text(0, sv("text", { x: xt + 10, y: MAP.yc + 4, class: "st-label", style: "font-weight:600" }, label(ea)), xt + 10, MAP.yc + 4, label(ea), "ui", 10.5, "start");
      return;
    }
    ["a", "b"].forEach(function (side) {
      var y = split ? splitY(side) : trunkY(side) + (side === "a" ? -8 : 8), e = side === "a" ? ea : eb;
      gSt.appendChild(sv("rect", { x: xt - 4, y: y - 6, width: 8, height: 12, rx: 3, fill: COL[side] }));
      var r = side === "a" ? ra : rb;
      labels.text(0, sv("text", { x: xt + 10, y: y + 4, class: "st-label", style: "font-weight:650;fill:" + (e === 0 && !r.timed_out ? COL.trunk : COL.fork) }, upper(side) + " " + label(e, r)),
        xt + 10, y + 4, upper(side) + " " + label(e, r), "ui", 10.5, "start");
    });
  }
  function stationXY(lay, st) {
    var d = isNum(st.div) ? M.divById[st.div] : null;
    var reg = d && isNum(d.region) ? M.regionById[d.region] : null;
    var out = [];
    // one FORK marker, where the region's lanes split, also when the fork is not
    // the region's first divergence (an exception surfacing in an enclosing
    // statement that started earlier): a marker per lane drew two FORK badges
    if (reg && st.t === "fork") {
      for (var i = 0; i < lay.segs.length; i++) {
        var g = lay.segs[i];
        if (g.s.t !== "same" && g.s.region === reg.id) { out.push({ x: g.x0 + 2, y: MAP.yc, side: "both" }); return out; }
      }
    }
    // an output tick sits where the text was written (st.at: the O event), which for
    // print(f(x)) is after f ran, not where the writing statement started
    var pa = st.at && isNum(st.at.a) ? st.at.a : st.a, pb = st.at && isNum(st.at.b) ? st.at.b : st.b;
    var hasA = isNum(pa), hasB = isNum(pb);
    if (hasA && hasB) {
      var xa = xOf(lay, "a", pa), xb = xOf(lay, "b", pb), ya = yOf(lay, "a", xa), yb = yOf(lay, "b", xb);
      if (Math.abs(ya - yb) < 8 && Math.abs(xa - xb) < 6) { out.push({ x: xa, y: MAP.yc, side: "both" }); }
      else {
        var only = st.t === "exc" && d && d.detail ? (d.detail.a && !d.detail.b ? "a" : d.detail.b && !d.detail.a ? "b" : null) : null;
        if (only !== "b") { out.push({ x: xa, y: ya, side: "a" }); }
        if (only !== "a") { out.push({ x: xb, y: yb, side: "b" }); }
      }
    } else if (hasA) { var x1 = xOf(lay, "a", pa); out.push({ x: x1, y: yOf(lay, "a", x1), side: "a" }); }
    else if (hasB) { var x2 = xOf(lay, "b", pb); out.push({ x: x2, y: yOf(lay, "b", x2), side: "b" }); }
    else if (d) {
      var s2 = d.a && isNum(d.a.seq) ? "a" : "b", L = d[s2];
      if (L && isNum(L.seq)) { var x3 = xOf(lay, s2, L.seq); out.push({ x: x3, y: yOf(lay, s2, x3), side: s2 }); }
    }
    return out;
  }
  function outDiffers(st) {
    return (isNum(st.a) && M.chains["out:a:" + st.a]) || (isNum(st.b) && M.chains["out:b:" + st.b]);
  }
  function drawStations(gSt, labels, lay) {
    var order = { out: 0, call: 1, div: 2, missing: 3, extra: 3, exc: 4, exit: -1, fork: 5 };
    var sts = M.stations.slice().sort(function (p, q) { return (order[p.t] || 0) - (order[q.t] || 0); });
    // one label per ~70px and side: thousands of extra iterations must not paint a solid bar of text
    var seenMarker = {}, lastLabel = {}, labelRoom = function (key, x) {
      if (isNum(lastLabel[key]) && Math.abs(x - lastLabel[key]) < 110) { return false; }
      lastLabel[key] = x; return true;
    };
    sts.forEach(function (st) {
      if (st.t === "exit") { return; }
      if (st.t === "call" && ((st.a === 0 && st.label === "main") || (st.b === 0 && st.label === "main" && !isNum(st.a)))) { return; }
      stationXY(lay, st).forEach(function (p) {
        // markers of one kind closer than 3px on one track are drawn once (dense extra iterations)
        if (st.t !== "fork" && st.t !== "call") {
          var bucket = st.t + ":" + p.side + ":" + Math.round(p.x / 3) + ":" + Math.round(p.y / 3);
          if (seenMarker[bucket]) { return; }
          seenMarker[bucket] = true;
        }
        var g = sv("g", { class: "station", "data-t": st.t }), col = p.side === "both" ? COL.trunk : COL[p.side];
        if (st.t === "call") {
          g.appendChild(sv("circle", { class: "st-core", cx: p.x, cy: p.y, r: 3.6, fill: COL.bg, stroke: col, "stroke-width": 1.8 }));
          var ly = p.y - (p.side === "both" ? 10 : 8), ct = shortText(st.label === "main" ? "main" : st.label, 22) + (st.label.indexOf("mod:") === 0 ? "" : "()");
          labels.text(5, sv("text", { x: p.x + 3, y: ly, class: "st-label", transform: "rotate(-38 " + (p.x + 3) + " " + ly + ")" }, ct),
            p.x + 3, ly, ct, "ui", 10.5, "start", -38);
        } else if (st.t === "fork") {
          g.appendChild(sv("circle", { class: "fork-pulse", cx: p.x, cy: p.y, r: 6.5, fill: "none", stroke: COL.fork, "stroke-width": 2 }));
          g.appendChild(sv("circle", { class: "fork-pulse p2", cx: p.x, cy: p.y, r: 6.5, fill: "none", stroke: COL.fork, "stroke-width": 2 }));
          g.appendChild(sv("circle", { class: "st-core", cx: p.x, cy: p.y, r: 7, fill: COL.fork, stroke: COL.bg, "stroke-width": 2.5 }));
          g.appendChild(sv("circle", { cx: p.x, cy: p.y, r: 2.2, fill: "#fff" }));
          // badge below-left of the marker, or below-right when that would leave the map
          var bx = p.x - 48 < 2 ? p.x + 10 : p.x - 48;
          var fl = sv("g", { "pointer-events": "none" }, [
            sv("rect", { x: bx, y: p.y + 9, width: 38, height: 15, rx: 4, fill: COL.fork }),
            sv("text", { x: bx + 19, y: p.y + 20, "text-anchor": "middle", style: "font-size:9.5px;font-weight:800;letter-spacing:.1em;fill:#fff" }, "FORK")]);
          labels.box(1, fl, bx, p.y + 9, bx + 38, p.y + 24);
        } else if (st.t === "div") {
          g.appendChild(sv("circle", { class: "st-core", cx: p.x, cy: p.y, r: 4.4, fill: COL.bg, stroke: COL.div, "stroke-width": 2 }));
        } else if (st.t === "exc") {
          g.appendChild(sv("rect", { class: "st-core", x: p.x - 5.5, y: p.y - 5.5, width: 11, height: 11, fill: "#FB923C", stroke: COL.bg,
            "stroke-width": 2, transform: "rotate(45 " + p.x + " " + p.y + ")" }));
          var ely = p.y + (p.side === "a" ? -14 : 22);
          if (labelRoom("exc:" + p.side, p.x)) {
            labels.text(2, sv("text", { x: p.x, y: ely, "text-anchor": "middle", class: "st-label", style: "fill:#FDBA74" }, shortText(st.label, 22)), p.x, ely, shortText(st.label, 22), "ui", 10.5, "middle");
          }
        } else if (st.t === "extra" || st.t === "missing") {
          var c2 = p.side === "both" ? COL.trunk : COL[p.side];
          g.appendChild(sv("rect", { class: "st-core", x: p.x - 5, y: p.y - 5, width: 10, height: 10, rx: 1.5, fill: st.t === "extra" ? c2 : COL.bg,
            stroke: st.t === "extra" ? COL.bg : c2, "stroke-width": st.t === "extra" ? 2 : 2 }));
          var xly = p.y + (p.side === "a" ? -12 : 21);
          if (labelRoom("xm:" + p.side, p.x)) {
            var xt2 = (st.t === "extra" ? "+ " : "\u2212 ") + shortText(st.label, 20);
            labels.text(3, sv("text", { x: p.x, y: xly, "text-anchor": "middle", class: "st-label", style: "fill:" + c2 }, xt2), p.x, xly, xt2, "ui", 10.5, "middle");
          }
        } else if (st.t === "out") {
          var diff = outDiffers(st);
          var oy = p.y + (p.side === "a" ? -4 : 4), dir = p.side === "a" ? -1 : 1;
          if (p.side === "both") { oy = p.y + 3; dir = 1; }
          g.appendChild(sv("path", { class: "st-core", d: "M" + p.x + " " + oy + "v" + (dir * 8), stroke: diff ? COL.chain : "#7D8894", "stroke-width": diff ? 2.2 : 1.6, "stroke-linecap": "round" }));
        }
        g.appendChild(sv("circle", { class: "st-hit", cx: p.x, cy: p.y, r: 10, "data-sid": M.stations.indexOf(st) }));
        if (isNum(st.div) && M.divById[st.div]) {
          // divergence stations are keyboard stops (Enter / Space go there)
          var sd = M.divById[st.div];
          setAttrs(g, { tabindex: 0, role: "button", "aria-label": (M.fork && sd.id === M.fork.id ? "fork: " : "") + (KIND_LABEL[sd.kind] || sd.kind) + " at " + divWhere(sd) });
          g.addEventListener("keydown", function (ev) { if (activateKey(ev)) { clickStation(st, p); } });
        }
        g.addEventListener("pointerenter", function (ev) { showTip(ev, stationTip(st, p)); });
        g.addEventListener("pointerleave", hideTip);
        g.addEventListener("pointerdown", function (ev) { ev.stopPropagation(); });
        g.addEventListener("click", function (ev) { ev.stopPropagation(); clickStation(st, p); });
        gSt.appendChild(g);
      });
    });
  }
  function stationTip(st, p) {
    var d = isNum(st.div) ? M.divById[st.div] : null;
    var kind = { call: "call", fork: "fork", div: "divergence", exc: "exception", extra: "extra", missing: "missing", out: "output", exit: "exit" }[st.t] || st.t;
    var lines = [h("div", { class: "tk" }, d ? (KIND_LABEL[d.kind] || d.kind) + (M.fork && d.id === M.fork.id ? " \u00b7 fork" : "") : kind)];
    lines.push(h("div", null, st.t === "call" ? st.label + "()" : st.label));
    if (d) { lines.push(h("div", { class: "tl" }, divWhere(d))); var ds = divSummary(d); if (ds) { lines.push(h("div", { style: { color: "#A7B0BA", marginTop: "2px" } }, ds)); } }
    var seqs = [];
    if (isNum(st.a)) { seqs.push("A #" + st.a); }
    if (isNum(st.b)) { seqs.push("B #" + st.b); }
    if (seqs.length) { lines.push(h("div", { class: "tl" }, seqs.join("   "))); }
    void p;
    return lines;
  }
  function clickStation(st) {
    var d = isNum(st.div) ? M.divById[st.div] : null;
    if (d) { goDiv(d); return; }
    if (st.t === "out") {
      var side = isNum(st.a) ? "a" : "b", seq = st[side];
      if (M.chains["out:" + side + ":" + seq]) { S.chain = "out:" + side + ":" + seq; S.tab = "chain"; }
      goSeqs({ a: st.a, b: st.b }, null, { keepChain: true });
      return;
    }
    // call: first step of that frame = nearest entry at/after the call seq
    var s2 = isNum(st.a) ? "a" : "b";
    var e = entryNear(M, s2, st[s2], true);
    if (e >= 0) { setEntry(e, { flash: true }); } else { toast("No step data is embedded for this call."); }
  }

  function computeEntryXs() {
    if (!mapState) { return; }
    var lay = mapState.lay;
    mapState.entX = M.entries.map(function (e) {
      var sa = isNum(e.a), sb = isNum(e.b);
      var x = sa ? xOf(lay, "a", e.a) : xOf(lay, "b", e.b);
      var y = sa && sb ? MAP.yc : sa ? yOf(lay, "a", x) : yOf(lay, "b", x);
      return [x, y];
    });
  }
  function wireMap(svg) {
    var dragging = false;
    var pick = function (ev) {
      var r = svg.getBoundingClientRect(), x = ev.clientX - r.left, y = ev.clientY - r.top;
      if (!M.entries.length) {
        var best = null, bd = 1e9;
        M.stations.forEach(function (st) {
          if (!isNum(st.div)) { return; }
          stationXY(mapState.lay, st).forEach(function (p) { var dd = Math.abs(p.x - x); if (dd < bd) { bd = dd; best = st; } });
        });
        if (best && bd < 60) { goDiv(M.divById[best.div]); }
        return;
      }
      var ex = mapState.entX, bi = -1, bdist = 1e18;
      for (var i = 0; i < ex.length; i++) {
        var dx = ex[i][0] - x, dy = (ex[i][1] - y) * 0.35, dist = dx * dx + dy * dy;
        if (dist < bdist) { bdist = dist; bi = i; }
      }
      if (bi >= 0 && bi !== S.e) { setEntry(bi); }
    };
    // A mouse drags the playhead. A finger pans the map (CSS touch-action on
    // coarse pointers) and picks only on a tap: a touch that moves is a scroll.
    var tap = null;
    svg.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0) { return; }
      if (ev.pointerType === "touch") { tap = { x: ev.clientX, y: ev.clientY }; return; }
      dragging = true;
      try { svg.setPointerCapture(ev.pointerId); } catch (e) { /* pointer already gone: no capture, the press still picks */ }
      $("fp-subway").classList.add("dragging");
      pick(ev);
    });
    svg.addEventListener("pointermove", function (ev) { if (dragging) { pick(ev); } });
    var stop = function () { dragging = false; $("fp-subway").classList.remove("dragging"); };
    svg.addEventListener("pointerup", function (ev) {
      if (tap && Math.abs(ev.clientX - tap.x) < 10 && Math.abs(ev.clientY - tap.y) < 10) { pick(ev); }
      tap = null;
      stop();
    });
    svg.addEventListener("pointercancel", function () { tap = null; stop(); });
  }
  function cursorXs() {
    if (!mapState) { return null; }
    var lay = mapState.lay, la = sideLoc("a"), lb = sideLoc("b");
    var sa = la && isNum(la.seq) ? la.seq : null, sb = lb && isNum(lb.seq) ? lb.seq : null;
    if (S.e < 0 && S.det && S.det.div !== null && S.det.div !== undefined) {
      var d = M.divById[S.det.div];
      if (d) { sa = d.a && isNum(d.a.seq) ? d.a.seq : sa; sb = d.b && isNum(d.b.seq) ? d.b.seq : sb; }
    }
    if (sa === null && sb === null) { return null; }
    var xa = sa !== null ? xOf(lay, "a", sa) : null, xb = sb !== null ? xOf(lay, "b", sb) : null;
    return { xa: xa, xb: xb, ya: xa !== null ? yOf(lay, "a", xa) : null, yb: xb !== null ? yOf(lay, "b", xb) : null,
      idleA: la && la.idle, idleB: lb && lb.idle, sa: sa, sb: sb };
  }
  function updatePlayhead() {
    if (!mapState) { return; }
    var g = clear(mapState.ph), gt = clear(mapState.phTop), c = cursorXs();
    // region band highlight
    var curReg = null, cd = currentDiv();
    if (cd && isNum(cd.region)) { curReg = cd.region; }
    // only the bands that change are touched (a big report has thousands)
    if (mapState.bandReg !== curReg) {
      (mapState.bands.get(mapState.bandReg) || []).forEach(function (b) { b.classList.remove("on"); });
      (mapState.bands.get(curReg) || []).forEach(function (b) { b.classList.add("on"); });
      mapState.bandReg = curReg;
    }
    if (!c) { updateMinimapHead(null); return; }
    var x = c.xa !== null && !c.idleA ? c.xa : c.xb !== null ? c.xb : c.xa;
    g.appendChild(sv("line", { class: "ph-glow", x1: x, x2: x, y1: 28, y2: MAP.H - 8 }));
    g.appendChild(sv("line", { x1: x, x2: x, y1: 28, y2: MAP.H - 8 }));
    gt.appendChild(sv("path", { class: "ph-handle", d: "M" + (x - 6) + " 24h12l-6 7z" }));
    if (c.xa !== null) { gt.appendChild(sv("circle", { class: "ph-dot-a", cx: c.xa, cy: c.ya, r: 5, opacity: c.idleA ? 0.45 : 1 })); }
    if (c.xb !== null) { gt.appendChild(sv("circle", { class: "ph-dot-b", cx: c.xb, cy: c.yb, r: 5, opacity: c.idleB ? 0.45 : 1 })); }
    // keep visible in the scroll container
    var sc = mapState.scroll;
    if (x < sc.scrollLeft + 40 || x > sc.scrollLeft + sc.clientWidth - 40) { sc.scrollLeft = x - sc.clientWidth / 2; }
    updateMinimapHead(c);
    var pos = $("fp-pos");
    if (pos) {
      clear(pos);
      append(pos, [
        h("span", { class: "pa" + (c.idleA ? " idle" : ""), title: c.idleA ? "A has no step here; it waits at its last step" : "A event seq" }, "A #" + (c.sa === null ? "\u2014" : c.sa)),
        h("span", { class: "pb" + (c.idleB ? " idle" : ""), title: c.idleB ? "B has no step here; it waits at its last step" : "B event seq" }, "B #" + (c.sb === null ? "\u2014" : c.sb)),
        h("span", null, S.e >= 0 ? (S.e + 1) + "/" + M.entries.length : "outside step windows")
      ]);
    }
  }

  // minimap: full uncompressed A run (seq axis), divergence density, regions, windows
  function renderMinimap(host, width) {
    var H = 34, W = width, n = M.nEventsA, G = 132;
    var svg = sv("svg", { class: "minimap", width: "100%", height: H, viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none",
      role: "img", "aria-label": "Minimap of run A with divergence density" });
    var X = function (seq) { return G + (W - G - 12) * clamp(seq / n, 0, 1); };
    svg.appendChild(sv("text", { x: 12, y: 15, class: "mm-label" }, "full run A"));
    svg.appendChild(sv("text", { x: 12, y: 27, class: "mm-label", style: "opacity:.7" }, (M.tl.density || []).length ? fmtInt(n) + " events" : plural((M.tl.total || {}).a || 0, "step")));
    svg.appendChild(sv("title", null, "Minimap: run A at true (uncompressed) scale. Red bars = divergence density, shaded = divergence regions, grey underline = embedded step data. Click to jump."));
    svg.appendChild(sv("line", { x1: G, x2: W - 12, y1: H - 10, y2: H - 10, stroke: "#2A3642", "stroke-width": 2 }));
    // windows (embedded step data)
    M.windows.forEach(function (Wn) {
      if (!isNum(Wn.from.a) || !isNum(Wn.to.a)) { return; }
      svg.appendChild(sv("rect", { x: X(Wn.from.a), y: H - 11, width: Math.max(2, X(Wn.to.a) - X(Wn.from.a)), height: 2, fill: "#5B6875" }));
    });
    M.regions.forEach(function (r) {
      var a0 = r.a ? r.a[0] : (r.rejoin ? r.rejoin.a : null), a1 = r.a ? r.a[1] : a0;
      if (!isNum(a0)) { return; }
      svg.appendChild(sv("rect", { x: X(a0) - 1, y: 3, width: Math.max(3, X(a1) - X(a0) + 2), height: H - 9, fill: "rgba(244,63,94,.18)", rx: 2 }));
    });
    var den = M.tl.density || [], mx = 0;
    den.forEach(function (b) { mx = Math.max(mx, b[1]); });
    if (den.length && mx > 0) {
      var bw = den.length > 1 ? den[1][0] - den[0][0] : n;
      den.forEach(function (b) {
        if (!b[1]) { return; }
        var hh = 3 + (H - 16) * Math.sqrt(b[1] / mx);
        svg.appendChild(sv("rect", { x: X(b[0]), y: H - 11 - hh, width: Math.max(2, X(b[0] + bw) - X(b[0]) - 1), height: hh, fill: COL.div, opacity: 0.85, rx: 1 }));
      });
    }
    if (M.fork && M.fork.a && isNum(M.fork.a.seq)) {
      svg.appendChild(sv("circle", { cx: X(M.fork.a.seq), cy: H - 10, r: 3.5, fill: COL.fork, stroke: COL.bg, "stroke-width": 1.5 }));
    }
    var head = sv("g");
    svg.appendChild(head);
    svg.addEventListener("click", function (ev) {
      var r = svg.getBoundingClientRect(), x = (ev.clientX - r.left) / r.width * W;
      if (x < G - 4) { return; }
      var seq = Math.round((x - G) / (W - G - 12) * n);
      var e = -1, bd = 1e18;
      M.entries.forEach(function (en, i) { if (isNum(en.a)) { var dd = Math.abs(en.a - seq); if (dd < bd) { bd = dd; e = i; } } });
      var bestDiv = null, bdd = 1e18;
      M.divOrder.forEach(function (d) { if (d.a && isNum(d.a.seq)) { var dd = Math.abs(d.a.seq - seq); if (dd < bdd) { bdd = dd; bestDiv = d; } } });
      if (bestDiv && (e < 0 || bdd < bd)) { goDiv(bestDiv); } else if (e >= 0) { setEntry(e, { flash: true }); }
    });
    host.appendChild(svg);
    return { svg: svg, head: head, X: X, H: H };
  }
  function updateMinimapHead(c) {
    if (!mapState || !mapState.mm) { return; }
    var mm = mapState.mm, g = clear(mm.head);
    if (!c) { return; }
    var seq = c.sa !== null ? c.sa : null;
    if (seq === null) { return; }
    var x = mm.X(seq);
    g.appendChild(sv("rect", { x: x - 1, y: 2, width: 2, height: mm.H - 6, fill: "#fff", rx: 1 }));
  }

  // ======================================================================
  // source panes
  // ======================================================================
  var srcCache = {};
  function codeView(side, file, text) {
    var key = side + "\u0000" + file;
    if (srcCache[key] && srcCache[key].text === text) { return srcCache[key]; }
    var lines = text.split("\n");
    if (lines.length && lines[lines.length - 1] === "") { lines.pop(); }
    var hl = lines.length <= 20000 ? highlightLines(lines) : null;
    var code = h("div", { class: "code" }), els = [null];
    for (var i = 0; i < lines.length; i++) {
      var tx = h("span", { class: "tx" });
      if (hl) { tx.appendChild(hl[i]); } else { tx.appendChild(tnode(lines[i])); }
      var row = h("div", { class: "ln", "data-line": i + 1 }, [h("span", { class: "gm" }), h("span", { class: "cov a" }), h("span", { class: "cov b" }),
        h("span", { class: "no" }, String(i + 1)), tx]);
      code.appendChild(row);
      els.push(row);
    }
    srcCache[key] = { text: text, el: code, lines: els, marks: [] };
    return srcCache[key];
  }
  function chainLines(side) {
    var c = S.chain && M.chains[S.chain], out = {};
    if (!c) { return out; }
    var add = function (link, isOrigin) {
      if (link.side === other(side) && link.side !== "both") { return; }
      var f = side === "b" ? (link.b_file || link.file) : link.file, ln = side === "b" && isNum(link.b_line) ? link.b_line : link.line;
      if (!f || !isNum(ln)) { return; }
      out[f + ":" + ln] = isOrigin ? "origin" : (out[f + ":" + ln] || "step");
    };
    c.steps.forEach(function (s) { add(s, false); });
    if (c.origin) { add(c.origin, true); }
    return out;
  }
  function forkLines(side) {
    var out = {};
    var d = M.fork;
    if (!d) { return out; }
    var reg = isNum(d.region) ? M.regionById[d.region] : null;
    if (d.kind === "CONTROL" && d.detail && isNum(d.detail.branch_line)) {
      var f = d.a ? d.a.file : reg && reg.file;
      if (side === "a") { out[f + ":" + d.detail.branch_line] = 1; }
      else {
        var bl = reg && isNum(reg.b_line) ? reg.b_line : d.detail.branch_line, bf = reg && reg.b_file ? reg.b_file : f;
        out[bf + ":" + bl] = 1;
      }
    } else {
      var L = d[side];
      if (L && L.file) { out[L.file + ":" + L.line] = 1; }
    }
    return out;
  }
  function renderSource(opts) {
    var host = $("fp-source");
    var la = sideLoc("a"), lb = sideLoc("b");
    var ta = la ? fileText("a", la.file) : null, tb = lb ? fileText("b", lb.file) : null;
    var same = la && lb && la.file && la.file === lb.file && ta === tb;
    // one pane only works when both cursors are in the same text; otherwise
    // the panes are split whatever the toggle says, and the toggle shows it
    var canUnify = !!(same || !la || !lb);
    var single = !S.split && canUnify;
    var key = [single, canUnify, la && la.file, lb && lb.file, S.split, !la && !lb].join("|");
    if (host._key !== key) {
      host._key = key;
      clear(host);
      var head = h("div", { class: "card-h" }, [
        h("span", { class: "card-t" }, "Source"),
        h("div", { class: "src-files", id: "fp-src-files" }),
        h("span", { class: "spacer" }),
        h("div", { class: "toggle", role: "group", "aria-label": "layout" }, [
          h("button", { class: single ? "on" : "", "aria-pressed": single ? "true" : "false", disabled: !canUnify,
            title: canUnify ? "One pane with two cursors when both runs are in the same file" : (M.isGit && la && lb && la.file === lb.file ? "The two revisions of this file differ, so they are shown side by side" : "The runs are in two different files, so they are shown side by side"),
            onclick: function () { S.split = false; host._key = null; renderSource(); } }, "Unified"),
          h("button", { class: single ? "" : "on", "aria-pressed": single ? "false" : "true", title: "Side by side", onclick: function () { S.split = true; host._key = null; renderSource(); } }, "Split")
        ])
      ]);
      var callout = h("div", { id: "fp-callout" });
      var panes = h("div", { class: "src-panes" });
      host._panes = [];
      if (!la && !lb) {
        panes.appendChild(h("div", { class: "empty" }, M.divs.length ? [h("span", { class: "big" }, "No location"), "Pick a divergence or a chain link."]
          : [h("span", { class: "big" }, "Nothing diverged"), "Both runs executed the same steps with equal values, so there is no line to show."]));
      } else if (single) {
        var loc = la || lb;
        var p = pane(loc ? loc.file : null, la && lb ? "both" : la ? "a" : "b");
        panes.appendChild(p.el);
        host._panes.push(p);
      } else {
        var pa = pane(la && la.file, "a"), pb = pane(lb && lb.file, "b");
        append(panes, [pa.el, pb.el]);
        host._panes.push(pa, pb);
      }
      append(host, [head, callout, panes]);
    }
    var files = $("fp-src-files");
    if (files) {
      clear(files);
      if (single) {
        var l0 = la || lb;
        files.appendChild(h("span", { class: "src-file", title: l0 && l0.file }, l0 && l0.file ? l0.file : "\u2014"));
      } else {
        files.appendChild(h("span", { class: "src-file" }, M.isGit ? "two revisions" : "two locations"));
      }
    }
    renderCallout();
    host._panes.forEach(function (p) { updatePane(p, la, lb, opts || {}); });
  }
  function pane(file, side) {
    var el = h("div", { class: "src-pane" }), hdr = h("div", { class: "pane-h" }), body = h("div", { class: "card-b" });
    append(el, [hdr, body]);
    var p = { el: el, hdr: hdr, body: body, file: file, side: side, view: null, cur: [] };
    if (window.ResizeObserver) { new ResizeObserver(function () { resnapPane(p); }).observe(body); }
    return p;
  }
  // when a pane changes size (window resize, layout settling) the browser
  // clamps scrollTop to the new maximum, which can cut the first visible line
  // in half, and a smaller pane can lose the cursor lines: bring them back
  // into view and put a line boundary at the top edge again
  function resnapPane(p) {
    var body = p.body;
    if (!body.clientHeight || !body.isConnected) { return; }
    var cur = p.cur.filter(function (c) { return body.contains(c); });
    if (cur.length) { scrollIntoPane(body, cur, false); }
    var y = lineBoundary(body, body.scrollTop);
    if (y !== body.scrollTop) { body.scrollTop = y; }
  }
  function resnapSource() {
    var host = $("fp-source");
    if (host && host._panes) { host._panes.forEach(resnapPane); }
  }
  function updatePane(p, la, lb, opts) {
    var sides = p.side === "both" ? ["a", "b"] : [p.side];
    var lsrc = p.side === "b" ? lb : (la || lb);
    var textSide = p.side === "b" ? "b" : (la ? "a" : "b");
    var file = lsrc ? lsrc.file : null;
    clear(p.hdr);
    if (p.side !== "both") {
      var run = M.runs[upper(p.side)] || {};
      p.hdr.appendChild(h("span", { class: "tag " + p.side }, upper(p.side)));
      if (M.isGit && run.git) { p.hdr.appendChild(h("span", null, run.git.rev || "")); }
    }
    p.hdr.appendChild(h("span", { title: file || "" }, file || "no location"));
    sides.forEach(function (s) {
      var L = s === "a" ? la : lb;
      if (L && isNum(L.line)) { p.hdr.appendChild(h("span", { style: { color: COL[s] } }, upper(s) + " line " + L.line + (L.idle ? " (waiting)" : ""))); }
    });
    var text = file ? fileText(textSide, file) : null;
    if (text === null || text === undefined) {
      clear(p.body);
      p.view = null;
      p.body.appendChild(h("div", { class: "nosrc" }, file ? ["The source of ", h("code", null, file), " is not embedded in this report (outside the 2 MB source budget, or unreadable when the report was made)."]
        : "No location for this position."));
      return;
    }
    var view = codeView(textSide, file, text);
    if (p.view !== view) { clear(p.body); p.body.appendChild(view.el); p.view = view; }
    // reset marks
    view.marks.forEach(function (m) {
      m.el.classList.remove.apply(m.el.classList, m.cls);
      if (m.extra && m.extra.parentNode) { m.extra.parentNode.removeChild(m.extra); }
      if (m.title) { m.el.removeAttribute("title"); }
    });
    view.marks = [];
    var mark = function (line, cls, extra) {
      var el = view.lines[line];
      if (!el) { return null; }
      el.classList.add.apply(el.classList, cls);
      var rec = { el: el, cls: cls, extra: extra || null };
      if (extra) { el.querySelector(".tx").appendChild(extra); }
      view.marks.push(rec);
      return el;
    };
    // coverage: lines run by each side in the current window
    sides.forEach(function (s) {
      var L = s === "a" ? la : lb;
      var W = L && L.W;
      if (!W) { return; }
      var cov = windowCoverage(W, s).get(file);
      if (cov) { cov.forEach(function (ln) { mark(ln, ["ran-" + s]); }); }
    });
    // lines that differ between the two texts shown (git mode: two revisions)
    var fd = null, chgCur = [];
    if (p.side !== "both" && la && lb && la.file && lb.file && (la.file === lb.file || M.isGit)) {
      fd = fileDiff(la.file, lb.file);
      if (fd) {
        var mine = p.side === "a" ? fd.a : fd.b;
        mine.forEach(function (c, ln) {
          var ov = h("span", { class: "chg-mark", style: { left: c.c0 + "ch", width: Math.max(1, c.cn) + "ch" } });
          var el = mark(ln, ["chg"], ov);
          if (el) { el.title = c.other === null ? "Only in " + upper(p.side) + "'s revision" : "In " + upper(other(p.side)) + ": " + bidiText(c.other); view.marks[view.marks.length - 1].title = true; }
          var L = p.side === "a" ? la : lb;
          if (L && L.line === ln && L.file === file) { chgCur.push(ov); }
        });
        p.hdr.appendChild(h("span", { class: "chg-n", title: "Lines that differ between the two revisions are marked; the changed part is highlighted" },
          plural(mine.size, "changed line")));
      }
    }
    // chain + fork markers
    var cl = chainLines(textSide);
    Object.keys(cl).forEach(function (k) {
      var i = k.lastIndexOf(":");
      if (k.slice(0, i) === file) { mark(parseInt(k.slice(i + 1), 10), [cl[k] === "origin" ? "onorigin" : "onchain"]); }
    });
    var fl = forkLines(textSide);
    Object.keys(fl).forEach(function (k) { var i = k.lastIndexOf(":"); if (k.slice(0, i) === file) { mark(parseInt(k.slice(i + 1), 10), ["forkline"]); } });
    // cursors + inline values
    var curLines = [];
    var same = la && lb && la.line === lb.line && p.side === "both" && la.file === lb.file;
    sides.forEach(function (s) {
      var L = s === "a" ? la : lb;
      if (!L || L.file !== file || !isNum(L.line)) { return; }
      var tags = null;
      if (s === "a" || !same) {
        tags = h("span", { class: "cursor-tags" });
        var who = same ? ["a", "b"] : [s];
        who.forEach(function (w) {
          var LL = w === "a" ? la : lb;
          tags.appendChild(h("span", { class: "ctag " + (LL.idle ? "idle" : w), title: LL.idle ? upper(w) + " has no step here; this is where it waits" : upper(w) + " is here" }, upper(w)));
        });
        inlineValues(tags, same ? ["a", "b"] : [s], la, lb);
      }
      var cls = ["cur-" + s];
      if (L.idle) { cls.push("idle-" + s); }
      var el = mark(L.line, cls, tags);
      if (el) { curLines.push(el); }
    });
    p.cur = curLines;
    if (curLines.length) {
      scrollIntoPane(p.body, curLines, opts.flash);
      if (opts.flash) { curLines.forEach(function (el) { el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash"); }); }
    }
    // a changed cursor line: scroll sideways so the change itself is visible
    if (chgCur.length) {
      var ov = chgCur[0], tx = ov.parentNode, row = tx && tx.parentNode, box = p.body;
      if (row) {
        var x0 = row.offsetLeft + tx.offsetLeft + ov.offsetLeft, x1 = x0 + ov.offsetWidth, gutter = tx.offsetLeft;
        if (x1 > box.scrollLeft + box.clientWidth - 16 || x0 < box.scrollLeft + gutter) { box.scrollLeft = Math.max(0, x0 - gutter - 48); }
      }
    }
  }
  /** Line diff of the A and B texts of a file pair, memoized: {a: Map(line ->
   *  {c0, cn, other}), b: ...} (1-based lines; c0/cn = visual column and width
   *  of the changed part; other = the paired line of the other side, or null),
   *  or null when the texts are equal or missing. */
  var fileDiffs = {};
  function fileDiff(fa, fb) {
    var key = fa + "\u0000" + fb;
    if (Object.prototype.hasOwnProperty.call(fileDiffs, key)) { return fileDiffs[key]; }
    var ta = fileText("a", fa), tb = fileText("b", fb), res = null;
    if (typeof ta === "string" && typeof tb === "string" && ta !== tb) {
      var A = ta.split(/\r\n|\r|\n/), B = tb.split(/\r\n|\r|\n/);
      var ops = diffSeq(A, B, null, 3000), outA = new Map(), outB = new Map();
      var whole = function (map, lines, i, other) { map.set(i + 1, { c0: 0, cn: visCol(lines[i], lines[i].length), other: other }); };
      for (var q = 0; q < ops.length; q++) {
        var o = ops[q];
        if (o.t === "=") { continue; }
        var del = o.t === "-" ? o : null, ins = o.t === "+" ? o : null;
        if (del && ops[q + 1] && ops[q + 1].t === "+") { ins = ops[q + 1]; q++; }
        var nd = del ? del.n : 0, ni = ins ? ins.n : 0;
        for (var r = 0; r < Math.max(nd, ni); r++) {
          var ia = r < nd ? del.i + r : null, ib = r < ni ? ins.j + r : null;
          if (ia !== null && ib !== null) {
            var x = A[ia], y = B[ib], pre = 0, suf = 0;
            while (pre < x.length && pre < y.length && x[pre] === y[pre]) { pre++; }
            while (suf < x.length - pre && suf < y.length - pre && x[x.length - 1 - suf] === y[y.length - 1 - suf]) { suf++; }
            outA.set(ia + 1, { c0: visCol(x, pre), cn: visCol(x, x.length - suf) - visCol(x, pre), other: y });
            outB.set(ib + 1, { c0: visCol(y, pre), cn: visCol(y, y.length - suf) - visCol(y, pre), other: x });
          } else if (ia !== null) { whole(outA, A, ia, null); }
          else { whole(outB, B, ib, null); }
        }
      }
      res = { a: outA, b: outB };
    }
    fileDiffs[key] = res;
    return res;
  }
  /** Visual column of index i in a line (tabs expand to multiples of 8, as rendered). */
  function visCol(line, i) {
    var c = 0;
    for (var k = 0; k < i; k++) { c = line[k] === "\t" ? c + 8 - (c % 8) : c + 1; }
    return c;
  }
  function inlineValues(tags, sides, la, lb) {
    var rows = sides.map(function (s) { var L = s === "a" ? la : lb; return L && L.row && !L.idle ? L.row : null; });
    var fmt = function (d) {
      var ks = Object.keys(d || {});
      if (!ks.length) { return null; }
      return ks.slice(0, 3).map(function (k) { return k + " = " + (d[k] === null ? "<deleted>" : shortText(visibleWs(encDisplay(d[k])), 36)); }).join(", ") + (ks.length > 3 ? ", \u2026" : "");
    };
    var exFmt = function (r) {
      if (!r || !r[4]) { return null; }
      var parts = [];
      r[4].forEach(function (x) {
        if (x[0] === "X") { parts.push("raise " + x[1]); }
        else if (x[0] === "R") { parts.push("return " + shortText(encDisplay(x[1]), 30)); }
        else if (x[0] === "Y") { parts.push("yield " + shortText(encDisplay(x[1]), 30)); }
      });
      return parts.length ? parts.join(", ") : null;
    };
    var texts = rows.map(function (r) {
      if (!r) { return null; }
      var a = fmt(r[3]), b = exFmt(r);
      return [a, b].filter(Boolean).join("  \u00b7  ") || null;
    });
    if (sides.length === 2 && texts[0] !== null && texts[0] === texts[1]) {
      tags.appendChild(h("span", { class: "inl s", title: "effect of this step (same in A and B)" }, "\u2192 " + texts[0]));
      return;
    }
    sides.forEach(function (s, i) {
      if (texts[i]) { tags.appendChild(h("span", { class: "inl " + s, title: "effect of this step in " + upper(s) }, (sides.length === 2 ? upper(s) + ": " : "\u2192 ") + texts[i])); }
    });
  }
  function scrollIntoPane(box, els, force) {
    var top = Infinity, bot = -Infinity;
    els.forEach(function (el) { top = Math.min(top, el.offsetTop); bot = Math.max(bot, el.offsetTop + el.offsetHeight); });
    var vt = box.scrollTop, vb = vt + box.clientHeight;
    if (els.length > 1 && bot - top > box.clientHeight - 60) {
      // A's and B's lines do not fit in the pane together: the midpoint between
      // them would show neither, so show the line of the run that has a step
      // here (A's first), centred
      var main = els.filter(function (el) { return !/\bidle-[ab]\b/.test(el.className); })[0] || els[0];
      top = main.offsetTop; bot = top + main.offsetHeight;
    }
    if (force || top < vt + 30 || bot > vb - 30) {
      box.scrollTop = lineBoundary(box, Math.max(0, (top + bot) / 2 - box.clientHeight / 2));
    }
  }
  // the scroll offset nearest to y at which a source line starts exactly at
  // the top edge of the pane, so the first visible line is never cut in half
  // (centering a cursor line lands on arbitrary pixel offsets otherwise)
  function lineBoundary(box, y) {
    var rows = box.querySelectorAll(".ln");
    y = Math.max(0, Math.min(y, box.scrollHeight - box.clientHeight));
    if (!rows.length) { return y; }
    if (y <= rows[0].offsetTop) { return 0; }
    var lo = 0, hi = rows.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1, r = rows[mid];
      if (r.offsetTop + r.offsetHeight <= y) { lo = mid + 1; } else { hi = mid; }
    }
    var t = rows[lo].offsetTop, b = t + rows[lo].offsetHeight;
    return y - t <= b - y || b > box.scrollHeight - box.clientHeight ? t : b;
  }
  function renderCallout() {
    var host = $("fp-callout");
    if (!host) { return; }
    clear(host);
    var ids = (M.entryDivs[S.e] || []).slice();
    if (S.det && S.det.div !== null && S.det.div !== undefined) { ids = [S.det.div]; }
    if (!ids.length) { return; }
    ids.sort(function (x, y) { return (M.fork && x === M.fork.id ? -1 : 0) - (M.fork && y === M.fork.id ? -1 : 0) || x - y; });
    var d = M.divById[ids[0]];
    var isFork = M.fork && d.id === M.fork.id;
    var head = h("div", null, [
      h("span", { class: "k" }, (isFork ? "Fork \u00b7 " : "") + (KIND_LABEL[d.kind] || d.kind)),
      h("span", null, divSummary(d) || divWhere(d)),
      ids.length > 1 ? h("span", { style: { color: "var(--fp-fg3)", marginLeft: "8px" } }, "+" + (ids.length - 1) + " more here") : null
    ]);
    var because = divBecause(d);
    host.appendChild(h("div", { class: "divnote" + (isFork ? "" : ""), style: isFork ? null : { background: "rgba(251,113,133,.07)", borderColor: "rgba(251,113,133,.2)" } },
      [head, because ? h("div", { class: "because" }, because) : null]));
  }

  // ======================================================================
  // divergence text helpers
  // ======================================================================
  function divWhere(d) {
    var a = d.a, b = d.b, s = "";
    var loc = function (L) { return L ? (L.file || "?") + ":" + L.line : "?"; };
    if (d.side === "b" && b) { s = loc(b); }
    else if (a) { s = loc(a); if (b && (b.line !== a.line || b.file !== a.file) && d.kind !== "EXTRA_CALL" && d.kind !== "MISSING_CALL") { s += " / B " + (b.file !== a.file ? loc(b) : b.line); } }
    else if (b) { s = loc(b); }
    var q = (d.side === "b" ? b && b.qual : a && a.qual) || "";
    if (q && q !== "<module>") { s += " in " + q + "()"; }
    return s;
  }
  function vText(e) { return shortText(visibleWs(encDisplay(e)), 48); }
  function divSummary(d) {
    var det = d.detail || {};
    switch (d.kind) {
      case "VALUE":
        if (d.vars && d.vars.length) {
          var v = d.vars[0], nm = v.path || v.name;
          return nm + ": " + vText(v.a) + " vs " + vText(v.b) + (d.vars.length > 1 ? " (+" + (d.vars.length - 1) + ")" : "") + (det.where && det.where !== "delta" ? "  [" + det.where + "]" : "");
        }
        return "values differ";
      case "CONTROL": {
        var t = det.taken || {}, bs = det.branch_seq || {};
        return "A \u2192 " + controlArm(d.a, t.a, bs.a) + ",  B \u2192 " + controlArm(d.b, t.b, bs.b);
      }
      case "EXCEPTION": {
        var x = det.b && !det.a ? ["B", det.b] : det.a && !det.b ? ["A", det.a] : null;
        if (x) { return x[0] + " raised " + x[1].type + (x[1].msg ? ": " + shortText(x[1].msg, 60) : ""); }
        if (det.a && det.b) { return "A " + det.a.type + " vs B " + det.b.type; }
        return "exception";
      }
      case "EXTRA_CALL": return (det.qual || "call") + "() runs only in B" + (isNum(det.steps) ? " (" + plural(det.steps, "step") + ")" : "");
      case "MISSING_CALL": return (det.qual || "call") + "() runs only in A" + (isNum(det.steps) ? " (" + plural(det.steps, "step") + ")" : "");
      case "EXTRA_ITERATION":
        return (det.count ? plural(det.count, "extra iteration") : "iteration " + (det.index || "?")) + " in " + upper(d.side === "a" ? "a" : "b") +
          (det.header_value ? " (" + shortText(det.header_value, 50) + ")" : "") + (isNum(det.header) ? ", loop at line " + det.header : "");
      case "OUTPUT": return (det.stream || "output") + " line " + det.line + " col " + det.col + ": " + shortText(visibleWs(JSON.stringify(det.a_text || "")), 30) + " vs " + shortText(visibleWs(JSON.stringify(det.b_text || "")), 30);
      case "EXIT": return "exit " + det.a + " vs " + det.b + (det.b_truncated || det.a_truncated ? " (truncated)" : "") + (det.a_complete === false || det.b_complete === false ? " (incomplete trace)" : "");
      default: return d.note || "";
    }
  }
  var TAKEN_WORD = { then: "then", "else": "else", elif: "elif", after: "past the block", body: "loop body",
    exit: "after the loop", "try": "try body", "finally": "finally" };
  function takenWord(t) {
    if (!t) { return ""; }
    if (t.indexOf("handler ") === 0) { return "except " + t.slice(8); }
    return Object.prototype.hasOwnProperty.call(TAKEN_WORD, t) ? TAKEN_WORD[t] : t;
  }
  /** Where one side of a CONTROL divergence goes, worded as the headline
   *  does (narrate._arm): the side's own location (d.a / d.b) is the first
   *  step after the branch; a Loc equal to the branch step (or none) means
   *  the side ran nothing more in the frame. detail.a_lines/b_lines only list
   *  the gap's one-sided steps, so they are empty when a side goes straight
   *  past the block. */
  function controlArm(L, taken, branchSeq) {
    var w = takenWord(taken);
    if (!L || !isNum(L.seq) || (isNum(branchSeq) && L.seq === branchSeq)) {
      return (w ? w + ", " : "") + "leaves " + (L && L.qual ? fnName(L.qual) : "the frame");
    }
    return "line " + L.line + (w ? " (" + w + ")" : "");
  }
  function divBecause(d) {
    var det = d.detail || {};
    if (d.kind === "CONTROL") {
      var c = det.cond || {};
      var tv = function (v) { return v === true ? "True" : v === false ? "False" : "\u2014"; };
      if (det.test && (c.a !== null && c.a !== undefined || c.b !== null && c.b !== undefined)) {
        return ["because ", h("code", null, det.test), " was ", h("b", { style: { color: COL.a } }, tv(c.a)), " (A) vs ", h("b", { style: { color: COL.b } }, tv(c.b)), " (B)"];
      }
      if (d.vars && d.vars.length) { return ["inputs differ: ", varList(d.vars)]; }
      if (det.at_start) { return "the difference starts at the beginning of the frame"; }
      return d.note || null;
    }
    if (d.kind === "VALUE" && d.downstream) { return "downstream: an input of this step already differed (not an independent cause)"; }
    if (d.kind === "EXCEPTION") {
      var bits = [], fate = det.fate || {}, raisers = ["a", "b"].filter(function (s) { return det[s]; });
      var fateText = function (s) {
        var f = fate[s], unw = plural(det.frames || 0, "frame"), q = (det.caught_in || {})[s];
        if (f === "uncaught") { return "uncaught: unwinds " + unw + " and ends the program with a traceback"; }
        if (f === "library") { return "propagates out of the recorded code (unwinds " + unw + "), caught by library code"; }
        if (f === "caught" && det.frames) { return "unwinds " + unw + ", caught in " + (!q ? "recorded code" : /(^|\.)<module>$/.test(q) ? "module level" : q + "()"); }
        if (f === "caught") { return "caught in the same function"; }
        return null;
      };
      if (raisers.length === 1 && fate[raisers[0]]) { bits.push(fateText(raisers[0])); }
      else if (det.escaped) { bits.push("unwinds " + plural(det.frames || 1, "frame")); }
      if (det.skipped && (det.skipped.a || det.skipped.b)) { bits.push("skipped steps: A " + (det.skipped.a || 0) + ", B " + (det.skipped.b || 0)); }
      return bits.join(" \u00b7 ") || d.note || null;
    }
    return d.note || null;
  }
  function varList(vars) {
    return vars.slice(0, 3).map(function (v) { return (v.path || v.name) + " " + vText(v.a) + " vs " + vText(v.b); }).join(", ");
  }

  // ======================================================================
  // locals
  // ======================================================================
  function renderLocals() {
    var host = clear($("fp-locals"));
    var la = sideLoc("a"), lb = sideLoc("b");
    var qa = la && la.qual, qb = lb && lb.qual;
    var where = h("div", { class: "where card-sub" });
    if (qa && qb && qa === qb) { where.appendChild(h("span", { class: "fn" }, fnName(qa))); }
    else {
      if (qa) { append(where, [h("span", { style: { color: COL.a } }, "A "), h("span", { class: "fn" }, fnName(qa))]); }
      if (qb) { append(where, [h("span", { style: { color: COL.b, marginLeft: "6px" } }, "B "), h("span", { class: "fn" }, fnName(qb))]); }
    }
    var head = h("div", { class: "card-h" }, [h("span", { class: "card-t" }, "Variables"), where, h("span", { class: "spacer" }),
      h("div", { class: "toggle" }, [
        h("button", { class: S.varFilter === "all" ? "on" : "", onclick: function () { S.varFilter = "all"; renderLocals(); } }, "All"),
        h("button", { class: S.varFilter === "diff" ? "on" : "", onclick: function () { S.varFilter = "diff"; renderLocals(); } }, "Differs")])]);
    var body = h("div", { class: "card-b" });
    append(host, [head, body]);
    if (!la && !lb) {
      body.appendChild(h("div", { class: "empty" }, M.divs.length ? [h("span", { class: "big" }, "Nothing selected"), "Pick a divergence, a chain link or a point on the map."]
        : [h("span", { class: "big" }, "Identical runs"), "Both runs executed the same steps with equal values; there is nothing to compare."]));
      return;
    }
    var stA = (la && la.W && la.row) ? localsAfter(la.W, "a", la.fid, la.seq) : null;
    var stB = (lb && lb.W && lb.row) ? localsAfter(lb.W, "b", lb.fid, lb.seq) : null;
    if (!stA && !stB) {
      // detached: show the divergence's own variables
      var d = currentDiv();
      body.appendChild(h("div", { class: "note" }, ["Step data for this point is not embedded; showing the values recorded with the divergence.",
        M.served ? "" : " (Run forkpoint view --serve on a report made with --keep-traces to browse every step.)"]));
      var t = h("table", { class: "vars" });
      var vars = d && d.vars ? d.vars : [];
      if (!vars.length) { body.appendChild(h("div", { class: "empty" }, "No variable values are attached to this point.")); return; }
      vars.forEach(function (v) { t.appendChild(varRow(v.path || v.name, v.a, v.b, true, true, {}, {}, v.downstream)); });
      body.appendChild(t);
      return;
    }
    var sameFrame = qa === qb && la && lb;
    var tbl = h("table", { class: "vars" });
    var nDiff = 0;
    if (sameFrame || !stA || !stB) {
      var names = [], seen = Object.create(null);
      [stA, stB].forEach(function (st) { if (st) { st.names.forEach(function (n) { if (!seen[n]) { seen[n] = 1; names.push(n); } }); } });
      var rows = names.map(function (n) {
        var va = stA ? (stA.names.indexOf(n) >= 0 ? stA.vars[n] : null) : undefined;
        var vb = stB ? (stB.names.indexOf(n) >= 0 ? stB.vars[n] : null) : undefined;
        var rank = (va === undefined || vb === undefined) ? 3 : (va === null || vb === null) ? 1 : encSame(va, vb) ? 2 : 0;
        return { n: n, va: va, vb: vb, rank: rank };
      });
      rows.sort(function (x, y) { return x.rank - y.rank; });
      rows.forEach(function (r) {
        if (r.rank === 0 || r.rank === 1) { nDiff++; }
        if (S.varFilter === "diff" && r.rank > 1) { return; }
        tbl.appendChild(varRow(r.n, r.va, r.vb, !!stA, !!stB, stA ? stA.written : {}, stB ? stB.written : {}, false));
      });
    } else {
      [["a", stA, qa], ["b", stB, qb]].forEach(function (x) {
        tbl.appendChild(h("tr", { class: "head" }, h("td", { colspan: 3 }, [h("span", { style: { color: COL[x[0]] } }, upper(x[0]) + " "), "in " + fnName(x[2])])));
        x[1].names.forEach(function (n) {
          tbl.appendChild(varRow(n, x[0] === "a" ? x[1].vars[n] : undefined, x[0] === "b" ? x[1].vars[n] : undefined, x[0] === "a", x[0] === "b", x[1].written, x[1].written, false, true));
        });
      });
    }
    if (sameFrame && la.W && lb.W && la.W === lb.W) { callerRows(tbl, la, lb); }
    var info = h("div", { class: "note" }, [
      "After ", la && !la.idle ? h("b", { style: { color: COL.a } }, "A #" + la.seq) : h("span", null, "A (waiting)"), " / ",
      lb && !lb.idle ? h("b", { style: { color: COL.b } }, "B #" + lb.seq) : h("span", null, "B (waiting)"),
      ". ", sameFrame ? (nDiff ? h("span", { style: { color: "#FECDD3" } }, plural(nDiff, "variable") + (nDiff === 1 ? " differs" : " differ")) : "All locals equal.") : "Different frames: values listed per run.",
      " A dot marks names written by this step."
    ]);
    body.appendChild(info);
    if (!tbl.childNodes.length) { body.appendChild(h("div", { class: "empty" }, S.varFilter === "diff" ? "No differing variables at this step." : "No local variables in this frame yet.")); }
    else { body.appendChild(tbl); }
  }
  /** Differing locals of the caller frames (paired by depth when both runs
   *  are in the same functions), for context. */
  function callerRows(tbl, la, lb) {
    var chain = function (L, s) {
      var out = [], fid = L.W.stacks[s][String(L.fid)] ? L.W.stacks[s][String(L.fid)].parent : 0, guard = 0;
      while (fid && guard++ < 50) { var st = L.W.stacks[s][String(fid)]; if (!st) { break; } out.push({ fid: fid, st: st, code: codeOf(s, st.cid) || {} }); fid = st.parent; }
      return out;
    };
    var ca = chain(la, "a"), cb = chain(lb, "b");
    for (var i = 0; i < Math.min(ca.length, cb.length, 3); i++) {
      if (ca[i].code.qual !== cb[i].code.qual || ca[i].code.qual === "<module>") { break; }
      var A = localsAfter(la.W, "a", ca[i].fid, la.seq), B = localsAfter(lb.W, "b", cb[i].fid, lb.seq);
      var names = [], seen = Object.create(null);
      A.names.concat(B.names).forEach(function (n) { if (!seen[n]) { seen[n] = 1; names.push(n); } });
      var diff = names.filter(function (n) {
        var va = A.names.indexOf(n) >= 0 ? A.vars[n] : null, vb = B.names.indexOf(n) >= 0 ? B.vars[n] : null;
        return !encSame(va, vb);
      });
      if (!diff.length) { continue; }
      tbl.appendChild(h("tr", { class: "head" }, h("td", { colspan: 3 }, "caller " + fnName(ca[i].code.qual) + " \u00b7 differing only")));
      diff.forEach(function (n) {
        var va = A.names.indexOf(n) >= 0 ? A.vars[n] : null, vb = B.names.indexOf(n) >= 0 ? B.vars[n] : null;
        tbl.appendChild(varRow(n, va, vb, true, true, {}, {}, false));
      });
    }
  }
  function fnName(q) { return !q ? "?" : q === "<module>" ? "<module>" : q + "()"; }
  function varRow(name, va, vb, hasA, hasB, wa, wb, down, single) {
    var tr = h("tr"), tag, valCell = h("td");
    var written = own(wa, name) || own(wb, name);
    var nameCell = h("td", { class: "n" }, [name, written ? h("span", { class: "w", title: "written by this step" }) : null]);
    var aMissing = va === null || va === undefined, bMissing = vb === null || vb === undefined;
    if (single) {
      var v = hasA ? va : vb;
      tag = h("span", { class: "pill same" }, "");
      valCell.appendChild(valueLine(null, v));
      tr.className = "same";
      append(tr, [nameCell, h("td", { class: "t" }), valCell]);
      return tr;
    }
    if (hasA && hasB && !aMissing && !bMissing) {
      if (encSame(va, vb)) {
        tr.className = "same";
        tag = h("span", { class: "pill same" }, "same");
        valCell.appendChild(valueLine(null, va));
      } else {
        tr.className = "differs";
        tag = h("span", { class: "pill differs" }, "differs");
        var da = encDisplay(va), db = encDisplay(vb);
        var nodes = diffNodes(da, db);
        valCell.appendChild(h("div", { class: "vrow" }, [h("span", { class: "sd a" }, "A"), h("div", null, [nodes[0], typeTag(va, vb)])]));
        valCell.appendChild(h("div", { class: "vrow" }, [h("span", { class: "sd b" }, "B"), h("div", null, [nodes[1], typeTag(vb, va)])]));
        var badges = h("div");
        var bd = deltaBadge(va, vb);
        if (bd) { badges.appendChild(bd); }
        if (da === db && encHash(va) !== encHash(vb)) { badges.appendChild(h("span", { class: "badge hash", title: "same display, different structural hash: the difference is beyond the displayed depth/length" }, "same display \u00b7 contents differ")); }
        if (down) { badges.appendChild(h("span", { class: "pill down", style: { marginLeft: "6px" } }, "downstream")); }
        if (badges.childNodes.length) { valCell.appendChild(badges); }
      }
    } else if (hasA && hasB && aMissing && bMissing) {
      return h("tr");
    } else {
      var side = (!aMissing && hasA) ? "a" : "b";
      tr.className = "differs";
      tag = h("span", { class: "pill only-" + side }, "only in " + upper(side));
      valCell.appendChild(valueLine(side, side === "a" ? va : vb));
    }
    append(tr, [nameCell, h("td", { class: "t" }, tag), valCell]);
    return tr;
  }
  function valueLine(side, v) {
    var node = h("span", { class: "val", title: encDisplay(v).length > 80 ? encDisplay(v) : null }, wsNodes(encDisplay(v), false));
    var t = encType(v), tt = (t && Array.isArray(v)) ? h("span", { class: "vtype" }, t) : null;
    if (!side) { return h("div", null, [node, tt]); }
    return h("div", { class: "vrow" }, [h("span", { class: "sd " + side }, upper(side)), h("div", null, [node, tt])]);
  }
  function typeTag(v, w) {
    var t = encType(v), u = encType(w);
    if (t && (Array.isArray(v) || (u && t !== u))) { return h("span", { class: "vtype", style: t !== u && u ? { color: "#FDE68A" } : null }, t); }
    return null;
  }

  // ======================================================================
  // stacks
  // ======================================================================
  function renderStack() {
    var host = clear($("fp-stack"));
    var head = h("div", { class: "card-h" }, [h("span", { class: "card-t" }, "Call stacks"), h("span", { class: "card-sub" }, "execution index, innermost frame last")]);
    var body = h("div", { class: "card-b" });
    append(host, [head, body]);
    var la = sideLoc("a"), lb = sideLoc("b");
    if (!la && !lb) { body.appendChild(h("div", { class: "empty" }, "No position selected.")); return; }
    var grid = h("div", { class: "stacks" });
    ["a", "b"].forEach(function (s) {
      var L = s === "a" ? la : lb;
      var col = h("div", { class: "stk " + s });
      col.appendChild(h("div", { class: "stk-h" }, [h("span", { style: { color: COL[s] } }, "\u25cf"), upper(s) + ((M.runs[upper(s)] || {}).label && (M.runs[upper(s)] || {}).label !== upper(s) ? " \u00b7 " + M.runs[upper(s)].label : ""),
        L && L.idle ? h("span", { style: { textTransform: "none", letterSpacing: 0, fontWeight: 500 } }, "(waiting)") : null]));
      if (!L) { col.appendChild(h("div", { class: "empty", style: { padding: "6px 0" } }, "no position")); grid.appendChild(col); return; }
      col.appendChild(crumbs(L.ei));
      var ul = h("ul", { class: "frames" });
      if (L.W && L.fid !== undefined && L.fid !== null) {
        var fid = L.fid, line = L.line, guard = 0;
        while (fid && guard++ < 200) {
          var st = L.W.stacks[s][String(fid)];
          if (!st) { break; }
          var c = codeOf(s, st.cid) || {};
          ul.appendChild(h("li", { title: (c.file || "?") + ":" + line + "\nframe " + fid + ", called at line " + st.line }, [
            h("span", { class: "q" }, fnName(c.qual === "<module>" && !st.parent ? "<module>" : c.qual)),
            h("span", { class: "at" }, (c.file || "?").split("/").pop() + ":" + line)]));
          line = st.line;
          fid = st.parent;
        }
      } else if (L.qual) {
        ul.appendChild(h("li", null, [h("span", { class: "q" }, fnName(L.qual)), h("span", { class: "at" }, (L.file || "?").split("/").pop() + ":" + L.line)]));
      }
      col.appendChild(ul);
      grid.appendChild(col);
    });
    body.appendChild(grid);
  }
  function crumbs(ei) {
    var box = h("div", { class: "crumbs" });
    if (!ei) { return box; }
    var segs = String(ei).split(">");
    segs.forEach(function (seg, i) {
      if (i) { box.appendChild(h("span", { class: "crumb-sep" }, "\u203a")); }
      var m = /^(.*?)((?:\[\d+:\d+\])*)$/.exec(seg), base = m ? m[1] : seg, loops = m ? m[2] : "";
      var c = h("span", { class: "crumb", title: seg }, base);
      if (loops) { (loops.match(/\[\d+:\d+\]/g) || []).forEach(function (l) { var p = l.slice(1, -1).split(":"); c.appendChild(h("span", { class: "lp", title: "loop at line " + p[0] + ", iteration " + p[1] }, "\u21bb" + p[0] + ":" + p[1])); }); }
      box.appendChild(c);
    });
    return box;
  }

  // ======================================================================
  // side panel: explain, chain, divergences, report
  // ======================================================================
  // The panel is rebuilt only when what it shows changes (tab, chain, kind
  // filter, number of chains); a cursor move only moves the "on" marks. So
  // stepping stays fast with tens of thousands of divergences, and the list
  // keeps its scroll position and the keyboard focus. The divergence list
  // renders a page of DIV_PAGE rows around the current one ("show earlier" /
  // "show more" extend it).
  var side = { sig: null, tab: null, chain: null, body: null, cards: [], list: null };
  var DIV_PAGE = 200;

  function normChain() {
    var keys = Object.keys(M.chains);
    if (keys.length && (!S.chain || !Object.prototype.hasOwnProperty.call(M.chains, S.chain))) { S.chain = M.chains.fork ? "fork" : keys[0]; }
  }
  function kindsKey() { return Object.keys(S.kinds).filter(function (k) { return S.kinds[k]; }).sort().join(","); }
  function sideSig() {
    return [S.tab, S.tab === "chain" ? S.chain : "", S.tab === "divs" ? kindsKey() : "", Object.keys(M.chains).length, M.divs.length].join("\u0001");
  }
  function byFk(root, fk) {
    var els = root.querySelectorAll("[data-fk]");
    for (var i = 0; i < els.length; i++) { if (els[i].getAttribute("data-fk") === fk) { return els[i]; } }
    return null;
  }
  /** Enter / Space on a role=button element: true (and consumed) when it should activate. */
  function activateKey(ev) {
    if (ev.key === "Enter" || ev.key === " " || ev.key === "Spacebar") { ev.preventDefault(); ev.stopPropagation(); return true; }
    return false;
  }
  function renderSide(force) {
    var host = $("fp-side");
    normChain();
    var sig = sideSig();
    if (!force && side.sig === sig && side.body && host.contains(side.body)) { updateSide(false); return; }
    var keepTop = side.body && side.tab === S.tab && (S.tab !== "chain" || side.chain === S.chain) ? side.body.scrollTop : 0;
    var ae = document.activeElement, fk = ae && ae !== document.body && host.contains(ae) ? ae.getAttribute("data-fk") : null;
    clear(host);
    side = { sig: sig, tab: S.tab, chain: S.chain, body: null, cards: [], list: null };
    var tabs = h("div", { class: "tabs", role: "tablist" }, [
      tabBtn("chain", "Causal chain", chainLinks(), chainLinksWhat()),
      tabBtn("divs", "Divergences", M.divs.length),
      tabBtn("report", "Report", null)
    ]);
    var body = h("div", { class: "card-b", id: "fp-side-body" });
    side.body = body;
    if (M.R.explain) { host.appendChild(explainCard(M.R.explain)); }
    append(host, [tabs, body]);
    if (S.tab === "chain") { renderChain(body); }
    else if (S.tab === "divs") { renderDivList(body); }
    else { renderReportInfo(body); }
    if (keepTop) { body.scrollTop = keepTop; }
    if (fk) { var el = byFk(host, fk); if (el) { el.focus({ preventScroll: true }); } }
    updateSide(true);
  }
  /** Cursor moved: move the "on" marks (chain cards, divergence row) in place. */
  function updateSide(initial) {
    // the chain a cursor move picks while another tab is open: its link count, in place
    var tn = side.body && S.tab !== "chain" ? $("fp-side").querySelector('[data-fk="tab:chain"] .n') : null, nl = chainLinks();
    if (tn && nl !== null && tn.textContent !== fmtInt(nl)) { tn.textContent = fmtInt(nl); tn.title = fmtInt(nl) + " " + chainLinksWhat(); }
    if (S.tab === "chain") {
      var la = sideLoc("a"), lb = sideLoc("b"), curA = la ? la.seq : null, curB = lb ? lb.seq : null;
      side.cards.forEach(function (card) {
        var q = card._st.seq || {};
        card.classList.toggle("on", (isNum(q.a) && q.a === curA) || (isNum(q.b) && q.b === curB && !isNum(q.a)));
      });
    } else if (S.tab === "divs" && side.list) { syncDivList(initial); }
  }
  /** Number of cards of the chain shown (its links plus the origin), null when there is none:
   *  the Causal chain tab counts these, not the chains the picker offers. */
  function chainLinks() {
    var c = S.chain ? M.chains[S.chain] : null;
    return c ? c.steps.length + (c.origin ? 1 : 0) : null;
  }
  function chainLinksWhat() {
    return "links in the causal chain shown (" + plural(Object.keys(M.chains).length, "chain") + " in the picker)";
  }
  function tabBtn(id, label, n, what) {
    return h("button", { class: "tab" + (S.tab === id ? " on" : ""), role: "tab", "aria-selected": S.tab === id ? "true" : "false", "data-fk": "tab:" + id,
      onclick: function () { S.tab = id; renderSide(); } }, [label, n !== null ? h("span", { class: "n", title: what ? fmtInt(n) + " " + what : null }, fmtInt(n)) : null]);
  }
  function explainCard(x) {
    var conf = { low: "#FBBF24", medium: "#A7F3D0", high: "#34D399" }[x.confidence] || "#A7B0BA";
    var box = h("div", { class: "explain" + (S.explainClosed ? " closed" : "") }, [
      h("h4", { title: "Click to collapse or expand", onclick: function () { S.explainClosed = !S.explainClosed; box.classList.toggle("closed", S.explainClosed); } }, [icon("search", 12), "Explanation", h("span", { class: "x", style: { color: "var(--fp-fg3)", textTransform: "none", letterSpacing: 0 } }, x.model || ""),
        h("span", { class: "conf", style: { color: conf } }, (x.confidence || "?") + " confidence")]),
      x.summary ? h("p", { class: "es" }, richText(x.summary)) : null,
      h("dl", null, [x.hypothesis ? [h("dt", null, "Why"), h("dd", null, richText(x.hypothesis))] : null, x.fix ? [h("dt", null, "Fix"), h("dd", null, richText(x.fix))] : null])
    ]);
    if (x.steps && x.steps.length) {
      var ol = h("ol");
      x.steps.forEach(function (st) {
        var s = st.seq || {};
        ol.appendChild(h("li", null, [h("a", { href: "#", onclick: function (ev) { ev.preventDefault(); goSeqs(s, null); } }, (isNum(s.a) ? "A#" + s.a : "") + (isNum(s.a) && isNum(s.b) ? " " : "") + (isNum(s.b) ? "B#" + s.b : "")), " ", richText(st.why || "")]));
      });
      box.appendChild(ol);
    }
    return box;
  }
  /** Plain-text label of a divergence for the chain picker: what and where. */
  function divLabel(d) {
    var L = d.side === "b" ? d.b : (d.a || d.b), det = d.detail || {};
    var at = L && L.file && L.line > 0 ? " at " + L.file + ":" + L.line : "";
    switch (d.kind) {
      case "VALUE": return (d.vars && d.vars.length ? "value of " + (d.vars[0].path || d.vars[0].name) : "values") + at;
      case "CONTROL": return "branch" + (L && L.file && isNum(det.branch_line) ? " at " + L.file + ":" + det.branch_line : at);
      case "EXCEPTION": { var x = det.b || det.a; return (x && x.type ? x.type : "exception") + at; }
      case "EXTRA_CALL": return "call of " + fnName(det.qual) + " only in B" + at;
      case "MISSING_CALL": return "call of " + fnName(det.qual) + " only in A" + at;
      case "EXTRA_ITERATION": return "extra iteration in " + upper(d.side === "a" ? "a" : "b") + at;
      case "OUTPUT": return (det.stream || "output") + (isNum(det.line) ? " line " + det.line : "") + " differs";
      case "EXIT": return "exit code";
      default: return (KIND_LABEL[d.kind] || d.kind).toLowerCase() + at;
    }
  }
  function outLineText(side, ln) {
    var text = (M.output[ln.stream] || {})[upper(side)] || "", line = text.split("\n")[ln.line - 1] || "";
    line = line.replace(/\s+$/, "");
    return line ? "\u201c" + shortText(line.replace(/^\s+/, ""), 36) + "\u201d" : "";
  }
  /** Picker label of a chain key; `rep` = the key stands for all chains that
   *  start on its output line (n of them). */
  function chainLabel(key, n) {
    if (key === "fork") { return M.fork ? "The fork: " + divLabel(M.fork) : "The fork"; }
    var m = /^group:(\d+)$/.exec(key);
    if (m) { var d = M.divById[+m[1]]; return d ? divLabel(d) : key; }
    m = /^out:([ab]):(\d+)$/.exec(key);
    if (m) {
      var ln = outputLineOfStep(m[1], +m[2]);
      if (!ln) { return upper(m[1]) + " \u00b7 output written by step #" + m[2]; }
      return upper(m[1]) + " \u00b7 " + ln.stream + " line " + ln.line + (n ? "" : " col " + ln.col) + " " + outLineText(m[1], ln) +
        (n > 1 ? " (" + n + " writes)" : "");
    }
    m = /^walk:([ab]):(\d+)$/.exec(key);
    if (m) { return upper(m[1]) + " \u00b7 traced from step #" + m[2]; }
    return key;
  }
  function outputLineOfStep(side, seq) {
    var streams = ["stdout", "stderr"];
    for (var i = 0; i < streams.length; i++) {
      var sd = M.output[streams[i]] || {}, sp = (sd.spans || {})[upper(side)] || [], text = sd[upper(side)] || "";
      for (var j = 0; j < sp.length; j++) {
        if (sp[j][2] === seq) {
          var before = text.slice(0, sp[j][0]);
          return { stream: streams[i], line: before.split("\n").length, col: sp[j][0] - (before.lastIndexOf("\n") + 1) + 1, off: sp[j][0] };
        }
      }
    }
    return null;
  }
  /** The chain picker: a select grouped by kind. Output chains are listed once
   *  per output line (the leftmost write stands for the line); the chain
   *  being shown is always listed. */
  function chainPicker(keys) {
    var groups = [
      { id: "fork", label: "", keys: [] }, { id: "group", label: "Other divergences", keys: [] },
      { id: "a", label: "Output lines of run A", keys: [] }, { id: "b", label: "Output lines of run B", keys: [] },
      { id: "walk", label: "Traced in the viewer", keys: [] }, { id: "x", label: "Other", keys: [] }
    ];
    var g = function (id) { for (var i = 0; i < groups.length; i++) { if (groups[i].id === id) { return groups[i]; } } return groups[5]; };
    var lines = Object.create(null), order = [];
    keys.forEach(function (k) {
      var m = /^out:([ab]):(\d+)$/.exec(k);
      if (k === "fork") { g("fork").keys.push([k, 0]); }
      else if (/^group:/.test(k)) { g("group").keys.push([k, 0]); }
      else if (/^walk:/.test(k)) { g("walk").keys.push([k, 0]); }
      else if (m) {
        var ln = outputLineOfStep(m[1], +m[2]), lk = ln ? m[1] + ":" + ln.stream + ":" + ln.line : k;
        if (!lines[lk]) { lines[lk] = { side: m[1], list: [] }; order.push(lk); }
        lines[lk].list.push([k, ln ? ln.col : 0]);
      } else { g("x").keys.push([k, 0]); }
    });
    order.forEach(function (lk) {
      var L = lines[lk], best = L.list[0];
      L.list.forEach(function (x) { if (x[1] < best[1]) { best = x; } });
      g(L.side).keys.push([best[0], L.list.length]);
      L.list.forEach(function (x) { if (x[0] === S.chain && x !== best) { g(L.side).keys.push([x[0], 0]); } });
    });
    var sel = h("select", { class: "chain-sel", id: "fp-chain-sel", "data-fk": "chain-select", "aria-label": "Causal chain to show",
      title: plural(keys.length, "causal chain") + " in this report" });
    var opt = function (k, n) { var o = document.createElement("option"); o.value = k; o.textContent = bidiText(chainLabel(k, n)); o.selected = k === S.chain; return o; };
    groups.forEach(function (gr) {
      if (!gr.keys.length) { return; }
      var parent = gr.id === "fork" ? sel : h("optgroup", { label: gr.label + " (" + gr.keys.length + ")" });
      gr.keys.forEach(function (x) { parent.appendChild(opt(x[0], x[1])); });
      if (parent !== sel) { sel.appendChild(parent); }
    });
    sel.addEventListener("change", function () { pickChain(sel.value); });
    return h("div", { class: "chain-pick" }, [h("label", { class: "chain-pick-l", "for": "fp-chain-sel", title: plural(keys.length, "causal chain") + " in this report" }, "Explaining"), sel,
      S.chain !== "fork" && M.chains.fork ? h("button", { class: "cpill", "data-fk": "to-fork", title: "Show the causal chain of the fork", onclick: function () { pickChain("fork"); } }, "Fork chain") : null]);
  }
  function pickChain(k) {
    if (!Object.prototype.hasOwnProperty.call(M.chains, k)) { return; }
    S.chain = k; S.tab = "chain";
    var c = M.chains[k], f = c.steps[0] || c.origin;
    if (f) { goLink(f); }
    renderSide();
  }
  function renderChain(body) {
    var keys = Object.keys(M.chains);
    if (!keys.length) {
      body.appendChild(h("div", { class: "empty" }, [h("span", { class: "big" }, "No causal chains"),
        M.divs.length ? "This report has no causal chains (the causal walk did not run or found nothing). The divergence list still shows every difference."
          : "The runs are identical, so there is nothing to explain."]));
      return;
    }
    if (keys.length > 1) { body.appendChild(chainPicker(keys)); }
    var c = M.chains[S.chain];
    var box = h("div", { class: "chain" });
    var intro = S.chain === "fork" ? "From the fork back to where the difference entered the program. Newest link first; click a link to go there."
      : /^out:/.test(S.chain) ? "From the differing output back to its origin. Click a link to go there."
        : "Why this divergence happened, newest link first.";
    box.appendChild(h("div", { class: "chain-intro" }, intro));
    c.steps.forEach(function (st, i) {
      if (i > 0) { box.appendChild(arrow(st.edge)); }
      var card = chainCard(st, i);
      side.cards.push(card);
      box.appendChild(card);
    });
    if (c.origin) {
      if (c.steps.length) { box.appendChild(arrow("origin")); }
      box.appendChild(originCard(c.origin));
    }
    if (c.truncated) { box.appendChild(h("div", { class: "trunc", style: { marginTop: "8px" } }, "Chain truncated: the walk stopped at its length limit before reaching an origin.")); }
    body.appendChild(box);
  }
  function arrow(edge) {
    var txt = { data: "value came from", control: "decided by", param: "passed in as a parameter from", "return": "returned by", origin: "which entered the program at" }[edge] || "from";
    return h("div", { class: "carrow" }, [sv("svg", { width: 12, height: 16, viewBox: "0 0 12 16", "aria-hidden": "true" }, [sv("path", { d: "M6 15V2M2 6l4-4 4 4", stroke: "currentColor", "stroke-width": 1.6, fill: "none", "stroke-linecap": "round" })]), txt]);
  }
  function chainCard(st, i) {
    var loc = h("span", { class: "loc" }, [(st.file || "?") + ":" + st.line]);
    if (isNum(st.b_line) && (st.b_line !== st.line || (st.b_file && st.b_file !== st.file))) { loc.appendChild(h("span", { class: "bl" }, "  B " + (st.b_file && st.b_file !== st.file ? st.b_file + ":" : "") + st.b_line)); }
    var card = h("div", { class: "ccard", tabindex: 0, role: "button", title: "Go to this step", "data-fk": "cc:" + i,
      onclick: function () { goLink(st); }, onkeydown: function (ev) { if (activateKey(ev)) { goLink(st); } } }, [
      h("div", { class: "top" }, [h("span", { class: "edge " + st.edge }, st.edge), loc, st.side !== "both" ? h("span", { class: "side-only" }, "only in " + upper(st.side)) : null]),
      st.note ? h("div", { class: "src" }, st.note) : null
    ]);
    card._st = st;
    if (st.var) {
      var cv = h("div", { class: "cv" });
      var name = st.path || st.var;
      if ((st.a === null || st.a === undefined) && (st.b === null || st.b === undefined)) { cv.appendChild(h("span", { class: "vn" }, name)); }
      else if (encSame(st.a, st.b, true)) { append(cv, [h("span", { class: "vn" }, name), h("span", { class: "val", style: { color: "var(--fp-fg2)" } }, [wsNodes(encDisplay(st.a), false), h("span", { class: "vtype" }, "same in both")])]); }
      else {
        var ua = st.a === null || st.a === undefined, ub = st.b === null || st.b === undefined;
        var nodes = ua || ub ? [valueLine(null, st.a).firstChild, valueLine(null, st.b).firstChild] : diffNodes(encDisplay(st.a), encDisplay(st.b));
        append(cv, [h("span", { class: "vn" }, name), h("div", null, [
          h("div", { class: "vrow" }, [h("span", { class: "sd a" }, "A"), st.a === null || st.a === undefined ? h("span", { class: "val", style: { color: "var(--fp-fg3)" } }, "<unbound>") : nodes[0]]),
          h("div", { class: "vrow" }, [h("span", { class: "sd b" }, "B"), st.b === null || st.b === undefined ? h("span", { class: "val", style: { color: "var(--fp-fg3)" } }, "<unbound>") : nodes[1]]),
          deltaBadge(st.a, st.b)])]);
      }
      card.appendChild(cv);
    }
    return card;
  }
  function originCard(o) {
    var det = o.detail || {}, bits = [];
    if (det.source) { bits.push(det.source + (isNum(det.source_line) ? " line " + det.source_line : "")); }
    if (det.name) { bits.push(det.name); }
    // the A / B texts once: a CODE label already quotes them ("line changed, A: `x` → B: `y`")
    var lab = o.label || "", inLabel = function (t) { return !t || lab.indexOf(t) >= 0; };
    if ((det.a_text !== undefined || det.b_text !== undefined) && !(inLabel(det.a_text) && inLabel(det.b_text))) {
      bits.push("A: " + (det.a_text || "") + "\nB: " + (det.b_text || ""));
    }
    var loc = (o.file || "?") + ":" + o.line + (isNum(o.b_line) && o.b_line !== o.line ? "  (B " + o.b_line + ")" : "");
    var go = function () { goSeqs(o.seq || {}, linkLocs(o), { keepChain: true }); };
    return h("div", { class: "ccard origin", tabindex: 0, role: "button", title: "Go to the origin", "data-fk": "origin",
      onclick: go, onkeydown: function (ev) { if (activateKey(ev)) { go(); } } }, [
      h("div", { class: "top" }, [h("span", { class: "okind" }, o.origin), h("span", { class: "loc" }, loc)]),
      h("div", { class: "olabel" }, richText(o.label || ORIGIN_TEXT[o.origin] || o.origin)),
      bits.length ? h("div", { class: "odetail", style: { whiteSpace: "pre-wrap" } }, bits.join("\n")) : null
    ]);
  }
  function kindCounts() {
    if (!M._kinds) { var k = {}; M.divs.forEach(function (d) { k[d.kind] = (k[d.kind] || 0) + 1; }); M._kinds = k; }
    return M._kinds;
  }
  function renderDivList(body) {
    var s = M.summary;
    var sum = h("div", { class: "summary" });
    if (s.verdict) { sum.appendChild(h("p", null, richText(s.verdict))); }
    (s.narrative || []).forEach(function (t) { sum.appendChild(h("p", null, richText(t))); });
    body.appendChild(sum);
    if (!M.divs.length) { body.appendChild(h("div", { class: "empty" }, "No divergences: the runs are identical.")); return; }
    var kinds = kindCounts();
    var kf = h("div", { class: "kfilter", role: "group", "aria-label": "Show divergence kinds" });
    Object.keys(KIND_LABEL).forEach(function (k) {
      if (!kinds[k]) { return; }
      kf.appendChild(h("button", { class: "cpill" + (S.kinds[k] ? "" : " on"), "aria-pressed": S.kinds[k] ? "false" : "true", "data-fk": "k:" + k,
        onclick: function () { S.kinds[k] = !S.kinds[k]; renderSide(); } },
      [h("span", { style: { color: KIND_COLOR[k] } }, "\u25cf "), (KIND_LABEL[k] || k).toLowerCase() + " " + fmtInt(kinds[k])]));
    });
    body.appendChild(kf);
    var box = h("div", { class: "dlist-box" });
    body.appendChild(box);
    side.list = { box: box, lo: 0, hi: 0, items: new Map(), cur: undefined, curEl: null };
    var list = visibleDivs(), cur = currentDiv(), p = cur ? M._vis.pos.get(cur.id) : undefined;
    var lo = p !== undefined ? Math.max(0, p - 50) : 0;
    fillDivList(lo, Math.min(list.length, lo + DIV_PAGE), false);
  }
  /** (Re)build rows [lo, hi) of the visible divergences. anchor: keep the
   *  first row on screen where it is (the list grows above or below it). */
  function fillDivList(lo, hi, anchor) {
    var L = side.list, list = visibleDivs(), body = side.body, ref = null, refTop = 0;
    if (anchor) {
      L.items.forEach(function (li, id) { if (!ref && li.offsetTop + li.offsetHeight > body.scrollTop) { ref = id; refTop = li.offsetTop - body.scrollTop; } });
    }
    var ae = document.activeElement, fk = ae && L.box.contains(ae) ? ae.getAttribute("data-fk") : null;
    clear(L.box);
    L.items = new Map(); L.lo = lo; L.hi = hi; L.cur = undefined; L.curEl = null;
    if (!list.length) { L.box.appendChild(h("div", { class: "empty" }, "No divergences of the selected kinds.")); return; }
    if (lo > 0) {
      L.box.appendChild(h("button", { class: "dmore", "data-fk": "earlier", onclick: function () { fillDivList(Math.max(0, L.lo - DIV_PAGE), L.hi, true); } },
        "\u2191 Show " + fmtInt(Math.min(DIV_PAGE, lo)) + " earlier (" + fmtInt(lo) + " not shown)"));
    }
    var ul = h("ul", { class: "dlist" }), lastReg = "x";
    for (var i = lo; i < hi; i++) {
      var d = list[i], reg = isNum(d.region) ? d.region : null;
      if (reg !== lastReg) {
        lastReg = reg;
        var R = reg !== null ? M.regionById[reg] : null;
        ul.appendChild(h("li", { class: "dgroup" }, [reg !== null ? "Region " + fmtInt(reg + 1) + (R ? " \u00b7 " + R.file + ":" + R.fork_line : "") : "Outside regions",
          R ? h("span", { class: "rj" }, R.rejoin ? "rejoins at " + (R.rejoin.file || R.file) + ":" + R.rejoin.line : "never rejoins") : null]));
      }
      var li = divItem(d);
      L.items.set(d.id, li);
      ul.appendChild(li);
    }
    L.box.appendChild(ul);
    if (hi < list.length) {
      L.box.appendChild(h("button", { class: "dmore", "data-fk": "more", onclick: function () { fillDivList(L.lo, Math.min(list.length, L.hi + DIV_PAGE), true); } },
        "\u2193 Show " + fmtInt(Math.min(DIV_PAGE, list.length - hi)) + " more (" + fmtInt(list.length - hi) + " not shown)"));
    }
    if (ref !== null && L.items.has(ref)) { body.scrollTop = L.items.get(ref).offsetTop - refTop; }
    if (fk) { var el = byFk(L.box, fk) || byFk(L.box, fk === "earlier" ? "more" : "earlier"); if (el) { el.focus({ preventScroll: true }); } }
    syncDivList(false, true);
  }
  function divItem(d) {
    var isFork = M.fork && d.id === M.fork.id, go = function () { goDiv(d); };
    var seqs = (d.a && isNum(d.a.seq) ? "A#" + d.a.seq : "") + (d.b && isNum(d.b.seq) ? " B#" + d.b.seq : "");
    return h("li", { class: "ditem" + (d.downstream ? " down" : ""), tabindex: 0, role: "button", "data-fk": "d:" + d.id, title: d.note || null,
      "aria-label": (isFork ? "fork, " : "") + (KIND_LABEL[d.kind] || d.kind) + " " + divWhere(d) + ". " + divSummary(d),
      onclick: go, onkeydown: function (ev) { if (activateKey(ev)) { go(); } } }, [
      h("span", { class: "kd k-" + d.kind }, (isFork ? "\u2605 " : "") + (KIND_LABEL[d.kind] || d.kind)),
      h("span", { class: "dl" }, divWhere(d)),
      h("span", { class: "dn" }, seqs),
      h("span", { class: "ds" }, [divSummary(d), d.downstream ? h("span", { class: "pill down", style: { marginLeft: "6px" } }, "downstream") : null])
    ]);
  }
  /** Mark the current divergence's row; re-page when it is outside the rows
   *  built, and scroll it into view (nearest edge) unless noScroll. */
  function syncDivList(initial, noScroll) {
    var L = side.list, cur = currentDiv(), id = cur ? cur.id : null;
    if (L.cur === id && !initial) { return; }
    if (L.curEl) { L.curEl.classList.remove("on"); }
    L.cur = id; L.curEl = null;
    if (id === null) { return; }
    var li = L.items.get(id);
    if (!li && !noScroll) {
      visibleDivs();
      var p = M._vis.pos.get(id);
      if (p === undefined) { return; }
      var lo = Math.max(0, p - 50);
      fillDivList(lo, Math.min(M._vis.list.length, lo + DIV_PAGE), false);
      li = L.items.get(id);
      L.cur = id;
    }
    if (!li) { return; }
    li.classList.add("on");
    L.curEl = li;
    if (!noScroll) {
      var body = side.body, top = li.offsetTop, bot = top + li.offsetHeight;
      if (top < body.scrollTop) { body.scrollTop = Math.max(0, top - 40); }
      else if (bot > body.scrollTop + body.clientHeight) { body.scrollTop = bot - body.clientHeight + 40; }
    }
  }
  function renderReportInfo(body) {
    var box = h("div", { class: "summary" });
    var row = function (k, v) { return v === null || v === undefined || v === "" ? null : h("tr", null, [h("td", { class: "n", style: { color: "var(--fp-fg3)", fontFamily: "inherit" } }, k), h("td", { class: "val" }, String(v))]); };
    ["A", "B"].forEach(function (k) {
      var r = M.runs[k] || {};
      box.appendChild(h("div", { class: "card-t", style: { margin: "10px 0 4px", color: COL[k.toLowerCase()] } }, "Run " + k + (r.label && r.label !== k ? " \u00b7 " + r.label : "")));
      box.appendChild(h("table", { class: "vars" }, [
        row("command", (r.cmd || []).join(" ")), row("typed as", r.original_cmd ? r.original_cmd.join(" ") : null), row("cwd", r.cwd),
        row("exit", r.exit), row("steps", fmtInt(r.steps)), row("seed", r.seed), row("git", r.git ? r.git.rev + " " + r.git.sha : null),
        row("process", (r.processes || []).length > 1 ? "#" + r.process + " of " + r.processes.length : null),
        row("duration", isNum(r.duration_ms) ? fmtInt(r.duration_ms) + " ms" : null), row("trace", r.trace),
        row("flags", [r.truncated ? "truncated" : "", r.complete === false ? "incomplete" : "", r.timed_out ? "timed out" : ""].filter(Boolean).join(", "))
      ]));
    });
    var o = M.R.options || {};
    box.appendChild(h("div", { class: "card-t", style: { margin: "14px 0 4px" } }, "Analysis"));
    box.appendChild(h("table", { class: "vars" }, [
      row("mode", M.mode), row("created", M.R.created), row("tool", (M.R.tool || {}).name + " " + ((M.R.tool || {}).version || "")),
      row("masks", [].concat(o.mask || [], o.mask_re || []).join(", ") || null), row("built-in masks", o.builtin_masks === false ? "off" : "on"),
      row("float tolerance", o.float_tol), row("max steps", o.max_steps), row("threads", o.threads),
      row("windows", (M.tl.windows || []).length + " embedded (" + fmtInt(M.entries.length) + " aligned steps)"),
      row("total steps", "A " + fmtInt((M.tl.total || {}).a) + " \u00b7 B " + fmtInt((M.tl.total || {}).b))
    ]));
    body.appendChild(box);
  }

  // ======================================================================
  // output panel
  // ======================================================================
  function renderOutput() {
    var host = clear($("fp-output"));
    var streams = ["stdout", "stderr"];
    var differs = function (s) { var sd = M.output[s] || {}; return (sd.A || "") !== (sd.B || "") || !!sd.first_diff; };
    if (!differs(S.stream) && differs(other2(S.stream))) { /* keep the user's choice */ }
    var tabs = h("div", { class: "toggle" }, streams.map(function (s) {
      return h("button", { class: S.stream === s ? "on" : "", onclick: function () { S.stream = s; renderOutput(); } }, [s, differs(s) ? h("span", { class: "dotd", title: "differs" }) : null]);
    }));
    var head = h("div", { class: "card-h" }, [h("span", { class: "card-t" }, "Output"), tabs, h("span", { class: "spacer" }),
      h("span", { class: "out-legend" }, [h("span", { class: "d-del" }, "A only"), h("span", { class: "d-ins" }, "B only"), "click a character to trace it"])]);
    var body = h("div", { class: "card-b" });
    append(host, [head, body]);
    var sd = M.output[S.stream] || {};
    var A = sd.A || "", B = sd.B || "";
    if (!A && !B) { body.appendChild(h("div", { class: "empty" }, "Neither run wrote to " + S.stream + ".")); return; }
    var la = splitLines(A), lb = splitLines(B);
    var ops = diffSeq(la.lines, lb.lines, null, 800);
    var box = h("div", { class: "out-body" });
    // the line-number column fits the longest number (100,000+ lines would
    // otherwise run into the text)
    var nDigits = String(Math.max(la.lines.length, lb.lines.length, 1)).length;
    box.style.setProperty("--fp-onw", "calc(" + Math.max(3, nDigits) + "ch + 12px)");
    var fd = sd.first_diff, firstRow = null;
    var lineRow = function (side, n, content, cls) {
      return h("div", { class: "oline " + cls }, [h("span", { class: "os" }, side ? upper(side) : ""), h("span", { class: "on" }, n === null ? "" : String(n)), content]);
    };
    var spanText = function (side, text, off, cls, whole) {
      var sp = h("span", { "data-off": off, "data-side": side, class: cls || null });
      sp.appendChild(cls && !whole ? segWsNodes(text) : wsNodes(text, false));
      return sp;
    };
    for (var q = 0; q < ops.length; q++) {
      var o = ops[q];
      if (o.t === "=") {
        for (var k2 = 0; k2 < o.n; k2++) {
          var i2 = o.i + k2;
          box.appendChild(lineRow(null, i2 + 1, h("span", { class: "ot" }, [spanText("a", la.lines[i2], la.starts[i2])]), "same"));
        }
        continue;
      }
      var del = o.t === "-" ? o : null, ins = o.t === "+" ? o : null;
      if (del && ops[q + 1] && ops[q + 1].t === "+") { ins = ops[q + 1]; q++; }
      var nd = del ? del.n : 0, ni = ins ? ins.n : 0, np = Math.min(nd, ni);
      for (var r = 0; r < Math.max(nd, ni); r++) {
        var ia = del && r < nd ? del.i + r : null, ib = ins && r < ni ? ins.j + r : null;
        var cd = ia !== null && ib !== null && r < np ? charDiff(la.lines[ia], lb.lines[ib]) : null;
        if (cd && !similarLines(cd, la.lines[ia], lb.lines[ib])) {
          // unrelated lines that merely sit at the same place: whole-line A-only / B-only rows
          var rowA0 = lineRow("a", ia + 1, h("span", { class: "ot" }, [spanText("a", la.lines[ia], la.starts[ia], "d-del", true)]), "a");
          var rowB0 = lineRow("b", ib + 1, h("span", { class: "ot" }, [spanText("b", lb.lines[ib], lb.starts[ib], "d-ins", true)]), "b");
          markFirst(fd, "a", ia, rowA0);
          append(box, [rowA0, rowB0]);
          if (fd && ia + 1 === fd.line && !firstRow) { firstRow = rowA0; }
        } else if (cd) {
          var ta = la.lines[ia], tb = lb.lines[ib];
          var sa = h("span", { class: "ot" }), sb = h("span", { class: "ot" });
          var oa = la.starts[ia], ob = lb.starts[ib];
          cd.forEach(function (c) {
            if (c[0] === "=") { sa.appendChild(spanText("a", c[1], oa)); sb.appendChild(spanText("b", c[1], ob)); oa += c[1].length; ob += c[1].length; }
            else if (c[0] === "-") { sa.appendChild(spanText("a", c[1], oa, "d-del")); oa += c[1].length; }
            else { sb.appendChild(spanText("b", c[1], ob, "d-ins")); ob += c[1].length; }
          });
          var ra = lineRow("a", ia + 1, sa, "a"), rb = lineRow("b", ib + 1, sb, "b");
          markFirst(fd, "a", ia, ra);
          append(box, [ra, rb]);
          if (fd && ia + 1 === fd.line && !firstRow) { firstRow = ra; }
        } else if (ia !== null) {
          var rowA = lineRow("a", ia + 1, h("span", { class: "ot" }, [spanText("a", la.lines[ia], la.starts[ia], "d-del", true)]), "a");
          box.appendChild(rowA);
          if (fd && ia + 1 === fd.line && !firstRow) { firstRow = rowA; }
        } else {
          var rowB = lineRow("b", ib + 1, h("span", { class: "ot" }, [spanText("b", lb.lines[ib], lb.starts[ib], "d-ins", true)]), "b");
          box.appendChild(rowB);
          if (fd && !firstRow && ib + 1 >= fd.line) { firstRow = rowB; }
        }
      }
    }
    // a run that wrote nothing: say so instead of listing the other run's lines as removed
    ["a", "b"].forEach(function (s2) {
      if (!(s2 === "a" ? A : B)) { box.appendChild(h("div", { class: "oline " + s2 + " none" }, [h("span", { class: "os" }, upper(s2)), h("span", { class: "on" }), h("span", { class: "ot" }, "(no " + S.stream + " output)")])); }
    });
    box.addEventListener("click", outputClick);
    body.appendChild(box);
    var notes = [];
    if (sd.truncated && (sd.truncated.A || sd.truncated.B)) { notes.push("Output was truncated in the report."); }
    if (fd) { notes.push("First difference: line " + fd.line + ", column " + fd.col + "."); }
    if (notes.length) { body.appendChild(h("div", { class: "out-note" }, notes.join(" "))); }
    if (S.outPick && S.outPick.stream === S.stream) { highlightPick(box); }
    if (firstRow) { requestAnimationFrame(function () { body.scrollTop = Math.max(0, firstRow.offsetTop - 40); }); }
  }
  function other2(s) { return s === "stdout" ? "stderr" : "stdout"; }
  function markFirst(fd, side, i, row) {
    if (!fd || i + 1 !== fd.line) { return; }
    var off = side === "a" ? fd.offset_a : fd.offset_b;
    Array.prototype.forEach.call(row.querySelectorAll("span[data-off]"), function (sp) {
      var o = +sp.getAttribute("data-off"), n = sp.textContent.length;
      if (off >= o && off < o + n && (sp.classList.contains("d-del") || sp.classList.contains("d-ins"))) { sp.classList.add("first"); sp.title = "first difference"; }
    });
  }
  /** Lines of an output text with their start offsets; no output = no lines
   *  (not one empty line). */
  function splitLines(t) {
    if (!t) { return { lines: [], starts: [] }; }
    var lines = t.split("\n"), starts = [], pos = 0;
    for (var i = 0; i < lines.length; i++) { starts.push(pos); pos += lines[i].length + 1; }
    if (lines.length > 1 && lines[lines.length - 1] === "") { lines.pop(); starts.pop(); }
    return { lines: lines, starts: starts };
  }
  function outputClick(ev) {
    var sp = ev.target.closest ? ev.target.closest("span[data-off]") : null;
    if (!sp) { return; }
    var side = sp.getAttribute("data-side"), base = +sp.getAttribute("data-off"), within = 0;
    // exact char under the pointer when the browser can tell
    var rng = null;
    if (document.caretRangeFromPoint) { rng = document.caretRangeFromPoint(ev.clientX, ev.clientY); }
    else if (document.caretPositionFromPoint) { var cp = document.caretPositionFromPoint(ev.clientX, ev.clientY); if (cp) { rng = { startContainer: cp.offsetNode, startOffset: cp.offset }; } }
    if (rng && sp.contains(rng.startContainer)) {
      var walker = document.createTreeWalker(sp, NodeFilter.SHOW_TEXT), node, acc = 0;
      while ((node = walker.nextNode())) { if (node === rng.startContainer) { within = acc + rng.startOffset; break; } acc += node.textContent.length; }
      within = clamp(within, 0, Math.max(0, sp.textContent.length - 1));
    }
    traceOutputChar(S.stream, side, base + within);
  }
  function traceOutputChar(stream, side, off) {
    var sd = M.output[stream] || {}, spans = (sd.spans || {})[upper(side)] || [], seq = null;
    for (var i = 0; i < spans.length; i++) { if (off >= spans[i][0] && off < spans[i][1]) { seq = spans[i][2]; break; } }
    S.outPick = { stream: stream, side: side, off: off };
    if (S.stream !== stream) { S.stream = stream; renderOutput(); } else { highlightPick($("fp-output")); }
    if (seq === null) { toast("No recorded step wrote this character."); return false; }
    var key = "out:" + side + ":" + seq;
    if (M.chains[key]) {
      S.chain = key; S.tab = "chain";
      var first = M.chains[key].steps[0];
      goSeqs(side === "a" ? { a: seq, b: null } : { a: null, b: seq }, first ? linkLocs(first) : null, { keepChain: true });
      return true;
    }
    if (M.served) { liveWalk(side, seq); }
    var e = M.idx[side].has(seq) ? M.idx[side].get(seq) : -1;
    if (e >= 0) { setEntry(e, { flash: true }); toast("Written by step " + upper(side) + " #" + seq + (M.served ? "" : "; this output has no causal chain (it is equal in both runs or was not walked).")); }
    else if (!M.served) { toast("Written by step " + upper(side) + " #" + seq + ", outside the embedded step windows."); }
    return e >= 0;
  }
  function highlightPick(root) {
    if (!root) { return; }
    Array.prototype.forEach.call(root.querySelectorAll(".oline.picked"), function (r) { r.classList.remove("picked"); });
    var p = S.outPick;
    if (!p || p.stream !== S.stream) { return; }
    Array.prototype.forEach.call(root.querySelectorAll("span[data-side='" + p.side + "']"), function (sp) {
      var o = +sp.getAttribute("data-off");
      if (p.off >= o && p.off < o + sp.textContent.length) { var row = sp.closest(".oline"); if (row) { row.classList.add("picked"); } }
    });
  }

  // ======================================================================
  // serve mode (forkpoint view --serve): lazy windows and live walks
  // ======================================================================
  var loading = {}, edgeDone = {}, edgeBusy = false;
  var CHUNK = 400;
  function apiGet(url) {
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) {
          if (r.status === 404 && j.error === "traces not kept" && !M.noTraces) { M.noTraces = true; renderTop(); }
          throw new Error(j.error ? j.error + (j.hint ? " \u2014 " + j.hint : "") : "HTTP " + r.status);
        }
        return j;
      });
    });
  }
  function apiFailed(err) { toast(String((err && err.message) || err)); }
  function minMax(xs) {
    var lo = Infinity, hi = -Infinity;
    for (var i = 0; i < xs.length; i++) { if (xs[i] < lo) { lo = xs[i]; } if (xs[i] > hi) { hi = xs[i]; } }
    return [lo, hi];
  }
  function loadAround(side, seq) {
    if (!M.served || M.noTraces || !isNum(seq)) { return; }
    var key = side + ":" + Math.floor(seq / 200);
    if (loading[key]) { return; }
    loading[key] = true;
    toast("Loading steps around " + upper(side) + " #" + seq + "\u2026");
    loadRange(side, Math.max(0, seq - 250), seq + 250, null).then(function (res) {
      toast(res.n ? "Loaded " + plural(res.n, "step") + " from the kept traces." : "No more steps there.");
    }).catch(apiFailed);
  }
  /** Fetch side's steps in [lo, hi] (then the other run's steps paired with
   *  them) as one window; adj = {W: raw window, dir} merges it into the
   *  window it continues. Resolves to {n: new entries, to: last seq served}. */
  function loadRange(side, lo, hi, adj) {
    var o = other(side), oi = o === "a" ? 0 : 1;
    return apiGet("api/steps?side=" + side + "&from=" + lo + "&to=" + hi).then(function (j) {
      var os = (j.pairs || []).map(function (p) { return p[oi]; }).filter(isNum), mm = minMax(os);
      var next = os.length ? apiGet("api/steps?side=" + o + "&from=" + mm[0] + "&to=" + mm[1]) : Promise.resolve(null);
      return next.then(function (k) {
        var w = { from: {}, to: {}, steps: {}, stacks: {}, init: {}, pairs: j.pairs || [] };
        var put = function (s, r, fallback) {
          var rows = (r && r.steps) || [];
          w.steps[s] = rows; w.stacks[s] = (r && r.stacks) || {}; w.init[s] = (r && r.init) || {};
          w.from[s] = rows.length ? rows[0][0] : fallback; w.to[s] = rows.length ? rows[rows.length - 1][0] : fallback;
        };
        put(side, j, j.from);
        put(o, k, os.length ? mm[0] : neighbourSeq(o, side, j.from));
        return { n: addWindow(w, side, adj), to: j.to };
      });
    });
  }
  /** The other run's seq near a one-sided window: the latest window before it. */
  function neighbourSeq(o, side, seq) {
    var best = null;
    M.windows.forEach(function (W) { if (isNum(W.from[side]) && W.from[side] <= seq && isNum(W.to[o])) { best = W.to[o]; } });
    return best === null ? 0 : best;
  }
  /** Serve mode, leaving window W in direction dir: load the next CHUNK steps
   *  beyond its edge (up to the neighbouring window) and merge them into W,
   *  then take the step. Returns false when there is nothing to load. */
  function extendWindow(W, dir, big) {
    if (edgeBusy) { return true; }
    var s = W.rows.a.size ? "a" : "b", N = M.windows[W.i + dir], lo, hi;
    if (!isNum(W.from[s]) || !isNum(W.to[s])) { return false; }
    if (dir > 0) {
      // from the window's last step (inclusive), so one-sided steps of the
      // other run right after it are part of the response's pairs
      lo = W.to[s]; hi = W.to[s] + CHUNK;
      if (N && isNum(N.from[s]) && N.from[s] > W.to[s]) { hi = Math.min(hi, N.from[s]); }
    } else {
      hi = W.from[s]; lo = Math.max(0, W.from[s] - CHUNK);
      if (N && isNum(N.to[s]) && N.to[s] < W.from[s]) { lo = Math.max(lo, N.to[s]); }
    }
    var key = s + ":" + lo + ":" + hi;
    if (edgeDone[key]) { return false; }
    edgeBusy = true;
    loadRange(s, lo, hi, { W: W.raw, dir: dir }).then(function (res) {
      edgeBusy = false;
      if (!res.n) { edgeDone[key] = true; }
      step(dir, big);
    }).catch(function (err) { edgeBusy = false; edgeDone[key] = true; apiFailed(err); });
    return true;
  }
  /** Add a loaded window: drop entries that are already embedded, merge into
   *  the window it continues (adj) or insert it, rebuild, keep the position. */
  function addWindow(w, side, adj) {
    var pairs = (w.pairs || []).filter(function (p) {
      return !((isNum(p[0]) && M.idx.a.has(p[0])) || (isNum(p[1]) && M.idx.b.has(p[1])));
    });
    if (!pairs.length) { return 0; }
    w.pairs = pairs;
    var wins = M.windows.map(function (W) { return W.raw; }), at = adj ? wins.indexOf(adj.W) : -1;
    if (at >= 0) { wins[at] = adj.dir > 0 ? mergeWindows(adj.W, w) : mergeWindows(w, adj.W); }
    else {
      wins.push(w);
      var key = function (x) { return isNum(x.from[side]) ? x.from[side] : 0; };
      wins.sort(function (x, y) { return key(x) - key(y); });
    }
    var det = S.det, prev = S.e >= 0 ? M.entries[S.e] : null;
    rebuildWindows(M, wins);
    computeEntryXs();
    renderTop();
    if (det) {
      var d = det.div !== null && det.div !== undefined ? M.divById[det.div] : null;
      if (d) { goDiv(d); }
      else { goSeqs({ a: det.a && det.a.seq, b: det.b && det.b.seq }, det, { keepChain: true }); }
    } else if (prev) {
      var e = isNum(prev.a) && M.idx.a.has(prev.a) ? M.idx.a.get(prev.a) : isNum(prev.b) && M.idx.b.has(prev.b) ? M.idx.b.get(prev.b) : -1;
      if (e >= 0) { S.e = e; scheduleRender({ keepChain: true }); }
    }
    return pairs.length;
  }
  /** Concatenate two windows (p before q in aligned order). Per frame, init
   *  comes from the window holding the frame's first step (p wins ties), so
   *  "init + deltas of earlier steps" stays exact across the seam. */
  function mergeWindows(p, q) {
    var w = { from: {}, to: {}, steps: {}, stacks: {}, init: {}, pairs: (p.pairs || []).concat(q.pairs || []) };
    ["a", "b"].forEach(function (s) {
      var f = [p.from[s], q.from[s]].filter(isNum), t = [p.to[s], q.to[s]].filter(isNum);
      w.from[s] = f.length ? Math.min(f[0], f[f.length - 1]) : null;
      w.to[s] = t.length ? Math.max(t[0], t[t.length - 1]) : null;
      var seen = {}, rows = [], pf = {};
      ((p.steps || {})[s] || []).forEach(function (r) { pf[String(r[1])] = true; });
      [p, q].forEach(function (x) { ((x.steps || {})[s] || []).forEach(function (r) { if (!seen[r[0]]) { seen[r[0]] = true; rows.push(r); } }); });
      rows.sort(function (x, y) { return x[0] - y[0]; });
      w.steps[s] = rows;
      w.stacks[s] = Object.assign({}, (q.stacks || {})[s] || {}, (p.stacks || {})[s] || {});
      var pi = (p.init || {})[s] || {}, qi = (q.init || {})[s] || {}, init = {};
      Object.keys(w.stacks[s]).forEach(function (fid) {
        var has = Object.prototype.hasOwnProperty;
        if ((pf[fid] || !has.call(qi, fid)) && has.call(pi, fid)) { init[fid] = pi[fid]; }
        else if (has.call(qi, fid)) { init[fid] = qi[fid]; }
      });
      w.init[s] = init;
    });
    return w;
  }
  function liveWalk(side, seq) {
    apiGet("api/walk?side=" + side + "&seq=" + seq).then(function (j) {
      if (!j || !j.key) { return; }
      M.chains[j.key] = parseChain(j.chain || []);
      S.chain = j.key; S.tab = "chain";
      renderSide();
      updatePaneMarks();
    }).catch(function (err) { toast(String(err.message || err)); });
  }

  // ======================================================================
  // overlays: tooltip, toast, help, search
  // ======================================================================
  function showTip(ev, content) {
    var tip = $("fp-tip");
    clear(tip);
    append(tip, content);
    tip.hidden = false;
    var x = ev.clientX + 14, y = ev.clientY + 14;
    var r = tip.getBoundingClientRect();
    if (x + r.width > window.innerWidth - 8) { x = ev.clientX - r.width - 14; }
    if (y + r.height > window.innerHeight - 8) { y = ev.clientY - r.height - 14; }
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  function hideTip() { $("fp-tip").hidden = true; }
  var toastTimer = null;
  function toast(msg) {
    var t = $("fp-toast");
    t.textContent = ""; append(t, String(msg));
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.hidden = true; }, 3600);
  }
  var overlayReturn = null;
  function closeOverlay() {
    var o = $("fp-overlay"); o.hidden = true; clear(o); S.search = null;
    var r = overlayReturn; overlayReturn = null;
    if (r && document.contains(r) && r.focus) { r.focus({ preventScroll: true }); }
  }
  /** Before opening a modal: remember where the focus was, to return it on close. */
  function overlayOpening() {
    if ($("fp-overlay").hidden) { var ae = document.activeElement; overlayReturn = ae && ae !== document.body ? ae : null; }
  }
  function openHelp() {
    overlayOpening();
    var o = clear($("fp-overlay"));
    var k = function (keys, what) { return [h("span", null, keys.map(function (x) { return h("span", { class: "kbd", style: { marginRight: "4px" } }, x); })), h("span", null, what)]; };
    o.appendChild(h("div", { class: "dialog", role: "dialog", "aria-modal": "true", "aria-label": "Keyboard shortcuts", tabindex: -1 }, [h("h3", null, "Keyboard"), h("div", { class: "keys" }, [
      k(["\u2190", "\u2192"], "previous / next aligned step"), k(["Shift", "\u2190 \u2192"], "previous / next divergence"),
      k(["PgUp", "PgDn"], "10 steps back / forward"), k(["Home", "End"], "first / last embedded step"),
      k(["f"], "go to the fork"), k(["r"], "go to the root cause (origin of the fork chain)"), k(["o"], "go to the first differing output character"),
      k(["c"], "cycle through causal chains"), k(["/"], "search variables, lines and functions"), k(["s"], "toggle unified / split source"),
      k(["?"], "this help"), k(["Esc"], "close")])]));
    o.hidden = false;
    o.onclick = function (ev) { if (ev.target === o) { closeOverlay(); } };
    o.firstChild.focus({ preventScroll: true });
  }
  function openSearch() {
    overlayOpening();
    var o = clear($("fp-overlay"));
    var input = h("input", { type: "text", placeholder: "Variable name, file:line, line number or function\u2026", "aria-label": "Search", spellcheck: "false" });
    var list = h("ul");
    var hint = h("div", { class: "hint" }, "Searches the embedded step windows: variables written (by name), lines (\u201c28\u201d or \u201cshop.py:28\u201d) and function names.");
    o.appendChild(h("div", { class: "dialog search", role: "dialog", "aria-modal": "true", "aria-label": "Search" }, [input, list, hint]));
    o.hidden = false;
    o.onclick = function (ev) { if (ev.target === o) { closeOverlay(); } };
    S.search = { input: input, list: list, results: [], sel: 0, more: false };
    input.addEventListener("input", function () { runSearch(input.value); });
    input.addEventListener("keydown", function (ev) {
      var st = S.search;
      if (ev.key === "ArrowDown") { st.sel = Math.min(st.results.length - 1, st.sel + 1); drawResults(); ev.preventDefault(); }
      else if (ev.key === "ArrowUp") { st.sel = Math.max(0, st.sel - 1); drawResults(); ev.preventDefault(); }
      else if (ev.key === "Tab") { ev.preventDefault(); } // the input is the dialog's only control: keep focus in it
      else if (ev.key === "Enter") { var r = st.results[st.sel]; if (r) { closeOverlay(); r.go(); } ev.preventDefault(); }
      else if (ev.key === "Escape") { closeOverlay(); ev.preventDefault(); }
      ev.stopPropagation();
    });
    setTimeout(function () { input.focus(); }, 0);
    runSearch("");
  }
  function runSearch(q) {
    var st = S.search;
    if (!st) { return; }
    q = q.trim();
    var res = [];
    var more = false;
    var push = function (kind, label, where, go) { if (res.length < 60) { res.push({ kind: kind, label: label, where: where, go: go }); } else { more = true; } };
    if (q) {
      var lm = /^(?:(.+):)?(\d+)$/.exec(q);
      var lq = q.toLowerCase();
      // divergences by text
      M.divOrder.forEach(function (d) {
        var txt = (d.kind + " " + divWhere(d) + " " + divSummary(d)).toLowerCase();
        if (txt.indexOf(lq) >= 0) {
          // the seqs tell apart rows whose text is equal (the same line in a loop)
          var seqs = (d.a && isNum(d.a.seq) ? "A#" + d.a.seq : "") + (d.b && isNum(d.b.seq) ? (d.a && isNum(d.a.seq) ? " " : "") + "B#" + d.b.seq : "");
          push(KIND_LABEL[d.kind] || d.kind, divSummary(d) || d.kind, divWhere(d) + (seqs ? "  " + seqs : ""), function () { goDiv(d); });
        }
      });
      M.entries.forEach(function (e) {
        if (res.length >= 60) { more = true; return; }
        var W = M.windows[e.w];
        ["a", "b"].forEach(function (s) {
          if (!isNum(e[s]) || res.length >= 60) { return; }
          var row = W.rows[s].get(e[s]);
          if (!row) { return; }
          var f = fileOfFid(W, s, row[1]) || "", st2 = W.stacks[s][String(row[1])] || {}, c = codeOf(s, st2.cid) || {};
          var go = function () { setEntry(e.i, { flash: true }); };
          if (lm && row[2] === +lm[2] && (!lm[1] || f.indexOf(lm[1]) >= 0) && (s === "a" || !isNum(e.a))) {
            push("line", f + ":" + row[2], upper(s) + " #" + e[s] + " in " + fnName(c.qual), go);
          }
          var d = row[3] || {};
          Object.keys(d).forEach(function (n) {
            if (n.toLowerCase().indexOf(lq) >= 0) { push("var " + upper(s), n + " = " + shortText(encDisplay(d[n]), 50), f + ":" + row[2] + " #" + e[s], go); }
          });
          if (!lm && c.qual && c.qual.toLowerCase().indexOf(lq) >= 0 && W.byFid[s].get(row[1])[0] === row) {
            push("function", fnName(c.qual), upper(s) + " #" + e[s] + "  " + f + ":" + row[2], go);
          }
        });
      });
    }
    st.results = res;
    st.more = more;
    st.sel = 0;
    drawResults();
  }
  function drawResults() {
    var st = S.search;
    clear(st.list);
    if (!st.results.length) { if (st.input.value.trim()) { st.list.appendChild(h("li", null, [h("span", { class: "sk" }, ""), h("span", { class: "sv" }, "No matches in the embedded steps.")])); } return; }
    var selEl = null;
    st.results.forEach(function (r, i) {
      var li = h("li", { class: i === st.sel ? "on" : "", role: "option", "aria-selected": i === st.sel ? "true" : "false", onclick: function () { closeOverlay(); r.go(); } },
        [h("span", { class: "sk" }, r.kind), h("span", { class: "sv" }, r.label), h("span", { class: "sw" }, r.where)]);
      if (i === st.sel) { selEl = li; }
      st.list.appendChild(li);
    });
    if (st.more) { st.list.appendChild(h("li", { class: "more" }, "Showing the first " + st.results.length + " matches; type more to narrow the search.")); }
    if (selEl) {
      var top = selEl.offsetTop, bot = top + selEl.offsetHeight, L = st.list;
      if (top < L.scrollTop) { L.scrollTop = top - 6; } else if (bot > L.scrollTop + L.clientHeight) { L.scrollTop = bot - L.clientHeight + 6; }
    }
  }

  // ======================================================================
  // rendering orchestration
  // ======================================================================
  function renderCursor(opts) {
    normChain();
    renderSource(opts);
    renderLocals();
    renderStack();
    renderSide();
    updatePlayhead();
    writeHash();
  }
  function updatePaneMarks() { var host = $("fp-source"); host._key = null; renderSource({}); }
  function renderAll() {
    side.sig = null;
    renderTop();
    renderMap();
    renderOutput();
    renderCursor({ flash: false });
  }

  // ======================================================================
  // keyboard + URL hash
  // ======================================================================
  function onKey(ev) {
    if (ev.defaultPrevented || ev.ctrlKey || ev.metaKey || ev.altKey) { return; }
    var t = ev.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT")) { return; }
    var ovl = !$("fp-overlay").hidden;
    if (ev.key === "Escape") { if (ovl) { closeOverlay(); ev.preventDefault(); } return; }
    if (ovl) {
      // modal: Tab must not reach the page behind the dialog
      if (ev.key === "Tab") { ev.preventDefault(); var dlg = $("fp-overlay").querySelector(".dialog input, .dialog"); if (dlg) { dlg.focus(); } }
      return;
    }
    var k = ev.key;
    if (k === "ArrowRight" || k === "ArrowLeft") {
      var dir = k === "ArrowRight" ? 1 : -1;
      if (ev.shiftKey) { divStep(dir); } else { step(dir); }
      ev.preventDefault();
    } else if (k === "PageDown" || k === "PageUp") { step(k === "PageDown" ? 1 : -1, true); ev.preventDefault(); }
    else if (k === "Home") { if (M.entries.length) { setEntry(0); } ev.preventDefault(); }
    else if (k === "End") { if (M.entries.length) { setEntry(M.entries.length - 1); } ev.preventDefault(); }
    else if (k === "f") { goFork(); }
    else if (k === "r") { goRoot(); }
    else if (k === "o") { goOutputFork(); }
    else if (k === "c") { cycleChain(); }
    else if (k === "s") { S.split = !S.split; updatePaneMarks(); }
    else if (k === "/") { openSearch(); ev.preventDefault(); }
    else if (k === "?") { openHelp(); }
  }
  var hashLock = false;
  function writeHash() {
    if (hashLock) { return; }
    var parts = [];
    if (S.e >= 0) { var e = M.entries[S.e]; if (isNum(e.a)) { parts.push("a=" + e.a); } if (isNum(e.b)) { parts.push("b=" + e.b); } }
    else if (S.det && S.det.div !== null && S.det.div !== undefined) { parts.push("div=" + S.det.div); }
    if (S.chain && S.chain !== "fork") { parts.push("chain=" + encodeURIComponent(S.chain)); }
    if (S.tab !== "chain") { parts.push("tab=" + S.tab); }
    var hs = parts.length ? "#" + parts.join("&") : "";
    if (location.hash !== hs) { try { history.replaceState(null, "", hs || location.pathname + location.search); } catch (err) { /* file:// in some browsers */ } }
  }
  /** URL hash -> {key: value} (prototype-free). A malformed %-escape or an
   *  unknown key is skipped; the hash can come from an old or hand-edited link. */
  function readHash() {
    var q = Object.create(null);
    var dec = function (x) { try { return decodeURIComponent(x); } catch (err) { return null; } };
    (location.hash || "").replace(/^#/, "").split("&").forEach(function (kv) {
      if (!kv) { return; }
      var i = kv.indexOf("=");
      var k = dec(i < 0 ? kv : kv.slice(0, i)), v = i < 0 ? "1" : dec(kv.slice(i + 1));
      if (k !== null && v !== null) { q[k] = v; }
    });
    return q;
  }
  function seqParam(v) { return typeof v === "string" && /^\d{1,15}$/.test(v) ? +v : null; }
  /** True when a step seq pair names a position of this report (an embedded
   *  entry, a step inside a window's range, or, served, a step of the runs). */
  function knownSeqs(a, b) {
    if ((a !== null && M.idx.a.has(a)) || (b !== null && M.idx.b.has(b))) { return true; }
    if ((a !== null && entryNear(M, "a", a, true) >= 0) || (b !== null && entryNear(M, "b", b, true) >= 0)) { return true; }
    var tot = M.tl.total || {};
    return M.served && !M.noTraces && ((a !== null && isNum(tot.a) && a < tot.a) || (b !== null && isNum(tot.b) && b < tot.b));
  }
  /** Apply a URL hash. Values that do not fit this report (a stale link from
   *  an earlier run into the same --out dir, a typo) are ignored with a toast;
   *  returns whether the cursor was placed (else init falls back to the fork). */
  function applyHash(q) {
    var bad = [];
    if (q.tab !== undefined) { if (q.tab === "chain" || q.tab === "divs" || q.tab === "report") { S.tab = q.tab; } else { bad.push("tab"); } }
    if (q.stream === "stdout" || q.stream === "stderr") { S.stream = q.stream; }
    if (q.split !== undefined) { S.split = q.split === "1"; }
    if (q.filter === "all" || q.filter === "diff") { S.varFilter = q.filter; }
    var moved = false;
    if (q.div !== undefined) {
      var dv = seqParam(q.div) !== null ? M.divById[+q.div] : null;
      if (dv) { goDiv(dv, { sync: true }); moved = true; } else { bad.push("divergence " + q.div); }
    } else if (q.a !== undefined || q.b !== undefined) {
      var sa = seqParam(q.a), sb = seqParam(q.b);
      if ((sa !== null || sb !== null) && knownSeqs(sa, sb)) { goSeqs({ a: sa, b: sb }, null, { sync: true }); moved = true; }
      else { bad.push("step " + [q.a !== undefined ? "A #" + q.a : "", q.b !== undefined ? "B #" + q.b : ""].filter(Boolean).join(" / ")); }
    }
    if (q.chain !== undefined) {
      if (Object.prototype.hasOwnProperty.call(M.chains, q.chain)) {
        S.chain = q.chain;
        var c0 = M.chains[q.chain], first = c0.steps[0] || c0.origin;
        if (!moved && first) { goLink(first); S.chain = q.chain; moved = true; }
      } else { bad.push("chain " + q.chain); }
    }
    if (q.root) { goRoot(); moved = true; }
    if (q.out !== undefined) {
      var p = q.out.split(":"), off = seqParam(p[1]);
      if ((p[0] === "a" || p[0] === "b") && off !== null) { moved = traceOutputChar(q.stream === "stderr" ? "stderr" : "stdout", p[0], off) || moved; }
      else { bad.push("output position " + q.out); }
    }
    if (q.ofork) { goOutputFork(); moved = true; }
    if (bad.length) { toast("Ignored the link's " + bad.join(", ") + ": not in this report" + (moved || !M.fork ? "." : "; showing the fork.")); }
    return moved;
  }

  // ======================================================================
  // init
  // ======================================================================
  function fatal(msg) {
    var top = $("fp-top");
    clear(top);
    append(top, h("div", { class: "tb-row" }, [h("div", { class: "brand" }, [logo(), h("span", { class: "brand-name" }, "forkpoint")]),
      h("div", { class: "verdict" }, "Cannot show this report: " + msg)]));
  }
  function init() {
    var R = loadReport();
    if (!R || R.error) { fatal(R ? R.error : "no data"); return; }
    try {
      M = buildModel(R);
    } catch (err) {
      fatal("the report data is malformed (" + (err && err.message) + ")");
      if (window.console) { console.error(err); }
      return;
    }
    if (M.summary.output_fork) { S.stream = M.summary.output_fork.stream || "stdout"; }
    else if ((M.output.stderr || {}).first_diff && !(M.output.stdout || {}).first_diff) { S.stream = "stderr"; }
    hashLock = true;
    var q = readHash();
    if (q.stream === "stdout" || q.stream === "stderr") { S.stream = q.stream; }
    if (q.help) { setTimeout(openHelp, 0); }
    if (q.search !== undefined) { setTimeout(function () { openSearch(); S.search.input.value = q.search; runSearch(q.search); }, 0); }
    renderTop();
    renderMap();
    renderOutput();
    var moved = applyHash(q);
    if (!moved) {
      if (M.fork) { goDiv(M.fork, { sync: true }); }
      else if (M.entries.length) { setEntry(0, { sync: true }); }
      else { scheduleRender({ sync: true }); }
    }
    hashLock = false;
    renderCursor({});
    document.addEventListener("keydown", onKey);
    var rt = null;
    window.addEventListener("resize", function () { resnapSource(); clearTimeout(rt); rt = setTimeout(function () { renderMap(); }, 120); });
    $("app").setAttribute("aria-busy", "false");
    document.documentElement.setAttribute("data-ready", "1");
  }

  // debug / automation hook (tests, screenshots)
  window.forkpoint = {
    get model() { return M; }, get state() { return S; },
    goDiv: function (id) { goDiv(M.divById[id], { sync: true }); },
    goSeqs: function (a, b) { goSeqs({ a: a, b: b }, null, { sync: true }); },
    step: step, divStep: divStep, fork: goFork, root: goRoot, outputFork: goOutputFork, cycleChain: cycleChain,
    traceOutput: traceOutputChar, search: function (q) { openSearch(); S.search.input.value = q; runSearch(q); }, help: openHelp,
    render: function () { renderAll(); }, flush: flushRender
  };

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); } else { init(); }
})();
