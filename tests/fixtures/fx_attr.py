# fx_attr.py -- VALUE divergence through an attribute mutation.
#
# Usage: python fx_attr.py TTL
#   Run A: TTL = 30      Run B: TTL = 45
#
# Expected:
#   VALUE on `entry` (its fingerprint changes) at line 28 in main()
#   (the mutation happens in touch() at line 22: entry.expires = ...)
#   chain contains path `entry.expires` (written at line 22)
#     <- ttl (param of touch) <- ttl at line 26 <- ENV sys.argv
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
