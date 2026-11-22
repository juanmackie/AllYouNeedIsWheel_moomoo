"""Versioned wheel risk presets.

Replaces growth-mode objectives and granular UI overrides. A preset is an
immutable, versioned set of strategy thresholds. Presets may change strategy
parameters but never weaken provenance, freshness, coverage, read-only, or
cash/share constraints (those are enforced outside presets).

The selected preset is persisted in SQLite (`settings` table) and defaults
to ``balanced``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

DEFAULT_PRESET_KEY = "balanced"


@dataclass(frozen=True)
class WheelPreset:
    key: str
    version: int
    label: str
    description: str
    # CSP qualification
    csp_target_delta: float
    csp_delta_tolerance: float
    csp_min_dte: int
    csp_max_dte: int
    csp_preferred_dte: int
    csp_min_otm_pct: float
    csp_max_otm_pct: float
    # Covered-call strike and delta
    call_default_otm_pct: float
    call_target_delta: float
    call_delta_tolerance: float
    # Liquidity / premium floors and reader thresholds
    min_csp_buying_power: float
    min_mid_price: float
    max_spread_pct: float
    min_premium_per_contract: float
    min_open_interest: int
    ideal_open_interest: int
    ideal_volume: int
    ideal_spread_pct: float
    max_expirations: int
    # Sizing caps (%): per CSP buying power and account capital per underlying.
    max_buying_power_pct_per_csp: float
    max_account_exposure_pct_per_underlying: float
    repair_call_max_delta: float
    repair_defend_delta: float
    repair_defend_dte: int
    repair_defend_otm_pct: float
    roll_dte: int
    # Exit discipline (replay evidence: stop and early-roll rules flipped the
    # published-pick edge positive). Percent units: ``exit_profit_take_pct`` and
    # ``exit_deep_itm_pct`` are positive; ``exit_stop_loss_pct`` is the captured
    # percent of entry credit at or below which the short is closed (-100 buys
    # back at 2x the entry credit); ``exit_delta`` is |delta|.
    exit_profit_take_pct: float
    exit_stop_loss_pct: float
    exit_delta: float
    exit_deep_itm_pct: float
    plan_max_strikes_per_underlying: int
    plan_max_cash_pct_per_underlying: float
    plan_group_cap_pct: float
    plan_cash_reserve_pct: float
    # Long-horizon growth objective this preset is tuned for (e.g., 10x capital).
    target_account_multiple: float

    def to_dict(self) -> dict:
        return asdict(self)

    def to_screener_profile(self) -> dict:
        """Flat threshold shape consumed by scoring and screening code.

        This is the ONLY screening-profile source: it carries neutral reader
        keys (``target_delta``, ``delta_tolerance``, ``default_otm_pct``,
        ``ideal_*`` and ``max_expirations``) as well as the
        side-specific ``csp_*`` / ``call_*`` originals, so a reader that
        subscripts a key can never hit a missing-key path.
        """
        return {
            "csp_target_delta": self.csp_target_delta,
            "csp_delta_tolerance": self.csp_delta_tolerance,
            "csp_min_dte": self.csp_min_dte,
            "csp_max_dte": self.csp_max_dte,
            "csp_preferred_dte": self.csp_preferred_dte,
            "csp_default_otm_pct": self.csp_min_otm_pct,
            "call_default_otm_pct": self.call_default_otm_pct,
            "call_target_delta": self.call_target_delta,
            "call_delta_tolerance": self.call_delta_tolerance,
            "csp_min_otm_pct": self.csp_min_otm_pct,
            "csp_max_otm_pct": self.csp_max_otm_pct,
            "min_csp_buying_power": self.min_csp_buying_power,
            "min_mid_price": self.min_mid_price,
            "max_spread_pct": self.max_spread_pct,
            "min_premium_per_contract": self.min_premium_per_contract,
            "min_open_interest": self.min_open_interest,
            "ideal_open_interest": self.ideal_open_interest,
            "ideal_volume": self.ideal_volume,
            "ideal_spread_pct": self.ideal_spread_pct,
            "max_expirations": self.max_expirations,
            "max_buying_power_pct_per_csp": self.max_buying_power_pct_per_csp,
            "max_account_exposure_pct_per_underlying": self.max_account_exposure_pct_per_underlying,
            "repair_call_max_delta": self.repair_call_max_delta,
            "repair_defend_delta": self.repair_defend_delta,
            "repair_defend_dte": self.repair_defend_dte,
            "repair_defend_otm_pct": self.repair_defend_otm_pct,
            "roll_dte": self.roll_dte,
            "exit_profit_take_pct": self.exit_profit_take_pct,
            "exit_stop_loss_pct": self.exit_stop_loss_pct,
            "exit_delta": self.exit_delta,
            "exit_deep_itm_pct": self.exit_deep_itm_pct,
            "plan_max_strikes_per_underlying": self.plan_max_strikes_per_underlying,
            "plan_max_cash_pct_per_underlying": self.plan_max_cash_pct_per_underlying,
            "plan_group_cap_pct": self.plan_group_cap_pct,
            "plan_cash_reserve_pct": self.plan_cash_reserve_pct,
            "target_account_multiple": self.target_account_multiple,
            "max_watchlist_tickers": 25,
            "require_cash_fit": True,
            # Neutral reader keys (CSP side by default; the CALL lane is
            # projected per-option-type where a profile is requested).
            "target_delta": self.csp_target_delta,
            "delta_tolerance": self.csp_delta_tolerance,
            "default_otm_pct": self.csp_min_otm_pct,
        }


WHEEL_PRESETS: dict[str, WheelPreset] = {
    "conservative": WheelPreset(
        key="conservative",
        version=10,
        label="Conservative",
        description="Stricter liquidity, smaller allocations, farther OTM strikes.",
        target_account_multiple=5.0,
        csp_target_delta=0.25,
        csp_delta_tolerance=0.08,
        csp_min_dte=21,
        csp_max_dte=45,
        csp_preferred_dte=35,
        csp_min_otm_pct=7.0,
        csp_max_otm_pct=15.0,
        call_default_otm_pct=8.0,
        call_target_delta=0.24,
        call_delta_tolerance=0.18,
        min_csp_buying_power=7500.0,
        min_mid_price=0.10,
        max_spread_pct=15.0,
        min_premium_per_contract=15.0,
        min_open_interest=100,
        ideal_open_interest=500,
        ideal_volume=100,
        ideal_spread_pct=12.0,
        max_expirations=2,
        max_buying_power_pct_per_csp=50.0,
        max_account_exposure_pct_per_underlying=25.0,
        repair_call_max_delta=0.20,
        repair_defend_delta=0.40,
        repair_defend_dte=3,
        repair_defend_otm_pct=2.0,
        roll_dte=21,
        exit_profit_take_pct=50.0,
        exit_stop_loss_pct=-100.0,
        exit_delta=0.65,
        exit_deep_itm_pct=15.0,
        plan_max_strikes_per_underlying=1,
        plan_max_cash_pct_per_underlying=35.0,
        plan_group_cap_pct=35.0,
        plan_cash_reserve_pct=10.0,
    ),
    "balanced": WheelPreset(
        key="balanced",
        version=10,
        label="Balanced",
        description="Moderate DTE/delta/liquidity and position-size limits (default).",
        target_account_multiple=5.0,
        csp_target_delta=0.30,
        csp_delta_tolerance=0.12,
        csp_min_dte=14,
        csp_max_dte=45,
        csp_preferred_dte=21,
        csp_min_otm_pct=5.0,
        csp_max_otm_pct=15.0,
        call_default_otm_pct=10.0,
        call_target_delta=0.24,
        call_delta_tolerance=0.18,
        min_csp_buying_power=5000.0,
        min_mid_price=0.05,
        max_spread_pct=20.0,
        min_premium_per_contract=10.0,
        min_open_interest=75,
        ideal_open_interest=500,
        ideal_volume=100,
        ideal_spread_pct=12.0,
        max_expirations=2,
        max_buying_power_pct_per_csp=80.0,
        max_account_exposure_pct_per_underlying=25.0,
        repair_call_max_delta=0.20,
        repair_defend_delta=0.40,
        repair_defend_dte=3,
        repair_defend_otm_pct=2.0,
        roll_dte=10,
        exit_profit_take_pct=50.0,
        exit_stop_loss_pct=-100.0,
        exit_delta=0.65,
        exit_deep_itm_pct=15.0,
        plan_max_strikes_per_underlying=1,
        plan_max_cash_pct_per_underlying=35.0,
        plan_group_cap_pct=35.0,
        plan_cash_reserve_pct=10.0,
    ),
    "aggressive": WheelPreset(
        key="aggressive",
        version=10,
        label="Aggressive",
        description="Shorter DTE, broader deltas, and larger allocations.",
        target_account_multiple=5.0,
        csp_target_delta=0.35,
        csp_delta_tolerance=0.15,
        csp_min_dte=7,
        csp_max_dte=35,
        csp_preferred_dte=14,
        csp_min_otm_pct=3.0,
        csp_max_otm_pct=15.0,
        call_default_otm_pct=12.0,
        call_target_delta=0.24,
        call_delta_tolerance=0.18,
        min_csp_buying_power=3000.0,
        min_mid_price=0.03,
        max_spread_pct=25.0,
        min_premium_per_contract=5.0,
        min_open_interest=50,
        ideal_open_interest=500,
        ideal_volume=100,
        ideal_spread_pct=12.0,
        max_expirations=2,
        max_buying_power_pct_per_csp=90.0,
        max_account_exposure_pct_per_underlying=25.0,
        repair_call_max_delta=0.20,
        repair_defend_delta=0.40,
        repair_defend_dte=3,
        repair_defend_otm_pct=2.0,
        roll_dte=5,
        exit_profit_take_pct=50.0,
        exit_stop_loss_pct=-100.0,
        exit_delta=0.65,
        exit_deep_itm_pct=15.0,
        plan_max_strikes_per_underlying=1,
        plan_max_cash_pct_per_underlying=35.0,
        plan_group_cap_pct=35.0,
        plan_cash_reserve_pct=10.0,
    ),
}


def get_preset(key: str | None) -> WheelPreset:
    """Return the preset for key, falling back to Balanced for unknown keys."""
    if key and key in WHEEL_PRESETS:
        return WHEEL_PRESETS[key]
    return WHEEL_PRESETS[DEFAULT_PRESET_KEY]


def all_presets() -> dict[str, dict]:
    return {key: preset.to_dict() for key, preset in WHEEL_PRESETS.items()}
