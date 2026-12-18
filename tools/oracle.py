"""Offline research only. Run with python -m tools.oracle. Never opens OpenD."""

import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, time, timezone
from pathlib import Path

from config import DEFAULT_CONNECTION_CONFIG
from core.account_pnl import build_account_pnl
from core.growth_accounting import flow_adjusted_growth
from tools import oracle_archive
from tools import oracle_shadow as shadow
from tools import replay_signals as replay
from tools.replay_wheel import replay_wheel

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _completed_series(record, series):
    """Withhold a terminal bar unless capture time proves its session closed."""
    if not series.dates:
        return series
    last = series.dates[-1]
    raw = record.get("fetched_at")
    if not raw:
        trusted = False
    else:
        try:
            fetched = datetime.fromisoformat(str(raw))
        except ValueError as exc:
            raise ValueError("invalid candle capture time") from exc
        if fetched.tzinfo is None:
            raise ValueError("ambiguous candle capture time")
        local = fetched.astimezone(replay.NY)
        if local.date() < last:
            raise ValueError("candle newer than capture")
        trusted = local.date() > last or local.time() > time(16, 0)
    if trusted:
        return series
    dates = series.dates[:-1]
    return replay.PriceSeries(dates, {day: series.bars[day] for day in dates})


def candles(path, archive):
    if not path.exists():
        return {}, None
    raw = path.read_bytes()
    data = json.loads(raw)
    prices = {}
    for symbol, record in data.items():
        rows = record["rows"]
        if not rows:
            continue
        raw_series = replay.build_series(rows)
        if len(raw_series.dates) != len(rows) or any(
            not math.isfinite(x) or x <= 0 for bar in raw_series.bars.values() for x in bar if x is not None
        ):
            raise ValueError("invalid candle")
        series = _completed_series(record, raw_series)
        if series.dates:
            prices[symbol] = series
    return prices, oracle_archive.store(archive / "prices", raw)


def accounting(db, scope, snaps):
    def rows(query):
        return [dict(r) for r in db.execute(query, scope)]

    nav = rows(
        "SELECT run_id,captured_at,net_liquidation,positions_json FROM portfolio_snapshots WHERE env=? AND account_id=? ORDER BY captured_at,run_id"
    )
    fills = rows("SELECT * FROM option_fills WHERE env=? AND account_id=? ORDER BY captured_at")
    flows = rows("SELECT * FROM account_cash_flows WHERE env=? AND account_id=?")
    identity = digest("\0".join(scope).encode())[:20]
    row = db.execute(
        "SELECT value FROM settings WHERE key=?", (f"broker_history:{identity}:cash_flow_coverage",)
    ).fetchone()
    coverage = json.loads(row[0]) if row else {}
    growth = flow_adjusted_growth(nav, flows, coverage)
    totals = None
    if nav:
        positions = json.loads(nav[-1]["positions_json"])
        totals = build_account_pnl(fills, positions, flows, nav, nav[-1]["captured_at"], coverage)["totals"]
    observed = {r["run_id"] for r in nav}
    return dict(
        missing_nav_runs=sum(s["snapshot_id"] not in observed for s in snaps),
        nav_observations=len(nav),
        fills=len(fills),
        missing_fees=sum(f["fees"] is None for f in fills),
        cash_flows=len(flows),
        growth_status=growth["status"],
        growth_gaps=growth["gaps"],
        investment_return_pct=growth["investment_return_pct"],
        unreconciled_underlyings=totals["unreconciled_count"] if totals else None,
    )


def read_evidence(path, since, prices, leveraged):
    groups = defaultdict(list)
    latest = {}
    calendar = prices.get("SPY")
    unscoped = 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for row in db.execute("SELECT run_id,published_at,env,account_id,status,snapshot_json FROM run_metadata"):
            scope = (row["env"], row["account_id"])
            if not all(str(v or "").strip() for v in scope):
                unscoped += 1
                continue
            doc = json.loads(row["snapshot_json"])
            run = doc["run"]
            stamp = datetime.fromisoformat(row["published_at"] or run["published_at"])
            if run.get("published_at") and datetime.fromisoformat(run["published_at"]) != stamp:
                raise ValueError("inconsistent publication")
            if stamp.tzinfo is None or any(
                run.get(k, row[k]) != row[k] for k in ("env", "account_id", "status", "run_id")
            ):
                raise ValueError("ambiguous publication")
            if since and stamp <= since:
                continue
            # The payload can be nearly a megabyte. Retain details only for
            # the final decision of each account/session, including empty ones.
            local = stamp.astimezone(replay.NY)
            entry = replay.entry_session(local, "published", calendar.dates) if calendar else None
            snap = dict(
                snapshot_id=row["run_id"],
                published_at=stamp,
                env=scope[0],
                account_id=scope[1],
                status=row["status"],
                candidates_n=len(doc.get("csp_picks") or []),
                partial_symbols=len(run.get("partial_symbols") or []),
                errors=len(run.get("errors") or []),
                rejected=len(doc.get("rejected") or []),
                cash=doc.get("cash_available_for_csp", (doc.get("portfolio") or {}).get("cash_available_for_csp")),
                fingerprint=digest(row["snapshot_json"].encode()),
            )
            snap["intraday"] = shadow.intraday(dict(**snap, run=run, candidates=doc.get("csp_picks") or []), leveraged)
            groups[scope].append(snap)
            if entry and (entry - local.date()).days <= 4:
                key = (scope, entry)
                prior = latest.get(key)
                if prior and (prior["published_at"], prior["snapshot_id"]) >= (stamp, row["run_id"]):
                    continue
                if prior:
                    for k in ("run", "candidates", "signals"):
                        prior.pop(k)
                latest[key] = snap
                snap.update(run=run, candidates=doc.get("csp_picks") or [], signals=doc.get("signals") or [])
        for snaps in groups.values():
            snaps.sort(key=lambda s: (s["published_at"], s["snapshot_id"]))
        books = [(snaps, accounting(db, scope, snaps)) for scope, snaps in sorted(groups.items())]
    return books, unscoped


def leveraged_tickers():
    """Load the leveraged-ticker list strictly; an explicit bad config fails closed."""
    explicit = os.environ.get("CONNECTION_CONFIG")
    if explicit is not None and not explicit.strip():
        raise ValueError("configuration file unavailable")
    path = Path("connection.json" if explicit is None else explicit)
    has_config = explicit is not None or path.exists()
    value = DEFAULT_CONNECTION_CONFIG.get("leveraged_etf_tickers")
    if has_config:
        if not path.is_file():
            raise ValueError("configuration file unavailable")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("invalid configuration file") from exc
        if not isinstance(data, dict):
            raise ValueError("invalid configuration file")
        if "leveraged_etf_tickers" in data:
            value = data["leveraged_etf_tickers"]
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("invalid leveraged ticker list")
    return [item.strip() for item in value]


def protocol(leveraged):
    files = (
        "tools/oracle.py",
        "tools/oracle_archive.py",
        "tools/oracle_shadow.py",
        "tools/replay_signals.py",
        "tools/replay_wheel.py",
        "api/services/recommendation_ranking.py",
        "core/scoring_factors.py",
        "core/growth_accounting.py",
        "core/account_pnl.py",
        "core/utils.py",
        "core/ticker_utils.py",
        "uv.lock",
    )
    return dict(
        policies=shadow.POLICIES,
        fees=shadow.FEES,
        leveraged_sha256=digest(json.dumps(sorted(leveraged)).encode()),
        inputs={name: digest((ROOT / name).read_bytes()) for name in files},
    )


def register(folder, frozen):
    data = json.dumps(
        dict(protocol=frozen, registered_at=datetime.now(timezone.utc).isoformat()), sort_keys=True
    ).encode()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (digest(data) + ".json")
    with path.open("xb") as stream:
        stream.write(data)
    print(f"Registered SIMULATED policies — {path}")
    return 0


def verify_registration(path, frozen):
    raw = path.read_bytes()
    registration = json.loads(raw)
    if digest(raw) != path.stem or registration["protocol"] != frozen:
        raise ValueError("registration mismatch")
    stamp = datetime.fromisoformat(registration["registered_at"])
    if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
        raise ValueError("registration time")
    return stamp


def evaluate(path, cache, archive, leveraged, frozen, since):
    prices, price_hash = candles(cache, archive)
    groups, unscoped = read_evidence(path, since, prices, leveraged)
    accounts = []
    for snaps, audit in groups:
        study = shadow.simulate(snaps, prices, leveraged)
        wheel = {}
        if "SPY" in prices:
            wheel = replay_wheel([s for s in snaps if "run" in s], prices, shadow.FEES, prices["SPY"].dates[-1])
        accounts.append(
            dict(
                **audit,
                **study,
                markouts=shadow.markouts(snaps),
                runs=len(snaps),
                environment=snaps[0]["env"] if snaps[0]["env"] in {"REAL", "SIMULATE"} else "other",
                status_counts=dict(Counter(s["status"] for s in snaps)),
                runs_with_errors=sum(bool(s["errors"]) for s in snaps),
                runs_with_partial_symbols=sum(bool(s["partial_symbols"]) for s in snaps),
                candidates=sum(s["candidates_n"] for s in snaps),
                rejected=sum(s["rejected"] for s in snaps),
                first=snaps[0]["published_at"].isoformat(),
                last=snaps[-1]["published_at"].isoformat(),
                wheel_status=wheel.get("status_counts"),
                wheel_gaps=wheel.get("unresolved_reasons"),
                wheel_skips=wheel.get("skipped_signals"),
                snapshot_sha256=digest("".join(s["fingerprint"] for s in snaps).encode()),
            )
        )
    status = "no_sessions" if groups else ("no_prospective_runs" if since else "no_scoped_runs")
    if any(a["decisions"] for a in accounts):
        status = "exploratory"
    return dict(
        status=status,
        promotion="blocked",
        simulated=True,
        accounts=accounts,
        unscoped_runs=unscoped,
        prices_sha256=price_hash,
        registered_at=since.isoformat() if since else None,
        protocol=frozen,
    )


def render(report):
    lines = [
        "# ORACLE · SIMULATED research",
        "",
        f"**{report['status']}** · Promotion blocked. No trade instructions.",
        "",
        f"Unscoped publications excluded — {report['unscoped_runs']}",
        "",
        "Only retained candidates are tested. The published policy requires a match in the gated pool.",
        "Quoted bids with modeled fills and fees. No forward proof. Unknown totals appear as —.",
        "Stock, SPY and 4% cash carry use the same collateral and dates as each policy. USD, zero idle interest.",
    ]
    if not report["accounts"]:
        lines += ["", "Supply a populated, account-scoped wheel database to start the audit."]
    for i, a in enumerate(report["accounts"], 1):
        lines.extend(
            [
                "",
                f"## Account {i} · {a['environment']}",
                f"Publication states — {a['status_counts']}",
                "",
                f"{a['runs']} runs · {a['candidates']} candidates · {a['rejected']} rejections",
                f"Missing NAV links {a['missing_nav_runs']} · Unknown fees {a['missing_fees']} · Growth {a['growth_status']}",
                f"Unreconciled underlyings — {a['unreconciled_underlyings'] if a['unreconciled_underlyings'] is not None else 'unknown'}",
                f"Growth gaps — {a['growth_gaps'] or 'none reported'}",
                f"Captured wheel paths (simulated) — {a['wheel_status'] or 'unavailable'}",
            ]
        )
        if a["skipped_runs"]:
            lines.append(f"Coverage gaps and superseded runs — {a['skipped_runs']}")
        lines.extend(
            [
                "",
                "### Simulated 60–90 minute quote changes",
                "",
                "First eligible daily bid to first subsequent matching ask in the window, less modeled fees. Missing quotes may bias observed results.",
            ]
        )
        for key in ("current", "reverse"):
            m = a["markouts"][key]
            median = "unknown" if m["median_net"] is None else f"USD {m['median_net']:.2f}"
            lines.append(
                f"- {key} — {m['observed']} of {m['entries']} matched, {m['missing']} missing, observed median {median}"
            )
        paired = a["markouts"]["paired"]
        lines.append(
            f"- Different contracts on {paired['distinct']} days. Both outcomes observed on {paired['matched']} of those days."
        )
        if not a["books"]:
            lines += ["", "No matching SPY sessions. Check the replay candle cache."]
            continue
        lines.extend(
            [
                "",
                "| Policy | Settled | Unknown | Net | Higher costs | Stock | SPY | Cash carry |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for name, b in a["books"].items():
            values = [
                name,
                b["trades"],
                sum(b["unknown"].values()),
                *(b[k] for k in ("net", "stress_net", "stock", "spy", "cash_carry")),
            ]
            lines.append("| " + " | ".join(str(x) if x is not None else "—" for x in values) + " |")
        lines.extend(
            [
                "",
                "### Stress checks on simulated settlements",
                "",
                "Drawdown excludes open marks. Removing a winner does not rerun position sizing.",
                "",
            ]
        )
        for name, b in a["books"].items():
            if b["unknown"]:
                lines.append(f"- **{name}** — locked with unresolved evidence {b['unknown']}")
            elif b["checks"]:
                checks = b["checks"]
                lines.append(
                    f"- **{name}** — worst trade USD {checks['worst']:.2f}, excluding best trade USD {checks['without_best']:.2f}, peak loss {checks['settlement_drawdown']:.1%}"
                )
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "options.db")
    parser.add_argument("--prices", type=Path, default=ROOT / "_tmp/replay/prices.json")
    parser.add_argument("--capture-chains", action="store_true", help="Archive the separate replaceable broker cache")
    parser.add_argument("--out", type=Path, default=ROOT / "_tmp/oracle")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--register", action="store_true", help="Freeze policy and code fingerprints before seeing new publications"
    )
    mode.add_argument("--registration", type=Path, help="Use only publications after a matching registration")
    args = parser.parse_args(argv)
    try:
        leveraged = leveraged_tickers()
        frozen = protocol(leveraged)
        if args.register:
            return register(args.out / "registrations", frozen)
        since = verify_registration(args.registration, frozen) if args.registration else None
        archive = args.out / "archive"
        report = evaluate(args.db, args.prices, archive, leveraged, frozen, since)
        if args.capture_chains:
            report["chain_sha256"] = oracle_archive.capture(args.db, archive / "chains")
        data = json.dumps(report, allow_nan=False, indent=2)
        args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        with tempfile.TemporaryDirectory(dir=args.out) as tmp:
            folder = Path(tmp) / stamp
            folder.mkdir(mode=0o700)
            (folder / "report.json").write_text(data, encoding="utf-8")
            (folder / "report.md").write_text(render(report), encoding="utf-8")
            folder.rename(args.out / stamp)
        print(f"SIMULATED {report['status']} — {args.out / stamp}")
        return 0 if report["status"] == "exploratory" else 1
    except (OSError, EOFError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        print(
            f"ORACLE failed ({type(exc).__name__}). Check registration, database, candle cache and output directory.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
