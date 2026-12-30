# sum-unwind: Kalshi sum check with unwind on a cloud VM

Deploy kit for `strategies/kalshi-sum-check-unwind` on the VM. It reaches the VM only
through a clone of this repo, as `AGENTS.md` ("Cloud VMs") requires.

Two runs, each in its own directory with its own checkout, so deploying one never changes
the code under the other:

| Run | Directory | Ledger and pool | Units |
|---|---|---|---|
| paper | `~/sum-unwind-paper/` (`checkouts/<sha>`, `cz-quant` symlink, `runs/`, `exports/`) | `~/sum-unwind-paper/runs`, `kalshi-sum-check-unwind-v3` | `sum-unwind`, `sum-unwind-{export,settle,survival}.timer` |
| live | `~/sum-unwind/` (`checkouts/<sha>`, `cz-quant` symlink, `live.env`) | `~/runs` (shared with the VM's other live pools), `live-sum-check-kalshi` | `sum-live`, `sum-live-monitor` |

The live run reads the survival table the paper run builds each night
(`~/sum-unwind-paper/runs/survival.json`). Each run logs its deploys in `<dir>/deploys.log`.

## Portfolio selection

Before switching to this version, group each existing pool once in its own
ledger. The paper unit uses portfolio `sum-unwind-paper`. The live unit uses
portfolio `sum-unwind-live`. Both select the existing pools in the table.
Setup checks the selection before it switches the checkout. It cannot provision
a new allocation. For a new paper ledger, follow the
[paper portfolio setup](../../strategies/kalshi-sum-check-unwind/README.md#run-the-service)
with these IDs.

For an existing paper ledger, save the following config outside Git and use
[`czquant portfolios create --config`](../../docs/cli.md) with
`STRATEGY_RUNS_DIR=$HOME/sum-unwind-paper/runs`. A list of existing pool IDs
preserves the balances, holdings, history and pool-specific kill switch.

```yaml
id: sum-unwind-paper
pools: [kalshi-sum-check-unwind-v3]
```

For an existing live mapping the operator uses the corresponding config in
`STRATEGY_RUNS_DIR=$HOME/runs`. Creating this group does not start the service.

```yaml
id: sum-unwind-live
pools: [live-sum-check-kalshi]
```

The ledger determines capital. Remove the old `SUM_LIVE_BANKROLL` entry and
any `--bankroll` flag before the next live deployment.

## Deploying

From Git Bash on the PC, in the uncommitted kit folder `~/czquant-runs/vm-sum-unwind/`
(it holds `deploy.sh`, `pull-vm-exports.ps1` and `vm-host.txt`, the VM address):

```
bash deploy.sh                      # paper run at origin/main
bash deploy.sh --run live 1a2b3c4   # live run at a pushed commit (installs units, never starts them)
bash deploy.sh 1a2b3c4              # a pushed commit
bash deploy.sh origin/some-branch   # a paper trial from an open PR's branch
bash deploy.sh --secret ./kalshi.env=sum-unwind/kalshi.env   # also copy a secret (scp, mode 600)
```

`deploy.sh` copies only secrets. Everything else happens on the VM:

1. Clone `https://github.com/Zack-Ellington/cz-quant.git` into
   `<run dir>/checkouts/<sha>` and detach at that commit.
2. Run `deploy/sum-unwind/remote-setup.sh` from that clone, which
   - stops if the clone has uncommitted changes or the commit is on no branch of origin;
   - live: stops if `sum-live` or `sum-live-monitor` is running, or if `live.env`
     is missing or lacks mode 600 permissions;
   - installs uv with the official installer if it is missing (`UV_VERSION` pins one);
   - runs `uv sync --locked` and `uv run --locked pytest -q` in the strategy;
   - points the run's `cz-quant` symlink at the new clone and logs it in its `deploys.log`;
   - paper: installs and enables the units and timers, and restarts `sum-unwind` only if
     it was running before the deploy;
   - live: installs the units and leaves them stopped. Starting them
     (`systemctl --user start sum-live-monitor sum-live`) is the operator's step;
   - deletes clean checkouts older than the previous one.

If install or tests fail, the symlink does not move and the service keeps running the
old commit. To roll back, deploy the previous commit again.

`run.sh` refuses to start (exit 2, no restart loop) if its checkout has uncommitted
changes or its commit is on no branch of origin. It writes the commit to
`runs/commit.txt`, appends it to `runs/commits.log`, and logs it as the first line.

### First deploy after the bundle kit (2026-12-21)

Before, both runs used one checkout, `~/sum-unwind/cz-quant`, unpacked from a git bundle
plus uncommitted files, and the paper ledger lived in `~/sum-unwind/runs`. The move:

```
bash deploy.sh --run paper <ref> -- --move-paper-runs        # paper ledger and exports move to ~/sum-unwind-paper
# operator: stop sum-live and sum-live-monitor; copy live.env with --secret
bash deploy.sh --run live <ref> -- --retire-bundle-checkout   # old checkout renamed cz-quant.bundle-<time>, kept
```

Neither step deletes anything; the live ledger `~/runs` is not touched.

## Files

| File | Role |
|---|---|
| `remote-setup.sh` | VM-side install, test and switch, described above |
| `run.sh` | starts the paper trader (`sum-unwind.service`) |
| `ledger_export.py` | daily export and prune of old scan rows (`sum-unwind-export.*`) |
| `sum-unwind-settle.*` | settles finished paper baskets every 15 minutes |
| `sum-unwind-survival.*` | nightly gap survival table used by the entry gate |
| `sum-live.service`, `sum-live-monitor.service`, `live-monitor.sh` | live trader (**real orders**) and its account monitor. `~/sum-unwind/live.env` (mode 600, outside Git) sets `SUM_LIVE_ARGS`. Add `--dry-run` to send nothing. Setup installs the units for `--run live` and leaves them stopped. |

Not in git: `vm-host.txt`, secrets, ledgers, `exports/`, logs.
