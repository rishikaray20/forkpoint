# fx_extra_call.py -- EXTRA_CALL then rejoin.
#
# Usage: python fx_extra_call.py FLAG
#   Run A: FLAG = off      Run B: FLAG = on
#
# Expected:
#   CONTROL at line 21 in process() (`if warn:`), B enters the body
#   EXTRA_CALL in B: log_warning() called from process() line 22
#   rejoin at line 23 (`return n * 2`)
#   origin: ENV (sys.argv) at line 27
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
