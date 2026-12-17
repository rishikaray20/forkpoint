# fx_hashorder.py -- divergence caused by set iteration order.
#
# Usage: python fx_hashorder.py      (no arguments)
#   Run A / Run B: same command, different PYTHONHASHSEED values
#   (the test searches seeds 0..200 for a pair whose output differs).
#
# Expected:
#   VALUE divergence on `first` at line 13 (`first = next(iter(names))`)
#   names (a set) is EQUAL in both runs (same contents => same fingerprint)
#   origin: SET_ORDER at line 13
#   output differs at stdout line 1, col 8
names = {"alpha", "bravo", "charlie", "delta", "echo"}  # @SET
first = next(iter(names))  # @PICK
print("first:", first)
