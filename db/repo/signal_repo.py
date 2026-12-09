from datetime import date
from typing import List
from db.database import get_pool


async def save_signal(data: dict) -> int:
    import json as _json
    pool = await get_pool()
    sources = data.get("sources")
    target_date = data.get("target_date")
    if isinstance(target_date, str):
        try:
            target_date = date.fromisoformat(target_date)
        except ValueError:
            target_date = None
    if isinstance(sources, list):
        sources = _json.dumps(sources, ensure_ascii=False)
    per_source = data.get("per_source")
    if isinstance(per_source, dict):
        per_source = _json.dumps(per_source, ensure_ascii=False)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO signals (
                market_id, p_market, p_model, p_final, edge, advice, kelly_fraction, position_usd,
                city, target_date, forecast_temp_c, base_forecast_c, uncertainty_c,
                model_spread_c, source_spread_c, metar_temp_c, metar_icao, temp_range, market_type,
                n_models, sources, days_ahead, p_llm, per_source_data, market_spread, ensemble_mode,
                execution_quality, parse_confidence, liquidity_at_signal, volume_24h_at_signal,
                hold_reason, weather_station_verified
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,$32)
            RETURNING id
        """,
        data["market_id"],
        data["p_market"],
        data["p_model"],
        data.get("p_final"),
        data["edge"],
        data["advice"],
        data.get("kelly_fraction"),
        data.get("position_usd"),
        data.get("city"),
        target_date,
        data.get("forecast_temp_c"),
        data.get("base_forecast_c"),
        data.get("uncertainty_c"),
        data.get("model_spread_c"),
        data.get("source_spread_c"),
        data.get("metar_temp_c"),
        data.get("metar_icao"),
        data.get("temp_range"),
        data.get("market_type"),
        data.get("n_models"),
        sources,
        data.get("days_ahead"),
        data.get("p_llm"),
        per_source,
        data.get("market_spread"),
        data.get("ensemble_mode"),
        data.get("execution_quality"),
        data.get("parse_confidence"),
        data.get("liquidity"),
        data.get("volume_24h"),
        data.get("hold_reason"),
        bool(data.get("weather_station_verified", False)),
        )
        return row["id"]


async def get_recent_signals(limit: int = 20) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT s.*, m.title, m.category, m.slug,
                   m.last_price_yes, m.last_price_no, m.liquidity, m.end_date,
                   m.station_code, m.resolution_url
            FROM signals s JOIN markets m ON s.market_id=m.market_id
            ORDER BY s.created_at DESC LIMIT $1
        """, limit)
        return [dict(r) for r in rows]


async def get_unnotified_signals(limit: int = 50) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT s.*, m.title, m.category, m.slug,
                   m.last_price_yes, m.last_price_no, m.liquidity, m.end_date,
                   m.station_code, m.resolution_url
            FROM signals s JOIN markets m ON s.market_id=m.market_id
            WHERE s.is_notified=FALSE
            ORDER BY ABS(s.edge) DESC
            LIMIT $1
        """, limit)
        return [dict(r) for r in rows]


async def mark_notified(signal_ids: List[int]):
    if not signal_ids:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE signals SET is_notified=TRUE WHERE id=ANY($1)", signal_ids)


async def set_hold_reason(signal_id: int, reason: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE signals SET hold_reason=$1, advice='HOLD' WHERE id=$2",
            reason[:60], signal_id,
        )
