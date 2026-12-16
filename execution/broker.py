"""Moomoo execution broker adapter.

The only module in the repository allowed to touch Moomoo order and unlock SDK
members (``unlock_trade``, ``place_order``, ``modify_order``,
``cancel_all_order``, ``place_combo_order``). Every other module stays on the
query-only surface of ``core.broker_protocol``, which
``tests/test_no_execution_surface.py`` enforces.

Safety invariants:

* ``env`` is ``SIMULATE`` or ``REAL``; ``REAL`` needs the dual opt-in
  ``allow_real`` + ``confirm_real``, a configured ``account_id``, and (for live
  submission) a runtime ``pin_provider``.
* ``dry_run=True`` (the default) validates the request and returns a synthetic
  result without calling any SDK order or unlock member.
* Trade credentials are never stored, logged, persisted, or echoed: the PIN is
  read from ``pin_provider`` when needed, passed straight to the SDK, and
  scrubbed from any message that leaves this module.
* Limit orders only: ``OrderType.NORMAL``, ``TimeInForce.DAY``, RTH only.

Invalid input raises ``ValueError`` (caller bug); SDK failures return
``OrderSubmitResult(ok=False, ...)``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

# isort: off
import core.moomoo_sdk_log  # noqa: F401 - prepares the SDK log dir before the moomoo import below

from moomoo import (
    ComboLeg as SdkComboLeg,
    ModifyOrderOp,
    OpenSecTradeContext,
    OrderType,
    RET_OK,
    SecurityFirm,
    TimeInForce,
    TrdEnv,
    TrdMarket,
)

# isort: on

from core.logging_config import get_logger

logger = get_logger("ayniwheel.execution", "moomoo")

STATUS_WORKING = "WORKING"
STATUS_PARTIAL = "PARTIAL"
STATUS_FILLED = "FILLED"
STATUS_CANCELLED = "CANCELLED"
STATUS_REJECTED = "REJECTED"
STATUS_UNKNOWN = "UNKNOWN"
OPEN_ORDER_STATUSES: tuple[str, ...] = (STATUS_WORKING, STATUS_PARTIAL)

ENV_SIMULATE = "SIMULATE"
ENV_REAL = "REAL"
SIDES: tuple[str, ...] = ("BUY", "SELL")

_STATUS_MAP: dict[str, str] = {
    "FILLED_ALL": STATUS_FILLED,
    "FILLED_PART": STATUS_PARTIAL,
    "SUBMITTED": STATUS_WORKING,
    "SUBMITTING": STATUS_WORKING,
    "WAITING_SUBMIT": STATUS_WORKING,
    "UNSUBMITTED": STATUS_WORKING,
    "CANCELLING_PART": STATUS_WORKING,
    "CANCELLING_ALL": STATUS_WORKING,
    "CANCELLED_ALL": STATUS_CANCELLED,
    "CANCELLED_PART": STATUS_CANCELLED,
    "DELETED": STATUS_CANCELLED,
    "DISABLED": STATUS_CANCELLED,
    "FAILED": STATUS_REJECTED,
    "SUBMIT_FAILED": STATUS_REJECTED,
    "TIMEOUT": STATUS_REJECTED,
}
_OPTION_TYPE_MAP = {"C": "C", "CALL": "C", "P": "P", "PUT": "P"}
_TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z.\-]*$")
_MAX_STRIKE_CENTS = 10**8


def format_us_option_code(ticker: str, option_type: str, expiration: str, strike: float) -> str:
    """``("AAPL", "PUT", "2026-09-18", 150.0)`` -> ``"US.AAPL260918P150000"``."""
    raw_ticker = str(ticker or "").strip()
    if raw_ticker[:3].upper() == "US.":
        raw_ticker = raw_ticker[3:]
    # Internal class-share spelling is BRK-B; the broker spells it BRK.B.
    raw_ticker = raw_ticker.replace("-", ".")
    if not _TICKER_RE.match(raw_ticker):
        raise ValueError(f"invalid ticker {ticker!r}: expected letters and dots only")

    right = _OPTION_TYPE_MAP.get(str(option_type or "").strip().upper())
    if right is None:
        raise ValueError(f"invalid option_type {option_type!r}: expected CALL/C or PUT/P")

    text = str(expiration or "").strip()
    for pattern in ("%Y-%m-%d", "%Y%m%d"):
        try:
            expiration_dt = datetime.strptime(text, pattern)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"invalid expiration {expiration!r}: expected YYYY-MM-DD or YYYYMMDD")

    value = float(strike) if not isinstance(strike, bool) and isinstance(strike, (int, float)) else math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"invalid strike {strike!r}: expected a finite value greater than 0")
    cents = round(value * 1000)
    if not 0 < cents < _MAX_STRIKE_CENTS:
        raise ValueError(f"invalid strike {strike!r}: outside the Moomoo option price range")
    return f"US.{raw_ticker.upper()}{expiration_dt.strftime('%y%m%d')}{right}{cents}"


def normalize_moomoo_order_status(raw_status: str) -> str:
    """Map a Moomoo ``OrderStatus`` string onto the adapter status vocabulary."""
    return _STATUS_MAP.get(str(raw_status or "").strip().upper(), STATUS_UNKNOWN)


def _scrub(message: object, secret: str) -> str:
    text = str(message)
    return text.replace(secret, "***") if secret and secret in text else text


@dataclass(frozen=True)
class OrderRequest:
    contract_code: str
    side: str
    qty: int
    limit_price: float
    remark: str = ""


@dataclass(frozen=True)
class ComboLeg:
    contract_code: str
    side: str
    qty: int


@dataclass(frozen=True)
class ComboOrderRequest:
    legs: tuple[ComboLeg, ...]
    net_limit_price: float
    qty: int
    remark: str = ""


@dataclass(frozen=True)
class BrokerOrder:
    order_id: str
    contract_code: str
    side: str
    qty: int
    filled_qty: int
    price: float
    avg_fill_price: float | None
    status: str
    raw_status: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class OrderSubmitResult:
    ok: bool
    order_id: str | None
    status: str
    error: str | None = None
    dry_run: bool = False


@runtime_checkable
class ExecutionBrokerProtocol(Protocol):
    """Order-capable broker surface consumed by the execution side."""

    env: str
    account_id: str
    dry_run: bool

    def connect(self) -> bool: ...

    def close(self) -> None: ...

    def supports_combo_orders(self) -> bool: ...

    def list_open_orders(self) -> list[BrokerOrder]: ...

    def get_order(self, order_id: str) -> BrokerOrder | None: ...

    def place_limit_order(self, req: OrderRequest) -> OrderSubmitResult: ...

    def modify_limit_order(self, order_id: str, *, qty: int, limit_price: float) -> OrderSubmitResult: ...

    def cancel_limit_order(self, order_id: str) -> OrderSubmitResult: ...

    def cancel_all_orders(self) -> OrderSubmitResult: ...

    def place_combo_limit_order(self, req: ComboOrderRequest) -> OrderSubmitResult: ...


def _contract_code(value: object) -> str:
    text = str(value or "").strip()
    if not text.startswith("US.") or not 6 <= len(text) <= 40:
        raise ValueError(f"invalid contract_code {value!r}: expected a US. prefixed code")
    return text


def _side(value: object) -> str:
    text = str(value or "").strip().upper()
    if text not in SIDES:
        raise ValueError(f"invalid side {value!r}: expected BUY or SELL")
    return text


def _qty(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"invalid qty {value!r}: expected a positive integer")
    return value


def _price(value: object, *, field: str = "limit_price", positive: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"invalid {field} {value!r}: expected a number")
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"invalid {field} {value!r}: expected a finite {'positive ' if positive else ''}value")
    return number


def _remark(value: object) -> str:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError(f"invalid remark {value!r}: expected a string of at most 64 characters")
    return value


def _validate_order_request(req: object) -> OrderRequest:
    if not isinstance(req, OrderRequest):
        raise ValueError("req must be an OrderRequest")
    _contract_code(req.contract_code)
    _side(req.side)
    _qty(req.qty)
    _price(req.limit_price)
    _remark(req.remark)
    return req


def _validate_combo_request(req: object) -> ComboOrderRequest:
    if not isinstance(req, ComboOrderRequest):
        raise ValueError("req must be a ComboOrderRequest")
    legs = tuple(req.legs or ())
    if len(legs) < 2:
        raise ValueError("combo orders need at least two legs")
    for leg in legs:
        if not isinstance(leg, ComboLeg):
            raise ValueError("combo legs must be ComboLeg instances")
        _contract_code(leg.contract_code)
        _side(leg.side)
        _qty(leg.qty)
    _price(req.net_limit_price, field="net_limit_price", positive=False)
    _qty(req.qty)
    _remark(req.remark)
    return req


def _frame_records(frame: Any) -> list[dict[str, Any]]:
    if isinstance(frame, list):
        return [row for row in frame if isinstance(row, dict)]
    to_dict = getattr(frame, "to_dict", None)
    if not callable(to_dict):
        return []
    return [row for row in to_dict("records") if isinstance(row, dict)]


def _value(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    return "" if value is None or (isinstance(value, float) and math.isnan(value)) else value


def _as_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _order_from_row(row: dict[str, Any]) -> BrokerOrder:
    raw_status = str(_value(row, "order_status"))
    avg_fill = _as_float(_value(row, "dealt_avg_price")) or None
    return BrokerOrder(
        order_id=str(_value(row, "order_id")),
        contract_code=str(_value(row, "code")),
        side=str(_value(row, "trd_side")),
        qty=int(_as_float(_value(row, "qty"))),
        filled_qty=int(_as_float(_value(row, "dealt_qty"))),
        price=_as_float(_value(row, "price")),
        avg_fill_price=avg_fill,
        status=normalize_moomoo_order_status(raw_status),
        raw_status=raw_status,
        updated_at=str(_value(row, "updated_time")),
    )


def _dry_run_result() -> OrderSubmitResult:
    return OrderSubmitResult(ok=True, order_id=f"DRYRUN-{uuid4().hex[:10]}", status=STATUS_WORKING, dry_run=True)


def _failed(message: str, secret: str = "") -> OrderSubmitResult:
    return OrderSubmitResult(ok=False, order_id=None, status=STATUS_REJECTED, error=_scrub(message, secret))


def _open_trade_context(host: str, port: int, security_firm: str) -> Any:
    firm = getattr(SecurityFirm, str(security_firm).strip().upper(), None)
    if firm is None:
        raise ValueError(f"unsupported security_firm {security_firm!r}")
    return OpenSecTradeContext(host=host, port=port, filter_trdmarket=TrdMarket.NONE, security_firm=firm)


def _close_quietly(context: Any) -> None:
    close = getattr(context, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # pragma: no cover - best-effort teardown
        logger.warning("trade context close failed: %s", exc)


class MoomooExecutionBroker:
    """Order-capable Moomoo broker, dry-run by default, SIMULATE-first."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 11111,
        env: str = ENV_SIMULATE,
        security_firm: str = "FUTUSECURITIES",
        account_id: str = "",
        dry_run: bool = True,
        allow_real: bool = False,
        confirm_real: bool = False,
        enable_combo_orders: bool = False,
        pin_provider: Any = None,
        context_factory: Any = None,
    ) -> None:
        normalized_env = str(env or "").strip().upper()
        if normalized_env not in (ENV_SIMULATE, ENV_REAL):
            raise ValueError(f"invalid env {env!r}: expected SIMULATE or REAL")
        account = str(account_id or "").strip()
        if normalized_env == ENV_REAL:
            if not (allow_real is True and confirm_real is True and account):
                raise ValueError(
                    "REAL execution requires allow_real=True, confirm_real=True and an explicit account_id"
                )
            if not dry_run and pin_provider is None:
                raise ValueError("REAL live execution requires a runtime pin_provider")

        self.env = normalized_env
        self.host = str(host)
        self.port = int(port)
        self.security_firm = str(security_firm or "").strip().upper() or "FUTUSECURITIES"
        self.account_id = account
        self.dry_run = bool(dry_run)
        self.allow_real = bool(allow_real)
        self.confirm_real = bool(confirm_real)
        self.enable_combo_orders = bool(enable_combo_orders)
        self.last_error: str | None = None
        self._pin_provider = pin_provider
        self._context_factory = context_factory or _open_trade_context
        self._ctx: Any = None
        self._connected = False
        self._unlocked = False

    def connect(self) -> bool:
        if self._connected and self._ctx is not None:
            return True
        self.last_error = None
        try:
            context = self._context_factory(self.host, self.port, self.security_firm)
        except Exception as exc:
            self.last_error = f"trade context creation failed: {exc}"
            logger.warning("trade context creation failed for %s:%s", self.host, self.port)
            return False
        try:
            ret, data = context.get_acc_list()
            resolved_account = self._resolve_account(data) if ret == RET_OK else None
            if resolved_account is None:
                self.last_error = f"account list query failed: {data}"
        except ValueError as exc:
            resolved_account, self.last_error = None, str(exc)
        except Exception as exc:
            resolved_account, self.last_error = None, f"account list query failed: {exc}"
        if resolved_account is None:
            _close_quietly(context)
            return False

        self._ctx = context
        self.account_id = resolved_account
        self._connected = True
        self._unlocked = False
        return True

    def close(self) -> None:
        context, self._ctx = self._ctx, None
        self._connected = False
        self._unlocked = False
        if context is not None:
            _close_quietly(context)

    def supports_combo_orders(self) -> bool:
        return self.enable_combo_orders

    def list_simulate_accounts(self) -> list[dict[str, Any]]:
        """Query SIMULATE accounts only (never returns REAL accounts)."""
        context = self._ctx
        created = False
        if context is None:
            context = self._context_factory(self.host, self.port, self.security_firm)
            created = True
        try:
            ret, data = context.get_acc_list()
            if ret != RET_OK:
                return []
            return [
                {
                    "acc_id": str(_value(row, "acc_id")).strip(),
                    "acc_type": str(_value(row, "acc_type")).strip(),
                    "sim_acc_type": str(_value(row, "sim_acc_type")).strip(),
                    "trdmarket_auth": _value(row, "trdmarket_auth"),
                }
                for row in _frame_records(data)
                if str(_value(row, "trd_env")).strip().upper() == ENV_SIMULATE
            ]
        finally:
            if created:
                _close_quietly(context)

    def _resolve_account(self, frame: Any) -> str:
        rows = [row for row in _frame_records(frame) if str(_value(row, "trd_env")).strip().upper() == self.env]
        if self.account_id:
            if any(str(_value(row, "acc_id")).strip() == self.account_id for row in rows):
                return self.account_id
            raise ValueError(f"configured account_id not found in the {self.env} account list")
        if self.env == ENV_REAL:
            raise ValueError("REAL execution requires an explicit account_id; never selecting the first account")
        if len(rows) != 1:
            raise ValueError(
                f"SIMULATE account resolution is ambiguous: {len(rows)} accounts available; set account_id explicitly"
            )
        resolved = str(_value(rows[0], "acc_id")).strip()
        if not resolved:
            raise ValueError("SIMULATE account row has no acc_id")
        return resolved

    @property
    def _sdk_env(self) -> str:
        return TrdEnv.REAL if self.env == ENV_REAL else TrdEnv.SIMULATE

    @property
    def _sdk_acc_id(self) -> Any:
        text = str(self.account_id)
        return int(text) if text.isdigit() else text

    def _require_context(self) -> Any:
        if self._ctx is None:
            raise RuntimeError("broker is not connected; call connect() first")
        return self._ctx

    def _unlock_for_submit(self) -> str:
        """Unlock a REAL account for one submission; return the secret to scrub.

        The credential is never stored on ``self`` and never logged.
        """
        if self.env != ENV_REAL or self.dry_run or self._unlocked:
            return ""
        provider = self._pin_provider
        if provider is None:
            raise ValueError("REAL live execution requires a runtime pin_provider")
        secret = str(provider() or "")
        if not secret:
            raise ValueError("pin_provider returned an empty credential")
        context = self._require_context()
        try:
            ret, data = context.unlock_trade(password=secret)
        except Exception as exc:
            raise RuntimeError(_scrub(f"unlock_trade error: {exc}", secret)) from None
        if ret != RET_OK:
            raise RuntimeError(_scrub(f"unlock_trade failed: {data}", secret))
        self._unlocked = True
        return secret

    def list_open_orders(self) -> list[BrokerOrder]:
        return [order for order in self._query_orders() if order.status in OPEN_ORDER_STATUSES]

    def get_order(self, order_id: str) -> BrokerOrder | None:
        requested = str(order_id or "").strip()
        if not requested:
            raise ValueError("order_id must be a non-empty string")
        return next((order for order in self._query_orders(requested) if order.order_id == requested), None)

    def _query_orders(self, order_id: str = "") -> list[BrokerOrder]:
        context = self._require_context()
        kwargs: dict[str, Any] = {"trd_env": self._sdk_env, "acc_id": self._sdk_acc_id, "refresh_cache": True}
        if order_id:
            kwargs["order_id"] = order_id
        try:
            ret, data = context.order_list_query(**kwargs)
        except Exception as exc:
            raise RuntimeError(f"order_list_query error: {exc}") from None
        if ret != RET_OK:
            raise RuntimeError(f"order_list_query failed: {data}")
        return [_order_from_row(row) for row in _frame_records(data)]

    def place_limit_order(self, req: OrderRequest) -> OrderSubmitResult:
        request = _validate_order_request(req)
        if self.dry_run:
            return _dry_run_result()
        context = self._require_context()
        secret = self._unlock_for_submit()
        try:
            ret, data = context.place_order(
                price=float(request.limit_price),
                qty=request.qty,
                code=request.contract_code,
                trd_side=_side(request.side),
                order_type=OrderType.NORMAL,
                trd_env=self._sdk_env,
                acc_id=self._sdk_acc_id,
                remark=request.remark or None,
                time_in_force=TimeInForce.DAY,
                fill_outside_rth=False,
            )
        except Exception as exc:
            return _failed(f"place_order error: {exc}", secret)
        if ret != RET_OK:
            return _failed(f"place_order failed: {data}", secret)
        return self._submitted(data, secret)

    def modify_limit_order(self, order_id: str, *, qty: int, limit_price: float) -> OrderSubmitResult:
        requested = str(order_id or "").strip()
        if not requested:
            raise ValueError("order_id must be a non-empty string")
        _qty(qty)
        price = _price(limit_price)
        if self.dry_run:
            return _dry_run_result()
        self._require_context()
        secret = self._unlock_for_submit()
        return self._modify(ModifyOrderOp.NORMAL, requested, qty, price, STATUS_WORKING, "modify_order", secret)

    def cancel_limit_order(self, order_id: str) -> OrderSubmitResult:
        requested = str(order_id or "").strip()
        if not requested:
            raise ValueError("order_id must be a non-empty string")
        if self.dry_run:
            return _dry_run_result()
        self._require_context()
        secret = self._unlock_for_submit()
        return self._modify(ModifyOrderOp.CANCEL, requested, 0, 0, STATUS_CANCELLED, "cancel_limit_order", secret)

    def _modify(
        self,
        operation: str,
        order_id: str,
        qty: int,
        price: float,
        status: str,
        label: str,
        secret: str,
    ) -> OrderSubmitResult:
        context = self._require_context()
        try:
            ret, data = context.modify_order(
                operation,
                order_id=order_id,
                qty=qty,
                price=price,
                trd_env=self._sdk_env,
                acc_id=self._sdk_acc_id,
            )
        except Exception as exc:
            return _failed(f"{label} error: {exc}", secret)
        if ret != RET_OK:
            return _failed(f"{label} failed: {data}", secret)
        return OrderSubmitResult(ok=True, order_id=order_id, status=status)

    def cancel_all_orders(self) -> OrderSubmitResult:
        if self.dry_run:
            return _dry_run_result()
        context = self._require_context()
        secret = self._unlock_for_submit()
        try:
            ret, data = context.cancel_all_order(trd_env=self._sdk_env, acc_id=self._sdk_acc_id)
        except Exception as exc:
            return _failed(f"cancel_all_order error: {exc}", secret)
        if ret != RET_OK:
            return _failed(f"cancel_all_order failed: {data}", secret)
        return OrderSubmitResult(ok=True, order_id=None, status=STATUS_CANCELLED)

    def place_combo_limit_order(self, req: ComboOrderRequest) -> OrderSubmitResult:
        request = _validate_combo_request(req)
        if not self.enable_combo_orders:
            return _failed("combo orders are disabled (enable_combo_orders=False)")
        if self.dry_run:
            return _dry_run_result()
        context = self._require_context()
        secret = self._unlock_for_submit()
        try:
            ret, data = context.place_combo_order(
                [self._sdk_leg(leg) for leg in request.legs],
                float(request.net_limit_price),
                request.qty,
                order_type=OrderType.NORMAL,
                trd_env=self._sdk_env,
                acc_id=self._sdk_acc_id,
                remark=request.remark or "",
                time_in_force=TimeInForce.DAY,
            )
        except Exception as exc:
            return _failed(f"place_combo_order error: {exc}", secret)
        if ret != RET_OK:
            return _failed(f"place_combo_order failed: {data}", secret)
        return self._submitted(data, secret)

    @staticmethod
    def _submitted(data: Any, secret: str) -> OrderSubmitResult:
        records = _frame_records(data)
        if not records:
            return OrderSubmitResult(
                ok=True,
                order_id=None,
                status=STATUS_UNKNOWN,
                error=_scrub("submitted order was not returned by the broker", secret),
            )
        row = records[0]
        return OrderSubmitResult(
            ok=True,
            order_id=str(_value(row, "order_id")) or None,
            status=normalize_moomoo_order_status(str(_value(row, "order_status") or STATUS_WORKING)),
        )

    @staticmethod
    def _sdk_leg(leg: ComboLeg) -> Any:
        sdk_leg = SdkComboLeg()
        sdk_leg.code = leg.contract_code
        sdk_leg.trd_side = _side(leg.side)
        sdk_leg.qty_ratio = leg.qty
        return sdk_leg
