"""Tests for core/sizing.py — portfolio-aware exposure arithmetic."""

import unittest

from core.scoring_factors import _compute_recommended_contracts
from core.sizing import deployment_plan, existing_short_exposure_by_underlying
from core.wheel_decision import WheelDecision


class TestExistingShortExposure(unittest.TestCase):
    def test_empty_and_missing(self):
        self.assertEqual(existing_short_exposure_by_underlying(None), {})
        self.assertEqual(existing_short_exposure_by_underlying({}), {})
        self.assertEqual(existing_short_exposure_by_underlying({"short_puts": None}), {})

    def test_combines_puts_and_calls_per_underlying(self):
        ctx = {
            "short_puts": {"TSLA260904P00300000": 2, "AAPL": 1},
            "short_calls": {"TSLA261016C00320000": 1},
        }
        exposure = existing_short_exposure_by_underlying(ctx)
        self.assertEqual(exposure["TSLA"], 3)
        self.assertEqual(exposure["AAPL"], 1)

    def test_negative_counts_clamped(self):
        ctx = {"short_puts": {"SPY": -3}}
        self.assertEqual(existing_short_exposure_by_underlying(ctx)["SPY"], 0)


class TestRecommendedContracts(unittest.TestCase):
    def test_uses_preset_cash_percentage(self):
        decision = WheelDecision(option_type="PUT", cash_required=4_000, max_contracts=3)
        context = {"cash_available_for_csp": 10_000, "account_value": 100_000}
        self.assertEqual(_compute_recommended_contracts(decision, context, {"max_buying_power_pct_per_csp": 80}), 2)

    def test_does_not_force_contract_above_configured_cap(self):
        decision = WheelDecision(option_type="PUT", cash_required=8_000, max_contracts=1)
        context = {"cash_available_for_csp": 10_000, "account_value": 100_000}
        self.assertEqual(_compute_recommended_contracts(decision, context, {"max_buying_power_pct_per_csp": 50}), 0)

    def test_caps_at_true_cash_capacity(self):
        decision = WheelDecision(option_type="PUT", cash_required=4_000, max_contracts=3)
        context = {"cash_available_for_csp": 10_000, "account_value": 100_000}
        self.assertEqual(_compute_recommended_contracts(decision, context, {"max_buying_power_pct_per_csp": 100}), 2)

    def test_caps_contracts_to_remaining_per_underlying_account_exposure(self):
        decision = WheelDecision(ticker="AAPL", option_type="PUT", cash_required=4_000, max_contracts=3)
        context = {
            "cash_available_for_csp": 10_000,
            "account_value": 100_000,
            "underlying_capital_exposure": {"AAPL": 21_000},
        }
        profile = {
            "max_buying_power_pct_per_csp": 100,
            "max_account_exposure_pct_per_underlying": 25,
        }
        self.assertEqual(_compute_recommended_contracts(decision, context, profile), 1)


class TestDeploymentPlan(unittest.TestCase):
    def test_allocates_ranked_affordable_puts_and_tracks_remaining_cash(self):
        candidates = [
            {
                "ticker": "AAA",
                "option_type": "PUT",
                "cash_required": 6_000,
                "recommended_contracts": 1,
                "bid_premium_per_contract": 120,
            },
            {
                "ticker": "BBB",
                "option_type": "PUT",
                "cash_required": 5_000,
                "recommended_contracts": 1,
                "bid_premium_per_contract": 80,
            },
        ]
        plan = deployment_plan(candidates, 10_000, reserve_pct=0, per_underlying_cap_pct=100, group_cap_pct=100)
        self.assertEqual([item["ticker"] for item in plan["lines"]], ["AAA"])
        self.assertEqual(plan["lines"][0]["deployment_income"], 120)
        self.assertEqual(plan["cash_left"], 4_000)

    def test_ignores_calls_and_duplicate_underlyings(self):
        candidates = [
            {"ticker": "AAA", "option_type": "CALL", "cash_required": 1, "recommended_contracts": 1},
            {"ticker": "AAA", "option_type": "PUT", "cash_required": 2_000, "recommended_contracts": 1},
            {"ticker": "AAA", "option_type": "PUT", "cash_required": 1_000, "recommended_contracts": 1},
        ]
        plan = deployment_plan(candidates, 5_000, reserve_pct=0, per_underlying_cap_pct=100, group_cap_pct=100)
        self.assertEqual(len(plan["lines"]), 1)
        self.assertEqual(plan["lines"][0]["ticker"], "AAA")

    def test_cash_plan_reserve_ticker_and_leveraged_group_caps(self):
        candidates = [
            {
                "ticker": "AAA",
                "option_type": "PUT",
                "strike": 10,
                "expiration": "20261218",
                "cash_required": 1_000,
                "recommended_contracts": 3,
                "bid_premium_per_contract": 100,
                "capital_velocity_per_day": 0.01,
            },
            {
                "ticker": "SOXL",
                "option_type": "PUT",
                "strike": 10,
                "expiration": "20261218",
                "cash_required": 1_000,
                "recommended_contracts": 3,
                "bid_premium_per_contract": 100,
                "capital_velocity_per_day": 0.01,
            },
            {
                "ticker": "SOXS",
                "option_type": "PUT",
                "strike": 10,
                "expiration": "20261218",
                "cash_required": 1_000,
                "recommended_contracts": 3,
                "bid_premium_per_contract": 100,
                "capital_velocity_per_day": 0.01,
            },
        ]
        plan = deployment_plan(
            candidates,
            10_000,
            reserve_pct=10,
            per_underlying_cap_pct=35,
            group_cap_pct=35,
            leveraged_tickers={"SOXL", "SOXS"},
        )
        self.assertEqual(
            [(line["ticker"], line["deployment_contracts"]) for line in plan["lines"]], [("AAA", 3), ("SOXL", 3)]
        )
        self.assertEqual(plan["total_cash"], 6_000)
        self.assertEqual(plan["reserve_cash"], 1_000)
        self.assertEqual(plan["cash_left"], 4_000)
        self.assertTrue(
            any(row["ticker"] == "SOXS" and row["reason_code"] == "leveraged_group_cap" for row in plan["skipped"])
        )

    def test_cash_plan_skips_held_underlying_below_adjusted_basis(self):
        candidate = {"ticker": "AAA", "option_type": "PUT", "cash_required": 1_000, "recommended_contracts": 1}
        context = {"positions": {"AAA": {"position": 100, "market_value": 900, "adjusted_basis": 12}}}
        plan = deployment_plan([candidate], 5_000, reserve_pct=0, portfolio_context=context)
        self.assertEqual(plan["lines"], [])
        self.assertEqual(plan["skipped"][0]["reason_code"], "held_below_adjusted_basis")

    def test_cumulative_stress_budget_caps_lines(self):
        def cand(ticker, pct, contracts=1):
            return {
                "ticker": ticker,
                "option_type": "PUT",
                "cash_required": 1_000,
                "recommended_contracts": contracts,
                "risk_budget_used_pct": pct,
            }

        candidates = [cand("AAA", 60), cand("BBB", 60), cand("CCC", 10)]
        plan = deployment_plan(candidates, 100_000, reserve_pct=0, per_underlying_cap_pct=100, group_cap_pct=100)
        self.assertEqual([line["ticker"] for line in plan["lines"]], ["AAA", "CCC"])
        self.assertEqual(plan["stress_budget_used_pct"], 70.0)
        self.assertTrue(
            any(row["ticker"] == "BBB" and row["reason_code"] == "portfolio_stress_budget" for row in plan["skipped"])
        )

    def test_stress_budget_shrinks_line_to_fitting_contracts(self):
        candidates = [
            {
                "ticker": "AAA",
                "option_type": "PUT",
                "cash_required": 1_000,
                "recommended_contracts": 4,
                "risk_budget_used_pct": 80,  # 20%/contract -> only 5 fit a fresh 100 budget; cash asked 4
            },
            {
                "ticker": "BBB",
                "option_type": "PUT",
                "cash_required": 1_000,
                "recommended_contracts": 2,
                "risk_budget_used_pct": 80,  # 40%/contract; 20 remaining -> 0 fit
            },
        ]
        plan = deployment_plan(candidates, 100_000, reserve_pct=0, per_underlying_cap_pct=100, group_cap_pct=100)
        self.assertEqual(plan["lines"][0]["deployment_contracts"], 4)
        self.assertEqual(plan["lines"][0]["deployment_stress_budget_pct"], 80.0)
        self.assertEqual([line["ticker"] for line in plan["lines"]], ["AAA"])


if __name__ == "__main__":
    unittest.main()
