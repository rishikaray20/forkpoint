"""tracefile/: writer -> reader round trip, gzip, truncation tolerance, delta
back-attribution, VarIndex lookups, execution indexes, real recorded fixtures."""

from __future__ import annotations

import gzip
import os
import unittest

from tests.support import TempDirMixin, frame_by_qual, record_fixture

from forkpoint.record.writer import TraceWriter
from forkpoint.tracefile.model import (
    Call, Output, Raise, Resume, Return, Step, Unwind, Yield, enc_display, enc_hash, enc_identical, enc_type,
)
from forkpoint.tracefile.reader import iter_records, load_records, read_header, read_trace
from forkpoint.tracefile.varindex import VarIndex

SET_ENC = ["{'a', 'b'}", "9f3a1c0e22b1", "set"]


def write_sample(path: str, *, footer: bool = True, gz: bool | None = None) -> None:
    """A small synthetic trace:

    seq 0  C  fid1 (module) root
    seq 1  L  fid1 line 1           delta {}            -> effects: x=1
    seq 2  L  fid1 line 2           delta {x:1}         -> effects: (call) s
    seq 3  C  fid2 f() from line 2 args {n:'1'}
    seq 4  L  fid2 line 10          {}                  -> effects: tmp=SET
    seq 5  L  fid2 line 11          {tmp: SET}          -> effects: tmp deleted, r=2
    seq 6  O  fid2 stdout 'hi\\n'
    seq 7  R  fid2 line 11 ret '2'  {tmp: null, r:'2'}
    seq 8  L  fid1 line 3           {s:'2'}
    seq 9  C  fid3 g() from line 3
    seq 10 L  fid3 line 20
    seq 11 X  fid3 line 20 ValueError 'bad'
    seq 12 U  fid3 line 20
    seq 13 O  fid1 stderr 'err'
    seq 14 R  fid1 line 3 'None' {}
    """
    w = TraceWriter(path, gzip=gz)
    w.header({"fp": 1, "argv": ["prog.py"], "root": "C:/proj", "cwd": "C:/proj", "ordinal": 0, "pid": 1})
    w.code(1, "prog.py", "<module>", 1, 3)
    w.event(["C", 1, 0, 1, 0, {}])
    w.event(["L", 1, 1, {}])
    w.event(["L", 1, 2, {"x": "1"}])
    w.code(2, "prog.py", "f", 9, 11)
    w.event(["C", 2, 1, 2, 2, {"n": "1"}])
    w.event(["L", 2, 10, {}])
    w.event(["L", 2, 11, {"tmp": SET_ENC}])
    w.event(["O", 2, "1", "hi\n"])
    w.event(["R", 2, 11, "2", {"tmp": None, "r": "2"}])
    w.event(["L", 1, 3, {"s": "2"}])
    w.code(3, "prog.py", "g", 19, 20)
    w.event(["C", 3, 1, 3, 3, {}])
    w.event(["L", 3, 20, {}])
    w.event(["X", 3, 20, "ValueError", "bad"])
    w.event(["U", 3, 20])
    w.event(["O", 1, "2", "err"])
    w.event(["R", 1, 3, "None", {}])
    w.close({"exit": 1, "steps": 6, "truncated": False, "ms": 3} if footer else None)


class TestRoundTrip(TempDirMixin, unittest.TestCase):
    def check_sample(self, t, complete=True):
        self.assertEqual(t.complete, complete)
        self.assertEqual(len(t.events), 15)
        self.assertEqual([e.seq for e in t.events], list(range(15)))
        self.assertEqual(t.header["argv"], ["prog.py"])
        self.assertEqual(set(t.codes), {1, 2, 3})
        self.assertEqual(t.roots, [1])
        self.assertEqual(t.frames[2].parent, 1)
        self.assertEqual(t.frames[2].depth, 1)
        self.assertEqual(t.frames[1].children, [2, 3])
        # frame items: steps + child calls
        kinds = [type(i).__name__ for i in t.frames[1].items]
        self.assertEqual(kinds, ["Step", "Step", "Call", "Step", "Call"])
        self.assertEqual([s.line for s in t.steps], [1, 2, 10, 11, 3, 20])
        self.assertEqual(t.step_seqs, [1, 2, 4, 5, 8, 10])
        return t

    def test_plain(self):
        p = str(self.tmp / "s.fptrace")
        write_sample(p)
        t = self.check_sample(read_trace(p))
        self.assertEqual(t.exit_code, 1)
        self.assertEqual(t.errors, [])

    def test_gzip(self):
        p = str(self.tmp / "s.fptrace.gz")
        write_sample(p)
        with open(p, "rb") as fh:
            self.assertEqual(fh.read(2), b"\x1f\x8b")
        self.check_sample(read_trace(p))

    def test_header_only_read(self):
        p = str(self.tmp / "s.fptrace")
        write_sample(p)
        self.assertEqual(read_header(p)["root"], "C:/proj")

    def test_no_footer(self):
        p = str(self.tmp / "s.fptrace")
        write_sample(p, footer=False)
        t = self.check_sample(read_trace(p), complete=False)
        self.assertIsNone(t.exit_code)
        self.assertTrue(t.errors)

    def test_partial_last_line(self):
        p = str(self.tmp / "s.fptrace")
        write_sample(p, footer=False)
        with open(p, "ab") as fh:
            fh.write(b'["L",1,4,{"x":')  # killed mid-write
        t = read_trace(p)
        self.assertFalse(t.complete)
        self.assertEqual(len(t.events), 15)
        self.assertTrue(any("partial" in e for e in t.errors))

    def test_truncated_gzip(self):
        p = str(self.tmp / "s.fptrace.gz")
        write_sample(p)
        data = (self.tmp / "s.fptrace.gz").read_bytes()
        cut = str(self.tmp / "cut.fptrace.gz")
        with open(cut, "wb") as fh:
            fh.write(data[: len(data) - 25])
        t = read_trace(cut)  # must not raise
        self.assertFalse(t.complete)
        self.assertGreater(len(t.events), 0)

    def test_corrupt_middle_stops(self):
        p = str(self.tmp / "c.fptrace")
        with open(p, "w") as fh:
            fh.write('{"k":"hdr","fp":1}\n["C",1,0,1,0,{}]\nGARBAGE\n["L",1,1,{}]\n')
        t = read_trace(p)
        self.assertEqual(len(t.events), 1)
        self.assertFalse(t.complete)

    def test_missing_file(self):
        t = read_trace(str(self.tmp / "nope.fptrace"))
        self.assertFalse(t.complete)
        self.assertEqual(t.events, [])

    def test_unknown_frame_and_kind_tolerated(self):
        t = load_records([{"k": "hdr"}, ["L", 7, 3, {"a": "1"}], ["Q", 7, 1], ["L", 7, 4, {"b": "2"}]])
        self.assertIn(7, t.frames)
        self.assertEqual(len(t.events), 3)
        self.assertEqual(t.events[0].delta, {"b": "2"})


class TestBackAttribution(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        p = str(self.tmp / "s.fptrace")
        write_sample(p)
        self.t = read_trace(p)

    def test_step_delta_is_effect_of_step(self):
        ev = self.t.events
        self.assertEqual(ev[1].delta, {"x": "1"})  # line 1 assigned x
        self.assertEqual(ev[2].delta, {"s": "2"})  # line 2 (the call) assigned s
        self.assertEqual(ev[4].delta, {"tmp": SET_ENC})
        self.assertEqual(ev[5].delta, {"tmp": None, "r": "2"})  # merged from R's delta
        self.assertEqual(ev[8].delta, {})
        self.assertEqual(ev[3].args, {"n": "1"})

    def test_extras(self):
        ev = self.t.events
        self.assertEqual([type(e) for e in ev[5].extras], [Output, Return])
        self.assertEqual([type(e) for e in ev[10].extras], [Raise, Unwind])
        self.assertIsInstance(self.t.frames[3].end, Unwind)
        self.assertIsInstance(self.t.frames[2].end, Return)
        self.assertEqual(self.t.frames[2].end.value, "2")

    def test_outputs(self):
        self.assertEqual(self.t.stdout, "hi\n")
        self.assertEqual(self.t.stderr, "err")
        o1, o2 = self.t.outputs
        self.assertEqual((o1.step, o1.offset, o1.line), (5, 0, 11))
        self.assertEqual((o2.stream, o2.step, o2.offset), ("2", 8, 0))

    def test_file_line_and_stack(self):
        self.assertEqual(self.t.file_line(3), ("prog.py", 2))  # call site
        self.assertEqual(self.t.file_line(10), ("prog.py", 20))
        self.assertEqual([f.fid for f in self.t.stack(2)], [1, 2])
        self.assertEqual(self.t.step_at_or_before(7).seq, 5)
        self.assertEqual(self.t.step_index(8), 4)
        with self.assertRaises(ValueError):
            self.t.step_index(7)

    def test_exec_index(self):
        self.assertEqual(self.t.frame_ei(2), "main>f@2#1")
        self.assertEqual(self.t.frame_ei(3, {3: [(20, 2)]}), "main>g@3#1[20:2]")


class TestVarIndex(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        p = str(self.tmp / "s.fptrace")
        write_sample(p)
        self.t = read_trace(p)
        self.vi = VarIndex(self.t)

    def test_value_at_and_after(self):
        vi = self.vi
        self.assertIsNone(vi.value_at(1, "x", 1))  # before line 1 ran
        self.assertEqual(vi.value_after(1, "x", 1), "1")
        self.assertEqual(vi.value_at(1, "x", 2), "1")
        self.assertEqual(vi.value_at(1, "s", 8), "2")
        self.assertIsNone(vi.value_at(1, "s", 2))
        self.assertEqual(vi.value_at(2, "n", 4), "1")  # parameter (Call seq 3)
        self.assertEqual(vi.value_after(2, "tmp", 4), SET_ENC)
        self.assertIsNone(vi.value_after(2, "tmp", 5))  # deleted by step 5

    def test_last_write(self):
        vi = self.vi
        w = vi.last_write(1, "s", 8)
        self.assertIsInstance(w, Step)
        self.assertEqual(w.seq, 2)
        self.assertIsInstance(vi.last_write(2, "n", 5), Call)
        self.assertIsNone(vi.last_write(1, "x", 1))
        self.assertEqual([e.seq for e in vi.writes(2, "tmp")], [4, 5])
        self.assertTrue(vi.is_param(2, "n"))
        self.assertFalse(vi.is_param(2, "r"))

    def test_locals_snapshot(self):
        self.assertEqual(self.vi.locals_at(2, 5), {"n": "1", "tmp": SET_ENC})
        self.assertEqual(self.vi.locals_after(2, 5), {"n": "1", "r": "2"})
        self.assertEqual(self.vi.names(2), ["n", "tmp", "r"])


class TestEncHelpers(unittest.TestCase):
    def test_helpers(self):
        self.assertEqual(enc_display("'a'"), "'a'")
        self.assertEqual(enc_display(SET_ENC), "{'a', 'b'}")
        self.assertEqual(enc_hash(SET_ENC), "9f3a1c0e22b1")
        self.assertIsNone(enc_hash("1"))
        self.assertEqual(enc_type(SET_ENC), "set")
        self.assertEqual(enc_type("'x'"), "str")
        self.assertEqual(enc_type("12"), "int")
        self.assertEqual(enc_type("1.5"), "float")
        self.assertEqual(enc_type("None"), "NoneType")
        self.assertTrue(enc_identical(SET_ENC, ["other display", "9f3a1c0e22b1", "set"]))
        self.assertFalse(enc_identical("1", "2"))
        self.assertTrue(enc_identical(None, None))


class TestRecordedFixtures(TempDirMixin, unittest.TestCase):
    """Per-frame variable timelines on real recordings (stage 2 exit criteria)."""

    def test_branch_timelines(self):
        for arg, body_line, label in (("5", 23, "'small'"), ("15", 21, "'big'")):
            res, t = record_fixture("fx_branch.py", arg, tmp=self.tmp, label=f"b{arg}")
            vi = VarIndex(t)
            cls = frame_by_qual(t, "classify")
            main = frame_by_qual(t, "main")
            self.assertEqual(cls.call.args, {"x": arg})
            self.assertEqual(cls.call.line, 29)
            self.assertEqual(cls.parent, main.fid)
            w = vi.last_write(cls.fid, "label", cls.end.seq)
            self.assertEqual(w.line, body_line)
            self.assertEqual(vi.value_after(cls.fid, "label", w.seq), label)
            self.assertEqual(cls.end.value, label)
            # main: x written by line 28, label by line 29 (the call line)
            self.assertEqual(vi.last_write(main.fid, "x", main.end.seq).line, 28)
            self.assertEqual(vi.last_write(main.fid, "label", main.end.seq).line, 29)
            self.assertEqual(vi.value_after(main.fid, "x", main.end.seq), arg)
            # module frame: functions are module globals, dunders filtered
            mod = t.frames[t.roots[0]]
            self.assertIn("classify", vi.names(mod.fid))
            self.assertFalse(any(n.startswith("__") for n in vi.names(mod.fid)))
            self.assertEqual(t.stdout, f"{arg} is {label.strip(chr(39))}\n")

    def test_generator_timelines(self):
        res, t = record_fixture("fx_generator.py", "3", tmp=self.tmp)
        vi = VarIndex(t)
        gen = frame_by_qual(t, "numbers")
        self.assertEqual(len([e for e in gen.events if isinstance(e, Yield)]), 3)
        self.assertEqual(len([e for e in gen.events if isinstance(e, Resume)]), 3)
        self.assertEqual([enc for _s, enc in vi.timeline(gen.fid, "i")], ["0", "1", "2"])
        main = frame_by_qual(t, "main")
        self.assertEqual([enc for _s, enc in vi.timeline(main.fid, "v")], ["0", "1", "2"])
        self.assertEqual(vi.value_after(main.fid, "total", main.end.seq), "3")

    def test_gzip_recording(self):
        from forkpoint.config import Options

        res, t = record_fixture("fx_branch.py", "5", tmp=self.tmp, options=Options(gzip=True, timeout=120))
        self.assertTrue(res.processes[0].path.endswith(".fptrace.gz"))
        self.assertTrue(t.complete)
        with gzip.open(res.processes[0].path, "rt") as fh:
            self.assertTrue(fh.readline().startswith('{"k":"hdr"'))
        self.assertTrue(os.path.getsize(res.processes[0].path) > 0)


class TestIterRecords(TempDirMixin, unittest.TestCase):
    def test_iter_records_types(self):
        p = str(self.tmp / "s.fptrace")
        write_sample(p)
        recs = list(iter_records(p))
        self.assertIsInstance(recs[0], dict)
        self.assertEqual(sum(isinstance(r, list) for r in recs), 15)


if __name__ == "__main__":
    unittest.main()
