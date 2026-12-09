from typing import List, Optional
from db.database import get_pool
from config import PAPER_BANKROLL


async def get_or_create_portfolio(user_id: int, strategy_id: int = 1) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2",
            user_id, strategy_id
        )
        if not row:
            row = await conn.fetchrow("""
                INSERT INTO portfolio (user_id, strategy_id, bankroll)
                VALUES ($1, $2, $3) RETURNING *
            """, user_id, strategy_id, PAPER_BANKROLL)
        return dict(row)


async def update_portfolio(user_id: int, strategy_id: int = 1, **kwargs):
    pool = await get_pool()
    async with pool.acquire() as conn:
        sets = ", ".join(f"{k}=${i+3}" for i, k in enumerate(kwargs.keys()))
        vals = list(kwargs.values())
        await conn.execute(
            f"UPDATE portfolio SET {sets}, updated_at=NOW() WHERE user_id=$1 AND strategy_id=$2",
            user_id, strategy_id, *vals
        )


async def open_trade(data: dict) -> int:
    pool = await get_pool()
    strategy_id = data.get("strategy_id", 1)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO paper_trades
              (user_id, strategy_id, market_id, analysis_id, side, size_usd, entry_price)
            VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id
        """, data["user_id"], strategy_id, data["market_id"], data.get("analysis_id"),
        data["side"], data["size_usd"], data["entry_price"])
        await conn.execute("""
            UPDATE portfolio SET invested=invested+$1, updated_at=NOW()
            WHERE user_id=$2 AND strategy_id=$3
        """, data["size_usd"], data["user_id"], strategy_id)
        return row["id"]


async def close_trade(trade_id: int, exit_price: float, pnl: float):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            UPDATE paper_trades SET exit_price=$1, pnl=$2, status='closed', closed_at=NOW()
            WHERE id=$3 RETURNING user_id, size_usd, strategy_id
        """, exit_price, pnl, trade_id)
        if row:
            win = pnl > 0
            sid = row["strategy_id"] or 1
            await conn.execute("""
                UPDATE portfolio SET
                    invested=invested-$1,
                    total_pnl=total_pnl+$2,
                    bankroll=bankroll+$2,
                    win_count=win_count+$3,
                    loss_count=loss_count+$4,
                    updated_at=NOW()
                WHERE user_id=$5 AND strategy_id=$6
            """, row["size_usd"], pnl, 1 if win else 0, 0 if win else 1,
                row["user_id"], sid)


async def get_open_trades(user_id: int, strategy_id: int = 1) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.*, m.title, m.slug, m.last_price_yes, m.last_price_no
            FROM paper_trades t JOIN markets m ON t.market_id=m.market_id
            WHERE t.user_id=$1 AND t.strategy_id=$2 AND t.status='open'
            ORDER BY t.opened_at DESC
        """, user_id, strategy_id)
        return [dict(r) for r in rows]


async def get_trade_history(user_id: int, limit: int = 20, strategy_id: int = 1) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.*, m.title, m.slug FROM paper_trades t
            JOIN markets m ON t.market_id=m.market_id
            WHERE t.user_id=$1 AND t.strategy_id=$2
            ORDER BY COALESCE(t.closed_at, t.opened_at) DESC LIMIT $3
        """, user_id, strategy_id, limit)
        return [dict(r) for r in rows]
