"""Gap episodes and the fillable verdict from scan records."""
import gap_study


def scan(t, k0, p0, k1, p1, filtered=None, limits=None):
    legs = [{"kalshi_ask": k0, "polymarket_ask": p0}, {"kalshi_ask": k1, "polymarket_ask": p1}]
    basket = None if limits is None else {"net": "0.05", "sets": 1, "legs": [
        {"venue": "polymarket_us", "role": "0", "limit": limits[0]},
        {"venue": "kalshi", "role": "1", "limit": limits[1]}]}
    return {"t": t, "reason": filtered or ("ok" if basket else "no_edge"), "legs": legs,
            "candidate": basket is not None, "basket": basket, "filtered": filtered, "skew": None, "move": None}


RTT = {"polymarket": .11, "kalshi": .05}


def test_a_gap_gone_before_the_order_lands_is_noise_and_a_lasting_one_is_fillable():
    pairs = {"A": [
        scan(0.0, "0.50", "0.50", "0.50", "0.50"),
        scan(1.0, "0.60", "0.48", "0.42", "0.52", "kalshi_just_moved", ("0.48", "0.42")),  # Polymarket catches up in 50 ms
        scan(1.05, "0.60", "0.62", "0.42", "0.40"),
        scan(5.0, "0.50", "0.45", "0.50", "0.50", "kalshi_just_moved", ("0.45", "0.50")),  # lasts 2 s
        scan(7.0, "0.50", "0.50", "0.50", "0.50")]}
    first, second = gap_study.episodes(pairs, RTT)
    assert (first["fillable"], first["duration_ms"], first["gap"]) == (False, 50.0, 0.1)
    assert (second["fillable"], second["duration_ms"]) == (True, 2000.0)
    assert gap_study.gap_runs(pairs, 0.05) == [50.0, 2000.0]
    text = gap_study.report(pairs, [first, second], 1.0)
    assert "legitimate gaps the filters cost us" in text and "kalshi_just_moved" in text


def test_a_traded_basket_is_judged_by_its_polymarket_order():
    pairs = {"A": [scan(1.0, "0.60", "0.48", "0.42", "0.52", limits=("0.48", "0.42")),
                   scan(3.0, "0.50", "0.50", "0.50", "0.50")]}
    assert gap_study.episodes(pairs, RTT, [(1.01, False)])[0]["fillable"] is False
    assert gap_study.episodes(pairs, RTT, [(1.01, True)])[0]["fillable"] is True
    assert gap_study.episodes(pairs, RTT, [])[0]["fillable"] is None
