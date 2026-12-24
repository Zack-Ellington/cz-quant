# Working in this repo: branches, commits, PRs and tests

Rules for every agent (Claude, Codex, others) and person changing this repo. They
exist because work used to pile up for weeks as uncommitted changes on whatever
branch happened to be checked out, mixing unrelated strategies and shared-library
changes, and had to be untangled by hand. Follow them without being asked.

[docs/design-principles.md](docs/design-principles.md) governs *what* the code
should look like. This file governs *how* changes reach `main`, and how code
reaches the cloud VMs that run it ([Cloud VMs](#cloud-vms)).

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

A separate `czlint` job checks the repository rules (CI coverage, type-check scope,
imports between projects, czquant's private interface, line endings, suppressions); see
[tools/czlint](tools/czlint/README.md). Run `uv run --project tools/czlint czlint` before
pushing. Its only exceptions are entries in `tools/czlint/allowlist.toml`, each with a reason.

CI also runs ruff (one repo-wide `ruff.toml`; run `uvx ruff@0.17.8 check .`), and in active
projects deptry (`uv run deptry .`) and, in czquant, import-linter (`uv run lint-imports`).
Active projects are type-checked at basedpyright `standard`, tests included.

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

## Cloud VMs

Strategies run unattended on cloud VMs (GCP, Debian, reached by `ssh`). A VM used to
get its code as a git bundle with uncommitted working files unpacked on top, so
nobody could say which code a run had used, and fixes made on the VM existed nowhere
else. These rules make every VM run traceable to a commit on GitHub.

### Code reaches a VM through git only

- **Everything that is code or configuration comes from a clone of this repo:**
  strategy and trader code, czquant, scripts, ledger and export tools, portfolio and
  trader configs, systemd units, run and setup scripts. On the VM:
  `git clone https://github.com/Zack-Ellington/cz-quant.git`, then check out the
  commit to run. The repo is public, so the VM needs no GitHub credentials.
- **Never** copy code or config to a VM with `scp`, `rsync`, `tar`, a git bundle, a
  patch or a paste, and never edit tracked files on the VM. Doing any of these means
  the running code exists nowhere else.
- **Deploy only pushed commits.** Prefer `main`. A paper trial may run a PR branch
  if its PR is open. Run a fixed commit (`git switch --detach <sha>`), not a branch
  tip that can move under a running service.
- **Deploy kits live in the repo**, under `deploy/<run>/` (units, `run.sh`, setup and
  export scripts), and reach the VM by the same clone. Shell scripts, units and timers
  must have LF line endings. The kit in `~/czquant-runs/vm-sum-unwind/` predates this
  rule: it bundles uncommitted files, so move it into the repo before its next deploy.
- **Install from the lockfile:** `uv sync --locked` in each project the run uses,
  then `uv run pytest -q` there before starting anything.

### What is not in git, and how it gets there

- **Secrets** (`.env`, API keys, private keys) are the only files copied by hand,
  with `scp`. Keep them outside the checkout (for example `~/keys/`) with mode `600`.
  Never commit them, print them, put them in logs, or paste them into chat or PRs.
- **Private values** that must not be public (account sizes, live portfolio limits)
  go in that env file or a config outside the checkout. The committed config reads
  them from there. Never put them in the repo, which is public.
- **Host addresses and usernames** stay in local, uncommitted files (`vm-host.txt`
  in the run's kit folder under `~/czquant-runs/`), not in committed files.
- **Ledgers and run output** are made on the VM by committed code and never go into
  git. Bring them back with the run's export or pull script into
  `~/czquant-runs/`.

### Before starting or changing a run

1. `git -C <checkout> status --porcelain` must print nothing, and
   `git rev-parse HEAD` must be a commit that exists on GitHub. Run scripts should
   refuse to start otherwise.
2. Record the commit: the run writes `git rev-parse HEAD` into its run directory or
   first log line. Say in the PR or report which commit ran, on which VM, from when.
3. **If the VM checkout has uncommitted changes, stop.** Do not reset, stash,
   overwrite or build on them. Tell the user. To keep them, copy the diff back
   (`git diff > vm.patch`, then `scp` it to the PC), apply it to a topic branch, and
   push and deploy that branch like any other change.

### Fixing something found on the VM

Make the fix on the PC on a topic branch, with a test, and push it. Then on the VM:
`git fetch` and `git switch --detach <sha>`, `uv sync --locked`, run the tests, and
restart only that run's services. No GitHub write credentials go on a VM, so
nothing is committed from there.

### Ledgers, portfolios and isolation

- **One directory per run**, holding its own checkout and runs folder
  (`~/<run>/cz-quant`, `~/<run>/runs`), with its own venvs. Never share a checkout
  between runs, because updating it for one run changes the code under the other.
- **Each run has its own ledger path and portfolio name**, set in its committed
  config. Never point two runs at one ledger, and never copy the PC ledger to a VM or
  back over it.
- **Never delete, reset, overwrite or migrate a ledger or portfolio without asking.**
  Copy the ledger (`sqlite3 <ledger> ".backup <copy>"`) before any schema change or
  any deploy that touches ledger code.
- **Leave other runs alone.** List what is running first
  (`systemctl --user list-units 'czq-*' 'sum-*' --state=running`, plus `ps`).
  Stop and restart only the units your task covers, by unit name. Never use
  `pkill -f`/`killall` with a broad pattern: a pattern that also matches the ssh
  command kills your own session.

### Live trading and the VM itself

- Agents never start, restart, fund or change the config of a **live** trading
  service unless the user asks for that action in the current session. Paper
  services may be restarted when the task is about them.
- Creating, resizing, stopping and deleting VMs, firewall rules and billing belong
  to the user. Agents do not change them.
- Report VM work in the PR or to the user: which VM, which commit, which services
  were stopped or started, and where the run's output is.

## Finishing a session: checklist

1. `git status` is clean, or what is left is explained to the user.
2. Every commit is on the branch for its topic.
3. The branch is pushed, and its PR exists and describes the change, the tests
   run and the risk.
4. Tests and basedpyright pass in every touched project.
5. Stacked PRs say what they are stacked on.
6. If you touched a VM: its checkout is clean and at a pushed commit, and you have
   told the user which commit is running there and which services you changed.
