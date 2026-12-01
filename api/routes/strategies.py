"""Research strategy lab routes.

``POST /api/strategies/scan`` runs the explicit, bounded, read-only scan for
the three r/optionstrading strategy lanes. It is separate from ``/api/run``:
nothing here enters the immutable wheel snapshot, the copy surface, or the
trading ledger.
"""

import logging

from flask import Blueprint, jsonify, request

logger = logging.getLogger("api.routes.strategies")

bp = Blueprint("strategies", __name__, url_prefix="/api/strategies")


@bp.route("/scan", methods=["POST"])
def scan():
    """Run one strategy-lab scan against Moomoo (query-only, rate-limited)."""
    from api.routes.utils import enforce_route_rate_limit, error_response

    allowed, retry_after = enforce_route_rate_limit(
        "strategies_scan", request.remote_addr or "local", max_requests=4, window_seconds=60
    )
    if not allowed:
        return error_response("Rate limit exceeded", status_code=429, retry_after=retry_after)

    import api

    try:
        payload = api.get_service("strategy_lab").scan()
    except Exception as exc:
        logger.exception("Strategy lab scan failed")
        return error_response(
            f"Strategy scan failed: {exc}" if str(exc) else "Strategy scan failed",
            status_code=503,
            error_code="strategy_scan_failed",
        )
    return jsonify(payload)
