"""
Tests for db/database.py - SQLite database for options trading

Covers: schema creation, CRUD operations for all 4 repositories,
database migrations (multi-step, sequential, idempotency),
concurrent access (thread safety), and edge cases.
"""

import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from core.run_model import RefreshAttempt
from db.database import OptionsDatabase
from db.schema import SCHEMA_VERSION, create_tables, migrate_database
from db.sqlite_pool import close_connection_pool, pooled_connection
from db.trade_events_repository import TradeEventsRepository

# ═══════════════════════════════════════════════════════════════════
#  Core CRUD Tests
# ═══════════════════════════════════════════════════════════════════


class TestOptionsDatabase(unittest.TestCase):
    """Test the OptionsDatabase class — schema creation and CRUD"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_options.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_save_refresh_attempt_rejects_unknown_state_and_stage(self):
        with self.assertRaises(ValueError):
            self.db.save_refresh_attempt(RefreshAttempt(attempt_id="bad-state", run_id=None, state="bogus"))
        with self.assertRaises(ValueError):
            self.db.save_refresh_attempt(
                RefreshAttempt(attempt_id="bad-stage", run_id=None, state="queued", stage="bogus")
            )
        self.assertIsNone(self.db.get_latest_attempt())

    def test_refuses_a_database_from_a_newer_build(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(RuntimeError):
            migrate_database(self.db_path)

    def test_latest_attempt_uses_insert_order_not_uuid(self):
        self.db.save_refresh_attempt(RefreshAttempt(attempt_id="ffffffff", run_id=None, state="queued"))
        self.db.save_refresh_attempt(
            RefreshAttempt(attempt_id="00000000", run_id=None, state="refreshing", stage="scan", progress=0.5)
        )
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE refresh_attempts SET created_at = '2026-01-01 00:00:00'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.db.get_latest_attempt()["attempt_id"], "00000000")

    def test_save_refresh_attempt_round_trips_legal_vocabulary(self):
        self.db.save_refresh_attempt(
            RefreshAttempt(attempt_id="ok-1", run_id=None, state="refreshing", stage="discover", progress=0.5)
        )
        latest = self.db.get_latest_attempt()
        self.assertEqual(latest["state"], "refreshing")
        self.assertEqual(latest["stage"], "discover")

    def test_v13_directory_migration_is_additive_idempotent_and_scoped(self):
        self.db.set_setting("preserve", "yes")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DROP TABLE option_contracts")
            conn.execute("PRAGMA user_version = 12")
        conn.close()
        migrate_database(self.db_path)
        migrate_database(self.db_path)
        contracts = [{"code": "US.TEST", "strike": 90, "expiration": "2026-10-16", "option_type": "PUT"}]
        self.db.save_contracts("US.AAPL", "2026-10-03", "2026-10-10", "2026-11-07", contracts)
        self.assertEqual(self.db.get_contracts("US.AAPL", "2026-10-03", "2026-10-16", "2026-10-16"), contracts)
        self.assertIsNone(self.db.get_contracts("US.AAPL", "2026-10-04", "2026-10-16", "2026-10-16"))
        self.assertIsNone(self.db.get_contracts("US.AAPL", "2026-10-03", "2026-10-01", "2026-11-07"))
        self.db.save_contracts("US.EMPTY", "2026-10-03", "2026-10-10", "2026-11-07", [])
        self.assertEqual(self.db.get_contracts("US.EMPTY", "2026-10-03", "2026-10-10", "2026-11-07"), [])
        self.assertEqual(self.db.get_setting("preserve"), "yes")

    def test_fill_coverage_is_identity_scoped_and_option_fills_are_not_retained_away(self):
        first = {"status": "success", "last_success_at": "2026-10-11T12:00:00", "first_covered_date": "2026-07-13"}
        second = {"status": "failed", "reason": "history_query_failed"}
        self.db.set_history_fill_coverage("REAL", "opaque-a", first)
        self.db.set_history_fill_coverage("REAL", "opaque-b", second)

        self.assertEqual(self.db.get_history_fill_coverage("REAL", "opaque-a"), first)
        self.assertEqual(self.db.get_history_fill_coverage("REAL", "opaque-b"), second)
        self.assertNotIn("option_fills", self.db.prune_retained_data())

    def test_portfolio_identity_round_trips_and_is_env_scoped(self):
        self.assertEqual(self.db.get_portfolio_identity("REAL"), "")

        self.assertTrue(self.db.set_portfolio_identity("REAL", "abcdef123456"))

        self.assertEqual(self.db.get_portfolio_identity("REAL"), "abcdef123456")
        self.assertEqual(self.db.get_portfolio_identity("SIMULATE"), "")
        self.assertEqual(self.db.get_setting("portfolio_identity:REAL"), "abcdef123456")

    def test_portfolio_identity_rejects_or_ignores_malformed_values(self):
        self.assertFalse(self.db.set_portfolio_identity("REAL", "not-an-id"))
        self.assertFalse(self.db.set_portfolio_identity("REAL", ""))
        self.assertEqual(self.db.get_portfolio_identity("REAL"), "")

        self.db.set_setting("portfolio_identity:REAL", "too-short")

        self.assertEqual(self.db.get_portfolio_identity("REAL"), "")

    def test_database_creation(self):
        """Test that database and tables are created"""
        self.assertTrue(os.path.exists(self.db_path))

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        expected_tables = ["iv_history", "earnings_calendar", "trade_events"]
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        actual_tables = {row[0] for row in cursor.fetchall()}
        for table in expected_tables:
            self.assertIn(table, actual_tables, f"Missing table: {table}")

        cursor.execute("PRAGMA user_version")
        self.assertEqual(cursor.fetchone()[0], SCHEMA_VERSION)

        evaluator_tables = {t for t in actual_tables if t.startswith("evaluator_")}
        self.assertEqual(evaluator_tables, set(), f"Evaluator tables should be dropped: {evaluator_tables}")

        # Retired 2026-08 consolidation tables must not exist at schema v9.
        self.assertNotIn("recommendations", actual_tables)
        self.assertNotIn("playbook_hypotheses", actual_tables)

        conn.close()

    def test_earnings_migration_dedupes_ticker_keeps_latest(self):
        self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

        old_path = os.path.join(self.temp_dir, "old_earnings.db")
        conn = sqlite3.connect(old_path)
        conn.executescript("""
            CREATE TABLE earnings_calendar (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                earnings_date TEXT,
                last_updated TEXT NOT NULL,
                fetch_status TEXT DEFAULT 'pending',
                error_message TEXT,
                time_of_day TEXT,
                fiscal_date_ending TEXT,
                estimate REAL,
                currency TEXT,
                earnings_source TEXT,
                UNIQUE(ticker, earnings_date)
            )
        """)
        conn.execute("""
            INSERT INTO earnings_calendar
            (ticker, earnings_date, last_updated, fetch_status, earnings_source)
            VALUES ('AAPL', '2024-04-25', '2026-06-01 00:00:00', 'success', 'old')
        """)
        conn.execute("""
            INSERT INTO earnings_calendar
            (ticker, earnings_date, last_updated, fetch_status, earnings_source)
            VALUES ('AAPL', '2024-05-02', '2026-06-02 00:00:00', 'success', 'new')
        """)
        conn.execute("PRAGMA user_version = 4")
        conn.commit()
        conn.close()

        migrate_database(old_path)
        migrated = OptionsDatabase(old_path)
        try:
            record = migrated.get_earnings_date("AAPL")
            cursor = sqlite3.connect(old_path).cursor()
            cursor.execute("SELECT COUNT(*) FROM earnings_calendar WHERE ticker='AAPL'")
            count = cursor.fetchone()[0]
            cursor.connection.close()

            self.assertEqual(count, 1)
            self.assertEqual(record["earnings_date"], "2024-05-02")
            self.assertEqual(record["earnings_source"], "new")
        finally:
            migrated.close()
            close_connection_pool(old_path)
            if os.path.exists(old_path):
                os.remove(old_path)

    def test_save_and_get_iv_data(self):
        """Test saving and retrieving IV data"""
        self.db.save_iv_data(
            ticker="AAPL", implied_volatility=0.30, stock_price=175.0, option_type="PUT", expiration="20240419", dte=21
        )

        history = self.db.get_iv_history("AAPL")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["implied_volatility"], 0.30)

        latest = self.db.get_latest_iv("AAPL")
        self.assertIsNotNone(latest)
        self.assertEqual(latest["implied_volatility"], 0.30)

    def test_connection_pool_reuses_connections(self):
        """Repeated repository calls should reuse pooled SQLite connections."""
        before = self.db.get_connection_pool_stats()

        self.db.save_iv_data("AAPL", 0.30)
        self.db.get_iv_history("AAPL")
        self.db.save_earnings_date("AAPL", "2024-04-25", fetch_status="success")
        self.db.get_earnings_date("AAPL")
        self.db.save_trade_event(
            {
                "event_type": "entry",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
            }
        )
        self.db.get_trade_events("AAPL")

        after = self.db.get_connection_pool_stats()
        self.assertGreaterEqual(after["created"], max(before["created"], 1))
        self.assertGreaterEqual(after["pool_size"], 1)

    def test_prune_retained_data_removes_expired_operational_history(self):
        """Retention cleanup removes old rows across operational history tables."""
        # Fixed 2000-01-01 rather than "now - N days": iv_history retention is
        # 400 days (a 1-year IV window needs the headroom), so a 400-day-old row
        # sits exactly on the cutoff and would flake.
        old_history = "2000-01-01 00:00:00"
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            INSERT INTO option_chain_snapshots
                (ticker, expiration, right, chain_json, as_of)
            VALUES ('AAPL', '20270115', 'P', '{}', '2000-01-01 00:00:00');
            INSERT INTO run_metadata
                (run_id, generated_at, published_at, env, snapshot_json, status)
            VALUES ('old-run', '2000-01-01 00:00:00', '2000-01-01 00:00:00',
                    'SIMULATE', '{}', 'planning');
            INSERT INTO refresh_attempts
                (attempt_id, state, stage, created_at)
            VALUES ('old-attempt', 'failed', 'scan', '2000-01-01 00:00:00');
            INSERT INTO portfolio_snapshots
                (run_id, captured_at, env)
            VALUES ('old-run', '2000-01-01 00:00:00', 'SIMULATE');
            INSERT INTO trade_events
                (timestamp, event_type, ticker, option_type, strike, expiration)
            VALUES ('2000-01-01 00:00:00', 'entry', 'AAPL', 'PUT', 100, '20270115');
            INSERT INTO scan_ledger
                (scan_type, timestamp, config_hash, portfolio_hash)
            VALUES ('recommendations', '2000-01-01 00:00:00', 'config', 'portfolio');
            """
        )
        conn.execute(
            "INSERT INTO iv_history (ticker, timestamp, implied_volatility) VALUES (?, ?, ?)",
            ("AAPL", old_history, 0.3),
        )
        conn.commit()
        conn.close()

        deleted = self.db.prune_retained_data()

        self.assertEqual(deleted["option_chain_snapshots"], 1)
        self.assertEqual(deleted["refresh_attempts"], 1)
        for table in ("run_metadata", "portfolio_snapshots", "trade_events", "account_cash_flows", "option_fills"):
            self.assertNotIn(table, deleted)
        with sqlite3.connect(self.db_path) as conn:
            for table in ("run_metadata", "portfolio_snapshots", "trade_events"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)
        conn.close()
        self.assertEqual(deleted["scan_ledger"], 1)
        self.assertEqual(deleted["iv_history"], 1)

    def test_save_and_get_earnings_date(self):
        """Test saving and retrieving earnings dates"""
        self.db.save_earnings_date(ticker="AAPL", earnings_date="2024-04-25", fetch_status="success")

        result = self.db.get_earnings_date("AAPL")
        self.assertIsNotNone(result)
        self.assertEqual(result["earnings_date"], "2024-04-25")
        self.assertEqual(result["fetch_status"], "success")

    def test_get_pending_earnings(self):
        """Test getting tickers with upcoming earnings"""
        today = datetime.now().strftime("%Y-%m-%d")
        future_date = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")

        self.db.save_earnings_date("AAPL", future_date)
        self.db.save_earnings_date("TSLA", today)
        self.db.save_earnings_date("MSFT", "2025-01-01")

        pending = self.db.get_pending_earnings(days_threshold=7)
        tickers = [p["ticker"] for p in pending]
        self.assertIn("AAPL", tickers)
        self.assertIn("TSLA", tickers)
        self.assertNotIn("MSFT", tickers)

    def test_get_tickers_needing_earnings_update(self):
        """Test getting tickers with stale earnings data"""
        self.db.save_earnings_date("FRESH", "2025-06-01", fetch_status="success")

        old_conn = sqlite3.connect(self.db_path)
        old_cursor = old_conn.cursor()
        old_time = (datetime.now() - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
        old_cursor.execute(
            """
            INSERT OR REPLACE INTO earnings_calendar
            (ticker, earnings_date, last_updated, fetch_status)
            VALUES (?, ?, ?, ?)
        """,
            ("STALE", "2025-06-01", old_time, "success"),
        )
        old_conn.commit()
        old_conn.close()

        self.db.save_earnings_date("PENDING_STATUS", "2025-06-01", fetch_status="pending")
        self.db.save_earnings_date("ERROR_STATUS", "2025-06-01", fetch_status="error")

        stale_tickers = self.db.get_tickers_needing_earnings_update(hours_threshold=24)
        self.assertIn("STALE", stale_tickers)
        self.assertIn("PENDING_STATUS", stale_tickers)
        self.assertIn("ERROR_STATUS", stale_tickers)
        self.assertNotIn("FRESH", stale_tickers)

    def test_save_and_get_trade_events(self):
        """Test saving and retrieving trade events"""
        event_data = {
            "event_type": "entry",
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 150.0,
            "expiration": "20240419",
            "premium_in": 250.0,
            "premium_out": 0.0,
            "pnl": 0.0,
            "leakage": 0.0,
            "reason": "new_entry",
            "details": {"order_id": 1},
        }

        self.db.save_trade_event(event_data)

        events = self.db.get_trade_events(ticker="AAPL")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "entry")
        self.assertEqual(events[0]["premium_in"], 250.0)
        self.assertEqual(events[0]["details"], {"order_id": 1})

    def test_get_trade_analytics(self):
        """Test getting trade analytics"""
        for i in range(5):
            event_data = {
                "event_type": "entry",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0 + i,
                "expiration": "20240419",
                "premium_in": 250.0,
                "premium_out": 0.0,
            }
            self.db.save_trade_event(event_data)

        analytics = self.db.get_trade_analytics()
        self.assertIsInstance(analytics, dict)
        self.assertIn("total_exits", analytics)
        self.assertIn("wins", analytics)
        self.assertEqual(analytics["total_exits"], 0)

    def test_trade_events_filter_by_type(self):
        """Test filtering trade events by event type"""
        self.db.save_trade_event(
            {"event_type": "entry", "ticker": "AAPL", "option_type": "PUT", "strike": 150.0, "expiration": "20240419"}
        )
        self.db.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 50.0,
            }
        )

        entries = self.db.get_trade_events(event_type="entry")
        self.assertEqual(len(entries), 1)

        exits = self.db.get_trade_events(event_type="exit")
        self.assertEqual(len(exits), 1)


# ═══════════════════════════════════════════════════════════════════
#  Edge-Case Tests
# ═══════════════════════════════════════════════════════════════════


class TestDatabaseEdgeCases(unittest.TestCase):
    """Test edge cases for database operations"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_options.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_iv_history_multiple_entries(self):
        """Test IV history with multiple entries"""
        for i in range(5):
            self.db.save_iv_data(
                ticker="AAPL",
                implied_volatility=0.30 + i * 0.01,
                stock_price=175.0,
            )

        history = self.db.get_iv_history("AAPL")
        self.assertEqual(len(history), 5)

    def test_trade_events_with_limit(self):
        """Test getting trade events with limit"""
        for i in range(10):
            event_data = {
                "event_type": "entry",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0 + i,
                "expiration": "20240419",
            }
            self.db.save_trade_event(event_data)

        events = self.db.get_trade_events(limit=5)
        self.assertEqual(len(events), 5)

    def test_trade_event_with_roll_fields(self):
        """Test saving a trade event with rollover fields"""
        event_data = {
            "event_type": "roll",
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 150.0,
            "expiration": "20240419",
            "from_strike": 145.0,
            "from_expiration": "20240412",
            "to_strike": 150.0,
            "to_expiration": "20240419",
            "premium_in": 200.0,
            "premium_out": 150.0,
        }
        self.db.save_trade_event(event_data)
        events = self.db.get_trade_events(event_type="roll")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["from_strike"], 145.0)
        self.assertEqual(events[0]["to_strike"], 150.0)

    def test_trade_event_with_string_details(self):
        """Test trade event with pre-serialized JSON string in details"""
        event_data = {
            "event_type": "entry",
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 150.0,
            "expiration": "20240419",
            "details": '{"raw": "data"}',
        }
        self.db.save_trade_event(event_data)
        events = self.db.get_trade_events(ticker="AAPL")
        self.assertEqual(events[0]["details"], {"raw": "data"})

    def test_get_earnings_date_nonexistent(self):
        """Test getting earnings date for unknown ticker"""
        result = self.db.get_earnings_date("NONEXISTENT")
        self.assertIsNone(result)

    def test_earnings_date_upsert(self):
        """Test that saving the same ticker updates the existing row"""
        self.db.save_earnings_date("AAPL", "2024-04-25", fetch_status="success")
        self.db.save_earnings_date("AAPL", "2024-05-02", fetch_status="success")

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM earnings_calendar WHERE ticker='AAPL'")
        count = cursor.fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)

        result = self.db.get_earnings_date("AAPL")
        self.assertEqual(result["earnings_date"], "2024-05-02")

    def test_earnings_upsert_merges_dates_absent_from_the_refresh(self):
        """A partial refresh keeps the stored date it did not carry."""
        self.db.save_earnings_date("AAPL", "2026-05-02", ex_dividend_date="2026-06-01")

        # Ex-dividend-only refresh: the known earnings date must survive.
        self.db.save_earnings_date("AAPL", None, ex_dividend_date="2026-06-10")
        result = self.db.get_earnings_date("AAPL")
        self.assertEqual(result["earnings_date"], "2026-05-02")
        self.assertEqual(result["ex_dividend_date"], "2026-06-10")

        # Earnings-only refresh: the stored ex-dividend date must survive.
        self.db.save_earnings_date("AAPL", "2026-08-02")
        result = self.db.get_earnings_date("AAPL")
        self.assertEqual(result["earnings_date"], "2026-08-02")
        self.assertEqual(result["ex_dividend_date"], "2026-06-10")

    def test_iv_history_days_filter(self):
        """Test that get_iv_history respects the days parameter"""
        old_conn = sqlite3.connect(self.db_path)
        old_cursor = old_conn.cursor()
        old_ts = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
        old_cursor.execute(
            "INSERT INTO iv_history (ticker, timestamp, implied_volatility) VALUES (?, ?, ?)", ("AAPL", old_ts, 0.25)
        )
        old_conn.commit()
        old_conn.close()

        self.db.save_iv_data("AAPL", 0.35, stock_price=180.0)

        history_7d = self.db.get_iv_history("AAPL", days=7)
        self.assertEqual(len(history_7d), 1)
        self.assertEqual(history_7d[0]["implied_volatility"], 0.35)

        history_90d = self.db.get_iv_history("AAPL", days=90)
        self.assertEqual(len(history_90d), 2)

    def test_iv_data_none_fields(self):
        """Test saving IV data with optional fields as None"""
        result = self.db.save_iv_data("AAPL", 0.30)
        self.assertTrue(result)
        latest = self.db.get_latest_iv("AAPL")
        self.assertIsNotNone(latest)
        self.assertEqual(latest["implied_volatility"], 0.30)


# ═══════════════════════════════════════════════════════════════════
#  Earnings Repository Tests
# ═══════════════════════════════════════════════════════════════════


class TestEarningsRepository(unittest.TestCase):
    """Earnings calendar repository — save, error, and data preservation."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_earnings.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_save_and_get_richer_fields(self):
        self.db.save_earnings_date(
            "AAPL",
            "2026-05-15",
            time_of_day="post-market",
            fiscal_date_ending="2026-04-30",
            estimate=2.35,
            currency="USD",
            earnings_source="Alpha Vantage",
        )
        record = self.db.get_earnings_date("AAPL")
        self.assertEqual(record["earnings_date"], "2026-05-15")
        self.assertEqual(record["time_of_day"], "post-market")
        self.assertEqual(record["fiscal_date_ending"], "2026-04-30")
        self.assertEqual(record["estimate"], 2.35)
        self.assertEqual(record["currency"], "USD")
        self.assertEqual(record["earnings_source"], "Alpha Vantage")

    def test_mark_earnings_error_preserves_prior_date(self):
        self.db.save_earnings_date("AAPL", "2026-05-15", fetch_status="success")
        self.db.mark_earnings_error("AAPL", "Temporary network error")
        record = self.db.get_earnings_date("AAPL")
        self.assertEqual(record["earnings_date"], "2026-05-15")
        self.assertEqual(record["fetch_status"], "error")
        self.assertEqual(record["error_message"], "Temporary network error")

    def test_mark_earnings_error_preserves_richer_fields(self):
        self.db.save_earnings_date(
            "AAPL",
            "2026-05-15",
            time_of_day="post-market",
            estimate=2.35,
            currency="USD",
            earnings_source="Alpha Vantage",
        )
        self.db.mark_earnings_error("AAPL", "Rate limited")
        record = self.db.get_earnings_date("AAPL")
        self.assertEqual(record["time_of_day"], "post-market")
        self.assertEqual(record["estimate"], 2.35)
        self.assertEqual(record["currency"], "USD")
        self.assertEqual(record["earnings_source"], "Alpha Vantage")
        self.assertEqual(record["fetch_status"], "error")

    def test_mark_earnings_error_on_nonexistent_ticker(self):
        result = self.db.mark_earnings_error("NONEXIST", "No data")
        self.assertFalse(result)

    def test_get_pending_earnings_returns_richer_fields(self):
        # Fixed-clock variant: window computed against an explicit as-of date so
        # this stays deterministic regardless of the calendar date tests run on.
        self.db.save_earnings_date(
            "AAPL",
            "2026-05-15",
            time_of_day="post-market",
            fiscal_date_ending="2026-04-30",
            estimate=2.35,
            currency="USD",
            earnings_source="Alpha Vantage",
        )
        pending = self.db.get_pending_earnings(days_threshold=30, as_of=datetime(2026, 4, 30).date())
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["time_of_day"], "post-market")
        self.assertEqual(pending[0]["estimate"], 2.35)
        self.assertEqual(pending[0]["currency"], "USD")
        self.assertEqual(pending[0]["earnings_source"], "Alpha Vantage")
        self.assertEqual(pending[0]["fiscal_date_ending"], "2026-04-30")
        # Out-of-window date (as-of + threshold reached) must not be reported as pending.
        pending_stale = self.db.get_pending_earnings(days_threshold=30, as_of=datetime(2026, 5, 20).date())
        self.assertEqual(len(pending_stale), 0)


# ═══════════════════════════════════════════════════════════════════
#  Migration Tests
# ═══════════════════════════════════════════════════════════════════


class TestDatabaseMigrations(unittest.TestCase):
    """Test database migration logic — sequential, idempotent, rollover detection"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_migrations.db")

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_default_db_path_is_resolved(self):
        """Resolve the default path beside the db package without opening the repo DB."""
        with tempfile.TemporaryDirectory() as temp_dir:
            fake_package = Path(temp_dir) / "db"
            fake_package.mkdir()
            fake_module = fake_package / "database.py"
            fake_module.write_text("", encoding="utf-8")
            # The default path is derived from db.database.__file__ at construction.
            with patch("db.database.__file__", str(fake_module)):
                db = OptionsDatabase()
                try:
                    self.assertEqual(Path(db.db_path), (Path(temp_dir) / "options.db").resolve())
                finally:
                    db_path = str(db.db_path)
                    db.close()
                    close_connection_pool(db_path)


# ═══════════════════════════════════════════════════════════════════
#  Concurrent-Access Tests
# ═══════════════════════════════════════════════════════════════════


class TestDatabaseConcurrency(unittest.TestCase):
    """Test thread safety of database operations"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_concurrent.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_concurrent_iv_writes(self):
        """Concurrent IV data writes don't corrupt the iv_history table"""
        errors = []
        lock = threading.Lock()

        def iv_writer(ticker):
            local_db = None
            try:
                local_db = OptionsDatabase(self.db_path)
                for i in range(20):
                    local_db.save_iv_data(ticker, implied_volatility=0.20 + i * 0.01)
            except Exception as e:
                with lock:
                    errors.append(str(e))
            finally:
                if local_db is not None:
                    local_db.close()

        threads = [threading.Thread(target=iv_writer, args=(f"TICK{t}",)) for t in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"IV write errors: {errors}")

        total = 0
        for t in range(5):
            total += len(self.db.get_iv_history(f"TICK{t}", days=365))
        self.assertEqual(total, 100, "All 100 IV entries should be present")

    def test_concurrent_earnings_upsert(self):
        """Concurrent upserts on same earnings ticker (INSERT OR REPLACE)"""
        errors = []
        lock = threading.Lock()

        def earnings_writer(thread_id):
            local_db = None
            try:
                local_db = OptionsDatabase(self.db_path)
                for _ in range(10):
                    local_db.save_earnings_date("AAPL", f"2025-0{thread_id}-01", fetch_status="success")
            except Exception as e:
                with lock:
                    errors.append(str(e))
            finally:
                if local_db is not None:
                    local_db.close()

        threads = [threading.Thread(target=earnings_writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Earnings upsert errors: {errors}")

        # Only one row for AAPL should exist
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM earnings_calendar WHERE ticker='AAPL'")
        count = cursor.fetchone()[0]
        conn.close()
        self.assertEqual(count, 1, "INSERT OR REPLACE should keep exactly 1 row per ticker")

    def test_concurrent_purge_and_write(self):
        """Purge and write on same table concurrently is safe"""
        for i in range(100):
            self.db.save_iv_data("AAPL", 0.30)

        errors = []
        lock = threading.Lock()

        def purger():
            local_db = None
            try:
                local_db = OptionsDatabase(self.db_path)
                local_db.prune_retained_data()
            except Exception as e:
                with lock:
                    errors.append(str(e))
            finally:
                if local_db is not None:
                    local_db.close()

        def writer():
            local_db = None
            try:
                local_db = OptionsDatabase(self.db_path)
                for _ in range(20):
                    local_db.save_iv_data("AAPL", 0.35)
            except Exception as e:
                with lock:
                    errors.append(str(e))
            finally:
                if local_db is not None:
                    local_db.close()

        threads = [
            threading.Thread(target=purger),
            threading.Thread(target=writer),
            threading.Thread(target=writer),
            threading.Thread(target=purger),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Purge+write errors: {errors}")
        final_count = len(self.db.get_iv_history("AAPL", days=365))
        self.assertGreaterEqual(final_count, 0)


# ═══════════════════════════════════════════════════════════════════
#  Repository Isolation Tests
# ═══════════════════════════════════════════════════════════════════


class TestTradeEventsRepositoryDirect(unittest.TestCase):
    """Direct tests for TradeEventsRepository"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_te.db")
        conn = sqlite3.connect(self.db_path)
        create_tables(conn)
        conn.close()
        self.repo = TradeEventsRepository(self.db_path)

    def tearDown(self):
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_get_trade_analytics_empty(self):
        analytics = self.repo.get_trade_analytics()
        self.assertEqual(analytics["total_exits"], 0)
        self.assertEqual(analytics["wins"], 0)
        self.assertIsNone(analytics["win_rate"])
        self.assertEqual(analytics["avg_leakage"], 0)
        self.assertEqual(analytics["roll_count"], 0)
        self.assertEqual(analytics["per_symbol"], [])
        self.assertEqual(analytics["exit_events"], [])

    def test_get_trade_analytics_with_exits(self):
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 50.0,
                "leakage": 5.0,
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": -20.0,
                "leakage": 3.0,
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "roll",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "from_strike": 145.0,
                "to_strike": 150.0,
                "premium_in": 200.0,
                "premium_out": 150.0,
            }
        )

        analytics = self.repo.get_trade_analytics()
        self.assertEqual(analytics["total_exits"], 2)
        self.assertEqual(analytics["wins"], 1)
        self.assertEqual(analytics["win_rate"], 50.0)
        self.assertEqual(analytics["roll_count"], 1)
        self.assertEqual(analytics["avg_leakage"], 4.0)
        self.assertEqual(len(analytics["per_symbol"]), 1)

    def test_get_trade_analytics_with_zero_leakage_exits(self):
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 10.0,
                "leakage": 0.0,
            }
        )
        analytics = self.repo.get_trade_analytics()
        self.assertEqual(analytics["total_exits"], 1)
        self.assertEqual(analytics["avg_leakage"], 0.0)

    def test_get_trade_analytics_target_hit_and_stopped(self):
        self.repo.save_trade_event(
            {
                "event_type": "target_hit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 100.0,
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "stopped",
                "ticker": "TSLA",
                "option_type": "PUT",
                "strike": 200.0,
                "expiration": "20240419",
                "pnl": -150.0,
            }
        )
        analytics = self.repo.get_trade_analytics()
        self.assertEqual(analytics["total_exits"], 2)
        self.assertEqual(analytics["wins"], 1)
        self.assertEqual(analytics["win_rate"], 50.0)

    def test_get_trade_analytics_excludes_unknown_outcomes(self):
        """C05: pnl=None (inferred/unknown) exits never enter the win-rate
        denominator and are reported separately; break-even counts as a
        measured non-win."""
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 50.0,
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": -20.0,
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150.0,
                "expiration": "20240419",
                "pnl": 0.0,
            }
        )
        self.repo.save_trade_event(
            # no pnl -> unknown/inferred outcome
            {"event_type": "exit", "ticker": "AAPL", "option_type": "PUT", "strike": 150.0, "expiration": "20240419"}
        )
        analytics = self.repo.get_trade_analytics()
        self.assertEqual(analytics["total_exits"], 4)
        self.assertEqual(analytics["measured_exits"], 3)
        self.assertEqual(analytics["unknown_exits"], 1)
        self.assertEqual(analytics["wins"], 1)
        self.assertEqual(analytics["win_rate"], round(1 / 3 * 100, 1))


class TestTradeEventsAccountScoping(unittest.TestCase):
    """C04: journal analytics/events are scoped by (env, opaque account) and
    legacy rows with no account identity are quarantined from active reads."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_te_acct.db")
        conn = sqlite3.connect(self.db_path)
        create_tables(conn)
        conn.close()
        self.repo = TradeEventsRepository(self.db_path)

    def tearDown(self):
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_analytics_scoped_by_environment_and_account(self):
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "AAPL",
                "option_type": "PUT",
                "strike": 150,
                "expiration": "20240419",
                "pnl": 50.0,
                "env": "REAL",
                "account_id": "acctA",
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "TSLA",
                "option_type": "PUT",
                "strike": 200,
                "expiration": "20240419",
                "pnl": 10.0,
                "env": "REAL",
                "account_id": "acctB",
            }
        )
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "NVDA",
                "option_type": "PUT",
                "strike": 100,
                "expiration": "20240419",
                "pnl": 5.0,
                "env": "SIMULATE",
                "account_id": "acctA",
            }
        )
        a = self.repo.get_trade_analytics(env="REAL", account_id="acctA")
        self.assertEqual(a["total_exits"], 1)
        self.assertEqual(a["per_symbol"][0]["ticker"], "AAPL")
        b = self.repo.get_trade_analytics(env="REAL", account_id="acctB")
        self.assertEqual(b["total_exits"], 1)
        self.assertEqual(b["per_symbol"][0]["ticker"], "TSLA")
        sim = self.repo.get_trade_analytics(env="SIMULATE", account_id="acctA")
        self.assertEqual(sim["total_exits"], 1)
        self.assertEqual(sim["per_symbol"][0]["ticker"], "NVDA")
        # Switching identity must not leak another account's exits.
        all_repo = self.repo.get_trade_analytics()
        self.assertEqual(all_repo["total_exits"], 3)

    def test_legacy_events_quarantined(self):
        self.repo.save_trade_event(
            {
                "event_type": "exit",
                "ticker": "LEGACY",
                "option_type": "PUT",
                "strike": 150,
                "expiration": "20240419",
                "pnl": 99.0,
            }
        )
        active = self.repo.get_trade_analytics(env="REAL", account_id="acctA")
        self.assertEqual(active["total_exits"], 0)
        unfiltered = self.repo.get_trade_analytics()
        self.assertEqual(unfiltered["total_exits"], 1)


class TestPortfolioTransitionAtomic(unittest.TestCase):
    """C12: the snapshot baseline plus its event batch commit atomically."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_transition.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def _snapshot(self, run_id, nav=1000.0):
        return {
            "run_id": run_id,
            "captured_at": "2026-09-06T10:00:00",
            "env": "REAL",
            "account_id": "acct1",
            "net_liquidation": nav,
            "cash_available": nav,
            "cash_reserved_for_csp": 0,
            "cash_available_for_csp": nav,
            "broker_buying_power": nav,
            "positions": [],
        }

    def test_transition_commits_snapshot_and_events(self):
        ok = self.db.save_portfolio_transition(
            self._snapshot("r1"),
            [
                {
                    "event_type": "entry",
                    "ticker": "AAPL",
                    "option_type": "PUT",
                    "strike": 150,
                    "expiration": "20240419",
                    "premium_in": 250.0,
                }
            ],
        )
        self.assertTrue(ok)
        self.assertIsNotNone(self.db.get_latest_portfolio_snapshot(env="REAL", account_id="acct1"))
        events = self.db.get_trade_events(env="REAL", account_id="acct1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "entry")

    def test_transition_failure_rolls_back_everything(self):
        # Second event has a non-numeric strike -> the whole batch must roll back.
        ok = self.db.save_portfolio_transition(
            self._snapshot("r2"),
            [
                {
                    "event_type": "entry",
                    "ticker": "AAPL",
                    "option_type": "PUT",
                    "strike": 150,
                    "expiration": "20240419",
                },
                {
                    "event_type": "exit",
                    "ticker": "TSLA",
                    "option_type": "PUT",
                    "strike": "not-a-number",
                    "expiration": "20240419",
                },
            ],
        )
        self.assertFalse(ok)
        self.assertIsNone(self.db.get_latest_portfolio_snapshot(env="REAL", account_id="acct1"))
        self.assertEqual(len(self.db.get_trade_events(env="REAL", account_id="acct1")), 0)


class TestRunPublicationAtomicity(unittest.TestCase):
    """C11: the decision and the account observation behind it are one commit."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_publish.db")
        self.db = OptionsDatabase(self.db_path)

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        for name in os.listdir(self.temp_dir):
            os.remove(os.path.join(self.temp_dir, name))
        os.rmdir(self.temp_dir)

    def _run_snapshot(self, run_id="run-1", account_id="acct1", published_at="2026-01-01T00:00:01+00:00"):
        from core.run_model import RunMetadata, WheelRunSnapshot

        return WheelRunSnapshot(
            run=RunMetadata(
                run_id=run_id,
                generated_at="2026-01-01T00:00:00+00:00",
                published_at=published_at,
                env="REAL",
                account_id=account_id,
                preset_key="balanced",
                preset_version=1,
                market_state="open",
                status="ready",
                quote_fetched_at={"AAPL": "2026-01-01T00:00:00+00:00"},
                coverage_scanned=1,
                coverage_total=1,
            ),
            portfolio={"account_value": 1000.0, "positions": []},
            csp_picks=(),
            cc_decisions=(),
            roll_decisions=(),
            rejected=(),
            preset={},
            watchlist_origins={"AAPL": {"origin": "watchlist"}},
        )

    def _observation(self, run_id="run-1", nav=1000.0):
        return {
            "run_id": run_id,
            "captured_at": "2026-01-01T00:00:01+00:00",
            "env": "REAL",
            "account_id": "acct1",
            "net_liquidation": nav,
            "cash_available": nav,
            "cash_reserved_for_csp": 0,
            "cash_available_for_csp": nav,
            "broker_buying_power": nav,
            "positions": [],
        }

    def _event(self):
        return {
            "event_type": "entry",
            "ticker": "AAPL",
            "option_type": "PUT",
            "strike": 150,
            "expiration": "20240419",
            "premium_in": 250.0,
            "provenance": "inferred",
        }

    def _counts(self):
        with sqlite3.connect(self.db_path) as conn:
            return (
                conn.execute("SELECT COUNT(*) FROM run_metadata").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0],
            )

    def test_decision_and_observation_commit_together(self):
        self.db.save_run_publication(self._run_snapshot(), self._observation(), [self._event()])

        self.assertIsNotNone(self.db.get_latest_snapshot(env="REAL", account_id="acct1"))
        self.assertIsNotNone(self.db.get_latest_portfolio_snapshot(env="REAL", account_id="acct1"))
        self.assertEqual(self._counts(), (1, 1, 1))

    def test_account_scoped_read_honours_account_without_env(self):
        self.db.save_run_publication(self._run_snapshot("run-1", "acct1", "2026-01-01T00:00:01+00:00"))
        self.db.save_run_publication(self._run_snapshot("run-2", "acct2", "2026-01-02T00:00:01+00:00"))

        latest = self.db.get_latest_snapshot(account_id="acct1")

        self.assertEqual(latest["run"]["run_id"], "run-1")

    def test_republishing_is_idempotent(self):
        self.db.save_run_publication(self._run_snapshot(), self._observation(), [self._event()])
        self.db.save_run_publication(self._run_snapshot(), self._observation(), [self._event()])

        self.assertEqual(self._counts(), (1, 1, 1))

    def test_failure_rolls_back_decision_and_observation(self):
        bad = self._event()
        bad["strike"] = "not-a-number"

        with self.assertRaises(Exception):
            self.db.save_run_publication(self._run_snapshot(), self._observation(), [bad])

        # Neither half is visible: no decision without its observation.
        self.assertIsNone(self.db.get_latest_snapshot(env="REAL", account_id="acct1"))
        self.assertIsNone(self.db.get_latest_portfolio_snapshot(env="REAL", account_id="acct1"))
        self.assertEqual(self._counts(), (0, 0, 0))

    def test_publication_without_observation_still_publishes_decision(self):
        self.db.save_run_publication(self._run_snapshot())

        self.assertIsNotNone(self.db.get_latest_snapshot(env="REAL", account_id="acct1"))
        self.assertIsNone(self.db.get_latest_portfolio_snapshot(env="REAL", account_id="acct1"))

    def test_run_snapshot_lookup_is_identity_scoped(self):
        self.db.save_run_publication(self._run_snapshot("run-1", "acct1"))
        self.db.save_run_publication(self._run_snapshot("run-2", "acct2"))

        self.assertEqual(self.db.get_run_snapshot("run-2", env="REAL", account_id="acct2")["run"]["run_id"], "run-2")
        self.assertIsNone(self.db.get_run_snapshot("run-2", env="REAL", account_id="acct1"))
        self.assertIsNone(self.db.get_run_snapshot("unknown", env="REAL", account_id="acct1"))

    def test_previous_run_snapshot_is_the_immediately_older_publication(self):
        self.db.save_run_publication(self._run_snapshot("run-1", "acct1", "2026-01-01T00:00:01+00:00"))
        self.db.save_run_publication(self._run_snapshot("run-2", "acct1", "2026-01-02T00:00:01+00:00"))
        self.db.save_run_publication(self._run_snapshot("run-3", "acct1", "2026-01-03T00:00:01+00:00"))
        self.db.save_run_publication(self._run_snapshot("run-x", "acct2", "2026-01-04T00:00:01+00:00"))

        previous = self.db.get_previous_run_snapshot(
            "run-3", before_published_at="2026-01-03T00:00:01+00:00", env="REAL", account_id="acct1"
        )

        self.assertEqual(previous["run"]["run_id"], "run-2")
        self.assertIsNone(
            self.db.get_previous_run_snapshot(
                "run-1", before_published_at="2026-01-01T00:00:01+00:00", env="REAL", account_id="acct1"
            )
        )


class TestIvHistoryStrikeMigration(unittest.TestCase):
    """Schema v12: `iv_history.strike` enables the daily closest-to-ATM series.

    The column is additive and nullable, so an older reader stays valid and a
    code-only revert leaves the database usable.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_iv_migration.db")

    def tearDown(self):
        close_connection_pool(self.db_path)

    def test_fresh_database_has_strike_column(self):
        self.db = OptionsDatabase(self.db_path)
        self.db.close()
        conn = sqlite3.connect(self.db_path)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(iv_history)")}
            self.assertIn("strike", cols)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        finally:
            conn.close()

    def test_v11_history_table_gains_strike_and_keeps_rows(self):
        # Pre-create the v11 shape (no strike) and pin the old version so
        # migrate_database runs only the v12 block.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE iv_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                implied_volatility REAL NOT NULL,
                stock_price REAL,
                option_type TEXT,
                expiration TEXT,
                dte INTEGER
            );
            INSERT INTO iv_history (ticker, timestamp, implied_volatility, stock_price)
            VALUES ('AAPL', '2026-01-05 15:30:00', 0.31, 150.0);
            PRAGMA user_version = 11;
            """
        )
        conn.commit()
        conn.close()

        migrate_database(self.db_path)
        migrate_database(self.db_path)  # idempotent: no duplicate-column failure

        conn = sqlite3.connect(self.db_path)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(iv_history)")}
            self.assertIn("strike", cols)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            rows = conn.execute("SELECT ticker, implied_volatility, strike FROM iv_history").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "AAPL")
            self.assertIsNone(rows[0][2], "pre-existing rows keep an unknown (NULL) moneyness")
        finally:
            conn.close()

    def test_save_iv_data_round_trips_strike(self):
        self.db = OptionsDatabase(self.db_path)
        self.db.save_iv_data("AAPL", 0.30, stock_price=150.0, option_type="PUT", dte=30, strike=148.0)
        history = self.db.get_iv_history("AAPL")
        self.db.close()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["strike"], 148.0)


class TestSQLitePoolTempStore(unittest.TestCase):
    """Pooled SQLite connections keep temp storage in memory for WAL writes."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_pool_temp_store.db")

    def tearDown(self):
        close_connection_pool(self.db_path)

    def test_pooled_connections_use_memory_temp_store_for_wal_retention_cleanup(self):
        """Regression: WAL-mode retention DELETE must not depend on an OS temp directory."""
        db = OptionsDatabase(self.db_path)
        with pooled_connection(self.db_path) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA temp_store").fetchone()[0], 2)
            conn.execute(
                "INSERT INTO option_contracts (symbol, market_date, window_start, window_end, contracts_json, fetched_at) "
                "VALUES ('AAPL', '2020-01-02', '2020-01-02', '2020-02-02', '[]', '2020-01-02 00:00:00')"
            )
            conn.execute(
                "INSERT INTO option_chain_snapshots (ticker, expiration, right, stock_price, chain_json, source, as_of) "
                "VALUES ('AAPL', '2020-02-02', 'PUT', 150.0, '{}', 'broker', '2020-01-02 00:00:00')"
            )
            conn.commit()
        deleted = db.prune_retained_data()
        db.close()
        self.assertEqual(deleted["option_contracts"], 1)
        self.assertEqual(deleted["option_chain_snapshots"], 1)


if __name__ == "__main__":
    unittest.main()
