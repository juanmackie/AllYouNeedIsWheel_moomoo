"""
Portfolio API routes
"""

import hashlib
import json
import math

from flask import Blueprint, current_app, jsonify, request

from api.routes.source_policy import attach_source_policy, build_account_source_policy
from api.routes.utils import ensure_opend_available as _ensure_opend_available
from api.routes.utils import error_response
from core.logging_config import get_logger

bp = Blueprint("portfolio", __name__, url_prefix="/api/portfolio")


def get_portfolio_service():
    """Get the registered portfolio service singleton (lazy registry)."""
    import api

    return api.get_service("portfolio")


logger = get_logger("api.routes.portfolio", "api")


def _positive_nav_history(history):
    """Drop invalid NAV samples before charting or pace calculations."""
    result = []
    for snapshot in history or []:
        if not isinstance(snapshot, dict):
            continue
        try:
            nav = float(snapshot.get("net_liquidation", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(nav) or nav <= 0:
            continue
        result.append({**snapshot, "net_liquidation": nav})
    return result


def _typed_read(database, reader_name, default, **kwargs):
    """Call an optional repository reader and enforce the expected container type.

    A missing reader, a rejected call, or an unexpected return type yields
    ``default`` so the growth contract degrades to an explicit gap instead of
    failing the whole history read.
    """
    reader = getattr(database, reader_name, None)
    if reader is None:
        return default
    try:
        value = reader(**kwargs)
    except (TypeError, AttributeError):
        return default
    if isinstance(default, list) and not isinstance(value, list):
        return default
    if isinstance(default, dict) and not isinstance(value, dict):
        return default
    return value


def _growth_baseline_key(env, account_id):
    """Opaque, durable setting key scoped to one broker environment/account."""
    identity = f"{str(env or '').strip().upper()}|{str(account_id or '').strip()}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"growth_baseline:{digest}"


def _is_real_account_unavailable(message):
    if not message:
        return False

    return (
        "requested REAL account" in message
        or "No available real accounts" in message
        or "Nonexisting acc_id" in message
    )


def _service_unavailable_response(message, fallback_message):
    error_message = message or fallback_message
    extra = {}
    if _is_real_account_unavailable(error_message):
        # The raw broker text can name account ids; keep it server-side only.
        extra["error_code"] = "real_account_unavailable"
        extra["opend_status"] = {
            "status": "real_account_unavailable",
            "message": "Configured REAL account is unavailable",
        }
    return error_response(error_message, status_code=503, **extra)


# Mirror the endpoint without a trailing slash so clients behind a TLS proxy
# do not follow Werkzeug's absolute http:// 308 redirect (mixed content).
@bp.route("", methods=["GET"])
@bp.route("/", methods=["GET"])
def get_portfolio():
    """Get the current portfolio information (broker truth only)."""
    try:
        unavailable_response = _ensure_opend_available()
        if unavailable_response:
            return unavailable_response

        results = get_portfolio_service().get_portfolio_summary()
        if results is None or "error" in results:
            error_message = (results or {}).get("error") or get_portfolio_service().last_error
            return _service_unavailable_response(error_message, "Failed to load portfolio summary")

        return jsonify(attach_source_policy(results, build_account_source_policy("portfolio")))
    except Exception as e:
        return error_response(str(e), status_code=500)


@bp.route("/weekly-income", methods=["GET"])
def get_weekly_income():
    """
    Get weekly option income from short options expiring this Friday.

    Returns:
        A JSON response containing weekly option income data:
        {
            "positions": [
                {
                    "symbol": "NVDA",
                    "option_type": "P",
                    "strike": 850.0,
                    "expiration": "20240510",
                    "position": 10,
                    "avg_cost": 15.5,
                    "current_price": 15.5,
                    "income": 155.0
                },
                ...
            ],
            "total_income": 155.0,
            "positions_count": 1,
            "this_friday": "20240510"
        }

        Error response:
        {
            "error": "Error message",
            "positions": [],
            "total_income": 0,
            "positions_count": 0
        }
    """
    try:
        unavailable_response = _ensure_opend_available()
        if unavailable_response:
            return unavailable_response

        results = get_portfolio_service().get_weekly_option_income()

        if results.get("error"):
            payload = {"positions": [], "total_income": 0, "positions_count": 0}
            if _is_real_account_unavailable(results["error"]):
                return error_response(
                    results["error"],
                    status_code=503,
                    error_code="real_account_unavailable",
                    opend_status={
                        "status": "real_account_unavailable",
                        "message": "Configured REAL account is unavailable",
                    },
                    **payload,
                )
            return error_response(results["error"], status_code=500, **payload)

        return jsonify(attach_source_policy(results, build_account_source_policy("weekly_income"))), 200
    except Exception as e:
        payload = {"positions": [], "total_income": 0, "positions_count": 0}
        return error_response(str(e), status_code=500, **payload)


@bp.route("/history", methods=["GET"])
def get_portfolio_history():
    """
    Get persisted portfolio snapshot history (one per completed run).

    Serves equity-curve and growth-pace panels from the local snapshot store.
    Data originates from OpenD (captured at run publish time); this endpoint is
    read-only over SQLite and does not require a live OpenD connection.

    Query Parameters:
        limit: Max snapshots to return, oldest first. Default 180, max 1000.
    """
    try:
        db = current_app.config.get("database")
        if not db:
            return error_response("Database not available", status_code=503)

        raw_limit = request.args.get("limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else 180
        except (TypeError, ValueError):
            return error_response("Invalid limit — must be an integer", status_code=400)

        from api.services.config import get_current_identity

        identity_env, identity_account = get_current_identity(db)
        history = _positive_nav_history(
            db.get_portfolio_history(limit=limit, env=identity_env, account_id=identity_account)
        )
        from core.growth_mode import growth_pace
        from core.presets import WHEEL_PRESETS, get_preset

        # Pace target follows the active wheel preset (read-only effective value).
        target_multiple = 5.0
        try:
            persisted = db.get_setting("wheel_preset")
            key = persisted if persisted in WHEEL_PRESETS else None
            target_multiple = float(get_preset(key).target_account_multiple or 5.0)
        except Exception:
            pass

        # C07: the durable baseline is the true first snapshot of the account's
        # full history, independent of the chart ``limit``. The chart series stays
        # limited to ``limit`` points, but pace is derived from the unbounded
        # history so the goal never shifts as the account accumulates snapshots.
        pace_history = _positive_nav_history(
            db.get_portfolio_history(unbounded=True, env=identity_env, account_id=identity_account)
        )
        baseline_key = _growth_baseline_key(identity_env, identity_account)
        baseline = None
        try:
            stored_baseline = db.get_setting(baseline_key)
            if isinstance(stored_baseline, str) and stored_baseline:
                parsed = json.loads(stored_baseline)
                if isinstance(parsed, dict) and float(parsed.get("net_liquidation", 0) or 0) > 0:
                    baseline = parsed
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            baseline = None
        if baseline is None and pace_history:
            baseline = {
                "net_liquidation": pace_history[0]["net_liquidation"],
                "captured_at": pace_history[0].get("captured_at", ""),
            }
            try:
                db.set_setting(baseline_key, json.dumps(baseline, separators=(",", ":")))
            except Exception as exc:  # best effort: a locked DB must not fail the read
                logger.debug("Could not persist growth baseline: %s", exc)

        # Chart-ready series plus the full snapshot payloads.
        series = [
            {
                "captured_at": snap["captured_at"],
                "run_id": snap["run_id"],
                "net_liquidation": snap["net_liquidation"],
                "cash_available": snap["cash_available"],
                "cash_available_for_csp": snap["cash_available_for_csp"],
                "cash_reserved_for_csp": snap["cash_reserved_for_csp"],
            }
            for snap in history
        ]
        # C13: two different questions, two different answers.
        # - ``pace`` is the ACCOUNT-SIZE milestone (balance vs baseline * target).
        # - ``investment`` is flow-adjusted PERFORMANCE, so a deposit cannot
        #   read as growth.
        # Unadjusted annualized pace, ETA and a "required premium per day" are
        # retired from the default response: with no target date there is no
        # independently defined daily requirement, and annualizing a short NAV
        # move is what turned a deposit into a fabricated trading target.
        from core.growth_accounting import flow_adjusted_growth

        pace = growth_pace(pace_history, target_multiple=target_multiple, baseline=baseline)
        for retired in ("annualized_pace", "eta_days", "required_premium_per_day", "on_track"):
            pace[retired] = None
        pace["retired_reason"] = (
            "Unadjusted NAV pace, ETA and a required premium per day are not reported. "
            "Use investment for flow-adjusted performance."
        )
        pace["measure"] = "unadjusted_nav_change"

        cash_flows = _typed_read(db, "get_cash_flows", [], env=identity_env, account_id=identity_account, limit=100000)
        cash_flow_coverage = _typed_read(
            db, "get_cash_flow_coverage", {}, env=identity_env, account_id=identity_account
        )
        investment = flow_adjusted_growth(pace_history, cash_flows=cash_flows, coverage=cash_flow_coverage)

        payload = {
            "count": len(history),
            "series": series,
            "snapshots": history,
            "pace": pace,
            "investment": investment,
            "goal": {
                "target_multiple": target_multiple,
                "baseline_nav": pace.get("baseline_nav"),
                "baseline_at": pace.get("first_captured_at"),
                "target_nav": pace.get("target_nav"),
                "balance_milestone_reached": bool(pace.get("reached")),
                "investment_measured": investment.get("status") == "measured",
            },
            "target_multiple": target_multiple,
        }
        return jsonify(attach_source_policy(payload, build_account_source_policy("portfolio_history"))), 200
    except Exception as e:
        logger.error("Error loading portfolio history: %s", e)
        return error_response(str(e), status_code=500)
