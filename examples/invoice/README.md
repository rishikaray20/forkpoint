# invoice: one bad byte in a CSV export

`invoice.py` bills a month of shipments from a warehouse export. Two exports
that look identical give different totals:

```
$ python invoice.py data/ok.csv  | tail -1
total due                            1054.83
$ python invoice.py data/bad.csv | tail -1
total due                            1077.26
```

```
forkpoint run "python invoice.py data/ok.csv" "python invoice.py data/bad.csv"
```

The fork is the region lookup in `rates.shipping_cost()`; B falls through to
the hand-quoted international freight rate:

```
rates.py:34  in shipping_cost()
CONTROL  A → line 35 (then)    B → line 37 (else)
because  `region in SHIPPING_FLAT` was  True (A)  vs  False (B)
  region  'EU'  vs  'EU␠'
...
⟶ ORIGIN: read from data/ok.csv (A) vs data/bad.csv (B), line 4
```

Line 4 of `data/bad.csv` says `EU ` with a trailing space. forkpoint marks
leading and trailing whitespace inside values with `␠`. Fix: strip the
fields when reading the export (and fail loudly on unknown regions).
