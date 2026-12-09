"""Select and explain the best real-trading candidates rejected by a scan."""

from __future__ import annotations

from typing import Iterable


def reason_code(reason: str) -> str:
    text = str(reason or "").lower()
    if "geoblock" in text or "exception placing" in text or "order failed" in text:
        return "execution"
    if "projected active risk" in text or "active risk" in text or "live exposure" in text or "drawdown" in text:
        return "risk"
    if "budget" in text or "clob" in text or "remaining cash" in text:
        return "budget"
    if "already have" in text:
        return "duplicate"
    if "open_positions" in text or "positions already open" in text or "active position(s)" in text:
        return "slots"
    if "max real orders per scan" in text:
        return "scan_limit"
    if "city" in text and ("not allowed" in text or "not enabled" in text):
        return "city"
    if "entry" in text or "price" in text or "min order" in text:
        return "price"
    if "edge" in text:
        return "edge"
    if "quality" in text or "confidence" in text or "ensemble" in text:
        return "quality"
    return "other"


def friendly_reason(reason: str, *, configured_city: bool = False) -> str:
    code = reason_code(reason)
    text = str(reason or "")
    lower = text.lower()
    if code == "execution":
        return "сигнал прошёл фильтры, но ордер не исполнился"
    if code == "risk":
        return "новая ставка превысила бы текущий лимит риска"
    if code == "budget":
        return "недостаточно свободного баланса для минимальной ставки"
    if code == "duplicate":
        if "same event" in lower:
            return "по этому событию уже есть открытая позиция"
        return "такая позиция уже открыта"
    if code == "slots":
        return "достигнут лимит открытых позиций"
    if code == "scan_limit":
        return "достигнут лимит новых ордеров за один скан"
    if code == "city":
        if configured_city:
            return "город включён в настройках, но заблокирован автоаудитом статистики"
        return "город сейчас не разрешён для реальной торговли"
    if code == "price":
        return "расчётная цена входа выше допустимой"
    if code == "edge":
        return "преимущество оказалось ниже минимального порога"
    if code == "quality":
        return "сигнал не прошёл проверку качества или уверенности"
    return text[:180] or "сделка отклонена защитным фильтром"


_STAGE_PRIORITY = {
    "execution": 9,
    "risk": 8,
    "budget": 8,
    "scan_limit": 7,
    "slots": 7,
    "duplicate": 6,
    "price": 5,
    "quality": 4,
    "edge": 3,
    "city": 2,
    "other": 1,
}


def rank_near_misses(
    candidates: Iterable[dict], configured_cities: Iterable[str], limit: int = 3
) -> list[dict]:
    """Return a bounded, event-deduplicated list with configured cities first."""
    configured = {str(city or "").strip().lower() for city in configured_cities}
    prepared = []
    for raw in candidates:
        row = dict(raw)
        city = str(row.get("city") or "unknown").strip().lower()
        code = reason_code(str(row.get("reason") or ""))
        is_configured = city in configured
        edge = abs(float(row.get("edge") or 0.0))
        row["city"] = city
        row["reason_code"] = code
        row["configured_city"] = is_configured
        row["reason_display"] = friendly_reason(
            str(row.get("reason") or ""), configured_city=is_configured
        )
        row["_rank"] = (
            1 if is_configured else 0,
            _STAGE_PRIORITY.get(code, 0),
            edge,
        )
        prepared.append(row)

    prepared.sort(key=lambda row: row["_rank"], reverse=True)
    selected = []
    seen_events = set()
    for row in prepared:
        event_key = (
            str(row.get("slug") or "").strip().lower()
            or "|".join(
                [
                    row["city"],
                    str(row.get("target_date") or ""),
                    str(row.get("temp_range") or ""),
                    str(row.get("side") or ""),
                ]
            )
        )
        if event_key in seen_events:
            continue
        seen_events.add(event_key)
        row.pop("_rank", None)
        selected.append(row)
        if len(selected) >= max(1, int(limit)):
            break
    return selected


async def build_near_misses(skipped_details: list[dict], limit: int = 3) -> list[dict]:
    """Enrich rejected real BUY signals from PostgreSQL and rank the closest ones."""
    if not skipped_details:
        return []

    reasons = {
        int(item["signal_id"]): str(item.get("reason") or "not placed")
        for item in skipped_details
        if item.get("signal_id") is not None
    }
    if not reasons:
        return []

    from data.bot_settings import get_real_allowed_cities
    from db.database import get_pool

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.id AS signal_id, s.market_id, s.advice, s.edge,
                   s.p_market, s.p_final, s.city, s.target_date,
                   s.temp_range, s.n_models, s.days_ahead,
                   s.parse_confidence, s.source_spread_c,
                   m.title, m.slug, m.last_price_yes
            FROM signals s
            LEFT JOIN markets m ON m.market_id=s.market_id
            WHERE s.id=ANY($1::bigint[])
            """,
            list(reasons),
        )

    from services.real_trader import _compute_bet_size

    candidates = []
    for db_row in rows:
        row = dict(db_row)
        advice = str(row.get("advice") or "")
        side = "YES" if advice == "BUY_YES" else "NO"
        p_yes = float(row.get("last_price_yes") or row.get("p_market") or 0.5)
        market_price = p_yes if side == "YES" else 1.0 - p_yes
        entry_price = max(0.01, min(0.99, market_price + 0.03))
        shadow_stake = round(float(_compute_bet_size(row)), 2)
        slug = str(row.get("slug") or "")
        candidates.append(
            {
                "signal_id": int(row["signal_id"]),
                "market_id": str(row.get("market_id") or ""),
                "city": str(row.get("city") or "unknown").strip().lower(),
                "target_date": row["target_date"].isoformat() if row.get("target_date") else None,
                "temp_range": str(row.get("temp_range") or ""),
                "side": side,
                "edge": round(float(row.get("edge") or 0.0), 4),
                "edge_pct": round(float(row.get("edge") or 0.0) * 100, 1),
                "entry_price": round(entry_price, 4),
                "entry_price_cents": round(entry_price * 100, 1),
                "shadow_stake_usd": shadow_stake,
                "n_models": int(row.get("n_models") or 0),
                "days_ahead": int(row.get("days_ahead") or 0),
                "title": str(row.get("title") or "")[:180],
                "slug": slug,
                "url": f"https://polymarket.com/event/{slug}" if slug else "",
                "reason": reasons[int(row["signal_id"])],
            }
        )

    return rank_near_misses(candidates, get_real_allowed_cities(), limit=limit)
