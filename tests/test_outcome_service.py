"""Tests for api/services/outcome_service.py — outcome summary service layer.

Covers the pure matching/aggregation helpers (signal↔fill join, quoted vs
filled credit, net-of-fee outcomes, capital-days, groups with evidence
metadata) plus OutcomeService against a fake database. No broker, no Flask.
"""

import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.services.outcome_service import (
    aggregate_group,
    build_outcome_records,
    dte_bucket,
    fill_identity,
    filter_records,
    quoted_credit_per_contract,
    signal_identity,
)


def _signal(ticker="AAPL", expiration="20260220", option_type="PUT", strike: float | None = 70.0, **extra):
    base = {
        "ticker": ticker,
        "option_type": option_type,
        "expiration": expiration,
        "strike": strike,
        "dte": 30,
        "bid_premium_per_contract": 110.0,  # dollars-per-contract (quote · 100)
        "event_tier": "earnings_week",
        "quality_tier": "A",
        "stock_price": 80.0,
        "signal_type": "csp" if option_type == "PUT" else "covered_call",
    }
    base.update(extra)
    return base


def _fill(
    ticker="AAPL",
    expiration="20260220",
    option_type="PUT",
    strike=70.0,
    side="SELL",
    qty=1,
    price=1.05,
    fees: float | None = 0.0,
    captured_at="2026-01-05T14:30:00",
    **extra,
):
    """Broker fill fixture: ``price`` is PER-SHARE (e.g. 1.05 → $105/contract)."""
    row = {
        "fill_id": f"deal-{side}-{captured_at}-{price}",
        "order_id": "ord-1",
        "ticker": ticker,
        "security_type": "OPT",
        "option_type": option_type,
        "expiration": expiration,
        "strike": strike,
        "side": side,
        "qty": qty,
        "price": price,
        "fees": fees,
        "captured_at": captured_at,
    }
    row.update(extra)
    return row


def _snapshot(signals, generated_at="2026-01-02T15:00:00", preset_key="balanced", run_id="run-1"):
    return {
        "run": {"generated_at": generated_at, "preset_key": preset_key, "run_id": run_id},
        "signals": signals,
        "csp_picks": [],
        "cc_decisions": [],
    }


NOW = datetime(2026, 2, 20, 15, 0, 0)

VERIFIED_CAPABILITY = {"measured": True, "expired_worthless_supported": True}


class TestLinkSuggestions(unittest.TestCase):
    def test_suggests_same_ticker_side_within_inclusive_seven_days_only(self):
        from api.services.outcome_service import build_link_suggestions

        recommendation = _signal(ticker="AAPL", option_type="PUT", strike=150.0)
        snapshot = _snapshot([recommendation], generated_at="2026-01-02T15:00:00", run_id="run-1")
        fills = [
            _fill(ticker="AAPL", option_type="PUT", strike=145.0, captured_at="2026-01-09T15:00:00"),
            _fill(ticker="AAPL", option_type="PUT", strike=145.0, captured_at="2026-01-10T15:00:00"),
            _fill(ticker="AAPL", option_type="CALL", strike=145.0, captured_at="2026-01-03T15:00:00"),
            _fill(ticker="MSFT", option_type="PUT", strike=145.0, captured_at="2026-01-03T15:00:00"),
            _fill(ticker="AAPL", option_type="PUT", strike=145.0, side="BUY", captured_at="2026-01-03T15:00:00"),
        ]

        suggestions = build_link_suggestions([snapshot], fills)

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["run_id"], "run-1")
        self.assertEqual(suggestions[0]["recommendation"]["strike"], 150.0)
        self.assertEqual(suggestions[0]["traded"]["strike"], 145.0)
        self.assertEqual(suggestions[0]["days_from_run"], 7.0)

    def test_does_not_repeat_an_existing_owner_link(self):
        from api.services.outcome_service import build_link_suggestions

        recommendation = _signal(ticker="AAPL", option_type="PUT", strike=150.0)
        snapshot = _snapshot([recommendation], generated_at="2026-01-02T15:00:00", run_id="run-1")
        fill = _fill(ticker="AAPL", option_type="PUT", strike=145.0, captured_at="2026-01-03T15:00:00")
        taken = [{"run_id": "run-1", "recommendation": recommendation}]

        self.assertEqual(build_link_suggestions([snapshot], [fill], taken_links=taken), [])

    def test_suggestions_only_use_prior_runs_and_return_one_best_per_fill(self):
        from api.services.outcome_service import build_link_suggestions

        snapshots = [
            _snapshot([_signal(strike=151.0)], generated_at="2026-01-02T15:00:00", run_id="run-old"),
            _snapshot([_signal(strike=152.0)], generated_at="2026-01-04T15:00:00", run_id="run-near"),
            _snapshot([_signal(strike=153.0)], generated_at="2026-01-06T15:00:00", run_id="run-after"),
        ]
        fill = _fill(strike=145.0, captured_at="2026-01-05T15:00:00")
        suggestions = build_link_suggestions(snapshots, [fill])
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["run_id"], "run-old")
        self.assertNotEqual(suggestions[0]["run_id"], "run-after")
        self.assertGreaterEqual(suggestions[0]["days_from_run"], 0)

    def test_suggestion_uses_ranked_full_candidate_fields(self):
        from api.services.outcome_service import build_link_suggestions

        low = _signal(strike=151.0, capital_velocity_per_day=0.001)
        high = _signal(strike=152.0, capital_velocity_per_day=0.02)
        snapshot = _snapshot([low, high], generated_at="2026-01-02T15:00:00", run_id="run-1")
        fill = _fill(strike=145.0, captured_at="2026-01-03T15:00:00")
        suggestions = build_link_suggestions([snapshot], [fill])
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["recommendation"]["strike"], 152.0)
        self.assertNotIn("_rank_key", suggestions[0])

    def test_linked_traded_contract_suppresses_suggestions_across_runs(self):
        from api.services.outcome_service import build_link_suggestions

        snapshots = [
            _snapshot([_signal(strike=151.0)], generated_at="2026-01-02T15:00:00", run_id="run-1"),
            _snapshot([_signal(strike=152.0)], generated_at="2026-01-04T15:00:00", run_id="run-2"),
        ]
        fill = _fill(strike=145.0, captured_at="2026-01-05T15:00:00")
        taken = [
            {
                "run_id": "run-1",
                "recommendation": _signal(strike=151.0),
                "traded": {
                    "ticker": "AAPL",
                    "expiration": "20260220",
                    "option_type": "PUT",
                    "strike": 145.0,
                },
            }
        ]
        self.assertEqual(build_link_suggestions(snapshots, [fill], taken_links=taken), [])


class TestDteComparisons(unittest.TestCase):
    def test_compares_owner_fill_to_best_saved_candidate_only_in_21_to_45_dte(self):
        from api.services.outcome_service import build_dte_comparisons

        candidate = _signal(
            ticker="AAPL",
            option_type="CALL",
            strike=150.0,
            expiration="20260205",
            dte=30,
            capital_velocity_per_day=0.002,
        )
        short_window = _signal(
            ticker="AAPL",
            option_type="CALL",
            strike=145.0,
            expiration="20260120",
            dte=14,
            capital_velocity_per_day=0.1,
        )
        snapshot = _snapshot([candidate, short_window], generated_at="2026-01-02T15:00:00", run_id="run-1")
        fill = _fill(
            ticker="AAPL",
            option_type="CALL",
            strike=155.0,
            expiration="20260201",
            captured_at="2026-01-05T15:00:00",
        )

        comparisons = build_dte_comparisons([snapshot], [fill])

        self.assertEqual(len(comparisons), 1)
        self.assertEqual(comparisons[0]["traded"]["dte"], 27)
        self.assertEqual(comparisons[0]["candidate"]["strike"], 150.0)
        self.assertEqual(comparisons[0]["candidate"]["dte"], 30)
        self.assertEqual(comparisons[0]["candidate"]["saved_sample_rank"], 1)

    def test_omits_row_when_saved_run_has_no_candidate_in_window(self):
        from api.services.outcome_service import build_dte_comparisons

        snapshot = _snapshot(
            [_signal(ticker="AAPL", option_type="CALL", strike=150.0, dte=11)],
            generated_at="2026-01-02T15:00:00",
            run_id="run-1",
        )
        fill = _fill(
            ticker="AAPL",
            option_type="CALL",
            strike=155.0,
            expiration="20260201",
            captured_at="2026-01-05T15:00:00",
        )

        self.assertEqual(build_dte_comparisons([snapshot], [fill]), [])


class TestIdentities(unittest.TestCase):
    def test_signal_identity_normalizes_strike_and_expiration(self):
        self.assertEqual(
            signal_identity(_signal(strike=70, expiration="2026-02-20")), ("AAPL", "20260220", "PUT", 70.0)
        )

    def test_signal_identity_rejects_incomplete(self):
        self.assertIsNone(signal_identity({"ticker": "AAPL"}))
        self.assertIsNone(signal_identity(_signal(strike=None)))
        self.assertIsNone(signal_identity(_signal(option_type="BANANA")))

    def test_fill_identity_ignores_stock_fills(self):
        self.assertIsNone(fill_identity({"security_type": "STK", "ticker": "AAPL"}))
        self.assertEqual(fill_identity(_fill()), ("AAPL", "20260220", "PUT", 70.0))

    def test_quoted_credit_fallback_chain(self):
        self.assertEqual(quoted_credit_per_contract(_signal()), 110.0)
        self.assertEqual(
            quoted_credit_per_contract(_signal(bid_premium_per_contract=None, limit_target_per_contract=95.0)), 95.0
        )
        self.assertIsNone(
            quoted_credit_per_contract(
                _signal(bid_premium_per_contract=None, limit_target_per_contract=None, premium_per_contract=None)
            )
        )


class TestDteBucket(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(dte_bucket(3), "0-7")
        self.assertEqual(dte_bucket(14), "8-14")
        self.assertEqual(dte_bucket(31), "31-45")
        self.assertEqual(dte_bucket(120), "90+")
        self.assertEqual(dte_bucket(None), "unknown")
        self.assertEqual(dte_bucket("nope"), "unknown")


class TestBuildOutcomeRecords(unittest.TestCase):
    def test_measured_outcome_with_fees(self):
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [
                _fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00"),  # $105/contract
                _fill(side="BUY", price=0.30, fees=1.0, captured_at="2026-02-05T14:30:00"),  # $30/contract buyback
            ],
            now=NOW,
        )
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["outcome_status"], "measured")
        # net = (105 - 30) - 2.0 fees, realized option-leg dollars.
        self.assertAlmostEqual(rec["net_pnl"], 73.0)
        self.assertEqual(rec["pnl_scope"], "option_leg")
        # Broker fill prices are per-share; credits are dollars-per-contract.
        self.assertAlmostEqual(rec["filled_credit_per_contract"], 105.0)
        self.assertAlmostEqual(rec["quoted_credit_per_contract"], 110.0)
        self.assertAlmostEqual(rec["slippage_per_contract"], -5.0)
        # One contract, so dollars-per-contract slippage is the total.
        self.assertAlmostEqual(rec["slippage_dollars"], -5.0)
        self.assertAlmostEqual(rec["fees_total"], 2.0)
        self.assertAlmostEqual(rec["gross_premium_pnl"], 75.0)
        self.assertAlmostEqual(rec["unrealized_premium_dollars"], 0.0)
        self.assertEqual(rec["attribution"], "inferred")
        self.assertFalse(rec["open"])
        self.assertEqual(len(rec["fills"]), 2)
        self.assertAlmostEqual(rec["fills"][0]["price_per_contract"], 105.0)

    def test_slippage_dollars_scales_by_contracts_not_multiplier_again(self):
        """Credits are already dollars-per-contract: two contracts at a $5
        shortfall each lose $10, not $1000 (a second ×100 multiplier)."""
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [
                _fill(side="SELL", qty=2, price=1.05, fees=2.0, captured_at="2026-01-05T14:30:00"),
                _fill(side="BUY", qty=2, price=0.30, fees=2.0, captured_at="2026-02-05T14:30:00"),
            ],
            now=NOW,
        )
        rec = records[0]
        self.assertAlmostEqual(rec["filled_credit_per_contract"], 105.0)
        self.assertAlmostEqual(rec["quoted_credit_per_contract"], 110.0)
        self.assertAlmostEqual(rec["slippage_per_contract"], -5.0)
        self.assertAlmostEqual(rec["slippage_dollars"], -10.0)

    def test_equal_quote_and_fill_credit_zero_slippage(self):
        """A $200 quoted contract credit filled at $2/share is $200, NEVER a
        -$198 slippage — units are converted once (per-share → per-contract)."""
        records = build_outcome_records(
            [_snapshot([_signal(bid_premium_per_contract=200.0)])],
            [
                _fill(side="SELL", price=2.00, fees=1.0, captured_at="2026-01-05T14:30:00"),
                _fill(side="BUY", price=1.50, fees=1.0, captured_at="2026-02-05T14:30:00"),
            ],
            now=NOW,
        )
        rec = records[0]
        self.assertAlmostEqual(rec["filled_credit_per_contract"], 200.0)
        self.assertAlmostEqual(rec["quoted_credit_per_contract"], 200.0)
        self.assertAlmostEqual(rec["slippage_per_contract"], 0.0)
        self.assertAlmostEqual(rec["slippage_dollars"], 0.0)
        # Realized: (200 - 150) - 2 fees.
        self.assertAlmostEqual(rec["net_pnl"], 48.0)
        self.assertEqual(rec["outcome_status"], "measured")

    def test_open_premium_is_unrealized_context_not_realized_profit(self):
        """An unclosed short option must NOT report its collected premium as
        realized net profit: net_pnl stays None; the premium is unrealized
        context shown separately."""
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        rec = records[0]
        self.assertEqual(rec["outcome_status"], "open")
        self.assertIsNone(rec["net_pnl"])
        self.assertIsNone(rec["gross_premium_pnl"])
        self.assertIsNone(rec["owner_efficiency"])
        self.assertTrue(rec["open"])
        self.assertAlmostEqual(rec["collected_premium_dollars"], 105.0)
        self.assertAlmostEqual(rec["unrealized_premium_dollars"], 105.0)

    def test_unknown_fees_never_become_zero(self):
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [_fill(side="SELL", price=1.05, fees=None)],
            now=NOW,
        )
        rec = records[0]
        self.assertEqual(rec["outcome_status"], "unknown")
        self.assertIsNone(rec["net_pnl"])
        self.assertTrue(rec["fees_known"] is False)
        # Nothing realized (fully open + unknown fees) ⇒ no gross P&L at all;
        # the collected credit is unrealized context only.
        self.assertIsNone(rec["gross_premium_pnl"])
        self.assertAlmostEqual(rec["unrealized_premium_dollars"], 105.0)

    def test_pending_when_no_fills(self):
        records = build_outcome_records([_snapshot([_signal()])], [], now=NOW)
        self.assertEqual(records[0]["outcome_status"], "pending")
        self.assertIsNone(records[0]["net_pnl"])

    def test_open_csp_capital_days_accrue_to_now(self):
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        rec = records[0]
        self.assertTrue(rec["open"])
        self.assertEqual(rec["outcome_status"], "open")
        self.assertIsNone(rec["net_pnl"])  # open premium is not realized profit
        # Jan 5 14:30 → Feb 20 15:00 = 46 days + 0.5h; capital = strike*100 = 7000
        expected_days = 7000 * 46.0208333333
        self.assertAlmostEqual(rec["capital_days"], expected_days, places=2)
        self.assertIsNone(rec["owner_efficiency"])
        self.assertAlmostEqual(rec["unrealized_premium_dollars"], 105.0)

    def test_unattributed_put_still_uses_strike_for_capital_days(self):
        records = build_outcome_records(
            [], [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")], now=NOW
        )
        self.assertAlmostEqual(records[0]["capital_days"], 7000 * 46.0208333333, places=2)

    def test_expired_short_is_not_reported_open_or_given_inferred_profit(self):
        records = build_outcome_records(
            [_snapshot([_signal(expiration="20260201")])],
            [_fill(expiration="20260201", side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=datetime(2026, 2, 20, 15, 0, 0),
            history_capability=VERIFIED_CAPABILITY,
            fill_coverage={"last_success_at": "2026-02-10T00:00:00"},
        )
        record = records[0]
        self.assertEqual(record["outcome_status"], "expired")
        self.assertEqual(record["lifecycle_status"], "expired")
        self.assertFalse(record["open"])
        self.assertIsNone(record["net_pnl"])

    def test_expired_short_without_expiry_evidence_is_unresolved_not_expired(self):
        records = build_outcome_records(
            [_snapshot([_signal(expiration="20260201")])],
            [_fill(expiration="20260201", side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        record = records[0]
        self.assertEqual(record["lifecycle_status"], "unresolved_after_expiry")
        self.assertEqual(record["outcome_status"], "unknown")
        self.assertFalse(record["open"])
        self.assertEqual(record["open_contracts"], 0)
        self.assertIsNone(record["net_pnl"])
        self.assertIsNone(record["capital_days"])

    def test_expired_short_with_pull_before_expiry_is_unresolved_not_expired(self):
        records = build_outcome_records(
            [_snapshot([_signal(expiration="20260201")])],
            [_fill(expiration="20260201", side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
            history_capability=VERIFIED_CAPABILITY,
            fill_coverage={"last_success_at": "2026-01-30T00:00:00"},
        )
        self.assertEqual(records[0]["lifecycle_status"], "unresolved_after_expiry")
        self.assertEqual(records[0]["outcome_status"], "unknown")

    def test_expired_short_when_fill_window_starts_after_expiry_is_unresolved(self):
        records = build_outcome_records(
            [_snapshot([_signal(expiration="20260201")])],
            [_fill(expiration="20260201", side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
            history_capability=VERIFIED_CAPABILITY,
            fill_coverage={"first_covered_date": "2026-02-02", "last_success_at": "2026-02-10T00:00:00"},
        )
        self.assertEqual(records[0]["lifecycle_status"], "unresolved_after_expiry")

    def test_zero_price_buy_pairs_to_stock_fill_as_assignment_without_pnl_inference(self):
        from api.services.outcome_service import build_outcome_records

        option_fills = [
            _fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00"),
            _fill(side="BUY", price=0.0, fees=0.0, captured_at="2026-02-05T14:30:00"),
        ]
        stock_fills = [
            {
                "security_type": "STK",
                "ticker": "AAPL",
                "side": "BUY",
                "qty": 100,
                "price": 70.0,
                "captured_at": "2026-02-05T14:30:01",
                "fill_id": "stock-assignment",
            }
        ]
        record = build_outcome_records([], option_fills, now=NOW, stock_fills=stock_fills)[0]
        self.assertEqual(record["lifecycle_status"], "assigned")
        self.assertEqual(record["assignment_evidence"], "paired_stock_fill")
        self.assertFalse(record["open"])
        self.assertIsNone(record["net_pnl"])

    def test_covered_call_capital_uses_signal_stock_price(self):
        records = build_outcome_records(
            [_snapshot([_signal(option_type="CALL", strike=85.0, signal_type="covered_call")])],
            [
                _fill(
                    option_type="CALL",
                    strike=85.0,
                    side="SELL",
                    price=1.00,
                    fees=1.0,
                    captured_at="2026-02-19T14:30:00",
                )
            ],
            now=NOW,
        )
        rec = records[0]
        self.assertAlmostEqual(rec["capital_days"], 8000 * 1.0208333333, places=2)

    def test_covered_call_without_stock_price_has_unknown_capital(self):
        records = build_outcome_records(
            [_snapshot([_signal(option_type="CALL", strike=85.0, stock_price=None)])],
            [
                _fill(
                    option_type="CALL",
                    strike=85.0,
                    side="SELL",
                    price=1.00,
                    fees=1.0,
                    captured_at="2026-02-19T14:30:00",
                )
            ],
            now=NOW,
        )
        self.assertIsNone(records[0]["capital_days"])
        self.assertIsNone(records[0]["owner_efficiency"])

    def test_partial_close_per_tranche_capital_days(self):
        records = build_outcome_records(
            [_snapshot([_signal()])],
            [
                _fill(side="SELL", qty=2, price=1.05, fees=2.0, captured_at="2026-01-05T14:30:00"),
                _fill(side="BUY", qty=1, price=0.50, fees=1.0, captured_at="2026-01-20T14:30:00"),
            ],
            now=NOW,
        )
        rec = records[0]
        self.assertAlmostEqual(rec["open_contracts"], 1)
        # closed tranche: 15 days × 7000; open remainder keeps accruing from
        # its original entry (Jan 5 → Feb 20 = 46.0208 days) × 7000
        expected = 7000 * 15 + 7000 * 46.0208333333
        self.assertAlmostEqual(rec["capital_days"], expected, places=2)

    def test_earliest_qualifying_signal_wins_for_quote_and_is_inferred(self):
        snaps = [
            _snapshot([_signal(bid_premium_per_contract=90.0)], generated_at="2026-01-10T15:00:00", run_id="run-2"),
            _snapshot([_signal(bid_premium_per_contract=110.0)], generated_at="2026-01-02T15:00:00", run_id="run-1"),
        ]
        records = build_outcome_records(
            snaps, [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")], now=NOW
        )
        self.assertEqual(len(records), 1)
        # Only run-1 (2026-01-02) PRECEDES the first fill (2026-01-05); the
        # later run-2 cannot explain it. Temporal match ⇒ inferred, not direct.
        self.assertEqual(records[0]["attribution"], "inferred")
        self.assertAlmostEqual(records[0]["quoted_credit_per_contract"], 110.0)
        self.assertEqual(records[0]["run_id"], "run-1")

    def test_recommendation_after_first_fill_cannot_explain_it(self):
        """A recommendation generated AFTER the first fill must not be
        attributed to that earlier fill run (no ex-post attribution)."""
        records = build_outcome_records(
            [_snapshot([_signal()], generated_at="2026-01-10T15:00:00", run_id="run-late")],
            [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["attribution"], "unattributed")
        self.assertEqual(rec["signal_type"], "unmatched")
        self.assertIsNone(rec["quoted_credit_per_contract"])
        self.assertIsNone(rec["slippage_per_contract"])
        self.assertIsNone(rec["slippage_dollars"])

    def test_ambiguous_recommendations_are_unattributed(self):
        """Two recommendations that both precede the first fill are ambiguous:
        no single rec can be credited, so the run is unattributed evidence."""
        records = build_outcome_records(
            [
                _snapshot([_signal(bid_premium_per_contract=90.0)], generated_at="2026-01-01T15:00:00", run_id="run-a"),
                _snapshot(
                    [_signal(bid_premium_per_contract=100.0)], generated_at="2026-01-03T15:00:00", run_id="run-b"
                ),
            ],
            [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["attribution"], "unattributed")
        self.assertEqual(rec["signal_type"], "unmatched")
        self.assertIsNone(rec["quoted_credit_per_contract"])
        self.assertTrue(rec["open"])

    def test_unparseable_timestamps_never_attribute(self):
        """When the first fill or the recommendation timestamp cannot be
        parsed, precedence can never be confirmed ⇒ unattributed (never guess)."""
        records = build_outcome_records(
            [_snapshot([_signal()], generated_at="not-a-date", run_id="run-x")],
            [_fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00")],
            now=NOW,
        )
        self.assertEqual(records[0]["attribution"], "unattributed")

    def test_pending_without_fills_keeps_earliest_candidate(self):
        """A pending signal (no fills yet) keeps its earliest candidate — there
        is no fill run to disambiguate, so nothing is claimed about fills."""
        records = build_outcome_records(
            [
                _snapshot([_signal(bid_premium_per_contract=90.0)], generated_at="2026-01-01T15:00:00", run_id="run-a"),
                _snapshot(
                    [_signal(bid_premium_per_contract=110.0)], generated_at="2026-01-03T15:00:00", run_id="run-b"
                ),
            ],
            [],
            now=NOW,
        )
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["outcome_status"], "pending")
        self.assertEqual(rec["run_id"], "run-a")
        self.assertAlmostEqual(rec["quoted_credit_per_contract"], 90.0)

    def test_event_tier_carried_display_only(self):
        records = build_outcome_records([_snapshot([_signal()])], [_fill(side="SELL", price=1.05, fees=0.0)], now=NOW)
        self.assertEqual(records[0]["event_tier"], "earnings_week")
        self.assertEqual(records[0]["quality_tier"], "A")


class TestAggregateGroup(unittest.TestCase):
    def _records(self):
        measured = {
            "outcome_status": "measured",
            "net_pnl": 100.0,
            "capital_days": 7000.0,
            "open": False,
            "quoted_credit_per_contract": 110.0,
            "filled_credit_per_contract": 105.0,
            "slippage_per_contract": -5.0,
            "fees_known": True,
            "fees_total": 1.0,
            "realized_premium_in_dollars": 105.0,
            "realized_premium_out_dollars": 30.0,
            "realized_fees_dollars": 2.0,
            "ticker": "AAPL",
        }
        unknown = dict(measured, outcome_status="unknown", net_pnl=None, fees_known=False, fees_total=None)
        pending = dict(measured, outcome_status="pending", net_pnl=None, filled_credit_per_contract=None)
        return [measured, unknown, pending]

    def test_mandatory_evidence_metadata(self):
        agg = aggregate_group(self._records())
        self.assertEqual(agg["sample_size"], 3)
        self.assertEqual(agg["matched_count"], 2)
        self.assertEqual(agg["coverage_pct"], 66.7)
        self.assertEqual(agg["measured_count"], 1)
        self.assertEqual(agg["unknown_count"], 1)
        self.assertEqual(agg["pending_count"], 1)
        self.assertAlmostEqual(agg["net_dollars"], 100.0)
        # capital_days keeps the evidenced-but-unrealized record's capital, so open
        # positions are never dropped from the total. The efficiency rate uses only
        # measured records' capital-days, so unknown P&L never sits in the denominator.
        self.assertAlmostEqual(agg["capital_days"], 14000.0)
        self.assertAlmostEqual(agg["owner_efficiency"], 100.0 / 7000.0)
        self.assertAlmostEqual(agg["quoted_credit_avg_per_contract"], 110.0)
        self.assertAlmostEqual(agg["filled_credit_avg_per_contract"], 105.0)
        self.assertEqual(agg["fees_unknown_count"], 1)
        self.assertAlmostEqual(agg["realized_premium_in_dollars"], 105.0)
        self.assertAlmostEqual(agg["realized_premium_out_dollars"], 30.0)
        self.assertAlmostEqual(agg["realized_fees_dollars"], 2.0)

    def test_realized_split_is_none_when_any_measured_record_lacks_it(self):
        base = self._records()[0]
        records = [dict(base), dict(base, realized_premium_in_dollars=None)]
        agg = aggregate_group(records)
        self.assertIsNone(agg["realized_premium_in_dollars"])  # partial sum is not a total
        self.assertAlmostEqual(agg["realized_premium_out_dollars"], 60.0)

    def test_empty_group_has_zero_coverage(self):
        agg = aggregate_group([])
        self.assertEqual(agg["sample_size"], 0)
        self.assertEqual(agg["coverage_pct"], 0.0)
        self.assertIsNone(agg["owner_efficiency"])
        self.assertIsNone(agg["realized_premium_in_dollars"])


class TestFilterRecords(unittest.TestCase):
    def test_filters_and_passthrough(self):
        a = {"ticker": "AAPL", "preset_key": "balanced", "event_tier": "earnings_week", "dte_bucket": "31-45"}
        b = {"ticker": "MSFT", "preset_key": "balanced", "event_tier": "untiered", "dte_bucket": "0-7"}
        self.assertEqual(filter_records([a, b], ticker="aapl"), [a])
        self.assertEqual(filter_records([a, b], event_tier="untiered"), [b])
        self.assertEqual(len(filter_records([a, b])), 2)


class TestOutcomeServiceWithFakeDb(unittest.TestCase):
    def test_summary_groups_and_payload(self):
        from api.services.outcome_service import OutcomeService

        fills = [
            _fill(side="SELL", price=1.05, fees=1.0, captured_at="2026-01-05T14:30:00"),
            _fill(side="BUY", price=0.30, fees=1.0, captured_at="2026-02-05T14:30:00"),
        ]
        snapshots = [_snapshot([_signal()], preset_key="balanced")]

        class FakeDb:
            def get_fills(self, **kwargs):
                return fills

            def get_run_snapshots(self, **kwargs):
                return snapshots

        service = OutcomeService(FakeDb(), connection_provider=None)
        payload = service.get_outcome_summary(env="REAL", account_id="abc")

        self.assertTrue(payload["totals"]["sample_size"] >= 1)
        self.assertEqual(payload["count"], 1)
        self.assertIn("by_preset", payload["groups"])
        self.assertIn("by_dte_bucket", payload["groups"])
        self.assertIn("by_ticker", payload["groups"])
        self.assertIn("by_event_tier", payload["groups"])
        self.assertEqual(payload["groups"]["by_preset"][0]["key"], "balanced")
        self.assertEqual(payload["outcomes"][0]["fills"][0]["fill_id"], fills[0]["fill_id"])
        # Phoenix P2 split: sell 1x$105, buyback 1x$30, fees $1+$1 (known)
        outcome = payload["outcomes"][0]
        self.assertAlmostEqual(outcome["realized_premium_in_dollars"], 105.0)
        self.assertAlmostEqual(outcome["realized_premium_out_dollars"], 30.0)
        self.assertAlmostEqual(outcome["realized_fees_dollars"], 2.0)
        self.assertAlmostEqual(payload["totals"]["realized_premium_in_dollars"], 105.0)
        self.assertFalse(payload["snapshot_truncated"])
        self.assertFalse(payload["fill_truncated"])

    def test_ingest_requires_connection(self):
        from api.services.outcome_service import OutcomeService

        service = OutcomeService(object(), connection_provider=None)
        result = service.ingest_broker_evidence(days=30)
        self.assertFalse(result["ok"])
        self.assertIn("unavailable", result["error"].lower())


if __name__ == "__main__":
    unittest.main()
