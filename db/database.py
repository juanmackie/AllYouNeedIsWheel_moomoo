"""
Database module for SQLite logging of trades
"""

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from core.run_model import ATTEMPT_STAGES, ATTEMPT_STATES

from .earnings_repository import EarningsRepository
from .fills_repository import CashFlowRepository, FillsRepository
from .iv_repository import IVRepository
from .option_chain_repository import OptionChainRepository
from .portfolio_snapshots_repository import PortfolioSnapshotsRepository
from .schema import SCHEMA_VERSION, create_tables, migrate_database
from .sqlite_pool import (
    get_connection_pool_stats,
    pooled_connection,
    register_pool_handle,
    release_pool_handle,
)
from .trade_events_repository import TradeEventsRepository

logger = logging.getLogger("db.database")


def _identity_clause(env, account_id):
    """Scope run-metadata reads by environment/account.

    An ``account_id`` is honoured even when ``env`` is omitted; rows with an
    empty identity stay quarantined from active-account reads.
    """
    clauses, params = [], []
    if env:
        clauses.append("env = ?")
        params.append(env)
    if account_id:
        clauses.append("account_id = ?")
        params.append(account_id)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _valid_opaque_account_id(value):
    """Whether ``value`` is a stored opaque identity (12 lowercase hex chars)."""
    text = str(value or "").strip()
    return len(text) == 12 and all(char in "0123456789abcdef" for char in text)


def _parse_snapshot_json(raw):
    """Decode one stored snapshot; unusable JSON is absent, never partial."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


DEFAULT_RETENTION_DAYS = {
    "option_contracts": ("fetched_at", 7),
    "option_chain_snapshots": ("as_of", 14),
    # Financial evidence is durable: never age-delete run attribution, NAV,
    # owner trade links, fills, or cash flows when reopening the application.
    "refresh_attempts": ("created_at", 365),
    "scan_ledger": ("timestamp", 365),
    # IV rank/percentile read a 1-year window. The previous 45-day cap made that
    # window unreachable and silently truncated history on every DB init.
    "iv_history": ("timestamp", 400),
}

# Persisted stamp of the last successful retention prune. Lives in the settings
# table so a restart cannot repeat a prune that already ran, and so the run path
# can tell a long-lived process when the next prune is due.
PRUNE_GATE_KEY = "retention_prune_last_run_utc"


def _insert_portfolio_snapshot_row(conn, snapshot: dict) -> int:
    """Insert one portfolio snapshot row; returns 0 when run_id already exists."""
    positions = snapshot.get("positions", [])
    positions_json = json.dumps(positions) if isinstance(positions, list) else "[]"
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO portfolio_snapshots (
            run_id, captured_at, env, account_id,
            net_liquidation, cash_available, cash_reserved_for_csp,
            cash_available_for_csp, broker_buying_power, positions_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(snapshot.get("run_id", "") or ""),
            str(snapshot.get("captured_at", "") or ""),
            str(snapshot.get("env", "") or ""),
            str(snapshot.get("account_id", "") or ""),
            float(snapshot.get("net_liquidation", 0) or 0),
            float(snapshot.get("cash_available", 0) or 0),
            float(snapshot.get("cash_reserved_for_csp", 0) or 0),
            float(snapshot.get("cash_available_for_csp", 0) or 0),
            float(snapshot.get("broker_buying_power", 0) or 0),
            positions_json,
        ),
    )
    return cur.rowcount


def _insert_trade_event_rows(conn, snapshot: dict, events) -> None:
    """Insert inferred trade events for one snapshot inside the caller's transaction."""
    for event in events or ():
        pnl = event.get("pnl")
        if pnl is not None:
            pnl = float(pnl)
        details = event.get("details", {})
        if isinstance(details, dict):
            details = json.dumps(details)
        conn.execute(
            """
            INSERT INTO trade_events (
                timestamp, event_type, ticker, option_type, strike, expiration,
                from_strike, from_expiration, to_strike, to_expiration,
                premium_in, premium_out, pnl, leakage, reason,
                env, account_id, provenance, details
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(event.get("timestamp", "") or ""),
                event.get("event_type", ""),
                event.get("ticker", ""),
                event.get("option_type", ""),
                float(event.get("strike", 0) or 0),
                event.get("expiration", ""),
                float(event.get("from_strike", 0) or 0),
                event.get("from_expiration", ""),
                float(event.get("to_strike", 0) or 0),
                event.get("to_expiration", ""),
                float(event.get("premium_in", 0) or 0),
                float(event.get("premium_out", 0) or 0),
                pnl,
                float(event.get("leakage", 0) or 0),
                event.get("reason", ""),
                str(snapshot.get("env", "") or ""),
                str(snapshot.get("account_id", "") or ""),
                event.get("provenance", "inferred") or "inferred",
                details,
            ),
        )


class OptionsDatabase:
    def __init__(self, db_name=None):
        self._closed = False
        if db_name is None:
            self.db_path = Path(__file__).parent.parent / "options.db"
        else:
            self.db_path = Path(db_name).resolve()

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        register_pool_handle(self.db_path)

        with pooled_connection(self.db_path) as conn:
            # A fresh database (no tables yet) gets the current shape from
            # create_tables. Stamping SCHEMA_VERSION - 1 lets migrate_database
            # run only the newest migration (v14: rebuild the fills tables with
            # per-identity uniqueness) instead of walking every historical
            # block (table rebuilds included) over tables that were just
            # created. Databases with existing tables — including legacy ones
            # still at user_version 0 — keep the full walk.
            is_fresh = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0] == 0
            create_tables(conn)
            if is_fresh:
                conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION) - 1}")
            conn.commit()
        migrate_database(self.db_path)

        self._iv = IVRepository(self.db_path)
        self._earnings = EarningsRepository(self.db_path)
        self._trade_events = TradeEventsRepository(self.db_path)
        self._fills = FillsRepository(self.db_path)
        self._cash_flows = CashFlowRepository(self.db_path)
        self._option_chains = OptionChainRepository(self.db_path)
        self._portfolio_snapshots = PortfolioSnapshotsRepository(self.db_path)

        if not is_fresh:
            # Retention goes through the same 24h gate as the run path
            # (db.maintenance): an unconditional prune here re-swept on every
            # construction and broke the gate's restart invariant. A fresh
            # database has only empty tables, so there is nothing to delete;
            # its first prune happens at the next open or run. The import is
            # lazy because db.maintenance imports this module.
            from .maintenance import maybe_prune_retained_data

            maybe_prune_retained_data(self)
        logger.info("OptionsDatabase initialized at %s", self.db_path)
        logger.debug(
            "Repositories: IV=%s Earnings=%s TradeEvents=%s OptionChains=%s",
            type(self._iv).__name__,
            type(self._earnings).__name__,
            type(self._trade_events).__name__,
            type(self._option_chains).__name__,
        )

    def prune_retained_data(self, retention_days=None):
        """Delete expired operational history while preserving current state.

        Only caches and operational diagnostics expire. Financial history and
        its attribution are durable across startup; deleting those rows used to
        erase the equity baseline and unlink old fills. Failures are raised so
        callers cannot silently claim cleanup occurred when it did not.
        """
        policies = dict(DEFAULT_RETENTION_DAYS)
        if retention_days:
            for table, days in retention_days.items():
                if table in policies:
                    column, _default_days = policies[table]
                    policies[table] = (column, max(1, int(days)))

        deleted = {}
        with pooled_connection(self.db_path) as conn:
            for table, (column, days) in policies.items():
                cursor = conn.execute(
                    f"DELETE FROM {table} WHERE datetime({column}) < datetime('now', ?)",
                    (f"-{days} days",),
                )
                deleted[table] = cursor.rowcount
            # Stamp the gate in the SAME transaction as the deletes: one commit
            # instead of two keeps concurrent first-time opens from adding lock
            # pressure just to record maintenance.
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
                """,
                (PRUNE_GATE_KEY, datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()

        removed = sum(deleted.values())
        if removed:
            logger.info("Pruned %d expired database rows: %s", removed, deleted)
        return deleted

    # --- Settings (key/value) ---

    def get_setting(self, key: str, default=None):
        """Return a persisted setting value, or default when absent."""
        with pooled_connection(self.db_path) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str):
        """Persist a setting value (upsert)."""
        with pooled_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
                """,
                (key, value),
            )
            conn.commit()

    @staticmethod
    def _portfolio_identity_key(env):
        return f"portfolio_identity:{str(env or '').strip().upper()}"

    def get_portfolio_identity(self, env):
        """Return the last resolved opaque account for this environment, or ''.

        Writes resolve the broker account; reads may run without a configured
        ``account_id``. Remembering the resolved identity per env keeps those
        reads scoped to the same book instead of merging every account in the
        env. A missing, malformed, or unreadable value is unknown, not a guess.
        """
        try:
            stored = self.get_setting(self._portfolio_identity_key(env), "")
        except Exception as exc:
            logger.debug("Portfolio identity unavailable: %s", exc)
            return ""
        return str(stored) if _valid_opaque_account_id(stored) else ""

    def set_portfolio_identity(self, env, opaque_account):
        """Remember one resolved opaque account per environment (best effort)."""
        if not _valid_opaque_account_id(opaque_account):
            return False
        try:
            self.set_setting(self._portfolio_identity_key(env), str(opaque_account).strip())
        except Exception as exc:
            logger.debug("Could not persist portfolio identity: %s", exc)
            return False
        return True

    @staticmethod
    def _history_coverage_key(env, account_id):
        identity = f"{str(env or '')}\0{str(account_id or '')}".encode("utf-8")
        return f"broker_history:{hashlib.sha256(identity).hexdigest()[:20]}:coverage"

    def get_history_fill_coverage(self, env, account_id):
        """Return this broker identity's fill-pull state without exposing its ID in keys."""
        raw = self.get_setting(self._history_coverage_key(env, account_id), "")
        if not raw:
            return {}
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return result if isinstance(result, dict) else {}

    def set_history_fill_coverage(self, env, account_id, state):
        """Persist a sanitized fill-pull state for one opaque broker identity."""
        payload = {
            key: state[key]
            for key in ("status", "last_attempt_at", "last_success_at", "first_covered_date", "reason")
            if isinstance(state, dict) and key in state
        }
        self.set_setting(self._history_coverage_key(env, account_id), json.dumps(payload, sort_keys=True))

    def _cash_flow_coverage_key(self, env, account_id):
        """Settings key for one opaque identity's cash-flow coverage (sibling of fill coverage)."""
        return self._history_coverage_key(env, account_id).replace(":coverage", ":cash_flow_coverage")

    def get_cash_flow_coverage(self, env, account_id):
        """Return this identity's cash-flow backfill state (``earliest``/``latest`` clearing dates)."""
        raw = self.get_setting(self._cash_flow_coverage_key(env, account_id), "")
        if not raw:
            return {}
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return result if isinstance(result, dict) else {}

    def set_cash_flow_coverage(self, env, account_id, state):
        """Persist a sanitized cash-flow backfill state for one opaque broker identity."""
        payload = {
            key: state[key]
            for key in ("status", "last_attempt_at", "earliest", "latest", "reason")
            if isinstance(state, dict) and key in state
        }
        self.set_setting(self._cash_flow_coverage_key(env, account_id), json.dumps(payload, sort_keys=True))

    def get_history_capability(self, env, account_id):
        """Return measured broker-history capability for one account identity."""
        key = self._history_coverage_key(env, account_id).replace(":coverage", ":capability")
        raw = self.get_setting(key, "")
        try:
            result = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return {}
        return result if isinstance(result, dict) else {}

    def set_history_capability(self, env, account_id, capability):
        """Store aggregate-only gate evidence; raw fills and identifiers are excluded."""
        key = self._history_coverage_key(env, account_id).replace(":coverage", ":capability")
        payload = {
            field: capability[field]
            for field in ("measured", "expired_worthless_supported", "assignment_pair_supported", "measured_at")
            if isinstance(capability, dict) and field in capability
        }
        self.set_setting(key, json.dumps(payload, sort_keys=True))

    # --- App-managed watchlist symbols (SQLite) ---

    def get_watchlist_symbols(self):
        """Return app-managed watchlist symbols: [{symbol, origin, created_at}]."""
        with pooled_connection(self.db_path) as conn:
            rows = conn.execute("SELECT symbol, origin, created_at FROM watchlist ORDER BY symbol").fetchall()
        return [{"symbol": row[0], "origin": row[1], "created_at": row[2]} for row in rows]

    def upsert_watchlist_symbol(self, symbol: str, origin: str = "app"):
        """Add/replace an app-managed watchlist symbol (canonicalized by caller)."""
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            return False
        with pooled_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO watchlist (symbol, origin, created_at) VALUES (?, ?, datetime('now'))
                ON CONFLICT(symbol) DO UPDATE SET origin = excluded.origin, created_at = datetime('now')
                """,
                (symbol, origin),
            )
            conn.commit()
        return True

    def remove_watchlist_symbol(self, symbol: str):
        """Remove an app-managed watchlist symbol."""
        symbol = str(symbol or "").strip().upper()
        with pooled_connection(self.db_path) as conn:
            cur = conn.execute("DELETE FROM watchlist WHERE symbol = ?", (symbol,))
            conn.commit()
        return cur.rowcount > 0

    # --- Completed wheel run snapshots + refresh attempts ---

    def save_run_snapshot(self, snapshot):
        """Persist a completed WheelRunSnapshot (one row, publish-once).

        The persistence layer itself enforces immutability: an already-published
        ``run_id`` is never overwritten (F-C7).
        """
        return self.save_run_publication(snapshot)

    def save_run_publication(self, snapshot, portfolio_snapshot=None, events=()):
        """Publish one run, the account observation it used, and inferred events.

        C11: the decision and the account observation behind it commit in ONE
        transaction. A reader never sees a published decision next to a missing
        or older growth record, and a failure rolls back both rows so a retry
        cannot duplicate facts. Every insert is idempotent on its identity
        (``run_id``), so a repeated publish writes nothing new.

        ``portfolio_snapshot``/``events`` are optional so existing callers that
        persist only the decision keep working.
        """
        payload = snapshot.to_dict()
        run = snapshot.run
        with pooled_connection(self.db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO run_metadata (run_id, generated_at, published_at, env, account_id, status, snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO NOTHING
                """,
                (
                    run.run_id,
                    run.generated_at,
                    run.published_at,
                    run.env,
                    run.account_id,
                    run.status,
                    json.dumps(payload),
                ),
            )
            inserted = cur.rowcount > 0
            if not inserted:
                logger.warning("Run %s already published; snapshot left immutable", run.run_id)
            if portfolio_snapshot:
                if _insert_portfolio_snapshot_row(conn, portfolio_snapshot):
                    _insert_trade_event_rows(conn, portfolio_snapshot, events)
            conn.commit()
        return run.run_id

    def get_latest_publication_identity(self, env=None, account_id=None):
        """Cheap identity of the published run (no snapshot JSON parse).

        Powers the polling client: it compares one small token and fetches the
        full snapshot only when something was actually published.
        """
        where, params = _identity_clause(env, account_id)
        sql = "SELECT run_id, published_at, status FROM run_metadata" + where
        sql += " ORDER BY published_at DESC, generated_at DESC LIMIT 1"
        with pooled_connection(self.db_path) as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return {"run_id": row[0], "published_at": row[1], "status": row[2]}

    def get_latest_snapshot(self, env=None, account_id=None):
        """Return the most recently published snapshot dict for env + account (or any)."""
        where, params = _identity_clause(env, account_id)
        sql = "SELECT snapshot_json FROM run_metadata" + where
        sql += " ORDER BY published_at DESC, generated_at DESC LIMIT 1"
        with pooled_connection(self.db_path) as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return None

    def get_run_snapshots(self, env=None, account_id=None, limit=500):
        """Return published run snapshot dicts, newest first (outcome history).

        Read-only view over ``run_metadata``; rows are immutable (publish-once)
        so this never relabels historical recommendations.
        """
        where, params = _identity_clause(env, account_id)
        sql = "SELECT snapshot_json FROM run_metadata" + where
        sql += " ORDER BY published_at DESC, generated_at DESC LIMIT ?"
        params.append(int(limit))
        snapshots = []
        with pooled_connection(self.db_path) as conn:
            for (raw,) in conn.execute(sql, params).fetchall():
                parsed = _parse_snapshot_json(raw)
                if parsed is not None:
                    snapshots.append(parsed)
        return snapshots

    def get_run_snapshot(self, run_id, env=None, account_id=None):
        """Return one published snapshot by run id for this identity, or None.

        Direct lookup so a valid older run stays reachable after the bounded
        history window has moved past it. Identity-scoped like every other
        run-metadata read: another account's run is not found here.
        """
        requested = str(run_id or "").strip()
        if not requested:
            return None
        where, params = _identity_clause(env, account_id)
        sql = "SELECT snapshot_json FROM run_metadata"
        sql += (where + " AND run_id = ?") if where else " WHERE run_id = ?"
        params.append(requested)
        sql += " LIMIT 1"
        with pooled_connection(self.db_path) as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return _parse_snapshot_json(row[0])

    def get_previous_run_snapshot(self, before_run_id, before_published_at=None, env=None, account_id=None):
        """Return the newest snapshot published before one run, or None.

        One query replaces the read-two-newest-and-assume-the-second pattern:
        a refresh may publish between those reads, which would make the
        "previous" candidate newer than the current run. Excludes the current
        ``run_id`` and, when given, every row whose ``published_at`` is not
        strictly older. Identity-scoped and newest first.
        """
        clauses = ["run_id != ?"]
        params = [str(before_run_id or "")]
        if before_published_at:
            clauses.append("published_at < ?")
            params.append(str(before_published_at))
        where, identity_params = _identity_clause(env, account_id)
        sql = "SELECT snapshot_json FROM run_metadata"
        sql += (where + " AND " + " AND ".join(clauses)) if where else " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY published_at DESC, generated_at DESC LIMIT 1"
        with pooled_connection(self.db_path) as conn:
            row = conn.execute(sql, identity_params + params).fetchone()
        if row is None:
            return None
        return _parse_snapshot_json(row[0])

    def save_refresh_attempt(self, attempt):
        """Persist a RefreshAttempt row.

        The attempt vocabulary is single-sourced in ``core.run_model``
        (``ATTEMPT_STATES``/``ATTEMPT_STAGES``); a state or stage outside it
        is a producer bug and is rejected here, at the one persistence choke
        point, instead of being stored for readers to misinterpret.
        """
        if attempt.state not in ATTEMPT_STATES:
            raise ValueError(f"unknown refresh attempt state: {attempt.state!r}")
        if attempt.stage not in ATTEMPT_STAGES:
            raise ValueError(f"unknown refresh attempt stage: {attempt.stage!r}")
        with pooled_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO refresh_attempts (
                    attempt_id, run_id, state, stage, progress,
                    started_at, finished_at, latest_error, latest_failure_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    state = excluded.state,
                    stage = excluded.stage,
                    progress = excluded.progress,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    latest_error = excluded.latest_error,
                    latest_failure_at = excluded.latest_failure_at
                """,
                (
                    attempt.attempt_id,
                    attempt.run_id,
                    attempt.state,
                    attempt.stage,
                    attempt.progress,
                    attempt.started_at,
                    attempt.finished_at,
                    attempt.latest_error,
                    attempt.latest_failure_at,
                ),
            )
            conn.commit()
        return attempt.attempt_id

    def get_latest_attempt(self):
        """Return the most recent RefreshAttempt row as a dict (or None)."""
        with pooled_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT attempt_id, run_id, state, stage, progress, started_at, finished_at, latest_error, latest_failure_at "
                "FROM refresh_attempts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return {
            "attempt_id": row[0],
            "run_id": row[1],
            "state": row[2],
            "stage": row[3],
            "progress": row[4],
            "started_at": row[5],
            "finished_at": row[6],
            "latest_error": row[7],
            "latest_failure_at": row[8],
        }

    # --- IV History ---

    def save_iv_data(
        self, ticker, implied_volatility, stock_price=None, option_type=None, expiration=None, dte=None, strike=None
    ):
        return self._iv.save_iv_data(
            ticker,
            implied_volatility,
            stock_price=stock_price,
            option_type=option_type,
            expiration=expiration,
            dte=dte,
            strike=strike,
        )

    def get_iv_history(self, ticker, days=30):
        return self._iv.get_iv_history(ticker, days=days)

    def get_latest_iv(self, ticker):
        return self._iv.get_latest_iv(ticker)

    # --- Earnings Calendar ---

    def save_earnings_date(
        self,
        ticker,
        earnings_date,
        fetch_status="success",
        error_message=None,
        time_of_day=None,
        fiscal_date_ending=None,
        estimate=None,
        currency=None,
        earnings_source=None,
        ex_dividend_date=None,
    ):
        return self._earnings.save_earnings_date(
            ticker,
            earnings_date,
            fetch_status=fetch_status,
            error_message=error_message,
            time_of_day=time_of_day,
            fiscal_date_ending=fiscal_date_ending,
            estimate=estimate,
            currency=currency,
            earnings_source=earnings_source,
            ex_dividend_date=ex_dividend_date,
        )

    def get_earnings_date(self, ticker):
        return self._earnings.get_earnings_date(ticker)

    def get_pending_earnings(self, days_threshold=7, as_of=None):
        return self._earnings.get_pending_earnings(days_threshold=days_threshold, as_of=as_of)

    def get_all_earnings_dates(self):
        return self._earnings.get_all_earnings_dates()

    def mark_earnings_error(self, ticker, error_message, earnings_source=None):
        return self._earnings.mark_earnings_error(ticker, error_message=error_message, earnings_source=earnings_source)

    def get_tickers_needing_earnings_update(self, hours_threshold=24):
        return self._earnings.get_tickers_needing_earnings_update(hours_threshold=hours_threshold)

    # --- Trade Events ---

    def save_trade_event(self, event_data):
        self._trade_events.save_trade_event(event_data)

    def get_trade_events(self, ticker=None, event_type=None, limit=100, env=None, account_id=None):
        return self._trade_events.get_trade_events(
            ticker=ticker, event_type=event_type, limit=limit, env=env, account_id=account_id
        )

    def get_trade_analytics(self, env=None, account_id=None):
        return self._trade_events.get_trade_analytics(env=env, account_id=account_id)

    # --- Portfolio Snapshots ---

    def save_portfolio_snapshot(self, snapshot: dict) -> bool:
        return self._portfolio_snapshots.save_portfolio_snapshot(snapshot)

    def get_latest_portfolio_snapshot(self, env=None, account_id=None):
        return self._portfolio_snapshots.get_latest_portfolio_snapshot(env=env, account_id=account_id)

    def get_portfolio_history(self, limit: int = 180, env=None, account_id=None, unbounded: bool = False):
        return self._portfolio_snapshots.get_portfolio_history(
            limit=limit, env=env, account_id=account_id, unbounded=unbounded
        )

    def save_portfolio_transition(self, snapshot: dict, events: list[dict]) -> bool:
        """Persist a portfolio baseline plus its inferred event batch in one atomic
        transaction (C12). On any failure everything rolls back so a retry can
        reconstruct the transition without duplication or loss."""
        try:
            with pooled_connection(self.db_path) as conn:
                # Events describe a transition; only a newly written baseline can
                # own them, so a retry never duplicates the same inference.
                if _insert_portfolio_snapshot_row(conn, snapshot):
                    _insert_trade_event_rows(conn, snapshot, events)
                conn.commit()
                return True
        except Exception as exc:
            logger.error("Error persisting portfolio transition: %s", exc)
            return False

    # --- Broker Fills + Account Cash Flows (outcome attribution) ---

    def save_fills(self, fill_rows) -> int:
        return self._fills.save_fills(fill_rows)

    def get_fills(
        self,
        env=None,
        account_id=None,
        ticker=None,
        contract_key=None,
        security_type=None,
        order_id=None,
        start=None,
        end=None,
        limit=5000,
    ):
        return self._fills.get_fills(
            env=env,
            account_id=account_id,
            ticker=ticker,
            contract_key=contract_key,
            security_type=security_type,
            order_id=order_id,
            start=start,
            end=end,
            limit=limit,
        )

    def get_latest_fill_captured_at(self, env=None, account_id=None):
        return self._fills.get_latest_fill_captured_at(env=env, account_id=account_id)

    def update_fill_fees(self, fee_by_fill_id, env=None, account_id=None) -> int:
        return self._fills.update_fill_fees(fee_by_fill_id, env=env, account_id=account_id)

    def get_order_ids_missing_fees(self, env=None, account_id=None):
        return self._fills.get_order_ids_missing_fees(env=env, account_id=account_id)

    def save_cash_flows(self, flow_rows) -> int:
        return self._cash_flows.save_cash_flows(flow_rows)

    def get_cash_flows(self, env=None, account_id=None, start=None, end=None, limit=5000):
        return self._cash_flows.get_cash_flows(env=env, account_id=account_id, start=start, end=end, limit=limit)

    # --- Option Chain Snapshots ---

    def save_option_chain_snapshot(
        self, ticker, expiration, right, stock_price, chain_dict, source="broker", as_of=None
    ):
        return self._option_chains.save_snapshot(
            ticker, expiration, right, stock_price, chain_dict, source=source, as_of=as_of
        )

    def save_contracts(self, symbol, market_date, start, end, contracts):
        return self._option_chains.save_contracts(symbol, market_date, start, end, contracts)

    def get_contracts(self, symbol, market_date, start, end):
        return self._option_chains.get_contracts(symbol, market_date, start, end)

    def get_latest_option_chain(self, ticker, right, max_age_hours=168):
        return self._option_chains.get_latest_for_ticker(ticker, right, max_age_hours=max_age_hours)

    def close(self):
        if self._closed or not hasattr(self, "db_path"):
            return
        release_pool_handle(self.db_path)
        self._closed = True
        logger.info("OptionsDatabase closed: %s", self.db_path)

    def get_connection_pool_stats(self):
        return get_connection_pool_stats(self.db_path)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
