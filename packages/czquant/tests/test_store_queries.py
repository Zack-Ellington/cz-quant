"""Pool reads preserve filtering while excluding unrelated diagnostic history."""
import pytest
from czquant import Store


@pytest.mark.parametrize("root", [None, "", "missing", "."])
def test_open_existing_never_initializes_a_ledger(tmp_path, monkeypatch, root):
    monkeypatch.chdir(tmp_path)
    if root is None:
        monkeypatch.delenv("STRATEGY_RUNS_DIR", raising=False)
    else:
        monkeypatch.setenv("STRATEGY_RUNS_DIR", root)
    with pytest.raises(ValueError, match="STRATEGY_RUNS_DIR"):
        Store.open_existing()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('pool', [None, 'a'])
@pytest.mark.parametrize('kinds', [None, (), ('transaction',), ('observation',), ('transaction', 'observation')])
@pytest.mark.parametrize('observations', [None, (), ('halt',)])
def test_event_filters_preserve_rows_order_and_cutoffs(tmp_path, pool, kinds, observations):
    store = Store(tmp_path)
    for owner in ['a', 'b']:
        for kind, data in [('transaction', {'reason': 'funding'}), ('observation', {'kind': 'halt'}),
                           ('observation', {'kind': 'scan_complete'})]:
            store.append(kind, data, owner, at='2026-01-01T00:00:00Z')
    all_events = store.events()
    expected = [e for e in all_events if (pool is None or e['portfolio_id'] == pool)
                and (kinds is None or e['type'] in kinds)
                and (observations is None or e['type'] != 'observation' or e['data']['kind'] in observations)
                and e['sequence'] > 1]
    assert store.events(pool, kinds=kinds, observations=observations, after_sequence=1,
                        until='2026-01-01T00:00:00Z') == expected
    assert store.events(pool, kinds=kinds, observations=observations,
                        until='2025-01-01T00:00:00Z') == []


def test_recovery_query_uses_selective_pool_indexes(tmp_path):
    store = Store(tmp_path)
    statements = []
    store.db.set_trace_callback(statements.append)
    store.events('a', kinds=('transaction', 'order', 'observation'), observations=('halt', 'halt_cleared'))
    query = next(s for s in statements if s.startswith('SELECT'))
    plan = store.db.execute('EXPLAIN QUERY PLAN ' + query).fetchall()
    detail = ' '.join(row[3] for row in plan)
    assert 'events_pool_type' in detail and 'events_pool_observation' in detail


def test_writers_wait_minutes_for_the_ledger_lock(tmp_path):
    import sqlite3

    from czquant.store import LOCK_TIMEOUT_SECONDS, Store
    store = Store(tmp_path)
    holder = sqlite3.connect(store.path, timeout=0, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        # The connection's busy timeout is what makes a waiting writer retry, not fail.
        assert LOCK_TIMEOUT_SECONDS >= 300
        assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == LOCK_TIMEOUT_SECONDS * 1000
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        store.close()


def test_a_late_diagnostic_observation_keeps_the_cached_replay(tmp_path):
    # Scan captures are written after later heartbeats. They carry no economics, so they
    # must neither be read by the replay nor invalidate its cache.
    from czquant.accounting import portfolio_state
    from czquant.store import Store
    store = Store(tmp_path)
    store.create_pool("p", "kalshi", "10")
    first = portfolio_state(store, "p")
    store.append("observation", {"kind": "heartbeat"}, "p", at="2030-01-01T00:00:00+00:00")
    store.append("observation", {"kind": "scan_complete", "quote": {"x": 1}}, "p",
                 at="2020-01-01T00:00:00+00:00")
    assert portfolio_state(store, "p") is first
    store.append("observation", {"kind": "amend_intent", "client_order_id": "o", "reserved_during": "2"}, "p")
    assert portfolio_state(store, "p").reservations == {"o": __import__("decimal").Decimal("2")}
    store.close()
