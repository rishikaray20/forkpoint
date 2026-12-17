# dedupe: a nightly job that fails on some nights

`run_report.py` merges duplicate customers from a hand-typed CRM export
(`companies.txt`) and checks that every merged customer has an account in
billing (`billing_customers.txt`). Same code, same files, and yet it fails on
some nights:

```
$ python run_report.py; echo $?
...
ERROR: no billing account for customer 'Acme Corp'
1
```

Hunt it down:

```
forkpoint flaky -n 30 -- python run_report.py
```

forkpoint reruns the job with a different `PYTHONHASHSEED` each time, stops
at the first pass/fail pair and diffs those two runs. The fork is the
`if missing:` in `main()`; the causal chain walks back through
`unbilled()`, `merge_customers()` and `pick_canonical()` to

```
⟶ ORIGIN: set iteration order (string hash randomization)  (dedupe.py:65)
```

`pick_canonical()` breaks a tie between `'ACME Corp'` and `'Acme Corp'` (both
nine characters) by taking "the first one seen" from a **set**, whose order
depends on string hashing. Fix: break ties deterministically, e.g.
`min(tied)` or keep the spellings in a list in file order.

Reproduce a failing run exactly with the seed from the report:
`PYTHONHASHSEED=2374 python run_report.py`.
