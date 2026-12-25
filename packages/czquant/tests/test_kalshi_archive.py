"""Offline universe records retain one catalog and one ordered sequence across rotations."""

import gzip
import json
from types import SimpleNamespace

import pytest
from czquant.kalshi_archive import Archive, archive_info, rows


def archive(path, **kwargs):
    params = {"environment": "test", "interval_ms": 100, "chunk_seconds": 1, "min_free_bytes": 0, "max_bytes": 10000}
    return Archive(path, **{**params, **kwargs})


CATALOG = {"kind": "catalog", "at": 100, "events": [{"event_ticker": "E", "markets": [{"ticker": "T"}]}],
           "series": {"S": {"ticker": "S"}}}
SNAP = {"kind": "frame", "at": 100.1, "frame": {"type": "orderbook_snapshot", "sid": 9, "seq": 17,
        "msg": {"market_ticker": "T", "yes_dollars_fp": [["0.25", "10"]], "no_dollars_fp": []}}}
READY = {"kind": "ready", "at": 100.1}
DELTA = {"kind": "frame", "at": 101, "frame": {"type": "orderbook_delta", "sid": 9, "seq": 18,
         "msg": {"market_ticker": "T", "price_dollars": "0.25", "side": "yes", "delta_fp": "3"}}}
STATUS = {"kind": "lifecycle", "at": 101, "msg": {"market_ticker": "T", "event_type": "determined"}}
BEAT = {"kind": "heartbeat", "at": 102}


def test_rotate_once_without_synthetic_frames_and_pin_online_prefix(tmp_path):
    path = tmp_path / "session"
    with archive(path) as writer:
        writer.write(CATALOG)
        writer.opening_clock(100000, 100004, 100010)
        writer.write(SNAP)
        writer.write(READY)
        writer.write(DELTA)
        prefix = archive_info(path)
        assert not prefix["complete"] and prefix["count"] == 3
        assert list(rows(path)) == [CATALOG, SNAP, READY]
        writer.write(STATUS)
        writer.write({**CATALOG, "at": 101.8})
        writer.write(BEAT)
    assert list(rows(path, manifest=prefix)) == [CATALOG, SNAP, READY]
    assert list(rows(path)) == [CATALOG, SNAP, READY, DELTA, STATUS, {**CATALOG, "at": 101.8}, BEAT]
    info = archive_info(path)
    assert info["start"] == 100.1 and info["end"] == 102 and info["complete"]
    assert [part["count"] for part in info["segments"]] == [3, 3, 1]
    assert info["clock"]["offset_ms"] == 1 and info["clock"]["uncertainty_ms"] == 6
    assert info["interval_ms"] == 100 and info["environment"] == "test"
    assert info["manifest_sha256"] != prefix["manifest_sha256"] and info["sha256"] != prefix["sha256"]
    with pytest.raises(FileExistsError), archive(path):
        pytest.fail("cannot overwrite an existing recording")


def test_interrupt_preserves_prefix_but_never_claims_completion(tmp_path):
    path = tmp_path / "session"
    with pytest.raises(ConnectionError), archive(path) as writer:
        for row in (CATALOG, SNAP, READY, DELTA):
            writer.write(row)
        raise ConnectionError
    assert not archive_info(path)["complete"]
    assert list(rows(path)) == [CATALOG, SNAP, READY, DELTA]
    with pytest.raises(ValueError, match="closed"):
        writer.write(BEAT)


def test_sequenced_ack_is_not_an_opening_snapshot(tmp_path):
    ack = {"kind": "frame", "at": 100.1, "frame": {"type": "subscribed", "sid": 9, "seq": 16}}
    path = tmp_path / "session"
    with archive(path) as writer:
        for row in (CATALOG, ack, SNAP, READY):
            writer.write(row)
    assert list(rows(path)) == [CATALOG, ack, SNAP, READY]
    with pytest.raises(ValueError, match="ready"), archive(tmp_path / "bad") as writer:
        for row in (CATALOG, ack, READY):
            writer.write(row)


@pytest.mark.parametrize("fault", ["truncate", "replace", "missing", "manifest", "sequence"])
def test_corrupt_archive_never_validates(tmp_path, fault):
    path = tmp_path / "session"
    with archive(path) as writer:
        for row in (CATALOG, SNAP, READY, DELTA, BEAT):
            writer.write(row)
    part = path / "000002.jsonl.gz"
    if fault == "truncate":
        part.write_bytes(part.read_bytes()[:-1])
    elif fault == "replace":
        part.write_bytes(gzip.compress(gzip.decompress(part.read_bytes()).replace(b'"3"', b'"9"')))
    elif fault == "missing":
        part.unlink()
    elif fault == "sequence":
        part.write_bytes(gzip.compress(gzip.decompress(part.read_bytes()).replace(b'"seq":18', b'"seq":19')))
    else:
        manifest = path / "universe.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "environment": "other"}))
    with pytest.raises(ValueError, match="sequence" if fault == "sequence" else "Kalshi"):
        archive_info(path)


@pytest.mark.parametrize("bad", [
    {**DELTA, "frame": {**DELTA["frame"], "seq": 19}},
    {**DELTA, "frame": {**DELTA["frame"], "sid": 10}},
    {**DELTA, "at": 99}, READY, {"kind": "unknown", "at": 101},
])
def test_discontinuity_stops_writes(tmp_path, bad):
    with pytest.raises(ValueError), archive(tmp_path / "session") as writer:
        for row in (CATALOG, SNAP, READY, bad):
            writer.write(row)
    with pytest.raises(ValueError, match="closed"):
        writer.write(BEAT)


def test_incomplete_initial_snapshot_rejected(tmp_path):
    path = tmp_path / "session"
    with pytest.raises(ValueError, match="incomplete"), archive(path) as writer:
        writer.write(CATALOG)
        writer.write(SNAP)
    with pytest.raises(ValueError, match="missing"):
        archive_info(path)


@pytest.mark.parametrize("limits", [{"max_bytes": 20}, {"min_free_bytes": 1000}])
def test_storage_limits_stop_before_publishing(tmp_path, monkeypatch, limits):
    monkeypatch.setattr("czquant.kalshi_archive.shutil.disk_usage", lambda _: SimpleNamespace(free=1000))
    path = tmp_path / "trial"
    with pytest.raises(OSError, match="disk limit"), archive(path, **limits) as writer:
        writer.write(CATALOG)
    assert not (path / "universe.json").exists()
