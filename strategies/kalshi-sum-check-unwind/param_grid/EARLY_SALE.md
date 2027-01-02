# Selling a basket before its event pays

Run 2027-01-02 on the six-month download ([HISTORY_PLAN.md](HISTORY_PLAN.md)), July 1 to December 27 17:55 UTC.
Data and output: `~/czquant-runs/sum-unwind-history` (`history.sqlite3`, `gaps-safe.pkl`, `sizes.json`, `early-sale.json`).

```
uv run python -m param_grid early_sale --db history.sqlite3 --gaps gaps-safe.pkl --sizes sizes.json --out early-sale.json
```

**Conclusion: do not add a selling rule now.** A complete basket can almost never be sold for more than it pays.
Selling for slightly less to free the cash helped in November and December, but only in two events, and giving up 0.1 cent
a leg removed nearly all of it.

## The rule tested

Sell when what the legs fetch after fees is at least `payout / (1 + hurdle) ^ (days left / 365)`, at two hourly
closes in a row. A hurdle of 0 sells only at the payout or more. Legs without a buyer are kept and counted as worth nothing.

## Each basket on its own

The first basket per event and side at the live settings, up to 20 sets; 613 baskets, 607 of them paying within 7 days.

| Hurdle | Sold | Gained against holding |
|---:|---:|---:|
| 0% | 4 | +$0.39 |
| 5% | 5 | +$0.15 |
| 35% | 8 | -$1.64 |
| 100% | 14 | -$5.07 |

All four baskets that had more than 30 days left could be sold at 35%; of the 607 short ones, four.

## On one $100 pool

APR at the live settings, mean of 30 size draws, with the freed cash used again. Holding matches the earlier search.

| | Jul-Oct | Nov-Dec |
|---|---:|---:|
| Hold | 57.4% | 55.3% |
| Hurdle 0% | 58.0% | 57.4% |
| Hurdle 5% | 58.8% | 64.6% |
| Hurdle 35% | 58.3% | 64.9% |
| Hurdle 100% | 56.8% | 50.3% |
| Hurdle 35%, 0.1 cent worse a leg | 57.7% | 56.3% |
| Hurdle 35%, 1 cent worse a leg | 56.9% | 55.3% |

- **Two events make the Nov-Dec gain.** Every sale at 35% was in the year-end Bitcoin and Ethereum price events
  (`KXBTCY-27JAN0100`, 28 legs, and `KXETHY-27JAN0100`, 18 legs), bought about 46 days before payout.
- **Their prices are in tenths of a cent**, so 0.1 cent a leg across 18 to 28 legs is most of the margin.

## Limits

- Quotes show no sizes, and each sale is assumed to fill whole. A sale that misses a leg leaves a bet instead of a
  locked-in profit, and the events where selling helped have the most legs.
- Only hourly closes are seen. Shorter chances to sell are missed.
- The sale rule was not tuned, but the hurdles were all compared on both periods.

## When to look again

If the trader comes to hold more baskets with a month or more to run. The next step would be to record what a held
basket could be sold for, with sizes, from the live order books. Last-trade prices must not be used: on 2027-01-02 they valued
the held Buffalo vs Miami basket at $45.15 when buyers offered $40.42 before fees.
