"""
Risk management — position size caps, market health checks.
All limits are configurable via config.py.
"""
from config import MAX_POSITION_PCT, MIN_LIQUIDITY, EDGE_THRESHOLD

# Hard limits (not overridable from .env)
MIN_LIQUIDITY_FOR_TRADE = 1000.0   # min $1000 liquidity
MAX_SPREAD_FOR_TRADE = 0.06        # max 6% spread
MAX_SINGLE_TRADE_USD = 100.0       # hard cap per single trade
MAX_TOTAL_EXPOSURE_PCT = 0.50      # max 50% of bankroll in open trades


def check_market_health(market: dict) -> tuple:
    """
    Check if market is suitable for trading.
    Returns (ok: bool, reason: str)
    """
    if not market.get("is_active", True):
        return False, "Рынок закрыт"

    clob_ids = market.get("clob_token_ids") or []
    if not clob_ids:
        return False, "Нет CLOB token IDs (рынок не доступен для торговли)"

    liquidity = float(market.get("liquidity") or 0)
    if liquidity < MIN_LIQUIDITY_FOR_TRADE:
        return False, f"Ликвидность ${liquidity:,.0f} < минимум ${MIN_LIQUIDITY_FOR_TRADE:,.0f}"

    spread = float(market.get("spread") or 0)
    if spread > MAX_SPREAD_FOR_TRADE:
        return False, f"Спред {spread:.1%} слишком широкий (>{MAX_SPREAD_FOR_TRADE:.0%})"

    price = float(market.get("last_price_yes") or 0)
    if price < 0.02 or price > 0.98:
        return False, f"Цена {price:.2f} — рынок практически решён"

    return True, "OK"


def cap_position_size(size_usd: float, bankroll: float, invested: float) -> float:
    """
    Return position size after applying all caps.
    Never raises — always returns a safe number >= 0.
    """
    # 1. Hard cap per trade
    size_usd = min(size_usd, MAX_SINGLE_TRADE_USD)
    # 2. % of bankroll cap
    size_usd = min(size_usd, bankroll * MAX_POSITION_PCT)
    # 3. Don't exceed available funds
    available = bankroll - invested
    size_usd = min(size_usd, available)

    return max(0.0, round(size_usd, 2))


def check_position_limits(size_usd: float, bankroll: float, invested: float) -> tuple:
    """
    Check if position size passes all risk limits.
    Returns (ok: bool, reason: str)
    """
    available = bankroll - invested
    if size_usd <= 0:
        return False, "Размер позиции = 0"

    if available <= 1.0:
        return False, f"Недостаточно средств: доступно ${available:.2f}"

    if size_usd > available:
        return False, f"Размер ${size_usd:.2f} > доступно ${available:.2f}"

    exposure_after = (invested + size_usd) / bankroll if bankroll > 0 else 1.0
    if exposure_after > MAX_TOTAL_EXPOSURE_PCT:
        return (
            False,
            f"Общая экспозиция {exposure_after:.0%} > лимит {MAX_TOTAL_EXPOSURE_PCT:.0%}",
        )

    return True, "OK"


def get_token_id_for_side(market: dict, side: str) -> str | None:
    """
    Return the CLOB token ID for the given side (YES=index 0, NO=index 1).
    """
    clob_ids = market.get("clob_token_ids") or []
    if side == "YES" and len(clob_ids) > 0:
        return clob_ids[0]
    if side == "NO" and len(clob_ids) > 1:
        return clob_ids[1]
    return None
