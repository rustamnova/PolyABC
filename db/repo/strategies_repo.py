from db.database import get_pool


async def get_all_strategies() -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM strategies ORDER BY id")
        return [dict(r) for r in rows]


async def get_strategy(strategy_id: int) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM strategies WHERE id=$1", strategy_id)
        return dict(row) if row else None


async def create_strategy(name: str, description: str = "", config: dict | None = None) -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        next_id = await conn.fetchval("SELECT COALESCE(MAX(id), 0) + 1 FROM strategies")
        await conn.execute(
            "INSERT INTO strategies (id, name, description, config) VALUES ($1,$2,$3,$4)",
            next_id, name, description, config or {}
        )
        await conn.execute(
            "INSERT INTO portfolio (user_id, strategy_id, bankroll) VALUES (0, $1, 1500.0) ON CONFLICT DO NOTHING",
            next_id
        )
        return next_id


async def update_strategy(strategy_id: int, **kwargs):
    pool = await get_pool()
    async with pool.acquire() as conn:
        sets = ", ".join(f"{k}=${i+2}" for i, k in enumerate(kwargs.keys()))
        vals = list(kwargs.values())
        await conn.execute(
            f"UPDATE strategies SET {sets} WHERE id=$1",
            strategy_id, *vals
        )
