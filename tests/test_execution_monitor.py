"""Tests for the read-only execution monitor server and health/status payloads."""

from __future__ import annotations

import base64
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

from execution.ledger import ExecutionLedger
from execution.monitor import build_monitor_snapshot, main, make_monitor_handler


def _write_heartbeat(path, *, updated_at: datetime, running: bool = True, interval_sec: float = 300.0) -> None:
    path.write_text(
        json.dumps(
            {
                "updated_at_utc": updated_at.isoformat(),
                "started_at_utc": updated_at.isoformat(),
                "pid": 4242,
                "env": "SIMULATE",
                "account": "opaque123",
                "interval_sec": interval_sec,
                "running": running,
                "cycle_count": 3,
                "status": "skipped",
                "reason": "outside US regular trading hours",
                "killed": False,
                "submitted": 0,
                "blocked": 0,
                "skipped": 0,
                "errors": 0,
                "reconciled": 0,
                "run_id": "",
            }
        ),
        encoding="utf-8",
    )


def test_build_monitor_snapshot_healthy_and_redacts_account(tmp_path):
    ledger_path = tmp_path / "ledger.db"
    heartbeat_path = tmp_path / "ledger.db.heartbeat.json"
    log_dir = tmp_path / "logs"
    (log_dir / "moomoo").mkdir(parents=True)
    (log_dir / "moomoo" / "moomoo_20261128_170000.log").write_text("line1\nline2\n", encoding="utf-8")

    ledger = ExecutionLedger(ledger_path)
    ledger.approve_action("SIMULATE", "SECRET-9999", "AAPL:SHARES_FREE", max_contracts=1)
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    _write_heartbeat(heartbeat_path, updated_at=now - timedelta(seconds=30), running=True)

    snap = build_monitor_snapshot(
        env="SIMULATE",
        account_id="SECRET-9999",
        ledger_path=ledger_path,
        heartbeat_path=heartbeat_path,
        log_dir=log_dir,
        now_utc=now,
        tcp_probe_fn=lambda host, port: {"reachable": True, "host": host, "port": port, "error": ""},
    )

    assert snap["ok"] is True
    assert snap["status"] == "healthy"
    assert snap["daemon"]["fresh"] is True
    assert snap["recent_logs"] == ["line1", "line2"]
    assert "SECRET-9999" not in json.dumps(snap)


def test_build_monitor_snapshot_reads_the_ledger_without_writing_it(tmp_path):
    ledger_path = tmp_path / "ledger.db"
    heartbeat_path = tmp_path / "ledger.db.heartbeat.json"
    ledger = ExecutionLedger(ledger_path)
    ledger.trip_kill_switch("SIMULATE", "ACCT-1", "test trip")
    before = ledger_path.read_bytes()

    snap = build_monitor_snapshot(
        env="SIMULATE",
        account_id="ACCT-1",
        ledger_path=ledger_path,
        heartbeat_path=heartbeat_path,
        now_utc=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        tcp_probe_fn=lambda host, port: {"reachable": True, "host": host, "port": port, "error": ""},
    )

    assert snap["control_state"]["killed"] is True
    assert ledger_path.read_bytes() == before
    assert ExecutionLedger(ledger_path).get_control_state("SIMULATE", "ACCT-1")["kill_reason"] == "test trip"


def test_build_monitor_snapshot_does_not_create_a_missing_ledger(tmp_path):
    ledger_path = tmp_path / "missing.db"
    snap = build_monitor_snapshot(
        env="SIMULATE",
        account_id="ACCT-1",
        ledger_path=ledger_path,
        heartbeat_path=tmp_path / "missing.db.heartbeat.json",
        now_utc=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        tcp_probe_fn=lambda host, port: {"reachable": False, "host": host, "port": port, "error": "down"},
    )
    assert snap["ledger_exists"] is False
    assert not ledger_path.exists()


def test_build_monitor_snapshot_redacts_the_account_inside_intent_keys(tmp_path):
    ledger_path = tmp_path / "ledger.db"
    ledger = ExecutionLedger(ledger_path)
    ledger.reserve_intent(
        env="SIMULATE",
        account_id="SECRET-9999",
        run_id="run-1",
        action_id="act-1",
        revision="rev-1",
        verdict="CLOSE",
        ticker="AAPL",
        contract_code="US.AAPL261120P150000",
        side="BUY",
        qty=1,
        limit_price=0.5,
        notional=50.0,
        trading_day="2026-11-28",
    )

    snap = build_monitor_snapshot(
        env="SIMULATE",
        account_id="SECRET-9999",
        ledger_path=ledger_path,
        heartbeat_path=tmp_path / "ledger.db.heartbeat.json",
        now_utc=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc),
        tcp_probe_fn=lambda host, port: {"reachable": True, "host": host, "port": port, "error": ""},
    )

    dumped = json.dumps(snap)
    assert "SECRET-9999" not in dumped
    assert snap["recent_orders"][0]["intent_key"].startswith("SIMULATE|")
    assert snap["recent_orders"][0]["intent_key"].endswith("|run-1|act-1|rev-1|single")


def test_build_monitor_snapshot_degraded_when_heartbeat_stale_or_killed(tmp_path):
    ledger_path = tmp_path / "ledger.db"
    heartbeat_path = tmp_path / "ledger.db.heartbeat.json"
    ledger = ExecutionLedger(ledger_path)
    ledger.trip_kill_switch("SIMULATE", "ACCT-1", "test trip")
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    _write_heartbeat(heartbeat_path, updated_at=now - timedelta(hours=2), running=True, interval_sec=300.0)

    snap = build_monitor_snapshot(
        env="SIMULATE",
        account_id="ACCT-1",
        ledger_path=ledger_path,
        heartbeat_path=heartbeat_path,
        log_dir=tmp_path / "logs",
        now_utc=now,
        tcp_probe_fn=lambda host, port: {"reachable": True, "host": host, "port": port, "error": ""},
    )

    assert snap["ok"] is False
    assert snap["status"] == "degraded"
    assert snap["daemon"]["fresh"] is False
    assert snap["control_state"]["killed"] is True


def test_monitor_cli_refuses_non_loopback_without_auth_token(tmp_path):
    rc = main(["--host", "0.0.0.0", "--ledger-path", str(tmp_path / "ledger.db"), "--auth-token", ""])
    assert rc == 2


def test_monitor_http_auth_and_health_status(tmp_path):
    snapshot_state = {
        "ok": True,
        "status": "healthy",
        "timestamp_utc": "2026-11-28T12:00:00+00:00",
        "env": "SIMULATE",
        "account": "opaque",
        "ledger_exists": True,
        "opend": {"reachable": True, "host": "127.0.0.1", "port": 11111, "error": ""},
        "daemon": {"present": True, "fresh": True, "running": True, "age_sec": 5.0, "data": {}},
        "control_state": {"killed": False, "consecutive_errors": 0},
        "daily_stats": {"order_count": 0, "notional": 0.0},
        "approvals": [],
        "active_orders": [],
        "recent_orders": [],
        "recent_logs": [],
    }
    handler = make_monitor_handler(
        snapshot_fn=lambda: snapshot_state,
        trusted_hosts=frozenset({"truenas.local"}),
        auth_token="secret-token-123",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        # /health does not require auth
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        # /api/status rejects unauthenticated requests with 401
        req_unauth = urllib.request.Request(f"http://127.0.0.1:{port}/api/status")
        try:
            urllib.request.urlopen(req_unauth)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # Non-ASCII credentials are rejected with 401, never a dropped connection.
        req_nonascii = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={"Host": "truenas.local", "Authorization": "Bearer café"},
        )
        try:
            urllib.request.urlopen(req_nonascii)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # /api/status rejects untrusted Host header with 403
        req_bad_host = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={"Host": "evil.example:8001", "Authorization": "Bearer secret-token-123"},
        )
        try:
            urllib.request.urlopen(req_bad_host)
            raise AssertionError("expected 403")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        # Basic auth succeeds on trusted host
        basic = base64.b64encode(b"wheel:secret-token-123").decode("ascii")
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/status",
            headers={"Host": "truenas.local", "Authorization": f"Basic {basic}"},
        )
        with urllib.request.urlopen(req_ok) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8"))["status"] == "healthy"
    finally:
        server.shutdown()
        server.server_close()
