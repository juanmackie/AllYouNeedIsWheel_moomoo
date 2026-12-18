"""Synthetic point-in-time evidence only. No OpenD or live accounts."""

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import zlib
from datetime import date, timedelta
from pathlib import Path

import pytest

from tools.oracle import main

ROOT = Path(__file__).resolve().parents[1]
FINAL_CAPTURE = "2026-09-04T20:05:00+00:00"


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text("{}")
    monkeypatch.setenv("CONNECTION_CONFIG", str(config))


def candidate(symbol, bid):
    return dict(
        ticker=symbol,
        strike=50,
        expiration="20260904",
        option_type="PUT",
        bid=bid,
        ask=bid + 0.2,
        dte=4,
        event_tier="event_safe",
        price_source="broker",
        chain_source="broker",
        stock_price=52,
        max_contracts=1,
        delta=-0.15,
    )


def setup_book(root):
    with sqlite3.connect(root / "book.db") as db:
        db.executescript("""
        CREATE TABLE run_metadata(run_id, published_at, env, account_id, status, snapshot_json);
        CREATE TABLE portfolio_snapshots(run_id, captured_at, env, account_id, net_liquidation, positions_json);
        CREATE TABLE option_fills(env, account_id, fees, captured_at);
        CREATE TABLE account_cash_flows(env, account_id);
        CREATE TABLE settings(key, value);
        """)
    days = [date(2026, 7, 1) + timedelta(days=i) for i in range(66)]
    cache = {
        symbol: {
            "fetched_at": FINAL_CAPTURE,
            "rows": [
                dict(date=str(d), open=52, close=40 if symbol == "AAA" and d == days[-1] else 52)
                for d in days
                if d.weekday() < 5
            ],
        }
        for symbol in ("AAA", "BBB", "SPY")
    }
    (root / "prices.json").write_text(json.dumps(cache))
    return cache


def publish(
    root,
    day="2026-08-31",
    account="private-id",
    picks=None,
    cash=5000,
    complete=True,
    market_state="closed",
    signals=None,
):
    with sqlite3.connect(root / "book.db") as db:
        stamp = day + "T12:00:00+00:00"
        run = dict(
            coverage_complete=complete,
            coverage_total=2,
            coverage_scanned=2 if complete else 1,
            status="ready",
            quote_fetched_at={"AAA": stamp, "BBB": stamp},
            max_tradeable_age_sec=300,
        )
        if market_state is not None:
            run["market_state"] = market_state
        snap = dict(
            run=run,
            cash_available_for_csp=cash,
            csp_picks=[candidate("AAA", 2), candidate("BBB", 1)] if picks is None else picks,
            signals=[] if signals is None else signals,
        )
        for pick in [*snap["csp_picks"], *snap["signals"]]:
            pick.setdefault("quote_update_time", stamp)
            pick.setdefault("quote_fetched_at_utc", stamp)
        db.execute(
            "insert into run_metadata values (?,?,?,?,?,?)",
            (day + account, stamp, "SIMULATE", account, "ready", json.dumps(snap)),
        )


def run(root, code=0):
    args = ["--db", str(root / "book.db"), "--prices", str(root / "prices.json"), "--out", str(root / "reports")]
    assert main(args) == code
    report = sorted((root / "reports").glob("*/report.json"))[-1]
    assert "private-id" not in report.read_text()
    assert "SIMULATED" in report.with_name("report.md").read_text()
    return json.loads(report.read_text())


def test_empty_and_unknown_identity_are_not_performance(tmp_path):
    setup_book(tmp_path)
    assert run(tmp_path, 1)["accounts"] == []
    publish(tmp_path, account="")
    assert run(tmp_path, 1)["unscoped_runs"] == 1


def test_frozen_books_settle_once_no_reuse_or_cross_account(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path)
    publish(tmp_path, "2026-09-01")
    publish(tmp_path, account="other", cash=1)
    report = run(tmp_path)
    a, b = sorted(report["accounts"], key=lambda a: a["runs"], reverse=True)
    assert a["missing_nav_runs"] == 2
    current = a["books"]["current"]
    assert current["net"] == pytest.approx(-806.65)
    assert current["stress_net"] < current["net"]
    assert current["skips"]["capital_locked"] == 1
    assert a["books"]["reverse"]["net"] == pytest.approx(94.35)
    assert a["books"]["cash"]["net"] == 0
    assert b["books"]["current"]["trades"] == 0
    assert report["promotion"] == "blocked"
    assert run(tmp_path) == report


def test_incomplete_cash_does_not_seed_starting_budget(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path, "2026-08-28", cash=100, complete=False)
    publish(tmp_path, "2026-08-31", cash=5000)
    book = run(tmp_path)["accounts"][0]["books"]["current"]
    assert book["initial"] == 5000
    assert book["net"] == pytest.approx(-806.65)


def test_missing_expiry_never_recycles_collateral_or_cherry_picks(tmp_path):
    cache = setup_book(tmp_path)
    cache["AAA"]["rows"].pop()
    (tmp_path / "prices.json").write_text(json.dumps(cache))
    publish(tmp_path)
    publish(tmp_path, "2026-09-01")
    book = run(tmp_path)["accounts"][0]["books"]["current"]
    assert book["net"] is None
    assert book["skips"]["capital_locked"] == 1
    assert book["unknown"] == {"missing_expiry": 1}


def test_incomplete_latest_supersedes_prior_pick_and_unsafe_candidates_fail_closed(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path, "2026-08-30")
    publish(tmp_path, complete=False)
    publish(
        tmp_path,
        "2026-09-01",
        picks=[
            dict(candidate("AAA", 2), **change)
            for change in (
                {"event_tier": "event_unknown"},
                {"research_only": True},
                {"chain_source": "external"},
                {"max_contracts": 0},
                {"hard_blockers": ["risk"]},
            )
        ],
    )
    a = run(tmp_path)["accounts"][0]
    assert a["books"]["current"]["trades"] == 0
    assert a["skipped_runs"]["incomplete"] == 1


def test_decisions_do_not_consume_future_bars(tmp_path):
    cache = setup_book(tmp_path)
    publish(tmp_path)
    before = run(tmp_path)["accounts"][0]
    cache["AAA"]["rows"][-1]["close"] = 99
    (tmp_path / "prices.json").write_text(json.dumps(cache))
    after = run(tmp_path)["accounts"][0]
    assert before["decisions"] == after["decisions"]
    assert before["books"]["current"]["net"] != after["books"]["current"]["net"]


def test_guard_rejects_future_quote_and_historical_gate(tmp_path):
    setup_book(tmp_path)
    publish(
        tmp_path,
        picks=[
            dict(candidate("AAA", 2), quote_update_time="2026-08-31 11:00:00"),
            dict(candidate("BBB", 1), risk_gate="earnings_unknown"),
        ],
    )
    a = run(tmp_path)["accounts"][0]
    assert a["decisions"][0]["eligible"] == 0


def test_contract_specific_fetch_timestamp_is_required(tmp_path):
    setup_book(tmp_path)
    publish(
        tmp_path,
        picks=[
            candidate("AAA", 2),
            dict(candidate("AAA", 1), strike=49, quote_fetched_at_utc="2026-08-31T11:00:00+00:00"),
            dict(candidate("AAA", 0.5), strike=48),
        ],
    )
    with sqlite3.connect(tmp_path / "book.db") as db:
        data = json.loads(db.execute("select snapshot_json from run_metadata").fetchone()[0])
        data["csp_picks"][2].pop("quote_fetched_at_utc", None)
        db.execute("update run_metadata set snapshot_json=?", (json.dumps(data),))
    a = run(tmp_path)["accounts"][0]
    assert a["decisions"][0]["eligible"] == 1


@pytest.mark.parametrize(
    ("state", "eligible"),
    [("closed", 1), ("open", 0), ("unknown", 0), (None, 0)],
)
def test_market_state_gates_broker_timestamp(tmp_path, state, eligible):
    setup_book(tmp_path)
    publish(
        tmp_path,
        picks=[dict(candidate("AAA", 2), quote_update_time="2026-08-30 10:00:00")],
        market_state=state,
    )
    a = run(tmp_path)["accounts"][0]
    assert a["decisions"][0]["eligible"] == eligible


def test_unfinalized_terminal_candle_waits_for_finalization(tmp_path):
    cache = setup_book(tmp_path)
    publish(tmp_path, signals=[dict(candidate("AAA", 2), signal_type="csp")])

    def rewrite(capture=None):
        for record in cache.values():
            if capture is None:
                record.pop("fetched_at", None)
            else:
                record["fetched_at"] = capture
        (tmp_path / "prices.json").write_text(json.dumps(cache))

    rewrite("2026-09-04T18:00:00+00:00")
    intraday = run(tmp_path)["accounts"][0]
    assert intraday["books"]["current"]["net"] is None
    assert intraday["books"]["current"]["unknown"] == {"not_expired": 1}
    assert intraday["wheel_status"] == {"put_open": 1}

    rewrite(None)
    uncaptured = run(tmp_path)["accounts"][0]
    assert uncaptured["books"]["current"]["unknown"] == {"not_expired": 1}
    assert uncaptured["wheel_status"] == {"put_open": 1}

    rewrite(FINAL_CAPTURE)
    finalized = run(tmp_path)["accounts"][0]
    assert finalized["books"]["current"]["net"] == pytest.approx(-806.65)
    assert finalized["books"]["current"]["unknown"] == {}
    assert finalized["wheel_status"] == {"shares_open": 1}


def test_accounting_scope_and_missing_cache(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path)
    (tmp_path / "prices.json").unlink()
    with sqlite3.connect(tmp_path / "book.db") as db:
        db.execute(
            "insert into portfolio_snapshots select run_id,published_at,env,account_id,5000,'[]' from run_metadata"
        )
        db.execute("insert into option_fills values ('SIMULATE','someone-else',NULL,'2026-08-31')")
    a = run(tmp_path, 1)["accounts"][0]
    assert a["missing_nav_runs"] == a["missing_fees"] == 0
    assert a["investment_return_pct"] is None
    assert not a["books"]


def test_walk_forward_learns_only_after_settlement(tmp_path):
    cache = setup_book(tmp_path)
    for record in cache.values():
        record["rows"].extend(
            dict(date=str(day), open=52, close=52)
            for i in range(1, 100)
            if (day := date(2026, 9, 4) + timedelta(days=i)).weekday() < 5
        )
        record["fetched_at"] = "2027-03-01T23:00:00+00:00"
    (tmp_path / "prices.json").write_text(json.dumps(cache))
    for week in range(12):
        day = date(2026, 8, 31) + timedelta(weeks=week)
        publish(tmp_path, str(day), picks=[dict(candidate("BBB", 1), expiration=str(day + timedelta(days=4)))])
    a = run(tmp_path)["accounts"][0]
    assert [d["picks"]["adaptive"] for d in a["decisions"][:8]] == [None] * 8
    assert a["books"]["adaptive"]["trades"] == 4
    assert a["books"]["adaptive"]["checks"]["underpowered"]
    assert a["books"]["adaptive"]["checks"]["without_best"] == pytest.approx(283.05)


def test_malformed_cache_is_not_an_empty_replay(tmp_path):
    setup_book(tmp_path)
    (tmp_path / "prices.json").write_text("{")
    assert (
        main(
            [
                "--db",
                str(tmp_path / "book.db"),
                "--prices",
                str(tmp_path / "prices.json"),
                "--out",
                str(tmp_path / "out"),
            ]
        )
        == 2
    )
    assert not (tmp_path / "out").exists()


def test_damaged_archive_object_exits_2_without_report(tmp_path, capsys):
    setup_book(tmp_path)
    publish(tmp_path)
    args = [
        "--db",
        str(tmp_path / "book.db"),
        "--prices",
        str(tmp_path / "prices.json"),
        "--out",
        str(tmp_path / "reports"),
    ]
    assert main(args) == 0
    report = next((tmp_path / "reports").glob("*/report.json"))
    target = next((tmp_path / "reports" / "archive" / "prices").glob("*.json.gz"))
    damaged = bytearray(target.read_bytes())
    damaged[15] ^= 0xFF
    target.write_bytes(damaged)
    with pytest.raises(zlib.error):
        gzip.decompress(bytes(damaged))

    assert main(args) == 2
    captured = capsys.readouterr()
    assert "ORACLE failed (ValueError)" in captured.err
    assert str(target) not in captured.err
    assert sorted((tmp_path / "reports").glob("*/report.json")) == [report]


def test_market_archive_keeps_replaced_chains_and_deduplicates(tmp_path):
    import gzip

    from tools.oracle_archive import capture

    setup_book(tmp_path)
    db_path = tmp_path / "book.db"
    out = tmp_path / "archive"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
        CREATE TABLE option_chain_snapshots(ticker, expiration, right, stock_price, chain_json, source, as_of);
        INSERT INTO option_chain_snapshots VALUES ('AAA','20260904','PUT',52,'{"options":[{"bid":1}]}','broker','2026-08-31T14:00:00');
        INSERT INTO option_chain_snapshots VALUES ('AAA','20260904','PUT',52,'{"options":[{"bid":9}]}','external','2026-08-31T14:00:00');
        """)
    original = capture(db_path, out)
    assert len(original) == 1
    assert capture(db_path, out) == original
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE option_chain_snapshots SET chain_json=?", (json.dumps({"options": [{"bid": 2}]}),))
    assert capture(db_path, out) != original
    assert sorted(
        json.loads(gzip.decompress(p.read_bytes()))["chain"]["options"][0]["bid"] for p in out.glob("*.gz")
    ) == [1, 2]


def test_registry_fixes_policy_and_prospective_window(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path)
    out = tmp_path / "reports"
    args = ["--db", str(tmp_path / "book.db"), "--prices", str(tmp_path / "prices.json"), "--out", str(out)]
    assert main([*args, "--register"]) == 0
    registry = next((out / "registrations").glob("*.json"))
    assert main([*args, "--registration", str(registry)]) == 1
    result = json.loads(next(out.glob("*/report.json")).read_text())
    assert result["status"] == "no_prospective_runs"
    assert result["accounts"] == []
    registry.write_text(registry.read_text().replace("reverse", "modified"))
    assert main([*args, "--registration", str(registry)]) == 2


@pytest.mark.parametrize(
    "payload",
    ["{", json.dumps({"leveraged_etf_tickers": "SOXL"}), json.dumps(["SOXL"])],
)
def test_invalid_connection_config_fails_closed(tmp_path, monkeypatch, payload, capsys):
    setup_book(tmp_path)
    config = tmp_path / "connection.json"
    config.write_text(payload)
    monkeypatch.setenv("CONNECTION_CONFIG", str(config))
    out = tmp_path / "reports"
    assert main(["--register", "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert "ORACLE failed (ValueError)" in captured.err
    assert str(config) not in captured.err
    assert not out.exists()


def test_missing_explicit_config_fails_closed(tmp_path, monkeypatch, capsys):
    setup_book(tmp_path)
    missing = tmp_path / "no-such-config.json"
    monkeypatch.setenv("CONNECTION_CONFIG", str(missing))
    out = tmp_path / "reports"
    assert main(["--register", "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert "ORACLE failed (ValueError)" in captured.err
    assert str(missing) not in captured.err
    assert not out.exists()


def test_empty_explicit_config_path_fails_closed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CONNECTION_CONFIG", "")
    out = tmp_path / "reports"
    assert main(["--register", "--out", str(out)]) == 2
    captured = capsys.readouterr()
    assert "ORACLE failed (ValueError)" in captured.err
    assert not out.exists()


def test_deferred_config_read_denial_cannot_restore_defaults(tmp_path, monkeypatch):
    import builtins

    setup_book(tmp_path)
    publish(tmp_path, picks=[candidate("BBB", 1)])
    config = tmp_path / "connection.json"
    config.write_text(json.dumps({"leveraged_etf_tickers": ["BBB"]}))
    monkeypatch.setenv("CONNECTION_CONFIG", str(config))
    real_read_text = Path.read_text
    real_open = builtins.open
    reads = 0

    def read_text(self, *args, **kwargs):
        nonlocal reads
        if self == config:
            reads += 1
            if reads > 1:
                raise PermissionError("reread denied")
        return real_read_text(self, *args, **kwargs)

    def open_once(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and Path(file) == config:
            raise PermissionError("reread denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(builtins, "open", open_once)
    a = run(tmp_path)["accounts"][0]
    assert reads == 1
    assert a["decisions"][0]["eligible"] == 0
    assert a["books"]["current"]["trades"] == 0


def test_absent_default_config_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("CONNECTION_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "reports"
    assert main(["--register", "--out", str(out)]) == 0
    assert next((out / "registrations").glob("*.json"))


def test_custom_leveraged_ticker_config_is_applied(tmp_path, monkeypatch):
    setup_book(tmp_path)
    publish(tmp_path, picks=[candidate("BBB", 1)])
    config = tmp_path / "connection.json"
    config.write_text(json.dumps({"leveraged_etf_tickers": ["BBB"]}))
    monkeypatch.setenv("CONNECTION_CONFIG", str(config))
    a = run(tmp_path)["accounts"][0]
    assert a["decisions"][0]["eligible"] == 0
    assert a["books"]["current"]["trades"] == 0


def test_oracle_cli_preserves_inherited_logs_and_sdk_profile(tmp_path):
    logs = tmp_path / "logs"
    originals = {}
    for kind in ("api", "moomoo"):
        folder = logs / kind
        folder.mkdir(parents=True)
        for index in range(7):
            path = folder / f"{kind}_2026010{index}_000000.log"
            raw = f"existing-{kind}-{index}".encode()
            path.write_bytes(raw)
            originals[f"{kind}/{path.name}"] = raw
    before_tree = sorted(p.relative_to(logs).as_posix() for p in logs.rglob("*"))
    home = tmp_path / "home"
    home.mkdir()
    out = tmp_path / "reports"
    config = tmp_path / "valid-config.json"
    config.write_text("{}")
    env = os.environ.copy()
    env.update(
        {
            "WHEEL_LOG_DIR": str(logs),
            "HOME": str(home),
            "APPDATA": str(home),
            "CONNECTION_CONFIG": str(config),
        }
    )
    completed = subprocess.run(
        [sys.executable, "-m", "tools.oracle", "--register", "--out", str(out)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert sorted(p.relative_to(logs).as_posix() for p in logs.rglob("*")) == before_tree
    assert {p.relative_to(logs).as_posix(): p.read_bytes() for p in logs.rglob("*.log")} == originals
    assert not (home / ".com.moomoo.OpenD").exists()
    assert not (home / "com.moomoo.OpenD").exists()


def test_published_order_differs_from_reselected_and_bad_credit_is_excluded(tmp_path):
    setup_book(tmp_path)
    publish(
        tmp_path, picks=[candidate("AAA", 2), candidate("BBB", 1), dict(candidate("AAA", 0.05), strike=49, ask=0.5)]
    )
    with sqlite3.connect(tmp_path / "book.db") as db:
        data = json.loads(db.execute("select snapshot_json from run_metadata").fetchone()[0])
        data["signals"] = data["csp_picks"][1:]
        db.execute("update run_metadata set snapshot_json=?", (json.dumps(data),))
    before = (tmp_path / "book.db").read_bytes()
    a = run(tmp_path)["accounts"][0]
    assert a["books"]["published"]["net"] == 94.35
    assert a["books"]["current"]["net"] == -806.65
    assert a["decisions"][0]["eligible"] == 2
    assert before == (tmp_path / "book.db").read_bytes()


def test_markout_first_ready_daily_pick_requires_new_quote_and_both_sides(tmp_path):
    setup_book(tmp_path)
    publish(tmp_path)
    with sqlite3.connect(tmp_path / "book.db") as db:
        data = json.loads(db.execute("select snapshot_json from run_metadata").fetchone()[0])
        db.execute("delete from run_metadata")
        for i, stamp in enumerate(["14:00", "14:30", "15:00", "15:05", "15:10"]):
            at = f"2026-08-31T{stamp}:00+00:00"
            data["run"].update(market_state="open", quote_fetched_at={"AAA": at, "BBB": at})
            for r in data["csp_picks"]:
                r["quote_update_time"] = "2026-08-31T14:59:00+00:00" if i == 2 else at
                r["quote_fetched_at_utc"] = at
            if i:
                data["csp_picks"] = [dict(data["csp_picks"][0], bid=0.7, ask=1 if i == 3 else 0.8)]
            db.execute(
                "insert into run_metadata values (?,?,?,?,?,?)",
                (str(i), at, "SIMULATE", "private-id", "ready", json.dumps(data)),
            )
    (tmp_path / "prices.json").unlink()
    a = run(tmp_path, 1)["accounts"][0]["markouts"]
    assert a["current"]["observed"] == 1
    assert a["current"]["median_net"] == 98.7
    assert a["reverse"]["missing"] == 1
    assert a["reverse"]["median_net"] is None
    assert a["paired"]["distinct"] == 1
    assert a["paired"]["matched"] == 0
