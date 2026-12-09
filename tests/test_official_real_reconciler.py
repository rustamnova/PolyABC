from datetime import datetime, timezone

from services.official_real_reconciler import official_market_outcome
from services.resolution_tracker import is_local_weather_day_complete


def test_official_market_outcome_for_losing_no_token():
    market = {
        "closed": True, "umaResolutionStatus": "resolved",
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["1", "0"]',
        "clobTokenIds": '["yes-token", "no-token"]',
    }
    assert official_market_outcome(market, "no-token") == ("YES", False)


def test_official_market_outcome_for_winning_no_token():
    market = {
        "closed": True, "umaResolutionStatus": "resolved",
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0", "1"]',
        "clobTokenIds": '["yes-token", "no-token"]',
    }
    assert official_market_outcome(market, "no-token") == ("NO", True)


def test_weather_day_is_not_complete_during_houston_evening():
    target = datetime(2026, 7, 25, 12, tzinfo=timezone.utc)
    premature = datetime(2026, 7, 25, 0, 21, tzinfo=timezone.utc)
    assert not is_local_weather_day_complete(target, "America/Chicago", premature)


def test_weather_day_is_complete_after_local_publication_delay():
    target = datetime(2026, 7, 25, 12, tzinfo=timezone.utc)
    ready = datetime(2026, 7, 26, 9, 0, tzinfo=timezone.utc)
    assert is_local_weather_day_complete(target, "America/Chicago", ready)
