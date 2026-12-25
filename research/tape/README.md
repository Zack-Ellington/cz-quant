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

`record.py` subclasses `czquant.kalshi_feed.KalshiWSFeed`, the feed the sum-check trader
uses, and its `OrderBookStore`.
The feed calls the store's `snapshot()`/`delta()` for exactly the messages it accepts
(sequence checked, live subscription, a delta only onto a held book). The recording store
writes the websocket frame verbatim at that point, so the tape holds what the live store
applied, with no second parse. The feed's sequence-gap resubscriptions and its reconnects
are written as `gap`, `resubscribe`, `connect` and `disconnect` events. Credentials come
from `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` (environment only). The run script sources the
`KALSHI_*` lines the same way `deploy/sum-unwind/run.sh` does.

**Markets.** By default it records every active market of the events the sum-check discovery
scans: mutually exclusive, two or more active legs, series not matched by the trader's
`EXCLUDE_SERIES` (`record.py` keeps its own copy of that list). It skips the trader's price-band and class filters, so the tape also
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
    bid, ask = best(book)          # book is kalshi_feed.LocalBook: .yes/.no {price: qty}, .top_yes/.top_no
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

Measured 2026-12-21 on the Windows laptop (Python 3.12, about 22:20-23:05 UTC, a
Monday evening with NBA, NCAA, darts and e-sports live). CPU is `os.times()` for the
whole process, all threads, as a percentage of one core. These are not VM numbers:
read the VM's own `stats:` log line (every 5 min, `interval_cpu_pct`) after install.

| run | markets | records/s | CPU, one core | gzip size | per day |
|---|---|---|---|---|---|
| first version (dict re-encode, gzip 6), 4 min | 51,261 | ~2,000 | 44-45% | 16 MB / 4 min | ~5.8 GB |
| this version, full default universe, 8 min | 51,367 | 1,700-2,500 | 17-33% (mean 26%) | 42.9 MB / 490 s (raw 427 MB) | **~7.6 GB** |
| this version, lean (`--also-exclude` below), 8 min | 47,829 | 600-1,170 | 16-28% | 22.8 MB / 494 s | **~4.0 GB** |

Where the CPU goes (cProfile and a microbenchmark of `handle()` with 105k synthetic frames):

- **Recording itself is small:** the trader's `KalshiWSFeed.handle()` costs ~25 µs a frame.
  Recording adds ~11 µs (gzip 1) or ~21 µs (gzip 6). At 2,000 frames/s that is about 2% of a core.
- **The rest is the feed and its upkeep, which the trader pays too at its smaller scale:**
  JSON parsing (mostly the ~50k snapshots at every connect), TLS reads and asyncio on Windows.
  Discovery reads every open event over REST every 10 minutes, with a new TLS handshake per
  page (~80 a refresh), and shows up as spikes in the refresh intervals.
- Short runs overstate steady state, since the startup snapshot burst and the first
  refresh dominate them. That is also why the lean run looks no cheaper in CPU: it drops
  half the frames but not the fixed costs.

Traffic concentrates in a few series (10-minute sample, 1.43M records): KXCRYPTOLEAD15M
9.8%, KXESOCCERGAME 9.5%, KXDARTSMATCH 9.1%, KXBTC 8.8%, KXETH 5.2%, KXEBASKETBALLGAME 4.9%.
Crypto ladders plus in-game sports markets are about 60% of all frames. The lean
variant measured above drops them:

```
--also-exclude '^KX(CRYPTOLEAD|BTC|ETH|SOL|HYPE|XRP|DOGE)' --also-exclude '(GAME|MATCH|1H|2H|1Q|2Q|3Q|4Q)$'
```

**Disk:** 90-day retention at the full universe is about 680 GB. Pick `--keep-days` for
the VM's disk, or ship old days off the VM. `--min-free-gb` (default 5) always deletes the
oldest days first and stops the recorder (exit 2, no restart) rather than fill a disk
that live ledgers write to.

**Guard rails on the VM:** the unit runs at `Nice=10`, `CPUWeight=20`, `CPUQuota=25%` and
idle IO class, so traders win any contention. If the quota throttles the recorder, Kalshi
may drop the socket. That shows up as `disconnect`/`gap` records, not as a wrong book.

## Tests

`uv run pytest -q`: schema round trip (dict and verbatim-frame paths), hour rotation with
checkpoint, replay equals the live store, replay from mid-hour via checkpoint, gap and
resubscribe recorded and book dropped, connect/disconnect events, retention, atomic
publish and crash recovery from a truncated gzip, restart within an hour, and discovery
matching the sum-check universe. No network.
