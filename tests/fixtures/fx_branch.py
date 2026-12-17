# fx_branch.py -- CONTROL divergence fixture.
#
# Usage: python fx_branch.py N
#   Run A: N = 5      Run B: N = 15
#
# Expected (forkpoint run "python fx_branch.py 5" "python fx_branch.py 15"):
#   fork: CONTROL in classify() at line 20 (`if x > 10:`)
#         A (5)  -> line 23 (else branch: label = "small")
#         B (15) -> line 21 (then branch: label = "big")
#   rejoin: line 24 (`return label`) in classify()
#   VALUE divergences: x at line 28 (main), label, output text
#   root / origin: ENV (sys.argv) at line 28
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
