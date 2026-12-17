# fx_exception.py -- EXCEPTION + EXIT divergence.
#
# Usage: python fx_exception.py DENOM
#   Run A: DENOM = 2 ("result 5.0", exit 0)   Run B: DENOM = 0 (uncaught ZeroDivisionError, exit 1)
#
# Expected (dedupe rule, align/classify.py): ONE EXCEPTION, the fork: ZeroDivisionError
#   in B at line 15 in compute(), escaped, detail.frames 3; no CONTROL/VALUE for what it skipped.
#   counts: VALUE 2 (d at line 20; compute's args, downstream), EXCEPTION 1,
#   OUTPUT 2 (stdout; stderr traceback), EXIT 1 (exit 0 vs 1); 1 region (opened by the EXCEPTION)
#   chain: denom (param of compute) <- d at line 20 <- ENV sys.argv
import sys


def compute(num, denom):
    value = num / denom  # @DIV
    return value


def main():
    d = int(sys.argv[1])  # @ARGV
    r = compute(10, d)
    print("result", r)


main()
