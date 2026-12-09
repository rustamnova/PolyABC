"""
Post-trade self-calibration engine (OpenAI-powered).

Triggered after each batch of trade settlements. Analyzes recent performance,
detects systematic biases, and auto-updates trading_skills.json.

Key problems this engine addresses:
1. Probability mapping bias — bucket 50-60% WR near 0% signals p_final semantics bug
2. City-specific systematic errors
3. Calibration ROI vs live demo divergence
4. YES vs NO directional asymmetry

Trigger points:
  - After run_reconciliation() settles >= MIN_SETTLED_TRIGGER trades
  - Scheduled every SCHEDULED_INTERVAL_HOURS regardless

Flow:
  settle trades → post_trade_analyze() → OpenAI → JSON rules → apply to skills → notify admin
"""
import json
import re
from datetime import datetime, timezone

import aiohttp
from loguru import logger

from config import DEMO_USER_ID, OPENAI_API_KEY, OPENAI_MODEL, PAPER_BANKROLL
from db.database import get_pool

# Min new closed trades to trigger post-settle analysis
MIN_SETTLED_TRIGGER = 2
# Min time between analyses (seconds) — avoid spam
COOLDOWN_SECONDS = 3600  # 1 hour

_last_analysis_ts: float = 0.0


def _is_on_cooldown() -> bool:
    elapsed = datetime.now(timezone.utc).timestamp() - _last_analysis_ts
    return elapsed < COOLDOWN_SECONDS


async def _collect_analysis_data() -> dict:
    """Pull comprehensive data for AI analysis."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Recent closed demo trades with signal context
        trades = await conn.fetch(
            """
            SELECT
                pt.id, pt.side, pt.size_usd, pt.entry_price, pt.exit_price, pt.pnl,
                pt.opened_at, pt.closed_at,
                m.title,
                s.city, s.forecast_temp_c, s.temp_range, s.market_type,
                s.p_model, s.p_final, s.p_market, s.edge,
                s.n_models, s.uncertainty_c, s.days_ahead,
                s.ensemble_mode, s.execution_quality
            FROM paper_trades pt
            JOIN markets m ON m.market_id = pt.market_id
            LEFT JOIN LATERAL (
                SELECT * FROM signals
                WHERE market_id = pt.market_id AND created_at <= pt.opened_at
                ORDER BY created_at DESC LIMIT 1
            ) s ON TRUE
            WHERE pt.user_id = $1 AND pt.status = 'closed' AND pt.pnl IS NOT NULL
            ORDER BY pt.closed_at DESC
            LIMIT 60
            """,
            DEMO_USER_ID,
        )

        # Open positions context
        open_count = await conn.fetchval(
            "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND status='open'",
            DEMO_USER_ID,
        )
        open_unrealized = await conn.fetchval(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN side='YES' THEN size_usd * (current_price / entry_price - 1)
                    ELSE size_usd * ((1 - current_price) / (1 - entry_price) - 1)
                END
            ), 0)
            FROM paper_trades pt
            LEFT JOIN LATERAL (
                SELECT price FROM price_snapshots
                WHERE market_id = pt.market_id
                ORDER BY created_at DESC LIMIT 1
            ) ps ON TRUE
            WHERE pt.user_id=$1 AND pt.status='open'
            """,
            DEMO_USER_ID,
        ) if False else 0.0  # skip complex join, use 0

        # Portfolio
        portfolio = await conn.fetchrow(
            "SELECT bankroll, total_pnl, win_count, loss_count FROM portfolio WHERE user_id=$1",
            DEMO_USER_ID,
        )

        # Calibration bucket stats (last 14 days)
        cal_trades = await conn.fetch(
            """
            SELECT
                ct.side, ct.entry_price, ct.pnl, ct.status,
                s.p_final, s.p_model, s.p_market, s.edge,
                s.city, s.market_type
            FROM calibration_trades ct
            LEFT JOIN LATERAL (
                SELECT * FROM signals
                WHERE market_id = ct.market_id AND created_at <= ct.opened_at
                ORDER BY created_at DESC LIMIT 1
            ) s ON TRUE
            WHERE ct.status='closed' AND ct.pnl IS NOT NULL
              AND ct.opened_at > NOW() - INTERVAL '14 days'
            LIMIT 200
            """,
        )

        # City forecast accuracy
        city_biases = await conn.fetch(
            """
            SELECT
                city,
                COUNT(*) AS n,
                ROUND(AVG(actual_temp_c - model_forecast_c)::numeric, 2) AS mean_bias,
                ROUND(AVG(ABS(actual_temp_c - model_forecast_c))::numeric, 2) AS mae
            FROM forecast_calibration
            WHERE resolved_at > NOW() - INTERVAL '14 days'
            GROUP BY city
            HAVING COUNT(*) >= 2
            ORDER BY ABS(AVG(actual_temp_c - model_forecast_c)) DESC
            LIMIT 20
            """,
        )

    # Build bucket analysis from calibration trades
    buckets = {"50-60": {"n": 0, "wins": 0}, "60-70": {"n": 0, "wins": 0},
               "70-80": {"n": 0, "wins": 0}, "80-90": {"n": 0, "wins": 0},
               "90+": {"n": 0, "wins": 0}}

    for t in cal_trades:
        p_final = float(t["p_final"] or 0.5)
        side = t["side"]
        pnl = float(t["pnl"] or 0)
        # conviction: probability of the bet winning
        conviction = p_final if side == "YES" else (1.0 - p_final)
        win = pnl > 0
        b = None
        if 0.5 <= conviction < 0.6:
            b = "50-60"
        elif 0.6 <= conviction < 0.7:
            b = "60-70"
        elif 0.7 <= conviction < 0.8:
            b = "70-80"
        elif 0.8 <= conviction < 0.9:
            b = "80-90"
        elif conviction >= 0.9:
            b = "90+"
        if b:
            buckets[b]["n"] += 1
            if win:
                buckets[b]["wins"] += 1

    bucket_lines = []
    for name, d in buckets.items():
        if d["n"] > 0:
            wr = round(d["wins"] / d["n"] * 100, 1)
            bucket_lines.append(f"  {name}%: {d['n']} trades, WR={wr}%")

    # Build trade list
    trade_list = []
    for t in trades:
        p_m = float(t["p_model"]) if t["p_model"] else None
        p_f = float(t["p_final"]) if t["p_final"] else None
        p_mk = float(t["p_market"]) if t["p_market"] else None
        edge = float(t["edge"]) if t["edge"] else None
        pnl = float(t["pnl"] or 0)
        size = float(t["size_usd"] or 10)
        trade_list.append({
            "side": t["side"],
            "result": "WIN" if pnl > 0 else "LOSS",
            "pnl": round(pnl, 2),
            "roi_pct": round(pnl / size * 100, 1),
            "city": t["city"] or "",
            "market_type": t["market_type"] or "",
            "forecast_c": float(t["forecast_temp_c"]) if t["forecast_temp_c"] else None,
            "p_model": round(p_m, 3) if p_m else None,
            "p_final": round(p_f, 3) if p_f else None,
            "p_market": round(p_mk, 3) if p_mk else None,
            "edge": round(edge, 3) if edge else None,
            "n_models": t["n_models"],
            "uncertainty_c": float(t["uncertainty_c"]) if t["uncertainty_c"] else None,
            "days_ahead": t["days_ahead"],
            "execution": t["execution_quality"] or "",
            "ensemble": t["ensemble_mode"] or "",
        })

    wins = sum(1 for t in trade_list if t["result"] == "WIN")
    total = len(trade_list)

    portfolio_dict = dict(portfolio) if portfolio else {}
    equity = float(portfolio_dict.get("bankroll") or PAPER_BANKROLL)

    city_bias_list = [
        {
            "city": row["city"],
            "n": int(row["n"]),
            "mean_bias": float(row["mean_bias"]),  # positive = model underestimates
            "mae": float(row["mae"]),
        }
        for row in city_biases
    ]

    return {
        "trades": trade_list,
        "total": total,
        "wins": wins,
        "losses": total - wins,
        "win_rate": round(wins / total * 100, 1) if total else 0,
        "total_pnl": round(sum(t["pnl"] for t in trade_list), 2),
        "equity": round(equity, 2),
        "roi_pct": round((equity - PAPER_BANKROLL) / PAPER_BANKROLL * 100, 2),
        "open_positions": int(open_count or 0),
        "bucket_analysis": bucket_lines,
        "city_biases": city_bias_list,
    }


def _build_openai_prompt(data: dict) -> str:
    trades_json = json.dumps(data["trades"][:40], ensure_ascii=False, indent=2)
    bucket_text = "\n".join(data["bucket_analysis"]) if data["bucket_analysis"] else "  (no data yet)"
    city_text = json.dumps(data["city_biases"][:15], ensure_ascii=False)

    return f"""You are a trading strategy calibration expert for a Polymarket weather bot.

## Current Performance
- Equity: ${data['equity']:,.2f} (started $1,000)
- ROI: {data['roi_pct']:+.1f}%
- Demo trades: {data['total']} closed | WR={data['win_rate']}% | PnL={data['total_pnl']:+.2f}
- Open positions: {data['open_positions']}

## Confidence Bucket Analysis (calibration trades, 14d)
[bucket = model conviction for the bet side; ideal: higher bucket = higher WR]
{bucket_text}

## City Forecast Bias (METAR vs model, 14d)
[mean_bias = actual_temp - model_forecast; positive = model underestimates actual temp]
{city_text}

## Recent 40 Closed Demo Trades
{trades_json}

## Key Fields Explained
- p_model: ensemble weather model probability of YES outcome
- p_final: final blended probability (model + LLM adjustment) of YES outcome
- p_market: Polymarket implied YES probability
- edge: (p_final - p_market) — positive means we think YES is underpriced
- side: which side we bet (YES or NO)
- result: WIN/LOSS based on actual market resolution

## Known System Issues to Diagnose
1. **Probability bias**: If bucket 50-60% shows WR near 0-10%, it means when our model gives ~55% conviction, we're almost always wrong — the mapping may be systematically off
2. **YES vs NO asymmetry**: If all wins are NO and all losses are YES, YES bets should be blocked or require much higher edge
3. **City bias**: mean_bias > 1.5°C or < -1.5°C means we should apply correction to that city's forecast

## Your Task
Analyze the data and return calibration adjustments as JSON to auto-update the trading skills.

IMPORTANT RULES:
- city_temp_bias_c: correction applied to model forecast (negative = model overestimates, we subtract; positive = model underestimates, we add)
- Bias formula: if mean_bias is positive (model underestimates by X°C), set city_temp_bias_c[city] = +X (we'll add it to our forecast so our model no longer underestimates)
- min_edge_multiplier: per market type, minimum is 1.0, max 3.0
- yes_edge_multiplier: if YES trades consistently lose, set to 2.0-3.0 to require much higher edge
- max_days_ahead: 1 or 2 only (never 0 or 3+)
- min_n_models: typically 7-12; if wins only happen at 9+, set to 9
- uncertainty_max_c: 0 = disabled; set to 2.5-4.0 to filter high-uncertainty trades
- avoid_yes_below_price: skip YES bets if market price < this (typical: 0.03-0.10)

Return ONLY valid JSON (no markdown, no explanation):
{{
  "city_temp_bias_c": {{}},
  "min_edge_multiplier": {{"max_temp": 1.0, "min_temp": 1.0, "range_temp": 1.5}},
  "yes_edge_multiplier": 1.0,
  "avoid_yes_below_price": 0.05,
  "max_days_ahead": 2,
  "uncertainty_max_c": 0.0,
  "min_n_models": 7,
  "llm_summary": "2-3 sentence summary of key findings and what was adjusted"
}}"""


async def _call_openai(prompt: str) -> str | None:
    """Call OpenAI GPT with the calibration prompt."""
    if not OPENAI_API_KEY:
        logger.warning("post_trade_analyzer: OPENAI_API_KEY not set")
        return None

    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": OPENAI_MODEL,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a quantitative trading strategy calibration expert. Return only valid JSON when asked.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": 1000,
                    "temperature": 0.1,
                },
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]
                else:
                    err = await resp.text()
                    logger.warning(f"OpenAI calibration error {resp.status}: {err[:200]}")
    except Exception as exc:
        logger.warning(f"OpenAI calibration call failed: {exc}")
    return None


def _parse_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{[\s\S]+\}", text)
        if match:
            try:
                return json.loads(match.group())
            except Exception:
                pass
    return None


def _validate_and_merge_rules(parsed: dict, current_rules: dict) -> dict:
    """Validate AI output and merge with current skills rules.

    city_temp_bias_c is intentionally excluded here — it is managed exclusively
    by data-driven update_city_biases_from_calibration() to prevent LLM sign flips.
    """
    from services.skills_system import DEFAULT_SKILLS, _validate_rules
    validated = _validate_rules(parsed)

    # Preserve existing data-driven city biases; discard any LLM suggestions
    validated["city_temp_bias_c"] = dict(current_rules.get("city_temp_bias_c", {}))

    return validated


async def _save_skills_with_rules(rules: dict, summary: str, data: dict) -> None:
    """Save updated rules to trading_skills.json."""
    from services.skills_system import load_skills, save_skills

    current = load_skills()
    new_version = current.get("version", 0) + 1
    skills = {
        **current,
        "version": new_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trades_analyzed": data["total"],
        "rules": rules,
        "llm_summary": summary,
        "performance": {
            "total_trades": data["total"],
            "wins": data["wins"],
            "losses": data["losses"],
            "win_rate": data["win_rate"],
            "total_pnl": data["total_pnl"],
            "roi_pct": data["roi_pct"],
        },
        "post_trade_calibrated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_skills(skills)
    logger.info(f"Post-trade calibration saved: v{new_version} | {summary[:80]}")


async def _log_to_db(trigger: str, equity: float, roi_pct: float, analysis: str) -> None:
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_calibration_log (trigger_reason, equity, roi_3d_pct, analysis_text, created_at)
                VALUES ($1, $2, $3, $4, NOW())
                """,
                trigger, equity, roi_pct, analysis,
            )
    except Exception as exc:
        logger.warning(f"Failed to log calibration to DB: {exc}")


async def run_post_trade_analysis(
    settled_count: int = 0,
    force: bool = False,
) -> dict:
    """
    Main entry point — call after trade settlement.

    settled_count: number of trades just settled (to decide if worth analyzing)
    force: bypass cooldown and minimum trade checks
    """
    global _last_analysis_ts

    if not force:
        if settled_count < MIN_SETTLED_TRIGGER:
            return {"triggered": False, "reason": f"only {settled_count} trades settled"}
        if _is_on_cooldown():
            return {"triggered": False, "reason": "cooldown active"}

    logger.info(f"Post-trade calibration triggered: settled={settled_count} force={force}")

    data = await _collect_analysis_data()
    if data["total"] < 3:
        return {"triggered": False, "reason": "not enough closed trades for analysis"}

    prompt = _build_openai_prompt(data)
    raw = await _call_openai(prompt)

    if not raw:
        logger.warning("Post-trade calibration: OpenAI returned nothing")
        return {"triggered": True, "reason": "openai_failed", "analysis": None}

    parsed = _parse_json(raw)
    if not parsed:
        logger.warning(f"Post-trade calibration: unparseable JSON: {raw[:200]}")
        return {"triggered": True, "reason": "parse_failed", "raw": raw[:500]}

    from services.skills_system import load_skills
    current = load_skills()
    current_rules = current.get("rules", {})

    rules = _validate_and_merge_rules(parsed, current_rules)
    summary = str(parsed.get("llm_summary", "Auto-calibration applied."))

    await _save_skills_with_rules(rules, summary, data)
    await _log_to_db(
        trigger=f"post_trade_{settled_count}",
        equity=data["equity"],
        roi_pct=data["roi_pct"],
        analysis=raw[:2000],
    )

    _last_analysis_ts = datetime.now(timezone.utc).timestamp()

    return {
        "triggered": True,
        "version": current.get("version", 0) + 1,
        "trades_analyzed": data["total"],
        "win_rate": data["win_rate"],
        "summary": summary,
        "rules_applied": rules,
    }
