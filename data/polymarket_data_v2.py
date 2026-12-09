"""Read-only Data API v2 adapter. Never return a partial portfolio as complete.

The compatibility keys below are for existing UI/reconciliation consumers only.
Position-level realized_pnl is intentionally NOT aliased to realizedPnl: it can
aggregate several fills and fees, and is not a per-order ledger result.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp

BASE_URL = "https://data-api.polymarket.com/v2"
TIMEOUT = aiohttp.ClientTimeout(total=25)


class DataAPIError(RuntimeError):
    pass


def _retry_delay(value, attempt):
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = 2 ** attempt
    # Do not retry earlier than a long server-requested cooldown.
    if not math.isfinite(delay) or delay > 30:
        raise DataAPIError("Data API cooldown exceeds bounded retry budget")
    return max(0, delay)


async def _page(session, route, params):
    for attempt in range(3):
        try:
            async with session.get(f"{BASE_URL}/{route}", params=params, timeout=TIMEOUT) as response:
                if response.status == 200:
                    return await response.json()
                if response.status not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise DataAPIError(f"Data API v2 {route}: HTTP {response.status}")
                delay = _retry_delay(response.headers.get("Retry-After"), attempt)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if attempt == 2:
                raise DataAPIError(f"Data API v2 {route}: transport failure") from None
            delay = 2 ** attempt
        await asyncio.sleep(delay)


async def _all_pages(session, route, params):
    rows = []
    seen = set()
    params = {**params, "limit": 100}
    for _ in range(1000):
        payload = await _page(session, route, params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise DataAPIError("Data API v2: invalid data envelope")
        pagination = payload.get("pagination")
        if not isinstance(pagination, dict) or "next_cursor" not in pagination:
            raise DataAPIError("Data API v2: missing pagination cursor")
        if not all(isinstance(row, dict) for row in payload["data"]):
            raise DataAPIError("Data API v2: invalid row")
        rows.extend(payload["data"])
        cursor = pagination["next_cursor"]
        if cursor is None:
            if pagination.get("has_more") is True:
                raise DataAPIError("Data API v2: incomplete pagination")
            return rows
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise DataAPIError("Data API v2: invalid or repeated cursor")
        seen.add(cursor)
        params = {**params, "cursor": cursor}
    raise DataAPIError("Data API v2: pagination safety limit reached")


def _number(row, key, *, nonnegative=False):
    value = row.get(key)
    if value is None or isinstance(value, bool):
        raise DataAPIError(f"Data API v2: missing numeric {key}")
    try:
        value = float(value)
    except (ValueError, TypeError):
        raise DataAPIError(f"Data API v2: invalid numeric {key}") from None
    if not math.isfinite(value) or (nonnegative and value < 0):
        raise DataAPIError(f"Data API v2: invalid numeric {key}")
    return value


def _position(row):
    if not row.get("token_id") or not row.get("condition_id"):
        raise DataAPIError("Data API v2: missing position identity")
    if not isinstance(row.get("redeemable"), bool):
        raise DataAPIError("Data API v2: missing redeemable state")
    result = dict(row)
    for old, new in {
        "asset": "token_id", "conditionId": "condition_id", "endDate": "end_date",
        "eventSlug": "event_slug", "negativeRisk": "negative_risk",
    }.items():
        result[old] = row.get(new)
    for old, new in {"size": "current_size", "currentValue": "current_value"}.items():
        result[old] = _number(row, new, nonnegative=True)
    # PnL on held inventory excludes realized PnL; no double counting fees.
    result["cashPnl"] = _number(row, "unrealized_pnl")
    for old, new in {"curPrice": "current_price", "avgPrice": "avg_price"}.items():
        result[old] = None if row.get(new) is None else _number(row, new, nonnegative=True)
    return result


async def fetch_positions(session, user, *, status="OPEN"):
    if not user:
        raise DataAPIError("Data API v2: user is required")
    if status not in {"OPEN", "CLOSED", "REDEEMABLE"}:
        raise ValueError("Unsupported position status")
    rows = await _all_pages(session, "positions", {"user": user, "status": status})
    result = [_position(row) for row in rows]
    identities = [str(row["asset"]) for row in result]
    if len(set(identities)) != len(identities):
        raise DataAPIError("Data API v2: duplicate position across pages")
    return result


async def fetch_trades(session, user):
    if not user:
        raise DataAPIError("Data API v2: user is required")
    rows = await _all_pages(session, "trades", {"user": user})
    result = []
    for row in rows:
        if not row.get("token_id") or row.get("side") not in {"BUY", "SELL"}:
            raise DataAPIError("Data API v2: invalid trade identity")
        result.append({**row, "asset": row["token_id"],
                       "transactionHash": row.get("transaction_hash"),
                       "size": _number(row, "size", nonnegative=True),
                       "price": _number(row, "price", nonnegative=True),
                       "timestamp": _number(row, "timestamp", nonnegative=True)})
    return result
