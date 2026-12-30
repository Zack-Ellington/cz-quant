# Sum-unwind parameter grid on recorded books

Which settings, and how much cash, give this strategy the highest APR?
The live run's values (minimum APR, cash reserve, share per event) were educated guesses. This
study replays the recorded Kalshi feed through the strategy's own trial code for 570
combinations at the live $100 pool, then sweeps the pool size for the best ones and the live
ones, and repeats the grid at the size where cash stops binding.

Nothing here changes the live run.

## Findings (2026-12-27)

**A 35% minimum APR scores best over the 5.7 days recorded, but nothing has confirmed it:** on the
41 hours not used to choose it, it made no trades. Requiring some minimum APR beat the live run's
"none" on all days joined. The evidence does not separate 10%, 20% and 35%.

*Top* is minimum APR 35%, reserve 15% for baskets of at least 100% APR paying within 30 days, 35% per
event, minimum profit $0.05. *Live* is no minimum, 30% / 100% / 7 days, 20%, $0.10. All at $100, APR
on the whole pool, and in brackets without the best single event.

| Period (UTC) | Top | Live |
|---|---:|---:|
| Used to choose: Dec 22 00:48 to Dec 26 00:38 | 37.1% (24.9%), 1st of 570 | 23.8% (14.6%), 400th |
| New: Dec 26 00:39 to Dec 27 17:55 | 0%, no trades | 2.75% (0.9%), 184th |
| All days as one run | 36.9% (24.4%) | 21.4% (13.0%) |

**The order did not carry over.** The rank correlation between the two periods is -0.44. On the new
hours 285 of 570 combinations never traded, including all with a minimum of 35% or more. Gaps that
large closed before the gap-age gate, except one: KXGRAMMY-BDEA69 on Dec 26, 00:42 to 03:47 UTC. The
strategy refused it, live and in the replay, because its mid prices summed to 0.87 to 0.88, under the 0.90
it needs to believe the listed outcomes cover everything. The best
there was a 10% minimum (8.6%, three baskets), which was 194th on the first period.

**All days joined, by minimum APR** (mean of the six combinations of share per event and minimum
profit; reserve fixed at the top's 15% / 100% / 30 days):

| Minimum APR | APR | Without best event |
|---|---:|---:|
| none | 19.9% | 10.8% |
| 10% | 26.8% | 15.1% |
| 20% | 27.9% | 16.2% |
| 35% | 29.3% | 17.6% |
| 100% | 31.0% | 14.4% |

Without a minimum, cash goes into baskets paying 7 to 13% APR in 44 to 88 days and is then missing
when better ones appear. By `robust`, the top (18.7%) and its 20% neighbour (18.6%) are level. The
joined period includes the days the settings were chosen on, so it is not an independent test.

**Cash pool** (first period only):

| Pool | Top APR | Top earned | Live APR | Live earned |
|---:|---:|---:|---:|---:|
| $50 | 42.3% | $0.23 | 12.5% | $0.07 |
| $100 | 37.1% | $0.41 | 23.8% | $0.26 |
| $150 | 30.7% | $0.50 | 26.8% | $0.44 |
| $500 | 20.6% | $1.13 | 13.8% | $0.76 |
| $2,000 | 13.4% | $2.92 | 10.7% | $2.35 |
| $7,500 | 3.6% | $2.93 | 5.2% | $4.23 |

Nothing is blocked by cash or limits from $2,000 with the top settings and from $7,500 with the live
ones; money above that sits idle. APR falls long before that, because gaps are small.

**Not finished:** the 570 combinations at $2,000 (268 done). The rest would take about 68 hours, so
it was stopped.

## Data

- Tape: every order book update for all open markets, 2026-12-22 00:39 to 2026-12-26 UTC, from
  the market monitor VM, copied to `~/czquant-runs/kalshi-tape/raw` (98 files, 38 GB).
- Events, results and fees: Kalshi's public API, fetched 2026-12-26 (`catalog.py`).
- Gap survival: closed gaps the paper trial recorded before the tape starts (`prior.py`).
- New days: the market monitor's own captures, 2026-12-26 00:39 to 2026-12-27 17:55 UTC (105 sessions,
  23 GB), in `~/czquant-runs/market-monitor-captures/raw`, with events and results fetched 2026-12-27.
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

- Under six days in Christmas week, with few independent events: the top made five trades in four. Differences between nearby
  combinations are mostly noise.
- The recorder restarts when it falls behind, mostly in busy hours. Trading was blocked for 3.6 of the
  41 new hours, so some gaps are missing.
- Most baskets pay weeks after the tape ends, so cash rarely comes back within it. A pool keeps
  filling up, and a longer tape would favour larger pools and shorter baskets more than this one.
- The strategy halts for review when a complete basket settles at a loss. The replay counts
  these halts and trades on, as if each were cleared at once.
- Replayed orders do not move other traders. Large pools' results are the least reliable.
- Expected settlement times and rules are as published on the fetch date, not at the time.
- The live run is on an older commit (a6c8680) with somewhat different entry rules.
- Settings chosen here must be confirmed on recordings not used to choose them. The captures up to
  2026-12-27 17:55 UTC have now been looked at; only later ones are unseen.

## Run it

From the strategy's folder:

```
uv run python -m param_grid catalog --since 2026-12-22 --out meta.json.gz
uv run python -m param_grid prior --ledger paper-accounting.sqlite3 --before 2026-12-22T00:39 --out survival.json
uv run python -m param_grid tape_filter scan --meta meta.json.gz --raw raw --out scans --workers 4
uv run python -m param_grid tape_filter scan --meta meta.json.gz --captures captures --out scans --workers 4
uv run python -m param_grid tape_filter merge --meta meta.json.gz --scans scans --out tape.pkl
uv run python -m param_grid grid all --tape tape.pkl --survival survival.json --out results
```

The first `scan` reads the tape recorder's hourly files, the second the market monitor's session
folders; `merge` joins whatever is in `scans`. Each step skips finished work, so an interrupted run continues where it stopped. The pickles
are our own working files: do not open ones from elsewhere.
