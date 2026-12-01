# btc-15m-latency

Can the cross-market strategy catch Kalshi / Polymarket US price gaps on the
15-minute bitcoin up/down markets from a home PC? This study times every
opportunity of a paper run, from the venues' book updates to each order's result,
and measures the network and processing costs on the path.

**Short answer: not from this PC.** The gaps close in about 200–400 ms (median).
From the book read to the venue's answer, our path takes about 300 ms. About 250 ms
of that is the order round trip to the venue, which code changes cannot remove.
In 4 hours on 1 December 2026 the run saw 32 opportunities and filled none.

## Markets

| | Kalshi | Polymarket US |
|---|---|---|
| Series | `KXBTC15M` | `btc-updown-15m` (`cpc-btc-updown-15m-YYYY-MM-DD-HHMMz`) |
| Settles on | CF Benchmarks BRTI, 60-second average | the same |
| Pays "up" when | end ≥ start | the same |

Each window pairs the two markets only after checking that the index, window and
start price match (`strategies/cross-market-polymarket/rolling.py`). "Up" is
Kalshi YES + Polymarket US YES, and "down" is Kalshi NO + Polymarket US NO, so
buying one side on each venue locks in $1 per set.

## Setup

- **Experiment:** `paper-btc-15m`, paper mode with $10 per venue and a $20 cap.
  Settings: `min_edge` 0.01, websocket books on both venues, a new run each
  window that stops 120 s before close.
- **Machine:** home PC on Wi-Fi (Realtek RTL8852BE), central US. Clock synced to
  time.windows.com on the morning of 1 Dec; it had drifted by about 0.25 s by
  that evening.
- **Paper fill model:** the simulator waits a fixed delay after an order is
  sent, then fills against the book at that moment, or cancels if the price is
  gone. The delay was 0.30 s (Kalshi) / 0.50 s (Polymarket US) before 19:33 UTC,
  and 0.20 s / 0.25 s after, to match measured live acknowledgements (below).
- **Code at the restart (19:33 UTC):**
  - Route diagnostics measured after the orders, not before.
  - The recheck reprice skipped when no book changed since the scan.
  - The lagging venue's leg sent first.
  - Smaller scan records.
  - Every recheck refusal recorded; these were previously limited to one record per 5 minutes.

## Method

`strategies/cross-market-polymarket/latency.py` reads the ledger (read-only) and
builds one row per **opportunity**, meaning a scan that selected a basket. Times
are taken from ledger records and the books stored with the scan:

| Column | Meaning |
|---|---|
| `kalshi_quiet_ms`, `polymarket_quiet_ms` | time since each venue's book last updated, when the scan read it (our clock) |
| `polymarket_feed_ms` | Polymarket US update time on its clock → our receipt (affected by clock offset) |
| `scan_to_leg1_ms` | book read → first order sent (recheck, checks, ledger write) |
| `leg1_ms`, `leg2_ms` | order sent → venue result (in paper, the simulated delay) |
| `total_ms` | book read → last result, or → refusal |
| `edge_visible_ms` | book read → first later scan that no longer finds the edge |
| `outcome` | `filled_both`, `leg1_missed`, `leg2_missed` (first leg unwound) or `rejected:<reason>` |

The rows are in `data/`:

- `data/before-restart-2026-12-01.csv`: 16:49–19:33 UTC, before the changes, with 0.5 s paper delay.
- `data/after-restart-2026-12-01.csv`: 19:33–23:43 UTC, 16 windows.

To regenerate (with the repo's `.env` loaded):

```bash
uv run python latency.py --config $STRATEGY_RUNS_DIR/experiments/btc-15m/paper-btc-15m.json --since 2026-12-01T19:33:40
```

The network and processing measurements in the last two results sections came
from separate probes against the venues' public endpoints during the same two days.

## Results

### Opportunities and outcomes

| Period | Opportunities | Filled | First leg missed | Second leg missed | Refused at recheck |
|---|---|---|---|---|---|
| Before restart (2.7 h) | 7 | 0 | 4 | 1 (unwound, −$0.67) | 1 + 1 not recorded |
| After restart (4.2 h) | 32 | 0 | 9 | 0 | 23 (22 edge gone, 1 stale feed) |

Paper P&L to the end of 1 Dec: **−$0.67**, entirely from the one unwound basket at
16:51 UTC. Opportunities came about every 8 minutes, unevenly, in bursts of two or
three within a minute.

### Time budget (after restart, medians)

| Outcome | n | Edge visible | Read → sent | At venue | Read → result |
|---|---|---|---|---|---|
| Refused at recheck (edge gone) | 22 | 200 ms (max 316) | — | — | 83 ms to refusal |
| Sent; first leg missed | 9 | 400 ms (max 794) | 52 ms (max 156) | 257 ms | 306 ms (max 408) |

Before the restart, sent orders took 54 ms from read to send and then 510 ms in
the simulator (0.5 s delay). Edges were visible for 650 ms (median) and all
missed.

### Findings

1. **The gaps are short.** A median edge lasts 200 ms (refused) to 400 ms (sent),
   and none lasted past 0.8 s. Nearly every one is gone by the next price change on
   either venue.
2. **Most opportunities die during the recheck.** 22 of 32 were gone when the
   recheck re-read the books, 60–110 ms after the scan. The edge really had closed:
   skipping the recheck would only have sent an order at a price that no longer existed.
3. **The no-change shortcut never fires on this market.** It skips the reprice only
   when no book has changed since the scan. The Kalshi BTC book updates every few
   milliseconds; it was 0–16 ms old in 31 of 32 scans. So every recheck repriced.
4. **Sent orders miss at the venue, not in our code.** Our processing from read to
   send is 35–80 ms. The paper venue delay (250 ms) used the rest. All nine Polymarket
   US first legs found their price gone. The price on the leg we hit moved sooner
   than the edge as a whole closed (400 ms).
5. **The lagging-venue rule always picks Polymarket US.** Kalshi's book is always
   the freshest, so the Polymarket US leg goes first whenever the books' ages differ
   by more than 50 ms. Otherwise the thinnest book goes first, which here was also
   Polymarket US.
6. **A stale feed is caught safely.** At 22:01 UTC the Polymarket US feed lagged
   about 2 s. The trader refused that order before sending, and resumed one second later.

### Network and venue costs (separate probes, 30 Nov – 1 Dec)

| Measurement | Kalshi | Polymarket US |
|---|---|---|
| Order acknowledgement (live, from this PC) | 0.12–0.31 s | 0.14–0.41 s, median ≈ 0.24 s |
| Network round trip (TCP) | 34–48 ms | 17–60 ms |
| Feed delay (venue timestamp → receipt, after clock sync) | median 5 ms (±20 ms clock error) | median 51 ms, p90 80 ms |
| Request on a new connection vs. a kept-open one | 113 ms vs 35 ms | — |
| Request after 45 s idle, before → after warm-up | 111 → 56 ms | 96 → 67 ms |
| Hosting | AWS us-east-2 (Ohio), EC2 | behind Cloudflare (Austin edge); origin unknown |

- **Connection reuse:** the HTTP client dropped idle connections after 5 s, while
  the venues keep them open 60–120 s or more. So most orders paid for a new
  connection first. Live runs now keep connections open for 5 minutes and send a
  light warm-up read every 30 s (`warm_seconds`).
- **Clock:** the PC clock was 1.69 s slow before the first sync, and about 0.25 s
  off again within a day. Feed-delay figures that compare venue and local clocks
  are only as good as the last sync.

### Processing costs

- Book read to scan record, before the restart: about 95 ms. Moving route
  diagnostics after the orders took them off the order path; read to send is now
  35–80 ms.
- Scan records averaged 11.5 KB, of which 9.5 KB (83%) was book snapshots, and 84% of
  scans repeated the previous prices. Now books are kept only for a selected basket,
  and a repeated scan is recorded at most every 10 s.

## What would change the result

- **A server near the venues.** Kalshi runs in AWS us-east-2. A host there should
  cut the Kalshi round trip from 34–48 ms to a few milliseconds. Polymarket US's
  origin is unknown; measure from candidate regions before choosing. To reach
  edges of 200–400 ms, read → result has to fall to about 100–150 ms.
  Acknowledgements of about 250 ms from home cannot do that.
- **Wired Ethernet** instead of Wi-Fi: a small, cheap gain that takes out jitter
  spikes (one 148 ms spike was seen against a 65 ms baseline).
- **A more frequent clock sync** (admin), so feed-delay and lag measurements stay
  meaningful.
- **A faster recheck** only helps if the market really goes quiet between scan and
  send. On this market it does not, so the recheck mostly confirms that the edge has gone.

## Limitations

- Small sample: 39 opportunities from one afternoon and evening, one series.
- The paper fill model is a fixed delay followed by a book check. It ignores queue
  position, partial fills and any price improvement. Live acknowledgement times vary
  0.12–0.41 s around the medians used.
- `edge_visible_ms` ends at the next recorded scan without the edge. Scans run as
  books update, so it can overstate the edge's life by up to one scan interval.
- `polymarket_feed_ms` includes the clock offset at the time (about 0.25 s by the
  evening). It is shown but not used in the findings.
