"""Tests for api/routes/earnings.py — earnings API endpoints."""

import unittest
from unittest.mock import MagicMock, patch


class TestEarningsRoutes(unittest.TestCase):
    def setUp(self):
        from api import create_app

        self.app = create_app({"TESTING": True})
        self.client = self.app.test_client()

    @patch("api.routes.earnings.get_service")
    def test_get_earnings_status(self, mock_get_service):
        mock_service = MagicMock()
        mock_service.get_cache_stats.return_value = {"hits": 3, "misses": 1}
        # Provider block: assert the richer payload is serialized and surfaced.
        mock_service.get_provider_status.return_value = {
            "alpha_vantage": {
                "available": False,
                "status": "missing_key",
                "error": "ALPHA_VANTAGE_API_KEY is not set",
                "daily_allowance": 25,
                "requests_today": 0,
                "last_attempt_at": None,
                "last_success_at": None,
                "cache_entries": 0,
                "cache_age_hours": None,
            },
            "yfinance": {"available": True},
            "cache": {"hits": 3, "misses": 1},
        }
        mock_get_service.return_value = mock_service

        response = self.client.get("/api/earnings/status")
        data = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["status"], "manual")
        self.assertFalse(data["scheduler"]["running"])
        self.assertEqual(data["cache_stats"]["hits"], 3)
        self.assertEqual(data["provider"]["alpha_vantage"]["status"], "missing_key")
        self.assertEqual(data["provider"]["yfinance"]["available"], True)
        mock_get_service.assert_called_once_with("ivearnings")

    @patch("api.routes.utils.enforce_route_rate_limit", return_value=(True, 0))
    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.earnings.get_service")
    def test_refresh_all_earnings(self, mock_get_service, mock_probe, _mock_limit):
        mock_probe.return_value = {"status": "connected"}

        def _service(name):
            if name == "ivearnings":
                service = MagicMock()
                service.batch_update_earnings.return_value = {"successful": 2, "failed": 1}
                return service
            if name == "portfolio":
                portfolio = MagicMock()
                portfolio.get_positions.return_value = [{"symbol": "AAPL"}]
                return portfolio
            if name == "options":
                options = MagicMock()
                options.watchlist_manager.get_effective_watchlist.return_value = ["MSFT"]
                return options
            raise AssertionError(f"unexpected service: {name}")

        mock_get_service.side_effect = _service

        response = self.client.post("/api/earnings/refresh")
        data = response.get_json()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["updated_count"], 2)
        self.assertEqual(data["failed_count"], 1)
        self.assertEqual(data["total_attempted"], 2)

    @patch("api.routes.utils.enforce_route_rate_limit", return_value=(True, 0))
    @patch("api.routes.utils.probe_opend_status")
    def test_refresh_blocks_when_opend_unavailable(self, mock_probe, _mock_limit):
        mock_probe.return_value = {"status": "unavailable", "message": "Not connected"}

        response = self.client.post("/api/earnings/refresh")

        self.assertEqual(response.status_code, 503)

    @patch("api.routes.utils.enforce_route_rate_limit", return_value=(True, 0))
    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.earnings.get_service")
    def test_refresh_reports_position_read_failure(self, mock_get_service, mock_probe, _mock_limit):
        mock_probe.return_value = {"status": "connected"}
        portfolio = MagicMock()
        portfolio.get_positions.return_value = None
        portfolio.last_error = "positions query failed"
        mock_get_service.side_effect = lambda name: portfolio if name == "portfolio" else MagicMock()

        response = self.client.post("/api/earnings/refresh")

        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
