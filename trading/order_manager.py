"""
Polymarket CLOB Relayer — order management module.
Stub mode: all methods log and return stub responses.
Activate by setting RELAYER_ENABLED=true in .env.
"""
import time
from enum import Enum
from typing import Optional
from loguru import logger
from config import RELAYER_API_KEY, RELAYER_API_KEY_ADDRESS, RELAYER_ENABLED


class OrderSide(str, Enum):
    YES = "YES"
    NO = "NO"


class OrderType(str, Enum):
    GTC = "GTC"   # Good Till Cancelled
    FOK = "FOK"   # Fill Or Kill
    GTD = "GTD"   # Good Till Date


def build_limit_order(
    token_id: str,
    side: OrderSide,
    size_usd: float,
    price: float,
    order_type: OrderType = OrderType.GTC,
) -> dict:
    """
    Build a limit order payload for Polymarket CLOB Relayer.
    Docs: https://docs.polymarket.com/developers/clob-api/orders

    token_id  — CLOB token ID (YES or NO from market["clob_token_ids"])
    side      — YES or NO
    size_usd  — position size in USDC
    price     — limit price 0..1 (probability)
    """
    # USDC has 6 decimals on Polygon
    size_units = round(size_usd * 1_000_000)
    price_units = round(price * 1_000_000)

    return {
        "tokenID": token_id,
        "makerAddress": RELAYER_API_KEY_ADDRESS,
        "side": "buy",           # we always "buy" YES or NO tokens
        "size": str(size_units),
        "price": str(price_units),
        "feeRateBps": "0",       # Relayer covers fees
        "nonce": str(int(time.time() * 1000)),
        "expiration": "0",       # 0 = no expiration (GTC)
        "orderType": order_type.value,
    }


async def place_order(order: dict) -> dict:
    """
    Place a limit order via CLOB Relayer.
    STUB until RELAYER_ENABLED=true.
    When live: POST https://clob.polymarket.com/order
    with headers RELAYER_API_KEY + RELAYER_API_KEY_ADDRESS.
    """
    if not RELAYER_ENABLED:
        logger.info(
            f"[STUB] place_order: token={str(order.get('tokenID',''))[:12]}... "
            f"size={order.get('size')} price={order.get('price')}"
        )
        return {
            "success": False,
            "status": "stub",
            "orderID": None,
            "message": "Relayer не подключён — ордер сохранён локально",
        }

    # ── LIVE (будет активировано позже) ──────────────────────────
    import aiohttp
    headers = {
        "RELAYER_API_KEY": RELAYER_API_KEY,
        "RELAYER_API_KEY_ADDRESS": RELAYER_API_KEY_ADDRESS,
        "Content-Type": "application/json",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://clob.polymarket.com/order",
                json=order,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                data = await resp.json()
                if resp.status == 200:
                    logger.info(f"Order placed: {data.get('orderID')}")
                    return {"success": True, "status": "placed", "orderID": data.get("orderID"), "data": data}
                else:
                    logger.error(f"Relayer error {resp.status}: {data}")
                    return {"success": False, "status": "error", "orderID": None, "message": str(data)}
    except Exception as e:
        logger.error(f"place_order exception: {e}")
        return {"success": False, "status": "error", "orderID": None, "message": str(e)}


async def cancel_order(order_id: str) -> dict:
    """
    Cancel an open order.
    STUB until RELAYER_ENABLED=true.
    When live: DELETE https://clob.polymarket.com/order/{order_id}
    """
    if not RELAYER_ENABLED:
        logger.info(f"[STUB] cancel_order: {order_id}")
        return {"success": False, "status": "stub"}

    import aiohttp
    headers = {
        "RELAYER_API_KEY": RELAYER_API_KEY,
        "RELAYER_API_KEY_ADDRESS": RELAYER_API_KEY_ADDRESS,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.delete(
                f"https://clob.polymarket.com/order/{order_id}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                data = await resp.json()
                return {"success": resp.status == 200, "status": "cancelled", "data": data}
    except Exception as e:
        logger.error(f"cancel_order exception: {e}")
        return {"success": False, "status": "error", "message": str(e)}


async def get_open_orders(token_id: Optional[str] = None) -> list:
    """
    Fetch open orders from CLOB Relayer.
    STUB until RELAYER_ENABLED=true.
    When live: GET https://clob.polymarket.com/orders
    """
    if not RELAYER_ENABLED:
        return []

    import aiohttp
    headers = {
        "RELAYER_API_KEY": RELAYER_API_KEY,
        "RELAYER_API_KEY_ADDRESS": RELAYER_API_KEY_ADDRESS,
    }
    params = {"makerAddress": RELAYER_API_KEY_ADDRESS}
    if token_id:
        params["tokenID"] = token_id

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://clob.polymarket.com/orders",
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                return []
    except Exception as e:
        logger.error(f"get_open_orders exception: {e}")
        return []


async def get_position(token_id: str) -> dict:
    """
    Get current position size for a token.
    STUB until RELAYER_ENABLED=true.
    When live: GET https://clob.polymarket.com/position/{token_id}
    """
    if not RELAYER_ENABLED:
        return {"size": 0, "avgPrice": 0, "pnl": 0, "status": "stub"}

    import aiohttp
    headers = {
        "RELAYER_API_KEY": RELAYER_API_KEY,
        "RELAYER_API_KEY_ADDRESS": RELAYER_API_KEY_ADDRESS,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://clob.polymarket.com/position/{token_id}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                return {"size": 0, "avgPrice": 0, "pnl": 0}
    except Exception as e:
        logger.error(f"get_position exception: {e}")
        return {"size": 0, "avgPrice": 0, "pnl": 0}
