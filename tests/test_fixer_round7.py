"""Regressions of the seventh fixer round: causal-walk and alignment findings.

Each program is recorded for real (``pair`` records ``python <cmd>`` twice
in a temp dir and analyzes the two traces):

* 0  an object passed through methods that mutate ``self`` without touching
     the differing field (``Inventory.apply`` -> ``receive`` / ``reserve``;
     a stack VM whose handlers mutate ``self.stack``) is followed to the
     write of that field, so the chain ends at the input file, not at the
     first method call that mutated ``self``;
* 1  git mode: a dataclass field default changed in the class body
     (``capacity: int = 3`` -> ``2``) ends at CODE on that line;
* 3  generator pipelines (a generator expression, ``groupby``-like
     sessions) are followed through their ``yield``s to the input file;
* 5  a ``while`` loop whose branch differs in one iteration is a CONTROL at
     the branch (the VM's ``JZ``), not EXTRA ITERATION;
* 9  a ``uuid4()`` field of a dataclass that never reaches the output is
     not blamed for an elapsed-time difference: the chain ends at the
     ``time.time`` field default; with the fields masked the fork is the
     output difference itself;
* 10 two ``sys.argv`` reads in one statement: the differing index is named;
* 13 ``Path(p).read_text()`` ends at the file read, not at ``sys.argv``.
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

from forkpoint.config import Options
from tests.support import TempDirMixin
from tests.test_analysis_fixes import fork, okind, origin, pair, write
from tests.test_gitmode import cli_run, git_env, sh

HAVE_GIT = shutil.which("git") is not None

# ---------------------------------------------------------------- programs
INVENTORY = '''
import csv
import sys


class Inventory:
    def __init__(self):
        self.stock = {}
        self.reserved = {}
        self.log = []

    def receive(self, sku, qty):
        self.stock[sku] = self.stock.get(sku, 0) + qty
        self.log.append(("recv", sku, qty))

    def reserve(self, sku, qty):
        avail = self.stock.get(sku, 0) - self.reserved.get(sku, 0)
        if qty > avail:
            self.log.append(("short", sku, qty - avail))
            return False
        self.reserved[sku] = self.reserved.get(sku, 0) + qty
        return True

    def ship(self, sku, qty):
        self.reserved[sku] -= qty
        self.stock[sku] -= qty
        self.log.append(("ship", sku, qty))

    def apply(self, row):
        kind, sku, qty = row["kind"], row["sku"], int(row["qty"])
        if kind == "receive":
            self.receive(sku, qty)
        elif kind == "order":
            if self.reserve(sku, qty):
                self.ship(sku, qty)


def main(path):
    inv = Inventory()
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            inv.apply(row)
    shorts = [e for e in inv.log if e[0] == "short"]
    for sku in sorted(inv.stock):
        print(f"{sku}: {inv.stock[sku]}")
    if shorts:
        print("SHORTAGES:", shorts)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
'''
EVENTS = ("kind,sku,qty\nreceive,A1,50\nreceive,B2,50\nreceive,C3,{c3}\norder,A1,6\norder,B2,7\n"
          "order,C3,8\norder,A1,5\norder,C3,4\norder,B2,3\n")

VM_HEAD = '''
"""A tiny stack VM: assembles a text program and runs it."""
import sys
from dataclasses import dataclass, field


@dataclass
class Instr:
    op: str
    arg: object = None
    lineno: int = 0


class VMError(Exception):
    pass


def parse_arg(tok):
    if tok is None:
        return None
    try:
        return int(tok)
    except ValueError:
        return tok


def assemble(text):
    prog, labels = [], {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if line.endswith(":"):
            labels[line[:-1]] = len(prog)
            continue
        parts = line.split(None, 1)
        op = parts[0].upper()
        arg = parse_arg(parts[1].strip() if len(parts) > 1 else None)
        prog.append(Instr(op, arg, lineno))
    for ins in prog:
        if ins.op in ("JMP", "JZ") and isinstance(ins.arg, str):
            ins.arg = labels[ins.arg]
    return prog


@dataclass
class Machine:
    prog: list
    stack: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    pc: int = 0
    out: list = field(default_factory=list)

    def pop(self):
        if not self.stack:
            raise VMError(f"stack underflow at pc={self.pc}")
        return self.stack.pop()

    def op_PUSH(self, arg):
        self.stack.append(arg)

    def op_LOAD(self, arg):
        self.stack.append(self.env[arg])

    def op_STORE(self, arg):
        self.env[arg] = self.pop()

    def op_SUB(self, arg):
        b, a = self.pop(), self.pop()
        self.stack.append(a - b)

    def op_MUL(self, arg):
        b, a = self.pop(), self.pop()
        self.stack.append(a * b)

    def op_LT(self, arg):
        b, a = self.pop(), self.pop()
        self.stack.append(1 if a < b else 0)

    def op_JMP(self, arg):
        self.pc = arg

    def op_JZ(self, arg):
        if self.pop() == 0:
            self.pc = arg

    def op_PRINT(self, arg):
        self.out.append(str(self.pop()))

    def op_HALT(self, arg):
        self.pc = len(self.prog)
'''
RUN_DISPATCH = '''
    def run(self, max_steps=10000):
        steps = 0
        while self.pc < len(self.prog):
            ins = self.prog[self.pc]
            self.pc += 1
            handler = getattr(self, "op_" + ins.op, None)
            if handler is None:
                raise VMError(f"unknown op {ins.op} at line {ins.lineno}")
            handler(ins.arg)
            steps += 1
            if steps > max_steps:
                raise VMError("step limit")
        return steps
'''
RUN_INLINE = '''
    def run(self, max_steps=10000):
        steps = 0
        while self.pc < len(self.prog):
            ins = self.prog[self.pc]
            self.pc += 1
            op, arg = ins.op, ins.arg
            if op == "PUSH":
                self.stack.append(arg)
            elif op == "LOAD":
                self.stack.append(self.env[arg])
            elif op == "STORE":
                self.env[arg] = self.pop()
            elif op in ("SUB", "MUL", "LT"):
                b, a = self.pop(), self.pop()
                if op == "SUB":
                    self.stack.append(a - b)
                elif op == "MUL":
                    self.stack.append(a * b)
                else:
                    self.stack.append(1 if a < b else 0)
            elif op == "JMP":
                self.pc = arg
            elif op == "JZ":
                if self.pop() == 0:  # the branch
                    self.pc = arg
            elif op == "PRINT":
                self.out.append(str(self.pop()))
            elif op == "HALT":
                self.pc = len(self.prog)
            else:
                raise VMError(f"unknown op {op} at line {ins.lineno}")
            steps += 1
            if steps > max_steps:
                raise VMError("step limit")
        return steps
'''
VM_TAIL = '''

def main(path):
    with open(path) as f:
        prog = assemble(f.read())
    m = Machine(prog)
    steps = m.run()
    for line in m.out:
        print(line)
    print(f"halted after {steps} steps, stack depth {len(m.stack)}")
    return 0 if not m.stack else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
'''
FACT = '''; factorial of N, printing each partial product
    PUSH 5
    STORE n
    PUSH 1
    STORE acc
loop:
    LOAD n
    PUSH {one}
    LT          ; n < 1 ?
    JZ body
    JMP done
body:
    LOAD acc
    LOAD n
    MUL
    STORE acc
    LOAD acc
    PRINT
    LOAD n
    PUSH 1
    SUB
    STORE n
    JMP loop
done:
    LOAD acc
    PRINT
    HALT
'''

ETL = '''
"""Log ETL: parse -> filter -> group by user -> summarize; generator pipeline."""
import json
import sys


def read_lines(path):
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if line:
                yield n, line


def parse(lines):
    for n, line in lines:
        rec = json.loads(line)
        rec["_line"] = n
        yield rec


def only(kind, recs):
    return (r for r in recs if r.get("event") == kind)


def sessions(recs):
    cur, grp = None, []
    for r in recs:
        if grp and r["user"] != cur:
            yield cur, len(grp), sum(x.get("ms", 0) for x in grp)
            grp = []
        cur = r["user"]
        grp.append(r)
    if grp:
        yield cur, len(grp), sum(x.get("ms", 0) for x in grp)


def main(path):
    out = {}
    for user, n, ms in sessions(only("click", parse(read_lines(path)))):
        if user in out:
            print(f"WARNING: user {user} appears in two groups (input not sorted?)")
        out[user] = (n, ms)
    for user, (n, ms) in sorted(out.items()):
        print(f"{user:8} clicks={n:3} time={ms/1000:.1f}s")
    return 0 if len(out) == 3 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
'''
LOG = [{"user": u, "event": e, "ms": ms} for u in ("ana", "bo", "cy")
       for e, ms in (("view", 100), ("click", 200), ("click", 300), ("view", 400))]

BATCH = r'''
import io
import json
import sys
import time
import uuid
from dataclasses import dataclass, field


@dataclass
class Batch:
    source: str
    batch_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: float = field(default_factory=time.time)
    rows: int = 0


def load(path):
    with open(path, encoding="utf-8") as fp:
        return json.load(fp)


def totals(orders, batch):
    out = {}
    for o in orders:
        batch.rows += 1
        out[o["customer"]] = out.get(o["customer"], 0) + o["qty"] * o["price_cents"]
    return out


def render(t):
    buf = io.StringIO()
    for cust in sorted(t):
        buf.write(f"{cust},{t[cust] / 100:.2f}\n")
    return buf.getvalue()


def main():
    batch = Batch(sys.argv[1])
    t = totals(load(batch.source), batch)
    elapsed = time.time() - batch.started
    sys.stdout.write(render(t))
    sys.stderr.write(f"processed {batch.rows} rows in {elapsed!r}s\n")


if __name__ == "__main__":
    main()
'''
ORDERS = [{"customer": c, "qty": q, "price_cents": p}
          for c, q, p in (("globex", 5, 2500), ("initech", 5, 15000), ("acme", 5, 199), ("hooli", 3, 2500))]

ARGV2 = '''
import sys


def classify(name, threshold):
    labels = []
    for amount in (10.0, 49.5, 75.0):
        if amount >= threshold:
            labels.append("keep")
        else:
            labels.append("drop")
    return name + ":" + ",".join(labels)


if __name__ == "__main__":
    r = classify(sys.argv[2], float(sys.argv[1]))
    print(r)
'''

NOTIFY = '''
import json
import sys
from pathlib import Path

SEVERITY = {"info": 0, "warning": 1, "error": 2, "critical": 3}


class Rules:
    def __init__(self, cfg):
        self.min_page = SEVERITY[cfg["paging"]["min_severity"]]
        self.quiet = set(cfg["paging"].get("quiet_services", []))

    def should_page(self, alert):
        if alert["service"] in self.quiet:
            return False
        return SEVERITY[alert["severity"]] >= self.min_page


def load_rules(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    return Rules(cfg)


ALERTS = [
    {"service": "billing", "severity": "warning"},
    {"service": "search", "severity": "error"},
    {"service": "auth", "severity": "critical"},
]


def main():
    rules = load_rules(sys.argv[1])
    paged = [a for a in ALERTS if rules.should_page(a)]
    for a in paged:
        print("PAGE", a["service"])
    print(f"{len(paged)} of {len(ALERTS)} alerts paged")


if __name__ == "__main__":
    main()
'''


def line_of(src: str, text: str) -> int:
    for i, ln in enumerate(src.lstrip("\n").splitlines(), 1):
        if text in ln:
            return i
    raise AssertionError(text)


class CarriedMethodMutation(TempDirMixin, unittest.TestCase):
    """0: methods that mutate ``self`` but not the field that differs are
    stepped over, so the chain reaches the input."""

    def test_inventory_reaches_the_csv(self):
        write(self.tmp, {"ledger.py": INVENTORY, "events.csv": EVENTS.format(c3=50),
                         "events_bad.csv": EVENTS.format(c3=5)})
        rep = pair(self.tmp, ["ledger.py", "events.csv"], ["ledger.py", "events_bad.csv"])
        o = origin(rep)
        self.assertEqual(okind(rep), "INPUT", o)
        self.assertIn("events_bad.csv", o.label)
        self.assertIn("line 4", o.label)

    def test_vm_handlers_reach_the_program_file(self):
        write(self.tmp, {"vm.py": VM_HEAD + RUN_DISPATCH + VM_TAIL, "fact.asm": FACT.format(one=1),
                         "fact_bad.asm": FACT.format(one=2)})
        rep = pair(self.tmp, ["vm.py", "fact.asm"], ["vm.py", "fact_bad.asm"])
        o = origin(rep)
        self.assertEqual(okind(rep), "INPUT", o)
        self.assertIn("fact_bad.asm", o.label)


class WhileLoopBranch(TempDirMixin, unittest.TestCase):
    """5: the VM's JZ taken in one run only is a CONTROL at the branch."""

    def test_jz_is_control(self):
        src = VM_HEAD + RUN_INLINE + VM_TAIL
        write(self.tmp, {"vm2.py": src, "fact.asm": FACT.format(one=1), "fact_bad.asm": FACT.format(one=2)})
        rep = pair(self.tmp, ["vm2.py", "fact.asm"], ["vm2.py", "fact_bad.asm"])
        f = fork(rep)
        self.assertEqual(f.kind.value, "CONTROL", f)
        self.assertEqual(f.group, f"vm2.py:{line_of(src, '# the branch')}")
        self.assertEqual(okind(rep), "INPUT")
        self.assertIn("fact_bad.asm", origin(rep).label)


class GeneratorPipeline(TempDirMixin, unittest.TestCase):
    """3: a generator expression and a grouping generator are followed to
    the record that was read."""

    def test_sessions_reach_the_log(self):
        good = "\n".join(json.dumps(r) for r in LOG) + "\n"
        bad_rows = LOG[:9] + [{"user": "ana", "event": "click", "ms": 50}] + LOG[9:]
        bad = "\n".join(json.dumps(r) for r in bad_rows) + "\n"
        write(self.tmp, {"etl.py": ETL, "log.jsonl": good, "log_bad.jsonl": bad})
        rep = pair(self.tmp, ["etl.py", "log.jsonl"], ["etl.py", "log_bad.jsonl"])
        o = origin(rep)
        self.assertEqual(okind(rep), "INPUT", o)
        self.assertIn("log_bad.jsonl", o.label)


class FieldsNotOnThePath(TempDirMixin, unittest.TestCase):
    """9: only the field that is read (``batch.started``) is followed."""

    def setUp(self):
        super().setUp()
        write(self.tmp, {"etl.py": BATCH, "orders.json": json.dumps(ORDERS)})

    def test_elapsed_ends_at_the_clock_default(self):
        rep = pair(self.tmp, ["etl.py", "orders.json"], ["etl.py", "orders.json"])
        o = origin(rep)
        self.assertEqual(okind(rep), "TIME", o)
        self.assertEqual(o.line, line_of(BATCH, "started: float"))
        # the output difference (the elapsed time) is not blamed on the uuid field either
        for key, ch in rep.chains.items():
            if (key == "fork" or key.startswith("out:")) and ch.origin is not None:
                self.assertNotEqual(ch.origin.origin.value, "RANDOM", (key, ch.origin))

    def test_masked_fields_leave_the_output_as_the_fork(self):
        opts = Options(timeout=120, mask=["batch", "elapsed"])
        rep = pair(self.tmp, ["etl.py", "orders.json"], ["etl.py", "orders.json"], options=opts)
        f = fork(rep)
        self.assertIsNotNone(f)
        self.assertEqual(f.kind.value, "OUTPUT", f)
        self.assertNotEqual(okind(rep), "RANDOM")


class ArgvIndexes(TempDirMixin, unittest.TestCase):
    """10: ``classify(sys.argv[2], float(sys.argv[1]))`` names the index that differs."""

    def test_first_index_differs(self):
        write(self.tmp, {"v4.py": ARGV2})
        rep = pair(self.tmp, ["v4.py", "50", "x"], ["v4.py", "40", "x"])
        o = origin(rep)
        self.assertEqual(okind(rep), "ENV", o)
        self.assertEqual(o.detail.get("index"), 1, o)
        self.assertEqual(sorted(o.detail.get("indexes")), [1, 2])

    def test_second_index_differs(self):
        write(self.tmp, {"v4.py": ARGV2.replace("classify(sys.argv[2], float(sys.argv[1]))",
                                                "classify(sys.argv[1], float(sys.argv[2]))")})
        rep = pair(self.tmp, ["v4.py", "x", "50"], ["v4.py", "x", "40"])
        o = origin(rep)
        self.assertEqual(okind(rep), "ENV", o)
        self.assertEqual(o.detail.get("index"), 2, o)


class PathReadText(TempDirMixin, unittest.TestCase):
    """13: ``json.loads(Path(p).read_text())`` is the file read."""

    def test_read_text_is_input(self):
        cfg = {"paging": {"min_severity": "error", "quiet_services": ["batch"]}}
        cfg_b = {"paging": {"min_severity": "error", "quiet_services": ["batch", "search"]}}
        write(self.tmp, {"notify.py": NOTIFY, "prod.json": json.dumps(cfg), "staging.json": json.dumps(cfg_b)})
        rep = pair(self.tmp, ["notify.py", "prod.json"], ["notify.py", "staging.json"])
        o = origin(rep)
        self.assertEqual(okind(rep), "INPUT", o)
        self.assertIn("staging.json", o.label)


LRU_V = '''
from collections import OrderedDict
from dataclasses import dataclass, field


@dataclass
class CacheConfig:
    capacity: int = {cap}
    ttl_s: float = 60.0
    name: str = "default"


@dataclass
class LRU:
    cfg: CacheConfig = field(default_factory=CacheConfig)
    data: OrderedDict = field(default_factory=OrderedDict)
    evictions: int = 0

    def get(self, key, compute):
        if key in self.data:
            self.data.move_to_end(key)
            return self.data[key], True
        value = compute(key)
        self.data[key] = value
        if len(self.data) > self.cfg.capacity:
            self.data.popitem(last=False)
            self.evictions += 1
        return value, False
'''
LRU_APP = '''
import sys
from lru import LRU


def square(k):
    return k * k


def main():
    cache = LRU()
    hits = 0
    for k in [1, 2, 3, 1, 2, 3, 4, 1, 2]:
        _, hit = cache.get(k, square)
        hits += hit
    print(f"hits={hits} evictions={cache.evictions}")
    return 0 if hits >= 5 else 1


if __name__ == "__main__":
    sys.exit(main())
'''


@unittest.skipUnless(HAVE_GIT, "git is not installed")
class GitDataclassDefault(TempDirMixin, unittest.TestCase):
    """1: a changed dataclass field default ends at CODE on that line."""

    def test_field_default_is_code_origin(self):
        env = git_env(self.tmp)
        repo = self.tmp / "repo"
        repo.mkdir()
        sh(["init", "-q"], repo, env)
        sh(["config", "core.autocrlf", "false"], repo, env)
        (repo / "app.py").write_bytes(LRU_APP.lstrip("\n").encode())
        for cap in (3, 2):
            (repo / "lru.py").write_bytes(LRU_V.lstrip("\n").replace("{cap}", str(cap)).encode())
            sh(["add", "."], repo, env)
            sh(["commit", "-q", "-m", f"cap {cap}"], repo, env)
        out = self.tmp / "out"
        code, stdout, err = cli_run("git", "HEAD~1", "HEAD", "--no-open", "--width", "140", "--out", str(out),
                                    "--", sys.executable, "app.py", cwd=repo)
        self.assertEqual(code, 1, stdout + err)
        rep = json.loads((out / "report.fpdiff.json").read_text(encoding="utf-8"))
        root = rep["summary"]["root"] or {}
        self.assertEqual(root.get("origin"), "CODE", stdout)
        self.assertEqual(root.get("file"), "lru.py", root)
        self.assertIn("capacity: int = 2", root.get("label", ""))
        self.assertNotIn("unknown origin", stdout)


if __name__ == "__main__":
    unittest.main()
