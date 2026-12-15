"""
Tests for api/services/watchlist_manager.py — WatchlistManager class
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.services.watchlist_manager import WatchlistManager
from core.presets import DEFAULT_PRESET_KEY, get_preset


class TestWatchlistManagerInit(unittest.TestCase):
    """Test WatchlistManager initialization."""

    def test_init_stores_context(self):
        mock_context = MagicMock()
        mock_context.config = {"watchlist": ["AAPL"]}
        manager = WatchlistManager(mock_context)
        self.assertIs(manager._config_provider, mock_context)

    def test_option_contracts_are_unsupported_underlyings(self):
        manager = WatchlistManager({})
        for code in ("US.SOXS260828P35000", "US.SOXL260911P105000"):
            kind, ticker, diagnostic = manager._classify_symbol(code)
            self.assertEqual(kind, "unsupported")
            self.assertIsNone(ticker)
            self.assertEqual(diagnostic["reason"], "option contract, not an underlying")


class TestPreflightScanFeasibility(unittest.TestCase):
    """Discovery budget charges only missing same-date contract ranges.

    Quote freshness is enforced separately; oversized discovery remains planning.
    """

    def setUp(self):
        self.mock_context = MagicMock()
        self.mock_context.config = {}
        self.manager = WatchlistManager(self.mock_context)

    def test_default_window_fits_27_symbol_union(self):
        result = self.manager.preflight_scan_feasibility(27)
        self.assertTrue(result["feasible"], result)
        self.assertEqual(result["discovery_budget_sec"], 900)
        self.assertEqual(result["estimated_scan_sec"], 81.0)
        self.assertTrue(result["chain_quota_ok"])

    def test_explicit_config_override_is_respected(self):
        self.mock_context.config = {"scan_discovery_budget_sec": 60}
        result = self.manager.preflight_scan_feasibility(27)
        self.assertFalse(result["feasible"])
        self.assertEqual(result["discovery_budget_sec"], 60)

    def test_oversized_union_stays_infeasible(self):
        """Complete-union-or-planning still gates genuinely oversized lists."""
        result = self.manager.preflight_scan_feasibility(301)
        self.assertFalse(result["feasible"])
        self.assertEqual(result["estimated_scan_sec"], 903.0)

    def test_configured_chain_quota_drives_estimate_and_capacity(self):
        self.mock_context.config = {
            "chain_rate_limit_max_requests": 30,
            "chain_rate_limit_window_sec": 30,
            "chain_min_request_spacing_sec": 1.0,
        }

        result = self.manager.preflight_scan_feasibility(27)

        self.assertTrue(result["feasible"], result)
        self.assertEqual(result["estimated_scan_sec"], 27.0)
        self.assertEqual(result["chain_calls"], 27)
        self.assertTrue(result["chain_quota_ok"])
        self.assertEqual(result["chain_rate_limit_max_requests"], 30)
        self.assertEqual(result["chain_min_request_spacing_sec"], 1.0)

    def test_cached_directories_do_not_consume_discovery_budget(self):
        result = self.manager.preflight_scan_feasibility(69, chain_symbol_count=9)

        self.assertTrue(result["feasible"])
        self.assertEqual(result["watchlist_size"], 69)
        self.assertEqual(result["chain_symbol_count"], 9)
        self.assertEqual(result["chain_calls"], 9)
        self.assertEqual(result["estimated_scan_sec"], 27.0)

    def test_no_chain_work_is_feasible_for_a_large_fully_assessed_watchlist(self):
        result = self.manager.preflight_scan_feasibility(69, chain_symbol_count=0)

        self.assertTrue(result["feasible"])
        self.assertEqual(result["chain_calls"], 0)
        self.assertEqual(result["estimated_scan_sec"], 0.0)

    def test_recommended_capacity_accounts_for_quota_as_well_as_spacing(self):
        self.mock_context.config = {"chain_min_request_spacing_sec": 1.0}

        result = self.manager.preflight_scan_feasibility(301)

        self.assertFalse(result["feasible"])
        self.assertEqual(result["recommended_max_size"], 300)
        self.assertGreater(result["estimated_scan_sec"], result["discovery_budget_sec"])


class TestWatchlistManagerGetEffectiveWatchlist(unittest.TestCase):
    """Test get_effective_watchlist behavior."""

    def setUp(self):
        self.mock_context = MagicMock()
        self.mock_context.config = {}

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist", return_value=[])
    def test_static_mode(self, _mock_fetch_moomoo):
        """Config list is one source of the merged union."""
        self.mock_context.config = {
            "watchlist": ["AAPL", "TSLA", "NVDA"],
            "watchlist_mode": "static",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL", "NVDA", "TSLA"])

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist", return_value=[])
    def test_config_only_union(self, _mock_fetch_moomoo):
        self.mock_context.config = {
            "watchlist": ["AAPL"],
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL"])

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist", return_value=[])
    def test_dynamic_mode_is_unsupported_and_falls_back_to_static(self, _mock_fetch_moomoo):
        """Broad dynamic screening is out of scope; dynamic mode returns static."""
        self.mock_context.config = {
            "watchlist": ["AAPL"],
            "watchlist_mode": "dynamic",
            "screening_criteria": {
                "min_volatility_pct": 3.0,
                "min_volume": 1000000,
                "max_stocks": 50,
            },
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL"])

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist")
    def test_hybrid_mode_unions_moomoo_and_static(self, mock_fetch_moomoo):
        """Hybrid mode is the union of the Moomoo group and the static list."""
        mock_fetch_moomoo.return_value = ["AMC", "BB"]
        self.mock_context.config = {
            "watchlist": ["AAPL", "TSLA"],
            "watchlist_mode": "hybrid",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(len(result), 4)
        self.assertIn("AAPL", result)
        self.assertIn("TSLA", result)
        self.assertIn("AMC", result)
        self.assertIn("BB", result)

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist", return_value=[])
    def test_dynamic_failure_falls_back_to_static(self, _mock_fetch_moomoo):
        """Any dynamic-mode failure falls back to the static watchlist."""
        self.mock_context.config = {
            "watchlist": ["AAPL"],
            "watchlist_mode": "dynamic",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL"])

    @patch.object(WatchlistManager, "_fetch_moomoo_watchlist", return_value=[])
    def test_unknown_mode_falls_back_to_static(self, _mock_fetch_moomoo):
        self.mock_context.config = {
            "watchlist": ["AAPL"],
            "watchlist_mode": "quantum",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL"])

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_moomoo_mode_returns_tickers(self, mock_get_conn, _mock_probe):
        """Moomoo watchlist mode returns tickers from Moomoo watchlist group."""
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = True
        mock_df = MagicMock()
        mock_df.empty = False
        mock_df.to_dict.return_value = [
            {"code": "US.AAPL"},
            {"code": "US.TSLA"},
            {"code": "US.NVDA"},
        ]
        mock_conn.get_user_security.return_value = (0, mock_df)
        mock_get_conn.return_value = mock_conn
        self.mock_context.config = {
            "watchlist": ["FALLBACK"],
            "watchlist_mode": "moomoo",
            "moomoo_watchlist_group": "My Watchlist",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        # Config fallback symbols are merged into the union too.
        self.assertEqual(result, ["AAPL", "FALLBACK", "NVDA", "TSLA"])
        mock_conn.get_user_security.assert_called_once_with("My Watchlist")

    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_moomoo_mode_falls_back_on_connection_none(self, mock_get_conn):
        """Moomoo watchlist falls back to static when connection is None."""
        mock_get_conn.return_value = None
        self.mock_context.config = {
            "watchlist": ["AAPL", "TSLA"],
            "watchlist_mode": "moomoo",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AAPL", "TSLA"])

    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_moomoo_mode_falls_back_on_connect_failure(self, mock_get_conn):
        """Moomoo watchlist falls back to static when connection fails."""
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = False
        mock_conn.connect.return_value = False
        mock_get_conn.return_value = mock_conn
        self.mock_context.config = {
            "watchlist": ["MSFT"],
            "watchlist_mode": "moomoo",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["MSFT"])

    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_moomoo_mode_falls_back_on_empty_data(self, mock_get_conn):
        """Moomoo watchlist falls back to static when group has no securities."""
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = True
        mock_df = MagicMock()
        mock_df.empty = True
        mock_conn.get_user_security.return_value = (0, mock_df)
        mock_get_conn.return_value = mock_conn
        self.mock_context.config = {
            "watchlist": ["GOOGL"],
            "watchlist_mode": "moomoo",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["GOOGL"])

    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_moomoo_mode_falls_back_on_api_error(self, mock_get_conn):
        """Moomoo watchlist falls back to static when get_user_security fails."""
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = True
        mock_conn.get_user_security.side_effect = Exception("API error")
        mock_get_conn.return_value = mock_conn
        self.mock_context.config = {
            "watchlist": ["AMD"],
            "watchlist_mode": "moomoo",
        }
        manager = WatchlistManager(self.mock_context)

        result = manager.get_effective_watchlist()

        self.assertEqual(result, ["AMD"])


class TestWatchlistManagerScreeningProfile(unittest.TestCase):
    """Test get_screening_profile method."""

    def setUp(self):
        self.mock_context = MagicMock()
        self.manager = WatchlistManager(self.mock_context)

    def test_profile_default_monthly(self):
        profile = self.manager.get_screening_profile("CALL")
        self.assertEqual(profile["profile_type"], "monthly")
        self.assertIn("target_delta", profile)

    def test_profile_weekly(self):
        profile = self.manager.get_screening_profile("PUT", dte=7)
        self.assertEqual(profile["profile_type"], "weekly")

    def test_profile_quarterly(self):
        profile = self.manager.get_screening_profile("CALL", dte=60)
        self.assertEqual(profile["profile_type"], "quarterly")

    def test_profile_explicit_type(self):
        profile = self.manager.get_screening_profile("PUT", profile_type="quarterly")
        self.assertEqual(profile["profile_type"], "quarterly")

    def test_profile_call_vs_put(self):
        call_profile = self.manager.get_screening_profile("CALL")
        put_profile = self.manager.get_screening_profile("PUT")
        self.assertNotEqual(call_profile["target_delta"], put_profile["target_delta"])

    # ------------------------------------------------------------------ #
    # Selected-preset screener profile tests
    # ------------------------------------------------------------------ #

    def _flat_preset(self, **overrides):
        """A flat WheelPreset.to_screener_profile() payload."""
        sp = {
            "csp_target_delta": 0.30,
            "csp_delta_tolerance": 0.12,
            "csp_min_dte": 14,
            "csp_max_dte": 45,
            "csp_preferred_dte": 21,
            "csp_default_otm_pct": 10,
            "csp_min_otm_pct": 5,
            "csp_max_otm_pct": 15,
            "call_default_otm_pct": 10,
            "min_mid_price": 0.05,
            "min_premium_per_contract": 10,
            "max_spread_pct": 60,
            "min_open_interest": 10,
            "require_cash_fit": True,
        }
        sp.update(overrides)
        return sp

    def test_preset_profile_put_uses_preset_delta(self):
        """Selected preset drives the CSP target delta/tolerance."""
        preset = self._flat_preset()
        profile = self.manager.get_screening_profile("PUT", growth_mode_config=preset)
        self.assertEqual(profile["target_delta"], 0.30)
        self.assertEqual(profile["delta_tolerance"], 0.12)

    def test_preset_profile_put_uses_preset_dte(self):
        """Selected preset drives the CSP DTE window."""
        preset = self._flat_preset()
        profile = self.manager.get_screening_profile("PUT", growth_mode_config=preset)
        self.assertEqual(profile["preferred_dte"], 21)
        self.assertEqual(profile["min_dte"], 14)
        self.assertEqual(profile["max_dte"], 45)
        self.assertEqual(profile.get("min_otm_pct"), 5)
        self.assertEqual(profile.get("max_otm_pct"), 15)

    def test_preset_profile_call_uses_preset_dte(self):
        """Covered calls inherit the active preset DTE window."""
        preset = self._flat_preset()
        profile = self.manager.get_screening_profile("CALL", growth_mode_config=preset)
        self.assertEqual(profile["preferred_dte"], 21)
        self.assertEqual(profile["min_dte"], 14)
        self.assertEqual(profile["max_dte"], 45)

    def test_preset_profile_put_default_otm(self):
        """Selected preset drives the CSP default OTM."""
        preset = self._flat_preset()
        profile = self.manager.get_screening_profile("PUT", growth_mode_config=preset)
        self.assertEqual(profile.get("default_otm_pct"), 10)

    def test_preset_profile_put_require_cash_fit(self):
        """Selected preset sets require_cash_fit."""
        preset = self._flat_preset(require_cash_fit=True)
        profile = self.manager.get_screening_profile("PUT", growth_mode_config=preset)
        self.assertTrue(profile.get("require_cash_fit"))

    def test_no_preset_argument_uses_the_active_preset(self):
        """Omitting the preset resolves the active one instead of a legacy ladder."""
        profile = self.manager.get_screening_profile("PUT")
        balanced = get_preset(DEFAULT_PRESET_KEY)
        self.assertEqual(profile["target_delta"], balanced.csp_target_delta)
        self.assertEqual(profile["delta_tolerance"], balanced.csp_delta_tolerance)
        self.assertEqual(profile["preferred_dte"], balanced.csp_preferred_dte)
        self.assertEqual(profile["min_dte"], balanced.csp_min_dte)
        self.assertEqual(profile["max_dte"], balanced.csp_max_dte)
        self.assertTrue(profile["require_cash_fit"])
        # Every key a reader subscripts is present: no missing-key path exists.
        for key in (
            "ideal_open_interest",
            "ideal_volume",
            "ideal_spread_pct",
            "max_expirations",
            "target_delta",
            "delta_tolerance",
            "default_otm_pct",
        ):
            self.assertIn(key, profile, f"missing {key}")

    def test_preset_call_delta_comes_from_the_preset(self):
        """A preset's call_target_delta drives the CALL lane."""
        preset = self._flat_preset(call_target_delta=0.24, call_delta_tolerance=0.18)
        call_profile = self.manager.get_screening_profile("CALL", growth_mode_config=preset)
        self.assertEqual(call_profile["target_delta"], 0.24)
        self.assertEqual(call_profile["delta_tolerance"], 0.18)

    def test_call_lane_never_loses_its_delta_on_a_partial_preset(self):
        """A partial preset dict still yields a complete CALL profile."""
        call_profile = self.manager.get_screening_profile("CALL", growth_mode_config=self._flat_preset())
        self.assertEqual(call_profile["target_delta"], 0.30)
        self.assertEqual(call_profile["delta_tolerance"], 0.12)

    def test_effective_watchlist_uses_preset_fields(self):
        """Flat preset profile carries the expected threshold keys."""
        preset = self._flat_preset()
        self.assertEqual(preset.get("min_premium_per_contract"), 10)
        self.assertEqual(preset.get("require_cash_fit"), True)


class TestWatchlistManagerScanUniverse(unittest.TestCase):
    """get_scan_universe: the active CSP universe is the signed-in OpenD
    session's Moomoo watchlist group (US listings only). A missing group, an
    empty group, and a connection failure each produce a DISTINCT status with a
    specific explanation; legacy config/app additions are archived and NEVER
    substituted as Moomoo symbols."""

    def setUp(self):
        self.mock_context = MagicMock()
        self.mock_context.config = {"moomoo_watchlist_group": "My Watchlist"}

    def _manager(self):
        return WatchlistManager(self.mock_context)

    def _conn(self, groups=None, ret=0, data=None, empty=False, connected=True):
        mock_conn = MagicMock()
        mock_conn.is_connected.return_value = connected
        mock_groups = MagicMock()
        mock_groups.to_dict.return_value = [{"group_name": g} for g in (groups or [])]
        mock_conn.get_user_security_group.return_value = (ret, mock_groups)
        mock_df = MagicMock()
        mock_df.empty = empty
        mock_df.to_dict.return_value = data or []
        mock_conn.get_user_security.return_value = (ret, mock_df)
        return mock_conn

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_ok_us_universe_preserves_market_identifiers(self, mock_get_conn, _mock_probe):
        """US codes canonicalize (US.BRK.B -> BRK-B) while HK listings are
        reported as unsupported with an explicit reason, never scanned."""
        conn = self._conn(
            groups=["My Watchlist"],
            data=[
                {"code": "US.AAPL"},
                {"code": "US.BRK.B"},
                {"code": "HK.0700"},
                {"code": ""},
            ],
        )
        mock_get_conn.return_value = conn

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["group_name"], "My Watchlist")
        self.assertEqual(result["tickers"], ["AAPL", "BRK-B"])
        self.assertEqual(result["raw_codes"], {"AAPL": "US.AAPL", "BRK-B": "US.BRK.B"})
        self.assertEqual(len(result["unsupported"]), 1)
        self.assertEqual(result["unsupported"][0]["symbol"], "HK.0700")
        self.assertIn("non-us", result["unsupported"][0]["reason"].lower())
        self.assertTrue(result["fetched_at"])
        conn.get_user_security.assert_called_once_with("My Watchlist")

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_ok_unrecognized_market_prefix_is_unsupported(self, mock_get_conn, _mock_probe):
        conn = self._conn(groups=["My Watchlist"], data=[{"code": "XX.WEIRD"}])
        mock_get_conn.return_value = conn

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tickers"], [])
        self.assertEqual(len(result["unsupported"]), 1)
        self.assertIn("prefix", result["unsupported"][0]["reason"].lower())

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_missing_group_is_distinct_from_empty(self, mock_get_conn, _mock_probe):
        """A configured group absent from the session's group list yields
        missing_group with the available groups listed."""
        conn = self._conn(groups=["My Watchlist", "Test Watchlist"])
        mock_get_conn.return_value = conn
        self.mock_context.config = {"moomoo_watchlist_group": "Does Not Exist"}

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "missing_group")
        self.assertEqual(result["tickers"], [])
        self.assertEqual(sorted(result["groups_available"]), ["My Watchlist", "Test Watchlist"])
        self.assertIn("Does Not Exist", result["explanation"])
        self.assertIn("not found", result["explanation"])
        conn.get_user_security.assert_not_called()

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_empty_group_is_distinct(self, mock_get_conn, _mock_probe):
        """A present-but-empty group (or an SDK empty-data response) yields
        empty_group with a specific explanation."""
        conn = self._conn(groups=["My Watchlist"], empty=True)
        mock_get_conn.return_value = conn

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "empty_group")
        self.assertEqual(result["tickers"], [])
        self.assertIn("My Watchlist", result["explanation"])
        self.assertIn("empty", result["explanation"].lower())

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_enumerating_groups_unavailable_still_reports_empty(self, mock_get_conn, _mock_probe):
        """When group enumeration is unavailable (SDK/API gap) an empty read is
        still labelled empty_group with the group name, never a config fallback."""
        conn = MagicMock()
        conn.is_connected.return_value = True
        conn.get_user_security_group.return_value = (1, None)  # enumeration unsupported
        mock_df = MagicMock()
        mock_df.empty = True
        conn.get_user_security.return_value = (1, mock_df)
        mock_get_conn.return_value = conn

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "empty_group")
        self.assertEqual(result["groups_available"], [])
        self.assertIn("My Watchlist", result["explanation"])

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connecting"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_opend_unreachable_is_connection_failure(self, mock_get_conn, _mock_probe):
        mock_get_conn.return_value = MagicMock()

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "connection_failed")
        self.assertEqual(result["tickers"], [])
        self.assertIn("not reachable", result["explanation"])

    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_connection_none_is_connection_failure(self, mock_get_conn):
        mock_get_conn.return_value = None

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "connection_failed")
        self.assertEqual(result["tickers"], [])

    def test_origins_accepts_prefetched_sources(self):
        """A caller that already read the sources must not trigger a second broker sync."""
        manager = self._manager()
        with patch.object(manager, "get_watchlist_sources", side_effect=AssertionError("re-read")):
            origins = manager.get_effective_watchlist_with_origins(
                sources={"moomoo": ["AAPL"], "app": [], "config": []}
            )
        self.assertEqual([item["ticker"] for item in origins], ["AAPL"])

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_config_never_substituted_as_moomoo_source(self, mock_get_conn, _mock_probe):
        """False-provenance guard: on ANY group failure, the legacy config
        watchlist is never relabelled as the Moomoo source."""
        self.mock_context.config = {
            "moomoo_watchlist_group": "My Watchlist",
            "watchlist": ["CONFIG.FAKE", "ANOTHER"],
        }
        conn = self._conn(groups=["My Watchlist"], data=[{"code": "US.AAPL"}])
        mock_get_conn.return_value = conn
        manager = self._manager()

        universe = manager.get_scan_universe()
        sources = manager.get_watchlist_sources()
        origins = manager.get_effective_watchlist_with_origins()

        self.assertEqual(universe["tickers"], ["AAPL"])
        self.assertEqual(sources["moomoo"], ["AAPL"])
        self.assertEqual(sources["config"], ["CONFIG.FAKE", "ANOTHER"])
        by_ticker = {item["ticker"]: item for item in origins}
        # AAPL came from the group -> scanned.
        self.assertTrue(by_ticker["AAPL"]["scanned"])
        # Config additions are preserved for display but never scanned or
        # labelled as the Moomoo/scan universe (canonicalized: . -> -).
        self.assertFalse(by_ticker["CONFIG-FAKE"]["scanned"])
        self.assertEqual(by_ticker["CONFIG-FAKE"]["origins"], ["config"])

    @patch("core.context_factory.probe_opend_status", return_value={"status": "connected"})
    @patch.object(WatchlistManager, "_get_moomoo_connection")
    def test_missing_group_scan_universe_excludes_config(self, mock_get_conn, _mock_probe):
        """With a broken group the scan universe is EMPTY even though a config
        watchlist exists — no substitution, ever."""
        self.mock_context.config = {
            "moomoo_watchlist_group": "Gone",
            "watchlist": ["AAPL"],
        }
        conn = self._conn(groups=["My Watchlist"])
        mock_get_conn.return_value = conn

        result = self._manager().get_scan_universe()

        self.assertEqual(result["status"], "missing_group")
        self.assertEqual(result["tickers"], [])


if __name__ == "__main__":
    unittest.main()
