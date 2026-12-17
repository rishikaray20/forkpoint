# race_cache: charged a different amount than quoted

`race_cache.py` quotes a cart, waits for the customer to click "Pay", then
charges the cart. Prices go through a TTL cache (`CACHE_TTL = 0.5` s) so the
charge matches the quote. Usually it does. When the confirmation takes a bit
longer than the TTL, the cache entry has expired, the charge step fetches a
fresh (re-priced) price and the customer pays more:

```
quoted     287.00
charged    295.60
ERROR: charged 295.60 but quoted 287.00
```

```
forkpoint flaky -n 30 -- python race_cache.py
```

The fork is the TTL check in `cached_price()`:

```
CONTROL  A → line 47 (then)    B → line 48 (past the block)
because  `now - fetched_at < CACHE_TTL` was  True (A)  vs  False (B)
⟶ ORIGIN: wall-clock / timer value (time.time())  (race_cache.py:42)
```

Fix: pin the quoted price to the order instead of re-reading it, or at least
use `time.monotonic()` and a grace period.

**Why the demo is deterministic.** A real slow payment page is random. To make
`forkpoint demo race` find its pair on every machine, the example reads
`FORKPOINT_RUN_INDEX` (set by forkpoint for every recorded run, 1-based) and
treats every second run as a slow one. Outside forkpoint, about 30% of runs
are slow (`random.random() < 0.3`), which is the flaky behaviour you would
see in CI.
