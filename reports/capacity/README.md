# Compare funded paper trials

Run from the repository root with two or more isolated paper trial directories.
The report opens the shared accounting ledgers read-only and prints JSON. It
requires one paper cash pool per trial, distinct run IDs and the same venue,
dataset, universe, time window, sample count, latency and execution settings.

## Compare allocations

Use the same strategy, revision and parameters with different starting capital.
The report gives USD profit for the observed period.

```sh
uv run --locked --project reports/capacity python reports/capacity/compare.py \
  "$TRIAL_SMALL" "$TRIAL_LARGE" --rate 0.05
```

## Rank strategies

Use the same starting capital. Strategy names, revisions and settings may differ.
No strategy imports or configuration files are required.

```sh
uv run --locked --project reports/capacity python reports/capacity/compare.py \
  --rank "$TRIAL_A" "$TRIAL_B" --rate 0.05
```

The best `net_usd_per_day` ranks first. Ties share a rank. This is net trading
P&L divided by `sample_days`, the full elapsed time in 86,400-second days.
Partial and idle days count. A short period can give a large daily rate
without establishing sustainable profit. Check a separate held-out period.

- `full_utc_days_without_fills` counts whole UTC days with no execution receipts.
  `full_utc_days` excludes partial dates at either end.
- `peak_inventory_cost` and `mean_inventory_cost` measure open FIFO cost basis
  in USD, excluding pending orders. The mean weights each balance by time held.
- `max_realized_drawdown` measures the largest decline from a prior peak in
  cumulative realized USD P&L, starting from zero. The report samples both
  cost and realized P&L after all transactions at the same effective time.
  This excludes unrealized losses. [Portfolio drawdown](https://rpc.cfainstitute.org/research/cfa-digest/2018/05/dig-v48-n5-5)
  requires a valuation series.
- `orders` counts broker orders, `fills` counts execution receipts and
  `fill_notional` sums absolute contract quantity times contract price in USD.
  `scan_reasons` counts optional completed strategy scans by reason.

## Eligibility and capital cost

Open inventory, prepaid balances, pending orders or reservations give null cash
P&L and suppress cash ranking for the whole group. If every trial has zero fills, flat
trials still report zero profit and remain comparable. The diagnostic is
`no_fills` and ranks are null. In an active window, an idle strategy keeps
its zero return in the ranking.

Net P&L includes fees and excludes initial funding. Discounted P&L discounts
each trading cash flow to the start of the trial. Capital cost is the return
forgone on the full allocation over that period. Both use the annual effective
rate supplied by `--rate` (default zero) and a 365-day year. Keep these
measurements separate to avoid charging capital twice.

## Indicative closing values

`--rank` also reports `marked_pnl` and `marked_usd_per_day`. Flat trials use
closing cash. For open positions, the [shared valuation policy](../../docs/services/reporting.md)
uses the closing midpoint or a final payout. `marked_pnl_low` and `marked_pnl_high`
bound period P&L using the quote envelope. These are estimates. They do not
guarantee executable prices, depth, exit fees or settlement proceeds.

`marked_rank` orders the daily estimates only if every trial has a complete
valuation and at least one trial traded. The report keeps the cash ranking
separate. Check `marked_diagnostic` and each trial's `missing_marks` for absent,
stale, crossed or conflicting quotes. A wide one-sided book can supply bounds
without a midpoint. Pending orders, reservations and prepaid balances block
both rankings.

The report normalizes YES and NO settlement prices to a YES payout per
ticker. Different payouts for the same ticker suppress both rankings with
`conflicting_settlements`. An active quote or a different final payout for a
ticker already settled in another trial suppresses the indicative ranking with
`conflicting_marks`. The individual trial cash flows remain visible.

## Project unwind settlement

For [date-range unwind trials](../../strategies/kalshi-sum-check-unwind/README.md#replay-a-recording),
the report reads the time window, session ID and recording location from
the ledgers. It verifies the input hashes and reconstructs the catalog once,
strictly before the cutoff. Recording can continue. If you move the data,
set `KALSHI_HISTORY_DIR` to its new location. The directory name does not
affect comparability. Run from the repository root.

```sh
uv run --locked --project reports/capacity python reports/capacity/compare.py \
  --rate 0.05 --rank "$TRIAL_A" "$TRIAL_B"
```

Use `--unwind-settlement PATH` to override the history location or supply
the exact original archive for an older trial with an explicit stop.
Omit `--rank` for the same policy at different allocations. The existing
cash and indicative results remain separate. The report never books a
payment or releases capital.

The unwind policy assumes exactly one active outcome wins. Mutual
exclusivity alone does not prove this. Check the event rules before
interpreting the estimates. The report counts complete sets from remaining
FIFO lots on each side, independently of order intent. It requires the full
active membership of a mutually exclusive event with binary $1 contracts.
An omitted leg must have a final NO result and zero payout. Each YES set
pays $1 and each NO set pays the number of active legs minus one in USD.
Active legs must agree on a future expected expiration and settlement timer.
The estimated payment time is their sum.

- `projected_payments` lists amounts, payment times, coverage and assumptions.
  Contract metadata identifies the sets even when a quote is stale.
- `residual_tickers` and `residual_cost` identify unmatched inventory,
  including events that lack sufficient settlement evidence. Only this
  inventory uses the cutoff book midpoint. Missing or unusable quotes on
  these positions, pending orders, reservations or prepaid balances block
  projection ranking. Check `projected_diagnostic` and `missing_residual_marks`.
- `projected_pnl` combines actual trading cash flows after fees, projected
  payments and the residual valuation. `projected_discounted_pnl` discounts
  each flow to trial start at the supplied annual effective rate. Residual
  value is dated at the cutoff. The highest present value ranks first in
  `projected_rank`. A group without fills receives no ranks.
- `projected_capital_days` integrates inventory cost through the trial and
  extends the covered cost basis to each estimated payment. The separate
  `remaining_capital_cost` compounds only that covered basis from cutoff
  to payment. Do not subtract it again from discounted P&L.
- `projected_discounted_usd_per_day` divides discounted profit by the common
  time from trial start through the last projected payment in the comparison,
  or stop if later. This assumes no further trades. The horizon can differ
  between comparison groups. It does not estimate sustainable throughput.

## Historical API trials

The same command accepts unwind trials with `market.source: historical_api`.
The ledger identifies the pinned input automatically. Keep that input in its
recorded cache location. Reports make no network requests.

The `execution` field reports the synthetic model, depth, quote age,
replenishment and coverage assumptions. A strategy comparison requires the
same assumptions in every trial. Different depths belong to separate
comparison groups. Conditional settlement uses the historical source's
reconstructed cutoff catalog, subject to its documented metadata limitations.

## Recording a trial for ranking

Create and fund the paper pool at the start of replay. Call
`broker.start(strategy, revision, config)` at the same effective time.
Record these fields in `config`.

| Field | Value |
| --- | --- |
| `dataset_sha256` | SHA-256 of the replay data |
| `universe` | Universe identifier or ordered list of identifiers |
| `capital`, `latency_ms` | Starting USD and nonnegative order latency |
| `strategy` | Strategy parameters |
| `execution` | Mapping with `execution_model`, `environment`, `manifest_sha256`, `clock` and all other execution assumptions |

For date-range runs, include `history_session` and `history_version` (1)
in `execution`. Record the absolute `history_root` separately in `config`.
The data hash covers the opening evidence and all rows before the exclusive
stop. The manifest hash also binds the requested bounds and session metadata.

The report compares the entire execution mapping. Earlier ledgers can use
`event` for universe and record these execution fields plus `interval_ms`,
`fee_model` and `fill_policy` inside `strategy`. Allocation comparisons also
accept legacy runs without execution metadata.

Use the broker for all fills and settlements. End the trial with
`broker.observe("trial_complete", {"samples": n})` after at least two market
observations and a positive elapsed time. Ranking checks orders, receipts,
transaction cash flows and recorded fill policies. It relies on the runner
to verify the recorded data and identify its execution model.

For each held ticker, append a global `market` event before `trial_complete`
with the same run ID and effective end time. Include `source: trial_close`,
`ticker`, `market`, `book` and the original receipt time in `received` (Unix
seconds). Use only data available by the end of the trial. References must
agree across runs and be at most 120 seconds old. Ordinary fill snapshots
cannot substitute for these records.
