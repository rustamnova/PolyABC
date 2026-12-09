"""
Polymarket API client — Gamma API + CLOB API
"""
import json
import re
from typing import Optional, List, Dict, Any
from datetime import datetime

import aiohttp
from loguru import logger
from config import GAMMA_API, CLOB_API

HEADERS = {"User-Agent": "polymarket-analyzer/1.0"}
TIMEOUT = aiohttp.ClientTimeout(total=15)

# Weather tag ID on Polymarket
WEATHER_TAG_ID = 84

_session: Optional[aiohttp.ClientSession] = None


async def _get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(headers=HEADERS, timeout=TIMEOUT)
    return _session


async def close_session():
    global _session
    if _session and not _session.closed:
        await _session.close()


def _parse_price(val) -> Optional[float]:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_outcome_prices(market: dict) -> tuple:
    raw = market.get("outcomePrices")
    if isinstance(raw, str):
        try:
            prices = json.loads(raw)
        except Exception:
            prices = []
    elif isinstance(raw, list):
        prices = raw
    else:
        prices = []

    yes_price = _parse_price(prices[0]) if len(prices) > 0 else None
    no_price = _parse_price(prices[1]) if len(prices) > 1 else None
    return yes_price, no_price


def _parse_clob_token_ids(market: dict) -> List[str]:
    raw = market.get("clobTokenIds")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except Exception:
            return []
    elif isinstance(raw, list):
        return raw
    return []


def _market_from_api(market: dict, event: dict = None) -> dict:
    yes_price, no_price = _parse_outcome_prices(market)
    clob_ids = _parse_clob_token_ids(market)

    best_bid = _parse_price(market.get("bestBid"))
    best_ask = _parse_price(market.get("bestAsk"))
    last_price = _parse_price(market.get("lastTradePrice"))

    if yes_price is None:
        if last_price is not None:
            yes_price = last_price
        elif best_bid is not None and best_ask is not None:
            yes_price = (best_bid + best_ask) / 2

    if no_price is None and yes_price is not None:
        no_price = 1.0 - yes_price

    end_date = None
    raw_end = market.get("endDateIso") or market.get("endDate")
    if raw_end:
        try:
            end_date = datetime.fromisoformat(raw_end.replace("Z", "+00:00"))
        except Exception:
            pass

    base = {
        "market_id": str(market["id"]),
        "event_id": str(event["id"]) if event else str(market.get("id", "")),
        "event_title": event.get("title", "") if event else "",
        "slug": (event.get("slug") if event else None) or market.get("slug", ""),
        "title": market.get("question") or (event or {}).get("title", "Unknown"),
        "description": market.get("description") or (event or {}).get("description", ""),
        "category": market.get("category") or (event or {}).get("category", ""),
        "outcomes": json.loads(market.get("outcomes", '["Yes","No"]'))
                    if isinstance(market.get("outcomes"), str)
                    else market.get("outcomes", ["Yes", "No"]),
        "outcome_prices": [yes_price, no_price],
        "clob_token_ids": clob_ids,
        "liquidity": float(market.get("liquidity") or 0),
        "volume": float(market.get("volume") or 0),
        "volume_24h": float(market.get("volume24hr") or 0),
        "last_price_yes": yes_price,
        "last_price_no": no_price,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": _parse_price(market.get("spread")),
        "end_date": end_date,
        "is_active": bool(market.get("active", True)) and not bool(market.get("closed", False)),
    }
    # Attach rules metadata from Market Intelligence Agent
    try:
        from services.rules_parser import parse_market_rules
        rules = parse_market_rules(event or {}, market)
        base.update(rules)
    except Exception:
        pass
    return base


async def fetch_weather_markets(limit: int = 2000) -> List[dict]:
    """Fetch active weather/temperature markets from Gamma API using tag_id=84.
    Paginates automatically to fetch all available markets up to limit.
    """
    session = await _get_session()
    all_markets: List[dict] = []
    page_size = 100  # Gamma API page size
    offset = 0

    while len(all_markets) < limit:
        params = {
            "limit": page_size,
            "offset": offset,
            "tag_id": WEATHER_TAG_ID,
            "order": "createdAt",
            "ascending": "false",
        }
        try:
            async with session.get(f"{GAMMA_API}/events", params=params) as resp:
                if resp.status != 200:
                    logger.error(f"Gamma API weather error: {resp.status}")
                    break
                events = await resp.json()
        except Exception as e:
            logger.error(f"Error fetching weather markets page offset={offset}: {e}")
            break

        if not events:
            break  # No more results

        for event in events:
            if event.get("closed", True) or not event.get("active", False):
                continue
            for market in event.get("markets", []):
                m = _market_from_api(market, event)
                if (m["is_active"]
                        and m["liquidity"] > 0
                        and m["last_price_yes"] is not None):
                    all_markets.append(m)

        if len(events) < page_size:
            break  # Last page
        offset += page_size

    logger.info(f"Fetched {len(all_markets)} active weather markets (paginated)")
    return all_markets[:limit]


async def fetch_active_markets(
    limit: int = 100,
    category: Optional[str] = None,
    min_liquidity: float = 0,
    weather_only: bool = False,
) -> List[dict]:
    """Fetch active markets from Gamma API"""
    if weather_only:
        return await fetch_weather_markets(limit)

    session = await _get_session()
    params = {
        "limit": limit,
        "active": "true",
        "order": "liquidity",
        "ascending": "false",
    }
    if category:
        params["category"] = category

    try:
        async with session.get(f"{GAMMA_API}/events", params=params) as resp:
            if resp.status != 200:
                logger.error(f"Gamma API error: {resp.status}")
                return []
            events = await resp.json()

        markets = []
        for event in events:
            for market in event.get("markets", []):
                m = _market_from_api(market, event)
                if m["liquidity"] >= min_liquidity and m["is_active"]:
                    markets.append(m)

        logger.info(f"Fetched {len(markets)} markets from Gamma API")
        return markets

    except Exception as e:
        logger.error(f"Error fetching markets: {e}")
        return []


async def fetch_market_by_slug(slug: str) -> Optional[dict]:
    session = await _get_session()
    try:
        async with session.get(f"{GAMMA_API}/events", params={"slug": slug}) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()

        events = data if isinstance(data, list) else [data]
        for event in events:
            for market in event.get("markets", []):
                return _market_from_api(market, event)
        return None

    except Exception as e:
        logger.error(f"Error fetching market by slug {slug}: {e}")
        return None


async def fetch_market_by_url(url: str) -> Optional[dict]:
    match = re.search(r"polymarket\.com/event/([^/?#]+)", url)
    if not match:
        return None
    slug = match.group(1)
    return await fetch_market_by_slug(slug)


async def fetch_orderbook(token_id: str) -> Optional[dict]:
    session = await _get_session()
    try:
        async with session.get(f"{CLOB_API}/book", params={"token_id": token_id}) as resp:
            if resp.status != 200:
                return None
            return await resp.json()
    except Exception as e:
        logger.error(f"Error fetching orderbook {token_id}: {e}")
        return None
