"""
Repository for real orders (Polymarket CLOB).
Tracks order lifecycle: pending_stub → pending_fill → filled / cancelled.
"""
from typing import List, Optional
from db.database import get_pool


async def create_order(data: dict) -> int:
    """Save a new order to DB. Returns order row id."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO real_orders (
                user_id, market_id, token_id, side, size_usd, price,
                order_type, relayer_order_id, status
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            RETURNING id
        """,
            data["user_id"],
            data["market_id"],
            data["token_id"],
            data["side"],
            data["size_usd"],
            data["price"],
            data.get("order_type", "GTC"),
            data.get("relayer_order_id"),      # None when stub
            data.get("status", "pending_stub"),
        )
        return row["id"]


async def get_order(order_id: int) -> Optional[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT o.*, m.title FROM real_orders o "
            "LEFT JOIN markets m ON o.market_id=m.market_id "
            "WHERE o.id=$1",
            order_id,
        )
        return dict(row) if row else None


async def get_user_orders(user_id: int, status: Optional[str] = None, limit: int = 20) -> List[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if status:
            rows = await conn.fetch("""
                SELECT o.*, m.title FROM real_orders o
                LEFT JOIN markets m ON o.market_id=m.market_id
                WHERE o.user_id=$1 AND o.status=$2
                ORDER BY o.created_at DESC LIMIT $3
            """, user_id, status, limit)
        else:
            rows = await conn.fetch("""
                SELECT o.*, m.title FROM real_orders o
                LEFT JOIN markets m ON o.market_id=m.market_id
                WHERE o.user_id=$1
                ORDER BY o.created_at DESC LIMIT $2
            """, user_id, limit)
        return [dict(r) for r in rows]


async def update_order_status(order_id: int, status: str, relayer_order_id: Optional[str] = None, fills: Optional[dict] = None):
    pool = await get_pool()
    async with pool.acquire() as conn:
        if relayer_order_id is not None:
            await conn.execute("""
                UPDATE real_orders SET status=$1, relayer_order_id=$2,
                    fills=$3, updated_at=NOW()
                WHERE id=$4
            """, status, relayer_order_id, str(fills) if fills else None, order_id)
        else:
            await conn.execute("""
                UPDATE real_orders SET status=$1, fills=$2, updated_at=NOW()
                WHERE id=$3
            """, status, str(fills) if fills else None, order_id)


async def count_pending_stub_orders(user_id: int) -> int:
    """Count orders queued for when Relayer is activated."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) as cnt FROM real_orders WHERE user_id=$1 AND status='pending_stub'",
            user_id,
        )
        return row["cnt"] if row else 0
