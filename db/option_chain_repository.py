import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone

from .sqlite_pool import pooled_connection

logger = logging.getLogger("db.option_chain")


class OptionChainRepository:
    """Persistent option chain snapshots for after-hours / broker-unavailable fallback."""

    def __init__(self, db_path):
        self.db_path = db_path

    def save_contracts(self, symbol, market_date, start, end, contracts):
        """Persist a successfully discovered range, including an empty directory."""
        with pooled_connection(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO option_contracts "
                "(symbol, market_date, window_start, window_end, contracts_json, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (symbol, market_date, start, end, json.dumps(contracts), datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()

    def get_contracts(self, symbol, market_date, start, end):
        """Read only ranges covering the request on this exact US market date."""
        with pooled_connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT window_start, window_end, contracts_json FROM option_contracts "
                "WHERE symbol = ? AND market_date = ? AND window_start <= ? AND window_end >= ? "
                "ORDER BY window_start, window_end",
                (symbol, market_date, end, start),
            ).fetchall()
        through = start
        contracts = {}
        for window_start, window_end, payload in rows:
            if window_start > through:
                break
            if window_end < through:
                continue
            for contract in json.loads(payload):
                if start <= contract["expiration"] <= end:
                    contracts[contract["code"]] = contract
            through = (date.fromisoformat(window_end) + timedelta(days=1)).isoformat()
            if through > end:
                return list(contracts.values())
        return None

    def save_snapshot(self, ticker, expiration, right, stock_price, chain_dict, source="broker", as_of=None):
        """Persist or update an option chain snapshot, keyed by (ticker, expiration, right)."""
        if as_of is None:
            as_of = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        with pooled_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO option_chain_snapshots
                    (ticker, expiration, right, stock_price, chain_json, source, as_of)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticker,
                    expiration,
                    right,
                    float(stock_price) if stock_price else None,
                    json.dumps(chain_dict, default=str),
                    source,
                    as_of,
                ),
            )
            conn.commit()
            logger.debug("Saved option chain snapshot for %s %s %s (source=%s)", ticker, expiration, right, source)

    def get_latest_for_ticker(self, ticker, right, max_age_hours=168):
        """Get the latest snapshot for a ticker and option type.

        Args:
            ticker: Underlying symbol
            right: 'C' or 'P'
            max_age_hours: Maximum age in hours (default 168 = 7 days)
        """
        with pooled_connection(self.db_path, row_factory=sqlite3.Row) as conn:
            row = conn.execute(
                """
                SELECT * FROM option_chain_snapshots
                WHERE ticker = ? AND right = ?
                  AND datetime(as_of) >= datetime('now', ?)
                ORDER BY as_of DESC
                LIMIT 1
                """,
                (ticker, right, f"-{max_age_hours} hours"),
            ).fetchone()
            return self._row_to_dict(row) if row else None

    @staticmethod
    def _row_to_dict(row):
        if row is None:
            return None
        d = dict(row)
        if "chain_json" in d and isinstance(d["chain_json"], str):
            try:
                d["chain_data"] = json.loads(d["chain_json"])
            except (json.JSONDecodeError, TypeError):
                d["chain_data"] = None
        return d
