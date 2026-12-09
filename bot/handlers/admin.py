"""\nAdmin handlers — weather bot admin panel.\n"""
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command

from config import ADMIN_IDS
from bot.keyboards import back_kb
from bot.utils import safe_truncate, fmt_market_title

router = Router()


def _is_admin(message: Message) -> bool:
    return message.from_user.id in ADMIN_IDS


@router.message(F.text == "🛠 Управление")
@router.message(F.text == "🛠 Админ")
async def cmd_admin(message: Message):
    if not _is_admin(message):
        return

    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        market_count = await conn.fetchval(
            "SELECT COUNT(*) FROM markets WHERE is_active=TRUE"
        )
        weather_count = await conn.fetchval(
            "SELECT COUNT(*) FROM markets WHERE is_active=TRUE AND market_type IN ('max_temp','min_temp','range_temp','precip','hurricane')"
        )
        signal_count_24h = await conn.fetchval(
            "SELECT COUNT(*) FROM signals WHERE created_at > NOW() - INTERVAL '24 hours'"
        )
        buy_signals_24h = await conn.fetchval(
            "SELECT COUNT(*) FROM signals "
            "WHERE created_at > NOW() - INTERVAL '24 hours' AND advice IN ('BUY_YES','BUY_NO')"
        )
        user_count = await conn.fetchval("SELECT COUNT(*) FROM users")
        pending_orders = await conn.fetchval(
            "SELECT COUNT(*) FROM real_orders WHERE status='pending_stub'"
        )

    from bot.keyboards import admin_panel_kb
    await message.answer(
        f"🛠 <b>Управление</b>\n\n"
        f"👥 Пользователей: {user_count}\n"
        f"🌤 Погодных рынков: {weather_count} / {market_count}\n"
        f"⚡ Сигналов за 24ч: {signal_count_24h} ({buy_signals_24h} BUY)\n"
        f"⏳ Ордеров ожидает: {pending_orders}\n\n"
        f"<b>Действия:</b>\n"
        f"🔄 <b>Запустить скан</b> — немедленный скан погодных рынков\n"
        f"📊 <b>Калибровка</b> — точность прогнозов по confidence-буккетам\n"
        f"🧠 <b>Просмотр Skills</b> — текущие правила и biases по городам\n"
        f"⚡ <b>Обновить Skills</b> — пересчёт правил через LLM по последним сделкам\n"
        f"🔧 <b>Force Settle</b> — закрыть просроченные открытые позиции вручную\n"
        f"🗄 <b>Статистика БД</b> — детальные счётчики таблиц",
        parse_mode="HTML",
        reply_markup=admin_panel_kb()
    )


@router.callback_query(F.data.startswith("admin:"))
async def cb_admin_action(cb: CallbackQuery):
    """Dispatch admin panel button actions."""
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("⛔ Нет доступа", show_alert=True)
        return
    action = cb.data.split(":")[1]
    await cb.answer()

    if action == "scan":
        msg = await cb.message.answer("🔄 Запускаю погодный скан...")
        try:
            from scheduler.tasks import notify_scan_report, run_weather_scan
            results = await run_weather_scan()
            await msg.delete()
            await notify_scan_report(cb.bot, results)
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка: {e}")

    elif action == "calibration":
        msg = await cb.message.answer("Загружаю калибровочный отчёт...")
        try:
            from services.calibration_tracker import get_calibration_report
            r30 = await get_calibration_report(days=30)
            r7 = await get_calibration_report(days=7)
            lines = ["<b>Калибровочный отчёт</b>", "", "<b>За 30 дней:</b>",
                     f"  Открыто: {r30['open_trades']} | Закрыто: {r30['closed_trades']}"]
            if r30['closed_trades'] > 0:
                s = "+" if r30['total_pnl'] >= 0 else ""
                lines += [f"  Win rate: <b>{r30['win_rate']}%</b>",
                          f"  PnL: <b>{s}${r30['total_pnl']:.2f}</b> (ROI {r30['roi_pct']:+.2f}%)",
                          f"  Avg edge: {r30['avg_edge_pct']:.1f}%"]
                if r30.get('avg_brier') is not None:
                    lines.append(f"  Brier score: {r30['avg_brier']:.4f}")
            lines += ["", "<b>За 7 дней:</b>",
                      f"  Открыто: {r7['open_trades']} | Закрыто: {r7['closed_trades']}"]
            if r7['closed_trades'] > 0:
                s = "+" if r7['total_pnl'] >= 0 else ""
                lines.append(f"  Win rate: <b>{r7['win_rate']}%</b>")
                lines.append(f"  PnL: <b>{s}${r7['total_pnl']:.2f}</b>")
            if r30.get('buckets'):
                lines += ["", "<b>Калибровка по confidence:</b>"]
                for b in r30['buckets']:
                    lines.append(f"  {b['bucket']}%: {b['count']} сделок, win {b['win_rate']}%, pnl ${b['pnl']:+.2f}")
            await msg.edit_text("\n".join(lines), parse_mode="HTML")
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка: {e}")

    elif action == "skills":
        from services.skills_system import load_skills, format_skills_for_display
        skills = load_skills()
        text = format_skills_for_display(skills)
        await cb.message.answer(safe_truncate(text, 4000), parse_mode="HTML")

    elif action == "update_skills":
        msg = await cb.message.answer("🧠 Запускаю обновление Skills...")
        try:
            from services.skills_system import analyze_and_update_skills
            result = await analyze_and_update_skills(force=True)
            if result.get("updated"):
                await msg.edit_text(
                    f"✅ <b>Skills обновлены до v{result['version']}</b>\n"
                    f"Сделок проанализировано: {result['trades_analyzed']}\n\n"
                    f"<i>{result.get('summary', '')[:500]}</i>",
                    parse_mode="HTML"
                )
            else:
                await msg.edit_text(f"⏭ Обновление пропущено: {result.get('reason')}")
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка: {e}")

    elif action == "force_settle":
        msg = await cb.message.answer("🔧 Запускаю force settle...")
        try:
            from services.resolution_tracker import reconcile_open_trades
            result = await reconcile_open_trades()
            closed = result.get("closed", 0)
            errors = result.get("errors", 0)
            await msg.edit_text(f"✅ Force settle: закрыто {closed}, ошибок {errors}")
        except Exception as e:
            await msg.edit_text(f"❌ Ошибка: {e}")

    elif action == "db_stats":
        from db.database import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            stats = {}
            for tbl in ["markets", "signals", "paper_trades", "calibration_trades",
                        "portfolio_snapshots", "resolutions", "users"]:
                stats[tbl] = await conn.fetchval(f"SELECT COUNT(*) FROM {tbl}")
        lines = ["🗄 <b>Статистика БД</b>\n"]
        for tbl, cnt in stats.items():
            lines.append(f"  {tbl}: <b>{cnt:,}</b>")
        await cb.message.answer("\n".join(lines), parse_mode="HTML")

    elif action == "portfolios":
        from data.portfolio_settings import get_portfolio_settings
        from bot.keyboards import portfolio_manage_kb
        s = get_portfolio_settings()
        await cb.message.edit_text(
            "<b>📁 Управление портфелями</b>\n\nВключай/выключай отображение разделов портфеля.",
            parse_mode="HTML",
            reply_markup=portfolio_manage_kb(s["demo_enabled"], s["real_enabled"]),
        )


    elif action == "budget":
        from data.bot_settings import get_real_budget_usd, get_real_bet_range
        from services.real_trader import get_real_budget_status
        from bot.keyboards import real_budget_kb
        current = get_real_budget_usd()
        bet_min, bet_max = get_real_bet_range()
        s2 = await get_real_budget_status()
        pnl = s2.get("realized_pnl", 0.0)
        pnl_str = f"{'+' if pnl >= 0 else ''}${pnl:.2f}"
        wins = s2.get("wins", 0)
        losses = s2.get("losses", 0)
        text = (
            "💰 <b>Настройки реального трейдера</b>\n\n"
            f"В игре: <b>${s2['spent_usd']:.2f}</b> / ${current:.2f}  "
            f"(остаток ${s2['remaining_usd']:.2f})\n"
            f"Закрыто: {wins}W / {losses}L · PnL: <b>{pnl_str}</b>\n"
            f"Ставки: <b>${bet_min:.2f} – ${bet_max:.2f}</b>"
        )
        await cb.message.answer(text, parse_mode="HTML",
            reply_markup=real_budget_kb(current, bet_min, bet_max))
@router.callback_query(F.data == "back:admin")
async def cb_back_admin(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return
    await cb.answer()
    from bot.keyboards import admin_panel_kb
    await cb.message.edit_text("Панель управления:", reply_markup=admin_panel_kb())


@router.callback_query(F.data.startswith("portfoliomng:"))
async def cb_portfolio_manage(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("Нет доступа", show_alert=True)
        return
    parts = cb.data.split(":")
    which = parts[2]  # demo or real
    from data.portfolio_settings import get_portfolio_settings, save_portfolio_settings
    from bot.keyboards import portfolio_manage_kb
    s = get_portfolio_settings()
    key = f"{which}_enabled"
    s[key] = not s.get(key, True)
    save_portfolio_settings(s)
    label = "Демо-портфель" if which == "demo" else "Реальный портфель"
    state = "включён" if s[key] else "выключен"
    await cb.answer(f"{label} {state}", show_alert=True)
    await cb.message.edit_reply_markup(
        reply_markup=portfolio_manage_kb(s["demo_enabled"], s["real_enabled"])
    )

@router.message(Command("scan"))
async def cmd_scan(message: Message):
    if not _is_admin(message):
        return

    msg = await message.answer("🔄 Запускаю погодный скан...")

    try:
        from scheduler.tasks import run_weather_scan, notify_scan_report
        results = await run_weather_scan()
        await msg.delete()
        await notify_scan_report(message.bot, results)
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {e}")


@router.message(Command("top_signals"))
async def cmd_top_signals(message: Message):
    if not _is_admin(message):
        return

    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""\n            SELECT s.*, m.title, m.liquidity\n            FROM signals s JOIN markets m ON s.market_id=m.market_id\n            WHERE s.advice IN ('BUY_YES','BUY_NO')\n              AND s.created_at > NOW() - INTERVAL '24 hours'\n            ORDER BY ABS(s.edge) DESC LIMIT 10\n        """)

    if not rows:
        await message.answer("📭 Нет BUY сигналов за 24ч")
        return

    lines = ["🏆 <b>Топ BUY сигналы (24ч):</b>\n"]
    for i, r in enumerate(rows, 1):
        edge = float(r["edge"]) * 100
        emoji = "🟢" if r["advice"] == "BUY_YES" else "🔴"
        lines.append(
            f"{i}. {emoji} <b>{fmt_market_title(str(r['title']))}</b>\n"
            f"   {r['advice']} | Edge: {edge:+.1f}% | "
            f"Kelly: ${float(r.get('position_usd') or 0):.2f} | "
            f"💧${float(r['liquidity']):,.0f}\n"
        )

    await message.answer(safe_truncate("\n".join(lines), 4000), parse_mode="HTML")


@router.message(Command("calibration"))
async def cmd_calibration(message: Message):
    """Show calibration / paper trading report."""
    if not _is_admin(message):
        return

    msg = await message.answer("Загружаю калибровочный отчёт...")

    try:
        from services.calibration_tracker import get_calibration_report
        r30 = await get_calibration_report(days=30)
        r7 = await get_calibration_report(days=7)

        lines = ["<b>Калибровочный отчёт</b>", ""]
        lines.append("<b>За 30 дней:</b>")
        lines.append(f"  Открыто: {r30['open_trades']} | Закрыто: {r30['closed_trades']}")
        if r30['closed_trades'] > 0:
            pnl_sign = "+" if r30['total_pnl'] >= 0 else ""
            lines.append(f"  Win rate: <b>{r30['win_rate']}%</b>")
            lines.append(f"  PnL: <b>{pnl_sign}${r30['total_pnl']:.2f}</b> (ROI {r30['roi_pct']:+.2f}%)")
            lines.append(f"  Avg edge: {r30['avg_edge_pct']:.1f}%")
            if r30.get('avg_brier') is not None:
                lines.append(f"  Brier score: {r30['avg_brier']:.4f}")

        lines.append("")
        lines.append("<b>За 7 дней:</b>")
        lines.append(f"  Открыто: {r7['open_trades']} | Закрыто: {r7['closed_trades']}")
        if r7['closed_trades'] > 0:
            pnl_sign = "+" if r7['total_pnl'] >= 0 else ""
            lines.append(f"  Win rate: <b>{r7['win_rate']}%</b>")
            lines.append(f"  PnL: <b>{pnl_sign}${r7['total_pnl']:.2f}</b>")

        if r30.get('buckets'):
            lines.append("")
            lines.append("<b>Калибровка по confidence:</b>")
            for b in r30['buckets']:
                lines.append(
                    f"  {b['bucket']}%: {b['count']} сделок, "
                    f"win {b['win_rate']}%, pnl ${b['pnl']:+.2f}"
                )

        lines.append("")
        lines.append("<i>/force_settle — принудительно закрыть просроченные</i>")

        await msg.edit_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"Ошибка: {e}")


@router.message(Command("force_settle"))
async def cmd_force_settle(message: Message):
    """Force run reconciliation to settle expired calibration trades."""
    if not _is_admin(message):
        return

    msg = await message.answer("Запускаю принудительное закрытие...")
    try:
        from scheduler.tasks import run_reconciliation
        result = await run_reconciliation()
        text = (
            "<b>Reconciliation завершён</b>\n\n"
            f"Проверено рынков: {result.get('checked', 0)}\n"
            f"Разрешено: {result.get('resolved', 0)}\n"
            f"Settled trades: {result.get('settled_trades', 0)}\n"
            f"Ошибки: {result.get('errors', 0)}"
        )
        await msg.edit_text(text, parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"Ошибка: {e}")


@router.message(Command("db_stats"))
async def cmd_db_stats(message: Message):
    if not _is_admin(message):
        return

    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        signals_by_advice = await conn.fetch("""\n            SELECT advice, COUNT(*) as cnt, ROUND(AVG(ABS(edge))*100, 1) as avg_edge_pct\n            FROM signals WHERE created_at > NOW() - INTERVAL '7 days'\n            GROUP BY advice ORDER BY cnt DESC\n        """)
        top_cities = await conn.fetch("""\n            SELECT\n                SPLIT_PART(title, ' in ', 2) as city_part,\n                COUNT(*) as cnt,\n                ROUND(AVG(liquidity)) as avg_liq\n            FROM markets\n            WHERE title ILIKE '%temperature%' AND is_active=TRUE\n            GROUP BY city_part ORDER BY avg_liq DESC LIMIT 8\n        """)
        orders_status = await conn.fetch("""\n            SELECT status, COUNT(*) as cnt FROM real_orders GROUP BY status\n        """)

    # Reconciliation analytics
    try:
        from services.resolution_tracker import get_analytics
        analytics = await get_analytics(days=7)
    except Exception:
        analytics = {}

    lines = ["📊 <b>Статистика (7 дней)</b>\n\n<b>Сигналы:</b>"]
    for s in signals_by_advice:
        lines.append(f"  {s['advice']}: {s['cnt']} шт, avg edge {s['avg_edge_pct']}%")

    if analytics:
        lines.append(
            f"\n<b>Разрешения (paper):</b>\n"
            f"  Разрешено рынков: {analytics.get('resolved_markets', 0)}\n"
            f"  Paper trades: {analytics.get('paper_trades', 0)}\n"
            f"  Win rate: {analytics.get('win_rate', 0):.1f}%\n"
            f"  Total PnL: ${analytics.get('total_pnl', 0):+.2f}\n"
            f"  Avg edge: {analytics.get('avg_edge_pct', 0):.1f}%"
        )

    lines.append("\n<b>Топ города (ликвидность):</b>")
    for c in top_cities:
        city = str(c["city_part"] or "").split(" on ")[0][:25]
        lines.append(f"  {city}: {c['cnt']} рынков, ${int(c['avg_liq']):,}")

    lines.append("\n<b>Ордера:</b>")
    for o in orders_status:
        lines.append(f"  {o['status']}: {o['cnt']}")

    await message.answer(safe_truncate("\n".join(lines), 4000), parse_mode="HTML")


@router.message(Command("skills"))
async def cmd_skills(message: Message):
    """Show current trading_skills.json state."""
    if not _is_admin(message):
        return

    msg = await message.answer("🧠 Загружаю Skills System...")
    try:
        from services.skills_system import format_skills_for_display, load_skills
        skills = load_skills()
        text = format_skills_for_display(skills)
        await msg.edit_text(text, parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {e}")


@router.message(Command("update_skills"))
async def cmd_update_skills(message: Message):
    """Force-run LLM analysis of closed trades and update skills."""
    if not _is_admin(message):
        return

    msg = await message.answer("🔄 Запускаю LLM анализ сделок...")
    try:
        from scheduler.tasks import run_skills_update
        result = await run_skills_update(force=True)
        status = result.get("status", "unknown")
        if status == "updated":
            v = result.get("version", "?")
            trades = result.get("trades_analyzed", 0)
            await msg.edit_text(
                f"✅ <b>Skills обновлены до v{v}</b>\n"
                f"Проанализировано сделок: {trades}",
                parse_mode="HTML",
            )
        elif status == "not_enough_data":
            need = result.get("need", 5)
            have = result.get("have", 0)
            await msg.edit_text(
                f"⏳ Недостаточно данных: {have}/{need} закрытых сделок"
            )
        else:
            await msg.edit_text(f"ℹ️ {status}: {result.get('message', '')}")
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка: {e}")



@router.callback_query(F.data.startswith("rbudget:"))
async def cb_real_budget(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("no access", show_alert=True)
        return

    parts = cb.data.split(":")
    param = parts[1]  # budget / bet_min / bet_max / noop
    if param == "noop":
        await cb.answer()
        return

    delta = float(parts[2])  # e.g. +10 or -10

    from data.bot_settings import (
        get_real_budget_usd, set_real_budget_usd,
        get_real_bet_range, set_real_bet_range,
    )
    from bot.keyboards import real_budget_kb

    current_budget = get_real_budget_usd()
    bet_min, bet_max = get_real_bet_range()

    if param == "budget":
        new_val = max(1.0, round(current_budget + delta))
        set_real_budget_usd(float(new_val))
        current_budget = float(new_val)
    elif param == "bet_min":
        new_val = max(1.0, round(bet_min + delta))
        new_val = min(new_val, round(bet_max) - 1)
        set_real_bet_range(float(new_val), bet_max)
        bet_min = float(new_val)
    elif param == "bet_max":
        new_val = max(round(bet_min) + 1, round(bet_max + delta))
        set_real_bet_range(bet_min, float(new_val))
        bet_max = float(new_val)

    from services.real_trader import get_real_budget_status
    s2 = await get_real_budget_status()

    text = (
        f"💰 <b>Настройки реального трейдера</b>\n\n"
        f"Потрачено: <b>${s2['spent_usd']:.2f}</b> / ${current_budget:.2f}  "
        f"(остаток ${s2['remaining_usd']:.2f})\n"
        f"Ставки: <b>${bet_min:.2f} – ${bet_max:.2f}</b>"
    )
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
            reply_markup=real_budget_kb(current_budget, bet_min, bet_max))
    except Exception:
        pass
    await cb.answer()


@router.message(Command("setbudget"))
async def cmd_set_budget(message: Message):
    """Set real trading budget limit: /setbudget 50"""
    if not _is_admin(message):
        return
    parts = message.text.strip().split()
    if len(parts) != 2:
        await message.answer("Использование: /setbudget <сумма>\\nПример: /setbudget 50")
        return
    try:
        new_limit = float(parts[1])
        if new_limit <= 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Укажите положительное число: /setbudget 50")
        return

    from data.bot_settings import set_real_budget_usd, get_real_budget_usd
    old_limit = get_real_budget_usd()
    set_real_budget_usd(new_limit)
    await message.answer(
        f"✅ Лимит обновлён: <b>${old_limit:.2f}</b> → <b>${new_limit:.2f}</b>",
        parse_mode="HTML"
    )


@router.message(Command("setbet"))
async def cmd_set_bet(message: Message):
    """Set real bet size range: /setbet <min> <max>  e.g. /setbet 2 10"""
    if not _is_admin(message):
        return
    parts = message.text.strip().split()
    if len(parts) != 3:
        await message.answer("Использование: /setbet <min> <max>\nПример: /setbet 2 10")
        return
    try:
        new_min = float(parts[1])
        new_max = float(parts[2])
        if new_min <= 0 or new_max <= new_min:
            raise ValueError
    except ValueError:
        await message.answer("❌ Укажите два числа: min > 0, max > min\nПример: /setbet 2 10")
        return

    from data.bot_settings import set_real_bet_range, get_real_bet_range
    old_min, old_max = get_real_bet_range()
    set_real_bet_range(new_min, new_max)
    await message.answer(
        f"✅ Размер ставок обновлён:\n"
        f"Было: <b>${old_min:.2f} – ${old_max:.2f}</b>\n"
        f"Стало: <b>${new_min:.2f} – ${new_max:.2f}</b>",
        parse_mode="HTML"
    )
