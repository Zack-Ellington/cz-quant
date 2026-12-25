import json
import sys
from contextlib import closing
from decimal import Decimal

import pytest
from compare import compare, main
from czquant import Broker, Store, store


def ledger(root, monkeypatch, capital='100', *, settled=True, complete=True,
           end='2026-01-01T00:00:00.000000+00:00', **config):
    now = '2025-01-01T00:00:00.000000+00:00'
    monkeypatch.setattr(store, 'utc', lambda: now)
    with closing(Store(root)) as db:
        db.create_pool('trial', 'kalshi', capital)
        broker = Broker(db, 'trial')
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
    first, second = result['trials']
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
            monkeypatch.setattr(store, 'utc', lambda: '2025-01-01T00:00:30.000000+00:00')
            broker.observe('trial_complete', {'samples': 2})
    a, b = compare(roots, Decimal('0.05'))['trials']
    assert a['seconds'] == 30 and a['net_pnl'] == a['discounted_pnl'] == a['fills'] == 0
    assert 0 < b['capital_cost'] == 2 * a['capital_cost'] < Decimal('0.001')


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
