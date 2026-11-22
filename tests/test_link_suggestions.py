from api.services.link_suggestions import FILL_LIMIT, SNAPSHOT_LIMIT, suggest_links


class FakeDb:
    def __init__(self, linked=()):
        self.calls = {}
        self._linked = list(linked)

    def get_fills(self, **kwargs):
        self.calls["fills"] = kwargs
        return [
            {
                "fill_id": "f1",
                "ticker": "AAPL",
                "security_type": "OPT",
                "option_type": "PUT",
                "strike": 145.0,
                "expiration": "20260220",
                "side": "SELL",
                "qty": 1,
                "price": 1.0,
                "captured_at": "2026-01-03T15:00:00",
            }
        ]

    def get_run_snapshots(self, **kwargs):
        self.calls["snapshots"] = kwargs
        return [
            {
                "run": {"run_id": "run-1", "generated_at": "2026-01-02T15:00:00"},
                "csp_picks": [{"ticker": "AAPL", "option_type": "PUT", "strike": 150.0, "expiration": "20260220"}],
            }
        ]

    def get_trade_events(self, **kwargs):
        return self._linked


def test_suggests_a_matching_fill_with_a_bounded_read():
    db = FakeDb()

    suggestions = suggest_links(db, "REAL", "acct")

    assert [(s["run_id"], s["traded"]["strike"]) for s in suggestions] == [("run-1", 145.0)]
    assert db.calls["fills"]["limit"] == FILL_LIMIT and db.calls["snapshots"]["limit"] == SNAPSHOT_LIMIT
    assert db.calls["fills"]["security_type"] == "OPT"


def test_a_confirmed_link_is_not_suggested_again():
    linked = {
        "event_type": "taken",
        "ticker": "AAPL",
        "option_type": "PUT",
        "strike": 150.0,
        "expiration": "20260220",
        "details": {
            "run_id": "run-1",
            "recommendation": {"ticker": "AAPL", "option_type": "PUT", "expiration": "20260220", "strike": 150.0},
            "traded": {"ticker": "AAPL", "option_type": "PUT", "expiration": "20260220", "strike": 145.0},
        },
    }

    assert suggest_links(FakeDb(linked=[linked]), "REAL", "acct") == []
