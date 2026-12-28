# The parameter grid on six months of Kalshi's public history

Planned and built 2026-12-28. Status: **download started; no six-month results yet**. The feasibility scripts,
their data and output are in `~/czquant-runs/sum-unwind-history/feasibility`, the download in `history.sqlite3`
beside them.

```
uv run python -m param_grid history_fetch --db history.sqlite3
uv run python -m param_grid history_gaps --db history.sqlite3 --out gaps.pkl
uv run python -m param_grid history_trial --gaps gaps.pkl --out results.jsonl --sizes sizes.json --to 2026-11-01
```

## Changed during the download, 2026-12-28

The archive in scope is 145,000 markets, not 74,000, which put the download at about two days. Three changes:

- An hour is kept only if every outcome had an ask (or every one a bid) and something is left after fees.
- An archived event is dropped once the outcomes fetched so far rule out a gap at every hour.
- Sports come last. No setting traded them on the recorded days, so `history_gaps` runs without them until they are in.

On the recorded days the filter keeps all 7,653 gap-minutes found without any filter, and none of 1,500 downloaded
events was dropped wrongly.

## The gate, passed 2026-12-28

Mean APR of the settings at each minimum APR, all recorded days, 32 settings (`gate.log`):

| Minimum APR | Full replay | 20 sets per gap | Sizes drawn from recordings |
|---|---:|---:|---:|
| none | 20% | 25% | 23% |
| 10% | 27% | 28% | 24% |
| 20% | 28% | 34% | 27% |
| 35% | 29% | 45% | 31% |
| 100% | 31% | 76% | 29% |

A flat 20 sets still overstates high minimum APRs, so the drawn sizes are the main result and 10, 20 and 40 are checks.
Of the 74 gaps the sizes come from (`sizes.json`), 50 had nothing to buy. They are from the same days and only a
few dozen events, so the gate shows the method can work, not that these sizes hold in July.

## Verdict

Viable for choosing the minimum APR and, more roughly, the reserve. Not reliable for the exact APR, for
differences of a few points between settings, or for the share per event and cash pool, whose answer
follows directly from the size we assume.

## What the API has

| Need | Source | Note |
|---|---|---|
| Best bid and ask | One-minute candles: open, high, low, close | At least back to July 2026. Written only when something changed, so quotes are carried forward |
| Size on offer | Not available | Assumed; see below |
| Trades | Every trade, with size and time | A check that a gap could really be bought |
| Results and payout times | Archived markets | Baskets settle for real, which 5.7 recorded days cannot show |

Markets settled before 2026-11-17 are in an archive that takes one market per request. Later ones can be
fetched 100 at a time.

## What the test showed

Candles for the 5.7 recorded days (8,530 markets) were compared with the full recordings.

- **Prices match.** In the six events checked where the two disagreed about a gap, the prices were
  identical every time; only the size differed. None of 200 events without a recorded gap showed a false one.
- **Lasting gaps are visible, short ones are not.** Seen at a minute's close: 29 of 41 gaps of a minute or
  more, 4 of 41 of 10 to 60 s, 2 of 164 shorter ones. The strategy's coverage check refuses some of the
  missing 12.
- **20 sets is a fair middle.** Half the real gaps of 0.2 s or more offered 20 or more. Of those lasting a
  minute, 86% did, with a median of 38.
- **Dust is the main error.** 42% of snapshot gap-minutes had no real gap behind them: the best offer was
  often a leftover 0.01 to 0.02 contracts. Assuming 20 there invents profit, mostly at high minimum APRs.
- **The ranking partly carries over.** Rank correlation of APR with the full replay, 20 sets per gap: 0.52
  on the first four days (570 settings), 0.72 on the new 41 hours (570), 0.58 on all days (32). These share
  a handful of events, so they are weak evidence.
- **APR comes out high.** All days: top settings 44% against 37% replayed, live 25% against 21%. At a 100%
  minimum APR it is 69% against 31%, because of dust.

## Design

1. **`history_fetch.py`: download.** Resumable, unsigned, at most 2 requests a second.
   - List events and archived markets; keep those `catalog.tradable` accepts.
   - Fetch hourly candles. Drop hours in which even the lowest asks add up to $1 or more. In the test this kept
     all 41 gaps of a minute or more and 4 to 18% of event-hours.
   - Fetch minute candles for the hours left. Trades are not fetched yet: they would be a check on the winners.
2. **`history_gaps.py`: find gaps.** At each minute's close, use the strategy's own classifier, coverage check,
   fees, 5% hurdle and APR ceiling. A gap is one episode until it has been gone for 5 minutes.
3. **`history_trial.py`: simulate.** Same cash, reserve, share-per-event and minimum-profit rules, buying at the
   next minute's close if the gap is still there. Payouts return cash at the real settlement time, and a
   basket whose event paid no outcome is a loss. Scored by the existing `rank.py`.
4. **Size, three ways.** Every setting is run with:
   - a flat 20 sets per gap;
   - 10 and 40 sets, to see which conclusions depend on it;
   - sizes drawn from the recordings, including the dust share, over many draws.
   A setting is recommended only if it holds up in all three.
5. **Choose and test on different months.** Choose on July to October, test on November and December, then
   compare with the full replay of recordings made after 2026-12-27 17:55 UTC.

**Gate before the long download:** the new code must reproduce the feasibility numbers on the recorded days, and
sizes drawn from the recordings must bring the 100% minimum APR result near the replay's 31%. If not, stop.

## Scope and time

| Step | Amount | Time at 2 requests a second |
|---|---|---|
| Archived non-sports events that lived 6 h or more, hourly | about 74,000 markets | 10 h |
| Recent events that lived 6 h or more, hourly | about 13,500 requests | 2 h |
| Listings, minute candles and trades | rough guess, known after the hourly pass | 6 to 12 h |
| 570 settings on six months, one size assumption | 13 min on one core | 1 to 2 h for all sizes |

Left out at first:
- **Events that lived under 6 hours** (3.9 million archived markets, nearly all hourly crypto ranges): weeks of
  downloading. No setting traded one in the recordings.
- **Archived sports** (about 290,000 markets, 40 h): no setting traded one either. Add a sample if wanted.

## Limits that stay

- Gaps shorter than a minute are missed, including some the strategy does trade: the San Francisco temperature
  basket of Dec 23 was one of the top settings' best.
- A flat 20 sets is about $20, so at $100 it cannot tell a 20% share per event from 35% or 50%. The cash-pool
  answer is the size assumption multiplied out.
- Partial fills and sell-backs cannot be simulated; they need a charge taken from the recordings.
- Fees, rules and expected settlement times are as published now, not as they were then.
- The live trader shares this PC's address, so the download stays slow and backs off when refused.
