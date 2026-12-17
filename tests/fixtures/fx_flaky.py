# fx_flaky.py -- flaky-mode fixture: fails iff FORKPOINT_RUN_INDEX == "3".
#
# Usage: python fx_flaky.py        (forkpoint flaky -n 5 -- python fx_flaky.py)
#   run indexes are 1-based: runs 1, 2, 4, 5, ... pass (exit 0); run 3 fails (exit 1)
#
# Expected:
#   pass/fail pair found within 5 runs; A passes, B fails
#   CONTROL at line 17 (`if run == "3":`), B -> line 18
#   origin: ENV (os.environ) at line 16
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
