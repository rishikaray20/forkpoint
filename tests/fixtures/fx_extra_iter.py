# fx_extra_iter.py -- EXTRA_ITERATION at the END of a loop.
#
# Usage: python fx_extra_iter.py LIMIT
#   Run A: LIMIT = 4      Run B: LIMIT = 5
#
# Expected:
#   fork: EXTRA_ITERATION in B, loop header line 19 (`for i in range(limit):`),
#         iteration 5 (1-based), header value i=4
#   iterations 1..4 matched; no CONTROL divergence
#   VALUE: limit at line 17, total after the loop, output
#   origin: ENV (sys.argv) at line 17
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
