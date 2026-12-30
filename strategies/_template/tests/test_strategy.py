import detector
import sizing
import strategy
from czquant.basket import Book, EngineConfig, Limits, quote

INFO = {"tickers": ["A", "B"], "days": 2.0, "fee_mult": 1.0}


def books(asks, bids=(0.01, 0.01), depth=100.0):
    return {t: Book([(b, depth)], [(a, depth)], 0.0) for t, a, b in zip(INFO["tickers"], asks, bids, strict=True)}


def test_no_gap_no_opportunity():
    assert detector.detect("E", INFO, books((0.55, 0.50))) is None


def test_yes_legs_below_a_dollar_buy_every_yes():
    opp = detector.detect("E", INFO, books((0.40, 0.50)))
    assert opp and opp.payout_per_set == 1.0 and [leg.side for leg in opp.legs] == ["bid", "bid"]


def test_yes_bids_above_a_dollar_buy_every_no():
    opp = detector.detect("E", INFO, books((0.99, 0.99), bids=(0.60, 0.55)))
    assert opp and opp.payout_per_set == 1.0 and [leg.side for leg in opp.legs] == ["ask", "ask"]
    assert opp.note == {"side": "short"}


def test_size_stays_inside_event_cap_and_order_cap():
    opp = detector.detect("E", INFO, books((0.40, 0.50), depth=10_000))
    assert opp
    cfg = EngineConfig(max_apr=None, max_sets=500)
    q = sizing.size(opp, Limits(cash=1000, equity=1000, exposure=0, event_exposure=0), cfg)
    assert q and q.capital <= 200 and q.sets <= 500
    q = sizing.size(opp, Limits(cash=1000, equity=1000, exposure=0, event_exposure=0), EngineConfig(max_apr=None, max_sets=7))
    assert q and q.sets == 7
    assert sizing.size(opp, Limits(cash=1000, equity=1000, exposure=0, event_exposure=200), cfg) is None


def test_size_can_clear_the_hurdle_one_set_below_full_depth():
    opp = detector.detect("E", {**INFO, "days": 30.0}, books((0.12, 0.86), depth=28))
    assert opp
    limits = Limits(cash=1000, equity=1000, exposure=0, event_exposure=0)
    cfg = EngineConfig()
    full = quote(opp, 28, cfg.risk_free)
    q = sizing.size(opp, limits, cfg)
    assert full and full.net == 0.11 and full.excess < 0
    assert q and q.sets == 27 and q.net == full.net and q.excess > 0


def test_size_refuses_below_the_risk_free_hurdle_and_apr_band():
    opp = detector.detect("E", {**INFO, "days": 365.0}, books((0.49, 0.50)))
    assert opp
    limits = Limits(cash=1000, equity=1000, exposure=0, event_exposure=0)
    assert sizing.size(opp, limits, EngineConfig(max_apr=None, min_net=0.0)) is None  # 1 cent/set minus fees
    cheap = detector.detect("E", INFO, books((0.30, 0.30)))
    assert cheap and sizing.size(cheap, limits, EngineConfig(max_apr=1.0)) is None


def test_presets_load_and_modes_match():
    assert not strategy.load_config("paper").live
    dry = strategy.load_config("dry-run")
    assert dry.live and dry.dry_run
    live = strategy.load_config("live")
    assert live.live and not live.dry_run


def test_every_config_field_is_a_flag():
    p = strategy.parser(strategy.load_config("paper"))
    a = p.parse_args(["--max-sets", "7", "--no-live", "--max-apr", "none", "--event", "E1", "--hold-trade", "t1"])
    assert a.max_sets == 7 and a.live is False and a.max_apr is None and a.events == ["E1"] and a.hold_trades == ["t1"]
