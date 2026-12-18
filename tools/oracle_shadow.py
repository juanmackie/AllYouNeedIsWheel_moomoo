"""Offline, one-contract CSP experiments. No access to broker, storage or execution."""

import math
import statistics
from collections import Counter
from datetime import date, datetime, time, timedelta
from random import Random

from core.scoring_factors import candidate_field, csp_tail_risk_gate, parse_broker_timestamp, rank_key
from tools import replay_signals as replay

FEES = {"option_fee_per_contract": replay.FALLBACK_OPTION_FEE, "stock_sale_fee": replay.FALLBACK_STOCK_FEE}
POLICIES = {
    "cash": "Idle USD, zero interest",
    "published": "First affordable published CSP also in the gated pool",
    "current": "First affordable gated velocity pick",
    "reverse": "Last affordable gated velocity pick",
    "low_delta": "First absolute delta <= 0.20",
    "momentum": "First positive 20-session trend",
    "calm": "First with realised volatility below 60-session volatility",
    "premium": "Highest positive estimated net credit after historical downside per capital-day",
    "defensive": "Positive estimated edge after a downside shock, positive trend, calm volatility",
    "adaptive": "Select by prior settled stressed excess over cash, else wait",
    "pool": "Uniform seeded control from affordable contracts",
}


def features(c, series, published):
    """Use only complete prior local dates. Historical rolling windows overlap."""
    if not series:
        return {}
    local = published.astimezone(replay.NY).date()
    days = [d for d in series.dates if d < local][-253:]
    if len(days) < 21 or (local - days[-1]).days > 5:
        return {}
    if any((b - a).days > 5 for a, b in zip(days, days[1:])):
        return {}
    closes = [series.bars[d].close for d in days]
    returns = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    result = {"momentum": closes[-1] / closes[-21] - 1, "rv20": statistics.stdev(returns[-20:]) * math.sqrt(252)}
    if len(returns) >= 60:
        result["rv60"] = statistics.stdev(returns[-60:]) * math.sqrt(252)
    spot = float(candidate_field(c.raw, "stock_price") or 0)
    if not math.isfinite(spot) or spot <= 0:
        return result
    horizon = max(1, round(c.dte * 5 / 7))
    losses = [100 * max(0, c.strike - spot * b / a) for a, b in zip(closes, closes[horizon:])]
    if len(losses) < 60:
        return result
    credit = 100 * (c.bid - replay.BASE_SLIPPAGE * (c.ask - c.bid)) - FEES["option_fee_per_contract"]
    liabilities = [loss + (FEES["stock_sale_fee"] if loss else 0) for loss in losses]
    edge = credit - statistics.mean(liabilities)
    tail = statistics.mean(sorted(liabilities, reverse=True)[: math.ceil(len(losses) * 0.05)])
    return {
        **result,
        "windows": len(losses),
        "estimated_net": edge,
        "tail_loss": tail - credit,
        "assignment_fraction": sum(x > 0 for x in losses) / len(losses),
        "shock_30_net": credit - max(0, c.strike - spot * 0.7) * 100 - FEES["stock_sale_fee"],
    }


def complete_run(run):
    return (
        run.get("status") in {"planning", "ready"}
        and bool(run.get("coverage_complete"))
        and bool(run.get("coverage_total"))
        and run.get("coverage_scanned") == run.get("coverage_total")
        and not run.get("partial_symbols")
        and not run.get("errors")
        and not run.get("stale_symbols")
    )


def eligible(snap, entry, leveraged, skipped):
    run = snap["run"]
    if not complete_run(run):
        skipped["incomplete"] += 1
        return []
    pool = []
    for c in replay.pool_contracts(snap["candidates"]):
        r = c.raw
        if (
            not c.ticker
            or c.dte <= 0
            or c.bid - max(replay.SLIPPAGE_LEVELS) * (c.ask - c.bid) <= 0
            or c.bid >= c.strike
            or c.expiration <= entry
            or not all(map(math.isfinite, (c.ask, c.bid, c.strike)))
            or any(
                candidate_field(r, k) for k in ("research_only", "risk_gate", "blocked_reason_codes", "from_yfinance")
            )
            or not math.isfinite(float(candidate_field(r, "max_contracts") or 0))
            or float(candidate_field(r, "max_contracts") or 0) < 1
            or r.get("event_tier") not in {"event_safe", "event_not_applicable"}
            or csp_tail_risk_gate(r, leveraged)
        ):
            continue
        if (broker := quote_time(c, snap)) and (entry - broker.date()).days <= 4:
            pool.append(c)
    return sorted({c.key: c for c in pool}.values(), key=lambda c: rank_key(c.raw))


def choose(policy, pool, stats, entry):
    if not pool or policy == "cash":
        return None
    if policy in {"current", "published"}:
        return pool[0]
    if policy == "reverse":
        return pool[-1]
    if policy == "pool":
        return Random(entry.toordinal()).choice(pool)
    good = []
    for c in pool:
        f = stats[c.key]
        trend = f.get("momentum", 0) > 0
        calm = f.get("rv20", 0) < f.get("rv60", 0)
        if (
            (policy == "low_delta" and c.delta is not None and abs(c.delta) <= 0.2)
            or (policy == "momentum" and trend)
            or (policy == "calm" and calm)
        ):
            return c
        if policy == "premium" and f.get("estimated_net", 0) > 0:
            good.append(c)
        if policy == "defensive" and trend and calm and f.get("estimated_net", 0) > 0:
            # Mix one additional 30% gap into every twenty historical scenarios.
            if 19 * f["estimated_net"] + f["shock_30_net"] > 0:
                good.append(c)
    return max(good, key=lambda c: stats[c.key]["estimated_net"] / (c.strike * c.dte), default=None)


def train(books, as_of):
    """No same-day labels, even for after-close publications. Eight trades is a warm-up only."""
    winner = "cash"
    best = 0.0
    for name, book in books.items():
        if name in {"cash", "adaptive", "pool", "published"}:
            continue
        past = [r for r in book.results if r["expiry"] < as_of]
        if len(past) < 8:
            continue
        excess = [r["stress_net"] - r["cash_carry"] for r in past]
        score = (sum(excess) - max(excess)) / sum(r["capital_days"] for r in past)
        if score > best:
            best = score
            winner = name
    return winner


def checks(rows, initial):
    """Sensitivity diagnostics on settled trades. No inference about independent samples."""
    pnls = [r["net"] for r in rows]
    equity = peak = initial
    drawdown = 0
    by_symbol = Counter()
    for row in rows:
        equity += row["net"]
        peak = max(equity, peak)
        drawdown = max(drawdown, (peak - equity) / peak)
        by_symbol[row["ticker"]] += row["net"]
    return dict(
        underpowered=len(rows) < 100,
        without_best=round(sum(pnls) - max(pnls), 2),
        without_best_ticker=round(sum(pnls) - max(by_symbol.values()), 2),
        settlement_drawdown=drawdown,
        assignments=sum(r["assigned"] for r in rows),
        worst=min(pnls),
        wins=sum(x > 0 for x in pnls),
    )


class Book:
    """One concurrent position. Never spend proceeds before expiry or after an unknown outcome."""

    def __init__(self):
        self.initial = None
        self.locked_until = date.min
        self.skips = Counter()
        self.unknown = Counter()
        self.results = []
        self.realised = 0.0

    def step(self, policy, entry, cash, pool, stats, prices, published_day, *, complete=True):
        if published_day <= self.locked_until:
            self.skips["capital_locked"] += 1
            return None
        if self.initial is None and complete and cash > 0:
            self.initial = cash
        budget = min(cash, (self.initial or 0) + self.realised) if complete else 0
        affordable = [c for c in pool if c.strike * 100 <= budget]
        c = choose(policy, affordable, stats, entry)
        if c is None:
            self.skips["wait" if affordable or policy == "cash" else "no_eligible_fit"] += 1
            return None
        self.locked_until = c.expiration
        choice = {
            "ticker": c.ticker,
            "strike": c.strike,
            "expiration": str(c.expiration),
            "bid": c.bid,
            "ask": c.ask,
            "forecast": stats[c.key],
        }
        stock = prices.get(c.ticker)
        spy = prices["SPY"]
        settlement = replay.settle_contract(c, stock, spy, entry, spy.dates[-1])
        if not isinstance(settlement, str) and (c.expiration not in stock.bars or c.expiration not in spy.bars):
            settlement = "missing_expiry"
        if isinstance(settlement, str):
            self.unknown[settlement] += 1
            self.locked_until = date.max
            return choice
        t = replay.make_trade(len(self.results), c, settlement, FEES)
        net = t.pnl[replay.BASE_SLIPPAGE]
        self.realised += round(net, 2)
        self.results.append(
            dict(
                entry=str(entry),
                expiry=str(c.expiration),
                ticker=c.ticker,
                capital_days=t.capital * t.days,
                net=round(net, 2),
                stress_net=round(t.pnl[0.5] - FEES["option_fee_per_contract"] - FEES["stock_sale_fee"] * t.assigned, 2),
                stock=round(t.stock_pnl, 2),
                spy=round(t.spy_pnl, 2),
                assigned=t.assigned,
                cash_carry=round(t.capital * replay.BASE_RATE * t.days / 365, 2),
            )
        )
        return choice

    def summary(self):
        totals = {
            k: None if self.unknown else round(sum(t[k] for t in self.results), 2)
            for k in ("net", "stress_net", "stock", "spy", "cash_carry")
        }
        return dict(
            initial=self.initial,
            trades=len(self.results),
            skips=dict(self.skips),
            unknown=dict(self.unknown),
            outcomes=self.results,
            checks=checks(self.results, self.initial) if self.results and not self.unknown else None,
            **totals,
        )


def simulate(snapshots, prices, leveraged):
    skipped = Counter()
    latest = {}
    spy = prices.get("SPY")
    for snap in snapshots:
        local = snap["published_at"].astimezone(replay.NY)
        entry = replay.entry_session(local, "published", spy.dates) if spy else None
        if not entry or entry - local.date() > timedelta(days=4):
            skipped["no_entry_session"] += 1
            continue
        if entry in latest:
            skipped["superseded"] += 1
        latest[entry] = snap
    books = {name: Book() for name in POLICIES}
    decisions = []
    for entry, snap in sorted(latest.items()):
        pool = eligible(snap, entry, leveraged, skipped)
        order, _ = replay.select_published(snap["signals"], pool)
        gated = {c.key: c for c in pool}
        published = [gated[c.key] for c in order if c.key in gated]
        stats = {c.key: features(c, prices.get(c.ticker), snap["published_at"]) for c in pool}
        cash = float(snap["cash"] or 0)
        if not math.isfinite(cash) or cash <= 0:
            cash = 0
            skipped["no_capacity"] += 1
        day = snap["published_at"].astimezone(replay.NY).date()
        selected = train(books, str(day))
        complete = complete_run(snap["run"])
        picks = {
            name: b.step(
                selected if name == "adaptive" else name,
                entry,
                cash,
                published if name == "published" else pool,
                stats,
                prices,
                day,
                complete=complete,
            )
            for name, b in books.items()
        }
        decisions.append(
            dict(
                entry=str(entry),
                published=snap["published_at"].isoformat(),
                eligible=len(pool),
                adaptive_rule=selected,
                picks=picks,
            )
        )
    return dict(
        skipped_runs=dict(skipped),
        decisions=decisions,
        books={name: book.summary() for name, book in books.items()} if decisions else {},
    )


def quote_time(c, snap):
    run = snap["run"]
    r = c.raw
    state = str(run.get("market_state") or "").strip().lower()
    if state not in {"open", "closed"}:
        return None
    if candidate_field(r, "from_yfinance") or any(
        str(candidate_field(r, k)).lower() not in {"broker", "moomoo"} for k in ("chain_source", "price_source")
    ):
        return None
    published = snap["published_at"]
    broker = parse_broker_timestamp(candidate_field(r, "quote_update_time"))
    stamp = candidate_field(r, "quote_fetched_at_utc")
    if not broker or broker > published or not stamp:
        return None
    try:
        fetched = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    if fetched.tzinfo is None:
        return None
    limit = float(run.get("max_tradeable_age_sec") or 0)
    if state == "open" and (published - broker).total_seconds() > limit:
        return None
    age = (published - fetched).total_seconds()
    return broker if 0 <= age <= limit and 0 < limit < math.inf else None


def intraday(snap, leveraged):
    """Compact raw observations before discarding intraday payloads."""
    stamp = snap["published_at"].astimezone(replay.NY)
    state = str(snap["run"].get("market_state") or "").strip().lower()
    if state != "open" or not replay.MARKET_OPEN <= stamp.time() < time(16):
        return None
    cash = float(snap["cash"] or 0)
    pool = eligible(snap, stamp.date(), leveraged, Counter()) if snap["status"] == "ready" else []
    choices = [(c.key, c.bid) for c in pool if math.isfinite(cash) and 100 * c.strike <= cash]
    asks = {}
    for raw in snap["candidates"]:
        if str(raw.get("option_type")).upper() != "PUT":
            continue
        c = replay.to_contract(raw)
        if c and 0 < c.bid <= c.ask and math.isfinite(c.ask) and (at := quote_time(c, snap)):
            asks[c.key] = (at, c.ask)
    return stamp, choices, asks


def markouts(snaps):
    """One entry per day, then first same-contract ask stamped 60–90 minutes later."""
    rows = [s["intraday"] for s in snaps if s["intraday"]]
    pairs = []
    seen = set()
    for i, (at, choices, _) in enumerate(rows):
        if at.date() in seen or not choices or at.time() >= time(14, 30):
            continue
        seen.add(at.date())
        pair = {"at": at.isoformat(), "different": choices[0][0] != choices[-1][0]}
        for name, index in (("current", 0), ("reverse", -1)):
            key, bid = choices[index]
            pair[name] = None
            for later, _, asks in rows[i + 1 :]:
                if later - at > timedelta(minutes=90):
                    break
                if key in asks and asks[key][0] - at >= timedelta(hours=1):
                    broker, ask = asks[key]
                    pair[name] = dict(
                        quote=broker.isoformat(),
                        published=later.isoformat(),
                        bid=bid,
                        ask=ask,
                        net=round(100 * (bid - ask) - 2 * FEES["option_fee_per_contract"], 2),
                    )
                    break
        pairs.append(pair)
    result = {}
    for name in ("current", "reverse"):
        values = [p[name]["net"] for p in pairs if p[name]]
        result[name] = dict(
            entries=len(pairs),
            observed=len(values),
            missing=len(pairs) - len(values),
            median_net=round(statistics.median(values), 2) if values else None,
        )
    compared = [
        round(p["reverse"]["net"] - p["current"]["net"], 2)
        for p in pairs
        if p["different"] and p["current"] and p["reverse"]
    ]
    result["paired"] = dict(
        distinct=sum(p["different"] for p in pairs),
        matched=len(compared),
        observations=pairs,
        reverse_minus_current=compared,
    )
    return result
