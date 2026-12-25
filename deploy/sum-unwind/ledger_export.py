#!/usr/bin/env python3
"""Keep the paper ledger small: export old scan records, delete them once the PC has the export.

  ledger_export.py export        daily (systemd timer): write scan records recorded before today
                                 (UTC) to ~/exports/scans-<date>.jsonl.gz with a manifest
  ledger_export.py list          manifests waiting to be pulled
  ledger_export.py prune NAME    after the PC verified NAME's checksum: delete exactly those rows
                                 from the ledger, then the export files

Only per-scan `heartbeat` and `scan_complete` observations are exported and deleted; they are
almost all of the ledger's growth. Pools, orders, transactions, halts, rejects, fills and
settlements are never touched. The newest day's scans stay, so heartbeats remain current.

Order-book snapshots (`market` records, written with every paper fill and by the market
monitor) are exported the same way to ~/exports/books-<date>.jsonl.gz, except the newest
snapshot of each market, which stays as its mark. Their prune deletes exactly the sequences
in the file.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

LEDGER = Path(os.environ.get("STRATEGY_RUNS_DIR", Path.home() / "runs")) / "accounting.sqlite3"
EXPORTS = Path(os.environ.get("LEDGER_EXPORTS", Path.home() / "exports"))
STATE = EXPORTS / ".last_sequence"
KINDS = ("heartbeat", "scan_complete")
WHERE = f"type='observation' AND json_extract(data,'$.kind') IN ({','.join('?' * len(KINDS))})"
BATCH = 5000


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(LEDGER, timeout=300, isolation_level=None)
    db.execute("PRAGMA busy_timeout=300000")
    return db


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def export() -> None:
    EXPORTS.mkdir(parents=True, exist_ok=True)
    after = int(STATE.read_text()) if STATE.exists() else 0
    cutoff = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    db = connect()
    cols = [r[1] for r in db.execute("PRAGMA table_info(events)")]
    # Highest sequence recorded before the cutoff bounds this file, so files never overlap.
    upto = db.execute(f"SELECT max(sequence) FROM events WHERE sequence>? AND {WHERE} AND recorded_at<?",  # noqa: S608 -- fixed SQL fragments and ? placeholders
                      (after, *KINDS, cutoff.isoformat())).fetchone()[0]
    if upto is None:
        print("nothing to export")
        return
    name = f"scans-{cutoff:%Y-%m-%d}-{after + 1}-{upto}"
    data, tmp = EXPORTS / f"{name}.jsonl.gz", EXPORTS / f".{name}.jsonl.gz.part"
    rows = 0
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        cur = db.execute(f"SELECT * FROM events WHERE sequence>? AND sequence<=? AND {WHERE} ORDER BY sequence",  # noqa: S608 -- fixed SQL fragments and ? placeholders
                         (after, upto, *KINDS))
        for row in cur:
            out.write(json.dumps(dict(zip(cols, row, strict=True)), separators=(",", ":")) + "\n")
            rows += 1
    tmp.rename(data)
    manifest = {"file": data.name, "rows": rows, "after_sequence": after, "upto_sequence": upto,
                "recorded_before": cutoff.isoformat(), "kinds": KINDS, "sha256": sha256(data),
                "bytes": data.stat().st_size, "created": datetime.now(UTC).isoformat()}
    (EXPORTS / f"{name}.json").write_text(json.dumps(manifest, indent=1))
    STATE.write_text(str(upto))
    print(f"exported {rows} rows to {data.name} ({data.stat().st_size / 1e6:.1f} MB)")


BOOKS = ("type='market' AND recorded_at<? AND sequence NOT IN "
         "(SELECT max(sequence) FROM events WHERE type='market' GROUP BY json_extract(data,'$.ticker'))")


def export_books() -> None:
    EXPORTS.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    db = connect()
    cols = [r[1] for r in db.execute("PRAGMA table_info(events)")]
    rows = db.execute(f"SELECT * FROM events WHERE {BOOKS} ORDER BY sequence", (cutoff.isoformat(),)).fetchall()  # noqa: S608 -- fixed SQL fragments and ? placeholders
    if not rows:
        print("no book snapshots to export")
        return
    lo, hi = rows[0][0], rows[-1][0]
    name = f"books-{cutoff:%Y-%m-%d}-{lo}-{hi}"
    data, tmp = EXPORTS / f"{name}.jsonl.gz", EXPORTS / f".{name}.jsonl.gz.part"
    if (EXPORTS / f"{name}.json").exists():
        print(f"{name} is already waiting to be pulled")
        return
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(dict(zip(cols, row, strict=True)), separators=(",", ":")) + "\n")
    tmp.rename(data)
    manifest = {"file": data.name, "rows": len(rows), "type": "market", "first_sequence": lo, "last_sequence": hi,
                "recorded_before": cutoff.isoformat(), "sha256": sha256(data),
                "bytes": data.stat().st_size, "created": datetime.now(UTC).isoformat()}
    (EXPORTS / f"{name}.json").write_text(json.dumps(manifest, indent=1))
    print(f"exported {len(rows)} book snapshots to {data.name} ({data.stat().st_size / 1e6:.1f} MB)")


def prune_books(path: Path, manifest: dict, data: Path) -> None:
    with gzip.open(data, "rt", encoding="utf-8") as f:
        sequences = [json.loads(line)["sequence"] for line in f]
    if len(sequences) != manifest["rows"]:
        sys.exit(f"{data.name} holds {len(sequences)} rows, manifest says {manifest['rows']}; nothing deleted")
    db = connect()
    deleted = 0
    for i in range(0, len(sequences), BATCH):
        chunk = sequences[i:i + BATCH]
        deleted += db.execute(f"DELETE FROM events WHERE type='market' AND sequence IN ({','.join('?' * len(chunk))})",  # noqa: S608 -- fixed SQL fragments and ? placeholders
                              chunk).rowcount
    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    data.unlink()
    path.unlink()
    print(f"pruned {deleted} book snapshots from the ledger; removed {data.name}")


def listing() -> None:
    for m in sorted([*EXPORTS.glob("scans-*.json"), *EXPORTS.glob("books-*.json")]):
        print(m.name)


def prune(name: str) -> None:
    path = EXPORTS / Path(name).name
    manifest = json.loads(path.read_text())
    data = EXPORTS / manifest["file"]
    if not data.exists() or sha256(data) != manifest["sha256"]:
        sys.exit(f"{data.name} is missing or does not match its manifest; nothing deleted")
    if manifest.get("type") == "market":
        return prune_books(path, manifest, data)
    db = connect()
    lo, hi = manifest["after_sequence"], manifest["upto_sequence"]
    present = db.execute(f"SELECT count(*) FROM events WHERE sequence>? AND sequence<=? AND {WHERE}",  # noqa: S608 -- fixed SQL fragments and ? placeholders
                         (lo, hi, *KINDS)).fetchone()[0]
    if present not in (0, manifest["rows"]):
        sys.exit(f"ledger has {present} matching rows, export has {manifest['rows']}; nothing deleted")
    deleted, start = 0, lo
    while start < hi:  # short transactions so the traders' writes are never held up for long
        end = min(start + BATCH * 4, hi)
        deleted += db.execute(f"DELETE FROM events WHERE sequence>? AND sequence<=? AND {WHERE}",  # noqa: S608 -- fixed SQL fragments and ? placeholders
                              (start, end, *KINDS)).rowcount
        start = end
    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    data.unlink()
    path.unlink()
    print(f"pruned {deleted} rows from the ledger; removed {data.name}")
    return None


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "export":
        export()
        export_books()
    elif command == "list":
        listing()
    elif command == "prune" and len(sys.argv) == 3:
        prune(sys.argv[2])
    else:
        sys.exit(__doc__)
