# fx_recursion.py -- aligned recursion; memo on vs off.
#
# Usage: python fx_recursion.py MODE
#   Run A: MODE = memo (fib(8) with a memo dict: 15 calls)   Run B: MODE = plain (67 calls)
#
# Expected: recursion trees aligned by call site (line 21);
#   fork = first CONTROL in time: line 22 in the deepest frame fib(1):
#     A -> line 23 (memo[n] = result), B -> line 24 (return result);
#   CONTROL at line 16 where A's memo hits (line 17) and B recurses;
#   10 EXTRA_CALL subtrees (the 2 recursive calls of each of B's fib(6..2) that A
#   answered from the memo) = 67 - 15 = 52 extra fib calls; output identical ("fib 21").
import sys


def fib(n, memo):
    if memo is not None and n in memo:  # @MEMO_IF
        return memo[n]  # @HIT
    if n < 2:
        result = n
    else:
        result = fib(n - 1, memo) + fib(n - 2, memo)  # @REC
    if memo is not None:  # @MEMO_STORE
        memo[n] = result  # @STORE
    return result  # @RET


def main():
    memo = {} if sys.argv[1] == "memo" else None
    print("fib", fib(8, memo))


main()
