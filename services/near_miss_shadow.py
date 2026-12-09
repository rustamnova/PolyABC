"""Paper tracking for the closest real-entry candidates rejected by guards."""

from __future__ import annotations

from datetime import datetime

def shadow_mark_to_market(
    stake_usd: float, entry_price: float, current_price: float
) -> tuple[float, float]:
    """Return current PnL dollars and ROI percent for a binary token position."""
    stake = max(0.0, float(stake_usd or 0))
    entry = float(entry_price or 0)
    current = max(0.0, min(1.0, float(current_price or 0)))
    if stake <= 0 or entry <= 0:
        return 0.0, 0.0
    value = (stake / entry) * current
    pnl = value - stake
    return round(pnl, 2), round(pnl / stake * 100.0, 1)


def shadow_final_result(
    side: str, outcome: str, stake_usd: float, entry_price: float
) -> tuple[str, float, float]:
    """Return status, settled PnL and ROI for a binary outcome."""
    stake = max(0.0, float(stake_usd or 0))
    entry = float(entry_price or 0)
    won = str(side or "").upper() == str(outcome or "").upper()
    if won and entry > 0:
        pnl = (stake / entry) * (1.0 - entry)
        status = "resolved_win"
    else:
        pnl = -stake
        status = "resolved_loss"
    roi = pnl / stake * 100.0 if stake else 0.0
    return status, round(pnl, 2), round(roi, 1)


def _serialize_shadow(row: dict) -> dict:
    status = str(row.get("status") or "open")
    side = str(row.get("side") or "NO").upper()
    stake = float(row.get("stake_usd") or 0)
    entry = float(row.get("entry_price") or 0)
    p_yes = float(row.get("last_price_yes") or 0.5)
    current = p_yes if side == "YES" else 1.0 - p_yes
    if status == "open":
        pnl, roi = shadow_mark_to_market(stake, entry, current)
    else:
        pnl = float(row.get("pnl_usd") or 0)
        roi = float(row.get("roi_pct") or 0)
        current = 1.0 if side == str(row.get("outcome") or "") else 0.0
    return {
        "id": int(row["id"]),
        "signal_id": int(row["signal_id"]) if row.get("signal_id") else None,
        "status": status,
        "stake_usd": round(stake, 2),
        "entry_price": round(entry, 4),
        "entry_price_cents": round(entry * 100, 1),
        "current_price": round(current, 4),
        "current_price_cents": round(current * 100, 1),
        "pnl_usd": round(pnl, 2),
        "roi_pct": round(roi, 1),
        "outcome": row.get("outcome"),
        "opened_at": row["opened_at"].isoformat()
        if isinstance(row.get("opened_at"), datetime)
        else str(row.get("opened_at") or ""),
        "resolved_at": row["resolved_at"].isoformat()
        if isinstance(row.get("resolved_at"), datetime)
        else (str(row.get("resolved_at")) if row.get("resolved_at") else None),
    }


async def record_near_miss_shadows(items: list[dict]) -> int:
    """Persist each selected candidate once without touching demo/real balances."""
    if not items:
        return 0
    from db.database import get_pool

    pool = await get_pool()
    inserted = 0
    async with pool.acquire() as conn:
        for item in items:
            market_id = str(item.get("market_id") or "")
            side = str(item.get("side") or "").upper()
            stake = float(item.get("shadow_stake_usd") or 0)
            entry = float(item.get("entry_price") or 0)
            if not market_id or side not in {"YES", "NO"} or stake <= 0 or entry <= 0:
                continue
            result = await conn.execute(
                """
                INSERT INTO near_miss_shadow_trades
                    (signal_id, market_id, city, side, stake_usd, entry_price,
                     block_reason_code, block_reason)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                ON CONFLICT (market_id, side) DO NOTHING
                """,
                item.get("signal_id"),
                market_id,
                str(item.get("city") or ""),
                side,
                round(stake, 2),
                entry,
                str(item.get("reason_code") or ""),
                str(item.get("reason") or "")[:500],
            )
            inserted += 1 if result.endswith("1") else 0
    return inserted


async def settle_near_miss_shadows() -> int:
    """Close shadow trades using the same resolutions table as paper trading."""
    from db.database import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT n.id, n.side, n.stake_usd, n.entry_price, r.actual_outcome
            FROM near_miss_shadow_trades n
            JOIN resolutions r ON r.market_id=n.market_id
            WHERE n.status='open' AND r.actual_outcome IN ('YES','NO')
              AND r.source IN ('polymarket_gamma','polymarket_closed_position')
            """
        )
        settled = 0
        for row in rows:
            status, pnl, roi = shadow_final_result(
                row["side"], row["actual_outcome"], row["stake_usd"], row["entry_price"]
            )
            await conn.execute(
                """
                UPDATE near_miss_shadow_trades
                SET status=$1, outcome=$2, pnl_usd=$3, roi_pct=$4,
                    resolved_at=NOW()
                WHERE id=$5 AND status='open'
                """,
                status,
                row["actual_outcome"],
                pnl,
                roi,
                row["id"],
            )
            settled += 1
    return settled


async def attach_shadow_results(items: list[dict]) -> list[dict]:
    """Attach live or settled shadow metrics to dashboard/Telegram candidates."""
    if not items:
        return items
    keys = [
        (str(item.get("market_id") or ""), str(item.get("side") or "").upper())
        for item in items
    ]
    market_ids = list({market_id for market_id, _side in keys if market_id})
    from db.database import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT n.*, m.last_price_yes
            FROM near_miss_shadow_trades n
            JOIN markets m ON m.market_id=n.market_id
            WHERE n.market_id = ANY($1::text[])
            """,
            market_ids,
        )
    by_key = {(str(r["market_id"]), str(r["side"])): _serialize_shadow(dict(r)) for r in rows}
    result = []
    for item in items:
        copy = dict(item)
        copy["shadow"] = by_key.get(
            (str(item.get("market_id") or ""), str(item.get("side") or "").upper())
        )
        result.append(copy)
    return result
