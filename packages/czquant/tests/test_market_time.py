from czquant.store import Store


def test_market_time_is_local_to_trial_and_preserves_recording_time(tmp_path):
    at = 1704067200.0
    store = Store(tmp_path / "trial", effective_time=lambda: at)
    ordinary = Store(tmp_path / "normal")
    try:
        store.create_pool("fund", "kalshi", "100")
        opening = "2024-01-01T00:00:00.000000+00:00"
        assert store.pools()[0]["created_at"] == opening
        assert store.events()[0]["effective_at"] == opening
        assert store.events()[0]["recorded_at"] > opening
        at += 0.05
        store.append("observation", {})
        assert store.events()[-1]["effective_at"] == "2024-01-01T00:00:00.050000+00:00"
        assert ordinary.timestamp() > opening
    finally:
        ordinary.close()
        store.close()
