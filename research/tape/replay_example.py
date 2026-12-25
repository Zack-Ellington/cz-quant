"""Replay one market from the tape and print its best bid and ask whenever they move.

    uv run python replay_example.py --root ~/tape --ticker KXFOO-25-A --start 2026-12-21T14:00 --end 2026-12-21T15:00
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

from tape_reader import best, replay


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--root", default="~/tape")
    p.add_argument("--ticker", required=True)
    p.add_argument("--start", required=True, help="ISO time (UTC if no zone)")
    p.add_argument("--end", required=True)
    a = p.parse_args(argv)
    last = None
    for ts, _, book, _ in replay(a.root, a.start, a.end, {a.ticker}):
        top = best(book)
        if top != last:
            last = top
            when = datetime.fromtimestamp(ts / 1e6, tz=timezone.utc).strftime("%H:%M:%S.%f")[:-3]
            print(f"{when}  bid {top[0]}  ask {top[1]}")


if __name__ == "__main__":
    main()
