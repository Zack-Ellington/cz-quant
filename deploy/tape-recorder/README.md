# Tape recorder deploy kit

Runs `research/tape/record.py` on the VM as the user service `tape-recorder.service`.
Read-only: it opens one Kalshi websocket and places no orders. It touches no other
service, ledger or portfolio.

| Path on the VM | What |
|---|---|
| `~/tape-recorder/checkouts/<sha>` | clean clones, one per deployed commit |
| `~/tape-recorder/cz-quant` | symlink to the running checkout |
| `~/tape-recorder/tape/` | the tape (`YYYY-MM-DD/HH.jsonl.gz`), 90-day retention |
| `~/tape-recorder/logs/tape-recorder.log` | service log, with a `stats:` line every 5 minutes (CPU %, records, bytes) |
| `~/tape-recorder/deploys.log`, `commits.log` | which commit ran when |
| `~/tape-recorder/kalshi.env` (optional, mode 600) | `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH`; otherwise the KALSHI_* lines of `~/cz-quant/strategies/cross-market-polymarket/.env` are used, like `deploy/sum-unwind/run.sh` |

The unit runs at `Nice=10`, `CPUWeight=20`, idle IO class and `CPUQuota=25%`, so live
traders on the VM win any contention.

## Install (first time and each update)

`install.sh` is taken from the commit being deployed, so fetch it from GitHub first:

```bash
SHA=<pushed commit>
mkdir -p ~/tape-recorder/checkouts
git clone -q https://github.com/Zack-Ellington/cz-quant.git ~/tape-recorder/checkouts/$SHA
git -C ~/tape-recorder/checkouts/$SHA switch -q --detach $SHA
bash ~/tape-recorder/checkouts/$SHA/deploy/tape-recorder/install.sh $SHA
```

It installs from `uv.lock`, runs the tests, moves the symlink, installs the unit and
(re)starts only `tape-recorder.service`. A failed install or test leaves the old
checkout running.

## Rollback, status, stop

```bash
bash ~/tape-recorder/cz-quant/deploy/tape-recorder/install.sh --rollback
bash ~/tape-recorder/cz-quant/deploy/tape-recorder/install.sh --status
systemctl --user stop tape-recorder
```

Extra recorder flags (`--series KXFED`, `--keep-days 60`, `--category Politics`) go in a
drop-in: `systemctl --user edit tape-recorder`, with
`ExecStart=` then `ExecStart=%h/tape-recorder/cz-quant/deploy/tape-recorder/run.sh --series KXFED`.
