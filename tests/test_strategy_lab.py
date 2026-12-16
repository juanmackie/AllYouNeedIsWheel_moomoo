"""Strategy lab: pure lane math plus the bounded Moomoo scan composition.

The condor fidelity test reproduces the exact iron condor published in the
source guide (SPX 7,570P/7,555P + 7,660C/7,675C, $318.75 credit per contract →
$1,275 for four contracts) so the implementation is measured against the
strategy it claims to copy, not just against itself.
"""

import math
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from api.services.strategy_lab_service import (
    LANE_LIMIT,
    MAX_STRIKES_PER_RIGHT,
    MAX_SYMBOLS_PER_LANE,
    StrategyLabService,
)
from core.quote_cache import OptionChainCache
from core.strategy_lab import (
    CONDOR,
    LOTTO,
    MOMENTUM,
    evaluate_condor,
    evaluate_lotto,
    evaluate_momentum,
    rank_lane,
    select_expiry,
    stretch_metrics,
)

ET = ZoneInfo("America/New_York")
FIXED_NOW = datetime(2026, 6, 1, 10, 0, tzinfo=ET)  # Monday
QUOTE_TS = "2026-06-01T14:00:05+00:00"


def _row(right, strike, bid, ask, delta, gamma=0.0, oi=500, volume=50, iv=None):
    row = {
        "right": right,
        "strike": strike,
        "bid": bid,
        "ask": ask,
        "delta": delta,
        "gamma": gamma,
        "open_interest": oi,
        "volume": volume,
        "quote_fetched_at_utc": QUOTE_TS,
    }
    if iv is not None:
        row["implied_volatility"] = iv
    return row


def _spx_example_rows():
    """The guide's 15-wide 1DTE SPX condor, with executable quotes."""
    return [
        _row("PUT", 7550, 0.02, 0.03, -0.01),
        _row("PUT", 7555, 0.06, 0.10, -0.03),
        _row("PUT", 7570, 1.60, 1.65, -0.20),
        _row("PUT", 7590, 4.00, 4.20, -0.42),
        _row("CALL", 7640, 3.90, 4.10, 0.40),
        _row("CALL", 7660, 1.80, 1.86, 0.20),
        _row("CALL", 7675, 0.09, 0.1125, 0.03),
        _row("CALL", 7690, 0.01, 0.02, 0.01),
    ]


class TestCondorLane(unittest.TestCase):
    def test_reproduces_source_example_economics(self):
        signal = evaluate_condor(
            ticker="SPX",
            security_type="index",
            spot=7610.0,
            dte=1,
            expiration="2026-06-02",
            rows=_spx_example_rows(),
        )

        self.assertEqual(signal["status"], "signal")
        self.assertEqual(
            [(leg["action"], leg["right"], leg["strike"]) for leg in signal["legs"]],
            [("BUY", "PUT", 7555.0), ("SELL", "PUT", 7570.0), ("SELL", "CALL", 7660.0), ("BUY", "CALL", 7675.0)],
        )
        self.assertEqual(signal["width"], 15.0)
        self.assertEqual(signal["credit_per_contract"], 318.75)
        self.assertEqual(signal["max_profit_per_contract"] * 4, 1275.0)
        self.assertEqual(signal["max_loss_per_contract"], 1181.25)
        self.assertEqual(signal["risk_reward"], 3.7059)
        self.assertEqual(signal["settlement"], "cash")

    def test_chain_context_uses_quoted_oi_delta_and_iv(self):
        rows = _spx_example_rows()
        ivs = {
            ("PUT", 7590.0): 28.0,
            ("CALL", 7640.0): 22.0,
            ("PUT", 7570.0): 36.0,
            ("CALL", 7660.0): 28.0,
        }
        for row in rows:
            if (row["right"], row["strike"]) in ivs:
                row["implied_volatility"] = ivs[(row["right"], row["strike"])]

        signal = evaluate_condor(
            ticker="SPX",
            security_type="index",
            spot=7610.0,
            dte=1,
            expiration="2026-06-02",
            rows=rows,
        )

        self.assertEqual(
            signal["chain_context"],
            {"put_call_oi_ratio": 1.0, "skew_pts": 8.0, "atm_iv": 0.25},
        )

    def test_chain_context_keeps_missing_evidence_unknown(self):
        rows = _spx_example_rows()
        rows[0]["open_interest"] = None
        context = evaluate_condor(
            ticker="SPX",
            security_type="index",
            spot=7610.0,
            dte=1,
            expiration="2026-06-02",
            rows=rows,
        )["chain_context"]

        self.assertEqual(
            context,
            {"put_call_oi_ratio": None, "skew_pts": None, "atm_iv": None},
        )

    def test_short_strikes_stay_near_target_delta(self):
        rows = _spx_example_rows() + [
            _row("PUT", 7585, 2.20, 2.30, -0.28),
            _row("CALL", 7630, 2.10, 2.20, 0.30),
            _row("PUT", 7595, 6.00, 6.20, 0.0),
        ]
        signal = evaluate_condor(
            ticker="SPX", security_type="index", spot=7610.0, dte=1, expiration="2026-06-02", rows=rows
        )
        shorts = [leg for leg in signal["legs"] if leg["action"] == "SELL"]
        self.assertEqual(shorts[0]["strike"], 7570.0)
        self.assertEqual(shorts[1]["strike"], 7660.0)

    def test_missing_executable_bid_is_a_named_skip(self):
        rows = [row for row in _spx_example_rows() if not (row["right"] == "CALL" and row["strike"] == 7660)]
        rows.append(_row("CALL", 7660, 0.0, 0.05, 0.20))

        signal = evaluate_condor(
            ticker="SPX", security_type="index", spot=7610.0, dte=1, expiration="2026-06-02", rows=rows
        )

        self.assertEqual(signal["status"], "skipped")
        self.assertEqual(signal["reason_code"], "no_short_strike")
        self.assertIn("call", signal["reason"])

    def test_no_common_symmetric_width_is_a_named_skip(self):
        # Put strikes are 5 wide; call strikes are 10 wide: no shared width.
        rows = [
            _row("PUT", 7550, 0.02, 0.03, -0.01),
            _row("PUT", 7555, 0.06, 0.10, -0.03),
            _row("PUT", 7570, 1.60, 1.65, -0.20),
            _row("CALL", 7660, 1.80, 1.86, 0.20),
            _row("CALL", 7670, 0.09, 0.12, 0.03),
        ]
        signal = evaluate_condor(
            ticker="SPX", security_type="index", spot=7610.0, dte=1, expiration="2026-06-02", rows=rows
        )
        self.assertEqual(signal["reason_code"], "no_wing")

    def test_dust_credit_is_rejected(self):
        rows = [
            _row("PUT", 7555, 0.01, 0.02, -0.03),
            _row("PUT", 7570, 0.06, 0.07, -0.20),
            _row("CALL", 7660, 0.06, 0.07, 0.20),
            _row("CALL", 7675, 0.01, 0.02, 0.03),
        ]
        signal = evaluate_condor(
            ticker="SPX", security_type="index", spot=7610.0, dte=1, expiration="2026-06-02", rows=rows
        )
        self.assertEqual(signal["reason_code"], "no_wing")

    def test_crossed_long_wing_is_never_quoted(self):
        rows = [
            _row("PUT", 7555, 0.20, 0.05, -0.03),  # crossed: ask < bid
            _row("PUT", 7570, 1.60, 1.65, -0.20),
            _row("CALL", 7660, 1.80, 1.86, 0.20),
            _row("CALL", 7675, 0.09, 0.1125, 0.03),
        ]
        signal = evaluate_condor(
            ticker="SPX", security_type="index", spot=7610.0, dte=1, expiration="2026-06-02", rows=rows
        )

        self.assertEqual(signal["status"], "skipped")
        self.assertEqual(signal["reason_code"], "no_wing")


class TestMomentumLane(unittest.TestCase):
    def _rows(self):
        return [
            _row("CALL", 755, 4.0, 4.3, 0.34, gamma=0.12),
            _row("CALL", 752, 6.0, 6.2, 0.48, gamma=0.09),
            _row("CALL", 760, 1.0, 1.1, 0.12, gamma=0.05),
        ]

    def test_requires_a_confirmed_direction(self):
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=746.0, dte=0, expiration="2026-06-01", rows=self._rows()
        )
        self.assertEqual(signal["status"], "skipped")
        self.assertEqual(signal["reason_code"], "no_move")
        self.assertAlmostEqual(signal["day_change_pct"], 0.8)

    def test_ranks_by_gamma_per_premium_dollar(self):
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=744.0, dte=0, expiration="2026-06-01", rows=self._rows()
        )
        self.assertEqual(signal["status"], "signal")
        self.assertEqual(signal["direction"], "up")
        self.assertEqual(signal["right"], "CALL")
        self.assertEqual(signal["strike"], 755.0)  # 0.12 gamma / $430 beats 0.09 / $620
        self.assertGreater(signal["gamma_per_dollar"], 0)
        self.assertEqual(signal["cost_per_contract"], 430.0)

    def test_down_move_buys_the_put(self):
        rows = [
            _row("PUT", 745, 4.0, 4.2, -0.40, gamma=0.11),
            _row("PUT", 740, 1.2, 1.3, -0.22, gamma=0.06),
        ]
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=760.0, dte=1, expiration="2026-06-02", rows=rows
        )
        self.assertEqual(signal["status"], "signal")
        self.assertEqual(signal["direction"], "down")
        self.assertEqual(signal["right"], "PUT")
        self.assertLess(signal["strike"], 752.0)

    def test_missing_open_interest_and_volume_stay_unknown(self):
        rows = [{"right": "CALL", "strike": 755, "bid": 4.0, "ask": 4.3, "delta": 0.34, "gamma": 0.12}]
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=744.0, dte=0, expiration="2026-06-01", rows=rows
        )
        self.assertEqual(signal["status"], "signal")
        self.assertIsNone(signal["open_interest"])
        self.assertIsNone(signal["volume"])
        self.assertIsNone(signal["implied_volatility"])

    def test_selected_contract_iv_is_normalized_or_unknown(self):
        rows = [
            _row("CALL", 755, 4.0, 4.3, 0.34, gamma=0.12, iv=45.0),
            _row("CALL", 752, 6.0, 6.2, 0.48, gamma=0.09, iv=50.0),
        ]
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=744.0, dte=0, expiration="2026-06-01", rows=rows
        )
        self.assertAlmostEqual(signal["implied_volatility"], 0.45)

    def test_missing_gamma_is_not_invented(self):
        rows = [_row("CALL", 755, 4.0, 4.3, 0.34, gamma=0.0)]
        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=744.0, dte=0, expiration="2026-06-01", rows=rows
        )
        self.assertEqual(signal["reason_code"], "no_gamma")

    def test_crossed_row_cannot_understate_the_cost(self):
        rows = [
            {"right": "CALL", "strike": 755, "bid": 6.0, "ask": 4.0, "delta": 0.34, "gamma": 0.12},  # crossed
            _row("CALL", 756, 5.0, 5.2, 0.30, gamma=0.11),
        ]

        signal = evaluate_momentum(
            ticker="SPY", spot=752.0, prev_close=744.0, dte=0, expiration="2026-06-01", rows=rows
        )

        self.assertEqual(signal["status"], "signal")
        self.assertEqual(signal["strike"], 756.0)
        self.assertEqual(signal["cost_per_contract"], 520.0)


class TestLottoLane(unittest.TestCase):
    def _rows(self):
        return [
            _row("CALL", 180, 0.80, 0.90, 0.08),
            _row("CALL", 200, 0.10, 0.14, 0.02),
            _row("CALL", 220, 0.02, 0.03, 0.005),
        ]

    def test_requires_a_stretched_underlying(self):
        signal = evaluate_lotto(
            ticker="SPY",
            spot=752.0,
            high_52w=760.0,
            low_52w=480.0,
            dte=5,
            expiration="2026-06-06",
            rows=self._rows(),
        )
        self.assertEqual(signal["status"], "skipped")
        self.assertEqual(signal["reason_code"], "not_stretched")

    def test_missing_52_week_evidence_blocks_the_pick(self):
        signal = evaluate_lotto(
            ticker="NVDA", spot=155.0, high_52w=None, low_52w=None, dte=5, expiration="2026-06-06", rows=self._rows()
        )
        self.assertEqual(signal["reason_code"], "no_range_evidence")

    def test_drawdown_alone_is_enough_evidence(self):
        signal = evaluate_lotto(
            ticker="NVDA",
            spot=155.0,
            high_52w=212.0,
            low_52w=None,
            dte=5,
            expiration="2026-06-06",
            rows=self._rows(),
        )
        self.assertEqual(signal["status"], "signal")
        self.assertIsNone(signal["range_position"])

    def test_cheapest_far_otm_call_wins(self):
        signal = evaluate_lotto(
            ticker="NVDA",
            spot=155.0,
            high_52w=212.0,
            low_52w=90.0,
            dte=5,
            expiration="2026-06-06",
            rows=self._rows(),
        )
        self.assertEqual(signal["status"], "signal")
        self.assertEqual(signal["strike"], 200.0)  # delta 0.02 is the cheapest in the band
        self.assertEqual(signal["cost_per_contract"], 14.0)
        self.assertAlmostEqual(signal["drawdown_pct"], 26.89)
        self.assertGreater(signal["move_to_breakeven_pct"], 0)
        self.assertIsNone(signal["implied_volatility"])

    def test_lotto_reports_selected_contract_iv(self):
        rows = [
            _row("CALL", 180, 0.80, 0.90, 0.08, iv=0.60),
            _row("CALL", 200, 0.10, 0.14, 0.02, iv=0.55),
        ]
        signal = evaluate_lotto(
            ticker="NVDA",
            spot=155.0,
            high_52w=212.0,
            low_52w=90.0,
            dte=5,
            expiration="2026-06-06",
            rows=rows,
        )
        self.assertEqual(signal["status"], "signal")
        self.assertAlmostEqual(signal["implied_volatility"], 0.55)

    def test_near_52_week_low_counts_as_stretched(self):
        metrics = stretch_metrics(101.0, 200.0, 100.0)
        self.assertLessEqual(metrics["range_position"], 0.15)
        self.assertFalse(metrics["drawdown_pct"] is None)


class TestSharedLaneMath(unittest.TestCase):
    def test_select_expiry_prefers_the_nearest_inside_the_window(self):
        today = FIXED_NOW.date()
        contracts = [
            {"expiration": "2026-06-02"},
            {"expiration": "2026-06-03"},
            {"expiration": "2026-05-29"},
            {"expiration": "not-a-date"},
        ]
        self.assertEqual(select_expiry(contracts, today, 0, 2), {"expiration": "2026-06-02", "dte": 1})
        self.assertIsNone(select_expiry(contracts, today, 5, 10))

    def test_rank_order_is_declared_metric_first(self):
        condors = [
            {"status": "signal", "ticker": "B", "ror_per_day": 0.1},
            {"status": "signal", "ticker": "A", "ror_per_day": 0.2},
        ]
        self.assertEqual([item["ticker"] for item in rank_lane(CONDOR, condors)], ["A", "B"])

        momentum = [
            {"status": "signal", "ticker": "B", "gamma_per_dollar": 0.1},
            {"status": "signal", "ticker": "A", "gamma_per_dollar": 0.2},
        ]
        self.assertEqual([item["ticker"] for item in rank_lane(MOMENTUM, momentum)], ["A", "B"])

        lottos = [
            {"status": "signal", "ticker": "B", "drawdown_pct": 30, "cost_per_contract": 10},
            {"status": "signal", "ticker": "A", "drawdown_pct": 40, "cost_per_contract": 10},
        ]
        self.assertEqual([item["ticker"] for item in rank_lane(LOTTO, lottos)], ["A", "B"])

    def test_broker_junk_never_raises(self):
        junk = [
            {"right": "CALL", "strike": None, "bid": None, "ask": None, "delta": None},
            {"right": "PUT", "strike": "abc", "bid": "x", "ask": math.nan, "delta": "n/a"},
            None,
        ]
        condor = evaluate_condor(ticker="X", security_type="etf", spot=100.0, dte=1, expiration="2026-06-02", rows=junk)
        momentum = evaluate_momentum(ticker="X", spot=100.0, prev_close=90.0, dte=0, expiration="2026-06-01", rows=junk)
        lotto = evaluate_lotto(
            ticker="X", spot=100.0, high_52w=200.0, low_52w=50.0, dte=5, expiration="2026-06-06", rows=junk
        )
        for result in (condor, momentum, lotto):
            self.assertEqual(result["status"], "skipped")


# ---------------------------------------------------------------------------
# Service composition with a deterministic query-only broker
# ---------------------------------------------------------------------------


def _contract(code, strike, expiration, right):
    return {"code": code, "strike": strike, "expiration": expiration, "option_type": right}


def _quote(bid, ask, delta, gamma):
    return {
        "bid": bid,
        "ask": ask,
        "delta": delta,
        "gamma": gamma,
        "open_interest": 500,
        "volume": 25,
        "implied_volatility": 0.3,
        "quote_fetched_at_utc": QUOTE_TS,
        "update_time": "2026-06-01 10:00:00",
    }


class FakeConn:
    """Read-only connection stand-in; records every call the scan makes."""

    def __init__(self, today, *, types=None, prices=None, contracts=None, quotes=None, discovery=None, quotes_ok=True):
        self._quote_cache = OptionChainCache()
        self.today = today
        self.types = types or {}
        self.prices = prices or {}
        self.contracts = contracts or {}
        self.quotes = quotes or {}
        self.discovery = discovery
        self.quotes_ok = quotes_ok
        self.calls = []

    def format_symbol(self, symbol):
        return symbol if str(symbol).startswith("US.") else f"US.{symbol}"

    def get_price_snapshot(self, tickers):
        self.calls.append("get_price_snapshot")
        return {
            ticker: self.prices[ticker.replace("US.", "")]
            for ticker in tickers
            if ticker.replace("US.", "") in self.prices
        }

    def get_security_types(self, tickers):
        self.calls.append("get_security_types")
        return {ticker: self.types.get(ticker, "stock") for ticker in tickers}

    def get_option_contracts(self, symbol, start, end):
        self.calls.append("get_option_contracts")
        ticker = symbol.replace("US.", "")
        if self.discovery is not None:
            return self.discovery.get(ticker)
        return self.contracts.get(ticker, [])

    def get_option_quotes(self, codes):
        self.calls.append("get_option_quotes")
        if not self.quotes_ok:
            return {}
        return {code: self.quotes[code] for code in codes if code in self.quotes}


class FakeWatchlist:
    def __init__(self, tickers, status="ok", explanation=""):
        self.tickers = tickers
        self.status = status
        self.explanation = explanation

    def get_scan_universe(self):
        return {
            "status": self.status,
            "group_name": "My Watchlist",
            "explanation": self.explanation,
            "tickers": list(self.tickers),
        }


def _price(last, prev_close, high, low, update_time="2026-06-01 10:00:00"):
    return {
        "last_price": last,
        "prev_close_price": prev_close,
        "highest52weeks_price": high,
        "lowest52weeks_price": low,
        "update_time": update_time,
    }


def _market():
    today = FIXED_NOW.date()
    expiry_1d = (today + timedelta(days=1)).isoformat()
    expiry_5d = (today + timedelta(days=5)).isoformat()
    contracts = {
        "SPY": [
            _contract("US.SPY1P745", 745.0, expiry_1d, "PUT"),
            _contract("US.SPY1P750", 750.0, expiry_1d, "PUT"),
            _contract("US.SPY1C755", 755.0, expiry_1d, "CALL"),
            _contract("US.SPY1C760", 760.0, expiry_1d, "CALL"),
        ],
        "NVDA": [
            _contract("US.NVDA5C180", 180.0, expiry_5d, "CALL"),
            _contract("US.NVDA5C200", 200.0, expiry_5d, "CALL"),
        ],
        "AAPL": [],
    }
    quotes = {
        "US.SPY1P745": _quote(0.06, 0.10, -0.03, 0.0),
        "US.SPY1P750": _quote(1.60, 1.65, -0.20, 0.0),
        "US.SPY1C755": _quote(1.80, 1.86, 0.20, 0.12),
        "US.SPY1C760": _quote(0.09, 0.1125, 0.03, 0.03),
        "US.NVDA5C180": _quote(0.80, 0.90, 0.08, 0.01),
        "US.NVDA5C200": _quote(0.10, 0.14, 0.02, 0.004),
    }
    prices = {
        "SPY": _price(752.0, 742.0, 760.0, 480.0),
        "NVDA": _price(155.0, 158.0, 212.0, 90.0),
        "AAPL": _price(250.0, 250.5, 260.0, 200.0),
    }
    return contracts, quotes, prices


def _service(conn, tickers=("SPY", "NVDA", "AAPL"), market_open=lambda: False, clock=None):
    return StrategyLabService(
        lambda: conn,
        FakeWatchlist(tickers),
        clock=clock or (lambda: FIXED_NOW),
        market_open=market_open,
    )


class TestContractSelection(unittest.TestCase):
    def test_condor_caps_each_right_so_a_wing_cannot_be_starved(self):
        expiry = (FIXED_NOW.date() + timedelta(days=1)).isoformat()
        directory = []
        for offset in range(1, 120):
            directory.append(_contract(f"US.SPX1P{offset}", 1000.0 - offset, expiry, "PUT"))
            directory.append(_contract(f"US.SPX1C{offset}", 1000.0 + offset, expiry, "CALL"))
        fact = {"spot": 1000.0, "day_change_pct": 0.0}
        selected = StrategyLabService._select_contracts(CONDOR, fact, directory, {"expiration": expiry, "dte": 1})
        puts = [row for row in selected if row["option_type"] == "PUT"]
        calls = [row for row in selected if row["option_type"] == "CALL"]
        self.assertEqual(len(puts), MAX_STRIKES_PER_RIGHT)
        self.assertEqual(len(calls), MAX_STRIKES_PER_RIGHT)
        # The nearest 60 strikes on each side survive; the far tail does not.
        self.assertEqual(min(row["strike"] for row in puts), 940.0)
        self.assertEqual(max(row["strike"] for row in calls), 1060.0)


class TestStrategyLabService(unittest.TestCase):
    def test_three_lanes_from_one_bounded_scan(self):
        contracts, quotes, prices = _market()
        conn = FakeConn(FIXED_NOW.date(), types={"SPY": "etf"}, contracts=contracts, quotes=quotes, prices=prices)

        payload = _service(conn).scan()

        self.assertTrue(payload["success"])
        self.assertTrue(payload["research_only"])
        self.assertEqual(payload["source"], "moomoo")
        lanes = {lane["key"]: lane for lane in payload["strategies"]}
        self.assertEqual([lane["key"] for lane in payload["strategies"]], [CONDOR, MOMENTUM, LOTTO])
        self.assertEqual([signal["ticker"] for signal in lanes[CONDOR]["signals"]], ["SPY"])
        self.assertEqual([signal["ticker"] for signal in lanes[MOMENTUM]["signals"]], ["SPY"])
        self.assertEqual([signal["ticker"] for signal in lanes[LOTTO]["signals"]], ["NVDA"])
        self.assertEqual(lanes[MOMENTUM]["signals"][0]["strike"], 755.0)
        self.assertEqual(lanes[LOTTO]["signals"][0]["strike"], 200.0)
        # Broker quote IV reaches every lane; condor adds display-only chain context.
        self.assertAlmostEqual(lanes[CONDOR]["signals"][0]["chain_context"]["atm_iv"], 0.3)
        self.assertAlmostEqual(lanes[CONDOR]["signals"][0]["chain_context"]["skew_pts"], 0.0)
        self.assertEqual(lanes[CONDOR]["signals"][0]["chain_context"]["put_call_oi_ratio"], 1.0)
        self.assertAlmostEqual(lanes[MOMENTUM]["signals"][0]["implied_volatility"], 0.3)
        self.assertAlmostEqual(lanes[LOTTO]["signals"][0]["implied_volatility"], 0.3)
        # The condor lane names the stock exclusions instead of scanning them.
        reasons = {item["ticker"]: item["reason_code"] for item in lanes[CONDOR]["skipped"]}
        self.assertEqual(reasons["NVDA"], "not_index")

    def test_only_query_methods_are_used(self):
        contracts, quotes, prices = _market()
        conn = FakeConn(FIXED_NOW.date(), types={"SPY": "etf"}, contracts=contracts, quotes=quotes, prices=prices)
        _service(conn).scan()
        self.assertEqual(
            set(conn.calls),
            {"get_price_snapshot", "get_security_types", "get_option_contracts", "get_option_quotes"},
        )

    def test_lane_cap_is_named_not_silent(self):
        tickers = [f"ETF{i}" for i in range(MAX_SYMBOLS_PER_LANE + 1)]
        contracts, quotes, prices = {}, {}, {}
        for index, ticker in enumerate(tickers):
            expiry = (FIXED_NOW.date() + timedelta(days=1)).isoformat()
            contracts[ticker] = [
                _contract(f"US.{ticker}P", 95.0, expiry, "PUT"),
                _contract(f"US.{ticker}C", 105.0, expiry, "CALL"),
            ]
            quotes[f"US.{ticker}P"] = _quote(0.10, 0.12, -0.20, 0.0)
            quotes[f"US.{ticker}C"] = _quote(0.10, 0.12, 0.20, 0.0)
            prices[ticker] = _price(100.0, 100.0, 120.0, 80.0)
        conn = FakeConn(
            FIXED_NOW.date(),
            types={ticker: "etf" for ticker in tickers},
            contracts=contracts,
            quotes=quotes,
            prices=prices,
        )

        payload = _service(conn, tickers).scan()

        condor = next(lane for lane in payload["strategies"] if lane["key"] == CONDOR)
        self.assertEqual(condor["scanned"], MAX_SYMBOLS_PER_LANE)
        capped = [item for item in condor["skipped"] if item["reason_code"] == "scan_cap"]
        self.assertEqual([item["ticker"] for item in capped], [tickers[-1]])

    def test_stale_price_blocks_the_scan_while_open_only(self):
        contracts, quotes, prices = _market()
        prices["SPY"] = _price(752.0, 742.0, 760.0, 480.0, update_time="2026-06-01 07:00:00")
        conn = FakeConn(FIXED_NOW.date(), types={"SPY": "etf"}, contracts=contracts, quotes=quotes, prices=prices)

        closed = _service(conn, tickers=("SPY",), market_open=lambda: False).scan()
        open_payload = _service(conn, tickers=("SPY",), market_open=lambda: True).scan()

        self.assertEqual(len(closed["strategies"][0]["signals"]), 1)
        self.assertEqual(open_payload["strategies"][0]["signals"], [])
        self.assertIn("stale_price", [item["reason_code"] for item in open_payload["strategies"][0]["skipped"]])

    def test_unavailable_watchlist_is_explained(self):
        conn = FakeConn(FIXED_NOW.date())
        payload = StrategyLabService(
            lambda: conn,
            FakeWatchlist([], status="missing_group", explanation="Watchlist group 'My Watchlist' was not found."),
            clock=lambda: FIXED_NOW,
            market_open=lambda: False,
        ).scan()

        self.assertTrue(payload["success"])
        self.assertEqual(payload["universe"]["status"], "missing_group")
        self.assertIn("not found", payload["diagnostics"][0])
        self.assertTrue(all(lane["signals"] == [] for lane in payload["strategies"]))
        self.assertTrue(
            all(
                lane["no_signal_reason"] == "Scan did not run; see the section status."
                for lane in payload["strategies"]
            )
        )

    def test_missing_connection_never_invents_signals(self):
        payload = StrategyLabService(
            lambda: None,
            FakeWatchlist(["SPY"]),
            clock=lambda: FIXED_NOW,
            market_open=lambda: False,
        ).scan()
        self.assertTrue(payload["success"])
        self.assertIn("connection unavailable", payload["diagnostics"][0].lower())
        self.assertTrue(all(lane["signals"] == [] for lane in payload["strategies"]))
        # The blocked scan must not claim universe facts it never measured.
        self.assertTrue(
            all(
                lane["no_signal_reason"] == "Scan did not run; see the section status."
                for lane in payload["strategies"]
            )
        )

    def test_discovery_failure_and_empty_directory_are_named(self):
        contracts, quotes, prices = _market()
        conn = FakeConn(
            FIXED_NOW.date(),
            types={"SPY": "etf", "NVDA": "etf"},
            contracts=contracts,
            quotes=quotes,
            prices=prices,
            discovery={"SPY": None, "NVDA": None},
        )
        payload = _service(conn, tickers=("SPY", "NVDA")).scan()
        condor = next(lane for lane in payload["strategies"] if lane["key"] == CONDOR)
        reasons = {item["ticker"]: item["reason_code"] for item in condor["skipped"]}
        self.assertEqual(reasons["SPY"], "chain_unavailable")
        self.assertEqual(reasons["NVDA"], "chain_unavailable")

    def test_missing_quotes_are_named(self):
        contracts, quotes, prices = _market()
        conn = FakeConn(
            FIXED_NOW.date(), types={"SPY": "etf"}, contracts=contracts, quotes=quotes, prices=prices, quotes_ok=False
        )
        payload = _service(conn, tickers=("SPY",)).scan()
        self.assertEqual(payload["strategies"][0]["signals"], [])
        self.assertIn("no_quotes", [item["reason_code"] for item in payload["strategies"][0]["skipped"]])

    def test_no_expiry_in_window_is_named(self):
        today = FIXED_NOW.date()
        expiry = (today + timedelta(days=5)).isoformat()
        contracts = {
            "SPY": [
                _contract("US.SPYP", 95.0, expiry, "PUT"),
                _contract("US.SPYC", 105.0, expiry, "CALL"),
            ]
        }
        quotes = {"US.SPYP": _quote(0.10, 0.12, -0.20, 0.0), "US.SPYC": _quote(0.10, 0.12, 0.20, 0.0)}
        conn = FakeConn(
            today,
            types={"SPY": "etf"},
            contracts=contracts,
            quotes=quotes,
            prices={"SPY": _price(100.0, 100.0, 120.0, 80.0)},
        )
        payload = _service(conn, tickers=("SPY",)).scan()
        self.assertIn("no_expiry", [item["reason_code"] for item in payload["strategies"][0]["skipped"]])

    def test_lane_limit_keeps_three_and_reports_the_rest(self):
        tickers = [f"E{i}" for i in range(4)]
        today = FIXED_NOW.date()
        expiry = (today + timedelta(days=1)).isoformat()
        contracts, quotes, prices = {}, {}, {}
        for index, ticker in enumerate(tickers):
            spot = 100.0 + index
            contracts[ticker] = [
                _contract(f"US.{ticker}PL", spot - 10, expiry, "PUT"),
                _contract(f"US.{ticker}P", spot - 5, expiry, "PUT"),
                _contract(f"US.{ticker}C", spot + 5, expiry, "CALL"),
                _contract(f"US.{ticker}CL", spot + 10, expiry, "CALL"),
            ]
            quotes[f"US.{ticker}PL"] = _quote(0.05, 0.10, -0.03, 0.0)
            quotes[f"US.{ticker}P"] = _quote(1.0, 1.05, -0.20, 0.0)
            quotes[f"US.{ticker}C"] = _quote(1.0, 1.05, 0.20, 0.0)
            quotes[f"US.{ticker}CL"] = _quote(0.05, 0.10, 0.03, 0.0)
            prices[ticker] = _price(spot, spot, spot + 20, spot - 20)
        conn = FakeConn(today, types={t: "etf" for t in tickers}, contracts=contracts, quotes=quotes, prices=prices)
        condor = _service(conn, tickers).scan()["strategies"][0]
        self.assertEqual(len(condor["signals"]), LANE_LIMIT)
        self.assertEqual(condor["more_count"], 1)


class TestSameDayExpirySessionAwareness(unittest.TestCase):
    """A 0-DTE contract is tradable pre-open and during the session and is
    expired once that session has closed, so a post-close scan must not
    surface same-day expiries while pre-open and open scans keep them."""

    def _condor_lane(self, hour, market_open):
        today = FIXED_NOW.date()  # Monday 2026-06-01
        # During an open session the staleness gate compares against the real
        # clock, so the quote stamp must be fresh now; closed scans skip it.
        update_time = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S") if market_open else "2026-06-01 10:00:00"
        expiry = today.isoformat()
        contracts = {
            "SPX": [
                _contract("US.SPXP7555", 7555.0, expiry, "PUT"),
                _contract("US.SPXP7570", 7570.0, expiry, "PUT"),
                _contract("US.SPXC7660", 7660.0, expiry, "CALL"),
                _contract("US.SPXC7675", 7675.0, expiry, "CALL"),
            ]
        }
        quotes = {
            "US.SPXP7555": _quote(0.06, 0.10, -0.03, 0.0),
            "US.SPXP7570": _quote(1.60, 1.65, -0.20, 0.0),
            "US.SPXC7660": _quote(1.80, 1.86, 0.20, 0.0),
            "US.SPXC7675": _quote(0.09, 0.1125, 0.03, 0.0),
        }
        conn = FakeConn(
            today,
            types={"SPX": "index"},
            contracts=contracts,
            quotes=quotes,
            prices={"SPX": _price(7610.0, 7600.0, 7800.0, 6000.0, update_time=update_time)},
        )
        payload = _service(
            conn,
            tickers=("SPX",),
            market_open=lambda: market_open,
            clock=lambda: datetime(2026, 6, 1, hour, 0, tzinfo=ET),
        ).scan()
        return payload["strategies"][0]

    def test_post_close_scan_drops_the_expired_same_day_expiry(self):
        lane = self._condor_lane(18, market_open=False)

        self.assertEqual(lane["signals"], [])
        self.assertIn("no_expiry", [item["reason_code"] for item in lane["skipped"]])
        self.assertIn("expired with the closed session", lane["skipped"][0]["reason"])

    def test_pre_open_scan_keeps_the_same_day_expiry(self):
        lane = self._condor_lane(4, market_open=False)

        self.assertEqual([signal["dte"] for signal in lane["signals"]], [0])

    def test_open_session_keeps_the_same_day_expiry(self):
        lane = self._condor_lane(10, market_open=True)

        self.assertEqual([signal["dte"] for signal in lane["signals"]], [0])


class TestEmptyLaneReasons(unittest.TestCase):
    """A claim about the universe requires that the lane measured it."""

    def test_price_failures_do_not_claim_universe_facts(self):
        conn = FakeConn(FIXED_NOW.date(), prices={})

        payload = _service(conn, ("SPY", "NVDA")).scan()

        for lane in payload["strategies"]:
            self.assertEqual(lane["no_signal_reason"], "No signal met the lane's gates; see skipped symbols.")
            self.assertTrue(all(item["reason_code"] == "no_price" for item in lane["skipped"]))

    def test_measured_rejections_keep_the_specific_claim(self):
        tickers = ["AAA", "BBB", "CCC"]
        prices = {ticker: _price(100.0, 100.2, 101.0, 90.0) for ticker in tickers}
        conn = FakeConn(FIXED_NOW.date(), contracts={}, quotes={}, prices=prices)

        payload = _service(conn, tickers).scan()
        lanes = {lane["key"]: lane for lane in payload["strategies"]}

        self.assertIn("moved at least 1.0%", lanes[MOMENTUM]["no_signal_reason"])
        self.assertIn("stretched", lanes[LOTTO]["no_signal_reason"])
        self.assertIn("index/ETF", lanes[CONDOR]["no_signal_reason"])
        self.assertEqual([item["reason_code"] for item in lanes[MOMENTUM]["skipped"]], ["no_move"] * 3)


if __name__ == "__main__":
    unittest.main()
