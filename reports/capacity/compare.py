"""Compare isolated Kalshi paper trials on the same recorded window."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from czquant.accounting import active_events, replay
from czquant.report import timestamp
from czquant.store import decimal, encode


def _read(root: Path) -> tuple[datetime, list[dict[str, Any]]]:
    uri = (root.resolve() / 'accounting.sqlite3').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        pools = db.execute('SELECT id, created_at, mode, venue FROM portfolios JOIN cash_pools USING(id)').fetchall()
        if len(pools) != 1 or pools[0]['mode'] != 'paper' or pools[0]['venue'] != 'kalshi':
            raise ValueError(f'{root} requires exactly one Kalshi paper pool')
        rows = db.execute('SELECT * FROM events WHERE portfolio_id=? ORDER BY effective_at, sequence', (pools[0]['id'],))
        return timestamp(pools[0]['created_at']), active_events([{**r, 'data': json.loads(r['data'])} for r in rows])


def trial(root: Path, rate: Decimal) -> dict[str, Any]:
    """Return period evidence. Withhold P&L until a completed run is flat."""
    start, events = _read(root)
    starts = [e for e in events if e['type'] == 'run' and e['data']['status'] == 'started']
    ends = [e for e in events if e['type'] == 'observation' and e['data']['kind'] == 'trial_complete']
    if len(starts) != 1 or len(ends) != 1 or not starts[0]['run_id'] or starts[0]['run_id'] != ends[0]['run_id']:
        raise ValueError(f'{root} requires one completed trial')
    run, end = starts[0]['data'], timestamp(ends[0]['effective_at'])
    config, samples = run['config'], ends[0]['data']['samples']
    if samples < 2 or end <= start or timestamp(events[0]['effective_at']) < start or timestamp(events[-1]['effective_at']) > end:
        raise ValueError(f'{root} has an invalid observation window')
    if not config['dataset_sha256']:
        raise ValueError(f'{root} has no dataset identity')
    capital = decimal(config['capital'])
    transactions = [e for e in events if e['type'] == 'transaction']
    external = [e for e in transactions if decimal(e['data'].get('external_delta', 0))]
    state = replay(events)
    if (capital <= 0 or len(external) != 1 or state.contributed != capital or external[0] != transactions[0]
            or external[0]['data']['reason'] != 'funding' or decimal(external[0]['data']['cash_delta']) != capital):
        raise ValueError(f'{root} requires a single initial funding matching capital')

    def factor(at: datetime) -> Decimal:
        return (1 + rate) ** (decimal((at - start).total_seconds()) / (365 * 86400))

    flat = not (state.lots or state.prepaid or state.reservations)
    reasons = Counter(e['data'].get('reason') or 'unspecified' for e in events
                      if e['type'] == 'observation' and e['data']['kind'] == 'scan_complete'
                      and e['run_id'] == starts[0]['run_id'])
    trading = [(timestamp(e['effective_at']), decimal(e['data']['cash_delta']) - decimal(e['data'].get('external_delta', 0)))
               for e in transactions]
    return {
        'dataset_sha256': config['dataset_sha256'], 'samples': samples, 'start': start.isoformat(), 'end': end.isoformat(),
        'seconds': (end - start).total_seconds(), 'strategy': run['strategy'], 'revision': run['revision'],
        'run_id': starts[0]['run_id'], 'event': config['event'], 'settings': config['strategy'], 'latency_ms': config['latency_ms'],
        'capital': capital, 'fees': state.fees, 'fills': sum(e['type'] == 'execution' for e in events),
        'scan_reasons': dict(reasons),
        'open_lots': len(state.lots), 'reserved': state.reserved, 'cash': state.cash, 'flat': flat,
        'net_pnl': state.cash - capital if flat else None,
        'discounted_pnl': sum(cash / factor(at) for at, cash in trading) if flat else None,
        'capital_cost': capital * (factor(end) - 1),
    }


def compare(roots: list[Path], rate: Decimal) -> dict[str, Any]:
    """Compare period profit for trials with identical inputs and settings except capital."""
    if not rate.is_finite() or rate < 0:
        raise ValueError('expected a finite nonnegative annual rate')
    if len(roots) < 2:
        raise ValueError('supply at least two trial directories')
    rows = [trial(root, rate) for root in roots]
    for key in ('dataset_sha256', 'event', 'start', 'end', 'samples', 'strategy', 'revision', 'settings', 'latency_ms'):
        if any(row[key] != rows[0][key] for row in rows[1:]):
            raise ValueError(f'trials differ in {key}')
    if len({row['run_id'] for row in rows}) != len(rows):
        raise ValueError('trials must have distinct run IDs')
    if len({row['capital'] for row in rows}) != len(rows):
        raise ValueError('trials must have distinct capital allocations')
    return {'annual_rate': rate, 'trials': rows, 'comparable': all(row['flat'] for row in rows),
            'diagnostic': None if any(row['fills'] for row in rows) else 'no_fills'}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directories', type=Path, nargs='+')
    parser.add_argument('--rate', default='0', help='annual effective rate as a fraction')
    args = parser.parse_args()
    try:
        print(encode(compare(args.directories, decimal(args.rate))))
    except (ValueError, ArithmeticError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
