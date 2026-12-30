"""The reduced tape and its replay, on small hand-made recordings. No network."""
import gzip
import json
import math
import pickle
import random
from datetime import UTC, datetime

import pytest
from param_grid import catalog, rank, tape_filter, trial
from param_grid.grid import AXES, LIVE, candidates, combinations
from param_grid.report import write

T0 = 1798000000.0


def iso(t):
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def market(event, leg, *, closes=T0 + 40 * 86400, opens=T0 - 86400, settled=None, value=None, title=None):
    m = {"ticker": f"{event}-{leg}", "event_ticker": event, "created_time": iso(opens), "open_time": iso(opens), "close_time": iso(closes),
         "expected_expiration_time": iso(T0 + 40 * 86400), "latest_expiration_time": iso(T0 + 40 * 86400), "settlement_timer_seconds": 0,
         "strike_type": "structured", "yes_sub_title": title or leg, "rules_primary": "If so, resolves to Yes.",
         "status": "active", "result": "", "settlement_value_dollars": None}
    if settled is not None:
        m.update(settlement_ts=iso(settled), settlement_value_dollars=value, result="yes" if value == "1.0000" else "no")
    return m


def event(name, legs=("A", "B", "Tie"), **kw):
    values = kw.pop("values", None)
    return {"event_ticker": name, "series_ticker": name.split("-")[0], "title": "Test", "category": "x", "mutually_exclusive": True,
            "markets": [market(name, leg, value=values[i] if values else None, **kw) for i, leg in enumerate(legs)]}


def meta_of(*events):
    return {"events": {e["event_ticker"]: e for e in events},
            "series": {e["series_ticker"]: {"ticker": e["series_ticker"], "fee_multiplier": 1, "fee_type": "quadratic"} for e in events}}


def line(at, kind, ticker, payload, sent=None):
    row = {"v": 1, "ts_local": round(at * 1e6), "ts_exchange": round((at if sent is None else sent) * 1000), "ticker": ticker, "type": kind,
           "payload": payload}
    return (json.dumps(row, separators=(",", ":")) + "\n").encode()


def checkpoint(ticker, ask, depth=100):
    return line(T0, "checkpoint", ticker, {"yes": [[round(ask - 0.02, 2), depth]], "no": [[round(1 - ask, 2), depth]]})


def delta(at, ticker, side, price, change, sent=None):
    return line(at, "delta", ticker, {"type": "orderbook_delta", "sid": 1, "seq": 1, "msg": {
        "market_ticker": ticker, "side": side, "price_dollars": f"{price:.4f}", "delta_fp": f"{change:.2f}"}}, sent)


def tape(tmp_path, meta, lines, *, beats=True, until=600.0, **kw):
    """A file with an unrelated market ticking ten times a second, so the feed is current."""
    path = tmp_path / "x.jsonl.gz"
    head = [line(T0, "meta", None, {"event": "file", "books": 3}), *[x for x in lines if b'"checkpoint"' in x]]
    body = [x for x in lines if b'"checkpoint"' not in x]
    if beats:
        body += [delta(T0 + 0.05 + i / 10, "OTHER-X", "yes", 0.5, 1) for i in range(int(until * 10))]
    body.sort(key=lambda x: json.loads(x)["ts_local"])
    with gzip.open(path, "wb") as f:
        f.writelines(head + body)
    wanted = {m["ticker"].encode() for e in meta["events"].values() for m in e["markets"]}
    return tape_filter.merge([tape_filter.scan(tape_filter.read_tape(path, wanted), meta, **kw)], meta, kw.get("everything", False))


def gap_lines(name="KXT-1", at=100.0, close=None):
    """Asks of 0.40 + 0.30 + 0.40; the first drops to 0.20, so a set costs 0.90 plus fees."""
    a, b, c = (f"{name}-{x}" for x in ("A", "B", "Tie"))
    out = [checkpoint(a, 0.40), checkpoint(b, 0.30), checkpoint(c, 0.40), delta(T0 + at, a, "no", 0.80, 50)]
    return out + ([delta(T0 + at + close, a, "no", 0.80, -50)] if close else [])


SETTINGS = {"min_net": 0.05, "reserve_frac": 0.0, "max_event_frac": 0.5}


def test_a_gap_is_traded_with_fees_and_paid_when_the_event_settles(tmp_path):
    meta = meta_of(event("KXT-1", closes=T0 + 300, settled=T0 + 400, values=("1.0000", "0.0000", "0.0000")))
    result = trial.run(trial.Script(tape(tmp_path, meta, gap_lines())), 100, SETTINGS)
    (t,) = result["trades"]
    assert t["settled"] and not t["repairs"] and t["pays"] == T0 + 400
    assert t["at"] == pytest.approx(T0 + 100 + 0.05 + 0.076, abs=0.006)
    assert t["cost"] <= 50
    assert t["profit"] == pytest.approx(t["sets"] - t["cost"], abs=1e-3)


def test_a_listed_outcome_that_does_not_happen_is_a_loss(tmp_path):
    meta = meta_of(event("KXT-1", closes=T0 + 300, settled=T0 + 400, values=("0.0000", "0.0000", "0.0000")))
    result = trial.run(trial.Script(tape(tmp_path, meta, gap_lines())), 100, SETTINGS)
    (t,) = result["trades"]
    assert t["profit"] == pytest.approx(-t["cost"], abs=1e-3)
    assert result["halts"] == 1


def test_the_replay_trades_under_the_strategys_approved_list(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(trial, "load_approvals", lambda: {"events": {"KXT-1"}, "series": set()})
    monkeypatch.setattr(trial.GridTrial, "halt", lambda self, reason: seen.append(self.approvals))
    meta = meta_of(event("KXT-1", closes=T0 + 300, settled=T0 + 400, values=("0.0000", "0.0000", "0.0000")))
    trial.run(trial.Script(tape(tmp_path, meta, gap_lines())), 100, SETTINGS)
    assert seen == [{"events": {"KXT-1"}, "series": set()}]


def test_a_gap_that_closes_before_the_order_arrives_misses_a_leg(tmp_path):
    result = trial.run(trial.Script(tape(tmp_path, meta_of(event("KXT-1")), gap_lines(close=0.09))), 100, SETTINGS)
    (t,) = result["trades"]
    assert t["repairs"] and t["sets"] == 0 and t["profit"] < 0


def test_a_gap_younger_than_the_age_gate_is_left_alone(tmp_path):
    result = trial.run(trial.Script(tape(tmp_path, meta_of(event("KXT-1")), gap_lines(close=0.03))), 100, SETTINGS)
    assert not result["trades"] and result["gaps"]


def test_entries_wait_while_the_feed_is_old(tmp_path):
    meta = meta_of(event("KXT-1"))
    lines = gap_lines()
    lines += [delta(T0 + i / 10 + 0.05, "OTHER-X", "yes", 0.5, 1, sent=T0 + i / 10 - (5 if 990 <= i < 1050 else 0)) for i in range(6000)]
    reduced = tape(tmp_path, meta, lines, beats=False)
    assert any(a <= T0 + 100.1 < b for a, b in reduced.stale)
    (t,) = trial.run(trial.Script(reduced), 100, SETTINGS)["trades"]
    assert t["at"] > T0 + 104.9


def test_reduction_keeps_every_decision(tmp_path):
    """Random books: the reduced and shrunk tapes trade exactly like the tape with every row."""
    rng = random.Random(3)
    names = [f"KXR{i}-1" for i in range(6)]
    meta = meta_of(*(event(n) for n in names))
    lines = []
    for n in names:
        legs = [f"{n}-{x}" for x in ("A", "B", "Tie")]
        asks = [0.40, 0.30, 0.34]
        depth = {t: {} for t in legs}
        lines += [checkpoint(t, a) for t, a in zip(legs, asks, strict=True)]
        at = T0 + 1
        while (at := at + rng.expovariate(1.5)) < T0 + 580:
            t = rng.choice(legs)
            price = round(1 - asks[legs.index(t)] + rng.choice((0, 0.01, 0.02, 0.05)), 2)
            have = depth[t].get(price, 0)
            change = -have if have and rng.random() < 0.7 else rng.choice((5, 20, 60))
            depth[t][price] = have + change
            lines.append(delta(at, t, "no", price, change))
    everything = tape(tmp_path, meta, lines, everything=True)
    reduced = tape(tmp_path, meta, lines)
    assert len(reduced.rows) < len(everything.rows)

    def outcome(source, cash):
        r = trial.run(trial.Script(source), cash, SETTINGS)
        return [(t["event"], t["at"], t["sets"], t["profit"], t["repairs"]) for t in r["trades"]]

    for cash in (40, 100, 1000):
        want = outcome(everything, cash)
        assert want
        assert outcome(reduced, cash) == want
        assert outcome(tape_filter.shrink(reduced, cash * 0.5), cash) == want


def test_more_cash_unblocks_a_second_event(tmp_path):
    meta = meta_of(event("KXT-1"), event("KXU-1"))
    script = trial.Script(tape(tmp_path, meta, gap_lines() + gap_lines("KXU-1", at=200)))
    runs = [trial.run(script, c, {**SETTINGS, "max_event_frac": 0.9, "min_net": 0.5}) for c in (25, 200)]
    assert [len(r["trades"]) for r in runs] == [1, 2]
    assert rank.missed(runs[0])["never_traded"] == 1 and rank.missed(runs[1])["gaps"] == 0
    curve = rank.pool_curve(runs)
    assert curve["enough"] == 200 and curve["never_blocked"] == 200


def test_as_of_hides_the_future():
    m = market("E-1", "A", opens=T0, closes=T0 + 10, settled=T0 + 20, value="1.0000")
    e = {**event("E-1"), "markets": [m]}
    assert catalog.as_of(e, T0 - 1) is None
    views = [catalog.as_of(e, T0 + dt) for dt in (5, 15, 25)]
    seen = [v["markets"][0] for v in views if v is not None]
    assert [s["status"] for s in seen] == ["active", "determined", "finalized"]
    assert [s["result"] for s in seen] == ["", "", "yes"]


def test_a_market_added_between_refreshes_waits_for_the_next_one(tmp_path):
    e = event("KXT-1")
    e["markets"].append(market("KXT-1", "Late", opens=T0 + 50))
    reduced = tape(tmp_path, meta_of(e), [*gap_lines(), line(T0, "checkpoint", "KXT-1-Late", {"yes": [], "no": []})])
    result = trial.run(trial.Script(reduced), 100, SETTINGS)
    assert not result["truncated"] and not result["halts"]


def test_a_market_that_opens_during_a_gap_ends_it_until_its_book_arrives(tmp_path):
    e = event("KXT-1")
    e["markets"].append(market("KXT-1", "Late", opens=T0 + 101))
    lines = [*gap_lines(), delta(T0 + 102, "KXT-1-A", "yes", 0.05, 10)]  # does not move the best price
    reduced = tape(tmp_path, meta_of(e), lines)
    assert [t["event"] for t in trial.run(trial.Script(reduced), 100, SETTINGS)["trades"]] == ["KXT-1"]


def test_a_leftover_leg_without_buyers_is_offered_only_when_one_appears(tmp_path, monkeypatch):
    lines = gap_lines(close=0.09)
    # The long basket misses A and holds B and Tie, whose bids all vanish before the repair.
    for leg, price in (("B", 0.28), ("Tie", 0.38)):
        lines += [delta(T0 + 100.1, f"KXT-1-{leg}", "yes", price, -100), delta(T0 + 300, f"KXT-1-{leg}", "yes", price, 100)]
    script = trial.Script(tape(tmp_path, meta_of(event("KXT-1")), lines))

    def outcome():
        return [{k: v for k, v in t.items() if k != "id"} for t in trial.run(script, 100, SETTINGS)["trades"]]

    got = outcome()
    assert got[0]["sets"] == 0 and got[0]["repairs"] and got[0]["profit"] < 0  # sold back once the bids returned
    monkeypatch.setattr(trial.GridTrial, "_buyer", lambda self, order: True)  # the stock way: ask every minute
    assert outcome() == got


def test_score_spreads_profit_and_counts_idle_cash():
    t = {"event": "E", "at": T0, "pays": T0 + 10 * 86400, "profit": 1.0, "carry": 1.0, "cost": 20.0, "repairs": 0}
    run = {"capital": 100, "start": T0, "stop": T0 + 86400, "trades": [t], "gaps": []}
    s = rank.score(run)
    assert s["earned"] == pytest.approx(0.1) and s["apr"] == pytest.approx(0.1 / 100 * 365)
    assert s["deployed_apr"] == pytest.approx(0.1 / 20 * 365) and s["without_best_event"] == 0
    assert rank.earned({**t, "profit": -0.5, "carry": 0.0}, T0 + 1) == -0.5


def test_grid_has_570_combinations_including_the_live_one():
    combos = list(combinations())
    assert len(combos) == 570 and LIVE in combos and len({json.dumps(c, sort_keys=True) for c in combos}) == 570
    near = [c for c in combos if rank.neighbours(LIVE, c, AXES)]
    assert 6 < len(near) < 15


def test_feasible_respects_cash_and_never_beats_the_books():
    def book(ask, depth=10_000):
        return {"yes": {f"{ask - 0.02:.4f}": depth}, "no": {f"{1 - ask:.4f}": depth}}
    cheap, fair = [book(0.3), book(0.3), book(0.3)], [book(0.35), book(0.35), book(0.35)]
    assert tape_filter.feasible(cheap, 1, 30) and not tape_filter.feasible(fair, 1, 30)
    assert not tape_filter.feasible(cheap, 1, 30, 0.5)
    assert tape_filter.feasible(cheap, 1, 30, math.inf)


def test_report_names_the_live_settings_and_the_pool_sizes(tmp_path):
    source = tape(tmp_path, meta_of(event("KXT-1"), event("KXU-1")), gap_lines() + gap_lines("KXU-1", at=200))
    script = trial.Script(source)
    runs = [{**trial.run(script, 100, {k: v for k, v in s.items() if v is not None}), "settings": s}
            for s in (LIVE, {**LIVE, "reserve_frac": 0.15})]
    curve = rank.pool_curve([{**trial.run(script, c, SETTINGS), "settings": LIVE} for c in (20, 100, 1000)])
    ranked = rank.table(runs, AXES)
    write(tmp_path, source, ranked, [(LIVE, curve)], (1000, ranked), LIVE)
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "(live now)" in text and "| $1,000 |" in text and "## Best settings with $1,000" in text


def test_packed_book_round_trips():
    for book in ({"yes": {0.4: 12.5, 0.39: 3.0}, "no": {0.55: 1.0}}, {"yes": {}, "no": {0.01: 7.0, 0.02: 8.0}}, {"yes": {}, "no": {}}):
        back = trial._unpack(trial._pack(book))
        assert back == book
        assert [list(v) for v in back.values()] == [list(v) for v in book.values()]


def test_replaying_a_script_leaves_it_unchanged(tmp_path):
    script = trial.Script(tape(tmp_path, meta_of(event("KXT-1")), gap_lines()))
    (tmp_path / "script.pkl").write_bytes(pickle.dumps(script))
    copy = tape_filter.unpickle(tmp_path / "script.pkl")
    first = trial.run(script, 100, SETTINGS)["trades"]
    assert first
    for again in (script, copy):  # ids are random
        assert [{**t, "id": ""} for t in trial.run(again, 100, SETTINGS)["trades"]] == [{**t, "id": ""} for t in first]


def test_cash_sweep_takes_one_setting_per_minimum_apr_and_the_live_one():
    ranked = [{"settings": {**LIVE, "min_apr": a, "min_net": n}} for a, n in
              [(0.35, 0.05), (0.35, 0.1), (1.0, 0.05), (0.2, 0.1), (0.1, 0.1), (None, 0.1)]]
    assert candidates(ranked) == [ranked[0]["settings"], ranked[2]["settings"], ranked[3]["settings"], LIVE]


def test_selling_back_a_partial_basket_leaves_an_older_one_whole(tmp_path):
    """The pool closes its oldest lots first, so the sale is booked against the older basket."""
    lines = gap_lines(close=60)
    # A second gap: A and Tie fill, but B's asks leave before the order arrives.
    lines += [delta(T0 + 900, "KXT-1-A", "no", 0.80, 50),
              delta(T0 + 900.1, "KXT-1-B", "no", 0.70, -100)]
    script = trial.Script(tape(tmp_path, meta_of(event("KXT-1")), lines, until=3000))
    first, second = trial.run(script, 1000, {**SETTINGS, "cooldown": 1.0})["trades"]
    assert (first["repairs"], first["sets"]) == (0, first["wanted"])
    assert (second["repairs"], second["sets"]) == (2, 0)


def capture(folder, start, rows, *, ready=1.0, until=20.0):
    """A market monitor session: a catalog, opening books, `ready`, then updates, in two segments."""
    folder.mkdir(parents=True)

    def frame(at, kind, msg):
        ms = round((T0 + at) * 1000)
        return at, {"at": T0 + at, "kind": "frame", "frame": {"type": kind, "sid": 2, "seq": 1, "sending_ts_ms": ms, "msg": {**msg, "ts_ms": ms}}}

    def update(at, ticker, side, price, change):
        return frame(at, "orderbook_delta", {"market_ticker": ticker, "side": side, "price_dollars": f"{price:.4f}", "delta_fp": f"{change:.2f}"})

    out = [(start - 1, {"kind": "catalog", "events": [], "series": {}, "at": T0 + start - 1}), (start + ready, {"at": T0 + start + ready, "kind": "ready"})]
    out += [frame(start, "orderbook_snapshot", {"market_ticker": t, "yes_dollars_fp": [[f"{ask - 0.02:.4f}", "100.00"]],
                                               "no_dollars_fp": [[f"{1 - ask:.4f}", "100.00"]]}) for t, ask in rows["books"].items()]
    out += [update(start + 0.05 + i / 10, "OTHER-X", "yes", 0.5, 1) for i in range(int(until * 10))]
    out += [update(*x) for x in rows.get("updates", [])]
    out.sort(key=lambda x: x[0])
    lines = [(json.dumps(x, separators=(",", ":")) + "\n").encode() for _, x in out]
    for name, part in (("000001", lines[:len(lines) // 2]), ("000002", lines[len(lines) // 2:])):
        (folder / f"{name}.jsonl.gz").write_bytes(gzip.compress(b"".join(part)))


def test_monitor_sessions_are_scanned_and_joined_with_the_hole_between_them_blocked(tmp_path):
    meta = meta_of(event("KXT-1"))
    books = {"KXT-1-A": 0.40, "KXT-1-B": 0.30, "KXT-1-Tie": 0.40}
    capture(tmp_path / "raw" / "a", 0, {"books": books, "updates": [(10, "KXT-1-A", "no", 0.80, 50)]})
    capture(tmp_path / "raw" / "b", 50, {"books": books})
    with gzip.open(tmp_path / "meta.gz", "wt") as f:
        json.dump(meta, f)
    (tmp_path / "scans").mkdir()
    for name in ("a", "b"):
        tape_filter._job((tmp_path / "raw" / name, tmp_path / "meta.gz", tmp_path / "scans"))
    scans = [tape_filter.unpickle(tmp_path / "scans" / f"{n}.pkl") for n in ("a", "b")]
    assert scans[0].windows.keys() == {"KXT-1"} and not scans[1].windows
    joined = tape_filter.merge(scans, meta)
    blocked = [(round(a - T0, 1), round(b - T0, 1)) for a, b in joined.stale]
    assert blocked == [(0, 1), (20.5, 51)]  # until ready, not a flat minute; then half a second after the last message
    assert trial.run(trial.Script(joined), 100, {k: v for k, v in LIVE.items() if v is not None})["trades"][0]["at"] == pytest.approx(T0 + 10, abs=0.5)
