# sum-unwind: paper Kalshi sum check with unwind on a cloud VM

Deploy kit for the paper run of `strategies/kalshi-sum-check-unwind` (pool
`kalshi-sum-check-unwind-v2`). It reaches the VM only through a clone of this repo,
as `AGENTS.md` ("Cloud VMs") requires.

## Deploying

From Git Bash on the PC, in the uncommitted kit folder `~/czquant-runs/vm-sum-unwind/`
(it holds `deploy.sh`, `pull-vm-exports.ps1` and `vm-host.txt`, the VM address):

```
bash deploy.sh                      # origin/main
bash deploy.sh 1a2b3c4              # a pushed commit
bash deploy.sh origin/some-branch   # a paper trial from an open PR's branch
bash deploy.sh --secret ./kalshi.env=sum-unwind/kalshi.env   # also copy a secret (scp, mode 600)
```

`deploy.sh` copies only secrets. Everything else happens on the VM:

1. Clone `https://github.com/Zack-Ellington/cz-quant.git` into
   `~/sum-unwind/checkouts/<sha>` and detach at that commit.
2. Run `deploy/sum-unwind/remote-setup.sh` from that clone, which
   - stops if the clone has uncommitted changes or the commit is on no branch of origin;
   - stops if `sum-live` or `sum-live-monitor` is running (they share the checkout);
   - installs uv with the official installer if it is missing (`UV_VERSION` pins one);
   - runs `uv sync --locked` and `uv run --locked pytest -q` in the strategy;
   - points the symlink `~/sum-unwind/cz-quant` at the new clone and logs it in
     `~/sum-unwind/runs/deploys.log`;
   - installs and enables the paper units, restarts `sum-unwind` if a Kalshi key is
     found, and deletes clean checkouts older than the previous one.

If install or tests fail, the symlink does not move and the service keeps running the
old commit. To roll back, deploy the previous commit again.

`run.sh` refuses to start (exit 2, no restart loop) if its checkout has uncommitted
changes or its commit is on no branch of origin. It writes the commit to
`runs/commit.txt`, appends it to `runs/commits.log`, and logs it as the first line.

### First deploy after the bundle kit

The VM's old `~/sum-unwind/cz-quant` is a directory unpacked from a git bundle plus
uncommitted files. Setup stops on it until told to move it aside:

```
bash deploy.sh -- --retire-bundle-checkout
```

It is renamed to `~/sum-unwind/cz-quant.bundle-<time>`, not deleted. The ledger in
`~/sum-unwind/runs` is not touched. `sum-live` (dry run) and `sum-live-monitor` also
run from that checkout, so the operator must stop them first; setup does not.

## Files

| File | Role |
|---|---|
| `remote-setup.sh` | VM-side install, test and switch, described above |
| `run.sh` | starts the paper trader (`sum-unwind.service`) |
| `ledger_export.py` | daily export and prune of old scan rows (`sum-unwind-export.*`) |
| `sum-unwind-settle.*` | settles finished paper baskets every 15 minutes |
| `sum-unwind-survival.*` | nightly gap survival table used by the entry gate |
| `sum-live.service`, `sum-live-monitor.service`, `live-monitor.sh` | live dry run and its account monitor; the live bankroll comes from `~/sum-unwind/live.env` (`SUM_LIVE_BANKROLL`), not git. Never installed or started by setup: that is the operator's step |

Not in git: `vm-host.txt`, secrets, ledgers, `exports/`, logs.
