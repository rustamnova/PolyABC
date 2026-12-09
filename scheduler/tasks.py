"""
Scheduled tasks: weather-only market scanning, signal notification,
reconciliation, and price snapshots.
"""
import time
from pathlib import Path

from aiogram.types import BufferedInputFile
from loguru import logger

from analysis.weather_analyzer import scan_weather_markets
from config import (
    ADMIN_IDS,
    EDGE_THRESHOLD,
    MAX_SIGNALS_NOTIFY,
    NOTIFY_MIN_EDGE_MULT,
    WEATHER_MARKETS_SCAN_LIMIT,
)
from data.polymarket_api import fetch_weather_markets
from db.repo.market_repo import upsert_market
from db.repo.signal_repo import get_unnotified_signals, mark_notified, save_signal
from services.calibration_tracker import register_signal_for_calibration


async def run_weather_scan() -> dict:
    """
    Fetch weather markets, run ensemble analysis, save signals to DB.
    """
    t0 = time.time()
    logger.info("Starting weather scan...")

    markets = await fetch_weather_markets(limit=WEATHER_MARKETS_SCAN_LIMIT)
    if not markets:
        logger.warning("No weather markets found")
        return {"markets_scanned": 0, "signals_found": 0, "buy_signals": 0, "duration_s": 0}

    for market in markets:
        try:
            await upsert_market(market)
        except Exception as exc:
            logger.error(f"Error saving market {market.get('market_id')}: {exc}")

    weather_signals = await scan_weather_markets(markets)

    buy_signals = 0
    buy_signal_ids: list = []
    ensemble_counts = {"full": 0, "degraded": 0, "unknown": 0}
    for weather_signal in weather_signals:
        market = weather_signal["market"]
        analysis = weather_signal["analysis"]
        try:
            signal_id = await save_signal(
                {
                    "market_id": market["market_id"],
                    "p_market": analysis["p_market"],
                    "p_model": analysis["p_model"],
                    "p_final": analysis.get("p_final", analysis["p_model"]),
                    "edge": analysis["gross_edge"],
                    "advice": analysis["advice"],
                    "kelly_fraction": analysis["position_usd"] / 1000 if analysis["position_usd"] else 0,
                    "position_usd": analysis["position_usd"],
                    "city": analysis.get("city"),
                    "target_date": analysis.get("target_date"),
                    "forecast_temp_c": analysis.get("forecast_temp_c"),
                    "base_forecast_c": analysis.get("base_forecast_c"),
                    "uncertainty_c": analysis.get("uncertainty_c"),
                    "model_spread_c": analysis.get("model_spread_c"),
                    "source_spread_c": analysis.get("source_spread_c"),
                    "metar_temp_c": analysis.get("metar_temp_c"),
                    "metar_icao": analysis.get("metar_icao"),
                    "weather_station_verified": analysis.get("weather_station_verified", False),
                    "temp_range": analysis.get("temp_range"),
                    "market_type": analysis.get("market_type"),
                    "n_models": analysis.get("n_models"),
                    "sources": analysis.get("sources"),
                    "days_ahead": analysis.get("days_ahead"),
                    "p_llm": analysis.get("p_llm"),
                    "market_spread": analysis.get("market_spread"),
                    "ensemble_mode": analysis.get("ensemble_mode"),
                    "execution_quality": analysis.get("execution_quality"),
                    "parse_confidence": analysis.get("parse_confidence"),
                    "liquidity": analysis.get("liquidity"),
                    "volume_24h": analysis.get("volume_24h"),
                    "hold_reason": analysis.get("hold_reason"),
                }
            )
            await register_signal_for_calibration(signal_id)
            if analysis["advice"] in ("BUY_YES", "BUY_NO"):
                buy_signals += 1
                ensemble_mode = analysis.get("ensemble_mode", "unknown") or "unknown"
                ensemble_counts[ensemble_mode] = ensemble_counts.get(ensemble_mode, 0) + 1
                buy_signal_ids.append(signal_id)
        except Exception as exc:
            logger.error(f"Error saving signal: {exc}")

    # Equal-weight batch trading: all BUY signals share 80% of budget equally
    trades_opened = 0
    opened_trade_ids: list = []
    skipped_signal_details: list = []
    real_opened = 0
    real_order_ids: list = []
    real_skipped_details: list = []
    near_misses: list = []
    if buy_signal_ids:
        try:
            from data.bot_settings import get_demo_enabled
            from services.demo_trader import open_demo_trades_batch
            from db.repo.strategies_repo import get_all_strategies
            active_strategies = [s for s in await get_all_strategies() if s["is_active"] and s["auto_trade"]] if get_demo_enabled() else []
            for strat in active_strategies:
                sid = strat["id"]
                try:
                    result = await open_demo_trades_batch(buy_signal_ids, strategy_id=sid)
                    if isinstance(result, tuple) and len(result) == 3:
                        cnt, ids, skipped = result
                    elif isinstance(result, tuple) and len(result) == 2:
                        cnt, ids = result; skipped = []
                    else:
                        cnt = result; ids = []; skipped = []
                    trades_opened += cnt
                    opened_trade_ids += ids
                    if not skipped_signal_details:
                        skipped_signal_details = skipped
                    logger.info(f"Strategy {sid} ({strat['name']}): {cnt} trades opened")
                except Exception as exc:
                    logger.error(f"Batch demo trading error (strategy {sid}): {exc}")
        except Exception as exc:
            logger.error(f"Batch demo trading error: {exc}")

        # Real trading — runs in parallel on same signals, budget-capped at $20
        real_opened = 0
        real_order_ids: list = []
        try:
            from data.bot_settings import get_real_enabled
            if get_real_enabled():
                from services.real_trader import open_real_trades_batch
                real_result = await open_real_trades_batch(buy_signal_ids)
                if isinstance(real_result, tuple) and len(real_result) >= 4:
                    real_opened, real_order_ids, geoblock, real_skipped_details = real_result[:4]
                else:
                    real_opened, real_order_ids, geoblock = real_result
                    real_skipped_details = []
                if real_opened:
                    logger.info(f"Real trading: {real_opened} orders placed")
                elif real_skipped_details:
                    from collections import Counter
                    top_reasons = Counter(str(x.get("reason") or "unknown") for x in real_skipped_details).most_common(3)
                    logger.info(
                        "Real trading: 0 orders placed; skipped "
                        + ", ".join(f"{reason} x{count}" for reason, count in top_reasons)
                    )
                if geoblock and bot:
                    logger.error("GEOBLOCK: Polymarket is blocking orders — proxy needs replacement")
                    for admin_id in ADMIN_IDS:
                        try:
                            await bot.send_message(
                                admin_id,
                                "🚨 <b>Polymarket GEOBLOCK</b>\n\n"
                                "Прокси заблокирован — Polymarket отвергает ордера (403).\n"
                                "Нужен новый прокси сервер в нейтральной стране.\n\n"
                                "Дай новый VLESS/socks5 конфиг — обновлю <code>/etc/xray.json</code>.",
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass
        except Exception as exc:
            logger.error(f"Real trading error: {exc}")

        try:
            from services.scan_near_misses import build_near_misses
            from services.near_miss_shadow import (
                attach_shadow_results,
                record_near_miss_shadows,
            )

            near_misses = await build_near_misses(real_skipped_details, limit=3)
            await record_near_miss_shadows(near_misses)
            near_misses = await attach_shadow_results(near_misses)
        except Exception as exc:
            logger.error(f"Near-miss scan summary error: {exc}")
            near_misses = []

    duration = time.time() - t0
    logger.info(
        f"Weather scan done: {len(markets)} markets, "
        f"{len(weather_signals)} signals ({buy_signals} BUY / {len(weather_signals) - buy_signals} HOLD, {trades_opened} traded) in {duration:.1f}s | "
        f"full={ensemble_counts.get('full', 0)} degraded={ensemble_counts.get('degraded', 0)}"
    )
    return {
        "markets_scanned": len(markets),
        "signals_found": len(weather_signals),
        "buy_signals": buy_signals,
        "trades_opened": trades_opened,
        "opened_trade_ids": opened_trade_ids,
        "skipped_signal_details": skipped_signal_details,
        "full_ensemble_buy_signals": ensemble_counts.get("full", 0),
        "degraded_buy_signals": ensemble_counts.get("degraded", 0),
        "duration_s": round(duration, 1),
        "real_opened": real_opened,
        "real_order_ids": real_order_ids,
        "real_skipped_details": real_skipped_details,
        "near_misses": near_misses,
    }


async def notify_signals(bot, opened_trade_ids=None) -> int:
    """
    Send signal notifications to admins — only when trades were actually opened.
    opened_trade_ids: list of paper_trade IDs opened this scan; None or [] = skip notification.
    """
    # Only notify when bot actually entered positions
    if not opened_trade_ids:
        # Still mark signals as notified to avoid queue buildup
        signals_all = await get_unnotified_signals(limit=50)
        if signals_all:
            await mark_notified([s["id"] for s in signals_all])
        return 0

    min_edge = EDGE_THRESHOLD * NOTIFY_MIN_EDGE_MULT
    signals = await get_unnotified_signals(limit=50)
    if not signals:
        return 0

    buy_signals = [
        signal
        for signal in signals
        if signal["advice"] in ("BUY_YES", "BUY_NO") and abs(float(signal["edge"])) >= min_edge
    ]
    buy_signals.sort(key=lambda signal: abs(float(signal["edge"])), reverse=True)
    to_notify = buy_signals[:MAX_SIGNALS_NOTIFY]

    count = 0
    for signal in to_notify:
        edge_pct = float(signal["edge"]) * 100
        advice_emoji = "🟢" if signal["advice"] == "BUY_YES" else "🔴"
        pos_usd = float(signal.get("position_usd") or 0)
        title = str(signal.get("title", "Unknown"))[:60]
        category = signal.get("category", "Weather")
        p_market = float(signal["p_market"])
        p_model = float(signal["p_model"])
        advice = signal["advice"]

        text = (
            f"📡 <b>Торговый сигнал</b>\n\n"
            f"{advice_emoji} <b>{advice}</b>\n"
            f"📊 {title}\n"
            f"🏷 {category}\n\n"
            f"Рынок: {p_market:.1%} → Модель: {p_model:.1%}\n"
            f"<b>Edge: {edge_pct:+.1f}%</b> | Kelly: ${pos_usd:.2f}\n\n"
            f"Используй /signals для подробностей"
        )
        slug = str(signal.get("slug") or "").strip()
        if slug:
            text += f"\n🔗 https://polymarket.com/event/{slug}"

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
                count += 1
            except Exception as exc:
                logger.error(f"Failed to notify admin {admin_id}: {exc}")

    all_ids = [signal["id"] for signal in signals]
    if all_ids:
        await mark_notified(all_ids)

    return count



async def notify_scan_report(bot, results: dict, only_if_opened: bool = False) -> None:
    """Send a scan report to admins after each weather scan."""
    from datetime import datetime, timedelta, timezone

    import html as _html, json as _json, os as _os
    markets_scanned = results.get("markets_scanned", 0)
    buy_signals = results.get("buy_signals", 0)
    trades_opened = results.get("trades_opened", 0)
    opened_trade_ids = results.get("opened_trade_ids", [])
    skipped_details = results.get("skipped_signal_details", [])
    duration = results.get("duration_s", 0)
    real_opened = results.get("real_opened", 0)
    real_order_ids = results.get("real_order_ids", [])
    real_skipped_details = results.get("real_skipped_details", [])
    near_misses = results.get("near_misses", [])[:3]
    now_utc = datetime.now(timezone.utc).strftime("%H:%M UTC")

    # Read previous scan stats
    _stats_path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "last_scan_stats.json")
    prev_demo = 0
    prev_real = 0
    prev_ts = ""
    try:
        with open(_stats_path) as _sf:
            _prev = _json.load(_sf)
            prev_demo = int(_prev.get("demo", 0))
            prev_real = int(_prev.get("real", 0))
            prev_ts = _prev.get("ts", "")
    except Exception:
        pass

    any_activity = trades_opened > 0 or real_opened > 0

    def _save_scan_stats() -> None:
        try:
            _now_iso = datetime.now(timezone.utc).strftime("%H:%M UTC")
            _payload = {
                "demo": trades_opened,
                "real": real_opened,
                "ts": _now_iso,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "markets_scanned": markets_scanned,
                "signals_found": int(results.get("signals_found", 0)),
                "buy_signals": buy_signals,
                "duration_s": duration,
                "near_misses": near_misses,
            }
            _tmp_path = _stats_path + ".tmp"
            with open(_tmp_path, "w", encoding="utf-8") as _sf:
                _json.dump(_payload, _sf, ensure_ascii=False, indent=2)
            _os.replace(_tmp_path, _stats_path)
        except Exception:
            pass

    if only_if_opened and not any_activity and not near_misses:
        _save_scan_stats()
        logger.info(
            "notify_scan_report: skipped empty scheduled scan "
            f"(markets={markets_scanned}, buy={buy_signals}, real_opened=0, demo_opened=0)"
        )
        return

    # --- Header ---
    header = f"{'📡' if any_activity else '📊'} <b>Скан завершён</b> — {now_utc}\n"
    header += (
        f"Рынков: {markets_scanned} | BUY-сигналов: {buy_signals} | ⏱ {duration}с\n"
    )

    # Demo block disabled — demo portfolio is off
    demo_block = ""

    # --- Real block ---
    real_block = ""
    try:
        from services.real_trader import _real_equity_guard, get_real_budget_status
        from data.bot_settings import get_real_budget_usd
        from db.database import get_pool
        s = await get_real_budget_status()
        budget = get_real_budget_usd()
        clob_usd = float(s.get("clob_balance_usd") or 0.0)
        guard_ok, guard_reason = await _real_equity_guard()
        pool = await get_pool()
        async with pool.acquire() as conn:
            open_real = await conn.fetchval(
                """SELECT COUNT(*) FROM real_orders ro
                   LEFT JOIN markets m ON ro.market_id = m.market_id
                   WHERE ro.user_id=1 AND ro.status IN ('open','filled')
                     AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)"""
            )
            in_open_usd = float(await conn.fetchval(
                """SELECT COALESCE(SUM(ro.size_usd),0) FROM real_orders ro
                   LEFT JOIN markets m ON ro.market_id = m.market_id
                   WHERE ro.user_id=1 AND ro.status IN ('open','filled')
                     AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)"""
            ) or 0)
            live = await conn.fetchrow(
                """SELECT ts, cash_usd, positions_value_usd, equity_usd,
                          positions_pnl_usd, live_positions_count,
                          active_db_risk_usd, active_db_count, source
                   FROM real_equity_snapshots
                   ORDER BY ts DESC
                   LIMIT 1"""
            )
            release_rows = await conn.fetch(
                """
                SELECT
                    m.end_date + INTERVAL '36 hours' AS release_at,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(ro.size_usd), 0) AS risk
                FROM real_orders ro
                LEFT JOIN markets m ON ro.market_id = m.market_id
                WHERE ro.user_id=1
                  AND ro.status IN ('open','filled')
                  AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
                GROUP BY 1
                ORDER BY 1 NULLS LAST
                LIMIT 3
                """
            )
        live_fresh = False
        live_age_min = None
        if live and live["ts"]:
            live_ts = live["ts"]
            if live_ts.tzinfo is None:
                live_ts = live_ts.replace(tzinfo=timezone.utc)
            live_age_min = max(0.0, (datetime.now(timezone.utc) - live_ts).total_seconds() / 60)
            live_fresh = live_age_min <= 90

        if live_fresh:
            total_usd = float(live["equity_usd"] or 0)
            live_cash = float(live["cash_usd"] or 0)
            live_positions = float(live["positions_value_usd"] or 0)
            live_pnl = live["positions_pnl_usd"]
            live_pnl_text = ""
            if live_pnl is not None:
                live_pnl = float(live_pnl)
                live_pnl_text = f" · PnL поз. {'+' if live_pnl >= 0 else '-'}${abs(live_pnl):.2f}"
            wallet_line = (
                f"\n💰 <b>Live equity: ${total_usd:.2f}</b> "
                f"(CLOB ${live_cash:.2f} + позиции ${live_positions:.2f})\n"
                f"  Риск: ${float(live['active_db_risk_usd'] or 0):.2f}/{int(live['active_db_count'] or 0)} поз. "
                f"· snapshot {live_age_min:.0f}м{live_pnl_text}\n"
            )
        else:
            total_usd = clob_usd + in_open_usd
            stale_note = "нет live snapshot" if not live else f"snapshot старый {live_age_min:.0f}м"
            wallet_line = (
                f"\n💰 <b>Кошелёк: ${total_usd:.2f}</b> "
                f"(fallback: CLOB ${clob_usd:.2f} + DB risk ${in_open_usd:.2f})\n"
                f"  ⚠️ {stale_note}; Live equity недоступен\n"
            )
        guard_icon = "🟢" if guard_ok else "🛡"
        guard_label = "готов к входам" if guard_ok else "пауза входов"
        release_block = ""
        if release_rows and live_fresh:
            current_risk = float(live["active_db_risk_usd"] or 0)
            from services.real_trader import _risk_cap_for_equity
            equity_value = float(live["equity_usd"] or 0)
            allowed_risk = equity_value * _risk_cap_for_equity(equity_value)
            released = 0.0
            release_lines = []
            for row in release_rows:
                risk = float(row["risk"] or 0)
                released += risk
                remaining_after = max(0.0, current_risk - released)
                release_at = row["release_at"]
                if release_at:
                    if release_at.tzinfo is None:
                        release_at = release_at.replace(tzinfo=timezone.utc)
                    msk = release_at.astimezone(timezone(timedelta(hours=3)))
                    when = f"{release_at:%d.%m %H:%M} UTC ({msk:%H:%M} МСК)"
                else:
                    when = "без даты"
                unlock = " → unlock" if allowed_risk and remaining_after <= allowed_risk else ""
                release_lines.append(
                    f"  {when}: -${risk:.2f}/{int(row['cnt'] or 0)} поз. "
                    f"· риск после ~${remaining_after:.2f}{unlock}"
                )
            if release_lines:
                release_block = "  ⏱ Разгрузка риска:\n" + "\n".join(release_lines) + "\n"
        prev_real_str = f" | прошлый: {'+' if prev_real > 0 else ''}{prev_real}" if prev_ts else ""
        real_block = (
            wallet_line +
            f"  Открытых: {open_real} · Свободно: ${s['remaining_usd']:.2f}\n"
            f"  {guard_icon} Real guard: <b>{guard_label}</b> · <code>{_html.escape(str(guard_reason))}</code>\n"
            f"{release_block}"
            f"  📦 Этот скан: <b>+{real_opened}</b>{prev_real_str}\n"
        )
        if clob_usd < 10:
            real_block += f"  ⚠️ CLOB низкий — пополните кошелёк!\n"
    except Exception as exc:
        logger.error(f"notify_scan_report: real block error: {exc}")

    # --- Opened demo positions ---
    positions_block = ""
    if opened_trade_ids:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                trades = await conn.fetch(
                    """SELECT pt.id, pt.side, pt.size_usd, pt.edge_at_open,
                              s.city, s.market_type, m.slug
                       FROM paper_trades pt
                       LEFT JOIN signals s ON pt.signal_id = s.id
                       LEFT JOIN markets m ON pt.market_id = m.market_id
                       WHERE pt.id = ANY($1) ORDER BY pt.id""",
                    opened_trade_ids,
                )
            if trades:
                positions_block = "\n✅ <b>Открыто (демо):</b>\n"
                for i, t in enumerate(trades, 1):
                    emoji = "🟢" if t["side"] == "YES" else "🔴"
                    city = str(t.get("city") or "").title() or "—"
                    mtype = {"max_temp":"макс","min_temp":"мин","range_temp":"диапазон"}.get(t.get("market_type") or "", "")
                    edge = float(t.get("edge_at_open") or 0) * 100
                    slug = t.get("slug") or ""
                    link = f' <a href="https://polymarket.com/event/{slug}">🔗</a>' if slug else ""
                    positions_block += f"  {i}. {emoji} {city} · {mtype} · {t['side']} · edge {edge:+.1f}% · ${float(t['size_usd']):.0f}{link}\n"
        except Exception as exc:
            logger.error(f"notify_scan_report: positions block error: {exc}")

    # --- Opened real positions ---
    real_positions_block = ""
    if real_order_ids:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                real_trades = await conn.fetch(
                    """SELECT ro.id, ro.side, ro.size_usd,
                              m.station_name, m.market_type, m.slug,
                              s.city, s.edge
                       FROM real_orders ro
                       LEFT JOIN markets m ON ro.market_id = m.market_id
                       LEFT JOIN signals s ON s.market_id = ro.market_id
                         AND s.created_at = (
                           SELECT MAX(s2.created_at) FROM signals s2 WHERE s2.market_id = ro.market_id
                         )
                       WHERE ro.relayer_order_id = ANY($1) ORDER BY ro.id""",
                    real_order_ids,
                )
            if real_trades:
                real_positions_block = "\n✅ <b>Открыто (реал):</b>\n"
                for i, t in enumerate(real_trades, 1):
                    emoji = "🟢" if t["side"] == "YES" else "🔴"
                    city = str(t.get("city") or t.get("station_name") or "").title() or "—"
                    if city and len(city) > 20:
                        city = city.split()[0]
                    mtype = {"max_temp":"макс","min_temp":"мин","range_temp":"диапазон"}.get(t.get("market_type") or "", "")
                    edge = float(t.get("edge") or 0) * 100
                    slug = t.get("slug") or ""
                    link = f' <a href="https://polymarket.com/event/{slug}">🔗</a>' if slug else ""
                    real_positions_block += f"  {i}. {emoji} {city} · {mtype} · {t['side']} · edge {edge:+.1f}% · ${float(t['size_usd']):.2f}{link}\n"
        except Exception as exc:
            logger.error(f"notify_scan_report: real positions block error: {exc}")

    # --- Skipped signals ---
    skipped_block = ""
    if skipped_details:
        from collections import Counter

        def _quality(reason: str) -> str:
            if "execution_quality=" in reason:
                return reason.split("execution_quality=")[-1].split()[0]
            if "entry_too_expensive" in reason:
                return "expensive"
            if "ensemble_mode=" in reason:
                return "ensemble"
            if "market_too_confident" in reason:
                return "confident"
            return "other"

        counts = Counter(_quality(sk["reason"]) for sk in skipped_details)
        parts = " · ".join(f"{q}: {n}" for q, n in sorted(counts.items(), key=lambda x: -x[1]))
        skipped_block = f"\n⛔ <b>Не вошли ({len(skipped_details)}):</b> {parts}\n"

    real_skipped_block = ""
    if real_skipped_details:
        from collections import Counter

        def _real_reason_bucket(reason: str) -> str:
            r = reason.lower()
            if "active risk" in r or "live exposure" in r or "drawdown" in r:
                return "risk_guard"
            if "open_positions" in r or "positions already open" in r or "already have" in r:
                return "exposure_cap"
            if "city" in r and "not allowed" in r:
                return "city"
            if "edge" in r:
                return "edge"
            if "entry" in r or "price" in r or "min order" in r:
                return "price"
            if "budget" in r or "clob" in r:
                return "budget"
            if "quality" in r or "confidence" in r:
                return "quality"
            return "other"

        counts = Counter(_real_reason_bucket(str(sk.get("reason") or "")) for sk in real_skipped_details)
        parts = " · ".join(f"{q}: {n}" for q, n in sorted(counts.items(), key=lambda x: -x[1]))
        real_skipped_block = (
            f"\n🛡 <b>Реал не вошёл ({len(real_skipped_details)}):</b> {parts}\n"
        )

    near_misses_block = ""
    if near_misses:
        lines = ["\n🎯 <b>Ближе всего к входу:</b>"]
        for idx, item in enumerate(near_misses, 1):
            city = str(item.get("city") or "unknown").title()
            side = str(item.get("side") or "—")
            target = str(item.get("target_date") or "—")
            temp_range = str(item.get("temp_range") or "").strip()
            edge_pct = float(item.get("edge_pct") or 0)
            price_cents = float(item.get("entry_price_cents") or 0)
            label = f"{city} {temp_range}".strip()
            url = str(item.get("url") or "")
            if url:
                label_html = f'<a href="{_html.escape(url, quote=True)}">{_html.escape(label)}</a>'
            else:
                label_html = _html.escape(label)
            reason_text = _html.escape(str(item.get("reason_display") or item.get("reason") or "отклонено"))
            lines.append(
                f"{idx}. {label_html} · <b>{side}</b> · {target} · "
                f"edge {edge_pct:.1f}% · ~{price_cents:.1f}¢\n"
                f"   ⛔ {reason_text}"
            )
            shadow = item.get("shadow") or {}
            if shadow:
                shadow_status = str(shadow.get("status") or "open")
                pnl = float(shadow.get("pnl_usd") or 0)
                roi = float(shadow.get("roi_pct") or 0)
                stake = float(shadow.get("stake_usd") or 0)
                status_label = (
                    "✅ WIN" if shadow_status == "resolved_win"
                    else "❌ LOSS" if shadow_status == "resolved_loss"
                    else "🟣 OPEN"
                )
                lines.append(
                    f"   🧪 Shadow ${stake:.2f}: {status_label} · "
                    f"{'+' if pnl > 0 else '-' if pnl < 0 else ''}${abs(pnl):.2f} ({roi:+.1f}%)"
                )
        near_misses_block = "\n".join(lines) + "\n"

    text = (
        header + demo_block + real_block + positions_block + real_positions_block
        + near_misses_block + skipped_block + real_skipped_block
    )

    # Save current scan stats for next scan's "previous" reference
    _save_scan_stats()

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception as exc:
            logger.error(f"notify_scan_report send error {admin_id}: {exc}")



async def run_reconciliation() -> dict:
    """
    Check recently closed markets and record actual outcomes via METAR.
    Runs every 30 minutes.
    """
    try:
        from services.resolution_tracker import run_reconciliation as _recon
        from services.official_real_reconciler import (
            reconcile_real_orders_from_polymarket,
        )
        from services.real_trader import (
            repair_premature_resolved_live_orders,
            resolve_real_orders,
        )

        official = await reconcile_real_orders_from_polymarket()
        if official.get("changed"):
            logger.warning(
                "official Polymarket reconciliation corrected "
                f"{official['changed']} real orders"
            )
        result = await _recon()
        repaired = await repair_premature_resolved_live_orders()
        if repaired:
            logger.warning(f"repair_premature_resolved_live_orders: {repaired} real orders reopened")
        settled = await resolve_real_orders()
        if settled:
            logger.info(f"resolve_real_orders: {settled} real orders settled")
        from services.near_miss_shadow import settle_near_miss_shadows

        shadow_settled = await settle_near_miss_shadows()
        if shadow_settled:
            logger.info(f"near-miss shadow trades settled: {shadow_settled}")
        logger.info(f"Reconciliation: {result}")
        result["shadow_settled"] = shadow_settled
        result["official_real"] = official
        return result
    except Exception as exc:
        logger.error(f"Reconciliation job failed: {exc}")
        return {"checked": 0, "resolved": 0, "errors": 1}


async def run_price_snapshot() -> int:
    """
    Save price snapshots for high-confidence tradeable markets.
    Runs every 5 minutes.
    """
    try:
        from db.database import get_pool
        from db.repo.market_repo import get_tradeable_markets

        markets = await get_tradeable_markets(limit=100, min_liquidity=500)
        if not markets:
            return 0

        pool = await get_pool()
        saved = 0
        async with pool.acquire() as conn:
            for market in markets:
                try:
                    await conn.execute(
                        """
                        INSERT INTO market_price_snapshots
                            (market_id, price_yes, price_no, best_bid, best_ask, spread, liquidity)
                        VALUES ($1,$2,$3,$4,$5,$6,$7)
                        """,
                        market["market_id"],
                        market.get("last_price_yes"),
                        market.get("last_price_no"),
                        market.get("best_bid"),
                        market.get("best_ask"),
                        market.get("spread"),
                        market.get("liquidity", 0),
                    )
                    saved += 1
                except Exception as exc:
                    logger.debug(f"Snapshot error for {market.get('market_id')}: {exc}")

        logger.debug(f"Price snapshots saved: {saved}/{len(markets)}")
        return saved
    except Exception as exc:
        logger.error(f"Price snapshot job failed: {exc}")
        return 0


async def run_demo_trading_on_signal(signal_id: int) -> None:
    """Open a demo portfolio trade for the given signal."""
    try:
        from services.demo_trader import open_demo_trade

        trade_id = await open_demo_trade(signal_id)
        if trade_id:
            logger.info(f"Demo trade opened: #{trade_id} for signal #{signal_id}")
    except Exception as exc:
        logger.error(f"Demo trading error for signal {signal_id}: {exc}")


async def run_portfolio_daily_snapshot() -> None:
    """Save periodic equity snapshot for all active demo strategies."""
    try:
        from config import DEMO_USER_ID
        from db.database import get_pool
        from db.repo.strategies_repo import get_all_strategies

        pool = await get_pool()
        for strat in await get_all_strategies():
            sid = strat["id"]
            try:
                async with pool.acquire() as conn:
                    portfolio = await conn.fetchrow(
                        "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2",
                        DEMO_USER_ID, sid,
                    )
                    if not portfolio:
                        continue

                    invested = float(portfolio["invested"])
                    equity = float(portfolio["bankroll"])
                    pnl_today = await conn.fetchval(
                        """
                        SELECT COALESCE(SUM(pnl), 0)
                        FROM paper_trades
                        WHERE user_id=$1 AND strategy_id=$2 AND status='closed' AND closed_at >= CURRENT_DATE
                        """,
                        DEMO_USER_ID, sid,
                    )
                    closed_today = await conn.fetchval(
                        """
                        SELECT COUNT(*)
                        FROM paper_trades
                        WHERE user_id=$1 AND strategy_id=$2 AND status='closed' AND closed_at >= CURRENT_DATE
                        """,
                        DEMO_USER_ID, sid,
                    )
                    open_count = await conn.fetchval(
                        "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND strategy_id=$2 AND status='open'",
                        DEMO_USER_ID, sid,
                    )
                    await conn.execute(
                        """
                        INSERT INTO portfolio_snapshots (user_id, strategy_id, equity, invested, pnl_today, open_trades, closed_today, ts)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,CURRENT_DATE)
                        ON CONFLICT (user_id, strategy_id, ts) DO UPDATE
                          SET equity=$3, invested=$4, pnl_today=$5, open_trades=$6, closed_today=$7
                        """,
                        DEMO_USER_ID, sid,
                        equity,
                        invested,
                        float(pnl_today or 0),
                        int(open_count or 0),
                        int(closed_today or 0),
                    )
                    logger.info(f"Strategy {sid} snapshot saved: equity=${equity:.2f}")
            except Exception as exc:
                logger.error(f"Portfolio snapshot error (strategy {sid}): {exc}")
    except Exception as exc:
        logger.error(f"Portfolio snapshot error: {exc}")


async def send_periodic_reports(bot) -> None:
    """Send separate Russian text reports for trading, calibration, and AI review."""
    try:
        from services.strategy_reporter import build_report_documents

        docs = await build_report_documents(report_hours=6, analytics_days=7)
        if not docs:
            return

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(
                    admin_id,
                    "Сформированы новые отчеты стратегии: торговля, калибровка и AI-разбор.",
                )
                for doc in docs:
                    file = BufferedInputFile(
                        doc["content"].encode("utf-8"),
                        filename=doc["filename"],
                    )
                    await bot.send_document(admin_id, file, caption=doc["caption"])
            except Exception as exc:
                logger.error(f"Periodic reports send failed for {admin_id}: {exc}")
    except Exception as exc:
        logger.error(f"Periodic reports build failed: {exc}")


async def send_daily_report(bot) -> None:
    """Send daily demo portfolio report to admins."""
    try:
        from datetime import date

        from config import PAPER_BANKROLL
        from services.calibration_tracker import check_readiness_for_real_money, get_calibration_report
        from services.demo_trader import get_demo_stats

        stats = await get_demo_stats(days=1)
        cal_1d = await get_calibration_report(days=1)
        cal_7d = await get_calibration_report(days=7)
        readiness = await check_readiness_for_real_money()
        if not stats:
            return

        equity = stats["equity"]
        roi = stats["roi_total"]
        pnl_today = stats["pnl_today"]
        winrate = stats["winrate"]
        closed_count = stats["closed_count"]
        wins = stats["wins"]
        losses = stats["losses"]
        open_count = stats["open_count"]

        roi_emoji = "📈" if roi >= 0 else "📉"
        sign = lambda value: "+" if value >= 0 else ""

        text = (
            f"📊 <b>Демо-портфель — Итоги дня {date.today()}</b>\n\n"
            f"💰 Баланс: <b>${equity:,.2f}</b> {roi_emoji} {sign(roi)}{roi:.1f}% от старта ${PAPER_BANKROLL:,.0f}\n"
            f"📅 PnL сегодня: <b>{sign(pnl_today)}${pnl_today:.2f}</b>\n\n"
            f"🎯 За сегодня:\n"
            f"  Закрыто сделок: {closed_count} ({wins}✅/{losses}❌)\n"
            f"  Winrate: {winrate:.0f}%\n"
            f"  Открытых позиций: {open_count}\n\n"
            f"🧪 <b>Калибровка сегодня:</b>\n"
            f"  Закрыто: {cal_1d['closed_trades']}  PnL: {sign(cal_1d['total_pnl'])}${cal_1d['total_pnl']:.2f}\n"
            f"  Winrate: {cal_1d['win_rate']:.0f}%  ROI: {sign(cal_1d['roi_pct'])}{cal_1d['roi_pct']:.1f}%"
        )

        # Edge bucket breakdown (7d)
        if cal_7d.get("edge_buckets"):
            text += "\n\n📊 <b>По силе сигнала (7д):</b>"
            for eb in cal_7d["edge_buckets"]:
                pnl_sign = "+" if eb["pnl"] >= 0 else ""
                text += f"\n  {eb['label']}: {eb['count']} сд. | WR {eb['win_rate']:.0f}% | {pnl_sign}${eb['pnl']:.2f}"

        # City leaderboard (7d, min 3 trades)
        cities = cal_7d.get("city_stats", [])
        if cities:
            top3 = cities[:3]
            bot3 = [c for c in cities if c["count"] >= 5][-3:]
            if top3:
                text += "\n\n🏆 <b>Лучшие города (7д):</b>"
                for c in top3:
                    text += f"\n  ✅ {c['city'].title()}: WR {c['win_rate']:.0f}% ({c['count']} сд.)"
            if bot3 and any(c["win_rate"] < 50 for c in bot3):
                text += "\n\n⚠️ <b>Проблемные города (7д):</b>"
                for c in reversed(bot3):
                    if c["win_rate"] < 50:
                        text += f"\n  ❌ {c['city'].title()}: WR {c['win_rate']:.0f}% ({c['count']} сд.)"

        # Top trades today
        if stats.get("closed_trades"):
            top = sorted(
                stats["closed_trades"],
                key=lambda trade: abs(float(trade.get("pnl") or 0)),
                reverse=True,
            )[:3]
            text += "\n\n🏅 <b>Топ сделки сегодня:</b>"
            for trade in top:
                pnl = float(trade.get("pnl") or 0)
                em = "✅" if pnl > 0 else "❌"
                text += f"\n  {em} {trade['side']} {str(trade.get('title', ''))[:40]} {sign(pnl)}${pnl:.2f}"

        # Readiness check
        ready_icon = "🟢" if readiness["ready"] else "🔴"
        text += f"\n\n{ready_icon} <b>Готовность к реальным деньгам: {readiness['progress']}</b>"
        for name, cr in readiness["criteria"].items():
            icon = "✅" if cr["pass"] else "❌"
            text += f"\n  {icon} {cr['need']}: {cr['value']}"

        # Calibration Health — bucket WR, Brier, Skills status
        try:
            from services.skills_system import load_skills as _load_skills
            skills = _load_skills()
            s_ver = skills.get("version", 0)
            s_wr = skills.get("performance", {}).get("win_rate", 0)
            s_trades = skills.get("trades_analyzed", 0)
            s_summary = (skills.get("llm_summary") or "")[:90]
            s_updated = (skills.get("post_trade_calibrated_at") or skills.get("generated_at") or "")[:10]

            brier = cal_7d.get("avg_brier")
            brier_str = f"{brier:.4f}" if brier else "n/a"
            brier_emoji = "🟢" if brier and brier < 0.18 else ("🟡" if brier and brier < 0.23 else "🔴")

            text += "\n\n🔬 <b>Calibration Health (7д):</b>"
            if brier:
                text += f"\n  Brier score: {brier_emoji} {brier_str} (цель &lt;0.18)"

            buckets = cal_7d.get("buckets", [])
            if buckets:
                text += "\n  Buckets (conviction → WR):"
                for b in buckets:
                    wr_b = b["win_rate"]
                    b_emoji = "✅" if wr_b >= 55 else ("⚠️" if wr_b >= 40 else "❌")
                    text += f"\n    {b['bucket']}%: {b['count']} сд. → WR {wr_b:.0f}% {b_emoji}"

            text += f"\n\n🧠 <b>Skills v{s_ver}</b> ({s_updated})"
            text += f"\n  Обучено на: {s_trades} сд. | WR {s_wr:.0f}%"
            if s_summary:
                text += f"\n  <i>{s_summary}</i>"
        except Exception as exc:
            logger.debug(f"Calibration health block error: {exc}")

        # Forecast accuracy block — city bias summary from METAR calibration
        try:
            from db.database import get_pool as _get_pool
            pool = await _get_pool()
            async with pool.acquire() as conn:
                city_rows = await conn.fetch(
                    """
                    SELECT city,
                           COUNT(*) as n,
                           ROUND(AVG(forecast_error_c)::numeric, 2) as bias,
                           ROUND(AVG(ABS(forecast_error_c))::numeric, 2) as mae
                    FROM forecast_calibration
                    WHERE resolved_at > NOW() - INTERVAL '7 days'
                    GROUP BY city HAVING COUNT(*) >= 2
                    ORDER BY ABS(AVG(forecast_error_c)) DESC
                    LIMIT 8
                    """
                )
            if city_rows:
                text += "\n\n🌡 <b>Точность прогноза по городам (7д):</b>"
                for row in city_rows:
                    bias_arrow = "↑" if row["bias"] > 0 else "↓"
                    text += (
                        f"\n  {row['city'].title()}: bias {row['bias']:+.1f}°C {bias_arrow}"
                        f" MAE {row['mae']:.1f}°C ({row['n']} obs)"
                    )
        except Exception as exc:
            logger.debug(f"Forecast accuracy block error: {exc}")

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception as exc:
                logger.error(f"Daily report send error for {admin_id}: {exc}")

        logger.info("Daily report sent")
    except Exception as exc:
        logger.error(f"Daily report error: {exc}")


async def send_daily_real_report(bot) -> None:
    """Daily real-wallet growth report based on live equity, not DB PnL."""
    try:
        from datetime import timezone, datetime
        from services.real_trader import get_real_budget_status
        from data.bot_settings import get_real_portfolio_start_usd
        from db.database import get_pool

        import json as _json, os as _os
        s = await get_real_budget_status()
        pool = await get_pool()

        clob = float(s.get("clob_balance_usd") or 0.0)
        in_positions = 0.0
        positions_pnl = None
        active_risk = float(s.get("in_open_orders") or 0.0)
        snapshot_age_min = None
        snapshot_source = "fallback"

        # Fallback only. The canonical capital metric is real_equity_snapshots:
        # live CLOB cash + live Polymarket position market value.
        _cache_path = Path(__file__).resolve().parents[1] / "balance_cache.json"
        try:
            with open(_cache_path) as _f:
                _bc = _json.load(_f)
            in_positions = float(_bc.get("positions_value") or 0.0)
            positions_pnl = float(_bc.get("positions_pnl")) if _bc.get("positions_pnl") is not None else None
        except Exception:
            in_positions = float(s.get("in_open_orders") or 0.0)  # fallback to cost basis

        total_wallet = clob + in_positions
        start_usd = get_real_portfolio_start_usd()
        now_utc = datetime.now(timezone.utc)
        today_ts = now_utc.date()
        today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)

        # Get live-equity snapshot for honest daily change.
        day_base_equity = None
        day_base_source = None
        async with pool.acquire() as conn:
            latest = await conn.fetchrow(
                """
                SELECT ts, cash_usd, positions_value_usd, equity_usd,
                       positions_pnl_usd, active_db_risk_usd, active_db_count, source
                FROM real_equity_snapshots
                ORDER BY ts DESC
                LIMIT 1
                """
            )
            if latest:
                clob = float(latest["cash_usd"] or 0)
                in_positions = float(latest["positions_value_usd"] or 0)
                total_wallet = float(latest["equity_usd"] or 0)
                positions_pnl = (
                    None if latest["positions_pnl_usd"] is None
                    else float(latest["positions_pnl_usd"])
                )
                active_risk = float(latest["active_db_risk_usd"] or 0)
                active_count = int(latest["active_db_count"] or 0)
                snapshot_age_min = max(0.0, (now_utc - latest["ts"]).total_seconds() / 60)
                snapshot_source = str(latest["source"] or "real_equity_snapshots")

            day_base = await conn.fetchrow(
                """
                SELECT ts, equity_usd
                FROM real_equity_snapshots
                WHERE ts < $1
                ORDER BY ts DESC
                LIMIT 1
                """,
                today_start,
            )
            if day_base:
                day_base_equity = float(day_base["equity_usd"] or 0)
                day_base_source = "live snapshot"
            else:
                prev = await conn.fetchrow(
                    """
                    SELECT equity
                    FROM portfolio_snapshots
                    WHERE user_id=1 AND strategy_id=0 AND ts < $1
                    ORDER BY ts DESC
                    LIMIT 1
                    """,
                    today_ts,
                )
                if prev:
                    day_base_equity = float(prev["equity"])
                    day_base_source = "daily snapshot"

            # Today's closed trades
            today_closed = await conn.fetch(
                """SELECT status, pnl_usd FROM real_orders
                   WHERE user_id=1 AND status IN ('resolved_win','resolved_loss')
                     AND resolved_at >= $1""",
                today_start,
            )
            if not latest:
                active_count = await conn.fetchval(
                    """SELECT COUNT(*) FROM real_orders ro
                       LEFT JOIN markets m ON ro.market_id = m.market_id
                       WHERE ro.user_id=1 AND ro.status IN ('open','filled')
                         AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)"""
                )

            # Save compatibility daily snapshot for dashboards, but source-of-truth
            # remains real_equity_snapshots.
            pnl_today = sum(float(r["pnl_usd"] or 0) for r in today_closed)
            try:
                await conn.execute(
                    """INSERT INTO portfolio_snapshots (user_id, strategy_id, ts, equity, invested, pnl_today, open_trades, closed_today)
                       VALUES (1, 0, $1, $2, $3, $4, $5, $6)
                       ON CONFLICT (user_id, strategy_id, ts) DO UPDATE
                       SET equity=$2, invested=$3, pnl_today=$4, open_trades=$5, closed_today=$6""",
                    today_ts, total_wallet, in_positions, pnl_today, active_count, len(today_closed),
                )
            except Exception as _e:
                logger.warning(f"snapshot save: {_e}")

        sign = lambda v: "+" if v >= 0 else ""
        fmt_delta = lambda v: f"{'+' if v >= 0 else '-'}${abs(v):.2f}"
        total_delta = total_wallet - start_usd
        arrow = "📈" if total_delta >= 0 else "📉"

        day_line = ""
        day_delta = None
        if day_base_equity is not None:
            day_delta = total_wallet - day_base_equity
            day_pct = day_delta / day_base_equity * 100 if day_base_equity > 0 else 0
            day_arrow = "📈" if day_delta >= 0 else "📉"
            day_line = (
                f"{day_arrow} Live Δ за день: <b>{fmt_delta(day_delta)}</b> "
                f"({sign(day_pct)}{day_pct:.1f}%, база: {day_base_source})\n"
            )

        wins_today = sum(1 for r in today_closed if r["status"] == "resolved_win")
        losses_today = sum(1 for r in today_closed if r["status"] == "resolved_loss")
        trades_line = ""
        if today_closed:
            trades_line = (
                f"🎯 Закрытые сделки DB: {wins_today}✅ / {losses_today}❌  |  "
                f"DB PnL: {fmt_delta(pnl_today)}\n"
            )
            if day_delta is not None and pnl_today > 0 and day_delta < 0:
                trades_line += "⚠️ DB PnL положительный, но live equity ниже — смотрим только капитал.\n"

        from data.bot_settings import get_real_goal_usd
        _goal = get_real_goal_usd()
        progress_pct = min(total_wallet / _goal * 100, 100)
        goal_bar = f"{'█' * int(progress_pct / 5)}{'░' * (20 - int(progress_pct / 5))}"

        clob_warn = "\n⚠️ <b>CLOB < $10 — пополните кошелёк!</b>" if clob < 10 else ""
        pnl_line = ""
        if positions_pnl is not None:
            pnl_line = f"📈 PnL открытых позиций: {fmt_delta(positions_pnl)}\n"
        age_line = ""
        if snapshot_age_min is not None:
            age_line = f"🧾 Источник: live equity snapshot ({snapshot_source}, {snapshot_age_min:.0f} мин назад)\n"

        text = (
            f"💰 <b>Кошелёк {today_ts}</b>\n\n"
            f"{arrow} Live equity: <b>${total_wallet:.2f}</b>  (старт ${start_usd:.0f}, {fmt_delta(total_delta)})\n"
            f"💵 CLOB: ${clob:.2f}  |  Позиции: ${in_positions:.2f}\n"
            f"{pnl_line}"
            f"🛡 Активный риск бота: ${active_risk:.2f} / {active_count} поз.\n"
            f"{day_line}"
            f"{trades_line}"
            f"{age_line}"
            f"\n🎯 Цель ${_goal:.0f}: {progress_pct:.0f}%\n{goal_bar}\n"
            f"{clob_warn}"
        )

        for admin_id in ADMIN_IDS:
            try:
                from services.report_change_gate import send_if_changed
                await send_if_changed(bot, admin_id, text, channel="wallet", parse_mode="HTML")
            except Exception as exc:
                logger.error(f"Daily real report send error {admin_id}: {exc}")

        logger.info("Daily real report change gate checked")
    except Exception as exc:
        logger.error(f"Daily real report error: {exc}")


async def send_daily_briefing(bot) -> None:
    """
    Unified daily briefing at 23:10 UTC with attached files:
    - AI daily analysis .md
    - Demo open positions CSV
    - Real open positions CSV
    """
    try:
        import re
        from datetime import date, datetime, timezone
        from pathlib import Path
        from aiogram.types import BufferedInputFile

        today = date.today()
        sign = lambda v: "+" if v >= 0 else ""

        # --- Demo stats ---
        from services.demo_trader import get_demo_stats
        from services.calibration_tracker import get_calibration_report
        demo = await get_demo_stats(days=1)
        cal7 = await get_calibration_report(days=7)

        equity = demo["equity"] if demo else 0.0
        roi = demo["roi_total"] if demo else 0.0
        closed = demo["closed_count"] if demo else 0
        wins_d = demo["wins"] if demo else 0
        losses_d = demo["losses"] if demo else 0
        wr_d = demo["winrate"] if demo else 0.0
        open_d = demo["open_count"] if demo else 0

        # --- Real stats ---
        from services.real_trader import get_real_budget_status
        from db.database import get_pool
        s = await get_real_budget_status()
        clob = s.get("clob_balance_usd") or 0.0
        in_pos = float(s.get("in_open_orders") or 0)
        pool = await get_pool()
        async with pool.acquire() as conn:
            real_stats = await conn.fetchrow(
                """SELECT
                    COALESCE(SUM(pnl_usd) FILTER (WHERE status IN ('resolved_win','resolved_loss')), 0) AS total_pnl,
                    COUNT(*) FILTER (WHERE status = 'resolved_win') AS wins,
                    COUNT(*) FILTER (WHERE status = 'resolved_loss') AS losses,
                    COUNT(*) FILTER (
                        WHERE ro.status IN ('open','filled')
                          AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
                    ) AS active
                   FROM real_orders ro
                   LEFT JOIN markets m ON ro.market_id = m.market_id
                   WHERE ro.user_id = 1"""
            )
        total_pnl_r = float(real_stats["total_pnl"])
        wins_r = int(real_stats["wins"])
        losses_r = int(real_stats["losses"])
        active_r = int(real_stats["active"])
        wr_r = round(wins_r / (wins_r + losses_r) * 100, 1) if (wins_r + losses_r) > 0 else 0.0

        # --- Daily analysis .md: extract key sections ---
        analysis_path = Path(__file__).resolve().parents[1] / "daily_analysis" / f"{today}.md"
        main_conclusion = ""
        model_note = ""
        if analysis_path.exists():
            md_text = analysis_path.read_text(encoding="utf-8")
            # Extract "Главный вывод"
            m = re.search(r"\*\*Главный вывод[:\*]*\*?\*?[:\s]+(.*?)(?:\n\n|\Z)", md_text, re.DOTALL)
            if m:
                main_conclusion = m.group(1).strip().replace("\n", " ")[:280]
            # Extract model note (ECMWF/GFS mentions)
            m2 = re.search(r"(ECMWF[^\n.]{0,200})", md_text)
            if m2:
                model_note = m2.group(1).strip()[:200]

        # --- City WR (7d) ---
        cities = cal7.get("city_stats", []) if cal7 else []
        top_cities = [c for c in cities if c.get("count", 0) >= 3][:3]
        weak_cities = [c for c in reversed(cities) if c.get("count", 0) >= 3 and c.get("win_rate", 100) < 60][:3]

        # --- Skills ---
        from services.skills_system import load_skills
        skills = load_skills()
        s_ver = skills.get("version", 0)
        s_summary = (skills.get("llm_summary") or "")[:120]
        paused = skills.get("rules", {}).get("paused_cities", [])

        # --- Compose message ---
        text = f"📅 <b>Ежедневный анализ — {today}</b>\n\n"

        text += (
            f"📊 <b>Демо:</b> ${equity:,.2f} ({sign(roi)}{roi:.1f}%) · "
            f"Закрыто: {closed} ({wins_d}✅/{losses_d}❌ WR {wr_d:.0f}%) · {open_d} открытых\n"
        )
        text += (
            f"💰 <b>Реал:</b> ${clob + in_pos:.2f} (CLOB ${clob:.2f}) · "
            f"PnL: {sign(total_pnl_r)}${total_pnl_r:.2f} · "
            f"{wins_r}✅/{losses_r}❌ WR {wr_r:.0f}% · {active_r} поз.\n"
        )

        if main_conclusion:
            text += f"\n🔍 <b>Главный вывод:</b> {main_conclusion}\n"

        if model_note:
            text += f"\n🌦 {model_note}\n"

        if top_cities:
            top_str = ", ".join(f"{c['city'].title()} WR {c['win_rate']:.0f}%" for c in top_cities)
            text += f"\n🏆 <b>Лучшие (7д):</b> {top_str}\n"
        if weak_cities:
            weak_str = ", ".join(f"{c['city'].title()} WR {c['win_rate']:.0f}%" for c in weak_cities)
            text += f"⚠️ <b>Слабые (7д):</b> {weak_str}\n"

        text += f"\n⚙️ <b>Skills v{s_ver}:</b> {s_summary}"
        if paused:
            text += f"\n  Пауза: {', '.join(paused)}"

        text += f"\n\n📎 <i>AI-анализ · Демо CSV · Реал CSV — файлами ниже</i>"

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML", disable_web_page_preview=True)
            except Exception as exc:
                logger.error(f"Daily briefing message error {admin_id}: {exc}")

        # --- File 1: daily analysis .md ---
        stamp = today.strftime("%Y-%m-%d")
        if analysis_path.exists():
            md_bytes = analysis_path.read_bytes()
            md_file = BufferedInputFile(md_bytes, filename=f"analysis_{stamp}.md")
            for admin_id in ADMIN_IDS:
                try:
                    await bot.send_document(admin_id, md_file, caption=f"📁 AI-анализ {stamp}")
                except Exception as exc:
                    logger.error(f"Daily briefing md send error {admin_id}: {exc}")

        # --- File 2: Demo open positions CSV ---
        try:
            from bot.handlers.portfolio import _build_open_positions_data, _positions_csv_bytes
            demo_trades = await _build_open_positions_data(pool)
            if demo_trades:
                csv_demo = _positions_csv_bytes(demo_trades)
                demo_file = BufferedInputFile(csv_demo, filename=f"demo_positions_{stamp}.csv")
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_document(
                            admin_id, demo_file,
                            caption=f"📊 Демо позиции ({len(demo_trades)}) — {stamp}",
                        )
                    except Exception as exc:
                        logger.error(f"Demo CSV send error {admin_id}: {exc}")
        except Exception as exc:
            logger.warning(f"Demo CSV build error: {exc}")

        # --- File 3: Real open positions CSV ---
        try:
            from bot.handlers.real_portfolio import _build_real_positions_data, _real_positions_csv
            real_rows = await _build_real_positions_data(pool)
            if real_rows:
                csv_real = _real_positions_csv(real_rows)
                real_file = BufferedInputFile(csv_real, filename=f"real_positions_{stamp}.csv")
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_document(
                            admin_id, real_file,
                            caption=f"💰 Реал позиции ({len(real_rows)}) — {stamp}",
                        )
                    except Exception as exc:
                        logger.error(f"Real CSV send error {admin_id}: {exc}")
        except Exception as exc:
            logger.warning(f"Real CSV build error: {exc}")

        logger.info(f"Daily briefing sent for {today}")
    except Exception as exc:
        logger.error(f"Daily briefing error: {exc}")


async def run_ai_calibration_check(bot) -> None:
    """Weekly AI strategy calibration check or drawdown review."""
    try:
        from services.ai_calibrator import run_ai_calibration

        result = await run_ai_calibration()
        if not result.get("triggered") or not result.get("analysis"):
            return

        trigger = result["reason"]
        analysis = result["analysis"]
        equity = result.get("equity", 0)
        roi_3d = result.get("roi_3d_pct", 0)

        trigger_label = "⚠️ Просадка" if trigger == "drawdown" else "📅 Еженедельная проверка"
        sign = lambda value: "+" if value >= 0 else ""

        text = (
            f"🤖 <b>AI Калибровка стратегии</b> [{trigger_label}]\n\n"
            f"Баланс: ${equity:.2f} | ROI 3д: {sign(roi_3d)}{roi_3d:.1f}%\n\n"
            f"{analysis[:3500]}"
        )

        for admin_id in ADMIN_IDS:
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception as exc:
                logger.error(f"AI calibration notify error {admin_id}: {exc}")

        logger.info(f"AI calibration sent ({trigger})")
    except Exception as exc:
        logger.error(f"AI calibration check error: {exc}")


async def run_skills_update(force: bool = False) -> dict:
    """Data-driven city bias updates only. LLM rule generation DISABLED."""
    result = {"status": "skipped", "reason": "LLM calibration disabled"}
    try:
        from services.skills_system import update_city_biases_from_calibration
        updated = await update_city_biases_from_calibration()
        if updated:
            n = len(updated)
            logger.info("City bias auto-update: %d cities adjusted" % n)
        result["city_biases_updated"] = len(updated) if updated else 0
    except Exception as exc:
        logger.debug("City bias update skipped: %s" % exc)
    return result


async def run_post_trade_calibration(force: bool = False) -> dict:
    """
    Scheduled post-trade self-calibration via OpenAI.
    Runs every 8 hours regardless of trade count (force=True).
    Also triggered event-driven after each reconciliation batch.
    """
    try:
        from services.post_trade_self_calibrator import run_post_trade_analysis
        result = await run_post_trade_analysis(settled_count=99, force=force)
        if result.get("triggered"):
            logger.info(
                f"Scheduled post-trade calibration: v{result.get('version')} | "
                f"WR={result.get('win_rate')}% | {result.get('summary', '')[:80]}"
            )
        else:
            logger.debug(f"Post-trade calibration skipped: {result.get('reason')}")
        return result
    except Exception as exc:
        logger.error(f"Post-trade calibration error: {exc}")
        return {"triggered": False, "reason": str(exc)}


async def run_city_audit(bot=None) -> dict:
    """
    Audit all cities every 12 hours.
    Auto-disables cities with WR<45%, PF<1, or negative PnL.
    Refreshes city stats cache in real_trader.
    Notifies admin if cities are disabled/enabled.
    """
    try:
        from data.city_performance import run_city_audit as _audit, get_all_city_stats
        from services.real_trader import set_city_stats_cache

        result = await _audit()
        # Refresh cache for score-based sizing
        stats = await get_all_city_stats()
        set_city_stats_cache(stats)

        newly_disabled = result.get("newly_disabled", [])
        newly_enabled = result.get("newly_enabled", [])

        if newly_disabled or newly_enabled:
            lines = ["🏙 <b>City Audit</b>"]
            if newly_disabled:
                lines.append(f"🔴 Автоотключено: {', '.join(c.title() for c in newly_disabled)}")
            if newly_enabled:
                lines.append(f"🟢 Автовключено: {', '.join(c.title() for c in newly_enabled)}")
            auto_dis = result.get("auto_disabled", [])
            if auto_dis:
                lines.append(f"⛔ Всего отключено: {', '.join(c.title() for c in auto_dis)}")
            msg = "\n".join(lines)
            if bot:
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_message(admin_id, msg, parse_mode="HTML")
                    except Exception as exc:
                        logger.error(f"city_audit notify error {admin_id}: {exc}")

        logger.info(f"City audit done: {result['total_cities']} cities, auto_disabled={result['auto_disabled']}")
        return result
    except Exception as exc:
        logger.error(f"City audit error: {exc}")
        return {"error": str(exc)}


async def run_trade_pattern_analysis(bot=None) -> str:
    """
    After reconciliation: analyze winning/losing patterns.
    Returns formatted report string.
    """
    try:
        from services.trade_analyzer import format_analysis_report
        report = await format_analysis_report()
        logger.info("Trade pattern analysis completed")
        return report
    except Exception as exc:
        logger.error(f"Trade pattern analysis error: {exc}")
        return f"Ошибка анализа: {exc}"
