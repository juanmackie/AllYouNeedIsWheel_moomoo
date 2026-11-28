"""Retention must run on the run path, not only when the database is built.

A container keeps one process alive for months, so ``OptionsDatabase.__init__``
runs once and the snapshot tables would grow without bound. These tests pin the
time gate, the publish-then-sweep order, and the rule that maintenance can never
unpublish a run.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from core.wheel_runner import WheelRunner
from db.database import PRUNE_GATE_KEY, OptionsDatabase
from db.maintenance import PRUNE_INTERVAL_HOURS, last_prune_at, maybe_prune_retained_data, prune_is_due


@pytest.fixture
def database(tmp_path):
    db = OptionsDatabase(str(tmp_path / "options.db"))
    yield db
    db.close()


def _save_snapshot(db, ticker, days_old):
    as_of = (datetime.now(timezone.utc) - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S")
    db._option_chains.save_snapshot(
        ticker=ticker,
        expiration="20261218",
        right="PUT",
        stock_price=100.0,
        chain_dict={"options": []},
        source="broker",
        as_of=as_of,
    )


def _chain_rows(db):
    from db.sqlite_pool import pooled_connection

    with pooled_connection(db.db_path) as conn:
        return [row[0] for row in conn.execute("SELECT ticker FROM option_chain_snapshots")]


def _age_gate(db, hours):
    db.set_setting(PRUNE_GATE_KEY, (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat())


def test_prune_fires_when_the_gate_elapsed_and_stale_rows_exist(database):
    _age_gate(database, PRUNE_INTERVAL_HOURS + 1)
    _save_snapshot(database, "STALE", days_old=30)
    _save_snapshot(database, "FRESH", days_old=0)

    deleted = maybe_prune_retained_data(database)

    assert deleted is not None, "a due prune must run"
    assert deleted["option_chain_snapshots"] == 1
    assert _chain_rows(database) == ["FRESH"], "expired snapshots go, fresh ones stay"
    assert not prune_is_due(database), "a successful prune must advance the gate"


def test_prune_does_not_fire_twice_inside_the_interval(database):
    _age_gate(database, PRUNE_INTERVAL_HOURS + 1)
    assert maybe_prune_retained_data(database) is not None

    _save_snapshot(database, "STALE", days_old=30)
    assert maybe_prune_retained_data(database) is None, "the interval has not elapsed"
    assert "STALE" in _chain_rows(database), "no sweep inside the interval"


def test_gate_survives_a_restart_so_boot_and_run_paths_do_not_double_prune(database, tmp_path):
    _age_gate(database, PRUNE_INTERVAL_HOURS + 1)
    assert maybe_prune_retained_data(database) is not None

    reopened = OptionsDatabase(str(database.db_path))
    try:
        assert last_prune_at(reopened) is not None
        _save_snapshot(reopened, "STALE", days_old=30)
        assert maybe_prune_retained_data(reopened) is None
        assert "STALE" in _chain_rows(reopened)
    finally:
        reopened.close()


def test_corrupt_gate_stamp_is_treated_as_never_run(database):
    database.set_setting(PRUNE_GATE_KEY, "not-a-timestamp")
    assert last_prune_at(database) is None
    assert prune_is_due(database) is True


class _RecordingDb:
    """Minimal database stand-in that records the publish/sweep order."""

    def __init__(self):
        self.calls = []

    def save_run_publication(self, snapshot, portfolio_snapshot=None, events=None):
        self.calls.append("save_run_publication")


def _runner(db, maintenance_hook=None):
    return WheelRunner(
        db=db,
        options_service=MagicMock(),
        config={"portfolio_env": "SIMULATE"},
        max_tradeable_age_sec=300,
        maintenance_hook=maintenance_hook,
    )


def test_publishing_commits_before_the_retention_sweep_runs():
    db = _RecordingDb()
    observed = {}

    def _hook():
        db.calls.append("prune")
        observed["latest_at_prune"] = runner.latest()

    runner = _runner(db, _hook)
    snapshot = object()

    runner._publish(snapshot, observation=None, events=[])

    assert db.calls == ["save_run_publication", "prune"], "the run is committed before maintenance"
    assert observed["latest_at_prune"] is snapshot, "the new run is served while the sweep runs"


def test_a_failing_sweep_cannot_unpublish_the_run():
    db = _RecordingDb()

    def _hook():
        raise RuntimeError("disk full")

    runner = _runner(db, _hook)
    snapshot = object()

    runner._publish(snapshot, observation=None, events=[])

    assert db.calls == ["save_run_publication"]
    assert runner.latest() is snapshot


def test_no_hook_means_no_maintenance_work():
    db = _RecordingDb()
    runner = _runner(db)
    snapshot = object()

    runner._publish(snapshot, observation=None, events=[])

    assert db.calls == ["save_run_publication"]
    assert runner.latest() is snapshot
