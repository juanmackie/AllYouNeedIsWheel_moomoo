"""HTTP contract for the research strategy lab scan."""

import unittest
from unittest.mock import patch

from flask import Flask

from api.routes.strategies import bp


class FakeService:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error
        self.calls = 0

    def scan(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


def _app():
    app = Flask(__name__)
    app.register_blueprint(bp)
    return app


def _payload():
    return {
        "success": True,
        "research_only": True,
        "source": "moomoo",
        "strategies": [
            {"key": "condor", "signals": [], "skipped": [], "scanned": 0, "no_signal_reason": "none"},
            {"key": "momentum_gamma", "signals": [], "skipped": [], "scanned": 0, "no_signal_reason": "none"},
            {"key": "lotto", "signals": [], "skipped": [], "scanned": 0, "no_signal_reason": "none"},
        ],
    }


class TestStrategyRoutes(unittest.TestCase):
    def setUp(self):
        # The route limiter persists in SQLite across tests; start each test clean.
        from api.routes.utils import _RATE_LIMIT_BUCKETS

        _RATE_LIMIT_BUCKETS.clear()

    def test_app_factory_registers_the_blueprint_and_service(self):
        import api

        app = api.create_app(
            {"TESTING": True, "database": None, "connection_config": {"host": "127.0.0.1", "port": 11111}}
        )
        rules = {rule.rule for rule in app.url_map.iter_rules()}
        self.assertIn("/api/strategies/scan", rules)
        self.assertIn("strategy_lab", api._service_registry)

    def test_scan_is_post_only(self):
        service = FakeService(_payload())
        with patch("api.get_service", return_value=service), _app().test_client() as client:
            self.assertEqual(client.get("/api/strategies/scan").status_code, 405)
            self.assertEqual(service.calls, 0)

    def test_scan_returns_the_service_payload(self):
        service = FakeService(_payload())
        with patch("api.get_service", return_value=service), _app().test_client() as client:
            response = client.post("/api/strategies/scan")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["research_only"])
        self.assertEqual([lane["key"] for lane in payload["strategies"]], ["condor", "momentum_gamma", "lotto"])
        self.assertEqual(service.calls, 1)

    def test_service_failure_is_a_visible_503(self):
        service = FakeService(error=RuntimeError("OpenD dropped"))
        with patch("api.get_service", return_value=service), _app().test_client() as client:
            response = client.post("/api/strategies/scan")

        self.assertEqual(response.status_code, 503)
        payload = response.get_json()
        self.assertFalse(payload["success"])
        self.assertEqual(payload["error_code"], "strategy_scan_failed")
        # Internal details stay in the log; the HTTP body is sanitized.
        self.assertNotIn("OpenD dropped", payload["error"])

    def test_rate_limit_returns_retry_after(self):
        service = FakeService(_payload())
        with (
            patch("api.get_service", return_value=service),
            patch("api.routes.utils.enforce_route_rate_limit", return_value=(False, 42)),
            _app().test_client() as client,
        ):
            response = client.post("/api/strategies/scan")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json()["retry_after"], 42)
        self.assertEqual(service.calls, 0)


if __name__ == "__main__":
    unittest.main()
