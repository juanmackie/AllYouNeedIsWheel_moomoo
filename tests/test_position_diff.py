"""Tests for core/position_diff.py — pure trade-event inference.

Covers: entry detection, exit detection, roll pairing (same underlying+type),
assignment detection (short put gone + share growth), partial buyback,
first-run baseline, and no-change idempotency.
"""

import unittest

from core.portfolio_snapshot import build_portfolio_snapshot
from core.position_diff import infer_trade_events


def _opt(symbol, expiration, opt_type, strike, qty=-1, market_price=1.5, avg_cost=0.0):
    return {
        "symbol": symbol,
        "security_type": "OPT",
        "qty": qty,
        "strike": str(strike),
        "expiration": expiration,
        "option_type": opt_type,
        "market_price": market_price,
        "avg_cost": avg_cost,
        "market_val": market_price * 100 * abs(qty),
        "contract_key": f"{symbol} {expiration} {opt_type[:1]}{strike}",
    }


def _stk(symbol, qty):
    return {"symbol": symbol, "security_type": "STK", "qty": qty}


def _snap(positions, captured_at="2026-08-22T15:00:00+00:00"):
    return {"captured_at": captured_at, "positions": positions}


class TestInferTradeEvents(unittest.TestCase):
    def test_dotted_class_share_assignment_round_trips_through_snapshot(self):
        # Broker spells the class share BRK.B; snapshot parsing must keep it so the
        # vanished put and the new shares group into one assignment.
        prev_ctx = {
            "positions": {
                "US.BRK.B260102P00100000": {
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "PUT",
                    "strike": 100,
                    "expiration": "20260102",
                }
            }
        }
        curr_ctx = {"positions": {"US.BRK.B": {"security_type": "STK", "position": 100, "avg_cost": 100.0}}}
        prev = build_portfolio_snapshot(prev_ctx, "r1", "REAL", "acct", "2026-01-01T00:00:00")
        curr = build_portfolio_snapshot(curr_ctx, "r2", "REAL", "acct", "2026-01-03T00:00:00")

        events = infer_trade_events(prev, curr)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "assignment")
        self.assertEqual(events[0]["ticker"], "BRK.B")

    def test_first_run_baseline_no_events(self):
        self.assertEqual(infer_trade_events(None, _snap([_opt("AAPL", "20260918", "PUT", 200)])), [])
        self.assertEqual(infer_trade_events(_snap([]), None), [])

    def test_no_change_no_events(self):
        snap = _snap([_opt("AAPL", "20260918", "PUT", 200), _stk("AAPL", 100)])
        self.assertEqual(infer_trade_events(snap, snap), [])

    def test_new_short_put_is_entry(self):
        prev = _snap([])
        curr = _snap([_opt("TSLA", "20260904", "PUT", 300)])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["event_type"], "entry")
        self.assertEqual(event["ticker"], "TSLA")
        self.assertEqual(event["option_type"], "PUT")
        self.assertEqual(event["strike"], 300.0)
        self.assertEqual(event["expiration"], "20260904")
        self.assertEqual(event["details"]["source"], "position_diff")

    def test_new_short_put_entry_premium_is_average_cost_not_mark(self):
        """Entry premium is the broker average credit per share, never the
        current mark (a later mark would fabricate a much larger premium)."""
        prev = _snap([])
        curr = _snap([_opt("AXTI", "20261030", "PUT", 59, avg_cost=3.5, market_price=10.79)])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "entry")
        self.assertEqual(events[0]["premium_in"], 3.5)
        self.assertEqual(events[0]["premium_out"], 0.0)
        self.assertIsNone(events[0]["pnl"])

    def test_new_short_put_without_average_cost_has_unknown_premium(self):
        prev = _snap([])
        for avg_cost in (0.0, None):
            with self.subTest(avg_cost=avg_cost):
                curr = _snap([_opt("SOXL", "20261030", "PUT", 40, avg_cost=avg_cost, market_price=9.5)])
                events = infer_trade_events(prev, curr)
                self.assertEqual(events[0]["event_type"], "entry")
                self.assertEqual(events[0]["premium_in"], 0.0)

    def test_vanished_short_put_is_exit(self):
        prev = _snap([_opt("TSLA", "20260904", "PUT", 300)])
        curr = _snap([_stk("TSLA", 0) or {}])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "exit")
        self.assertEqual(events[0]["ticker"], "TSLA")
        # C05: inference never observes fill prices -> pnl is unknown (None).
        self.assertIsNone(events[0]["pnl"])

    def test_same_underlying_move_is_roll(self):
        prev = _snap([_opt("TSLA", "20260904", "PUT", 300), _opt("TSLA", "20261002", "PUT", 280)])
        curr = _snap([_opt("TSLA", "20261002", "PUT", 280), _opt("TSLA", "20261016", "PUT", 290)])
        events = infer_trade_events(prev, curr)
        rolls = [e for e in events if e["event_type"] == "roll"]
        self.assertEqual(len(rolls), 1)
        roll = rolls[0]
        self.assertEqual(roll["from_strike"], 300.0)
        self.assertEqual(roll["from_expiration"], "20260904")
        self.assertEqual(roll["strike"], 290.0)
        self.assertEqual(roll["expiration"], "20261016")
        # No duplicate exit/entry for the paired legs.
        self.assertEqual(len(events), 1)

    def test_different_types_not_rolled(self):
        prev = _snap([_opt("AAPL", "20260918", "CALL", 250)])
        curr = _snap([_opt("AAPL", "20261016", "PUT", 230)])
        types = sorted(e["event_type"] for e in infer_trade_events(prev, curr))
        self.assertEqual(types, ["entry", "exit"])

    def test_short_put_assignment(self):
        prev = _snap([_opt("INTC", "20260821", "PUT", 30), _stk("INTC", 0)])
        curr = _snap([_stk("INTC", 100)])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "assignment")
        self.assertEqual(events[0]["ticker"], "INTC")

    def test_partial_buyback_is_exit_with_counts(self):
        prev = _snap([_opt("NVDA", "20260918", "PUT", 180, qty=-2)])
        curr = _snap([_opt("NVDA", "20260918", "PUT", 180, qty=-1)])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["event_type"], "exit")
        self.assertEqual(event["details"]["contracts_closed"], 1)
        self.assertEqual(event["details"]["remaining_contracts"], -1)

    def test_long_options_ignored(self):
        prev = _snap([_opt("SPY", "20260904", "CALL", 600, qty=2)])
        curr = _snap([])
        self.assertEqual(infer_trade_events(prev, curr), [])

    def test_mismatched_quantity_not_rolled(self):
        """C14: same underlying+type but different contract counts is not a roll
        without fills — it is an exit plus a fresh entry (ambiguous), not a
        confirmed strike/expiry move."""
        prev = _snap([_opt("AAPL", "20260918", "PUT", 200, qty=-2)])
        curr = _snap([_opt("AAPL", "20261016", "PUT", 230, qty=-1)])
        events = infer_trade_events(prev, curr)
        types = sorted(e["event_type"] for e in events)
        self.assertEqual(types, ["entry", "exit"])
        # Both legs exact: no stragglers, no roll tagged.
        self.assertNotIn("roll", types)
        for e in events:
            if e["event_type"] == "exit":
                self.assertEqual(e["ticker"], "AAPL")

    def test_independent_stock_purchase_is_not_assignment(self):
        """C14: a vanished short put with extra share growth beyond its own lot
        (an independent buy on top) must not be labelled a confirmed assignment."""
        # 1 contract put implied 100 shares, but shares grew by 200 -> not an
        # exact lot, so it stays an exit rather than fabricating an assignment.
        prev = _snap([_opt("INTC", "20260821", "PUT", 30), _stk("INTC", 100)])
        curr = _snap([_stk("INTC", 300)])
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "exit")


class TestBuilderToInferenceIntegration(unittest.TestCase):
    """C06: builder-produced snapshots (broker-shaped option codes) must power
    inference correctly. Options carry a distinct `underlying` parsed from the
    code; rolls group by underlying/type and assignment matches the underlying
    share book instead of treating the full option code as the symbol."""

    def _snap(self, positions_raw, run_id="r1", captured_at="2026-08-22T15:00:00+00:00"):
        from core.portfolio_snapshot import build_portfolio_snapshot

        return build_portfolio_snapshot(
            {"account_value": 25_000.0, "positions": positions_raw},
            run_id=run_id,
            env="SIMULATE",
            opaque_account="acc",
            captured_at=captured_at,
        )

    def test_roll_across_broker_option_codes(self):
        # Same underlying TSLA, PUT 300 -> PUT 280 across two expiries. The two
        # option codes share underlying=TSLA, so inference pairs them as a roll
        # instead of an exit plus a fresh entry.
        prev = self._snap(
            {
                "US.TSLA260904P00300000": {
                    "symbol": "US.TSLA260904P00300000",
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "PUT",
                    "strike": 300,
                    "expiration": "20260904",
                    "market_price": 2.0,
                },
            }
        )
        curr = self._snap(
            {
                "US.TSLA260916P00280000": {
                    "symbol": "US.TSLA260916P00280000",
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "PUT",
                    "strike": 280,
                    "expiration": "20260916",
                    "market_price": 1.8,
                },
            },
            run_id="r2",
        )
        self.assertEqual(prev["positions"][0]["symbol"], "TSLA260904P00300000")
        self.assertEqual(prev["positions"][0]["underlying"], "TSLA")

        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["event_type"], "roll")
        self.assertEqual(events[0]["ticker"], "TSLA")
        self.assertEqual(events[0]["from_strike"], 300.0)
        self.assertEqual(events[0]["strike"], 280.0)

    def test_assignment_matches_underlying_share_growth(self):
        # Short put INTC disappears; INTC share count grows. Option `symbol` is
        # the full code (INTC260821P00300000) but `underlying` is INTC, which
        # must match the INTC stock book.
        prev = self._snap(
            {
                "US.INTC260821P00300000": {
                    "symbol": "US.INTC260821P00300000",
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "PUT",
                    "strike": 30,
                    "expiration": "20260821",
                    "market_price": 0.5,
                },
                "US.INTC": {"symbol": "US.INTC", "security_type": "STK", "position": 0},
            }
        )
        curr = self._snap(
            {
                "US.INTC": {"symbol": "US.INTC", "security_type": "STK", "position": 100},
            },
            run_id="r2",
        )
        events = infer_trade_events(prev, curr)
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]["event_type"], "assignment")
        self.assertEqual(events[0]["ticker"], "INTC")

    def test_distinct_types_on_same_underlying_not_rolled(self):
        # CALL disappears, PUT appears on the same underlying: not a roll.
        prev = self._snap(
            {
                "US.AAPL260918C00250000": {
                    "symbol": "US.AAPL260918C00250000",
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "CALL",
                    "strike": 250,
                    "expiration": "20260918",
                    "market_price": 3.0,
                },
            }
        )
        curr = self._snap(
            {
                "US.AAPL260916P00230000": {
                    "symbol": "US.AAPL260916P00230000",
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "PUT",
                    "strike": 230,
                    "expiration": "20260916",
                    "market_price": 2.0,
                },
            },
            run_id="r2",
        )
        types = sorted(e["event_type"] for e in infer_trade_events(prev, curr))
        self.assertEqual(types, ["entry", "exit"])


if __name__ == "__main__":
    unittest.main()
