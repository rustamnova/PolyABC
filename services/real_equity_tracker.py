"""Validated live real-wallet equity snapshots."""
from __future__ import annotations

import math
from decimal import Decimal

from loguru import logger

from db.database import get_pool


def _validated_nonnegative(name: str, value: float | None, *, required: bool) -> float | None:
    if value is None:
        if required:
            raise ValueError(f"{name} is unavailable")
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0:
        raise ValueError(f"{name} must be finite and non-negative, got {value!r}")
    return round(numeric, 6)


async def record_live_equity_snapshot(
    *,
    cash_usd: float,
    wallet_usd: float | None,
    positions_value_usd: float | None,
    positions_pnl_usd: float | None,
    live_positions_count: int,
    source: str = "price_snapshot",
) -> bool:
    """Persist a snapshot only when capital components are trustworthy.

    API clients use ``-1`` as an error sentinel.  It must never enter the
    capital time series because the real-trading guard treats that table as its
    source of truth.
    """
    try:
        cash = _validated_nonnegative("cash_usd", cash_usd, required=True)
        wallet = _validated_nonnegative("wallet_usd", wallet_usd, required=False)
        pos_value = _validated_nonnegative(
            "positions_value_usd", positions_value_usd, required=True
        )
        pos_pnl = None
        if positions_pnl_usd is not None:
            pos_pnl = float(positions_pnl_usd)
            if not math.isfinite(pos_pnl):
                raise ValueError("positions_pnl_usd must be finite")
            pos_pnl = round(pos_pnl, 6)
        count = int(live_positions_count or 0)
        if count < 0:
            raise ValueError("live_positions_count must be non-negative")
    except (TypeError, ValueError) as exc:
        logger.warning(f"real_equity_snapshot rejected: {exc}")
        return False

    equity = round(float(cash) + float(pos_value), 6)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS real_equity_snapshots (
                id BIGSERIAL PRIMARY KEY,
                ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                cash_usd NUMERIC NOT NULL DEFAULT 0,
                wallet_usd NUMERIC,
                positions_value_usd NUMERIC NOT NULL DEFAULT 0,
                equity_usd NUMERIC NOT NULL DEFAULT 0,
                positions_pnl_usd NUMERIC,
                live_positions_count INTEGER NOT NULL DEFAULT 0,
                active_db_risk_usd NUMERIC NOT NULL DEFAULT 0,
                active_db_count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'price_snapshot'
            )
            """
        )
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_real_equity_snapshots_ts
            ON real_equity_snapshots(ts DESC)
            """
        )
        active = await conn.fetchrow(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(ro.size_usd), 0) AS risk
            FROM real_orders ro
            LEFT JOIN markets m ON ro.market_id = m.market_id
            WHERE ro.user_id = 1
              AND ro.status IN ('open','filled')
              AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours'
                   OR m.end_date::date >= CURRENT_DATE)
            """
        )
        await conn.execute(
            """
            INSERT INTO real_equity_snapshots (
                cash_usd, wallet_usd, positions_value_usd, equity_usd,
                positions_pnl_usd, live_positions_count,
                active_db_risk_usd, active_db_count, source
            )
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            """,
            Decimal(str(cash)),
            None if wallet is None else Decimal(str(wallet)),
            Decimal(str(pos_value)),
            Decimal(str(equity)),
            None if pos_pnl is None else Decimal(str(pos_pnl)),
            count,
            Decimal(str(round(float(active["risk"] or 0), 6))),
            int(active["cnt"] or 0),
            source,
        )
    logger.info(
        "real_equity_snapshot: "
        f"equity=${equity:.2f} cash=${cash:.2f} positions=${pos_value:.2f} "
        f"live_positions={count} source={source}"
    )
    return True
