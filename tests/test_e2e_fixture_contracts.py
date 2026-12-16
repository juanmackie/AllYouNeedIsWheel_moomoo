"""Contract tests for the browser e2e fixture server.

The fixture stubs stand in for real services at the broker boundary, so their
signatures must track the real ones. The fixture also must never read or wipe
state outside its temporary directory, even when ambient environment variables
point at a real database.
"""

import importlib.util
import inspect
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

FIXTURE_PATH = Path(__file__).resolve().parent / "e2e" / "fixture_server.py"


def _load_fixture_server():
    spec = importlib.util.spec_from_file_location("e2e_fixture_server", FIXTURE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parameters(func):
    """Parameter name, kind, and default, excluding self (annotations may differ)."""
    return [
        (name, param.kind, param.default)
        for name, param in inspect.signature(func).parameters.items()
        if name != "self"
    ]


class TestFixtureStubContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _load_fixture_server()

    def test_watchlist_stub_matches_the_real_service_signature(self):
        from api.services.watchlist_manager import WatchlistManager

        self.assertEqual(
            _parameters(self.fixture.StubWatchlistManager.get_effective_watchlist),
            _parameters(WatchlistManager.get_effective_watchlist),
        )

    def test_portfolio_stub_matches_the_real_positions_signature(self):
        from api.services.portfolio_service import PortfolioService

        self.assertEqual(
            _parameters(self.fixture.StubPortfolioService.get_positions),
            _parameters(PortfolioService.get_positions),
        )

    def test_earnings_stub_matches_the_real_signatures_and_return_conventions(self):
        from api.services.iv_earnings_service import IVEarningsService

        stub = self.fixture.StubIVEarningsService(db=None)
        self.assertEqual(
            _parameters(self.fixture.StubIVEarningsService.batch_update_earnings),
            _parameters(IVEarningsService.batch_update_earnings),
        )
        self.assertEqual(
            _parameters(self.fixture.StubIVEarningsService.update_earnings_data),
            _parameters(IVEarningsService.update_earnings_data),
        )
        # update_earnings_data returns bool; batch_update_earnings returns a dict.
        self.assertIsInstance(stub.update_earnings_data("AAPL"), bool)
        self.assertIsInstance(stub.batch_update_earnings(["AAPL"]), dict)


class TestFixtureStateGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _load_fixture_server()

    def test_ambient_env_overrides_are_cleared(self):
        ambient = {name: "ambient" for name in self.fixture.FIXTURE_ENV_OVERRIDES}
        with patch.dict(os.environ, ambient):
            self.fixture._clear_ambient_env_overrides()
            for name in self.fixture.FIXTURE_ENV_OVERRIDES:
                self.assertNotIn(name, os.environ)

    def test_db_path_guard_accepts_a_path_inside_the_state_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            inside = Path(tmp) / "state" / "options.db"
            self.assertEqual(
                self.fixture._assert_fixture_db_path(inside, Path(tmp) / "state"),
                inside.resolve(),
            )

    def test_db_path_guard_rejects_a_path_outside_the_state_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "options.db"
            with self.assertRaises(self.fixture.FixtureStateError):
                self.fixture._assert_fixture_db_path(outside, Path(tmp) / "state")

    def test_wipe_runs_refuses_a_database_outside_the_state_root(self):
        previous = self.fixture._FIXTURE_STATE_ROOT
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.fixture._FIXTURE_STATE_ROOT = Path(tmp) / "state"
                with self.assertRaises(self.fixture.FixtureStateError):
                    self.fixture._wipe_runs(SimpleNamespace(db_path=str(Path(tmp) / "options.db")))
        finally:
            self.fixture._FIXTURE_STATE_ROOT = previous

    def test_wipe_runs_refuses_without_a_configured_state_root(self):
        previous = self.fixture._FIXTURE_STATE_ROOT
        try:
            self.fixture._FIXTURE_STATE_ROOT = None
            with self.assertRaises(self.fixture.FixtureStateError):
                self.fixture._wipe_runs(SimpleNamespace(db_path="options.db"))
        finally:
            self.fixture._FIXTURE_STATE_ROOT = previous


if __name__ == "__main__":
    unittest.main()
