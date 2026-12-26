"""Append-only, single-subscription Kalshi universe archives with sealed replay prefixes."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import shutil
import time
import uuid
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .kalshi_tape import Row, _encode


def _line(row: Row) -> bytes:
    """Encode a row. A full catalog exceeds 100 MB, so its events are encoded one at a time:
    a single json.dumps would hold the interpreter lock for seconds and stall the socket."""
    if row["kind"] != "catalog" or not isinstance(row.get("events"), list):
        return _encode(row)
    head, tail = _encode({**row, "events": []}).split(b'"events":[]', 1)
    return head + b'"events":[' + b",".join(_encode(e)[:-1] for e in row["events"]) + b"]" + tail


class _Coverage:
    def __init__(self):
        self.start: float | None = None
        self.end = 0.0
        self.count = self.size = 0
        self.sid: int | None = None
        self.seq: int | None = None
        self.snapshot = False
        self.digest = hashlib.sha256()

    def add(self, row: Row, line: bytes) -> None:
        kind, at = row["kind"], row["at"]
        if type(at) not in (float, int) or not math.isfinite(at) or at < self.end:
            raise ValueError("invalid Kalshi archive timestamp")
        if not self.count and kind != "catalog":
            raise ValueError("Kalshi archive must begin with a catalog")
        if kind == "catalog":
            if not isinstance(row["events"], list) or not row["events"] or not isinstance(row["series"], dict):
                raise ValueError("invalid Kalshi catalog")
        elif kind == "lifecycle":
            if not row["msg"].get("market_ticker") or not row["msg"].get("event_type"):
                raise ValueError("invalid Kalshi market lifecycle event")
        elif kind == "frame":
            frame = row["frame"]
            sid, seq = frame.get("sid", frame.get("msg", {}).get("sid")), frame.get("seq")
            if type(sid) is not int or type(seq) is not int or self.sid not in (None, sid):
                raise ValueError("invalid Kalshi subscription or sequence")
            if self.seq is not None and seq != self.seq + 1:
                raise ValueError("Kalshi sequence gap")
            if frame["type"] == "orderbook_snapshot":
                self.snapshot = True
            elif frame["type"] == "orderbook_delta":
                if not self.snapshot:
                    raise ValueError("Kalshi archive must begin depth with a snapshot")
            elif frame["type"] not in ("ok", "subscribed"):
                raise ValueError("invalid Kalshi depth message")
            self.sid, self.seq = sid, seq
        elif kind == "ready":
            if self.start is not None or not self.snapshot:
                raise ValueError("expected one ready marker after initial snapshots")
            self.start = at
        elif kind != "heartbeat":
            raise ValueError("unknown Kalshi archive row")
        self.end = at
        self.count += 1
        self.size += len(line)
        self.digest.update(line)

    def fields(self) -> Row:
        return {"start": self.start, "end": self.end, "count": self.count, "raw_bytes": self.size,
                "sid": self.sid, "last_seq": self.seq, "sha256": self.digest.hexdigest()}


def _seal(data: Row) -> str:
    return hashlib.sha256(_encode(data, canonical=True)).hexdigest()


class Archive:
    """Record one connection at a new path. Rotations publish the continuous prefix starting at segment one."""

    def __init__(self, path: Path, *, environment: str, interval_ms: int, chunk_seconds: float,
                 min_free_bytes: int, max_bytes: int):
        if (not environment or type(interval_ms) is not int or interval_ms < 0
                or not math.isfinite(chunk_seconds) or chunk_seconds <= 0
                or type(min_free_bytes) is not int or min_free_bytes < 0 or type(max_bytes) is not int or max_bytes <= 0):
            raise ValueError("invalid Kalshi archive settings")
        self.path = Path(path)
        self.meta: Row = {"version": 1, "session": uuid.uuid4().hex, "environment": environment,
                          "clock": {}, "interval_ms": interval_ms, "chunk_seconds": chunk_seconds}
        self.min_free_bytes, self.max_bytes = min_free_bytes, max_bytes
        self._coverage = _Coverage()
        self._parts: list[Row] = []
        self._checked = -math.inf
        self._free = 0
        self._file: Any = None
        self._active = False

    def opening_clock(self, request_ms: float, sent_ms: int, read_ms: float) -> None:
        """Bound local minus exchange time from the initial subscription acknowledgment."""
        if (self._coverage.seq is not None or self.meta["clock"] or type(sent_ms) is not int
                or not math.isfinite(request_ms) or not math.isfinite(read_ms) or read_ms < request_ms):
            raise ValueError("invalid Kalshi opening clock evidence")
        self.meta["clock"] = {"method": "subscription", "request_ms": request_ms, "sent_ms": sent_ms,
                              "read_ms": read_ms, "offset_ms": (request_ms + read_ms) / 2 - sent_ms,
                              "uncertainty_ms": (read_ms - request_ms) / 2 + 1}

    def __enter__(self) -> Archive:
        self.path.mkdir()
        self._active = True
        return self

    def _rotate(self, at: float) -> None:
        self._finish(False)
        self._file = (self.path / f"{len(self._parts)+1:06d}.jsonl.gz").open("xb")
        self._out = gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=self._file, mtime=0)
        self._start = at
        self._digest = hashlib.sha256()
        self._count = 0

    def _finish(self, complete: bool) -> None:
        if self._file is None:
            return
        raw, self._file = self._file, None
        with raw:
            self._out.close()
            raw.flush()
            os.fsync(raw.fileno())
        self._parts.append({"count": self._count, "sha256": self._digest.hexdigest()})
        if self._coverage.start is None:
            return
        meta = {**self.meta, **self._coverage.fields(), "segments": self._parts, "complete": complete}
        tmp = self.path / "universe.tmp"
        with tmp.open("xb") as stream:
            stream.write(_encode({**meta, "manifest_sha256": _seal(meta)}))
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(self.path / "universe.json")
        if os.name == "posix":
            fd = os.open(self.path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def write(self, row: Row, line: bytes | None = None) -> None:
        """Append an unchanged observation, stopping the session on storage or continuity errors.

        line is the full row already encoded, when row only summarizes it.
        """
        if not self._active:
            raise ValueError("Kalshi archive is closed or interrupted")
        self._active = False
        line = _line(row) if line is None else line
        now = time.monotonic()
        if now - self._checked >= 1:
            self._free = shutil.disk_usage(self.path).free
            self._checked = now
        if self._coverage.size + len(line) > self.max_bytes or self._free - len(line) < self.min_free_bytes:
            raise OSError("Kalshi archive reached disk limit")
        if self._file is None or row["at"] - self._start >= self.meta["chunk_seconds"]:
            self._rotate(row["at"])
        self._coverage.add(row, line)
        self._out.write(line)
        self._digest.update(line)
        self._count += 1
        self._free -= len(line)
        self._active = True

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        valid, self._active = self._active, False
        if valid:
            self._finish(exc_type is None)
        elif self._file is not None:
            with self._file:
                self._out.close()
        if exc_type is None and (not valid or self._coverage.start is None):
            raise ValueError("incomplete Kalshi universe archive")


def _manifest(path: Path) -> tuple[Row, bytes]:
    try:
        payload = (path / "universe.json").read_bytes()
        meta = json.loads(payload)
    except OSError as exc:
        raise ValueError("missing Kalshi universe manifest") from exc
    if not isinstance(meta, dict):
        raise ValueError("invalid Kalshi universe manifest")
    return meta, payload


def _check_manifest(manifest: Row) -> None:
    meta = dict(manifest)
    if meta.pop("manifest_sha256", None) != _seal(meta) or meta.get("version") != 1:
        raise ValueError("invalid Kalshi universe manifest seal")
    if type(meta.get("complete")) is not bool or not isinstance(meta.get("segments"), list) or not meta["segments"]:
        raise ValueError("invalid Kalshi universe segments")


def _verified_rows(path: Path, meta: Row, stop: float | None = None, prefix: Row | None = None) -> Iterator[Row]:
    seen = _Coverage()
    covered = False
    try:
        for index, part in enumerate(meta["segments"], 1):
            digest = hashlib.sha256()
            count = 0
            with gzip.open(path / f"{index:06d}.jsonl.gz", "rb") as stream:
                for line in stream:
                    row = json.loads(line)
                    if not covered and stop is not None and row["at"] >= stop:
                        covered = True
                        if prefix is not None:
                            prefix.update(seen.fields())
                    seen.add(row, line)
                    digest.update(line)
                    count += 1
                    if not covered:
                        yield row
            if not count or part != {"count": count, "sha256": digest.hexdigest()}:
                raise ValueError("Kalshi universe segment checksum or count mismatch")
            if covered and index < len(meta["segments"]):
                return
        if seen.start is None or any(meta[key] != value for key, value in seen.fields().items()):
            raise ValueError("Kalshi universe coverage or checksum mismatch")
        if stop is not None and not covered:
            raise ValueError("missing sealed Kalshi coverage through stop")
    except (OSError, EOFError, KeyError, TypeError, AttributeError, zlib.error) as exc:
        raise ValueError("damaged or incomplete Kalshi universe archive") from exc


def rows(path: Path, *, manifest: Row | None = None) -> Iterator[Row]:
    """Replay the sealed prefix from its initial catalog. Exhaust to verify checksums, or preflight with archive_info."""
    path = Path(path)
    meta = _manifest(path)[0] if manifest is None else dict(manifest)
    _check_manifest(meta)
    yield from _verified_rows(path, meta)


def _verified_manifest(path: Path) -> tuple[Row, bytes]:
    meta, payload = _manifest(path)
    for _ in rows(path, manifest=meta):
        pass
    return meta, payload


def archive_info(path: Path) -> Row:
    """Verify a frozen prefix. Complete is true only for a cleanly ended recording."""
    return _verified_manifest(Path(path))[0]


def freeze(path: Path, output: Path) -> Row:
    """Pin the verified prefix in a new directory. Sealed segments on one filesystem share immutable data."""
    meta, payload = _verified_manifest(path)
    output.mkdir()
    for index in range(1, len(meta["segments"]) + 1):
        source = path / f"{index:06d}.jsonl.gz"
        target = output / source.name
        try:
            os.link(source, target)
        except OSError:
            with source.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
    with (output / "universe.json").open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    return meta
