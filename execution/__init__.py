"""Isolated opt-in wheel execution package.

Provides durable order bookkeeping (``execution.ledger``), the sole order-capable
Moomoo adapter (``execution.broker``), the SIMULATE-only probe (``execution.probe``),
the risk-gated execution engine (``execution.engine``), and the bounded US-RTH
daemon (``execution.daemon``).

Import has no side effects beyond defining ledger names; no database, broker SDK,
or thread is opened on package import.
"""

from .ledger import (
    ACTIVE_STATES,
    LEG_ROLES,
    ORDER_STATES,
    TERMINAL_STATES,
    ExecutionLedger,
    OrderRecord,
    make_intent_key,
)

__all__ = [
    "ACTIVE_STATES",
    "LEG_ROLES",
    "ORDER_STATES",
    "TERMINAL_STATES",
    "ExecutionLedger",
    "OrderRecord",
    "make_intent_key",
]
