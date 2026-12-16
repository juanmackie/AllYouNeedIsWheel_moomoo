"""
Auto-Trader API
Flask application initialization and configuration.

Import hierarchy (to avoid circular imports):
- core (no dependencies)
- db (depends on core)
- api.services (depends on core, db)
- api.routes (depends on api.services)
- api (depends on all above)

Services are lazily initialized after app creation to prevent circular import issues.
"""

import base64
import hmac
import os
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from functools import partial
from urllib.parse import urlsplit

from flask import Flask, current_app, g, jsonify, request

from core.context_factory import probe_opend_status
from core.logging_config import configure_root_logging, get_logger

# Configure logging
logger = get_logger("ayniwheel.api", "api")

# Service registry for lazy initialization
# Maps service name -> factory function that creates the service. The registry is
# process-global by design: factories are pure constructors shared across apps.
_service_registry = {}
# Serializes lazy construction so concurrent first access builds each service once.
# Must be reentrant: a factory may resolve a sibling service through get_service()
# (e.g. wheel_runner -> options) while this lock is already held by the same thread.
_service_construction_lock = threading.RLock()
# Fallback instance store used when no Flask app context is active (tests/scripts).
# Inside a request context, instances live on current_app.extensions (per-app), so
# two apps built with different configs (e.g. distinct test databases) never share
# a service instantiated under another app's context.
_SERVICE_EXT_KEY = "ayniwheel_service_instances"
_service_instances_fallback = {}


# --- Loopback HTTP trust boundary (S01) ---
# Single-user loopback app. The server binds to 127.0.0.1, but the HTTP layer must
# also reject cross-origin requests and invalid Host headers so a page served from
# an untrusted site cannot drive state-changing routes (same-origin-policy-defying
# form POSTs / DNS-rebinding style Host tricks).
_STATE_CHANGING_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def _loopback_hostname(host: str) -> bool:
    """True when a bare host (no port) is a loopback address."""
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "::1", "::ffff:127.0.0.1"):
        return True
    if host.startswith("127.") and host.count(".") == 3:
        try:
            return all(0 <= int(octet) <= 255 for octet in host.split("."))
        except ValueError:
            return False
    return False


def _loopback_netloc(netloc: str) -> bool:
    """True when a Host header / Origin netloc (possibly with port) is loopback.

    The authority is parsed strictly: userinfo is rejected, a port must be
    numeric, and a bare IPv6 address must be bracketed.
    """
    netloc = (netloc or "").strip()
    if not netloc or "@" in netloc:
        return False
    if netloc.startswith("["):
        host, _, rest = netloc[1:].partition("]")
        if not host or (rest and (not rest.startswith(":") or not rest[1:].isdigit())):
            return False
        return _loopback_hostname(host)
    if netloc.count(":") > 1:
        return False
    host, _, port = netloc.partition(":")
    if port and not port.isdigit():
        return False
    return _loopback_hostname(host)


def is_loopback_host(host_header: str) -> bool:
    """Validate a raw Host header value (e.g. ``127.0.0.1:8000``)."""
    return _loopback_netloc(host_header)


def is_loopback_origin(origin_header: str) -> bool:
    """Validate an Origin header: http(s) and a loopback authority only."""
    origin = (origin_header or "").strip()
    if not origin:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if parts.username or parts.password:
        return False
    return _loopback_netloc(parts.netloc)


def _trust_boundary_denied(reason: str):
    logger.warning("Rejected request outside loopback trust boundary: %s", reason)
    payload = {
        "success": False,
        "error": "Request rejected: connection must originate from a loopback origin.",
        "error_code": "loopback_trust_boundary",
        "reason": reason,
    }
    return (jsonify(payload), 403)


def parse_trusted_hosts(raw_hosts) -> frozenset[str]:
    """Parse comma-separated trusted hosts/authorities; wildcard '*' is rejected."""
    if not raw_hosts:
        return frozenset()
    if isinstance(raw_hosts, (list, tuple, set, frozenset)):
        items = raw_hosts
    else:
        items = str(raw_hosts).split(",")
    cleaned = set()
    for item in items:
        entry = str(item or "").strip().lower()
        if not entry or entry == "*":
            continue
        cleaned.add(entry)
    return frozenset(cleaned)


def _netloc_allowed(netloc: str, trusted_hosts: frozenset[str]) -> bool:
    if _loopback_netloc(netloc):
        return True
    if not trusted_hosts:
        return False
    normalized = (netloc or "").strip().lower()
    if not normalized:
        return False
    if normalized in trusted_hosts:
        return True
    bare = normalized.split("]", 1)[0].lstrip("[") if normalized.startswith("[") else normalized.rsplit(":", 1)[0]
    return bare in trusted_hosts


def _origin_allowed(origin_header: str, trusted_hosts: frozenset[str]) -> bool:
    if is_loopback_origin(origin_header):
        return True
    if not trusted_hosts:
        return False
    origin = (origin_header or "").strip()
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return False
    return _netloc_allowed(parts.netloc, trusted_hosts)


def _extract_request_secret(req) -> str:
    header = (req.headers.get("Authorization") or "").strip()
    if not header:
        return ""
    scheme, _, token = header.partition(" ")
    scheme_lower = scheme.lower()
    if scheme_lower == "bearer":
        return token.strip()
    if scheme_lower == "basic":
        try:
            decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
        except Exception:
            return ""
        if ":" in decoded:
            return decoded.split(":", 1)[1]
    return ""


def _unauthorized_response():
    response = jsonify(
        {
            "success": False,
            "error": "Authentication required.",
            "error_code": "auth_required",
        }
    )
    response.status_code = 401
    response.headers["WWW-Authenticate"] = 'Basic realm="AYNIWHEEL", charset="UTF-8"'
    return response


def _enforce_request_security(req, *, trusted_hosts: frozenset[str], auth_token: str):
    if not _netloc_allowed(req.host, trusted_hosts):
        return _trust_boundary_denied("invalid_host")
    if req.path == "/health" and req.method in ("GET", "HEAD"):
        return None
    if req.method in _STATE_CHANGING_METHODS:
        origin = req.headers.get("Origin")
        if origin and not _origin_allowed(origin, trusted_hosts):
            return _trust_boundary_denied("disallowed_origin")
    if auth_token:
        supplied = _extract_request_secret(req)
        # Compare bytes: compare_digest() raises TypeError on non-ASCII str,
        # which would turn a bad credential into a 500 instead of a 401.
        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), auth_token.encode("utf-8")):
            return _unauthorized_response()
    return None


def _resolve_secret_key(config=None):
    config = config or {}
    secret_key = config.get("SECRET_KEY") or os.environ.get("SECRET_KEY")
    if secret_key and secret_key != "dev":
        return secret_key

    env_name = (os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "").strip().lower()
    in_dev_or_test = bool(
        config.get("TESTING")
        or config.get("DEBUG")
        or env_name in {"dev", "development", "test", "testing"}
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("FLASK_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
    )

    if secret_key == "dev" and not in_dev_or_test:
        logger.warning("Ignoring insecure default SECRET_KEY=dev outside dev/test")
    elif not secret_key and not in_dev_or_test:
        logger.warning("SECRET_KEY was not set; using an ephemeral fallback secret")

    if in_dev_or_test and secret_key == "dev":
        return secret_key

    return secrets.token_urlsafe(32)


def register_service(name, factory):
    """
    Register a service factory for lazy initialization.

    Args:
        name: Service name (e.g., 'options', 'portfolio')
        factory: Callable that creates the service instance
    """
    _service_registry[name] = factory
    logger.debug(f"Registered service factory: {name}")


def _get_service_store():
    """Return the app-scoped instance dict, falling back to a module store when no
    Flask app context is active (e.g. clear_service_cache() invoked from a script)."""
    try:
        return current_app.extensions.setdefault(_SERVICE_EXT_KEY, {})
    except RuntimeError:
        return _service_instances_fallback


def get_service(name):
    """
    Get or create a registered service.

    Args:
        name: Service name

    Returns:
        Service instance

    Raises:
        ValueError: If service is not registered
    """
    if name not in _service_registry:
        logger.error(f"Unknown service requested: {name}")
        raise ValueError(f"Unknown service: {name}")

    store = _get_service_store()
    # Serialize lazy construction so concurrent first access builds each service once.
    with _service_construction_lock:
        if name in store:
            return store[name]
        instance = _service_registry[name]()
        store[name] = instance
    logger.debug(f"Created service instance: {name}")
    return instance


def clear_service_cache():
    """Clear service instances (useful for testing). Works inside or outside a
    request context: clears the active app's store and the fallback store."""
    try:
        current_app.extensions.pop(_SERVICE_EXT_KEY, None)
    except RuntimeError:
        pass
    _service_instances_fallback.clear()


def create_app(config=None):
    """
    Create and configure the Flask application.

    Args:
        config (dict, optional): Configuration dictionary

    Returns:
        Flask: Configured Flask application
    """
    logger.info("Creating API application")
    app = Flask(__name__, static_folder="../frontend/static", template_folder="../frontend/templates")

    # Single-user loopback app: same-origin templates/JS only, no CORS.
    # Default configuration
    app.config.from_mapping(
        SECRET_KEY=_resolve_secret_key(config),
        DATABASE="sqlite:///:memory:",
    )

    # Override with passed config
    if config:
        app.config.update(config)
        logger.debug("Applied custom configuration")

    # Service/core modules log through plain named loggers; without a root
    # handler their scan timings and warnings are dropped (not just filtered).
    configure_root_logging("api")

    # Register services AFTER app is created
    # This prevents circular imports: app -> routes -> services -> app
    logger.info("Registering service factories")
    _register_services()

    _register_blueprints(app)
    logger.info("Registered API blueprints")

    trusted_hosts = parse_trusted_hosts(
        app.config.get("WHEEL_TRUSTED_HOSTS") or os.environ.get("WHEEL_TRUSTED_HOSTS") or ""
    )
    auth_token = str(app.config.get("WHEEL_AUTH_TOKEN") or os.environ.get("WHEEL_AUTH_TOKEN") or "").strip()
    if trusted_hosts and not auth_token:
        raise ValueError("WHEEL_TRUSTED_HOSTS requires WHEEL_AUTH_TOKEN to be configured")

    @app.before_request
    def enforce_loopback_trust_boundary():
        # S01: reject invalid Host headers, cross-origin state-changing requests,
        # and unauthenticated requests when remote access auth is enabled.
        return _enforce_request_security(request, trusted_hosts=trusted_hosts, auth_token=auth_token)

    @app.before_request
    def log_request_start():
        g.request_started_at = time.time()
        g.request_id = request.headers.get("X-Request-Id", str(uuid.uuid4()))

    @app.after_request
    def log_request_end(response):
        started_at = getattr(g, "request_started_at", None)
        elapsed_ms = int((time.time() - started_at) * 1000) if started_at else None
        request_id = getattr(g, "request_id", "")
        if request.path.startswith("/static/"):
            response.headers.setdefault("X-Request-Id", request_id)
            return response

        if elapsed_ms is None:
            logger.info(
                "request completed method=%s path=%s status=%s request_id=%s",
                request.method,
                request.path,
                response.status_code,
                request_id,
            )
        else:
            logger.info(
                "request completed method=%s path=%s status=%s duration_ms=%s request_id=%s",
                request.method,
                request.path,
                response.status_code,
                elapsed_ms,
                request_id,
            )
        response.headers.setdefault("X-Request-Id", request_id)
        return response

    @app.route("/health")
    def health_check():
        logger.debug("Health check endpoint called")

        database_status = "unknown"
        try:
            database = current_app.config.get("database")
            if database is not None:
                with sqlite3.connect(str(database.db_path)) as conn:
                    conn.execute("SELECT 1")
                database_status = "available"
            else:
                database_status = "unavailable"
        except Exception as exc:
            logger.warning("Health check database probe failed: %s", exc, exc_info=True)
            database_status = "error"

        try:
            opend_status = probe_opend_status(
                host=current_app.config.get("connection_config", {}).get("host", "127.0.0.1"),
                port=current_app.config.get("connection_config", {}).get("port", 11111),
            )
        except Exception as exc:
            logger.warning("Health check OpenD probe failed: %s", exc, exc_info=True)
            opend_status = {"status": "error"}

        opend_state = opend_status.get("status", "unknown")
        overall_status = "healthy" if database_status == "available" and opend_state == "connected" else "degraded"
        return {
            "status": overall_status,
            "database": database_status,
            "opend": opend_state,
            "timestamp": datetime.now().isoformat(),
        }

    @app.route("/api/system/opend-status")
    def opend_status():
        connection_config = current_app.config.get("connection_config", {})
        host = connection_config.get("host", "127.0.0.1")
        port = connection_config.get("port", 11111)
        return probe_opend_status(host=host, port=port)

    logger.info("API application created successfully")
    return app


def _register_blueprints(app):
    """Register HTTP blueprints; imports stay local to avoid import cycles."""
    from api.routes import earnings, options, portfolio, run, settings, strategies, watchlist

    app.register_blueprint(portfolio.bp)
    app.register_blueprint(options.bp)
    app.register_blueprint(earnings.bp)
    app.register_blueprint(settings.bp)
    app.register_blueprint(watchlist.bp)
    app.register_blueprint(run.bp)
    app.register_blueprint(strategies.bp)


def _register_services():
    """
    Register all service factories.

    This is called after the app is created to avoid circular imports.
    Services are created lazily when first accessed via get_service().
    """
    # Import services here to avoid circular imports at module level
    from api.services.options_service import OptionsService
    from api.services.portfolio_service import PortfolioService

    # Register service factories (not instances yet)
    register_service("options", OptionsService)
    register_service("portfolio", PortfolioService)

    def _create_iv_earnings_service():
        from api.services.config import get_config
        from api.services.iv_earnings_service import IVEarningsService
        from db.database import OptionsDatabase

        db = OptionsDatabase(get_config().get("db_path"))
        return IVEarningsService(db)

    register_service("ivearnings", _create_iv_earnings_service)

    def _create_wheel_runner():
        from flask import current_app

        from api.services.fills_service import refresh_fill_evidence
        from api.services.roll_diagnostics import build_roll_decisions
        from core.wheel_runner import WheelRunner

        config = current_app.config.get("connection_config", {})
        # Resolve dependency services eagerly: the runner may execute on the
        # background wheel-refresh thread, which has no Flask app context.
        options_service = get_service("options")
        iv_earnings = get_service("ivearnings")
        database = current_app.config.get("database")

        def _refresh_campaign_evidence():
            # Owner decision (2026-10-17): fills are pulled on every refresh
            # (query-only, idempotent). Expiry inference and premium-adjusted
            # basis remain gated by G1 (docs/broker-history-capability.md).
            result = refresh_fill_evidence(
                options_service.ensure_connection(),
                database,
                history_start=config.get("broker_history_start"),
            )
            helper = getattr(options_service, "portfolio_context_helper", None)
            if helper is not None:
                helper.set_campaign_refresh_evidence(result)
            return result

        def _refresh_stale_event_context(portfolio_context) -> dict:
            """Best-effort, bounded refresh of stale earnings/ex-dividend context
            ahead of a broker scan. Composed in the api layer (the injected
            callable contract keeps core free of api imports)."""
            from core.ticker_utils import earnings_underlying_ticker

            tickers = set()
            if isinstance(portfolio_context, dict):
                for key in ("positions", "short_calls", "short_puts"):
                    slot = portfolio_context.get(key) or {}
                    if isinstance(slot, dict):
                        tickers.update(earnings_underlying_ticker(k) for k in slot.keys() if isinstance(k, str))
            service = getattr(iv_earnings, "refresh_stale_event_context", None)
            if service is None:
                return {"refreshed": 0, "errors": 0, "skipped": len(tickers)}
            # Watchlist names take the bulk calendar path only; holdings stay
            # the positional tickers that also get per-ticker provider jobs.
            try:
                watchlist = options_service.get_effective_watchlist()
            except Exception as exc:
                logger.debug("Watchlist unavailable for event context refresh: %s", exc)
                watchlist = []
            return service(sorted(tickers), watchlist_tickers=watchlist)

        def _run_retention_maintenance() -> None:
            """Time-gated retention sweep, composed here so core stays database-free."""
            from db.maintenance import maybe_prune_retained_data

            maybe_prune_retained_data(current_app.config.get("database"))

        return WheelRunner(
            db=current_app.config.get("database"),
            options_service=options_service,
            config=config,
            roll_diagnostics_provider=partial(build_roll_decisions, iv_earnings=iv_earnings),
            event_context_refresher=_refresh_stale_event_context,
            fills_ingest_provider=_refresh_campaign_evidence,
            maintenance_hook=_run_retention_maintenance,
        )

    register_service("wheel_runner", _create_wheel_runner)

    def _create_strategy_lab():
        from flask import current_app

        from api.services.strategy_lab_service import StrategyLabService

        options_service = get_service("options")
        return StrategyLabService(
            connection_provider=options_service.ensure_connection,
            watchlist_provider=options_service.watchlist_manager,
            database=current_app.config.get("database"),
        )

    register_service("strategy_lab", _create_strategy_lab)

    def _create_outcome_service():
        from api.services.config import get_config
        from api.services.outcome_service import OutcomeService
        from db.database import OptionsDatabase

        db = OptionsDatabase(get_config().get("db_path"))

        def _connected_broker_connection():
            options = get_service("options")
            if options is None:
                return None
            return options.ensure_connection()

        return OutcomeService(db, connection_provider=_connected_broker_connection)

    register_service("outcome", _create_outcome_service)
