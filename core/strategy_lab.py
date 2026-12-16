"""Research-only signals for the r/optionstrading strategy guide.

Three lanes, all computed from Moomoo chain quotes and the 52-week price
evidence the desk already trusts:

``condor``
    Defined-risk iron condor at the nearest 0-3 DTE expiry on a
    broker-verified index or ETF. Short strikes sit near ``|delta| 0.20`` and
    both wings share one width, so maximum loss is ``width - credit``. Ranked
    by return on maximum loss per calendar day.

``momentum_gamma``
    Directional 0-2 DTE option buy, chosen only after the latest session moved
    at least 1%. Strikes must be OTM with ``|delta|`` 0.20-0.50 (near-the-money
    gamma), ranked by gamma bought per premium dollar. This is continuation
    only: the guide's dip-rebound entry uses intraday order flow the desk
    cannot see, so it is not modelled.

``lotto``
    Cheapest 3-10 DTE OTM call with ``|delta|`` 0.02-0.10 on an underlying that
    is stretched (>= 25% below its 52-week high, or within 15% of its 52-week
    low). Ranked by drawdown, then cost.

What the source strategies use but this desk cannot observe is deliberately
absent: intraday order flow, news/rumour catalysts, and monthly-close timing.
External data may diagnose but may never create a pick, so those setups are
deleted rather than simulated. Nothing here is a copyable wheel ticket; the
caller labels every signal research-only.

Display-only chain context (put/call open-interest ratio, 25-delta skew, and
near-spot implied volatility) is computed from the same Moomoo expiry quotes.
It never gates or reorders a signal; missing fields stay None.

Pure functions only: no broker, database, Flask, or clock access.
"""

from __future__ import annotations

from datetime import date

from core.utils import normalize_iv

CONDOR = "condor"
MOMENTUM = "momentum_gamma"
LOTTO = "lotto"
STRATEGY_ORDER = (CONDOR, MOMENTUM, LOTTO)

# Expiry windows (calendar days to expiration, inclusive). The source guide
# trades 1DTE condors, 0-2DTE momentum, and short-dated/weekend lottos.
LANE_WINDOWS = {
    CONDOR: (0, 3),
    MOMENTUM: (0, 2),
    LOTTO: (3, 10),
}

# Longest evidence window a scan reads (used to size one contract directory).
LOTTO_MAX_DTE = LANE_WINDOWS[LOTTO][1]

# Source parameters.
CONDOR_SHORT_DELTA = 0.20
CONDOR_DELTA_BAND = (0.10, 0.30)
MOMENTUM_MIN_MOVE_PCT = 1.0
MOMENTUM_DELTA_BAND = (0.20, 0.50)
LOTTO_DELTA_BAND = (0.02, 0.10)
LOTTO_MIN_DRAWDOWN_PCT = 25.0
LOTTO_MAX_RANGE_POSITION = 0.15

# Executable-evidence gates: a condor whose credit is dust or a sliver of the
# wing width is not a signal. The fraction is a floor, not a quality tier.
CONDOR_MIN_CREDIT_PER_CONTRACT = 10.0
CONDOR_MIN_CREDIT_OF_WIDTH = 0.05
SKEW_DELTA_TARGET = 0.25


def _number(value, *, minimum=None):
    """Finite float, or None. Never raises on broker junk."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return None
    if minimum is not None and parsed < minimum:
        return None
    return parsed


def _expiration_date(value):
    text = str(value or "").strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return date(int(text[0:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


def select_expiry(contracts, today: date, min_dte: int, max_dte: int):
    """Nearest expiration inside ``[min_dte, max_dte]``; ISO date + DTE or None."""
    best = None
    for contract in contracts or []:
        expiry = _expiration_date((contract or {}).get("expiration"))
        if expiry is None:
            continue
        dte = (expiry - today).days
        if dte < min_dte or dte > max_dte:
            continue
        if best is None or dte < best["dte"]:
            best = {"expiration": expiry.isoformat(), "dte": dte}
    return best


def _rows(rows, right, spot):
    """Quoted rows for one right, with a usable strike and quote."""
    prepared = []
    for row in rows or []:
        if not isinstance(row, dict) or str(row.get("right", "")).upper() != right:
            continue
        strike = _number(row.get("strike"), minimum=0.0)
        if strike is None or strike <= 0 or strike == spot:
            continue
        bid = _number(row.get("bid"), minimum=0.0)
        ask = _number(row.get("ask"), minimum=0.0)
        if bid is not None and ask is not None and ask < bid:
            continue  # a crossed market is broker junk; no leg may quote from it
        item = dict(row)
        item["strike"] = strike
        prepared.append(item)
    return prepared


def _delta(row):
    return abs(_number(row.get("delta")) or 0.0)


def _count(value):
    """Broker count as an int, or None when the field is missing (never zero)."""
    parsed = _number(value, minimum=0.0)
    return int(parsed) if parsed is not None else None


def _iv(row):
    """Normalized decimal implied volatility, or None when missing/non-positive."""
    raw = _number((row or {}).get("implied_volatility"), minimum=0.0)
    if raw is None or raw <= 0:
        return None
    iv = normalize_iv(raw)
    return iv if iv and iv > 0 else None


def _oi_total(rows):
    """Sum open interest only when every row measured it; never treat unknown as zero."""
    if not rows:
        return None
    counts = [_count(row.get("open_interest")) for row in rows]
    if any(count is None for count in counts):
        return None
    return sum(counts)


def _nearest_iv(rows, spot):
    usable = [(abs(row["strike"] - spot), _iv(row)) for row in rows if _iv(row) is not None]
    if not usable:
        return None
    return min(usable, key=lambda item: item[0])[1]


def _nearest_delta_iv_row(rows):
    eligible = [row for row in rows if _delta(row) > 0 and _iv(row) is not None]
    if not eligible:
        return None
    return min(eligible, key=lambda row: (abs(_delta(row) - SKEW_DELTA_TARGET), row["strike"]))


def chain_context(rows, spot):
    """Display-only option-chain context from one expiry's quoted rows.

    Missing evidence stays None: the OI ratio needs measured totals on both
    sides, near-spot IV needs one usable IV on each side, and skew needs a
    usable put and call row near |delta| 0.25.
    """
    context = {"put_call_oi_ratio": None, "skew_pts": None, "atm_iv": None}
    spot = _number(spot, minimum=0.0)
    if spot is None or spot <= 0:
        return context
    puts = [row for row in _rows(rows, "PUT", spot) if row["strike"] < spot]
    calls = [row for row in _rows(rows, "CALL", spot) if row["strike"] > spot]
    put_oi = _oi_total(puts)
    call_oi = _oi_total(calls)
    if put_oi is not None and call_oi is not None and call_oi > 0:
        context["put_call_oi_ratio"] = round(put_oi / call_oi, 2)
    put_near = _nearest_iv(puts, spot)
    call_near = _nearest_iv(calls, spot)
    if put_near is not None and call_near is not None:
        context["atm_iv"] = round((put_near + call_near) / 2.0, 4)
    put_25d = _nearest_delta_iv_row(puts)
    call_25d = _nearest_delta_iv_row(calls)
    if put_25d is not None and call_25d is not None:
        context["skew_pts"] = round((_iv(put_25d) - _iv(call_25d)) * 100.0, 2)
    return context


def _closest_delta(rows, target, band):
    """Row with an executable sell quote whose |delta| is nearest the target."""
    low, high = band
    eligible = [
        row
        for row in rows
        if low <= _delta(row) <= high and "bid" in row and (_number(row.get("bid"), minimum=0.0) or 0) > 0
    ]
    if not eligible:
        return None
    return min(eligible, key=lambda row: (abs(_delta(row) - target), row["strike"]))


def _buys(row):
    ask = _number(row.get("ask"), minimum=0.0)
    return ask is not None and ask > 0


def _leg(row, action):
    price = _number(row.get("bid") if action == "SELL" else row.get("ask"), minimum=0.0) or 0.0
    leg = {
        "action": action,
        "right": str(row.get("right", "")).upper(),
        "strike": row["strike"],
        "price": round(price, 4),
        "delta": round(_delta(row), 4),
        "open_interest": _count(row.get("open_interest")),
    }
    if row.get("quote_fetched_at_utc"):
        leg["quote_fetched_at_utc"] = str(row["quote_fetched_at_utc"])
    return leg


def _skipped(ticker, reason_code, reason, **extra):
    return {
        "status": "skipped",
        "ticker": ticker,
        "reason_code": reason_code,
        "reason": reason,
        **extra,
    }


def _signal(strategy, ticker, **fields):
    return {"status": "signal", "strategy": strategy, "ticker": ticker, "source": "moomoo", **fields}


def stretch_metrics(spot, high_52w, low_52w):
    """Drawdown from the 52-week high and position inside the 52-week range."""
    spot = _number(spot, minimum=0.0)
    high = _number(high_52w, minimum=0.0)
    low = _number(low_52w, minimum=0.0)
    metrics = {
        "high_52w": round(high, 4) if high else None,
        "low_52w": round(low, 4) if low else None,
        "drawdown_pct": None,
        "range_position": None,
    }
    if spot is None or spot <= 0 or not high:
        return metrics
    metrics["drawdown_pct"] = round(max(0.0, (high - spot) / high * 100.0), 2)
    if low is not None and high > low:
        position = (spot - low) / (high - low)
        metrics["range_position"] = round(min(1.0, max(0.0, position)), 4)
    return metrics


def is_stretched(metrics):
    drawdown = metrics.get("drawdown_pct")
    position = metrics.get("range_position")
    if drawdown is not None and drawdown >= LOTTO_MIN_DRAWDOWN_PCT:
        return True
    return position is not None and position <= LOTTO_MAX_RANGE_POSITION


def evaluate_condor(*, ticker, security_type, spot, dte, expiration, rows):
    """Defined-risk iron condor from quoted rows at one expiration."""
    spot = _number(spot, minimum=0.0)
    if spot is None or spot <= 0:
        return _skipped(ticker, "no_price", "no usable underlying price")
    puts = [row for row in _rows(rows, "PUT", spot) if row["strike"] < spot]
    calls = [row for row in _rows(rows, "CALL", spot) if row["strike"] > spot]
    if not puts or not calls:
        return _skipped(ticker, "no_contracts", "no quoted OTM contracts on both sides")

    short_put = _closest_delta(puts, CONDOR_SHORT_DELTA, CONDOR_DELTA_BAND)
    short_call = _closest_delta(calls, CONDOR_SHORT_DELTA, CONDOR_DELTA_BAND)
    if short_put is None or short_call is None:
        side = "put" if short_put is None else "call"
        return _skipped(ticker, "no_short_strike", f"no executable {side} near 0.20 delta")

    put_by_strike = {round(row["strike"], 4): row for row in puts}
    call_by_strike = {round(row["strike"], 4): row for row in calls}
    put_widths = {round(short_put["strike"] - strike, 4) for strike in put_by_strike if strike < short_put["strike"]}
    call_widths = {
        round(strike - short_call["strike"], 4) for strike in call_by_strike if strike > short_call["strike"]
    }
    candidates = []
    for width in sorted(put_widths & call_widths):
        if width <= 0:
            continue
        long_put = put_by_strike.get(round(short_put["strike"] - width, 4))
        long_call = call_by_strike.get(round(short_call["strike"] + width, 4))
        if long_put is None or long_call is None or not _buys(long_put) or not _buys(long_call):
            continue
        credit = round(short_put["bid"] - long_put["ask"] + short_call["bid"] - long_call["ask"], 4)
        max_loss = round(width - credit, 4)
        if credit <= 0 or max_loss <= 0:
            continue
        if credit * 100 < CONDOR_MIN_CREDIT_PER_CONTRACT:
            continue
        if credit / width < CONDOR_MIN_CREDIT_OF_WIDTH:
            continue
        candidates.append((width, credit, max_loss, long_put, long_call))
    if not candidates:
        return _skipped(ticker, "no_wing", "no symmetric wing width has positive executable credit")

    width, credit, max_loss, long_put, long_call = max(
        candidates,
        key=lambda item: (item[1] / item[2] / max(1, int(dte or 0)), -item[0]),
    )
    legs = [
        _leg(long_put, "BUY"),
        _leg(short_put, "SELL"),
        _leg(short_call, "SELL"),
        _leg(long_call, "BUY"),
    ]
    legs.sort(key=lambda leg: leg["strike"])
    days = max(1, int(dte or 0))
    risk = round(credit / max_loss, 4)
    return _signal(
        CONDOR,
        ticker,
        security_type=security_type,
        settlement="cash" if security_type == "index" else "physical",
        spot=round(spot, 4),
        expiration=expiration,
        dte=int(dte or 0),
        legs=legs,
        width=round(width, 4),
        credit_per_share=credit,
        credit_per_contract=round(credit * 100, 2),
        max_profit_per_contract=round(credit * 100, 2),
        max_loss_per_contract=round(max_loss * 100, 2),
        return_on_risk=risk,
        ror_per_day=round(risk / days, 6),
        risk_reward=round(max_loss / credit, 4),
        breakeven_low=round(short_put["strike"] - credit, 4),
        breakeven_high=round(short_call["strike"] + credit, 4),
        chain_context=chain_context(rows, spot),
    )


def evaluate_momentum(*, ticker, spot, prev_close, dte, expiration, rows):
    """Short-dated directional gamma buy confirmed by the last session's move."""
    spot = _number(spot, minimum=0.0)
    prev_close = _number(prev_close, minimum=0.0)
    if spot is None or spot <= 0:
        return _skipped(ticker, "no_price", "no usable underlying price")
    if prev_close is None or prev_close <= 0:
        return _skipped(ticker, "no_prior_close", "no prior close to confirm direction")
    change_pct = round((spot - prev_close) / prev_close * 100.0, 2)
    if abs(change_pct) < MOMENTUM_MIN_MOVE_PCT:
        return _skipped(
            ticker,
            "no_move",
            f"session move {change_pct:+.2f}% is below the {MOMENTUM_MIN_MOVE_PCT:.1f}% confirmation",
            day_change_pct=change_pct,
        )
    up = change_pct > 0
    right = "CALL" if up else "PUT"
    low, high = MOMENTUM_DELTA_BAND
    candidates = []
    for row in _rows(rows, right, spot):
        otm = row["strike"] > spot if up else row["strike"] < spot
        ask = _number(row.get("ask"), minimum=0.0)
        gamma = _number(row.get("gamma"), minimum=0.0)
        if not otm or ask is None or ask <= 0 or not gamma or gamma <= 0:
            continue
        if not low <= _delta(row) <= high:
            continue
        cost = round(ask * 100, 2)
        candidates.append((row, ask, gamma, cost))
    if not candidates:
        return _skipped(
            ticker,
            "no_gamma",
            f"no OTM {right.lower()} in the 0.20-0.50 delta band with an executable ask",
            day_change_pct=change_pct,
        )

    row, ask, gamma, cost = max(candidates, key=lambda item: (item[2] / item[3], -item[3], item[0]["strike"]))
    breakeven = round(row["strike"] + ask, 4) if up else round(row["strike"] - ask, 4)
    return _signal(
        MOMENTUM,
        ticker,
        spot=round(spot, 4),
        prev_close=round(prev_close, 4),
        day_change_pct=change_pct,
        direction="up" if up else "down",
        expiration=expiration,
        dte=int(dte or 0),
        right=right,
        strike=row["strike"],
        ask=round(ask, 4),
        cost_per_contract=cost,
        delta=round(_delta(row), 4),
        gamma=round(gamma, 6),
        gamma_per_dollar=round(gamma / cost, 6),
        implied_volatility=_iv(row),
        breakeven=breakeven,
        move_to_breakeven_pct=round(abs(breakeven - spot) / spot * 100.0, 2),
        open_interest=_count(row.get("open_interest")),
        volume=_count(row.get("volume")),
        quote_fetched_at_utc=str(row.get("quote_fetched_at_utc") or ""),
    )


def evaluate_lotto(*, ticker, spot, high_52w, low_52w, dte, expiration, rows):
    """Cheapest far-OTM call on a stretched underlying (oversold bounce bet)."""
    spot = _number(spot, minimum=0.0)
    if spot is None or spot <= 0:
        return _skipped(ticker, "no_price", "no usable underlying price")
    metrics = stretch_metrics(spot, high_52w, low_52w)
    if metrics["drawdown_pct"] is None:
        return _skipped(ticker, "no_range_evidence", "no 52-week high to measure the drawdown", **metrics)
    if not is_stretched(metrics):
        return _skipped(
            ticker,
            "not_stretched",
            f"only {metrics['drawdown_pct']:.1f}% off the 52-week high; not stretched",
            **metrics,
        )

    low, high = LOTTO_DELTA_BAND
    candidates = []
    for row in _rows(rows, "CALL", spot):
        ask = _number(row.get("ask"), minimum=0.0)
        if row["strike"] <= spot or ask is None or ask <= 0:
            continue
        if not low <= _delta(row) <= high:
            continue
        candidates.append((row, ask))
    if not candidates:
        return _skipped(
            ticker,
            "no_far_otm",
            "no OTM call in the 0.02-0.10 delta band with an executable ask",
            **metrics,
        )

    row, ask = min(candidates, key=lambda item: (item[1], -_delta(item[0]), item[0]["strike"]))
    breakeven = round(row["strike"] + ask, 4)
    return _signal(
        LOTTO,
        ticker,
        spot=round(spot, 4),
        expiration=expiration,
        dte=int(dte or 0),
        right="CALL",
        strike=row["strike"],
        ask=round(ask, 4),
        cost_per_contract=round(ask * 100, 2),
        delta=round(_delta(row), 4),
        implied_volatility=_iv(row),
        breakeven=breakeven,
        move_to_breakeven_pct=round((breakeven - spot) / spot * 100.0, 2),
        open_interest=_count(row.get("open_interest")),
        volume=_count(row.get("volume")),
        quote_fetched_at_utc=str(row.get("quote_fetched_at_utc") or ""),
        **metrics,
    )


def rank_lane(strategy, signals):
    """Sort one lane's signals by its declared evidence metric."""
    items = [item for item in signals or [] if item.get("status") == "signal"]
    if strategy == CONDOR:
        return sorted(items, key=lambda item: (-item["ror_per_day"], item["ticker"].lower()))
    if strategy == MOMENTUM:
        return sorted(items, key=lambda item: (-item["gamma_per_dollar"], item["ticker"].lower()))
    return sorted(items, key=lambda item: (-item["drawdown_pct"], item["cost_per_contract"], item["ticker"].lower()))
