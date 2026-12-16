"""Focused tests for the record-only execution ledger.

These tests exercise the ledger's own contract only: idempotent reservation,
terminal-state immutability, day accounting, the approval queue, and the
persistent kill switch. No broker SDK, network, or app wiring is involved.
"""

import sqlite3

import pytest

from execution import (
    ACTIVE_STATES,
    LEG_ROLES,
    ORDER_STATES,
    TERMINAL_STATES,
    ExecutionLedger,
    OrderRecord,
    make_intent_key,
)

ENV = "SIMULATE"
ACCOUNT = "ACC-1"
DAY = "2026-10-26"


@pytest.fixture
def ledger(tmp_path):
    return ExecutionLedger(tmp_path / "execution.db")


def reserve(ledger, **overrides):
    params = {
        "env": ENV,
        "account_id": ACCOUNT,
        "run_id": "run-1",
        "action_id": "act-1",
        "revision": "rev-1",
        "verdict": "READY",
        "ticker": "AAPL",
        "contract_code": "US.AAPL261120P150000",
        "side": "SELL",
        "qty": 1,
        "limit_price": 1.25,
        "notional": 15000.0,
        "trading_day": DAY,
    }
    params.update(overrides)
    return ledger.reserve_intent(**params)


def test_tables_and_wal_are_created(ledger, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "execution.db"))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()
    assert {"execution_orders", "execution_approvals", "execution_control"} <= tables


def test_state_constants_are_consistent():
    assert set(TERMINAL_STATES) <= set(ORDER_STATES)
    assert set(ACTIVE_STATES) <= set(ORDER_STATES)
    assert not set(TERMINAL_STATES) & set(ACTIVE_STATES)
    assert "single" in LEG_ROLES


def test_make_intent_key_is_deterministic_and_uppercases_env():
    key = make_intent_key("simulate", "ACC-1", "run-1", "act-1", "rev-1")
    assert key == "SIMULATE|ACC-1|run-1|act-1|rev-1|single"
    assert key == make_intent_key("SIMULATE", "ACC-1", "run-1", "act-1", "rev-1", "single")


def test_reserve_intent_is_idempotent(ledger):
    record, created = reserve(ledger)
    assert created is True
    assert isinstance(record, OrderRecord)
    assert record.state == "PENDING_SUBMIT"
    assert record.filled_qty == 0
    assert record.broker_order_id is None
    assert record.created_at == record.updated_at
    assert record.intent_key == make_intent_key(ENV, ACCOUNT, "run-1", "act-1", "rev-1", "single")

    again, created_again = reserve(ledger, limit_price=9.99, qty=5)
    assert created_again is False
    assert again == record, "an existing reservation is returned untouched"

    assert len(ledger.list_recent_orders(ENV, ACCOUNT)) == 1


def test_distinct_revisions_and_legs_reserve_separately(ledger):
    reserve(ledger)
    reserve(ledger, revision="rev-2")
    reserve(ledger, leg_role="roll_open")
    keys = {order.intent_key for order in ledger.list_recent_orders(ENV, ACCOUNT)}
    assert len(keys) == 3


@pytest.mark.parametrize(
    "overrides",
    [
        {"leg_role": "single_x"},
        {"side": "HOLD"},
        {"qty": 0},
        {"qty": -1},
        {"qty": 1.0},
        {"limit_price": 0},
        {"limit_price": -1.5},
        {"notional": -1},
        {"action_id": "  "},
    ],
)
def test_reserve_intent_rejects_invalid_input(ledger, overrides):
    with pytest.raises(ValueError):
        reserve(ledger, **overrides)
    assert ledger.list_recent_orders(ENV, ACCOUNT) == []


def test_transition_records_broker_details(ledger):
    reserve(ledger)
    key = make_intent_key(ENV, ACCOUNT, "run-1", "act-1", "rev-1")

    submitting = ledger.transition(key, "SUBMITTING", broker_order_id="BR-77")
    assert submitting.state == "SUBMITTING"
    assert submitting.broker_order_id == "BR-77"
    assert submitting.updated_at >= submitting.created_at

    filled = ledger.transition(key, "FILLED", filled_qty=1, avg_fill_price=1.4)
    assert filled.state == "FILLED"
    assert filled.filled_qty == 1
    assert filled.avg_fill_price == 1.4
    assert filled.broker_order_id == "BR-77", "partial updates keep known broker fields"

    found = ledger.find_by_broker_order_id(ENV, ACCOUNT, "BR-77")
    assert found is not None and found.intent_key == key
    assert ledger.find_by_broker_order_id(ENV, "OTHER", "BR-77") is None
    assert ledger.list_active_orders(ENV, ACCOUNT) == []


def test_active_orders_track_open_states_in_order(ledger):
    reserve(ledger, action_id="a1")
    reserve(ledger, action_id="a2")
    reserve(ledger, action_id="a3")
    ledger.transition(make_intent_key(ENV, ACCOUNT, "run-1", "a2", "rev-1"), "WORKING")

    active = ledger.list_active_orders(ENV, ACCOUNT)
    assert [order.action_id for order in active] == ["a1", "a2", "a3"]
    assert all(order.state in ACTIVE_STATES for order in active)


def test_transition_rejects_unknown_state_and_missing_key(ledger):
    reserve(ledger)
    key = make_intent_key(ENV, ACCOUNT, "run-1", "act-1", "rev-1")
    with pytest.raises(ValueError):
        ledger.transition(key, "PLACED")
    with pytest.raises(KeyError):
        ledger.transition("missing|key", "WORKING")
    assert ledger.get_order(key).state == "PENDING_SUBMIT"


def test_terminal_state_is_immutable_but_same_state_update_is_allowed(ledger):
    reserve(ledger)
    key = make_intent_key(ENV, ACCOUNT, "run-1", "act-1", "rev-1")
    ledger.transition(key, "FILLED", filled_qty=1, avg_fill_price=1.1)

    with pytest.raises(ValueError):
        ledger.transition(key, "CANCELLED")
    assert ledger.get_order(key).state == "FILLED"

    repeat = ledger.transition(key, "FILLED", filled_qty=1, avg_fill_price=1.1)
    assert repeat.state == "FILLED"
    assert repeat.avg_fill_price == 1.1


@pytest.mark.parametrize("terminal", TERMINAL_STATES)
def test_every_terminal_state_blocks_a_change(ledger, terminal):
    reserve(ledger)
    key = make_intent_key(ENV, ACCOUNT, "run-1", "act-1", "rev-1")
    ledger.transition(key, terminal)
    other = "WORKING" if terminal != "WORKING" else "PARTIAL"
    with pytest.raises(ValueError):
        ledger.transition(key, other)


def test_stored_row_round_trips_every_field(ledger):
    record, _ = reserve(ledger, verdict="STAGED", leg_role="roll_close", contract_code="US.AAPL261120C160000")
    stored = ledger.get_order(record.intent_key)
    assert stored == record
    assert stored == OrderRecord(
        intent_key="SIMULATE|ACC-1|run-1|act-1|rev-1|roll_close",
        env="SIMULATE",
        account_id="ACC-1",
        run_id="run-1",
        action_id="act-1",
        revision="rev-1",
        leg_role="roll_close",
        verdict="STAGED",
        ticker="AAPL",
        contract_code="US.AAPL261120C160000",
        side="SELL",
        qty=1,
        limit_price=1.25,
        state="PENDING_SUBMIT",
        broker_order_id=None,
        filled_qty=0,
        avg_fill_price=None,
        notional=15000.0,
        error=None,
        trading_day=DAY,
        created_at=record.created_at,
        updated_at=record.updated_at,
        dry_run=False,
    )


def test_daily_stats_skips_rejected_and_pending(ledger):
    reserve(ledger, action_id="filled", notional=15000.0)
    reserve(ledger, action_id="partial", notional=2500.0)
    reserve(ledger, action_id="rejected", notional=9000.0)
    reserve(ledger, action_id="never-sent", notional=700.0)
    reserve(ledger, action_id="previous-day", notional=4000.0, trading_day="2026-10-23")

    ledger.transition(make_intent_key(ENV, ACCOUNT, "run-1", "filled", "rev-1"), "FILLED")
    ledger.transition(make_intent_key(ENV, ACCOUNT, "run-1", "partial", "rev-1"), "PARTIAL")
    ledger.transition(make_intent_key(ENV, ACCOUNT, "run-1", "rejected", "rev-1"), "REJECTED")

    assert ledger.daily_stats(ENV, ACCOUNT, DAY) == {"order_count": 2, "notional": 17500.0}
    assert ledger.daily_stats(ENV, ACCOUNT, "2026-10-23") == {"order_count": 0, "notional": 0.0}
    assert ledger.daily_stats(ENV, "OTHER", DAY) == {"order_count": 0, "notional": 0.0}


def test_approval_upsert_and_revision_matching(ledger):
    wildcard = ledger.approve_action(ENV, ACCOUNT, "act-1", note="all revisions")
    assert wildcard["revision"] is None
    assert wildcard["max_contracts"] is None
    assert ledger.is_approved(ENV, ACCOUNT, "act-1", revision="rev-1") is not None
    assert ledger.is_approved(ENV, ACCOUNT, "act-1") is not None

    pinned = ledger.approve_action(ENV, ACCOUNT, "act-1", revision="rev-2", max_contracts=2, note="two lots")
    assert pinned["max_contracts"] == 2
    assert ledger.is_approved(ENV, ACCOUNT, "act-1", revision="rev-2")["note"] == "two lots"
    assert ledger.is_approved(ENV, ACCOUNT, "act-1", revision="rev-1") is None
    assert ledger.is_approved(ENV, ACCOUNT, "act-1") is None, "a pinned approval needs the matching revision"
    assert len(ledger.list_approvals(ENV, ACCOUNT)) == 1, "upsert keeps one row per action"

    assert ledger.is_approved(ENV, "OTHER", "act-1", revision="rev-2") is None


def test_revoke_approval(ledger):
    ledger.approve_action(ENV, ACCOUNT, "act-1", revision="rev-1")
    assert ledger.revoke_approval(ENV, ACCOUNT, "act-1") is True
    assert ledger.is_approved(ENV, ACCOUNT, "act-1", revision="rev-1") is None
    assert ledger.list_approvals(ENV, ACCOUNT) == []
    assert ledger.revoke_approval(ENV, ACCOUNT, "act-1") is False


def test_kill_switch_trips_and_survives_reopen(tmp_path):
    path = tmp_path / "execution.db"
    ledger = ExecutionLedger(path)
    assert ledger.get_control_state(ENV, ACCOUNT) == {
        "killed": False,
        "kill_reason": "",
        "killed_at": None,
        "consecutive_errors": 0,
        "last_error": "",
    }

    state = ledger.trip_kill_switch(ENV, ACCOUNT, "broker session dropped")
    assert state["killed"] is True
    assert state["kill_reason"] == "broker session dropped"
    assert state["killed_at"]

    reopened = ExecutionLedger(path)
    persisted = reopened.get_control_state(ENV, ACCOUNT)
    assert persisted["killed"] is True
    assert persisted["kill_reason"] == "broker session dropped"
    assert reopened.get_control_state(ENV, "OTHER")["killed"] is False

    cleared = reopened.clear_kill_switch(ENV, ACCOUNT)
    assert cleared["killed"] is False
    assert cleared["kill_reason"] == ""
    assert cleared["killed_at"] is None
    assert cleared["consecutive_errors"] == 0


def test_record_error_auto_trips_at_threshold_and_resets(ledger):
    first = ledger.record_error(ENV, ACCOUNT, "timeout", max_consecutive_errors=3)
    assert (first["consecutive_errors"], first["killed"], first["last_error"]) == (1, False, "timeout")

    second = ledger.record_error(ENV, ACCOUNT, "timeout again", max_consecutive_errors=3)
    assert (second["consecutive_errors"], second["killed"]) == (2, False)

    third = ledger.record_error(ENV, ACCOUNT, "still timing out", max_consecutive_errors=3)
    assert third["killed"] is True
    assert third["consecutive_errors"] == 3
    assert third["last_error"] == "still timing out"
    assert third["killed_at"]

    assert ledger.get_control_state(ENV, "OTHER")["consecutive_errors"] == 0

    reset = ledger.reset_errors(ENV, ACCOUNT)
    assert (reset["consecutive_errors"], reset["last_error"]) == (0, "")
    assert reset["killed"] is True, "reset_errors clears the streak, not an explicit trip"


def test_record_error_threshold_of_one_trips_immediately(ledger):
    state = ledger.record_error(ENV, ACCOUNT, "fatal", max_consecutive_errors=1)
    assert state["killed"] is True
    with pytest.raises(ValueError):
        ledger.record_error(ENV, ACCOUNT, "fatal", max_consecutive_errors=0)


def test_list_recent_orders_respects_limit_and_order(ledger):
    for index in range(4):
        reserve(ledger, action_id=f"act-{index}")
    assert len(ledger.list_recent_orders(ENV, ACCOUNT)) == 4
    assert len(ledger.list_recent_orders(ENV, ACCOUNT, limit=2)) == 2
    assert ledger.list_recent_orders(ENV, ACCOUNT, limit=2)[0].action_id == "act-3"
    with pytest.raises(ValueError):
        ledger.list_recent_orders(ENV, ACCOUNT, limit=0)


def test_records_convert_to_plain_dicts(ledger):
    record, _ = reserve(ledger)
    payload = record.to_dict()
    assert payload["intent_key"] == record.intent_key
    assert payload["state"] == "PENDING_SUBMIT"
    assert set(payload) == {
        "intent_key",
        "env",
        "account_id",
        "run_id",
        "action_id",
        "revision",
        "leg_role",
        "verdict",
        "ticker",
        "contract_code",
        "side",
        "qty",
        "limit_price",
        "state",
        "broker_order_id",
        "filled_qty",
        "avg_fill_price",
        "notional",
        "error",
        "trading_day",
        "created_at",
        "updated_at",
        "dry_run",
    }


def test_dry_run_rows_are_tagged_and_excluded_from_caps(ledger):
    dry, _ = reserve(ledger, action_id="dry", notional=15000.0, dry_run=True)
    live, _ = reserve(ledger, action_id="live", notional=2500.0)
    assert dry.dry_run is True and live.dry_run is False

    ledger.transition(dry.intent_key, "WORKING", broker_order_id="DRYRUN-1")
    ledger.transition(live.intent_key, "WORKING", broker_order_id="ord-1")

    assert ledger.daily_stats(ENV, ACCOUNT, DAY) == {"order_count": 1, "notional": 2500.0}
    everything = ledger.list_active_orders(ENV, ACCOUNT)
    assert [row.action_id for row in everything] == ["dry", "live"]
    assert [row.action_id for row in ledger.list_active_orders(ENV, ACCOUNT, include_dry_run=False)] == ["live"]
    assert ledger.list_recent_orders(ENV, ACCOUNT)[1].to_dict()["dry_run"] is True


def test_existing_ledger_without_dry_run_column_is_migrated(tmp_path):
    path = tmp_path / "legacy.db"
    ExecutionLedger(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE execution_orders DROP COLUMN dry_run")
        rows = [
            ("SIMULATE|ACC-1|run-1|act-1|rev-1|single", "run-1", "act-1", "rev-1", "ord-9", 15000.0),
            ("SIMULATE|ACC-1|run-2|act-2|rev-2|single", "run-2", "act-2", "rev-2", "DRYRUN-legacy", 9000.0),
        ]
        for intent_key, run_id, action_id, revision, broker_order_id, notional in rows:
            conn.execute(
                """
                INSERT INTO execution_orders (
                    intent_key, env, account_id, run_id, action_id, revision, leg_role, verdict, ticker,
                    contract_code, side, qty, limit_price, state, broker_order_id, filled_qty,
                    avg_fill_price, notional, error, trading_day, created_at, updated_at
                ) VALUES (
                    ?, 'SIMULATE', 'ACC-1', ?, ?, ?, 'single', 'READY', 'AAPL',
                    'US.AAPL261120P150000', 'SELL', 1, 1.25, 'WORKING', ?, 0,
                    NULL, ?, NULL, '2026-10-26', '2026-10-26T00:00:00+00:00', '2026-10-26T00:00:00+00:00'
                )
                """,
                (intent_key, run_id, action_id, revision, broker_order_id, notional),
            )
        conn.commit()
    finally:
        conn.close()

    migrated = ExecutionLedger(path)
    live = migrated.get_order("SIMULATE|ACC-1|run-1|act-1|rev-1|single")
    synthetic = migrated.get_order("SIMULATE|ACC-1|run-2|act-2|rev-2|single")
    assert live is not None and live.state == "WORKING" and live.dry_run is False
    assert synthetic is not None and synthetic.state == "WORKING" and synthetic.dry_run is True
    assert migrated.daily_stats(ENV, ACCOUNT, DAY) == {"order_count": 1, "notional": 15000.0}


def test_read_only_ledger_never_creates_or_writes(tmp_path):
    missing = tmp_path / "missing.db"
    reader = ExecutionLedger(missing, read_only=True)
    assert reader.read_only is True
    assert not missing.exists()

    with pytest.raises(RuntimeError):
        reserve(reader)
    assert not missing.exists()
    with pytest.raises(sqlite3.OperationalError):
        reader.get_control_state(ENV, ACCOUNT)
    assert not missing.exists()


def test_read_only_ledger_reads_existing_rows_and_refuses_writes(tmp_path):
    path = tmp_path / "execution.db"
    writer = ExecutionLedger(path)
    record, _ = reserve(writer)
    writer.trip_kill_switch(ENV, ACCOUNT, "manual stop")

    reader = ExecutionLedger(path, read_only=True)
    assert reader.get_order(record.intent_key) == record
    assert reader.get_control_state(ENV, ACCOUNT)["killed"] is True
    with pytest.raises(RuntimeError):
        reader.trip_kill_switch(ENV, ACCOUNT, "cannot write")
    assert writer.get_control_state(ENV, ACCOUNT)["kill_reason"] == "manual stop"


def test_read_only_ledger_reads_legacy_rows_without_dry_run_column(tmp_path):
    """A monitor may open an older ledger before the writer migrates it."""
    path = tmp_path / "legacy-readonly.db"
    writer = ExecutionLedger(path)
    record, _ = reserve(writer)
    writer.transition(record.intent_key, "WORKING", broker_order_id="ord-legacy")
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE execution_orders DROP COLUMN dry_run")
        conn.commit()
    finally:
        conn.close()

    reader = ExecutionLedger(path, read_only=True)
    stored = reader.get_order(record.intent_key)
    assert stored is not None and stored.dry_run is False
    assert [row.action_id for row in reader.list_active_orders(ENV, ACCOUNT, include_dry_run=False)] == ["act-1"]
    assert reader.daily_stats(ENV, ACCOUNT, DAY) == {"order_count": 1, "notional": 15000.0}
    assert reader.list_recent_orders(ENV, ACCOUNT)[0].dry_run is False


def test_redact_intent_key_hides_only_the_account_segment():
    from core.wheel_runner import opaque_account_id
    from execution.ledger import redact_intent_key

    redacted = redact_intent_key("SIMULATE|SECRET-9999|run-1|act-1|rev-1|single")
    assert "SECRET-9999" not in redacted
    assert redacted.split("|") == ["SIMULATE", opaque_account_id("SECRET-9999"), "run-1", "act-1", "rev-1", "single"]


def test_ledger_rejects_non_finite_floats_and_normalizes_env(ledger):
    with pytest.raises(ValueError):
        reserve(ledger, limit_price=float("nan"))
    with pytest.raises(ValueError):
        reserve(ledger, limit_price=float("inf"))
    with pytest.raises(ValueError):
        reserve(ledger, notional=float("nan"))

    record, created = reserve(ledger, env="simulate", action_id="case-env")
    assert created is True
    assert record.env == "SIMULATE"
    ledger.transition(record.intent_key, "WORKING", broker_order_id="B-CASE")
    assert ledger.daily_stats("SIMULATE", ACCOUNT, DAY)["order_count"] == 1
    assert ledger.daily_stats("simulate", ACCOUNT, DAY)["order_count"] == 1
    ledger.trip_kill_switch("simulate", ACCOUNT, "test")
    assert ledger.get_control_state("SIMULATE", ACCOUNT)["killed"] is True
