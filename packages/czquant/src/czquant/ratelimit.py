"""One Kalshi request budget shared by every process on this machine.

Kalshi limits reads per account and IP, not per process. Each strategy, monitor and
paper fill reserves its slot in one file under $STRATEGY_RUNS_DIR, so running several
strategies at once slows each of them down instead of drawing HTTP 429s.

Threads that ask at the same moment get slots in whatever order they reach the lock. `Turns`
fixes the order when it matters which request goes out first.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DEFAULT_RPS = 15.0  # below Kalshi's basic-tier 20 reads/s, leaving room for retries
_LOCK_BYTES = 1
_local = threading.local()  # `taken`: the event this thread's turn sets once it has a slot


def _path() -> Path | None:
    root = os.environ.get("STRATEGY_RUNS_DIR")
    return Path(root) / "kalshi_rate" if root else None


def _lock(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, _LOCK_BYTES)
                return
            except OSError:  # LK_LOCK gives up after ~10 s of contention
                continue
    import fcntl
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)


def _unlock(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, _LOCK_BYTES)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class Turns:
    """Let `count` threads take their slots in index order, however they are scheduled.

    Turn i starts once turn i-1 has its slot, not once its request is answered, so requests
    still overlap and go out at the full rate. A turn that ends without a request passes on.
    """

    PATIENCE = 1.0  # seconds a stuck turn may hold back the next one

    def __init__(self, count: int):
        self._taken = [threading.Event() for _ in range(count)]

    @contextmanager
    def turn(self, i: int) -> Iterator[None]:
        if i:  # every turn waits from the start, so a later one allows for more delays before it
            self._taken[i - 1].wait(self.PATIENCE * i)
        _local.taken = self._taken[i]
        try:
            yield
        finally:
            _local.taken = None
            self._taken[i].set()


def acquire(rps: float | None = None, penalty: float = 0.0) -> None:
    """Wait for this process's turn. `penalty` pushes every process back, e.g. after a 429."""
    wait = _reserve(rps or float(os.environ.get("KALSHI_SHARED_RPS", DEFAULT_RPS)), penalty)
    if (taken := getattr(_local, "taken", None)) is not None:
        taken.set()
    if wait > 0:
        time.sleep(wait)


def _reserve(rps: float, penalty: float) -> float:
    """Take the next slot and return the seconds until it."""
    path = _path()
    if path is None:
        return 0.0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    with open(path, "r+b") as f:
        _lock(f)
        try:
            f.seek(0)
            raw = f.read().decode().strip() or "0"
            now = time.time()
            slot = max(now, float(raw)) + penalty
            f.seek(0)
            f.write(repr(slot + 1 / rps).encode().ljust(32))
            f.truncate()
            f.flush()
        finally:
            _unlock(f)
    return slot - now
