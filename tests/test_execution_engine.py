"""Focused tests for the automated execution engine and its risk gatekeeper.

The engine is exercised against a real ``ExecutionLedger`` (temp SQLite) and a
fake ``ExecutionBrokerProtocol``. No Moomoo SDK call, network, or app wiring is
involved, so every gate, idempotency rule, and roll state transition is proven
in isolation.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.broker_protocol import FORBIDDEN_SDK_MEMBERS
from core.utils import MARKET_TIMEZONE
from execution.broker import BrokerOrder, ComboOrderRequest, OrderRequest, OrderSubmitResult, format_us_option_code
from execution.engine import (
    EXECUTION_MODES,
    EXIT_VERDICTS,
    OPEN_VERDICTS,
    ActionOutcome,
    CycleReport,
    ExecutionEngine,
    RiskLimits,
    find_run_contract,
)
from execution.ledger import ExecutionLedger, make_intent_key

ENV = "SIMULATE"
ACCOUNT = "ACC-1"
RUN_ID = "run-1"
REVISION = "rev-1"
DAY_ET = datetime(2026, 10, 26, 11, 0, tzinfo=MARKET_TIMEZONE)  # Monday, regular session
NOW_UTC = DAY_ET.astimezone(timezone.utc)
PUT_EXP = "2026-11-20"
CALL_EXP = "20261218"  # scans publish YYYYMMDD expirations
ENGINE_PATH = Path(__file__).resolve().parent.parent / "execution" / "engine.py"


# --------------------------------------------------------------------------- #
# Fakes and fixtures
# --------------------------------------------------------------------------- #
class FakeBroker:
    """Minimal ``ExecutionBrokerProtocol`` stand-in that records every call."""

    def __init__(self, *, env: str = ENV, account_id: str = ACCOUNT, dry_run: bool = False, combo: bool = False):
        self.env = env
        self.account_id = account_id
        self.dry_run = dry_run
        self.combo = combo
        self.open_orders: list[BrokerOrder] = []
        self.orders: dict[str, BrokerOrder] = {}
        self.submitted: list = []
        self.combos: list = []
        self.list_calls = 0
        self.cancel_all = 0
        self.cancelled: list[str] = []
        self.reject = False
        self.list_error: Exception | None = None
        self.get_error: Exception | None = None
        self.place_error: Exception | None = None
        self._sequence = 0

    def connect(self) -> bool:
        return True

    def close(self) -> None:
        return None

    def supports_combo_orders(self) -> bool:
        return self.combo

    def list_open_orders(self) -> list[BrokerOrder]:
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return list(self.open_orders)

    def get_order(self, order_id: str) -> BrokerOrder | None:
        if self.get_error is not None:
            raise self.get_error
        return self.orders.get(order_id)

    def place_limit_order(self, req: OrderRequest) -> OrderSubmitResult:
        self.submitted.append(req)
        return self._result(req.contract_code, req.qty, req.limit_price)

    def place_combo_limit_order(self, req: ComboOrderRequest) -> OrderSubmitResult:
        self.combos.append(req)
        return self._result(req.legs[0].contract_code, req.qty, req.net_limit_price)

    def modify_limit_order(self, order_id: str, *, qty: int, limit_price: float) -> OrderSubmitResult:
        raise AssertionError("the engine must never modify an order")

    def cancel_limit_order(self, order_id: str) -> OrderSubmitResult:
        self.cancelled.append(order_id)
        return OrderSubmitResult(ok=True, order_id=order_id, status="CANCELLED")

    def cancel_all_orders(self) -> OrderSubmitResult:
        self.cancel_all += 1
        return OrderSubmitResult(ok=True, order_id=None, status="CANCELLED")

    def _result(self, contract_code: str, qty: int, price: float) -> OrderSubmitResult:
        if self.place_error is not None:
            raise self.place_error
        if self.reject:
            return OrderSubmitResult(ok=False, order_id=None, status="REJECTED", error="rejected by test")
        self._sequence += 1
        if self.dry_run:
            return OrderSubmitResult(ok=True, order_id=f"DRYRUN-{self._sequence}", status="WORKING", dry_run=True)
        order_id = f"ord-{self._sequence}"
        order = BrokerOrder(
            order_id=order_id,
            contract_code=contract_code,
            side="SELL",
            qty=qty,
            filled_qty=0,
            price=price,
            avg_fill_price=None,
            status="WORKING",
        )
        self.orders[order_id] = order
        self.open_orders.append(order)
        return OrderSubmitResult(ok=True, order_id=order_id, status="WORKING")


class Quotes:
    """Query-only quote table keyed by (ticker, right letter, strike)."""

    def __init__(self, entries, *, age_sec: int = 60):
        self.table = {
            (ticker, right[0].upper(), float(strike)): (bid, ask) for ticker, right, strike, bid, ask in entries
        }
        self.age_sec = age_sec
        self.calls = 0

    def __call__(self, *, ticker, expiration, right, strike):
        self.calls += 1
        key = (str(ticker).upper(), str(right)[0].upper(), float(strike))
        if key not in self.table:
            return {"source": None, "option": None}
        bid, ask = self.table[key]
        stamp = DAY_ET - timedelta(seconds=self.age_sec)
        option = {"bid": bid, "ask": ask, "delta": -0.2, "update_time": stamp.strftime("%Y-%m-%d %H:%M:%S")}
        return {"source": "broker", "option": option}


def position_rows(*, puts=(), calls=(), shares=0, basis=150.0):
    rows = []
    if shares:
        rows.append({"symbol": "AAPL", "security_type": "STK", "position": shares, "avg_cost": basis})
    for strike, qty, expiration in puts:
        rows.append(
            {
                "symbol": "AAPL",
                "security_type": "OPT",
                "option_type": "PUT",
                "expiration": expiration,
                "strike": strike,
                "position": -qty,
            }
        )
    for strike, qty, expiration in calls:
        rows.append(
            {
                "symbol": "AAPL",
                "security_type": "OPT",
                "option_type": "CALL",
                "expiration": expiration,
                "strike": strike,
                "position": -qty,
            }
        )
    return rows


def positions(rows, cash=40_000.0):
    def fetch_positions():
        return {"positions": [dict(row) for row in rows], "cash_available_for_csp": cash}

    return fetch_positions


def leg(ticker, right, strike, expiration, qty=1, side="SELL", price=1.0):
    return {
        "ticker": ticker,
        "side": side,
        "option_type": right,
        "strike": strike,
        "expiration": expiration,
        "quantity": qty,
        "executable_price": price,
        "limit_target": price,
    }


def action(verdict, action_id, legs, kind="open", revision=REVISION, underlying=None):
    ticker = underlying or legs[0]["ticker"]
    return {
        "action_id": action_id,
        "revision": revision,
        "verdict": verdict,
        "underlying": ticker,
        "ticket": {"kind": kind, "legs": legs},
    }


def candidate(ticker, right, strike, expiration, contracts=1, **extra):
    return {
        "ticker": ticker,
        "option_type": right,
        "strike": strike,
        "expiration": expiration,
        "copy_eligible": True,
        "recommended_contracts": contracts,
        **extra,
    }


def snapshot(actions, *, lanes=None, ticker="AAPL", scanned=2, total=2, status="ready", preset=None):
    lanes = lanes or {}
    return {
        "run": {
            "run_id": RUN_ID,
            "status": status,
            "quote_fetched_at": {ticker: (NOW_UTC - timedelta(seconds=30)).isoformat()},
            "max_tradeable_age_sec": 300,
            "coverage_scanned": scanned,
            "coverage_total": total,
            "coverage_complete": total > 0 and scanned >= total,
        },
        "signals": lanes.get("signals", []),
        "csp_picks": lanes.get("csp_picks", []),
        "cc_decisions": lanes.get("cc_decisions", []),
        "roll_candidates": lanes.get("roll_candidates", []),
        "next_actions": actions,
        "preset": preset or {},
    }


@pytest.fixture
def ledger(tmp_path):
    return ExecutionLedger(tmp_path / "execution.db")


@pytest.fixture
def broker():
    return FakeBroker()


def engine(broker, ledger, *, limits=None, quotes=None, positions_fetcher=None):
    return ExecutionEngine(
        broker=broker,
        ledger=ledger,
        limits=limits,
        fetch_quote=quotes,
        fetch_positions=positions_fetcher,
    )


def run(engine_instance, view, *, now_et=DAY_ET):
    return engine_instance.run_once(view, now_et=now_et, now_utc=now_et.astimezone(timezone.utc))


def records(ledger, leg_role=None):
    rows = ledger.list_recent_orders(ENV, ACCOUNT, limit=50)
    return [row for row in rows if leg_role is None or row.leg_role == leg_role]


# --------------------------------------------------------------------------- #
# Contract surface and risk limits
# --------------------------------------------------------------------------- #
def test_public_constants_match_the_contract():
    assert EXECUTION_MODES == ("exits_only", "approved_queue", "full_auto")
    assert EXIT_VERDICTS == ("CLOSE", "TAKE_PROFIT", "ROLL")
    assert OPEN_VERDICTS == ("SELL_CALL", "SELL_REPAIR_CALL", "DEPLOY_CASH")


def test_risk_limit_defaults_and_outcome_payloads():
    limits = RiskLimits()
    assert limits.mode == "exits_only"
    assert (limits.max_contracts_per_order, limits.max_orders_per_day) == (5, 10)
    assert limits.max_daily_notional == 50_000.0
    assert (limits.max_slippage_pct, limits.max_spread_pct) == (0.05, 0.25)
    assert limits.require_rth is True and limits.allow_leveraged_etf_opens is False
    assert "SOXL" in limits.leveraged_etf_tickers and limits.allowed_open_tickers is None

    outcome = ActionOutcome("act", "rev", "CLOSE", "AAPL", "submitted", "ok", order_id="ord-1")
    assert outcome.to_dict()["leg_role"] == "single"
    report = CycleReport("completed", "fine", outcomes=[outcome])
    payload = report.to_dict()
    assert payload["status"] == "completed" and payload["outcomes"][0]["action_id"] == "act"


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "yolo"},
        {"max_contracts_per_order": 0},
        {"max_orders_per_day": -1},
        {"max_daily_notional": 0},
        {"max_slippage_pct": 1.5},
        {"max_spread_pct": -0.1},
        {"min_roll_net_credit": -1},
        {"max_consecutive_errors": 0},
        {"require_rth": "yes"},
        {"leveraged_etf_tickers": ("",)},
        {"allowed_open_tickers": "AAPL"},
    ],
)
def test_risk_limits_reject_invalid_values(overrides):
    with pytest.raises(ValueError):
        RiskLimits(**overrides)


def test_risk_limits_normalize_ticker_lists():
    limits = RiskLimits(allowed_open_tickers=["aapl"], leveraged_etf_tickers=["soxl"])
    assert limits.allowed_open_tickers == ("AAPL",)
    assert limits.leveraged_etf_tickers == ("SOXL",)


def test_find_run_contract_matches_across_lanes():
    view = {
        "signals": [],
        "csp_picks": [candidate("AAPL", "PUT", 150.0, PUT_EXP)],
        "cc_decisions": [],
        "roll_candidates": [],
    }
    found, lane = find_run_contract(view, "AAPL", "PUT", "2026-11-20", 150.0)
    assert found["strike"] == 150.0 and lane == "csp_picks"
    assert find_run_contract(view, "AAPL", "PUT", "2026-11-20", 149.0) == (None, None)


# --------------------------------------------------------------------------- #
# Kill switch and reconciliation
# --------------------------------------------------------------------------- #
def test_tripped_kill_switch_blocks_the_cycle_without_broker_calls(broker, ledger):
    ledger.trip_kill_switch(ENV, ACCOUNT, "owner stopped the desk")
    view = snapshot([action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, side="BUY")], kind="close")])
    report = run(engine(broker, ledger), view)

    assert report.status == "killed" and report.killed is True
    assert "owner stopped the desk" in report.reason
    assert broker.submitted == [] and broker.combos == [] and broker.cancel_all == 0
    assert broker.list_calls == 0


def test_kill_switch_tripped_mid_cycle_stops_remaining_actions(broker, ledger, monkeypatch):
    view = snapshot(
        [
            action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, side="BUY")], kind="close"),
            action("CLOSE", "MSFT:PUT:100", [leg("MSFT", "PUT", 100.0, PUT_EXP, side="BUY")], kind="close"),
        ]
    )
    executor = engine(broker, ledger)
    dispatched = []

    def dispatch(_view, act, _cycle):
        dispatched.append(act["action_id"])
        ledger.trip_kill_switch(ENV, ACCOUNT, "mid-cycle")
        return []

    monkeypatch.setattr(executor, "_dispatch", dispatch)
    report = run(executor, view)

    assert report.status == "halted" and report.killed is True
    assert len(dispatched) == 1


def test_reconciliation_updates_active_orders(ledger, broker):
    intent, created = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id=RUN_ID,
        action_id="act-1",
        revision=REVISION,
        verdict="CLOSE",
        ticker="AAPL",
        contract_code=format_us_option_code("AAPL", "PUT", PUT_EXP, 150.0),
        side="BUY",
        qty=2,
        limit_price=0.45,
        notional=90.0,
        trading_day="2026-10-26",
    )
    assert created is True
    intent = ledger.transition(intent.intent_key, "SUBMITTING")
    intent = ledger.transition(intent.intent_key, "WORKING", broker_order_id="ord-9")
    broker.orders["ord-9"] = BrokerOrder(
        order_id="ord-9",
        contract_code=intent.contract_code,
        side="BUY",
        qty=2,
        filled_qty=1,
        price=0.45,
        avg_fill_price=0.44,
        status="PARTIAL",
    )

    reconciled, killed = engine(broker, ledger).reconcile_orders()

    assert (reconciled, killed) == (1, False)
    stored = ledger.get_order(intent.intent_key)
    assert stored.state == "PARTIAL" and stored.filled_qty == 1 and stored.avg_fill_price == 0.44


def test_submitting_order_without_broker_id_trips_the_kill_switch(ledger, broker):
    intent, _ = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id=RUN_ID,
        action_id="act-1",
        revision=REVISION,
        verdict="CLOSE",
        ticker="AAPL",
        contract_code=format_us_option_code("AAPL", "PUT", PUT_EXP, 150.0),
        side="BUY",
        qty=1,
        limit_price=0.45,
        notional=45.0,
        trading_day="2026-10-26",
    )
    ledger.transition(intent.intent_key, "SUBMITTING")

    reconciled, killed = engine(broker, ledger).reconcile_orders()

    assert (reconciled, killed) == (0, True)
    assert ledger.get_order(intent.intent_key).state == "UNKNOWN"
    control = ledger.get_control_state(ENV, ACCOUNT)
    assert control["killed"] is True
    assert control["kill_reason"] == "unreconciled order in ambiguous state"


def test_unknown_broker_order_trips_the_kill_switch(ledger, broker):
    intent, _ = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id=RUN_ID,
        action_id="act-2",
        revision=REVISION,
        verdict="CLOSE",
        ticker="AAPL",
        contract_code=format_us_option_code("AAPL", "PUT", PUT_EXP, 150.0),
        side="BUY",
        qty=1,
        limit_price=0.45,
        notional=45.0,
        trading_day="2026-10-26",
    )
    ledger.transition(intent.intent_key, "WORKING", broker_order_id="ord-gone")

    _, killed = engine(broker, ledger).reconcile_orders()

    assert killed is True
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is True


def test_open_order_query_failure_counts_towards_the_breaker(ledger, broker):
    broker.list_error = RuntimeError("opend down")
    executor = engine(broker, ledger, limits=RiskLimits(max_consecutive_errors=2))

    assert executor.reconcile_orders() == (0, False)
    assert ledger.get_control_state(ENV, ACCOUNT)["consecutive_errors"] == 1
    assert executor.reconcile_orders() == (0, True)
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is True


def test_reconciled_ambiguity_stops_the_cycle_before_submitting(broker, ledger):
    intent, _ = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id=RUN_ID,
        action_id="act-3",
        revision=REVISION,
        verdict="CLOSE",
        ticker="AAPL",
        contract_code=format_us_option_code("AAPL", "PUT", PUT_EXP, 150.0),
        side="BUY",
        qty=1,
        limit_price=0.45,
        notional=45.0,
        trading_day="2026-10-26",
    )
    ledger.transition(intent.intent_key, "SUBMITTING")
    view = snapshot([action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, side="BUY")], kind="close")])

    report = run(engine(broker, ledger), view)

    assert report.status == "killed" and report.killed is True
    assert broker.submitted == []


# --------------------------------------------------------------------------- #
# Cycle gating
# --------------------------------------------------------------------------- #
def test_non_rth_session_skips_the_cycle(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, 0.40)])
    executor = engine(
        broker, ledger, quotes=quotes, positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)]))
    )
    view = snapshot(
        [action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close")]
    )

    report = run(executor, view, now_et=datetime(2026, 10, 26, 20, 0, tzinfo=MARKET_TIMEZONE))

    assert report.status == "skipped"
    assert report.reason == "market session is not open"
    assert broker.submitted == []


def test_incomplete_coverage_skips_the_cycle(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, 0.40)])
    executor = engine(
        broker, ledger, quotes=quotes, positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)]))
    )
    view = snapshot(
        [action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close")],
        scanned=1,
        total=3,
    )

    report = run(executor, view)

    assert report.status == "skipped"
    assert "partial coverage" in report.reason
    assert broker.submitted == []


def test_missing_snapshot_skips_the_cycle(broker, ledger):
    report = run(engine(broker, ledger), None)
    assert report.status == "skipped" and report.reason == "no published run snapshot to execute"


# --------------------------------------------------------------------------- #
# Exits
# --------------------------------------------------------------------------- #
def close_setup(broker, ledger, *, ask=0.40, quantity=1, held=None, limits=None):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, ask)])
    held = quantity if held is None else held
    executor = engine(
        broker,
        ledger,
        limits=limits,
        quotes=quotes,
        positions_fetcher=positions(position_rows(puts=[(150.0, held, PUT_EXP)])),
    )
    view = snapshot(
        [
            action(
                "CLOSE",
                "AAPL:PUT:150",
                [leg("AAPL", "PUT", 150.0, PUT_EXP, quantity, price=ask, side="BUY")],
                kind="close",
            )
        ]
    )
    return executor, view


def test_exits_only_executes_the_close_and_skips_opens(broker, ledger):
    quotes = Quotes(
        [("AAPL", "PUT", 150.0, 0.30, 0.40), ("AAPL", "CALL", 160.0, 1.20, 1.30), ("AAPL", "PUT", 140.0, 1.10, 1.20)]
    )
    executor = engine(
        broker,
        ledger,
        quotes=quotes,
        positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)], shares=300)),
    )
    view = snapshot(
        [
            action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
            action(
                "SELL_CALL", "AAPL:SHARES_FREE", [leg("AAPL", "CALL", 160.0, CALL_EXP, price=1.20)], underlying="AAPL"
            ),
            action("DEPLOY_CASH", "CASH", [leg("AAPL", "PUT", 140.0, PUT_EXP, price=1.10)], underlying="CASH"),
        ],
        lanes={"cc_decisions": [candidate("AAPL", "CALL", 160.0, CALL_EXP, 3, security_type="STK")]},
    )

    report = run(executor, view)

    assert report.status == "completed"
    statuses = {outcome.verdict: outcome.status for outcome in report.outcomes}
    assert statuses == {"CLOSE": "submitted", "SELL_CALL": "skipped", "DEPLOY_CASH": "skipped"}
    assert report.submitted == 1 and report.skipped == 2
    assert [req.side for req in broker.submitted] == ["BUY"]
    stored = records(ledger)
    assert stored[0].state == "WORKING" and stored[0].broker_order_id == "ord-1"
    assert stored[0].verdict == "CLOSE"


def test_close_is_blocked_when_the_short_position_changed(broker, ledger):
    executor, view = close_setup(broker, ledger, quantity=2, held=1)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "short position changed" in report.outcomes[0].reason
    assert broker.submitted == []


def test_close_is_blocked_when_the_live_ask_breaks_the_slippage_cap(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, 0.60)])
    executor = engine(
        broker, ledger, quotes=quotes, positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)]))
    )
    view = snapshot(
        [action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close")]
    )

    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "slippage cap" in report.outcomes[0].reason
    assert broker.submitted == []


def test_stale_broker_quote_blocks_the_close(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, 0.40)], age_sec=3_600)
    executor = engine(
        broker, ledger, quotes=quotes, positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)]))
    )
    view = snapshot(
        [action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close")]
    )

    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "stale" in report.outcomes[0].reason.lower()
    assert broker.submitted == []


def test_take_profit_executes_through_the_same_exit_path(broker, ledger):
    quotes = Quotes([("AAPL", "CALL", 160.0, 0.20, 0.30)])
    executor = engine(
        broker,
        ledger,
        quotes=quotes,
        positions_fetcher=positions(position_rows(calls=[(160.0, 1, CALL_EXP)], shares=300)),
    )
    view = snapshot(
        [
            action(
                "TAKE_PROFIT",
                "AAPL:CALL:160",
                [leg("AAPL", "CALL", 160.0, CALL_EXP, price=0.30, side="BUY")],
                kind="close",
            )
        ]
    )

    report = run(executor, view)

    assert report.outcomes[0].verdict == "TAKE_PROFIT"
    assert report.outcomes[0].status == "submitted"
    assert broker.submitted[0].contract_code == format_us_option_code("AAPL", "CALL", CALL_EXP, 160.0)


def repair_setup(broker, ledger, *, basis, event_tier=None, earnings_date=None):
    quotes = Quotes([("AAPL", "CALL", 160.0, 1.20, 1.30)])
    executor = engine(
        broker,
        ledger,
        limits=RiskLimits(mode="full_auto"),
        quotes=quotes,
        positions_fetcher=positions(position_rows(calls=[(155.0, 1, CALL_EXP)], shares=300, basis=basis)),
    )
    contract = candidate("AAPL", "CALL", 160.0, CALL_EXP, 2, security_type="STK")
    contract.update(**{"event_tier": event_tier, "earnings_date": earnings_date})
    view = snapshot(
        [action("SELL_REPAIR_CALL", "AAPL:SHARES_FREE", [leg("AAPL", "CALL", 160.0, CALL_EXP, 1, price=1.20)])],
        lanes={"cc_decisions": [contract]},
    )
    return executor, view


def test_repair_call_is_blocked_without_proven_event_safe_earnings(broker, ledger):
    executor, view = repair_setup(broker, ledger, basis=170.0)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "earnings" in report.outcomes[0].reason
    assert broker.submitted == []


def test_repair_call_is_submitted_when_the_repair_gates_still_pass(broker, ledger):
    executor, view = repair_setup(broker, ledger, basis=170.0, event_tier="event_safe", earnings_date="2027-01-15")
    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert broker.submitted[0].qty == 1


def test_dry_run_broker_results_are_flagged_as_dry_run(ledger):
    dry = FakeBroker(dry_run=True)
    executor, view = close_setup(dry, ledger)
    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert report.outcomes[0].dry_run is True


def test_dry_run_rows_are_tagged_and_never_reconciled_or_cancelled(ledger):
    dry = FakeBroker(dry_run=True)
    executor, view = close_setup(dry, ledger)
    assert run(executor, view).submitted == 1

    stored = records(ledger)[0]
    assert stored.dry_run is True and stored.state == "WORKING"
    assert (stored.broker_order_id or "").startswith("DRYRUN-")

    reconciled, killed = executor.reconcile_orders()
    assert (reconciled, killed) == (0, False)
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is False
    assert ledger.daily_stats(ENV, ACCOUNT, DAY_ET.strftime("%Y-%m-%d")) == {"order_count": 0, "notional": 0.0}

    executor._cancel_ledger_orders()
    assert dry.cancelled == []


# --------------------------------------------------------------------------- #
# Idempotency
# --------------------------------------------------------------------------- #
def test_running_the_same_snapshot_twice_submits_once(broker, ledger):
    executor, view = close_setup(broker, ledger)

    first = run(executor, view)
    second = run(executor, view)

    assert first.submitted == 1
    assert second.submitted == 0
    assert second.outcomes[0].status == "skipped"
    assert second.reconciled == 1
    assert len(broker.submitted) == 1
    assert len(records(ledger)) == 1


def test_reserved_intent_still_blocks_a_resubmit_after_cancellation(broker, ledger):
    executor, view = close_setup(broker, ledger)
    run(executor, view)
    stored = records(ledger)[0]
    ledger.transition(stored.intent_key, "CANCELLED")
    broker.open_orders.clear()

    report = run(executor, view)

    assert report.outcomes[0].status == "skipped"
    assert report.outcomes[0].reason == "intent already reserved for this revision"
    assert len(broker.submitted) == 1


# --------------------------------------------------------------------------- #
# Opens: modes, approvals, and capital gates
# --------------------------------------------------------------------------- #
def open_setup(
    broker,
    ledger,
    *,
    verdict="SELL_CALL",
    ticker="AAPL",
    right="CALL",
    strike=160.0,
    qty=1,
    bid=1.20,
    ask=1.30,
    limits=None,
    shares=300,
    cash=40_000.0,
    price=None,
):
    quotes = Quotes([(ticker, right, strike, bid, ask)])
    executor = engine(
        broker,
        ledger,
        limits=limits,
        quotes=quotes,
        positions_fetcher=positions(position_rows(shares=shares), cash=cash),
    )
    contract = candidate(ticker, right, strike, CALL_EXP if right == "CALL" else PUT_EXP, 3, security_type="STK")
    lane = "cc_decisions" if right == "CALL" else "csp_picks"
    view = snapshot(
        [
            action(
                verdict, f"{ticker}:OPEN", [leg(ticker, right, strike, contract["expiration"], qty, price=price or bid)]
            )
        ],
        lanes={lane: [contract]},
        ticker=ticker,
    )
    return executor, view


def test_approved_queue_blocks_unapproved_opens(broker, ledger):
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="approved_queue"))
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert report.outcomes[0].reason == "open is not approved for this action revision"
    assert broker.submitted == []


def test_approved_queue_blocks_a_stale_approval_revision(broker, ledger):
    ledger.approve_action(ENV, ACCOUNT, "AAPL:OPEN", revision="other-rev")
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="approved_queue"))
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert broker.submitted == []


def test_approved_queue_submits_and_caps_contracts(broker, ledger):
    ledger.approve_action(ENV, ACCOUNT, "AAPL:OPEN", revision=REVISION, max_contracts=1)
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="approved_queue"), qty=3)
    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert broker.submitted[0].qty == 1
    assert records(ledger)[0].qty == 1


def test_full_auto_executes_the_open_without_approval(broker, ledger):
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="full_auto"))
    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert broker.submitted[0].side == "SELL" and broker.submitted[0].limit_price == 1.20


def test_full_auto_blocks_leveraged_etf_opens_by_default(broker, ledger):
    executor, view = open_setup(
        broker,
        ledger,
        verdict="DEPLOY_CASH",
        ticker="SOXL",
        right="PUT",
        strike=50.0,
        bid=1.10,
        ask=1.20,
        limits=RiskLimits(mode="full_auto"),
        shares=0,
    )
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "leveraged ETF" in report.outcomes[0].reason
    assert broker.submitted == []


def test_full_auto_allows_a_leveraged_etf_when_explicitly_enabled(broker, ledger):
    executor, view = open_setup(
        broker,
        ledger,
        verdict="DEPLOY_CASH",
        ticker="SOXL",
        right="PUT",
        strike=50.0,
        bid=1.10,
        ask=1.20,
        limits=RiskLimits(mode="full_auto", allow_leveraged_etf_opens=True),
        shares=0,
    )
    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"


def test_full_auto_enforces_the_allowed_open_ticker_list(broker, ledger):
    blocked_executor, view = open_setup(
        broker, ledger, limits=RiskLimits(mode="full_auto", allowed_open_tickers=("MSFT",))
    )
    blocked = run(blocked_executor, view)
    assert blocked.outcomes[0].status == "blocked"
    assert "allowed open ticker list" in blocked.outcomes[0].reason

    allowed_executor, view = open_setup(
        broker, ledger, limits=RiskLimits(mode="full_auto", allowed_open_tickers=("AAPL",))
    )
    allowed = run(allowed_executor, view)
    assert allowed.outcomes[0].status == "submitted"


def test_deploy_cash_decrements_the_remaining_cash_budget(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 100.0, 1.10, 1.20), ("AAPL", "PUT", 150.0, 1.10, 1.20)])
    executor = engine(
        broker,
        ledger,
        limits=RiskLimits(mode="full_auto"),
        quotes=quotes,
        positions_fetcher=positions(position_rows(), cash=20_000.0),
    )
    view = snapshot(
        [
            action(
                "DEPLOY_CASH",
                "CASH",
                [
                    leg("AAPL", "PUT", 100.0, PUT_EXP, price=1.10),
                    leg("AAPL", "PUT", 150.0, PUT_EXP, price=1.10),
                ],
                underlying="CASH",
            )
        ]
    )

    report = run(executor, view)

    assert [outcome.status for outcome in report.outcomes] == ["submitted", "blocked"]
    assert "only 10000.00 is available" in report.outcomes[1].reason
    assert len(broker.submitted) == 1
    assert all(":" in record.action_id for record in records(ledger))


def test_full_auto_enforces_the_spread_cap(broker, ledger):
    executor, view = open_setup(broker, ledger, bid=1.00, ask=1.60, limits=RiskLimits(mode="full_auto"), price=1.00)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "spread" in report.outcomes[0].reason
    assert broker.submitted == []


def test_full_auto_enforces_the_slippage_floor(broker, ledger):
    executor, view = open_setup(broker, ledger, bid=1.50, ask=1.60, limits=RiskLimits(mode="full_auto"), price=2.00)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "slippage floor" in report.outcomes[0].reason
    assert broker.submitted == []


def test_full_auto_enforces_max_contracts_per_order(broker, ledger):
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="full_auto"), qty=6, shares=600)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "max_contracts_per_order" in report.outcomes[0].reason
    assert broker.submitted == []


def test_opens_need_covering_shares(broker, ledger):
    executor, view = open_setup(broker, ledger, limits=RiskLimits(mode="full_auto"), qty=2, shares=100)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "free share lot" in report.outcomes[0].reason
    assert broker.submitted == []


def test_full_auto_enforces_the_daily_order_limit(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, 0.40), ("AAPL", "PUT", 145.0, 0.30, 0.40)])
    executor = engine(
        broker,
        ledger,
        limits=RiskLimits(max_orders_per_day=1),
        quotes=quotes,
        positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP), (145.0, 1, PUT_EXP)])),
    )
    view = snapshot(
        [
            action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
            action("CLOSE", "AAPL:PUT:145", [leg("AAPL", "PUT", 145.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
        ]
    )

    report = run(executor, view)

    assert [outcome.status for outcome in report.outcomes] == ["submitted", "blocked"]
    assert "daily order limit" in report.outcomes[1].reason
    assert len(broker.submitted) == 1


def test_full_auto_enforces_the_daily_notional_limit(broker, ledger):
    quotes = Quotes([("AAPL", "PUT", 150.0, 1.10, 1.20)])
    executor = engine(
        broker,
        ledger,
        limits=RiskLimits(mode="full_auto", max_daily_notional=1_000.0),
        quotes=quotes,
        positions_fetcher=positions(position_rows(), cash=40_000.0),
    )
    view = snapshot([action("DEPLOY_CASH", "CASH", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=1.10)])], ticker="CASH")

    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "daily budget" in report.outcomes[0].reason
    assert broker.submitted == []


# --------------------------------------------------------------------------- #
# Rolls
# --------------------------------------------------------------------------- #
def roll_setup(
    broker,
    ledger,
    *,
    combo=False,
    close_ask=0.40,
    open_bid=1.20,
    open_ask=1.30,
    open_price=None,
    limits=None,
    cash=40_000.0,
):
    broker.combo = combo
    quotes = Quotes([("AAPL", "PUT", 150.0, 0.30, close_ask), ("AAPL", "PUT", 145.0, open_bid, open_ask)])
    executor = engine(
        broker,
        ledger,
        limits=limits,
        quotes=quotes,
        positions_fetcher=positions(position_rows(puts=[(150.0, 1, PUT_EXP)]), cash=cash),
    )
    view = snapshot(
        [
            action(
                "ROLL",
                "AAPL:PUT:150",
                [
                    leg("AAPL", "PUT", 150.0, PUT_EXP, price=close_ask, side="BUY"),
                    leg("AAPL", "PUT", 145.0, CALL_EXP, price=open_price if open_price is not None else open_bid),
                ],
                kind="roll",
            )
        ],
        lanes={"roll_candidates": [candidate("AAPL", "PUT", 145.0, CALL_EXP, 1)]},
    )
    return executor, view


def roll_key(action_id="AAPL:PUT:150", role="roll_close"):
    return make_intent_key(ENV, ACCOUNT, RUN_ID, action_id, REVISION, role)


def test_legged_roll_cycle_one_submits_only_the_closing_leg(broker, ledger):
    executor, view = roll_setup(broker, ledger)

    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert report.outcomes[0].leg_role == "roll_close"
    assert [req.side for req in broker.submitted] == ["BUY"]
    stored = ledger.get_order(roll_key())
    assert stored.leg_role == "roll_close" and stored.state == "WORKING"
    assert ledger.get_order(roll_key(role="roll_open")) is None


def test_legged_roll_waits_while_the_close_is_working(broker, ledger):
    executor, view = roll_setup(broker, ledger)
    run(executor, view)

    report = run(executor, view)

    assert report.outcomes[0].status == "waiting"
    assert "waiting for the roll close leg" in report.outcomes[0].reason
    assert len(broker.submitted) == 1


def test_legged_roll_opens_after_the_close_fills(broker, ledger):
    executor, view = roll_setup(broker, ledger)
    run(executor, view)
    ledger.transition(roll_key(), "FILLED", filled_qty=1, avg_fill_price=0.40)
    broker.open_orders.clear()

    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert report.outcomes[0].leg_role == "roll_open"
    assert [req.side for req in broker.submitted] == ["BUY", "SELL"]
    assert broker.submitted[1].limit_price == 1.20
    stored = ledger.get_order(roll_key(role="roll_open"))
    assert stored.state == "WORKING" and stored.verdict == "ROLL"


def test_legged_roll_never_opens_after_a_cancelled_close(broker, ledger):
    executor, view = roll_setup(broker, ledger)
    run(executor, view)
    ledger.transition(roll_key(), "CANCELLED")
    broker.open_orders.clear()

    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "open leg suppressed" in report.outcomes[0].reason
    assert len(broker.submitted) == 1


def test_legged_roll_blocks_the_open_when_the_credit_vanishes(broker, ledger):
    executor, view = roll_setup(broker, ledger, limits=RiskLimits(min_roll_net_credit=0.5))
    run(executor, view)
    ledger.transition(roll_key(), "FILLED", filled_qty=1, avg_fill_price=0.80)
    broker.open_orders.clear()

    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert report.outcomes[0].leg_role == "roll_open"
    assert "roll credit after the close fill" in report.outcomes[0].reason
    assert len(broker.submitted) == 1


def test_legged_roll_enforces_the_minimum_net_credit(broker, ledger):
    executor, view = roll_setup(broker, ledger, limits=RiskLimits(min_roll_net_credit=2.0))
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert "projected roll net credit" in report.outcomes[0].reason
    assert broker.submitted == []


def test_combo_roll_submits_one_combo_order(broker, ledger):
    executor, view = roll_setup(broker, ledger, combo=True)

    report = run(executor, view)

    assert report.outcomes[0].status == "submitted"
    assert report.outcomes[0].leg_role == "roll_combo"
    assert broker.submitted == [] and len(broker.combos) == 1
    combo = broker.combos[0]
    assert [combo_leg.side for combo_leg in combo.legs] == ["BUY", "SELL"]
    assert combo.net_limit_price == pytest.approx(0.80)
    assert ledger.get_order(roll_key(role="roll_combo")).state == "WORKING"


def test_combo_roll_is_blocked_when_it_no_longer_pays_a_credit(broker, ledger):
    executor, view = roll_setup(broker, ledger, combo=True, close_ask=1.20, open_bid=1.20, open_price=1.20)
    report = run(executor, view)

    assert report.outcomes[0].status == "blocked"
    assert broker.combos == []


# --------------------------------------------------------------------------- #
# Circuit breaker
# --------------------------------------------------------------------------- #
def test_consecutive_errors_halt_the_cycle_and_cancel_working_orders(broker, ledger):
    existing, _ = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id="prior-run",
        action_id="PRIOR:PUT:100",
        revision="r0",
        verdict="CLOSE",
        ticker="AAPL",
        contract_code=format_us_option_code("AAPL", "PUT", PUT_EXP, 100.0),
        side="BUY",
        qty=1,
        limit_price=0.25,
        notional=25.0,
        trading_day="2026-10-25",
    )
    ledger.transition(existing.intent_key, "WORKING", broker_order_id="DESK-WORKING-1")
    broker.open_orders.append(
        BrokerOrder(
            order_id="DESK-WORKING-1",
            contract_code=existing.contract_code,
            side="BUY",
            qty=1,
            filled_qty=0,
            price=0.25,
            avg_fill_price=None,
            status="WORKING",
        )
    )
    broker.reject = True
    quotes = Quotes(
        [("AAPL", "PUT", 150.0, 0.30, 0.40), ("AAPL", "PUT", 145.0, 0.30, 0.40), ("AAPL", "PUT", 140.0, 0.30, 0.40)]
    )
    executor = engine(
        broker,
        ledger,
        limits=RiskLimits(max_consecutive_errors=3),
        quotes=quotes,
        positions_fetcher=positions(
            position_rows(puts=[(150.0, 1, PUT_EXP), (145.0, 1, PUT_EXP), (140.0, 1, PUT_EXP)])
        ),
    )
    view = snapshot(
        [
            action("CLOSE", "AAPL:PUT:150", [leg("AAPL", "PUT", 150.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
            action("CLOSE", "AAPL:PUT:145", [leg("AAPL", "PUT", 145.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
            action("CLOSE", "AAPL:PUT:140", [leg("AAPL", "PUT", 140.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
            action("CLOSE", "AAPL:PUT:135", [leg("AAPL", "PUT", 135.0, PUT_EXP, price=0.40, side="BUY")], kind="close"),
        ]
    )

    report = run(executor, view)

    assert report.status == "halted" and report.killed is True
    assert report.errors == 3 and len(report.outcomes) == 3
    assert broker.cancelled == ["DESK-WORKING-1"]
    assert broker.cancel_all == 0
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is True
    assert all(record.state == "REJECTED" for record in records(ledger) if record.run_id == RUN_ID)


def test_broker_exception_parks_the_order_as_unknown(broker, ledger):
    broker.place_error = RuntimeError("socket reset mid submit")
    executor, view = close_setup(broker, ledger)

    report = run(executor, view)

    assert report.outcomes[0].status == "error"
    stored = records(ledger)[0]
    assert stored.state == "UNKNOWN" and "socket reset" in stored.error
    assert report.status == "completed"


def test_ambiguous_broker_ok_without_order_id_trips_kill_switch(broker, ledger):
    broker.place_limit_order = lambda _req: OrderSubmitResult(ok=True, order_id=None, status="UNKNOWN")
    executor, view = close_setup(broker, ledger)

    report = run(executor, view)

    assert report.status == "halted" and report.killed is True
    assert broker.cancel_all == 0
    assert records(ledger)[0].state == "UNKNOWN"
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is True


def test_combo_roll_enforces_cash_coverage_and_daily_notional(broker, ledger):
    executor, view = roll_setup(broker, ledger, combo=True, cash=1_000.0)
    report = run(executor, view)
    assert report.outcomes[0].status == "blocked"
    assert "cash-secured put needs" in report.outcomes[0].reason
    assert broker.combos == []

    executor_cap, view_cap = roll_setup(
        broker, ledger, combo=True, cash=40_000.0, limits=RiskLimits(max_daily_notional=10_000.0)
    )
    report_cap = run(executor_cap, view_cap)
    assert report_cap.outcomes[0].status == "blocked"
    assert "daily budget" in report_cap.outcomes[0].reason
    assert broker.combos == []


def test_dispatch_exception_is_contained_and_recorded(broker, ledger, monkeypatch):
    executor, view = close_setup(broker, ledger)
    monkeypatch.setattr(executor, "_dispatch", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    report = run(executor, view)
    assert report.status == "completed"
    assert report.errors == 1
    assert report.outcomes[0].status == "error"
    assert "dispatch error" in report.outcomes[0].reason


# --------------------------------------------------------------------------- #
# Isolation from the Moomoo SDK
# --------------------------------------------------------------------------- #
def test_engine_never_imports_or_names_a_forbidden_sdk_member():
    source = ENGINE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(ENGINE_PATH))
    forbidden = set(FORBIDDEN_SDK_MEMBERS)
    findings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            findings.append(f"attribute .{node.attr} at line {node.lineno}")
        if isinstance(node, ast.Name) and node.id in forbidden:
            findings.append(f"name {node.id} at line {node.lineno}")
        if isinstance(node, ast.Import):
            findings.extend(alias.name for alias in node.names if alias.name.split(".")[0] == "moomoo")
        if isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "moomoo":
                findings.append(f"from {node.module} at line {node.lineno}")
            findings.extend(alias.name for alias in node.names if alias.name in forbidden)
    assert findings == []
