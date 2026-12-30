"""Consistency checks for dated market references in offline reports."""

from datetime import datetime
from typing import Any

from czquant.report import timestamp
from czquant.store import decimal


def consistent(market: dict[str, Any], end: datetime) -> bool:
    """Check that an active quote or final payout is internally consistent at the cutoff."""
    try:
        if any(timestamp(market[k]) > end for k in ('created_time', 'updated_time', 'open_time', 'settlement_ts')
               if market.get(k) is not None):
            return False
        payout, result = market.get('settlement_value_dollars'), market.get('result')
        if market.get('status') in ('settled', 'finalized'):
            if payout is None or result not in (None, '', 'yes', 'no', 'scalar'):
                return False
            price = decimal(payout)
            return 0 <= price <= 1 and (result not in ('yes', 'no') or price == int(result == 'yes'))
        return (market.get('status') in ('active', 'open') and payout is None and not result
                and market.get('settlement_ts') is None
                and (market.get('close_time') is None or timestamp(market['close_time']) > end))
    except (ValueError, ArithmeticError, AttributeError, TypeError):
        return False
