# Polymarket US vs Kalshi: a year of cross-venue gaps in slower markets

Study run 2026-12-09 with `history_study.py`. Data: `~/czquant-runs/history-study/`
(`pairs.json`, `minutes/`, `episodes.csv`, `summary.json`, `clean_stats_*.json`).

## Question

Do the slower markets (Fed decisions, CPI, jobs reports, championship futures, pre-game NFL/NBA
lines) offer cross-venue gaps that last long enough to take without a speed race? How many were there
over the past year, how long did they last, and what would they have paid?

## Method

1. **Matching.** Polymarket US's full catalog (300,000+ closed events) is too large to list, so each
   Kalshi event of the past year was turned into its Polymarket US slug and looked up. Outcomes were
   matched one to one: Fed outcome names, CPI/jobs strikes ("Above 0.2%"), team names. Ambiguous team
   names were skipped rather than guessed.
2. **Prices.** Polymarket US `/v1/price-history` gives its best YES ask and NO ask (1 − YES bid) about
   once a minute. Kalshi one-minute candlesticks give yes bid/ask, carried forward between candles.
3. **A gap** is a minute where buying YES on one venue and NO on the other costs less than $1 after
   both venues' taker fees:
   - Kalshi: 0.07 × the series multiplier × p(1 − p).
   - Polymarket US: the market's own coefficient × p(1 − p). The coefficient is 0.11 on macro markets.

   An **episode** is a run of consecutive gap minutes in one direction. A gap of up to 3 minutes is
   bridged.
4. **Windows** end one minute before the event: the Fed decision, the data release (Kalshi closes
   there), or game start. Games use the 48 hours before start.
5. **Data cleaning.**
   - Each episode's first minute (its entry) must have healthy books on both venues:
     - The spread on each venue is above zero and at most 10¢.
     - Polymarket US's spread was healthy for the 5 minutes before.
     - It is more than 1 hour after Polymarket US's first quote.
   - **Outliers** are counted separately and left out of the main numbers:
     - the entry edge is over 10¢ (stray or fat-finger quotes),
     - the entry falls within 24 hours of the market's listing, or
     - Kalshi's last quote is over 60 minutes old.
6. **Profit** assumes 100 contracts per episode, entered at the first gap minute and held to
   settlement. There is no history of book depth, so size is an assumption. Current books show
   100–10,000 contracts at the top. APR is the entry return annualized over the days left until
   settlement.

## Coverage

| Market type | Events | Pairs | Period with data on both venues |
|---|---|---|---|
| NBA games (48 h pre-game) | 924 | 922 | Dec 2025 – Dec 2026 |
| NFL games (48 h pre-game) | 290 | 291 | Dec 2025 – Dec 2026 |
| Championship futures (2027 NFL, NBA, NHL) | 3 | 85 | Jun 2026 – now |
| Jobs (payrolls, unemployment) | 11 | 57 | Jul 2026 – now |
| Fed decisions | 9 | 44 | Apr 2026 – now |
| CPI (headline/core, MoM/YoY) | 4 | 37 | Nov 2026 only |

These gaps in coverage come from Polymarket US's history, not from the study:
- **CPI:** Polymarket US first listed it for November 2026.
- **Macro markets** began on Polymarket US in April–July 2026.
- **Championships:** past seasons' Polymarket US events cannot be retrieved, so these are the open
  2027 seasons over their history so far. MLB 2027 didn't match.
- Upcoming Fed meetings (Jan–Apr 2027) and the December jobs report are included up to today.

## Results (gap of 1¢ or more per set after fees, cleaned)

| Market type | Episodes | Pairs with one | Median length | 90th pct length | ≥5 min | ≥60 min | Median edge | Median days to settle | Median APR |
|---|---|---|---|---|---|---|---|---|---|
| Championship futures | 961 | 67 / 85 | 11 min | 427 min | 70% | 30% | 1.6¢ | 301 | 2% |
| Jobs | 207 | 32 / 57 | 9 min | 116 min | 64% | 20% | 1.4¢ | 14 | 59% |
| Fed decisions | 97 | 21 / 44 | 13 min | 160 min | 64% | 23% | 1.5¢ | 39 | 17% |
| CPI (one month) | 37 | 19 / 37 | 22 min | 1,052 min | 70% | 41% | 1.4¢ | 28 | 22% |
| NBA games | 28 | 15 / 922 | 1 min | 17 min | 25% | 4% | 3.3¢ | 1.1 | 1,255% |
| NFL games | 0 | 0 / 291 | – | – | – | – | – | – | – |

**Expected profit at 100 contracts per episode**, counting only episodes that lasted 5 minutes or more
(shorter ones are races):

| Market type | Profit | Capital used | Return on capital | Typical hold |
|---|---|---|---|---|
| Championship futures | $1,410 | $65,490 | 2.2% | ~10 months |
| Jobs | $255 | $12,945 | 2.0% | ~2 weeks |
| Fed decisions | $126 | $6,074 | 2.1% | ~5 weeks |
| CPI (one month) | $48 | $2,552 | 1.9% | ~4 weeks |
| NBA games | $21 | $679 | 3.1% | ~1 day |
| **Total** | **~$1,860** | | | |

The capital column adds up every entry, but most of it can be reused as markets settle. Still, the
futures capital is locked for close to a year.

**Lower and higher thresholds.** These are cleaned episode counts at each gap size:

| Market type | Above 0¢ | ≥1¢ | ≥2¢ |
|---|---|---|---|
| Championship futures | 2,031 | 961 | 547 |
| Jobs | 660 | 207 | 76 |
| Fed decisions | 337 | 97 | 40 |
| CPI | 226 | 37 | 12 |
| NBA games | 44 | 28 | 18 |
| NFL games | 1 | 0 | 0 |

**Excluded as outliers (≥1¢ threshold):**

| Market type | Edge over 10¢ | Within 24 h of listing | Stale Kalshi quote |
|---|---|---|---|
| Championship futures | 128 | 0 | 464 |
| Jobs | 64 | 53 | 14 |
| Fed decisions | 5 | 12 | 7 |
| CPI | 12 | 94 | 0 |
| NBA games | 6 | 48 | 0 |

The largest raw gaps (35–70¢) all fall on Polymarket US's first days of a market, or on single stray
quotes. One example is a 45–50¢ bid for a 50 bp Fed cut that Kalshi priced at 1–2¢.

## What the data says

- **NFL pre-game lines show no tradeable gaps.** Across 291 games there was one episode above zero,
  worth 0.6¢. NBA games had a few, but most lasted a single minute: races, not resting opportunities.
- **Macro and futures gaps are real but small.** The typical gap is 1.4–1.6¢ per set after fees, and
  60–70% of them last 5 minutes or more. That's long enough for the existing trader at a 15-second
  scan interval.
- **Macro gaps don't come from news.** Only 0–8% of macro gaps happened within a day of the release or
  decision. They come from Polymarket US's thinner books drifting from Kalshi in the weeks before.
- **Championship gaps run mostly one way.** 1,484 of 1,553 futures episodes were "Kalshi YES +
  Polymarket US NO", so Polymarket US prices teams' title chances higher than Kalshi. Capital is
  locked for about 10 months, so even long gaps annualize to about 2%.
- **The money is small.** At 100 contracts per episode, a year of macro gaps (Fed, CPI, jobs) earns
  about $430 on roughly $21,000 of entries. Each set returns about 2% and is held 2–5 weeks, which
  works out to roughly 15–60% APR on the capital while it's deployed. Futures add about $1,400 but
  tie up roughly $65,000 for most of a year.
- **Depth is the open question.** Today's Polymarket US macro books carry 100–2,000 contracts at the
  top. If the gaps had similar size, 100 contracts per episode is realistic, and larger sizes would
  walk the book and shrink the edge.

## Caveats

- **Top of book only.** No depth history exists, so profit at size is an assumption.
- **One-minute resolution.** Gaps shorter than a minute are missed or shown as one minute. Two quotes
  in the same minute can still be up to a minute apart, so one-minute episodes are not reliable.
- **Kalshi quotes are carried forward** between candles. Episodes where the last candle was over an
  hour old are excluded; jobs and futures had the most of these.
- **No settlement-rule check.** I matched by name and strike and did not compare the contract
  rulebooks (for example, which CPI print or revision counts).
- **Holding risk is not modeled.** Hold-to-settlement assumes both legs pay as matched; a rules
  difference would turn a pair into a directional bet.
- **Short history.** Polymarket US's macro listings are young (CPI has one month), so the sample is
  small.

## Reproduce

```
python history_study.py pairs   --out ~/czquant-runs/history-study
python history_study.py fetch   --out ~/czquant-runs/history-study --workers 8
python history_study.py analyze --out ~/czquant-runs/history-study --thresholds 0,0.01,0.02
python -c "from pathlib import Path; import history_study as h; h.clean_stats(Path.home()/'czquant-runs/history-study', threshold=0.01)"
```
