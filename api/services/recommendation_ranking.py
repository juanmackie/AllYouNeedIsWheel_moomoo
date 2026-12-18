"""Deterministic candidate ranking for the backend shortlist.

Ordering contract (SCORING.md): descending capital return per dollar of
capital per day (`rank_capital_velocity`) is the ONLY ranking priority after
hard gates; executable-bid premium velocity (`rank_velocity`) is the sole
tie-break; remaining ties resolve on canonical ticker (upper), expiration,
strike, then option type (upper). Quality tiers are display-only risk
information and never influence ordering. Event tiers never change `rank_key`,
but the CSP tail-risk gate (below in this docstring) can make a new put
research-only. The composite score and midpoint are intentionally absent from
this key: they may qualify/explain a candidate,
never break a velocity tie.

CSP tail-risk gates (owner decision 2026-10-23) are hard gates applied before
ranking: `csp_tail_risk_gate` marks a new put research-only, so it sorts after
actionable picks. `rank_key` is unchanged by these gates.

Pure helpers extracted from RecommendationEngine (F-S1).
"""

from __future__ import annotations

from core.run_model import is_roll_target_eligible  # noqa: F401 - re-exported for api callers
from core.scoring_factors import (
    EARNINGS_BEFORE_EXPIRY,
    EARNINGS_UNKNOWN,
    LEVERAGED_ETF,
    candidate_field,
    csp_tail_risk_gate,
    rank_capital_velocity,
    rank_key,
    rank_velocity,
)
from core.ticker_utils import canonical_underlying, earnings_underlying_ticker
from core.utils import safe_float

__all__ = [
    "EARNINGS_BEFORE_EXPIRY",
    "EARNINGS_UNKNOWN",
    "LEVERAGED_ETF",
    "candidate_diagnostics",
    "candidate_field",
    "csp_tail_risk_gate",
    "format_recommendation",
    "format_recommendation_list",
    "held_underlying_set",
    "is_roll_target_eligible",
    "mark_research_only_candidate",
    "option_source_value",
    "option_uses_yfinance",
    "rank_candidates",
    "rank_candidates_research_last",
    "rank_capital_velocity",
    "rank_key",
    "rank_velocity",
    "retained_roll_candidates",
    "select_top_candidates",
]


def rank_candidates(candidates: list) -> list:
    """Sort candidates by the deterministic shortlist ordering."""
    return sorted(candidates, key=rank_key)


def rank_candidates_research_last(candidates: list) -> list:
    """Sort by the shortlist ordering with research-only candidates last."""
    return sorted(candidates, key=lambda opt: (bool(opt.get("research_only")), rank_key(opt)))


def candidate_diagnostics(candidates: list) -> dict:
    """Per-ticker candidate counts and best annualized return for scan logs."""
    diagnostics = {}
    for opt in candidates:
        ticker = opt.get("ticker", "UNKNOWN")
        annualized = opt.get("annualized_return", 0) or 0
        if ticker not in diagnostics:
            diagnostics[ticker] = {
                "top_annualized_return": annualized,
                "candidate_count": 0,
                "filtered_out": False,
            }
        else:
            diagnostics[ticker]["top_annualized_return"] = max(diagnostics[ticker]["top_annualized_return"], annualized)
        diagnostics[ticker]["candidate_count"] += 1
    return diagnostics


def held_underlying_set(positions=None, short_puts=None, short_calls=None) -> set[str]:
    """Normalized underlyings for every held or short stock/option key.

    Stock keys are bare tickers; option keys are contract codes in both
    positions and the short books. Normalize every key to its underlying so a
    holding is never mistaken for a non-held symbol.
    """
    held = {
        earnings_underlying_ticker(str(key or "")).upper()
        for key in list(positions or {}) + list(short_puts or {}) + list(short_calls or {})
    }
    held.discard("")
    return held


def select_top_candidates(candidates, short_exposure, max_per=1) -> list:
    """Select top candidates with at most max_per per canonical underlying.

    An underlying that already carries short exposure gets at most one new
    pick. Every inspected candidate is annotated with its existing exposure.
    """
    selected = []
    for opt in candidates:
        underlying = canonical_underlying(opt.get("ticker", "UNKNOWN"))
        already_on = int(short_exposure.get(str(underlying).upper(), 0) or 0)
        effective_cap = min(max_per, 1) if already_on > 0 else max_per
        count = sum(1 for o in selected if canonical_underlying(o.get("ticker", "UNKNOWN")) == underlying)
        opt["existing_exposure_contracts"] = already_on
        if count < effective_cap:
            selected.append(opt)
    return selected


def retained_roll_candidates(held_options, ranked_candidates, max_matches=5) -> list:
    """Copy the roll candidates retained for each held short option.

    A candidate matches when it shares the held option's underlying and option
    type and expires later. The first max_matches per holding are kept in rank
    order, and each copy carries the held contract count as its recommendation.
    """
    retained = []
    for held in held_options:
        underlying = earnings_underlying_ticker(str(held.get("symbol") or "")).upper()
        matching = [
            candidate
            for candidate in ranked_candidates
            if earnings_underlying_ticker(str(candidate.get("ticker") or "")).upper() == underlying
            and candidate.get("option_type") == held.get("option_type")
            and str(candidate.get("expiration") or "") > str(held.get("expiration") or "")
        ][:max_matches]
        for candidate in matching:
            copy = dict(candidate)
            copy["recommended_contracts"] = int(abs(safe_float(held.get("position"))))
            retained.append(copy)
    return retained


def mark_research_only_candidate(candidate: dict, reason: str | None = None) -> dict:
    """Flag a candidate as research-only and attach a visible warning."""
    candidate["research_only"] = True
    candidate.update(copy_eligible=False, review_only=True, max_contracts=0, recommended_contracts=0)
    decision = candidate.get("wheel_decision")
    if isinstance(decision, dict):
        decision.update(copy_eligible=False, review_only=True, max_contracts=0, recommended_contracts=0)
    warnings = list(candidate.get("warnings") or [])
    if reason and reason not in warnings:
        warnings.append(reason)
    candidate["warnings"] = warnings
    return candidate


def option_source_value(option: dict, wheel_decision: dict | None, key: str, fallback: str = "unknown") -> str:
    option_value = option.get(key)
    if isinstance(option_value, str) and option_value.strip():
        return option_value.strip()
    if wheel_decision:
        wd_value = wheel_decision.get(key)
        if isinstance(wd_value, str) and wd_value.strip():
            return wd_value.strip()
    if key == "data_source":
        data_source = option.get("data_source")
        if isinstance(data_source, str) and data_source.strip():
            return data_source.strip()
    return fallback


def option_uses_yfinance(option: dict, wheel_decision: dict | None = None) -> bool:
    source_values = [
        option_source_value(option, wheel_decision, "price_source", ""),
        option_source_value(option, wheel_decision, "chain_source", ""),
        option_source_value(option, wheel_decision, "iv_source", ""),
        option_source_value(option, wheel_decision, "data_source", ""),
    ]
    return bool(
        option.get("from_yfinance")
        or (wheel_decision and wheel_decision.get("from_yfinance"))
        or any(value.lower() == "yfinance" for value in source_values if isinstance(value, str))
    )


def format_recommendation(option: dict, rank: int = 0) -> dict:
    """Format a raw option dict into a standardized recommendation dict (signal-only)."""
    wd = option.get("wheel_decision", {})
    if not isinstance(wd, dict):
        wd = {}
    wd = {key: value for key, value in wd.items() if key not in {"iv_adjusted_return", "remaining_gap_to_target"}}
    opt_type = option.get("option_type", "")
    is_csp = opt_type == "PUT" and not option.get("held_position", False)
    is_cc = opt_type == "CALL" and option.get("max_contracts", 0) > 0
    is_covered_call = is_cc
    is_csp_signal = is_csp
    # Research-only is set by the engine when a candidate cannot be acted on
    # (e.g. cash-short mode); it is broker-agnostic display context only.
    research_only = bool(option.get("research_only"))
    return {
        "rank": rank,
        "ticker": option["ticker"],
        "option_type": opt_type,
        "strike": option.get("strike"),
        "expiration": option.get("expiration"),
        "dte": option.get("dte"),
        "mid_price": option.get("mid_price"),
        "premium_per_contract": option.get("premium_per_contract"),
        "bid_premium_per_contract": option.get("bid_premium_per_contract", wd.get("bid_premium_per_contract")),
        "limit_target_per_contract": option.get("limit_target_per_contract", wd.get("limit_target_per_contract")),
        "premium_velocity_per_day": option.get("premium_velocity_per_day", wd.get("premium_velocity_per_day")),
        "capital_velocity_per_day": option.get("capital_velocity_per_day", wd.get("capital_velocity_per_day")),
        "annualized_return": option.get("annualized_return"),
        "otm_pct": option.get("otm_pct"),
        "delta": option.get("delta"),
        "iv_rank": option.get("iv_rank"),
        "iv_status": option.get("iv_status"),
        "iv_percentile": option.get("iv_percentile", wd.get("iv_percentile")),
        "days_to_earnings": option.get("days_to_earnings"),
        "earnings_date": option.get("earnings_date"),
        "warnings": option.get("warnings", []),
        "rationale": option.get("rationale", []),
        "max_contracts": option.get("max_contracts"),
        "recommended_contracts": option.get("recommended_contracts", wd.get("recommended_contracts", 0)),
        "existing_position": option.get("existing_position", 0),
        "existing_exposure_contracts": option.get("existing_exposure_contracts", 0),
        "profile_type": option.get("profile_type"),
        "stock_price": option.get("stock_price"),
        "avg_cost": option.get("avg_cost"),
        "bid": option.get("bid"),
        "ask": option.get("ask"),
        "open_interest": option.get("open_interest"),
        "volume": option.get("volume"),
        "implied_volatility": option.get("implied_volatility"),
        "size_fit": option.get("size_fit", 0),
        "expected_move_buffer": option.get("expected_move_buffer", 0),
        "wheel_decision": wd,
        "from_watchlist": option.get("from_watchlist", False),
        "held_position": option.get("held_position", False),
        # CSP-specific fields
        "cash_required": option.get("cash_required"),
        "breakeven": option.get("breakeven"),
        "breakeven_buffer_pct": option.get("breakeven_buffer_pct"),
        # Growth-aware fields (always-on)
        "score_rationale": wd.get("score_rationale", ""),
        "risk_budget_used_pct": wd.get("risk_budget_used_pct", 0),
        "stress_loss": wd.get("stress_loss", 0),
        "confidence_score": wd.get("confidence_score", 100),
        "covered_call_intent": wd.get("covered_call_intent", ""),
        "loss_if_called": wd.get("loss_if_called"),
        "if_called_pnl_vs_basis": wd.get("if_called_pnl_vs_basis"),
        "basis_source": wd.get("basis_source"),
        # Signal-only fields
        "signal_type": "covered_call" if is_covered_call else ("csp" if is_csp_signal else opt_type.lower()),
        "strategy": "wheel",
        "broker_feasible": bool(option.get("broker_feasible", not research_only)),
        "capital_required": option.get("cash_required", 0),
        "risk_budget_used": wd.get("risk_budget_used_pct", 0),
        "data_source": wd.get("price_source", "moomoo"),
        "confidence": wd.get("confidence_score", 100),
        "price_source": option_source_value(option, wd, "price_source", wd.get("price_source", "moomoo")),
        "chain_source": option_source_value(option, wd, "chain_source", wd.get("chain_source", "broker")),
        "iv_source": option_source_value(option, wd, "iv_source", wd.get("iv_source", "broker")),
        "from_yfinance": option_uses_yfinance(option, wd),
        "quote_quality": wd.get("quote_quality", ""),
        "quality_tier": option.get("quality_tier", wd.get("quality_tier", "")),
        "event_tier": option.get("event_tier", wd.get("event_tier", "")),
        "security_type": option.get("security_type", wd.get("security_type", "stock")),
        "review_only": option.get("review_only", wd.get("review_only", True)),
        "copy_eligible": option.get("copy_eligible", wd.get("copy_eligible", False)),
        "quote_update_time": option.get("quote_update_time", wd.get("quote_update_time", "")),
        "quote_fetched_at_utc": option.get("quote_fetched_at_utc", wd.get("quote_fetched_at_utc", "")),
        "blocked_reason_codes": wd.get("blocked_reason_codes", []) or wd.get("hard_blockers", []),
        "research_only": research_only,
        # CSP tail-risk gate code (leveraged_etf, earnings_before_expiry, earnings_unknown); None when ungated.
        "risk_gate": option.get("risk_gate"),
    }


def format_recommendation_list(candidates: list, start_rank: int = 1) -> list:
    """Format ranked candidates into recommendation payloads with running ranks."""
    return [format_recommendation(opt, rank) for rank, opt in enumerate(candidates, start_rank)]
