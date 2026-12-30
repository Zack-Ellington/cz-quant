"""Resolve a bounded replay against a continuous, sealed Kalshi recording."""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from .kalshi_archive import _check_manifest, _manifest, _seal, _verified_rows
from .kalshi_tape import Row


def _recordings(root: Path) -> Iterator[tuple[Path, Row]]:
    if (root / "universe.json").is_file():
        paths = [root]
    else:
        paths = sorted({p.parent for pattern in ("*/universe.json", "*/session-*/universe.json")
                        for p in root.glob(pattern)})
    for path in paths:
        meta, _ = _manifest(path)
        _check_manifest(meta)
        if (any(not isinstance(meta.get(k), str) or not meta[k].strip() for k in ("session", "environment"))
                or not isinstance(meta.get("clock"), dict)
                or type(meta.get("interval_ms")) is not int or meta["interval_ms"] <= 0
                or any(type(meta.get(k)) not in (float, int) or not math.isfinite(meta[k]) for k in ("start", "end"))
                or meta["start"] > meta["end"]):
            raise ValueError(f"invalid Kalshi history manifest in {path}")
        yield path, meta


def _identity(path: Path, meta: Row, first: float, end: float) -> Row:
    info = {k: meta[k] for k in ("version", "session", "environment", "interval_ms", "clock")}
    for _ in _verified_rows(path, meta, end, info):
        pass
    if info.get("start") != meta["start"] or info.get("sid") != meta.get("sid"):
        raise ValueError("Kalshi opening coverage disagrees with manifest")
    info.update(range_start=first, end=end, complete=True)
    info["manifest_sha256"] = _seal(info)
    return info


def history(root: Path, start: datetime, stop: datetime, *, session: str | None = None) -> tuple[Iterator[Row], Row]:
    """Return opening evidence through the exclusive cutoff and a verified range identity.

    Both bounds must be offset-aware. A session ID selects a recording when multiple
    sessions cover the window. The replay retains rows before start for book warmup.
    """
    if any(not isinstance(t, datetime) or t.utcoffset() is None for t in (start, stop)):
        raise ValueError("Kalshi history requires offset-aware start and stop")
    first, end = start.timestamp(), stop.timestamp()
    if first >= end:
        raise ValueError("Kalshi history start must precede stop")
    matches = [(path, meta) for path, meta in _recordings(Path(root))
               if (session is None or session == meta["session"]) and meta["start"] <= first and end <= meta["end"]]
    if not matches:
        raise ValueError("no continuous sealed Kalshi session covers the requested window")
    sessions = {meta["session"] for _, meta in matches}
    if len(sessions) > 1:
        raise ValueError(f"ambiguous Kalshi history, choose a session from {sorted(sessions)}")

    path, meta = matches[0]
    info = _identity(path, meta, first, end)
    if any(_identity(p, m, first, end) != info for p, m in matches[1:]):
        raise ValueError("conflicting copies of the same Kalshi session")
    return _verified_rows(path, meta, end), info
