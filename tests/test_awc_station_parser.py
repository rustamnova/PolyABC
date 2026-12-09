import pytest
from services.rules_parser import extract_resolution_station, parse_market_rules


@pytest.mark.parametrize("station,zone", [
    ("EGLC", "Europe/London"), ("KDEN", "America/Denver"),
    ("KHOU", "America/Chicago"), ("EFHK", "Europe/Helsinki"),
])
def test_awc_contract_station(station, zone):
    result = parse_market_rules({
        "title": "Highest temperature",
        "resolutionSource": f"https://aviationweather.gov/api/data/metar?ids={station}&format=raw&hours=30",
    })
    assert result["station_code"] == station
    assert result["timezone"] == zone
    assert result["is_tradeable"]


@pytest.mark.parametrize("url", [
    "https://aviationweather.gov.attacker.test/api/data/metar?ids=KHOU",
    "https://aviationweather.gov/api/data/metar?ids=KHOU&ids=KIAH",
    "https://aviationweather.gov/api/data/metar?ids=KHOU,KIAH",
    "https://aviationweather.gov/api/data/metar?ids=",
    "https://aviationweather.gov/api/data/metar?ids=KHOU&ids=",
    "https://aviationweather.gov/api/data/metar?ids=K*",
    "https://aviationweather.gov/api/data/metar?ids=%20KHOU",
    "https://aviationweather.gov/api/data/stationinfo?ids=KHOU",
    "https://aviationweather.gov/api/data/metar",
    "file://aviationweather.gov/api/data/metar?ids=KHOU",
])
def test_ambiguous_or_untrusted_awc_url_is_rejected(url):
    assert extract_resolution_station(url) is None


def test_awc_lowercase_station():
    assert extract_resolution_station("https://aviationweather.gov/api/data/metar?ids=khou") == "KHOU"
