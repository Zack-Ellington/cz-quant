import json
import sys
from contextlib import closing
from decimal import Decimal

import pytest
from compare import compare, main
from czquant import Broker, Store, store
from czquant.kalshi_archive import Archive, archive_info
from czquant.kalshi_universe import KalshiUniverse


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
                                      'legs': [{**leg, 'quantity_delta': -1, 'price': '1'}]}, 'trial')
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


def candidate(root, *, name='basket', revision='rev', settings=None, execution=None, outcomes=('1',), tickers=('A', 'B'), side='bid',
              venue='kalshi', pending=False, days: float = 3, samples=12, run_id=None, marks=(), **config):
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
            ticker = tickers[i] if venue == 'kalshi' else 'PM:' + tickers[i]
            order = {'ticker': ticker, 'side': side, 'price': '0.49', 'count': '1', 'client_order_id': str(i)}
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
        for mark in marks:
            db.append('market', mark, run=broker.run_id)
        broker.observe('trial_complete', {'samples': samples})
    return root


def test_rank_cli_uses_equal_capital_all_days_and_realized_drawdown(tmp_path, monkeypatch, capsys):
    roots = [candidate(tmp_path / 'a', outcomes=('1', '0')),
             candidate(tmp_path / 'b', name='other', tickers=('D',), outcomes=('0',)),
             candidate(tmp_path / 'c', revision='new', settings={'size': 2}, tickers=('A', 'C'), outcomes=('1', '1')),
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


@pytest.mark.parametrize('interval, valid', [(0, True), (-1, False)])
def test_rank_accepts_real_time_recordings(tmp_path, interval, valid):
    execution = {**EXECUTION, 'interval_ms': interval}
    paths = [candidate(tmp_path / name, execution=execution) for name in 'ab']
    if valid:
        compare(paths, Decimal(0), rank=True)
    else:
        with pytest.raises(ValueError, match='interval'):
            compare(paths, Decimal(0), rank=True)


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
    assert result['marked_diagnostic'] == 'no_fills'
    assert all(row['marked_rank'] is None for row in result['trials'])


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


END = 1735689600 + 3 * 86400
QUOTE = {'source': 'trial_close', 'ticker': 'A', 'market': {'ticker': 'A', 'status': 'active'},
         'book': {'yes': [[70, 1]], 'no': [[20, 1]]}, 'received': END - 120}


def test_marked_rank_is_separate_from_flat_cash_results(tmp_path):
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[QUOTE])
    b = candidate(tmp_path / 'b', tickers=('B',), outcomes=('0',))
    c = candidate(tmp_path / 'c', outcomes=())
    result = compare([a, b, c], Decimal('0.05'), rank=True)
    assert not result['comparable'] and result['diagnostic'] == 'unresolved'
    assert result['marked_comparable'] and result['marked_diagnostic'] is None
    assert [row['marked_rank'] for row in result['trials']] == [1, 3, 2]
    assert all(row['rank'] is None for row in result['trials'])
    held, flat, idle = result['trials']
    assert held['net_pnl'] is held['discounted_pnl'] is None
    assert held['marked_pnl'] == Decimal('0.25') and held['marked_usd_per_day'] == Decimal('0.25') / 3
    assert (held['marked_pnl_low'], held['marked_pnl_high']) == (Decimal('0.20'), Decimal('0.30'))
    assert idle['marked_pnl'] == 0 and flat['marked_pnl'] == flat['net_pnl']
    assert 'marked_pnl' not in compare([a, candidate(tmp_path / 'd', capital='250')], Decimal(0))['trials'][0]


@pytest.mark.parametrize('change', [
    {'source': 'paper'}, {'ticker': 'B'}, {'market': {'ticker': 'B', 'status': 'active'}},
    {'received': END + 0.001}, {'received': END - 120.001}, {'received': None},
    {'book': {'yes': [[81, 1]], 'no': [[20, 1]]}}, {'book': {'yes': [['bad', 3]]}},
    {'market': {'status': 'closed'}}, {'market': {'status': 'finalized'}},
    {'market': {'status': 'finalized', 'result': 'yes', 'settlement_value_dollars': '0'}},
    {'market': {'status': 'settled', 'settlement_value_dollars': '1'}, 'received': END - 121},
])
def test_bad_terminal_reference_excludes_whole_group(tmp_path, change):
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[{**QUOTE, **change}])
    b = candidate(tmp_path / 'b', tickers=('B',))
    result = compare([a, b], Decimal(0), rank=True)
    assert result['marked_diagnostic'] == 'incomplete_marks'
    assert all(row['marked_rank'] is None for row in result['trials'])
    assert result['trials'][0]['missing_marks'] == ['A']
    assert result['trials'][0]['marked_pnl_low'] is None


@pytest.mark.parametrize('alteration', [
    "UPDATE events SET effective_at='2025-01-03T23:59:59.000000+00:00' WHERE type='market'",
    "UPDATE events SET run_id='other' WHERE type='market'",
    "UPDATE events SET portfolio_id='trial' WHERE type='market'",
    "UPDATE events SET sequence=999 WHERE type='market'",
])
def test_reference_must_match_end_run_scope_and_precede_completion(tmp_path, alteration):
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[QUOTE])
    with closing(Store(a)) as db:
        db.db.execute(alteration)
    b = candidate(tmp_path / 'b', tickers=('B',))
    assert not compare([a, b], Decimal(0), rank=True)['marked_comparable']


def test_terminal_quote_conflict_within_or_between_trials(tmp_path):
    other = {**QUOTE, 'book': {'yes': [[5, 1]], 'no': [[90, 1]]}}
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[QUOTE])
    b = candidate(tmp_path / 'b', outcomes=(None,), marks=[other])
    c = candidate(tmp_path / 'c', outcomes=(None,), marks=[QUOTE, other])
    for roots in ([a, b], [a, c]):
        result = compare(roots, Decimal(0), rank=True)
        assert not result['marked_comparable']
        assert all(row['marked_rank'] is None for row in result['trials'])


def test_unpriced_envelope_and_pending_orders_have_no_marked_rank(tmp_path):
    wide = {**QUOTE, 'book': {'yes': [[45, 1]]}}
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[wide])
    b = candidate(tmp_path / 'b', pending=True, marks=[QUOTE])
    unpriced, pending = compare([a, b], Decimal(0), rank=True)['trials']
    assert unpriced['marked_pnl_low'] == Decimal('-0.05') and unpriced['marked_pnl_high'] == Decimal('0.5')
    assert unpriced['marked_pnl'] is pending['marked_pnl'] is pending['marked_pnl_low'] is None
    assert unpriced['marked_rank'] is pending['marked_rank'] is None


def test_fresh_final_payout_gets_identical_mark_bounds_without_settlement_transaction(tmp_path):
    final = {**QUOTE, 'market': {'status': 'finalized', 'result': 'yes', 'settlement_value_dollars': '1'},
             'received': END + 0.0000002, 'book': {}}
    a = candidate(tmp_path / 'a', outcomes=(None,), marks=[final])
    b = candidate(tmp_path / 'b')
    result = compare([a, b], Decimal(0), rank=True)
    held, flat = result['trials']
    assert held['marked_pnl'] == held['marked_pnl_low'] == held['marked_pnl_high'] == flat['net_pnl']
    assert held['marked_rank'] == flat['marked_rank'] == 1 and held['net_pnl'] is None


@pytest.mark.parametrize('market', [
    {'status': 'finalized', 'result': 'yes', 'settlement_value_dollars': '1'},
    {'status': 'active'},
])
def test_settlement_conflicts_with_incompatible_mark_in_either_order(tmp_path, market):
    settled = candidate(tmp_path / 'settled', outcomes=('0',))
    held = candidate(tmp_path / 'held', outcomes=(None,), marks=[{**QUOTE, 'market': market}])
    for roots in ([settled, held], [held, settled]):
        result = compare(roots, Decimal(0), rank=True)
        assert not result['marked_comparable'] and result['marked_diagnostic'] == 'conflicting_marks'
        assert all(row['rank'] is row['marked_rank'] is None for row in result['trials'])


def test_opposite_settlement_outcomes_disable_both_rankings(tmp_path):
    settled_yes = candidate(tmp_path / 'yes', outcomes=('1',))
    settled_no = candidate(tmp_path / 'no', side='ask', outcomes=('0',))
    result = compare([settled_yes, settled_no], Decimal(0), rank=True)
    assert not result['comparable'] and not result['marked_comparable']
    assert result['diagnostic'] == result['marked_diagnostic'] == 'conflicting_settlements'
    assert all(row['rank'] is row['marked_rank'] is None for row in result['trials'])
    assert all(row['net_pnl'] is not None for row in result['trials'])
    larger = candidate(tmp_path / 'larger', capital='200', outcomes=('0',))
    allocations = compare([settled_yes, larger], Decimal(0))
    assert not allocations['comparable'] and allocations['diagnostic'] == 'conflicting_settlements'


def test_disagreeing_settlements_within_trial_are_invalid(tmp_path):
    duplicate = candidate(tmp_path / 'conflict', outcomes=('1', '0'), tickers=('A', 'A'))
    with pytest.raises(ValueError, match='conflicting settlement payouts'):
        compare([candidate(tmp_path / 'a'), duplicate], Decimal(0), rank=True)


def test_same_outcome_for_opposite_holdings_stays_comparable(tmp_path):
    a = candidate(tmp_path / 'yes', outcomes=('0.25',))
    b = candidate(tmp_path / 'no', side='ask', outcomes=('0.25',))
    final = {**QUOTE, 'market': {'status': 'finalized', 'result': 'scalar', 'settlement_value_dollars': '0.2500'}}
    c = candidate(tmp_path / 'held', outcomes=(None,), marks=[final])
    flat = compare([a, b], Decimal(0), rank=True)
    assert flat['comparable'] and [row['rank'] for row in flat['trials']] == [1, 2]
    mixed = compare([a, b, c], Decimal(0), rank=True)
    assert mixed['marked_comparable'] and [row['marked_rank'] for row in mixed['trials']] == [2, 1, 2]


def universe(path, *, extra_at=0, fresh=False, evidence=None):
    start = 1735689600
    end = start + 3 * 86400

    def catalog(tickers, at):
        markets = [{'event_ticker': 'E', 'ticker': t, 'status': 'active', 'notional_value_dollars': '1',
                    'market_type': 'binary', 'settlement_bounds_type': 'default',
                    'expected_expiration_time': '2025-12-31T23:00:00Z', 'settlement_timer_seconds': 3600}
                   for t in tickers]
        if evidence and at > start:
            markets[0].update(evidence)
        return {'at': at, 'kind': 'catalog', 'series': {'S': {'ticker': 'S'}}, 'events': [
            {'event_ticker': 'E', 'series_ticker': 'S', 'mutually_exclusive': True, 'markets': markets}]}

    with Archive(path, environment='production', interval_ms=100, chunk_seconds=360000, min_free_bytes=0,
                 max_bytes=1000000) as archive:
        archive.write(catalog('AB', start))
        archive.opening_clock(start * 1000, start * 1000, start * 1000)
        for seq, ticker in enumerate('AB', 1):
            msg = {'market_ticker': ticker, 'yes_dollars_fp': [['0.40', '2']], 'no_dollars_fp': [['0.50', '2']]}
            archive.write({'at': start, 'kind': 'frame', 'frame': {
                'type': 'orderbook_snapshot', 'sid': 1, 'seq': seq, 'msg': msg}})
        archive.write({'at': start, 'kind': 'ready'})
        if fresh:
            archive.write({'at': end - 10, 'kind': 'frame', 'frame': {
                'type': 'orderbook_delta', 'sid': 1, 'seq': 3, 'msg': {
                    'market_ticker': 'A', 'price_dollars': '0.40', 'side': 'yes', 'delta_fp': '1'}}})
        if evidence:
            archive.write(catalog('AB', end - 5))
        archive.write(catalog('ABC', end + extra_at))
        archive.write({'at': end + 1, 'kind': 'heartbeat'})
    info = archive_info(path)
    execution = {**EXECUTION, 'clock': info['clock'], 'manifest_sha256': info['manifest_sha256']}
    return {'dataset_sha256': info['sha256'], 'execution': execution, 'settings': {'stop': end}}


def test_range_report_finds_recording_by_identity_and_dates(tmp_path, monkeypatch):
    directory = tmp_path / 'history'
    cfg = universe(directory)
    info = KalshiUniverse.replay_range(directory, start='2025-01-01T00:00:00Z', stop='2025-01-04T00:00:00Z').info
    cfg.update(history_root=str(directory), dataset_sha256=info['sha256'], name='kalshi_sum_check_unwind')
    cfg['execution'].update(history_session=info['session'], history_version=1, manifest_sha256=info['manifest_sha256'])
    cfg['settings']['start'] = info['range_start']
    full = candidate(tmp_path / 'full', outcomes=(None, None), **cfg)
    idle = candidate(tmp_path / 'idle', outcomes=(), **cfg)
    monkeypatch.delenv('KALSHI_HISTORY_DIR', raising=False)
    original = compare([full, idle], Decimal('0.05'), rank=True)
    assert original['projected_comparable'] and original['trials'][1]['projected_pnl'] == 0
    moved = directory.rename(tmp_path / 'moved')
    universe(directory)
    with pytest.raises(ValueError, match='continuous sealed'):
        compare([full, idle], Decimal('0.05'), rank=True)
    monkeypatch.setenv('KALSHI_HISTORY_DIR', str(tmp_path))
    assert compare([full, idle], Decimal('0.05'), rank=True) == original
    cfg['execution']['manifest_sha256'] = 'a' * 64
    bad = candidate(tmp_path / 'bad', outcomes=(), **cfg)
    with pytest.raises(ValueError, match='does not match'):
        compare([full, bad], Decimal('0.05'), rank=True, unwind_settlement=moved)


def test_unwind_cli_discounts_actual_fills_and_future_payment_only(tmp_path, monkeypatch, capsys):
    dataset = tmp_path / 'archive'
    cfg = universe(dataset)
    full = candidate(tmp_path / 'full', outcomes=(None, None), **cfg)
    idle = candidate(tmp_path / 'idle', outcomes=(), **cfg)
    monkeypatch.setattr(sys, 'argv', ['compare.py', '--unwind-settlement', str(dataset), '--rank',
                                      str(full), str(idle), '--rate', '0.05'])
    main()
    result = json.loads(capsys.readouterr().out)
    assert result['projected_comparable'] and result['projection_days'] == '365.0'
    assert not result['comparable'] and not result['marked_comparable']
    winner, loser = result['trials']
    assert winner['projected_rank'] == 1 and winner['projected_discounted_pnl'] == '0'
    assert loser['projected_rank'] == 2 and loser['net_pnl'] is None and loser['marked_rank'] is None
    expected = 1 / 1.05 - 0.5 - 0.5 / 1.05 ** (1 / 365)
    assert float(loser['projected_discounted_pnl']) == pytest.approx(expected)
    assert float(loser['projected_discounted_usd_per_day']) == pytest.approx(expected / 365)
    assert Decimal(loser['projected_capital_days']) == Decimal('364.5')
    assert float(loser['remaining_capital_cost']) == pytest.approx(1.05 ** (362 / 365) - 1)
    assert Decimal(loser['projected_pnl']) == 0 and Decimal(loser['cash']) == 99
    assert loser['projected_payments'][0]['payment_at'] == '2026-01-01T00:00:00+00:00'
    assert loser['residual_lots'] == 0 and loser['missing_marks'] == ['A', 'B']


@pytest.mark.parametrize('extra_at', [-1, 0])
def test_unwind_membership_changes_only_before_exclusive_stop(tmp_path, extra_at):
    dataset = tmp_path / 'archive'
    cfg = universe(dataset, extra_at=extra_at)
    a = candidate(tmp_path / 'a', outcomes=(None, None), **cfg)
    b = candidate(tmp_path / 'b', outcomes=(None, None), capital='500', **cfg)
    result = compare([a, b], Decimal(0), unwind_settlement=dataset)
    assert result['projected_comparable'] == (extra_at == 0)
    for row in result['trials']:
        assert 'projected_rank' not in row
        if extra_at == 0:
            assert row['projected_discounted_pnl'] == row['projected_pnl'] == 0
        else:
            assert row['projected_discounted_pnl'] is None and not row['projected_payments']
            assert row['missing_residual_marks'] == ['A', 'B']


def test_residual_is_marked_once_and_does_not_invalidate_covered_stale_leg(tmp_path):
    dataset = tmp_path / 'archive'
    cfg = universe(dataset, fresh=True)
    a = candidate(tmp_path / 'a', outcomes=(None,) * 3, tickers=('A', 'A', 'B'), **cfg)
    b = candidate(tmp_path / 'b', outcomes=(), **cfg)
    result = compare([a, b], Decimal(0), rank=True, unwind_settlement=dataset)
    row = result['trials'][1]
    assert row['projected_rank'] == 2 and row['projected_proceeds'] == 1
    assert row['residual_lots'] == 1 and row['residual_cost'] == Decimal('0.50')
    assert row['residual_value'] == Decimal('0.45') and row['projected_pnl'] == Decimal('-0.05')
    assert row['residual_low'] == Decimal('0.4') and row['residual_high'] == Decimal('0.5')
    assert row['projected_discounted_pnl'] == row['projected_pnl']


def test_unwind_rejects_mismatched_input_or_pending_trades(tmp_path):
    dataset = tmp_path / 'archive'
    cfg = universe(dataset)
    a = candidate(tmp_path / 'full', outcomes=(None, None), **cfg)
    b = candidate(tmp_path / 'pending', pending=True, **cfg)
    result = compare([a, b], Decimal(0), rank=True, unwind_settlement=dataset)
    assert result['projected_diagnostic'] == 'unresolved_orders_or_balances'
    assert all(row['projected_rank'] is None for row in result['trials'])
    for i, change in enumerate([{'dataset_sha256': 'f' * 64}, {'settings': {'stop': 1}},
                                {'execution': {**cfg['execution'], 'manifest_sha256': 'e' * 64}}]):
        wrong = candidate(tmp_path / str(i), outcomes=(), **{**cfg, **change})
        with pytest.raises(ValueError, match=r'archive|matching explicit'):
            compare([a, wrong], Decimal(0), rank=True, unwind_settlement=dataset)


@pytest.mark.parametrize('evidence', [
    {'result': 'yes'}, {'settlement_value_dollars': '1'}, {'settlement_ts': '2025-01-02T00:00:00Z'},
    {'close_time': '2025-01-03T00:00:00Z'}, {'updated_time': '2025-01-05T00:00:00Z'},
])
def test_residual_cannot_use_contradictory_active_quotes(tmp_path, evidence):
    dataset = tmp_path / 'archive'
    cfg = universe(dataset, fresh=True, evidence=evidence)
    a = candidate(tmp_path / 'residual', outcomes=(None,), **cfg)
    b = candidate(tmp_path / 'idle', outcomes=(), **cfg)
    result = compare([a, b], Decimal(0), rank=True, unwind_settlement=dataset)
    assert result['projected_diagnostic'] == 'incomplete_residual_marks'
    assert result['trials'][0]['missing_residual_marks'] == ['A']
    assert all(row['projected_rank'] is None for row in result['trials'])


@pytest.mark.parametrize('change', [{}, {'result': 'no'}, {'settlement_ts': '2025-01-05T00:00:00Z'}])
def test_booked_settlement_requires_consistent_cutoff_evidence(tmp_path, change):
    dataset = tmp_path / 'archive'
    evidence = {'status': 'finalized', 'result': 'yes', 'settlement_value_dollars': '1', **change}
    cfg = universe(dataset, evidence=evidence)
    a = candidate(tmp_path / 'settled', **cfg)
    b = candidate(tmp_path / 'idle', outcomes=(), **cfg)
    if change:
        with pytest.raises(ValueError, match='contradicts'):
            compare([a, b], Decimal(0), rank=True, unwind_settlement=dataset)
    else:
        first = compare([a, b], Decimal('0.05'), rank=True, unwind_settlement=dataset)['trials'][0]
        assert not first['projected_payments']
        assert first['discounted_pnl'] == first['projected_discounted_pnl']


def historical_input(path):
    from czquant.kalshi_historical import digest, replay

    start, stop = 1735689600, 1735948800
    policy = {"depth_per_side": 10, "quote_max_age_seconds": 60, "replenish": "each_candle"}
    markets = [{"event_ticker": "E", "ticker": t, "notional_value_dollars": "1", "market_type": "binary",
                "settlement_bounds_type": "default", "open_time": "2024-12-01T00:00:00Z",
                "close_time": "2025-12-31T23:00:00Z", "expected_expiration_time": "2025-12-31T23:00:00Z",
                "settlement_timer_seconds": 3600} for t in "AB"]
    data = {"start": start, "stop": stop, "base": "fixture", "coverage": {},
            "events": [{"event_ticker": "E", "series_ticker": "S", "mutually_exclusive": True, "markets": markets}],
            "fees": {"S": {"current": {"fee_multiplier": 1}, "changes": []}},
            "candles": {t: [{"end_period_ts": at, "yes_bid": {"close": "0.40"}, "yes_ask": {"close": "0.50"}}
                            for at in (start, stop - 60)] for t in "AB"}}
    path.write_text(json.dumps({"data": data, "sha256": digest(data)}))
    info = replay(path, policy).info
    execution = {k: info[k] for k in ("clock", "manifest_sha256", "environment", "interval_ms",
                                    "execution_model", "assumptions", "coverage")}
    return {"dataset_sha256": info["sha256"], "execution": execution, "historical_input": str(path),
            "name": "kalshi_sum_check_unwind", "settings": {"start": start, "stop": stop}}


def test_historical_report_reads_pinned_metadata_without_archive_config(tmp_path, monkeypatch):
    from czquant.kalshi import Kalshi

    cfg = historical_input(tmp_path / "historical.json")
    monkeypatch.setattr(Kalshi, "get", lambda *args, **kwargs: pytest.fail("report must remain offline"))
    full = candidate(tmp_path / "full", outcomes=(None, None), **cfg)
    idle = candidate(tmp_path / "idle", outcomes=(), **cfg)
    result = compare([full, idle], Decimal("0.05"), rank=True)
    assert result["projected_comparable"]
    row = next(r for r in result["trials"] if r["fills"])
    assert row["projected_proceeds"] == 1
    assert row["execution"]["assumptions"]["depth_per_side"] == 10
    cfg["execution"]["assumptions"]["depth_per_side"] = 20
    bad = candidate(tmp_path / "bad", outcomes=(), **cfg)
    with pytest.raises(ValueError, match="execution"):
        compare([full, bad], Decimal("0.05"), rank=True)
    (tmp_path / "historical.json").write_text("{}")
    with pytest.raises((ValueError, KeyError)):
        compare([full, idle], Decimal("0.05"), rank=True)


def test_historical_projection_rejects_a_different_start(tmp_path):
    cfg = historical_input(tmp_path / "input.json")
    cfg["settings"]["start"] += 60
    roots = [candidate(tmp_path / t, outcomes=(), **cfg) for t in ("a", "b")]
    with pytest.raises(ValueError, match=r"matching market\.start"):
        compare(roots, Decimal(0), rank=True)
