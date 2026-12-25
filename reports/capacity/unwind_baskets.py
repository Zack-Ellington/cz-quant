"""Conditional settlement of complete open Kalshi baskets at the replay cutoff."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from czquant.report import timestamp
from czquant.store import decimal

Row = dict[str, Any]
ZERO = Decimal(0)


def _basket(event: Row, key: str, counts: Counter[str], held: set[str], end: datetime) -> tuple[list[str], str] | None:
    if not key or event.get('event_ticker') != key or event.get('mutually_exclusive') is not True:
        return None
    if event.get('last_updated_ts') is not None and timestamp(event['last_updated_ts']) > end:
        return None
    active: list[str] = []
    dates: set[tuple[datetime, int]] = set()
    for market in event['markets']:
        ticker = market['ticker']
        if (not isinstance(ticker, str) or not ticker.strip() or counts[ticker] != 1 or market['event_ticker'] != key
                or market['market_type'] != 'binary' or decimal(market['notional_value_dollars']) != 1
                or market['settlement_bounds_type'] != 'default'):
            return None
        if any(timestamp(market[field]) > end for field in ('created_time', 'updated_time', 'open_time', 'settlement_ts')
               if market.get(field) is not None):
            return None
        if market['status'] != 'active':
            if (ticker in held or market['status'] not in ('settled', 'finalized') or market.get('result') != 'no'
                    or decimal(market['settlement_value_dollars']) != 0):
                return None
            continue
        if (ticker not in held or market.get('result') or market.get('settlement_value_dollars') is not None
                or market.get('settlement_ts') is not None):
            return None
        expected = timestamp(market['expected_expiration_time']).astimezone(UTC)
        timer = market['settlement_timer_seconds']
        if expected <= end or type(timer) is not int or timer < 0:
            return None
        if market.get('latest_expiration_time') is not None and timestamp(market['latest_expiration_time']) < expected:
            return None
        if market.get('close_time') is not None and timestamp(market['close_time']) <= end:
            return None
        dates.add((expected, timer))
        active.append(ticker)
    if len(active) < 2 or len(dates) != 1:
        return None
    expected, timer = dates.pop()
    return sorted(active), (expected + timedelta(seconds=timer)).isoformat()


def project(lots: list[Row], catalog: dict[str, Row], end: datetime) -> tuple[list[Row], list[Row]]:
    """Match FIFO inventory against the as-of catalog. Return conditional flows and unallocated lots in input order."""
    if end.utcoffset() is None:
        raise ValueError('expected an aware trial cutoff')
    if not lots:
        return [], []
    held = {lot['market'] for lot in lots}
    counts: Counter[str] = Counter()
    candidates = {}
    for key, event in catalog.items():
        if not isinstance(event.get('markets'), list):
            continue
        tickers = [m['ticker'] for m in event['markets'] if isinstance(m, dict) and isinstance(m.get('ticker'), str)]
        counts.update(tickers)
        if not held.isdisjoint(tickers):
            candidates[key] = event
    groups: dict[tuple[str, str], list[Row]] = defaultdict(list)
    residual = [lot.copy() for lot in lots]
    for lot in residual:
        groups[lot['market'], lot['side']].append(lot)

    flows = []
    for key, event in sorted(candidates.items()):
        try:
            basket = _basket(event, key, counts, held, end)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            continue
        if basket is None:
            continue
        tickers, payment_at = basket
        for side in ('yes', 'no'):
            legs = [groups.get((ticker, side), []) for ticker in tickers]
            sets = min(sum((lot['quantity'] for lot in leg), ZERO) for leg in legs)
            if sets <= 0:
                continue
            cost = ZERO
            for leg in legs:
                remaining = sets
                for lot in leg:
                    take = min(remaining, lot['quantity'])
                    basis = lot['cost'] if take == lot['quantity'] else lot['cost'] * take / lot['quantity']
                    lot['cost'] -= basis
                    lot['quantity'] -= take
                    cost += basis
                    remaining -= take
                    if not remaining:
                        break
            flows.append({
                'event': key, 'side': side, 'sets': sets, 'cost': cost, 'tickers': tickers,
                'amount': sets * (1 if side == 'yes' else len(tickers) - 1),
                'payment_at': payment_at, 'basis': 'conditional_one_winner',
                'uncertainty': 'Conditional on exactly one active outcome paying YES. Payment time is estimated.',
            })
    return flows, [lot for lot in residual if lot['quantity']]
