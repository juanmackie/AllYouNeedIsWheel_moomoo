"""SIMULATE-only Moomoo execution capability probe.

``run_simulate_probe`` answers one question per check: can this OpenD account
create, read, modify, and cancel an order -- and can it place a multi-leg
(combo) order -- through :class:`execution.broker.MoomooExecutionBroker`?

The probe is hard-wired to ``env="SIMULATE"``; there is no flag that reaches a
REAL account. Every submitted order is cancelled in a ``finally`` block. The
probe never falls back to ``cancel_all_orders`` (that would cancel unrelated
operator orders): a failed cancel is recorded, and if the order filled, a
targeted opposite-side closing order on the same contract and quantity is
submitted and recorded as a separate check. All SDK access goes through the
broker: this module never imports ``moomoo`` and never calls an SDK member
directly.

Usage::

    python -m execution.probe --account-id 228348 --sample-code US.SPY261218P400000 --submit-test-order
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from typing import Any, Sequence

from core.wheel_runner import opaque_account_id
from execution.broker import (
    ComboLeg,
    ComboOrderRequest,
    MoomooExecutionBroker,
    OrderRequest,
)

PROBE_REMARK = "ayniwheel-probe"
PROBE_LIMIT_PRICE = 0.01
PROBE_MODIFY_PRICE = 0.02
PROBE_COMBO_NET_PRICE = 0.01


def _record(checks: dict[str, dict[str, Any]], name: str, ok: bool, detail: object) -> None:
    checks[name] = {"ok": bool(ok), "detail": str(detail)}


def _submit_detail(result: Any) -> str:
    if getattr(result, "ok", False):
        return f"order_id={getattr(result, 'order_id', None)} status={getattr(result, 'status', '')}"
    return str(getattr(result, "error", None) or getattr(result, "status", "submit failed"))


def _order_detail(order: Any) -> str:
    if order is None:
        return "order not found after submit"
    return f"status={order.status} raw_status={order.raw_status} qty={order.qty} filled={order.filled_qty}"


def _closing_request(request: OrderRequest | ComboOrderRequest, filled: int) -> OrderRequest | ComboOrderRequest:
    """Opposite-side order that closes a filled probe order.

    A combo close reverses every leg and negates the net price, so the package
    returns the original probe's credit or debit. A single-leg close flips the
    side and keeps the $0.01 probe limit.
    """
    if isinstance(request, ComboOrderRequest):
        legs = tuple(
            ComboLeg(leg.contract_code, "BUY" if leg.side == "SELL" else "SELL", leg.qty) for leg in request.legs
        )
        return ComboOrderRequest(
            legs=legs, net_limit_price=-float(request.net_limit_price), qty=filled, remark=PROBE_REMARK
        )
    return replace(request, side="SELL" if request.side == "BUY" else "BUY", qty=filled, remark=PROBE_REMARK)


def _cancel_test_order(
    broker: Any,
    order_id: str | None,
    checks: dict[str, dict[str, Any]],
    *,
    check_name: str = "cancel_order",
    close_request: OrderRequest | ComboOrderRequest | None = None,
) -> None:
    """Cancel only the probe's own order; close it if it filled; never cancel all."""
    detail = "no order id to cancel"
    ok = False
    if order_id:
        try:
            result = broker.cancel_limit_order(order_id)
            ok = bool(result.ok)
            detail = _submit_detail(result)
        except Exception as exc:
            detail = f"cancel_limit_order error: {exc}"
    if not ok:
        order = None
        try:
            order = broker.get_order(order_id) if order_id else None
        except Exception as exc:
            detail = f"{detail}; get_order after cancel failure: {exc}"
        filled = int(getattr(order, "filled_qty", 0) or 0)
        if order is not None:
            detail = f"{detail}; order status={getattr(order, 'status', '')} filled={filled}"
        if filled > 0 and close_request is not None:
            closing = _closing_request(close_request, filled)
            try:
                if isinstance(closing, ComboOrderRequest):
                    closed = broker.place_combo_limit_order(closing)
                else:
                    closed = broker.place_limit_order(closing)
                _record(checks, f"{check_name}_close", closed.ok, _submit_detail(closed))
            except Exception as exc:
                _record(checks, f"{check_name}_close", False, exc)
        detail = f"{detail}; not retried with cancel-all (it would cancel unrelated orders)"
    _record(checks, check_name, ok, detail)


def _probe_limit_order(broker: Any, sample_option_code: str, checks: dict[str, dict[str, Any]]) -> None:
    order_id: str | None = None
    request = OrderRequest(
        contract_code=sample_option_code,
        side="BUY",
        qty=1,
        limit_price=PROBE_LIMIT_PRICE,
        remark=PROBE_REMARK,
    )
    placed = False
    try:
        submit = broker.place_limit_order(request)
        placed = bool(submit.ok)
        _record(checks, "place_limit_order", submit.ok, _submit_detail(submit))
        if not placed:
            return
        order_id = submit.order_id
        try:
            order = broker.get_order(order_id) if order_id else None
            _record(checks, "get_order", order is not None, _order_detail(order))
        except Exception as exc:
            _record(checks, "get_order", False, exc)
        try:
            modify = broker.modify_limit_order(order_id, qty=1, limit_price=PROBE_MODIFY_PRICE)
            _record(checks, "modify_limit_order", modify.ok, _submit_detail(modify))
        except Exception as exc:
            _record(checks, "modify_limit_order", False, exc)
    except Exception as exc:
        _record(checks, "place_limit_order", False, exc)
    finally:
        if placed:
            _cancel_test_order(broker, order_id, checks, check_name="cancel_order", close_request=request)


def _coerce_legs(raw_legs: Sequence[Any]) -> tuple[ComboLeg, ...]:
    legs: list[ComboLeg] = []
    for item in raw_legs:
        if isinstance(item, ComboLeg):
            legs.append(item)
            continue
        contract_code, side, qty = item
        legs.append(ComboLeg(contract_code=str(contract_code), side=str(side).upper(), qty=int(qty)))
    return tuple(legs)


def _probe_combo_order(broker: Any, combo_legs: Sequence[Any], checks: dict[str, dict[str, Any]]) -> None:
    order_id: str | None = None
    request: ComboOrderRequest | None = None
    placed = False
    try:
        request = ComboOrderRequest(
            legs=_coerce_legs(combo_legs),
            net_limit_price=PROBE_COMBO_NET_PRICE,
            qty=1,
            remark=PROBE_REMARK,
        )
        submit = broker.place_combo_limit_order(request)
        placed = bool(submit.ok)
        order_id = submit.order_id
        _record(checks, "combo_order", submit.ok, _submit_detail(submit))
    except Exception as exc:
        _record(checks, "combo_order", False, exc)
    finally:
        if placed:
            _cancel_test_order(broker, order_id, checks, check_name="cancel_combo_order", close_request=request)


def _recommendations(checks: dict[str, dict[str, Any]]) -> list[str]:
    combo = checks.get("combo_order")
    if combo is None:
        return ["combo capability not probed: pass combo legs with submit_test_order=True"]
    if combo["ok"]:
        return ["use net combo orders (place_combo_limit_order) for rolls: combo placement works"]
    return ["combo orders unavailable: use legged rolls (separate close and open limit orders)"]


def _result(checks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": bool(checks) and all(check["ok"] for check in checks.values()),
        "env": "SIMULATE",
        "checks": checks,
        "recommendations": _recommendations(checks),
    }


def run_simulate_probe(
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    security_firm: str = "FUTUSECURITIES",
    account_id: str = "",
    sample_option_code: str | None = None,
    submit_test_order: bool = False,
    combo_legs: Sequence[Any] | None = None,
    broker_factory: Any = None,
) -> dict[str, Any]:
    """Probe the SIMULATE execution surface and return a structured report."""
    factory = broker_factory or MoomooExecutionBroker
    broker = factory(
        host=host,
        port=port,
        security_firm=security_firm,
        account_id=account_id,
        env="SIMULATE",
        dry_run=False,
        enable_combo_orders=True,
    )
    checks: dict[str, dict[str, Any]] = {}
    try:
        connected = broker.connect()
        connect_detail = (
            f"account={opaque_account_id(broker.account_id)}"
            if connected
            else (getattr(broker, "last_error", None) or "connect failed")
        )
        _record(checks, "connect", connected, connect_detail)
        if not connected:
            report = _result(checks)
            if "ambiguous" in connect_detail and hasattr(broker, "list_simulate_accounts"):
                try:
                    report["simulate_accounts"] = broker.list_simulate_accounts()
                except Exception:
                    pass
            return report

        try:
            open_orders = broker.list_open_orders()
            _record(checks, "list_open_orders", True, f"{len(open_orders)} open order(s)")
        except Exception as exc:
            _record(checks, "list_open_orders", False, exc)

        if submit_test_order and sample_option_code:
            _probe_limit_order(broker, str(sample_option_code).strip(), checks)
        if submit_test_order and combo_legs:
            _probe_combo_order(broker, combo_legs, checks)
        return _result(checks)
    finally:
        broker.close()


def main(argv: Sequence[str] | None = None) -> int:
    from dotenv import load_dotenv

    from config import Config

    load_dotenv()
    cfg = Config()
    parser = argparse.ArgumentParser(
        description="Probe Moomoo SIMULATE execution capability (never touches a REAL account)."
    )
    parser.add_argument("--host", default=str(cfg.get("host") or "127.0.0.1"), help="OpenD host")
    parser.add_argument("--port", type=int, default=int(cfg.get("port") or 11111), help="OpenD port")
    parser.add_argument(
        "--security-firm",
        default=str(cfg.get("security_firm") or "FUTUSECURITIES"),
        help="Moomoo security firm (e.g. FUTUSECURITIES, FUTUAU)",
    )
    parser.add_argument(
        "--account-id",
        default=str(os.environ.get("MOOMOO_SIMULATE_ACCOUNT_ID") or ""),
        help="SIMULATE account id to probe",
    )
    parser.add_argument(
        "--sample-code",
        default=None,
        help="US option contract code to probe, e.g. US.SPY261218P400000",
    )
    parser.add_argument(
        "--submit-test-order",
        action="store_true",
        help="Submit a $0.01 test order, then cancel it (needs --sample-code)",
    )
    args = parser.parse_args(argv)

    result = run_simulate_probe(
        host=args.host,
        port=args.port,
        security_firm=args.security_firm,
        account_id=args.account_id,
        sample_option_code=args.sample_code,
        submit_test_order=args.submit_test_order,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
