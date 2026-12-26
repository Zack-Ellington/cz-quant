# Market monitor deploy kit

Runs [`czquant monitor market --record`](../../docs/services/market-monitor.md) on the VM as the
user service `market-monitor.service`. It records Kalshi order books from the full universe over
one authenticated websocket. It places no orders and opens no ledger. It replaces the
standalone tape recorder of PR 57 (`tape-recorder.service`).

| Path on the VM | What |
|---|---|
| `~/market-monitor/checkouts/<sha>` | clean clones, one per deployed commit |
| `~/market-monitor/cz-quant` | link to the running checkout |
| `~/market-monitor/captures/` | link to the data disk; one directory per session, named by UTC start |
| `~/market-monitor/kalshi.env` | `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH` (mode 600) |
| `~/market-monitor/logs/market-monitor.log` | service log |
| `~/market-monitor/deploys.log`, `commits.log` | which commit ran when |

## Sessions, gaps and disk

- It records every book change (`--tick-ms 0`), not net changes per 100 ms.
- Real time needs about 0.75 of a vCPU sustained at 3,000 to 5,000 changes a second. An
  `e2-medium` sustains 1 vCPU in total. Beside a paper trial it was throttled after 6 minutes on
  2026-12-26: no gaps, but receipt times up to 13 s late. Use a machine with 2 full vCPUs, or
  pass `--tick-ms 100`.
- A session is one connection. It ends at UTC midnight, on a disconnect or on a sequence gap.
  systemd starts the next session 5 seconds later in a new directory. Nothing is recorded until
  discovery and the opening snapshots finish. Never replay across two sessions.
- Replay and verification read a session from its first row, so the midnight stop limits how much
  a study has to read. The cost is one short gap a day.
- `--max-bytes` is raised to 300 GB per session. The czquant default (10 GiB) would end a session
  after a few hours.
- The monitor never deletes captures. `run.sh` does it at each start: sessions older than
  `KEEP_DAYS` (30), then the oldest ones while the disk has under `MIN_FREE_GB` (20) free. Copy or
  freeze anything worth keeping to another directory first.

## Install, update, roll back

```bash
SHA=<pushed commit>
mkdir -p ~/market-monitor/checkouts
git clone -q https://github.com/Zack-Ellington/cz-quant.git ~/market-monitor/checkouts/$SHA
git -C ~/market-monitor/checkouts/$SHA switch -q --detach $SHA
bash ~/market-monitor/checkouts/$SHA/deploy/market-monitor/install.sh $SHA
bash ~/market-monitor/cz-quant/deploy/market-monitor/install.sh --status
bash ~/market-monitor/cz-quant/deploy/market-monitor/install.sh --rollback
```

First create `captures` and `kalshi.env`. The installer runs the locked install and the czquant
tests, and leaves the old checkout running if either fails. It starts only `market-monitor.service`.
Options such as `KEEP_DAYS` or `--tick-ms 1000` go in a drop-in
(`systemctl --user edit market-monitor`).
