import json
import sys
from contextlib import closing
from decimal import Decimal

import pytest
from compare import compare, main
from czquant import Broker, Store, store


def ledger(root, monkeypatch, capital='100', *, run_id=None, settled=True, complete=True,
           end='2026-01-01T00:00:00.000000+00:00', **config):
    now = '2025-01-01T00:00:00.000000+00:00'
    monkeypatch.setattr(store, 'utc', lambda: now)
    with closing(Store(root)) as db:
        db.create_pool('trial', 'kalshi', capital)
        broker = Broker(db, 'trial', run_id=run_id)
        broker.start('basket', 'rev', {'strategy': {}, 'dataset_sha256': 'a' * 64, 'event': 'E',
                                        'capital': capital, 'latency_ms': 20, **config})
        leg = {'market': 'A', 'side': 'yes', 'quantity_delta': 1, 'price': '0.49'}
        db.append('execution', {}, 'trial')
        db.append('transaction', {'reason': 'fill', 'cash_delta': '-0.50', 'fee': '0.01', 'legs': [leg]}, 'trial')
        now = end
        if settled:
            db.append('transaction', {'reason': 'settlement', 'cash_delta': '1',
                                      'legs': [{**leg, 'quantity_delta': -1}]}, 'trial')
        if complete:
            broker.observe('trial_complete', {'samples': 2})
    return root


def test_cli_period_discount_and_capital_cost(tmp_path, monkeypatch, capsys):
    a = ledger(tmp_path / 'a', monkeypatch)
    b = ledger(tmp_path / 'b', monkeypatch, '250')
    monkeypatch.setattr(sys, 'argv', ['compare.py', str(a), str(b), '--rate', '0.25'])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result['comparable']
    assert result['diagnostic'] is None
    first, second = result['trials']
    assert first['scan_reasons'] == {}
    assert first['fills'] == 1 and first['fees'] == '0.01'
    assert Decimal(first['net_pnl']) == Decimal(second['net_pnl']) == Decimal('0.50')
    assert Decimal(first['discounted_pnl']) == Decimal('0.30')
    assert Decimal(first['capital_cost']) == 25 and Decimal(second['capital_cost']) == Decimal('62.5')
    for row in compare([a, b], Decimal('0'))['trials']:
        assert row['discounted_pnl'] == row['net_pnl']
        assert row['capital_cost'] == 0


def test_open_lot_cannot_be_ranked(tmp_path, monkeypatch):
    a = ledger(tmp_path / 'a', monkeypatch)
    b = ledger(tmp_path / 'b', monkeypatch, '250', settled=False)
    result = compare([a, b], Decimal('0.05'))
    assert not result['comparable']
    row = result['trials'][1]
    assert row['open_lots'] == 1 and row['net_pnl'] is None and row['discounted_pnl'] is None


def test_short_inactive_window_charges_only_elapsed_capital_cost(tmp_path, monkeypatch):
    roots = [tmp_path / 'a', tmp_path / 'b']
    for root, capital in zip(roots, ('100', '200'), strict=True):
        monkeypatch.setattr(store, 'utc', lambda: '2025-01-01T00:00:00.000000+00:00')
        with closing(Store(root)) as db:
            db.create_pool('trial', 'kalshi', capital)
            broker = Broker(db, 'trial')
            broker.start('basket', 'rev', {'strategy': {}, 'dataset_sha256': 'a' * 64, 'event': 'E',
                                            'capital': capital, 'latency_ms': 20})
            broker.observe('scan_complete', {'reason': 'no_edge'})
            broker.observe('scan_complete', {'reason': 'no_edge'})
            broker.observe('scan_complete', {'reason': 'cooldown'})
            broker.observe('reject', {'reason': 'cooldown'})
            Broker(db, 'trial').observe('scan_complete', {'reason': 'unrelated'})
            monkeypatch.setattr(store, 'utc', lambda: '2025-01-01T00:00:30.000000+00:00')
            broker.observe('trial_complete', {'samples': 2})
    result = compare(roots, Decimal('0.05'))
    assert result['diagnostic'] == 'no_fills' and result['comparable']
    a, b = result['trials']
    assert a['scan_reasons'] == b['scan_reasons'] == {'no_edge': 2, 'cooldown': 1}
    assert a['seconds'] == 30 and a['net_pnl'] == a['discounted_pnl'] == a['fills'] == 0
    assert 0 < b['capital_cost'] == 2 * a['capital_cost'] < Decimal('0.001')
    filled = ledger(tmp_path / 'filled', monkeypatch, '300', end='2025-01-01T00:00:30.000000+00:00')
    assert compare([*roots, filled], Decimal(0))['diagnostic'] is None


def test_reject_duplicate_run_ids_across_directories(tmp_path, monkeypatch):
    a = ledger(tmp_path / 'a', monkeypatch, run_id='same')
    b = ledger(tmp_path / 'b', monkeypatch, '250', run_id='same')
    for roots in ([a, a], [a, b]):
        with pytest.raises(ValueError, match='distinct run IDs'):
            compare(roots, Decimal(0))


def test_distinct_funding_is_numeric_and_checked_after_settings(tmp_path, monkeypatch):
    a = ledger(tmp_path / 'a', monkeypatch)
    b = ledger(tmp_path / 'b', monkeypatch, '250')
    c = ledger(tmp_path / 'c', monkeypatch, '250.00')
    with pytest.raises(ValueError, match='distinct capital allocations'):
        compare([a, b, c], Decimal(0))
    d = ledger(tmp_path / 'd', monkeypatch, strategy={'max_sets': 50})
    with pytest.raises(ValueError, match='settings'):
        compare([a, d], Decimal(0))


@pytest.mark.parametrize('changes, error', [
    ({'complete': False}, 'completed trial'),
    ({'dataset_sha256': 'b' * 64}, 'dataset_sha256'),
    ({'end': '2025-02-01T00:00:00.000000+00:00'}, 'end'),
    ({'latency_ms': 1}, 'latency_ms'),
    ({'strategy': {'min_net': 2}}, 'settings'),
])
def test_refuse_incomparable_runs(tmp_path, monkeypatch, changes, error):
    a = ledger(tmp_path / 'a', monkeypatch)
    b = ledger(tmp_path / 'b', monkeypatch, '250', **changes)
    with pytest.raises(ValueError, match=error):
        compare([a, b], Decimal(0))


EXECUTION = {'execution_model': 'sampled-websocket-v1', 'environment': 'production', 'manifest_sha256': 'b' * 64,
             'clock': {'basis': 'local_receipt'}, 'interval_ms': 100}


def candidate(root, *, name='basket', revision='rev', settings=None, execution=None, outcomes=('1',),
              venue='kalshi', pending=False, days: float = 3, samples=12, run_id=None, **config):
    now = 1735689600
    with closing(Store(root, effective_time=lambda: now)) as db:
        db.create_pool('trial', venue, config.get('capital', '100'))
        broker = Broker(db, 'trial', object(), run_id=run_id)
        controls = {'dataset_sha256': 'a' * 64, 'universe': ['E', 'F'], 'capital': '100', 'latency_ms': 20,
                    'strategy': settings or {}, 'execution': EXECUTION if execution is None else execution, **config}
        if 'event' in config:
            controls.pop('universe')
            controls['strategy'] = {**controls.pop('execution'), **controls['strategy']}
        broker.start(name, revision, controls)
        for i, outcome in enumerate(outcomes):
            now = 1735689600 + i * 86400
            ticker = 'A' if venue == 'kalshi' else 'PM:A'
            order = {'ticker': ticker, 'side': 'bid', 'price': '0.49', 'count': '1', 'client_order_id': str(i)}
            _, refusal = broker.record_basket([order])
            assert not refusal
            if pending:
                break
            broker.fill(str(i), '1', '0.49', '0.01', f'fill-{i}', {})
            broker.finish(str(i), 'filled')
            now += 43200
            if outcome is not None:
                broker.settle(next(iter(broker.state().lots)), outcome, {})
        now = 1735689600 + days * 86400
        broker.observe('trial_complete', {'samples': samples})
    return root


def test_rank_cli_uses_equal_capital_all_days_and_realized_drawdown(tmp_path, monkeypatch, capsys):
    roots = [candidate(tmp_path / 'a', outcomes=('1', '0')),
             candidate(tmp_path / 'b', name='other', outcomes=('0',)),
             candidate(tmp_path / 'c', revision='new', settings={'size': 2}, outcomes=('1', '1')),
             candidate(tmp_path / 'd', settings={'size': 0}, outcomes=())]
    monkeypatch.setattr(sys, 'argv', ['compare.py', '--rank', *map(str, roots), '--rate', '0.05'])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result['comparable'] and result['diagnostic'] is None
    assert [row['rank'] for row in result['trials']] == [1, 2, 2, 4]
    winner, even, idle, loss = result['trials']
    assert Decimal(winner['net_usd_per_day']) == Decimal(1) / 3
    assert winner['revision'] == 'new' and winner['net_pnl'] == '1.00'
    assert winner['orders'] == winner['fills'] == 2 and winner['fees'] == '0.02'
    assert Decimal(winner['sample_days']) == 3 and winner['full_utc_days_without_fills'] == 1
    assert 0 < Decimal(winner['discounted_pnl']) < 1 and Decimal(winner['capital_cost']) > 0
    assert even['net_pnl'] == '0.00' and even['max_realized_drawdown'] == '0.50'
    assert even['peak_inventory_cost'] == '0.50' and Decimal(even['mean_inventory_cost']) == Decimal('0.50') / 3
    assert idle['full_utc_days_without_fills'] == idle['full_utc_days'] == 3
    assert loss['strategy'] == 'other' and Decimal(loss['net_usd_per_day']) == Decimal('-0.5') / 3


def test_rank_legacy_universe_and_subday_window(tmp_path):
    roots = [candidate(tmp_path / str(i), days=0.5, event='__universe__', settings={'limit': i}) for i in (1, 2)]
    row = compare(roots, Decimal(0), rank=True)['trials'][0]
    assert row['execution'] == EXECUTION
    assert row['net_usd_per_day'] == 1 and row['sample_days'] == Decimal('0.5')
    assert row['full_utc_days_without_fills'] == row['full_utc_days'] == 0


@pytest.mark.parametrize('changes, message', [
    ({'capital': '1000'}, 'capital'),
    ({'universe': ['E']}, 'universe'),
    ({'dataset_sha256': 'f' * 64}, 'dataset_sha256'),
    ({'dataset_sha256': 'malformed'}, 'dataset_sha256'),
    ({'days': 4}, 'end'),
    ({'days': 0, 'outcomes': ()}, 'window'),
    ({'samples': 20}, 'samples'),
    ({'samples': 2.4}, 'window'),
    ({'venue': 'polymarket'}, 'venue'),
    ({'latency_ms': 10}, 'latency_ms'),
    ({'execution': {}}, 'manifest_sha256'),
    ({'execution': {**EXECUTION, 'clock': {}}}, 'execution'),
    ({'execution': {**EXECUTION, 'interval_ms': 50}}, 'execution'),
    ({'execution': {**EXECUTION, 'execution_model': 'faster'}}, 'execution'),
    ({'execution': {**EXECUTION, 'new_setting': 0.01}}, 'execution'),
    ({'unclassified': 1}, 'unclassified'),
    ({'run_id': 'same'}, 'distinct run IDs'),
])
def test_rank_requires_common_replay_evidence(tmp_path, changes, message):
    a = candidate(tmp_path / 'a', run_id='same')
    b = candidate(tmp_path / 'b', **changes)
    with pytest.raises(ValueError, match=message):
        compare([a, b], Decimal(0), rank=True)


def test_cannot_compare_capital_under_different_execution_assumptions(tmp_path):
    a = candidate(tmp_path / 'a')
    b = candidate(tmp_path / 'b', capital='250', execution={**EXECUTION, 'fee_model': 'other'})
    with pytest.raises(ValueError, match='execution'):
        compare([a, b], Decimal(0))
    c = candidate(tmp_path / 'c', capital='250')
    with closing(Store(c)) as db:
        db.db.execute("UPDATE events SET data=json_set(data, '$.evidence.policy', 'other') WHERE type='execution'")
    with pytest.raises(ValueError, match='fill policies'):
        compare([a, c], Decimal(0))


def test_realized_drawdown_groups_simultaneous_settlement_legs(tmp_path):
    roots = [candidate(tmp_path / str(i), outcomes=('1', '0')) for i in range(2)]
    with closing(Store(roots[1])) as db:
        db.db.execute("""UPDATE events SET effective_at='2025-01-02T12:00:00.000000+00:00'
                         WHERE json_extract(data,'$.reason')='settlement'""")
    separate, together = compare(roots, Decimal(0), rank=True)['trials']
    assert separate['max_realized_drawdown'] == Decimal('0.50') and together['max_realized_drawdown'] == 0
    assert together['peak_inventory_cost'] == 1


@pytest.mark.parametrize('changes', [{'pending': True}, {'outcomes': (None,)}])
def test_unresolved_trial_suppresses_whole_ranking(tmp_path, changes):
    roots = [candidate(tmp_path / 'a'), candidate(tmp_path / 'b', **changes)]
    result = compare(roots, Decimal(0), rank=True)
    assert not result['comparable'] and result['diagnostic'] == 'unresolved'
    assert all(row['rank'] is None for row in result['trials'])
    assert result['trials'][1]['net_usd_per_day'] is None


def test_no_fills_gives_zero_profit_without_rank(tmp_path):
    roots = [candidate(tmp_path / str(i), name=str(i), outcomes=(), venue='polymarket') for i in (1, 2)]
    result = compare(roots, Decimal(0), rank=True)
    assert result['comparable'] and result['diagnostic'] == 'no_fills'
    assert all(row['rank'] is None and row['net_usd_per_day'] == 0 for row in result['trials'])


@pytest.mark.parametrize('sql, message', [
    ("DELETE FROM events WHERE type='execution'", 'receipt'),
    ("DELETE FROM events WHERE type='observation'", 'completed trial'),
    ("UPDATE events SET data=json_set(data, '$.cash_delta', '10') WHERE json_extract(data,'$.reason')='settlement'", 'cash flow'),
    ("UPDATE events SET run_id='other' WHERE type='execution'", 'execution receipt'),
    ("UPDATE events SET data=json_set(data, '$.yes_price', '0.71') WHERE type='execution'", 'prices'),
    ("UPDATE events SET data=json_set(data, '$.evidence.policy', 'different') WHERE type='execution'", 'fill policies'),
])
def test_corrupt_trial_evidence_fails_closed(tmp_path, sql, message):
    roots = [candidate(tmp_path / 'a'), candidate(tmp_path / 'b')]
    with closing(Store(roots[1])) as db:
        db.db.execute(sql)
    with pytest.raises(ValueError, match=message):
        compare(roots, Decimal(0), rank=True)
