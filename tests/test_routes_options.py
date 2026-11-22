"""
Tests for api/routes/options.py — Flask route endpoints.

All endpoints are tested via Flask test client with mocked services,
database, and OpenD connection to avoid requiring live infrastructure.
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask

from api.routes.options import bp
from api.routes.utils import _RATE_LIMIT_BUCKETS, enforce_route_rate_limit
from db.database import OptionsDatabase
from db.sqlite_pool import close_connection_pool

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_app(**overrides):
    """Create a minimal Flask app with the options blueprint registered."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config.update(
        {
            "connection_config": {
                "host": "127.0.0.1",
                "port": 11111,
            },
            **overrides,
        }
    )
    app.register_blueprint(bp)
    return app


def _reset_service_global():
    """Reset the cached service singleton between tests."""
    try:
        import api

        api.clear_service_cache()
    except Exception:
        pass


def _patch_service(mock_options_service=None):
    """Build a standard OptionsService mock with sensible defaults."""
    if mock_options_service is None:
        mock_options_service = MagicMock()
    return mock_options_service


# ---------------------------------------------------------------------------
# Connection-status
# ---------------------------------------------------------------------------


class TestConnectionStatus(unittest.TestCase):
    """GET /api/options/connection-status"""

    def setUp(self):
        _reset_service_global()
        self.mock_service = _patch_service()
        self.mock_service.connection = None

    @patch("api.routes.options.get_options_service")
    @patch("core.connection_manager.MoomooConnection")
    def test_returns_pool_stats_and_service_info(self, mock_moomoo_cls, mock_get_svc):
        """Should return connection pool stats and service connection info."""
        mock_get_svc.return_value = self.mock_service
        mock_moomoo_cls.get_connection_pool_stats.return_value = {"pool_size": 1, "active_connections": 0}

        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/connection-status")
            data = resp.get_json()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["connection_pool"]["pool_size"], 1)
        self.assertFalse(data["service_initialized"])

    @patch("api.routes.options.get_options_service")
    @patch("core.connection_manager.MoomooConnection")
    def test_includes_conn_info_when_initialized(self, mock_moomoo_cls, mock_get_svc):
        """Should include connection info when service connection exists."""
        mock_conn = MagicMock()
        mock_conn.get_connection_info.return_value = {"host": "127.0.0.1", "port": 11111, "connected": True}
        self.mock_service.connection = mock_conn
        mock_get_svc.return_value = self.mock_service
        mock_moomoo_cls.get_connection_pool_stats.return_value = {}

        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/connection-status")
            data = resp.get_json()

        self.assertTrue(data["success"])
        self.assertTrue(data["service_initialized"])
        self.assertEqual(data["service_connection"]["host"], "127.0.0.1")

    @patch("api.routes.options.get_options_service")
    @patch("core.connection_manager.MoomooConnection")
    def test_handles_exception_gracefully(self, mock_moomoo_cls, mock_get_svc):
        """Should return error response on exception."""
        mock_get_svc.side_effect = RuntimeError("boom")

        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/connection-status")
            data = resp.get_json()

        self.assertEqual(resp.status_code, 500)
        self.assertFalse(data["success"])


class TestRouteRateLimitHelpers(unittest.TestCase):
    def setUp(self):
        _RATE_LIMIT_BUCKETS.clear()

    def test_helper_enforces_limit(self):
        allowed, retry_after = enforce_route_rate_limit(
            "top-recommendations",
            "127.0.0.1",
            max_requests=1,
            window_seconds=60,
        )
        self.assertTrue(allowed)
        self.assertEqual(retry_after, 0)

        allowed, retry_after = enforce_route_rate_limit(
            "top-recommendations",
            "127.0.0.1",
            max_requests=1,
            window_seconds=60,
        )
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry_after, 1)


# ---------------------------------------------------------------------------
# Analytics: lifecycle
# ---------------------------------------------------------------------------


class TestTradeLifecycle(unittest.TestCase):
    """GET /api/options/analytics/lifecycle"""

    @patch("db.database.OptionsDatabase")
    @patch("api.services.config.get_config")
    def test_returns_lifecycle_events(self, mock_get_config, mock_db_cls):
        """Should return trade events and analytics."""
        mock_db = MagicMock()
        mock_db.get_trade_events.return_value = [{"id": 1, "ticker": "AAPL", "event_type": "entry"}]
        mock_db.get_trade_analytics.return_value = {"win_rate": 0.6, "total_exits": 10}
        mock_db_cls.return_value = mock_db
        mock_get_config.return_value = {"db_path": ":memory:"}

        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/analytics/lifecycle")
            data = resp.get_json()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(len(data["events"]), 1)
        self.assertIn("analytics", data)

    @patch("db.database.OptionsDatabase")
    @patch("api.services.config.get_config")
    def test_forwards_query_params(self, mock_get_config, mock_db_cls):
        """Should forward ticker, event_type, limit params."""
        mock_db = MagicMock()
        mock_db.get_trade_events.return_value = []
        mock_db.get_trade_analytics.return_value = {}
        mock_db_cls.return_value = mock_db
        mock_get_config.return_value = {"db_path": ":memory:"}

        app = _make_app()
        with app.test_client() as client:
            client.get(
                "/api/options/analytics/lifecycle", query_string={"ticker": "AAPL", "event_type": "roll", "limit": "50"}
            )

        mock_db.get_trade_events.assert_called_once_with(
            ticker="AAPL", event_type="roll", limit=50, env="SIMULATE", account_id=""
        )


# ---------------------------------------------------------------------------
# Analytics: outcomes (broker-verified)
# ---------------------------------------------------------------------------


class TestOutcomeAnalytics(unittest.TestCase):
    """GET/POST /api/options/analytics/outcomes*"""

    def setUp(self):
        _RATE_LIMIT_BUCKETS.clear()

    @patch("api.routes.options.get_outcome_service")
    @patch("api.services.config.get_current_identity")
    def test_returns_outcome_summary(self, mock_identity, mock_get_svc):
        """Should return the outcome summary payload from the service."""
        mock_identity.return_value = ("REAL", "opaque-1")
        mock_service = MagicMock()
        mock_service.get_outcome_summary.return_value = {
            "totals": {"sample_size": 1, "coverage_pct": 100.0, "unknown_count": 0},
            "groups": {},
            "outcomes": [],
            "count": 0,
        }
        mock_get_svc.return_value = mock_service

        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/analytics/outcomes")
            data = resp.get_json()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["success"])
        self.assertIn("totals", data)
        mock_service.get_outcome_summary.assert_called_once()
        kwargs = mock_service.get_outcome_summary.call_args.kwargs
        self.assertEqual(kwargs["env"], "REAL")
        self.assertEqual(kwargs["account_id"], "opaque-1")

    @patch("api.routes.options.get_outcome_service")
    @patch("api.services.config.get_current_identity")
    def test_forwards_filters_and_validates_limit(self, mock_identity, mock_get_svc):
        """Should forward drill-down filters and reject non-integer limits."""
        mock_identity.return_value = ("SIMULATE", "")
        mock_service = MagicMock()
        mock_service.get_outcome_summary.return_value = {"totals": {}, "outcomes": [], "count": 0}
        mock_get_svc.return_value = mock_service

        app = _make_app()
        with app.test_client() as client:
            resp = client.get(
                "/api/options/analytics/outcomes",
                query_string={
                    "ticker": "AAPL",
                    "preset": "balanced",
                    "event_tier": "earnings_week",
                    "dte_bucket": "0-7",
                    "limit": "25",
                },
            )
            self.assertEqual(resp.status_code, 200)
            kwargs = mock_service.get_outcome_summary.call_args.kwargs
            self.assertEqual(kwargs["ticker"], "AAPL")
            self.assertEqual(kwargs["snapshot_limit"], 25)

            resp = client.get("/api/options/analytics/outcomes", query_string={"limit": "abc"})
            self.assertEqual(resp.status_code, 400)

    @patch("api.routes.options.get_outcome_service")
    @patch("api.routes.utils.probe_opend_status")
    def test_ingest_gates_on_opend(self, mock_probe, mock_get_svc):
        """POST ingest should refuse without OpenD and pass days clamps."""
        mock_probe.return_value = {"status": "unreachable"}

        app = _make_app()
        with app.test_client() as client:
            resp = client.post("/api/options/analytics/outcomes/ingest")
        self.assertEqual(resp.status_code, 503)

        mock_probe.return_value = {"status": "connected"}
        mock_service = MagicMock()
        mock_service.ingest_broker_evidence.return_value = {
            "ok": True,
            "fills": {"ok": True},
            "cash_flows": {"ok": True, "ingested": 0},
        }
        mock_get_svc.return_value = mock_service
        with app.test_client() as client:
            resp = client.post("/api/options/analytics/outcomes/ingest?days=5000&cash_flow_days=99")
            data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(mock_service.ingest_broker_evidence.call_args.kwargs["days"], 3650)
        self.assertEqual(mock_service.ingest_broker_evidence.call_args.kwargs["cash_flow_days"], 30)

    @patch("api.routes.options.get_outcome_service")
    @patch("api.routes.utils.probe_opend_status")
    def test_ingest_reports_broker_failure(self, mock_probe, mock_get_svc):
        """POST ingest should surface broker failure as 502."""
        mock_probe.return_value = {"status": "connected"}
        mock_service = MagicMock()
        mock_service.ingest_broker_evidence.return_value = {"ok": False, "error": "history deal query failed"}
        mock_get_svc.return_value = mock_service

        app = _make_app()
        with app.test_client() as client:
            resp = client.post("/api/options/analytics/outcomes/ingest")
        self.assertEqual(resp.status_code, 502)


class TestAccountPnlRoute(unittest.TestCase):
    """GET /api/options/analytics/pnl over a real SQLite database (no OpenD)."""

    def setUp(self):
        _RATE_LIMIT_BUCKETS.clear()
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "account_pnl_route.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    @patch("api.services.config.get_current_identity")
    def test_returns_broker_truth_pnl_from_persisted_rows(self, mock_identity):
        """Fills plus the latest snapshot reconcile into per-underlying P&L."""
        mock_identity.return_value = ("REAL", "opaque-pnl")
        self.db.save_fills(
            [
                {
                    "fill_id": "P1",
                    "order_id": "O1",
                    "captured_at": "2026-08-01 14:30:00",
                    "env": "REAL",
                    "account_id": "opaque-pnl",
                    "ticker": "AAA",
                    "security_type": "STK",
                    "side": "BUY",
                    "qty": 100,
                    "price": 50.0,
                    "fees": 1.0,
                },
            ]
        )
        self.assertTrue(
            self.db.save_portfolio_snapshot(
                {
                    "run_id": "run-pnl-1",
                    "captured_at": "2026-08-20T16:00:00",
                    "env": "REAL",
                    "account_id": "opaque-pnl",
                    "net_liquidation": 5500.0,
                    "positions": [
                        {"symbol": "AAA", "security_type": "STK", "qty": 100, "market_price": 55.0, "avg_cost": 50.0}
                    ],
                }
            )
        )

        app = _make_app(database=self.db)
        with app.test_client() as client:
            resp = client.get("/api/options/analytics/pnl")
            data = resp.get_json()

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["as_of"], "2026-08-20T16:00:00")
        self.assertEqual(data["totals"]["net_pnl"], 499.0)
        self.assertEqual(data["totals"]["underlying_count"], 1)
        self.assertEqual(data["underlyings"][0]["ticker"], "AAA")
        self.assertEqual(data["underlyings"][0]["status"], "reconciled")
        self.assertIn("fill_coverage", data)
        self.assertIn("cash_flow_coverage", data)
        self.assertIn("generated_at", data)

    @patch("api.services.config.get_current_identity")
    def test_missing_database_returns_503(self, mock_identity):
        """Without a configured database the route refuses instead of guessing."""
        mock_identity.return_value = ("REAL", "opaque-pnl")
        app = _make_app()
        with app.test_client() as client:
            resp = client.get("/api/options/analytics/pnl")
        self.assertEqual(resp.status_code, 503)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main()
