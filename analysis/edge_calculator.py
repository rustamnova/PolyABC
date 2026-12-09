"""
Edge detection and Kelly criterion calculator
"""
from typing import Optional
import numpy as np
from config import EDGE_THRESHOLD, KELLY_FRACTION, MAX_POSITION_PCT, PAPER_BANKROLL


def compute_market_probability(market: dict) -> float:
    """Extract implied probability from market data"""
    # Priority: bestBid/bestAsk mid > lastTradePrice > outcomePrices
    best_bid = market.get("best_bid")
    best_ask = market.get("best_ask")

    if best_bid is not None and best_ask is not None:
        mid = (float(best_bid) + float(best_ask)) / 2
        return max(0.01, min(0.99, mid))

    last = market.get("last_price_yes")
    if last is not None:
        return max(0.01, min(0.99, float(last)))

    outcomes = market.get("outcome_prices", [])
    if outcomes and outcomes[0] is not None:
        return max(0.01, min(0.99, float(outcomes[0])))

    return 0.5


def combine_probabilities(p_market: float, p_model: float,
                          confidence: str = "medium",
                          liquidity: float = 0) -> float:
    """
    Bayesian combination of market and model probabilities.
    Market has more weight when liquid and well-established.
    """
    # Weight based on confidence
    confidence_weight = {"low": 0.2, "medium": 0.4, "high": 0.6}.get(confidence, 0.4)

    # Liquidity factor: more liquid = trust market more
    liq_factor = min(1.0, liquidity / 10000)
    market_weight = 0.5 + liq_factor * 0.3

    model_weight = confidence_weight * (1 - market_weight * 0.5)

    # Logit-space combination
    logit_market = np.log(p_market / (1 - p_market))
    logit_model = np.log(p_model / (1 - p_model))

    total_weight = market_weight + model_weight
    logit_combined = (market_weight * logit_market + model_weight * logit_model) / total_weight

    p_final = 1 / (1 + np.exp(-logit_combined))
    return float(max(0.01, min(0.99, p_final)))


def calculate_edge(p_market: float, p_final: float, side: str = "YES") -> float:
    """Calculate edge for a given side"""
    if side == "YES":
        return p_final - p_market
    else:
        # Edge for NO side
        return (1 - p_final) - (1 - p_market)


def calculate_kelly_bet(
    p_win: float,
    price: float,
    bankroll: float,
    kelly_fraction: float = KELLY_FRACTION,
    max_pct: float = MAX_POSITION_PCT,
) -> float:
    """
    Calculate position size using fractional Kelly criterion.
    p_win: our probability of winning
    price: market price (cost per $1 payoff)
    Returns bet size in USD
    """
    if price <= 0 or price >= 1:
        return 0.0

    # Kelly formula: f = (p - q/b) where b = (1/price - 1), q = 1-p
    b = (1.0 / price) - 1  # net odds
    q = 1 - p_win
    kelly_full = (p_win * b - q) / b

    if kelly_full <= 0:
        return 0.0

    kelly_frac = kelly_full * kelly_fraction
    kelly_frac = min(kelly_frac, max_pct)

    return round(bankroll * kelly_frac, 2)


def evaluate_signal(
    market: dict,
    p_model: float,
    confidence: str = "medium",
    bankroll: float = PAPER_BANKROLL,
) -> dict:
    """
    Full signal evaluation for a market.
    Returns recommendation dict.
    """
    p_market = compute_market_probability(market)
    liquidity = float(market.get("liquidity") or 0)

    p_final = combine_probabilities(p_market, p_model, confidence, liquidity)

    edge_yes = calculate_edge(p_market, p_final, "YES")
    edge_no = calculate_edge(p_market, p_final, "NO")

    # Determine best side and edge
    if abs(edge_yes) >= abs(edge_no):
        edge = edge_yes
        side = "YES"
        price = p_market
    else:
        edge = edge_no
        side = "NO"
        price = 1 - p_market

    # Determine advice
    if abs(edge) < EDGE_THRESHOLD:
        advice = "HOLD"
        kelly = 0.0
        position_usd = 0.0
    elif confidence == "low" and abs(edge) < EDGE_THRESHOLD * 1.5:
        advice = "HOLD"
        kelly = 0.0
        position_usd = 0.0
    elif edge > 0:
        advice = f"BUY_{side}"
        kelly = calculate_kelly_bet(p_final if side == "YES" else 1 - p_final,
                                    price, bankroll)
        position_usd = kelly
    else:
        advice = "AVOID"
        kelly = 0.0
        position_usd = 0.0

    spread = float(market.get("spread") or 0)
    risk_score = min(1.0, (spread * 10 + (1 - min(1, liquidity / 5000)) * 0.5))

    return {
        "p_market": round(p_market, 4),
        "p_model": round(p_model, 4),
        "p_final": round(p_final, 4),
        "edge": round(edge, 4),
        "side": side,
        "advice": advice,
        "kelly_fraction": round(kelly / bankroll, 4) if bankroll > 0 else 0,
        "position_usd": round(position_usd, 2),
        "risk_score": round(risk_score, 2),
    }


def format_signal_text(market: dict, signal: dict) -> str:
    """Format signal as readable text"""
    advice_emoji = {
        "BUY_YES": "🟢",
        "BUY_NO": "🔴",
        "HOLD": "⏸",
        "AVOID": "⛔",
    }.get(signal["advice"], "❓")

    edge_pct = signal["edge"] * 100
    edge_sign = "+" if edge_pct > 0 else ""

    lines = [
        f"{advice_emoji} <b>{signal['advice']}</b>",
        f"",
        f"📊 <b>Рынок:</b> {market.get('title', 'Unknown')[:80]}",
        f"🏷 Категория: {market.get('category', 'N/A')}",
        f"💧 Ликвидность: ${float(market.get('liquidity') or 0):,.0f}",
        f"",
        f"📈 <b>Вероятности:</b>",
        f"  Рынок (YES): {signal['p_market']:.1%}",
        f"  Модель (YES): {signal['p_model']:.1%}",
        f"  Итог (YES): {signal['p_final']:.1%}",
        f"",
        f"⚡ <b>Edge:</b> {edge_sign}{edge_pct:.1f}%",
        f"🎯 <b>Kelly ставка:</b> ${signal['position_usd']:.2f}",
        f"⚠️ Риск-скор: {signal['risk_score']:.2f}/1.0",
    ]

    end_date = market.get("end_date")
    if end_date:
        lines.append(f"📅 Закрытие: {str(end_date)[:10]}")

    return "\n".join(lines)
