from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from unwind_baskets import project

END = datetime(2026, 1, 1, tzinfo=UTC)


def event(name: str = 'E') -> dict[str, Any]:
    return {'event_ticker': name, 'mutually_exclusive': True,
            'markets': [{'ticker': name + t, 'event_ticker': name, 'status': 'active', 'market_type': 'binary',
                         'notional_value_dollars': '1.0000', 'settlement_bounds_type': 'default',
                         'expected_expiration_time': '2026-01-03T01:00:00+01:00', 'settlement_timer_seconds': 600}
                        for t in ('A', 'B', 'C')]}


def lot(ticker: str, quantity='2', cost='0.60', side='yes') -> dict[str, Any]:
    return {'market': ticker, 'side': side, 'quantity': Decimal(quantity), 'cost': Decimal(cost)}


def test_actual_inventory_matches_fifo_and_preserves_residual_cost_and_order():
    lots = [lot('EA', '1', '0.10'), lot('other'), lot('EB', '2.5', '0.75'),
            lot('EC', '3', '0.60'), lot('EA', '3', '1.20')]
    original = deepcopy(lots)
    catalog = {'E': event()}
    catalog['E']['markets'][0]['expected_expiration_time'] = '2026-01-03T00:00:00Z'
    flows, residual = project(lots, catalog, END)
    assert lots == original and len(flows) == 1
    flow = flows[0]
    assert flow['event'] == 'E' and flow['side'] == 'yes' and flow['tickers'] == ['EA', 'EB', 'EC']
    assert flow['sets'] == flow['amount'] == Decimal('2.5') and flow['cost'] == Decimal('1.95')
    assert flow['payment_at'] == '2026-01-03T00:10:00+00:00'
    assert flow['basis'] == 'conditional_one_winner' and 'exactly one' in flow['uncertainty']
    assert residual == [lot('other'), lot('EC', '0.5', '0.10'), lot('EA', '1.5', '0.60')]
    assert sum(x['cost'] for x in residual) + flow['cost'] == sum(x['cost'] for x in lots)


def test_no_pays_n_minus_one_and_different_events_or_sides_never_complete_a_set():
    complete = [lot(t, side='no') for t in ('FA', 'FC', 'FB')]
    split = [lot('EA'), lot('EB'), lot('EC', side='no')]
    flows, residual = project(complete + split, {'E': event(), 'F': event('F')}, END)
    assert residual == split and len(flows) == 1
    assert flows[0]['side'] == 'no' and flows[0]['sets'] == 2 and flows[0]['amount'] == 4
    assert flows[0]['event'] == 'F' and flows[0]['cost'] == Decimal('1.8')


@pytest.mark.parametrize('status', ['settled', 'finalized'])
def test_only_unheld_final_no_at_zero_can_be_omitted(status):
    e = event()
    e['markets'][2].update(status=status, result='no', settlement_value_dollars='0.0000')
    lots = [lot('EA', side='no'), lot('EB', side='no')]
    flows, residual = project(lots, {'E': e}, END)
    assert not residual and flows[0]['amount'] == 2 and flows[0]['tickers'] == ['EA', 'EB']
    lots.append(lot('EC'))
    assert project(lots, {'E': e}, END) == ([], lots)


@pytest.mark.parametrize('change', [
    {'status': 'determined'}, {'status': 'inactive'}, {'result': 'yes'}, {'settlement_value_dollars': '0.5'},
    {'settlement_value_dollars': None}, {'settlement_ts': '2026-01-02T00:00:00Z'},
])
def test_unheld_member_must_be_confirmed_zero_at_cutoff(change):
    e = event()
    e['markets'][2].update(status='finalized', result='no', settlement_value_dollars='0')
    e['markets'][2].update(change)
    lots = [lot('EA'), lot('EB')]
    assert project(lots, {'E': e}, END) == ([], lots)


@pytest.mark.parametrize('change', [
    {'event_ticker': 'other'}, {'ticker': 'EB'}, {'ticker': 'missing'}, {'status': 'inactive'},
    {'market_type': 'scalar'}, {'notional_value_dollars': '2'}, {'settlement_bounds_type': 'custom'},
    {'notional_value_dollars': None}, {'status': 'finalized', 'result': 'no'},
    {'status': 'settled', 'result': 'yes', 'settlement_value_dollars': '1'},
    {'status': 'determined', 'result': 'no', 'settlement_value_dollars': '0'},
    {'status': 'finalized', 'result': 'no', 'settlement_value_dollars': '0.5'},
    {'result': 'no'}, {'settlement_value_dollars': '0'}, {'settlement_ts': '2026-01-02T00:00:00Z'},
    {'expected_expiration_time': None}, {'expected_expiration_time': '2026-01-03T00:00:00'},
    {'expected_expiration_time': '2026-01-04T00:00:00Z'}, {'latest_expiration_time': '2026-01-02T00:00:00Z'},
    {'updated_time': '2026-01-04T00:00:00Z'}, {'close_time': '2025-12-01T00:00:00Z'},
    {'settlement_timer_seconds': 601}, {'settlement_timer_seconds': -1}, {'settlement_timer_seconds': True},
    {'settlement_timer_seconds': None},
])
def test_inconsistent_catalog_never_produces_a_projection(change):
    e = event()
    e['markets'][0].update(change)
    lots = [lot('EA'), lot('EB'), lot('EC')]
    assert project(lots, {'E': e}, END) == ([], lots)


def test_unknown_membership_overlap_and_expired_schedule_stay_residual():
    lots = [lot('EA'), lot('EB'), lot('EC')]
    twin = event('F')
    twin['markets'][0]['ticker'] = 'EA'
    for catalog in ({}, {'E': event(), 'F': twin}, {'E': {**event(), 'mutually_exclusive': False}},
                    {'E': {**event(), 'last_updated_ts': '2026-01-02T00:00:00Z'}}, {'F': event()}):
        assert project(lots, catalog, END) == ([], lots)
    assert project(lots, {'E': event()}, datetime(2026, 1, 3, tzinfo=UTC)) == ([], lots)
    with pytest.raises(ValueError, match='cutoff'):
        project(lots, {'E': event()}, END.replace(tzinfo=None))
