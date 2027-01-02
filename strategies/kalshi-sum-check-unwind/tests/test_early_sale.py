"""Selling a complete basket before its event pays, on hand-made quotes. No network."""
import pytest
from param_grid import early_sale, history_trial
from param_grid.early_sale import Chance, chances, sale
from param_grid.history_fetch import Candle
from param_grid.history_gaps import Gap, Look
from tests.test_param_grid import event

HOUR = 3600
T0 = 1782864000


def quote(at, bid, ask) -> Candle:
    return (at, bid, bid, ask, ask, 0.0)


def basket_event():
    e = event("KXE-1", opens=T0, closes=T0 + 30 * 86400, settled=T0 + 31 * 86400, values=["1.0000", "0.0000", "0.0000"])
    for m in e["markets"]:
        m["expected_expiration_time"] = m["latest_expiration_time"] = m["close_time"]
    return e


def test_quotes_become_what_each_side_could_sell_for():
    e = basket_event()
    names = tuple(m["ticker"] for m in e["markets"])
    hours = {names[0]: [quote(T0 + HOUR, 0.60, 0.62)], names[1]: [quote(T0 + HOUR, 0.35, 0.37)], names[2]: [quote(T0 + HOUR, 0.0, 0.01)]}
    long = chances(e, names, "long", 1, hours, T0, T0 + 86400)
    assert [c.at for c in long] == [T0 + HOUR, T0 + 2 * HOUR]  # the change, and the hour that confirms it
    assert long[0].prices == (0.60, 0.35)  # nobody bids for the third leg: it is kept
    assert chances(e, names, "short", 2, hours, T0, T0 + 86400)[0].prices == (0.38, 0.63, 0.99)
    assert chances(e, names, "long", 1, hours, T0 + 2 * HOUR, T0 + 86400) == []  # only after the purchase


@pytest.mark.parametrize(("hurdle", "sold"), [(0.0, False), (0.05, False), (0.5, True)])
def test_a_sale_below_the_payout_needs_a_hurdle_that_covers_it(hurdle, sold):
    path = [Chance(T0 + h * HOUR, 100.0, (0.60, 0.36), 0.0) for h in (1, 2)]
    got = sale(path, T0, 1, 0.0, 10, hurdle)
    assert got == ((T0 + 2 * HOUR, pytest.approx(9.6)) if sold else None)


def test_a_sale_pays_fees_and_must_last_an_hour():
    above = (0.60, 0.42)
    lasting = [Chance(T0 + h * HOUR, 1.0, above, 0.0) for h in (1, 2)]
    assert sale(lasting, T0, 1, 0.0, 10, 0.0) == (T0 + 2 * HOUR, pytest.approx(10.2))
    assert sale(lasting, T0, 1, 0.07, 10, 0.0) is None  # 2 cents a set do not cover the fees
    assert sale(lasting, T0, 1, 0.0, 10, 0.0, tick=0.02) is None
    assert sale([lasting[0], Chance(T0 + 2 * HOUR, 1.0, (0.60, 0.30), 0.0)], T0, 1, 0.0, 10, 0.0) is None
    assert sale(lasting, T0 + HOUR, 1, 0.0, 10, 0.0) is None  # the first hour was before the purchase


def test_a_sale_returns_the_cash_for_the_next_gap():
    def gap(name, at):
        return Gap(name, 1, 0.0, [Look(at + x, "long", (0.45, 0.45), 1, 60.0) for x in (0, 60)], legs=("A", "B"), safe=True)
    minutes = history_trial.timeline([gap("E1", T0), gap("E2", T0 + 86400)], T0, T0 + 90 * 86400)
    settings = {**early_sale.LIVE, "reserve_frac": 0.0, "max_event_frac": 1.0}

    def run(leave):
        return history_trial.simulate(minutes, T0, T0 + 90 * 86400, 10.0, settings, lambda g: 11, leave)["trades"]
    assert [t["event"] for t in run(None)] == ["E1"]
    sold = run(lambda g, look, k: (look.at + HOUR, k * 0.95) if g.event == "E1" else None)
    assert [(t["event"], t["sold"]) for t in sold] == [("E1", True), ("E2", False)]
    assert sold[0]["profit"] == pytest.approx(11 * 0.05)
