"""Bounded Kalshi history is immutable under later recording and requires one sealed session."""

import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from czquant.kalshi_archive import Archive, archive_info, freeze
from czquant.kalshi_history import history


def at(seconds):
    return datetime.fromtimestamp(seconds, UTC)


def beat(seconds):
    return {"kind": "heartbeat", "at": seconds}


OPENING = [
    {"kind": "catalog", "at": 99, "events": [{"event_ticker": "E", "markets": [{"ticker": "T"}]}],
     "series": {"S": {"ticker": "S"}}},
    {"kind": "frame", "at": 99.9, "frame": {"type": "orderbook_snapshot", "sid": 4, "seq": 7,
     "msg": {"market_ticker": "T", "yes_dollars_fp": [["0.5", "2"]], "no_dollars_fp": []}}},
    {"kind": "ready", "at": 100},
]


def archive(path, *, session="session-id", interval=100, chunk=1):
    writer = Archive(path, environment="test", interval_ms=interval, chunk_seconds=chunk,
                     min_free_bytes=0, max_bytes=10000)
    writer.meta["session"] = session
    return writer


def record(path, *times, start=100, **kwargs):
    with archive(path, **kwargs) as writer:
        for row in OPENING:
            writer.write({**row, "at": row["at"] + (start - 100)})
        for t in times:
            writer.write(beat(t))


def test_history_includes_warmup_and_excludes_all_cutoff_rows(tmp_path):
    root = tmp_path / "direct"
    record(root, 101, 102, 102, 103)
    stream, info = history(root, at(101), at(102))
    assert list(stream) == [*OPENING, beat(101)]
    raw = b"".join(gzip.decompress(p.read_bytes()) for p in sorted(root.glob("*.jsonl.gz"))[:3])
    assert info["sha256"] == hashlib.sha256(raw).hexdigest()
    assert info["count"] == 4 and info["raw_bytes"] == len(raw) and info["last_seq"] == 7
    assert info["start"] == 100 and info["range_start"] == 101 and info["end"] == 102
    assert info["session"] == "session-id" and info["complete"]
    wall = timezone(timedelta(hours=-7))
    assert history(root, at(101).astimezone(wall), at(102).astimezone(wall))[1] == info
    shifted = history(root, at(100), at(102))[1]
    assert shifted["sha256"] == info["sha256"] and shifted["manifest_sha256"] != info["manifest_sha256"]
    assert history(root, at(101), at(101.5))[1]["manifest_sha256"] != info["manifest_sha256"]


def test_history_accepts_real_time_recordings(tmp_path):
    record(tmp_path / "raw", 101, 102, interval=0)
    assert history(tmp_path, at(100), at(102))[1]["interval_ms"] == 0


def test_live_growth_freeze_and_completion_do_not_change_history(tmp_path):
    root = tmp_path / "capture" / "session-0001"
    root.parent.mkdir()
    with archive(root) as writer:
        writer.opening_clock(99000, 99000, 99010)
        for row in [*OPENING, beat(101), beat(102)]:
            writer.write(row)
        with pytest.raises(ValueError, match="sealed"):
            history(tmp_path, at(100), at(102))
        writer.write(beat(103))
        stream, info = history(tmp_path, at(100), at(102))
        assert not freeze(root, tmp_path / "copy")["complete"]
        writer.write(beat(104))
        assert history(tmp_path, at(100), at(102))[1] == info
    assert list(stream) == [*OPENING, beat(101)]
    assert info["clock"]["offset_ms"] == 5 and archive_info(root)["complete"]
    assert history(tmp_path, at(100), at(102))[1] == info
    assert history(root.parent, at(100), at(102))[1] == info


@pytest.mark.parametrize("change", [{"interval": 1000}, {"times": (100.5, 102, 103)}])
def test_same_session_with_different_evidence_fails_closed(tmp_path, change):
    record(tmp_path / "one", 101, 102)
    record(tmp_path / "two", *change.get("times", (101, 102)), interval=change.get("interval", 100))
    with pytest.raises(ValueError, match="conflicting"):
        history(tmp_path, at(100), at(102))


def test_later_market_data_in_sealing_segment_is_not_part_of_identity(tmp_path):
    record(tmp_path / "one", 101, 102, 103, chunk=30)
    record(tmp_path / "two", 101, 104, 105, 106, chunk=30)
    stream, info = history(tmp_path, at(100), at(102))
    assert list(stream) == [*OPENING, beat(101)]
    assert info == history(tmp_path / "two", at(100), at(102))[1]


def test_independent_sessions_with_same_content_need_explicit_selection(tmp_path):
    record(tmp_path / "first", 101, 102, session="one")
    record(tmp_path / "second", 101, 102, session="two")
    with pytest.raises(ValueError, match=r"ambiguous.*one.*two"):
        history(tmp_path, at(100), at(102))
    stream, info = history(tmp_path, at(100), at(102), session="two")
    assert info["session"] == "two" and list(stream) == [*OPENING, beat(101)]
    with pytest.raises(ValueError, match="sealed"):
        history(tmp_path, at(100), at(102), session="absent")


@pytest.mark.parametrize("start,stop", [(99, 101), (101, 103), (100, 104), (103, 105)])
def test_never_splice_sessions_or_backfill_before_readiness(tmp_path, start, stop):
    record(tmp_path / "early", 101, 102, session="one")
    record(tmp_path / "late", 104, start=103, session="two")
    with pytest.raises(ValueError, match="continuous"):
        history(tmp_path, at(start), at(stop))


@pytest.mark.parametrize("fault", ["missing", "partial", "seal", "tail", "sequence"])
def test_damaged_segment_through_cutoff_rejected_before_replay(tmp_path, fault):
    root = tmp_path / "direct"
    record(root, 101, 102, 103, chunk=30)
    part = root / "000001.jsonl.gz"
    if fault == "missing":
        part.unlink()
    elif fault == "partial":
        part.write_bytes(part.read_bytes()[:-1])
    elif fault == "seal":
        manifest = root / "universe.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "environment": "other"}))
    else:
        old, new = (b"103", b"105") if fault == "tail" else (b'"seq":7', b'"seq":4')
        part.write_bytes(gzip.compress(gzip.decompress(part.read_bytes()).replace(old, new)))
    with pytest.raises(ValueError, match="Kalshi"):
        history(root, at(100), at(102))


def test_never_reads_later_segments_but_revalidates_selected_files_on_replay(tmp_path):
    root = tmp_path / "direct"
    record(root, 101, 102, 103, 104)
    (root / "000005.jsonl.gz").unlink()
    stream, _ = history(root, at(100), at(102))
    assert list(stream) == [*OPENING, beat(101)]
    with pytest.raises(ValueError, match="damaged"):
        history(root, at(100), at(103))
    pinned, _ = history(root, at(100), at(102))
    (root / "000004.jsonl.gz").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="damaged"):
        list(pinned)


@pytest.mark.parametrize("start,stop", [(at(101), at(101)), (at(102), at(101)), (at(101).replace(tzinfo=None), at(102))])
def test_history_requires_increasing_aware_bounds(tmp_path, start, stop):
    with pytest.raises(ValueError, match="start"):
        history(tmp_path, start, stop)
