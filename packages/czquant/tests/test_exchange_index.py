"""A live pool on a non-zero Kalshi exchange is reconciled against that exchange only."""
from czquant import Store
from czquant.monitor import account_pass
from czquant.operator import map_live


class Kalshi:
    """Cash and positions split across exchanges. Without exchange_index the balance is
    the account total, as Kalshi returns it, and positions are exchange 0's."""
    key_id = "fixture"

    def __init__(self):
        self.cash = {0: "183.6516", 2: "51.0000"}
        self.held = {0: [{"ticker": "OTHER", "position_fp": "4"}], 2: []}

    def get(self, path, params=None):
        if path != "/portfolio/balance":
            return {}
        exchange = (params or {}).get("exchange_index")
        if exchange is None:
            return {"balance_dollars": "234.6516"}
        return {"balance_dollars": self.cash[exchange]}

    def pages(self, path, key, **params):
        if path == "/portfolio/positions":
            return iter(self.held[params.get("exchange_index", 0)])
        return iter([])


def test_a_pool_on_exchange_2_ignores_cash_and_positions_on_exchange_0(tmp_path):
    store, api = Store(tmp_path), Kalshi()
    map_live(store, api, "live", 0, 2, primary=True)
    status = account_pass(store, api)
    assert status["status"] == "healthy", status["discrepancies"]
    assert status["balances"][0]["cash"] == "51.0000"
