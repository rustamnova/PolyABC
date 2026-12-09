"""
LLM analyst — DeepSeek primary, OpenAI fallback.
Supports quick (market data only) and deep (market + news context) modes.
Probability combining: logit ensemble (market 60% + LLM 40%) per ABC spec.
"""
import json
from datetime import datetime
import math
import time
from typing import Optional, List, Dict, Any
import aiohttp
from loguru import logger
from config import (
    DEEPSEEK_API_KEY,
    DEEPSEEK_MODEL,
    OPENAI_API_KEY,
    OPENAI_MODEL,
    XAI_API_KEY,
    XAI_MODEL,
)

DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
XAI_URL = "https://api.x.ai/v1/chat/completions"

TIMEOUT = aiohttp.ClientTimeout(total=90)

# Logit ensemble weights (per spec: 60% market, 40% model)
MARKET_WEIGHT = 0.60
MODEL_WEIGHT = 0.40


def _logit(p: float) -> float:
    """Convert probability to log-odds."""
    p = max(0.01, min(0.99, p))
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    """Convert log-odds to probability."""
    return 1 / (1 + math.exp(-x))


def combine_probabilities(p_market: float, p_model: float) -> float:
    """
    Logit ensemble: p_final = sigmoid(0.6 * logit(p_market) + 0.4 * logit(p_model))
    This is Bayesian combination in log-odds space.
    """
    logit_market = _logit(p_market)
    logit_model = _logit(p_model)
    logit_final = MARKET_WEIGHT * logit_market + MODEL_WEIGHT * logit_model
    return _sigmoid(logit_final)


def confidence_interval(p_final: float, confidence_level: str) -> tuple:
    """Approximate confidence interval based on p_final and confidence level."""
    widths = {"high": 0.05, "medium": 0.10, "low": 0.18}
    half = widths.get(confidence_level, 0.12)
    return (max(0.01, p_final - half), min(0.99, p_final + half))


async def _call_llm(messages: list, model: str, api_url: str, api_key: str) -> Optional[str]:
    if not api_key:
        return None
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 1000}
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as sess:
            async with sess.post(api_url, headers=headers, json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]
                else:
                    text = await resp.text()
                    logger.warning(f"LLM API {resp.status}: {text[:200]}")
                    return None
    except Exception as e:
        logger.error(f"LLM call error: {e}")
        return None


def _build_quick_prompt(market: dict) -> tuple:
    """Build quick analysis prompt (no news context)."""
    title = market.get("title", "Unknown")
    description = market.get("description", "")
    category = market.get("category", "")
    end_date = str(market.get("end_date", "TBD"))
    p_market = float(market.get("last_price_yes") or 0.5)
    liquidity = float(market.get("liquidity") or 0)
    volume_24h = float(market.get("volume_24h") or 0)

    system = (
        "You are a prediction market analyst. Analyze the given market and estimate "
        "the probability of the YES outcome. Be objective and data-driven. "
        "Consider base rates, current market price as a signal, and any relevant context. "
        "Respond in JSON format only."
    )

    user = f"""Market: {title}
Category: {category}
Description: {description[:500] if description else 'N/A'}
Resolution date: {end_date}
Current market price (YES): {p_market:.3f} (crowd implied probability)
Liquidity: ${liquidity:,.0f}
Volume 24h: ${volume_24h:,.0f}

Provide analysis in this exact JSON format:
{{
  "p_model": <float 0.01-0.99, your independent probability estimate for YES>,
  "confidence": <"low"|"medium"|"high">,
  "summary": "<2-3 sentence analysis>",
  "pros": ["<reason for YES 1>", "<reason for YES 2>"],
  "cons": ["<reason for NO 1>", "<reason for NO 2>"],
  "key_facts": ["<key fact 1>", "<key fact 2>", "<key fact 3>"],
  "rationale": "<brief explanation of your estimate vs market price>"
}}"""

    return system, user


def _build_deep_prompt(market: dict, news_context: str) -> tuple:
    """Build deep analysis prompt with news context."""
    title = market.get("title", "Unknown")
    description = market.get("description", "")
    category = market.get("category", "")
    end_date = str(market.get("end_date", "TBD"))
    p_market = float(market.get("last_price_yes") or 0.5)
    liquidity = float(market.get("liquidity") or 0)
    volume_24h = float(market.get("volume_24h") or 0)

    system = (
        "You are an expert prediction market analyst with deep knowledge of global events, "
        "statistics, and probability theory. You have access to recent news about this market. "
        "Apply proper calibration and Bayesian reasoning. Do NOT just echo the market price — "
        "form your own independent estimate based on the evidence. "
        "Respond in JSON format only."
    )

    user = f"""Market: {title}
Category: {category}
Description: {description[:800] if description else 'N/A'}
Resolution date: {end_date}
Current market price (YES): {p_market:.3f} (crowd implied probability)
Liquidity: ${liquidity:,.0f} | Volume 24h: ${volume_24h:,.0f}

RECENT NEWS CONTEXT:
{news_context}

Perform a deep analysis considering:
1. Evidence from the news articles above
2. Historical base rates for similar events
3. Current market signals and momentum
4. Key risk factors and information asymmetry
5. Potential market biases

Provide analysis in this exact JSON format:
{{
  "p_model": <float 0.01-0.99, your independent probability estimate for YES>,
  "confidence": <"low"|"medium"|"high">,
  "summary": "<3-4 sentence analysis incorporating news context>",
  "pros": ["<evidence-based reason for YES 1>", "<reason 2>", "<reason 3>"],
  "cons": ["<evidence-based reason for NO 1>", "<reason 2>", "<reason 3>"],
  "key_facts": ["<key fact from news 1>", "<key fact 2>", "<key fact 3>", "<key fact 4>"],
  "rationale": "<explanation of how news changes your estimate vs market price>"
}}"""

    return system, user


async def analyze_market(market: dict, mode: str = "quick",
                         news_articles: Optional[List[Dict]] = None) -> dict:
    """
    Analyze a Polymarket market using LLM.

    Args:
        market: Market data dict
        mode: "quick" or "deep"
        news_articles: Pre-fetched news articles (for deep mode)

    Returns dict with:
        p_model, p_market, p_final, confidence_interval,
        summary, pros, cons, key_facts, model_used, processing_ms,
        news_count, sources
    """
    t0 = time.time()

    p_market = float(market.get("last_price_yes") or 0.5)

    # Build prompt based on mode
    if mode == "deep" and news_articles:
        from data.news_search import format_news_for_prompt
        news_context = format_news_for_prompt(news_articles, max_articles=6)
        system, user = _build_deep_prompt(market, news_context)
    else:
        system, user = _build_quick_prompt(market)
        news_articles = []

    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]

    # Try DeepSeek first, then OpenAI, then xAI fallback
    response = None
    model_used = None

    if DEEPSEEK_API_KEY:
        response = await _call_llm(messages, DEEPSEEK_MODEL, DEEPSEEK_URL, DEEPSEEK_API_KEY)
        if response:
            model_used = DEEPSEEK_MODEL

    if not response and OPENAI_API_KEY:
        response = await _call_llm(messages, OPENAI_MODEL, OPENAI_URL, OPENAI_API_KEY)
        if response:
            model_used = OPENAI_MODEL

    if not response and XAI_API_KEY:
        response = await _call_llm(messages, XAI_MODEL, XAI_URL, XAI_API_KEY)
        if response:
            model_used = XAI_MODEL

    processing_ms = int((time.time() - t0) * 1000)

    if not response:
        logger.warning(f"No LLM response for {market.get('title', '?')}")
        return _stub_result(p_market, news_articles, processing_ms)

    # Parse JSON response
    try:
        text = response.strip()
        if "```" in text:
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        result = json.loads(text.strip())

        # Clamp p_model
        p_model = float(result.get("p_model", p_market))
        p_model = max(0.01, min(0.99, p_model))

        # Combine probabilities: logit ensemble
        p_final = combine_probabilities(p_market, p_model)

        # Confidence interval
        conf_level = result.get("confidence", "medium")
        ci_low, ci_high = confidence_interval(p_final, conf_level)

        # Sources from news
        sources = [
            {"name": a.get("source", "Unknown"), "url": a.get("url", ""), "title": a.get("title", "")}
            for a in (news_articles or [])[:5]
        ]

        return {
            "p_model": p_model,
            "p_market": p_market,
            "p_final": p_final,
            "confidence": conf_level,
            "confidence_interval": [ci_low, ci_high],
            "summary": result.get("summary", ""),
            "pros": result.get("pros", []),
            "cons": result.get("cons", []),
            "key_facts": result.get("key_facts", []),
            "rationale": result.get("rationale", ""),
            "model_used": model_used,
            "processing_ms": processing_ms,
            "news_count": len(news_articles or []),
            "sources": sources,
        }

    except Exception as e:
        logger.error(f"Failed to parse LLM response: {e}\nResponse: {response[:300]}")
        return _stub_result(p_market, news_articles, processing_ms)


def _stub_result(p_market: float, news_articles: list, processing_ms: int) -> dict:
    p_final = combine_probabilities(p_market, p_market)  # No update = stays near market
    ci_low, ci_high = confidence_interval(p_final, "low")
    sources = [
        {"name": a.get("source", "Unknown"), "url": a.get("url", ""), "title": a.get("title", "")}
        for a in (news_articles or [])[:5]
    ]
    return {
        "p_model": p_market,
        "p_market": p_market,
        "p_final": p_final,
        "confidence": "low",
        "confidence_interval": [ci_low, ci_high],
        "summary": "LLM analysis unavailable. Using market price as estimate.",
        "pros": [],
        "cons": [],
        "key_facts": [],
        "rationale": "",
        "model_used": "stub",
        "processing_ms": processing_ms,
        "news_count": len(news_articles or []),
        "sources": sources,
    }


async def get_llm_weather_probability(
    city: str,
    target_date: datetime,
    forecast_temp_c: float,
    uncertainty_c: float,
    lower_bound,
    upper_bound,
    market_type: str,
    p_market: float,
    p_model: float,
) -> Optional[float]:
    """
    Ask LLM to estimate the probability that the weather condition resolves YES.
    Returns float in [0.01, 0.99] or None on failure.

    Used as a third signal in the ensemble: p_final = combine(p_model, p_llm).
    DeepSeek primary → Grok fallback → None.
    """
    lb = f"{lower_bound}°C" if lower_bound is not None else "-∞"
    ub = f"{upper_bound}°C" if upper_bound is not None else "+∞"

    prompt = f"""You are a meteorology expert helping calibrate a weather prediction model.

Market: Will the {market_type.replace("_", " ")} in {city.title()} be between {lb} and {ub} on {target_date.strftime("%B %d, %Y")}?

Data:
- Ensemble forecast: {forecast_temp_c}°C ± {uncertainty_c}°C
- Market implied probability (YES): {p_market:.1%}
- Statistical model probability (YES): {p_model:.1%}

Based on typical weather patterns for {city.title()} in {target_date.strftime("%B")} and the forecast data, what is your probability estimate that the condition resolves YES?

Reply with ONLY a number between 0 and 1 (e.g. 0.72). No explanation."""

    messages = [{"role": "user", "content": prompt}]

    # Try DeepSeek first (cheaper)
    response = await _call_llm(messages, DEEPSEEK_MODEL, DEEPSEEK_URL, DEEPSEEK_API_KEY)

    # Fallback to Grok
    if response is None:
        response = await _call_llm(messages, XAI_MODEL, XAI_URL, XAI_API_KEY)

    if response is None:
        return None

    try:
        # Parse the probability from response
        import re
        match = re.search(r"0\.\d+|1\.0+|0\.0+", response.strip())
        if match:
            p = float(match.group())
            return max(0.02, min(0.98, p))
    except Exception:
        pass
    return None
