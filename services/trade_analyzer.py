"""
Post-resolution trade pattern analyzer.
Generates Winning Patterns and Losing Patterns from real_orders + signals.
"""
from loguru import logger
from db.database import get_pool


async def get_resolved_trades() -> list:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                ro.id, ro.side, ro.size_usd::float as size_usd,
                ro.price::float as price, ro.status, ro.pnl_usd::float as pnl_usd,
                ro.created_at,
                s.city, s.edge::float as edge,
                s.p_model::float as p_model, s.p_market::float as p_market,
                s.source_spread_c::float as source_spread_c,
                s.n_models, s.days_ahead, s.parse_confidence,
                s.execution_quality, s.ensemble_mode,
                s.liquidity_at_signal::float as liquidity
            FROM real_orders ro
            JOIN signals s ON ro.signal_id = s.id
            WHERE ro.status IN ('resolved_win', 'resolved_loss', 'stop_loss')
            ORDER BY ro.created_at DESC
        """)
    return [dict(r) for r in rows]


def _classify(t: dict) -> str:
    """Return 'win', 'loss', or 'stop'."""
    s = t.get("status", "")
    if s == "resolved_win":
        return "win"
    if s == "resolved_loss":
        return "loss"
    return "stop"


async def analyze_patterns() -> dict:
    """
    Returns {winning_patterns, losing_patterns, city_stats, summary}.
    """
    trades = await get_resolved_trades()
    if not trades:
        return {"winning_patterns": [], "losing_patterns": [], "city_stats": {}, "summary": "No data"}

    wins = [t for t in trades if _classify(t) == "win"]
    losses = [t for t in trades if _classify(t) in ("loss", "stop")]

    def avg(lst, key):
        vals = [t[key] for t in lst if t.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    # City breakdown
    city_stats = {}
    for t in trades:
        city = (t.get("city") or "unknown").lower().strip()
        if city not in city_stats:
            city_stats[city] = {"wins": 0, "losses": 0, "pnl": 0.0, "edges": []}
        cls = _classify(t)
        if cls == "win":
            city_stats[city]["wins"] += 1
        else:
            city_stats[city]["losses"] += 1
        city_stats[city]["pnl"] += t.get("pnl_usd") or 0.0
        if t.get("edge"):
            city_stats[city]["edges"].append(t["edge"])

    for city, s in city_stats.items():
        total = s["wins"] + s["losses"]
        s["winrate"] = round(s["wins"] / total, 3) if total > 0 else 0.0
        s["avg_edge"] = round(sum(s["edges"]) / len(s["edges"]), 4) if s["edges"] else 0.0
        s["total"] = total
        s["pnl"] = round(s["pnl"], 2)

    # Winning patterns
    winning_patterns = []

    # Pattern 1: edge range
    win_edges = [t["edge"] for t in wins if t.get("edge")]
    loss_edges = [t["edge"] for t in losses if t.get("edge")]
    if win_edges and loss_edges:
        win_avg_edge = avg(wins, "edge")
        loss_avg_edge = avg(losses, "edge")
        winning_patterns.append({
            "pattern": "Edge",
            "description": f"Выигрышные: avg edge {win_avg_edge:.1%} | Проигрышные: avg edge {loss_avg_edge:.1%}",
            "insight": "Edge сам по себе не гарантирует победу — важен город и качество сигнала",
        })

    # Pattern 2: source spread
    win_spread = avg(wins, "source_spread_c")
    loss_spread = avg(losses, "source_spread_c")
    winning_patterns.append({
        "pattern": "Source Spread",
        "description": f"Выигрышные: spread {win_spread:.2f}°C | Проигрышные: spread {loss_spread:.2f}°C",
        "insight": f"Тесный спред прогнозов (< 1.5°C) коррелирует с победами",
    })

    # Pattern 3: best cities
    good_cities = sorted(
        [(c, s) for c, s in city_stats.items() if s["total"] >= 3 and s["winrate"] >= 0.80],
        key=lambda x: -x[1]["pnl"]
    )
    if good_cities:
        top = ", ".join(f"{c.title()} (WR {s['winrate']:.0%}, PnL +${s['pnl']:.1f})" for c, s in good_cities[:5])
        winning_patterns.append({
            "pattern": "Лучшие города",
            "description": top,
            "insight": "Эти города дают устойчивый WR ≥ 80%. Приоритет в ставках.",
        })

    # Pattern 4: days ahead
    win_days = avg(wins, "days_ahead")
    loss_days = avg(losses, "days_ahead")
    winning_patterns.append({
        "pattern": "Days Ahead",
        "description": f"Выигрышные: {win_days:.2f} дней | Проигрышные: {loss_days:.2f} дней",
        "insight": "Сигналы за 1 день (день сам) точнее",
    })

    # Pattern 5: n_models
    win_models = avg(wins, "n_models")
    loss_models = avg(losses, "n_models")
    winning_patterns.append({
        "pattern": "Число моделей",
        "description": f"Выигрышные: {win_models:.1f} моделей | Проигрышные: {loss_models:.1f} моделей",
        "insight": "Больше моделей в ансамбле = стабильнее прогноз",
    })

    # Pattern 6: entry price
    win_price = avg(wins, "price")
    loss_price = avg(losses, "price")
    winning_patterns.append({
        "pattern": "Цена входа (NO)",
        "description": f"Выигрышные: {win_price:.3f} | Проигрышные: {loss_price:.3f}",
        "insight": f"Избегай NO > 0.72 — высокий шанс ошибки модели при высоких ценах",
    })

    # Losing patterns
    losing_patterns = []

    # Pattern L1: bad cities
    bad_cities = sorted(
        [(c, s) for c, s in city_stats.items() if s["total"] >= 3 and s["winrate"] < 0.60],
        key=lambda x: x[1]["pnl"]
    )
    if bad_cities:
        bad_str = ", ".join(f"{c.title()} (WR {s['winrate']:.0%}, PnL {s['pnl']:.1f})" for c, s in bad_cities)
        losing_patterns.append({
            "pattern": "Убыточные города",
            "description": bad_str,
            "insight": "Эти города не в whitelist или уже автоотключены",
        })

    # Pattern L2: stop losses
    stop_trades = [t for t in trades if t.get("status") == "stop_loss"]
    if stop_trades:
        stop_cities = list({t.get("city", "?") for t in stop_trades})
        losing_patterns.append({
            "pattern": "Stop-loss срабатывания",
            "description": f"{len(stop_trades)} stop-loss: города {', '.join(str(c).title() for c in stop_cities)}",
            "insight": "Stop-loss защищает капитал, но сигнализирует о системном риске в этих городах",
        })

    # Pattern L3: high entry price losses
    high_price_losses = [t for t in losses if t.get("price", 0) >= 0.70]
    if high_price_losses:
        avg_hp = avg(high_price_losses, "price")
        losing_patterns.append({
            "pattern": "Высокая цена входа",
            "description": f"{len(high_price_losses)} потерь при цене NO ≥ 0.70 (avg {avg_hp:.3f})",
            "insight": "При цене NO > 0.70 рынок уже считает событие маловероятным, но модель ошибается",
        })

    # Pattern L4: low liquidity losses
    low_liq_losses = [t for t in losses if (t.get("liquidity") or 99999) < 2000]
    if low_liq_losses:
        losing_patterns.append({
            "pattern": "Низкая ликвидность",
            "description": f"{len(low_liq_losses)} потерь при ликвидности < $2000",
            "insight": "Тонкие рынки дают плохие fills и ненадёжные цены",
        })

    # Pattern L5: cities in losses only
    for t in losses:
        city = (t.get("city") or "unknown").lower().strip()
        cs = city_stats.get(city, {})
        if cs.get("winrate", 1) < 0.45 and cs.get("total", 0) >= 3:
            losing_patterns.append({
                "pattern": f"Системно убыточный город: {city.title()}",
                "description": f"WR={cs['winrate']:.0%} ({cs['wins']}W/{cs['losses']}L), PnL={cs['pnl']:.2f}",
                "insight": "Должен быть автоматически исключён из торговли",
            })
            break  # one entry is enough

    # Summary
    total_trades = len(trades)
    total_wins = len(wins)
    total_losses = len(losses)
    total_pnl = sum(t.get("pnl_usd") or 0 for t in trades)
    wr = total_wins / total_trades if total_trades > 0 else 0

    summary = (
        f"Всего сделок: {total_trades} | "
        f"Побед: {total_wins} | Поражений: {total_losses} | "
        f"WR: {wr:.1%} | PnL: {'+' if total_pnl>=0 else ''}{total_pnl:.2f}"
    )

    return {
        "winning_patterns": winning_patterns,
        "losing_patterns": losing_patterns,
        "city_stats": city_stats,
        "summary": summary,
        "total_trades": total_trades,
        "winrate": round(wr, 4),
        "total_pnl": round(total_pnl, 2),
    }


async def format_analysis_report() -> str:
    """Returns human-readable Telegram report."""
    r = await analyze_patterns()
    lines = [
        f"📊 <b>Анализ торговли</b>\n{r['summary']}\n",
        "🏆 <b>Winning Patterns:</b>",
    ]
    for p in r["winning_patterns"]:
        lines.append(f"• <b>{p['pattern']}</b>: {p['description']}")
        lines.append(f"  <i>→ {p['insight']}</i>")

    lines.append("\n❌ <b>Losing Patterns:</b>")
    for p in r["losing_patterns"]:
        lines.append(f"• <b>{p['pattern']}</b>: {p['description']}")
        lines.append(f"  <i>→ {p['insight']}</i>")

    return "\n".join(lines)
