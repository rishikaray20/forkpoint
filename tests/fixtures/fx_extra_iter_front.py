# fx_extra_iter_front.py -- EXTRA_ITERATION at the FRONT of a loop.
#
# Usage: python fx_extra_iter_front.py START
#   Run A: START = 1  (range(1, 5): i = 1, 2, 3, 4)
#   Run B: START = 0  (range(0, 5): i = 0, 1, 2, 3, 4)
#
# Expected (value-aware iteration pairing):
#   EXTRA_ITERATION in B, loop header line 18, iteration index 1 (i=0);
#   B iterations 2..5 (i=1..4) matched with A iterations 1..4 (i=1..4).
#   origin: ENV (sys.argv) at line 16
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
