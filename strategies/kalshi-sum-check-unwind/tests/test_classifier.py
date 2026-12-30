"""Which events are proven to list the winner. Labels are Kalshi's own, July to December 2026."""

import json

import paper_ws
import pytest
from classifier import EXHAUSTIVE, RISKY, UNKNOWN, classify


def kind(*labels, rules="", title="Who wins?"):
    markets = [{"yes_sub_title": x, "rules_primary": rules} for x in labels]
    return classify({"event_ticker": "KXT-1", "series_ticker": "KXT", "title": title, "markets": markets})[0]


@pytest.mark.parametrize("label", ["Tie", "Tie 1st Half", "Draw", "Draw/Tie", "Draw/No Contest", "Neither", "Neither team",
                                   "No team", "No Goal"])
def test_two_sides_and_neither_cover_everything(label):
    assert kind("Lions", "Bears", label) == EXHAUSTIVE


@pytest.mark.parametrize("label", ["Tie", "Tie/Co-Winners", "No one", "None", "None before July 2027"])
def test_no_winner_leg_does_not_cover_a_name_missing_from_a_list(label):
    # KXEMMYCACTO-26SEP14 and KXGAMEAWARDS-BMUL listed "Tie" and were won by a name added later.
    assert kind("Ann", "Bob", "Carol", label) == UNKNOWN


@pytest.mark.parametrize("label", ["Other", "Another office", "Any other candidate", "The Field"])
def test_other_covers_a_name_missing_from_a_list(label):
    assert kind("Ann", "Bob", "Carol", label) == EXHAUSTIVE


def test_other_does_not_cover_a_deadline_nobody_meets():
    assert kind("Ann", "Bob", "Other", rules="If Ann signs before Jan 1, 2027, then Yes.") == RISKY


@pytest.mark.parametrize("label", ["Nobody Wants This", "Nobody Wants This: Season 3", "Nobody", "Draw You Out", "No One Noticed",
                                   "Another Disaster Holiday", "Draw 0-0", "Draw 1H 1-1", "Tie for a top-four place",
                                   "Any other person (excluding Jeanie Buss)"])
def test_titles_and_scores_are_not_catch_alls(label):
    assert kind("Ann", "Bob", label) == UNKNOWN


def test_every_approved_series_is_well_formed():
    with open(paper_ws.APPROVALS, encoding="utf-8") as f:
        series = json.load(f)["series"]
    assert len(series) == len(set(series)) and all(s.startswith(("KXAAAGASCD", "KXCBD")) for s in series)
    assert not {"KXTOPMODEL", "KXLLM1", "KXNETFLIXRANKSHOW"} & set(series)
