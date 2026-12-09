"""Reconcile real-money orders against official Polymarket outcomes.

Weather observations are useful for paper calibration, but they are not the
source of truth for a real CLOB position.  This module settles real orders only
after Polymarket exposes a decisive token price (0/1) through its official
Data/Gamma APIs.
"""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable

import aiohttp
from loguru import logger

from config import POLY_ADDRESS
from db.database import get_pool
from services.official_outcomes import final_binary_outcome
from data.polymarket_data_v2 import fetch_positions, fetch_trades


GAMMA_API = "https://gamma-api.polymarket.com"
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=25)
REAL_USER_ID = 1
DECISIVE_LOW = 0.02
DECISIVE_HIGH = 0.98


def _json_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    return []


def official_market_outcome(market: dict, held_token_id: str) -> tuple[str, bool] | None:
    """Return (winning YES/NO outcome, held token won) for a resolved market."""
    final_outcome = final_binary_outcome(market)
    if final_outcome is None:
        return None
    token_ids = [str(value) for value in _json_list(market.get("clobTokenIds"))]
    prices = _json_list(market.get("outcomePrices"))
    outcomes = [str(value).upper() for value in _json_list(market.get("outcomes"))]
    if held_token_id not in token_ids or len(prices) != len(token_ids):
        return None

    try:
        numeric_prices = [float(value) for value in prices]
    except (TypeError, ValueError):
        return None
    winning_indexes = [
        index for index, price in enumerate(numeric_prices) if price >= DECISIVE_HIGH
    ]
    if len(winning_indexes) != 1:
        return None
    winning_index = winning_indexes[0]
    if winning_index >= len(outcomes) or outcomes[winning_index] not in {"YES", "NO"}:
        return None
    held_index = token_ids.index(held_token_id)
    return outcomes[winning_index], held_index == winning_index


async def fetch_closed_positions(session: aiohttp.ClientSession) -> list[dict]:
    if not POLY_ADDRESS:
        return []
    return await fetch_positions(session, POLY_ADDRESS, status="CLOSED")


async def fetch_live_positions(session: aiohttp.ClientSession) -> list[dict]:
    """Return positions that must not be Gamma-settled yet."""
    if not POLY_ADDRESS:
        return []
    return await fetch_positions(session, POLY_ADDRESS)


async def fetch_public_trades(session: aiohttp.ClientSession) -> list[dict]:
    """Fetch wallet fills used to recover exact effective entry prices."""
    if not POLY_ADDRESS:
        return []
    return await fetch_trades(session, POLY_ADDRESS)


async def fetch_gamma_markets(
    session: aiohttp.ClientSession, market_ids: Iterable[str]
) -> dict[str, dict]:
    semaphore = asyncio.Semaphore(10)

    async def fetch_one(market_id: str) -> tuple[str, dict | None]:
        async with semaphore:
            try:
                async with session.get(f"{GAMMA_API}/markets/{market_id}") as response:
                    if response.status == 404:
                        return market_id, None
                    if response.status != 200:
                        logger.warning(
                            f"official reconciliation: Gamma market {market_id} "
                            f"returned HTTP {response.status}"
                        )
                        return market_id, None
                    payload = await response.json()
                    return market_id, payload if isinstance(payload, dict) else None
            except Exception as exc:
                logger.warning(
                    f"official reconciliation: Gamma market {market_id} failed: {exc}"
                )
                return market_id, None

    pairs = await asyncio.gather(*(fetch_one(str(market_id)) for market_id in market_ids))
    return {market_id: payload for market_id, payload in pairs if payload}


def _closed_position_result(position: dict, side: str) -> tuple[str, bool] | None:
    try:
        token_price = float(position.get("curPrice"))
    except (TypeError, ValueError):
        return None
    if token_price >= DECISIVE_HIGH:
        return side, True
    if token_price <= DECISIVE_LOW:
        return ("NO" if side == "YES" else "YES"), False
    return None


def _calculated_pnl(size_usd: float, entry_price: float, won: bool) -> float:
    if not won:
        return -size_usd
    if entry_price <= 0:
        raise ValueError("entry price must be positive")
    return size_usd / entry_price * (1.0 - entry_price)


def _match_public_fill(
    row: dict, candidates: list[dict], used_indexes: set[int]
) -> tuple[int, dict] | None:
    """Best-effort one-to-one match by token and order creation time."""
    created_at = row.get("created_at")
    if not isinstance(created_at, datetime):
        return None
    created_ts = created_at.timestamp()
    choices = []
    for index, trade in enumerate(candidates):
        if index in used_indexes or str(trade.get("asset")) != str(row.get("token_id")):
            continue
        if str(trade.get("side", "")).upper() != "BUY":
            continue
        try:
            delta = abs(float(trade.get("timestamp")) - created_ts)
        except (TypeError, ValueError):
            continue
        if delta <= 15 * 60:
            choices.append((delta, index, trade))
    if not choices:
        return None
    _, index, trade = min(choices, key=lambda item: item[0])
    return index, trade


async def reconcile_real_orders_from_polymarket(
    *,
    include_history: bool = False,
    apply: bool = True,
) -> dict:
    """Audit or reconcile real orders using official final token prices.

    Normal scheduled runs inspect open orders plus the last 14 days of resolved
    orders, allowing late corrections without repeatedly downloading the entire
    history.  ``include_history=True`` performs a full historical audit.
    """
    if not POLY_ADDRESS:
        return {
            "checked": 0,
            "decisive": 0,
            "changed": 0,
            "unresolved": 0,
            "changes": [],
            "error": "POLY_ADDRESS is not configured",
        }

    pool = await get_pool()
    history_clause = "" if include_history else "AND (ro.status IN ('open','filled') OR ro.created_at >= NOW() - INTERVAL '14 days')"
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT ro.id, ro.market_id, ro.token_id, ro.side, ro.size_usd,
                   ro.price, ro.status, ro.outcome, ro.pnl_usd, ro.created_at,
                   ro.relayer_order_id, m.title, m.end_date
            FROM real_orders ro
            JOIN markets m ON m.market_id = ro.market_id
            WHERE ro.user_id = $1
              AND ro.status IN ('open','filled','resolved_win','resolved_loss')
              {history_clause}
              AND m.end_date IS NOT NULL
              AND m.end_date < NOW()
            ORDER BY ro.id
            """,
            REAL_USER_ID,
        )
    records = [dict(row) for row in rows]
    if not records:
        return {"checked": 0, "decisive": 0, "changed": 0, "unresolved": 0, "changes": []}

    async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
        closed_positions, live_positions, public_trades = await asyncio.gather(
            fetch_closed_positions(session),
            fetch_live_positions(session),
            fetch_public_trades(session) if include_history else asyncio.sleep(0, result=[]),
        )
        closed_by_asset = {
            str(position.get("asset")): position
            for position in closed_positions
            if position.get("asset") is not None
        }
        live_assets = {
            str(position.get("asset"))
            for position in live_positions
            if position.get("asset") is not None
            and float(position.get("currentValue", 0) or 0) > 0
            and not bool(position.get("redeemable"))
        }
        gamma_markets = await fetch_gamma_markets(
            session, {str(row["market_id"]) for row in records}
        )

    rows_per_asset: dict[str, int] = defaultdict(int)
    for row in records:
        rows_per_asset[str(row["token_id"])] += 1
    used_public_trades: set[int] = set()
    changes: list[dict] = []
    decisions: list[dict] = []
    unresolved = 0

    for row in records:
        token_id = str(row["token_id"])
        side = str(row["side"]).upper()
        if token_id in live_assets:
            unresolved += 1
            continue
        position = closed_by_asset.get(token_id)
        gamma = gamma_markets.get(str(row["market_id"]), {})
        result = _closed_position_result(position, side) if position and final_binary_outcome(gamma) else None
        source = "polymarket_closed_position"
        if result is None:
            result = official_market_outcome(
                gamma_markets.get(str(row["market_id"]), {}), token_id
            )
            source = "polymarket_gamma"
        if result and result[0] != final_binary_outcome(gamma):
            result = official_market_outcome(gamma, token_id)
            source = "polymarket_gamma"
        if result is None:
            unresolved += 1
            continue

        outcome, won = result
        size_usd = float(row["size_usd"])
        entry_price = float(row["price"])
        pnl = None
        pnl_source = "recorded_fill"

        if include_history:
            match = _match_public_fill(row, public_trades, used_public_trades)
            if match:
                trade_index, trade = match
                used_public_trades.add(trade_index)
                shares = float(trade.get("size") or 0)
                effective_price = float(trade.get("price") or 0)
                if shares > 0 and effective_price > 0:
                    size_usd = shares * effective_price
                    entry_price = effective_price
                    pnl_source = "polymarket_public_fill"

        if (
            position
            and rows_per_asset[token_id] == 1
            and position.get("realizedPnl") is not None
        ):
            pnl = float(position["realizedPnl"])
            pnl_source = "polymarket_realized_pnl"
        if pnl is None:
            pnl = _calculated_pnl(size_usd, entry_price, won)

        new_status = "resolved_win" if won else "resolved_loss"
        change = {
            "id": int(row["id"]),
            "market_id": str(row["market_id"]),
            "title": str(row["title"]),
            "old_status": str(row["status"]),
            "new_status": new_status,
            "old_pnl": float(row["pnl_usd"]) if row["pnl_usd"] is not None else None,
            # Match the production NUMERIC column precision so reconciliation
            # stays idempotent instead of "correcting" sub-cent differences.
            "new_pnl": round(pnl, 2),
            "old_size_usd": float(row["size_usd"]),
            "new_size_usd": round(size_usd, 2),
            "old_price": float(row["price"]),
            "new_price": round(entry_price, 6),
            "outcome": outcome,
            "source": source,
            "pnl_source": pnl_source,
        }
        decisions.append(change)
        if (
            change["old_status"] != change["new_status"]
            or change["old_pnl"] is None
            or abs(change["old_pnl"] - change["new_pnl"]) > 0.0005
            or (
                pnl_source == "polymarket_public_fill"
                and abs(change["old_size_usd"] - change["new_size_usd"]) > 0.0005
            )
            or str(row.get("outcome") or "").upper() != outcome
        ):
            changes.append(change)

    if apply and changes:
        async with pool.acquire() as conn:
            async with conn.transaction():
                for change in changes:
                    await conn.execute(
                        """
                        UPDATE real_orders ro
                        SET status=$1, outcome=$2, pnl_usd=$3,
                            size_usd=$4, price=$5,
                            resolved_at=COALESCE(
                                ro.resolved_at,
                                m.end_date + INTERVAL '36 hours'
                            ),
                            updated_at=NOW()
                        FROM markets m
                        WHERE ro.id=$6
                          AND m.market_id=ro.market_id
                        """,
                        change["new_status"],
                        change["outcome"],
                        change["new_pnl"],
                        change["new_size_usd"],
                        change["new_price"],
                        change["id"],
                    )
                official_outcomes: dict[str, tuple[str, str]] = {}
                for decision in decisions:
                    official_outcomes[decision["market_id"]] = (
                        decision["outcome"],
                        decision["source"],
                    )
                for market_id, (outcome, source) in official_outcomes.items():
                    await conn.execute(
                        """
                        INSERT INTO resolutions
                            (market_id, actual_temp_c, actual_outcome, source, resolved_at)
                        VALUES ($1, NULL, $2, $3, NOW())
                        ON CONFLICT (market_id) DO UPDATE
                        SET actual_outcome=EXCLUDED.actual_outcome,
                            source=EXCLUDED.source,
                            resolved_at=NOW()
                        """,
                        market_id,
                        outcome,
                        source,
                    )

    logger.info(
        "official real reconciliation: "
        f"checked={len(records)} decisive={len(decisions)} "
        f"changed={len(changes)} unresolved={unresolved} apply={apply}"
    )
    return {
        "checked": len(records),
        "decisive": len(decisions),
        "changed": len(changes),
        "unresolved": unresolved,
        "changes": changes,
    }
