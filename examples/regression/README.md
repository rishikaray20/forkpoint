# regression: a test that passed yesterday

`make_repo.py` builds a small git repository with two commits of a billing
module (`totals.py`) and its tests:

1. *Add invoice totals*: tests pass.
2. *Skip header row in subtotal*: adds a docstring (every line below it moves
   down by four) and changes `range(0, len(amounts))` to
   `range(1, len(amounts))`. The first amount is now dropped and two tests
   fail.

```
python make_repo.py /tmp/billing        # prints the repository path
cd /tmp/billing
forkpoint git HEAD~1 HEAD -- python -m unittest test_totals
```

forkpoint checks out both commits in temporary worktrees, runs the tests in
each, maps lines across the two versions of `totals.py` and reports:

```
totals.py:6  in subtotal()  · loop @6, iteration 1
EXTRA ITERATION  A runs iteration 1 (i=0)  (B does not)
⟶ ORIGIN: line changed, A: `for i in range(0, len(amounts)):` → B: `for i in range(1, len(amounts)):`
```

The four-line shift above the loop causes no spurious divergences; the edited
`for` line still pairs with its old version. The commits have fixed authors
and dates, so the repository (and its shas) is the same on every machine.
`forkpoint demo git` does all of this in a temporary directory.
