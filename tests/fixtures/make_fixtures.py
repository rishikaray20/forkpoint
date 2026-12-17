"""Generator for tests/fixtures/fx_*.py (source of truth for the fixtures).

Edit a fixture HERE, then run:  python tests/fixtures/make_fixtures.py
Code lines tagged '# @NAME' get their line number substituted for '<NAME>'
in the fixture's header comment, so documented line numbers never drift.
(cfg_a/rate.cfg and cfg_b/rate.cfg are data files maintained by hand.)
"""
import os
import re
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))

FIX = {}

FIX["fx_branch.py"] = '''\
# fx_branch.py -- CONTROL divergence fixture.
#
# Usage: python fx_branch.py N
#   Run A: N = 5      Run B: N = 15
#
# Expected (forkpoint run "python fx_branch.py 5" "python fx_branch.py 15"):
#   fork: CONTROL in classify() at line <IF> (`if x > 10:`)
#         A (5)  -> line <ELSE_BODY> (else branch: label = "small")
#         B (15) -> line <IF_BODY> (then branch: label = "big")
#   rejoin: line <REJOIN> (`return label`) in classify()
#   VALUE divergences: x at line <ARGV> (main), label, output text
#   root / origin: ENV (sys.argv) at line <ARGV>
#   output: "5 is small" vs "15 is big" (stdout line 1, col 1)
# NOTE: SPEC 8.2 says "A->L+1, B->L+3" but with A=5 the condition is False,
# so A takes the else branch (L+3) and B the then branch (L+1).
import sys


def classify(x):
    if x > 10:  # @IF
        label = "big"  # @IF_BODY
    else:
        label = "small"  # @ELSE_BODY
    return label  # @REJOIN


def main():
    x = int(sys.argv[1])  # @ARGV
    label = classify(x)
    print(f"{x} is {label}")


main()
'''

FIX["fx_extra_iter.py"] = '''\
# fx_extra_iter.py -- EXTRA_ITERATION at the END of a loop.
#
# Usage: python fx_extra_iter.py LIMIT
#   Run A: LIMIT = 4      Run B: LIMIT = 5
#
# Expected:
#   fork: EXTRA_ITERATION in B, loop header line <HDR> (`for i in range(limit):`),
#         iteration 5 (1-based), header value i=4
#   iterations 1..4 matched; no CONTROL divergence
#   VALUE: limit at line <ARGV>, total after the loop, output
#   origin: ENV (sys.argv) at line <ARGV>
#   output: "total 6" vs "total 10"
import sys


def main():
    limit = int(sys.argv[1])  # @ARGV
    total = 0
    for i in range(limit):  # @HDR
        sq = i
        total += sq
    print("total", total)


main()
'''

FIX["fx_extra_iter_front.py"] = '''\
# fx_extra_iter_front.py -- EXTRA_ITERATION at the FRONT of a loop.
#
# Usage: python fx_extra_iter_front.py START
#   Run A: START = 1  (range(1, 5): i = 1, 2, 3, 4)
#   Run B: START = 0  (range(0, 5): i = 0, 1, 2, 3, 4)
#
# Expected (value-aware iteration pairing):
#   EXTRA_ITERATION in B, loop header line <HDR>, iteration index 1 (i=0);
#   B iterations 2..5 (i=1..4) matched with A iterations 1..4 (i=1..4).
#   origin: ENV (sys.argv) at line <ARGV>
#   output: identical ("sum 10") -- only the extra iteration differs.
import sys


def main():
    start = int(sys.argv[1])  # @ARGV
    acc = 0
    for i in range(start, 5):  # @HDR
        acc = acc + i
        note = i * 2
    print("sum", acc)


main()
'''

FIX["fx_exception.py"] = '''\
# fx_exception.py -- EXCEPTION + EXIT divergence.
#
# Usage: python fx_exception.py DENOM
#   Run A: DENOM = 2 ("result 5.0", exit 0)   Run B: DENOM = 0 (uncaught ZeroDivisionError, exit 1)
#
# Expected (dedupe rule, align/classify.py): ONE EXCEPTION, the fork: ZeroDivisionError
#   in B at line <DIV> in compute(), escaped, detail.frames 3; no CONTROL/VALUE for what it skipped.
#   counts: VALUE 2 (d at line <ARGV>; compute's args, downstream), EXCEPTION 1,
#   OUTPUT 2 (stdout; stderr traceback), EXIT 1 (exit 0 vs 1); 1 region (opened by the EXCEPTION)
#   chain: denom (param of compute) <- d at line <ARGV> <- ENV sys.argv
import sys


def compute(num, denom):
    value = num / denom  # @DIV
    return value


def main():
    d = int(sys.argv[1])  # @ARGV
    r = compute(10, d)
    print("result", r)


main()
'''

FIX["fx_extra_call.py"] = '''\
# fx_extra_call.py -- EXTRA_CALL then rejoin.
#
# Usage: python fx_extra_call.py FLAG
#   Run A: FLAG = off      Run B: FLAG = on
#
# Expected:
#   CONTROL at line <IF> in process() (`if warn:`), B enters the body
#   EXTRA_CALL in B: log_warning() called from process() line <CALL>
#   rejoin at line <REJOIN> (`return n * 2`)
#   origin: ENV (sys.argv) at line <ARGV>
#   output: B additionally prints "warning: 3" on stderr; stdout identical
import sys


def log_warning(n):
    msg = f"warning: {n}"
    print(msg, file=sys.stderr)


def process(n, warn):
    if warn:  # @IF
        log_warning(n)  # @CALL
    return n * 2  # @REJOIN


def main():
    warn = sys.argv[1] == "on"  # @ARGV
    out = process(3, warn)
    print("out", out)


main()
'''

FIX["fx_value.py"] = '''\
# fx_value.py -- pure VALUE divergence reaching output; input from a file.
#
# Usage: python fx_value.py VARIANT        (VARIANT = a | b)
#   Run A: VARIANT = a  -> reads tests/fixtures/cfg_a/rate.cfg (rate=0.20)
#   Run B: VARIANT = b  -> reads tests/fixtures/cfg_b/rate.cfg (rate=0.25)
#   The variant only selects the working directory (os.chdir, line <CHDIR>);
#   the file is always opened as "rate.cfg", so the path, the file object and
#   its repr are EQUAL in both runs and only the file CONTENT differs.
#
# Expected:
#   no CONTROL divergence (same lines executed in both runs)
#   first VALUE divergence: `variant` at line <ARGV> (does not reach output by data flow)
#   VALUE `line` at line <READLINE> (`line = fh.readline()`), then rate (line <READ>),
#     load_rate's return value, rate/tax in main (lines <CALL>/<TAX>) -- downstream
#   fork = line <READLINE>: build_chains re-selects it from the output chain (classify: `variant`)
#   OUTPUT fork: stdout line 2, col 8 ("tax = 20.0" vs "tax = 25.0"), written at line <PRINT>
#   chain from the output: tax (line <TAX>) <- rate (line <CALL>, return of load_rate)
#          <- rate (line <READ>) <- line (line <READLINE>)
#          ORIGIN: INPUT rate.cfg line 1 (uses at line <READLINE> are equal: fh)
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load_rate(path):
    with open(path, encoding="utf-8") as fh:  # @OPEN
        line = fh.readline()  # @READLINE
    rate = float(line.split("=")[1])  # @READ
    return rate


def main():
    variant = sys.argv[1]  # @ARGV
    os.chdir(os.path.join(HERE, "cfg_" + variant))  # @CHDIR
    price = 100.0
    rate = load_rate("rate.cfg")  # @CALL
    tax = round(price * rate, 2)  # @TAX
    print("price =", price)
    print("tax =", tax)  # @PRINT


main()
'''

FIX["fx_hashorder.py"] = '''\
# fx_hashorder.py -- divergence caused by set iteration order.
#
# Usage: python fx_hashorder.py      (no arguments)
#   Run A / Run B: same command, different PYTHONHASHSEED values
#   (the test searches seeds 0..200 for a pair whose output differs).
#
# Expected:
#   VALUE divergence on `first` at line <PICK> (`first = next(iter(names))`)
#   names (a set) is EQUAL in both runs (same contents => same fingerprint)
#   origin: SET_ORDER at line <PICK>
#   output differs at stdout line 1, col 8
names = {"alpha", "bravo", "charlie", "delta", "echo"}  # @SET
first = next(iter(names))  # @PICK
print("first:", first)
'''

FIX["fx_recursion.py"] = '''\
# fx_recursion.py -- aligned recursion; memo on vs off.
#
# Usage: python fx_recursion.py MODE
#   Run A: MODE = memo (fib(8) with a memo dict: 15 calls)   Run B: MODE = plain (67 calls)
#
# Expected: recursion trees aligned by call site (line <REC>);
#   fork = first CONTROL in time: line <MEMO_STORE> in the deepest frame fib(1):
#     A -> line <STORE> (memo[n] = result), B -> line <RET> (return result);
#   CONTROL at line <MEMO_IF> where A's memo hits (line <HIT>) and B recurses;
#   10 EXTRA_CALL subtrees (the 2 recursive calls of each of B's fib(6..2) that A
#   answered from the memo) = 67 - 15 = 52 extra fib calls; output identical ("fib 21").
import sys


def fib(n, memo):
    if memo is not None and n in memo:  # @MEMO_IF
        return memo[n]  # @HIT
    if n < 2:
        result = n
    else:
        result = fib(n - 1, memo) + fib(n - 2, memo)  # @REC
    if memo is not None:  # @MEMO_STORE
        memo[n] = result  # @STORE
    return result  # @RET


def main():
    memo = {} if sys.argv[1] == "memo" else None
    print("fib", fib(8, memo))


main()
'''

FIX["fx_generator.py"] = '''\
# fx_generator.py -- generator frames across yield/resume.
#
# Usage: python fx_generator.py N
#   Run A: N = 3 (yields 0, 1, 2)     Run B: N = 4 (yields 0, 1, 2, 3)
#
# Expected (stream order = call-tree order; the fork is chosen by time key):
#   the generator frame keeps one fid across all resumes (Y/Z events);
#   fork: EXTRA_ITERATION in B in numbers(), loop line <GEN_LOOP>, iteration 4 (i=3);
#   also EXTRA_ITERATION in B at the consumer loop line <LOOP> (iteration 4, v=3)
#   origin: ENV (sys.argv) at line <ARGV>
#   output: "count 3 sum 3" vs "count 4 sum 6"
import sys


def numbers(n):
    for i in range(n):  # @GEN_LOOP
        yield i  # @YIELD


def main():
    n = int(sys.argv[1])  # @ARGV
    count = 0
    total = 0
    for v in numbers(n):  # @LOOP
        count += 1
        total += v
    print("count", count, "sum", total)


main()
'''

FIX["fx_noise.py"] = '''\
# fx_noise.py -- identical logic, run-to-run noise only.
#
# Usage: python fx_noise.py        (same command for A and B)
#
# Prints object() reprs (memory addresses), id() values ("id=<n>") and a
# fresh temp directory path. With default (built-in) masks forkpoint must
# report 0 divergences (exit 0); with --no-builtin-masks it reports > 0.
# Ids are only kept inside strings containing "id=", never as bare ints.
import os
import tempfile


class Token:
    pass


def main():
    tok = Token()
    obj = object()
    text = f"token {tok!r} obj {obj!r} id={id(obj)}"  # @TEXT
    tmp = tempfile.mkdtemp(prefix="fp-noise-")  # @TMP
    print(text)
    print("tmp", tmp)
    os.rmdir(tmp)


main()
'''

FIX["fx_reconverge.py"] = '''\
# fx_reconverge.py -- branch differs, then both runs continue identically.
#
# Usage: python fx_reconverge.py MODE
#   Run A: MODE = fast      Run B: MODE = slow
#
# Expected:
#   exactly 1 region: CONTROL fork at line <IF> in pick()
#     A -> line <THEN>, B -> line <ELSE>; rejoin at line <REJOIN>
#   (the argv read at line <ARGV> is a VALUE outside any region: the root)
#   after the rejoin the runs are identical: the loop at line <LOOP> runs
#   5 identical iterations (the steps after the rejoin are all equal)
#   output identical ("acc 10")
import sys


def pick(mode):
    if mode == "fast":  # @IF
        speed = 2  # @THEN
    else:
        speed = 2  # @ELSE
    return 1  # @REJOIN


def main():
    mode = sys.argv[1]  # @ARGV
    step = pick(mode)
    acc = 0
    for i in range(5):  # @LOOP
        acc += i * step
    print("acc", acc)


main()
'''

FIX["fx_attr.py"] = '''\
# fx_attr.py -- VALUE divergence through an attribute mutation.
#
# Usage: python fx_attr.py TTL
#   Run A: TTL = 30      Run B: TTL = 45
#
# Expected:
#   VALUE on `entry` (its fingerprint changes) at line <TOUCH_CALL> in main()
#   (the mutation happens in touch() at line <MUTATE>: entry.expires = ...)
#   chain contains path `entry.expires` (written at line <MUTATE>)
#     <- ttl (param of touch) <- ttl at line <ARGV> <- ENV sys.argv
#   output: "expires 1030.0" vs "expires 1045.0"
import sys


class Entry:
    def __init__(self, key):
        self.key = key
        self.expires = 1000.0


def touch(entry, ttl):
    entry.expires = entry.expires + ttl  # @MUTATE


def main():
    ttl = float(sys.argv[1])  # @ARGV
    entry = Entry("a")
    touch(entry, ttl)  # @TOUCH_CALL
    print("expires", entry.expires)


main()
'''

FIX["fx_flaky.py"] = '''\
# fx_flaky.py -- flaky-mode fixture: fails iff FORKPOINT_RUN_INDEX == "3".
#
# Usage: python fx_flaky.py        (forkpoint flaky -n 5 -- python fx_flaky.py)
#   run indexes are 1-based: runs 1, 2, 4, 5, ... pass (exit 0); run 3 fails (exit 1)
#
# Expected:
#   pass/fail pair found within 5 runs; A passes, B fails
#   CONTROL at line <IF> (`if run == "3":`), B -> line <FAIL>
#   origin: ENV (os.environ) at line <ENV>
#   EXIT divergence: 0 vs 1
import os
import sys


def main():
    run = os.environ.get("FORKPOINT_RUN_INDEX", "0")  # @ENV
    if run == "3":  # @IF
        print("FAIL on run", run)  # @FAIL
        sys.exit(1)
    print("ok")


main()
'''

for name, text in FIX.items():
    lines = text.split("\n")
    tags = {}
    for i, l in enumerate(lines, 1):
        m = re.search(r"# @([A-Z_]+)\s*$", l)
        if m:
            tags[m.group(1)] = i
    def sub(m):
        k = m.group(1)
        if k not in tags:
            raise SystemExit(f"{name}: unknown tag {k}")
        return str(tags[k])
    out = re.sub(r"<([A-Z_]+)>", sub, text)
    with open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(out)
    print(name, tags)
