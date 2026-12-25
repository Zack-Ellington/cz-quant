# The research loop: from idea to live trade and back

How strategies are found, tested, built, run and judged in this repo, and how what
they do in the market feeds the next round of ideas. [AGENTS.md](../AGENTS.md)
governs how changes reach `main`; [design-principles.md](design-principles.md)
governs what the code looks like. This file governs which strategies get built and
what happens to them.

```
 ideas ──> backtest ──> build ──> paper ──> live ──> learning
   ^                                                    │
   └──────────── lessons, leads, dead ends ─────────────┘
```

Each stage ends at a gate. Most ideas should die at the backtest, where they cost
the least.

## Rules that apply everywhere

- **Speed is priced in from the start.** An opportunity only counts if it would
  still exist after our measured latency, and missed baskets are charged their
  measured cost. This is the filter that sank earlier arbitrage attempts, so it
  applies in the first test, not the last.
- **Goals are set before a test or run starts** and never rewritten to fit the
  result. A strategy that misses its goals is fixed, narrowed (a new revision
  with its own goals) or retired.
- **Only settled trades count as results.** Open positions are capital at risk.
- **Failures are kept.** Rejected and retired ideas stay in the bank with their
  reasons, and every live incident becomes a test in the failure library.
- **Agents never trade.** They don't place, cancel or modify orders or move money.
  Trading happens only through strategies the user has approved to run.

## 1. Idea bank

One file per idea, `research/ideas/<id>.yaml`, reviewed through PRs.
`research/ideas/INDEX.md` is generated nightly from the files and never edited by
hand. Numbers live in the ledger and tables; idea files link to them.

```yaml
id: sum-check-unwind          # stable slug; also the branch and pool prefix
title: Buy every outcome of an exhaustive event below $1
claim: >                      # in group X, condition Y occurs N/day, lasts Z ms, worth W after fees
  ...
mechanism: >                  # why the edge should exist (theory, not data)
  ...
falsified_if: [...]           # results that kill it

author: user | agent | agent-on-request | external   # set once, never changed
lineage:                      # earlier ideas this came from; empty if new
  - {idea: <id>, relation: variant | fix | split | merge | inspired-by}
origin:
  kinds: [theory | research | loop-feedback | observation]
  sources: [...]              # required for loop-feedback and external

operational:                  # what the strategy must do to work at all
  venues: [...]
  market_groups: [...]
  legs: ...
  order_type: ...
  latency_budget_ms: ...
  data: ...
  holding: ...
  capital_per_trade: ...
  capital_total: ...
  turnover: ...
  host: ...                   # and whether it fits there
  shared_parts: [...]
  new_parts_needed: [...]

goals:                        # set before the first test
  paper: ...
  live: ...
  scale_when: ...
  kill_when: ...

status:
  stage: idea | backtest | build | paper | live | scaled | retired | rejected
  since: YYYY-MM-DD
  owner: agent | user
  decision_log: [...]         # one dated line per gate decision
evidence:                     # links only: pools, tables, PRs, reports
  ...
lessons: [...]                # short findings, written when something surprises us
```

### Fields
- **`author`** is who generated the idea:
  - `user`: proposed by the user in their own words.
  - `agent`: an agent, unprompted.
  - `agent-on-request`: an agent, because the user asked for ideas. The request is quoted in `sources`.
  - `external`: taken from outside work. A source is required.
- **`lineage`** is which earlier ideas it came from:
  - `variant`: same mechanism, different market, venue or settings.
  - `fix`: revives a rejected or failing idea with a specific change.
  - `split`: one part of a broader idea.
  - `merge`: combines earlier ideas.
  - `inspired-by`: shares an insight but not the mechanism.

  An idea whose lineage points at a rejected idea must say what changed since that rejection.
- **`origin`** is what evidence prompted it:
  - `theory`: reasoning about how the market works.
  - `research`: a study in the repo.
  - `loop-feedback`: the loop's own results. The run must be named.
  - `observation`: noticed, not yet measured.
- **`operational`** screens ideas early (a latency budget below our measured speed, or a missing venue or feed, gets flagged before work starts). It's also the build spec, and it groups ideas that need the same new part.

### Updates

| What | When | By |
|---|---|---|
| New ideas | Weekly batch, plus after surprises (a halt, a big miss, a new market type) | Research agent drafts; the user adds ideas any time |
| Stage and decision log | At every gate | Whoever runs the gate |
| Evidence and lessons | When a run starts, ends or surprises | The agent watching it |
| Index | Nightly | Script |
| Full review | Monthly: retire, re-rank, prune ideas stalled 30+ days | Agent proposes, user approves |

## 2. Historical test (backtest)

Answers how often, how long, how much and how stable, at our real speed and cost.

### Two tiers of data
- **Tier 1, candles and listings:** one-minute history, for example `sum_history.py`.
  - Screens for frequency, market groups and rough size.
  - Can reject an idea, never approve one.
- **Tier 2, our tick tape:** raw order-book snapshots and deltas with exchange and arrival timestamps, recorded by the tape recorder.
  - Only Tier 2 results can pass an idea to build.
  - Ideas needing markets we don't record yet wait as `awaiting tape`.

### Procedure
1. Fix `claim`, `falsified_if` and `goals` first. Changes made after seeing results are new revisions, each with its reason.
2. Write the opportunity as a detector function: book state in, opportunity or nothing out. The strategy imports the same file later.
3. Replay with real costs:
   - our measured latency distribution, by market group
   - exact fees at the filled size
   - only the depth resting when the order would arrive
   - measured miss cost for partial baskets
   - depth we take is gone for the rest of that gap
4. Choose settings on earlier data; judge on later data.
5. Break results down by market group, time of day, days to settlement and month.

### Default pass bar
Ideas may tighten it in `goals`.

| Check | Pass |
|---|---|
| Sample | ≥ 200 opportunities across ≥ 5 market groups or ≥ 30 events |
| Span | ≥ 4 weeks of tape; no week supplies > 40% of profit |
| Survival | ≥ 60% still present after our measured latency |
| Net value | Expected profit per opportunity > 0 after fees, depth and misses; lower end of a bootstrap 90% interval > 0 |
| Return | Projected APR per capital-day ≥ 8% (5% risk-free plus margin), counting capital locked to settlement |
| Out of sample | Later data within half of the earlier result |

### Verdicts and outputs
- **Verdicts:**
  - `pass`: to build, with the measured numbers written into `goals`.
  - `reject`: reason recorded.
  - `narrow`: forward only in the groups where it works.
  - `await data`: with a date to look again.
- **Reports:** `research/backtests/<idea>/<date>.md`.
- **Tables:** replay figures are added to the shared tables.

## 3. Build

Mostly assembly. The detector is the new part.

- **Start from the template:** every strategy copies `strategies/_template/`, which contains:
  - `detector.py`, `sizing.py`, an engine with hooks, config, presets (paper, dry-run, live)
  - tests, a README (Claim / How to run / How it can fail) and an `idea.yaml` link

  It carries every live fix: per-order live recording, Kalshi price format, sell-back after a refused leg, the reconcile loop, and halt rules.
- **The detector moves, it isn't rewritten.** Replaying the backtest's tape through the strategy must find exactly the backtest's opportunities. If the detector changes, the backtest is rerun.
- **Shared parts are used, never copied.** A missing part (a venue adapter, a feed, resting orders) is built in czquant as its own PR first.
- **Required tests:**
  - detector parity
  - all three modes (dry run sends nothing; pool mode is enforced)
  - the failure-replay library
  - money rules
  - ledger agreeing with a fake venue
- **Deploy kit:** `deploy/<strategy>/` holds a runner, systemd units and install/rollback scripts.
- **Done when:** tests pass, parity is confirmed, the README is complete, the paper deploy installs and rolls back, the PR is merged, and the idea is at `paper`.
- **One build at a time,** unless two share no new parts.

### Failure-replay library
One test per real incident, with its date and story. Every strategy runs all of them.
- 2026-12-21: paper-only basket recording crashed live pools.
- 2026-12-21: price `"0.2"` refused; filled leg stranded; trader crashed.
- 2026-12-21: no recovery for one-sided positions across restarts.
- 2026-12-21: manual sale hid the basket's legs; cleared halt returned on restart.
- Also: uneven fills, unclear send errors, stale feeds, money limits.

## 4. Paper and 5. Live

- **Paper:** live markets with simulated fills at measured latency (`TimedPaper`). It must meet the backtest's predictions within the margins in `goals`. A gap between paper and backtest is itself a lead for the idea bank.
- **Live:**
  - its own venue subaccount and pool, small fixed capital, dry run first
  - account monitor, halts and the reconcile loop on
  - hourly watcher reports
- **The user decides:** going live, capital, scale-ups, deploys and restarts, clearing halts, retiring.

## 6. Learning

### What it reads
Only records the system already writes:
- the ledger
- basket, unwind and reconcile records
- opportunity and reject records
- the account monitor
- the tape
- incidents (commits, PRs, check reports)
- the backtest's predictions

### Three speeds
- **Nightly (code):** rebuild the shared tables (survival by group and gap age, fill rates, miss cost, latency per stage). Live strategies reload them. A change that would move a live gate past a set amount waits for the user's OK.
- **Weekly (agent drafts, user decides):** a scorecard per strategy in `research/scorecards/<strategy>/<week>.md` with:
  - predicted vs paper vs live
  - the gap broken into measured causes (frequency, speed, depth, fees)
  - settled vs open
  - incidents
  - a recommended decision
- **Monthly (agent proposes, user approves):** method review in `research/reviews/<month>.md`:
  - backtest accuracy across strategies, and recalibrating thresholds if they're biased
  - gate accuracy
  - idea yield by origin and author
  - bank review

### Decisions

| Decision | When | Who |
|---|---|---|
| Scale | Live goals met over the required settled trades; no open incidents | User approves the next capital step |
| Hold | In range, not enough settled trades | Nobody |
| Fix | A measured cause code can address | Agent builds; user approves the deploy |
| Narrow | Works only in some groups or conditions | Agent proposes; user approves |
| Retire | Kill rule hit, or no improvement after a fix | User approves |

### Closing the loop
Each pass writes three things back to the idea bank:
- **lessons:** added to the idea's `lessons`.
- **leads:** draft ideas with `origin: loop-feedback`, the run as source, and `lineage` to the strategy.
- **dead ends:** checked against every new draft.

Scorecards with fewer settled trades than the goals require say "not enough data" instead of giving a verdict.

## Agents and infrastructure

### Code or agent
Routine work runs as code on timers; agents handle judgment.

| Code (systemd timers on the VM) | Agents (Claude Code sessions) |
|---|---|
| Tape recorder, nightly tables, settlement, account monitor and halts, index, exports, backtest replays | Idea drafting, backtest design and interpretation, builds and fixes, scorecards, monthly review, incident diagnosis, hourly run summaries |

### Shared state
Agents hand work to each other through the repo (ideas, reports, scorecards, code) and the ledger (trades, tables), never through messages alone. An idea's `status.stage` is the work queue.

### The agents

| Agent | Runs | Produces | User's gate |
|---|---|---|---|
| Research | Weekly, and on request | A PR of idea drafts and revisions | Merging = approved for backtest |
| Backtest | When approved ideas wait | Detector, report, verdict | Confirming passes |
| Build | One at a time | Strategy PR, shared-part PRs (code-reviewed) | Merging |
| Run watcher | Hourly, per paper/live strategy | Check reports, diagnoses, fix branches | Deploys, restarts, halts |
| Learning | Weekly and monthly | Scorecards, reviews, lessons, leads | Scale, narrow, retire |
| Coordinator | On demand | Loop status; collects decisions | — |

### Where things run
- **VM:** traders, monitors, tape recorder, nightly tables, settlement.
- **Laptop:** backtest replays and heavy analysis.
- **Agent sessions:** desktop app at first; the weekly agents may move to cloud scheduled tasks once the loop is proven.
- **GitHub:** PRs as the approval channel, CI for tests.

### The user approves
- ideas to backtest
- backtest passes
- merges
- going live and capital
- scale-ups
- live deploys and restarts
- clearing halts
- retiring
- large table-driven changes to live gates

### Hard limits on every agent
- no orders or money movement
- venue keys stay on the VM, never printed or copied
- AGENTS.md git rules
- no editing `goals` once a test or run has started
- every incident becomes a test

## Build order

1. Tape recorder (VM).
2. Strategy template and failure-replay library.
3. Idea bank: format, index script, and the sum-check idea as the first entry.
4. Extended shared tables: fill, miss cost and latency alongside `survival.json`.
5. First scorecard: sum-check, once it has settled trades.
6. Research and backtest agents on a weekly cycle (start with 3 to 5 ideas a week).

Steps 1 and 2 are independent and were started in parallel on 2026-12-21. The
template, shared basket engine (`czquant/basket.py`) and failure-replay library
(`czquant/replay.py`) are in PR #54; the tape recorder is in progress.
