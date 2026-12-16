"""Durable execution ledger for manual, operator-placed wheel orders.

This module records intent and state only. It contains no order-entry surface:
nothing here can unlock a trade session, place, modify, or cancel an order.
A record travels PENDING_SUBMIT -> ... -> terminal, driven by the caller's
own broker interaction, and every write is parameterized SQL in a short
``BEGIN IMMEDIATE`` transaction on a WAL-mode file database.

Design rules:
- Idempotency is the caller's contract: one ``(env, account, run, action,
  revision, leg)`` intent key reserves at most one live order row, forever;
  a live reservation supersedes a same-key dry-run simulation row.
- Terminal orders are immutable in state, so a replay cannot resurrect an
  order that the broker already settled.
- The kill switch and consecutive-error counter persist per
  ``(env, account_id)`` so a restart cannot silently re-arm a tripped desk.
- Every row records whether it came from a dry-run submission. Synthetic
  dry-run orders never count against daily caps and are never reconciled or
  cancelled as if the broker knew them.
- ``read_only=True`` opens an existing ledger without creating files, running
  schema DDL, or switching journal mode, so a read-only monitor volume works.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

ORDER_STATES = (
    "PENDING_SUBMIT",
    "SUBMITTING",
    "WORKING",
    "PARTIAL",
    "FILLED",
    "CANCELLED",
    "REJECTED",
    "UNKNOWN",
)
TERMINAL_STATES = ("FILLED", "CANCELLED", "REJECTED")
ACTIVE_STATES = ("PENDING_SUBMIT", "SUBMITTING", "WORKING", "PARTIAL", "UNKNOWN")
LEG_ROLES = ("single", "roll_close", "roll_open", "roll_combo")

SIDES = ("BUY", "SELL")
UNCOUNTED_STATES = ("REJECTED", "PENDING_SUBMIT")

# Both tuples mirror the table definitions; they keep row conversion and the
# reservation INSERT in step with the OrderRecord fields.
_ORDER_COLUMNS = (
    "intent_key",
    "env",
    "account_id",
    "run_id",
    "action_id",
    "revision",
    "leg_role",
    "verdict",
    "ticker",
    "contract_code",
    "side",
    "qty",
    "limit_price",
    "state",
    "broker_order_id",
    "filled_qty",
    "avg_fill_price",
    "notional",
    "error",
    "trading_day",
    "created_at",
    "updated_at",
    "dry_run",
)

_APPROVAL_COLUMNS = ("env", "account_id", "action_id", "revision", "max_contracts", "note", "approved_at")

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS execution_orders (
        intent_key TEXT PRIMARY KEY,
        env TEXT NOT NULL,
        account_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        leg_role TEXT NOT NULL,
        verdict TEXT NOT NULL,
        ticker TEXT NOT NULL,
        contract_code TEXT NOT NULL,
        side TEXT NOT NULL,
        qty INTEGER NOT NULL,
        limit_price REAL NOT NULL,
        state TEXT NOT NULL,
        broker_order_id TEXT,
        filled_qty INTEGER NOT NULL DEFAULT 0,
        avg_fill_price REAL,
        notional REAL NOT NULL,
        error TEXT,
        trading_day TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        dry_run INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_execution_orders_scope_state ON execution_orders(env, account_id, state)",
    "CREATE INDEX IF NOT EXISTS idx_execution_orders_scope_day ON execution_orders(env, account_id, trading_day)",
    "CREATE INDEX IF NOT EXISTS idx_execution_orders_broker_id ON execution_orders(env, account_id, broker_order_id)",
    """
    CREATE TABLE IF NOT EXISTS execution_approvals (
        env TEXT NOT NULL,
        account_id TEXT NOT NULL,
        action_id TEXT NOT NULL,
        revision TEXT,
        max_contracts INTEGER,
        note TEXT NOT NULL DEFAULT '',
        approved_at TEXT NOT NULL,
        PRIMARY KEY (env, account_id, action_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS execution_control (
        env TEXT NOT NULL,
        account_id TEXT NOT NULL,
        killed INTEGER NOT NULL DEFAULT 0,
        kill_reason TEXT NOT NULL DEFAULT '',
        killed_at TEXT,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (env, account_id)
    )
    """,
)


def _utc_now() -> str:
    """UTC ISO-8601 timestamp with microseconds."""
    return datetime.now(timezone.utc).isoformat()


def _require_text(name: str, value: object) -> str:
    text = "" if value is None else str(value)
    if not text.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return text


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _require_non_negative_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _normalize_env(env: object) -> str:
    return _require_text("env", env).strip().upper()


def _require_positive_float(name: str, value: object) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive number")
    return number


def _require_non_negative_float(name: str, value: object) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a non-negative number") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return number


def make_intent_key(
    env: str,
    account_id: str,
    run_id: str,
    action_id: str,
    revision: str,
    leg_role: str = "single",
) -> str:
    """Deterministic idempotency key for one leg of one action revision."""
    return f"{_normalize_env(env)}|{account_id}|{run_id}|{action_id}|{revision}|{leg_role}"


@dataclass(frozen=True)
class OrderRecord:
    """One reserved order leg and its last known state."""

    intent_key: str
    env: str
    account_id: str
    run_id: str
    action_id: str
    revision: str
    leg_role: str
    verdict: str
    ticker: str
    contract_code: str
    side: str
    qty: int
    limit_price: float
    state: str
    broker_order_id: str | None
    filled_qty: int
    avg_fill_price: float | None
    notional: float
    error: str | None
    trading_day: str
    created_at: str
    updated_at: str
    dry_run: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def _row_to_order(row: sqlite3.Row) -> OrderRecord:
    keys = row.keys()
    payload = {column: row[column] for column in _ORDER_COLUMNS if column in keys}
    payload.setdefault("dry_run", False)
    payload["dry_run"] = bool(payload["dry_run"])
    return OrderRecord(**payload)


def redact_intent_key(intent_key: str) -> str:
    """Replace the raw account segment of an intent key with its opaque hash.

    ``ENV|account|run|action|revision|leg`` keeps its shape, so an operator can
    still correlate rows, but the broker account id never reaches output.
    """
    from core.wheel_runner import opaque_account_id

    parts = str(intent_key or "").split("|")
    if len(parts) >= 2:
        parts[1] = opaque_account_id(parts[1])
    return "|".join(parts)


class ExecutionLedger:
    """SQLite-backed record of reserved order legs, approvals, and safety state.

    Every call opens, uses, and closes its own connection so no file handle is
    held between calls (Windows-safe). WAL mode plus ``busy_timeout`` keeps
    concurrent readers and the single writer from failing on lock contention.
    ``read_only=True`` instead opens an existing file with ``mode=ro`` and
    refuses every write.
    """

    def __init__(self, db_path: str | Path, *, read_only: bool = False):
        self.db_path = Path(db_path)
        self.read_only = bool(read_only)
        self._dry_run_column: bool | None = None
        if self.read_only:
            return
        if self.db_path.parent != Path(""):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # ── connection helpers ────────────────────────────────────────────
    @contextmanager
    def _connect(self):
        if self.read_only:
            conn = sqlite3.connect(
                f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=3.0, isolation_level=None
            )
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=3.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            if self.read_only:
                conn.execute("PRAGMA query_only=ON")
            else:
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=3000")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self):
        if self.read_only:
            raise RuntimeError(f"execution ledger {self.db_path} is read-only")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _init_schema(self) -> None:
        with self._write() as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(execution_orders)")}
            if "dry_run" not in columns:
                conn.execute("ALTER TABLE execution_orders ADD COLUMN dry_run INTEGER NOT NULL DEFAULT 0")
                # Older rows from the default dry-run mode carry synthetic ids;
                # tag them once so reconciliation and caps stop treating them as live.
                conn.execute("UPDATE execution_orders SET dry_run = 1 WHERE broker_order_id LIKE 'DRYRUN-%'")

    def _has_dry_run_column(self) -> bool:
        """Whether this ledger predates the dry-run tag (read-only monitor case)."""
        if self._dry_run_column is None:
            with self._connect() as conn:
                self._dry_run_column = any(
                    row["name"] == "dry_run" for row in conn.execute("PRAGMA table_info(execution_orders)")
                )
        return self._dry_run_column

    # ── order lifecycle ──────────────────────────────────────────────
    def reserve_intent(
        self,
        *,
        env: str,
        account_id: str,
        run_id: str,
        action_id: str,
        revision: str,
        leg_role: str = "single",
        verdict: str,
        ticker: str,
        contract_code: str,
        side: str,
        qty: int,
        limit_price: float,
        notional: float,
        trading_day: str,
        dry_run: bool = False,
    ) -> tuple[OrderRecord, bool]:
        """Reserve one order leg exactly once.

        Returns ``(record, True)`` when this call created the row and
        ``(existing_record, False)`` when the intent key was already present.
        An existing live record is never rewritten, so a retry cannot duplicate
        a leg or silently re-arm a settled one. A live reservation supersedes
        a same-key dry-run simulation row; a dry-run never overwrites live state.
        """
        env = _normalize_env(env)
        account_id = _require_text("account_id", account_id)
        run_id = _require_text("run_id", run_id)
        action_id = _require_text("action_id", action_id)
        revision = _require_text("revision", revision)
        verdict = _require_text("verdict", verdict)
        ticker = _require_text("ticker", ticker)
        contract_code = _require_text("contract_code", contract_code)
        trading_day = _require_text("trading_day", trading_day)
        if leg_role not in LEG_ROLES:
            raise ValueError(f"unknown leg_role: {leg_role!r}")
        if side not in SIDES:
            raise ValueError(f"unknown side: {side!r}")
        qty = _require_positive_int("qty", qty)
        limit_price = _require_positive_float("limit_price", limit_price)
        notional = _require_non_negative_float("notional", notional)

        intent_key = make_intent_key(env, account_id, run_id, action_id, revision, leg_role)
        now = _utc_now()
        reserved = OrderRecord(
            intent_key=intent_key,
            env=env,
            account_id=account_id,
            run_id=run_id,
            action_id=action_id,
            revision=revision,
            leg_role=leg_role,
            verdict=verdict,
            ticker=ticker,
            contract_code=contract_code,
            side=side,
            qty=qty,
            limit_price=limit_price,
            state="PENDING_SUBMIT",
            broker_order_id=None,
            filled_qty=0,
            avg_fill_price=None,
            notional=notional,
            error=None,
            trading_day=trading_day,
            created_at=now,
            updated_at=now,
            dry_run=bool(dry_run),
        )
        values = tuple(getattr(reserved, column) for column in _ORDER_COLUMNS)
        placeholders = ", ".join("?" for _ in values)
        with self._write() as conn:
            if not dry_run:
                existing = conn.execute(
                    "SELECT dry_run FROM execution_orders WHERE intent_key = ?", (intent_key,)
                ).fetchone()
                if existing is not None and existing["dry_run"]:
                    # A dry-run simulation must never consume live idempotency.
                    conn.execute("DELETE FROM execution_orders WHERE intent_key = ?", (intent_key,))
            cursor = conn.execute(
                f"INSERT OR IGNORE INTO execution_orders ({', '.join(_ORDER_COLUMNS)}) VALUES ({placeholders})",
                values,
            )
            created = cursor.rowcount == 1
            row = conn.execute(
                "SELECT * FROM execution_orders WHERE intent_key = ?",
                (intent_key,),
            ).fetchone()
        return _row_to_order(row), created

    def transition(
        self,
        intent_key: str,
        new_state: str,
        *,
        broker_order_id: str | None = None,
        filled_qty: int | None = None,
        avg_fill_price: float | None = None,
        error: str | None = None,
    ) -> OrderRecord:
        """Move one order to ``new_state``.

        ``None`` leaves broker_order_id, filled_qty, and avg_fill_price
        unchanged. ``error`` always replaces the stored error, so a fresh
        state can drop a stale message. Terminal orders accept same-state
        updates only.
        """
        if new_state not in ORDER_STATES:
            raise ValueError(f"unknown order state: {new_state!r}")
        if filled_qty is not None:
            filled_qty = _require_non_negative_int("filled_qty", filled_qty)
        if avg_fill_price is not None:
            avg_fill_price = _require_non_negative_float("avg_fill_price", avg_fill_price)
        now = _utc_now()
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM execution_orders WHERE intent_key = ?",
                (intent_key,),
            ).fetchone()
            if row is None:
                raise KeyError(intent_key)
            if row["state"] in TERMINAL_STATES and new_state != row["state"]:
                raise ValueError(f"order {intent_key} is {row['state']}; cannot transition to {new_state}")
            conn.execute(
                """
                UPDATE execution_orders
                   SET state = ?,
                       broker_order_id = COALESCE(?, broker_order_id),
                       filled_qty = COALESCE(?, filled_qty),
                       avg_fill_price = COALESCE(?, avg_fill_price),
                       error = ?,
                       updated_at = ?
                 WHERE intent_key = ?
                """,
                (new_state, broker_order_id, filled_qty, avg_fill_price, error, now, intent_key),
            )
            updated = conn.execute(
                "SELECT * FROM execution_orders WHERE intent_key = ?",
                (intent_key,),
            ).fetchone()
        return _row_to_order(updated)

    def get_order(self, intent_key: str) -> OrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_orders WHERE intent_key = ?",
                (intent_key,),
            ).fetchone()
        return None if row is None else _row_to_order(row)

    def find_by_broker_order_id(self, env: str, account_id: str, broker_order_id: str) -> OrderRecord | None:
        env = _normalize_env(env)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM execution_orders
                 WHERE env = ? AND account_id = ? AND broker_order_id = ?
                 ORDER BY updated_at DESC, rowid DESC
                 LIMIT 1
                """,
                (env, account_id, broker_order_id),
            ).fetchone()
        return None if row is None else _row_to_order(row)

    def list_active_orders(self, env: str, account_id: str, *, include_dry_run: bool = True) -> list[OrderRecord]:
        """Active rows for one scope; ``include_dry_run=False`` skips synthetic ones."""
        env = _normalize_env(env)
        placeholders = ", ".join("?" for _ in ACTIVE_STATES)
        dry_filter = "" if include_dry_run or not self._has_dry_run_column() else " AND dry_run = 0"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM execution_orders
                 WHERE env = ? AND account_id = ? AND state IN ({placeholders}){dry_filter}
                 ORDER BY created_at, rowid
                """,
                (env, account_id, *ACTIVE_STATES),
            ).fetchall()
        return [_row_to_order(row) for row in rows]

    def list_recent_orders(self, env: str, account_id: str, limit: int = 50) -> list[OrderRecord]:
        env = _normalize_env(env)
        limit = _require_positive_int("limit", limit)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM execution_orders
                 WHERE env = ? AND account_id = ?
                 ORDER BY created_at DESC, rowid DESC
                 LIMIT ?
                """,
                (env, account_id, limit),
            ).fetchall()
        return [_row_to_order(row) for row in rows]

    def daily_stats(self, env: str, account_id: str, trading_day: str) -> dict:
        """Count and notional of orders that reached the broker on a day.

        Rejected and never-submitted rows are excluded, so a rejected intent
        does not consume the day's budget. Dry-run rows are synthetic broker
        results and never consume it either.
        """
        env = _normalize_env(env)
        placeholders = ", ".join("?" for _ in UNCOUNTED_STATES)
        dry_filter = " AND dry_run = 0" if self._has_dry_run_column() else ""
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS order_count, COALESCE(SUM(notional), 0.0) AS notional
                  FROM execution_orders
                 WHERE env = ? AND account_id = ? AND trading_day = ?{dry_filter}
                   AND state NOT IN ({placeholders})
                """,
                (env, account_id, trading_day, *UNCOUNTED_STATES),
            ).fetchone()
        return {"order_count": int(row["order_count"]), "notional": float(row["notional"])}

    # ── approval queue ───────────────────────────────────────────────
    def approve_action(
        self,
        env: str,
        account_id: str,
        action_id: str,
        *,
        revision: str | None = None,
        max_contracts: int | None = None,
        note: str = "",
    ) -> dict:
        """Create or replace the active approval for one action."""
        env = _normalize_env(env)
        account_id = _require_text("account_id", account_id)
        action_id = _require_text("action_id", action_id)
        if revision is not None:
            revision = _require_text("revision", revision)
        if max_contracts is not None:
            max_contracts = _require_positive_int("max_contracts", max_contracts)
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO execution_approvals
                    (env, account_id, action_id, revision, max_contracts, note, approved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(env, account_id, action_id) DO UPDATE SET
                    revision = excluded.revision,
                    max_contracts = excluded.max_contracts,
                    note = excluded.note,
                    approved_at = excluded.approved_at
                """,
                (env, account_id, action_id, revision, max_contracts, note or "", _utc_now()),
            )
            row = conn.execute(
                """
                SELECT * FROM execution_approvals
                 WHERE env = ? AND account_id = ? AND action_id = ?
                """,
                (env, account_id, action_id),
            ).fetchone()
        return _row_to_approval(row)

    def revoke_approval(self, env: str, account_id: str, action_id: str) -> bool:
        env = _normalize_env(env)
        with self._write() as conn:
            cursor = conn.execute(
                "DELETE FROM execution_approvals WHERE env = ? AND account_id = ? AND action_id = ?",
                (env, account_id, action_id),
            )
        return cursor.rowcount > 0

    def is_approved(self, env: str, account_id: str, action_id: str, *, revision: str | None = None) -> dict | None:
        """Return the approval when its stored revision is absent or matches.

        An approval pinned to another revision is not an approval for this one.
        """
        env = _normalize_env(env)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM execution_approvals
                 WHERE env = ? AND account_id = ? AND action_id = ?
                """,
                (env, account_id, action_id),
            ).fetchone()
        if row is None:
            return None
        stored = row["revision"]
        if stored is not None and stored != revision:
            return None
        return _row_to_approval(row)

    def list_approvals(self, env: str, account_id: str) -> list[dict]:
        env = _normalize_env(env)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM execution_approvals
                 WHERE env = ? AND account_id = ?
                 ORDER BY action_id
                """,
                (env, account_id),
            ).fetchall()
        return [_row_to_approval(row) for row in rows]

    # ── kill switch and error streak ─────────────────────────────────
    def get_control_state(self, env: str, account_id: str) -> dict:
        env = _normalize_env(env)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_control WHERE env = ? AND account_id = ?",
                (env, account_id),
            ).fetchone()
        return _row_to_control(row)

    def trip_kill_switch(self, env: str, account_id: str, reason: str) -> dict:
        env = _normalize_env(env)
        now = _utc_now()
        with self._write() as conn:
            _ensure_control(conn, env, account_id, now)
            conn.execute(
                """
                UPDATE execution_control
                   SET killed = 1, kill_reason = ?, killed_at = ?, updated_at = ?
                 WHERE env = ? AND account_id = ?
                """,
                (reason or "", now, now, env, account_id),
            )
        return self.get_control_state(env, account_id)

    def clear_kill_switch(self, env: str, account_id: str) -> dict:
        """Re-arm the desk: drop the kill flag and reset the error streak."""
        env = _normalize_env(env)
        now = _utc_now()
        with self._write() as conn:
            _ensure_control(conn, env, account_id, now)
            conn.execute(
                """
                UPDATE execution_control
                   SET killed = 0, kill_reason = '', killed_at = NULL,
                       consecutive_errors = 0, last_error = '', updated_at = ?
                 WHERE env = ? AND account_id = ?
                """,
                (now, env, account_id),
            )
        return self.get_control_state(env, account_id)

    def record_error(
        self,
        env: str,
        account_id: str,
        error: str,
        *,
        max_consecutive_errors: int = 3,
    ) -> dict:
        """Count one failure and trip the kill switch at the threshold."""
        env = _normalize_env(env)
        max_consecutive_errors = _require_positive_int("max_consecutive_errors", max_consecutive_errors)
        now = _utc_now()
        with self._write() as conn:
            _ensure_control(conn, env, account_id, now)
            conn.execute(
                """
                UPDATE execution_control
                   SET consecutive_errors = consecutive_errors + 1,
                       last_error = ?,
                       updated_at = ?
                 WHERE env = ? AND account_id = ?
                """,
                (error or "", now, env, account_id),
            )
            row = conn.execute(
                "SELECT * FROM execution_control WHERE env = ? AND account_id = ?",
                (env, account_id),
            ).fetchone()
            if row["consecutive_errors"] >= max_consecutive_errors and not row["killed"]:
                reason = f"{row['consecutive_errors']} consecutive errors"
                conn.execute(
                    """
                    UPDATE execution_control
                       SET killed = 1, kill_reason = ?, killed_at = ?, updated_at = ?
                     WHERE env = ? AND account_id = ?
                    """,
                    (reason, now, now, env, account_id),
                )
        return self.get_control_state(env, account_id)

    def reset_errors(self, env: str, account_id: str) -> dict:
        env = _normalize_env(env)
        now = _utc_now()
        with self._write() as conn:
            _ensure_control(conn, env, account_id, now)
            conn.execute(
                """
                UPDATE execution_control
                   SET consecutive_errors = 0, last_error = '', updated_at = ?
                 WHERE env = ? AND account_id = ?
                """,
                (now, env, account_id),
            )
        return self.get_control_state(env, account_id)


def _ensure_control(conn: sqlite3.Connection, env: str, account_id: str, now: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO execution_control (env, account_id, updated_at)
        VALUES (?, ?, ?)
        """,
        (env, account_id, now),
    )


def _row_to_approval(row: sqlite3.Row) -> dict:
    return {column: row[column] for column in _APPROVAL_COLUMNS}


def _row_to_control(row: sqlite3.Row | None) -> dict:
    if row is None:
        return {
            "killed": False,
            "kill_reason": "",
            "killed_at": None,
            "consecutive_errors": 0,
            "last_error": "",
        }
    return {
        "killed": bool(row["killed"]),
        "kill_reason": row["kill_reason"],
        "killed_at": row["killed_at"],
        "consecutive_errors": int(row["consecutive_errors"]),
        "last_error": row["last_error"],
    }
