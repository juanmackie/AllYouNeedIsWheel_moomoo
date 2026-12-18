"""
Ticker formatting and normalization utilities for moomoo.
Extracted from the decomposed connection modules for maintainability.
"""

import logging
import re
import threading
import time

# Preserve the connection logger name without configuring handlers or log
# directories at import time; offline tools import ticker helpers directly.
logger = logging.getLogger("ayniwheel.connection")

_OPTION_CODE_RE = re.compile(r"^(?P<underlying>[A-Z0-9-]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d+)$")
_EXCHANGE_PREFIXES = frozenset({"US", "HK", "SZ", "SH", "SS", "SG", "JP", "UK", "DE", "FR", "IT", "CA", "AU", "NZ"})


class TickerCache:
    """
    Stock price cache with TTL.
    Thread-safe for concurrent access.
    """

    def __init__(self, price_ttl=120):
        self._stock_price_cache = {}
        self._stock_price_cache_lock = threading.Lock()
        self._stock_price_ttl = price_ttl

    def get_cached_price(self, symbol):
        with self._stock_price_cache_lock:
            if symbol in self._stock_price_cache:
                price, timestamp = self._stock_price_cache[symbol]
                if time.time() - timestamp < self._stock_price_ttl:
                    logger.debug(f"Using cached stock price for {symbol}: {price}")
                    return price
                del self._stock_price_cache[symbol]
        return None

    def cache_price(self, symbol, price):
        with self._stock_price_cache_lock:
            self._stock_price_cache[symbol] = (price, time.time())
            logger.debug(f"Cached stock price for {symbol}: {price}")

    def price_cache_size(self):
        with self._stock_price_cache_lock:
            return len(self._stock_price_cache)


def format_symbol(symbol):
    """Format symbol to moomoo format (e.g., US.AAPL, US.BRK.B).

    A known exchange prefix is kept. Class-share dots (``BRK.B``) are not an
    exchange prefix, so they still get the US prefix.
    """
    text = str(symbol or "")
    head = text.split(".", 1)[0].upper()
    if head in _EXCHANGE_PREFIXES:
        return text
    return f"US.{text.replace('-', '.')}"


def canonical_underlying(ticker):
    """
    Normalize a ticker to its canonical (bare) form for deduplication.
    Strips known exchange prefixes (US., HK., etc.) and returns the
    bare ticker used for grouping recommendations and display.

    Examples:
        'US.UBER' -> 'UBER'
        'UBER' -> 'UBER'
        'US.BRK.B' -> 'BRK-B'
        'HK.0700' -> '0700'

    This is a standalone implementation (no cross-package imports) so it
    can be safely used from core, api, or frontend JS equivalents.
    """
    if not ticker or not isinstance(ticker, str):
        return ticker or ""
    s = ticker
    if ":" in s:
        s = s.split(":", 1)[-1]
    if "." in s:
        parts = s.split(".", 1)
        known = _EXCHANGE_PREFIXES
        if len(parts) == 2 and parts[0] in known:
            s = parts[1]
    s = s.replace(".", "-")
    s = s.replace("/", "-").replace("$", "-")
    return s


def earnings_underlying_ticker(ticker):
    """
    Normalize any supported ticker-like input to the underlying stock symbol.

    This is stricter than canonical_underlying() because earnings lookups should
    never receive full option contract codes.
    """
    if not ticker or not isinstance(ticker, str):
        return ticker or ""

    raw = ticker.strip()
    if not raw:
        return ""

    s = canonical_underlying(raw).strip().upper()
    if not s:
        return ""

    match = _OPTION_CODE_RE.match(s)
    if match:
        return match.group("underlying")

    return s


def parse_moomoo_symbol(raw_symbol: str) -> str:
    """Strip the "US." prefix from a Moomoo symbol to get the canonical ticker.

    Args:
        raw_symbol: The raw symbol from Moomoo (e.g., 'US.AAPL' or 'AAPL')

    Returns:
        The canonical ticker symbol (e.g., 'AAPL')
    """
    if not raw_symbol:
        return ""
    return str(raw_symbol).replace("US.", "").strip()
