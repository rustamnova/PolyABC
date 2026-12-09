import json
from typing import List, Optional
from db.database import get_pool


async def save_analysis(data: dict) -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO analysis_runs (
                market_id, user_id, mode, p_market, p_model, p_final,
                edge, advice, kelly_fraction, position_usd,
                summary, pros, cons, key_facts, model_used, cost_usd, processing_ms
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
            RETURNING id
        """,
        data["market_id"], data.get("user_id"), data.get("mode", "quick"),
        data.get("p_market"), data.get("p_model"), data.get("p_final"),
        data.get("edge"), data.get("advice"), data.get("kelly_fraction"), data.get("position_usd"),
        data.get("summary"), json.dumps(data.get("pros", [])),
        json.dumps(data.get("cons", [])), json.dumps(data.get("key_facts", [])),
        data.get("model_used"), data.get("cost_usd", 0), data.get("processing_ms")
        )
        return row["id"]


async def get_analysis_history(user_id: int, limit: int = 10) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT a.*, m.title, m.category
            FROM analysis_runs a JOIN markets m ON a.market_id=m.market_id
            WHERE a.user_id=$1
            ORDER BY a.created_at DESC LIMIT $2
        """, user_id, limit)
        return [dict(r) for r in rows]
