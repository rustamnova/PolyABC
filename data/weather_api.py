"""
Weather data module — multi-source ensemble for Polymarket weather markets.

Sources:
  1. Open-Meteo: GFS + ECMWF models (free, no key)
  2. WeatherAPI.com: commercial API with current + forecast (key required)
  3. METAR/TAF: aviation observations via aviationweather.gov (free)

Resolution source: Weather Underground (Polymarket uses WU for settlement).
We approximate WU readings with airport METAR data and Open-Meteo.
"""
import re
import math
from typing import Optional, Dict, Tuple, List
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

import asyncio as _asyncio
import aiohttp
from loguru import logger
from config import (
    FORECAST_CACHE_TTL_SEC,
    MET_NO_CONTACT,
    OPENMETEO_API_KEY,
    OPENMETEO_BASE_URL,
    WEATHERAPI_KEY,
)

# In-memory forecast cache: (city, date_str) -> result dict
_forecast_cache: dict = {}
_CACHE_TTL_SEC = FORECAST_CACHE_TTL_SEC

OPENMETEO_URL = OPENMETEO_BASE_URL
METAR_URL = "https://aviationweather.gov/api/data/metar"
WEATHERAPI_URL = "https://api.weatherapi.com/v1/forecast.json"
TIMEOUT = aiohttp.ClientTimeout(total=15)

_openmeteo_rate_limited_until: datetime | None = None


def _openmeteo_backoff_until_next_utc_day() -> datetime:
    now_utc = datetime.now(timezone.utc)
    tomorrow = now_utc.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=timezone.utc)


def _city_timezone(city: str, station_context=None):
    if station_context:
        return ZoneInfo(station_context['timezone'])
    from services.rules_parser import ICAO_TIMEZONE
    info = CITY_DATA.get(city.lower())
    if info and info[2] in ICAO_TIMEZONE:
        return ZoneInfo(ICAO_TIMEZONE[info[2]])
    city_info = CITY_DATA.get(city.lower())
    if not city_info:
        return timezone.utc
    return timezone(timedelta(hours=city_info[3]))


def _target_local_date(city: str, target_date: datetime, station_context=None):
    # Extracted title dates are calendar labels, not instants to shift by timezone.
    return target_date.date()


def _days_ahead_local(city: str, target_date: datetime, station_context=None) -> int:
    zone = _city_timezone(city, station_context)
    now_local = datetime.now(timezone.utc).astimezone(zone).date()
    return (_target_local_date(city, target_date, station_context) - now_local).days

# City → (lat, lon, ICAO, timezone_offset_hours)
# Timezone offset for local-time nowcasting (approximate, ignores DST)
CITY_DATA: Dict[str, Tuple[float, float, str, int]] = {
    "cape town":      (-33.97,  18.60, "FACT",  2),
    "lagos":          (  6.58,   3.32, "DNMM",  1),
    "jeddah":         ( 21.67,  39.15, "OEJN",  3),
    "new york":       ( 40.70, -73.93, "KJFK", -5),
    "nyc":            ( 40.70, -73.93, "KJFK", -5),
    "london":         ( 51.48,  -0.45, "EGLL",  0),
    "paris":          ( 48.87,   2.35, "LFPG",  1),
    "tokyo":          ( 35.55, 139.78, "RJTT",  9),
    "berlin":         ( 52.52,  13.40, "EDDB",  1),
    "dubai":          ( 25.25,  55.36, "OMDB",  4),
    "sydney":         (-33.87, 151.21, "YSSY", 10),
    "seoul":          ( 37.56, 126.79, "RKSS",  9),
    "hong kong":      ( 22.31, 113.91, "VHHH",  8),
    "singapore":      (  1.37, 103.99, "WSSS",  8),
    "shanghai":       ( 31.15, 121.80, "ZSPD",  8),
    "beijing":        ( 40.08, 116.59, "ZBAA",  8),
    "moscow":         ( 55.97,  37.41, "UUEE",  3),
    "istanbul":       ( 41.26,  28.74, "LTFM",  3),
    "los angeles":    ( 33.94,-118.41, "KLAX", -8),
    "chicago":        ( 41.97, -87.91, "KORD", -6),
    "miami":          ( 25.79, -80.29, "KMIA", -5),
    "toronto":        ( 43.68, -79.63, "CYYZ", -5),
    "mexico city":    ( 19.43, -99.07, "MMMX", -6),
    "sao paulo":      (-23.43, -46.47, "SBGR", -3),
    "buenos aires":   (-34.82, -58.54, "SAEZ", -3),
    "amsterdam":      ( 52.31,   4.76, "EHAM",  1),
    "frankfurt":      ( 50.03,   8.57, "EDDF",  1),
    "zurich":         ( 47.46,   8.55, "LSZH",  1),
    "madrid":         ( 40.47,  -3.57, "LEMD",  1),
    "rome":           ( 41.80,  12.24, "LIRF",  1),
    "cairo":          ( 30.11,  31.40, "HECA",  2),
    "nairobi":        ( -1.32,  36.93, "HKNA",  3),
    "mumbai":         ( 19.09,  72.87, "VABB",  5),
    "delhi":          ( 28.56,  77.12, "VIDP",  5),
    "bangkok":        ( 13.68, 100.75, "VTBS",  7),
    "jakarta":        ( -6.13, 106.65, "WIII",  7),
    "manila":         ( 14.52, 121.02, "RPLL",  8),
    "karachi":        ( 24.91,  67.17, "OPKC",  5),
    "tehran":         ( 35.69,  51.31, "OIIE",  3),
    "riyadh":         ( 24.96,  46.70, "OERK",  3),
    "auckland":       (-37.01, 174.79, "NZAA", 12),
    "denver":         ( 39.86,-104.67, "KDEN", -7),
    "seattle":        ( 47.45,-122.31, "KSEA", -8),
    "boston":         ( 42.37, -71.01, "KBOS", -5),
    "phoenix":        ( 33.44,-112.01, "KPHX", -7),
    "dallas":         ( 32.90, -97.04, "KDFW", -6),
    "atlanta":        ( 33.63, -84.44, "KATL", -5),
    "houston":        ( 29.99, -95.34, "KIAH", -6),
    "las vegas":      ( 36.08,-115.15, "KLAS", -8),
    "san francisco":  ( 37.62,-122.38, "KSFO", -8),
    "washington":     ( 38.95, -77.46, "KDCA", -5),
    "minneapolis":    ( 44.88, -93.22, "KMSP", -6),
    "nashville":      ( 36.12, -86.68, "KBNA", -6),
    "new orleans":    ( 29.99, -90.26, "KMSY", -6),
    "detroit":        ( 42.21, -83.35, "KDTW", -5),
    "amsterdam":      ( 52.31,   4.76, "EHAM",  1),
    "barcelona":      ( 41.30,   2.08, "LEBL",  1),
    "milan":          ( 45.63,   8.72, "LIMC",  1),
    "vienna":         ( 48.11,  16.57, "LOWW",  1),
    "brussels":       ( 50.90,   4.48, "EBBR",  1),
    "oslo":           ( 60.20,  11.08, "ENGM",  1),
    "stockholm":      ( 59.65,  17.92, "ESSA",  1),
    "copenhagen":     ( 55.62,  12.66, "EKCH",  1),
    "helsinki":       ( 60.32,  24.96, "EFHK",  2),
    "warsaw":         ( 52.17,  20.97, "EPWA",  1),
    "prague":         ( 50.10,  14.26, "LKPR",  1),
    "budapest":       ( 47.44,  19.26, "LHBP",  1),
    "bucharest":      ( 44.57,  26.10, "LROP",  2),
    "athens":         ( 37.94,  23.95, "LGAV",  2),
    "lisbon":         ( 38.78,  -9.13, "LPPT",  0),
    "beijing":        ( 40.08, 116.59, "ZBAA",  8),
    "guangzhou":      ( 23.39, 113.30, "ZGGG",  8),
    "shenzhen":       ( 22.64, 113.81, "ZGSZ",  8),
    "chengdu":        ( 30.57, 103.95, "ZUUU",  8),
    "wuhan":          ( 30.78, 114.21, "ZHHH",  8),
    "taipei":         ( 25.08, 121.23, "RCTP",  8),
    "osaka":          ( 34.78, 135.44, "RJBB",  9),
    "kuala lumpur":   (  2.75, 101.71, "WMKK",  8),
    "colombo":        (  7.18,  79.88, "VCBI",  5),
    "dhaka":          ( 23.84,  90.40, "VGZR",  6),
    "lahore":         ( 31.52,  74.40, "OPLA",  5),
}



# Verified against AWC stationinfo on 2026-09-24. Other stations are looked up.
_station_cache = {
    "EGLC": {"lat": 51.505, "lon": 0.055},
    "KBKF": {"lat": 39.713, "lon": -104.758},
}

async def resolve_station_context(city: str, station_code: str):
    from services.rules_parser import ICAO_TIMEZONE
    code = str(station_code or "").upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9]{3}", code):
        return None
    info = CITY_DATA.get(city.lower())
    tz_name = ICAO_TIMEZONE.get(code) or (ICAO_TIMEZONE.get(info[2]) if info else None)
    if not tz_name:
        return None
    if code not in _station_cache:
        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
                async with session.get("https://aviationweather.gov/api/data/stationinfo",
                                       params={"ids": code, "format": "json"}) as response:
                    if response.status != 200:
                        return None
                    rows = await response.json()
            row = next((r for r in rows if r.get("icaoId", r.get("id")) == code), None)
            if not row:
                return None
            lat, lon = float(row["lat"]), float(row["lon"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return None
            _station_cache[code] = {"lat": lat, "lon": lon}
        except Exception as exc:
            logger.warning(f"Station coordinates unavailable: {code}: {type(exc).__name__}")
            return None
    return {**_station_cache[code], "icao": code, "timezone": tz_name}

def _forecast_location(city: str, station_context=None):
    if not station_context:
        return CITY_DATA.get(city.lower())
    offset = datetime.now(ZoneInfo(station_context["timezone"])).utcoffset().total_seconds()/3600
    return (station_context["lat"], station_context["lon"], station_context["icao"], offset)

def extract_city_date(title: str) -> Tuple[Optional[str], Optional[datetime]]:
    """Extract city name and date from Polymarket weather event title."""
    title_lower = title.lower()

    city_found = None
    for city in sorted(CITY_DATA.keys(), key=len, reverse=True):
        if city in title_lower:
            city_found = city
            break

    months = {
        "january": 1, "jan": 1, "february": 2, "feb": 2,
        "march": 3, "mar": 3, "april": 4, "apr": 4,
        "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
        "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
        "october": 10, "oct": 10, "november": 11, "nov": 11,
        "december": 12, "dec": 12,
    }

    date_found = None
    now_utc = datetime.now(timezone.utc)
    for month_name, month_num in months.items():
        m = re.search(rf"{month_name}\s+(\d{{1,2}})", title_lower)
        if m:
            day = int(m.group(1))
            year = now_utc.year
            try:
                date_found = datetime(year, month_num, day, 12, 0, tzinfo=timezone.utc)
                # Roll into next year only for dates that are clearly part of the next season,
                # not for markets that resolved yesterday or a few days ago.
                if date_found < now_utc - timedelta(days=180):
                    date_found = datetime(year + 1, month_num, day, 12, 0, tzinfo=timezone.utc)
            except ValueError:
                pass
            break

    return city_found, date_found


def extract_temp_range(title: str) -> Optional[Tuple[Optional[float], Optional[float]]]:
    """Extract temperature bounds from market title (handles °C and °F)."""
    title_lower = title.lower()

    def to_c(val: float, unit: str) -> float:
        return (val - 32) * 5 / 9 if unit.strip() in ("f", "°f") else val

    # "above X°C / X°F / X degrees"
    m = re.search(r"above\s+(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)", title_lower)
    if m:
        return (to_c(float(m.group(1)), m.group(2)), None)

    # "below X" / "less than X"
    m = re.search(r"(?:below|less than|under)\s+(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)", title_lower)
    if m:
        return (None, to_c(float(m.group(1)), m.group(2)))

    # "at least X" / "X or above"
    m = re.search(r"(?:at least|at or above|be at)\s+(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)", title_lower)
    if m:
        return (to_c(float(m.group(1)), m.group(2)), None)

    # "between X and Y" / "X to Y"
    m = re.search(
        r"between\s+(-?\d+(?:\.\d+)?)\s*(?:°?\s*[cf]?\s*(?:and|to|-)\s*)(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)",
        title_lower
    )
    if m:
        lo, hi, unit = float(m.group(1)), float(m.group(2)), m.group(3)
        return (to_c(lo, unit), to_c(hi, unit))

    # "X or higher" / "X°C or higher" / "X°F or higher" / "X or above"
    # e.g. "Will the highest temperature be 74°F or higher" -> P(T >= 23.3°C)
    m = re.search(r"(-?[0-9]+(?:[.][0-9]+)?)\s*°?\s*([cf]?)\s*(?:or higher|or above|and above|and higher)", title_lower)
    if m:
        return (to_c(float(m.group(1)), m.group(2)), None)

    # "X or below" / "X°C or below" / "X°F or below" / "X or lower"
    # e.g. "Will the highest temperature be 14°C or below" -> P(T <= 14°C)
    m = re.search(r"(-?[0-9]+(?:[.][0-9]+)?)\s*°?\s*([cf]?)\s*(?:or below|or lower|and below|and lower|or less)", title_lower)
    if m:
        return (None, to_c(float(m.group(1)), m.group(2)))

    # "X-Y°C" compact pattern
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)", title_lower)
    if m:
        lo, hi, unit = float(m.group(1)), float(m.group(2)), m.group(3)
        if lo < hi:  # sanity check (not a date range)
            return (to_c(lo, unit), to_c(hi, unit))

    # "be X°C" / "reach X°C" / "equal X°C" — exact 1-degree bucket
    # WU reports integers, so "be 36°C" means actual rounds to 36 → [35.5, 36.5)
    m = re.search(r"\b(?:be|reach|equal|exactly)\s+(-?\d+(?:\.\d+)?)\s*°?\s*([cf]?)\b", title_lower)
    if m:
        val_c = to_c(float(m.group(1)), m.group(2))
        return (val_c - 0.5, val_c + 0.5)

    return None


def detect_market_type(title: str) -> str:
    """Classify market: 'max_temp', 'min_temp', 'range_temp', 'precip', 'other'."""
    t = title.lower()
    if "highest" in t or "maximum" in t or "max" in t or "high temp" in t:
        return "max_temp"
    if "lowest" in t or "minimum" in t or "min" in t or "low temp" in t:
        return "min_temp"
    if "precipitation" in t or "rainfall" in t or "rain" in t or "snow" in t:
        return "precip"
    if "between" in t or "range" in t:
        return "range_temp"
    return "max_temp"  # default assumption for temperature markets


async def fetch_openmeteo_ensemble(city: str, target_date: datetime, station_context=None) -> Optional[Dict]:
    """
    Fetch GFS + ECMWF forecasts separately via Open-Meteo.
    Returns ensemble stats: mean, std, min, max across models.
    """
    global _openmeteo_rate_limited_until

    city_info = _forecast_location(city, station_context)
    if not city_info:
        return None

    now_utc = datetime.now(timezone.utc)
    if _openmeteo_rate_limited_until and now_utc < _openmeteo_rate_limited_until:
        logger.debug(
            f"Open-Meteo backoff active until {_openmeteo_rate_limited_until.isoformat()}"
        )
        return None

    lat, lon, icao, tz_offset = city_info
    date_str = _target_local_date(city, target_date, station_context).isoformat()

    results = []
    model_configs = [
        ("gfs", {"models": "gfs_seamless"}),
        ("ecmwf", {"models": "ecmwf_ifs025"}),
        ("icon", {"models": "icon_seamless"}),
        ("arpege", {"models": "arpege_world"}),
        ("gem", {"models": "gem_seamless"}),
        ("ukmo", {"models": "ukmo_seamless"}),
        ("best", {}),
    ]

    ensemble_timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=ensemble_timeout) as sess:
        for model_name, extra_params in model_configs:
            params = {
                "latitude": lat,
                "longitude": lon,
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
                "timezone": "auto",
                "start_date": date_str,
                "end_date": date_str,
                **extra_params,
            }
            if OPENMETEO_API_KEY:
                params["apikey"] = OPENMETEO_API_KEY
            try:
                async with sess.get(OPENMETEO_URL, params=params) as resp:
                    if resp.status == 429:
                        _openmeteo_rate_limited_until = _openmeteo_backoff_until_next_utc_day()
                        logger.warning(
                            "Open-Meteo daily rate limit exceeded; skipping ensemble "
                            f"requests until {_openmeteo_rate_limited_until.isoformat()}"
                        )
                        break
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                daily = data.get("daily", {})
                t_max = daily.get("temperature_2m_max", [None])[0]
                t_min = daily.get("temperature_2m_min", [None])[0]
                precip = (daily.get("precipitation_sum") or [0])[0] or 0
                if t_max is not None:
                    results.append({
                        "model": model_name,
                        "temp_max_c": float(t_max),
                        "temp_min_c": float(t_min) if t_min is not None else float(t_max) - 8,
                        "precip_mm": float(precip),
                    })
            except Exception as e:
                logger.debug(f"Open-Meteo {model_name} error for {city}: {e}")
            await _asyncio.sleep(0.3)

    if not results:
        return None

    max_temps = [r["temp_max_c"] for r in results]
    min_temps = [r["temp_min_c"] for r in results]
    precips = [r["precip_mm"] for r in results]

    ensemble_max = sum(max_temps) / len(max_temps)
    ensemble_min = sum(min_temps) / len(min_temps)

    # Model spread (disagreement) as additional uncertainty
    model_spread = max(max_temps) - min(max_temps) if len(max_temps) > 1 else 1.0

    return {
        "city": city,
        "date": date_str,
        "temp_max_c": round(ensemble_max, 2),
        "temp_min_c": round(ensemble_min, 2),
        "precip_mm": round(sum(precips) / len(precips), 2),
        "model_spread_c": round(model_spread, 2),
        "n_models": len(results),
        "models": [r["model"] for r in results],
        "lat": lat,
        "lon": lon,
        "icao": icao,
        "tz_offset": tz_offset,
        "source": "open-meteo-ensemble",
    }


async def fetch_weatherapi(city: str, target_date: datetime, station_context=None) -> Optional[Dict]:
    """Fetch forecast from WeatherAPI.com."""
    if not WEATHERAPI_KEY:
        return None

    city_info = _forecast_location(city, station_context)
    if not city_info:
        return None
    lat, lon, icao, tz_offset = city_info

    days_ahead = max(0, _days_ahead_local(city, target_date, station_context))

    if days_ahead > 14:
        return None  # WeatherAPI only supports 14-day forecast on paid plans

    params = {
        "key": WEATHERAPI_KEY,
        "q": f"{lat},{lon}",
        "days": min(days_ahead + 2, 14),
        "aqi": "no",
        "alerts": "no",
    }

    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as sess:
            async with sess.get(WEATHERAPI_URL, params=params) as resp:
                if resp.status != 200:
                    logger.debug(f"WeatherAPI error {resp.status} for {city}")
                    return None
                data = await resp.json()

        target_str = _target_local_date(city, target_date, station_context).isoformat()
        forecast_days = data.get("forecast", {}).get("forecastday", [])
        for day in forecast_days:
            if day.get("date") == target_str:
                d = day.get("day", {})
                return {
                    "temp_max_c": float(d.get("maxtemp_c", 0)),
                    "temp_min_c": float(d.get("mintemp_c", 0)),
                    "precip_mm": float(d.get("totalprecip_mm", 0)),
                    "humidity": d.get("avghumidity", 0),
                    "source": "weatherapi",
                }
        return None

    except Exception as e:
        logger.debug(f"WeatherAPI error for {city}: {e}")
        return None


async def fetch_metar(icao: str) -> Optional[Dict]:
    """Fetch latest METAR observation for an airport."""
    params = {"ids": icao, "format": "json", "taf": "false", "hours": "3"}
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as sess:
            async with sess.get(METAR_URL, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        if not data or not isinstance(data, list):
            return None
        m = data[0]
        return {
            "icao": icao,
            "temp_c": m.get("temp"),
            "dewpoint_c": m.get("dewp"),
            "wind_speed_kt": m.get("wspd"),
            "raw": m.get("rawOb", ""),
            "obs_time": m.get("reportTime", ""),
        }
    except Exception as e:
        logger.debug(f"METAR unavailable for {icao}: {e}")
        return None


async def fetch_metno(city: str, target_date: datetime, station_context=None) -> Optional[Dict]:
    """Fetch forecast from MET Norway."""
    city_info = _forecast_location(city, station_context)
    if not city_info:
        return None
    lat, lon, icao, tz_offset = city_info

    zone = _city_timezone(city, station_context)
    days_ahead = _days_ahead_local(city, target_date, station_context)
    if days_ahead < 0 or days_ahead > 9:
        return None

    url = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
    if not MET_NO_CONTACT:
        return None
    headers = {"User-Agent": f"PolyABC/1.0 {MET_NO_CONTACT}"}
    params = {"lat": round(lat, 4), "lon": round(lon, 4)}

    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as sess:
            async with sess.get(url, headers=headers, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except Exception as e:
        logger.debug(f"MET Norway unavailable for {city}: {e}")
        return None

    target_local_day = _target_local_date(city, target_date)
    timeseries = data.get("properties", {}).get("timeseries", [])
    day_temps = []
    for entry in timeseries:
        ts = entry.get("time", "")
        if not ts:
            continue
        try:
            obs_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if obs_dt.astimezone(zone).date() != target_local_day:
            continue
        instant = entry.get("data", {}).get("instant", {}).get("details", {})
        t = instant.get("air_temperature")
        if t is not None:
            day_temps.append(float(t))

    if not day_temps:
        return None

    return {
        "temp_max_c": round(max(day_temps), 2),
        "temp_min_c": round(min(day_temps), 2),
        "precip_mm": 0.0,
        "source": "met-norway",
    }


async def fetch_combined_forecast(city: str, target_date: datetime, station_code=None) -> Optional[Dict]:
    """
    Fetch from all available sources and combine into a unified forecast.
    Returns dict with ensemble mean + uncertainty estimate.
    """
    import asyncio
    import time

    station_context = await resolve_station_context(city, station_code) if station_code else None
    if station_code and station_context is None:
        return None
    local_date = _target_local_date(city, target_date, station_context).isoformat()
    cache_key = (city.lower(), station_code, local_date)
    cached = _forecast_cache.get(cache_key)
    if cached and (time.time() - cached["_ts"]) < _CACHE_TTL_SEC:
        return cached["data"]

    ensemble_task = fetch_openmeteo_ensemble(city, target_date, station_context)
    weatherapi_task = fetch_weatherapi(city, target_date, station_context)
    metno_task = fetch_metno(city, target_date, station_context)

    ensemble, wapi, metno = await asyncio.gather(
        ensemble_task,
        weatherapi_task,
        metno_task,
        return_exceptions=True,
    )

    if isinstance(ensemble, Exception):
        ensemble = None
    if isinstance(wapi, Exception):
        wapi = None
    if isinstance(metno, Exception):
        metno = None

    if ensemble is None and wapi is None and metno is None:
        return None

    # Combine max temp estimates from available sources
    max_temps = []
    min_temps = []
    sources = []
    per_source = {}
    model_spread = 1.0
    city_info = _forecast_location(city, station_context)
    lat, lon, icao, tz_offset = city_info if city_info else (0, 0, "", 0)

    if ensemble is not None:
        max_temps.append(ensemble["temp_max_c"])
        min_temps.append(ensemble["temp_min_c"])
        sources.append("open-meteo-ensemble")
        per_source["open-meteo"] = {
            "max": round(ensemble["temp_max_c"], 1),
            "min": round(ensemble["temp_min_c"], 1),
            "n": ensemble.get("n_models", 1),
        }
        model_spread = ensemble.get("model_spread_c", 1.0)
        lat = ensemble.get("lat", lat)
        lon = ensemble.get("lon", lon)
        icao = ensemble.get("icao", icao)
        tz_offset = ensemble.get("tz_offset", tz_offset)
        date_str = ensemble["date"]
    else:
        date_str = local_date

    if wapi and isinstance(wapi, dict):
        max_temps.append(wapi["temp_max_c"])
        min_temps.append(wapi["temp_min_c"])
        sources.append("weatherapi")
        per_source["weatherapi"] = {
            "max": round(wapi["temp_max_c"], 1),
            "min": round(wapi["temp_min_c"], 1),
        }

    if metno and isinstance(metno, dict):
        max_temps.append(metno["temp_max_c"])
        min_temps.append(metno["temp_min_c"])
        sources.append("met-norway")
        per_source["met-norway"] = {
            "max": round(metno["temp_max_c"], 1),
            "min": round(metno["temp_min_c"], 1),
        }

    combined_max = sum(max_temps) / len(max_temps)
    combined_min = sum(min_temps) / len(min_temps)

    # Uncertainty: base + model spread + source disagreement
    base_uncertainty = _base_uncertainty(target_date)
    source_spread = max(max_temps) - min(max_temps) if len(max_temps) > 1 else 0
    total_uncertainty = math.sqrt(base_uncertainty**2 + model_spread**2 + source_spread**2)
    if ensemble is None:
        total_uncertainty = math.sqrt(total_uncertainty**2 + 1.5**2)
    total_uncertainty = max(0.8, min(6.0, total_uncertainty))

    result = {
        "city": city,
        "date": date_str,
        "temp_max_c": round(combined_max, 2),
        "temp_min_c": round(combined_min, 2),
        "precip_mm": (
            ensemble.get("precip_mm", 0)
            if ensemble
            else (wapi.get("precip_mm", 0) if wapi else 0)
        ),
        "uncertainty_c": round(total_uncertainty, 2),
        "model_spread_c": round(model_spread, 2),
        "source_spread_c": round(source_spread, 2),
        "sources": sources,
        "per_source": per_source,
        "n_models": (ensemble.get("n_models", 1) if ensemble else 0) + (1 if wapi else 0) + (1 if metno else 0),
        "lat": lat,
        "lon": lon,
        "icao": icao,
        "tz_offset": tz_offset,
        "station_verified": station_context is not None,
        "timezone": station_context["timezone"] if station_context else None,
    }
    _forecast_cache[cache_key] = {"data": result, "_ts": time.time()}
    return result


def _base_uncertainty(target_date: datetime) -> float:
    """Base forecast uncertainty in °C by days ahead."""
    now = datetime.now(timezone.utc)
    days = max(0, (target_date.date() - now.date()).days)
    # WMO standard: ~1°C today, ~2°C at 3 days, ~3°C at 7 days, ~4°C at 14 days
    return min(1.0 + days * 0.4, 5.0)


def calc_temp_probability(
    forecast_temp: float,
    uncertainty: float,
    lower: Optional[float],
    upper: Optional[float],
    market_type: str = "max_temp",
) -> float:
    """
    Probability that the RESOLVED temperature falls in [lower, upper].
    Uses normal distribution. Uncertainty is 1-sigma in °C.
    """
    def normal_cdf(x: float, mu: float, sigma: float) -> float:
        return 0.5 * (1 + math.erf((x - mu) / (sigma * math.sqrt(2))))

    if lower is None and upper is None:
        return 0.5

    if lower is None:
        p = normal_cdf(upper, forecast_temp, uncertainty)
    elif upper is None:
        p = 1.0 - normal_cdf(lower, forecast_temp, uncertainty)
    else:
        p = (normal_cdf(upper, forecast_temp, uncertainty)
             - normal_cdf(lower, forecast_temp, uncertainty))

    return max(0.01, min(0.99, p))
