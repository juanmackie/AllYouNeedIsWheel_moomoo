"""Query-only broker protocol.

The wheel app is structurally read-only. This module defines:

- the *only* broker operations the application may perform (query surface);
- the SDK members that are forbidden everywhere in runtime code;
- helpers used by the runtime and by tests to enforce the boundary.

Enforcement is structural, not configuration-based:

1. `MoomooConnection(readonly=False)` raises ``ValueError``; there is no
   supported "live/execution" configuration.
2. ``tests/test_query_only_broker.py`` drives the connection through a
   guarded fake SDK context that fails if any forbidden member is accessed.
3. ``tests/test_no_execution_surface.py`` runs an AST/repository scan over
   the runtime source proving no forbidden member is ever called or imported.
"""

from __future__ import annotations

# SDK trade members that would grant order/unlock capability. Presence of any
# of these names in runtime code (outside tests) is a hard violation.
FORBIDDEN_SDK_MEMBERS: tuple[str, ...] = (
    "unlock_trade",
    "place_order",
    "modify_order",
    "cancel_order",
    "place_combo_order",
    "place_crypto_order",
    "cancel_crypto_order",
    "modify_crypto_order",
)

# SDK members that ARE part of the query surface (read-only account/market
# data). Used by the fake-context test to build a realistic surface.
QUERY_SDK_MEMBERS: tuple[str, ...] = (
    "get_acc_list",
    "get_global_state",
    "get_option_expiration_date",
    "get_market_snapshot",
    "get_capital_distribution",
    "get_capital_flow",
    "get_broker_queue",
    "request_history_kline",
    "get_history_kl_quota",
    "get_cur_kline",
    "get_owner_plate",
    "get_option_chain",
    "accinfo_query",
    "position_list_query",
    "history_deal_list_query",
    "order_fee_query",
    "get_acc_cash_flow",
    "get_user_security_group",
    "get_user_security",
    "query_subscription",
    "get_option_volatility",
    "get_option_exercise_probability",
    "get_option_screen",
    "get_short_interest",
    "get_financials_earnings_price_move",
    "close",
)
