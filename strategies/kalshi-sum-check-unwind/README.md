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

Discovery checks eligibility again for held events. If an event loses approval,
fails the event filters or lacks a qualifying payout date, the service and
replay block new baskets until it qualifies again. They continue to track
existing positions and allow reduce-only repairs and settlement.
An inactive leg blocks a new basket unless the venue has finalized or
settled that leg as NO with a zero YES payout.

## Events that may not list the winner

Buying YES on every leg pays only if one listed outcome wins. The classifier
accepts that as proven when numeric strikes cover every value, when there is an
"Other" leg, or when there are two sides and a leg such as "Tie". Every other
accepted event is `UNKNOWN`: a model, title or person missing from the list can
win, and then the whole basket pays nothing.

The service and replay buy YES baskets on `UNKNOWN` events only if the event or
its series is in `approvals.json`; others are refused with `may_not_list_winner`.
Read an event's rules before adding it. NO baskets need only that at most one
outcome wins, so they need no approval, except on candidate lists. Baskets
already held are not affected. `--allow-unapproved-candidates` turns the rule off.

## Replay a recording

Use a sealed [Kalshi market recording](../../docs/services/market-monitor.md).
Set `KALSHI_HISTORY_DIR` to the [recording root](../../docs/services/market-monitor.md#replay-a-date-range).
Choose a window within one continuous session. Collection can continue.
Each trial uses a fresh paper ledger with its own capital and rejects
`broker.portfolio`. Output paths resolve relative to the YAML.
For an explicit archive or single-event recording, `market.dataset` still
accepts a path relative to the YAML.
All events in one trial compete for the same cash. The strategy ranks
visible opportunities by descending APR, with event ticker as the tie
breaker. After each basket it rechecks depth, risk limits, open slots
and the remaining balance. Recorded payouts release capital for reuse.
At the cutoff the ledger retains available active books for open holdings
with their original receipt times. Only actual payouts and fills change cash.

```yaml
market:
  source: replay
  venue: kalshi
  start: "2026-12-25T22:59:20Z"
  stop: "2026-12-25T23:00:50Z"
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

From the repository root, run two trials on the same recording and window.
Use capital 1000 and a new output directory in the second config. Each
command prints the ledger path. Keep other settings identical for the
[allocation comparison](../../reports/capacity/README.md). To compare strategy
settings, hold capital constant and add `--rank` to the report command.

```sh
uv run --locked czquant strategy kalshi-sum-check-unwind --config "$TRIAL_DIR/100.yaml"
uv run --locked czquant strategy kalshi-sum-check-unwind --config "$TRIAL_DIR/1000.yaml"
uv run --locked --project reports/capacity python reports/capacity/compare.py \
  "$TRIAL_DIR/trial-100" "$TRIAL_DIR/trial-1000" --rate 0.05
```

Date-range replay requires `market.start` and `market.stop` as ISO timestamps
with a UTC offset. Start is inclusive. Stop is exclusive. Only explicit
dataset paths support omitted bounds. A growing or interrupted universe
archive always requires a stop within sealed coverage. Use a window with at least two observations. A trial starts flat
with the books available at that instant. The trial clock advances through gap timers,
order arrivals, repair attempts and reconciliation. Settlement requires a
recorded final payout. An unresolved position remains open. A truncated
repair prevents trial completion. For chronological evaluation, use the same
boundary for one window's stop and the next window's start. Keep the later
window out of parameter selection. Each window starts with fresh capital.

Each config can change the following strategy settings. Fractions are in
units of one. Time settings use seconds unless the name specifies days
or milliseconds.

| Decision | Settings |
|---|---|
| Allocation limits | `max_sets`, `max_event_frac`, `max_total_frac`, `max_open_events` |
| Capital reserve | `reserve_frac`, `reserve_min_apr`, `reserve_max_days` |
| Entry and freshness | `min_gap_age`, `max_feed_lag`, `min_net`, `risk_free`, `min_apr`, `max_apr`, `max_days` |
| Gap survival | `survival_table`, `min_survival`, `survival_prior`, `miss_loss_frac` |
| Next entry | `cooldown`, `miss_cooldown` |
| Repair | `unwind_slippage`, `unwind_delay`, `unwind_attempts`, `reconcile_every`, `reconcile_after`, `reconcile_retry_max` |

- Universe archives use `sampled-websocket-v1`. The broker fills against
  the last visible depth at arrival, less prior paper consumption. The
  ledger records the sample interval in milliseconds. Price changes between
  samples, including cancellations before an order arrives, can be invisible.
  Treat fill rates and P&L as estimates at the recorded resolution.
- Single-event REST trials assume displayed depth persists between polls. They measure
  behavior on samples and cannot resolve brief gaps between them.
- Single-event WebSocket trials make decisions in local receipt order. A separate
  execution reader applies exchange-timed changes through each simulated
  arrival, including changes received later. The manifest must supply
  `offset_ms` (local minus exchange time) and `uncertainty_ms`. A missing or
  decreasing exchange timestamp, a future timestamp beyond that bound, or an
  update within the bound plus 1 ms of an order arrival invalidates the trial.
  Each arrival also requires a later exchange update beyond that bound.

The ledger records the execution model, source checksums, environment,
clock evidence and effective settings. All basket legs share one configured
latency. Trials use recorded series fees and assume no impact on other
traders. Extra stream confirmation is off. Approvals default to empty, not to
`approvals.json`. To include reviewed events, supply lists of event and series
tickers under `strategy.approvals.events` and `strategy.approvals.series`.
To enable expected miss losses, set `strategy.survival_table` to a
frozen table built before the trial with matching `min_gap_age`. Its content
hash is logged. With that table, `strategy.miss_loss_frac` defaults to 0.024.

## Backtest historical API quotes

Set `market.source: historical_api` to fetch public one-minute bid and ask
candles and run the same strategy in an isolated paper ledger. The runner
downloads both recent and archived data, caches successful responses, and pins
the completed input. No API key, recording or conversion command is required.
Set `STRATEGY_RUNS_DIR` to place the cache with your existing data. Its default
for this source is `~/.czquant/runs`.

Save this configuration outside the checkout. Output paths are relative to it.

```yaml
market:
  source: historical_api
  venue: kalshi
  start: "2026-11-01T00:00:00Z"
  stop: "2026-11-08T00:00:00Z"
  assumptions:
    depth_per_side: 10
    quote_max_age_seconds: 60
    replenish: each_candle
broker:
  mode: paper
  capital: 1000
  output: historical-10
  latency_ms: 20
strategy:
  risk_free: 0.05
  max_event_frac: 0.20
  max_sets: 500
  reserve_frac: 0.30
  min_net: 0.01
  min_gap_age: 0.20
  max_feed_lag: 0.50
```

Run the existing command from the repository root. It prints the ledger path.

```sh
uv run --locked czquant strategy kalshi-sum-check-unwind --config trial.yaml
```

The source discovers mutually exclusive events overlapping the window. An
optional `market.events` list of event tickers limits downloads for a focused
trial. The default universe can require many requests and substantial storage.
Interrupted downloads resume from cached successful responses when rerun with
the same window and selection. Keep the input cache available to the reports.
Repeated trials reuse the pinned responses, including when depth assumptions
change. To acquire a new snapshot of the API, select a fresh `STRATEGY_RUNS_DIR`.

All three assumptions are required.

| Setting | Effect |
|---|---|
| `depth_per_side` | Positive assumed contracts at the best bid and ask, with no deeper levels |
| `quote_max_age_seconds` | Positive time a closing quote remains available |
| `replenish: each_candle` | Reset displayed quantity on each new candle, including unchanged prices |

Each candle becomes available at its end time. The trial starts without quotes
older than its start and waits for available candles. Orders consume displayed
quantity. Missing candles cannot replenish it. Expiry removes the quote, even
during order latency. Repairs consume the opposite side. A missing leg blocks
new baskets. One-sided books retain only the available side. Fees round up per
order using the shared paper broker.

Latency, cooldowns and gap-age settings advance the same trial clock as replay.
Quotes are assumed to persist between candles. Millisecond gap survival and
market reaction cannot be measured from these inputs. Offline delivery does not
simulate feed lag. Quote expiry is enforced independently.

The API supplies retrieved rules and dates rather than a complete history of
metadata revisions. The source reconstructs listing, closing and settlement
transitions and withholds results until settlement. It cannot reconstruct
unrecorded halts or earlier rule revisions. Dated fee changes are applied when
effective. When the API returns no fee changes, the retrieved current schedule
is assumed throughout the window and the affected series are listed in
`execution.coverage.assumed_current_fee_series`. A window before the first
known fee change fails because its earlier schedule is unknown. Missing
lifecycle metadata excludes the event and appears in coverage diagnostics.

The ledger records `historical-candles-v1`, assumptions, input hashes and coverage.
Use the [existing comparison command](../../reports/capacity/README.md).
Strategy comparisons require matching inputs and execution assumptions.
Run separate comparison groups for different assumed depths. The report
automatically reads pinned historical metadata for conditional settlement
projections. These simulations establish results under the stated assumptions.

## Run the parameter grid on downloaded history

`history_engine.py` runs this same trial on the history that `param_grid history_fetch` (PR 89) downloads,
so nothing is downloaded twice. `pin` writes PR 89's minute candles as the pinned input this source reads.
`grid` writes one config per combination of PR 87's 570 settings and runs each through `runner.run`.
Rank the ledgers with the capacity report.

```sh
uv run python history_engine.py pin  --db ~/czquant-runs/sum-unwind-history/history.sqlite3 \
    --runs RUNS --start 2026-07-01 --stop 2026-12-27T17:00
uv run python history_engine.py grid --runs RUNS --start 2026-07-01 --stop 2026-12-27T17:00 --out OUT \
    --capital 100 --survival SURVIVAL.json --workers 3
```

Each config uses the live trader's settings (`trade.sh`, `presets/low.json`, `approvals.json`, 76 ms latency)
except the combination's own. Assumed depth is 20 contracts a side, and a quote lasts 60 s.

How close a trial is to the live trader:

- **The same code:** entry rules, sizing, caps, reserve, fees, repair, reconcile, the broker and the
  ledger. Only the event loop and the fill model differ.
- **Fills:** the paper broker fills against the assumed depth at the closing quote. Real depth, queue
  position and other traders are unknown. This is the largest difference, and the grid cannot measure it.
- **Time:** quotes are minute closes. A gap that lived under a minute is missed, and one that lived
  between closes is assumed to have lasted. `min_gap_age` and feed-lag checks see candle time, not
  websocket time.
- **Coverage:** PR 89 kept minute candles only for hours that could have held a gap. No quotes exist
  outside them, so nothing trades there. Held baskets still settle at their recorded results.
- **Fees:** the current schedule is assumed throughout. PR 89 kept no dated fee changes.
- **Survival table:** the live table was built from December recordings. On earlier months it knows
  the future, so frozen tables built from earlier data are better for out-of-sample checks.

## Run the service

The service reads current market data and resumes an existing portfolio. Use
one active Kalshi trading pool in the selected mode. Other venues stay untouched.
The broker reads capital and open positions from that pool at each startup.
Set [STRATEGY_RUNS_DIR](../../docs/cli.md#state-directory) before creating or
selecting a portfolio. Run the following commands from the repository root.

For a new paper allocation, save this as `portfolio.yaml` outside the checkout.
If you already have a Kalshi paper pool, use its string ID in `pools` instead
of the new pool definition to retain its history.

```yaml
id: sum-paper
pools:
  - id: sum-paper-kalshi
    venue: kalshi
    cash: 1000
```

Create the portfolio once. Save a separate `service.yaml` in the same directory.
This configuration simulates fills with a 20 ms latency using public REST books.

```yaml
market:
  source: live
  venue: kalshi
  feed: rest
broker:
  mode: paper
  portfolio: sum-paper
  latency_ms: 20
strategy:
  max_sets: 500
  max_event_frac: 0.20
  reserve_frac: 0.30
  min_gap_age: 0.05
```

```bash
uv run --locked czquant portfolios create --config "$EXPERIMENT_DIR/portfolio.yaml"
uv run --locked czquant strategy kalshi-sum-check-unwind --config "$EXPERIMENT_DIR/service.yaml"
```

On restart, run only the second command. `market.feed` defaults to `auto` and
also accepts `ws` or `rest`. The paper latency defaults to 300 ms. Strategy
settings include the sizing and entry parameters above, `unwind_slippage`,
`unwind_delay`, `unwind_attempts` and a list of `hold_trades` IDs. A
`survival_table` path resolves relative to the config. By default the service
reads `approvals.json`. An explicit `strategy.approvals` replaces that list.

**Real orders require explicit live mode.** Select a separately mapped
[live allocation](../../docs/services/kalshi-broker.md#live-cash-pools) on
exchange 0, set `broker.mode: live`, remove `latency_ms` and supply that
portfolio ID. Use `broker.dry_run: true` to record requests without sending
orders. Live execution otherwise requires credentials and can trade immediately.
Keep the independent [account monitor](../../docs/services/account-monitor.md)
running for live fills and settlements. Run `czquant monitor marks` for paper
settlements.

For direct service flags, run `uv run --locked python unwind.py --help` from
this strategy directory. Supply `--portfolio sum-paper` or set
`CZQUANT_PORTFOLIO` to the portfolio ID. Add `--check-portfolio` to print the
resolved pool without opening a feed or submitting orders. The direct CLI
defaults to paper. Only `--live` selects live execution.

Use optional `market.start` and `market.stop` (or `--start` and `--stop`) with
UTC offsets. The process waits until start before opening the service. At stop
it blocks new baskets and lets active orders and their repairs finish. Use
either `--stop` or `--duration`. Independent monitors must continue while
orders or positions remain open.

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

### Sending order and pace (2026-12-30)

Kalshi's request limit spaces a basket's orders: czquant allows 15 a second for the whole machine, so 28 legs
take about 2 s. The leg threads used to race for those slots. In the live KXBTCY-27JAN0100 basket of Dec 29 the
56 cent leg left 27th of 28, 1.9 s after the first, and the 29 cent leg 22nd. A leg whose price moves in that
time is missed, and the others are sold back at a loss.

- **The price nearest 50 cents goes first** (`riskiest_first`), because prices near 0 or 1 hardly move. For YES on
  every leg that is the most expensive leg first. NO legs are ranked the same way.
- **Live legs keep that order** (`czquant.ratelimit.Turns`). A leg starts once the one before it has its slot, not
  its answer, so the basket still leaves at the full rate.
- **Paper and replayed legs arrive at that pace too**: `order_rps`, 15 by default; 0 lands them together, as before.
  Baskets with many legs did better in earlier paper runs, trials and grids than they would live, so
  do not compare those with new ones. `basket_execution` in a trial records `last_arrival`.

On the recordings of Dec 22 to 30, buying every basket worth $0.02 or more (up to 20 sets): 3 of 24 baskets missed a leg,
against 7 of 27, 10 of 31 and 11 of 30 in the event's order and two shuffles, and none with every leg landing at once.
The three were the 2nd, 4th and 7th legs out, all in KXBTCY-27JAN0100 and all in baskets promising under $0.05. So the order
helps, and the pace still costs something. Only four events were bought, and the rule was chosen after seeing one of the failures.

Sell-backs are still sent all at once in paper and replay, and in no set order live.

### Settlement

`sum-unwind-settle.timer` runs `settle_due.py` every 15 minutes. It asks Kalshi for the
status of every held market and runs one `czquant monitor marks` pass only when one is
final; otherwise it writes nothing. Log: `runs/logs/settle.log`.

Each basket's result is computed from its own fills (`trade_pnls`), because the ledger
closes the oldest lot first and can credit a settlement to another basket on the same event.
The one-sided check that runs every `reconcile_every` seconds judges baskets the same way
(`one_sided`), over the legs that have not settled: Kalshi can settle one leg of an event
weeks before the others, and what is left is still a complete set.

**Legs nobody buys.** The check used to offer every one-sided leg again each minute: from 2026-12-28 to 30 the live
trader sent 15,897 orders for 15 worthless legs of KXBTCY-27JAN0100, and 7 filled. Now a leg gets no order while its
book is current and holds nobody to sell to at the limit price. A try that sells nothing is repeated after 2 minutes,
then 4, 8 and so on up to `reconcile_retry_max` (one hour); a sale starts over, and so does a restart. Each
`basket_reconcile` record gives the wait in `retry_after`. The sell-back right after a basket misses a leg
(`unwind_attempts`) is unchanged.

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
  toward the all-series rate until it has ~10 aged gaps. The table counts the same at older
  ages (0.1 s to 60 s), and an open gap is re-checked with the rate for its current age, so one
  refused when new can pass once it has lasted. A table without `ages` gives every gap the
  50 ms rate. A basket must satisfy
  `p * net >= (1 - p) * miss_loss_frac * capital`; `--miss-loss-frac 0.024` is the average loss
  of missed baskets so far. Each basket records its gate values in `context.gate`.
