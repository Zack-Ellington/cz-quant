import json
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from czquant import Store
from czquant.accounting import replay
from czquant.kalshi import Kalshi
from czquant.kalshi_archive import Archive
from czquant.kalshi_market import KalshiDepth
from czquant.kalshi_tape import Tape
from runner import run

START = 1704067200.0


def poll(seconds, *, miss=False, final=False, gap=True):
    at = START + seconds
    members = {}
    for t in ("A", "B"):
        ask = "0.70" if (miss and t == "B") or not gap else "0.48"
        m = {"ticker": t, "event_ticker": "E", "status": "active", "strike_type": "less" if t == "A" else "greater",
             "cap_strike": 10, "floor_strike": 10, "expected_expiration_time": "2024-01-31T00:00:00Z",
             "yes_bid_dollars": "0.47", "yes_ask_dollars": ask}
        if final:
            m.update(status="finalized", settlement_value_dollars="1" if t == "A" else "0")
        b = {"yes_dollars": [["0.47", "500"]], "no_dollars": [[str(1 - Decimal(ask)), "500"]]}
        members[t] = {"received": at, "market": m, "book": {"orderbook_fp": b}}
    return {"at": at, "v": 1, "event": {"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True},
            "series": {"ticker": "S", "fee_multiplier": 1}, "markets": members}


def config(tmp_path, rows, capital=100, mode="paper", *, clock=None, window=None, **settings):
    """Legs arrive together unless a test sets `order_rps`: most of these check exact arrival times."""
    path = tmp_path / f"{capital}.yaml"
    policy = "websocket" if rows and "stream" in rows[0] else "rest"
    tape = tmp_path / "event.jsonl"
    if rows and not tape.exists():
        with Tape(tape, event="E", environment="production", policy=policy, clock=clock or {}, min_free_bytes=0) as data:
            for row in rows:
                data.write(row)
    path.write_text(json.dumps({"market": {"source": "replay", "dataset": "event.jsonl", **(window or {})},
                               "broker": {"capital": capital, "mode": mode, "latency_ms": 20, "output": str(capital)},
                               "strategy": {"order_rps": 0, **settings}}))
    return path


def events(path):
    ledger = Store(run(path))
    try:
        return ledger.events("trial")
    finally:
        ledger.close()


def test_two_allocations_and_market_time(tmp_path, monkeypatch):
    monkeypatch.setattr(Kalshi, "__init__", lambda *args, **kwargs: pytest.fail("offline trials cannot open clients"))
    rows = [poll(0), poll(1), poll(2, final=True)]
    for capital, size in [(100, 20), (1000, 198)]:
        path = config(tmp_path, rows, capital)
        facts = events(path)
        orders = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
        assert len(orders) == 2
        assert int(orders[0]["data"]["order"]["count"]) == size
        assert datetime.fromisoformat(orders[0]["effective_at"]) == datetime(2024, 1, 1, 0, 0, 0, 50000, UTC)
        fills = [e for e in facts if e["type"] == "execution"]
        assert len(fills) == 2
        assert fills[0]["effective_at"] == "2024-01-01T00:00:00.070000+00:00"
        state = replay(facts)
        assert not state.lots and state.reserved == 0 and state.cash > capital
        assert state.cash - capital == Decimal("0.04") * size - state.fees
        assert facts[-1]["data"] == {"kind": "trial_complete", "samples": 3}
        with pytest.raises(FileExistsError):
            run(path)


def test_arrival_after_leg_disappears_unwinds(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(0.06, miss=True), poll(1, final=True)]))
    state = replay(facts)
    assert not state.lots and state.cash < 100
    assert any(e["data"].get("kind") == "basket_unwind" and e["data"]["complete"] for e in facts)
    assert [e["effective_at"][-12:] for e in facts if e["type"] == "execution"] == ["070000+00:00", "090000+00:00"]


def test_replayed_legs_arrive_one_by_one(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(1), poll(2, final=True)], order_rps=15))
    fills = [e["effective_at"][-12:] for e in facts if e["type"] == "execution"]
    assert fills == ["070000+00:00", "136667+00:00"]
    timing = next(e["data"]["timing_ms"] for e in facts if e["data"].get("kind") == "basket_execution")
    assert timing == {"arrival": 20.0, "last_arrival": 86.7}


def test_a_later_leg_misses_a_price_that_moved_after_the_first_arrived(tmp_path):
    rows = [poll(0), poll(0.1, miss=True), poll(1), poll(2, final=True)]
    together = events(config(tmp_path, rows, capital=100))
    assert not any(e["data"].get("kind") == "basket_unwind" for e in together)
    paced = events(config(tmp_path, rows, capital=101, order_rps=15))
    assert any(e["data"].get("kind") == "basket_unwind" for e in paced)


def test_a_basket_whose_last_leg_would_arrive_after_the_capture_is_not_sent(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(0.1)], order_rps=15))  # legs at 0.070 and 0.137 s
    assert not any(e["type"] == "order" for e in facts)
    assert any(e["data"].get("reason") == "outside_capture" for e in facts)


def test_gap_closes_before_timer_or_appears_too_late(tmp_path):
    facts = events(config(tmp_path, [poll(0), poll(0.04, gap=False), poll(1), poll(1.06)]))
    assert not any(e["type"] == "order" for e in facts)
    assert any(e["data"].get("reason") == "outside_capture" for e in facts)


def test_truncated_repair_cannot_complete(tmp_path):
    with pytest.raises(EOFError):
        run(config(tmp_path, [poll(0), poll(0.06, miss=True), poll(0.08, miss=True)]))
    store = Store(tmp_path / "100")
    try:
        assert not any(e["data"].get("kind") == "trial_complete" for e in store.events())
    finally:
        store.close()


@pytest.mark.parametrize("kwargs", [{"mode": "live"}, {"capital": -100}, {"max_sets": 1.5},
                                    {"max_event_frac": 1.1}, {"unknown": 1}, {"min_net": float("nan")}, {"order_rps": -1},
                                    {"max_total_frac": 1.1}, {"max_open_events": 1.5},
                                    {"approvals": {"series": "A"}}, {"approvals": {"typo": []}}, {"reconcile_retry_max": -1}])
def test_invalid_run_creates_no_pool(tmp_path, kwargs):
    with pytest.raises(ValueError):
        run(config(tmp_path, [], **kwargs))
    assert not list(tmp_path.glob("*/accounting.sqlite3"))


def cancellation(receipt_ms, changed_ms=60):
    initial = poll(0)
    stamp = int(START * 1000)
    initial.update(stream={"sid": 1, "seq": 2, "sent_ms": stamp})
    frame = {"type": "orderbook_delta", "seq": 3, "sid": 1, "sending_ts_ms": stamp + changed_ms + 1,
             "msg": {"market_ticker": "B", "side": "no", "price_dollars": "0.5200", "delta_fp": "-500",
                     "ts_ms": stamp + changed_ms}}
    depth = KalshiDepth.restore(initial)
    depth.apply(frame)
    witness = {"type": "orderbook_delta", "seq": 4, "sid": 1, "sending_ts_ms": stamp + 801,
               "msg": {"market_ticker": "A", "side": "yes", "price_dollars": "0.4700", "delta_fp": "1",
                       "ts_ms": stamp + 800}}
    depth.apply(witness)
    final = poll(1, final=True)
    done = depth.poll({**final["event"], "markets": [x["market"] for x in final["markets"].values()]},
                      final["series"], START + 1)
    return [initial, {"v": 1, "at": START + receipt_ms / 1000, "frame": frame},
            {"v": 1, "at": START + 0.9, "frame": witness}, done]


@pytest.mark.parametrize("receipt", [65, 100])
def test_exchange_cancellation_before_arrival_misses_even_when_receipt_is_late(tmp_path, receipt):
    facts = events(config(tmp_path, cancellation(receipt), clock={"offset_ms": 0, "uncertainty_ms": 1}))
    entries = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    assert [e["data"]["order"]["ticker"] for e in entries] == ["A", "B", "A"]
    assert entries[0]["effective_at"] == "2024-01-01T00:00:00.050000+00:00"
    assert replay(facts).cash == Decimal("99.10")
    assert any(e["data"].get("kind") == "basket_unwind" for e in facts)


def test_future_cancellation_after_arrival_cannot_prevent_the_fill(tmp_path):
    facts = events(config(tmp_path, cancellation(100, 80), clock={"offset_ms": 0, "uncertainty_ms": 1}))
    assert replay(facts).cash == Decimal("100.10")
    assert not any(e["data"].get("kind") == "basket_unwind" for e in facts)


@pytest.mark.parametrize("clock,why", [
    ({}, "measured clock offset"),
    ({"offset_ms": 0, "uncertainty_ms": 10}, "overlaps"),
    ({"offset_ms": 50, "uncertainty_ms": 1}, "after local receipt"),
    ({"offset_ms": 0, "uncertainty_ms": -1}, "negative clock uncertainty"),
])
def test_missing_uncertain_and_future_clock_fail_closed(tmp_path, clock, why):
    with pytest.raises(ValueError, match=why):
        events(config(tmp_path, cancellation(100), clock=clock))


def test_window_uses_prior_observation_and_stops_before_final_payout(tmp_path):
    rows = [poll(0), poll(1), poll(2, final=True)]
    bounds = {"start": "2024-01-01T00:00:00.2Z", "stop": "2024-01-01T00:00:02Z"}
    facts = events(config(tmp_path, rows, window=bounds))
    assert facts[0]["effective_at"] == "2024-01-01T00:00:00.200000+00:00"
    assert facts[-1]["effective_at"] == "2024-01-01T00:00:02.000000+00:00"
    assert replay(facts).lots and not replay(facts).settlements


def test_window_censors_order_arriving_exactly_at_stop(tmp_path):
    rows = [poll(0), poll(0.01), poll(1)]
    facts = events(config(tmp_path, rows, window={"stop": "2024-01-01T00:00:00.07Z"}))
    assert not any(e["type"] == "order" for e in facts)
    assert any(e["data"].get("reason") == "outside_capture" for e in facts)


def test_sealed_capture_required(tmp_path):
    path = config(tmp_path, [])
    (tmp_path / "event.jsonl").write_text("".join(json.dumps(poll(i)) + "\n" for i in range(2)))
    with pytest.raises(ValueError, match="manifest"):
        run(path)


@pytest.mark.parametrize("future", [True, False])
def test_frozen_prior_only_survival_gate(tmp_path, future):
    table = {"built_at": START + (1 if future else -1), "min_age": 0.05, "horizon": 0.15,
             "all": {"gaps": 100, "reached": 80, "survived": 1}, "series": {}}
    (tmp_path / "p.json").write_text(json.dumps(table))
    path = config(tmp_path, [poll(0), poll(0.5), poll(1, final=True)], survival_table="p.json", miss_loss_frac=0.024)
    if future:
        with pytest.raises(ValueError, match="predate"):
            run(path)
    else:
        facts = events(path)
        assert not any(e["type"] == "order" for e in facts)
        assert any(e["data"].get("reason") == "negative_after_misses" for e in facts)


def test_current_monitor_to_rotated_capture_and_replay(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from czquant import kalshi_market
    from czquant.kalshi_market import KalshiMarket
    from czquant.monitor import market_pass

    rows = iter([poll(0), poll(1), poll(2, final=True)])
    row: dict = {"at": START}
    api = object.__new__(Kalshi)

    def read(path, params=None):
        if path == "/events/E":
            row.update(next(rows))
            return {"event": {**row["event"], "markets": [m["market"] for m in row["markets"].values()]}}
        if path == "/series/S":
            return {"series": row["series"]}
        assert path == "/markets/orderbooks" and params is not None
        return {"orderbooks": [{"ticker": t, **row["markets"][t]["book"]} for t in params["tickers"]]}

    monkeypatch.setattr(api, "get", read)
    monkeypatch.setattr(kalshi_market, "time", SimpleNamespace(time=lambda: row["at"]))
    current = KalshiMarket.current("E", api=api)
    store = Store(tmp_path / "monitor")
    with Tape(tmp_path / "depth", event="E", environment="production", policy="rest",
              clock={}, chunk_seconds=0.5, min_free_bytes=0) as tape:
        for _ in range(3):
            assert current.advance()
            assert market_pass(store, current)["status"] == "healthy"
            tape.write(current.observation())
    store.close()
    path = config(tmp_path, [])
    document = json.loads(path.read_text())
    document["market"]["dataset"] = "depth"
    path.write_text(json.dumps(document))
    facts = events(path)
    assert replay(facts).cash == Decimal("100.10")
    assert next(e["data"]["config"]["strategy"]["execution_model"] for e in facts if e["type"] == "run") == "sampled-rest-v1"


def test_reconcile_retries_only_after_grace_and_releases_cash(tmp_path):
    miss = poll(0.06, miss=True)
    miss["markets"]["A"]["book"]["orderbook_fp"]["yes_dollars"] = []
    rows = [poll(0), miss, poll(0.5, miss=True), poll(2, final=True)]
    facts = events(config(tmp_path, rows, unwind_attempts=1, reconcile_every=0.25, reconcile_after=0.5))
    reconciled = [e for e in facts if e["data"].get("kind") == "basket_reconcile"]
    assert len(reconciled) == 1 and reconciled[0]["data"]["sold"] == "20"
    assert reconciled[0]["effective_at"] == "2024-01-01T00:00:00.770000+00:00"
    state = replay(facts)
    assert not state.lots and not state.reserved and not state.settlements


def test_venue_time_cannot_influence_the_entry_decision(tmp_path):
    rows = cancellation(100, 30)
    facts = events(config(tmp_path, rows, clock={"offset_ms": 0, "uncertainty_ms": 1}))
    assert sum(e["type"] == "order" and e["data"]["status"] == "intent" for e in facts) == 3
    assert replay(facts).cash == Decimal("99.10")


def test_corrected_exchange_timestamp_changes_arrival_ordering(tmp_path):
    facts = events(config(tmp_path, cancellation(100, 80), clock={"offset_ms": -20, "uncertainty_ms": 1}))
    assert replay(facts).cash == Decimal("99.10")


def test_capture_requires_exchange_coverage_beyond_arrival(tmp_path):
    path = config(tmp_path, cancellation(100)[:2], clock={"offset_ms": 0, "uncertainty_ms": 1})
    with pytest.raises(EOFError, match="does not cover"):
        run(path)
    ledger = Store(tmp_path / "100")
    assert not any(e["data"].get("kind") == "trial_complete" for e in ledger.events())
    ledger.close()


def test_send_inside_clock_error_uses_conservative_lag(tmp_path):
    facts = events(config(tmp_path, cancellation(100), clock={"offset_ms": 2, "uncertainty_ms": 4},
                          max_feed_lag=0.051))
    assert any(e["data"].get("reason") == "stale_prices" for e in facts)
    assert not any(e["type"] == "order" for e in facts)


def universe_config(tmp_path, *, fees=(1, 0.5), reverse=False, settle=False, cancel=None, candidate=False, reclassify=False,
                    depth=500, window=None, lifecycle=False, quiet=False, receipt=0.06, interrupted=False, **settings):
    destination = tmp_path / "universe"
    path = config(tmp_path, [], window={"dataset": destination.name, **(window or {})}, **settings)
    stamp = int(START * 1000)
    series = {t: {"ticker": t, "fee_multiplier": fee, "fee_type": "quadratic"}
              for t, fee in zip("AB", fees, strict=True)}

    def catalog(at, final=""):
        events = []
        for t in ("BA" if reverse else "AB"):
            members = []
            for leg, data in poll(at, final=t in final)["markets"].items():
                market = dict(data["market"], ticker=f"{t}-1-{leg}", event_ticker=f"{t}-1", series_ticker=t)
                if candidate:
                    market.pop("strike_type")
                members.append(market)
            events.append({"series_ticker": t, "event_ticker": f"{t}-1", "mutually_exclusive": True,
                           "markets": members, "title": "Who wins the election?" if candidate else "Test"})
        return {"at": START + at, "kind": "catalog", "events": events, "series": series}

    interrupt = pytest.raises(InterruptedError) if interrupted else nullcontext()
    with interrupt, Archive(destination, environment="test", interval_ms=100, chunk_seconds=3600,
                            min_free_bytes=0, max_bytes=1 << 20) as archive:
        opening = catalog(0)
        archive.write(opening)
        archive.opening_clock(stamp, stamp, stamp)
        tickers = [m["ticker"] for event in opening["events"] for m in event["markets"]]
        for seq, ticker in enumerate(tickers, 1):
            msg = {"market_ticker": ticker, "yes_dollars_fp": [["0.47", str(depth)]],
                   "no_dollars_fp": [["0.52", str(depth)]]}
            archive.write({"at": START, "kind": "frame", "frame": {"type": "orderbook_snapshot",
                           "sid": 1, "seq": seq, "sending_ts_ms": stamp, "msg": msg}})
        archive.write({"at": START, "kind": "ready"})
        if cancel:
            msg = {"market_ticker": f"{cancel}-1-B", "side": "no", "price_dollars": "0.52",
                   "delta_fp": f"-{depth}", "ts_ms": stamp + 60}
            archive.write({"at": START + receipt, "kind": "frame", "frame": {"type": "orderbook_delta",
                           "sid": 1, "seq": 5, "sending_ts_ms": stamp + 60, "msg": msg}})
        if lifecycle:
            archive.write({"at": START + 0.02, "kind": "lifecycle",
                           "msg": {"market_ticker": "B-1-A", "event_type": "deactivated"}})
        archive.write({"at": START + 0.1, "kind": "heartbeat"})
        if reclassify:
            changed = catalog(0.1)
            b = next(e for e in changed["events"] if e["event_ticker"] == "B-1")
            b["title"] = "Who wins the election?"
            for m in b["markets"]:
                m.pop("strike_type")
            archive.write(changed)
            if not settle:
                archive.write(catalog(0.2))
                archive.write(catalog(0.3, "AB"))
        if settle:
            archive.write(catalog(0.2, "B"))
            archive.write(catalog(0.3, "AB"))
        archive.write({"at": START + 0.4, "kind": "heartbeat"})
        if interrupted:
            raise InterruptedError
        if quiet:
            msg = {"market_ticker": "A-1-A", "side": "yes", "price_dollars": "0.47",
                   "delta_fp": "1", "ts_ms": stamp + 61_000}
            archive.write({"at": START + 61, "kind": "frame", "frame": {"type": "orderbook_delta",
                           "sid": 1, "seq": 5, "sending_ts_ms": stamp + 61_000, "msg": msg}})
            archive.write({"at": START + 62, "kind": "heartbeat"})
    return path


def test_range_trials_are_isolated_and_record_the_same_history(tmp_path, monkeypatch):
    path = universe_config(tmp_path, window={"start": "2024-01-01T00:00:00Z", "stop": "2024-01-01T00:00:00.3Z"})
    doc = json.loads(path.read_text())
    doc["market"].pop("dataset")
    doc["market"]["venue"] = "kalshi"
    monkeypatch.setenv("KALSHI_HISTORY_DIR", str(tmp_path))
    persistent = tmp_path / "persistent"
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(persistent))
    monkeypatch.setenv("CZQUANT_PORTFOLIO", "active")
    configs = []
    for amount in (100, 1000):
        doc["broker"].update(capital=amount, output=str(amount))
        path.write_text(json.dumps(doc))
        facts = events(path)
        assert facts[-1]["data"]["kind"] == "trial_complete"
        configs.append(next(f["data"]["config"] for f in facts if f["type"] == "run"))
    assert not persistent.exists()
    assert [c["capital"] for c in configs] == [100, 1000]
    assert configs[0]["execution"]["history_session"]
    assert configs[0]["execution"] == configs[1]["execution"]
    assert configs[0]["dataset_sha256"] == configs[1]["dataset_sha256"]
    with pytest.raises(FileExistsError):
        run(path)


@pytest.mark.parametrize(("section", "update"), [
    ("market", {"start": None}), ("market", {"stop": None}), ("market", {"venue": "other"}),
    ("broker", {"mode": "live"}), ("broker", {"portfolio": "existing"}),
])
def test_invalid_range_does_not_create_a_ledger(tmp_path, monkeypatch, section, update):
    path = universe_config(tmp_path, window={"start": "2024-01-01T00:00:00Z", "stop": "2024-01-01T00:00:00.3Z"})
    doc = json.loads(path.read_text())
    doc["market"].pop("dataset")
    doc["market"]["venue"] = "kalshi"
    doc[section].update(update)
    path.write_text(json.dumps(doc))
    monkeypatch.setenv("KALSHI_HISTORY_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        run(path)
    assert not (tmp_path / "100").exists()


def test_trial_retains_only_held_books_at_original_receipt(tmp_path):
    with closing(Store(run(universe_config(tmp_path, max_open_events=1)))) as store:
        facts = store.events()
    marks = [e for e in facts if e["data"].get("source") == "trial_close"]
    assert [e["data"]["ticker"] for e in marks] == ["B-1-A", "B-1-B"]
    assert all(e["data"]["received"] == START for e in marks)
    assert facts[-1]["data"]["kind"] == "trial_complete"


def baskets(facts):
    return [e["data"]["context"]["event"] for e in facts if e["data"].get("kind") == "basket_execution"]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("fee,winner", [(0.5, "B-1"), (1, "A-1")])
def test_universe_ranks_after_fees_and_breaks_ties_by_event(tmp_path, monkeypatch, reverse, fee, winner):
    monkeypatch.setattr(Kalshi, "__init__", lambda *args, **kwargs: pytest.fail("unexpected network client"))
    facts = events(universe_config(tmp_path, fees=(1, fee), reverse=reverse, max_open_events=1))
    assert baskets(facts) == [winner]
    assert replay(facts).fees == (Decimal("0.36") if fee == 0.5 else Decimal("0.70"))
    run_config = next(e["data"]["config"] for e in facts if e["type"] == "run")
    assert run_config["event"] == "__universe__"
    assert run_config["strategy"]["execution_model"] == "sampled-websocket-v1"
    assert run_config["strategy"]["interval_ms"] == 100
    assert any(e["data"].get("reason") == "max_open_events" for e in facts)


@pytest.mark.parametrize("reserve,cap,remaining", [(0.25, 1, "28.42"), (0, 0.75, "28.42"), (0, 1, "0.56")])
def test_universe_allocates_one_cash_balance_with_reserve_and_exposure_limit(tmp_path, reserve, cap, remaining):
    facts = events(universe_config(tmp_path, max_event_frac=0.60, reserve_frac=reserve, max_total_frac=cap,
                                   min_net=0.01, risk_free=0))
    assert baskets(facts) == ["B-1", "A-1"]
    state = replay(facts)
    assert state.cash == Decimal(remaining) and not state.reserved
    first = sum(lot["cost"] for lot in state.lots.values() if lot["market"].startswith("B-1-"))
    assert 59 < first <= 60


def test_universe_settlement_reopens_slot_and_recycles_cash(tmp_path):
    facts = events(universe_config(tmp_path, max_open_events=1, reserve_frac=0, max_event_frac=0.98, settle=True))
    assert baskets(facts) == ["B-1", "A-1"]
    intents = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    assert intents[2]["effective_at"] == "2024-01-01T00:00:00.200000+00:00"
    assert [int(e["data"]["order"]["count"]) for e in intents] == [100, 100, 95, 95]
    state = replay(facts)
    assert not state.lots and not state.reserved and state.cash > 100


def test_universe_failed_fee_reservation_leaves_other_event_fundable(tmp_path):
    facts = events(universe_config(tmp_path, max_open_events=1, reserve_frac=0, max_event_frac=0.99))
    assert any(e["data"].get("event") == "B-1" and e["data"].get("reason") == "insufficient_cash" for e in facts)
    assert baskets(facts) == ["A-1"] and not replay(facts).reserved


@pytest.mark.parametrize("cancel,expected", [("A", ["B-1"]), ("B", ["B-1", "A-1"])])
def test_universe_reprices_visible_events_during_arrival_and_repair(tmp_path, cancel, expected):
    facts = events(universe_config(tmp_path, cancel=cancel))
    assert baskets(facts) == expected
    assert any(e["data"].get("kind") == "basket_unwind" for e in facts) == (cancel == "B")
    assert not replay(facts).reserved


@pytest.mark.parametrize("approvals,expected", [({}, []), ({"events": ["A-1"]}, ["A-1"]), ({"series": ["B"]}, ["B-1"])])
def test_universe_frozen_candidate_approvals(tmp_path, approvals, expected):
    facts = events(universe_config(tmp_path, candidate=True, approvals=approvals))
    assert baskets(facts) == expected


def test_universe_consumes_each_visible_level_once(tmp_path):
    facts = events(universe_config(tmp_path, depth=20, max_event_frac=0.50, cooldown=0))
    assert baskets(facts) == ["B-1", "A-1"]
    assert len([e for e in facts if e["type"] == "execution"]) == 4


def test_universe_exclusive_stop_omits_settlement(tmp_path):
    facts = events(universe_config(tmp_path, settle=True, window={"stop": "2024-01-01T00:00:00.2Z"}))
    assert len(replay(facts).lots) == 4 and not replay(facts).settlements
    assert facts[-1]["effective_at"] == "2024-01-01T00:00:00.200000+00:00"


@pytest.mark.parametrize("latency", [0, 20])
def test_universe_last_sample_cannot_fill_an_order(tmp_path, latency):
    path = universe_config(tmp_path, min_gap_age=(400 - latency) / 1000)
    doc = json.loads(path.read_text())
    doc["broker"]["latency_ms"] = latency
    path.write_text(json.dumps(doc))
    facts = events(path)
    assert not any(e["type"] == "order" for e in facts)


def test_universe_lifecycle_removes_only_affected_event(tmp_path):
    facts = events(universe_config(tmp_path, lifecycle=True))
    assert baskets(facts) == ["A-1"]
    intents = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    assert intents[0]["effective_at"] == "2024-01-01T00:00:00.050000+00:00"


def test_universe_quiet_streamed_book_is_current_while_feed_is_fresh(tmp_path):
    facts = events(universe_config(tmp_path, quiet=True, min_gap_age=61.05))
    assert baskets(facts) == ["B-1", "A-1"]


def test_universe_feed_lag_still_blocks_entries(tmp_path):
    facts = events(universe_config(tmp_path, max_feed_lag=0.01))
    assert not baskets(facts)
    assert any(e["data"].get("reason") == "stale_prices" for e in facts)


def test_universe_execution_uses_only_samples_visible_at_arrival(tmp_path):
    facts = events(universe_config(tmp_path, cancel="B", receipt=0.08))
    assert baskets(facts) == ["B-1", "A-1"]
    assert not any(e["data"].get("kind") == "basket_unwind" for e in facts)


def test_universe_interrupted_prefix_requires_declared_window(tmp_path):
    path = universe_config(tmp_path, interrupted=True)
    with pytest.raises(ValueError, match=r"explicit market\.stop"):
        run(path)
    assert not (tmp_path / "100").exists()
    doc = json.loads(path.read_text())
    doc["market"]["stop"] = "2024-01-01T00:00:00.3Z"
    path.write_text(json.dumps(doc))
    assert baskets(events(path)) == ["B-1", "A-1"]


@pytest.mark.parametrize("settle", [False, True])
def test_universe_disqualified_position_can_settle_but_only_reenters_after_requalification(tmp_path, settle):
    facts = events(universe_config(tmp_path, reclassify=True, settle=settle, max_sets=10, cooldown=0.05))
    expected = ["B-1"] if settle else ["B-1", "B-1"]
    assert baskets(facts) == expected
    assert any(e["data"].get("reason") == "held_event_ineligible" for e in facts)
    intents = [e for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    if not settle:
        assert intents[2]["effective_at"] == "2024-01-01T00:00:00.250000+00:00"
    state = replay(facts)
    assert not state.lots and not state.reserved and state.cash == 100 + len(expected) * Decimal("0.22")


def test_unresolved_inactive_middle_strike_blocks_reentry(tmp_path):
    base = poll(0)["markets"]["A"]["market"]
    strikes = [("L", "less", None, 10, "0.46"), ("M", "between", 10, 20, "0.04"),
               ("H", "greater", 20, None, "0.46")]
    members = [{**base, "ticker": ticker, "strike_type": kind, "floor_strike": lo, "cap_strike": hi,
                "yes_bid_dollars": str(Decimal(ask) - Decimal("0.01")), "yes_ask_dollars": ask}
               for ticker, kind, lo, hi, ask in strikes]
    event = {**poll(0)["event"], "markets": members}
    series = {"S": {**poll(0)["series"], "fee_multiplier": 0.5}}
    path = config(tmp_path, [], window={"dataset": "universe"}, max_sets=10, cooldown=0.08,
                  reserve_frac=0, max_event_frac=0.8)
    with Archive(tmp_path / "universe", environment="test", interval_ms=100, chunk_seconds=3600,
                 min_free_bytes=0, max_bytes=100000) as archive:
        archive.write({"kind": "catalog", "at": START, "events": [event], "series": series})
        archive.opening_clock(START * 1000, int(START * 1000), START * 1000)
        for seq, m in enumerate(members, 1):
            msg = {"market_ticker": m["ticker"], "yes_dollars_fp": [[m["yes_bid_dollars"], "50"]],
                   "no_dollars_fp": [[str(1 - Decimal(m["yes_ask_dollars"])), "50"]]}
            frame = {"type": "orderbook_snapshot", "sid": 1, "seq": seq,
                     "sending_ts_ms": int(START * 1000), "msg": msg}
            archive.write({"kind": "frame", "at": START, "frame": frame})
        archive.write({"kind": "ready", "at": START})
        archive.write({"kind": "lifecycle", "at": START + 0.10,
                       "msg": {"event_type": "deactivated", "market_ticker": "M"}})
        archive.write({"kind": "heartbeat", "at": START + 0.20})
        archive.write({"kind": "heartbeat", "at": START + 0.26})
    facts = events(path)
    orders = [e["data"]["order"]["ticker"] for e in facts if e["type"] == "order" and e["data"]["status"] == "intent"]
    assert orders == ["L", "H", "M"], orders  # one basket, the 46 cent legs first
    assert baskets(facts) == ["E"]
