"""The grid on Kalshi's public history: a small fake API, then gaps and trades by hand. No network."""
import math
import pickle
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from param_grid import catalog, coverage, history_fetch, history_gaps, history_trial, rank
from param_grid.grid import LIVE, combinations
from param_grid.history_fetch import Api, Db
from param_grid.history_gaps import Gap, Look
from tests.test_param_grid import event, iso

HOUR = 3600
SINCE = 1782864000.0  # 2026-07-01
CUTOFF = SINCE + 60 * 86400
UNTIL = SINCE + 100 * 86400
FREE = {"min_apr": None, "reserve_frac": 0.0, "reserve_min_apr": 1.0, "reserve_max_days": 7.0, "max_event_frac": 0.5, "min_net": 0.05}


def flat(end, ask, *, old=False):
    k = "" if old else "_dollars"

    def side(p):
        return {f"{x}{k}": f"{p:.4f}" for x in ("open", "high", "low", "close")}

    return {"end_period_ts": int(end), "yes_bid": side(ask - 0.02), "yes_ask": side(ask), "volume" if old else "volume_fp": "3.00"}


class Kalshi:
    """Two events: KXOLD, settled before the cutoff, and KXNEW. Each shows a gap for its third hour only."""

    def __init__(self):
        opens, new = SINCE + 86400, CUTOFF + 86400
        self.old = event("KXOLD-1", opens=opens, closes=opens + 2 * 86400, settled=opens + 3 * 86400, values=["1.0000", "0.0000", "0.0000"])
        self.new = event("KXNEW-1", opens=new, closes=new + 2 * 86400)
        for e in (self.old, self.new):
            for m in e["markets"]:
                m["expected_expiration_time"] = m["latest_expiration_time"] = m["close_time"]
        self.starts = {"KXOLD": opens, "KXNEW": new}
        self.asked = []
        self.refuse = 0

    def candles(self, ticker, start, end, minutes):
        base = self.starts[ticker.split("-")[0]]
        old = ticker.startswith("KXOLD")
        ask = {"A": 0.40, "B": 0.30, "Tie": 0.32}[ticker.split("-")[-1]]
        out = [flat(base + minutes * 60, ask, old=old)]
        if ticker.endswith("Tie"):  # drops to 0.25 between 2 h and 3 h
            out += [flat(base + 2 * HOUR + minutes * 60, 0.25, old=old), flat(base + 3 * HOUR + minutes * 60, 0.32, old=old)]
        return [c for c in out if start <= c["end_period_ts"] <= end]

    def __call__(self, request):
        url = urlparse(str(request.url))
        path, q = url.path.removeprefix("/trade-api/v2"), {k: v[0] for k, v in parse_qs(url.query).items()}
        self.asked.append((path, q))
        if self.refuse:
            self.refuse -= 1
            return httpx.Response(429, json={"error": "too many requests"})
        body = self.answer(path, q)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404, json={})

    def answer(self, path, q):
        if path == "/historical/cutoff":
            return {"market_settled_ts": iso(CUTOFF)}
        if path == "/series":
            return {"series": [{"ticker": s, "fee_multiplier": 1, "fee_type": "quadratic"} for s in ("KXOLD", "KXNEW")]}
        if path == "/events":
            short = event("KXSHORT-1", opens=CUTOFF, closes=CUTOFF + HOUR)
            listed = {"settled": [{**self.old, "markets": []}, short], "closed": [self.new], "open": []}[q["status"]]
            return {"events": listed, "cursor": ""}
        if path == "/historical/markets":
            return {"markets": self.old["markets"] if "KXOLD" in q.get("series_ticker", q.get("event_ticker", "")) else [], "cursor": ""}
        if path == "/markets/candlesticks":
            assert "KXOLD" not in q["market_tickers"]
            return {"markets": [{"market_ticker": t, "candlesticks": self.candles(t, int(q["start_ts"]), int(q["end_ts"]), int(q["period_interval"]))}
                                for t in q["market_tickers"].split(",")]}
        if path.startswith("/historical/markets/") and path.endswith("/candlesticks"):
            return {"candlesticks": self.candles(path.split("/")[3], int(q["start_ts"]), int(q["end_ts"]), int(q["period_interval"]))}
        return None


@pytest.fixture
def kalshi(monkeypatch):
    monkeypatch.setattr(history_fetch.time, "sleep", lambda s: None)
    return Kalshi()


def test_download_keeps_only_hours_that_could_hold_a_gap_and_resumes(kalshi, tmp_path):
    db = Db(tmp_path / "h.sqlite3")
    history_fetch.fetch(Api(1000, httpx.MockTransport(kalshi)), db, SINCE, UNTIL)
    assert {e["event_ticker"] for e in db.events()} == {"KXOLD-1", "KXNEW-1"}  # the one-hour event is dropped
    minute = [(p, q) for p, q in kalshi.asked if q.get("period_interval") == "1"]
    old = kalshi.starts["KXOLD"]
    assert {(int(q["start_ts"]) - 1, int(q["end_ts"])) for p, q in minute if "/historical/" in p} == {(old + HOUR * 2, old + HOUR * 4)}
    found = history_gaps.collect(db)
    assert found["events"] == 2
    assert {(g.event, len(g.looks)) for g in found["gaps"]} == {("KXOLD-1", 60), ("KXNEW-1", 60)}
    kalshi.asked.clear()
    history_fetch.fetch(Api(1000, httpx.MockTransport(kalshi)), Db(tmp_path / "h.sqlite3"), SINCE, UNTIL)
    assert not kalshi.asked
    with pytest.raises(ValueError, match="another file"):
        history_fetch.fetch(Api(1000, httpx.MockTransport(kalshi)), db, SINCE, UNTIL + 1)


def test_refusals_are_retried_and_bad_requests_are_not(kalshi):
    kalshi.refuse = 3
    api = Api(1000, httpx.MockTransport(kalshi))
    assert api.get("/historical/cutoff") and api.refused == 3 and api.requests == 4
    assert api.get("/nothing") is None and api.requests == 5


def test_both_candle_formats_read_the_same_and_survive_storage():
    a, b = history_fetch.candle(flat(60, 0.4)), history_fetch.candle(flat(60, 0.4, old=True))
    assert a == b == (60, 0.38, 0.38, 0.4, 0.4, 3.0)
    assert history_fetch.candle({"end_period_ts": 60, "yes_bid": {"close": None}})[1:5] == (0.0, 0.0, 1.0, 1.0)
    assert history_fetch.unpack(history_fetch.pack([a, b])) == [a, b]


def test_batches_stay_inside_kalshis_limits():
    jobs = [(0, n * HOUR, f"M{n}") for n in range(1, 150)]
    out = list(history_fetch.batches(jobs, 60))
    assert sorted(t for _, _, ts in out for t in ts) == sorted(t for _, _, t in jobs)
    assert all(len(ts) <= 100 and len(ts) * (b - a) / 60 <= 10_000 for a, b, ts in out)
    assert history_fetch.spans([HOUR, 2 * HOUR, 90 * HOUR], 83 * HOUR) == [(0, 2 * HOUR), (89 * HOUR, 90 * HOUR)]


def quotes(e, asks, start, *, spread=0.02):
    """Hourly and minute candles for one hour of steady quotes."""
    rows = {m["ticker"]: [(int(start) + 60, a - spread, a - spread, a, a, 0.0)] for m, a in zip(e["markets"], asks, strict=True)}
    return {t: [(int(start) + HOUR, *r[0][1:])] for t, r in rows.items()}, rows


def test_gaps_follow_the_strategys_membership_and_coverage_rules():
    start = SINCE + 10 * HOUR
    e = event("KXT-1", opens=SINCE, closes=SINCE + 20 * 86400)

    def find(asks, **kw):
        return history_gaps.find(e, 1, *quotes(e, asks, start, **kw), SINCE, UNTIL)

    gap, = find([0.40, 0.30, 0.25])
    assert (gap.looks[0].at, gap.looks[0].side, gap.looks[0].prices) == (start + 60, "long", (0.40, 0.30, 0.25))
    assert gap.looks[-1].at == SINCE + 20 * 86400 - 60       # and stands until trading ends: nothing moved
    assert not find([0.40, 0.30, 0.29])                      # fees take the last cent
    assert gap.safe                                          # two sides and a tie: nothing is left out
    assert not find([0.40, 0.30, 0.25], spread=0.12)         # mids sum to 0.77: an unlisted outcome may win
    e["markets"][0].update(close_time=iso(start - HOUR), settlement_ts=iso(start - HOUR), result="yes", settlement_value_dollars="1.0000")
    assert not find([0.40, 0.30, 0.25])                      # a leg already won


def gap(name="KXA-1", number=1, *, at=0, minutes=5, prices=(0.4, 0.3, 0.2), days=10.0, won=None, settled=None):
    looks = [Look(int(SINCE) + at + 60 * i, "long", prices, 1, days) for i in range(minutes)]
    legs = tuple(f"{name}-{i}" for i in range(len(prices)))
    paid = {t: float(i == won) for i, t in enumerate(legs)} if settled else {}
    return Gap(name, number, 0.07, looks, paid, settled, legs)


def trade(gaps, capital=100, size=20, **settings):
    minutes = history_trial.timeline(gaps, SINCE, SINCE + 86400 * 30)
    return history_trial.simulate(minutes, SINCE, SINCE + 86400 * 30, capital, {**FREE, **settings}, lambda g: size)


def test_a_gap_is_bought_at_its_second_close_up_to_its_size():
    t, = trade([gap()])["trades"]
    assert t["at"] == SINCE + 60 and t["sets"] == 20 and not t["settled"]
    assert t["cost"] == pytest.approx(18 + sum(math.ceil(round(140 * p * (1 - p), 6)) / 100 for p in (0.4, 0.3, 0.2)))
    assert not trade([gap(minutes=1)])["trades"]
    assert not trade([gap()], size=0)["trades"]
    assert trade([gap()], max_event_frac=0.1)["trades"][0]["cost"] <= 10
    assert not trade([gap()], min_apr=50.0)["trades"]


def test_real_payouts_return_cash_and_uncovered_outcomes_lose_it():
    soon = SINCE + 3600
    first, second = gap("KXA-1", won=0, settled=soon), gap("KXB-1", at=7200)
    both = trade([first, second], capital=19, max_event_frac=1.0)["trades"]
    assert [t["event"] for t in both] == ["KXA-1", "KXB-1"] and both[0]["pays"] == soon  # the second needed the first's cash
    lost, = trade([gap("KXA-1", won=None, settled=soon)])["trades"]
    assert lost["profit"] == pytest.approx(-lost["cost"], abs=1e-3)


def test_the_reserve_is_only_for_soon_and_high_apr_baskets():
    slow = gap("KXSLOW-1", days=60.0)
    assert not trade([slow], capital=20, max_event_frac=1.0, reserve_frac=0.99)["trades"]
    assert trade([gap(days=5.0, prices=(0.4, 0.3, 0.24))], capital=20, max_event_frac=1.0, reserve_frac=0.99)["trades"]


def test_draws_repeat_and_scores_use_the_grids_ranking(tmp_path):
    size = history_trial.drawn([0, 5, 50], 1)
    assert [size(gap(number=n)) for n in range(9)] == [size(gap(number=n)) for n in range(9)]
    assert len({size(gap(number=n)) for n in range(40)}) == 3
    path = tmp_path / "gaps.pkl"
    path.write_bytes(pickle.dumps({"gaps": [gap(), gap("KXB-1", at=600)], "start": SINCE, "stop": SINCE + 30 * 86400}))
    some = [s for s in combinations() if s["reserve_frac"] == 0]
    rows = history_trial.run_all(path, some, SINCE, SINCE + 30 * 86400, 100, [20], 1, 1)
    assert len(rows) == len(some) and rows[0]["robust"] >= rows[-1]["robust"]
    run = history_trial.simulate(history_trial.timeline([gap(), gap("KXB-1", at=600)], SINCE, UNTIL), SINCE, SINCE + 30 * 86400, 100,
                                 rows[0]["settings"], lambda g: 20)
    assert rows[0]["apr"] == pytest.approx(rank.score(run)["apr"])
    assert catalog.epoch(iso(SINCE)) == SINCE and LIVE in list(combinations())


def reach_of(e, rows, *, complete=True):
    r = history_fetch.Reach(e, 0.07, SINCE, UNTIL)
    for m, c in zip(e["markets"], rows, strict=False):
        r.add(m, c)
    return r.open(complete=complete)


def test_an_hour_is_kept_only_if_every_leg_was_offered_or_bid_and_fees_leave_something():
    e = event("KXT-1", opens=SINCE, closes=SINCE + 4 * HOUR)
    end = int(SINCE) + 2 * HOUR

    def hour(*legs):
        return [[(end, bid, bid, ask, ask, 1.0)] for bid, ask in legs]

    assert end in reach_of(e, hour((0.3, 0.4), (0.2, 0.3), (0.2, 0.25)))
    assert not reach_of(e, hour((0.3, 0.4), (0.2, 0.3), (0.2, 0.29)))          # fees take it
    assert end in reach_of(e, hour((0.5, 0.6), (0.4, 0.5), (0.2, 0.3)))        # bids over $1: sell every leg
    assert not reach_of(e, hour((0.6, 0.7), (0.6, 0.7), (0.0, 0.3)))           # one leg can't be sold
    assert not reach_of(e, hour((0.0, 0.7), (0.3, 0.6)), complete=False)       # the third leg can't help any more
    assert reach_of(e, hour((0.1, 0.7), (0.3, 0.6)), complete=False)


def test_a_leg_that_opens_or_closes_within_the_hour_does_not_rule_it_out():
    e = event("KXT-1", opens=SINCE, closes=SINCE + 4 * HOUR)
    end = int(SINCE) + 2 * HOUR
    rows = [[(end, 0.3, 0.3, 0.4, 0.4, 1.0)], [(end, 0.3, 0.3, 0.4, 0.4, 1.0)], []]
    assert end not in reach_of(e, rows)
    e["markets"][2]["open_time"] = iso(end - 1800)
    assert end in reach_of(e, rows)


def test_hourly_prices_stop_once_an_event_is_ruled_out_and_sports_come_last(kalshi, tmp_path, monkeypatch):
    closed = {**kalshi.old, "event_ticker": "KXOLD-2", "category": "Economics", "markets": [
        {**m, "ticker": f"KXOLD-2-{i}", "event_ticker": "KXOLD-2"} for i, m in enumerate(kalshi.old["markets"])]}
    game = {**closed, "event_ticker": "KXOLD-3", "category": "Sports", "markets": [
        {**m, "ticker": f"KXOLD-3-{i}", "event_ticker": "KXOLD-3"} for i, m in enumerate(kalshi.old["markets"])]}
    path = tmp_path / "h.sqlite3"
    db = Db(path)
    db.note("series", {"KXOLD": {"fee_multiplier": 1}})
    db.note("dates", [SINCE, UNTIL, CUTOFF])
    for e in (closed, game):
        db.save({**e, "series_ticker": "KXOLD"})
    asked = []
    monkeypatch.setattr(history_fetch, "archive_candles", lambda api, t, a, b, minutes: asked.append(t) or [(a + HOUR, 0.0, 0.0, 1.0, 1.0, 0.0)])
    history_fetch.fetch_hours(Api(1000, httpx.MockTransport(kalshi)), db, SINCE, UNTIL, CUTOFF)
    assert asked == ["KXOLD-2-0", "KXOLD-3-0"]  # the winner alone rules each out, and the game waits
    assert db.skipped() == {f"KXOLD-{n}-{i}" for n in (2, 3) for i in (1, 2)}
    history_fetch.fetch_minutes(Api(1000, httpx.MockTransport(kalshi)), db, SINCE, UNTIL, CUTOFF)
    assert len(asked) == 2 and db.fact("complete without sports")
    assert history_gaps.collect(db)["events"] == 1  # sports are left out until everything is here
    history_fetch.fetch_hours(Api(1000, httpx.MockTransport(kalshi)), Db(path), SINCE, UNTIL, CUTOFF)
    assert len(asked) == 2


def test_events_that_may_not_list_the_winner_can_be_left_out(tmp_path):
    e = event("KXT-1", opens=SINCE, closes=SINCE + 20 * 86400)
    e["markets"][2].update(yes_sub_title="Carol", title="Carol")
    open_ended, = history_gaps.find(e, 1, *quotes(e, [0.40, 0.30, 0.25], SINCE + 10 * HOUR), SINCE, UNTIL)
    assert not open_ended.safe
    e["markets"][2].update(yes_sub_title="Nobody Wants This: Season 3")  # a show, not a "nobody" leg
    show, = history_gaps.find(e, 1, *quotes(e, [0.40, 0.30, 0.25], SINCE + 10 * HOUR), SINCE, UNTIL)
    assert not show.safe
    short, = history_gaps.find(e, 1, *quotes(e, [0.40, 0.40, 0.40], SINCE + 10 * HOUR), SINCE, UNTIL)
    assert short.looks[0].side == "short" and short.safe  # NO on every leg pays even if none of them wins
    path = tmp_path / "gaps.pkl"
    lost = gap("KXA-1", won=None, settled=SINCE + 3600)
    path.write_bytes(pickle.dumps({"gaps": [lost], "start": SINCE, "stop": SINCE + 30 * 86400}))
    every, = history_trial.run_all(path, [FREE], SINCE, SINCE + 30 * 86400, 100, [20], 1, 1)
    safe, = history_trial.run_all(path, [FREE], SINCE, SINCE + 30 * 86400, 100, [20], 1, 1, only_safe=True)
    assert every["losers"] == 1 and safe["baskets"] == 0


@pytest.mark.parametrize(("ticker", "labels", "numeric", "covered"), [
    ("KXT-1", ["Lions", "Bears", "Tie"], False, True),
    ("KXT-1", ["Lions", "Bears", "Neither team"], False, True),
    ("KXEMMY-1", ["Ann", "Bob", "Carol", "Tie"], False, False),         # an unlisted nominee won KXEMMYCACTO-26SEP14
    ("KXT-1", ["Ann", "Bob", "No one"], False, False),
    ("KXT-1", ["Ann", "Bob", "Carol", "Other"], False, True),
    ("KXSCORE-1", ["Ann 1-0", "Bob 1-0", "Draw 0-0"], False, False),
    ("KXTOPMODEL-1", ["Claude", "Gemini"], False, False),
    ("KXHIGH-1", ["70 or less", "71 or more"], True, True),
    ("KXAAAGASCDAK-1", ["Large decrease", "Large increase"], False, True),
    ("KXCBDSWISS-1", ["Cut 1-25bps", "Maintain current rate"], False, True),
])
def test_which_events_must_list_the_winner(ticker, labels, numeric, covered):
    assert coverage.listed({"event_ticker": ticker, "markets": [{"yes_sub_title": x} for x in labels]}, numeric=numeric) is covered
