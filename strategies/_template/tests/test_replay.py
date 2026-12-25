"""Every shared incident (czquant.replay.CASES), run against this strategy's engine."""

import pytest

from czquant.replay import CASES, Harness

import strategy


def make_engine(store, pool, adapter, books, universe, **config):
    return strategy.build(strategy.Config(**config), store, pool, adapter, books, universe)


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_incident(case, tmp_path):
    case.run(Harness(tmp_path, make_engine))
