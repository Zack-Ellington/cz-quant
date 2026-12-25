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

Run `monitor market --record` separately for each fixed event you want to
study, including events that never produce a trade. This mode only collects
public data. It never opens a ledger. Leave the ordinary monitor running
for marks and paper settlement. A recording failure cannot stop that process.

From packages/czquant, set `EVENT` to the event ticker and `CAPTURE` to a new
directory under an existing data directory outside the checkout. Export
`KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` for the selected Kalshi
environment. The [WebSocket subscription](https://docs.kalshi.com/websockets/orderbook-updates)
requires authentication. Only public order book fields are saved.

```bash
uv run --locked czquant monitor market --stream --event "$EVENT" \
  --record "$CAPTURE" --interval 30 --start "$START" --stop "$STOP" --retries 3
```

Supply ISO 8601 times with UTC offsets. Collection starts at or after
`START` and excludes observations at or after `STOP`. Omit either bound to
start immediately or continue until interrupted. Use `--samples 5` for
five checkpoints or `--once` for one. An interruption cannot seal a session.
Use timed stops for unattended runs. Allow extra time on both sides of a
study window for subscription startup and late messages. Verify actual
coverage before choosing replay boundaries.

The first checkpoint requires all opening snapshots within 30 seconds.
Subsequent checkpoints refresh membership, rules, status and series fees
over REST while the socket keeps receiving changes. Metadata changes are
visible only when polled. The log reports sequence, frame count and signed
local read time minus exchange send time in milliseconds. The first timed
snapshot bounds the clock offset from subscription request to receipt.
The manifest records the midpoint and half the elapsed time plus 1 ms for
timestamp resolution. This estimate assumes a stable clock over the session.
Check synchronization at the host. A measured local minus exchange offset
and maximum error can be supplied together with `--clock-offset-ms` and
`--clock-uncertainty-ms`. Without timing evidence the stream is diagnostic only.
Queue position and actual executions cannot be inferred from public depth.

Each retry after a disconnect or sequence gap creates a new subscription.
With `--retries`, select a single `session-0001`, `session-0002`, etc. below
`CAPTURE` for replay. The sample count restarts per session. With zero retries
(the default), use `CAPTURE` itself. An event membership change stops the
recording. Never join observations across a gap. Inspect failed sessions
for individually sealed `.jsonl.gz` segments. Restart with a new path.

The directory contains gzip segments and manifests with source, clock,
sequence, observation count, coverage and checksums. Rotation defaults
to hourly (`--chunk-seconds`). Each session stops with an error at a 10 GiB
uncompressed payload limit (`--max-bytes`) or a 1 GiB free space floor
(`--min-free-bytes`). Budget for all events and retries. Move complete
directories and retain their manifests together.

For a short REST sample, use a new file. Keep its adjacent
`.manifest.json` with it. The [batched books](https://docs.kalshi.com/api-reference/market/get-multiple-market-orderbooks)
can miss changes between polls. Use them for sampled scenarios only.

```bash
uv run --locked czquant monitor market --event "$EVENT" \
  --record "$CAPTURE.jsonl" --samples 5 --interval 1
```

Validate a session or sealed segment before selecting a window. Set
`path` to that recording. Both readers expose the same market, book,
snapshot, event, series, receipt time and clock methods.

```python
from czquant.kalshi_market import KalshiMarket
from czquant.kalshi_tape import tape_info

info = tape_info(path)
print(info["start"], info["end"], info["count"], info["clock"])
market = KalshiMarket.replay(path, start=start, stop=stop)
while market.advance():
    print(market.now(), market.snapshot(list(market.tickers)))
```

Use `KalshiMarket.current(event_ticker, start=start, stop=stop)` to poll
public REST instead. Replay requires coverage through the exclusive stop.
It initializes from the newest observation at or before the inclusive start
and preserves its original receipt time. `next_at()` gives the next decision
time or `None`. `advance_to(epoch_seconds)` applies observations through a
deadline. The stop instant is available for final accounting only.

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
