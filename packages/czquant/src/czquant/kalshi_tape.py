"""Sealed Kalshi recordings. A directory holds independently replayable compressed segments."""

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
from copy import deepcopy
from pathlib import Path
from typing import Any

Row = dict[str, Any]
DEFAULT_CHUNK_SECONDS = 3600
DEFAULT_MIN_FREE_BYTES = 1 << 30
DEFAULT_MAX_BYTES = 10 << 30

_COMPACT = json.JSONEncoder(allow_nan=False, separators=(",", ":")).encode
_CANONICAL = json.JSONEncoder(allow_nan=False, separators=(",", ":"), sort_keys=True).encode


def _encode(row: Row, *, canonical: bool = False) -> bytes:
    return ((_CANONICAL if canonical else _COMPACT)(row) + "\n").encode()


def _manifest(path: Path) -> Path:
    return path / "manifest.json" if path.is_dir() else path.with_name(path.name + ".manifest.json")


def _publish(path: Path, data: Row) -> str:
    target = _manifest(path)
    digest = hashlib.sha256(_encode(data, canonical=True)).hexdigest()
    payload = {**data, "manifest_sha256": digest}
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("xb") as f:
        f.write(_encode(payload))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(target)
    if os.name == "posix":
        fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return digest


def _metadata(path: Path) -> Row:
    manifest = _manifest(path)
    if not manifest.is_file():
        raise ValueError("missing Kalshi recording manifest")
    meta = json.loads(manifest.read_bytes())
    if not isinstance(meta, dict):
        raise ValueError("invalid Kalshi manifest")
    digest = meta.pop("manifest_sha256", None)
    if digest != hashlib.sha256(_encode(meta, canonical=True)).hexdigest():
        raise ValueError("invalid Kalshi manifest checksum")
    if meta.get("version") != 1 or meta.get("complete") is not True:
        raise ValueError("interrupted or unsealed Kalshi recording")
    return {**meta, "manifest_sha256": digest}


class _Coverage:
    def __init__(self, event: str, policy: str):
        self.event, self.policy = event, policy
        self.start = self.end = 0.0
        self.count = 0
        self.sid: int | None = None
        self.first_seq: int | None = None
        self.last_seq: int | None = None
        self.digest = hashlib.sha256()

    def add(self, row: Row, line: bytes) -> None:
        at = row["at"]
        if row.get("v") != 1 or "error" in row or type(at) not in (int, float) or not math.isfinite(at) or at <= self.end:
            raise ValueError("interrupted recording or invalid observation time")
        frame = row.get("frame")
        if frame is None:
            if row["event"]["event_ticker"] != self.event or not row["markets"]:
                raise ValueError("wrong event or empty checkpoint")
        elif not self.count:
            raise ValueError("segment must start with a checkpoint")
        if self.policy == "websocket":
            header = row["stream"] if frame is None else frame
            sid = header.get("sid", header.get("msg", {}).get("sid"))
            seq = header.get("seq")
            if frame is not None and seq is None and header.get("type") in ("ok", "subscribed"):
                seq = self.last_seq
            if type(sid) is not int or type(seq) is not int or self.sid not in (None, sid):
                raise ValueError("invalid subscription or sequence")
            if self.last_seq is None:
                self.sid, self.first_seq = sid, seq
            elif seq != self.last_seq + int(frame is not None and header.get("seq") is not None):
                raise ValueError("sequence gap at Kalshi recording boundary")
            self.last_seq = seq
        elif frame is not None or "stream" in row:
            raise ValueError("mixed recording policy")
        if not self.count:
            self.start = at
        self.end = at
        self.count += 1
        self.digest.update(line)

    def fields(self) -> Row:
        return {"start": self.start, "end": self.end, "count": self.count, "sha256": self.digest.hexdigest(),
                "sid": self.sid, "first_seq": self.first_seq, "last_seq": self.last_seq}

    def verify(self, meta: Row) -> None:
        if not self.count or any(meta.get(k) != v for k, v in self.fields().items()):
            raise ValueError("Kalshi recording coverage or checksum mismatch")


class Tape:
    """Write one uninterrupted event capture at a new path. Reopen sealed segments after a failed run."""

    def __init__(self, path: str | Path, *, event: str, environment: str, policy: str, clock: Row,
                 chunk_seconds: float = DEFAULT_CHUNK_SECONDS, min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
                 max_bytes: int = DEFAULT_MAX_BYTES):
        if (not event or not environment or policy not in {"rest", "websocket"} or not isinstance(clock, dict)
                or not math.isfinite(chunk_seconds) or chunk_seconds <= 0
                or type(min_free_bytes) is not int or min_free_bytes < 0 or type(max_bytes) is not int or max_bytes <= 0):
            raise ValueError("invalid Kalshi capture policy or disk limits")
        self.path = Path(path)
        self.segmented = self.path.suffix != ".jsonl"
        self.meta = {"version": 1, "session": uuid.uuid4().hex, "event": event, "environment": environment,
                     "policy": policy, "clock": deepcopy(clock), "chunk_seconds": chunk_seconds}
        _encode(self.meta, canonical=True)
        self.chunk_seconds = chunk_seconds
        self.min_free_bytes = min_free_bytes
        self.max_bytes = max_bytes
        self._used = 0
        self._free = 0
        self._checked = -math.inf
        self._parts: list[str] = []
        self._seals: list[str] = []
        self._all = _Coverage(event, policy)
        self._segment = _Coverage(event, policy)
        self._closed = False
        self._failed = False
        self._seed = False
        self._start = 0.0
        self._depth: Any = None
        self._event: Row = {}
        self._series: Row = {}
        self._raw: Any = None
        self._out: Any = None

    def opening_clock(self, request_ms: float, sent_ms: int, read_ms: float) -> None:
        """Bound local minus exchange time from a subscription reply before the first checkpoint."""
        if self._all.count or self._closed or read_ms < request_ms or type(sent_ms) is not int:
            raise ValueError("invalid Kalshi opening clock evidence")
        if not self.meta["clock"]:
            self.meta["clock"] = {"method": "subscription", "request_ms": request_ms, "sent_ms": sent_ms,
                                  "read_ms": read_ms, "offset_ms": (request_ms + read_ms) / 2 - sent_ms,
                                  "uncertainty_ms": (read_ms - request_ms) / 2 + 1}

    def __enter__(self) -> Tape:
        if self.segmented:
            self.path.mkdir()
        else:
            if _manifest(self.path).exists():
                raise FileExistsError(str(self.path))
            self._open(self.path)
        return self

    def _open(self, path: Path) -> None:
        self._current = path
        self._raw = path.open("xb")
        self._out = (gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=self._raw, mtime=0)
                     if self.segmented else self._raw)

    def _append(self, row: Row, *, seed: bool = False) -> None:
        line = _encode({**row, "_capture": self.meta["session"]})
        now = time.monotonic()
        if now - self._checked >= 1:
            self._free = shutil.disk_usage(self._current.parent).free
            self._checked = now
        if len(line) + self._used > self.max_bytes or self._free - len(line) < self.min_free_bytes:
            raise OSError("Kalshi recording reached disk limit")
        self._segment.add(row, line)
        if not seed:
            self._all.add(row, line)
        self._out.write(line)
        self._used += len(line)
        self._free -= len(line)

    def _seal(self, complete: bool) -> None:
        if self._raw is None:
            return
        try:
            if self.segmented:
                self._out.close()
            self._raw.flush()
            os.fsync(self._raw.fileno())
        finally:
            self._raw.close()
            self._raw = None
        meta = {**self.meta, **self._segment.fields(), "seed": self._seed, "complete": complete}
        self._seals.append(_publish(self._current, meta))
        self._parts.append(self._current.name)

    def write(self, row: Row) -> None:
        """Write a complete checkpoint or subsequent ordered frame. Never bridge a disconnect."""
        from .kalshi_market import KalshiDepth, KalshiMarket

        if self._closed or self._failed:
            raise ValueError("Kalshi tape is closed or interrupted")
        self._failed = True
        at = row["at"]
        if self.segmented and (self._raw is None or at - self._start >= self.chunk_seconds):
            self._seal(True)
            self._open(self.path / f"{len(self._parts) + 1:06d}.jsonl.gz")
            self._segment = _Coverage(self._all.event, self._all.policy)
            self._start = at
            self._seed = self._depth is not None and "frame" in row
            if self._seed and self._depth is not None:
                self._append(self._depth.poll(self._event, self._series, self._all.end), seed=True)
        if "frame" not in row:
            KalshiMarket.from_poll(row)
        if "frame" in row and self._depth is not None:
            self._depth.apply(row["frame"])
        elif "stream" in row:
            checkpoint = KalshiDepth.restore(row)
            if self._depth and checkpoint.books != self._depth.books:
                raise ValueError("checkpoint differs from received depth")
            self._depth = checkpoint
            self._event = {**row["event"], "markets": [m["market"] for m in row["markets"].values()]}
            self._series = row["series"]
        self._append(row)
        self._failed = False

    def gap(self, reason: str) -> None:
        """Mark this session interrupted. A restart requires a new path and fresh checkpoint."""
        if self._closed:
            return
        self._closed = True
        if not self.segmented and self._raw is not None:
            self._out.write(_encode({"v": 1, "at": time.time(), "error": reason}))
        self._seal(self.segmented and not self._failed and self._segment.count > 0)
        if self.segmented:
            _publish(self.path, {**self.meta, "complete": False, "error": reason, "segments": self._parts,
                                 "segment_sha256": self._seals})

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._closed:
            return
        if exc_type is not None or self._failed or not self._all.count:
            self.gap(exc_type.__name__ if exc_type else "incomplete")
            return
        self._closed = True
        self._seal(True)
        if self.segmented:
            _publish(self.path, {**self.meta, **self._all.fields(), "complete": True, "segments": self._parts,
                                 "segment_sha256": self._seals})


def _verified(path: Path, meta: Row) -> Iterator[Row]:
    total = _Coverage(meta["event"], meta["policy"])
    files = meta.get("segments") if path.is_dir() else [path.name]
    if not isinstance(files, list) or not files:
        raise ValueError("missing Kalshi segments")
    if path.is_dir() and len(meta["segment_sha256"]) != len(files):
        raise ValueError("missing Kalshi segment seal")
    for i, name in enumerate(files, 1):
        if path.is_dir() and name != f"{i:06d}.jsonl.gz":
            raise ValueError("missing or unordered Kalshi segments")
        part = path / name if path.is_dir() else path
        info = _metadata(part) if path.is_dir() else meta
        if path.is_dir() and info["manifest_sha256"] != meta["segment_sha256"][i - 1]:
            raise ValueError("Kalshi segment seal mismatch")
        if any(info[k] != meta[k] for k in ("session", "event", "environment", "policy", "clock")):
            raise ValueError("mixed recording sessions")
        piece = _Coverage(meta["event"], meta["policy"])
        with gzip.open(part, "rb") if part.suffix == ".gz" else part.open("rb") as stream:
            for index, line in enumerate(stream):
                row = json.loads(line)
                if row.pop("_capture", None) != meta["session"]:
                    raise ValueError("unexpected recording session")
                piece.add(row, line)
                if path.is_dir() and index == 0 and info["seed"]:
                    if row["at"] != total.end or piece.last_seq != total.last_seq or piece.sid != total.sid:
                        raise ValueError("invalid rotation checkpoint")
                    continue
                total.add(row, line)
                yield row
        piece.verify(info)
    total.verify(meta)


def read_rows(path: str | Path) -> Iterator[Row]:
    """Yield tape rows once, validating checksums through exhaustion. Untagged legacy files are diagnostic only."""
    source = Path(path)
    try:
        if source.is_file() and source.suffix == ".jsonl" and not _manifest(source).exists():
            with source.open("rb") as stream:
                for line in stream:
                    row = json.loads(line)
                    if "_capture" in row:
                        raise ValueError("interrupted Kalshi recording without a manifest")
                    yield row
            return
        yield from _verified(source, _metadata(source))
    except (OSError, EOFError, KeyError, TypeError, zlib.error) as exc:
        raise ValueError("damaged or incomplete Kalshi recording") from exc


def tape_info(path: str | Path) -> Row:
    """Validate the entire recording. SHA-256 covers uncompressed rows, excluding rotation seeds for a directory.

    manifest_sha256 binds the source, clock, coverage and ordered segment seals.
    """
    source = Path(path)
    try:
        meta = _metadata(source)
        for _ in _verified(source, meta):
            pass
    except (OSError, EOFError, KeyError, TypeError, zlib.error) as exc:
        raise ValueError("damaged or incomplete Kalshi recording") from exc
    return meta
