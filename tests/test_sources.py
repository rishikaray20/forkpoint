"""cause/sources.py: the origin catalogue, every pattern positive and
negative (stage 5, SPEC 8.1 test_sources)."""

from __future__ import annotations

import ast
import unittest

from forkpoint.cause import sources
from forkpoint.cause.sources import code_origin, input_label, is_line_read, match, match_source
from forkpoint.datatypes import ORIGIN_LABELS, Origin

FH = "<_io.TextIOWrapper name='rate.cfg' mode='r' encoding='utf-8'>"


def m(src: str, typetags=None, displays=None, line: int = 1):
    return match_source(src, line, typetags, displays)


def kind(src: str, typetags=None, displays=None, line: int = 1):
    r = m(src, typetags, displays, line)
    return r.origin if r is not None else None


class TestEnv(unittest.TestCase):
    def test_argv_index(self):
        r = m("x = int(sys.argv[1])")
        self.assertEqual(r.origin, Origin.ENV)
        self.assertEqual(r.label, "command-line argument sys.argv[1]")
        self.assertEqual(r.detail, {"name": "sys.argv", "index": 1})

    def test_argv_other_uses(self):
        for src in ("args = sys.argv[1:]", "n = len(sys.argv)", "for a in sys.argv:\n    pass"):
            r = m(src)
            self.assertEqual(r.origin, Origin.ENV, src)
            self.assertEqual(r.detail, {"name": "sys.argv"}, src)
            self.assertEqual(r.label, "command-line arguments (sys.argv)")
        self.assertEqual(m("x = argv[2]").detail, {"name": "sys.argv", "index": 2})  # from sys import argv

    def test_environ(self):
        for src in ('h = os.environ["HOME"]', 'h = os.environ.get("HOME", "/")', 'h = os.getenv("HOME")',
                    'h = environ["HOME"]', 'h = getenv("HOME")'):
            r = m(src)
            self.assertEqual((r.origin, r.detail, r.label), (Origin.ENV, {"name": "HOME"}, "environment variable HOME"),
                             src)
        r = m("cfg = dict(os.environ)")
        self.assertEqual((r.origin, r.detail["name"]), (Origin.ENV, "os.environ"))
        self.assertEqual(m("v = os.environ.get(key)").detail, {"name": "os.environ"})

    def test_argparse(self):
        r = m("args = parser.parse_args()")
        self.assertEqual((r.origin, r.detail), (Origin.ENV, {"name": "sys.argv"}))
        self.assertEqual(kind("ns, rest = p.parse_known_args(argv)"), Origin.ENV)

    def test_negative(self):
        for src in ("x = int(argc)", "p = os.path.join(a, b)", "v = config.get('HOME')", "n = argv"):
            self.assertIsNone(m(src), src)


class TestTime(unittest.TestCase):
    def test_positive(self):
        for src in ("t = time.time()", "t = time.perf_counter()", "t = perf_counter()", "t = time.monotonic_ns()",
                    "t = time.time_ns()", "now = datetime.now()", "now = datetime.datetime.utcnow()",
                    "d = date.today()", "d = datetime.date.today()", "s = time.strftime('%H')",
                    "dt = dt_mod.datetime.now(tz)"):
            self.assertEqual(kind(src), Origin.TIME, src)
        self.assertEqual(m("t = time.time()").label, "wall-clock / timer value (time.time())")
        self.assertEqual(m("t = time.time()").detail, {"call": "time.time"})

    def test_negative(self):
        for src in ("time.sleep(1)", "x = clock.now()", "t = timestamp", "d = today", "t = elapsed(start)"):
            self.assertIsNone(m(src), src)


class TestRandom(unittest.TestCase):
    def test_positive(self):
        for src in ("r = random.random()", "c = random.choice(xs)", "random.shuffle(xs)", "t = secrets.token_hex(8)",
                    "u = uuid.uuid4()", "u = uuid.uuid1()", "b = os.urandom(8)", "c = choice(xs)", "k = randint(1, 6)",
                    "v = np.random.rand(3)", "r = random()"):
            self.assertEqual(kind(src), Origin.RANDOM, src)
        self.assertEqual(m("c = random.choice(xs)").detail, {"call": "random.choice"})

    def test_seeded_and_setup_calls_are_not_origins(self):
        for src in ("rng = random.Random(42)", "x = rng.random()", "random.seed(1)", "g = np.random.default_rng(0)",
                    "s = random.getstate()"):
            self.assertIsNone(m(src), src)


class TestSetOrder(unittest.TestCase):
    S = {"names": "set"}

    def test_consumers(self):
        cases = {
            "first = next(iter(names))": "iter()",
            "for n in names:\n    pass": "for",
            "xs = list(names)": "list()",
            "t = tuple(names)": "tuple()",
            "s = ', '.join(names)": "join()",
            "x = names.pop()": "pop()",
            "ys = [n.upper() for n in names]": "comprehension",
            "msg = f'{names}'": "formatting",
            "print(names)": "print()",
            "a, b = names": "unpacking",
            "f(*names)": "unpacking",
            "for i, n in enumerate(names):\n    pass": "enumerate()",
        }
        for src, how in cases.items():
            r = m(src, self.S)
            self.assertIsNotNone(r, src)
            self.assertEqual(r.origin, Origin.SET_ORDER, src)
            self.assertEqual(r.label, ORIGIN_LABELS[Origin.SET_ORDER])
            self.assertEqual((r.detail["name"], r.detail["typetag"], r.detail["how"]), ("names", "set", how), src)

    def test_frozenset(self):
        self.assertEqual(kind("x = list(fs)", {"fs": "frozenset"}), Origin.SET_ORDER)

    def test_order_free_uses(self):
        for src in ("first = sorted(names)[0]", "for n in sorted(names):\n    pass", "k = len(names)",
                    "ok = 'a' in names", "names.add(x)", "t = max(names)", "u = names | other", "c = set(names)",
                    "s = ', '.join(sorted(names))"):
            self.assertIsNone(m(src, self.S), src)

    def test_requires_set_typetag(self):
        self.assertIsNone(m("first = next(iter(names))"))
        self.assertIsNone(m("first = next(iter(names))", {"names": "list"}))

    def test_attribute_path_typetag(self):
        r = m("for n in self.names:\n    pass", {"self": "Registry", "self.names": "set"})
        self.assertEqual((r.origin, r.detail["name"]), (Origin.SET_ORDER, "self.names"))
        self.assertIsNone(m("for n in self.names:\n    pass", {"self": "Registry"}))

    def test_dict_built_from_a_set(self):
        r = m("out = [k for k in d if k in names]", {"d": "dict", "names": "set"})
        self.assertEqual((r.origin, r.detail["name"], r.detail["set"]), (Origin.SET_ORDER, "d", "names"))
        self.assertIsNone(m("out = [k for k in d]", {"d": "dict"}))
        self.assertEqual(kind("d = dict.fromkeys(names)", self.S), Origin.SET_ORDER)


class TestFsOrder(unittest.TestCase):
    def test_positive(self):
        for src in ("xs = os.listdir(p)", "it = os.scandir(p)", "fs = glob.glob('*.py')", "fs = glob.iglob(pat)",
                    "for root, ds, fs in os.walk(top):\n    pass", "ps = list(Path(d).iterdir())",
                    "ps = [p for p in base.rglob('*.txt')]", "ps = base.glob('*.csv')"):
            self.assertEqual(kind(src), Origin.FS_ORDER, src)
        self.assertEqual(m("xs = os.listdir(p)").detail, {"call": "os.listdir"})

    def test_sorted_is_fine(self):
        for src in ("xs = sorted(os.listdir(p))", "fs = sorted(glob.glob('*.py'))", "n = len(os.listdir(p))"):
            self.assertIsNone(m(src), src)


class TestInput(unittest.TestCase):
    def test_open(self):
        r = m("with open('data/in.csv', newline='') as fh:\n    pass")
        self.assertEqual((r.origin, r.detail["source"], r.label), (Origin.INPUT, "data/in.csv", "read from data/in.csv"))
        r = m("fh = open(path)", {}, {"path": "'rate.cfg'"})
        self.assertEqual(r.detail["source"], "rate.cfg")
        r = m("fh = open(path)")
        self.assertEqual((r.origin, r.detail["source"], r.label), (Origin.INPUT, None, ORIGIN_LABELS[Origin.INPUT]))
        self.assertEqual(m("text = Path('a.txt').read_text()").detail["source"], "a.txt")
        self.assertEqual(m("fh = gzip.open('x.gz')").detail["source"], "x.gz")

    def test_reads_by_typetag(self):
        tt, disp = {"fh": "TextIOWrapper"}, {"fh": FH}
        for src in ("line = fh.readline()", "data = fh.read()", "rows = fh.readlines()", "line = next(fh)",
                    "for line in fh:\n    pass", "rd = csv.reader(fh)", "cfg = json.load(fh)",
                    "xs = [ln.strip() for ln in fh]"):
            r = m(src, tt, disp)
            self.assertIsNotNone(r, src)
            self.assertEqual((r.origin, r.detail["source"], r.detail["reader"]), (Origin.INPUT, "rate.cfg", "fh"), src)
            self.assertIsNone(r.detail["source_line"], src)  # filled by the walker
        self.assertEqual(kind("b = f.read(4)", {"f": "BufferedReader"}), Origin.INPUT)

    def test_csv_rows(self):
        r = m("for row in rd:\n    pass", {"rd": "reader"})
        self.assertEqual((r.origin, r.detail["reader"], r.detail["source"]), (Origin.INPUT, "rd", None))
        self.assertEqual(kind("row = next(rd)", {"rd": "DictReader"}), Origin.INPUT)

    def test_stdin_and_input(self):
        r = m("line = sys.stdin.readline()")
        self.assertEqual((r.origin, r.detail["source"], r.label), (Origin.INPUT, "<stdin>", "read from standard input"))
        r = m("name = input('name? ')")
        self.assertEqual((r.origin, r.label), (Origin.INPUT, "user input (input())"))

    def test_negative(self):
        for src, tt in (("line = fh.readline()", None), ("line = buf.readline()", {"buf": "StringIO"}),
                        ("data = blob.read()", {"blob": "bytes"}), ("for row in rows:\n    pass", {"rows": "list"})):
            self.assertIsNone(m(src, tt), src)

    def test_display_name_with_quotes_and_backslashes(self):
        disp = {"fh": '<_io.TextIOWrapper name="it\'s.txt" mode=\'r\' encoding=\'utf-8\'>'}
        self.assertEqual(m("x = fh.read()", {"fh": "TextIOWrapper"}, disp).detail["source"], "it's.txt")
        disp = {"fh": "<_io.TextIOWrapper name='C:\\\\data\\\\in.txt' mode='r' encoding='utf-8'>"}
        self.assertEqual(m("x = fh.read()", {"fh": "TextIOWrapper"}, disp).detail["source"], "C:\\data\\in.txt")


class TestIdentity(unittest.TestCase):
    def test_positive(self):
        for src, label in (("k = id(obj)", "object identity (id())"), ("h = hash(name)", "hash value (hash())"),
                           ("p = os.getpid()", "process / thread identity (os.getpid())")):
            r = m(src)
            self.assertEqual((r.origin, r.label), (Origin.IDENTITY, label), src)

    def test_default_repr_address(self):
        disp = {"obj": "<object object at 0x…>"}
        self.assertEqual(kind("s = f'{obj}'", None, disp), Origin.IDENTITY)
        self.assertEqual(kind("s = repr(obj)", None, disp), Origin.IDENTITY)
        self.assertIsNone(m("s = obj", None, disp))

    def test_negative(self):
        for src in ("h = hasher(x)", "k = ident", "x = obj.id"):
            self.assertIsNone(m(src), src)


class TestPriorityAndShape(unittest.TestCase):
    def test_priority_order(self):
        # ENV before INPUT, TIME before RANDOM, RANDOM before SET_ORDER
        self.assertEqual(kind("fh = open(os.environ['CFG'])"), Origin.ENV)
        self.assertEqual(kind("random.seed(time.time())"), Origin.TIME)
        self.assertEqual(kind("x = random.choice(list(names))", {"names": "set"}), Origin.RANDOM)
        self.assertEqual(kind("x = next(iter(names)) + id(y)", {"names": "set"}), Origin.SET_ORDER)

    def test_header_only(self):
        src = "if flag:\n    t = time.time()\n"
        self.assertIsNone(m(src, line=1))
        self.assertEqual(kind(src, line=2), Origin.TIME)
        loop = "for x in range(n):\n    t = time.time()\n"
        self.assertIsNone(m(loop, line=1))

    def test_none_and_empty(self):
        self.assertIsNone(match(None))
        self.assertIsNone(match(ast.parse("pass").body[0]))
        self.assertIsNone(m("x = 1\n", line=5))  # no statement there

    def test_match_accepts_module_of_statements(self):
        node = ast.parse("a = 1; b = time.time()")
        self.assertEqual(match(node).origin, Origin.TIME)

    def test_code_origin(self):
        r = code_origin("totals.py", 18, "  for i in range(1, n+1):", 21, "for i in range(1, n):  ")
        self.assertEqual(r.origin, Origin.CODE)
        self.assertEqual(r.label, "line changed, A: `for i in range(1, n+1):` → B: `for i in range(1, n):`")
        self.assertEqual(r.detail, {"a_text": "for i in range(1, n+1):", "b_text": "for i in range(1, n):",
                                    "a_line": 18, "b_line": 21, "file": "totals.py"})


class TestHelpers(unittest.TestCase):
    def node(self, src):
        return ast.parse(src).body[0]

    def test_is_line_read(self):
        self.assertTrue(is_line_read(self.node("line = fh.readline()"), "fh"))
        self.assertTrue(is_line_read(self.node("line = next(fh)"), "fh"))
        self.assertTrue(is_line_read(self.node("for row in rd:\n    pass"), "rd"))
        self.assertTrue(is_line_read(self.node("xs = [r for r in rd]"), "rd"))
        self.assertTrue(is_line_read(self.node("s = input()"), None))
        self.assertTrue(is_line_read(self.node("s = sys.stdin.readline()"), "sys.stdin"))
        self.assertFalse(is_line_read(self.node("data = fh.read()"), "fh"))
        self.assertFalse(is_line_read(self.node("rows = fh.readlines()"), "fh"))
        self.assertFalse(is_line_read(self.node("cfg = json.load(fh)"), "fh"))
        self.assertFalse(is_line_read(self.node("line = other.readline()"), "fh"))
        self.assertFalse(is_line_read(None))

    def test_input_label(self):
        self.assertEqual(input_label({"source": "rate.cfg", "source_line": 1}), "read from rate.cfg line 1")
        self.assertEqual(input_label({"source": "rate.cfg", "source_line": None}), "read from rate.cfg")
        self.assertEqual(input_label({"source": "data/bad.csv", "a_source": "data/ok.csv", "source_line": 4}),
                         "read from data/ok.csv (A) vs data/bad.csv (B), line 4")
        self.assertEqual(input_label({"source": None, "source_line": 3}), "input data (line 3)")
        self.assertEqual(input_label({"source": "<stdin>", "source_line": 2}), "read from standard input line 2")

    def test_typetag_tables(self):
        self.assertIn("TextIOWrapper", sources.FILE_TYPETAGS)
        self.assertEqual(sources.CSV_TYPETAGS, {"reader", "DictReader"})


if __name__ == "__main__":
    unittest.main()
