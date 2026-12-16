"""
Tests for api/routes/portfolio.py — portfolio API endpoints.
"""

import json
import sqlite3
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch


class TestPortfolioRoutes(unittest.TestCase):
    """Portfolio route handler tests using Flask test client."""

    def setUp(self):
        from api import create_app

        self.app = create_app()
        self.client = self.app.test_client()
        self.app.config["TESTING"] = True

    def _mock_connection_available(self):
        mock_ps = MagicMock()
        mock_ps._ensure_connection.return_value = MagicMock()
        mock_ps.get_portfolio_summary.return_value = {
            "cash_balance": 50000,
            "account_value": 100000,
            "available_cash": 35000,
        }
        mock_ps.get_positions.return_value = []
        mock_ps.last_error = None
        return mock_ps

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_portfolio_broker_error_is_503(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = MagicMock()
        mock_ps.get_portfolio_summary.return_value = {"error": "OpenD read failed"}
        mock_ps.last_error = None
        mock_get_ps.return_value = mock_ps

        response = self.client.get("/api/portfolio/")

        self.assertEqual(response.status_code, 503)

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_portfolio_real_account_unavailable_hides_raw_error(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = MagicMock()
        mock_ps.get_portfolio_summary.return_value = {
            "error": "requested REAL account 12345678 is unavailable (Nonexisting acc_id)"
        }
        mock_ps.last_error = None
        mock_get_ps.return_value = mock_ps

        response = self.client.get("/api/portfolio/")

        self.assertEqual(response.status_code, 503)
        data = json.loads(response.data)
        self.assertEqual(data["error_code"], "real_account_unavailable")
        self.assertEqual(data["opend_status"]["status"], "real_account_unavailable")
        self.assertEqual(data["opend_status"]["message"], "Configured REAL account is unavailable")
        text = response.get_data(as_text=True)
        self.assertNotIn("12345678", text)
        self.assertNotIn("Nonexisting acc_id", text)

    @patch("api.routes.utils.probe_opend_status")
    def test_get_portfolio_opend_unavailable(self, mock_probe):
        mock_probe.return_value = {"status": "unavailable", "message": "Not connected"}
        response = self.client.get("/api/portfolio/")
        self.assertEqual(response.status_code, 503)
        data = json.loads(response.data)
        self.assertFalse(data["success"])
        self.assertIn("error_code", data)
        self.assertEqual(data["error_code"], "opend_unavailable")
        self.assertIn("opend_status", data)
        self.assertEqual(data["opend_status"]["status"], "unavailable")

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_portfolio_success(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = self._mock_connection_available()
        mock_get_ps.return_value = mock_ps

        response = self.client.get("/api/portfolio/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("cash_balance", data)
        self.assertEqual(data["source_policy"]["mode"], "broker_only")
        self.assertEqual(data["source_policy"]["source_of_truth"], "opend")

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_portfolio_without_trailing_slash_has_no_redirect(self, mock_get_ps, mock_probe):
        """The dashboard fetches /api/portfolio; a 308 to http:// breaks HTTPS."""
        mock_probe.return_value = {"status": "connected"}
        mock_get_ps.return_value = self._mock_connection_available()

        response = self.client.get("/api/portfolio")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_weekly_income_success(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = self._mock_connection_available()
        mock_ps.get_weekly_option_income.return_value = {
            "positions": [],
            "total_income": 0,
            "positions_count": 0,
            "this_friday": "2026-05-15",
            "open_short_positions_count": 3,
            "open_short_contracts_count": 13,
            "open_short_total_income": 2450.0,
            "error": None,
        }
        mock_get_ps.return_value = mock_ps
        response = self.client.get("/api/portfolio/weekly-income")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("open_short_positions_count", data)
        self.assertIn("open_short_contracts_count", data)
        self.assertIn("open_short_total_income", data)

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_weekly_income_error(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = self._mock_connection_available()
        mock_ps.get_weekly_option_income.return_value = {"error": "Something failed"}
        mock_get_ps.return_value = mock_ps
        response = self.client.get("/api/portfolio/weekly-income")
        self.assertEqual(response.status_code, 500)
        data = json.loads(response.data)
        # Default (sanitizing) mode: internal detail stays server-side, the
        # response keeps its documented payload keys.
        self.assertEqual(data["error"], "Internal server error")
        self.assertNotIn("Something failed", response.get_data(as_text=True))
        self.assertEqual(data["positions"], [])
        self.assertEqual(data["total_income"], 0)
        self.assertEqual(data["positions_count"], 0)

    @patch("api.routes.utils.probe_opend_status")
    @patch("api.routes.portfolio.get_portfolio_service")
    def test_get_weekly_income_real_account_unavailable_is_sanitized(self, mock_get_ps, mock_probe):
        mock_probe.return_value = {"status": "connected"}
        mock_ps = self._mock_connection_available()
        mock_ps.get_weekly_option_income.return_value = {
            "error": "requested REAL account 12345678 is unavailable (Nonexisting acc_id)"
        }
        mock_get_ps.return_value = mock_ps

        response = self.client.get("/api/portfolio/weekly-income")

        self.assertEqual(response.status_code, 503)
        data = json.loads(response.data)
        self.assertEqual(data["error_code"], "real_account_unavailable")
        self.assertEqual(data["opend_status"]["status"], "real_account_unavailable")
        self.assertEqual(data["opend_status"]["message"], "Configured REAL account is unavailable")
        self.assertEqual(data["error"], "Internal server error")
        text = response.get_data(as_text=True)
        self.assertNotIn("12345678", text)
        self.assertNotIn("Nonexisting acc_id", text)


class TestPortfolioHistoryRoute(unittest.TestCase):
    """GET /api/portfolio/history — local snapshot store, no OpenD gate."""

    def setUp(self):
        from api import create_app

        self.app = create_app()
        self.client = self.app.test_client()
        self.app.config["TESTING"] = True

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_history_survives_baseline_write_failure(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_portfolio_history.return_value = [
            {
                "run_id": "r1",
                "captured_at": "2026-08-20T15:00:00+00:00",
                "env": "SIMULATE",
                "account_id": "h1",
                "net_liquidation": 1000.0,
                "cash_available": 400.0,
                "cash_reserved_for_csp": 600.0,
                "cash_available_for_csp": 400.0,
                "broker_buying_power": 1000.0,
                "positions": [],
            }
        ]
        mock_db.set_setting.side_effect = sqlite3.OperationalError("database is locked")
        self.app.config["database"] = mock_db

        response = self.client.get("/api/portfolio/history")

        self.assertEqual(response.status_code, 200)

    def test_history_database_unavailable(self):
        self.app.config["database"] = None
        response = self.client.get("/api/portfolio/history")
        self.assertEqual(response.status_code, 503)

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_history_reads_with_persisted_identity_when_account_is_unconfigured(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_portfolio_identity.return_value = "abcdef123456"
        mock_db.get_portfolio_history.return_value = []
        self.app.config["database"] = mock_db

        response = self.client.get("/api/portfolio/history")

        self.assertEqual(response.status_code, 200)
        chunk = [dict(c.kwargs) for c in mock_db.get_portfolio_history.call_args_list]
        self.assertIn("abcdef123456", {row["account_id"] for row in chunk})

    def test_growth_baseline_setting_key_is_identity_scoped_and_opaque(self):
        from api.routes.portfolio import _growth_baseline_key

        first = _growth_baseline_key("REAL", "account-secret-id")
        self.assertNotIn("account-secret-id", first)
        self.assertNotEqual(first, _growth_baseline_key("SIMULATE", "account-secret-id"))
        self.assertNotEqual(first, _growth_baseline_key("REAL", "other-account"))

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_history_success_and_source_policy(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_portfolio_history.return_value = [
            {
                "run_id": "r1",
                "captured_at": "2026-08-20T15:00:00+00:00",
                "env": "SIMULATE",
                "account_id": "h1",
                "net_liquidation": 1000.0,
                "cash_available": 400.0,
                "cash_reserved_for_csp": 600.0,
                "cash_available_for_csp": 400.0,
                "broker_buying_power": 1000.0,
                "positions": [],
            },
            {
                "run_id": "r2",
                "captured_at": "2026-08-21T15:00:00+00:00",
                "env": "SIMULATE",
                "account_id": "h1",
                "net_liquidation": 1100.0,
                "cash_available": 440.0,
                "cash_reserved_for_csp": 660.0,
                "cash_available_for_csp": 440.0,
                "broker_buying_power": 1100.0,
                "positions": [],
            },
        ]
        self.app.config["database"] = mock_db

        response = self.client.get("/api/portfolio/history?limit=10")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["series"]), 2)
        self.assertEqual(data["series"][0]["net_liquidation"], 1000.0)  # oldest first
        self.assertEqual(data["source_policy"]["mode"], "broker_only")
        # Chart series uses the limited history; pace uses the full unbounded
        # history so the durable baseline never shifts with the chart limit (C07).
        self.assertEqual(mock_db.get_portfolio_history.call_count, 2)
        chunk = [dict(c.kwargs) for c in mock_db.get_portfolio_history.call_args_list]
        self.assertIn({"limit": 10, "env": "SIMULATE", "account_id": ""}, chunk)
        self.assertIn({"unbounded": True, "env": "SIMULATE", "account_id": ""}, chunk)
        mock_db.set_setting.assert_called()
        baseline_call = next(
            call for call in mock_db.set_setting.call_args_list if str(call.args[0]).startswith("growth_baseline:")
        )
        self.assertIn('"net_liquidation":1000.0', baseline_call.args[1])

    def test_history_invalid_limit(self):
        mock_db = MagicMock()
        self.app.config["database"] = mock_db
        response = self.client.get("/api/portfolio/history?limit=abc")
        self.assertEqual(response.status_code, 400)

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_pace_goal_pinned_across_chart_limits(self, mock_get_config):
        """C07: the growth goal (baseline/target) must not move with the chart
        ``limit``. The chart series truncates, but pace is derived from the full
        unbounded history, so a small limit still reports the true baseline."""
        # 5 snapshots; only the first (oldest) is the true baseline.
        snaps = [
            {
                "run_id": f"r{i}",
                "captured_at": f"2026-07-2{i}T15:00:00+00:00",
                "env": "SIMULATE",
                "account_id": "h1",
                "net_liquidation": 1000.0 + 100 * i,
                "cash_available": 0.0,
                "cash_reserved_for_csp": 0.0,
                "cash_available_for_csp": 0.0,
                "broker_buying_power": 0.0,
                "positions": [],
            }
            for i in range(5)
        ]
        mock_db = MagicMock()

        # Limited call returns only the last ``limit`` snapshots (oldest-first slice).
        def fake_history(**kwargs):
            if kwargs.get("unbounded"):
                return snaps
            lim = kwargs.get("limit", 180)
            return snaps[-lim:]

        mock_db.get_portfolio_history.side_effect = fake_history
        self.app.config["database"] = mock_db

        small = json.loads(self.client.get("/api/portfolio/history?limit=2").data)
        large = json.loads(self.client.get("/api/portfolio/history?limit=100").data)
        self.assertEqual(small["count"], 2)
        self.assertEqual(large["count"], 5)
        self.assertEqual(
            small["pace"],
            large["pace"],
            "C07: pace/baseline must be independent of the chart limit",
        )
        self.assertEqual(small["pace"]["baseline_nav"], 1000.0)
        self.assertEqual(small["pace"]["target_nav"], 5000.0)

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_deposit_is_not_reported_as_investment_growth(self, mock_get_config):
        """C13: a deposit raises NAV but must not read as performance."""
        mock_db = MagicMock()
        mock_db.get_portfolio_history.return_value = [
            {
                "run_id": "r1",
                "captured_at": "2026-01-01T15:00:00+00:00",
                "net_liquidation": 10_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
            {
                "run_id": "r2",
                "captured_at": "2026-01-03T15:00:00+00:00",
                "net_liquidation": 50_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
        ]
        mock_db.get_cash_flows.return_value = [
            {
                "flow_type": "Deposit",
                "clearing_date": "2026-01-03",
                "amount": 40_000.0,
                "currency": "USD",
                "remark": "",
            },
        ]
        mock_db.get_cash_flow_coverage.return_value = {"earliest": "2025-12-01", "latest": "2026-12-31"}
        self.app.config["database"] = mock_db

        payload = json.loads(self.client.get("/api/portfolio/history").data)
        investment = payload["investment"]
        self.assertEqual(investment["status"], "measured")
        self.assertAlmostEqual(investment["investment_multiple"], 1.0, places=6)
        self.assertEqual(investment["contributed"]["net"], 40_000.0)
        # The account-size milestone may be reached; performance is not.
        self.assertTrue(payload["pace"]["reached"])
        self.assertTrue(payload["goal"]["investment_measured"])

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_retired_pace_fields_are_not_reported(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_portfolio_history.return_value = [
            {
                "run_id": "r1",
                "captured_at": "2026-01-01T15:00:00+00:00",
                "net_liquidation": 10_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
            {
                "run_id": "r2",
                "captured_at": "2026-06-01T15:00:00+00:00",
                "net_liquidation": 20_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
        ]
        self.app.config["database"] = mock_db

        pace = json.loads(self.client.get("/api/portfolio/history").data)["pace"]
        for retired in ("annualized_pace", "eta_days", "required_premium_per_day", "on_track"):
            self.assertIsNone(pace[retired], retired)
        self.assertEqual(pace["measure"], "unadjusted_nav_change")

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_missing_cash_flow_evidence_makes_investment_unknown(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_portfolio_history.return_value = [
            {
                "run_id": "r1",
                "captured_at": "2026-01-01T15:00:00+00:00",
                "net_liquidation": 10_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
            {
                "run_id": "r2",
                "captured_at": "2026-01-03T15:00:00+00:00",
                "net_liquidation": 50_000.0,
                "cash_available": 0,
                "cash_reserved_for_csp": 0,
                "cash_available_for_csp": 0,
            },
        ]
        # The default MagicMock get_cash_flows return is not a list -> no evidence.
        self.app.config["database"] = mock_db

        payload = json.loads(self.client.get("/api/portfolio/history").data)
        self.assertEqual(payload["investment"]["status"], "unknown")
        self.assertIsNone(payload["investment"]["investment_multiple"])
        self.assertIn("cash_flow_coverage_incomplete", payload["investment"]["gaps"])
        self.assertFalse(payload["goal"]["investment_measured"])

    @patch("api.services.config.get_config", return_value={"portfolio_env": "SIMULATE", "account_id": ""})
    def test_nonpositive_nav_is_excluded_from_equity_curve(self, mock_get_config):
        mock_db = MagicMock()
        mock_db.get_setting.return_value = '{"net_liquidation": 1000, "captured_at": "2026-01-01T00:00:00"}'
        samples = [
            {
                "run_id": "bad",
                "captured_at": "2026-08-19T15:00:00+00:00",
                "net_liquidation": 0,
                "cash_available": 0,
                "cash_available_for_csp": 0,
                "cash_reserved_for_csp": 0,
            },
            {
                "run_id": "good",
                "captured_at": "2026-08-20T15:00:00+00:00",
                "net_liquidation": 1200,
                "cash_available": 0,
                "cash_available_for_csp": 0,
                "cash_reserved_for_csp": 0,
            },
        ]
        mock_db.get_portfolio_history.return_value = samples
        self.app.config["database"] = mock_db
        payload = json.loads(self.client.get("/api/portfolio/history").data)
        self.assertEqual(payload["count"], 1)
        self.assertEqual([item["run_id"] for item in payload["series"]], ["good"])


class TestScorePositionExitInputs(unittest.TestCase):
    """C02 — adapter-level proof that entry credit and earnings reach exit rules.

    These exercise api.services.portfolio_scoring.score_position directly so we
    can assert the produced exit verdict reacts to inputs that the old adapter
    dropped (avg_cost and earnings_info).
    """

    def _pos(self, **overrides):
        base = {
            "symbol": "AAPL231215P90",
            "option_type": "P",
            "strike": 90.0,
            "expiration": (datetime.now() + timedelta(days=30)).strftime("%Y%m%d"),
            "position": -1,
            "bid": 0.30,
            "ask": 0.40,
            "avg_cost": 2.00,
            "delta": -0.10,
            "theta": -0.01,
            "implied_volatility": 0.25,
        }
        base.update(overrides)
        return base

    def _score(self, pos, earnings_info=None, fresh_candidates=None):
        from api.services.portfolio_scoring import score_position

        conn = MagicMock()
        conn.get_stock_price.return_value = 100.0
        iv = MagicMock()
        iv.record_iv_data.return_value = None
        iv.get_iv_environment_score.return_value = (0.0, 50.0, "normal")
        iv.get_earnings_score_impact.return_value = (0.0, 0)
        iv.get_earnings_info.return_value = earnings_info or {}
        portfolio_context = {
            "positions": {},
            "cash_balance": 50000,
            "account_value": 100000,
            "short_puts": {"AAPL": 1},
            "short_calls": {},
        }
        return score_position(pos, conn, portfolio_context, iv, fresh_candidates=fresh_candidates)

    def test_moomoo_last_is_used_when_bid_ask_are_missing(self):
        pos = self._pos(bid=0, ask=0, last=2.0, market_price=1.0, avg_cost=0)
        decision = self._score(pos)
        self.assertEqual(decision.mid_price, 2.0)

    def test_missing_moomoo_delta_is_reported_as_unavailable(self):
        pos = self._pos(delta=None, avg_cost=0)
        decision = self._score(pos)
        self.assertEqual(decision.delta, 0)
        self.assertTrue(any("delta unavailable" in warning.lower() for warning in decision.warnings))

    def test_roll_verdict_names_fresh_same_side_candidate(self):
        from datetime import datetime, timedelta

        held_expiry = datetime.now() + timedelta(days=18)
        pos = self._pos(expiration=held_expiry.strftime("%Y%m%d"), avg_cost=0)
        target = {
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 92.0,
            "expiration": (held_expiry + timedelta(days=30)).strftime("%Y%m%d"),
            "dte": 48,
            "bid": 1.50,
            "ask": 1.60,
            "copy_eligible": True,
            "capital_velocity_per_day": 0.001,
            "quote_fetched_at_utc": datetime.now().astimezone().isoformat(),
        }
        decision = self._score(pos, fresh_candidates=[target])
        self.assertEqual(decision.exit_verdict, "ROLL")
        self.assertEqual(decision.roll_target["strike"], 92.0)
        self.assertTrue(any("AAPL PUT 92" in reason for reason in decision.exit_reasons))

    def test_stale_roll_candidate_is_not_selected(self):
        from datetime import datetime, timedelta

        held_expiry = datetime.now() + timedelta(days=18)
        pos = self._pos(expiration=held_expiry.strftime("%Y%m%d"), avg_cost=0)
        stale = {
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 92.0,
            "expiration": (held_expiry + timedelta(days=30)).strftime("%Y%m%d"),
            "copy_eligible": True,
            "capital_velocity_per_day": 0.001,
            "quote_fetched_at_utc": (datetime.now().astimezone() - timedelta(minutes=10)).isoformat(),
        }
        decision = self._score(pos, fresh_candidates=[stale])
        self.assertEqual(decision.exit_verdict, "HOLD")
        self.assertIsNone(decision.roll_target)

    def test_malformed_roll_candidate_is_ignored(self):
        from datetime import datetime, timedelta

        held_expiry = datetime.now() + timedelta(days=18)
        pos = self._pos(expiration=held_expiry.strftime("%Y%m%d"), avg_cost=0)
        malformed = {
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": "not-a-strike",
            "expiration": (held_expiry + timedelta(days=30)).strftime("%Y%m%d"),
            "copy_eligible": True,
            "capital_velocity_per_day": "NaN",
            "quote_fetched_at_utc": datetime.now().astimezone().isoformat(),
        }
        decision = self._score(pos, fresh_candidates=[malformed])
        self.assertEqual(decision.exit_verdict, "HOLD")
        self.assertIsNone(decision.roll_target)

    def _gate_roll_target(self, **overrides):
        from datetime import datetime, timedelta

        held_expiry = datetime.now() + timedelta(days=18)
        target = {
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 92.0,
            "expiration": (held_expiry + timedelta(days=30)).strftime("%Y%m%d"),
            "dte": 48,
            "bid": 1.50,
            "ask": 1.60,
            "copy_eligible": True,
            "capital_velocity_per_day": 0.001,
            "quote_fetched_at_utc": datetime.now().astimezone().isoformat(),
        }
        target.update(overrides)
        return target, held_expiry

    def test_held_short_put_may_roll_into_risk_gated_target(self):
        # The effective snapshot marks every non-copyable pick review_only before
        # it checks session or coverage; that label must not hide a gated roll.
        target, held_expiry = self._gate_roll_target(
            copy_eligible=False,
            risk_gate="earnings_before_expiry",
            warnings=["Research-only: gated"],
            eligibility={"mode": "review_only", "reasons": ["candidate is not copy eligible"]},
        )
        pos = self._pos(expiration=held_expiry.strftime("%Y%m%d"), avg_cost=0)
        decision = self._score(pos, fresh_candidates=[target])
        self.assertEqual(decision.exit_verdict, "ROLL")
        self.assertEqual(decision.roll_target["strike"], 92.0)

    def test_ungated_copy_ineligible_target_is_still_not_a_roll_target(self):
        target, held_expiry = self._gate_roll_target(copy_eligible=False)
        pos = self._pos(expiration=held_expiry.strftime("%Y%m%d"), avg_cost=0)
        decision = self._score(pos, fresh_candidates=[target])
        self.assertIsNone(decision.roll_target)

    def test_entry_credit_reaches_profit_take_rule(self):
        # Short PUT sold for $2.00 credit; mark now ~$0.35 -> ~82% captured.
        decision = self._score(self._pos())
        self.assertIsNotNone(decision)
        self.assertEqual(decision.exit_verdict, "TAKE_PROFIT")
        self.assertTrue(any("credit captured" in r for r in decision.exit_reasons))

    def test_entry_credit_unknown_does_not_take_profit(self):
        # Without avg_cost the profit-take rule cannot fire -> fall through to HOLD.
        decision = self._score(self._pos(avg_cost=0))
        self.assertIsNotNone(decision)
        self.assertNotEqual(decision.exit_verdict, "TAKE_PROFIT")
        self.assertEqual(decision.exit_verdict, "HOLD")

    def test_earnings_info_reaches_exit_rules(self):
        # Strike 97 -> only 3% OTM, with earnings 3 days out and 30 DTE.
        pos = self._pos(strike=97.0, avg_cost=0)
        decision = self._score(pos, earnings_info={"days_to_earnings": 3})
        self.assertIsNotNone(decision)
        self.assertEqual(decision.exit_verdict, "CLOSE")
        self.assertTrue(any("Earnings in 3d" in r for r in decision.exit_reasons))

    def test_missing_earnings_info_falls_through_to_hold(self):
        # Same 3% OTM position but no earnings signal -> earnings rule cannot fire.
        pos = self._pos(strike=97.0, avg_cost=0)
        decision = self._score(pos, earnings_info={})
        self.assertIsNotNone(decision)
        self.assertEqual(decision.exit_verdict, "HOLD")

    def test_dte_uses_us_market_clock_not_host_date(self):
        # C13: position DTE must be computed from the US market clock. Here the
        # mocked US market date is 2026-06-01 while the host could be a day ahead;
        # the DTE must be measured against the US date, not datetime.now().date().
        from datetime import date
        from unittest.mock import patch

        us_market_date = date(2026, 6, 1)
        pos = self._pos(
            expiration="20260701",  # 30 days after the US market date above
            avg_cost=0,
            strike=97.0,
        )
        with patch(
            "api.services.portfolio_scoring.market_now",
            return_value=datetime(us_market_date.year, us_market_date.month, us_market_date.day, 12, 0, 0),
        ):
            decision = self._score(pos, earnings_info={})
        self.assertIsNotNone(decision)
        self.assertEqual(decision.dte, 30)

    def test_iv_history_is_keyed_by_underlying_not_contract_code(self):
        # G1: IV samples accumulate per underlying. Recording or reading under the
        # option contract code never builds a series, so IV rank stays unavailable.
        from api.services.portfolio_scoring import score_position

        pos = self._pos(avg_cost=0)
        conn = MagicMock()
        conn.get_stock_price.return_value = 100.0
        iv = MagicMock()
        iv.get_iv_environment_score.return_value = (0.0, 50.0, "normal")
        iv.get_earnings_score_impact.return_value = (0.0, 0)
        portfolio_context = {"positions": {}, "cash_balance": 50000, "account_value": 100000}

        score_position(pos, conn, portfolio_context, iv)

        self.assertEqual(iv.record_iv_data.call_args.args[0], "AAPL")
        self.assertEqual(iv.get_iv_environment_score.call_args.args[0], "AAPL")


if __name__ == "__main__":
    unittest.main()
