import json
import os

_FILE = os.path.join(os.path.dirname(__file__), "bot_settings.json")
_DEFAULT = {}
REAL_CONFIGURABLE_CITIES = (
    "new york", "singapore", "chicago", "helsinki", "dallas",
    "london",
    "denver",
    "amsterdam",
    "cape town",
    "houston",
    "madrid",
    "moscow",
    "paris",
    "shenzhen",
)


def _normalize_city(value: str | None) -> str:
    return " ".join(str(value or "").lower().replace("_", " ").split())


def get_bot_settings() -> dict:
    if os.path.exists(_FILE):
        try:
            with open(_FILE) as f:
                return {**_DEFAULT, **json.load(f)}
        except Exception:
            pass
    return dict(_DEFAULT)


def save_bot_settings(settings: dict) -> None:
    with open(_FILE, "w") as f:
        json.dump(settings, f)


def get_real_budget_usd() -> float:
    """Return current budget limit (from file or env fallback)."""
    from config import REAL_MAX_BUDGET_USD as _env_default
    s = get_bot_settings()
    return float(s.get("real_budget_usd", _env_default))


def set_real_budget_usd(value: float) -> None:
    s = get_bot_settings()
    s["real_budget_usd"] = value
    save_bot_settings(s)


def get_real_max_active_risk_pct() -> float:
    """Configured active-risk cap, defaulting to the current live 20% level."""
    s = get_bot_settings()
    return max(5.0, min(80.0, float(s.get("real_max_active_risk_pct", 20.0))))


def set_real_max_active_risk_pct(value: float) -> None:
    s = get_bot_settings()
    s["real_max_active_risk_pct"] = max(5.0, min(80.0, round(float(value))))
    save_bot_settings(s)


def get_real_bet_range() -> tuple[float, float]:
    """Return (min_bet, max_bet) for real orders."""
    from config import REAL_MIN_BET_USD, REAL_MAX_BET_USD
    s = get_bot_settings()
    return (
        float(s.get("real_min_bet_usd", REAL_MIN_BET_USD)),
        float(s.get("real_max_bet_usd", REAL_MAX_BET_USD)),
    )


def set_real_bet_range(min_bet: float, max_bet: float) -> None:
    s = get_bot_settings()
    s["real_min_bet_usd"] = min_bet
    s["real_max_bet_usd"] = max_bet
    save_bot_settings(s)


def _real_city_profiles(settings: dict | None = None) -> dict:
    s = settings if settings is not None else get_bot_settings()
    raw = s.get("real_city_profiles", {})
    return raw if isinstance(raw, dict) else {}


def get_real_city_bet_range(city: str) -> tuple[float, float]:
    """Return a city's real-order range, falling back to the global range."""
    normalized = _normalize_city(city)
    s = get_bot_settings()
    profile = _real_city_profiles(s).get(normalized, {})
    if (
        isinstance(profile, dict)
        and "min_bet_usd" in profile
        and "max_bet_usd" in profile
    ):
        min_bet = max(0.5, float(profile["min_bet_usd"]))
        max_bet = max(min_bet, float(profile["max_bet_usd"]))
        return min_bet, max_bet
    if "real_min_bet_usd" in s and "real_max_bet_usd" in s:
        global_min = float(s["real_min_bet_usd"])
        global_max = float(s["real_max_bet_usd"])
    else:
        global_min, global_max = get_real_bet_range()
    if not isinstance(profile, dict):
        return global_min, global_max
    min_bet = float(profile.get("min_bet_usd", global_min))
    max_bet = float(profile.get("max_bet_usd", global_max))
    min_bet = max(0.5, min_bet)
    max_bet = max(min_bet, max_bet)
    return min_bet, max_bet


def set_real_city_bet_range(city: str, min_bet: float, max_bet: float) -> None:
    normalized = _normalize_city(city)
    if normalized not in REAL_CONFIGURABLE_CITIES:
        raise ValueError(f"Unsupported real-trading city: {city}")
    min_value = max(0.5, round(float(min_bet) * 2) / 2)
    max_value = max(min_value, round(float(max_bet) * 2) / 2)
    s = get_bot_settings()
    profiles = dict(_real_city_profiles(s))
    profile = dict(profiles.get(normalized, {}))
    profile["min_bet_usd"] = min_value
    profile["max_bet_usd"] = max_value
    profiles[normalized] = profile
    s["real_city_profiles"] = profiles
    save_bot_settings(s)


def get_demo_bet_range() -> tuple[float, float]:
    """Return (min_bet, max_bet) for demo orders."""
    from config import DEMO_MIN_POSITION_USD, DEMO_MAX_POSITION_USD
    s = get_bot_settings()
    return (
        float(s.get("demo_min_bet_usd", DEMO_MIN_POSITION_USD)),
        float(s.get("demo_max_bet_usd", DEMO_MAX_POSITION_USD)),
    )


def set_demo_bet_range(min_bet: float, max_bet: float) -> None:
    s = get_bot_settings()
    s["demo_min_bet_usd"] = min_bet
    s["demo_max_bet_usd"] = max_bet
    save_bot_settings(s)

def get_demo_budget_usd() -> float:
    s = get_bot_settings()
    return float(s.get("demo_budget_usd", 1000.0))


def set_demo_budget_usd(value: float) -> None:
    s = get_bot_settings()
    s["demo_budget_usd"] = value
    save_bot_settings(s)


def get_demo_enabled() -> bool:
    from data.portfolio_settings import get_portfolio_settings
    return get_portfolio_settings().get("demo_enabled", True)


def set_demo_enabled(value: bool) -> None:
    from data.portfolio_settings import get_portfolio_settings, save_portfolio_settings
    s = get_portfolio_settings()
    s["demo_enabled"] = value
    save_portfolio_settings(s)


def get_real_enabled() -> bool:
    from config import REAL_TRADING_ENABLED
    from data.portfolio_settings import get_portfolio_settings
    s = get_portfolio_settings()
    return s.get("real_enabled", REAL_TRADING_ENABLED)


def set_real_enabled(value: bool) -> None:
    from data.portfolio_settings import get_portfolio_settings, save_portfolio_settings
    s = get_portfolio_settings()
    s["real_enabled"] = value
    save_portfolio_settings(s)


def get_real_max_open_positions() -> int:
    from data.experiment_policy import get_experiment
    if get_experiment():
        return 1
    s = get_bot_settings()
    return int(s.get("real_max_open_positions", 15))


def get_real_strategy_city() -> str:
    s = get_bot_settings()
    city = _normalize_city(s.get("real_strategy_city", "london"))
    return city if city in REAL_CONFIGURABLE_CITIES else "london"


def get_real_primary_second_position_enabled() -> bool:
    return get_real_city_second_position_enabled(get_real_strategy_city())


def set_real_primary_second_position_enabled(value: bool) -> None:
    set_real_city_second_position_enabled(get_real_strategy_city(), value)


def get_real_secondary_city() -> str:
    s = get_bot_settings()
    city = _normalize_city(s.get("real_secondary_city", ""))
    return city if city in REAL_CONFIGURABLE_CITIES else ""


def get_real_secondary_city_enabled() -> bool:
    s = get_bot_settings()
    secondary = get_real_secondary_city()
    return bool(
        s.get("real_secondary_city_enabled", False)
        and secondary
        and secondary != get_real_strategy_city()
    )


def set_real_secondary_city(city: str | None) -> None:
    normalized = _normalize_city(city)
    if normalized and normalized not in REAL_CONFIGURABLE_CITIES:
        raise ValueError(f"Unsupported real-trading city: {city}")
    if normalized == get_real_strategy_city():
        raise ValueError("Secondary city must differ from the primary city")
    s = get_bot_settings()
    changed = normalized != _normalize_city(s.get("real_secondary_city", ""))
    s["real_secondary_city"] = normalized
    if changed or not normalized:
        s["real_secondary_city_enabled"] = False
    save_bot_settings(s)


def set_real_secondary_city_enabled(value: bool) -> None:
    s = get_bot_settings()
    enabled = bool(value)
    city = _normalize_city(s.get("real_secondary_city", ""))
    primary = get_real_strategy_city()
    if enabled and (not city or city == primary or city not in REAL_CONFIGURABLE_CITIES):
        raise ValueError("Select a valid secondary city first")
    s["real_secondary_city_enabled"] = enabled
    if enabled:
        s["real_paused_cities"] = [
            paused
            for paused in s.get("real_paused_cities", [])
            if _normalize_city(paused) != city
        ]
    _ensure_real_slot_capacity(s)
    save_bot_settings(s)


def get_real_city_second_position_enabled(city: str) -> bool:
    normalized = _normalize_city(city)
    if normalized not in REAL_CONFIGURABLE_CITIES:
        return False
    s = get_bot_settings()
    profile = _real_city_profiles(s).get(normalized, {})
    if isinstance(profile, dict) and "max_positions" in profile:
        return int(profile.get("max_positions", 1)) >= 2
    if normalized == get_real_strategy_city():
        return bool(s.get("real_primary_second_position_enabled", False))
    if normalized == get_real_secondary_city():
        return int(s.get("real_secondary_city_max_positions", 1)) >= 2
    return False


def _configured_real_cities_from(settings: dict) -> list[str]:
    primary = _normalize_city(settings.get("real_strategy_city", "london"))
    primary = primary if primary in REAL_CONFIGURABLE_CITIES else "london"
    cities = [primary]
    secondary = _normalize_city(settings.get("real_secondary_city", ""))
    if (
        settings.get("real_secondary_city_enabled", False)
        and secondary in REAL_CONFIGURABLE_CITIES
        and secondary != primary
    ):
        cities.append(secondary)
    return cities


def _ensure_real_slot_capacity(settings: dict) -> None:
    profiles = _real_city_profiles(settings)
    required = 0
    for city in _configured_real_cities_from(settings):
        profile = profiles.get(city, {})
        if isinstance(profile, dict) and "max_positions" in profile:
            limit = max(1, min(2, int(profile.get("max_positions", 1))))
        elif city == _normalize_city(settings.get("real_strategy_city", "london")):
            limit = 2 if settings.get("real_primary_second_position_enabled", False) else 1
        else:
            limit = max(1, min(2, int(settings.get("real_secondary_city_max_positions", 1))))
        required += limit
    settings["real_max_open_positions"] = max(
        required, int(settings.get("real_max_open_positions", 1))
    )


def set_real_city_second_position_enabled(city: str, value: bool) -> None:
    normalized = _normalize_city(city)
    if normalized not in REAL_CONFIGURABLE_CITIES:
        raise ValueError(f"Unsupported real-trading city: {city}")
    s = get_bot_settings()
    profiles = dict(_real_city_profiles(s))
    profile = dict(profiles.get(normalized, {}))
    profile["max_positions"] = 2 if bool(value) else 1
    profiles[normalized] = profile
    s["real_city_profiles"] = profiles
    # Keep legacy keys in sync during the transition.
    if normalized == _normalize_city(s.get("real_strategy_city", "london")):
        s["real_primary_second_position_enabled"] = bool(value)
    if normalized == _normalize_city(s.get("real_secondary_city", "")):
        s["real_secondary_city_max_positions"] = 2 if bool(value) else 1
    _ensure_real_slot_capacity(s)
    save_bot_settings(s)


def get_real_city_position_limit(city: str) -> int:
    normalized = _normalize_city(city)
    from data.experiment_policy import get_experiment, experiment_cities
    if get_experiment():
        return 1 if normalized in experiment_cities() else 0
    if normalized in get_real_allowed_cities():
        return 2 if get_real_city_second_position_enabled(normalized) else 1
    return 0


def get_real_allowed_cities() -> list[str]:
    from data.experiment_policy import get_experiment, experiment_cities
    if get_experiment():
        return experiment_cities()
    cities = [get_real_strategy_city()]
    if get_real_secondary_city_enabled():
        cities.append(get_real_secondary_city())
    return cities


def get_real_paused_cities() -> list[str]:
    s = get_bot_settings()
    return [c.lower().strip() for c in s.get("real_paused_cities", [])]


def get_real_portfolio_start_usd() -> float:
    s = get_bot_settings()
    return float(s.get("real_portfolio_start_usd", 105.0))


def get_real_goal_usd() -> float:
    s = get_bot_settings()
    return float(s.get('real_goal_usd', 200.0))


def set_real_goal_usd(value: float) -> None:
    s = get_bot_settings()
    s['real_goal_usd'] = max(1.0, round(value))
    save_bot_settings(s)
