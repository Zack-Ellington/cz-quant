# Working in this repo: branches, commits, PRs and tests

Rules for every agent (Claude, Codex, others) and person changing this repo. They
exist because work used to pile up for weeks as uncommitted changes on whatever
branch happened to be checked out, mixing unrelated strategies and shared-library
changes, and had to be untangled by hand. Follow them without being asked.

[docs/design-principles.md](docs/design-principles.md) governs *what* the code
should look like. This file governs *how* changes reach `main`.

## The one rule

**One topic per branch, one branch per PR, committed as you go.** A topic is one
thing a reviewer can judge on its own: a strategy feature, a bug fix, a study, a
czquant change. If you cannot describe the branch in one PR title without "and",
it is two topics.

## Before you change anything

Run `git status` and `git branch --show-current` first, every session.

| You find | Do this |
|---|---|
| Clean tree, on `main` | Pull, then create a topic branch (below). |
| Clean tree, on a topic branch that matches your task | Continue on it. |
| Clean tree, on a branch about something else | Switch to `main` (or the right base) and branch off. Never add your work to an unrelated branch. |
| Uncommitted changes you did not make | Stop. Do not commit, stash, revert or build on them. Tell the user what is there and ask. |
| Uncommitted changes from your own earlier work | Commit them to the branch they belong to before starting anything new. |

## Branches

- **Name:** `<area>-<topic>` in lowercase with hyphens, where area is the strategy,
  package or study: `cross-market-hedging`, `kalshi-unwind-gap-gate`,
  `czquant-paper-resting-orders`, `research-btc-latency`. Agent tools may add their own
  prefix (`claude/`, `codex/`); keep the rest of the name descriptive.
- **Base:** branch from an up-to-date `main`:
  `git fetch origin && git switch -c <name> origin/main`.
- **Stacking:** only when the work truly needs code from an unmerged PR. Branch from
  that PR's branch, open your PR against it (not `main`), and write `Stacked on #N`
  in the PR body. Keep stacks short (two or three deep); prefer waiting for a merge
  or moving the shared piece into its own small PR.
- **New topic mid-task:** if the work turns into something else (a bug found in
  passing, a study, an unrelated fix), commit what you have, then start a new branch
  for the new topic from `main`. Do not let it ride along.
- **Long-lived experiment branches** are not allowed. Live-run fixes go into small
  PRs to `main` as they are found, not onto a session branch that grows for weeks.

## Commits

- Commit whenever a step works and its tests pass: at least once per working
  session, and always before you stop. Never end a session with uncommitted work.
  If it is unfinished, commit it on its branch with a `WIP:` subject and say so.
- New files are part of the change: `git status` must show nothing untracked that
  belongs to your topic.
- Subject: `<area>: <what changed>` in the present tense, under ~72 characters, like
  the existing history (`cross-market: stream Kalshi books with sequence recovery`).
  The body says why, and records measurements or run evidence when they motivated
  the change.
- Stage files by name (`git add path ...`). Do not use `git add -A` or `git add .`
  in a tree that may hold other work.
- Never commit secrets (`.env`, keys), run directories (`runs/`), private experiment
  configs (`experiments/*`), downloaded data or ledgers. `.gitignore` covers most of
  these; check `git diff --cached --stat` before committing.

## Shared code (`packages/czquant`)

Strategies are independent; czquant is shared, so changes there need more care.

- A czquant change used by one strategy goes in that strategy's PR, in its own
  commit (`czquant: ...`) with czquant tests.
- A czquant change used by several strategies, or that changes behavior other
  strategies rely on, gets its own PR first. Strategy PRs stack on it.
- Run the czquant tests **and** the tests of every strategy that imports what you
  changed.

## Pull requests

**When to open one:** as soon as the branch holds one coherent, tested change. Push
the branch and open the PR the same session. For work that will take more than a
day, open a draft PR early so it is visible.

**Size:** aim for something a reviewer can read in one sitting. Split mechanical
moves or renames from behavior changes.

**Body:**

```
## Summary
What changed and why, in a few sentences.

## Changes
- Bullet per notable change; name new config parameters and their defaults.

## Testing
- Commands run and their result (e.g. `strategies/cross-market-polymarket: uv run pytest -q` 250 passed).
- Paper or live runs used as evidence, with dates.

## Risk
Paper only / touches live order path / changes ledger schema / none.

Stacked on #N   (only if it is)
```

**Rules:**

- Agents never merge PRs and never enable auto-merge unless the user asks.
- Agents never force-push a branch that has an open PR unless the user asks.
  Rebase locally, or add commits.
- Changes that touch the **live** order path (`czquant.live`, venue adapters, a
  strategy's live mode) must say so under Risk, and must not change live behavior
  silently behind a paper-only flag.
- After a base PR merges, retarget stacked PRs to `main` (`gh pr edit N --base main`)
  and rebase them if GitHub shows conflicts.
- Resolve merge conflicts on the topic branch (merge or rebase `main` into it),
  run its tests again, and push. Never resolve them by dropping someone else's change.

## Tests

CI (`.github/workflows/broker.yml`) runs, in each project of its matrix:

```
uv sync --locked
uv run pytest -q
uv run basedpyright
```

Run the same three commands locally, from each project directory your change
touches, before every push. A project is any directory with its own
`pyproject.toml` (`packages/czquant`, each `strategies/*`, `scripts/cross-market-monitor`,
`research/draftkings`). If you change czquant, also run the strategies that use it.

- **New behavior needs a test.** New modules get a `tests/test_<module>.py`;
  new config parameters get validation tests; a new paper fill policy gets tests
  for fills, fees and cancels.
- **Bug fixes need a regression test** that fails without the fix.
- **No network in tests.** Use fakes or recorded fixtures for Kalshi, Polymarket
  and other venues. Tests must not need `.env` or keys.
- **Timing-sensitive tests** (latency, websockets, threads) must leave generous
  margins. If a test fails once and passes on rerun, say so in the PR and fix or
  mark it; do not ignore it.
- A new project that should be checked must be added to the CI matrix in the same PR.
- `uv.lock` changes only when dependencies change; commit it with the
  `pyproject.toml` change that caused it.

## Studies and research

- Analysis scripts that read run data live beside the strategy they study
  (`strategies/<name>/gap_study.py`) or under `research/<topic>/`.
- Findings worth keeping get a write-up (`research/<topic>/README.md` or
  `<STUDY>.md` beside the script) with the date, data location and conclusions.
- Raw data and run outputs stay outside the repo (`~/czquant-runs/`); commit only
  small, curated CSVs that a write-up cites.
- A study is its own topic: its own branch and PR, not part of a strategy change.

## Worktrees and local clutter

- Use `git worktree` for parallel work, under `.claude/worktrees/` (ignored) or
  outside the repo. Remove a worktree (`git worktree remove <path>`) once its
  branch is merged or abandoned.
- Local-only tool config (`.claude/settings.local.json`, `.claude/launch.json`)
  stays uncommitted.

## Finishing a session: checklist

1. `git status` is clean, or what is left is explained to the user.
2. Every commit is on the branch for its topic.
3. The branch is pushed, and its PR exists and describes the change, the tests
   run and the risk.
4. Tests and basedpyright pass in every touched project.
5. Stacked PRs say what they are stacked on.
