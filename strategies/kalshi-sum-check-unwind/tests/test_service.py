import json
from contextlib import closing
from types import SimpleNamespace

import paper_ws
import pytest
import runner
import unwind
from czquant import Store
from czquant.live import KalshiLive
from czquant.portfolios import delete
from paper_ws import TimedPaper, select_pool


def config(root, *, mode="paper", market=None, broker=None, strategy=None):
    path = root / "unwind.yaml"
    path.write_text(json.dumps({"market": {"source": "live", "venue": "kalshi", "feed": "rest", **(market or {})},
                                "broker": {"mode": mode, "portfolio": "sum", **(broker or {})},
                                "strategy": strategy or {}}))
    return path


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(root))
    monkeypatch.setenv("CZQUANT_PORTFOLIO", "wrong")
    monkeypatch.setattr(paper_ws, "Kalshi", lambda **_: pytest.fail("unexpected venue access"))
    monkeypatch.setattr(paper_ws, "KalshiClient", lambda **_: SimpleNamespace())
    with closing(Store(root)) as db:
        yield db


def test_service_uses_only_kalshi_allocation_and_keeps_history(tmp_path, store, monkeypatch):
    store.create_pool("allocation", "kalshi", "175")
    store.create_pool("ignored", "polymarket", "250")
    store.create_portfolio("sum", ["allocation", "ignored"])
    store.append("transaction", {"reason": "fee", "cash_delta": "-1", "fee": "1"}, "allocation")
    monkeypatch.setattr(paper_ws, "Kalshi", lambda authenticated: SimpleNamespace())
    calls = []

    async def run(engine):
        assert isinstance(engine.broker.adapter, TimedPaper)
        assert engine.broker.pool_id == "allocation"
        assert engine.cash == 174 and engine.cfg.bankroll == 175
        assert engine.diagnostics == store.root / "diagnostics" / "allocation"
        calls.append(engine.cfg)

    monkeypatch.setattr(unwind.UnwindEngine, "run", run)
    path = config(tmp_path, broker={"latency_ms": 20}, strategy={"max_sets": 7, "approvals": {"events": ["E"]}})
    assert runner.run(path) == store.root
    paper_ws.main(["--portfolio", "sum", "--feed", "rest"], unwind.UnwindEngine, unwind.add_arguments)
    assert len(calls) == 2 and calls[0].latency == 0.02 and calls[0].max_sets == 7
    records = store.events("allocation", kinds=("run",))
    assert len({r["run_id"] for r in records}) == 2
    for r in records:
        policy = r["data"]["config"]
        assert policy["portfolio"] == "sum" and policy["pool_id"] == "allocation" and not policy["live"]
    assert records[0]["data"]["config"]["approvals"] == {"events": ["E"], "series": []}
    assert not store.events("ignored", kinds=("run",))
    assert len(store.events("allocation", kinds=("transaction",))) == 2


@pytest.mark.parametrize("dry_run", [False, True])
def test_configured_live_broker_honors_dry_run_and_mapping(tmp_path, store, monkeypatch, dry_run):
    store.create_pool("mapped", "kalshi", mode="live", subaccount=3)
    store.create_portfolio("sum", ["mapped"])
    store.append("transaction", {"reason": "funding", "cash_delta": "100", "external_delta": "100"}, "mapped")
    requests = []

    def submit(order):
        requests.append(order)
        return {"order": {"order_id": "fake", "status": "canceled", "fill_count_fp": "0"}}

    def api(authenticated):
        return SimpleNamespace(key_id="fixture", create_order=submit) if authenticated else SimpleNamespace()

    monkeypatch.setattr(paper_ws, "Kalshi", api)

    async def run(engine):
        assert engine.cfg.live and isinstance(engine.broker.adapter, KalshiLive)
        assert engine.broker.pool_id == "mapped"
        result = engine.broker.submit({"ticker": "A", "side": "bid", "price": "0.1", "count": "1",
                                       "time_in_force": "immediate_or_cancel"})
        assert result["status"] == ("dry_run" if dry_run else "canceled")

    monkeypatch.setattr(unwind.UnwindEngine, "run", run)
    runner.run(config(tmp_path, mode="live", broker={"dry_run": dry_run}))
    assert [r["subaccount"] for r in requests] == ([] if dry_run else [3])
    assert len(store.events("mapped", kinds=("transaction",))) == 1


@pytest.mark.parametrize("changes", [
    {"market": {"venue": "polymarket"}}, {"market": {"dataset": "file"}},
    {"market": {"start": "2030-01-01T12:00:00"}}, {"market": {"stop": "2020-01-01T12:00:00Z"}},
    {"market": {"feed": "replay"}}, {"broker": {"portfolio": "allocation"}},
    {"broker": {"portfolio": ""}}, {"broker": {"portfolio": {"kalshi": "allocation"}}},
    {"broker": {"capital": 10}}, {"broker": {"output": "trial"}}, {"broker": {"latency_ms": -1}},
    {"broker": {"dry_run": True}}, {"mode": "live", "broker": {"latency_ms": 1}},
    {"mode": "live", "broker": {"dry_run": "false"}}, {"mode": "live"}, {"mode": None},
    {"strategy": {"live": True}}, {"strategy": {"bankroll": 1}}, {"strategy": {"hold_trades": "A"}},
    {"strategy": {"max_sets": 1.2}}, {"strategy": {"max_event_frac": 2}}, {"strategy": {"risk_free": -1}},
    {"strategy": {"require_candidate_approval": "false"}}, {"strategy": {"unknown": 1}},
    {"strategy": {"survival_table": "missing.json"}}, {"strategy": {"min_survival": 0.8}},
])
def test_invalid_service_never_opens_venue_or_records_run(tmp_path, store, changes):
    store.create_pool("allocation", "kalshi")
    store.create_portfolio("sum", ["allocation"])
    with pytest.raises(ValueError):
        runner.run(config(tmp_path, **changes))
    assert not store.events(kinds=("run",)) and len(store.pools()) == 1


def test_missing_ledger_is_not_created(tmp_path, monkeypatch):
    root = tmp_path / "nonexistent"
    monkeypatch.setenv("STRATEGY_RUNS_DIR", str(root))
    with pytest.raises(ValueError, match="STRATEGY_RUNS_DIR"):
        runner.run(config(tmp_path))
    assert not root.exists()


def test_replay_rejects_persistent_fields_before_reading_archive(tmp_path, store):
    path = tmp_path / "replay.yaml"
    for extra in ({"portfolio": "sum"}, {"dry_run": True}):
        path.write_text(json.dumps({"market": {"source": "replay", "dataset": "missing"},
                                    "broker": {"mode": "paper", "latency_ms": 0, "output": "out", "capital": 50, **extra},
                                    "strategy": {}}))
        with pytest.raises(ValueError, match=r"broker\.mode paper"):
            runner.run(path)
    assert not (tmp_path / "out").exists() and not store.pools()


@pytest.mark.parametrize("members", [["other"], ["retired"], ["reserve"], ["a", "b"]])
def test_no_ambiguous_or_unusable_pool(store, members):
    store.create_pool("other", "polymarket")
    store.create_pool("retired", "kalshi", retired_at="2025-01-01T00:00:00Z")
    store.create_pool("reserve", "kalshi", reserve=True)
    for p in ["a", "b"]:
        store.create_pool(p, "kalshi")
    store.create_portfolio("sum", members)
    with pytest.raises(ValueError, match="exactly one"):
        select_pool(store, "sum", False)


def test_retired_portfolio_cannot_restart(tmp_path, store):
    store.create_pool("a", "kalshi")
    store.create_portfolio("sum", ["a"])
    delete(store, "sum")
    with pytest.raises(ValueError, match="retired portfolio"):
        runner.run(config(tmp_path))


@pytest.mark.parametrize("metadata", [{}, {"subaccount": True}, {"subaccount": 64}, {"subaccount": 1, "exchange_index": 2}])
def test_unmapped_or_unsupported_live_scope_fails_before_authentication(tmp_path, store, metadata):
    store.create_pool("raw", "kalshi", mode="live", **metadata)
    store.create_portfolio("sum", ["raw"])
    with pytest.raises(ValueError, match="mapped"):
        runner.run(config(tmp_path, mode="live"))


def test_live_pool_cannot_enable_live_execution_implicitly(tmp_path, store, monkeypatch, capsys):
    store.create_pool("raw", "kalshi", mode="live", subaccount=1)
    store.create_portfolio("sum", ["raw"])
    with pytest.raises(ValueError, match="paper pool"):
        runner.run(config(tmp_path))
    monkeypatch.setenv("CZQUANT_PORTFOLIO", "sum")
    paper_ws.main(["--check-portfolio", "--live"], unwind.UnwindEngine, unwind.add_arguments)
    assert capsys.readouterr().out.strip() == "raw"
    monkeypatch.setattr(paper_ws, "Kalshi", lambda **_: SimpleNamespace(key_id=None))
    with pytest.raises(ValueError, match="credentials"):
        runner.run(config(tmp_path, mode="live"))
    assert not store.events(kinds=("run",))
