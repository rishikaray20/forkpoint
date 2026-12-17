"""Stage 12: the optional Claude explanation (forkpoint/explain.py).

Never touches the network: the SDK is replaced by fakes (an injected client,
or a fake ``anthropic`` module in sys.modules), and ``anthropic`` is forced
to be missing where the real import path is exercised.
"""

from __future__ import annotations

import io
import json
import os
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.support import FIXTURES, REPO, TempDirMixin

from forkpoint import cli, explain
from forkpoint.config import DEFAULT_MODEL, Options
from forkpoint.report.model import DiffReport

GOLDEN = REPO / "tests" / "golden" / "explain_fx_value.json"
GOLDEN_REDACTED = REPO / "tests" / "golden" / "explain_fx_value_redacted.json"
UPDATE = os.environ.get("FORKPOINT_UPDATE_GOLDEN") == "1"

SECRET_VALUES = ["0.2", "0.25", "20.0", "25.0", "rate=0.20", "rate=0.25", "'a'", "'b'"]


def loc(seq, line, qual, ei, fid=2):
    return {"seq": seq, "fid": fid, "file": "fx_value.py", "line": line, "ei": ei, "qual": qual}


def fx_value_doc() -> dict:
    """A hand-built report for tests/fixtures/fx_value.py a|b, shaped like the
    analysis stages' output for that fixture (INTERFACES section 8)."""
    src = (FIXTURES / "fx_value.py").read_text(encoding="utf-8")
    ei_load = "main>main@43#1>load_rate@37#1"
    return {
        "fp": 1, "tool": {"name": "forkpoint", "version": "1.0.0"}, "mode": "run",
        "created": "2026-12-17T14:12:00+00:00",
        "runs": {
            label: {"cmd": ["C:/Users/someone/AppData/Python314/python.exe", "fx_value.py", arg],
                    "original_cmd": ["python", "fx_value.py", arg], "exit": 0, "steps": 19, "seed": "0",
                    "label": label, "git": None, "cwd": "C:/Users/someone/proj", "root": "C:/Users/someone/proj",
                    "process": 0, "processes": [{"ordinal": 0, "pid": 4242, "argv": ["fx_value.py", arg]}],
                    "truncated": False, "complete": True, "timed_out": False, "duration_ms": 120, "trace": None,
                    "env": {"PYTHONHASHSEED": "0", "FORKPOINT_RUN_INDEX": idx, "SECRET_TOKEN": "hunter2"}}
            for label, arg, idx in (("A", "a", "1"), ("B", "b", "2"))
        },
        "files": {"fx_value.py": {"A": src, "B": None}, "other.py": {"A": "x = 'unused'\n", "B": None}},
        "codes": {"A": {}, "B": {}},
        "summary": {
            "identical_prefix": 9,
            "fork": {"id": 1, "kind": "VALUE", "group": "fx_value.py:28", "side": "both",
                     "a": loc(12, 28, "load_rate", ei_load, 3), "b": loc(12, 28, "load_rate", ei_load, 3)},
            "root": {"origin": "INPUT", "label": "file input rate.cfg", "file": "fx_value.py", "line": 28,
                     "side": "both", "seq": {"a": 12, "b": 12}, "detail": {"source": "rate.cfg", "source_line": 1}},
            "output_fork": {"stream": "stdout", "line": 2, "col": 8, "offset_a": 20, "offset_b": 20, "a_seq": 18,
                            "b_seq": 18, "a_text": "tax = 20.0", "b_text": "tax = 25.0"},
            "verdict": "Runs fork at fx_value.py:28 in load_rate: line is 'rate=0.20' vs 'rate=0.25'.",
            "narrative": ["The difference comes from the file rate.cfg (line 1).",
                          "It reaches stdout line 2: 'tax = 20.0' vs 'tax = 25.0'."],
            "counts": {"VALUE": 5, "OUTPUT": 1}, "match_ratio": 1.0, "matched_steps": 19, "regions": 0,
            "warnings": [],
        },
        "divergences": [
            {"id": 0, "kind": "VALUE", "side": "both", "a": loc(3, 34, "main", "main>main@43#1"),
             "b": loc(3, 34, "main", "main>main@43#1"), "vars": [{"name": "variant", "a": "'a'", "b": "'b'"}],
             "region": None, "group": "fx_value.py:34", "downstream": False, "detail": {"where": "delta"}, "note": ""},
            {"id": 1, "kind": "VALUE", "side": "both", "a": loc(12, 28, "load_rate", ei_load, 3),
             "b": loc(12, 28, "load_rate", ei_load, 3),
             "vars": [{"name": "line", "a": "'rate=0.20'", "b": "'rate=0.25'"}], "region": None,
             "group": "fx_value.py:28", "downstream": False, "detail": {"where": "delta"},
             "note": "read from 'rate.cfg'"},
            {"id": 2, "kind": "VALUE", "side": "both", "a": loc(13, 29, "load_rate", ei_load, 3),
             "b": loc(13, 29, "load_rate", ei_load, 3), "vars": [{"name": "rate", "a": "0.2", "b": "0.25",
                                                                  "downstream": True}],
             "region": None, "group": "fx_value.py:29", "downstream": True, "detail": {"where": "delta"}, "note": ""},
            {"id": 3, "kind": "VALUE", "side": "both", "a": loc(16, 38, "main", "main>main@43#1"),
             "b": loc(16, 38, "main", "main>main@43#1"),
             "vars": [{"name": "cfg", "a": ["{'rate': 0.2, 'name': 'x'}", "aaaaaaaaaaaa", "dict"],
                       "b": ["{'rate': 0.25, 'name': 'x'}", "bbbbbbbbbbbb", "dict"], "path": "['rate']",
                       "downstream": True}],
             "region": None, "group": "fx_value.py:38", "downstream": True, "detail": {"where": "delta"}, "note": ""},
            {"id": 4, "kind": "OUTPUT", "side": "both", "a": loc(18, 40, "main", "main>main@43#1"),
             "b": loc(18, 40, "main", "main>main@43#1"), "vars": [], "region": None, "group": "fx_value.py:40",
             "downstream": True,
             "detail": {"stream": "stdout", "line": 2, "col": 8, "a_text": "tax = 20.0", "b_text": "tax = 25.0"},
             "note": ""},
            {"id": 5, "kind": "VALUE", "side": "both", "a": loc(17, 38, "main", "main>main@43#1"),
             "b": loc(17, 38, "main", "main>main@43#1"), "vars": [{"name": "tax", "a": "20.0", "b": "25.0"}],
             "region": None, "group": "fx_value.py:38", "downstream": True, "detail": {"where": "delta"}, "note": ""},
        ],
        "regions": [],
        "chains": {
            "fork": [
                {"side": "both", "seq": {"a": 12, "b": 12}, "file": "fx_value.py", "line": 28, "var": "line",
                 "a": "'rate=0.20'", "b": "'rate=0.25'", "edge": "data", "note": "fh.readline() returned 'rate=0.2…'"},
                {"origin": "INPUT", "label": "file input rate.cfg", "file": "fx_value.py", "line": 28, "side": "both",
                 "seq": {"a": 12, "b": 12}, "detail": {"source": "rate.cfg", "source_line": 1}},
            ],
            "out:a:18": [
                {"side": "a", "seq": {"a": 18, "b": None}, "file": "fx_value.py", "line": 40, "var": "tax",
                 "a": "20.0", "b": "25.0", "edge": "data", "note": ""},
            ],
        },
        "timeline": {"segments": [], "stations": [], "windows": [], "total": {"a": 19, "b": 19}, "density": []},
        "output": {s: {"A": "price = 100.0\ntax = 20.0\n" if s == "stdout" else "",
                       "B": "price = 100.0\ntax = 25.0\n" if s == "stdout" else "", "first_diff": None,
                       "spans": {"A": [], "B": []}, "truncated": {"A": False, "B": False}}
                   for s in ("stdout", "stderr")},
        "explain": None,
        "options": {},
    }


def fx_report() -> DiffReport:
    return DiffReport.from_json(fx_value_doc())


GOOD_ANSWER = {
    "summary": "Run B reads rate=0.25 from rate.cfg where run A reads rate=0.20, so tax differs.",
    "hypothesis": "The two runs chdir into different config directories (variant a/b).",
    "suggested_fix": "Pass the config path explicitly in load_rate (fx_value.py:37).",
    "confidence": "high",
    "cited_steps": [{"a": 12, "b": 12, "why": "readline differs"}, {"a": None, "b": None, "why": "dropped"},
                    {"a": 18, "b": None, "why": "output"}],
}


def text_block(text):
    return types.SimpleNamespace(type="text", text=text)


def message(content, stop_reason="end_turn", model="claude-opus-5-5", stop_details=None):
    return types.SimpleNamespace(content=content, stop_reason=stop_reason, model=model, stop_details=stop_details)


class FakeStream:
    def __init__(self, msg):
        self.msg = msg

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        if isinstance(self.msg, BaseException):
            raise self.msg
        return self.msg


class FakeClient:
    """Mimics ``client.beta.messages.stream(**params)``; records the call."""

    def __init__(self, msg=None):
        self.msg = msg if msg is not None else message(
            [types.SimpleNamespace(type="thinking", thinking=""), text_block(json.dumps(GOOD_ANSWER))])
        self.calls = []
        self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(stream=self._stream))

    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        return FakeStream(self.msg)


class TestSchema(unittest.TestCase):
    def test_result_schema_shape(self):
        s = explain.RESULT_SCHEMA
        self.assertFalse(s["additionalProperties"])
        self.assertEqual(set(s["required"]), set(s["properties"]))
        item = s["properties"]["cited_steps"]["items"]
        self.assertEqual(set(item["required"]), {"a", "b", "why"})

        def walk(node):  # nullable fields use anyOf, never type arrays
            if isinstance(node, dict):
                self.assertNotIsInstance(node.get("type"), list)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(s)


class TestPayload(unittest.TestCase):
    def check_golden(self, payload, path):
        text = explain.payload_text(payload)
        if UPDATE or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(text + "\n", path.read_text(encoding="utf-8"),
                         f"payload changed; review and regenerate with FORKPOINT_UPDATE_GOLDEN=1 ({path.name})")

    def test_golden(self):
        self.check_golden(explain.build_payload(fx_report()), GOLDEN)

    def test_golden_redacted(self):
        self.check_golden(explain.build_payload(fx_report(), redact=True), GOLDEN_REDACTED)

    def test_contents(self):
        p = explain.build_payload(fx_report())
        self.assertEqual(p["mode"], "run")
        self.assertFalse(p["redacted"])
        self.assertEqual(p["runs"]["A"]["cmd"], ["python", "fx_value.py", "a"])
        self.assertEqual(p["runs"]["A"]["exit"], 0)
        self.assertEqual(p["runs"]["B"]["env"], {"PYTHONHASHSEED": "0", "FORKPOINT_RUN_INDEX": "2"})
        self.assertEqual(p["fork"]["id"], 1)
        self.assertEqual(p["fork"]["vars"], [{"name": "line", "a": "'rate=0.20'", "b": "'rate=0.25'"}])
        self.assertEqual(p["chain"][0]["seq"], {"a": 12, "b": 12})
        self.assertEqual(p["origin"]["origin"], "INPUT")
        self.assertEqual(p["output_fork"]["a_text"], "tax = 20.0")
        # other divergences: non-downstream first, locations and names only (no values)
        self.assertEqual([d["id"] for d in p["other_divergences"]], [0, 2, 3, 4, 5])
        self.assertEqual(p["other_divergences"][0]["vars"], ["variant"])
        # sources: one merged snippet of fx_value.py around line 28 (+-12), the fork line marked
        snips = p["sources"]
        self.assertEqual([(s["file"], s["rev"], s["first"], s["last"]) for s in snips],
                         [("fx_value.py", "both", 16, 40)])
        self.assertIn(">>28 | ", snips[0]["text"])
        self.assertIn("  29 | ", snips[0]["text"])

    def test_privacy(self):
        text = explain.payload_text(explain.build_payload(fx_report()))
        for leak in ("someone", "hunter2", "SECRET_TOKEN", "duration_ms", "price = 100.0\ntax", "4242",
                     "other.py", "aaaaaaaaaaaa"):
            self.assertNotIn(leak, text)

    def test_value_truncation(self):
        doc = fx_value_doc()
        doc["divergences"][1]["vars"][0]["a"] = "'" + "x" * 500 + "'"
        doc["divergences"][1]["vars"][0]["b"] = ["[" + "1, " * 300 + "]", "cccccccccccc", "list"]
        p = explain.build_payload(DiffReport.from_json(doc))
        a, b = p["fork"]["vars"][0]["a"], p["fork"]["vars"][0]["b"]
        self.assertEqual(len(a), explain.VALUE_TRUNC)
        self.assertTrue(a.endswith("…"))
        self.assertEqual(len(b["repr"]), explain.VALUE_TRUNC)
        self.assertEqual(b["type"], "list")

    def test_deterministic(self):
        a = explain.payload_text(explain.build_payload(fx_report()))
        b = explain.payload_text(explain.build_payload(DiffReport.from_json(fx_value_doc())))
        self.assertEqual(a, b)

    def test_no_divergence_payload(self):
        doc = fx_value_doc()
        doc["divergences"], doc["chains"] = [], {}
        doc["summary"].update(fork=None, root=None, output_fork=None, counts={})
        p = explain.build_payload(DiffReport.from_json(doc))
        self.assertIsNone(p["fork"])
        self.assertEqual(p["chain"], [])
        self.assertEqual(p["sources"], [])


class TestRedact(unittest.TestCase):
    def test_redacted_payload_has_no_values(self):
        p = explain.build_payload(fx_report(), redact=True)
        text = explain.payload_text(p)
        self.assertTrue(p["redacted"])
        for leak in SECRET_VALUES + ["utf-8", "cfg_"]:
            self.assertNotIn(leak, text, leak)
        self.assertEqual(p["fork"]["vars"][0], {"name": "line", "a": "<str len=9>", "b": "<str len=9>"})
        self.assertEqual(p["chain"][0]["a"], "<str len=9>")
        self.assertEqual(p["output_fork"]["a_text"], "<str len=10>")
        self.assertEqual(p["runs"]["A"]["cmd"], ["python", "fx_value.py", "<arg>"])
        # structure survives: lines, seqs, var names, kinds
        self.assertEqual(p["fork"]["a"]["line"], 28)
        self.assertIn('open(path, encoding="<str>")', p["sources"][0]["text"])

    def test_shapes(self):
        cases = {"'abc'": "<str len=3>", "'a\\nb'": "<str len=3>", "b'xy'": "<bytes len=2>", "42": "<int>",
                 "-7": "<int>", "3.5": "<float>", "1e-05": "<float>", "inf": "<float>", "(1+2j)": "<value>",
                 "2j": "<complex>", "True": "<bool>", "None": "None", "<object>": "<value>"}
        for enc, want in cases.items():
            with self.subTest(enc=enc):
                self.assertEqual(explain.shape(enc), want)
        self.assertEqual(explain.shape(["[1, 2]", "abcdefabcdef", "list"]), "<list>")
        self.assertEqual(explain.shape(["<Entry>", "abcdefabcdef", "Entry"]), "<Entry>")
        self.assertIsNone(explain.shape(None))

    def test_redact_source_keeps_lines(self):
        src = 'a = "x"\nb = f"{a} y" + \'\'\'one\ntwo\'\'\'\nc = 1  # n\n'
        out = explain.redact_source(src)
        self.assertEqual(out.count("\n"), src.count("\n"))
        self.assertNotIn("one", out)
        self.assertNotIn("y", out.replace("<str>", ""))
        self.assertIn("c = 1  # <comment>", out)  # comment text is free text: dropped
        # untokenizable text falls back to a per-line regex
        self.assertEqual(explain.redact_source('x = "s"\n  )bad(\n'), 'x = "<str>"\n  )bad(\n')

    def test_redact_detail_keeps_structure(self):
        d = explain._redact_detail({"taken": {"a": "then", "b": "else"}, "cond": {"a": True, "b": False},
                                    "test": "x == 'k'", "a": {"type": "KeyError", "msg": "'secret'"},
                                    "header_value": "i=4"})
        self.assertEqual(d["taken"], {"a": "then", "b": "else"})
        self.assertEqual(d["cond"], {"a": True, "b": False})
        self.assertEqual(d["test"], "x == <str>")
        self.assertEqual(d["a"], {"type": "KeyError", "msg": "<str len=8>"})
        self.assertEqual(d["header_value"], "<str len=3>")


class TestRequest(unittest.TestCase):
    def test_request_params(self):
        client = FakeClient()
        res = explain.explain_report(fx_report(), client=client)
        self.assertEqual(len(client.calls), 1)
        kw = client.calls[0]
        self.assertEqual(kw["model"], DEFAULT_MODEL)
        self.assertEqual(kw["thinking"], {"type": "adaptive"})
        self.assertEqual(kw["output_config"]["effort"], "medium")
        self.assertEqual(kw["output_config"]["format"], {"type": "json_schema", "schema": explain.RESULT_SCHEMA})
        self.assertEqual(kw["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(kw["fallbacks"], "default")
        self.assertEqual(kw["system"], explain.SYSTEM_PROMPT)
        self.assertNotIn("temperature", kw)
        (msg,) = kw["messages"]
        self.assertEqual(msg["role"], "user")
        # the user message is exactly the dry-run payload
        self.assertEqual(msg["content"], explain.payload_text(explain.build_payload(fx_report())))
        self.assertEqual(res["model"], "claude-opus-5-5")

    def test_model_override_and_fallback_support(self):
        client = FakeClient(message([text_block(json.dumps(GOOD_ANSWER))], model="claude-haiku-5-5"))
        res = explain.explain_report(fx_report(), client=client, model="claude-haiku-5-5", redact=True)
        kw = client.calls[0]
        self.assertEqual(kw["model"], "claude-haiku-5-5")
        self.assertNotIn("fallbacks", kw)  # Haiku has no server-side fallback
        self.assertNotIn("betas", kw)
        self.assertIn('"redacted": true', kw["messages"][0]["content"])
        self.assertEqual(res["model"], "claude-haiku-5-5")
        for m in ("claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-mythos-5-2"):
            self.assertTrue(explain.uses_fallbacks(m), m)
        for m in ("claude-haiku-5-5", "claude-sonnet-5", "claude-opus-4-8"):
            self.assertFalse(explain.uses_fallbacks(m), m)

    def test_no_divergence(self):
        doc = fx_value_doc()
        doc["divergences"] = []
        client = FakeClient()
        with self.assertRaises(explain.ExplainError) as cm:
            explain.explain_report(DiffReport.from_json(doc), client=client)
        self.assertIn("did not diverge", str(cm.exception))
        self.assertEqual(client.calls, [])


class TestParse(unittest.TestCase):
    def test_parse_ok(self):
        res = explain.parse_result(message([text_block(json.dumps(GOOD_ANSWER))]), "m")
        self.assertEqual(res, {
            "model": "claude-opus-5-5", "summary": GOOD_ANSWER["summary"], "hypothesis": GOOD_ANSWER["hypothesis"],
            "fix": GOOD_ANSWER["suggested_fix"], "confidence": "high",
            "steps": [{"seq": {"a": 12, "b": 12}, "why": "readline differs"},
                      {"seq": {"a": 18, "b": None}, "why": "output"}]})
        # the result is what DiffReport.explain stores (schema section 7)
        rep = fx_report()
        rep.explain = res
        self.assertEqual(DiffReport.from_json_str(rep.to_json_str()).explain, res)

    def test_dict_message_and_requested_model(self):
        msg = {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(GOOD_ANSWER)}]}
        self.assertEqual(explain.parse_result(msg, "claude-x")["model"], "claude-x")

    def test_text_after_fallback_boundary(self):
        partial = text_block('{"summary": "par')
        fb = types.SimpleNamespace(type="fallback")
        msg = message([partial, fb, text_block(json.dumps(GOOD_ANSWER))], model="claude-opus-4-8")
        res = explain.parse_result(msg, "claude-opus-5-5")
        self.assertEqual(res["model"], "claude-opus-4-8")
        self.assertEqual(res["confidence"], "high")

    def test_refusal(self):
        msg = message([], stop_reason="refusal", stop_details=types.SimpleNamespace(category="cyber"))
        with self.assertRaises(explain.ExplainError) as cm:
            explain.parse_result(msg, "m")
        self.assertEqual(str(cm.exception), "the model declined to explain this report (cyber)")
        self.assertEqual(cm.exception.exit_code, 2)
        # stop_reason is checked before content is read (a refusal may carry partial text)
        msg = message([text_block(json.dumps(GOOD_ANSWER))], stop_reason="refusal")
        with self.assertRaisesRegex(explain.ExplainError, r"^the model declined to explain this report$"):
            explain.parse_result(msg, "m")

    def test_refusal_through_explain_report(self):
        client = FakeClient(message([], stop_reason="refusal"))
        with self.assertRaisesRegex(explain.ExplainError, "declined"):
            explain.explain_report(fx_report(), client=client)

    def test_bad_answers(self):
        bad = [
            message([], stop_reason="max_tokens"),
            message([]),
            message([text_block("not json")]),
            message([text_block("[1]")]),
            message([text_block(json.dumps({**GOOD_ANSWER, "confidence": "certain"}))]),
            message([text_block(json.dumps({k: v for k, v in GOOD_ANSWER.items() if k != "hypothesis"}))]),
        ]
        for msg in bad:
            with self.subTest(msg=msg):
                with self.assertRaises(explain.ExplainError):
                    explain.parse_result(msg, "m")


class _AuthenticationError(Exception):
    pass


_AuthenticationError.__name__ = "AuthenticationError"


class _RateLimitError(Exception):
    pass


_RateLimitError.__name__ = "RateLimitError"


class _NotFoundError(Exception):
    pass


_NotFoundError.__name__ = "NotFoundError"


class TestErrors(unittest.TestCase):
    def run_err(self, exc):
        with self.assertRaises(explain.ExplainError) as cm:
            explain.explain_report(fx_report(), client=FakeClient(exc))
        return cm.exception

    def test_missing_credentials(self):
        e = self.run_err(TypeError('"Could not resolve authentication method. Expected either api_key or '
                                   'auth_token to be set."'))
        self.assertEqual(str(e), explain.CREDENTIALS_HINT)
        self.assertEqual(e.exit_code, 2)
        self.assertNotIn("\n", str(e))

    def test_api_errors(self):
        self.assertIn("rejected", str(self.run_err(_AuthenticationError("401"))))
        e = self.run_err(_RateLimitError("429"))
        self.assertEqual(e.exit_code, 3)
        self.assertIn("unknown model", str(self.run_err(_NotFoundError("model: nope"))))
        e = self.run_err(RuntimeError("boom\nsecond line"))
        self.assertEqual(str(e), "explain request failed: RuntimeError: boom")
        self.assertEqual(e.exit_code, 3)

    def test_missing_sdk(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            with self.assertRaises(explain.ExplainError) as cm:
                explain.explain_report(fx_report())
        self.assertIn('pip install "forkpoint[explain]"', str(cm.exception))
        self.assertEqual(cm.exception.exit_code, 2)

    def test_lazy_sdk_client(self):
        """With the SDK importable, the zero-arg client is used."""
        fake = FakeClient()
        mod = types.ModuleType("anthropic")
        made = []

        def Anthropic():  # noqa: N802 - mimics the SDK class
            made.append(1)
            return fake

        mod.Anthropic = Anthropic
        with mock.patch.dict(sys.modules, {"anthropic": mod}):
            res = explain.explain_report(fx_report())
        self.assertEqual(made, [1])
        self.assertEqual(res["confidence"], "high")


class TestMain(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.out = self.tmp / "rep"
        self.path = fx_report().save(self.out / "report.fpdiff.json")

    def run_main(self, args, client=None, **opts):
        out, err = io.StringIO(), io.StringIO()
        options = Options(no_open=True, **opts)
        with redirect_stdout(out), redirect_stderr(err):
            if client is None:
                code = cli.main(["explain", *args, "--no-open"])
            else:
                code = explain.main(args[0], options, client=client)
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_prints_exact_payload(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            code, out, err = self.run_main([str(self.out), "--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, explain.payload_text(explain.build_payload(fx_report())) + "\n")
        code, out, _ = self.run_main([str(self.path), "--dry-run", "--redact"])
        self.assertEqual(json.loads(out)["redacted"], True)
        self.assertIsNone(DiffReport.load(self.path).explain)  # dry run writes nothing

    def test_explains_and_saves(self):
        client = FakeClient()
        code, out, err = self.run_main([str(self.path)], client=client, width=72)
        self.assertEqual(code, 0, err)
        saved = DiffReport.load(self.path)
        self.assertEqual(saved.explain["confidence"], "high")
        self.assertEqual(saved.explain["fix"], GOOD_ANSWER["suggested_fix"])
        self.assertIn("Claude (claude-opus-5-5, confidence high)", out)
        self.assertIn("Hypothesis", out)
        self.assertIn("A seq 12 / B seq 12: readline differs", out)
        self.assertIn("Saved to", out)
        for line in out.splitlines():
            self.assertLessEqual(len(line), 72 + 60, line)  # the Saved line holds a path
        self.assertTrue((self.out / "report.html").exists())

    def test_model_option(self):
        client = FakeClient()
        code, _o, err = self.run_main([str(self.path)], client=client, model="claude-sonnet-5-5", quiet=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(client.calls[0]["model"], "claude-sonnet-5-5")

    def test_missing_sdk_cli(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            code, out, err = self.run_main([str(self.path)])
        self.assertEqual(code, 2)
        self.assertEqual(err.strip().splitlines(), [f"forkpoint explain: {explain.INSTALL_HINT}"])
        self.assertIsNone(DiffReport.load(self.path).explain)

    def test_refusal_cli(self):
        code, _o, err = self.run_main([str(self.path)], client=FakeClient(message([], stop_reason="refusal")))
        self.assertEqual(code, 2)
        self.assertEqual(err.strip(), "forkpoint explain: the model declined to explain this report")

    def test_bad_paths(self):
        code, _o, err = self.run_main([str(self.tmp / "nope.fpdiff.json")])
        self.assertEqual(code, 2)
        self.assertIn("no report at", err)
        bad = self.tmp / "bad.fpdiff.json"
        bad.write_text("{not json", encoding="utf-8")
        code, _o, err = self.run_main([str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_resolve_report_path(self):
        self.assertEqual(explain.resolve_report_path(str(self.out)), self.out / "report.fpdiff.json")
        self.assertEqual(explain.resolve_report_path(str(self.out / "report.html")), self.out / "report.fpdiff.json")
        self.assertEqual(explain._html_path(self.out / "x.fpdiff.json"), self.out / "x.html")


class TestPipelineHook(unittest.TestCase):
    def test_maybe_explain_without_sdk_never_aborts(self):
        from forkpoint import pipeline

        rep = fx_report()
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"anthropic": None}), redirect_stderr(err):
            pipeline.maybe_explain(rep, Options(explain=True))
        self.assertIsNone(rep.explain)
        self.assertIn('pip install "forkpoint[explain]"', err.getvalue())

    def test_maybe_explain_with_fake_sdk(self):
        from forkpoint import pipeline

        fake = FakeClient()
        mod = types.ModuleType("anthropic")
        mod.Anthropic = lambda: fake
        rep = fx_report()
        with mock.patch.dict(sys.modules, {"anthropic": mod}):
            pipeline.maybe_explain(rep, Options(explain=True, redact=True, model="claude-opus-5"))
        self.assertEqual(rep.explain["confidence"], "high")
        self.assertEqual(fake.calls[0]["model"], "claude-opus-5")
        self.assertIn('"redacted": true', fake.calls[0]["messages"][0]["content"])


class TestNoAnthropicInCore(unittest.TestCase):
    def test_explain_module_does_not_import_sdk_at_import(self):
        import ast

        tree = ast.parse(Path(explain.__file__).read_text(encoding="utf-8"))
        top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        names = {a.name for n in top for a in n.names} | {getattr(n, "module", "") or "" for n in top}
        self.assertNotIn("anthropic", names)


if __name__ == "__main__":
    unittest.main()
