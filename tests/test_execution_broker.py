"""Focused tests for the isolated Moomoo execution broker and SIMULATE probe.

The fake SDK context records every call so the tests can prove the dry-run and
SIMULATE paths never touch an order or unlock member, and that a REAL PIN never
leaves the broker.
"""

from __future__ import annotations

import ast
import math
from pathlib import Path

import pandas as pd
import pytest

from execution.broker import (
    ComboLeg,
    ComboOrderRequest,
    ExecutionBrokerProtocol,
    MoomooExecutionBroker,
    OrderRequest,
    format_us_option_code,
    normalize_moomoo_order_status,
)
from execution.probe import run_simulate_probe

try:
    from moomoo import RET_ERROR, RET_OK
except ImportError:  # pragma: no cover - SDK installed in the locked env
    RET_OK, RET_ERROR = 0, -1

REPO_ROOT = Path(__file__).resolve().parent.parent
ORDER_COLUMNS = [
    "order_id",
    "code",
    "trd_side",
    "order_status",
    "qty",
    "price",
    "dealt_qty",
    "dealt_avg_price",
    "updated_time",
]
SAMPLE_CODE = "US.AAPL260918P150000"
# Synthetic trade PIN for the scrub assertions below. Never a real credential:
# production reads the PIN from MOOMOO_TRADE_PIN_FILE or getpass, and has no default.
SAMPLE_PIN = "135791"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeTradeContext:
    """Minimal SDK trade-context stand-in that records every call."""

    def __init__(self, accounts=None, orders=None, unlock_response=None, overrides=None):
        self.accounts = list(accounts or [])
        self.orders = list(orders or [])
        self.unlock_response = unlock_response if unlock_response is not None else (RET_OK, None)
        self.overrides = dict(overrides or {})
        self.calls: list[tuple[str, tuple, dict]] = []
        self.closed = False
        self._next_order_id = 1000

    # -- recording ---------------------------------------------------------- #
    def _record(self, name, args, kwargs, default=None):
        self.calls.append((name, args, dict(kwargs)))
        override = self.overrides.get(name)
        if override is not None:
            return override(*args, **kwargs)
        return default() if callable(default) else default

    def names(self):
        return [name for name, _, _ in self.calls]

    def last(self, name):
        for called_name, args, kwargs in reversed(self.calls):
            if called_name == name:
                return name, args, kwargs
        raise AssertionError(f"{name} was never called; calls={self.names()}")

    def ops(self):
        return [args[0] for name, args, _ in self.calls if name == "modify_order"]

    # -- SDK surface -------------------------------------------------------- #
    def get_acc_list(self):
        return self._record(
            "get_acc_list",
            (),
            {},
            default=lambda: (RET_OK, pd.DataFrame(self.accounts)),
        )

    def order_list_query(self, **kwargs):
        return self._record(
            "order_list_query",
            (),
            kwargs,
            default=lambda: (RET_OK, pd.DataFrame(self.orders, columns=ORDER_COLUMNS)),
        )

    def unlock_trade(self, **kwargs):
        return self._record("unlock_trade", (), kwargs, default=self.unlock_response)

    def place_order(self, **kwargs):
        return self._record("place_order", (), kwargs, default=lambda: self._place(kwargs))

    def _place(self, kwargs):
        self._next_order_id += 1
        row = {
            "order_id": str(self._next_order_id),
            "code": kwargs.get("code"),
            "trd_side": kwargs.get("trd_side"),
            "order_status": "SUBMITTED",
            "qty": kwargs.get("qty"),
            "price": kwargs.get("price"),
            "dealt_qty": 0,
            "dealt_avg_price": 0.0,
            "updated_time": "2026-01-02 10:00:00",
        }
        self.orders.append(row)
        return RET_OK, pd.DataFrame([row], columns=ORDER_COLUMNS)

    def modify_order(self, modify_order_op, **kwargs):
        return self._record("modify_order", (modify_order_op,), kwargs, default=(RET_OK, None))

    def cancel_all_order(self, **kwargs):
        return self._record("cancel_all_order", (), kwargs, default=(RET_OK, None))

    def place_combo_order(self, combo_leg_list, price, qty, **kwargs):
        return self._record(
            "place_combo_order",
            (combo_leg_list, price, qty),
            kwargs,
            default=lambda: self._place_combo(),
        )

    def _place_combo(self):
        self._next_order_id += 1
        row = {"order_id": str(self._next_order_id), "order_status": "SUBMITTED"}
        return RET_OK, pd.DataFrame([row], columns=["order_id", "order_status"])

    def close(self):
        self.closed = True


def account(acc_id="1001", trd_env="SIMULATE"):
    return {"acc_id": acc_id, "trd_env": trd_env, "security_firm": "FUTUSECURITIES"}


def make_broker(ctx, **kwargs):
    kwargs.setdefault("env", "SIMULATE")
    kwargs.setdefault("dry_run", False)
    return MoomooExecutionBroker(context_factory=lambda *_: ctx, **kwargs)


def connected_broker(ctx, **kwargs):
    broker = make_broker(ctx, **kwargs)
    assert broker.connect() is True, broker.last_error
    return broker


def order(  # noqa: PLR0913 - test fixture builder
    order_id, status, *, dealt_qty=0, avg_price=0.0, side="BUY", qty=1, price=0.5
):
    return {
        "order_id": order_id,
        "code": SAMPLE_CODE,
        "trd_side": side,
        "order_status": status,
        "qty": qty,
        "price": price,
        "dealt_qty": dealt_qty,
        "dealt_avg_price": avg_price,
        "updated_time": "2026-01-02 10:00:00",
    }


# --------------------------------------------------------------------------- #
# Contract code formatting
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("AAPL", "PUT", "2026-09-18", 150.0), "US.AAPL260918P150000"),
        (("US.SPY", "C", "20261218", 550.5), "US.SPY261218C550500"),
        (("brk.b", "call", "2026-01-02", 1), "US.BRK.B260102C1000"),
        (("BRK-B", "call", "2026-01-02", 1), "US.BRK.B260102C1000"),
    ],
)
def test_format_us_option_code_valid(args, expected):
    assert format_us_option_code(*args) == expected


@pytest.mark.parametrize(
    "args",
    [
        ("", "PUT", "2026-09-18", 150.0),
        ("AA PL", "PUT", "2026-09-18", 150.0),
        ("AA1PL", "PUT", "2026-09-18", 150.0),
        ("AAPL", "STRADDLE", "2026-09-18", 150.0),
        ("AAPL", "PUT", "2026-13-01", 150.0),
        ("AAPL", "PUT", "18/09/2026", 150.0),
        ("AAPL", "PUT", "2026-09-18", 0),
        ("AAPL", "PUT", "2026-09-18", -1.0),
        ("AAPL", "PUT", "2026-09-18", math.inf),
        ("AAPL", "PUT", "2026-09-18", math.nan),
        ("AAPL", "PUT", "2026-09-18", 200000.0),
    ],
)
def test_format_us_option_code_rejects_invalid_input(args):
    with pytest.raises(ValueError):
        format_us_option_code(*args)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("FILLED_ALL", "FILLED"),
        ("FILLED_PART", "PARTIAL"),
        ("SUBMITTED", "WORKING"),
        ("SUBMITTING", "WORKING"),
        ("WAITING_SUBMIT", "WORKING"),
        ("UNSUBMITTED", "WORKING"),
        ("CANCELLED_ALL", "CANCELLED"),
        ("CANCELLED_PART", "CANCELLED"),
        ("DELETED", "CANCELLED"),
        ("DISABLED", "CANCELLED"),
        ("FAILED", "REJECTED"),
        ("SUBMIT_FAILED", "REJECTED"),
        ("TIMEOUT", "REJECTED"),
        ("CANCELLING_ALL", "WORKING"),
        ("CANCELLING_PART", "WORKING"),
        ("UNRECOGNIZED_STATUS", "UNKNOWN"),
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_normalize_moomoo_order_status(raw, expected):
    assert normalize_moomoo_order_status(raw) == expected


# --------------------------------------------------------------------------- #
# Construction gating
# --------------------------------------------------------------------------- #
def test_simulate_defaults_are_dry_run():
    broker = MoomooExecutionBroker()
    assert broker.env == "SIMULATE"
    assert broker.dry_run is True
    assert broker.supports_combo_orders() is False
    assert isinstance(broker, ExecutionBrokerProtocol)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"env": "REAL"},
        {"env": "REAL", "allow_real": True, "account_id": "5001"},
        {"env": "REAL", "confirm_real": True, "account_id": "5001"},
        {"env": "REAL", "allow_real": True, "confirm_real": True},
        {"env": "REAL", "allow_real": True, "confirm_real": True, "account_id": "   "},
        {"env": "LIVE"},
    ],
)
def test_construction_rejects_unsafe_real_configuration(kwargs):
    with pytest.raises(ValueError):
        MoomooExecutionBroker(**kwargs)


def test_real_live_execution_requires_pin_provider():
    with pytest.raises(ValueError, match="pin_provider"):
        MoomooExecutionBroker(
            env="REAL",
            account_id="5001",
            allow_real=True,
            confirm_real=True,
            dry_run=False,
        )


def test_real_dry_run_needs_no_pin_provider():
    broker = MoomooExecutionBroker(env="REAL", account_id="5001", allow_real=True, confirm_real=True)
    assert broker.env == "REAL"
    assert broker.dry_run is True


# --------------------------------------------------------------------------- #
# Account resolution
# --------------------------------------------------------------------------- #
def test_simulate_resolves_single_account():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = make_broker(ctx, account_id="")
    assert broker.connect() is True
    assert broker.account_id == "1001"
    assert broker.env == "SIMULATE"


def test_simulate_rejects_ambiguous_accounts():
    ctx = FakeTradeContext(accounts=[account("1001"), account("2002")])
    broker = make_broker(ctx, account_id="")
    assert broker.connect() is False
    assert "ambiguous" in (broker.last_error or "")
    assert ctx.closed is True


def test_simulate_rejects_empty_account_list():
    ctx = FakeTradeContext(accounts=[account("9001", "REAL")])
    broker = make_broker(ctx, account_id="")
    assert broker.connect() is False
    assert ctx.names() == ["get_acc_list"]


def test_simulate_matches_configured_account():
    ctx = FakeTradeContext(accounts=[account(1001), account("2002")])
    broker = make_broker(ctx, account_id="2002")
    assert broker.connect() is True
    assert broker.account_id == "2002"


def test_simulate_rejects_unknown_configured_account():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = make_broker(ctx, account_id="7777")
    assert broker.connect() is False
    assert "not found" in (broker.last_error or "")
    assert "7777" not in (broker.last_error or "")


def test_real_resolves_configured_account_not_first():
    ctx = FakeTradeContext(accounts=[account("9001", "REAL"), account("9002", "REAL")])
    broker = make_broker(
        ctx,
        env="REAL",
        account_id="9002",
        allow_real=True,
        confirm_real=True,
        dry_run=False,
        pin_provider=lambda: SAMPLE_PIN,
    )
    assert broker.connect() is True
    assert broker.account_id == "9002"
    assert "unlock_trade" not in ctx.names()


# --------------------------------------------------------------------------- #
# Dry run: validated, zero SDK order calls
# --------------------------------------------------------------------------- #
def test_dry_run_never_calls_order_or_unlock_members():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx, dry_run=True, enable_combo_orders=True)
    req = OrderRequest(contract_code=SAMPLE_CODE, side="BUY", qty=1, limit_price=0.01)
    combo = ComboOrderRequest(
        legs=(
            ComboLeg(contract_code=SAMPLE_CODE, side="SELL", qty=1),
            ComboLeg(contract_code="US.AAPL260918C00160000", side="BUY", qty=1),
        ),
        net_limit_price=0.05,
        qty=1,
    )

    results = [
        broker.place_limit_order(req),
        broker.modify_limit_order("A1", qty=1, limit_price=0.02),
        broker.cancel_limit_order("A1"),
        broker.cancel_all_orders(),
        broker.place_combo_limit_order(combo),
    ]

    assert all(result.ok and result.dry_run for result in results)
    assert all((result.order_id or "").startswith("DRYRUN-") for result in results)
    assert ctx.names() == ["get_acc_list"]


def test_dry_run_needs_no_connection():
    broker = MoomooExecutionBroker(dry_run=True, enable_combo_orders=True)
    result = broker.place_limit_order(OrderRequest(contract_code=SAMPLE_CODE, side="SELL", qty=2, limit_price=1.25))
    assert result.ok is True
    assert result.dry_run is True


@pytest.mark.parametrize(
    "req",
    [
        OrderRequest(contract_code="AAPL260918P00150000", side="BUY", qty=1, limit_price=0.01),
        OrderRequest(contract_code=SAMPLE_CODE, side="HOLD", qty=1, limit_price=0.01),
        OrderRequest(contract_code=SAMPLE_CODE, side="BUY", qty=0, limit_price=0.01),
        OrderRequest(contract_code=SAMPLE_CODE, side="BUY", qty=1, limit_price=0),
        OrderRequest(contract_code=SAMPLE_CODE, side="BUY", qty=1, limit_price=math.inf),
    ],
)
def test_dry_run_still_validates(req):
    broker = MoomooExecutionBroker(dry_run=True)
    with pytest.raises(ValueError):
        broker.place_limit_order(req)


def test_combo_validation_requires_two_legs():
    broker = MoomooExecutionBroker(dry_run=True, enable_combo_orders=True)
    combo = ComboOrderRequest(legs=(ComboLeg(SAMPLE_CODE, "BUY", 1),), net_limit_price=0.01, qty=1)
    with pytest.raises(ValueError):
        broker.place_combo_limit_order(combo)


def test_combo_disabled_returns_failure_without_sdk_call():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx, enable_combo_orders=False)
    combo = ComboOrderRequest(
        legs=(ComboLeg(SAMPLE_CODE, "SELL", 1), ComboLeg("US.AAPL260918C00160000", "BUY", 1)),
        net_limit_price=-0.05,
        qty=1,
    )
    result = broker.place_combo_limit_order(combo)
    assert result.ok is False
    assert "disabled" in (result.error or "")
    assert "place_combo_order" not in ctx.names()


# --------------------------------------------------------------------------- #
# Live SIMULATE flows
# --------------------------------------------------------------------------- #
def test_simulate_place_limit_order_uses_limit_day_rth():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx)
    result = broker.place_limit_order(
        OrderRequest(contract_code=SAMPLE_CODE, side="BUY", qty=1, limit_price=0.01, remark="probe")
    )

    assert result.ok is True
    assert result.order_id == "1001"
    assert result.status == "WORKING"
    _, _, kwargs = ctx.last("place_order")
    assert kwargs["code"] == SAMPLE_CODE
    assert kwargs["trd_side"] == "BUY"
    assert kwargs["qty"] == 1
    assert kwargs["price"] == 0.01
    assert kwargs["order_type"] == "NORMAL"
    assert kwargs["time_in_force"] == "DAY"
    assert kwargs["fill_outside_rth"] is False
    assert kwargs["trd_env"] == "SIMULATE"
    assert kwargs["acc_id"] == 1001
    assert kwargs["remark"] == "probe"
    assert "unlock_trade" not in ctx.names()


def test_simulate_place_limit_order_propagates_sdk_failure():
    ctx = FakeTradeContext(
        accounts=[account("1001")],
        overrides={"place_order": lambda **_: (RET_ERROR, "insufficient buying power")},
    )
    broker = connected_broker(ctx)
    result = broker.place_limit_order(OrderRequest(SAMPLE_CODE, "BUY", 1, 0.01))
    assert result.ok is False
    assert result.status == "REJECTED"
    assert "insufficient buying power" in (result.error or "")


def test_simulate_modify_order_uses_normal_op():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx)
    result = broker.modify_limit_order("A1", qty=1, limit_price=0.02)

    assert result.ok is True
    assert result.status == "WORKING"
    name, args, kwargs = ctx.last("modify_order")
    assert args == ("NORMAL",)
    assert kwargs["order_id"] == "A1"
    assert kwargs["qty"] == 1
    assert kwargs["price"] == 0.02


def test_simulate_cancel_order_uses_cancel_op():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx)
    result = broker.cancel_limit_order("A1")

    assert result.ok is True
    assert result.status == "CANCELLED"
    _, args, kwargs = ctx.last("modify_order")
    assert args == ("CANCEL",)
    assert kwargs["qty"] == 0
    assert kwargs["price"] == 0
    assert kwargs["order_id"] == "A1"


def test_simulate_cancel_all_orders():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx)
    result = broker.cancel_all_orders()

    assert result.ok is True
    assert result.status == "CANCELLED"
    _, _, kwargs = ctx.last("cancel_all_order")
    assert kwargs == {"trd_env": "SIMULATE", "acc_id": 1001}


def test_list_open_orders_maps_and_filters_states():
    ctx = FakeTradeContext(
        accounts=[account("1001")],
        orders=[
            order("A1", "SUBMITTED"),
            order("A2", "FILLED_PART", dealt_qty=1, avg_price=0.45),
            order("A3", "FILLED_ALL", dealt_qty=1, avg_price=0.5),
            order("A4", "CANCELLED_ALL"),
            order("A5", "MYSTERY_STATUS"),
        ],
    )
    broker = connected_broker(ctx)
    open_orders = broker.list_open_orders()

    assert [o.order_id for o in open_orders] == ["A1", "A2"]
    assert [o.status for o in open_orders] == ["WORKING", "PARTIAL"]
    assert open_orders[0].avg_fill_price is None
    assert open_orders[1].avg_fill_price == 0.45
    assert open_orders[1].raw_status == "FILLED_PART"
    assert open_orders[1].contract_code == SAMPLE_CODE
    assert open_orders[1].filled_qty == 1
    _, _, kwargs = ctx.last("order_list_query")
    assert kwargs == {"trd_env": "SIMULATE", "acc_id": 1001, "refresh_cache": True}


def test_get_order_queries_by_id_and_returns_none_when_absent():
    ctx = FakeTradeContext(accounts=[account("1001")], orders=[order("A3", "FILLED_ALL", dealt_qty=1, avg_price=0.5)])
    broker = connected_broker(ctx)

    found = broker.get_order("A3")
    assert found is not None
    assert found.status == "FILLED"
    _, _, kwargs = ctx.last("order_list_query")
    assert kwargs["order_id"] == "A3"

    assert broker.get_order("ZZ") is None


def test_order_queries_raise_on_sdk_error():
    ctx = FakeTradeContext(
        accounts=[account("1001")],
        overrides={"order_list_query": lambda **_: (RET_ERROR, "rate limited")},
    )
    broker = connected_broker(ctx)
    with pytest.raises(RuntimeError, match="rate limited"):
        broker.list_open_orders()


def test_queries_require_connection():
    broker = make_broker(FakeTradeContext(accounts=[account("1001")]))
    with pytest.raises(RuntimeError, match="not connected"):
        broker.list_open_orders()
    with pytest.raises(RuntimeError, match="not connected"):
        broker.place_limit_order(OrderRequest(SAMPLE_CODE, "BUY", 1, 0.01))


def test_simulate_place_combo_limit_order():
    ctx = FakeTradeContext(accounts=[account("1001")])
    broker = connected_broker(ctx, enable_combo_orders=True)
    combo = ComboOrderRequest(
        legs=(
            ComboLeg(contract_code=SAMPLE_CODE, side="SELL", qty=1),
            ComboLeg(contract_code="US.AAPL260918C00160000", side="BUY", qty=1),
        ),
        net_limit_price=-0.05,
        qty=2,
        remark="roll",
    )
    result = broker.place_combo_limit_order(combo)

    assert result.ok is True
    assert result.status == "WORKING"
    _, args, kwargs = ctx.last("place_combo_order")
    legs, price, qty = args
    assert [(leg.code, leg.trd_side, leg.qty_ratio) for leg in legs] == [
        (SAMPLE_CODE, "SELL", 1),
        ("US.AAPL260918C00160000", "BUY", 1),
    ]
    assert (price, qty) == (-0.05, 2)
    assert kwargs["trd_env"] == "SIMULATE"
    assert kwargs["remark"] == "roll"
    assert kwargs["time_in_force"] == "DAY"
    assert "unlock_trade" not in ctx.names()


# --------------------------------------------------------------------------- #
# REAL PIN handling
# --------------------------------------------------------------------------- #
def _real_broker(ctx, **kwargs):
    kwargs.setdefault("dry_run", False)
    return make_broker(
        ctx,
        env="REAL",
        account_id="5001",
        allow_real=True,
        confirm_real=True,
        pin_provider=lambda: SAMPLE_PIN,
        **kwargs,
    )


def test_real_unlock_failure_scrubs_pin():
    ctx = FakeTradeContext(
        accounts=[account("5001", "REAL")],
        unlock_response=(RET_ERROR, f"unlock failed for password {SAMPLE_PIN}"),
    )
    broker = _real_broker(ctx)
    assert broker.connect() is True

    with pytest.raises(RuntimeError) as excinfo:
        broker.place_limit_order(OrderRequest(SAMPLE_CODE, "BUY", 1, 0.01))

    message = str(excinfo.value)
    assert SAMPLE_PIN not in message
    assert "***" in message
    assert "place_order" not in ctx.names()


def test_real_submit_error_scrubs_pin_and_pin_is_never_stored():
    ctx = FakeTradeContext(
        accounts=[account("5001", "REAL")],
        overrides={"place_order": lambda **_: (RET_ERROR, f"rejected: pin={SAMPLE_PIN}")},
    )
    broker = _real_broker(ctx)
    assert broker.connect() is True
    assert "unlock_trade" not in ctx.names()

    result = broker.place_limit_order(OrderRequest(SAMPLE_CODE, "BUY", 1, 0.01))

    assert result.ok is False
    assert SAMPLE_PIN not in (result.error or "")
    assert "***" in (result.error or "")
    _, _, unlock_kwargs = ctx.last("unlock_trade")
    assert unlock_kwargs == {"password": SAMPLE_PIN}
    for value in vars(broker).values():
        assert SAMPLE_PIN not in str(value)


def test_real_unlock_happens_once_before_first_submit():
    ctx = FakeTradeContext(accounts=[account("5001", "REAL")])
    broker = _real_broker(ctx)
    assert broker.connect() is True

    assert broker.cancel_limit_order("A1").ok is True
    assert broker.cancel_all_orders().ok is True

    assert ctx.names().count("unlock_trade") == 1


# --------------------------------------------------------------------------- #
# Probe
# --------------------------------------------------------------------------- #
def _probe_broker_factory(ctx, captured=None):
    def factory(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        return MoomooExecutionBroker(context_factory=lambda *_: ctx, **kwargs)

    return factory


def test_probe_connects_and_lists_open_orders_in_simulate():
    ctx = FakeTradeContext(accounts=[account("1001")], orders=[order("A1", "SUBMITTED")])
    captured = {}
    result = run_simulate_probe(broker_factory=_probe_broker_factory(ctx, captured))

    assert result["env"] == "SIMULATE"
    assert result["ok"] is True
    assert set(result["checks"]) == {"connect", "list_open_orders"}
    assert result["checks"]["list_open_orders"]["detail"] == "1 open order(s)"
    assert captured["env"] == "SIMULATE"
    assert captured["dry_run"] is False
    assert ctx.closed is True
    assert "combo capability not probed" in result["recommendations"][0]


def test_probe_reports_connect_failure():
    ctx = FakeTradeContext(accounts=[account("1001"), account("2002")])
    result = run_simulate_probe(broker_factory=_probe_broker_factory(ctx))

    assert result["ok"] is False
    assert result["checks"]["connect"]["ok"] is False
    assert "ambiguous" in result["checks"]["connect"]["detail"]
    assert ctx.closed is True


def test_probe_order_roundtrip_cancels_test_order():
    ctx = FakeTradeContext(accounts=[account("1001")])
    result = run_simulate_probe(
        sample_option_code=SAMPLE_CODE,
        submit_test_order=True,
        broker_factory=_probe_broker_factory(ctx),
    )

    assert result["ok"] is True
    assert set(result["checks"]) == {
        "connect",
        "list_open_orders",
        "place_limit_order",
        "get_order",
        "modify_limit_order",
        "cancel_order",
    }
    assert result["checks"]["get_order"]["ok"] is True
    assert "CANCEL" in ctx.ops()
    _, _, kwargs = ctx.last("place_order")
    assert kwargs["price"] == 0.01
    assert kwargs["qty"] == 1


def test_probe_cancels_even_when_modify_fails():
    def modify(modify_order_op, **_):
        if modify_order_op == "NORMAL":
            return RET_ERROR, "modify rejected"
        return RET_OK, None

    ctx = FakeTradeContext(accounts=[account("1001")], overrides={"modify_order": modify})
    result = run_simulate_probe(
        sample_option_code=SAMPLE_CODE,
        submit_test_order=True,
        broker_factory=_probe_broker_factory(ctx),
    )

    checks = result["checks"]
    assert checks["modify_limit_order"]["ok"] is False
    assert checks["cancel_order"]["ok"] is True
    assert ctx.ops() == ["NORMAL", "CANCEL"]


def test_probe_records_cancel_failure_without_cancelling_unrelated_orders():
    def modify(modify_order_op, **_):
        if modify_order_op == "CANCEL":
            return RET_ERROR, "cancel rejected"
        return RET_OK, None

    ctx = FakeTradeContext(accounts=[account("1001")], overrides={"modify_order": modify})
    result = run_simulate_probe(
        sample_option_code=SAMPLE_CODE,
        submit_test_order=True,
        broker_factory=_probe_broker_factory(ctx),
    )

    checks = result["checks"]
    assert checks["cancel_order"]["ok"] is False
    assert "cancel rejected" in checks["cancel_order"]["detail"]
    assert "cancel_all_order" not in ctx.names()
    assert "cancel_order_close" not in checks


def test_probe_closes_a_filled_order_with_a_targeted_order():
    def modify(modify_order_op, **_):
        if modify_order_op == "CANCEL":
            return RET_ERROR, "cancel rejected: order filled"
        return RET_OK, None

    def query(**_kwargs):
        rows = [
            dict(row, order_status="FILLED_ALL", dealt_qty=int(row.get("qty") or 1), dealt_avg_price=0.01)
            for row in ctx.orders
        ]
        return RET_OK, pd.DataFrame(rows, columns=ORDER_COLUMNS)

    ctx = FakeTradeContext(accounts=[account("1001")], overrides={"modify_order": modify})
    ctx.overrides["order_list_query"] = query
    result = run_simulate_probe(
        sample_option_code=SAMPLE_CODE,
        submit_test_order=True,
        broker_factory=_probe_broker_factory(ctx),
    )

    checks = result["checks"]
    assert checks["cancel_order"]["ok"] is False
    assert checks["cancel_order_close"]["ok"] is True
    assert "cancel_all_order" not in ctx.names()
    place_calls = [kwargs for name, _, kwargs in ctx.calls if name == "place_order"]
    assert len(place_calls) == 2
    assert place_calls[-1]["trd_side"] == "SELL" and place_calls[-1]["qty"] == 1


def test_probe_combo_order_is_cancelled():
    ctx = FakeTradeContext(accounts=[account("1001")])
    result = run_simulate_probe(
        submit_test_order=True,
        combo_legs=((SAMPLE_CODE, "SELL", 1), ("US.AAPL260918C00160000", "BUY", 1)),
        broker_factory=_probe_broker_factory(ctx),
    )

    checks = result["checks"]
    assert checks["combo_order"]["ok"] is True
    assert "CANCEL" in ctx.ops()
    assert "net combo orders" in result["recommendations"][0]


def test_probe_module_never_imports_the_sdk():
    tree = ast.parse((REPO_ROOT / "execution" / "probe.py").read_text(encoding="utf-8"))
    imported = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    imported += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert [name for name in imported if name.startswith("moomoo")] == []


def test_submitted_empty_ret_ok_payload_returns_unknown_not_rejected():
    result = MoomooExecutionBroker._submitted([], "")
    assert result.ok is True
    assert result.order_id is None
    assert result.status == "UNKNOWN"


def test_probe_connect_detail_uses_opaque_account_not_raw_account_id():
    ctx = FakeTradeContext(accounts=[account("987654321")])
    result = run_simulate_probe(broker_factory=_probe_broker_factory(ctx))
    assert result["ok"] is True
    assert "987654321" not in result["checks"]["connect"]["detail"]


def test_probe_ambiguous_simulate_lists_only_simulate_accounts():
    ctx = FakeTradeContext(accounts=[account("1001"), account("1002"), account("REAL-999", trd_env="REAL")])
    result = run_simulate_probe(broker_factory=_probe_broker_factory(ctx))
    assert result["ok"] is False
    sim_ids = [row["acc_id"] for row in result.get("simulate_accounts") or []]
    assert sim_ids == ["1001", "1002"]
    assert "REAL-999" not in str(result)
