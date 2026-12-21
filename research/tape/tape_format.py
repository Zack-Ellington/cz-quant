"""On-disk format of the Kalshi order-book tape: writing, crash recovery, retention.

Layout (UTC):  <root>/YYYY-MM-DD/HH.jsonl.gz   one gzip JSONL file per hour

Every line is one record:

  v            schema version (1)
  ts_local     int, microseconds since the epoch when the message arrived here
  ts_exchange  int milliseconds from Kalshi's ts_ms, or null when Kalshi sent none
  ticker       market ticker, or null for events about the whole connection
  type         meta | universe | checkpoint | snapshot | delta | gap | resubscribe
               | connect | disconnect | error
  payload      snapshot/delta: Kalshi's whole websocket message exactly as received
               ({"type", "sid", "seq", "msg": {...}}); the book fields are in `msg`
               checkpoint: {"yes": [[price, qty], ...], "no": [...]} (dollars, the
                           recorder's own book at the start of the hour)
               gap: {"sid": n}; others: small dicts described in README.md

Atomic writes: an hour is written to `HH.jsonl.gz.part` and renamed to `HH.jsonl.gz`
only once closed and fsynced, so a finished file is always whole. The part file is
flushed every few seconds (gzip sync flush); after a crash, `recover()` keeps every
complete line of a leftover part file and publishes it the same atomic way.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 1
TYPES = ("meta", "universe", "checkpoint", "snapshot", "delta", "gap", "resubscribe",
         "connect", "disconnect", "error")
SUFFIX = ".jsonl.gz"
PART = SUFFIX + ".part"


def now_us() -> int:
    return time.time_ns() // 1000


def hour_key(ts_us: int) -> tuple[str, str]:
    d = datetime.fromtimestamp(ts_us / 1e6, tz=timezone.utc)
    return d.strftime("%Y-%m-%d"), d.strftime("%H")


def record(type_: str, ticker: str | None, payload, ts_local: int | None = None,
           ts_exchange: int | None = None, seq: int | None = None, sid: int | None = None) -> dict:
    assert type_ in TYPES, type_
    r = {"v": SCHEMA_VERSION, "ts_local": now_us() if ts_local is None else ts_local,
         "ts_exchange": ts_exchange, "ticker": ticker, "type": type_}
    if seq is not None:
        r["seq"] = seq
    if sid is not None:
        r["sid"] = sid
    r["payload"] = payload
    return r


def raw_line(ts_local: int, ts_exchange: int | None, ticker: str, type_: str, frame: str) -> bytes:
    """A snapshot/delta line with the websocket frame embedded verbatim: no re-encoding."""
    ex = "null" if ts_exchange is None else str(ts_exchange)
    if "\n" in frame:  # Kalshi ends frames with a newline; JSON never needs a raw one
        frame = frame.replace("\n", "")
    return (f'{{"v":{SCHEMA_VERSION},"ts_local":{ts_local},"ts_exchange":{ex},"ticker":{json.dumps(ticker)},'
            f'"type":"{type_}","payload":{frame}}}\n').encode()


def encode(rec: dict) -> bytes:
    return json.dumps(rec, separators=(",", ":")).encode() + b"\n"


def _fsync_dir(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:  # Windows cannot open a directory; rename is durable enough there
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class TapeWriter:
    """Appends records to the current hour's part file and publishes finished hours.

    `on_rotate(ts_us)` is called when a new hour file opens and returns records to
    write at its top (the recorder's book checkpoint), so any hour replays alone.
    """

    def __init__(self, root: str | Path, compresslevel: int = 6, on_rotate=None):
        self.root = Path(root)
        self.compresslevel = compresslevel
        self.on_rotate = on_rotate
        self.key: tuple[str, str] | None = None
        self._hour = -1
        self._file_key: tuple[str, str] = ("", "")
        self._raw = None
        self._gz: gzip.GzipFile | None = None
        self.records = 0
        self.bytes_in = 0

    def path(self, key: tuple[str, str], part: bool = False) -> Path:
        return self.root / key[0] / (key[1] + (PART if part else SUFFIX))

    def write(self, rec: dict):
        if self.key is not None and rec["ts_local"] // 3_600_000_000 == self._hour:
            return self._put(rec)
        key = hour_key(rec["ts_local"])
        if key != self.key:
            self._rotate(key, rec["ts_local"])
        self._put(rec)

    def write_line(self, ts_local: int, line: bytes):
        """Append an already encoded record (the recorder's fast path)."""
        if self.key is None or ts_local // 3_600_000_000 != self._hour:
            key = hour_key(ts_local)
            if key != self.key:
                self._rotate(key, ts_local)
        assert self._gz is not None
        self._gz.write(line)
        self.records += 1
        self.bytes_in += len(line)

    def _put(self, rec: dict):
        assert self._gz is not None
        line = encode(rec)
        self._gz.write(line)
        self.records += 1
        self.bytes_in += len(line)

    def _rotate(self, key, ts_us):
        self.close()
        final = self.path(key)
        part = self.path(key, part=True)
        part.parent.mkdir(parents=True, exist_ok=True)
        if final.exists() or part.exists():
            # Restarted within an hour that already has a file: add a numbered sibling,
            # never append to or overwrite what is there.
            n = 1
            while self.path((key[0], f"{key[1]}.{n}")).exists() or self.path((key[0], f"{key[1]}.{n}"), True).exists():
                n += 1
            key = (key[0], f"{key[1]}.{n}")
            part = self.path(key, part=True)
        self._raw = open(part, "wb")
        self._gz = gzip.GzipFile(fileobj=self._raw, mode="wb", compresslevel=self.compresslevel, mtime=0)
        self.key = hour_key(ts_us)
        self._hour = ts_us // 3_600_000_000
        self._file_key = key
        if self.on_rotate:
            for r in self.on_rotate(ts_us) or ():
                self._put(r)

    def flush(self):
        """Make everything written so far readable from the part file after a crash."""
        if self._gz is not None and self._raw is not None:
            self._gz.flush(zlib.Z_SYNC_FLUSH)
            self._raw.flush()
            os.fsync(self._raw.fileno())

    def close(self):
        if self._gz is None or self._raw is None:
            return
        self._gz.close()
        self._raw.flush()
        os.fsync(self._raw.fileno())
        self._raw.close()
        part = self.path(self._file_key, part=True)
        os.replace(part, self.path(self._file_key))
        _fsync_dir(part.parent)
        self._gz = self._raw = None
        self.key = None


def iter_raw_lines(path: Path):
    """Complete lines (bytes, no newline) of a tape file. A truncated tail, from a crash,
    is dropped: it decompresses as far as the bytes allow and keeps whole lines only."""
    buf = b""
    d = zlib.decompressobj(wbits=31)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            try:
                data = d.decompress(chunk)
            except zlib.error:
                break
            while d.eof and d.unused_data:  # concatenated gzip members
                rest = d.unused_data
                d = zlib.decompressobj(wbits=31)
                data += d.decompress(rest)
            buf += data
            *lines, buf = buf.split(b"\n")
            yield from (line for line in lines if line)


def read_lines(path: Path):
    """Complete JSON records of a tape file; a truncated tail (from a crash) is skipped."""
    for line in iter_raw_lines(path):
        yield json.loads(line)


def recover(root: str | Path) -> list[Path]:
    """Publish the complete lines of part files left by a crash. Returns new files."""
    out = []
    for part in sorted(Path(root).glob(f"*/*{PART}")):
        base = part.name[: -len(PART)]
        n = 0
        target = part.with_name(f"{base}{SUFFIX}")
        while target.exists():
            n += 1
            target = part.with_name(f"{base}.r{n}{SUFFIX}")
        tmp = target.with_name(target.name + ".tmp")
        with open(tmp, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                for line in iter_raw_lines(part):
                    gz.write(line + b"\n")
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(tmp, target)
        part.unlink()
        _fsync_dir(target.parent)
        out.append(target)
    return out


def prune(root: str | Path, keep_days: int, today: datetime | None = None) -> list[Path]:
    """Keep the last `keep_days` days (today included); delete older day directories. Returns those removed."""
    today = today or datetime.now(timezone.utc)
    cutoff = (today - timedelta(days=keep_days - 1)).strftime("%Y-%m-%d")  # keep today and the days before it
    removed = []
    for d in sorted(Path(root).glob("????-??-??")):
        if d.is_dir() and d.name < cutoff:
            shutil.rmtree(d)
            removed.append(d)
    return removed


def free_space_guard(root: str | Path, min_free_bytes: int, usage=shutil.disk_usage) -> tuple[list[Path], bool]:
    """Delete the oldest day directories (never today's) until `min_free_bytes` are free.

    Returns (removed, ok). ok is False when only today's directory is left and the disk
    is still short: the caller should stop rather than fill a disk live traders write to.
    """
    root = Path(root)
    removed = []
    while usage(root).free < min_free_bytes:
        days = sorted(d for d in root.glob("????-??-??") if d.is_dir())
        if len(days) <= 1:
            return removed, False
        shutil.rmtree(days[0])
        removed.append(days[0])
    return removed, True


def files(root: str | Path, start_us: int, end_us: int) -> list[Path]:
    """Finished tape files whose hour overlaps [start_us, end_us], in time order."""
    out = []
    for day in sorted(Path(root).glob("????-??-??")):
        for f in day.glob(f"*{SUFFIX}"):
            hour = f.name[:2]
            t0 = datetime.strptime(f"{day.name} {hour}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
            s = int(t0.timestamp() * 1e6)
            if s <= end_us and s + 3600_000_000 > start_us:
                out.append(f)
    # Hour, then restart number (HH, HH.1, HH.r1 ...): written in that order.
    return sorted(out, key=lambda f: (f.parent.name, f.name[:2], len(f.name), f.name))
