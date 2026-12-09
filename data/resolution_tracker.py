"""Compatibility import; all settlement is owned by the official service."""
from services.resolution_tracker import (
    run_reconciliation, get_analytics, record_resolution,
    get_markets_for_reconciliation, fetch_daily_extreme_metar,
    is_local_weather_day_complete,
)

async def fetch_daily_max_metar(icao, target_date, tz_name=None):
    return await fetch_daily_extreme_metar(icao, target_date, tz_name, extreme="max")
