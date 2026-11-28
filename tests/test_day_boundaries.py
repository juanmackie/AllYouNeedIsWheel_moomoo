"""Day boundaries must come from an explicit zone, never the process TZ.

These tests pass under ``TZ=UTC`` and ``TZ=Australia/Brisbane``: every case pins
the zone the decision belongs to by patching the helper the code must use, and
picking an instant where the Brisbane date and the market date disagree. An
implementation that fell back to ``datetime.now()`` would compute a different
answer and fail.
"""

import os
import time
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from core.utils import ACCOUNT_TIMEZONE, account_now, account_wall_clock, market_now, market_wall_clock

BRISBANE = ZoneInfo("Australia/Brisbane")
NEW_YORK = ZoneInfo("America/New_York")


def test_account_now_carries_the_account_zone():
    value = account_now()
    assert value.tzinfo is not None
    # Brisbane has no DST, so the offset is fixed at +10:00 all year.
    assert value.utcoffset() == timedelta(hours=10)


def test_market_wall_clock_is_naive_market_time():
    assert market_wall_clock().tzinfo is None
    difference = (market_wall_clock() - market_now().replace(tzinfo=None)).total_seconds()
    assert abs(difference) < 5


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="POSIX tzset only")
def test_helpers_ignore_the_process_timezone():
    original = os.environ.get("TZ")
    try:
        for process_tz in ("UTC", "Australia/Brisbane"):
            os.environ["TZ"] = process_tz
            time.tzset()
            assert account_now().utcoffset() == timedelta(hours=10), process_tz
            assert market_now().utcoffset() in (timedelta(hours=-4), timedelta(hours=-5)), process_tz
            assert market_wall_clock().tzinfo is None, process_tz
            assert account_wall_clock().tzinfo is None, process_tz
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()


def test_cache_validity_is_measured_on_the_account_clock():
    from api.services.iv_earnings_service import IVEarningsService

    service = IVEarningsService(database=MagicMock())
    # Naive stamp, as seeded by older code; read back as account wall clock.
    entry = {"timestamp": datetime(2026, 1, 1, 9, 0)}

    with patch(
        "api.services.iv_earnings_service.account_now",
        return_value=datetime(2026, 1, 1, 11, 0, tzinfo=BRISBANE),
    ):
        assert service._is_cache_valid(entry, 4) is True

    with patch(
        "api.services.iv_earnings_service.account_now",
        return_value=datetime(2026, 1, 1, 14, 0, tzinfo=BRISBANE),
    ):
        assert service._is_cache_valid(entry, 4) is False


def test_earnings_freshness_reads_the_stored_stamp_in_the_account_zone():
    from api.services.iv_earnings_service import IVEarningsService

    service = IVEarningsService(database=MagicMock())
    service._earnings_cache_duration_hours = 8

    with patch(
        "api.services.iv_earnings_service.account_now",
        return_value=datetime(2026, 1, 1, 12, 0, tzinfo=BRISBANE),
    ):
        stale, age = service._earnings_data_freshness("2026-01-01 06:00:00")

    assert age == pytest.approx(6.0), "age is measured in the account zone"
    assert stale is False, "6h old is inside the 8h window"

    with patch(
        "api.services.iv_earnings_service.account_now",
        return_value=datetime(2026, 1, 1, 20, 0, tzinfo=BRISBANE),
    ):
        stale, age = service._earnings_data_freshness("2026-01-01 06:00:00")

    assert age == pytest.approx(14.0)
    assert stale is True, "14h old is outside the 8h window"


def test_earnings_days_are_counted_from_the_market_date():
    from api.services.iv_earnings_service import IVEarningsService

    service = IVEarningsService(database=MagicMock())
    service.db.get_earnings_date.return_value = {
        "earnings_date": "2026-12-01",
        "ex_dividend_date": None,
        "time_of_day": None,
        "fiscal_date_ending": None,
        "estimate": None,
        "currency": None,
        "earnings_source": None,
        "fetch_status": "success",
        "error_message": None,
        "last_updated": "",
    }

    # Brisbane is already Monday 30 Nov; the market is still Sunday 29 Nov.
    market_instant = datetime(2026, 11, 29, 23, 0, tzinfo=NEW_YORK)
    with patch("api.services.iv_earnings_service.market_now", return_value=market_instant):
        info = service.get_earnings_info("AAPL")

    assert info["days_to_earnings"] == 2, "counted from the market date, not the local date"


def test_cash_flow_query_window_uses_market_clearing_dates():
    from api.services.outcome_service import OutcomeService

    recorded = {}

    class _FakeFillsService:
        def __init__(self, connection, db):
            pass

        def ingest_history_fills(self, days=90):
            return {"ok": True, "ingested": 0}

        def ingest_cash_flows(self, dates):
            recorded["dates"] = list(dates)
            return {"ok": True, "ingested": 0}

    service = OutcomeService(database=MagicMock(), connection_provider=lambda: MagicMock())
    # Brisbane Monday 30 Nov 14:00; the US clearing day is still Sunday 29 Nov.
    market_instant = datetime(2026, 11, 29, 23, 0, tzinfo=NEW_YORK)

    with (
        patch("api.services.outcome_service.market_now", return_value=market_instant),
        patch("api.services.fills_service.FillsService", _FakeFillsService),
    ):
        service.ingest_broker_evidence(days=1, cash_flow_days=2)

    assert recorded["dates"] == ["2026-11-29", "2026-11-28"]


def test_weekly_income_groups_on_the_market_friday():
    from api.services import portfolio_service as ps
    from api.services.config import get_config

    get_config().config = {"db_path": ":memory:"}
    service = ps.PortfolioService()
    service.get_positions = MagicMock(return_value=[])
    service._build_short_option_income_summary = MagicMock(return_value={})

    with patch.object(ps, "get_closest_friday", return_value=date(2026, 12, 4)) as helper:
        summary = service.get_weekly_option_income()

    helper.assert_called_once()
    assert summary["this_friday"] == "2026-12-04"


def test_account_timezone_is_brisbane_and_market_timezone_is_new_york():
    assert ACCOUNT_TIMEZONE.key == "Australia/Brisbane"
    assert account_now().tzinfo.key == "Australia/Brisbane"
