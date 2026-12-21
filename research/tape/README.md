# Kalshi order-book tape

Kalshi's historical candles are one minute wide, but the sum-check edge lives in tens of
milliseconds. This project records the raw `orderbook_delta` websocket stream (every
snapshot and delta, with Kalshi's timestamp and our arrival timestamp) so backtests can
rebuild books at millisecond resolution.

| File | What |
|---|---|
| `record.py` | the recorder service |
| `tape_format.py` | file layout, schema, atomic writer, crash recovery, retention |
| `tape_reader.py` | `records()` and `replay()`: what backtests import |
| `replay_example.py` | replays one market and prints best bid/ask whenever they move |
| `../../deploy/tape-recorder/` | VM deploy kit (systemd user unit, install and rollback) |

## How it records

`record.py` subclasses the sum-check trader's own `feeds.KalshiWSFeed`
(`strategies/kalshi-sum-check-unwind/feeds.py`, unchanged) and its `OrderBookStore`.
The feed calls the store's `snapshot()`/`delta()` for exactly the messages it accepts
(sequence checked, live subscription, a delta only onto a held book). The recording store
writes the websocket frame verbatim at that point, so the tape holds what the live store
applied, with no second parse. The feed's sequence-gap resubscriptions and its reconnects
are written as `gap`, `resubscribe`, `connect` and `disconnect` events. Credentials come
from `kalshi_client.load_credentials()` (environment only). The run script sources the
`KALSHI_*` lines the same way `deploy/sum-unwind/run.sh` does.

**Markets.** By default it records every active market of the events the sum-check discovery
scans: mutually exclusive, two or more active legs, series not matched by the trader's
`EXCLUDE_SERIES`. It skips the trader's price-band and class filters, so the tape also
covers events that are not near an arb today. `--series S` (repeatable) adds every open
market of a series. `--category C` restricts to categories. `--exclude REGEX` replaces
the exclusion list. The universe is refreshed every `--refresh-minutes` (default 10). New
markets are subscribed and closed ones simply go quiet, as in the trader.

## Files and schema

```
<root>/YYYY-MM-DD/HH.jsonl.gz      UTC, one gzip JSONL file per hour
<root>/YYYY-MM-DD/HH.1.jsonl.gz    a restart within the same hour (never appended to)
<root>/YYYY-MM-DD/HH.jsonl.gz.part the hour being written (not yet published)
```

One JSON object per line:

| field | |
|---|---|
| `v` | schema version, `1` |
| `ts_local` | int microseconds since the epoch, when the frame arrived here |
| `ts_exchange` | int milliseconds, Kalshi's `ts_ms` (null if absent or not applicable) |
| `ticker` | market ticker, or null for connection-wide events |
| `type` | see below |
| `payload` | see below |

| type | payload |
|---|---|
| `snapshot`, `delta` | Kalshi's whole websocket message as received: `{"type","sid","seq","msg":{...}}` |
| `checkpoint` | `{"yes": [[price, qty], ...], "no": [...]}`: the recorder's book at the top of each hour file, in dollars |
| `gap` | `{"sid": n}`: messages were lost on that subscription and the book is dropped until resubscribed |
| `resubscribe` | `{"old_sid": n}`: a fresh snapshot was requested |
| `connect`, `disconnect` | `{"reconnects": n}` (ticker null). After a disconnect every book is stale until its next snapshot |
| `universe` | `{"markets": n, "added": n}` after each refresh |
| `meta` | `start`/`file`/`stop` markers carrying the commit and arguments |
| `error` | a websocket error message or a discovery failure |

**Atomic writes.** An hour is written to `HH.jsonl.gz.part`, gzip-sync-flushed and fsynced
every `--flush-seconds` (default 5). When the hour ends, the file is closed, fsynced and
renamed to `HH.jsonl.gz`. A published file is always whole. After a crash, the next start
runs `recover()`: it keeps every complete line of the leftover part file (at most 5 s
lost) and publishes it the same atomic way.

**Retention.** The recorder keeps the last `--keep-days` days (default 90, today included)
and deletes older day directories. It checks once an hour.

## Replay

```python
from tape_reader import replay, best

for ts_us, ticker, book, rec in replay("~/tape", "2026-12-21T22:00", "2026-12-21T23:00", {"KXFOO-A"}):
    bid, ask = best(book)          # book is feeds.LocalBook: .yes/.no {price: qty}, .top_yes/.top_no
```

`replay()` applies records in arrival order with the trader's own `LocalBook` and parsing
helpers, so a replayed book equals what the live store held (tested). It starts from the
top of the hour containing `start`, where the checkpoint restores every book, and yields
only changes at or after `start`. A `gap` drops a book until its next snapshot. A
`disconnect` drops all of them. `records()` gives the raw records if you want your own
book logic.

```bash
uv run python replay_example.py --root ~/tape --ticker KXFOO-A --start 2026-12-21T22:00 --end 2026-12-21T23:00
```

## Cost (measured)

MEASUREMENTS

## Tests

`uv run pytest -q`: schema round trip (dict and verbatim-frame paths), hour rotation with
checkpoint, replay equals the live store, replay from mid-hour via checkpoint, gap and
resubscribe recorded and book dropped, connect/disconnect events, retention, atomic
publish and crash recovery from a truncated gzip, restart within an hour, and discovery
matching the sum-check universe. No network.
