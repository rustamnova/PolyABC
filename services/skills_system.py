"""
Trading Skills System — learns from closed trades via LLM pattern analysis.

Inspired by NousResearch/hermes-agent skills mechanism.
After enough closed trades, extracts trading rules into trading_skills.json.
The next scan reads this file and applies learned adjustments automatically.

Lifecycle:
  closed trades (DB) → analyze_and_update_skills() → trading_skills.json
                                                              ↓
  weather_analyzer.py ← load_skills() reads file on each scan
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from loguru import logger

from config import DEEPSEEK_API_KEY, DEMO_USER_ID, OPENAI_API_KEY, OPENAI_MODEL, XAI_API_KEY

SKILLS_FILE = Path(__file__).resolve().parents[1] / "trading_skills.json"
MIN_TRADES_FOR_UPDATE = 5   # minimum new closed trades to trigger re-analysis

DEFAULT_SKILLS: dict = {
    "version": 0,
    "generated_at": None,
    "trades_analyzed": 0,
    "rules": {
        "city_temp_bias_c": {},        # {"atlanta": -0.5} → subtract from forecast
        "min_edge_multiplier": {},     # {"range_temp": 1.5} → multiply EDGE_THRESHOLD
        "yes_edge_multiplier": 1.0,   # extra threshold multiplier for BUY_YES signals (1.0=disabled, 2.0=double edge required)
        "avoid_yes_below_price": 0.03, # skip BUY_YES if p_market < this
        "max_days_ahead": 2,           # 0 = no limit; 2 = only today+tomorrow
        "uncertainty_max_c": 0.0,      # 0 = no limit
        "min_n_models": 1,
    },
    "llm_summary": "",
    "performance": {},
}


def load_skills() -> dict:
    """Load skills from file. Returns DEFAULT_SKILLS if not found or invalid."""
    try:
        if SKILLS_FILE.exists():
            data = json.loads(SKILLS_FILE.read_text())
            if isinstance(data, dict) and "rules" in data:
                # Merge with defaults to handle missing keys
                rules = {**DEFAULT_SKILLS["rules"], **data.get("rules", {})}
                return {**DEFAULT_SKILLS, **data, "rules": rules}
    except Exception as e:
        logger.warning(f"Skills load error: {e}")
    return dict(DEFAULT_SKILLS)


def save_skills(skills: dict) -> None:
    """Save skills to file atomically."""
    try:
        tmp = SKILLS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(skills, indent=2, ensure_ascii=False))
        tmp.rename(SKILLS_FILE)
        logger.info(f"Skills saved: version={skills['version']} trades={skills['trades_analyzed']}")
    except Exception as e:
        logger.error(f"Skills save error: {e}")


async def _fetch_trade_data() -> dict:
    """Fetch closed trades with full signal context for analysis."""
    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        trades = await conn.fetch(
            """
            SELECT
                pt.id, pt.side, pt.size_usd, pt.entry_price, pt.exit_price, pt.pnl,
                pt.opened_at, pt.closed_at,
                m.title,
                s.city, s.forecast_temp_c, s.temp_range, s.market_type,
                s.p_model, s.p_final, s.p_market, s.edge,
                s.n_models, s.uncertainty_c, s.days_ahead, s.sources
            FROM paper_trades pt
            JOIN markets m ON m.market_id = pt.market_id
            LEFT JOIN LATERAL (
                SELECT * FROM signals
                WHERE market_id = pt.market_id AND created_at <= pt.opened_at
                ORDER BY created_at DESC LIMIT 1
            ) s ON TRUE
            WHERE pt.user_id = $1 AND pt.status = 'closed' AND pt.pnl IS NOT NULL
            ORDER BY pt.closed_at DESC
            LIMIT 100
            """,
            DEMO_USER_ID,
        )

        portfolio = await conn.fetchrow(
            "SELECT bankroll, total_pnl, win_count, loss_count FROM portfolio WHERE user_id=$1",
            DEMO_USER_ID,
        )

    trade_list = []
    for t in trades:
        d = dict(t)
        pnl = float(d["pnl"] or 0)
        size = float(d["size_usd"])
        trade_list.append({
            "id": d["id"],
            "title": str(d["title"] or "")[:70],
            "side": d["side"],
            "size_usd": round(size, 2),
            "entry_price": float(d["entry_price"]),
            "exit_price": float(d["exit_price"]) if d["exit_price"] else None,
            "pnl": round(pnl, 2),
            "roi_pct": round(pnl / size * 100, 1) if size else 0,
            "result": "WIN" if pnl > 0 else "LOSS",
            "city": d["city"] or "",
            "forecast_temp_c": float(d["forecast_temp_c"]) if d["forecast_temp_c"] else None,
            "temp_range": d["temp_range"] or "",
            "market_type": d["market_type"] or "",
            "p_model": float(d["p_model"]) if d["p_model"] else None,
            "p_market": float(d["p_market"]) if d["p_market"] else None,
            "edge": float(d["edge"]) if d["edge"] else None,
            "n_models": d["n_models"],
            "uncertainty_c": float(d["uncertainty_c"]) if d["uncertainty_c"] else None,
            "days_ahead": d["days_ahead"],
        })

    wins = sum(1 for t in trade_list if t["result"] == "WIN")
    losses = len(trade_list) - wins
    total_pnl = sum(t["pnl"] for t in trade_list)

    return {
        "trades": trade_list,
        "total": len(trade_list),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(trade_list) * 100, 1) if trade_list else 0,
        "total_pnl": round(total_pnl, 2),
        "roi_pct": round(total_pnl / 1000 * 100, 2),  # vs $1000 bankroll
        "portfolio": dict(portfolio) if portfolio else {},
    }


def _build_analysis_prompt(data: dict) -> str:
    trades = data["trades"]
    summary = (
        f"Всего сделок: {data['total']}, Выигрышей: {data['wins']}, "
        f"Проигрышей: {data['losses']}, Win Rate: {data['win_rate']}%, "
        f"Суммарный PnL: ${data['total_pnl']}"
    )

    trade_lines = []
    for t in trades[:50]:  # limit to 50 for prompt size
        line = (
            f"[{t['result']}] {t['side']} | pnl=${t['pnl']:+.2f} ({t['roi_pct']:+.0f}%) | "
            f"city={t['city'] or '?'} | type={t['market_type'] or '?'} | "
            f"range={t['temp_range'] or '?'} | "
            f"forecast={t['forecast_temp_c']}°C | uncert={t['uncertainty_c']}°C | "
            f"p_model={t['p_model']:.1%} | p_market={t['p_market']:.1%} | "
            f"edge={t['edge']:.1%} | models={t['n_models']} | days_ahead={t['days_ahead']}"
            if t['p_model'] and t['p_market'] and t['edge'] else
            f"[{t['result']}] {t['side']} | pnl=${t['pnl']:+.2f} | {t['title'][:60]}"
        )
        trade_lines.append(line)

    return f"""Ты эксперт-аналитик торговой стратегии Polymarket Weather Trading.

ТЕКУЩАЯ СТРАТЕГИЯ:
- Торгуем погодные рынки: ставим YES/NO на температурные диапазоны
- Используем ансамбль из 7+ погодных моделей (GFS, ECMWF, ICON, Arpege, GEM, UKMO)
- Минимальный net edge для входа: 8%
- Преимущественно BUY NO (рынок переоценивает конкретные диапазоны)
- Важно: исторически все выигрыши — NO-позиции с 9+ моделями. YES-позиции систематически убыточны.

СТАТИСТИКА ЗАКРЫТЫХ СДЕЛОК:
{summary}

ДЕТАЛИ СДЕЛОК (последние {len(trade_lines)}):
{chr(10).join(trade_lines)}

ЗАДАЧА: Проанализируй паттерны побед и поражений. Найди:
1. Города где наша модель систематически ошибается (bias)
2. Типы рынков с лучшим/худшим win rate
3. Пороги uncertainty/days_ahead/n_models которые стоит исключить
4. Паттерны проигрышных YES-позиций vs выигрышных NO-позиций

ПРАВИЛА ДЛЯ JSON-ПОЛЕЙ:
- max_days_ahead: ВСЕГДА ставь 1 или 2 (НИКОГДА не 0). Горизонт >2 дней даёт плохую точность.
- min_n_models: если все победы при 9+ моделях — ставь 9. Диапазон: 5-15.
- yes_edge_multiplier: множитель порога edge для BUY_YES. Если YES проигрывают — ставь 2.0 или 3.0.
- min_edge_multiplier: по типу рынка (max_temp/min_temp/range_temp). range_temp обычно труднее.
- city_temp_bias_c: коррекция прогноза. Если модель завышает → отрицательное число.

Верни ТОЛЬКО валидный JSON (без markdown блоков, без пояснений):
{{
  "city_temp_bias_c": {{}},
  "min_edge_multiplier": {{}},
  "yes_edge_multiplier": 1.0,
  "avoid_yes_below_price": 0.03,
  "max_days_ahead": 2,
  "uncertainty_max_c": 0.0,
  "min_n_models": 5,
  "llm_summary": ""
}}

Поле city_temp_bias_c: если наша модель завышает прогноз для города — ставь отрицательное число (коррекция вниз).
Поле min_edge_multiplier: 1.0 = без изменений, 1.5 = требуем на 50% больший edge для этого типа рынка.
Поле yes_edge_multiplier: 1.0 = без изменений, 2.0 = YES нужен вдвое больший edge чем NO.
Поле llm_summary: 2-3 предложения на русском с главным выводом.
НИКОГДА не ставь 0 в max_days_ahead — это отключает ограничение горизонта.
"""


def _parse_llm_json(text: str) -> dict | None:
    """Extract JSON from LLM response (handles markdown code blocks)."""
    text = text.strip()
    # Strip markdown code blocks
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        # Try to find JSON object in text
        match = re.search(r"\{[\s\S]+\}", text)
        if match:
            try:
                return json.loads(match.group())
            except Exception:
                pass
    return None


def _validate_rules(rules: dict) -> dict:
    """Validate and clamp extracted rules to safe ranges."""
    validated = dict(DEFAULT_SKILLS["rules"])

    # city_temp_bias_c: bias per city, max ±5°C
    raw_bias = rules.get("city_temp_bias_c", {})
    if isinstance(raw_bias, dict):
        validated["city_temp_bias_c"] = {
            str(k).lower(): max(-5.0, min(5.0, float(v)))
            for k, v in raw_bias.items()
            if isinstance(v, (int, float))
        }

    # min_edge_multiplier: per market_type, range [0.5, 3.0]
    raw_mult = rules.get("min_edge_multiplier", {})
    if isinstance(raw_mult, dict):
        validated["min_edge_multiplier"] = {
            str(k).lower(): max(0.5, min(3.0, float(v)))
            for k, v in raw_mult.items()
            if isinstance(v, (int, float))
        }

    # avoid_yes_below_price: [0.01, 0.15]
    ayb = rules.get("avoid_yes_below_price", 0.03)
    if isinstance(ayb, (int, float)):
        validated["avoid_yes_below_price"] = max(0.01, min(0.15, float(ayb)))

    # max_days_ahead: 0 = no limit, else [1, 10]
    mda = rules.get("max_days_ahead", 0)
    if isinstance(mda, (int, float)):
        validated["max_days_ahead"] = 0 if mda <= 0 else max(1, min(10, int(mda)))

    # uncertainty_max_c: 0 = no limit, else HARD MIN 4.0°C.
    # sigma_floor: day+1=2.0°C, day+2=2.8°C, day+3=3.5°C.
    # Any value below 4.0 silently blocks all multi-day markets.
    umax = rules.get("uncertainty_max_c", 0.0)
    if isinstance(umax, (int, float)):
        if umax <= 0:
            validated["uncertainty_max_c"] = 0.0
        else:
            validated["uncertainty_max_c"] = max(4.0, min(8.0, float(umax)))

    # min_n_models: HARD MAX 7. WeatherAPI key not configured — real max models = 8.
    # Setting 9+ blocks everything. Cap at 7 to guarantee signals exist.
    mnm = rules.get("min_n_models", 1)
    if isinstance(mnm, (int, float)):
        validated["min_n_models"] = max(1, min(7, int(mnm)))

    # yes_edge_multiplier: [1.0, 4.0] — multiplier applied to threshold for BUY_YES only
    yem = rules.get("yes_edge_multiplier", 1.0)
    if isinstance(yem, (int, float)):
        validated["yes_edge_multiplier"] = max(1.0, min(4.0, float(yem)))

    return validated


async def _call_llm(prompt: str) -> str | None:
    """Call OpenAI (primary), fallback to DeepSeek, then Grok."""
    # Primary: OpenAI
    if OPENAI_API_KEY:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                             "Content-Type": "application/json"},
                    json={
                        "model": OPENAI_MODEL,
                        "messages": [
                            {"role": "system", "content": "You are a quantitative trading strategy expert. Return only valid JSON when asked."},
                            {"role": "user", "content": prompt},
                        ],
                        "max_tokens": 900,
                        "temperature": 0.1,
                    },
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data["choices"][0]["message"]["content"]
                    else:
                        err = await resp.text()
                        logger.warning(f"OpenAI skills call error {resp.status}: {err[:100]}")
        except Exception as e:
            logger.warning(f"OpenAI skills call failed: {e}")

    # Fallback: DeepSeek
    if DEEPSEEK_API_KEY:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    "https://api.deepseek.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                             "Content-Type": "application/json"},
                    json={
                        "model": "deepseek-chat",
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 800,
                        "temperature": 0.2,
                    },
                    timeout=aiohttp.ClientTimeout(total=45),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data["choices"][0]["message"]["content"]
        except Exception as e:
            logger.warning(f"DeepSeek skills call failed: {e}")

    # Fallback: Grok
    if XAI_API_KEY:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    "https://api.x.ai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {XAI_API_KEY}",
                             "Content-Type": "application/json"},
                    json={
                        "model": "grok-3-mini",
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": 800,
                        "temperature": 0.2,
                    },
                    timeout=aiohttp.ClientTimeout(total=50),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data["choices"][0]["message"]["content"]
        except Exception as e:
            logger.warning(f"Grok skills call failed: {e}")
    return None


async def analyze_and_update_skills(force: bool = False) -> dict:
    """
    Main entry point. Analyzes closed trades, extracts rules via LLM,
    saves to trading_skills.json.

    Returns dict with status and summary.
    """
    data = await _fetch_trade_data()
    total = data["total"]

    if total < MIN_TRADES_FOR_UPDATE and not force:
        logger.debug(f"Skills update skipped: only {total} closed trades (need {MIN_TRADES_FOR_UPDATE})")
        return {"updated": False, "reason": f"need {MIN_TRADES_FOR_UPDATE} closed trades, have {total}"}

    current = load_skills()
    last_analyzed = current.get("trades_analyzed", 0)
    new_trades = total - last_analyzed

    if new_trades < MIN_TRADES_FOR_UPDATE and not force:
        logger.debug(f"Skills update skipped: only {new_trades} new trades since last update")
        return {"updated": False, "reason": f"only {new_trades} new trades"}

    logger.info(f"Running skills analysis: {total} total trades ({new_trades} new)...")

    prompt = _build_analysis_prompt(data)
    raw = await _call_llm(prompt)
    if not raw:
        return {"updated": False, "reason": "LLM unavailable"}

    parsed = _parse_llm_json(raw)
    if not parsed:
        logger.warning(f"Skills LLM returned unparseable response: {raw[:200]}")
        return {"updated": False, "reason": "LLM returned invalid JSON"}

    rules = _validate_rules(parsed)
    summary = str(parsed.get("llm_summary", ""))

    new_version = current.get("version", 0) + 1
    skills = {
        "version": new_version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trades_analyzed": total,
        "rules": rules,
        "llm_summary": summary,
        "performance": {
            "total_trades": total,
            "wins": data["wins"],
            "losses": data["losses"],
            "win_rate": data["win_rate"],
            "total_pnl": data["total_pnl"],
            "roi_pct": data["roi_pct"],
        },
    }
    save_skills(skills)

    logger.info(f"Skills updated to v{new_version}: {summary[:100]}")
    return {
        "updated": True,
        "version": new_version,
        "trades_analyzed": total,
        "summary": summary,
        "rules": rules,
    }


def format_skills_for_display(skills: dict) -> str:
    """Format skills as HTML for Telegram display."""
    if not skills or skills.get("version", 0) == 0:
        return "🧠 <b>Trading Skills</b>\n\n<i>Нет данных — нужно больше закрытых сделок.</i>"

    rules = skills.get("rules", {})
    perf = skills.get("performance", {})
    gen_at = skills.get("generated_at", "")[:10]

    lines = [
        f"🧠 <b>Trading Skills v{skills['version']}</b>",
        f"<i>Обновлено: {gen_at} | Сделок: {skills['trades_analyzed']}</i>",
        "",
    ]

    if perf:
        pnl = perf.get("total_pnl", 0)
        lines.append(
            f"📊 <b>Статистика:</b> {perf.get('win_rate', 0)}% WR | "
            f"{perf.get('wins', 0)}W/{perf.get('losses', 0)}L | "
            f"PnL: {'+' if pnl >= 0 else ''}${pnl:.2f}"
        )
        lines.append("")

    # City biases
    biases = rules.get("city_temp_bias_c", {})
    if biases:
        lines.append("🌍 <b>Коррекции по городам:</b>")
        for city, bias in sorted(biases.items(), key=lambda x: abs(x[1]), reverse=True)[:8]:
            sign = "+" if bias >= 0 else ""
            lines.append(f"  {city.title()}: {sign}{bias:+.1f}°C")
        lines.append("")

    # Edge multipliers
    mults = rules.get("min_edge_multiplier", {})
    if mults:
        lines.append("⚡ <b>Множители edge по типу:</b>")
        for mtype, mult in sorted(mults.items()):
            lines.append(f"  {mtype}: ×{mult:.1f}")
        lines.append("")

    # Other rules
    filters = []
    ayb = rules.get("avoid_yes_below_price", 0.03)
    if ayb > 0:
        filters.append(f"MIN YES цена: {ayb:.1%}")
    mda = rules.get("max_days_ahead", 0)
    if mda > 0:
        filters.append(f"MAX горизонт: {mda} дней")
    umax = rules.get("uncertainty_max_c", 0)
    if umax > 0:
        filters.append(f"MAX uncertainty: {umax:.1f}°C")
    mnm = rules.get("min_n_models", 1)
    if mnm > 1:
        filters.append(f"MIN моделей: {mnm}")
    if filters:
        lines.append("🔧 <b>Активные фильтры:</b>")
        for f in filters:
            lines.append(f"  • {f}")
        lines.append("")

    if skills.get("llm_summary"):
        lines.append(f"💬 <b>Вывод AI:</b>\n<i>{skills['llm_summary']}</i>")

    return "\n".join(lines)

async def update_city_biases_from_calibration(
    days: int = 60,
    min_samples: int = 3,
    min_abs_bias: float = 0.5,
    cities: set[str] | None = None,
) -> dict:
    """
    Auto-update city_temp_bias_c in skills from forecast_calibration data.

    Reads per-city mean forecast error from forecast_calibration table.
    Only applies corrections >= min_abs_bias (default 0.5°C) to avoid noise.

    This supplements the LLM-based skills update with data-driven bias correction.
    Bias = actual_temp - model_forecast (positive means model underestimates).

    Returns dict with updated cities and their new biases.
    """
    from services.calibration_tracker import get_all_city_biases

    biases = await get_all_city_biases(days=days, min_samples=min_samples)
    if not biases:
        logger.debug("update_city_biases: no calibration data yet")
        return {}

    # Filter to only meaningful biases
    normalized_cities = {
        str(city).lower().strip() for city in (cities or set()) if str(city).strip()
    }
    meaningful = {
        city: data
        for city, data in biases.items()
        if abs(data["mean_bias_c"]) >= min_abs_bias
        and (not normalized_cities or city.lower().strip() in normalized_cities)
    }

    if not meaningful:
        logger.debug(f"update_city_biases: no biases > {min_abs_bias}°C found")
        return {}

    # Load current skills and update city bias section
    current = load_skills()
    rules = dict(current.get("rules", {}))
    old_biases = dict(rules.get("city_temp_bias_c", {}))

    new_biases = dict(old_biases)
    updated_cities = {}
    for city, data in meaningful.items():
        new_bias = round(data["mean_bias_c"], 1)
        old_bias = old_biases.get(city, 0.0)
        n = data["n"]
        ess = data.get("ess", float(n))

        # Sign conflict guard: if new bias opposes existing bias and evidence is weak → skip
        if old_bias != 0.0 and (new_bias * old_bias < 0) and ess < 8:
            logger.warning(
                f"City bias sign conflict for {city}: old={old_bias:+.1f}°C new={new_bias:+.1f}°C "
                f"(ESS={ess:.1f} < 8) — skipping to avoid sign flip"
            )
            continue

        # Blend weight scales with evidence: ESS=0→50%, ESS=8+→90%
        blend_new = min(0.9, 0.5 + 0.05 * min(ess, 8))
        if old_bias != 0.0:
            blended = round(blend_new * new_bias + (1 - blend_new) * old_bias, 1)
        else:
            blended = new_bias
        blended = max(-8.0, min(8.0, blended))

        new_biases[city] = blended
        updated_cities[city] = {
            "old_bias": old_bias,
            "new_bias": blended,
            "raw_bias": new_bias,
            "n_samples": n,
            "ess": ess,
        }
        logger.info(
            f"City bias update: {city} old={old_bias:+.1f}°C -> new={blended:+.1f}°C "
            f"(raw={new_bias:+.1f}°C, n={n}, ESS={ess:.1f}, blend={blend_new:.0%})"
        )

    rules["city_temp_bias_c"] = new_biases
    skills = {
        **current,
        "rules": rules,
        "bias_updated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
    }
    save_skills(skills)

    logger.info(f"City biases updated: {len(updated_cities)} cities adjusted")
    return updated_cities
