import json

from czquant import gapgate


def test_survival_counts_only_gaps_that_reached_the_age():
    assert gapgate.survival([0.01, 0.03, 0.06, 0.25, 1.0], 0.05, 0.15) == (3, 2)


def test_table_leaves_out_traded_gaps_and_groups_by_series():
    t = gapgate.build_table([{"event": "KXA-1", "seconds": 0.3}, {"event": "KXA-2", "seconds": 0.06},
                             {"event": "KXB-1", "seconds": 5, "traded": True}], 0.05, 0.15)
    assert t["series"] == {"KXA": {"gaps": 2, "reached": 2, "survived": 1}}
    assert t["all"]["reached"] == 2


def test_a_series_with_few_samples_leans_on_the_overall_rate(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"all": {"gaps": 100, "reached": 100, "survived": 80},
                                "series": {"KXFEW": {"gaps": 1, "reached": 1, "survived": 0},
                                           "KXMANY": {"gaps": 200, "reached": 200, "survived": 20}}}))
    t = gapgate.SurvivalTable.load(str(path))
    few, many = t.p("KXFEW")[0], t.p("KXMANY")[0]
    assert few is not None and many is not None
    assert 0.7 < few < 0.8  # one miss barely moves it
    assert many < 0.15  # plenty of evidence: its own rate
    assert t.p("KXNEW") == (0.8, 0)
    assert gapgate.SurvivalTable.load(None).p("KXA") == (None, 0)


def test_check_order_age_freshness_and_misses():
    c = gapgate.GateConfig(min_age=0.05, max_feed_lag=0.5, miss_loss_frac=0.05)
    assert gapgate.check(c, 1.0, 2.0, 1, 100, 0.9)[0] == "stale_prices"
    why, wait = gapgate.check(c, 0.02, 0.0, 1, 100, 0.9)
    assert why == "too_young" and abs(wait - 0.03) < 1e-9
    # 1.00 edge on 100 capital: at p=0.9 it pays 0.9 - 0.1*5 > 0; at p=0.1 it does not
    assert gapgate.check(c, 0.06, 0.0, 1, 100, 0.9)[0] is None
    assert gapgate.check(c, 0.06, 0.0, 1, 100, 0.1)[0] == "negative_after_misses"
    assert gapgate.check(c, 0.06, None, 1, 100, None)[0] is None  # no table, no feed lag: age only
