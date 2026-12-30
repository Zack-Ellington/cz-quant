# strategy-template

The starting point for every new Kalshi basket strategy. Copy it with
`strategies/new-strategy.sh <strategy-id>`, then change `detector.py` and `sizing.py`.
Execution comes from czquant's shared basket engine (`czquant.basket`), so the new
strategy starts with every fix from the sum-check trader's live runs, and runs the
shared failure-replay tests (`czquant.replay`) from day one.

The template ships a working example, the Kalshi sum check, so it runs end to end.
Replace the Claim and the rule with your own.

| File | What it is |
|---|---|
| `detector.py` | the rule: book state in, opportunity (legs, side, prices) or None out. Backtests import it. |
| `sizing.py` | per-event cap, pool share, order cap and the APR test |
| `strategy.py` | config, flags, universe and the engine wiring; override `Engine.repair` for another repair policy |
| `presets/` | `paper`, `dry-run`, `live` |
| `idea.yaml` | `idea:` points to the write-up this strategy tests |
| `tests/` | detector and sizing tests, and `test_replay.py`, which runs every shared incident |

## Claim

*Example (replace):* in a Kalshi event where exactly one outcome wins, the YES legs
sometimes sum to less than $1 (or the NO legs to less than $(n - 1)) after fees, by more
than a 5% risk-free return to payout. Buying every leg locks that in.

## How to run

```bash
uv sync
uv run czquant pool my-strategy-paper --venue kalshi --cash 1000
export CZQUANT_PORTFOLIO=my-strategy-paper
uv run python strategy.py --preset paper --event KXEXAMPLE-26DEC31 --duration 60
```

- `--preset paper`: a paper pool; fills against Kalshi's public books.
- `--preset dry-run`: a live pool; every order is built and recorded, none sent.
- `--preset live`: real orders. Needs a live pool and `KALSHI_API_KEY_ID` /
  `KALSHI_PRIVATE_KEY_PATH` exported (see `.env.example`).

The pool's mode must match the preset, or the engine refuses to start. Every config
field is a flag (`--help` lists them); `--hold-trade <id>` keeps a trade's one-sided legs
instead of selling them back. A file at `--kill-file` halts new trades.

Before pushing: `uv run pytest -q` and `uv run basedpyright` here.

## How it can fail

The shared engine handles these, and `tests/test_replay.py` checks each one:

- **A leg misses or fills less than the others.** The basket keeps its complete sets and
  sells the rest back at no worse than break-even minus `--unwind-slippage`, up to
  `--unwind-attempts` tries. What cannot be sold stays open.
- **A leg is refused (4xx).** It counts as zero filled; the filled legs are sold back.
- **A send fails unclearly (timeout, 5xx, 429).** The leg may have filled, so the trader
  stops without selling anything. Check the account monitor before restarting.
- **A restart with one-sided legs open.** The reconcile loop sells them back every
  `--reconcile-every` seconds, except trades named with `--hold-trade`.
- **Stale or silent books.** Entries are refused when the stream lags more than
  `--max-feed-lag` or a book is older than `--max-book-age`.
- **A full basket settles at a loss.** The trader halts. Clear the halt in the ledger
  after review (`halt_cleared` with the halt's record ID); it does not come back.

Strategy-specific ways to lose money, which you must write here for your rule:

- *Example:* an event that is not exhaustive (no listed outcome wins) loses every leg.
  The template trades only events you list with `--event`; check the rules first.
- *Example:* fees or depth make small gaps unprofitable; `--min-net` and the APR band
  reject them.

## Adding a failure case

When a live run finds a new failure, add it to `packages/czquant/src/czquant/replay.py`
as one function with `@incident("YYYY-MM-DD", "one-line story")`. Every strategy built
from this template then runs it.
