"""Conditional valuation of a Kalshi replay using its original market evidence."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from czquant import kalshi_historical, report
from czquant.accounting import State
from czquant.kalshi_universe import KalshiUniverse, history_root
from czquant.report import timestamp
from czquant.store import decimal
from market_evidence import consistent
from unwind_baskets import project

Row = dict[str, Any]


def days(first: datetime, last: datetime) -> Decimal:
    return decimal((last - first).total_seconds()) / 86400


def factor(rate: Decimal, first: datetime, last: datetime) -> Decimal:
    return (1 + rate) ** (days(first, last) / 365)


class ClosingUniverse:
    """Share one archive replay at one exclusive cutoff across all comparison trials."""

    def __init__(self, path: Path | None):
        self.path = path
        self.market: KalshiUniverse | None = None
        self.catalog: dict[str, Row] = {}

    def load(self, row: Row, start: datetime, end: datetime, saved: str | None) -> KalshiUniverse:
        execution = row['execution']
        if row['venue'] != 'kalshi' or execution['execution_model'] not in ('sampled-websocket-v1', kalshi_historical.MODEL):
            raise ValueError('unwind settlement requires a Kalshi universe replay')
        if self.market is None:
            if execution['execution_model'] == kalshi_historical.MODEL:
                if saved is None:
                    raise ValueError('missing pinned historical input')
                market = kalshi_historical.replay(Path(saved), execution['assumptions'])
            elif 'history_session' in execution:
                market = KalshiUniverse.replay_range(self.path or history_root(saved), start=start, stop=end,
                                                     session=execution['history_session'])
            elif self.path is not None:
                market = KalshiUniverse.replay(self.path, stop=end)
            else:
                raise ValueError('legacy settlement requires an archive')
            if not market.advance():
                raise ValueError('no market observations before cutoff')
            market.advance_to(end.timestamp())
            self.market = market
            self.catalog = {event['event_ticker']: event for event in market.events}
        info = self.market.info
        if execution['execution_model'] == kalshi_historical.MODEL and (
                self.market.start != start.timestamp() or row['settings'].get('start') != start.timestamp()):
            raise ValueError('historical settlement requires the matching market.start')
        if 'history_session' in execution and (execution['history_session'] != info['session']
                or self.market.start != start.timestamp() or row['settings'].get('start') != start.timestamp()):
            raise ValueError('settlement requires the matching session and market.start')
        if (row['dataset_sha256'] != info['sha256'] or
                any(execution.get(key) != info[key] for key in ('manifest_sha256', 'environment', 'interval_ms', 'clock'))):
            raise ValueError('settlement archive does not match the trial')
        if (start < datetime.fromtimestamp(info['start'], UTC) or end.timestamp() != self.market.stop
                or row['settings'].get('stop') != end.timestamp()):
            raise ValueError('settlement requires a matching explicit market.stop and covered window')
        return self.market

    def value(self, row: Row, state: State, trading: list[tuple[datetime, Decimal]], rate: Decimal,
              saved: str | None) -> Row:
        """Discount actual cash flows, projected payments and residual inventory to the trial start."""
        start, end = timestamp(row['start']), timestamp(row['end'])
        market = self.load(row, start, end, saved)
        flows, residual = project(list(state.lots.values()), self.catalog, end)
        for ticker, payout in row['settled_yes_payouts'].items():
            evidence = market.market(ticker)
            if (not consistent(evidence, end) or evidence['status'] not in ('settled', 'finalized')
                    or decimal(evidence['settlement_value_dollars']) != payout):
                raise ValueError('trial settlement contradicts the cutoff archive')
        remainder = State(lots={str(i): lot for i, lot in enumerate(residual)})
        marks = {}
        for ticker in {lot['market'] for lot in residual}:
            book = market.book(ticker)
            evidence = market.market(ticker)
            if book and consistent(evidence, end):
                marks[ticker] = {'effective_at': datetime.fromtimestamp(market.received(ticker), UTC).isoformat(),
                                 'data': {'market': evidence, 'book': book}}
        mark, low, high, missing = report.value(remainder, marks, end)
        blocked = bool(row['pending_orders'] or state.prepaid or state.reservations)
        cashflows = [(timestamp(flow['payment_at']), flow['amount']) for flow in flows]
        proceeds = sum((amount for _, amount in cashflows), Decimal(0))
        projected = discounted = None
        if not blocked and mark is not None:
            projected = state.cash - row['capital'] + proceeds + mark
            discounted = sum((cash / factor(rate, start, at) for at, cash in
                              [*trading, *cashflows, (end, mark)]), Decimal(0))
        remaining_cost = sum((flow['cost'] * (factor(rate, end, timestamp(flow['payment_at'])) - 1)
                              for flow in flows), Decimal(0))
        return {
            'projected_pnl': projected, 'projected_discounted_pnl': discounted,
            'projected_payments': flows, 'projected_proceeds': proceeds,
            'remaining_capital_cost': remaining_cost, 'residual_lots': len(residual),
            'residual_cost': remainder.cost, 'residual_tickers': sorted({lot['market'] for lot in residual}),
            'residual_value': mark, 'residual_low': low, 'residual_high': high,
            'missing_residual_marks': missing, 'projection_blocked': blocked,
            'projected_capital_days': row['mean_inventory_cost'] * row['sample_days'] +
            sum(flow['cost'] * days(end, timestamp(flow['payment_at'])) for flow in flows),
        }
