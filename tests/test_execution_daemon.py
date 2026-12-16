"""Focused tests for the execution daemon, webhook notifier, and operator CLI.

The daemon and CLI are exercised against a real ``ExecutionLedger`` (temp
SQLite) and fake broker/connection objects. No Moomoo SDK call, network socket,
or app wiring is involved, so the session gate, the kill switch, the webhook
target policy, and the REAL-money guards are proven in isolation.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import run_execution
from core.broker_protocol import FORBIDDEN_SDK_MEMBERS
from core.utils import MARKET_TIMEZONE
from execution.broker import BrokerOrder, OrderSubmitResult
from execution.daemon import (
    DEFAULT_INTERVAL_SEC,
    ExecutionDaemon,
    InstanceLock,
    format_cycle_notification,
    in_regular_session,
    needs_refresh,
    notify_webhook,
    webhook_target_allowed,
)
from execution.engine import CycleReport, ExecutionEngine, RiskLimits
from execution.ledger import ExecutionLedger

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV = "SIMULATE"
ACCOUNT = "ACC-1"
RUN_ID = "run-1"
REVISION = "rev-1"
MONDAY_ET = datetime(2026, 10, 26, 11, 0, tzinfo=MARKET_TIMEZONE)
NOW_UTC = MONDAY_ET.astimezone(timezone.utc)
PUT_EXP = "2026-11-20"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class StubEngine:
    """Engine stand-in: records the calls the daemon makes and returns reports."""

    def __init__(self, ledger: ExecutionLedger, *, reports=None, env: str = ENV, account_id: str = ACCOUNT):
        self.ledger = ledger
        self.env = env
        self.account_id = account_id
        self.limits = RiskLimits()
        self.reports = list(reports or [])
        self.snapshots: list = []
        self.calls = 0

    def run_once(self, snapshot, *, now_et=None, now_utc=None):
        self.calls += 1
        self.snapshots.append(snapshot)
        if self.reports:
            return self.reports.pop(0)
        return CycleReport(status="completed", reason="no action", env=self.env, account_id=self.account_id)


class FakeExecutionBroker:
    """``MoomooExecutionBroker`` stand-in that records its constructor kwargs."""

    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = dict(kwargs)
        self.env = kwargs.get("env", ENV)
        self.account_id = str(kwargs.get("account_id") or "")
        self.dry_run = bool(kwargs.get("dry_run", True))
        self.last_error = None
        self.open_orders: list[BrokerOrder] = []
        self.submitted: list = []
        self.connected = 0
        self.closed = 0
        FakeExecutionBroker.instances.append(self)

    def connect(self) -> bool:
        self.connected += 1
        if not self.account_id:
            self.account_id = "ACC-LIVE"
        return True

    def close(self) -> None:
        self.closed += 1

    def supports_combo_orders(self) -> bool:
        return bool(self.kwargs.get("enable_combo_orders"))

    def list_open_orders(self) -> list[BrokerOrder]:
        return list(self.open_orders)

    def get_order(self, order_id: str):
        return next((order for order in self.open_orders if order.order_id == order_id), None)

    def place_limit_order(self, req) -> OrderSubmitResult:
        self.submitted.append(req)
        if self.dry_run:
            return OrderSubmitResult(ok=True, order_id=f"DRYRUN-{len(self.submitted)}", status="WORKING", dry_run=True)
        order = BrokerOrder(
            order_id=f"ord-{len(self.submitted)}",
            contract_code=req.contract_code,
            side=req.side,
            qty=req.qty,
            filled_qty=0,
            price=req.limit_price,
            avg_fill_price=None,
            status="WORKING",
        )
        self.open_orders.append(order)
        return OrderSubmitResult(ok=True, order_id=order.order_id, status="WORKING")

    def place_combo_limit_order(self, req) -> OrderSubmitResult:
        raise AssertionError("combo orders are not part of this test surface")

    def modify_limit_order(self, order_id: str, *, qty: int, limit_price: float) -> OrderSubmitResult:
        raise AssertionError("the daemon must never modify an order")

    def cancel_limit_order(self, order_id: str) -> OrderSubmitResult:
        raise AssertionError("the daemon must never cancel a single order")

    def cancel_all_orders(self) -> OrderSubmitResult:
        self.open_orders.clear()
        return OrderSubmitResult(ok=True, order_id=None, status="CANCELLED")


class FakeConnection:
    """Read-only ``MoomooConnection`` stand-in with the two fetcher methods used."""

    def __init__(self, positions=None, quotes=None):
        self.positions = dict(positions or {})
        self.quotes = dict(quotes or {})
        self.quote_calls: list[list[str]] = []
        self.portfolio_calls = 0

    def get_portfolio(self) -> dict:
        self.portfolio_calls += 1
        return {"positions": {code: dict(row) for code, row in self.positions.items()}}

    def get_option_quotes(self, codes):
        self.quote_calls.append(list(codes))
        return {code: dict(self.quotes[code]) for code in codes if code in self.quotes}


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #
@pytest.fixture
def ledger(tmp_path) -> ExecutionLedger:
    return ExecutionLedger(tmp_path / "execution.db")


@pytest.fixture
def stub(ledger) -> StubEngine:
    return StubEngine(ledger)


def daemon_under_test(stub, **overrides) -> ExecutionDaemon:
    options = {
        "engine": stub,
        "snapshot_provider": lambda: None,
        "interval_sec": 0.01,
        "now_et_fn": lambda: MONDAY_ET,
    }
    options.update(overrides)
    return ExecutionDaemon(**options)


def fresh_snapshot(*, age_sec: int = 30, actions=(), lanes=None) -> dict:
    lanes = lanes or {}
    return {
        "run": {
            "run_id": RUN_ID,
            "status": "ready",
            "quote_fetched_at": {"AAPL": (NOW_UTC - timedelta(seconds=age_sec)).isoformat()},
            "max_tradeable_age_sec": 300,
            "coverage_scanned": 2,
            "coverage_total": 2,
            "coverage_complete": True,
        },
        "signals": lanes.get("signals", []),
        "csp_picks": lanes.get("csp_picks", []),
        "cc_decisions": lanes.get("cc_decisions", []),
        "roll_candidates": lanes.get("roll_candidates", []),
        "next_actions": list(actions),
        "preset": {},
    }


class FakeResponse:
    def __init__(self, status: int = 200):
        self.status = status
        self.closed = False

    def close(self) -> None:
        self.closed = True


class RecordingOpener:
    """``urlopen`` stand-in: records the request and returns a canned response."""

    def __init__(self, *, status: int = 200, error: Exception | None = None):
        self.status = status
        self.error = error
        self.requests: list = []
        self.timeouts: list = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return FakeResponse(self.status)


# --------------------------------------------------------------------------- #
# InstanceLock
# --------------------------------------------------------------------------- #
def test_instance_lock_acquires_and_releases(tmp_path):
    path = tmp_path / "daemon.lock"
    lock = InstanceLock(path).acquire()
    assert path.exists()
    assert path.read_text(encoding="utf-8").strip().isdigit()
    lock.release()
    assert not path.exists()


def test_instance_lock_blocks_a_second_instance(tmp_path):
    path = tmp_path / "daemon.lock"
    first = InstanceLock(path).acquire()
    try:
        with pytest.raises(RuntimeError) as excinfo:
            InstanceLock(path).acquire()
        assert str(path) in str(excinfo.value)
        with pytest.raises(RuntimeError):
            with InstanceLock(path):
                pytest.fail("a second instance must not enter the lock")
    finally:
        first.release()
    InstanceLock(path).acquire().release()


def test_instance_lock_releases_on_exception(tmp_path):
    path = tmp_path / "nested" / "daemon.lock"
    with pytest.raises(ValueError):
        with InstanceLock(path):
            raise ValueError("boom")
    assert not path.exists()
    InstanceLock(path).acquire().release()


# --------------------------------------------------------------------------- #
# Webhook policy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "url",
    ["https://hooks.example.com/x", "http://127.0.0.1:8000/hook", "http://localhost:9000/h", "http://[::1]:8000/h"],
)
def test_webhook_targets_that_are_allowed(url):
    assert webhook_target_allowed(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",
        "http://10.0.0.5/hook",
        "file:///tmp/hook",
        "ftp://127.0.0.1/hook",
        "https://user:secret@example.com/hook",
        "",
        "not-a-url",
    ],
)
def test_webhook_targets_that_are_refused(url):
    assert webhook_target_allowed(url) is False


def test_notify_webhook_posts_json_and_accepts_2xx():
    opener = RecordingOpener(status=204)
    assert notify_webhook("https://hooks.example.com/x", {"text": "hi"}, timeout=2.5, opener=opener) is True
    request = opener.requests[0]
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data.decode("utf-8")) == {"text": "hi"}
    assert opener.timeouts == [2.5]


def test_notify_webhook_accepts_loopback_http():
    opener = RecordingOpener(status=200)
    assert notify_webhook("http://127.0.0.1:8000/hook", {"text": "hi"}, opener=opener) is True
    assert len(opener.requests) == 1


def test_notify_webhook_refuses_a_remote_http_target_without_calling_it():
    opener = RecordingOpener(status=200)
    assert notify_webhook("http://example.com/hook", {"text": "hi"}, opener=opener) is False
    assert opener.requests == []


def test_notify_webhook_swallows_network_errors():
    opener = RecordingOpener(error=OSError("connection refused"))
    assert notify_webhook("https://hooks.example.com/x", {"text": "hi"}, opener=opener) is False


def test_notify_webhook_returns_false_for_an_error_status():
    assert notify_webhook("https://hooks.example.com/x", {"text": "hi"}, opener=RecordingOpener(status=500)) is False


def test_format_cycle_notification_hides_the_raw_account_id():
    report = CycleReport(
        status="completed",
        reason="1 action(s) evaluated",
        env="SIMULATE",
        account_id="RAW-ACCOUNT-987654",
        run_id=RUN_ID,
        submitted=1,
        errors=0,
    )
    payload = format_cycle_notification(report, opaque_account="abc123def456")
    assert "RAW-ACCOUNT-987654" not in json.dumps(payload)
    assert payload["report"]["account_id"] == "abc123def456"
    assert payload["report"]["submitted"] == 1
    assert "submitted 1" in payload["text"] and "abc123def456" in payload["text"]


# --------------------------------------------------------------------------- #
# Session gate and staleness
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "now_et,expected",
    [
        (datetime(2026, 10, 26, 9, 29, tzinfo=MARKET_TIMEZONE), False),
        (datetime(2026, 10, 26, 9, 30, tzinfo=MARKET_TIMEZONE), True),
        (datetime(2026, 10, 26, 12, 0, tzinfo=MARKET_TIMEZONE), True),
        (datetime(2026, 10, 26, 16, 0, tzinfo=MARKET_TIMEZONE), True),
        (datetime(2026, 10, 26, 16, 1, tzinfo=MARKET_TIMEZONE), False),
        (datetime(2026, 10, 25, 11, 0, tzinfo=MARKET_TIMEZONE), False),  # Sunday
    ],
)
def test_in_regular_session(now_et, expected):
    assert in_regular_session(now_et) is expected


def test_needs_refresh_treats_missing_and_stale_runs_as_stale():
    assert needs_refresh(None, MONDAY_ET) is True
    assert needs_refresh({}, MONDAY_ET) is True
    assert needs_refresh({"run": {"run_id": RUN_ID}}, MONDAY_ET) is True  # no quote evidence
    assert needs_refresh(fresh_snapshot(), MONDAY_ET) is False
    assert needs_refresh(fresh_snapshot(age_sec=600), MONDAY_ET) is True  # stale quotes


# --------------------------------------------------------------------------- #
# run_cycle
# --------------------------------------------------------------------------- #
def test_run_cycle_skips_outside_rth_without_touching_broker_or_refresh(stub):
    snapshot_calls: list = []
    refresh_calls: list = []
    daemon = daemon_under_test(
        stub,
        snapshot_provider=lambda: snapshot_calls.append(1),
        refresh_provider=lambda: refresh_calls.append(1),
        now_et_fn=lambda: datetime(2026, 10, 25, 11, 0, tzinfo=MARKET_TIMEZONE),  # Sunday
    )
    report = daemon.run_cycle()
    assert report.status == "skipped"
    assert "regular trading hours" in report.reason
    assert (snapshot_calls, refresh_calls, stub.calls) == ([], [], 0)


def test_run_cycle_refreshes_a_missing_snapshot_during_rth(stub):
    snapshots = [None, fresh_snapshot()]
    refresh_calls: list = []
    daemon = daemon_under_test(
        stub,
        snapshot_provider=lambda: snapshots.pop(0),
        refresh_provider=lambda: refresh_calls.append(1),
    )
    report = daemon.run_cycle()
    assert report.status == "completed"
    assert refresh_calls == [1]
    assert stub.snapshots == [fresh_snapshot()] or stub.snapshots[0]["run"]["run_id"] == RUN_ID


def test_run_cycle_does_not_refresh_a_fresh_snapshot(stub):
    refresh_calls: list = []
    daemon = daemon_under_test(
        stub,
        snapshot_provider=fresh_snapshot,
        refresh_provider=lambda: refresh_calls.append(1),
    )
    daemon.run_cycle()
    assert refresh_calls == []
    assert stub.calls == 1


def test_run_cycle_returns_at_once_when_the_kill_switch_is_tripped(stub):
    stub.ledger.trip_kill_switch(ENV, ACCOUNT, "manual stop")
    snapshot_calls: list = []
    refresh_calls: list = []
    daemon = daemon_under_test(
        stub,
        snapshot_provider=lambda: snapshot_calls.append(1),
        refresh_provider=lambda: refresh_calls.append(1),
    )
    report = daemon.run_cycle()
    assert report.status == "killed" and report.killed is True
    assert "manual stop" in report.reason
    assert (snapshot_calls, refresh_calls, stub.calls) == ([], [], 0)


def test_run_cycle_reports_a_failed_refresh_without_raising(stub):
    def boom():
        raise RuntimeError("OpenD is down")

    notifications: list = []
    daemon = daemon_under_test(
        stub,
        refresh_provider=boom,
        notify_fn=lambda url, payload: notifications.append(payload),
        webhook_url="https://hooks.example.com/x",
    )
    report = daemon.run_cycle()
    assert report.status == "error" and report.errors == 1
    assert "OpenD is down" in report.reason
    assert len(notifications) == 1


@pytest.mark.parametrize(
    "report,expected",
    [
        (CycleReport(status="completed", reason="nothing to do"), 0),
        (CycleReport(status="completed", reason="filled", submitted=1), 1),
        (CycleReport(status="halted", reason="breaker", errors=1, killed=True), 1),
    ],
)
def test_run_cycle_notifies_only_on_submitted_errors_or_killed(stub, report, expected):
    notifications: list = []
    stub.reports = [report]
    daemon = daemon_under_test(
        stub,
        snapshot_provider=fresh_snapshot,
        notify_fn=lambda url, payload: notifications.append(payload),
        webhook_url="https://hooks.example.com/x",
    )
    daemon.run_cycle()
    assert len(notifications) == expected


def test_run_cycle_skips_notification_without_a_webhook_url(stub):
    notifications: list = []
    stub.reports = [CycleReport(status="completed", reason="filled", submitted=1)]
    daemon = daemon_under_test(
        stub,
        snapshot_provider=fresh_snapshot,
        notify_fn=lambda url, payload: notifications.append(payload),
    )
    daemon.run_cycle()
    assert notifications == []


def test_interval_validation_falls_back_to_the_default(stub):
    assert daemon_under_test(stub).interval_sec == pytest.approx(0.01)
    for bad in (0, -5, float("nan"), "soon"):
        assert daemon_under_test(stub, interval_sec=bad).interval_sec == DEFAULT_INTERVAL_SEC


# --------------------------------------------------------------------------- #
# run_loop
# --------------------------------------------------------------------------- #
def test_run_loop_stops_immediately_when_a_cycle_is_killed(stub, tmp_path):
    lock_path = tmp_path / "loop.lock"
    stub.reports = [
        CycleReport(status="completed", reason="fine"),
        CycleReport(status="halted", reason="breaker tripped", killed=True),
        CycleReport(status="completed", reason="must never run"),
    ]
    daemon = daemon_under_test(
        stub,
        snapshot_provider=fresh_snapshot,
        lock_path=lock_path,
        sleep_fn=lambda seconds: None,
    )
    reports = daemon.run_loop()
    assert [report.status for report in reports] == ["completed", "halted"]
    assert stub.calls == 2
    assert not lock_path.exists()


def test_run_loop_stops_on_the_stop_event(stub, tmp_path):
    stop_event = threading.Event()
    daemon = daemon_under_test(
        stub,
        snapshot_provider=fresh_snapshot,
        lock_path=tmp_path / "loop.lock",
        sleep_fn=lambda seconds: stop_event.set(),
    )
    reports = daemon.run_loop(stop_event=stop_event)
    assert len(reports) == 1 and stub.calls == 1


def test_run_loop_honours_an_already_set_stop_event(stub):
    stop_event = threading.Event()
    stop_event.set()
    daemon = daemon_under_test(stub, snapshot_provider=fresh_snapshot, sleep_fn=lambda seconds: None)
    assert daemon.run_loop(stop_event=stop_event) == []
    assert stub.calls == 0


def test_run_loop_honours_max_cycles(stub):
    daemon = daemon_under_test(stub, snapshot_provider=fresh_snapshot, sleep_fn=lambda seconds: None)
    assert len(daemon.run_loop(max_cycles=3)) == 3
    assert stub.calls == 3


def test_run_loop_refuses_a_concurrent_instance(stub, tmp_path):
    lock_path = tmp_path / "loop.lock"
    holder = InstanceLock(lock_path).acquire()
    try:
        daemon = daemon_under_test(stub, snapshot_provider=fresh_snapshot, lock_path=lock_path)
        with pytest.raises(RuntimeError):
            daemon.run_loop(max_cycles=1)
        assert stub.calls == 0
    finally:
        holder.release()


# --------------------------------------------------------------------------- #
# CLI: ledger commands
# --------------------------------------------------------------------------- #
def cli(tmp_path, capsys, *args):
    """Run the CLI with a private ledger and capture its JSON stdout."""
    base = ["--ledger-path", str(tmp_path / "cli.db"), "--account-id", ACCOUNT]
    code = run_execution.main([*base, *args])
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else None
    return code, payload, captured


def test_status_reports_the_ledger_state_without_broker_calls(tmp_path, capsys):
    code, payload, _ = cli(tmp_path, capsys, "--status")
    assert code == 0
    assert set(payload) == {
        "env",
        "account",
        "ledger_path",
        "control_state",
        "daily_stats",
        "approvals",
        "active_orders",
        "recent_orders",
    }
    assert payload["env"] == ENV and payload["account"] != ACCOUNT
    assert payload["control_state"]["killed"] is False
    assert (tmp_path / "cli.db").exists()


def test_kill_and_unkill_round_trip(tmp_path, capsys):
    code, payload, _ = cli(tmp_path, capsys, "--kill", "manual stop")
    assert code == 0 and payload["control_state"]["killed"] is True
    assert payload["control_state"]["kill_reason"] == "manual stop"

    code, payload, _ = cli(tmp_path, capsys, "--unkill")
    assert code == 0 and payload["control_state"]["killed"] is False
    assert payload["control_state"]["kill_reason"] == ""


def test_approve_and_revoke_round_trip(tmp_path, capsys):
    code, payload, _ = cli(
        tmp_path, capsys, "--approve", "act-1", "--revision", REVISION, "--max-contracts", "2", "--note", "ok"
    )
    assert code == 0
    assert payload["approval"]["action_id"] == "act-1" and payload["approval"]["max_contracts"] == 2
    assert payload["approval"]["account_id"] != ACCOUNT

    _, status, _ = cli(tmp_path, capsys, "--status")
    assert [row["action_id"] for row in status["approvals"]] == ["act-1"]

    code, payload, _ = cli(tmp_path, capsys, "--revoke", "act-1")
    assert code == 0 and payload["revoked"] is True
    _, status, _ = cli(tmp_path, capsys, "--status")
    assert status["approvals"] == []


def test_account_id_is_required_for_ledger_commands(tmp_path, capsys, monkeypatch):
    context = {
        "env": ENV,
        "host": "127.0.0.1",
        "port": 11111,
        "security_firm": "FUTUSECURITIES",
        "account_id": "",
        "db_path": str(tmp_path / "options.db"),
        "ledger_path": str(tmp_path / "empty.db"),
        "lock_path": str(tmp_path / "empty.db.lock"),
    }
    monkeypatch.setattr(run_execution, "_context", lambda args: dict(context))
    assert run_execution.main(["--status"]) == 2
    assert not (tmp_path / "empty.db").exists()


# --------------------------------------------------------------------------- #
# CLI: safety gates
# --------------------------------------------------------------------------- #
def test_realmoney_without_confirm_real_is_refused(tmp_path, capsys):
    code, payload, captured = cli(tmp_path, capsys, "--kill", "x", "--realmoney")
    assert code == 2 and payload is None
    assert "--confirm-real" in captured.err
    assert not (tmp_path / "cli.db").exists()


def test_probe_sim_refuses_realmoney(tmp_path, capsys):
    code, payload, captured = cli(tmp_path, capsys, "--probe-sim", "--realmoney", "--confirm-real")
    assert code == 2 and payload is None
    assert "--realmoney" in captured.err


def test_no_rth_check_is_refused_in_real_mode(tmp_path, capsys):
    code, _, captured = cli(tmp_path, capsys, "--once", "--realmoney", "--confirm-real", "--no-rth-check")
    assert code == 2
    assert "--no-rth-check" in captured.err


def test_interval_below_the_minimum_is_rejected(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_execution.main(["--loop", "--interval-sec", "10"])
    assert excinfo.value.code == 2
    assert "--interval-sec" in capsys.readouterr().err


def test_pin_is_never_a_cli_argument(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_execution.main(["--once", "--pin", "123456"])
    assert excinfo.value.code == 2
    assert "--pin" in capsys.readouterr().err


def test_pin_provider_reads_a_file_and_never_echoes(tmp_path, monkeypatch, capsys):
    pin_file = tmp_path / "pin.txt"
    pin_file.write_text("987654\n", encoding="utf-8")
    monkeypatch.setenv("MOOMOO_TRADE_PIN_FILE", str(pin_file))
    provider = run_execution.make_pin_provider()
    assert provider() == "987654"
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""

    monkeypatch.delenv("MOOMOO_TRADE_PIN_FILE")
    monkeypatch.setattr(run_execution.getpass, "getpass", lambda prompt="": "prompted-pin")
    assert run_execution.make_pin_provider()() == "prompted-pin"


# --------------------------------------------------------------------------- #
# CLI: --once end to end (real ledger, fake broker, fake read-only OpenD)
# --------------------------------------------------------------------------- #
def close_action():
    return {
        "action_id": "act-close",
        "revision": REVISION,
        "verdict": "CLOSE",
        "underlying": "AAPL",
        "ticket": {
            "kind": "close",
            "legs": [
                {
                    "ticker": "AAPL",
                    "side": "BUY",
                    "option_type": "PUT",
                    "strike": 150.0,
                    "expiration": PUT_EXP,
                    "quantity": 1,
                    "executable_price": 1.0,
                    "limit_target": 1.0,
                }
            ],
        },
    }


def fake_open_d():
    """A read-only connection holding one short put and a fresh quote for it."""
    position = {
        "shares": -1,
        "security_type": "OPT",
        "option_type": "PUT",
        "expiration": PUT_EXP,
        "strike": 150.0,
        "avg_cost": 1.2,
    }
    quote = {
        "bid": 1.0,
        "ask": 1.0,
        "last": 1.0,
        "strike": 150.0,
        "expiration": "20261120",
        "option_type": "PUT",
        "update_time": (MONDAY_ET - timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S"),
        "quote_fetched_at_utc": (NOW_UTC - timedelta(seconds=20)).isoformat(),
    }
    return FakeConnection(positions={"US.AAPL261120P150000": position}, quotes={"US.AAPL261120P150000": quote})


@pytest.fixture
def once_environment(tmp_path, monkeypatch):
    """Wire the CLI to a fake broker, a fake read-only OpenD, and a fixed clock."""
    FakeExecutionBroker.instances = []
    monkeypatch.setattr(run_execution, "MoomooExecutionBroker", FakeExecutionBroker)
    connection = fake_open_d()
    monkeypatch.setattr(run_execution, "_connection", lambda context: connection)
    snapshot = fresh_snapshot(actions=[close_action()], lanes={"csp_picks": []})
    monkeypatch.setattr(run_execution, "_snapshot_provider", lambda context: lambda: snapshot)
    monkeypatch.setattr(run_execution, "_now_et", lambda: MONDAY_ET)
    return connection


def run_once(tmp_path, capsys, *extra):
    base = [
        "--once",
        "--ledger-path",
        str(tmp_path / "once.db"),
        "--account-id",
        ACCOUNT,
    ]
    code = run_execution.main([*base, *extra])
    captured = capsys.readouterr()
    return code, captured


def test_once_dry_run_executes_the_engine_and_records_the_intent(tmp_path, capsys, once_environment):
    code, captured = run_once(tmp_path, capsys)
    assert code == 0, captured.err
    from core.wheel_runner import opaque_account_id

    report = json.loads(captured.out)
    assert report["status"] == "completed"
    assert (
        report["env"] == ENV and report["account_id"] == opaque_account_id(ACCOUNT) and report["account_id"] != ACCOUNT
    )
    assert report["submitted"] == 1 and report["errors"] == 0
    assert report["outcomes"][0]["verdict"] == "CLOSE"

    broker = FakeExecutionBroker.instances[0]
    assert broker.kwargs["env"] == ENV and broker.kwargs["dry_run"] is True
    assert broker.kwargs["allow_real"] is False and broker.kwargs["pin_provider"] is None
    assert broker.closed == 1

    recorded = ExecutionLedger(tmp_path / "once.db").list_recent_orders(ENV, ACCOUNT, limit=10)
    assert [row.contract_code for row in recorded] == ["US.AAPL261120P150000"]
    assert recorded[0].state == "WORKING"
    assert recorded[0].dry_run is True
    assert not (tmp_path / "once.db.daemon.lock").exists()
    assert once_environment.quote_calls and once_environment.portfolio_calls >= 1


def test_once_finalizes_heartbeat_as_stopped(tmp_path, capsys, once_environment):
    code, captured = run_once(tmp_path, capsys)
    assert code == 0, captured.err

    heartbeat = json.loads((tmp_path / "once.db.heartbeat.json").read_text(encoding="utf-8"))
    assert heartbeat["running"] is False


def test_once_live_submit_keeps_simulate_and_without_pin(tmp_path, capsys, once_environment):
    code, captured = run_once(tmp_path, capsys, "--live-submit")
    assert code == 0, captured.err
    broker = FakeExecutionBroker.instances[0]
    assert broker.kwargs["env"] == ENV and broker.kwargs["dry_run"] is False
    assert broker.kwargs["pin_provider"] is None
    assert json.loads(captured.out)["submitted"] == 1


def test_once_dry_run_then_live_submit_for_same_contract_is_not_blocked(tmp_path, capsys, once_environment):
    code, captured = run_once(tmp_path, capsys)
    assert code == 0, captured.err
    assert json.loads(captured.out)["submitted"] == 1

    code, captured = run_once(tmp_path, capsys, "--live-submit")
    assert code == 0, captured.err
    report = json.loads(captured.out)
    assert report["submitted"] == 1, report
    assert report["outcomes"][0]["status"] == "submitted"
    assert FakeExecutionBroker.instances[1].kwargs["dry_run"] is False

    rows = ExecutionLedger(tmp_path / "once.db").list_recent_orders(ENV, ACCOUNT, limit=10)
    assert len(rows) == 1 and rows[0].dry_run is False and rows[0].state == "WORKING"


def test_once_outside_rth_skips_without_submitting(tmp_path, capsys, monkeypatch, once_environment):
    monkeypatch.setattr(run_execution, "_now_et", lambda: datetime(2026, 10, 24, 11, 0, tzinfo=MARKET_TIMEZONE))
    code, captured = run_once(tmp_path, capsys)
    assert code == 0
    report = json.loads(captured.out)
    assert report["status"] == "skipped" and report["submitted"] == 0
    assert FakeExecutionBroker.instances[0].submitted == []


def test_once_refuses_when_the_single_instance_lock_is_held(tmp_path, capsys, once_environment):
    lock_path = tmp_path / "once.db.daemon.lock"
    holder = InstanceLock(lock_path).acquire()
    try:
        code, captured = run_once(tmp_path, capsys)
        assert code != 0
        assert "lock" in captured.err
        assert FakeExecutionBroker.instances == []
    finally:
        holder.release()
    assert not lock_path.exists()


def test_once_killed_by_the_kill_switch_exits_non_zero(tmp_path, capsys, once_environment):
    ExecutionLedger(tmp_path / "once.db").trip_kill_switch(ENV, ACCOUNT, "manual stop")
    code, captured = run_once(tmp_path, capsys)
    assert code == 1
    report = json.loads(captured.out)
    assert report["status"] == "killed"
    assert FakeExecutionBroker.instances[0].submitted == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [("completed", 0), ("skipped", 0), ("error", 1), ("killed", 1), ("halted", 1)],
)
def test_run_exit_codes_treat_killed_and_halted_as_failures(status, expected):
    assert run_execution._run_exit_code([CycleReport(status=status, reason="x")]) == expected


# --------------------------------------------------------------------------- #
# Isolation: no SDK import, no import-time side effects
# --------------------------------------------------------------------------- #
def _identifiers(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.split(".")[-1])
    return names


@pytest.mark.parametrize("relative", ["execution/daemon.py", "run_execution.py"])
def test_daemon_and_cli_never_name_the_sdk_or_an_order_entry_member(relative):
    path = REPO_ROOT / relative
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "moomoo" not in _identifiers(path), f"{relative} must not import the SDK"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all("moomoo" not in alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "moomoo" not in str(node.module or "")
    forbidden = set(FORBIDDEN_SDK_MEMBERS) | {"cancel_all_order"}
    assert _identifiers(path) & forbidden == set()


def test_importing_the_daemon_and_cli_has_no_database_or_file_side_effects(tmp_path):
    script = "import execution.daemon\nimport run_execution\nprint('ok')"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "WHEEL_LOG_DIR": str(tmp_path / "logs"),
        "APPDATA": str(tmp_path),
        "PYTHONPATH": str(REPO_ROOT),
    }
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().endswith("ok")
    # Only the SDK's own client log (written by ``import moomoo``) may appear;
    # no ledger, database, or lock file is created by importing these modules.
    created = [
        path
        for path in tmp_path.rglob("*")
        if path.is_file() and "logs" not in path.parts and "com.moomoo.OpenD" not in str(path)
    ]
    assert created == []
    assert not list(tmp_path.rglob("*.db")) and not list(tmp_path.rglob("*.lock"))


# --------------------------------------------------------------------------- #
# Read-only fetchers
# --------------------------------------------------------------------------- #
def test_fetchers_expose_broker_shaped_positions_and_quotes():
    fetch_quote, fetch_positions = run_execution.build_quote_and_position_fetchers(fake_open_d())

    positions = fetch_positions()["positions"]
    assert positions == [
        {
            "shares": -1,
            "security_type": "OPT",
            "option_type": "PUT",
            "expiration": PUT_EXP,
            "strike": 150.0,
            "avg_cost": 1.2,
            "symbol": "US.AAPL261120P150000",
            "position": -1.0,
        }
    ]
    evidence = fetch_quote(ticker="AAPL", expiration=PUT_EXP, right="P", strike=150.0)
    assert evidence["source"] == "broker" and evidence["option"]["bid"] == 1.0

    missing = fetch_quote(ticker="AAPL", expiration=PUT_EXP, right="P", strike=140.0)
    assert missing["source"] is None and missing["option"] is None
    invalid = fetch_quote(ticker="AA PL", expiration=PUT_EXP, right="P", strike=150.0)
    assert invalid["source"] is None and "invalid ticker" in invalid["error"]


# --------------------------------------------------------------------------- #
# Engine wiring through the daemon (real engine, real ledger, fake broker)
# --------------------------------------------------------------------------- #
def test_real_engine_cycle_submits_a_dry_run_close_through_the_daemon(ledger):
    FakeExecutionBroker.instances = []
    broker = FakeExecutionBroker(env=ENV, account_id=ACCOUNT, dry_run=True)
    fetch_quote, fetch_positions = run_execution.build_quote_and_position_fetchers(fake_open_d())
    engine = ExecutionEngine(
        broker=broker,
        ledger=ledger,
        limits=RiskLimits(mode="exits_only"),
        fetch_quote=fetch_quote,
        fetch_positions=fetch_positions,
    )
    snapshot = fresh_snapshot(actions=[close_action()])
    daemon = ExecutionDaemon(
        engine=engine,
        snapshot_provider=lambda: snapshot,
        interval_sec=0.01,
        now_et_fn=lambda: MONDAY_ET,
    )
    report = daemon.run_cycle()
    assert report.status == "completed"
    assert report.submitted == 1 and report.errors == 0
    assert report.outcomes[0].status == "submitted"
    assert [row.state for row in ledger.list_recent_orders(ENV, ACCOUNT)] == ["WORKING"]


def test_fetchers_compute_cash_available_for_csp_from_portfolio():
    conn = fake_open_d()
    conn.get_portfolio = lambda: {
        "available_cash": 40_000.0,
        "available_cash_source": "us_cash",
        "positions": {
            "US.AAPL261120P150000": {
                "shares": -1,
                "security_type": "OPT",
                "option_type": "PUT",
                "expiration": PUT_EXP,
                "strike": 150.0,
            }
        },
    }
    _, fetch_positions = run_execution.build_quote_and_position_fetchers(conn)
    assert fetch_positions()["cash_available_for_csp"] == 25_000.0

    conn.get_portfolio = lambda: {
        "available_cash": 30_000.0,
        "available_cash_source": "usd_net_cash_power",
        "positions": {
            "US.AAPL261120P150000": {
                "shares": -1,
                "security_type": "OPT",
                "option_type": "PUT",
                "expiration": PUT_EXP,
                "strike": 150.0,
            }
        },
    }
    _, fetch_positions_net = run_execution.build_quote_and_position_fetchers(conn)
    assert fetch_positions_net()["cash_available_for_csp"] == 30_000.0


def test_loop_enables_auto_refresh_by_default_and_uses_resolved_account(
    tmp_path, capsys, monkeypatch, once_environment
):
    FakeExecutionBroker.instances = []
    seen_contexts = []
    monkeypatch.setattr(
        run_execution,
        "_build_refresh_provider",
        lambda ctx: seen_contexts.append(dict(ctx)) or (lambda: None),
    )
    code = run_execution.main(
        [
            "--loop",
            "--max-cycles",
            "1",
            "--interval-sec",
            "30",
            "--ledger-path",
            str(tmp_path / "loop.db"),
            "--lock-path",
            str(tmp_path / "loop.lock"),
            "--account-id",
            ACCOUNT,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert len(seen_contexts) == 1 and seen_contexts[0]["account_id"] == ACCOUNT
    reports = json.loads(captured.out)
    assert len(reports) == 1 and reports[0]["submitted"] == 1


def test_kill_trips_only_the_resolved_scope_and_resolve_order_clears_unknown(tmp_path, capsys):
    ledger_path = tmp_path / "cli.db"
    code, payload, _ = cli(tmp_path, capsys, "--kill", "emergency")
    assert code == 0
    assert payload["env"] == ENV
    assert payload["control_state"]["killed"] is True
    assert "control_states" not in payload
    assert ACCOUNT not in json.dumps(payload)

    ledger = ExecutionLedger(ledger_path)
    assert ledger.get_control_state(ENV, ACCOUNT)["killed"] is True
    assert ledger.get_control_state("REAL", ACCOUNT)["killed"] is False
    order, _ = ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id="r1",
        action_id="act-unk",
        revision="rev1",
        verdict="CLOSE",
        ticker="AAPL",
        contract_code="US.AAPL261120P150000",
        side="BUY",
        qty=1,
        limit_price=0.5,
        notional=50.0,
        trading_day="2026-10-26",
    )
    ledger.transition(order.intent_key, "UNKNOWN", error="ambiguous")

    code, resolved, _ = cli(tmp_path, capsys, "--resolve-order", order.intent_key, "--resolve-state", "CANCELLED")
    assert code == 0
    assert resolved["order"]["state"] == "CANCELLED"
    assert resolved["order"]["account_id"] != ACCOUNT
    assert ledger.get_order(order.intent_key).state == "CANCELLED"


def test_kill_all_envs_trips_both_scopes_and_reports_them(tmp_path, capsys):
    ledger_path = tmp_path / "cli.db"
    code, payload, _ = cli(tmp_path, capsys, "--kill", "emergency", "--all-envs")
    assert code == 0
    assert payload["env"] == ENV and payload["control_state"]["killed"] is True
    assert set(payload["control_states"]) == {"SIMULATE", "REAL"}
    assert all(state["killed"] for state in payload["control_states"].values())
    assert ACCOUNT not in json.dumps(payload)

    ledger = ExecutionLedger(ledger_path)
    assert ledger.get_control_state("SIMULATE", ACCOUNT)["killed"] is True
    assert ledger.get_control_state("REAL", ACCOUNT)["killed"] is True


def test_unkill_all_envs_clears_both_scopes(tmp_path, capsys):
    cli(tmp_path, capsys, "--kill", "emergency", "--all-envs")
    code, payload, _ = cli(tmp_path, capsys, "--unkill", "--all-envs")
    assert code == 0
    assert payload["control_state"]["killed"] is False
    assert all(state["killed"] is False for state in payload["control_states"].values())

    ledger = ExecutionLedger(tmp_path / "cli.db")
    assert ledger.get_control_state("SIMULATE", ACCOUNT)["killed"] is False
    assert ledger.get_control_state("REAL", ACCOUNT)["killed"] is False


def test_all_envs_without_kill_or_unkill_is_refused(tmp_path, capsys):
    code, payload, captured = cli(tmp_path, capsys, "--status", "--all-envs")
    assert code == 2 and payload is None
    assert "--all-envs" in captured.err
    assert not (tmp_path / "cli.db").exists()


def test_status_redacts_the_account_inside_intent_keys(tmp_path, capsys):
    ledger = ExecutionLedger(tmp_path / "cli.db")
    ledger.reserve_intent(
        env=ENV,
        account_id=ACCOUNT,
        run_id="run-1",
        action_id="act-1",
        revision=REVISION,
        verdict="CLOSE",
        ticker="AAPL",
        contract_code="US.AAPL261120P150000",
        side="BUY",
        qty=1,
        limit_price=0.5,
        notional=50.0,
        trading_day="2026-10-26",
    )
    code, payload, _ = cli(tmp_path, capsys, "--status")
    assert code == 0
    assert ACCOUNT not in json.dumps(payload)
    intent_key = payload["recent_orders"][0]["intent_key"]
    assert intent_key.startswith("SIMULATE|") and intent_key.endswith("|run-1|act-1|rev-1|single")


def test_default_ledger_and_db_paths_are_anchored_to_repo_root(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    args = run_execution.build_parser().parse_args(["--status", "--account-id", ACCOUNT])
    ctx = run_execution._context(args)
    assert Path(ctx["ledger_path"]).parent == run_execution.REPO_ROOT
    assert Path(ctx["db_path"]).is_absolute()


def test_daemon_run_cycle_contains_engine_exception_and_notifies(ledger):
    broker = FakeExecutionBroker(env=ENV, account_id=ACCOUNT, dry_run=True)
    engine = ExecutionEngine(broker=broker, ledger=ledger, limits=RiskLimits(max_consecutive_errors=2))
    engine.run_once = lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("sqlite locked"))
    sent = []
    daemon = ExecutionDaemon(
        engine=engine,
        snapshot_provider=lambda: fresh_snapshot(),
        webhook_url="https://hooks.example.test/wheel",
        now_et_fn=lambda: MONDAY_ET,
        notify_fn=lambda url, payload: sent.append(payload) or True,
    )
    report = daemon.run_cycle()
    assert report.status == "error" and report.errors == 1
    assert len(sent) == 1 and ACCOUNT not in json.dumps(sent[0])


def test_webhook_no_redirect_handler_refuses_3xx():
    import urllib.error
    import urllib.request

    from execution.daemon import _NoRedirectHandler

    handler = _NoRedirectHandler()
    req = urllib.request.Request("https://hooks.example.test/wheel", method="POST")
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest")


def test_instance_lock_reclaims_stale_pid_when_enabled(tmp_path):
    import os

    lock_path = tmp_path / "daemon.lock"
    lock_path.write_text("99999999\n", encoding="utf-8")

    # Default remains strict
    with pytest.raises(RuntimeError):
        InstanceLock(lock_path).acquire()

    # Reclaim succeeds when recorded PID is dead
    lock = InstanceLock(lock_path, reclaim_stale=True).acquire()
    try:
        assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())
    finally:
        lock.release()
    assert not lock_path.exists()


def test_daemon_writes_heartbeat_and_periodic_webhook(tmp_path, ledger):
    broker = FakeExecutionBroker(env=ENV, account_id=ACCOUNT, dry_run=True)
    engine = ExecutionEngine(broker=broker, ledger=ledger)
    hb_path = tmp_path / "daemon.heartbeat.json"
    sent = []
    tick = {"t": 100.0}
    sunday_et = datetime(2026, 10, 25, 11, 0, tzinfo=MARKET_TIMEZONE)
    daemon = ExecutionDaemon(
        engine=engine,
        snapshot_provider=lambda: fresh_snapshot(),
        heartbeat_path=hb_path,
        heartbeat_interval_sec=60.0,
        webhook_url="https://hooks.example.test/wheel",
        now_et_fn=lambda: sunday_et,
        notify_fn=lambda url, payload: sent.append(payload) or True,
        sleep_fn=lambda _s: tick.__setitem__("t", tick["t"] + 60.0),
        clock_fn=lambda: tick["t"],
    )
    reports = daemon.run_loop(max_cycles=2)
    assert len(reports) == 2
    assert len(sent) == 2
    hb = json.loads(hb_path.read_text(encoding="utf-8"))
    assert hb["running"] is False
    assert hb["cycle_count"] == 2
    assert hb["status"] == "skipped"
    assert ACCOUNT not in json.dumps(hb)
