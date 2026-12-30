# Market monitor

The Kalshi market monitor collects public depth continuously without opening
any portfolio, order or account ledger. The marks process handles valuation
and paper settlement separately. Run each from the repository root with the
[shared setup](../../README.md#shared-services).

## Record the Kalshi universe

Export `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` for the selected
environment. Set `CAPTURE` to a new directory outside the checkout. The
command runs independently of strategy processes. It needs network access,
a market-data key and local disk space.

```bash
uv run --locked czquant monitor market --record "$CAPTURE" \
  --tick-ms 100 --chunk-seconds 300 --retries 2
```

Discovery begins with every mutually exclusive open event that has at
least two active markets. It does not apply strategy approval lists,
series exclusions, price bands or profitability tests. The logged
`ready` count requires opening snapshots for the entire discovered set.
The collector refreshes the catalog and fees every 600 seconds by default
(`--refresh-seconds`), adds newly discovered books and follows prior events
through settlement. Lifecycle notifications supplement those polls.
New events can be missed between polls. Final values require observed
payout evidence.

Kalshi [combines price-level changes](https://docs.kalshi.com/websockets/orderbook-updates)
over 100 ms by default for this command. Choose `--tick-ms 1000` for
lower traffic. The net changes arrive in sequence. Intermediate prices,
cancellations and their exact order inside a flush cannot be reconstructed.
Use such an archive for sampled scenarios. It cannot validate sub-interval
execution, including a 50 ms age threshold.

Choose `--tick-ms 0` to record every change in real time. Studies of gaps
shorter than 100 ms need this mode. It takes more traffic and disk space.
The manifest records the choice as `interval_ms`. Queue position and actual
executions still cannot be inferred from public depth.

With retries enabled, each connection starts a fresh session under
`CAPTURE`. Receipt times use elapsed monotonic time from a UTC anchor.
A disconnect, sequence gap or local clock drift over 50 ms ends that session. Before retrying,
the monitor repeats discovery and obtains new snapshots. Zero retries
(the default) writes directly to `CAPTURE`. Use a new path on restart.
The default limits are 10 GiB of raw payload per session and 1 GiB free
space. The monitor exits on a storage limit. It never removes old captures.
Monitor disk use and provision space for every retry.
For an unattended VM recording with daily sessions and retention, use the
[deploy kit](../../deploy/market-monitor/README.md).

### Replay a date range

Point `KALSHI_HISTORY_DIR` at the recording directory. It can also point to
one session or the parent directory of multiple captures. To inspect sealed
coverage in UTC epoch seconds, run the second command on a session.

```bash
export KALSHI_HISTORY_DIR="$CAPTURE"
uv run --locked czquant archive "$CAPTURE/session-0001"
```

Use the [unwind config](../../strategies/kalshi-sum-check-unwind/README.md#replay-a-recording)
to select an inclusive start and exclusive stop with UTC offsets. One session
must cover the full window from readiness through the stop. An active or
interrupted session works once the segment containing the stop has closed.
If independent recordings overlap, point the variable at one of them.
The reader rejects gaps and conflicting copies. It reconstructs opening
books and hashes the evidence before the stop, so later updates leave the
trial identity unchanged. Keep those segments and their manifest available
for reports. To retain a separate copy before removing the original capture,
use `czquant archive "$CAPTURE/session-0001" --freeze "$DATASET"`.

```python
from czquant.kalshi_universe import KalshiUniverse, history_root

market = KalshiUniverse.replay_range(history_root(), start=start, stop=stop)
while market.advance():
    if market.discovery:
        print(market.now(), len(market.events))
    books = market.snapshot(list(market.changed))
```

## Portfolio marks and paper settlement

Run `uv run --locked czquant monitor marks --interval 60` with the same
`STRATEGY_RUNS_DIR` as execution. This replaces the old bare
`monitor market` command. Update existing service commands on upgrade.
The marks process polls held, pending and watched tickers. It writes
references, paper snapshots and health. It settles confirmed outcomes
through the broker. An idle ledger triggers a market-list probe.
Account reconciliation remains with `monitor account`.

### Record and replay a Kalshi event

Supply `--event` to record a single fixed event for diagnostics.
This mode also runs independently of the marks process.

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
uv run czquant monitor marks --once
```

Read the emitted status and the health records through the
[dashboard](reporting.md#dashboard). Per-market errors produce degraded
health. An outer collector failure writes failed health and exits so a
process supervisor can restart it. A successful command exit alone does not
prove every market was collected; inspect errors and reference coverage.

The Kalshi marks process discovers both paper and live holdings, outstanding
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
