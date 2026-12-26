# Sum-unwind parameter grid on recorded books

Which settings, and how much cash, give this strategy the highest APR?
The live run's values (minimum APR, cash reserve, share per event) were educated guesses. This
study replays the recorded Kalshi feed through the strategy's own trial code for 570
combinations at the live $100 pool, then sweeps the pool size for the best ones and the live
ones, and repeats the grid at the size where cash stops binding.

**Status (2026-12-26): the first run is in progress; results will be added here.** Nothing here
changes the live run.

## Data

- Tape: every order book update for all open markets, 2026-12-22 00:39 to 2026-12-26 UTC, from
  the market monitor VM, copied to `~/czquant-runs/kalshi-tape/raw` (98 files, 38 GB).
- Events, results and fees: Kalshi's public API, fetched 2026-12-26 (`catalog.py`).
- Gap survival: closed gaps the paper trial recorded before the tape starts (`prior.py`).
- Working files and results: `~/czquant-runs/sum-unwind-grid`.

## Method

1. `tape_filter.py scan` reads each hour once and keeps the books of events that at some moment
   had a basket passing the loosest settings tested, and 30 s after (replays use 5 s, enough
   for the arrival and the repairs). All other events are never traded by any combination. Times when the feed was behind are kept too.
2. `trial.py` replays that through the strategy's `Trial` and czquant's `Paper` venue: same entry rules,
   fees, fills against the book when the order arrives (76 ms, measured from the PC), and
   repairs. `fast_quote.py` is a vectorised `basket.best_quote`, tested equal to the original.
   Markets are shown as they were known then: no future results or closing times.
3. `grid.py` runs the combinations and `rank.py` scores them.

**Score:** APR on the whole pool. Idle cash earns 0%. A basket's profit is earned evenly
until it pays; losses from selling back a partial basket count at once. The order is by
`robust`: APR without the best single event, averaged with the neighbouring combinations.

**Cash pool:** for each size, the report gives APR, dollars earned, the APR earned by the added
cash, and the gaps that cash or a limit blocked. "Enough" is the smallest pool whose
baskets pay, once all have paid, 95% of the most any tested size makes.

**Checked against the full recording.** On 46 minutes with all 7.7M rows, and on all of
2026-12-22 with six times longer tails, the reduced tape gave the same trades, sizes and
profits. Entry times moved by 3 to 30 ms, because the engine looks at most every 5 ms and
which moment it looks at depends on the updates before it.

## Limits

- Four days in Christmas week, with few independent events. Differences between nearby
  combinations are mostly noise.
- Most baskets pay weeks after the tape ends, so cash rarely comes back within it. A pool keeps
  filling up, and a longer tape would favour larger pools and shorter baskets more than this one.
- The strategy halts for review when a complete basket settles at a loss. The replay counts
  these halts and trades on, as if each were cleared at once.
- Replayed orders do not move other traders. Large pools' results are the least reliable.
- Expected settlement times and rules are as published on the fetch date, not at the time.
- The live run is on an older commit (a6c8680) with somewhat different entry rules.
- Settings chosen here must be confirmed on recordings not used to choose them (the monitor's
  captures from 2026-12-26 07:07 UTC on).

## Run it

From the strategy's folder:

```
uv run python -m param_grid catalog --since 2026-12-22 --out meta.json.gz
uv run python -m param_grid prior --ledger paper-accounting.sqlite3 --before 2026-12-22T00:39 --out survival.json
uv run python -m param_grid tape_filter scan --meta meta.json.gz --raw raw --out scans --workers 4
uv run python -m param_grid tape_filter merge --meta meta.json.gz --scans scans --out tape.pkl
uv run python -m param_grid grid all --tape tape.pkl --survival survival.json --out results
```

Each step skips finished work, so an interrupted run continues where it stopped. The pickles
are our own working files: do not open ones from elsewhere.
