"""
Pure scoring, ranking, and CSP gate helpers.

Extracted from wheel_decision.py and recommendation_ranking.py so offline
research can import the production rules without application logging setup.
All functions are stateless helpers with no service dependencies.
"""

import logging
from datetime import datetime, timezone
from math import floor, isfinite
from zoneinfo import ZoneInfo

from core.sizing import remaining_underlying_capital
from core.ticker_utils import earnings_underlying_ticker
from core.utils import safe_float

logger = logging.getLogger(__name__)

# US equity options trade on exchanges quoting in America/New_York time.
NY_TZ = ZoneInfo("America/New_York")

# ── Named constants for score thresholds ─────────────────────────────────
# Only thresholds with live consumers live here; preset values come from
# core/presets.py and cache TTLs from their call sites.

# Secondary composite weights. These explain qualification quality but never

# Max loss estimates
PUT_MAX_LOSS_ESTIMATE_PCT = 0.10

STALE_QUOTE_THRESHOLD = 300  # seconds

# Capital efficiency
ACCOUNT_VALUE_MIN = 1

# Roll pressure
ROLL_THETA_HIGH_THRESHOLD = 0.50  # daily theta decay ($) considered high


def _clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    return max(minimum, min(maximum, value))


def _calculate_mid_price(bid: float, ask: float, last: float = 0.0) -> float:
    bid = float(bid or 0)
    ask = float(ask or 0)
    last = float(last or 0)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2
    if bid > 0:
        return bid
    if ask > 0:
        return ask
    if last > 0:
        return last
    return 0.0


def parse_broker_timestamp(ts: object) -> "datetime | None":
    """Parse a Moomoo broker ``update_time`` into a tz-aware datetime (NY).

    Moomoo timestamps are quoted in the US exchange local time (Eastern).
    Naive strings are localized to ``America/New_York``; already-aware values
    are converted. Returns ``None`` when the value is missing or unparseable
    so callers can fail closed.
    """
    if ts is None:
        return None
    if isinstance(ts, datetime):
        dt = ts
    else:
        text = str(ts).strip()
        if not text:
            return None
        candidate_formats = (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y/%m/%d %H:%M:%S",
        )
        dt = None
        for fmt in candidate_formats:
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            # Last resort: let Python try ISO parsing.
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=NY_TZ)
    return dt.astimezone(NY_TZ)


def is_crossed_market(bid: float, ask: float) -> bool:
    """Return True when the ask is below the bid (invalid broker quote)."""
    try:
        return float(ask or 0) < float(bid or 0)
    except (TypeError, ValueError):
        return False


def quote_is_stale(
    update_time: object,
    as_of_utc: "datetime | None" = None,
    max_age_sec: "int | None" = None,
) -> bool:
    """Return True when the broker quote timestamp is missing/invalid/stale.

    ``as_of_utc`` should be the current UTC time; defaults to now. A quote with
    no parseable broker time, or older than ``max_age_sec``, is stale.
    """
    if max_age_sec is None:
        max_age_sec = STALE_QUOTE_THRESHOLD
    parsed = parse_broker_timestamp(update_time)
    if parsed is None:
        return True
    if as_of_utc is None:
        as_of_utc = datetime.now(timezone.utc)
    # Normalize the reference instant to NY for an apples-to-apples comparison.
    as_of_ny = as_of_utc.astimezone(NY_TZ)
    age = (as_of_ny - parsed).total_seconds()
    # A future timestamp is clock skew, not freshness (matches fresh_quote_map).
    return age < 0 or age > max_age_sec


def classify_event_tier(earnings_info: dict | None, dte: float, security_type: str = "stock") -> str:
    """Classify event evidence without creating an actionable external signal."""
    kind = str(security_type or "stock").strip().lower()
    if kind in {"etf", "index"}:
        return "event_not_applicable"
    if not isinstance(earnings_info, dict):
        return "event_unknown"
    if earnings_info.get("data_stale") or earnings_info.get("fetch_status") not in {"success"}:
        return "event_unknown"
    days_to_earnings = earnings_info.get("days_to_earnings")
    if days_to_earnings is None:
        return "event_unknown"
    try:
        days = int(days_to_earnings)
        days_to_expiry = int(dte)
    except (TypeError, ValueError):
        return "event_unknown"
    if days > days_to_expiry:
        return "event_safe"
    if 0 <= days <= days_to_expiry:
        return "earnings_before_expiry"
    return "event_unknown"


def premium_velocity_per_day(premium_per_contract: float, dte: float) -> float:
    """Return premium velocity as premium dollars per day to expiration."""
    try:
        premium = float(premium_per_contract or 0)
        days = float(dte or 0)
    except (TypeError, ValueError):
        return 0.0
    if premium <= 0 or days <= 0:
        return 0.0
    velocity = premium / days
    logger.debug("premium_velocity ticker=NA premium=%.2f dte=%.0f velocity=%.4f", premium, days, velocity)
    return velocity


def capital_velocity_per_day(premium_per_contract: float, capital_base: float, dte: float) -> float:
    """Return executable premium as a fraction of deployed capital per day.

    ``capital_base`` is the cash secured by a put (strike * 100) or the
    underlying value covered by a call (stock price * 100). The result is a
    decimal; multiplying it by 365 * 100 gives an annualized percentage.
    """
    try:
        premium = float(premium_per_contract or 0)
        capital = float(capital_base or 0)
        days = float(dte or 0)
    except (TypeError, ValueError):
        return 0.0
    if premium <= 0 or capital <= 0 or days <= 0:
        return 0.0
    return premium / (capital * days)


def _compute_roll_pressure(decision) -> float:
    """
    Compute roll_pressure (0-100) for an open position.

    Combines DTE remaining, % distance to strike, extrinsic value remaining,
    and theta decay rate. Higher theta means higher time decay urgency.
    """
    dte_component = _clamp(1 - (decision.dte / 45)) * 100 if decision.dte >= 0 else 100

    if decision.option_type == "CALL":
        if decision.strike > 0 and decision.stock_price > 0:
            distance_pct = ((decision.strike - decision.stock_price) / decision.strike) * 100
        else:
            distance_pct = 50
    else:
        if decision.strike > 0 and decision.stock_price > 0:
            distance_pct = ((decision.stock_price - decision.strike) / decision.strike) * 100
        else:
            distance_pct = 50

    if distance_pct <= 0:
        distance_component = 100
    elif distance_pct < 10:
        distance_component = _clamp(1 - (distance_pct / 10)) * 100
    else:
        distance_component = 0

    extrinsic = decision.extrinsic_remaining
    if extrinsic <= 0:
        extrinsic_component = 100
    elif extrinsic < 0.10:
        extrinsic_component = _clamp(1 - (extrinsic / 0.10)) * 100
    else:
        extrinsic_component = 0

    theta_abs = abs(decision.theta)
    if theta_abs >= 1.0:
        theta_component = 100
    elif theta_abs >= ROLL_THETA_HIGH_THRESHOLD:
        theta_component = 50 + _clamp((theta_abs - ROLL_THETA_HIGH_THRESHOLD) / 0.50) * 50
    elif theta_abs > 0:
        theta_component = _clamp(theta_abs / ROLL_THETA_HIGH_THRESHOLD) * 50
    else:
        theta_component = 0

    pressure = dte_component * 0.35 + distance_component * 0.40 + extrinsic_component * 0.10 + theta_component * 0.15
    return round(_clamp(pressure / 100) * 100, 1)


def _compute_profit_target_progress(decision, target_pct: float = 50.0) -> float:
    """
    Compute progress toward the premium capture target from measured P&L.

    Unknown entry credit stays at zero progress; elapsed time and expiration
    never stand in for profit.
    """
    captured = getattr(decision, "captured_profit_pct", None)
    if captured is None or target_pct <= 0:
        return 0.0
    return round(_clamp(float(captured) / float(target_pct)) * 100, 1)


def _compute_size_fit(decision, portfolio_context: dict) -> float:
    """
    Compute size_fit (0-100): how well the contract fits the portfolio.

    For CALLs: based on shares owned vs contracts needed.
    For PUTs: based on cash available vs cash required.
    """
    if decision.option_type == "CALL":
        shares_owned = float(portfolio_context.get("positions", {}).get(decision.ticker, {}).get("position", 0) or 0)
        if shares_owned <= 0:
            return 0.0
        needed = decision.max_contracts * 100
        if needed <= 0:
            return 0.0
        fit = _clamp(shares_owned / needed) * 100
    else:
        cash_balance = float(portfolio_context.get("cash_balance", 0) or 0)
        available_cash = float(
            portfolio_context.get("cash_available_for_csp", portfolio_context.get("available_cash", cash_balance)) or 0
        )
        if decision.cash_required <= 0:
            return 50.0
        if available_cash <= 0:
            return 0.0
        fit = _clamp(available_cash / decision.cash_required) * 100

    return round(fit, 1)


def _compute_max_contracts(decision, portfolio_context: dict, sizing_profile: dict | None = None) -> int:
    """Compute the maximum contract count allowed by hard cash/exposure limits.

    CSP capacity is constrained by true unreserved cash and the preset's
    ``max_buying_power_pct_per_csp``. Missing or invalid sizing configuration
    fails closed at zero contracts. Covered calls use available lots.
    """
    try:
        max_contracts = max(int(decision.max_contracts or 0), 0)
        cash_required = max(float(decision.cash_required or 0), 0.0)
        cash_available = max(
            float(
                portfolio_context.get(
                    "cash_available_for_csp",
                    portfolio_context.get("available_cash", portfolio_context.get("cash_balance", 0)),
                )
                or 0
            ),
            0.0,
        )
    except (TypeError, ValueError):
        return 0
    if max_contracts <= 0:
        return 0
    if decision.option_type == "CALL":
        return max_contracts
    if (
        not all(isfinite(value) for value in (cash_required, cash_available))
        or cash_required <= 0
        or cash_available <= 0
    ):
        return 0

    profile = sizing_profile or {}
    try:
        raw_max_pct = float(profile.get("max_buying_power_pct_per_csp", 0))
    except (TypeError, ValueError):
        return 0
    if not isfinite(raw_max_pct):
        return 0
    max_pct = max(0.0, min(raw_max_pct, 100.0))
    position_budget = cash_available * (max_pct / 100.0)
    by_budget = floor(position_budget / cash_required)
    if "max_account_exposure_pct_per_underlying" in profile:
        remaining_exposure = remaining_underlying_capital(decision.ticker, portfolio_context, profile)
        if remaining_exposure is None:
            return 0
        by_budget = min(by_budget, floor(remaining_exposure / cash_required))
    return min(by_budget, max_contracts)


def _compute_recommended_contracts(decision, portfolio_context: dict, sizing_profile: dict | None = None) -> int:
    """Compute the recommended size within the hard maximum capacity.

    Kept as a separate policy seam so recommendation sizing can become more
    conservative than the hard ceiling without changing ``max_contracts``.
    """
    return _compute_max_contracts(decision, portfolio_context, sizing_profile)


def _compute_expected_move_buffer(decision) -> float:
    """
    Compute expected move buffer (%).

    Uses IV and DTE to estimate the 1-standard-deviation expected move,
    then compares it to the current OTM distance.
    """
    if decision.stock_price <= 0 or decision.implied_volatility <= 0 or decision.dte <= 0:
        return 0.0

    # Normalize IV to decimal form (safety net for Moomoo percentage format)
    iv = decision.implied_volatility
    if iv > 3.0:
        iv = iv / 100.0

    expected_move = decision.stock_price * iv * ((decision.dte / 365) ** 0.5)
    expected_move_pct = (expected_move / decision.stock_price) * 100
    buffer = decision.otm_pct - expected_move_pct
    return round(buffer, 1)


LEVERAGED_ETF = "leveraged_etf"
EARNINGS_BEFORE_EXPIRY = "earnings_before_expiry"
EARNINGS_UNKNOWN = "earnings_unknown"


def candidate_field(candidate: dict, field: str, default=None):
    """Read a field from the candidate or its embedded wheel_decision."""
    decision = candidate.get("wheel_decision") or {}
    value = candidate.get(field)
    return decision.get(field, default) if value is None else value


def rank_velocity(candidate: dict) -> float:
    """Executable-bid premium velocity (bid × 100 ÷ DTE)."""
    explicit = candidate_field(candidate, "premium_velocity_per_day")
    if explicit is not None:
        try:
            return float(explicit or 0)
        except (TypeError, ValueError):
            pass
    bid_premium = candidate_field(candidate, "bid_premium_per_contract")
    if bid_premium is None:
        bid = candidate_field(candidate, "bid", 0) or 0
        bid_premium = float(bid) * 100
    dte = safe_float(candidate_field(candidate, "dte", 0), default=0.0) or 0.0
    return premium_velocity_per_day(safe_float(bid_premium, default=0.0) or 0.0, dte)


def rank_capital_velocity(candidate: dict) -> float:
    """Return executable premium per secured dollar per day for ranking."""
    explicit = candidate_field(candidate, "capital_velocity_per_day")
    if explicit is not None:
        try:
            return float(explicit or 0)
        except (TypeError, ValueError):
            pass

    annualized = candidate_field(candidate, "annualized_return")
    if annualized is not None:
        try:
            # annualized_return is stored as a percentage, while this helper
            # returns a decimal daily rate.
            return float(annualized or 0) / (365 * 100)
        except (TypeError, ValueError):
            pass

    bid_premium = candidate_field(candidate, "bid_premium_per_contract")
    if bid_premium is None:
        bid = candidate_field(candidate, "bid", 0) or 0
        bid_premium = float(bid) * 100
    option_type = str(candidate_field(candidate, "option_type", "")).upper()
    capital_base = safe_float(candidate_field(candidate, "strike", 0), default=0.0) * 100
    if option_type == "CALL":
        capital_base = safe_float(candidate_field(candidate, "stock_price", 0), default=0.0) * 100
    dte = safe_float(candidate_field(candidate, "dte", 0), default=0.0) or 0.0
    return capital_velocity_per_day(safe_float(bid_premium, default=0.0) or 0.0, capital_base, dte)


def rank_key(candidate: dict):
    return (
        -rank_capital_velocity(candidate),
        -rank_velocity(candidate),
        str(candidate.get("ticker", "")).upper(),
        str(candidate.get("expiration", "")),
        float(candidate.get("strike", 0) or 0),
        str(candidate_field(candidate, "option_type", "")).upper(),
    )


def csp_tail_risk_gate(candidate: dict, leveraged_tickers=()) -> tuple[str, str] | None:
    """Return (reason_code, reason_text) when a new CSP must stay research-only, else None.

    Owner decision 2026-10-23. Checks run in order: leveraged or inverse ETF,
    then earnings inside expiry, then unknown earnings (missing or empty
    event_tier). event_safe and event_not_applicable (non-leveraged ETF or index)
    pass. Ranking order is unchanged. Covered calls and rolls of held positions
    are not gated.
    """
    underlying = earnings_underlying_ticker(str(candidate.get("ticker") or "")).upper()
    leveraged = {earnings_underlying_ticker(str(t or "")).upper() for t in leveraged_tickers}
    leveraged.discard("")
    if underlying and underlying in leveraged:
        return (
            LEVERAGED_ETF,
            "Research-only: leveraged/inverse ETF — daily-reset gap risk is larger than the premium shows",
        )
    event_tier = str(candidate.get("event_tier") or "")
    if event_tier == "earnings_before_expiry":
        earnings_date = candidate.get("earnings_date") or "a known date"
        return EARNINGS_BEFORE_EXPIRY, f"Research-only: earnings on {earnings_date} fall before expiry"
    if event_tier in {"", "event_unknown"}:
        return EARNINGS_UNKNOWN, "Research-only: earnings date unknown — cannot confirm it falls after expiry"
    return None
