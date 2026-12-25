# Market monitor

Market collectors retain reference prices, contract metadata, lifecycle
changes, and final payouts for independent reporting. They also settle
supported paper positions. They run outside strategy processes and continue
after strategies stop. Strategy authors may use their own market readers;
they need not call these collectors.

The collectors poll REST and retain each reference's observation time.
Strategies that use these references choose their own freshness policy.

Use the [shared setup](../../README.md#shared-services). Run commands from
packages/czquant with the same STRATEGY_RUNS_DIR as execution. The common
record types and time semantics are in the
[design principles](../design-principles.md#event-envelope-and-economic-schema).

## Start a collector

Choose the venue component and run it in a separate process. The default
interval is 60 seconds.

```bash
uv run czquant monitor market --interval 60
```

market collects Kalshi public metadata and books. It writes market records,
paper snapshots, and health. Confirmed outcomes settle paper lots through
the broker. With no exposure to collect, it records a market-list probe.

### Record and replay a Kalshi event

To capture five full-depth polls, select an event and a new file outside
the checkout. Each poll records the event, its current market membership,
the series fee schedule, and the books used for marks and paper settlement.
The collector continues to follow unrelated positions in the ledger.
Only the selected event goes into the recording.

```bash
uv run --locked czquant monitor market --event "$EVENT" \
  --record "$STRATEGY_RUNS_DIR/event.jsonl" --samples 5 --interval 1
```

Use a new path on each start. Omitting `--samples` records until stopped.
An incomplete poll writes an error record and degrades health. Replaying
through an error raises an exception so unavailable depth cannot be reused.
The [public REST books](https://docs.kalshi.com/api-reference/market/get-multiple-market-orderbooks)
arrive in batches of up to 100 markets. The requested interval is a target.
Polling can miss changes between observations. These books cannot establish
millisecond execution probability or queue priority.

For higher resolution, use the
[Kalshi WebSocket subscription](https://docs.kalshi.com/getting_started/quick_start_websockets).
Export `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` for the selected
Kalshi environment. A market-data key suffices. The monitor subscribes
only to `orderbook_delta`. It keeps account and order annotations out
of the file.

```bash
uv run --locked czquant monitor market --event "$EVENT" --stream \
  --record "$STRATEGY_RUNS_DIR/stream.jsonl" --samples 10 --interval 3
```

Here `--samples` counts complete monitor passes. The first pass waits up
to 30 seconds for all opening books. Each pass writes a full checkpoint
for the event. Between passes the recorder writes the individual depth
messages in subscription order, with local read time and exchange timing
when supplied. It refreshes event metadata and fees before each later
checkpoint. A sequence gap, a disconnect, a subscription error or a change
in membership stops capture with an error. Start a new recording after
recovery. Replay rejects an interrupted file or inconsistent checkpoint.

Read either file through the same market object.

```python
from czquant.kalshi_market import KalshiMarket

market = KalshiMarket.replay(path)
while market.advance():
    books = market.snapshot(list(market.tickers))
    print(market.now(), market.event["event_ticker"], books)
```

Use `KalshiMarket.current(event_ticker)` for the same reads with a new
public poll per advance. `market(ticker)` and `book(ticker)` return raw
metadata and depth for the paper broker. The event and series are available
on the same observation. `received(ticker)` gives the local UTC epoch
seconds for that book. A REST poll becomes available at the last batch
receipt. A stream observation represents all books at the current local
read time, including levels unchanged since an earlier frame.
During replay, `next_at()` returns the next observation time or `None`.
`advance_to(epoch_seconds)` includes all observations through that instant.
It raises `EOFError` for a deadline beyond the recording.

For international Polymarket tokens, use:

```bash
uv run czquant monitor polymarket --interval 60
```

The polymarket component reads public Gamma/CLOB data and records marks and
final payouts. Neither public collector needs an account key. They collect
their own venue's tickers; running one does not cover the other venue.

For Polymarket US, use its own component:

```bash
uv run czquant monitor polymarket-us --interval 60
```

It marks held paper and live markets and settles paper lots from final results.
A mapped live account also enables authenticated recovery and reconciliation;
see the [account guide](account-monitor.md#polymarket-us-recovery).

## Coverage and verification

Add --once to run one collection pass and exit:

```bash
uv run czquant monitor market --once
```

Read the emitted status and the health records through the
[dashboard](reporting.md#dashboard). Per-market errors produce degraded
health. An outer collector failure writes failed health and exits so a
process supervisor can restart it. A successful command exit alone does not
prove every market was collected; inspect errors and reference coverage.

The Kalshi collector discovers both paper and live holdings, outstanding
orders, and cash pool watchlists. It continues marking positions after live
orders finish, but public outcomes settle only paper lots. International
Polymarket collection covers its supported paper inventory.
The Polymarket US component marks held paper and live markets; it combines
public references with authenticated recovery when a live account is mapped.
None of these discovery paths guarantees uninterrupted reference coverage.

Paper watchlists can be supplied when creating a cash pool with Store.create_pool
and its watch metadata. Held positions do not require strategy-specific
registration. A missing final payout remains an error rather than an invented
settlement. Consumed paper liquidity is updated as book levels disappear.

## Operation

Supervise each collector independently and send its stdout/stderr to a log
under STRATEGY_RUNS_DIR. Use absolute environment and key paths. Restart with
the same state directory; never recreate cash pools to recover a collector.
Keep collectors running while positions need marks or settlement evidence.
An outage leaves a historical gap even after new observations resume.

Implementation: [monitor.py](../../packages/czquant/src/czquant/monitor.py).
