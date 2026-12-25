# Compare funded paper trials

Run from the repository root with two or more isolated trial directories.
Each directory must contain a completed Kalshi paper trial in the shared
accounting ledger. This command opens each source read-only.

```sh
uv run --locked --project reports/capacity python reports/capacity/compare.py \
  "$TRIAL_SMALL" "$TRIAL_LARGE" --rate 0.05
```

The JSON reports USD for the observed period only. Dataset, event, window,
sample count, revision, strategy settings and latency must match. Fills count
execution receipts. A trial with open inventory, prepaid balances or pending
reservations has null P&L and makes the comparison ineligible.

Net P&L includes fees and excludes initial funding. Discounted P&L discounts
each trading cash flow to the start of the trial. Capital cost is the return
forgone on the full allocation over that period. Both use the annual effective
rate supplied by `--rate` (default zero) and a 365-day year. Keep these
measurements separate to avoid charging capital twice.
