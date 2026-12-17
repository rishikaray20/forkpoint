# forkpoint examples

Four small programs with a real-world bug each. `forkpoint demo` runs all of
them end to end (`forkpoint demo flaky|race|invoice|git` runs one).

| example | mode | the bug | origin forkpoint finds |
|---|---|---|---|
| [`dedupe/`](dedupe/) | `flaky` | a tie broken by "the first spelling seen" in a set | SET_ORDER: set iteration order |
| [`race_cache/`](race_cache/) | `flaky` | a price cache TTL that expires between quote and charge | TIME: `time.time()` |
| [`invoice/`](invoice/) | `run` | `'EU '` with a trailing space in one CSV row | INPUT: `data/bad.csv` line 4 |
| [`regression/`](regression/) | `git` | `range(0, n)` → `range(1, n)`, plus a 4-line shift | CODE: the edited `for` line |

Each directory has a README with the exact command and what the report says.
