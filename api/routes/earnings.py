"""
Earnings Routes
Earnings status and refresh endpoints.
"""

import logging

from flask import Blueprint, jsonify, request

from api import get_service
from api.routes.utils import error_response
from core.ticker_utils import earnings_underlying_ticker

logger = logging.getLogger(__name__)

bp = Blueprint("earnings", __name__, url_prefix="/api/earnings")


def _get_earnings_service():
    return get_service("ivearnings")


@bp.route("/status")
def get_earnings_status():
    """Get earnings updater status and cache statistics."""
    service = _get_earnings_service()

    return jsonify(
        {
            "status": "manual",
            "scheduler": {"running": False, "note": "automatic scheduler removed"},
            "cache_stats": service.get_cache_stats(),
            "provider": service.get_provider_status(),
        }
    )


@bp.route("/refresh", methods=["POST"])
def refresh_all_earnings():
    """Trigger a global update for all active symbols."""
    from api.routes.utils import enforce_route_rate_limit, ensure_opend_available

    # External-provider batch call; rate-limit the trigger (F-O1).
    allowed, retry_after = enforce_route_rate_limit(
        "earnings-refresh", request.remote_addr or "local", max_requests=4, window_seconds=300
    )
    if not allowed:
        return error_response("Rate limit exceeded", status_code=429, retry_after=retry_after)

    unavailable_response = ensure_opend_available()
    if unavailable_response:
        return unavailable_response

    service = _get_earnings_service()
    portfolio = get_service("portfolio")

    positions = portfolio.get_positions()
    if positions is None:
        return error_response(
            getattr(portfolio, "last_error", None) or "Failed to read broker positions",
            status_code=503,
        )

    all_tickers = set()
    for position in positions:
        normalized = earnings_underlying_ticker(str(position.get("symbol", "") or ""))
        if normalized:
            all_tickers.add(normalized)

    try:
        wm = get_service("options").watchlist_manager
        watchlist_tickers = [earnings_underlying_ticker(t.strip()) for t in wm.get_effective_watchlist() if t.strip()]
        all_tickers.update(t for t in watchlist_tickers if t)
    except Exception:
        logger.warning("Could not load watchlist tickers for earnings update", exc_info=True)

    if not all_tickers:
        return jsonify({"success": True, "updated": 0, "message": "No active symbols found"})

    result = service.batch_update_earnings(list(all_tickers))

    return jsonify(
        {
            "success": True,
            "updated_count": result["successful"],
            "failed_count": result["failed"],
            "total_attempted": len(all_tickers),
        }
    )
