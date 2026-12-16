"""Focused tests for db/fills_repository.py — schema v10, idempotent
account-scoped ingestion of broker fills/fees/cash flows, and the
OptionsDatabase facade passthroughs.
"""

import os
import sqlite3
import tempfile
import unittest

from db.database import OptionsDatabase
from db.fills_repository import CashFlowRepository, FillsRepository
from db.schema import SCHEMA_VERSION, migrate_database
from db.sqlite_pool import close_connection_pool


def _fill_row(fill_id="D1", env="REAL", account_id="abc123def456", **overrides):
    row = {
        "fill_id": fill_id,
        "order_id": "O1",
        "captured_at": "2026-08-01 14:30:00",
        "ingested_at": "2026-08-01 15:00:00",
        "env": env,
        "account_id": account_id,
        "ticker": "AAPL",
        "security_type": "OPT",
        "contract_key": "AAPL 20260918 P150.0",
        "option_type": "PUT",
        "strike": 150.0,
        "expiration": "20260918",
        "side": "SELL",
        "qty": 1,
        "price": 1.5,
        "fees": None,
        "raw_json": {"deal_id": fill_id},
    }
    row.update(overrides)
    return row


class TestFillsRepository(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_fills.db")
        self.db = OptionsDatabase(self.db_path)
        self.repo = FillsRepository(self.db_path)

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def test_schema_v10_tables_exist(self):
        conn = sqlite3.connect(self.db_path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("option_fills", tables)
            self.assertIn("account_cash_flows", tables)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, SCHEMA_VERSION)
        finally:
            conn.close()

    def test_migration_from_v9_is_idempotent_and_additive(self):
        # Build a genuine v9 shape: remove every object added by v10-v13, then
        # migrate forward twice. A version stamp alone would re-test nothing.
        self.db.close()
        close_connection_pool(self.db_path)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DROP TABLE IF EXISTS option_fills")
            conn.execute("DROP TABLE IF EXISTS account_cash_flows")
            conn.execute("DROP TABLE IF EXISTS option_contracts")
            conn.execute("ALTER TABLE earnings_calendar DROP COLUMN ex_dividend_date")
            conn.execute("ALTER TABLE iv_history DROP COLUMN strike")
            conn.execute(
                "INSERT INTO earnings_calendar (ticker, earnings_date, last_updated, fetch_status) "
                "VALUES ('AAPL', '2026-08-01', '2026-07-01 00:00:00', 'success')"
            )
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
        finally:
            conn.close()

        migrate_database(self.db_path)
        migrate_database(self.db_path)  # idempotent second pass

        conn = sqlite3.connect(self.db_path)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, SCHEMA_VERSION)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("option_fills", tables)
            self.assertIn("account_cash_flows", tables)
            self.assertIn("option_contracts", tables)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(option_fills)")}
            self.assertIn("fill_id", cols)
            self.assertIn("fees", cols)
            # v11/v12: event and IV columns are added to existing tables.
            earnings_cols = {row[1] for row in conn.execute("PRAGMA table_info(earnings_calendar)")}
            self.assertIn("ex_dividend_date", earnings_cols)
            iv_cols = {row[1] for row in conn.execute("PRAGMA table_info(iv_history)")}
            self.assertIn("strike", iv_cols)
            # Existing rows survive the migration.
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM earnings_calendar WHERE ticker = 'AAPL'").fetchone()[0], 1
            )
        finally:
            conn.close()

    def test_save_fills_is_idempotent_per_broker_deal_id(self):
        first = self.repo.save_fills([_fill_row("D1"), _fill_row("D2")])
        self.assertEqual(first, 2)
        # Re-ingesting identical rows (e.g. next refresh) adds nothing.
        again = self.repo.save_fills([_fill_row("D1"), _fill_row("D2")])
        self.assertEqual(again, 0)
        rows = self.repo.get_fills(env="REAL", account_id="abc123def456")
        self.assertEqual(len(rows), 2)

    def test_fill_without_fill_id_is_rejected(self):
        inserted = self.repo.save_fills([_fill_row("D1"), _fill_row("")])
        self.assertEqual(inserted, 1)

    def test_identity_scoping(self):
        self.repo.save_fills(
            [_fill_row("D1", env="REAL", account_id="acctA"), _fill_row("D2", env="REAL", account_id="acctB")]
        )
        rows_a = self.repo.get_fills(env="REAL", account_id="acctA")
        self.assertEqual([r["fill_id"] for r in rows_a], ["D1"])
        rows_b = self.repo.get_fills(env="REAL", account_id="acctB")
        self.assertEqual([r["fill_id"] for r in rows_b], ["D2"])

    def test_same_broker_deal_id_in_two_accounts_persists_per_identity(self):
        inserted = self.repo.save_fills([_fill_row("D1", account_id="acctA"), _fill_row("D1", account_id="acctB")])
        self.assertEqual(inserted, 2)
        # Re-ingesting one account's deal stays idempotent.
        self.assertEqual(self.repo.save_fills([_fill_row("D1", account_id="acctA")]), 0)
        self.assertEqual(len(self.repo.get_fills(env="REAL", account_id="acctA")), 1)
        self.assertEqual(len(self.repo.get_fills(env="REAL", account_id="acctB")), 1)

    def test_fee_update_is_scoped_to_one_account(self):
        self.repo.save_fills([_fill_row("D1", account_id="acctA"), _fill_row("D1", account_id="acctB")])

        updated = self.repo.update_fill_fees({"D1": 2.0}, env="REAL", account_id="acctA")

        self.assertEqual(updated, 1)
        self.assertAlmostEqual(self.repo.get_fills(env="REAL", account_id="acctA")[0]["fees"], 2.0)
        self.assertIsNone(self.repo.get_fills(env="REAL", account_id="acctB")[0]["fees"])

    def test_fees_start_null_and_update_only_once(self):
        self.repo.save_fills([_fill_row("D1", order_id="O1")])
        rows = self.repo.get_fills(env="REAL", account_id="abc123def456", order_id="O1")
        self.assertIsNone(rows[0]["fees"])

        self.assertEqual(self.repo.get_order_ids_missing_fees(env="REAL", account_id="abc123def456"), ["O1"])
        updated = self.repo.update_fill_fees({"D1": 1.5})
        self.assertEqual(updated, 1)
        rows = self.repo.get_fills(env="REAL", account_id="abc123def456", order_id="O1")
        self.assertAlmostEqual(rows[0]["fees"], 1.5)

        # An already-allocated fee is never overwritten by a later backfill.
        updated_again = self.repo.update_fill_fees({"D1": 99.0})
        self.assertEqual(updated_again, 0)

    def test_raw_json_round_trips(self):
        raw = {"deal_id": "D1", "counter_broker_id": "XX"}
        self.repo.save_fills([_fill_row("D1", raw_json=raw)])
        rows = self.repo.get_fills(env="REAL", account_id="abc123def456")
        self.assertEqual(rows[0]["raw_json"], raw)

    def test_facade_passthroughs(self):
        self.assertEqual(self.db.save_fills([_fill_row("D9")]), 1)
        self.assertIsNotNone(self.db.get_latest_fill_captured_at(env="REAL", account_id="abc123def456"))
        self.assertEqual(self.db.get_fills(env="REAL", account_id="abc123def456")[0]["ticker"], "AAPL")
        self.assertEqual(self.db.update_fill_fees({"D9": 2.0}), 1)


class TestCashFlowRepository(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_cashflow.db")
        self.db = OptionsDatabase(self.db_path)
        self.repo = CashFlowRepository(self.db_path)

    def tearDown(self):
        self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def _flow(self, cashflow_id="CF1", account_id="acctA", **overrides):
        row = {
            "cashflow_id": cashflow_id,
            "clearing_date": "2026-08-01",
            "settlement_date": "2026-08-01",
            "currency": "USD",
            "direction": "IN",
            "flow_type": "Deposit",
            "amount": 1000.0,
            "remark": "",
            "env": "REAL",
            "account_id": account_id,
            "raw_json": {"cashflow_id": cashflow_id},
        }
        row.update(overrides)
        return row

    def test_idempotent_ingest_and_identity_scoping(self):
        self.assertEqual(self.repo.save_cash_flows([self._flow("CF1"), self._flow("CF2", account_id="acctB")]), 2)
        self.assertEqual(self.repo.save_cash_flows([self._flow("CF1")]), 0)

        flows_a = self.repo.get_cash_flows(env="REAL", account_id="acctA")
        self.assertEqual(len(flows_a), 1)
        self.assertEqual(flows_a[0]["flow_type"], "Deposit")
        flows_b = self.repo.get_cash_flows(env="REAL", account_id="acctB")
        self.assertEqual(len(flows_b), 1)

        self.assertEqual(self.db.get_cash_flows(env="REAL", account_id="acctA")[0]["amount"], 1000.0)

    def test_same_cashflow_id_in_two_accounts_persists_per_identity(self):
        inserted = self.repo.save_cash_flows(
            [self._flow("CF1", account_id="acctA"), self._flow("CF1", account_id="acctB")]
        )
        self.assertEqual(inserted, 2)
        self.assertEqual(self.repo.save_cash_flows([self._flow("CF1", account_id="acctA")]), 0)
        self.assertEqual(len(self.repo.get_cash_flows(env="REAL", account_id="acctA")), 1)
        self.assertEqual(len(self.repo.get_cash_flows(env="REAL", account_id="acctB")), 1)


class TestFillsIdentityMigration(unittest.TestCase):
    """Schema v14: broker deal/cash-flow ids are unique per account, not globally."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_v14.db")

    def tearDown(self):
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def _seed_v13_shape(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript("""
                CREATE TABLE option_fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fill_id TEXT NOT NULL UNIQUE,
                    env TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    ticker TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    ingested_at TEXT NOT NULL,
                    fees REAL,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX idx_option_fills_account_time ON option_fills(env, account_id, captured_at);
                INSERT INTO option_fills (fill_id, env, account_id, ticker, captured_at, ingested_at, fees, created_at)
                VALUES ('D1', 'REAL', 'acctA', 'AAPL', '2026-08-01 14:30:00', '2026-08-01 15:00:00', 1.25, '2026-08-01 15:00:00');
                CREATE TABLE account_cash_flows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cashflow_id TEXT NOT NULL UNIQUE,
                    clearing_date TEXT NOT NULL,
                    env TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    amount REAL NOT NULL DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                INSERT INTO account_cash_flows (cashflow_id, clearing_date, env, account_id, amount, created_at)
                VALUES ('CF1', '2026-08-01', 'REAL', 'acctA', 1000.0, '2026-08-01 15:00:00');
                PRAGMA user_version = 13;
            """)
            conn.commit()
        finally:
            conn.close()

    def test_v13_shape_migrates_to_composite_identity_uniqueness(self):
        self._seed_v13_shape()
        migrate_database(self.db_path)
        migrate_database(self.db_path)  # idempotent: already at v14

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            # Rows keep their ids, values, and timestamps.
            self.assertEqual(
                conn.execute(
                    "SELECT id, fill_id, env, account_id, ticker, fees, created_at FROM option_fills"
                ).fetchone(),
                (1, "D1", "REAL", "acctA", "AAPL", 1.25, "2026-08-01 15:00:00"),
            )
            self.assertEqual(
                conn.execute("SELECT id, cashflow_id, env, account_id, amount FROM account_cash_flows").fetchone(),
                (1, "CF1", "REAL", "acctA", 1000.0),
            )
            unique_columns = {
                tuple(row[2] for row in conn.execute(f"PRAGMA index_info({index[1]})").fetchall())
                for index in conn.execute("PRAGMA index_list(option_fills)").fetchall()
                if index[2]
            }
            self.assertIn(("env", "account_id", "fill_id"), unique_columns)
            # The same deal id in another account is a different evidence row...
            conn.execute(
                "INSERT INTO option_fills (fill_id, env, account_id, ticker, captured_at, ingested_at) "
                "VALUES ('D1', 'REAL', 'acctB', 'AAPL', '2026-08-01 14:30:00', '2026-08-01 15:00:00')"
            )
            # ...while re-ingesting one account's deal stays a no-op...
            conn.execute(
                "INSERT OR IGNORE INTO option_fills (fill_id, env, account_id, ticker, captured_at, ingested_at) "
                "VALUES ('D1', 'REAL', 'acctA', 'AAPL', '2026-08-01 14:30:00', '2026-08-01 15:00:00')"
            )
            # ...and the AUTOINCREMENT sequence follows the rebuilt table.
            conn.execute(
                "INSERT INTO option_fills (fill_id, env, account_id, ticker, captured_at, ingested_at) "
                "VALUES ('D3', 'REAL', 'acctA', 'MSFT', '2026-08-02 14:30:00', '2026-08-02 15:00:00')"
            )
            ids = dict(conn.execute("SELECT fill_id, id FROM option_fills WHERE account_id = 'acctA'").fetchall())
            self.assertEqual(ids["D1"], 1)
            # A new row keeps counting past the preserved ids (an ignored
            # duplicate may consume one AUTOINCREMENT value, never a collision).
            self.assertGreater(ids["D3"], 2)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM option_fills WHERE fill_id = 'D1' AND account_id = 'acctA'"
                ).fetchone()[0],
                1,
            )
            # Cash flows get the same composite identity key.
            conn.execute(
                "INSERT INTO account_cash_flows (cashflow_id, clearing_date, env, account_id, amount) "
                "VALUES ('CF1', '2026-08-01', 'REAL', 'acctB', 500.0)"
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM account_cash_flows WHERE cashflow_id = 'CF1'").fetchone()[0], 2
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
