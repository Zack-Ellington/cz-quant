# Kalshi sum check: unwind

This variant of [Kalshi sum check](../kalshi_sum_check/) repairs partial baskets.
The service supports paper and live execution. Historical trials are paper only.

The base strategy keeps a partial basket as it is. On 2026-10-28 that left the
Brewers–Rays Game 4 basket holding 106 Rays contracts with no Milwaukee hedge. The
Rays won, so the trade made $90.71, but a Brewers win would have lost $15.29.

This variant sells the exposure back straight away:

1. **The complete sets are kept.** That is the smallest fill across the legs. They
   still pay out like a full basket.
2. **Every contract above that is sold** with reduce-only IOC orders. A YES leg sells
   no lower than its break-even price (entry plus fee) minus `--unwind-slippage`. A
   NO leg buys YES back no higher than its break-even YES price plus the slippage.
3. **It tries up to `--unwind-attempts` times**, `--unwind-delay` seconds apart, and
   each try reads a fresh book. Anything still unsold stays open and settles normally.

Every unwind is recorded as a `basket_unwind` observation that lists, per leg, the
excess contracts and how many were sold. The selling legs are fills on the same
`trade_id`, so the shared report and dashboard show the unwind's cost in realized P&L.

## Replay one recorded event

The [Kalshi market monitor](../../docs/services/market-monitor.md) writes a JSONL
file of full-depth polls. Stop recording before replay. Keep the capture and
both configurations together outside the checkout. Each trial creates a new
isolated paper pool and accounting ledger. Paths resolve relative to the YAML.

```yaml
market:
  source: replay
  dataset: event.jsonl
broker:
  mode: paper
  capital: 100
  output: trial-100
  latency_ms: 20
strategy:
  max_event_frac: 0.20
  max_sets: 500
  reserve_frac: 0.30
  min_gap_age: 0.05
```

Run from this directory. Use a second config with capital 1000 and a new
output directory to compare allocations. The command prints the ledger path.

```sh
uv run --locked python runner.py --config "$TRIAL_DIR/100.yaml"
uv run --locked python runner.py --config "$TRIAL_DIR/1000.yaml"
```

The trial rechecks eligibility on each poll. A gap can mature between polls.
All legs arrive after the configured delay and consume the last observed depth.
The model assumes books persist between polls. A partial basket uses the same
sell-back policy, with latency on each attempt. A truncated repair leaves an
incomplete trial. Settlement needs a final payout in the capture.

Use this for controlled comparisons on sampled depth. It cannot measure
sub-poll survival or market impact. The trial disables stream confirmation,
candidate approvals, historical survival estimates and background reconciliation.
It uses the paper broker's fee model. An unresolved position remains open.

## Run the service

Use a separate paper cash pool, so this strategy's results can be compared with
the base sum check and the retry variant.

```bash
uv sync
uv run czquant pool sum-unwind --venue kalshi --cash 1000
export STRATEGY_RUNS_DIR=... CZQUANT_PORTFOLIO=sum-unwind
uv run python unwind.py --preset low --feed rest
```

Every flag of the base trader works here (`--help` lists them). The engine is a
local copy of the base strategy's modules, presets and `approvals.json`; edit
them here without affecting the base strategy.

| Flag | Default | Meaning |
|---|---|---|
| `--unwind-slippage` | 0.10 | worst price per contract below break-even when selling back |
| `--unwind-attempts` | 3 | tries to sell back the unhedged legs |
| `--unwind-delay` | 1 | seconds between tries |

## Cloud operation

See the [deployment kit](../../deploy/sum-unwind/README.md) for service options,
ledger locations, timers and live safeguards.

Fixes made for streaming (December 2026):

- **Same depth as the paper venue.** Pricing now nets the liquidity the paper broker has
  already given this pool (its `consumed` table). Before, the engine sized baskets on depth
  the venue refused: every unfilled leg in the Oct–Nov runs still had its price in the book.
- **Quiet streamed books are current.** A market with no messages is unchanged, not old, so
  while the stream is up, books count as fresh and in step; they age again after a disconnect.
- **No double delay.** On the websocket the engine no longer waits `--latency` before its
  recheck; the paper venue already charges it on every order.
- **Gap lifetimes.** Each gap writes an `opportunity_closed` observation with its duration,
  what ended it and whether it was traded.
- **Added markets no longer freeze the others (Dec 16).** Kalshi numbers its `ok` reply to a
  subscribe; that was read as a lost message, the subscription was cancelled and only part of
  it renewed, leaving frozen books that counted as current. Pool `kalshi-sum-check-unwind` ran
  on them from Dec 15 01:16 UTC, so its gaps and fills are not evidence; `-v2` starts clean.
- **Sell-backs (Dec 16).** Fractional fills are counted exactly, legs under one cent can be sold,
  and one refused leg neither stops the trader nor hides what the others sold.

### Send path (2026-12-18)

Legs leave as soon as the basket is priced: the market status read, the basket's ledger
write and the legs start together, and no leg reaches the paper venue before the write is
done. Each leg's order arrives `--latency` after its own start (`TimedPaper`), so a write
shorter than the latency costs nothing. The VM runs `--latency 0.02` (a Kalshi request from
the VM takes 21 ms there and back) and `--confirm 0` (re-check on the current books, no wait
for the next message). A live trader would still have to write each order before sending it.

Probe on the VM, beside the running trader, 7 baskets: gap seen to first leg sent 6 ms at
best; leg sent to its book read median 43 ms (20 ms latency, ~15 ms waiting for the stream to
reach the arrival time, the rest thread and ledger overhead); basket write median 15 ms.

### Settlement

`sum-unwind-settle.timer` runs `settle_due.py` every 15 minutes. It asks Kalshi for the
status of every held market and runs one `czquant monitor market` pass only when one is
final; otherwise it writes nothing. Log: `runs/logs/settle.log`.

Each basket's result is computed from its own fills (`trade_pnls`), because the ledger
closes the oldest lot first and can credit a settlement to another basket on the same event.

### Price change to order

Ported from the cross-market trader's hot path and adapted to ~6,000 markets (Dec 17):

1. **First check, in the feed.** Each book keeps its best bid on both sides. When one moves, the
   event's best prices are summed; only if they alone beat $1 is the event evaluated. Fees and
   depth only make a basket worse, so no real gap is skipped.
2. **Wake, not poll.** A possible gap wakes the evaluator at once (it used to sleep 200 ms), which
   yields to the feed after every event.
3. **Re-check on new prices.** Before ordering, the trader waits until the feed has applied
   everything Kalshi stamped up to `--confirm` (10 ms) after detection, then prices again. On Dec 16
   both tennis baskets were half of someone else's sweep: the second quote had gone 34 and 70 ms
   before detection. `feed_behind` counts waits that ran out (150 ms); `recheck_failed`, vanished gaps.
4. **One ledger write per basket.** Every leg's intent is recorded in one transaction
   (`Broker.record_basket`, paper only) by a thread that keeps its holdings current, then all legs
   are sent. If the pool refuses any leg, none is sent (`leg_refused`). On the VM the whole basket
   is recorded in roughly 10-35 ms; separate writes took 670 ms for 18 legs.
5. **Timing.** `basket_execution` carries `timing_ms`, relative to detection: `exchange` (Kalshi's
   stamp) and `received` for the change that showed the gap, `confirmed`, `send`, `recorded`, and each leg's
   start and result. `opportunity_closed.seconds` now ends at the price that closed the gap;
   earlier values mostly measured our own order placement.

**Paper fills** (`stream_venue.py`, from Dec 17): each leg fills on its own streamed book once the
stream has reached the order's arrival time (`--latency` after sending), with one status request
for the whole basket. Before, two rate-limited REST reads per leg priced a 7-leg basket's last leg
about a second late, so earlier fill results are not comparable. A leg falls back to REST when the
stream is down or behind; heartbeats count both (`fill_books`) and each stored book names its
`source`. Paper still cannot show how the market reacts to an order.

Measured on the VM beside the running trader: price received to evaluated, median 1.8 ms and p90
5.8 ms (was 204 and 265); Kalshi's stamp to evaluated, 11.6 and 17.3 ms.

## Trade-off

Unwinding turns a coin-flip outcome into a small, nearly certain loss: the
spread plus a second taker fee. Over many partial fills it should cost far less
than leaving them open, but any single case can look worse than holding, as the
Brewers–Rays trade would have.

```bash
uv run pytest -q
```

## Entry gates (2026-12-19)

Shared checks in `czquant.gapgate`, usable by any strategy that records gap lifetimes:

- **Age:** a gap must have existed `--min-gap-age` (0.05 s) before ordering. On Dec 16-18
  streamed books, a new gap lasted another 150 ms 32% of the time; a 50 ms-old one 83%.
  The trader schedules a wake-up for the moment the gap is old enough; waiting is not a reject.
- **Freshness:** no order when the stream's newest message is over `--max-feed-lag` (0.5 s) old.
- **Survival:** `survival_table.py` (nightly timer `sum-unwind-survival`, 00:40 UTC) counts, per
  series, untraded gaps that reached 50 ms and lasted 150 ms more. A series' rate is shrunk
  toward the all-series rate until it has ~10 aged gaps. A basket must satisfy
  `p * net >= (1 - p) * miss_loss_frac * capital`; `--miss-loss-frac 0.024` is the average loss
  of missed baskets so far. Each basket records its gate values in `context.gate`.
