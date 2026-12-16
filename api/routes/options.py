"""
Options API routes
"""

import logging
import traceback

from flask import Blueprint, current_app, request

from api.routes.utils import (
    enforce_route_rate_limit,
    error_response,
    normalize_ticker_list,
    success_response,
)
from api.routes.utils import (
    ensure_opend_available as _ensure_opend_available,
)

# Set up logger
logger = logging.getLogger("api.routes.options")

bp = Blueprint("options", __name__, url_prefix="/api/options")


def get_options_service():
    """Get the registered options service singleton (lazy registry)."""
    import api

    return api.get_service("options")


def get_outcome_service():
    """Get the registered outcome service singleton (lazy registry)."""
    import api

    return api.get_service("outcome")


@bp.route("/connection-status", methods=["GET"])
def connection_status():
    """
    Get detailed connection status for debugging connection cycling issues
    """
    try:
        from core.connection_manager import MoomooConnection

        # Get pool stats
        pool_stats = MoomooConnection.get_connection_pool_stats()

        # Get connection info if available
        conn_info = None
        if get_options_service().connection:
            conn_info = get_options_service().connection.get_connection_info()

        return success_response(
            {
                "connection_pool": pool_stats,
                "service_connection": conn_info,
                "service_initialized": get_options_service().connection is not None,
            }
        )
    except Exception as e:
        logger.error(f"Error getting connection status: {e}")
        return error_response(str(e))


@bp.route("/analytics/lifecycle", methods=["GET"])
def get_trade_lifecycle():
    logger.info("GET /analytics/lifecycle request received")

    try:
        from api.services.config import get_config, get_current_identity
        from db.database import OptionsDatabase

        db = OptionsDatabase(get_config().get("db_path"))
        identity_env, identity_account = get_current_identity(db)

        ticker = request.args.get("ticker")
        event_type = request.args.get("event_type")
        try:
            limit = int(request.args.get("limit", 100))
        except (TypeError, ValueError):
            return error_response("limit must be an integer", status_code=400)
        limit = min(max(limit, 0), 1000)  # negative LIMIT means unlimited in SQLite

        events = db.get_trade_events(
            ticker=ticker,
            event_type=event_type,
            limit=limit,
            env=identity_env,
            account_id=identity_account,
        )
        analytics = db.get_trade_analytics(env=identity_env, account_id=identity_account)

        return success_response(
            {
                "events": events,
                "analytics": analytics,
                "count": len(events),
            }
        )
    except Exception as e:
        logger.error(f"Error fetching trade lifecycle: {str(e)}")
        logger.error(traceback.format_exc())
        return error_response(str(e))


# ---------------------------------------------------------------------------
# Analytics: broker-verified outcomes
# ---------------------------------------------------------------------------


@bp.route("/analytics/outcomes", methods=["GET"])
def get_outcome_analytics():
    logger.info("GET /analytics/outcomes request received")

    try:
        from api.services.config import get_current_identity

        identity_env, identity_account = get_current_identity(current_app.config.get("database"))

        ticker = request.args.get("ticker")
        if ticker:
            valid_tickers, invalid_tickers = normalize_ticker_list(ticker)
            if invalid_tickers or not valid_tickers:
                return error_response(f"Invalid ticker: {ticker}", status_code=400)
            ticker = valid_tickers[0]
        preset = request.args.get("preset")
        event_tier = request.args.get("event_tier")
        dte_bucket = request.args.get("dte_bucket")
        try:
            limit = int(request.args.get("limit", 500))
        except (TypeError, ValueError):
            return error_response("limit must be an integer", status_code=400)
        limit = min(max(limit, 1), 2000)

        service = get_outcome_service()
        payload = service.get_outcome_summary(
            env=identity_env,
            account_id=identity_account,
            ticker=ticker,
            preset=preset,
            event_tier=event_tier,
            dte_bucket=dte_bucket,
            snapshot_limit=limit,
        )
        return success_response(payload)
    except Exception as e:
        logger.error(f"Error fetching outcome analytics: {str(e)}")
        logger.error(traceback.format_exc())
        return error_response(str(e))


@bp.route("/analytics/outcomes/ingest", methods=["POST"])
def ingest_outcome_evidence():
    """Ingest broker fills/fees/cash flows (query-only) for outcome tracking."""
    logger.info("POST /analytics/outcomes/ingest request received")

    try:
        unavailable_response = _ensure_opend_available()
        if unavailable_response:
            return unavailable_response
        allowed, retry_after = enforce_route_rate_limit(
            "outcomes-ingest", request.remote_addr or "local", max_requests=6, window_seconds=60
        )
        if not allowed:
            return error_response("Rate limit exceeded", status_code=429, retry_after=retry_after)

        try:
            days = int(request.args.get("days", 90))
        except (TypeError, ValueError):
            return error_response("days must be an integer", status_code=400)
        days = min(max(days, 1), 3650)  # windowed: each broker query covers at most 90 days
        try:
            cash_flow_days = int(request.args.get("cash_flow_days", 7))
        except (TypeError, ValueError):
            return error_response("cash_flow_days must be an integer", status_code=400)
        cash_flow_days = min(max(cash_flow_days, 0), 30)

        service = get_outcome_service()
        result = service.ingest_broker_evidence(days=days, cash_flow_days=cash_flow_days)
        if not result.get("ok"):
            return error_response(
                result.get("error") or "Outcome ingestion failed", status_code=502, **{"broker_result": result}
            )
        return success_response(result)
    except Exception as e:
        logger.error(f"Error ingesting outcome evidence: {str(e)}")
        logger.error(traceback.format_exc())
        return error_response(str(e))


@bp.route("/analytics/pnl", methods=["GET"])
def get_account_pnl():
    """Broker-truth account P&L per underlying (local SQLite only, no OpenD)."""
    logger.info("GET /analytics/pnl request received")

    try:
        from api.services.account_pnl_service import build_account_pnl_payload
        from api.services.config import get_current_identity

        database = current_app.config.get("database")
        if database is None:
            return error_response("Database unavailable", status_code=503)

        identity_env, identity_account = get_current_identity(database)
        payload = build_account_pnl_payload(database, identity_env, identity_account)
        return success_response(payload)
    except Exception as e:
        logger.error(f"Error building account P&L: {str(e)}")
        logger.error(traceback.format_exc())
        return error_response(str(e))
