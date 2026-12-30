"""Offline recording integrity, rotation and recovery checks."""

import gzip
import hashlib
import json
from types import SimpleNamespace

import pytest
from czquant.kalshi_market import KalshiDepth, KalshiMarket
from czquant.kalshi_tape import Tape, read_rows, tape_info

EVENT = {"event_ticker": "E", "series_ticker": "S", "markets": [{"ticker": "A", "event_ticker": "E"}]}
SERIES = {"ticker": "S"}
CLOCK = {"uncertainty_ms": 7}
SNAP = {"type": "orderbook_snapshot", "sid": 1, "seq": 1,
        "msg": {"market_ticker": "A", "yes_dollars_fp": [["0.40", "10"]], "no_dollars_fp": [["0.50", "5"]]}}
DELTA = {"type": "orderbook_delta", "sid": 1, "seq": 2, "sending_ts_ms": 101990,
         "msg": {"market_ticker": "A", "price_dollars": "0.4", "delta_fp": "3.00", "side": "yes"}}


def observations():
    book = KalshiDepth(["A"])
    book.apply(SNAP)
    yield book.poll(EVENT, SERIES, 100)
    yield {"v": 1, "at": 102, "frame": DELTA}
    book.apply(DELTA)
    yield book.poll(EVENT, SERIES, 103)
    yield {"v": 1, "at": 104, "frame": {**DELTA, "seq": 3}}


def sink(path, **kw):
    return Tape(path, event="E", policy="websocket", clock=CLOCK, environment="demo", chunk_seconds=2, **kw)


def record(path):
    with sink(path) as tape:
        for row in observations():
            tape.write(row)


def replay(path):
    market = KalshiMarket.replay(path)
    result = []
    while market.advance():
        result.append((market.now(), market.snapshot(["A"])["A"].yes_bids[0][1]))
    return result


def test_hour_boundary_delta_applies_once_with_independent_segment_recovery(tmp_path):
    path = tmp_path / "run"
    record(path)
    assert list(read_rows(path)) == list(observations())
    assert replay(path) == [(100, 10), (102, 13), (103, 13), (104, 16)]
    info = tape_info(path)
    assert (info["event"], info["policy"], info["environment"], info["clock"]) == ("E", "websocket", "demo", CLOCK)
    assert (info["start"], info["end"], info["count"], info["first_seq"], info["last_seq"]) == (100, 104, 4, 1, 3)
    first, second, third = [path / f for f in info["segments"]]
    assert replay(first) == [(100, 10)]
    assert replay(second) == [(100, 10), (102, 13), (103, 13)]
    assert replay(third) == [(103, 13), (104, 16)]
    assert tape_info(second)["sha256"] == hashlib.sha256(gzip.decompress(second.read_bytes())).hexdigest()


def test_sealed_jsonl_is_compatible_and_rejects_clean_line_truncation(tmp_path):
    path = tmp_path / "run.jsonl"
    record(path)
    assert tape_info(path)["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert list(read_rows(path)) == list(observations())
    with pytest.raises(FileExistsError), sink(path):
        pass
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    with pytest.raises(ValueError, match=r"coverage|checksum"):
        tape_info(path)


@pytest.mark.parametrize("tamper", ["missing_chunk", "edited_chunk", "truncated_chunk", "foreign_chunk", "manifest"])
def test_detects_lost_or_changed_segments(tmp_path, tamper):
    path = tmp_path / "run"
    record(path)
    chunk = path / "000002.jsonl.gz"
    if tamper == "missing_chunk":
        chunk.rename(path / "moved")
    elif tamper == "edited_chunk":
        raw = gzip.decompress(chunk.read_bytes()).replace(b"3.00", b"6.00")
        chunk.write_bytes(gzip.compress(raw))
    elif tamper == "truncated_chunk":
        chunk.write_bytes(chunk.read_bytes()[:-4])
    elif tamper == "foreign_chunk":
        other = tmp_path / "other"
        record(other)
        chunk.write_bytes((other / chunk.name).read_bytes())
    else:
        manifest = path / "manifest.json"
        manifest.write_bytes(manifest.read_bytes().replace(b"demo", b"production"))
    with pytest.raises(ValueError):
        tape_info(path)


def test_interruption_retains_only_sealed_prefix_and_restart_is_distinct(tmp_path):
    path = tmp_path / "session"
    with pytest.raises(ConnectionError), sink(path) as tape:
        for row in observations():
            tape.write(row)
        raise ConnectionError
    with pytest.raises(ValueError, match="interrupted"):
        replay(path)
    assert replay(path / "000002.jsonl.gz") == [(100, 10), (102, 13), (103, 13)]
    with pytest.raises(FileExistsError), sink(path):
        pass
    restarted = tmp_path / "restart"
    record(restarted)
    assert tape_info(restarted)["session"] != tape_info(path / "000002.jsonl.gz")["session"]
    assert replay(restarted)[0] == (100, 10)


def test_unsealed_jsonl_cannot_pass_as_legacy_or_reopen(tmp_path):
    path = tmp_path / "open.jsonl"
    with sink(path) as tape:
        tape.write(next(observations()))
        tape.gap("SocketError")
        with pytest.raises(ValueError, match="interrupted"):
            tape.write(next(observations()))
    assert json.loads(path.read_bytes().splitlines()[-1])["error"] == "SocketError"
    with pytest.raises(ValueError, match="interrupted"):
        replay(path)
    copied = tmp_path / "copy.jsonl"
    copied.write_bytes(path.read_bytes().splitlines()[0] + b"\n")
    with pytest.raises(ValueError, match="without a manifest"):
        replay(copied)
    legacy = tmp_path / "legacy.jsonl"
    legacy.write_text(json.dumps(next(observations())) + "\n")
    assert replay(legacy) == [(100, 10)]
    with pytest.raises(ValueError, match="manifest"):
        tape_info(legacy)


@pytest.mark.parametrize("policy", ["sequence", "checkpoint", "chronology", "event"])
def test_invalid_coverage_never_seals(tmp_path, policy):
    path = tmp_path / "bad"
    rows = list(observations())
    if policy == "sequence":
        rows[1]["frame"] = {**DELTA, "seq": 3}
    elif policy == "checkpoint":
        rows[2]["markets"]["A"]["book"]["orderbook_fp"]["yes_dollars"][0][1] = "9"
    elif policy == "chronology":
        rows[1]["at"] = rows[0]["at"]
    else:
        rows[0]["event"]["event_ticker"] = "OTHER"
    with pytest.raises(ValueError), sink(path) as tape:
        for row in rows:
            tape.write(row)
    with pytest.raises(ValueError, match="interrupted"):
        tape_info(path)


@pytest.mark.parametrize("limit", ["headroom", "budget"])
def test_disk_limit_stops_without_overwriting_existing_data(tmp_path, monkeypatch, limit):
    monkeypatch.setattr("czquant.kalshi_tape.shutil.disk_usage", lambda _: SimpleNamespace(free=100_000))
    options = {"min_free_bytes": 100_000} if limit == "headroom" else {"min_free_bytes": 0, "max_bytes": 5}
    path = tmp_path / "run"
    with pytest.raises(OSError, match="disk limit"), sink(path, **options) as tape:
        tape.write(next(observations()))
    with pytest.raises(ValueError, match="interrupted"):
        tape_info(path)


def test_rest_rotates_at_full_observation_without_extra_seed(tmp_path):
    path = tmp_path / "rest"
    with Tape(path, event="E", environment="production", policy="rest", clock={}, chunk_seconds=1) as tape:
        for row in observations():
            if "stream" in row:
                del row["stream"]
                tape.write(row)
    assert tape_info(path)["count"] == 2
    assert replay(path) == [(100, 10), (103, 13)]
    assert replay(path / "000002.jsonl.gz") == [(103, 13)]


def test_manifest_binds_source_and_all_seals(tmp_path):
    path = tmp_path / "run"
    record(path)
    info = tape_info(path)
    expected = [tape_info(path / name)["manifest_sha256"] for name in info["segments"]]
    assert info["segment_sha256"] == expected
    payload = dict(info)
    expected_digest = payload.pop("manifest_sha256")
    canonical = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    assert hashlib.sha256(canonical).hexdigest() == expected_digest


def test_visible_chunks_without_completed_session_are_recoverable_individually(tmp_path):
    path = tmp_path / "run"
    record(path)
    (path / "manifest.json").rename(path / "unpublished")
    with pytest.raises(ValueError, match="manifest"):
        tape_info(path)
    assert replay(path / "000002.jsonl.gz") == [(100, 10), (102, 13), (103, 13)]


def test_bounded_replay_checks_later_segment_corruption(tmp_path):
    path = tmp_path / "run"
    record(path)
    chunk = path / "000003.jsonl.gz"
    chunk.write_bytes(chunk.read_bytes()[:-4])
    market = KalshiMarket.replay(path, stop="1970-01-01T00:01:42+00:00")
    with pytest.raises(ValueError, match="damaged"):
        while market.advance():
            pass
