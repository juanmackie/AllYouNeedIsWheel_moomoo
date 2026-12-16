"""On-demand research scan for the three r/optionstrading strategies.

Read-only use of Moomoo: prices and security types come from one market
snapshot each, contract directories from the existing read-through cache, and
option quotes from bounded 400-code snapshot batches. The scan is explicit
(``POST /api/strategies/scan``) so a wheel refresh never pays its broker cost.

Coverage is bounded on purpose: at most five symbols per lane, nearest strikes
only, and one expiry per lane. Symbols outside the bound or without the
evidence a lane needs are returned with a named skip reason, never dropped
silently. A same-day (0-DTE) expiry is tradable pre-open and during the
session and expired once that session has closed, so post-close scans exclude
it from the condor and momentum lanes. Nothing here is a copyable wheel
ticket; the scan is query-only to the broker and shares the existing
contract-directory cache.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from api.services.options_data import get_contract_directory
from core.scoring_factors import quote_is_stale
from core.strategy_lab import (
    CONDOR,
    LANE_WINDOWS,
    LOTTO,
    LOTTO_MAX_DTE,
    LOTTO_MAX_RANGE_POSITION,
    LOTTO_MIN_DRAWDOWN_PCT,
    MOMENTUM,
    MOMENTUM_MIN_MOVE_PCT,
    STRATEGY_ORDER,
    evaluate_condor,
    evaluate_lotto,
    evaluate_momentum,
    is_stretched,
    rank_lane,
    select_expiry,
    stretch_metrics,
)
from core.utils import is_market_open, market_now, safe_float

logger = logging.getLogger("api.services.strategy_lab")

LANE_LIMIT = 3
MAX_SYMBOLS_PER_LANE = 5
MAX_STRIKES_PER_RIGHT = 60
CONDOR_STRIKE_WINDOW = 0.12
MOMENTUM_STRIKE_WINDOW = 0.08
LOTTO_STRIKE_RANGE = (1.01, 1.40)


def _skip(ticker, reason_code, reason, **extra):
    return {"status": "skipped", "ticker": ticker, "reason_code": reason_code, "reason": reason, **extra}


def _record(skips, key, ticker, reason):
    """Keep one named reason per (lane, ticker); the first failure is the cause."""
    bucket = skips[key].setdefault(ticker, [])
    if not bucket:
        bucket.append(reason)


# Skip reasons that measured the symbol and rejected it for the lane. Data
# gaps (pricing, staleness, 52-week evidence) are not rejections and must
# never back a claim about the universe.
_REJECTION_REASONS = frozenset({"not_index", "no_move", "not_stretched"})


def _lane_reason(key, scanned, lane_skips, universe_count):
    """Empty-lane summary for one strategy lane.

    A claim about the universe is allowed only when every watchlist symbol was
    measured and rejected by that lane's own gate. Blocked scans and data
    failures get a pointer to the section status or the skipped list, which
    carry the specifics.
    """
    if scanned > 0:
        return "No signal met the lane's executable-quote and structure gates; see skipped symbols."
    measured_all = (
        universe_count > 0
        and len(lane_skips) >= universe_count
        and all(item.get("reason_code") in _REJECTION_REASONS for item in lane_skips)
    )
    if measured_all:
        return {
            CONDOR: (
                "No symbol in the group qualifies as a broker-verified index/ETF "
                "(or classification was unavailable); see skipped symbols."
            ),
            MOMENTUM: f"No watchlist symbol moved at least {MOMENTUM_MIN_MOVE_PCT:.1f}% in the latest session.",
            LOTTO: (
                "No watchlist symbol is stretched "
                f"(>= {LOTTO_MIN_DRAWDOWN_PCT:.0f}% off its 52-week high or within "
                f"{LOTTO_MAX_RANGE_POSITION:.0%} of its 52-week low)."
            ),
        }[key]
    if lane_skips:
        return "No signal met the lane's gates; see skipped symbols."
    return "Scan did not run; see the section status."


class StrategyLabService:
    """Compose broker evidence into the three research lanes."""

    def __init__(
        self,
        connection_provider,
        watchlist_provider,
        database=None,
        *,
        clock=market_now,
        market_open=is_market_open,
    ):
        self._connection_provider = connection_provider
        self._watchlist_provider = watchlist_provider
        self._database = database
        self._clock = clock
        self._market_open = market_open
        # Serialize scans: the chain limiter already paces requests, and a
        # double click should queue rather than interleave quote batches.
        self._lock = threading.Lock()

    # -- public ---------------------------------------------------------

    def scan(self):
        with self._lock:
            return self._scan()

    # -- evidence -------------------------------------------------------

    def _scan(self):
        now_et = self._clock()
        today = now_et.date()
        session_open = bool(self._market_open())
        # A 0-DTE contract is tradable pre-open and during the session and is
        # expired once that session has closed, so post-close scans must not
        # surface same-day expiries (the desk's clock uses the 16:00 ET close).
        same_day_expired = not session_open and now_et.weekday() < 5 and now_et.hour >= 16
        payload = {
            "success": True,
            "research_only": True,
            "source": "moomoo",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "session": {"market_open": session_open, "as_of_et": now_et.isoformat()},
            "strategies": [],
            "diagnostics": [],
        }

        universe = self._watchlist_provider.get_scan_universe() or {}
        tickers = [str(t).strip().upper() for t in (universe.get("tickers") or []) if str(t).strip()]
        payload["universe"] = {
            "group_name": str(universe.get("group_name") or ""),
            "status": str(universe.get("status") or "unknown"),
            "explanation": str(universe.get("explanation") or ""),
            "count": len(tickers),
        }
        if str(universe.get("status") or "") != "ok" or not tickers:
            reason = str(universe.get("explanation") or "Moomoo watchlist group is unavailable or empty.")
            payload["diagnostics"].append(reason)
            payload["strategies"] = [self._lane(key, [], [], {}, tickers) for key in STRATEGY_ORDER]
            return payload

        conn = self._connection_provider()
        if conn is None:
            payload["diagnostics"].append("Moomoo/OpenD connection unavailable; the strategy scan did not run.")
            payload["strategies"] = [self._lane(key, [], [], {}, tickers) for key in STRATEGY_ORDER]
            return payload

        facts, price_skips = self._price_facts(conn, tickers, session_open)
        if not facts:
            payload["diagnostics"].append("Moomoo returned no usable price snapshot for the watchlist.")
        types = self._security_types(conn, list(facts))

        candidates, skips = self._lane_candidates(tickers, facts, types, price_skips)
        directories = self._contract_directories(conn, candidates, today, skips)
        selections = self._selections(candidates, directories, today, skips, same_day_expired)
        quotes = self._quotes(conn, selections, skips)

        payload["strategies"] = []
        for key in STRATEGY_ORDER:
            signals = []
            for ticker, fact, security_type in candidates[key]:
                selection = selections.get((key, ticker))
                if selection is None:
                    continue
                rows = self._merge(selection["contracts"], quotes.get(ticker) or {})
                if not rows:
                    _record(skips, key, ticker, _skip(ticker, "no_quotes", "Moomoo returned no option quotes"))
                    continue
                result = self._evaluate(key, ticker, fact, security_type, selection["expiry"], rows)
                if result.get("status") == "signal":
                    signals.append(self._stamp_quote(result))
                else:
                    skips[key][ticker] = [result]
            payload["strategies"].append(self._lane(key, signals, candidates[key], skips, tickers))
        return payload

    @staticmethod
    def _lane(key, signals, candidates, skips, tickers):
        ranked = rank_lane(key, signals)
        shown = ranked[:LANE_LIMIT]
        skipped = [item for ticker in tickers for item in skips.get(key, {}).get(ticker, [])]
        return {
            "key": key,
            "scanned": len(candidates),
            "signals": shown,
            "more_count": max(0, len(ranked) - len(shown)),
            "skipped": skipped,
            "no_signal_reason": "" if shown else _lane_reason(key, len(candidates), skipped, len(tickers)),
        }

    def _price_facts(self, conn, tickers, session_open):
        try:
            snapshots = conn.get_price_snapshot(tickers)
        except Exception as exc:  # a broker read failure is a named scan gap
            logger.warning("Strategy price snapshot failed: %s", exc)
            snapshots = None
        if not isinstance(snapshots, dict):
            snapshots = {}

        facts, skips = {}, {}
        for ticker in tickers:
            snapshot = snapshots.get(f"US.{ticker}") or snapshots.get(ticker)
            if not isinstance(snapshot, dict):
                skips[ticker] = [_skip(ticker, "no_price", "no Moomoo price snapshot for this symbol")]
                continue
            spot = safe_float(snapshot.get("last_price"), None)
            if spot is None or spot <= 0:
                skips[ticker] = [_skip(ticker, "no_price", "Moomoo last price is missing or not positive")]
                continue
            if session_open and quote_is_stale(snapshot.get("update_time")):
                skips[ticker] = [_skip(ticker, "stale_price", "broker price is stale during the session")]
                continue
            prev_close = safe_float(snapshot.get("prev_close_price"), None)
            facts[ticker] = {
                "spot": round(spot, 4),
                "prev_close": round(prev_close, 4) if prev_close and prev_close > 0 else None,
                "high_52w": safe_float(snapshot.get("highest52weeks_price"), None),
                "low_52w": safe_float(snapshot.get("lowest52weeks_price"), None),
                "day_change_pct": (
                    round((spot - prev_close) / prev_close * 100.0, 2) if prev_close and prev_close > 0 else None
                ),
                "quote_update_time": str(snapshot.get("update_time") or ""),
            }
        return facts, skips

    @staticmethod
    def _security_types(conn, tickers):
        try:
            types = conn.get_security_types(tickers)
        except Exception as exc:
            logger.warning("Security type snapshot failed: %s", exc)
            return {}
        return types if isinstance(types, dict) else {}

    def _lane_candidates(self, tickers, facts, types, price_skips):
        """Eligible (ticker, fact, type) per lane, plus a named skip per other symbol."""
        candidates, skips = {}, {}
        for key in STRATEGY_ORDER:
            eligible, reasons = [], {}
            for ticker in tickers:
                if ticker not in facts:
                    reasons[ticker] = list(price_skips.get(ticker) or [])
                    continue
                fact = facts[ticker]
                if key == CONDOR:
                    kind = str(types.get(ticker) or "stock").lower()
                    if kind not in ("etf", "index"):
                        reasons[ticker] = [
                            _skip(
                                ticker,
                                "not_index",
                                "not a broker-verified index/ETF (or classification is unavailable); "
                                "the condor lane avoids single-stock gap risk",
                            )
                        ]
                    else:
                        eligible.append((ticker, fact, kind))
                elif key == MOMENTUM:
                    change = fact.get("day_change_pct")
                    if change is None:
                        reasons[ticker] = [_skip(ticker, "no_prior_close", "no prior close to confirm direction")]
                    elif abs(change) < MOMENTUM_MIN_MOVE_PCT:
                        reasons[ticker] = [
                            _skip(
                                ticker,
                                "no_move",
                                f"session move {change:+.2f}% is below the {MOMENTUM_MIN_MOVE_PCT:.1f}% confirmation",
                                day_change_pct=change,
                            )
                        ]
                    else:
                        eligible.append((ticker, fact, "stock"))
                else:
                    metrics = stretch_metrics(fact["spot"], fact.get("high_52w"), fact.get("low_52w"))
                    if is_stretched(metrics):
                        eligible.append((ticker, fact, "stock"))
                    elif metrics["drawdown_pct"] is None:
                        reasons[ticker] = [
                            _skip(
                                ticker,
                                "no_range_evidence",
                                "52-week high/low evidence is unavailable",
                                **metrics,
                            )
                        ]
                    else:
                        reasons[ticker] = [
                            _skip(
                                ticker,
                                "not_stretched",
                                f"only {metrics['drawdown_pct']:.1f}% off the 52-week high; not stretched",
                                **metrics,
                            )
                        ]
            for ticker, _fact, _kind in eligible[MAX_SYMBOLS_PER_LANE:]:
                reasons[ticker] = [
                    _skip(ticker, "scan_cap", f"not scanned: strategy lane cap ({MAX_SYMBOLS_PER_LANE} symbols)")
                ]
            candidates[key] = eligible[:MAX_SYMBOLS_PER_LANE]
            skips[key] = reasons
        return candidates, skips

    def _contract_directories(self, conn, candidates, today, skips):
        start = today.isoformat()
        end = (today + timedelta(days=LOTTO_MAX_DTE)).isoformat()
        ordered = []
        for key in STRATEGY_ORDER:
            for ticker, _fact, _kind in candidates[key]:
                if ticker not in ordered:
                    ordered.append(ticker)
        directories = {}
        for ticker in ordered:
            try:
                directory = get_contract_directory(conn, self._database, ticker, start, end)
            except Exception as exc:
                logger.warning("Strategy contract discovery failed for %s: %s", ticker, exc)
                directory = None
            if directory is None:
                self._skip_everywhere(
                    skips, candidates, ticker, "chain_unavailable", "Moomoo contract discovery failed"
                )
                continue
            if not directory:
                self._skip_everywhere(
                    skips,
                    candidates,
                    ticker,
                    "no_listed_contracts",
                    f"no listed expiry in the next {LOTTO_MAX_DTE} days",
                )
                continue
            directories[ticker] = directory
        return directories

    @staticmethod
    def _skip_everywhere(skips, candidates, ticker, reason_code, reason):
        for key in STRATEGY_ORDER:
            if any(item[0] == ticker for item in candidates[key]):
                _record(skips, key, ticker, _skip(ticker, reason_code, reason))

    def _selections(self, candidates, directories, today, skips, same_day_expired):
        selections = {}
        for key in STRATEGY_ORDER:
            low_dte, high_dte = LANE_WINDOWS[key]
            if same_day_expired and low_dte == 0:
                low_dte = 1
            for ticker, fact, _kind in candidates[key]:
                directory = directories.get(ticker)
                if not directory:
                    continue  # the named reason is already recorded
                expiry = select_expiry(directory, today, low_dte, high_dte)
                if expiry is None:
                    suffix = (
                        " (same-day contracts expired with the closed session)"
                        if low_dte > LANE_WINDOWS[key][0]
                        else ""
                    )
                    _record(
                        skips,
                        key,
                        ticker,
                        _skip(ticker, "no_expiry", f"no expiry in the {low_dte}-{high_dte} DTE window{suffix}"),
                    )
                    continue
                contracts = self._select_contracts(key, fact, directory, expiry)
                if not contracts:
                    _record(
                        skips,
                        key,
                        ticker,
                        _skip(ticker, "no_strikes", "no strikes in the lane's moneyness window"),
                    )
                    continue
                selections[(key, ticker)] = {"expiry": expiry, "contracts": contracts}
        return selections

    def _quotes(self, conn, selections, skips):
        codes_by_ticker = {}
        for (key, ticker), selection in selections.items():
            codes_by_ticker.setdefault(ticker, set()).update(
                row["code"] for row in selection["contracts"] if row.get("code")
            )
        quotes = {}
        for ticker, codes in codes_by_ticker.items():
            try:
                fetched = conn.get_option_quotes(sorted(codes))
            except Exception as exc:
                logger.warning("Strategy option quotes failed for %s: %s", ticker, exc)
                fetched = None
            if not isinstance(fetched, dict) or not fetched:
                for key in STRATEGY_ORDER:
                    if (key, ticker) in selections:
                        _record(skips, key, ticker, _skip(ticker, "no_quotes", "Moomoo returned no option quotes"))
                continue
            quotes[ticker] = fetched
        return quotes

    @staticmethod
    def _select_contracts(key, fact, directory, expiry):
        spot = fact["spot"]
        rows = [row for row in directory if str(row.get("expiration") or "")[:10] == expiry["expiration"]]
        if key == CONDOR:
            low, high = spot * (1 - CONDOR_STRIKE_WINDOW), spot * (1 + CONDOR_STRIKE_WINDOW)
            rows = [row for row in rows if low <= safe_float(row.get("strike"), 0.0) <= high]
        elif key == MOMENTUM:
            if (fact.get("day_change_pct") or 0) > 0:
                high = spot * (1 + MOMENTUM_STRIKE_WINDOW)
                rows = [
                    row
                    for row in rows
                    if row.get("option_type") == "CALL" and spot < safe_float(row.get("strike"), 0.0) <= high
                ]
            else:
                low = spot * (1 - MOMENTUM_STRIKE_WINDOW)
                rows = [
                    row
                    for row in rows
                    if row.get("option_type") == "PUT" and low <= safe_float(row.get("strike"), 0.0) < spot
                ]
        else:
            low, high = spot * LOTTO_STRIKE_RANGE[0], spot * LOTTO_STRIKE_RANGE[1]
            rows = [
                row
                for row in rows
                if row.get("option_type") == "CALL" and low <= safe_float(row.get("strike"), 0.0) <= high
            ]
        rows.sort(key=lambda row: abs(safe_float(row.get("strike"), 0.0) - spot))
        if key == CONDOR:
            # One cap per right: a combined cap could starve one wing.
            puts = [row for row in rows if row.get("option_type") == "PUT"][:MAX_STRIKES_PER_RIGHT]
            calls = [row for row in rows if row.get("option_type") == "CALL"][:MAX_STRIKES_PER_RIGHT]
            return puts + calls
        return rows[:MAX_STRIKES_PER_RIGHT]

    @staticmethod
    def _merge(contracts, quotes):
        rows = []
        for contract in contracts:
            quote = quotes.get(contract.get("code"))
            if not isinstance(quote, dict):
                continue
            rows.append(
                {
                    "right": str(contract.get("option_type") or "").upper(),
                    "strike": safe_float(contract.get("strike"), 0.0),
                    "expiration": str(contract.get("expiration") or "")[:10],
                    "bid": safe_float(quote.get("bid"), None),
                    "ask": safe_float(quote.get("ask"), None),
                    "delta": safe_float(quote.get("delta"), None),
                    "gamma": safe_float(quote.get("gamma"), None),
                    "implied_volatility": safe_float(quote.get("implied_volatility"), None),
                    "open_interest": safe_float(quote.get("open_interest"), None),
                    "volume": safe_float(quote.get("volume"), None),
                    "quote_fetched_at_utc": str(quote.get("quote_fetched_at_utc") or ""),
                }
            )
        return rows

    @staticmethod
    def _evaluate(key, ticker, fact, security_type, expiry, rows):
        if key == CONDOR:
            return evaluate_condor(
                ticker=ticker,
                security_type=security_type,
                spot=fact["spot"],
                dte=expiry["dte"],
                expiration=expiry["expiration"],
                rows=rows,
            )
        if key == MOMENTUM:
            return evaluate_momentum(
                ticker=ticker,
                spot=fact["spot"],
                prev_close=fact.get("prev_close"),
                dte=expiry["dte"],
                expiration=expiry["expiration"],
                rows=rows,
            )
        return evaluate_lotto(
            ticker=ticker,
            spot=fact["spot"],
            high_52w=fact.get("high_52w"),
            low_52w=fact.get("low_52w"),
            dte=expiry["dte"],
            expiration=expiry["expiration"],
            rows=rows,
        )

    @staticmethod
    def _stamp_quote(signal):
        """Lane-level quote timestamp for display (oldest leg for a condor)."""
        stamps = [
            leg.get("quote_fetched_at_utc") for leg in signal.get("legs") or [] if leg.get("quote_fetched_at_utc")
        ]
        if signal.get("quote_fetched_at_utc"):
            stamps.append(signal["quote_fetched_at_utc"])
        if stamps:
            signal["quote_fetched_at_utc"] = min(stamps)
        return signal
