"""Quote-cache and pending-request coordination for MoomooConnection.

Owns the option-chain / expiration TTL caches and the single-flight
pending-request map, so the connection class only does broker I/O.
Thread-safety policy lives here (F-S1 decomposition).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta

from core.utils import is_market_open, market_now

logger = logging.getLogger("core.quote_cache")


def contract_windows(start, end):
    """Split an inclusive expiry window into SDK-compatible 30-day ranges."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if last < first:
        raise ValueError("Contract window end precedes start")
    while first <= last:
        stop = min(first + timedelta(days=29), last)
        yield first.isoformat(), stop.isoformat()
        first = stop + timedelta(days=1)


class OptionChainCache:
    """TTL caches for option chains and expiration lists.

    Freshness rule: while the US market is open entries expire after their
    TTL; outside market hours cached data is reused (broker is closed, so a
    re-fetch cannot produce newer quotes) unless ``broker_cache_after_hours``
    is disabled.
    """

    def __init__(self, chain_ttl: int = 180, expiration_ttl: int = 300, broker_cache_after_hours: bool = True):
        self._chain_cache: dict = {}
        self._expiration_cache: dict = {}
        self._contract_directory: dict = {}
        self._lock = threading.Lock()
        self._chain_ttl = int(chain_ttl)
        self._expiration_ttl = int(expiration_ttl)
        self.broker_cache_after_hours = bool(broker_cache_after_hours)

    def get_contracts(self, symbol, start, end):
        """Return covered directory rows for today, including an empty success."""
        market_date = market_now().date().isoformat()
        with self._lock:
            entries = self._contract_directory.get((symbol, market_date), [])
            through = date.fromisoformat(start)
            last = date.fromisoformat(end)
            rows = {}
            for window_start, window_end, contracts in sorted(entries, key=lambda entry: entry[:2]):
                if date.fromisoformat(window_start) > through:
                    break
                if date.fromisoformat(window_end) < through:
                    continue
                for contract in contracts:
                    if start <= contract["expiration"] <= end:
                        rows[contract["code"]] = dict(contract)
                through = date.fromisoformat(window_end) + timedelta(days=1)
                if through > last:
                    return list(rows.values())
        return None

    def cache_contracts(self, symbol, start, end, contracts):
        market_date = market_now().date().isoformat()
        with self._lock:
            self._contract_directory = {
                key: value for key, value in self._contract_directory.items() if key[1] == market_date
            }
            entries = self._contract_directory.setdefault((symbol, market_date), [])
            entries[:] = [entry for entry in entries if entry[:2] != (start, end)]
            entries.append((start, end, [dict(row) for row in contracts]))

    def get_option_chain(self, symbol, expiration, right):
        cache_key = f"{symbol}_{expiration}_{right}"
        with self._lock:
            if cache_key in self._chain_cache:
                cached_data, timestamp = self._chain_cache[cache_key]
                if self._from_an_earlier_market_date(timestamp):
                    del self._chain_cache[cache_key]
                    return None
                cache_age = time.time() - timestamp
                if is_market_open():
                    if cache_age < self._chain_ttl:
                        logger.debug(f"Using cached option chain for {cache_key}")
                        return cached_data
                elif self.broker_cache_after_hours:
                    logger.debug(f"Using cached option chain for {cache_key} (after-hours, age={cache_age:.0f}s)")
                    return cached_data
                del self._chain_cache[cache_key]
        return None

    @staticmethod
    def _from_an_earlier_market_date(timestamp):
        """True when a cache entry was captured on a previous US market date.

        After-hours reuse is meant for one closed session; a container that
        runs for days must not serve Friday's chain on Monday pre-market.
        """
        now = market_now()
        return datetime.fromtimestamp(timestamp, tz=now.tzinfo).date() != now.date()

    def cache_option_chain(self, symbol, expiration, right, data):
        cache_key = f"{symbol}_{expiration}_{right}"
        with self._lock:
            self._chain_cache[cache_key] = (data, time.time())
            logger.debug(f"Cached option chain for {cache_key}")

    def get_option_expirations(self, symbol):
        with self._lock:
            if symbol in self._expiration_cache:
                cached_data, timestamp = self._expiration_cache[symbol]
                if self._from_an_earlier_market_date(timestamp):
                    del self._expiration_cache[symbol]
                    return None
                cache_age = time.time() - timestamp
                if is_market_open():
                    if cache_age < self._expiration_ttl:
                        return cached_data
                    del self._expiration_cache[symbol]
                elif self.broker_cache_after_hours:
                    return cached_data
        return None

    def cache_option_expirations(self, symbol, data):
        with self._lock:
            self._expiration_cache[symbol] = (data, time.time())


class PendingRequestCoordinator:
    """Single-flight coordination: identical concurrent requests share one
    broker call. Results are remembered briefly so late waiters still see them."""

    def __init__(self, result_ttl_seconds: float = 1.0):
        self._requests: dict = {}
        self._lock = threading.Lock()
        self._result_ttl_seconds = float(result_ttl_seconds)

    def get_or_create(self, request_key):
        with self._lock:
            if request_key in self._requests:
                return self._requests[request_key], False
            entry = {
                "event": threading.Event(),
                "result": None,
                "completed_at": None,
            }
            self._requests[request_key] = entry
            return entry, True

    def cleanup(self, request_key):
        with self._lock:
            entry = self._requests.get(request_key)
            if not entry:
                return
            if not entry.get("event") or not entry["event"].is_set():
                return
            self._requests.pop(request_key, None)

    def complete(self, request_key, result):
        with self._lock:
            entry = self._requests.get(request_key)
            if entry is not None:
                entry["result"] = result
                entry["completed_at"] = time.time()
                entry["event"].set()
                timer = threading.Timer(
                    self._result_ttl_seconds,
                    self.cleanup,
                    args=(request_key,),
                )
                timer.daemon = True
                timer.start()

    def wait_for(self, request_key, timeout=90):
        entry, is_new = self.get_or_create(request_key)
        if not is_new:
            logger.debug(f"Waiting for pending request: {request_key}")
            entry["event"].wait(timeout=timeout)
            with self._lock:
                current = self._requests.get(request_key)
                if current is not None:
                    return current.get("result")
            logger.warning(f"Timeout waiting for pending request: {request_key}")
            return None
        return None
