"""Resolution tracker for weather markets.

Official final outcomes settle simulated ledgers; METAR is observation-only.
Existing entry points are retained for scheduler compatibility.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import aiohttp
from loguru import logger

from db.database import get_pool
from data.weather_api import CITY_DATA, extract_city_date
from services.calibration_tracker import (
    determine_binary_outcome,
    get_calibration_report,
    record_forecast_calibration,
    settle_calibration_trades,
    settle_user_paper_trades,
)
from services.rules_parser import ICAO_TIMEZONE

METAR_HISTORY_URL = "https://aviationweather.gov/api/data/metar"
TIMEOUT = aiohttp.ClientTimeout(total=15)
METAR_FINALIZATION_DELAY_HOURS = 3


def _safe_zoneinfo(tz_name: Optional[str]):
    if not tz_name:
        return timezone.utc
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return timezone.utc


def _derive_market_context(title: str, station_code: Optional[str], tz_name: Optional[str], end_date) -> tuple[Optional[str], str, Optional[datetime]]:
    city, title_date = extract_city_date(title or "")
    derived_station = station_code
    if not derived_station and city:
        city_info = CITY_DATA.get(city.lower())
        if city_info:
            derived_station = city_info[2]
    derived_tz = tz_name or ""
    if not derived_tz and derived_station:
        derived_tz = ICAO_TIMEZONE.get(derived_station, "")

    target_dt = None
    if title_date:
        target_dt = title_date
    elif isinstance(end_date, datetime):
        target_dt = end_date
    elif end_date:
        try:
            target_dt = datetime.fromisoformat(str(end_date).replace("Z", "+00:00"))
        except Exception:
            target_dt = None

    return derived_station, derived_tz, target_dt


def is_local_weather_day_complete(
    target_dt: datetime,
    tz_name: Optional[str],
    now_utc: Optional[datetime] = None,
) -> bool:
    """True only after the target local day and a short publication delay."""
    zone = _safe_zoneinfo(tz_name)
    target = target_dt
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    target_day = target.date()
    ready_local = datetime.combine(
        target_day + timedelta(days=1),
        datetime.min.time(),
        tzinfo=zone,
    ) + timedelta(hours=METAR_FINALIZATION_DELAY_HOURS)
    return now.astimezone(zone) >= ready_local


async def _backfill_market_context(market_id: str, station_code: Optional[str], tz_name: Optional[str]) -> None:
    if not station_code and not tz_name:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE markets
            SET station_code = COALESCE(station_code, $2),
                timezone = CASE
                    WHEN (timezone IS NULL OR timezone = '') THEN $3
                    ELSE timezone
                END,
                updated_at = NOW()
            WHERE market_id = $1
            """,
            market_id,
            station_code,
            tz_name or "",
        )


async def fetch_daily_extreme_metar(icao: str, target_date: datetime, tz_name: Optional[str] = None, extreme: str = "max") -> Optional[float]:
    params = {
        "ids": icao,
        "format": "json",
        "hours": "48",
    }
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as sess:
            async with sess.get(METAR_HISTORY_URL, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        if not isinstance(data, list):
            return None

        zone = _safe_zoneinfo(tz_name)
        if hasattr(target_date, "date"):
            target_dt = target_date
        else:
            target_dt = datetime(target_date.year, target_date.month, target_date.day, tzinfo=timezone.utc)
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        target_day = target_dt.date()

        temps_filtered = []
        for item in data:
            if item.get("temp") is None:
                continue
            obs_str = item.get("obsTime") or item.get("reportTime") or item.get("valid_time_utc")
            if obs_str:
                try:
                    if isinstance(obs_str, (int, float)):
                        obs_dt = datetime.fromtimestamp(obs_str, tz=timezone.utc)
                    else:
                        obs_dt = datetime.fromisoformat(str(obs_str).replace("Z", "+00:00"))
                    if obs_dt.astimezone(zone).date() == target_day:
                        temps_filtered.append(float(item["temp"]))
                    continue
                except (ValueError, TypeError):
                    pass

        if not temps_filtered:
            temps_filtered = [float(item["temp"]) for item in data if item.get("temp") is not None]
        if not temps_filtered:
            return None

        return min(temps_filtered) if extreme == "min" else max(temps_filtered)
    except Exception as exc:
        logger.debug(f"METAR history error for {icao}: {exc}")
        return None


async def get_markets_for_reconciliation() -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT
                m.market_id,
                m.title,
                m.station_code,
                m.timezone,
                m.end_date,
                m.market_type,
                m.resolution_source,
                r.actual_temp_c,
                r.actual_outcome,
                r.source AS resolution_record_source
            FROM markets m
            LEFT JOIN resolutions r ON r.market_id = m.market_id
            LEFT JOIN calibration_trades ct
                ON ct.market_id = m.market_id AND ct.status = 'open'
            LEFT JOIN paper_trades pt
                ON pt.market_id = m.market_id AND pt.status = 'open'
            LEFT JOIN near_miss_shadow_trades nm
                ON nm.market_id = m.market_id AND nm.status = 'open'
            WHERE m.end_date IS NOT NULL
              AND m.end_date < NOW()
              AND m.end_date > NOW() - INTERVAL '10 days'
              AND (ct.id IS NOT NULL OR pt.id IS NOT NULL OR nm.id IS NOT NULL)
            ORDER BY m.end_date DESC
            LIMIT 100
            """
        )
        return [dict(row) for row in rows]


async def record_resolution(
    market_id: str,
    actual_temp_c: Optional[float],
    actual_outcome: Optional[str],
    source: str = "metar_proxy",
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO resolutions (market_id, actual_temp_c, actual_outcome, source, resolved_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (market_id) DO UPDATE
            SET actual_temp_c=$2, actual_outcome=$3, source=$4, resolved_at=NOW()
            """,
            market_id,
            actual_temp_c,
            actual_outcome,
            source,
        )


async def settle_expired_by_price() -> dict:
    """Compatibility entry point: quotes no longer settle any ledger."""
    # The scheduler runs run_reconciliation immediately afterwards.
    return {"price_settled": 0}


async def run_reconciliation() -> dict:
    """Settle and correct simulated ledgers only from official final outcomes."""
    from services.official_paper_reconciler import reconcile_official_paper
    result = await reconcile_official_paper()
    return {**result, "resolved": result["final"], "errors": result["unavailable"],
            "settled_trades": result["calibration"] + result["paper"] + result["shadow"]}


async def get_analytics(days: int = 7) -> dict:
    calibration = await get_calibration_report(days=days)

    pool = await get_pool()
    async with pool.acquire() as conn:
        total_signals = await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM signals
            WHERE created_at > NOW() - $1::INTERVAL
              AND advice IN ('BUY_YES', 'BUY_NO')
            """,
            timedelta(days=days),
        )
        avg_edge = await conn.fetchval(
            """
            SELECT AVG(ABS(edge))
            FROM signals
            WHERE created_at > NOW() - $1::INTERVAL
              AND advice IN ('BUY_YES', 'BUY_NO')
            """,
            timedelta(days=days),
        )
        resolved_count = await conn.fetchval(
            """
            SELECT COUNT(*)
            FROM resolutions
            WHERE resolved_at > NOW() - $1::INTERVAL
              AND source IN ('polymarket_gamma','polymarket_closed_position')
              AND actual_outcome IN ('YES','NO')
            """,
            timedelta(days=days),
        )
        manual_paper_stats = await conn.fetchrow(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(pnl) AS total_pnl,
                AVG(pnl) AS avg_pnl
            FROM paper_trades
            WHERE opened_at > NOW() - $1::INTERVAL
              AND status = 'closed'
            """,
            timedelta(days=days),
        )
        signal_regimes = await conn.fetch(
            """
            SELECT
                COALESCE(ensemble_mode, 'unknown') AS ensemble_mode,
                COUNT(*) AS count,
                AVG(n_models) AS avg_models,
                AVG(source_spread_c) AS avg_source_spread_c,
                AVG(market_spread) AS avg_market_spread,
                AVG(ABS(edge)) AS avg_abs_edge
            FROM signals
            WHERE created_at > NOW() - $1::INTERVAL
              AND advice IN ('BUY_YES', 'BUY_NO')
            GROUP BY 1
            ORDER BY count DESC
            """,
            timedelta(days=days),
        )
        execution_regimes = await conn.fetch(
            """
            SELECT
                COALESCE(execution_quality, 'unknown') AS execution_quality,
                COUNT(*) AS count,
                AVG(market_spread) AS avg_market_spread,
                AVG(liquidity_at_signal) AS avg_liquidity,
                AVG(ABS(edge)) AS avg_abs_edge
            FROM signals
            WHERE created_at > NOW() - $1::INTERVAL
              AND advice IN ('BUY_YES', 'BUY_NO')
            GROUP BY 1
            ORDER BY count DESC
            """,
            timedelta(days=days),
        )
        calibration_regimes = await conn.fetch(
            """
            SELECT
                COALESCE(s.ensemble_mode, 'unknown') AS ensemble_mode,
                COALESCE(s.execution_quality, 'unknown') AS execution_quality,
                COUNT(*) AS closed_count,
                SUM(CASE WHEN ct.pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(ct.pnl) AS total_pnl
            FROM calibration_trades ct
            LEFT JOIN signals s ON s.id = ct.signal_id
            WHERE ct.opened_at > NOW() - $1::INTERVAL
              AND ct.status = 'closed'
              AND ct.actual_outcome IN ('YES', 'NO')
            GROUP BY 1, 2
            ORDER BY total_pnl DESC NULLS LAST, closed_count DESC
            """,
            timedelta(days=days),
        )
        manual_paper_stats = dict(manual_paper_stats) if manual_paper_stats else {}

    manual_total = int(manual_paper_stats.get("total") or 0)
    manual_wins = int(manual_paper_stats.get("wins") or 0)
    manual_win_rate = round((manual_wins / manual_total * 100.0) if manual_total else 0.0, 1)

    return {
        "days": days,
        "total_signals": int(total_signals or 0),
        "avg_edge_pct": round(float(avg_edge or 0) * 100, 1),
        "resolved_markets": int(resolved_count or 0),
        "paper_trades": calibration["closed_trades"],
        "win_rate": calibration["win_rate"],
        "total_pnl": calibration["total_pnl"],
        "avg_pnl": round(
            calibration["total_pnl"] / calibration["closed_trades"], 2
        ) if calibration["closed_trades"] else 0.0,
        "avg_brier": calibration["avg_brier"],
        "open_calibration_trades": calibration["open_trades"],
        "calibration_roi_pct": calibration["roi_pct"],
        "manual_paper_trades": manual_total,
        "manual_win_rate": manual_win_rate,
        "manual_total_pnl": round(float(manual_paper_stats.get("total_pnl") or 0), 2),
        "signal_regimes": [
            {
                "ensemble_mode": row["ensemble_mode"],
                "count": int(row["count"] or 0),
                "avg_models": round(float(row["avg_models"] or 0), 2),
                "avg_source_spread_c": round(float(row["avg_source_spread_c"] or 0), 2),
                "avg_market_spread": round(float(row["avg_market_spread"] or 0), 4),
                "avg_abs_edge_pct": round(float(row["avg_abs_edge"] or 0) * 100, 2),
            }
            for row in signal_regimes
        ],
        "execution_regimes": [
            {
                "execution_quality": row["execution_quality"],
                "count": int(row["count"] or 0),
                "avg_market_spread": round(float(row["avg_market_spread"] or 0), 4),
                "avg_liquidity": round(float(row["avg_liquidity"] or 0), 2),
                "avg_abs_edge_pct": round(float(row["avg_abs_edge"] or 0) * 100, 2),
            }
            for row in execution_regimes
        ],
        "calibration_regimes": [
            {
                "ensemble_mode": row["ensemble_mode"],
                "execution_quality": row["execution_quality"],
                "closed_count": int(row["closed_count"] or 0),
                "win_rate": round((float(row["wins"] or 0) / float(row["closed_count"]) * 100.0), 1)
                if row["closed_count"]
                else 0.0,
                "pnl": round(float(row["total_pnl"] or 0), 2),
            }
            for row in calibration_regimes
        ],
    }
