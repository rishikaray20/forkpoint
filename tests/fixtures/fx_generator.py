# fx_generator.py -- generator frames across yield/resume.
#
# Usage: python fx_generator.py N
#   Run A: N = 3 (yields 0, 1, 2)     Run B: N = 4 (yields 0, 1, 2, 3)
#
# Expected (stream order = call-tree order; the fork is chosen by time key):
#   the generator frame keeps one fid across all resumes (Y/Z events);
#   fork: EXTRA_ITERATION in B in numbers(), loop line 16, iteration 4 (i=3);
#   also EXTRA_ITERATION in B at the consumer loop line 24 (iteration 4, v=3)
#   origin: ENV (sys.argv) at line 21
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
