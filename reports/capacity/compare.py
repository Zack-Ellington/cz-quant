"""Compare allocations or rank strategies from isolated paper trial ledgers."""

import argparse
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any

import market_evidence
import settlement
import unwind_baskets
from czquant import accounting, kalshi_archive, kalshi_historical, kalshi_history, kalshi_universe, report
from czquant.accounting import State, active_events
from czquant.report import timestamp
from czquant.store import decimal, encode
from settlement import ClosingUniverse, factor
from settlement import days as elapsed_days

Row = dict[str, Any]


def _read(root: Path) -> tuple[str, datetime, list[Row], list[sqlite3.Row], Row, list[Row]]:
    uri = (root.resolve() / 'accounting.sqlite3').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        pools = db.execute('SELECT id, created_at, mode, venue FROM portfolios LEFT JOIN cash_pools USING(id)').fetchall()
        if len(pools) != 1 or pools[0]['mode'] != 'paper' or not pools[0]['venue']:
            raise ValueError(f'{root} requires exactly one paper pool')
        pool = pools[0]
        orders = db.execute('SELECT id, run_id, status, filled FROM orders WHERE portfolio_id=?', (pool['id'],)).fetchall()
        rows = db.execute("""
            SELECT * FROM events WHERE portfolio_id=? AND (type IN ('run','order','transaction','execution','correction')
                OR (type='observation' AND json_extract(data,'$.kind') IN ('trial_complete','amend_intent','amend_acknowledged')))
            ORDER BY effective_at, sequence""", (pool['id'],))
        events = active_events([{**r, 'data': json.loads(r['data'])} for r in rows])
        scans: Row = defaultdict(dict)
        for run, reason, count in db.execute("""
                SELECT run_id, coalesce(nullif(json_extract(data,'$.reason'),''),'unspecified'), count(*)
                FROM events WHERE portfolio_id=? AND type='observation' AND json_extract(data,'$.kind')='scan_complete'
                GROUP BY 1,2""", (pool['id'],)):
            scans[run][reason] = count
        first, last, seq = db.execute("""
            SELECT min(effective_at), max(effective_at), max(sequence) FROM events WHERE portfolio_id=?""", (pool['id'],)).fetchone()
        if events and (first < pool['created_at'] or last > events[-1]['effective_at'] or seq > events[-1]['sequence']):
            raise ValueError('events outside the trial window')
        marks = []
        if events:
            end = events[-1]
            marks = [json.loads(r[0]) for r in db.execute("""
                SELECT data FROM events WHERE type='market' AND portfolio_id IS NULL
                    AND run_id=? AND effective_at=? AND sequence<? AND json_extract(data,'$.source')='trial_close'
                """, (end['run_id'], end['effective_at'], end['sequence']))]
        return pool['venue'], timestamp(pool['created_at']), events, orders, scans, marks


def _execution(config: Row, rank: bool) -> Row:
    settings = config['strategy']
    if not isinstance(settings, dict):
        raise ValueError('expected strategy settings')
    legacy = ('execution_model', 'environment', 'manifest_sha256', 'clock', 'interval_ms', 'fee_model', 'fill_policy')
    execution = {k: settings[k] for k in legacy if k in settings}
    explicit = config.get('execution', {})
    if not isinstance(explicit, dict) or any(execution[k] != explicit[k] for k in execution.keys() & explicit.keys()):
        raise ValueError('invalid or conflicting execution settings')
    execution.update(explicit)
    unknown = config.keys() - {'dataset_sha256', 'strategy', 'execution', 'capital', 'latency_ms', 'event', 'universe'}
    if {'history_session', 'history_version'} & execution.keys() or 'history_root' in config:
        session = execution.get('history_session')
        if (not isinstance(session, str) or not session.strip() or type(execution.get('history_version')) is not int
                or execution['history_version'] != 1 or not isinstance(config.get('history_root'), str)
                or not Path(config['history_root']).is_absolute()):
            raise ValueError('invalid Kalshi history identity or location')
        unknown.discard('history_root')
    if 'historical_input' in config:
        if (execution.get('execution_model') != 'historical-candles-v1'
                or not isinstance(config['historical_input'], str) or not Path(config['historical_input']).is_absolute()):
            raise ValueError('invalid historical API input location')
        unknown.discard('historical_input')
    if unknown:
        raise ValueError(f'unclassified trial settings: {sorted(unknown)}')
    if rank:
        for key, source in [('dataset_sha256', config), ('manifest_sha256', execution)]:
            if not re.fullmatch('[0-9a-f]{64}', source.get(key, '')):
                raise ValueError(f'expected {key} for ranking')
        for key in ('execution_model', 'environment'):
            if not isinstance(execution.get(key), str) or not execution[key].strip():
                raise ValueError(f'expected execution setting {key}')
        if not isinstance(execution.get('clock'), dict) or ('interval_ms' in execution and decimal(execution['interval_ms']) <= 0):
            raise ValueError('invalid execution clock or interval')
    return execution


def _verify_trading(events: list[Row], orders: list[sqlite3.Row], run_id: str) -> None:
    booked: dict[str, Decimal] = defaultdict(Decimal)
    receipts: dict[str, Decimal] = defaultdict(Decimal)
    fees: dict[str, Decimal] = defaultdict(Decimal)
    prices: dict[str, Decimal] = defaultdict(Decimal)
    for e in events:
        d = e['data']
        if e['type'] == 'execution':
            if e['run_id'] != run_id or decimal(d['quantity']) <= 0 or not 0 <= decimal(d['yes_price']) <= 1:
                raise ValueError('invalid execution receipt')
            receipts[d['order_id']] += decimal(d['quantity'])
            fees[d['order_id']] += decimal(d['fee'])
            prices[d['order_id']] += decimal(d['yes_price']) * decimal(d['quantity'])
        elif e['type'] == 'transaction' and d['reason'] != 'funding':
            if d['reason'] not in ('fill', 'settlement') or len(d.get('legs', [])) != 1:
                raise ValueError('expected only broker fills and settlements after funding')
            leg, fee = d['legs'][0], decimal(d['fee'])
            qty, price = decimal(leg['quantity_delta']), decimal(leg['price'])
            if not 0 <= price <= 1 or decimal(d['cash_delta']) != -qty * price - fee:
                raise ValueError('inconsistent trading cash flow')
            if d['reason'] == 'fill':
                if e['run_id'] != run_id:
                    raise ValueError('fill belongs to another trial')
                booked[d['order_id']] += abs(qty)
                fees[d['order_id']] -= fee
                prices[d['order_id']] -= abs(qty) * (price if leg['side'] == 'yes' else 1 - price)
            elif qty >= 0:
                raise ValueError('invalid settlement quantity')
    if (any(o['run_id'] != run_id for o in orders) or booked != receipts
            or any(abs(v) > Decimal('1e-15') for v in (*fees.values(), *prices.values()))
            or booked != {o['id']: decimal(o['filled']) for o in orders if decimal(o['filled'])}):
        raise ValueError('inconsistent order, receipt and fill quantities, prices or fees')


def _risk(events: list[Row], start: datetime, end: datetime) -> tuple[State, Row]:
    state = State()
    peak_realized = drawdown = peak_cost = cost = dollar_seconds = Decimal(0)
    previous = start
    for at, group in groupby(events, key=lambda e: e['effective_at']):
        changed = False
        for event in group:
            changed |= event['type'] == 'transaction'
            state.apply(event)
        if not changed:
            continue
        current = timestamp(at)
        dollar_seconds += cost * decimal((current - previous).total_seconds())
        cost = state.cost
        peak_cost = max(peak_cost, cost)
        peak_realized = max(peak_realized, state.realized)
        drawdown = max(drawdown, peak_realized - state.realized)
        previous = current
    dollar_seconds += cost * decimal((end - previous).total_seconds())
    first = start.astimezone(UTC)
    midnight = first.replace(hour=0, minute=0, second=0, microsecond=0)
    first_full = midnight + timedelta(days=int(first != midnight))
    last = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    full_days = max(0, (last - first_full).days)
    fills = (timestamp(e['effective_at']).astimezone(UTC) for e in events if e['type'] == 'execution')
    active_days = {at.date() for at in fills if first_full <= at < last}
    return state, {
        'peak_inventory_cost': peak_cost, 'mean_inventory_cost': dollar_seconds / decimal((end - start).total_seconds()),
        'max_realized_drawdown': drawdown, 'full_utc_days': full_days, 'full_utc_days_without_fills': full_days - len(active_days),
    }


def _settlements(transactions: list[Row]) -> dict[str, Decimal]:
    payouts: dict[str, Decimal] = {}
    for tx in transactions:
        if tx['data']['reason'] != 'settlement':
            continue
        leg, = tx['data']['legs']
        price = decimal(leg['price'])
        payout = price if leg['side'] == 'yes' else 1 - price
        if not 0 <= payout <= 1 or payouts.setdefault(leg['market'], payout) != payout:
            raise ValueError('invalid or conflicting settlement payouts within a trial')
    return payouts


def _mark(data: Row, end: datetime) -> Row | None:
    market, ticker = data['market'], data['ticker']
    if market.get('ticker', ticker) != ticker or data['book'].get('ticker', ticker) != ticker:
        return None
    if type(data['received']) not in (int, float):
        return None
    received = datetime.fromtimestamp(data['received'], UTC)
    if not 0 <= (end - received).total_seconds() <= 120:
        return None
    if not market_evidence.consistent(market, end):
        return None
    payout = market.get('settlement_value_dollars')
    return {'data': data, 'effective_at': received.isoformat(), 'yes_payout': decimal(payout) if payout is not None else None}


def _marked(state: State, pending: int, refs: list[Row], end: datetime, capital: Decimal, days: Decimal) -> Row:
    held = {lot['market'] for lot in state.lots.values()}
    marks: dict[str, Row] = {}
    hashes: dict[str, str] = {}
    conflicts = set()
    for data in refs:
        ticker = data.get('ticker')
        if not isinstance(ticker, str) or ticker not in held:
            continue
        try:
            digest = hashlib.sha256(encode(data).encode()).hexdigest()
            if hashes.setdefault(ticker, digest) != digest:
                conflicts.add(ticker)
            mark = _mark(data, end)
            if mark:
                marks[ticker] = mark
        except (ValueError, ArithmeticError, KeyError, TypeError, OSError, AttributeError):
            conflicts.add(ticker)
    for ticker in conflicts:
        marks.pop(ticker, None)
    try:
        equity, low, high, missing = report.value(state, marks, end)
    except (ValueError, ArithmeticError, TypeError, AttributeError):
        equity, low, high, missing = None, None, None, sorted(held)
    if pending or state.prepaid or state.reservations:
        equity = low = high = None
    return {
        'marked_pnl': equity - capital if equity is not None else None,
        'marked_usd_per_day': (equity - capital) / days if equity is not None else None,
        'marked_pnl_low': low - capital if low is not None else None,
        'marked_pnl_high': high - capital if high is not None else None,
        'missing_marks': missing, 'mark_sha256': hashes,
        'marked_yes_payouts': {ticker: mark['yes_payout'] for ticker, mark in marks.items()},
    }


def trial(root: Path, rate: Decimal, *, rank: bool = False, universe: ClosingUniverse | None = None) -> Row:
    """Return period evidence and withhold confirmed profit until a completed run is flat."""
    venue, start, events, orders, scans, marks = _read(root)
    starts = [e for e in events if e['type'] == 'run' and e['data']['status'] == 'started']
    ends = [e for e in events if e['type'] == 'observation' and e['data']['kind'] == 'trial_complete']
    if len(starts) != 1 or len(ends) != 1 or not starts[0]['run_id'] or starts[0]['run_id'] != ends[0]['run_id']:
        raise ValueError(f'{root} requires one completed trial')
    run_id, run, end = starts[0]['run_id'], starts[0]['data'], timestamp(ends[0]['effective_at'])
    config, samples = run['config'], ends[0]['data']['samples']
    if (type(samples) is not int or samples < 2 or end <= start or timestamp(events[0]['effective_at']) < start
            or timestamp(events[-1]['effective_at']) > end or starts[0]['sequence'] >= ends[0]['sequence']):
        raise ValueError(f'{root} has an invalid observation window')
    if not config['dataset_sha256']:
        raise ValueError(f'{root} has no dataset identity')
    scope = config.get('universe', config.get('event'))
    identifiers = scope if isinstance(scope, list) else [scope]
    if (not identifiers or any(not isinstance(i, str) or not i.strip() for i in identifiers)
            or ('universe' in config and 'event' in config) or decimal(config['latency_ms']) < 0
            or any(not isinstance(run.get(k), str) or not run[k].strip() for k in ('strategy', 'revision'))):
        raise ValueError(f'{root} requires a universe, nonnegative latency, strategy and revision')
    auto = run['strategy'] == 'kalshi_sum_check_unwind' and bool({'history_root', 'historical_input'} & config.keys())
    project = auto or (universe is not None and universe.path is not None)
    strict = rank or project
    execution = _execution(config, strict)
    capital = decimal(config['capital'])
    transactions = [e for e in events if e['type'] == 'transaction']
    external = [e for e in transactions if decimal(e['data'].get('external_delta', 0))]
    state, risk = _risk(events, start, end)
    if (capital <= 0 or len(external) != 1 or state.contributed != capital or external[0] != transactions[0]
            or external[0]['data']['reason'] != 'funding' or decimal(external[0]['data']['cash_delta']) != capital
            or any(e['data']['reason'] == 'funding' for e in transactions[1:])):
        raise ValueError(f'{root} requires a single initial funding matching capital')
    if strict:
        if (timestamp(starts[0]['effective_at']) != start or timestamp(external[0]['effective_at']) != start
                or events[-1] != ends[0] or transactions[0]['data'].get('legs') or decimal(transactions[0]['data']['fee'])):
            raise ValueError('expected cash funding at trial start and no events after completion')
        _verify_trading(events, orders, run_id)

    pending = sum(o['status'] in ('pending', 'unknown', 'acknowledged') for o in orders)
    flat = not (state.lots or state.prepaid or state.reservations or pending)
    fills = [e['data'] for e in events if e['type'] == 'execution']
    policies = {d.get('evidence', {}).get('policy') for d in fills}
    trading = [(timestamp(e['effective_at']), decimal(e['data']['cash_delta']) - decimal(e['data'].get('external_delta', 0)))
               for e in transactions]
    days = elapsed_days(start, end)
    if strict:
        risk.update(_marked(state, pending, marks, end, capital, days))
    result: Row = {
        'dataset_sha256': config['dataset_sha256'], 'samples': samples, 'start': start.isoformat(), 'end': end.isoformat(),
        'seconds': (end - start).total_seconds(), 'strategy': run['strategy'], 'revision': run['revision'],
        'run_id': run_id, 'event': config.get('event'), 'settings': config['strategy'], 'latency_ms': config['latency_ms'],
        'venue': venue, 'universe': scope, 'execution': execution, 'pending_orders': pending,
        'capital': capital, 'fees': state.fees, 'fills': len(fills), 'fill_policies': sorted(policies, key=str),
        'settled_yes_payouts': _settlements(transactions),
        'scan_reasons': scans.get(run_id, {}),
        'open_lots': len(state.lots), 'reserved': state.reserved, 'cash': state.cash, 'flat': flat,
        'net_pnl': state.cash - capital if flat else None,
        'discounted_pnl': sum(cash / factor(rate, start, at) for at, cash in trading) if flat else None,
        'capital_cost': capital * (factor(rate, start, end) - 1),
        **({'sample_days': days, 'net_usd_per_day': (state.cash - capital) / days if flat else None,
            'orders': len(orders), 'fill_notional': state.notional, **risk} if strict else {}),
    }
    if project:
        closing_market = universe or ClosingUniverse(None)
        result.update(closing_market.value(result, state, trading, rate, config.get('historical_input', config.get('history_root'))))
    return result


def _rank(rows: list[Row], metric: str, field: str, diagnostic: str | None) -> None:
    if diagnostic is None:
        rows.sort(key=lambda row: row[metric], reverse=True)
    ranks: dict[Decimal, int] = {}
    for position, row in enumerate(rows, start=1):
        row[field] = None if diagnostic else ranks.setdefault(row[metric], position)


def compare(roots: list[Path], rate: Decimal, *, rank: bool = False, unwind_settlement: Path | None = None) -> Row:
    """Compare allocations under one policy or rank policies at one allocation."""
    if not rate.is_finite() or rate < 0:
        raise ValueError('expected a finite nonnegative annual rate')
    if len(roots) < 2:
        raise ValueError('supply at least two trial directories')
    universe = ClosingUniverse(unwind_settlement)
    rows = [trial(root, rate, rank=rank, universe=universe) for root in roots]
    controls = ('dataset_sha256', 'venue', 'universe', 'start', 'end', 'samples', 'latency_ms', 'execution')
    for key in controls + (('capital',) if rank else ('strategy', 'revision', 'settings')):
        if any(row[key] != rows[0][key] for row in rows[1:]):
            raise ValueError(f'trials differ in {key}')
    if len({row['run_id'] for row in rows}) != len(rows):
        raise ValueError('trials must have distinct run IDs')
    if not rank and len({row['capital'] for row in rows}) != len(rows):
        raise ValueError('trials must have distinct capital allocations')
    if len({tuple(row['fill_policies']) for row in rows if row['fills']}) > 1:
        raise ValueError('trials differ in recorded fill policies')
    payouts: dict[str, Decimal] = {}
    inconsistent = any(payouts.setdefault(t, p) != p for row in rows for t, p in row['settled_yes_payouts'].items())
    comparable = all(row['flat'] for row in rows) and not inconsistent
    diagnostic = None if any(row['fills'] for row in rows) else 'no_fills'
    if inconsistent:
        diagnostic = 'conflicting_settlements'
    marked = {}
    if rank:
        hashes: dict[str, str] = {}
        conflict = any(hashes.setdefault(t, digest) != digest for row in rows for t, digest in row['mark_sha256'].items())
        conflict |= any(t in payouts and payouts[t] != p for row in rows for t, p in row['marked_yes_payouts'].items())
        complete = all(row['marked_pnl'] is not None for row in rows) and not conflict and not inconsistent
        reason = diagnostic
        if not complete and not inconsistent:
            reason = 'conflicting_marks' if conflict else 'incomplete_marks'
        marked = {'marked_comparable': complete, 'marked_diagnostic': reason}
        _rank(rows.copy(), 'marked_usd_per_day', 'marked_rank', reason)
        if not comparable and not inconsistent:
            diagnostic = 'unresolved'
        _rank(rows, 'net_usd_per_day', 'rank', diagnostic)
    sources = [__file__, accounting.__file__, report.__file__, market_evidence.__file__]
    if all('projected_pnl' in row for row in rows):
        sources.extend([settlement.__file__, unwind_baskets.__file__, kalshi_universe.__file__,
                        kalshi_archive.__file__, kalshi_history.__file__, kalshi_historical.__file__])
        marked.update(_projected(rows, rank, inconsistent))
    return {'annual_rate': rate, 'trials': rows, 'comparable': comparable, 'diagnostic': diagnostic, **marked,
            'implementation_sha256': {Path(p).name: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in sources}}


def _projected(rows: list[Row], rank: bool, inconsistent: bool) -> Row:
    reason = None
    if inconsistent:
        reason = 'conflicting_settlements'
    elif any(row['projection_blocked'] for row in rows):
        reason = 'unresolved_orders_or_balances'
    elif any(row['missing_residual_marks'] for row in rows):
        reason = 'incomplete_residual_marks'
    elif not any(row['fills'] for row in rows):
        reason = 'no_fills'
    horizon = max([timestamp(rows[0]['end']),
                   *(timestamp(flow['payment_at']) for row in rows for flow in row['projected_payments'])])
    duration = elapsed_days(timestamp(rows[0]['start']), horizon)
    for row in rows:
        pnl = row['projected_discounted_pnl']
        row['projected_discounted_usd_per_day'] = pnl / duration if pnl is not None else None
    if rank:
        _rank(rows, 'projected_discounted_pnl', 'projected_rank', reason)
    return {'projection_policy': 'unwind_one_winner_v1', 'projection_horizon': horizon.isoformat(),
            'projection_days': duration, 'projected_comparable': reason in (None, 'no_fills'),
            'projected_diagnostic': reason}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', type=Path, nargs='+')
    parser.add_argument('--rate', default='0', help='annual effective rate as a fraction')
    parser.add_argument('--rank', action='store_true', help='rank strategies by net trading USD/day at equal capital')
    parser.add_argument('--unwind-settlement', type=Path, metavar='ARCHIVE',
                        help='override the Kalshi history directory or supply the archive for a legacy trial')
    args = parser.parse_args()
    try:
        print(encode(compare(args.directories, decimal(args.rate), rank=args.rank, unwind_settlement=args.unwind_settlement)))
    except (ValueError, ArithmeticError, AttributeError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
