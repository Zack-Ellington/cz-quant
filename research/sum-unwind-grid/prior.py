"""Gap survival as it was known before the tape began, so the replay's gate cannot see ahead.

    python prior.py --ledger paper-accounting.sqlite3 --before 2026-12-22T00:39 --out survival.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from czquant import gapgate


def records(ledger: Path, before: datetime) -> list[dict]:
    """Closed gaps from the ledger (opened read-only) that ended before `before`."""
    db = sqlite3.connect(f"file:{ledger.resolve().as_posix()}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT data, effective_at FROM events WHERE type='observation' "
                          "AND json_extract(data,'$.kind')='opportunity_closed'").fetchall()
    finally:
        db.close()
    return [json.loads(data) for data, at in rows if datetime.fromisoformat(at) < before]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ledger", type=Path, required=True)
    p.add_argument("--before", required=True, help="UTC, ISO format")
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    before = datetime.fromisoformat(a.before).replace(tzinfo=UTC)
    table = {**gapgate.build_table(records(a.ledger, before), 0.05, 0.15), "built_at": before.timestamp() - 1}
    a.out.write_text(json.dumps(table, indent=1))
    print(table["all"], len(table["series"]), "series")


if __name__ == "__main__":
    main()
