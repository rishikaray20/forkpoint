# fx_reconverge.py -- branch differs, then both runs continue identically.
#
# Usage: python fx_reconverge.py MODE
#   Run A: MODE = fast      Run B: MODE = slow
#
# Expected:
#   exactly 1 region: CONTROL fork at line 17 in pick()
#     A -> line 18, B -> line 20; rejoin at line 21
#   (the argv read at line 25 is a VALUE outside any region: the root)
#   after the rejoin the runs are identical: the loop at line 28 runs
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
