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
