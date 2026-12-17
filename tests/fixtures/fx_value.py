# fx_value.py -- pure VALUE divergence reaching output; input from a file.
#
# Usage: python fx_value.py VARIANT        (VARIANT = a | b)
#   Run A: VARIANT = a  -> reads tests/fixtures/cfg_a/rate.cfg (rate=0.20)
#   Run B: VARIANT = b  -> reads tests/fixtures/cfg_b/rate.cfg (rate=0.25)
#   The variant only selects the working directory (os.chdir, line 35);
#   the file is always opened as "rate.cfg", so the path, the file object and
#   its repr are EQUAL in both runs and only the file CONTENT differs.
#
# Expected:
#   no CONTROL divergence (same lines executed in both runs)
#   first VALUE divergence: `variant` at line 34 (does not reach output by data flow)
#   VALUE `line` at line 28 (`line = fh.readline()`), then rate (line 29),
#     load_rate's return value, rate/tax in main (lines 37/38) -- downstream
#   fork = line 28: build_chains re-selects it from the output chain (classify: `variant`)
#   OUTPUT fork: stdout line 2, col 8 ("tax = 20.0" vs "tax = 25.0"), written at line 40
#   chain from the output: tax (line 38) <- rate (line 37, return of load_rate)
#          <- rate (line 29) <- line (line 28)
#          ORIGIN: INPUT rate.cfg line 1 (uses at line 28 are equal: fh)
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
