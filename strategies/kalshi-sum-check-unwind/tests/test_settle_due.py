import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from settle_due import due  # noqa: E402


class Api:
    def __init__(self, status):
        self.status, self.calls = status, 0

    def get(self, path, params):
        self.calls += 1
        asked = params["tickers"].split(",")
        return {"markets": [{"ticker": t, "status": self.status[t]} for t in asked if t in self.status]}


def test_only_final_or_missing_markets_are_due():
    api = Api({"A": "active", "B": "finalized", "C": "determined"})
    assert due(api, {"A", "B", "C", "GONE"}) == {"B", "GONE"}


def test_batches_and_nothing_held():
    api = Api({f"M{i}": "active" for i in range(120)})
    assert due(api, set(api.status)) == set() and api.calls == 3
    assert due(api, set()) == set() and api.calls == 3
