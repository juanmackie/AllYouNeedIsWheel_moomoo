"""
Tests for api/services/portfolio_context.py - PortfolioContext class
"""

import unittest
from unittest.mock import MagicMock, Mock


class TestPortfolioContextInit(unittest.TestCase):
    """Test PortfolioContext initialization"""

    def test_init_with_providers(self):
        from api.services.portfolio_context import PortfolioContext

        portfolio_provider = Mock()
        portfolio_provider.portfolio_service = Mock()
        config_provider = Mock()
        config_provider.config = {"db_path": ":memory:"}

        ctx = PortfolioContext(
            portfolio_service_provider=portfolio_provider,
            config_provider=config_provider,
        )
        self.assertIs(ctx._portfolio_service_provider, portfolio_provider)
        self.assertEqual(ctx.config, {"db_path": ":memory:"})

    def test_init_without_config_provider(self):
        from api.services.portfolio_context import PortfolioContext

        portfolio_provider = Mock()
        ctx = PortfolioContext(portfolio_service_provider=portfolio_provider)
        self.assertEqual(ctx.config, {})


class TestPortfolioContextBuild(unittest.TestCase):
    """Test get_portfolio_context"""

    def setUp(self):
        from api.services.portfolio_context import PortfolioContext

        self.portfolio_provider = Mock()
        self.portfolio_service = Mock()
        self.portfolio_provider.portfolio_service = self.portfolio_service
        self.ctx = PortfolioContext(portfolio_service_provider=self.portfolio_provider)

    def test_default_context_when_service_returns_none(self):
        self.portfolio_service.get_portfolio_summary.return_value = None
        self.portfolio_service.get_positions.return_value = None

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["cash_balance"], 0.0)
        self.assertEqual(context["account_value"], 0.0)
        self.assertEqual(context["positions"], {})

    def test_net_broker_cash_is_not_reduced_twice_live_and_cached(self):
        summary = {
            "available_cash": 1075.66,
            "available_cash_source": "us_avl_withdrawal_cash",
            "cash_balance": 17075.66,
        }
        put = {
            "symbol": "US.TEST261016P80000",
            "position": -2,
            "strike": 80,
            "option_type": "PUT",
            "security_type": "OPT",
        }
        self.portfolio_service.get_portfolio_summary.return_value = summary
        self.portfolio_service.get_positions.side_effect = lambda kind: [put] if kind == "OPT" else []
        live = self.ctx.get_portfolio_context()
        cached = self.ctx._build_context_from_cached_portfolio(dict(summary, positions={put["symbol"]: put}))
        for context in (live, cached):
            self.assertEqual(context["cash_reserved_for_csp"], 16000)
            self.assertEqual(context["cash_available_for_csp"], 1075.66)
        summary.update(available_cash=17075.66, available_cash_source="us_cash")
        self.assertAlmostEqual(self.ctx.get_portfolio_context()["cash_available_for_csp"], 1075.66)

    def test_populates_cash_and_account_value(self):
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 5000.0,
            "account_value": 100000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["cash_balance"], 5000.0)
        self.assertEqual(context["account_value"], 100000.0)

    def test_aggregates_short_calls_and_puts(self):
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 10000.0,
            "account_value": 50000.0,
        }
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "STK": [{"symbol": "US.AAPL", "position": 100}],
            "OPT": [
                {"symbol": "US.AAPL240315C00200000", "position": -5, "option_type": "CALL"},
                {"symbol": "US.AAPL240315P00150000", "position": -3, "option_type": "PUT"},
            ],
        }.get(t, [])

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["short_calls"]["AAPL240315C00200000"], 5)
        self.assertEqual(context["short_puts"]["AAPL240315P00150000"], 3)

    def test_underlying_capital_exposure_counts_stock_value_and_short_put_collateral(self):
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "account_value": 100000.0,
        }
        self.portfolio_service.get_positions.side_effect = [
            [{"symbol": "US.AAPL", "position": 100, "market_value": 12000.0}],
            [
                {
                    "symbol": "US.AAPL240315P00150000",
                    "position": -2,
                    "option_type": "PUT",
                    "strike": 150.0,
                }
            ],
        ]

        context = self.ctx.get_portfolio_context()

        self.assertEqual(context["underlying_capital_exposure"]["AAPL"], 42000.0)

    def test_ignores_long_positions(self):
        self.portfolio_service.get_portfolio_summary.return_value = {"cash_balance": 10000.0, "account_value": 50000.0}
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "OPT": [
                {"symbol": "US.AAPL240315C00200000", "position": 5, "option_type": "CALL"},
            ]
        }.get(t, [])

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["short_calls"], {})

    def test_cached_context_uses_snapshot_without_refresh(self):
        self.portfolio_service.peek_cached_portfolio.return_value = {
            "available_cash": 5000.0,
            "account_value": 100000.0,
            "excess_liquidity": 6000.0,
            "positions": {
                "US.AAPL": {
                    "shares": 100,
                    "security_type": "STK",
                    "avg_cost": 150.0,
                    "market_price": 120.0,
                },
                "US.AAPL240315P00150000": {
                    "shares": -2,
                    "security_type": "OPT",
                    "option_type": "PUT",
                    "strike": 150.0,
                    "avg_cost": 3.0,
                },
            },
        }

        context = self.ctx.get_portfolio_context(refresh=False)

        self.portfolio_service.get_portfolio_summary.assert_not_called()
        self.portfolio_service.get_positions.assert_not_called()
        self.portfolio_service.peek_cached_portfolio.assert_called_once()
        self.assertEqual(context["cash_balance"], 5000.0)
        self.assertEqual(context["account_value"], 100000.0)
        self.assertEqual(context["broker_buying_power"], 6000.0)
        self.assertEqual(context["short_puts"]["AAPL240315P00150000"], 2)
        self.assertEqual(context["cash_reserved_for_csp"], 30000.0)
        self.assertEqual(context["cash_available_for_csp"], 0.0)
        self.assertEqual(context["underlying_capital_exposure"]["AAPL"], 42000.0)

    def test_failed_summary_flags_portfolio_error(self):
        self.portfolio_service.get_portfolio_summary.return_value = {"error": "Failed to load portfolio"}
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()

        self.assertEqual(context["account_value"], 0.0)
        self.assertTrue(context.get("portfolio_error"))
        self.assertIn("Failed to load portfolio", context["portfolio_error"])

    def test_missing_positions_flags_portfolio_error(self):
        self.portfolio_service.get_portfolio_summary.return_value = {"available_cash": 5000.0}
        self.portfolio_service.get_positions.return_value = None

        context = self.ctx.get_portfolio_context()

        self.assertTrue(context.get("portfolio_error"))

    def test_read_exception_flags_portfolio_error_without_raising(self):
        self.portfolio_service.get_portfolio_summary.side_effect = RuntimeError("OpenD disconnected")

        context = self.ctx.get_portfolio_context()

        self.assertIn("OpenD disconnected", context["portfolio_error"])
        self.assertEqual(context["positions"], {})

    def test_successful_read_has_no_portfolio_error(self):
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 5000.0,
            "account_value": 100000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()

        self.assertNotIn("portfolio_error", context)
        self.assertEqual(context["account_value"], 100000.0)


class TestPortfolioContextHelpers(unittest.TestCase):
    """Test helper methods"""

    def setUp(self):
        from api.services.portfolio_context import PortfolioContext

        self.provider = Mock()
        self.provider.portfolio_service = Mock()
        self.ctx = PortfolioContext(portfolio_service_provider=self.provider)

    def test_get_position_snapshot_found(self):
        context = {"positions": {"AAPL": {"shares": 10, "avg_cost": 150}}}
        result = self.ctx._get_position_snapshot(context, "AAPL")
        self.assertEqual(result["shares"], 10)

    def test_get_position_snapshot_not_found(self):
        context = {"positions": {}}
        result = self.ctx._get_position_snapshot(context, "AAPL")
        self.assertEqual(result, {})

    def test_get_fallback_stock_price_from_market_price(self):
        context = {"positions": {"AAPL": {"market_price": 155.5, "avg_cost": 150}}}
        result = self.ctx._get_fallback_stock_price(context, "AAPL")
        self.assertEqual(result, 155.5)

    def test_get_fallback_stock_price_from_avg_cost(self):
        context = {"positions": {"AAPL": {"market_price": 0, "avg_cost": 150.0}}}
        result = self.ctx._get_fallback_stock_price(context, "AAPL")
        self.assertEqual(result, 150.0)

    def test_calculate_cash_reserved_no_short_puts(self):
        context = {"short_puts": {}}
        result = self.ctx._calculate_cash_reserved(context)
        self.assertEqual(result, 0.0)

    def test_calculate_cash_reserved_with_short_puts(self):
        context = {"short_puts": {"dummy": 1}}
        self.provider.portfolio_service.get_positions.return_value = [
            {"symbol": "US.AAPL240315P00150000", "position": -2, "option_type": "PUT", "strike": 150}
        ]
        result = self.ctx._calculate_cash_reserved(context)
        self.assertEqual(result, 30000.0)

    def test_calculate_cash_reserved_service_error_returns_zero(self):
        context = {"short_puts": {"dummy": 1}}
        self.provider.portfolio_service.get_positions.side_effect = Exception("Service unavailable")
        result = self.ctx._calculate_cash_reserved(context)
        self.assertEqual(result, 0.0)


class TestPortfolioContextCSPFields(unittest.TestCase):
    """Test CSP-specific fields in portfolio context."""

    def setUp(self):
        from api.services.portfolio_context import PortfolioContext

        self.provider = MagicMock()
        self.portfolio_service = MagicMock()
        self.provider.portfolio_service = self.portfolio_service
        self.ctx = PortfolioContext(portfolio_service_provider=self.provider)

    def test_cash_available_for_csp_present(self):
        """Context should include cash_available_for_csp and cash_reserved_for_csp."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "account_value": 100000.0,
            "excess_liquidity": 55000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertIn("cash_available_for_csp", context)
        self.assertIn("cash_reserved_for_csp", context)
        self.assertIn("available_cash", context)

    def test_csp_cash_reduced_by_open_short_puts(self):
        """CSP cash is broker capacity minus collateral already tied up by open short puts."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "account_value": 100000.0,
            "excess_liquidity": 50000.0,
        }
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "STK": [],
            "OPT": [
                {"symbol": "US.AAPL240315P00150000", "position": -2, "option_type": "PUT", "strike": 150.0},
            ],
        }.get(t, [])

        context = self.ctx.get_portfolio_context()
        # 2 short puts * 150 strike * 100 = 30000 open collateral
        self.assertEqual(context["cash_reserved_for_csp"], 30000.0)
        self.assertEqual(context["open_short_put_collateral"], 30000.0)
        self.assertEqual(context["broker_buying_power"], 50000.0)
        self.assertEqual(context["cash_available_for_csp"], 20000.0)

    def test_csp_cash_uses_true_cash_not_margin_buying_power(self):
        """CSP cash is TRUE available cash minus open short-put collateral (never margin)."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 0.0,
            "account_value": 100000.0,
            "buying_power": 60000.0,
        }
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "STK": [],
            "OPT": [
                {"symbol": "US.AAPL240315P00150000", "position": -2, "option_type": "PUT", "strike": 150.0},
            ],
        }.get(t, [])

        context = self.ctx.get_portfolio_context()

        # Margin buying power is display-only; with zero true cash CSP cash is 0.
        self.assertEqual(context["available_cash"], 0.0)
        self.assertEqual(context["broker_buying_power"], 60000.0)
        self.assertEqual(context["cash_available_for_csp"], 0.0)
        self.assertEqual(
            context["_cash_diagnostics"]["cash_available_for_csp_source"],
            "available_cash_minus_open_short_put_collateral",
        )

    def test_csp_cash_subtracts_reserved_collateral_from_true_cash(self):
        """CSP cash is true available cash minus reserved short-put collateral."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 57360.19,
            "account_value": 100000.0,
            "buying_power": 1209.66,
            "buying_power_source": "usd_net_cash_power",
        }
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "STK": [],
            "OPT": [
                {"symbol": "US.ORCL240315P00150000", "position": -3, "option_type": "PUT", "strike": 150.0},
            ],
        }.get(t, [])

        context = self.ctx.get_portfolio_context()

        self.assertEqual(context["broker_buying_power"], 1209.66)
        self.assertEqual(context["broker_buying_power_source"], "usd_net_cash_power")
        self.assertEqual(context["open_short_put_collateral"], 45000.0)
        # True cash (57360.19) minus reserved (45000) = 12360.19.
        self.assertAlmostEqual(context["cash_available_for_csp"], 12360.19, places=2)
        self.assertEqual(
            context["_cash_diagnostics"]["cash_available_for_csp_source"],
            "available_cash_minus_open_short_put_collateral",
        )

    def test_csp_cash_with_no_short_puts(self):
        """cash_available_for_csp uses true available cash when no collateral reserved."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "account_value": 100000.0,
            "excess_liquidity": 60000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["broker_buying_power"], 60000.0)
        self.assertEqual(context["cash_available_for_csp"], 50000.0)
        self.assertIsNotNone(context["cash_reserved_for_csp"])
        self.assertEqual(context["cash_reserved_for_csp"], 0.0)

    def test_available_cash_uses_true_cash_not_excess_liquidity(self):
        """available_cash should use cash-like fields, not excess liquidity."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 30000.0,
            "account_value": 100000.0,
            "excess_liquidity": 60000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 30000.0)
        self.assertEqual(context["broker_buying_power"], 60000.0)

    def test_cash_fallback_prefers_available_cash(self):
        """available_cash is the first field checked — should win when positive."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "cash_balance": 30000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 50000.0)

    def test_cash_fallback_second_field_cash_balance(self):
        """When available_cash is missing, cash_balance should be used."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "cash_balance": 40000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 40000.0)

    def test_cash_fallback_third_field_cash_available(self):
        """When first two fields are missing, cash_available should be used."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "cash_available": 35000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 35000.0)

    def test_cash_fallback_buying_power_is_display_only_not_csp_cash(self):
        """buying_power is broker capacity (display-only) and must not fund CSP cash."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "buying_power": 25000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 0.0)
        self.assertEqual(context["broker_buying_power"], 25000.0)
        self.assertEqual(context["cash_available_for_csp"], 0.0)

    def test_cash_fallback_excess_liquidity_is_display_only_not_csp_cash(self):
        """excess_liquidity is broker capacity (display-only) and must not fund CSP cash."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "excess_liquidity": 20000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 0.0)
        self.assertEqual(context["broker_buying_power"], 20000.0)
        self.assertEqual(context["cash_available_for_csp"], 0.0)

    def test_cash_fallback_skips_zero_values(self):
        """Should skip zero values and try the next field."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 0.0,
            "cash_balance": 0.0,
            "cash_available": 15000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 15000.0)

    def test_cash_fallback_keeps_excess_liquidity_separate(self):
        """available_cash should not be maxed with excess_liquidity."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 30000.0,
            "excess_liquidity": 60000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertEqual(context["available_cash"], 30000.0)
        self.assertEqual(context["broker_buying_power"], 60000.0)

    def test_cash_diagnostics_in_context(self):
        """_cash_diagnostics should be present with broker_buying_power."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "cash_balance": 45000.0,
            "excess_liquidity": 55000.0,
        }
        self.portfolio_service.get_positions.return_value = []

        context = self.ctx.get_portfolio_context()
        self.assertIn("_cash_diagnostics", context)
        diag = context["_cash_diagnostics"]
        self.assertIn("raw_summary_fields", diag)
        self.assertEqual(diag["raw_summary_fields"]["available_cash"], 50000.0)
        self.assertEqual(diag["raw_summary_fields"]["cash_balance"], 45000.0)
        self.assertEqual(diag["available_cash"], 50000.0)
        self.assertEqual(diag["broker_buying_power"], 55000.0)
        self.assertEqual(diag["available_cash_source"], "available_cash")
        self.assertEqual(diag["broker_buying_power_source"], "excess_liquidity")
        self.assertEqual(diag["excess_liquidity"], 55000.0)

    def test_stock_positions_use_one_bare_canonical_key(self):
        """Stock positions have one canonical key instead of prefixed aliases."""
        self.portfolio_service.get_portfolio_summary.return_value = {
            "available_cash": 50000.0,
            "account_value": 100000.0,
            "excess_liquidity": 50000.0,
        }
        self.portfolio_service.get_positions.side_effect = lambda t=None: {
            "STK": [
                {"symbol": "US.UBER", "position": 100, "avg_cost": 70.0},
            ],
            "OPT": [],
        }.get(t, [])

        context = self.ctx.get_portfolio_context()

        self.assertEqual(set(context["positions"]), {"UBER"})
        self.assertEqual(context["positions"]["UBER"]["position"], 100)

    def test_cached_stock_aliases_collapse_to_one_canonical_key(self):
        position = {"security_type": "STK", "position": 100, "avg_cost": 70.0, "market_price": 75.0}
        cached = {
            "available_cash": 10000.0,
            "account_value": 20000.0,
            "positions": {"US.UBER": position, "UBER": position},
        }

        context = self.ctx._build_context_from_cached_portfolio(cached)

        self.assertEqual(set(context["positions"]), {"UBER"})
        self.assertEqual(context["positions"]["UBER"]["position"], 100)
        self.assertEqual(context["underlying_capital_exposure"]["UBER"], 7500.0)


class _ConfigObject:
    """Stands in for config.Config: exposes get(), not a dict."""

    def __init__(self, values):
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key, default)


class TestCampaignIdentityFromConfigObject(unittest.TestCase):
    def test_campaigns_are_read_with_opaque_identity_from_config_object(self):
        from api.services.portfolio_context import PortfolioContext
        from core.wheel_runner import opaque_account_id

        config_provider = Mock()
        config_provider.config = _ConfigObject({"account_id": "ACC-1", "portfolio_env": "real"})
        portfolio_provider = Mock()
        portfolio_provider.db = Mock()
        ctx = PortfolioContext(
            portfolio_service_provider=portfolio_provider,
            config_provider=config_provider,
        )
        campaign_service = Mock()
        campaign_service.get_campaigns.return_value = []
        ctx._campaign_service = campaign_service
        stock_positions = [{"ticker": "ABC", "symbol": "US.ABC", "security_type": "STK", "qty": 100}]

        ctx._attach_campaigns({"positions": {}}, Mock(), stock_positions=stock_positions)

        campaign_service.get_campaigns.assert_called_once()
        args = campaign_service.get_campaigns.call_args.args
        self.assertEqual(args[1:3], ("REAL", opaque_account_id("ACC-1")))

    def test_campaigns_use_persisted_identity_when_account_id_is_unset(self):
        from api.services.portfolio_context import PortfolioContext

        config_provider = Mock()
        config_provider.config = _ConfigObject({"account_id": "", "portfolio_env": "REAL"})
        portfolio_provider = Mock()
        portfolio_provider.db.get_portfolio_identity.return_value = "abcdef123456"
        ctx = PortfolioContext(portfolio_service_provider=portfolio_provider, config_provider=config_provider)
        campaign_service = Mock()
        campaign_service.get_campaigns.return_value = []
        ctx._campaign_service = campaign_service
        stock_positions = [{"ticker": "ABC", "symbol": "US.ABC", "security_type": "STK", "qty": 100}]

        ctx._attach_campaigns({"positions": {}}, Mock(), stock_positions=stock_positions)

        args = campaign_service.get_campaigns.call_args.args
        self.assertEqual(args[1:3], ("REAL", "abcdef123456"))

    def test_campaigns_do_not_claim_persisted_identity_that_is_malformed(self):
        from api.services.portfolio_context import PortfolioContext

        config_provider = Mock()
        config_provider.config = _ConfigObject({"account_id": "", "portfolio_env": "REAL"})
        portfolio_provider = Mock()
        portfolio_provider.db.get_portfolio_identity.return_value = "not-an-identity"
        ctx = PortfolioContext(portfolio_service_provider=portfolio_provider, config_provider=config_provider)
        campaign_service = Mock()
        ctx._campaign_service = campaign_service
        stock_positions = [{"ticker": "ABC", "symbol": "US.ABC", "security_type": "STK", "qty": 100}]

        ctx._attach_campaigns({"positions": {}}, Mock(), stock_positions=stock_positions)

        campaign_service.get_campaigns.assert_not_called()


if __name__ == "__main__":
    unittest.main()
