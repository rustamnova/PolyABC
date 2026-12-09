"""Weather market analyzer with calibrated market and weather probabilities.

Real orders are executed as FAK taker orders, so entry advice is evaluated using
taker costs only.  The weather estimate is shrunk toward the liquid market prior
to avoid treating a noisy one-degree-bin model as certain independent truth.
"""
from typing import Optional, List
from datetime import datetime, timezone
from loguru import logger

from data.weather_api import (
    extract_city_date,
    extract_temp_range,
    detect_market_type,
    fetch_combined_forecast,
    fetch_metar,
    calc_temp_probability,
)
from analysis.edge_calculator import (
    calculate_kelly_bet,
    combine_probabilities as combine_market_weather_probabilities,
)
from config import (
    CITY_BLACKLIST,
    EDGE_THRESHOLD,
    FULL_ENSEMBLE_MIN_MODELS,
    MAKER_REBATE,
    MAX_DAYS_AHEAD,
    MAX_MARKET_SPREAD,
    MAX_MODEL_SPREAD_C,
    MAX_SOURCE_SPREAD_C,
    MIN_LIQUIDITY,
    MIN_VOLUME_24H,
    MIN_WEATHER_SOURCES,
    PAPER_BANKROLL,
    TAKER_FEE,
)

import time as _time

_skills_cache: dict = {}
_skills_loaded_at: float = 0.0
_SKILLS_TTL = 1800
_MIN_TRADES_FOR_CITY_BIAS = 80
_MIN_WINRATE_FOR_CITY_BIAS = 52.0
_MAX_ABS_CITY_BIAS_C = 8.0  # raised from 1.5 — NYC bias is -5.7°C, cap was cutting it to 26%

# Dynamic sigma by forecast horizon (best practice: uncertainty grows with days ahead)
# Source: WeatherBot.finance — σ=0.8°C at 6h → 5.5°C at 10d
_SIGMA_FLOOR_BY_DAYS: dict = {0: 1.2, 1: 2.0, 2: 2.8, 3: 3.5}
# Minimum calibration samples required to trust a data-driven city bias
_MIN_CALIBRATION_SAMPLES_FOR_BIAS = 5

_llm_cache: dict = {}  # (city, date_str, market_type, range_key) -> (p_llm, ts)
_LLM_CACHE_TTL = 7200  # 2 hours — same market analyzed twice per 15-min scan reuses result


def _llm_cache_key(city: str, target_date, market_type: str, lower: float, upper: float) -> str:
    date_str = str(target_date.date()) if hasattr(target_date, "date") else str(target_date)
    lo = round(lower, 1) if lower is not None else "inf"
    hi = round(upper, 1) if upper is not None else "inf"
    return f"{city.lower()}|{date_str}|{market_type}|{lo}-{hi}"


def _get_cached_llm(key: str) -> Optional[float]:
    entry = _llm_cache.get(key)
    if entry is None:
        return None
    p_llm, ts = entry
    if _time.time() - ts > _LLM_CACHE_TTL:
        del _llm_cache[key]
        return None
    return p_llm


def _set_cached_llm(key: str, p_llm: float) -> None:
    _llm_cache[key] = (p_llm, _time.time())


def _format_temp_range(lower_bound: Optional[float], upper_bound: Optional[float]) -> str:
    if lower_bound is None and upper_bound is None:
        return "any"
    if lower_bound is None:
        return f"< {upper_bound:.1f}°C"
    if upper_bound is None:
        return f">= {lower_bound:.1f}°C"
    return f"{lower_bound:.1f} to {upper_bound:.1f}°C"



def _get_skills() -> dict:
    global _skills_cache, _skills_loaded_at
    now = _time.time()
    if now - _skills_loaded_at > _SKILLS_TTL or not _skills_cache:
        try:
            from services.skills_system import load_skills

            _skills_cache = load_skills()
            _skills_loaded_at = now
            version = _skills_cache.get("version", 0)
            if version > 0:
                n_biases = len(_skills_cache["rules"].get("city_temp_bias_c", {}))
                logger.debug(f"Skills loaded v{version}: {n_biases} city biases active")
        except Exception as exc:
            logger.debug(f"Skills load skipped: {exc}")
            _skills_cache = {}
    return _skills_cache


def _has_calibration_biases(skills: dict) -> bool:
    """True when city_temp_bias_c was populated from METAR calibration data (not LLM only).

    update_city_biases_from_calibration() sets bias_updated_at after each data-driven
    update. If this key exists, biases are derived from actual temperature observations
    and are trustworthy regardless of trading win-rate.
    """
    return bool(skills.get("bias_updated_at"))


def _skills_can_apply_city_bias(skills: dict) -> bool:
    """Gate for LLM-learned biases (requires good trading track record)."""
    perf = skills.get("performance") or {}
    total = int(perf.get("total_trades") or 0)
    win_rate = float(perf.get("win_rate") or 0.0)
    total_pnl = float(perf.get("total_pnl") or 0.0)
    return total >= _MIN_TRADES_FOR_CITY_BIAS and win_rate >= _MIN_WINRATE_FOR_CITY_BIAS and total_pnl > 0


async def _backfill_station_code(market_id: str, icao: str) -> None:
    try:
        from db.database import get_pool
        from services.rules_parser import ICAO_TIMEZONE

        pool = await get_pool()
        tz = ICAO_TIMEZONE.get(icao, "")
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE markets
                SET station_code = $2,
                    timezone = CASE WHEN timezone = '' OR timezone IS NULL THEN $3 ELSE timezone END
                WHERE market_id = $1
                  AND (station_code IS NULL OR station_code = '')
                """,
                market_id,
                icao,
                tz,
            )
    except Exception as exc:
        logger.debug(f"_backfill_station_code error: {exc}")


def _safe_float(value, default: Optional[float] = None) -> Optional[float]:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp_probability(value: float, floor: float = 0.005, ceil: float = 0.995) -> float:
    return max(floor, min(ceil, value))


def _blend_weather_with_market(
    p_market: float,
    p_weather: float,
    confidence: str,
    liquidity: float,
) -> float:
    """Use the traded market as the prior for the final probability.

    Exact-temperature bins are especially sensitive to a misspecified forecast
    variance.  A weather-only estimate previously produced apparent 25-35 point
    edges even while its rolling Brier score was materially worse than the
    market.  Logit blending keeps useful forecast information while requiring a
    much stronger disagreement before real trading can pass the recovery gate.
    """
    return combine_market_weather_probabilities(
        _clamp_probability(p_market),
        _clamp_probability(p_weather),
        confidence=confidence,
        liquidity=max(0.0, float(liquidity or 0.0)),
    )


def _taker_net_edge(gross_edge: float, market_spread: float) -> float:
    """Return executable edge for the FAK order used by real trading."""
    return float(gross_edge) - TAKER_FEE - max(0.0, float(market_spread)) * 0.50


async def analyze_weather_market(market: dict) -> Optional[dict]:
    if not bool(market.get("is_active", True)):
        return None
    if not bool(market.get("is_tradeable", False)):
        return None

    # Skip markets that are already closed or closing within 30 minutes
    end_date = market.get("end_date")
    if end_date is not None:
        now_utc = datetime.now(timezone.utc)
        if isinstance(end_date, str):
            try:
                end_date = datetime.fromisoformat(end_date.replace("Z", "+00:00"))
            except ValueError:
                end_date = None
        if end_date is not None:
            # Make timezone-aware if naive (asyncpg may return naive datetimes)
            if hasattr(end_date, "tzinfo") and end_date.tzinfo is None:
                end_date = end_date.replace(tzinfo=timezone.utc)
            try:
                minutes_left = (end_date - now_utc).total_seconds() / 60
                if minutes_left < 30:
                    logger.debug(f"Skipping market (closes in {minutes_left:.0f}min): {market.get('title', '')[:60]}")
                    return None
            except TypeError:
                pass  # skip comparison if types still incompatible

    parse_confidence = str(market.get("parse_confidence") or "").strip().lower()
    if parse_confidence not in {"high", "medium"}:
        return None

    title = market.get("title", "")
    city, target_date = extract_city_date(title)
    if not city or not target_date:
        return None

    # Static config blacklist: block trading but continue analysis for calibration.
    # Skipping analysis entirely starves the calibration table and freezes city biases.
    trade_blocked_reason = None
    if city.lower() in CITY_BLACKLIST:
        trade_blocked_reason = "city_blacklisted"
        logger.debug(f"City blacklisted (analysis continues for calibration): {city}")

    temp_range = extract_temp_range(title)
    if temp_range is None:
        return None
    lower_bound, upper_bound = temp_range

    market_type = detect_market_type(title)
    # Focus only on max_temp for calibration — the most predictable market type.
    # min_temp and range_temp have additional variance sources (night lows, ranges)
    # that we don't have sufficient calibration data for yet.
    if market_type != "max_temp":
        return None

    liquidity = float(market.get("liquidity") or 0)
    volume_24h = float(market.get("volume_24h") or 0)
    if liquidity < MIN_LIQUIDITY:
        return None
    if MIN_VOLUME_24H > 0 and volume_24h < MIN_VOLUME_24H:
        return None

    best_bid = _safe_float(market.get("best_bid"))
    best_ask = _safe_float(market.get("best_ask"))
    quoted_spread = _safe_float(market.get("spread"), 0.0) or 0.0
    p_market_raw = _safe_float(market.get("last_price_yes"), 0.1) or 0.1
    if best_bid is not None and best_ask is not None and 0 <= best_bid <= 1 and 0 <= best_ask <= 1 and best_ask >= best_bid:
        p_market_raw = (best_bid + best_ask) / 2.0
        quoted_spread = max(quoted_spread, best_ask - best_bid)

    market_spread = max(0.0, quoted_spread)
    if market_spread > MAX_MARKET_SPREAD:
        return None

    if best_bid is None or best_ask is None:
        execution_quality = "last_trade_only"
    elif market_spread > MAX_MARKET_SPREAD * 0.65:
        execution_quality = "wide"
    elif liquidity < max(MIN_LIQUIDITY * 2.0, 1000.0):
        execution_quality = "thin"
    else:
        execution_quality = "good"

    p_market = _clamp_probability(p_market_raw)

    from services.rules_parser import extract_resolution_station
    station = extract_resolution_station(market.get("resolution_url") or "")
    if not station:
        logger.warning(f"Market {market.get('market_id')} skipped: resolution_station_unverified")
        return None
    forecast = await fetch_combined_forecast(city, target_date, station_code=station)
    if not forecast:
        return None

    now_utc = datetime.now(timezone.utc)
    from zoneinfo import ZoneInfo
    local_now = now_utc.astimezone(ZoneInfo(forecast["timezone"]))
    days_ahead = max(0, (target_date.date() - local_now.date()).days)
    tz_offset = forecast.get("tz_offset", 0)
    local_hour = local_now.hour

    n_models = int(forecast.get("n_models", 1) or 1)
    model_spread_c = float(forecast.get("model_spread_c", 0) or 0)
    source_spread_c = float(forecast.get("source_spread_c", 0) or 0)
    ensemble_mode = "full" if n_models >= FULL_ENSEMBLE_MIN_MODELS else "degraded"

    if n_models < MIN_WEATHER_SOURCES:
        return None
    if model_spread_c > MAX_MODEL_SPREAD_C or source_spread_c > MAX_SOURCE_SPREAD_C:
        return None

    if model_spread_c <= MAX_MODEL_SPREAD_C * 0.5 and source_spread_c <= MAX_SOURCE_SPREAD_C * 0.5:
        consensus_quality = "good"
    else:
        consensus_quality = "acceptable"

    icao = forecast.get("icao")
    if icao != station or not forecast.get("station_verified"):
        return None

    metar = None
    metar_adjustment = 0.0
    uncertainty_reduction = 0.0
    if icao and days_ahead <= 1:
        metar = await fetch_metar(icao)

    forecast_temp = forecast["temp_max_c"] if market_type in ("max_temp", "range_temp") else forecast["temp_min_c"]

    # Dynamic sigma floor by forecast horizon (best practice from WeatherBot.finance)
    # Ensemble APIs underestimate uncertainty for multi-day forecasts — enforce minimum.
    # σ floor: day+0=1.2°C, day+1=2.0°C, day+2=2.8°C, day+3+=3.5°C
    sigma_floor = _SIGMA_FLOOR_BY_DAYS.get(days_ahead, 3.5)
    uncertainty = max(float(forecast.get("uncertainty_c", sigma_floor) or sigma_floor), sigma_floor)

    if metar and metar.get("temp_c") is not None and days_ahead == 0:
        metar_temp = float(metar["temp_c"])
        if market_type in ("max_temp", "range_temp"):
            if local_hour >= 14:
                if metar_temp > forecast_temp:
                    metar_adjustment = (metar_temp - forecast_temp) * 0.7
                uncertainty_reduction = 0.5 + (local_hour - 14) * 0.1
            elif local_hour >= 10:
                metar_adjustment = (metar_temp - forecast_temp) * 0.2
                uncertainty_reduction = 0.2
            if local_hour >= 22:
                return None
        else:
            if local_hour <= 9:
                if metar_temp < forecast_temp:
                    metar_adjustment = (metar_temp - forecast_temp) * 0.6
                uncertainty_reduction = 0.4
            elif local_hour <= 12:
                if metar_temp < forecast_temp:
                    metar_adjustment = (metar_temp - forecast_temp) * 0.25
                uncertainty_reduction = 0.15

    adjusted_temp = forecast_temp + metar_adjustment
    adjusted_uncertainty = max(0.5, uncertainty - uncertainty_reduction)

    skills = _get_skills()
    skill_rules = skills.get("rules", {}) if skills.get("version", 0) > 0 else {}

    min_models = max(MIN_WEATHER_SOURCES, int(skill_rules.get("min_n_models", 1) or 1))
    if n_models < min_models:
        return None

    max_days = int(skill_rules.get("max_days_ahead", MAX_DAYS_AHEAD) or MAX_DAYS_AHEAD)
    if max_days > 0 and days_ahead > max_days:
        return None

    unc_max = float(skill_rules.get("uncertainty_max_c", 0.0) or 0.0)
    if unc_max > 0 and adjusted_uncertainty > unc_max:
        return None

    # Paused cities: block trading but continue analysis for calibration.
    paused_cities = [c.lower() for c in skill_rules.get("paused_cities", []) if c]
    if not trade_blocked_reason and city.lower() in paused_cities:
        trade_blocked_reason = "city_paused"
        logger.debug(f"City paused (analysis continues for calibration): {city}")

    city_bias = 0.0
    # Apply data-driven biases (from METAR vs forecast comparison) immediately —
    # they don't require a good trading track record since they come from
    # objective temperature observations, not from P&L history.
    # LLM-only biases (no bias_updated_at) still require _skills_can_apply_city_bias.
    if (skills.get("bias_data_version") == "station-v2"
            and skill_rules.get("city_bias_station_codes", {}).get(city.lower()) == station
            and (_has_calibration_biases(skills) or _skills_can_apply_city_bias(skills))):
        city_bias = float(skill_rules.get("city_temp_bias_c", {}).get(city.lower(), 0.0) or 0.0)
        city_bias = max(-_MAX_ABS_CITY_BIAS_C, min(_MAX_ABS_CITY_BIAS_C, city_bias))
    if city_bias != 0.0:
        adjusted_temp += city_bias
        logger.debug(f"City bias {city}: {city_bias:+.1f}°C applied (calibration_based={_has_calibration_biases(skills)})")

    p_model = calc_temp_probability(
        adjusted_temp,
        adjusted_uncertainty,
        lower_bound,
        upper_bound,
        market_type,
    )

    # Base forecast divergence correction.
    # When our ensemble forecast (adjusted_temp) differs significantly from the
    # raw base forecast (forecast_temp), the base is often more accurate — especially
    # in summer / for specific regional models. If the base forecast puts the temperature
    # closer to or inside the range while our model says it will miss, we apply a
    # conservative blend to avoid over-confident NO bets.
    if lower_bound is not None and upper_bound is not None:
        base_model_gap = abs(forecast_temp - adjusted_temp)
        p_base = calc_temp_probability(
            forecast_temp,
            adjusted_uncertainty,
            lower_bound,
            upper_bound,
            market_type,
        )
        # Blend when base is significantly closer to range than our model predicts.
        # Condition: gap >= 2°C AND base gives >= 1.5x higher range probability.
        if base_model_gap >= 2.0 and p_base >= p_model * 1.5:
            BASE_BLEND = 0.40
            p_model_pre = p_model
            p_model = (1.0 - BASE_BLEND) * p_model + BASE_BLEND * p_base
            logger.debug(
                f'Base-blend applied: {city} gap={base_model_gap:.1f}°C '
                f'p_base={p_base:.3f} p_model {p_model_pre:.3f}->{p_model:.3f}'
            )

    edge_mult = float(skill_rules.get("min_edge_multiplier", {}).get(market_type, 1.0) or 1.0)
    effective_threshold = EDGE_THRESHOLD * edge_mult

    # YES-side penalty: historical data shows YES positions underperform NO.
    # yes_edge_multiplier applies an additional threshold multiplier for BUY_YES signals.
    # Computed lazily after we know which side has the edge.
    _yes_edge_mult = float(skill_rules.get("yes_edge_multiplier", 1.0) or 1.0)

    confidence = (
        "high"
        if days_ahead == 0 and local_hour >= 14 and consensus_quality == "good" and execution_quality == "good"
        else "high"
        if days_ahead <= 1 and consensus_quality == "good"
        else "medium"
        if days_ahead <= 2
        else "low"
    )

    p_llm = None
    p_weather = p_model
    preliminary_edge = abs(p_model - p_market)
    if preliminary_edge >= max(0.10, effective_threshold):
        _cache_key = _llm_cache_key(city, target_date, market_type, lower_bound or 0, upper_bound or 0)
        p_llm = _get_cached_llm(_cache_key)
        if p_llm is not None:
            logger.debug(f"LLM cache hit: {city} {market_type} p_llm={p_llm:.3f}")
        else:
            try:
                from analysis.llm_analyst import get_llm_weather_probability, combine_probabilities

                p_llm = await get_llm_weather_probability(
                    city=city,
                    target_date=target_date,
                    forecast_temp_c=round(adjusted_temp, 1),
                    uncertainty_c=round(adjusted_uncertainty, 1),
                    lower_bound=lower_bound,
                    upper_bound=upper_bound,
                    market_type=market_type,
                    p_market=p_market,
                    p_model=p_model,
                )
                if p_llm is not None:
                    _set_cached_llm(_cache_key, p_llm)
                    logger.debug(f"LLM ensemble (new): p_model={p_model:.3f} p_llm={p_llm:.3f}")
            except Exception as exc:
                logger.debug(f"LLM ensemble skipped: {exc}")
        if p_llm is not None:
            from analysis.llm_analyst import combine_probabilities
            p_weather = combine_probabilities(p_model, p_llm)

    # The market price is an information-bearing prior, not merely a number to
    # subtract from a standalone model.  This is deliberately applied after the
    # optional weather/LLM blend so correlated weather estimates are not counted
    # as independent evidence against the market.
    p_final = _blend_weather_with_market(
        p_market=p_market,
        p_weather=p_weather,
        confidence=confidence,
        liquidity=liquidity,
    )

    edge_yes = p_final - p_market
    edge_no = p_market - p_final

    if edge_yes >= edge_no:
        gross_edge = edge_yes
        side = "YES"
        price = p_market
        p_win = p_final
    else:
        gross_edge = edge_no
        side = "NO"
        price = 1.0 - p_market
        p_win = 1.0 - p_final

    # Raise the bar for YES signals: historically all wins are NO positions.
    # yes_edge_multiplier=2.0 means YES needs twice the normal threshold.
    if side == "YES" and _yes_edge_mult > 1.0:
        effective_threshold = max(effective_threshold, EDGE_THRESHOLD * _yes_edge_mult)
        logger.debug(f"YES edge threshold raised: ×{_yes_edge_mult:.1f} → {effective_threshold:.3f}")

    net_edge_taker = _taker_net_edge(gross_edge, market_spread)

    hold_reason = None
    if net_edge_taker >= effective_threshold and gross_edge > 0:
        advice = f"BUY_{side}"
        order_type = "TAKER"
        net_edge = net_edge_taker
    else:
        advice = "HOLD"
        order_type = "NONE"
        net_edge = gross_edge
        hold_reason = f"edge_low ({gross_edge:+.3f} < {effective_threshold:.3f})"

    skills_yes_min = float(skill_rules.get("avoid_yes_below_price", 0.03) or 0.03)
    yes_min_price = max(0.03, skills_yes_min)
    if advice == "BUY_YES" and p_market < yes_min_price:
        advice = "HOLD"
        order_type = "NONE"
        hold_reason = f"yes_price_too_low ({p_market:.3f} < {yes_min_price:.3f})"

    # Trade block override: blacklisted/paused cities never trade, but we ran the
    # full analysis so calibration data is still collected.
    if trade_blocked_reason:
        advice = "HOLD"
        order_type = "NONE"
        hold_reason = trade_blocked_reason

    position_usd = 0.0
    if advice != "HOLD":
        position_usd = calculate_kelly_bet(p_win, price, PAPER_BANKROLL)

    return {
        "city": city,
        "target_date": str(target_date.date()),
        "days_ahead": days_ahead,
        "local_hour": local_hour,
        "market_type": market_type,
        "forecast_temp_c": round(adjusted_temp, 1),
        "base_forecast_c": round(forecast_temp, 1),
        "city_bias_c": round(city_bias, 2),
        "metar_adjustment_c": round(metar_adjustment, 2),
        "uncertainty_c": round(adjusted_uncertainty, 1),
        "sigma_floor_c": round(sigma_floor, 1),
        "model_spread_c": round(model_spread_c, 2),
        "source_spread_c": round(source_spread_c, 2),
        "temp_range": _format_temp_range(lower_bound, upper_bound),
        "lower_bound": lower_bound,
        "upper_bound": upper_bound,
        "p_model": round(p_model, 4),
        "p_weather": round(p_weather, 4),
        "p_market": round(p_market, 4),
        "p_llm": round(p_llm, 4) if p_llm is not None else None,
        "p_final": round(p_final, 4),
        "gross_edge": round(gross_edge, 4),
        "net_edge": round(net_edge, 4),
        "side": side,
        "advice": advice,
        "order_type": order_type,
        "position_usd": round(position_usd, 2),
        "confidence": confidence,
        "consensus_quality": consensus_quality,
        "ensemble_mode": ensemble_mode,
        "execution_quality": execution_quality,
        "parse_confidence": parse_confidence,
        "sources": forecast.get("sources", []),
        "per_source": forecast.get("per_source", {}),
        "n_models": n_models,
        "liquidity": round(liquidity, 2),
        "volume_24h": round(volume_24h, 2),
        "market_spread": round(market_spread, 4),
        "best_bid": round(best_bid, 4) if best_bid is not None else None,
        "best_ask": round(best_ask, 4) if best_ask is not None else None,
        "metar_temp_c": float(metar["temp_c"]) if metar and metar.get("temp_c") is not None else None,
        "metar_icao": icao,
        "weather_station_verified": True,
        "taker_fee": TAKER_FEE,
        "maker_rebate": MAKER_REBATE,
        "hold_reason": hold_reason,
    }


async def scan_weather_markets(markets: List[dict]) -> List[dict]:
    signals = []
    analyzed = 0

    for market in markets:
        try:
            result = await analyze_weather_market(market)
            if result is None:
                continue
            analyzed += 1

            signals.append({"market": market, "analysis": result})
            if result["advice"] in ("BUY_YES", "BUY_NO"):
                logger.info(
                    f"Signal: {result['advice']} ({result['order_type']}) | "
                    f"{result['ensemble_mode']}/{result['execution_quality']} | "
                    f"{market['title'][:50]} | "
                    f"Gross edge: {result['gross_edge']:+.3f} | "
                    f"Net: {result['net_edge']:+.3f} | "
                    f"spread={result['market_spread']:.3f} | "
                    f"{result['city']} {result['forecast_temp_c']}°C"
                )

        except Exception as exc:
            logger.error(f"Error analyzing weather market {market.get('market_id')}: {exc}")

    buy_count = sum(1 for s in signals if s["analysis"]["advice"] in ("BUY_YES", "BUY_NO"))
    logger.info(f"Weather scan: {analyzed} analyzed, {buy_count} BUY / {len(signals) - buy_count} HOLD")
    return signals


def format_weather_analysis(market: dict, result: dict) -> str:
    advice_emoji = {
        "BUY_YES": "??",
        "BUY_NO": "??",
        "HOLD": "?",
    }.get(result["advice"], "?")

    order_label = {
        "MAKER": "?? ???????? (rebate)",
        "TAKER": "? ???????? (fee)",
        "NONE": "?",
    }.get(result["order_type"], "?")

    gross_pct = result["gross_edge"] * 100
    net_pct = result["net_edge"] * 100
    sign = "+" if gross_pct > 0 else ""

    sources_str = ", ".join(result.get("sources", ["open-meteo"]))
    models_str = f"{result.get('n_models', 1)} ??????? ({sources_str})"

    lines = [
        f"{advice_emoji} <b>{result['advice']}</b> ? ???????? ??????\n",
        f"?? <b>{market.get('title', 'Unknown')[:80]}</b>",
        "",
        "?? <b>???????:</b>",
        f"  ?????: {result['city'].title()}",
        f"  ????: {result['target_date']} (????? {result['days_ahead']} ??.)",
        f"  ???: {result['market_type']}",
        f"  ???????: <b>{result['forecast_temp_c']}?C</b>",
        f"  ???????????: ?{result['uncertainty_c']}?C",
        f"  ??????? ???????: ?{result['model_spread_c']}?C",
        f"  ??????? ??????????: ?{result['source_spread_c']}?C",
        f"  ?????????: {models_str}",
        f"  Ensemble: {result['ensemble_mode']} | Consensus: {result['consensus_quality']}",
    ]

    if result.get("metar_temp_c") is not None:
        lines.append(
            f"  METAR ({result['metar_icao']}): {result['metar_temp_c']}?C "
            f"(????????: {result['metar_adjustment_c']:+.1f}?C)"
        )

    lines += [
        "",
        f"  ???????? ?????: {result['temp_range']}",
        "",
        "?? <b>???????????:</b>",
        f"  ????? YES: {result['p_market']:.1%}",
        f"  ?????? YES: {result['p_model']:.1%}",
        f"  ???? YES: {result['p_final']:.1%}",
        f"  Gross edge: {sign}{gross_pct:.1f}%",
        f"  <b>Net edge: {sign}{net_pct:.1f}%</b> ({order_label})",
        "",
        "?? <b>??????????:</b>",
        f"  Quality: {result['execution_quality']} | spread {result['market_spread']:.3f}",
        f"  Liquidity: ${float(result.get('liquidity') or 0):,.0f} | Vol24h: ${float(result.get('volume_24h') or 0):,.0f}",
        "",
        "?? <b>????????????:</b>",
        f"  ????????: <b>{result['advice']}</b>",
        f"  ???????: {result['side']} @ {result['p_market']:.3f}",
        f"  Kelly ??????: ${result['position_usd']:.2f}",
        f"  ???????????: {result['confidence']} | Rules: {result['parse_confidence']}",
        f"  ?????: {order_label}",
    ]

    end_date = market.get("end_date")
    if end_date:
        lines.append(f"  ????????: {str(end_date)[:10]}")

    return "\n".join(lines)
