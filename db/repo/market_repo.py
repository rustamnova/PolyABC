import json
from typing import Optional, List
from db.database import get_pool


async def upsert_market(data: dict):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO markets (
                market_id, event_id, slug, title, description, category,
                outcomes, outcome_prices, clob_token_ids,
                liquidity, volume, volume_24h,
                last_price_yes, last_price_no, best_bid, best_ask, spread,
                end_date, is_active,
                station_code, station_name, resolution_source, resolution_url,
                timezone, market_type, parse_confidence, is_tradeable, raw_rules,
                fetched_at, updated_at
            ) VALUES (
                $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,
                $20,$21,$22,$23,$24,$25,$26,$27,$28,
                NOW(),NOW()
            )
            ON CONFLICT (market_id) DO UPDATE SET
                outcome_prices = EXCLUDED.outcome_prices,
                liquidity = EXCLUDED.liquidity,
                volume = EXCLUDED.volume,
                volume_24h = EXCLUDED.volume_24h,
                last_price_yes = EXCLUDED.last_price_yes,
                last_price_no = EXCLUDED.last_price_no,
                best_bid = EXCLUDED.best_bid,
                best_ask = EXCLUDED.best_ask,
                spread = EXCLUDED.spread,
                is_active = EXCLUDED.is_active,
                station_code = COALESCE(EXCLUDED.station_code, markets.station_code),
                station_name = COALESCE(EXCLUDED.station_name, markets.station_name),
                resolution_source = COALESCE(EXCLUDED.resolution_source, markets.resolution_source),
                resolution_url = COALESCE(EXCLUDED.resolution_url, markets.resolution_url),
                timezone = COALESCE(EXCLUDED.timezone, markets.timezone),
                market_type = COALESCE(EXCLUDED.market_type, markets.market_type),
                parse_confidence = COALESCE(EXCLUDED.parse_confidence, markets.parse_confidence),
                is_tradeable = EXCLUDED.is_tradeable,
                raw_rules = COALESCE(EXCLUDED.raw_rules, markets.raw_rules),
                fetched_at = NOW(),
                updated_at = NOW()
        """,
        data["market_id"], data.get("event_id"), data.get("slug"),
        data["title"], data.get("description"), data.get("category"),
        json.dumps(data.get("outcomes", [])),
        json.dumps(data.get("outcome_prices", [])),
        json.dumps(data.get("clob_token_ids", [])),
        data.get("liquidity", 0), data.get("volume", 0), data.get("volume_24h", 0),
        data.get("last_price_yes"), data.get("last_price_no"),
        data.get("best_bid"), data.get("best_ask"), data.get("spread"),
        data.get("end_date"), data.get("is_active", True),
        data.get("station_code"), data.get("station_name", ""),
        data.get("resolution_source", ""), data.get("resolution_url", ""),
        data.get("timezone", ""), data.get("market_type", ""),
        data.get("parse_confidence", "low"), data.get("is_tradeable", False),
        data.get("raw_rules", "")
        )


async def get_market(market_id: str) -> Optional[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM markets WHERE market_id=$1", market_id)
        return dict(row) if row else None


async def get_active_markets(limit: int = 100, min_liquidity: float = 0) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM markets WHERE is_active=TRUE AND liquidity >= $1
            ORDER BY liquidity DESC LIMIT $2
        """, min_liquidity, limit)
        return [dict(r) for r in rows]


async def get_tradeable_markets(limit: int = 50, min_liquidity: float = 500) -> List[dict]:
    """Get markets that passed rules parser (high/medium confidence, tradeable)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM markets
            WHERE is_active=TRUE
              AND is_tradeable=TRUE
              AND liquidity >= $1
              AND parse_confidence IN ('high', 'medium')
            ORDER BY liquidity DESC LIMIT $2
        """, min_liquidity, limit)
        return [dict(r) for r in rows]


async def search_markets(query: str, limit: int = 10) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT * FROM markets
            WHERE is_active=TRUE AND title ILIKE $1
            ORDER BY liquidity DESC LIMIT $2
        """, f"%{query}%", limit)
        return [dict(r) for r in rows]
