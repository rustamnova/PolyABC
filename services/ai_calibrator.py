"""
AI-powered strategy calibration.

Analyzes demo portfolio performance, detects drawdowns, and queries
DeepSeek / Grok for actionable strategy improvements.
After analysis, extracts structured recommendations and writes them to trading_skills.json.
"""
import json
from datetime import datetime
from pathlib import Path

from loguru import logger

from config import DEEPSEEK_API_KEY, DEMO_USER_ID, OPENAI_API_KEY, OPENAI_MODEL, PAPER_BANKROLL, XAI_API_KEY
from db.database import get_pool

SKILLS_FILE = Path(__file__).resolve().parents[1] / "trading_skills.json"

DRAWDOWN_TRIGGER_PCT = 5.0
WEEKLY_REVIEW = True


async def _fetch_performance_data() -> dict:
    """Gather recent performance for AI analysis."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        portfolio = await conn.fetchrow(
            "SELECT * FROM portfolio WHERE user_id=$1",
            DEMO_USER_ID,
        )
        recent_trades = await conn.fetch(
            """
            SELECT
                t.side,
                t.size_usd,
                t.entry_price,
                t.exit_price,
                t.pnl,
                t.opened_at,
                t.closed_at,
                m.title
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            WHERE t.user_id=$1 AND t.status='closed'
            ORDER BY t.closed_at DESC
            LIMIT 30
            """,
            DEMO_USER_ID,
        )
        open_trades = await conn.fetchval(
            "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND status='open'",
            DEMO_USER_ID,
        )
        pnl_3d = await conn.fetchval(
            """
            SELECT COALESCE(SUM(pnl), 0)
            FROM paper_trades
            WHERE user_id=$1
              AND status='closed'
              AND closed_at > NOW() - INTERVAL '3 days'
            """,
            DEMO_USER_ID,
        )
        pnl_7d = await conn.fetchval(
            """
            SELECT COALESCE(SUM(pnl), 0)
            FROM paper_trades
            WHERE user_id=$1
              AND status='closed'
              AND closed_at > NOW() - INTERVAL '7 days'
            """,
            DEMO_USER_ID,
        )
        cal_stats = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE status='closed') AS closed,
                SUM(pnl) FILTER (WHERE status='closed') AS total_pnl,
                AVG(ABS(edge)) AS avg_edge
            FROM calibration_trades
            WHERE opened_at > NOW() - INTERVAL '7 days'
            """
        )

    trades_list = [
        {
            "title": row["title"][:60],
            "side": row["side"],
            "size_usd": float(row["size_usd"]),
            "entry_price": float(row["entry_price"]),
            "pnl": float(row["pnl"] or 0),
            "roi_pct": round(float(row["pnl"] or 0) / float(row["size_usd"]) * 100, 1)
            if row["size_usd"]
            else 0,
        }
        for row in recent_trades
    ]

    equity = float(portfolio["bankroll"]) if portfolio else PAPER_BANKROLL
    roi_total = (equity - PAPER_BANKROLL) / PAPER_BANKROLL * 100

    return {
        "equity": round(equity, 2),
        "roi_total_pct": round(roi_total, 2),
        "pnl_3d": float(pnl_3d or 0),
        "pnl_7d": float(pnl_7d or 0),
        "open_positions": int(open_trades or 0),
        "recent_trades": trades_list,
        "cal_closed_7d": int(cal_stats["closed"] or 0),
        "cal_pnl_7d": float(cal_stats["total_pnl"] or 0),
        "cal_avg_edge_pct": round(float(cal_stats["avg_edge"] or 0) * 100, 1),
    }


def _build_prompt(data: dict) -> str:
    trades_json = json.dumps(data["recent_trades"][:20], ensure_ascii=False, indent=2)
    return f"""Ты анализируешь торговую стратегию погодного бота на Polymarket.

Текущее состояние демо-портфеля:
- Стартовый баланс: ${PAPER_BANKROLL:,.2f}
- Текущий баланс: ${data['equity']}
- Общий ROI: {data['roi_total_pct']:+.1f}%
- PnL за 3 дня: ${data['pnl_3d']:+.2f}
- PnL за 7 дней: ${data['pnl_7d']:+.2f}
- Открытых позиций: {data['open_positions']}

Калибровка за 7 дней:
- Закрытых сделок: {data['cal_closed_7d']}
- PnL: ${data['cal_pnl_7d']:+.2f}
- Средний edge: {data['cal_avg_edge_pct']:.1f}%

Последние 20 закрытых demo-сделок (JSON):
{trades_json}

Стратегия торгует температурные рынки, используя:
1. Мульти-источниковый ансамбль погоды
2. METAR/nowcasting для ближних рынков
3. Fee-aware sizing
4. Settlement source конкретного рынка

Дай ответ на русском языке и верни:
1. Повторяющиеся паттерны выигрышей и убытков
2. Где модель системно ошибается по диапазонам температуры
3. Какие параметры нужно скорректировать прямо сейчас
4. Какие типы рынков лучше пропускать
5. Одно короткое резюме для Telegram

Пиши коротко, предметно и без воды."""


async def save_ai_calibration_log(
    trigger_reason: str,
    equity: float,
    roi_pct: float,
    analysis_text: str,
) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO ai_calibration_log (trigger_reason, equity, roi_3d_pct, analysis_text, created_at)
            VALUES ($1, $2, $3, $4, NOW())
            """,
            trigger_reason,
            equity,
            roi_pct,
            analysis_text,
        )



async def _call_openai(prompt: str) -> str | None:
    """Call OpenAI for AI calibration analysis."""
    if not OPENAI_API_KEY:
        return None
    import aiohttp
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
                        {"role": "system", "content": "You are a quantitative trading strategy calibration expert analyzing a Polymarket weather bot."},
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": 700,
                    "temperature": 0.2,
                },
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]
                else:
                    err = await resp.text()
                    logger.warning(f"OpenAI ai_calibration error {resp.status}: {err[:100]}")
    except Exception as exc:
        logger.warning(f"OpenAI ai_calibration call failed: {exc}")
    return None

async def _call_deepseek(prompt: str) -> str | None:
    if not DEEPSEEK_API_KEY:
        return None

    import aiohttp

    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                "https://api.deepseek.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 600,
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]
    except Exception as exc:
        logger.warning(f"DeepSeek calibration call failed: {exc}")
    return None


async def _call_grok(prompt: str) -> str | None:
    if not XAI_API_KEY:
        return None

    import aiohttp

    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(
                "https://api.x.ai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {XAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "grok-3-mini",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 600,
                },
                timeout=aiohttp.ClientTimeout(total=40),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return data["choices"][0]["message"]["content"]
    except Exception as exc:
        logger.warning(f"Grok calibration call failed: {exc}")
    return None


async def run_ai_calibration() -> dict:
    """
    Run AI calibration analysis.
    Triggers on drawdown > 5% over 3 days or weekly on Monday.
    """
    data = await _fetch_performance_data()
    if not data:
        return {"triggered": False, "reason": "no data"}

    equity = data["equity"]
    pnl_3d = data["pnl_3d"]
    roi_3d_pct = pnl_3d / PAPER_BANKROLL * 100

    drawdown_triggered = roi_3d_pct < -DRAWDOWN_TRIGGER_PCT
    trigger_reason = "drawdown" if drawdown_triggered else "scheduled_12h"
    logger.info(f"AI calibration running ({trigger_reason}): roi_3d={roi_3d_pct:.1f}%")

    prompt = _build_prompt(data)
    analysis = await _call_openai(prompt) or await _call_deepseek(prompt) or await _call_grok(prompt)
    if not analysis:
        return {"triggered": True, "reason": trigger_reason, "analysis": None}

    await save_ai_calibration_log(
        trigger_reason=trigger_reason,
        equity=equity,
        roi_pct=roi_3d_pct,
        analysis_text=analysis,
    )

    applied = await _apply_calibration_recommendations(analysis)

    return {
        "triggered": True,
        "reason": trigger_reason,
        "equity": equity,
        "roi_3d_pct": roi_3d_pct,
        "analysis": analysis,
        "applied": applied,
    }


def _build_extraction_prompt(analysis_text: str) -> str:
    return f"""На основе следующего анализа торговой стратегии извлеки структурированные рекомендации.

Анализ:
{analysis_text}

Верни ТОЛЬКО валидный JSON (без пояснений, без markdown):
{{
  "cities_to_pause": ["city1"],
  "cities_to_resume": ["city2"],
  "uncertainty_max_c": null,
  "min_n_models": null,
  "yes_edge_multiplier": null,
  "min_edge_multiplier_max_temp": null,
  "notes": "краткое описание"
}}

Правила:
- cities_to_pause: города явно убыточные/проблемные (lowercase, английский). [] если нет.
- cities_to_resume: города которые стоит разблокировать если сейчас в паузе. [] если нет.
- uncertainty_max_c: новый порог неопределённости °C (float) или null если без изменений.
- min_n_models: минимум моделей для сигнала (int) или null если без изменений.
- yes_edge_multiplier: множитель edge для YES-позиций (float, обычно 2.0-4.0) или null.
- min_edge_multiplier_max_temp: множитель min_edge для max_temp рынков (float, 0.8-2.0) или null.
- notes: 1-2 предложения что и почему изменено.
- Только JSON, ничего лишнего."""


async def _apply_calibration_recommendations(analysis_text: str) -> dict:
    """Extract actionable params from AI analysis and apply to trading_skills.json."""
    prompt = _build_extraction_prompt(analysis_text)
    raw = await _call_openai(prompt) or await _call_deepseek(prompt) or await _call_grok(prompt)
    if not raw:
        logger.warning("_apply_calibration_recommendations: no LLM response")
        return {}

    # Extract JSON from response (strip possible markdown fences)
    text = raw.strip()
    if "```" in text:
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("{"):
                text = text[text.index("{"):]
                break
    try:
        rec = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError) as e:
        logger.warning(f"_apply_calibration_recommendations: JSON parse error: {e} | raw={text[:200]}")
        return {}

    cities_to_pause = [c.lower().strip() for c in rec.get("cities_to_pause", []) if c]
    cities_to_resume = [c.lower().strip() for c in rec.get("cities_to_resume", []) if c]
    notes = rec.get("notes", "")
    changes = {}

    # Read current skills
    try:
        skills = json.loads(SKILLS_FILE.read_text()) if SKILLS_FILE.exists() else {}
    except Exception as e:
        logger.error(f"_apply_calibration_recommendations: read skills error: {e}")
        return {}

    rules = skills.setdefault("rules", {})

    # Paused cities: add new, remove resumed
    existing = [c.lower() for c in rules.get("paused_cities", [])]
    added = [c for c in cities_to_pause if c not in existing]
    removed = [c for c in cities_to_resume if c in existing]
    new_paused = [c for c in existing + added if c not in removed]
    if added or removed:
        rules["paused_cities"] = new_paused
        changes["cities_paused"] = added
        changes["cities_resumed"] = removed

    # uncertainty_max_c
    unc = rec.get("uncertainty_max_c")
    if unc is not None:
        try:
            val = float(unc)
            if 1.5 <= val <= 6.0:  # safety bounds
                old_val = rules.get("uncertainty_max_c")
                rules["uncertainty_max_c"] = round(val, 1)
                changes["uncertainty_max_c"] = f"{old_val} -> {val}"
        except (TypeError, ValueError):
            pass

    # min_n_models
    nm = rec.get("min_n_models")
    if nm is not None:
        try:
            val = int(nm)
            if 5 <= val <= 20:  # safety bounds
                old_val = rules.get("min_n_models")
                rules["min_n_models"] = val
                changes["min_n_models"] = f"{old_val} -> {val}"
        except (TypeError, ValueError):
            pass

    # yes_edge_multiplier
    yem = rec.get("yes_edge_multiplier")
    if yem is not None:
        try:
            val = float(yem)
            if 1.5 <= val <= 6.0:  # safety bounds
                old_val = rules.get("yes_edge_multiplier")
                rules["yes_edge_multiplier"] = round(val, 1)
                changes["yes_edge_multiplier"] = f"{old_val} -> {val}"
        except (TypeError, ValueError):
            pass

    # min_edge_multiplier for max_temp
    mem = rec.get("min_edge_multiplier_max_temp")
    if mem is not None:
        try:
            val = float(mem)
            if 0.7 <= val <= 3.0:  # safety bounds
                em = rules.setdefault("min_edge_multiplier", {})
                old_val = em.get("max_temp")
                em["max_temp"] = round(val, 1)
                changes["min_edge_multiplier_max_temp"] = f"{old_val} -> {val}"
        except (TypeError, ValueError):
            pass

    if not changes:
        logger.info(f"AI calibration: no parameter changes. Notes: {notes}")
        return {"changes": {}, "notes": notes}

    skills["calibration_notes"] = notes
    skills["calibration_applied_at"] = datetime.utcnow().isoformat()

    try:
        tmp = SKILLS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(skills, ensure_ascii=False, indent=2))
        tmp.rename(SKILLS_FILE)
        logger.info(f"AI calibration applied: {changes}. Notes: {notes}")
    except Exception as e:
        logger.error(f"_apply_calibration_recommendations: write skills error: {e}")
        return {}

    return {"changes": changes, "notes": notes}
