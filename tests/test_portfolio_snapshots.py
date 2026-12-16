"""Tests for core/portfolio_snapshot.py + db/portfolio_snapshots_repository.py.

Covers: pure snapshot building from a portfolio context, repository
save/latest/history round-trip, idempotency per run_id, and migration to
schema version 7.
"""

import os
import sqlite3
import tempfile
import unittest

from core.portfolio_snapshot import build_portfolio_snapshot
from db.database import OptionsDatabase
from db.portfolio_snapshots_repository import PortfolioSnapshotsRepository
from db.sqlite_pool import close_connection_pool


def _context():
    return {
        "account_value": 25_000.0,
        "available_cash": 10_000.0,
        "cash_reserved_for_csp": 6_000.0,
        "cash_available_for_csp": 4_000.0,
        "broker_buying_power": 12_000.0,
        "positions": {
            "US.AAPL": {"symbol": "US.AAPL", "security_type": "STK", "position": 100, "avg_cost": 210.5},
            # Duplicated under both raw and canonical key (context behavior)
            "AAPL": {"symbol": "AAPL", "security_type": "STK", "position": 100, "avg_cost": 210.5},
            "US.TSLA260904P00300000": {
                "symbol": "US.TSLA260904P00300000",
                "security_type": "OPT",
                "position": -1,
                "option_type": "PUT",
                "strike": 300,
                "expiration": "20260904",
                "market_price": 2.4,
            },
            # Long options and unknown types are excluded
            "US.SPY260904C00600000": {
                "symbol": "US.SPY260904C00600000",
                "security_type": "OPT",
                "position": 1,
                "option_type": "CALL",
                "strike": 600,
                "expiration": "20260904",
            },
            "US.BAD": {"symbol": "US.BAD", "security_type": "BOND", "position": 5},
        },
    }


class TestBuildPortfolioSnapshot(unittest.TestCase):
    def test_builds_deduped_sorted_positions(self):
        snap = build_portfolio_snapshot(_context(), run_id="r1", env="REAL", opaque_account="abc123", captured_at="t1")
        self.assertEqual(snap["run_id"], "r1")
        self.assertEqual(snap["net_liquidation"], 25_000.0)
        self.assertEqual(snap["cash_available"], 10_000.0)
        self.assertEqual(snap["cash_reserved_for_csp"], 6_000.0)
        self.assertEqual(snap["cash_available_for_csp"], 4_000.0)
        self.assertEqual(snap["broker_buying_power"], 12_000.0)

        symbols = [p["symbol"] for p in snap["positions"]]
        # parse_moomoo_symbol strips only the "US." prefix; OCC option keys
        # stay intact. Deduped (raw + canonical AAPL) and sorted.
        self.assertEqual(symbols, ["AAPL", "SPY260904C00600000", "TSLA260904P00300000"])

        tsla = snap["positions"][2]
        self.assertEqual(tsla["qty"], -1)
        self.assertEqual(tsla["contract_key"], "TSLA260904P00300000 20260904 P300")

    def test_market_value_from_broker_portfolio_is_kept(self):
        # MoomooConnection.get_portfolio stores the broker's market_val as "market_value".
        ctx = {"positions": {"US.AAPL": {"security_type": "STK", "position": 100, "market_value": 21_050.0}}}
        snap = build_portfolio_snapshot(ctx, "r", "REAL", "abc", "t")
        self.assertEqual(snap["positions"][0]["market_val"], 21_050.0)

    def test_missing_broker_marks_stay_unknown_and_real_zeros_stay_zero(self):
        ctx = {
            "positions": {
                "US.AAPL": {"security_type": "STK", "position": 100},
                "US.MSFT": {
                    "security_type": "STK",
                    "position": 5,
                    "avg_cost": 0,
                    "cost_price": 0,
                    "market_price": 0,
                    "market_val": 0,
                },
            }
        }
        snap = build_portfolio_snapshot(ctx, "r", "REAL", "abc", "t")
        by_symbol = {p["symbol"]: p for p in snap["positions"]}
        for field in ("market_price", "avg_cost", "cost_price", "market_val"):
            self.assertIsNone(by_symbol["AAPL"][field], field)
            self.assertEqual(by_symbol["MSFT"][field], 0.0, field)

    def test_dotted_class_share_option_keeps_its_underlying(self):
        ctx = {
            "positions": {
                "US.BRK.B260102C00100000": {
                    "security_type": "OPT",
                    "position": -1,
                    "option_type": "CALL",
                    "strike": 100,
                    "expiration": "20260102",
                }
            }
        }
        snap = build_portfolio_snapshot(ctx, "r", "REAL", "abc", "t")
        pos = snap["positions"][0]
        self.assertEqual(pos["symbol"], "BRK.B260102C00100000")
        self.assertEqual(pos["underlying"], "BRK.B")

    def test_none_and_empty_contexts(self):
        snap = build_portfolio_snapshot(None, "r", "SIMULATE", "", "t")
        self.assertEqual(snap["net_liquidation"], 0.0)
        self.assertEqual(snap["positions"], [])
        snap = build_portfolio_snapshot({}, "r", "SIMULATE", "", "t")
        self.assertEqual(snap["positions"], [])


class TestPortfolioSnapshotsRepository(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_snapshots.db")
        self.db = OptionsDatabase(self.db_path)
        self.repo = PortfolioSnapshotsRepository(self.db_path)

    def tearDown(self):
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
        close_connection_pool(self.db_path)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        os.rmdir(self.temp_dir)

    def _snap(self, run_id, captured_at, nav=1000.0):
        return {
            "run_id": run_id,
            "captured_at": captured_at,
            "env": "SIMULATE",
            "account_id": "hash1",
            "net_liquidation": nav,
            "cash_available": nav * 0.4,
            "cash_reserved_for_csp": nav * 0.6,
            "cash_available_for_csp": nav * 0.4,
            "broker_buying_power": nav,
            "positions": [{"symbol": "AAPL", "security_type": "STK", "qty": 10}],
        }

    def test_save_latest_history_roundtrip(self):
        self.assertTrue(self.repo.save_portfolio_snapshot(self._snap("r1", "2026-08-20T15:00:00")))
        self.assertTrue(self.repo.save_portfolio_snapshot(self._snap("r2", "2026-08-21T15:00:00", nav=1100.0)))

        latest = self.repo.get_latest_portfolio_snapshot()
        self.assertEqual(latest["run_id"], "r2")
        self.assertEqual(latest["net_liquidation"], 1100.0)
        self.assertEqual(latest["positions"][0]["symbol"], "AAPL")

        history = self.repo.get_portfolio_history()
        self.assertEqual([s["run_id"] for s in history], ["r1", "r2"])  # oldest first

    def test_idempotent_per_run_id(self):
        self.repo.save_portfolio_snapshot(self._snap("r1", "2026-08-20T15:00:00"))
        self.repo.save_portfolio_snapshot(self._snap("r1", "2026-08-20T16:00:00", nav=9999.0))
        history = self.repo.get_portfolio_history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["net_liquidation"], 1000.0)  # first write wins

    def test_duplicate_run_id_reports_no_write(self):
        self.assertTrue(self.repo.save_portfolio_snapshot(self._snap("r1", "2026-08-20T15:00:00")))
        self.assertFalse(self.repo.save_portfolio_snapshot(self._snap("r1", "2026-08-20T16:00:00", nav=9999.0)))

    def test_limit_clamps(self):
        for i in range(5):
            self.repo.save_portfolio_snapshot(self._snap(f"r{i}", f"2026-08-2{i}T15:00:00"))
        self.assertEqual(len(self.repo.get_portfolio_history(limit=3)), 3)
        self.assertEqual(self.repo.get_portfolio_history(limit=0), [])

    def test_database_facade_forwards_unbounded(self):
        """/api/portfolio/history reads pace through the OptionsDatabase facade
        with ``unbounded=True``; the facade must forward it or the route 500s."""
        for i in range(5):
            self.repo.save_portfolio_snapshot(self._snap(f"r{i}", f"2026-08-2{i}T15:00:00"))
        self.assertEqual(len(self.db.get_portfolio_history(limit=2)), 2)
        full = self.db.get_portfolio_history(unbounded=True)
        self.assertEqual([s["run_id"] for s in full], ["r0", "r1", "r2", "r3", "r4"])

    def test_unbounded_ignores_limit(self):
        """C07: growth-pace baseline must be computed from the full history,
        never truncated by the chart limit."""
        for i in range(5):
            self.repo.save_portfolio_snapshot(self._snap(f"r{i}", f"2026-08-2{i}T15:00:00"))
        self.assertEqual(len(self.repo.get_portfolio_history(limit=2)), 2)
        full = self.repo.get_portfolio_history(unbounded=True)
        self.assertEqual(len(full), 5)
        self.assertEqual(full[0]["run_id"], "r0")  # true oldest baseline
        self.assertEqual(full[-1]["run_id"], "r4")

    def test_get_portfolio_history_scoped_by_identity(self):
        """C04: history/latest read only the requested (env, account) book,
        never another account's snapshots."""
        base = self._snap("r1", "2026-08-20T15:00:00", nav=1000.0)
        other = self._snap("r2", "2026-08-20T15:00:00", nav=2000.0)
        other["env"] = "REAL"
        other["account_id"] = "hashB"
        self.assertTrue(self.repo.save_portfolio_snapshot(base))
        self.assertTrue(self.repo.save_portfolio_snapshot(other))

        h = self.repo.get_portfolio_history(env="SIMULATE", account_id="hash1")
        self.assertEqual([s["net_liquidation"] for s in h], [1000.0])
        h_other = self.repo.get_portfolio_history(env="REAL", account_id="hashB")
        self.assertEqual([s["net_liquidation"] for s in h_other], [2000.0])
        latest = self.repo.get_latest_portfolio_snapshot(env="SIMULATE", account_id="hash1")
        self.assertEqual(latest["net_liquidation"], 1000.0)

    def test_migration_sets_user_version_7(self):
        conn = sqlite3.connect(self.db_path)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        self.assertGreaterEqual(version, 7)


if __name__ == "__main__":
    unittest.main()
