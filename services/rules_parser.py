"""
Market Intelligence Agent — rules parser.
Extracts station_code, resolution_source, timezone, market_type
deterministically from Polymarket event data.

No LLM needed: resolution source is a direct API field,
station ICAO is the last segment of the Wunderground URL.
"""
import re
from urllib.parse import urlparse, parse_qs
from typing import Optional
from loguru import logger

# ICAO → IANA timezone
ICAO_TIMEZONE: dict = {
    "FACT": "Africa/Johannesburg",
    "DNMM": "Africa/Lagos",
    "OEJN": "Asia/Riyadh",
    "KJFK": "America/New_York",
    "EGLL": "Europe/London",
    "EGLC": "Europe/London",
    "LFPG": "Europe/Paris",
    "RJTT": "Asia/Tokyo",
    "EDDB": "Europe/Berlin",
    "OMDB": "Asia/Dubai",
    "YSSY": "Australia/Sydney",
    "RKSS": "Asia/Seoul",
    "VHHH": "Asia/Hong_Kong",
    "WSSS": "Asia/Singapore",
    "ZSPD": "Asia/Shanghai",
    "ZBAA": "Asia/Shanghai",
    "UUEE": "Europe/Moscow",
    "LTFM": "Europe/Istanbul",
    "KLAX": "America/Los_Angeles",
    "KORD": "America/Chicago",
    "KMIA": "America/New_York",
    "CYYZ": "America/Toronto",
    "MMMX": "America/Mexico_City",
    "SBGR": "America/Sao_Paulo",
    "SAEZ": "America/Argentina/Buenos_Aires",
    "EHAM": "Europe/Amsterdam",
    "EDDF": "Europe/Berlin",
    "LSZH": "Europe/Zurich",
    "LEMD": "Europe/Madrid",
    "LIRF": "Europe/Rome",
    "HECA": "Africa/Cairo",
    "HKNA": "Africa/Nairobi",
    "VABB": "Asia/Kolkata",
    "VIDP": "Asia/Kolkata",
    "VTBS": "Asia/Bangkok",
    "WIII": "Asia/Jakarta",
    "RPLL": "Asia/Manila",
    "OPKC": "Asia/Karachi",
    "OIIE": "Asia/Tehran",
    "OERK": "Asia/Riyadh",
    "NZAA": "Pacific/Auckland",
    "KDEN": "America/Denver",
    "KBKF": "America/Denver",
    "KSEA": "America/Los_Angeles",
    "KBOS": "America/New_York",
    "KPHX": "America/Phoenix",
    "KDFW": "America/Chicago",
    "KATL": "America/New_York",
    "KIAH": "America/Chicago",
    "KHOU": "America/Chicago",
    "KLAS": "America/Los_Angeles",
    "KSFO": "America/Los_Angeles",
    "KDCA": "America/New_York",
    "KMSP": "America/Chicago",
    "KBNA": "America/Chicago",
    "KMSY": "America/Chicago",
    "KDTW": "America/New_York",
    "LEBL": "Europe/Madrid",
    "LIMC": "Europe/Rome",
    "LOWW": "Europe/Vienna",
    "EBBR": "Europe/Brussels",
    "ENGM": "Europe/Oslo",
    "ESSA": "Europe/Stockholm",
    "EKCH": "Europe/Copenhagen",
    "EFHK": "Europe/Helsinki",
    "EPWA": "Europe/Warsaw",
    "LKPR": "Europe/Prague",
    "LHBP": "Europe/Budapest",
    "LROP": "Europe/Bucharest",
    "LGAV": "Europe/Athens",
    "LPPT": "Europe/Lisbon",
    "ZGGG": "Asia/Shanghai",
    "ZGSZ": "Asia/Shanghai",
    "ZUUU": "Asia/Shanghai",
    "ZHHH": "Asia/Shanghai",
    "RCTP": "Asia/Taipei",
    "RJBB": "Asia/Tokyo",
    "WMKK": "Asia/Kuala_Lumpur",
    "VCBI": "Asia/Colombo",
    "VGZR": "Asia/Dhaka",
    "OPLA": "Asia/Karachi",
}


def detect_market_type(title: str, description: str = "") -> str:
    """Classify weather market type from title."""
    t = (title + " " + description).lower()
    if "highest" in t or "maximum" in t or "high temp" in t:
        return "max_temp"
    if "lowest" in t or "minimum" in t or "low temp" in t:
        return "min_temp"
    if "precipitation" in t or "rainfall" in t or "rain" in t or "snow" in t:
        return "precip"
    if "hurricane" in t or "tropical storm" in t:
        return "hurricane"
    if "between" in t:
        return "range_temp"
    return "max_temp"


def extract_station_from_wunderground_url(url: str) -> Optional[str]:
    """
    Extract ICAO station code from Wunderground URL.
    URL format: https://www.wunderground.com/history/daily/{country}/{city}/{ICAO}/date/{date}
    Scans all path segments for a valid 4-letter ICAO code (handles /date/... suffix).
    """
    host = (urlparse(url or "").hostname or "").lower()
    if host != "wunderground.com" and not host.endswith(".wunderground.com"):
        return None
    # Strip query string and /date/... suffix
    path = url.split("?")[0].rstrip("/")
    path = re.sub(r"/date/[^/]+$", "", path)
    parts = path.split("/")
    # Scan from end: first 4-letter uppercase segment is the ICAO
    for part in reversed(parts):
        icao = part.upper()
        if re.match(r"^[A-Z]{4}$", icao):
            return icao
    return None


def extract_resolution_station(url: str) -> Optional[str]:
    """Only explicit station identifiers on recognized resolution hosts qualify."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host == "aviationweather.gov" or host.endswith(".aviationweather.gov"):
        if parsed.scheme not in ("http", "https") or parsed.path.rstrip("/") != "/api/data/metar":
            return None
        params = parse_qs(parsed.query, keep_blank_values=True)
        values = params.get("ids", [])
        station = values[0].upper() if len(values) == 1 else ""
        return station if re.fullmatch(r"[A-Z][A-Z0-9]{3}", station) else None
    if host == "weather.gov" or host.endswith(".weather.gov"):
        params = {k.lower(): v for k, v in parse_qs(parsed.query).items()}
        values = params.get("site", []) or params.get("station", [])
        station = values[0].upper() if len(values) == 1 else ""
        return station if re.fullmatch(r"[A-Z][A-Z0-9]{3}", station) else None
    return extract_station_from_wunderground_url(url)


def extract_station_name_from_description(description: str) -> Optional[str]:
    """Extract station name like 'Cape Town International Airport Station' from description."""
    # Pattern: "recorded at the X Station" or "recorded by the X Station"
    m = re.search(r"recorded (?:at|by) the ([^.]+? Station)", description, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # Pattern: "X Airport Station"
    m = re.search(r"([A-Z][^.]+?(?:Airport|Weather) Station)", description)
    if m:
        return m.group(1).strip()
    return None


def extract_resolution_url(description: str, fallback_url: str = "") -> str:
    """Return explicit resolution URL, falling back to the first URL found in description."""
    if fallback_url:
        return fallback_url
    if not description:
        return ""
    match = re.search(r"https?://\S+", description)
    return match.group(0).rstrip(').,') if match else ""


# City name → ICAO fallback (used when resolutionSource URL is absent)
_CITY_ICAO: dict = {
    "cape town": "FACT", "lagos": "DNMM", "jeddah": "OEJN",
    "new york": "KJFK", "nyc": "KJFK", "london": "EGLC",
    "paris": "LFPG", "tokyo": "RJTT", "berlin": "EDDB",
    "dubai": "OMDB", "sydney": "YSSY", "seoul": "RKSS",
    "hong kong": "VHHH", "singapore": "WSSS", "shanghai": "ZSPD",
    "beijing": "ZBAA", "moscow": "UUEE", "istanbul": "LTFM",
    "los angeles": "KLAX", "chicago": "KORD", "miami": "KMIA",
    "toronto": "CYYZ", "mexico city": "MMMX", "sao paulo": "SBGR",
    "buenos aires": "SAEZ", "amsterdam": "EHAM", "frankfurt": "EDDF",
    "zurich": "LSZH", "madrid": "LEMD", "rome": "LIRF",
    "cairo": "HECA", "nairobi": "HKNA", "mumbai": "VABB",
    "delhi": "VIDP", "bangkok": "VTBS", "jakarta": "WIII",
    "manila": "RPLL", "karachi": "OPKC", "tehran": "OIIE",
    "riyadh": "OERK", "auckland": "NZAA", "denver": "KDEN",
    "seattle": "KSEA", "boston": "KBOS", "phoenix": "KPHX",
    "dallas": "KDFW", "atlanta": "KATL", "houston": "KIAH",
    "las vegas": "KLAS", "san francisco": "KSFO", "washington": "KDCA",
    "minneapolis": "KMSP", "nashville": "KBNA", "new orleans": "KMSY",
    "detroit": "KDTW", "barcelona": "LEBL", "milan": "LIMC",
    "vienna": "LOWW", "brussels": "EBBR", "oslo": "ENGM",
    "stockholm": "ESSA", "copenhagen": "EKCH", "helsinki": "EFHK",
    "warsaw": "EPWA", "prague": "LKPR", "budapest": "LHBP",
    "bucharest": "LROP", "athens": "LGAV", "lisbon": "LPPT",
    "guangzhou": "ZGGG", "shenzhen": "ZGSZ", "chengdu": "ZUUU",
    "wuhan": "ZHHH", "taipei": "RCTP", "osaka": "RJBB",
    "kuala lumpur": "WMKK", "colombo": "VCBI", "dhaka": "VGZR",
    "lahore": "OPLA",
}


def _icao_from_title(title: str) -> Optional[str]:
    """Fallback: extract ICAO by matching city name in market title."""
    t = title.lower()
    for city, icao in sorted(_CITY_ICAO.items(), key=lambda x: len(x[0]), reverse=True):
        if city in t:
            return icao
    return None


def parse_market_rules(event: dict, market: dict = None) -> dict:
    """
    Parse market rules from Gamma API event + market data.
    Returns normalized market dict with resolution metadata.

    Confidence levels:
    - 'high': Wunderground URL + ICAO extracted
    - 'medium': resolution source found but no ICAO
    - 'low': no resolution source found
    - 'blocked': negRisk or unrecognized type
    """
    title = (market or {}).get("question") or event.get("title", "")
    description = (market or {}).get("description") or event.get("description", "")
    raw_resolution_url = (market or {}).get("resolutionSource") or event.get("resolutionSource", "")
    resolution_url = extract_resolution_url(description, raw_resolution_url)
    neg_risk = event.get("negRisk", False)

    market_type = detect_market_type(title, description)
    supported_weather_market = market_type in ("max_temp", "min_temp", "range_temp")

    # Weather temperature bins are the main strategy universe even when Polymarket marks them as negRisk.
    # Keep blocking unrelated negRisk markets outside the supported weather strategy.
    if neg_risk and not supported_weather_market:
        return {
            "parse_confidence": "blocked",
            "is_tradeable": False,
            "block_reason": "negRisk market outside supported weather strategy",
            "resolution_source": "",
            "resolution_url": resolution_url,
            "station_code": None,
            "station_name": None,
            "timezone": None,
            "market_type": market_type,
            "raw_rules": description,
        }

    # A city default is not evidence of the contract's settlement station.
    station_code = extract_resolution_station(resolution_url)
    station_name = extract_station_name_from_description(description)

    # Determine resolution source name
    lower_desc = description.lower()
    lower_url = resolution_url.lower()
    if "wunderground.com" in lower_url or "wunderground" in lower_desc:
        resolution_source = "wunderground"
    elif "weather.gov" in lower_url:
        resolution_source = "noaa"
    elif "nhc.noaa.gov" in lower_url:
        resolution_source = "nhc"
    elif resolution_url:
        resolution_source = "other"
    else:
        resolution_source = "unknown"

    # Timezone from ICAO
    timezone = ICAO_TIMEZONE.get(station_code, "") if station_code else ""

    # Confidence
    if station_code and resolution_source in ("wunderground", "noaa"):
        confidence = "high"
        is_tradeable = True
    elif resolution_source in ("wunderground", "noaa") and not station_code:
        confidence = "medium"
        is_tradeable = False
    elif station_code and supported_weather_market:
        confidence = "medium"
        is_tradeable = True
    elif resolution_source == "unknown" or not resolution_url:
        confidence = "low"
        is_tradeable = False
    else:
        confidence = "medium"
        is_tradeable = True

    if market_type not in ("max_temp", "min_temp"):
        # For MVP only trade temperature markets
        is_tradeable = is_tradeable and market_type in ("max_temp", "min_temp", "range_temp")

    block_reason = "negRisk weather market supported" if (neg_risk and supported_weather_market) else None
    if not station_code:
        is_tradeable = False
        confidence = "low"
        block_reason = "resolution_station_unverified"

    logger.debug(
        f"Parsed rules: type={market_type} station={station_code} "
        f"src={resolution_source} conf={confidence}"
    )

    return {
        "parse_confidence": confidence,
        "is_tradeable": is_tradeable,
        "block_reason": block_reason,
        "market_type": market_type,
        "resolution_source": resolution_source,
        "resolution_url": resolution_url,
        "station_code": station_code,
        "station_name": station_name or "",
        "timezone": timezone,
        "raw_rules": description[:2000],
    }
