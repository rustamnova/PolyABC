"""
Demo portfolio handlers — system demo account + user paper trades.
"""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.keyboards import back_kb, back_portfolio_kb, demo_portfolio_kb, history_period_kb, trade_confirm_kb
from config import DEMO_USER_ID, PAPER_BANKROLL, SCAN_INTERVAL_MINUTES
from db.database import get_pool
from db.repo.market_repo import get_market
from db.repo.portfolio_repo import (
    get_open_trades,
    get_or_create_portfolio,
    get_trade_history,
    open_trade,
)
from services.calibration_tracker import check_readiness_for_real_money, get_calibration_report
from services.demo_trader import get_demo_stats
from bot.utils import safe_truncate, fmt_dt, fmt_market_title
from datetime import datetime, timezone
import html as _html
import csv
import io

router = Router()


def _sign(value: float) -> str:
    return "+" if value >= 0 else ""


def _market_link(slug: str | None) -> str:
    slug = (slug or "").strip()
    if not slug:
        return ""
    return f"\n  🔗 https://polymarket.com/event/{slug}"


def _fmt_end_date(end_date) -> str:
    """Format market end date with hours remaining."""
    if not end_date:
        return ""
    now = datetime.now(timezone.utc)
    try:
        if hasattr(end_date, "date"):
            ed = end_date
        else:
            ed = datetime.fromisoformat(str(end_date))
        if ed.tzinfo is None:
            ed = ed.replace(tzinfo=timezone.utc)
        diff = ed - now
        total_hours = diff.total_seconds() / 3600
        delta_days = (ed.date() - now.date()).days
        date_str = ed.strftime("%d.%m.%Y")
        if total_hours < 0:
            return f"⏰ Истёк {date_str}"
        elif total_hours < 24:
            h = int(total_hours)
            m = int((total_hours - h) * 60)
            return f"⏰ Закрывается СЕГОДНЯ — через {h}ч {m}м"
        elif total_hours < 48:
            h = int(total_hours)
            return f"⏰ Закрывается завтра ({date_str}) — через {h}ч"
        else:
            return f"⏰ Закрывается: {date_str} (через {delta_days}д / {int(total_hours)}ч)"
    except Exception:
        return str(end_date)[:10]
def _current_contract_price(trade: dict) -> float:
    if trade["side"] == "YES":
        return float(trade.get("last_price_yes") or trade["entry_price"])
    if trade.get("last_price_no") is not None:
        return float(trade["last_price_no"])
    if trade.get("last_price_yes") is not None:
        return max(0.0, min(1.0, 1.0 - float(trade["last_price_yes"])))
    return float(trade["entry_price"])


def _equity_chart(snapshots: list) -> str:
    """Simple ASCII sparkline from snapshots list [{ts, equity}]."""
    if len(snapshots) < 2:
        return ""

    vals = [float(item["equity"]) for item in snapshots]
    low, high = min(vals), max(vals)
    if high == low:
        return "▬" * len(vals)

    chars = "▁▂▃▄▅▆▇█"
    line = ""
    for value in vals:
        idx = int((value - low) / (high - low) * (len(chars) - 1))
        line += chars[idx]
    return line


async def _get_portfolio_text() -> str:
    """Build portfolio main screen text."""
    await get_or_create_portfolio(DEMO_USER_ID, strategy_id=1)
    stats = await get_demo_stats(days=7, strategy_id=1) or {}
    calibration = await get_calibration_report(days=7)

    equity = stats.get("equity", PAPER_BANKROLL)
    free = stats.get("free", PAPER_BANKROLL)
    invested = stats.get("invested", 0.0)
    total_pnl = stats.get("total_pnl", 0.0)
    roi = stats.get("roi_total", 0.0)
    unreal = stats.get("unreal_pnl", 0.0)
    winrate = stats.get("winrate", 0.0)
    wins = stats.get("wins", 0)
    losses = stats.get("losses", 0)
    pnl_today = stats.get("pnl_today", 0.0)
    open_count = stats.get("open_count", 0)
    closed_count = stats.get("closed_count", 0)
    chart = _equity_chart(stats.get("snapshots", []))

    roi_emoji = "📈" if roi >= 0 else "📉"
    pnl_emoji = "🟢" if total_pnl >= 0 else "🔴"

    text = (
        f"💼 <b>Системный демо-портфель</b> (старт: ${PAPER_BANKROLL:,.0f})\n\n"
        f"💰 Баланс: <b>${equity:,.2f}</b> {roi_emoji} <b>{_sign(roi)}{roi:.1f}%</b>\n"
        f"💵 Свободно: ${free:,.2f}   📊 В позициях: ${invested:,.2f}\n\n"
        f"📈 <b>PnL:</b>\n"
        f"  Реализованный: {pnl_emoji} <b>{_sign(total_pnl)}${total_pnl:,.2f}</b>\n"
        f"  Нереализованный: {_sign(unreal)}${unreal:,.2f}\n"
        f"  Сегодня: {_sign(pnl_today)}${pnl_today:,.2f}\n\n"
        f"🎯 <b>Статистика paper_trades (7д):</b>\n"
        f"  Winrate: <b>{winrate:.1f}%</b> ({wins}✅ / {losses}❌)\n"
        f"  Закрытых: {closed_count}   Открытых: {open_count}\n"
        f"  Только full-ensemble сигналы\n"
    )

    if chart:
        text += f"\n📉 Кривая капитала (14д):\n<code>{chart}</code>\n"
    if open_count == 0 and closed_count == 0:
        text += f"\n<i>⏳ Сигналов пока нет. Скан каждые {SCAN_INTERVAL_MINUTES} мин.</i>\n"
    elif closed_count == 0 and open_count > 0:
        text += f"\n<i>⏳ {open_count} позиций ждут резолюции рынков — PnL появится после закрытия.</i>\n"

    return text


@router.message(Command("portfolio"))
@router.message(F.text == "💼 Демо-портфель")
@router.message(F.text == "💼 Портфель")
async def cmd_portfolio(message: Message):
    text = await _get_portfolio_text()
    await message.answer(text, reply_markup=demo_portfolio_kb(), parse_mode="HTML")


@router.callback_query(F.data == "back:portfolio")
async def cb_back_portfolio(cb: CallbackQuery):
    """Go back to portfolio main screen from any sub-page."""
    await cb.answer()
    try:
        text = await _get_portfolio_text()
        await cb.message.edit_text(text, reply_markup=demo_portfolio_kb(), parse_mode="HTML")
    except Exception:
        # If edit fails (too old message), send new one
        text = await _get_portfolio_text()
        await cb.message.answer(text, reply_markup=demo_portfolio_kb(), parse_mode="HTML")


async def _get_signal_for_trade(conn, market_id: str, opened_at) -> dict | None:
    """Fetch the signal that triggered this trade (closest before trade open)."""
    row = await conn.fetchrow(
        """
        SELECT p_model, p_final, p_market, edge, advice, city, forecast_temp_c,
               temp_range, days_ahead, sources, n_models, p_llm
        FROM signals
        WHERE market_id = $1
          AND created_at <= $2
        ORDER BY created_at DESC
        LIMIT 1
        """,
        market_id,
        opened_at,
    )
    return dict(row) if row else None


async def _build_open_positions_data(pool):
    """Fetch and enrich open positions with PnL and signal data."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT t.*, m.title, m.slug, m.last_price_yes, m.last_price_no,
                   m.market_type, m.end_date
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            WHERE t.user_id = $1 AND t.status = 'open'
            ORDER BY t.opened_at DESC
            """,
            DEMO_USER_ID,
        )
    if not rows:
        return []
    trades = [dict(r) for r in rows]
    for trade in trades:
        entry = float(trade["entry_price"])
        size = float(trade["size_usd"])
        cur = _current_contract_price(trade)
        trade["_cur"] = cur
        if trade["side"] == "YES":
            trade["_pnl"] = (cur - entry) / entry * size
        else:
            trade["_pnl"] = (cur - entry) / entry * size
    trades.sort(key=lambda t: t["_pnl"], reverse=True)
    # Attach signal data
    async with pool.acquire() as conn:
        for trade in trades:
            trade["_sig"] = await _get_signal_for_trade(conn, trade["market_id"], trade["opened_at"])
    return trades


def _positions_html_file(trades: list) -> bytes:
    """Generate a full HTML report of open positions."""
    from datetime import datetime as dt
    now_str = dt.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    total_pnl = sum(t["_pnl"] for t in trades)
    wins = sum(1 for t in trades if t["_pnl"] >= 0)

    rows_html = ""
    for i, trade in enumerate(trades, 1):
        entry = float(trade["entry_price"])
        size = float(trade["size_usd"])
        cur = trade["_cur"]
        pnl = trade["_pnl"]
        pnl_pct = pnl / size * 100 if size else 0
        sig = trade.get("_sig") or {}
        slug = (trade.get("slug") or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else "#"
        title = fmt_market_title(str(trade.get("title", "")))
        side = trade["side"]
        end_label = _fmt_end_date(trade.get("end_date"))
        pnl_color = "#27ae60" if pnl >= 0 else "#e74c3c"
        side_color = "#27ae60" if side == "YES" else "#e74c3c"
        forecast = sig.get("forecast_temp_c", "")
        temp_range = sig.get("temp_range", "")
        p_model = f"{float(sig['p_model'])*100:.1f}%" if sig.get("p_model") else ""
        p_market = f"{float(sig['p_market'])*100:.1f}%" if sig.get("p_market") else ""
        edge = f"{float(sig['edge'])*100:+.1f}%" if sig.get("edge") else ""
        n_models = sig.get("n_models", "")
        rows_html += f"""
        <tr>
          <td>{i}</td>
          <td><a href="{url}" target="_blank">{title}</a></td>
          <td style="color:{side_color};font-weight:bold">{side}</td>
          <td>${size:.2f}</td>
          <td>{entry:.3f}</td>
          <td>{cur:.3f}</td>
          <td style="color:{pnl_color};font-weight:bold">{pnl:+.2f}$</td>
          <td style="color:{pnl_color}">{pnl_pct:+.1f}%</td>
          <td>{end_label}</td>
          <td>{forecast}°C</td>
          <td>{temp_range}</td>
          <td>{p_model}</td>
          <td>{p_market}</td>
          <td style="font-weight:bold">{edge}</td>
          <td>{n_models}</td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<title>Открытые позиции — {now_str}</title>
<style>
  body {{ font-family: Arial, sans-serif; font-size: 13px; background: #f5f5f5; margin: 20px; }}
  h1 {{ color: #2c3e50; }}
  .summary {{ background: #fff; padding: 12px 20px; border-radius: 8px; margin-bottom: 16px;
              display: flex; gap: 30px; box-shadow: 0 1px 4px rgba(0,0,0,.1); }}
  .summary span {{ font-size: 15px; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff;
           box-shadow: 0 1px 4px rgba(0,0,0,.1); border-radius: 8px; overflow: hidden; }}
  th {{ background: #2c3e50; color: #fff; padding: 8px 10px; text-align: left; font-size: 12px; }}
  td {{ padding: 7px 10px; border-bottom: 1px solid #eee; vertical-align: middle; }}
  tr:last-child td {{ border-bottom: none; }}
  tr:hover td {{ background: #f0f8ff; }}
  a {{ color: #2980b9; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<h1>📊 Открытые позиции</h1>
<div class="summary">
  <span>🕐 {now_str}</span>
  <span>📦 Всего: <b>{len(trades)}</b></span>
  <span>✅ В плюсе: <b>{wins}</b></span>
  <span>❌ В минусе: <b>{len(trades)-wins}</b></span>
  <span style="color:{'#27ae60' if total_pnl>=0 else '#e74c3c'}">💰 PnL: <b>{total_pnl:+.2f}$</b></span>
</div>
<table>
<thead>
  <tr>
    <th>#</th><th>Рынок</th><th>Сторона</th><th>Размер</th>
    <th>Вход</th><th>Тек.</th><th>PnL</th><th>ROI</th>
    <th>Закрытие</th><th>Прогноз</th><th>Диапазон</th>
    <th>Модель</th><th>Рынок был</th><th>Edge</th><th>N мод.</th>
  </tr>
</thead>
<tbody>{rows_html}
</tbody>
</table>
</body>
</html>"""
    return html.encode("utf-8")


def _positions_csv_bytes(trades: list) -> bytes:
    """Generate CSV export of open positions."""
    import csv, io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "#", "Рынок", "Slug", "Сторона", "Размер $",
        "Вход", "Текущая цена", "PnL $", "ROI %",
        "Закрытие (UTC)", "Прогноз °C", "Edge %", "N моделей"
    ])
    for i, trade in enumerate(trades, 1):
        entry = float(trade["entry_price"])
        size = float(trade["size_usd"])
        cur = trade["_cur"]
        pnl = trade["_pnl"]
        roi = round(pnl / size * 100, 2) if size else ""
        sig = trade.get("_sig") or {}
        slug = (trade.get("slug") or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        title = str(trade.get("title", ""))
        side = trade["side"]
        end_label = _fmt_end_date(trade.get("end_date"))
        forecast = sig.get("forecast_temp_c", "")
        edge = round(float(sig["edge"]) * 100, 2) if sig.get("edge") else ""
        n_models = sig.get("n_models", "")
        writer.writerow([i, title, url, side, size, round(entry, 4), round(cur, 4),
                         round(pnl, 2), roi, end_label, forecast, edge, n_models])
    return buf.getvalue().encode("utf-8-sig")




async def _demo_settings_text() -> str:
    from data.bot_settings import get_demo_bet_range, get_demo_enabled, get_demo_budget_usd
    bet_min, bet_max = get_demo_bet_range()
    enabled = get_demo_enabled()
    budget = get_demo_budget_usd()
    icon = "🟢" if enabled else "🔴"
    return (
        f"⚙️ <b>Настройки демо-портфеля</b>\n\n"
        f"{icon} Торговля: <b>{'включена' if enabled else 'отключена'}</b>\n"
        f"💰 Бюджет: <b>${budget:.0f}</b>\n"
        f"📏 Ставки: <b>${bet_min:.0f}–${bet_max:.0f}</b> (edge-пропорционально)\n"
        f"<i>Ставка растёт линейно: минимум при edge={12}%, максимум при edge≥30%</i>"
    )


@router.callback_query(F.data == "demo:settings")
async def cb_demo_settings(cb: CallbackQuery):
    await cb.answer()
    from data.bot_settings import get_demo_bet_range, get_demo_enabled, get_demo_budget_usd
    from bot.keyboards import demo_settings_kb
    bet_min, bet_max = get_demo_bet_range()
    enabled = get_demo_enabled()
    budget = get_demo_budget_usd()
    text = await _demo_settings_text()
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
            reply_markup=demo_settings_kb(enabled, bet_min, bet_max, budget))
    except Exception:
        await cb.message.answer(text, parse_mode="HTML",
            reply_markup=demo_settings_kb(enabled, bet_min, bet_max, budget))


@router.callback_query(F.data.startswith("demo_cfg:"))
async def cb_demo_cfg(cb: CallbackQuery):
    await cb.answer()
    parts = cb.data.split(":")
    param = parts[1]
    if param == "noop":
        return
    from data.bot_settings import (
        get_demo_bet_range, set_demo_bet_range,
        get_demo_enabled, set_demo_enabled,
        get_demo_budget_usd, set_demo_budget_usd,
    )
    from bot.keyboards import demo_settings_kb

    if param == "toggle":
        set_demo_enabled(not get_demo_enabled())
    elif param == "budget":
        delta = float(parts[2])
        set_demo_budget_usd(max(100.0, get_demo_budget_usd() + delta))
    else:
        delta = float(parts[2])
        bet_min, bet_max = get_demo_bet_range()
        if param == "bet_min":
            new_min = max(1.0, round(bet_min + delta))
            set_demo_bet_range(float(min(new_min, round(bet_max) - 1)), bet_max)
        elif param == "bet_max":
            new_max = max(round(bet_min) + 1, round(bet_max + delta))
            set_demo_bet_range(bet_min, float(new_max))

    from data.bot_settings import get_demo_bet_range, get_demo_enabled, get_demo_budget_usd
    bet_min, bet_max = get_demo_bet_range()
    enabled = get_demo_enabled()
    budget = get_demo_budget_usd()
    text = await _demo_settings_text()
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
            reply_markup=demo_settings_kb(enabled, bet_min, bet_max, budget))
    except Exception:
        pass

@router.callback_query(F.data == "demo:open")
async def cb_demo_open_positions(cb: CallbackQuery):
    await cb.answer()
    pool = await get_pool()
    trades = await _build_open_positions_data(pool)

    if not trades:
        await cb.message.edit_text("📭 Нет открытых позиций", reply_markup=back_portfolio_kb())
        return

    # --- Summary post ---
    total_pnl = sum(t["_pnl"] for t in trades)
    wins = sum(1 for t in trades if t["_pnl"] >= 0)
    losses = len(trades) - wins
    total_invested = sum(float(t["size_usd"]) for t in trades)
    pnl_emoji = "🟢" if total_pnl >= 0 else "🔴"

    lines = [f"📊 <b>Открытые позиции: {len(trades)}</b>\n"]
    lines.append(
        f"{pnl_emoji} Нереализованный PnL: <b>{total_pnl:+.2f}$</b>\n"
        f"  ✅ В плюсе: {wins}  |  ❌ В минусе: {losses}\n"
        f"  💼 Инвестировано: ${total_invested:.2f}\n"
    )

    # Top 5 profitable
    top_profit = [t for t in trades if t["_pnl"] > 0][:5]
    if top_profit:
        lines.append("🏆 <b>Лучшие позиции:</b>")
        for t in top_profit:
            title = _html.escape(fmt_market_title(str(t.get("title", ""))))
            slug = (t.get("slug") or "").strip()
            url = f"https://polymarket.com/event/{slug}" if slug else ""
            pnl = t["_pnl"]
            pnl_pct = pnl / float(t["size_usd"]) * 100 if float(t["size_usd"]) else 0
            link = f'<a href="{url}">{title}</a>' if url else title
            lines.append(f"  🟢 {link} | {t['side']} | <b>{pnl:+.2f}$ ({pnl_pct:+.1f}%)</b>")

    lines.append("")

    # Top 5 losing
    top_loss = sorted([t for t in trades if t["_pnl"] < 0], key=lambda t: t["_pnl"])[:5]
    if top_loss:
        lines.append("📉 <b>Худшие позиции:</b>")
        for t in top_loss:
            title = _html.escape(fmt_market_title(str(t.get("title", ""))))
            slug = (t.get("slug") or "").strip()
            url = f"https://polymarket.com/event/{slug}" if slug else ""
            pnl = t["_pnl"]
            pnl_pct = pnl / float(t["size_usd"]) * 100 if float(t["size_usd"]) else 0
            link = f'<a href="{url}">{title}</a>' if url else title
            lines.append(f"  🔴 {link} | {t['side']} | <b>{pnl:+.2f}$ ({pnl_pct:+.1f}%)</b>")

    lines.append("\n<i>📥 HTML и CSV со всеми позициями и ссылками отправлены ниже.</i>")

    summary_text = "\n".join(lines)

    # --- HTML file ---
    html_bytes = _positions_html_file(trades)
    # --- CSV file ---
    csv_bytes = _positions_csv_bytes(trades)
    from aiogram.types import BufferedInputFile
    html_file = BufferedInputFile(html_bytes, filename="open_positions.html")
    csv_file = BufferedInputFile(csv_bytes, filename="open_positions.csv")

    await cb.message.edit_text(
        safe_truncate(summary_text, 4000),
        reply_markup=back_portfolio_kb(),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await cb.message.answer_document(html_file, caption=f"📊 Все {len(trades)} открытых позиций (HTML)")
    await cb.message.answer_document(csv_file, caption=f"📊 Все {len(trades)} открытых позиций (CSV)")


async def _history_summary_text(days: int) -> str:
    """Build portfolio history summary for a given period."""
    from datetime import timedelta
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT t.side, t.size_usd, t.pnl, t.entry_price, t.exit_price,
                   t.opened_at, t.closed_at, t.ensemble_mode, t.edge_at_open
            FROM paper_trades t
            WHERE t.user_id = $1
              AND t.status = 'closed'
              AND t.closed_at >= NOW() - $2::INTERVAL
            ORDER BY t.closed_at DESC
            """,
            DEMO_USER_ID,
            timedelta(days=days),
        )
        open_count = await conn.fetchval(
            "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND status='open'",
            DEMO_USER_ID,
        )
        total_count = await conn.fetchval(
            """SELECT COUNT(*) FROM paper_trades
               WHERE user_id=$1 AND opened_at >= NOW() - $2::INTERVAL""",
            DEMO_USER_ID,
            timedelta(days=days),
        )

    trades = [dict(r) for r in rows]
    closed = len(trades)
    wins = sum(1 for t in trades if float(t.get("pnl") or 0) > 0)
    losses = sum(1 for t in trades if float(t.get("pnl") or 0) < 0)
    breakeven = closed - wins - losses
    total_pnl = sum(float(t.get("pnl") or 0) for t in trades)
    total_invested = sum(float(t.get("size_usd") or 0) for t in trades)
    roi = total_pnl / total_invested * 100 if total_invested else 0
    winrate = wins / closed * 100 if closed else 0
    avg_pnl = total_pnl / closed if closed else 0
    avg_edge = sum(float(t.get("edge_at_open") or 0) for t in trades) / closed if closed else 0

    period_label = {1: "1 день", 3: "3 дня", 7: "7 дней", 30: "30 дней"}.get(days, f"{days}д")
    pnl_emoji = "🟢" if total_pnl >= 0 else "🔴"

    lines = [
        f"📜 <b>История портфеля — {period_label}</b>\n",
        f"<b>Сделки:</b>",
        f"  Открыто сейчас:   <b>{open_count}</b>",
        f"  Всего за период:  <b>{total_count}</b>",
        f"  Закрыто:          <b>{closed}</b>",
        f"  ✅ Прибыльных:    <b>{wins}</b>",
        f"  ❌ Убыточных:     <b>{losses}</b>",
        f"  ⏸ Безубыточных:  <b>{breakeven}</b>",
        f"",
        f"<b>Финансы:</b>",
        f"  {pnl_emoji} PnL:        <b>{_sign(total_pnl)}${total_pnl:.2f}</b>",
        f"  ROI:              <b>{_sign(roi)}{roi:.1f}%</b>",
        f"  Winrate:          <b>{winrate:.1f}%</b>",
        f"  Ср. PnL/сделка:  <b>{_sign(avg_pnl)}${avg_pnl:.2f}</b>",
        f"  Ср. edge входа:   <b>{avg_edge*100:.1f}%</b>",
    ]

    if closed == 0:
        lines.append("\n<i>Нет закрытых сделок за этот период.</i>")

    return "\n".join(lines)


@router.callback_query(F.data == "demo:history")
async def cb_demo_history(cb: CallbackQuery):
    await cb.answer()
    text = await _history_summary_text(1)
    await cb.message.edit_text(text, reply_markup=history_period_kb(active=1), parse_mode="HTML")


@router.callback_query(F.data.startswith("demo:history:"))
async def cb_demo_history_period(cb: CallbackQuery):
    await cb.answer()
    try:
        days = int(cb.data.split(":")[2])
    except (IndexError, ValueError):
        days = 1
    text = await _history_summary_text(days)
    await cb.message.edit_text(text, reply_markup=history_period_kb(active=days), parse_mode="HTML")


@router.callback_query(F.data.startswith("demo:export:"))
async def cb_demo_export(cb: CallbackQuery):
    await cb.answer("⏳ Генерирую файл...")
    try:
        days = int(cb.data.split(":")[2])
    except (IndexError, ValueError):
        days = 7

    from datetime import timedelta
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT t.id, t.side, t.size_usd, t.entry_price, t.exit_price,
                   t.pnl, t.status, t.opened_at, t.closed_at,
                   t.ensemble_mode, t.edge_at_open,
                   m.title, m.slug,
                   s.city, s.forecast_temp_c, s.uncertainty_c, s.temp_range,
                   s.p_model, s.p_market, s.p_llm, s.n_models, s.sources,
                   s.days_ahead, s.market_type
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            LEFT JOIN LATERAL (
                SELECT city, forecast_temp_c, uncertainty_c, temp_range,
                       p_model, p_market, p_llm, n_models, sources,
                       days_ahead, market_type
                FROM signals
                WHERE market_id = t.market_id
                  AND created_at <= t.opened_at
                ORDER BY created_at DESC
                LIMIT 1
            ) s ON true
            WHERE t.user_id = $1
              AND t.opened_at >= NOW() - $2::INTERVAL
            ORDER BY t.opened_at DESC
            """,
            DEMO_USER_ID,
            timedelta(days=days),
        )

    if not rows:
        await cb.message.answer(f"📭 Нет сделок за последние {days} дней.")
        return

    # Build CSV in memory
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ID", "Город", "Сторона", "Размер $", "Вход", "Выход",
        "PnL $", "ROI %", "Статус", "Открыта", "Закрыта",
        "Edge входа %", "Ансамбль", "Прогноз °C", "Неопред. °C", "Диапазон",
        "Модель %", "Рынок %", "LLM %", "N моделей", "Источники",
        "Дней до рынка", "Тип рынка", "Название рынка", "Slug"
    ])
    for r in rows:
        entry = float(r["entry_price"] or 0)
        size = float(r["size_usd"] or 0)
        pnl = float(r["pnl"] or 0) if r["pnl"] is not None else ""
        roi = round(pnl / size * 100, 2) if size and pnl != "" else ""
        exit_p = float(r["exit_price"]) if r["exit_price"] is not None else ""
        edge = round(float(r["edge_at_open"]) * 100, 2) if r["edge_at_open"] else ""
        opened = r["opened_at"].strftime("%Y-%m-%d %H:%M") if r["opened_at"] else ""
        closed = r["closed_at"].strftime("%Y-%m-%d %H:%M") if r["closed_at"] else ""
        p_model = round(float(r["p_model"]) * 100, 1) if r["p_model"] else ""
        p_market = round(float(r["p_market"]) * 100, 1) if r["p_market"] else ""
        p_llm = round(float(r["p_llm"]) * 100, 1) if r["p_llm"] else ""
        writer.writerow([
            r["id"], r["city"] or "", r["side"], size, round(entry, 4), exit_p,
            pnl, roi, r["status"], opened, closed,
            edge, r["ensemble_mode"] or "",
            r["forecast_temp_c"] or "", r["uncertainty_c"] or "", r["temp_range"] or "",
            p_model, p_market, p_llm, r["n_models"] or "", r["sources"] or "",
            r["days_ahead"] or "", r["market_type"] or "",
            r["title"] or "", r["slug"] or ""
        ])

    csv_bytes = buf.getvalue().encode("utf-8-sig")  # utf-8-sig for Excel compatibility
    period_label = {1: "1day", 3: "3days", 7: "7days", 30: "30days"}.get(days, f"{days}d")
    filename = f"polymarket_trades_{period_label}.csv"

    from aiogram.types import BufferedInputFile
    file = BufferedInputFile(csv_bytes, filename=filename)
    total = len(rows)
    closed_cnt = sum(1 for r in rows if r["status"] == "closed")
    wins = sum(1 for r in rows if r["pnl"] is not None and float(r["pnl"]) > 0)
    total_pnl = sum(float(r["pnl"] or 0) for r in rows if r["pnl"] is not None)

    caption = (
        f"📥 <b>Экспорт сделок — {days} дней</b>\n"
        f"Всего: {total} | Закрыто: {closed_cnt} | ✅ {wins}\n"
        f"PnL: {'+' if total_pnl >= 0 else ''}{total_pnl:.2f}$"
    )
    await cb.message.answer_document(file, caption=caption, parse_mode="HTML")


@router.callback_query(F.data == "demo:stats7")
async def cb_demo_stats_7d(cb: CallbackQuery):
    await cb.answer()
    stats = await get_demo_stats(days=7, strategy_id=1)
    cal = await get_calibration_report(days=7)

    if not stats:
        await cb.message.edit_text("Нет данных", reply_markup=back_portfolio_kb())
        return

    sign = lambda v: "+" if v >= 0 else ""
    text = (
        f"📊 <b>Статистика за 7 дней</b>\n\n"
        f"<b>Демо-портфель:</b>\n"
        f"  PnL: {sign(stats['pnl_period'])}${stats['pnl_period']:.2f}\n"
        f"  Закрыто сделок: {stats['closed_count']}\n"
        f"  Winrate: {stats['winrate']:.1f}% ({stats['wins']}W/{stats['losses']}L)\n\n"
        f"<b>Калибровка:</b>\n"
        f"  Закрыто: {cal['closed_trades']}\n"
        f"  PnL: {sign(cal['total_pnl'])}${cal['total_pnl']:.2f}  ROI: {sign(cal['roi_pct'])}{cal['roi_pct']:.1f}%\n"
        f"  Winrate: {cal['win_rate']:.1f}%\n"
        f"  Ср. edge: {cal['avg_edge_pct']:.1f}%\n"
        f"  Brier score: {cal['avg_brier'] or 'N/A'}\n"
    )

    if cal.get("edge_buckets"):
        text += "\n<b>По силе сигнала:</b>\n"
        for eb in cal["edge_buckets"]:
            pnl_sign = "+" if eb["pnl"] >= 0 else ""
            text += f"  {eb['label']}: {eb['count']} сд. | WR {eb['win_rate']:.0f}% | {pnl_sign}${eb['pnl']:.2f}\n"

    if cal.get("city_stats"):
        cities = cal["city_stats"]
        top3 = cities[:3]
        bot3 = [c for c in cities if c["count"] >= 5][-3:]
        if top3:
            text += "\n<b>🏆 Лучшие города:</b>\n"
            for c in top3:
                text += f"  ✅ {c['city'].title()}: WR {c['win_rate']:.0f}% ({c['count']} сд.)\n"
        if bot3 and any(c["win_rate"] < 50 for c in bot3):
            text += "\n<b>⚠️ Проблемные города:</b>\n"
            for c in reversed(bot3):
                if c["win_rate"] < 50:
                    text += f"  ❌ {c['city'].title()}: WR {c['win_rate']:.0f}% ({c['count']} сд.)\n"

    if cal.get("buckets"):
        text += "\n<b>По уверенности модели:</b>\n"
        for bucket in cal["buckets"]:
            text += (
                f"  {bucket['bucket']}%: {bucket['count']} сд. | "
                f"WR {bucket['win_rate']:.0f}% | PnL ${bucket['pnl']:+.2f}\n"
            )

    await cb.message.edit_text(safe_truncate(text, 4000), reply_markup=back_portfolio_kb(), parse_mode="HTML")


@router.callback_query(F.data == "demo:ai_analysis")
async def cb_demo_ai_analysis(cb: CallbackQuery):
    await cb.answer("⏳ Запрашиваю AI-анализ…")
    from services.ai_calibrator import _build_prompt, _call_deepseek, _call_grok, _fetch_performance_data

    data = await _fetch_performance_data()
    prompt = _build_prompt(data)
    analysis = await _call_deepseek(prompt) or await _call_grok(prompt)

    if not analysis:
        await cb.message.edit_text("❌ AI сервис недоступен", reply_markup=back_portfolio_kb())
        return

    text = f"🤖 <b>AI-анализ стратегии</b>\n\n{analysis[:3800]}"
    await cb.message.edit_text(text, reply_markup=back_portfolio_kb(), parse_mode="HTML")


@router.callback_query(F.data == "demo:reset")
async def cb_demo_reset(cb: CallbackQuery):
    await cb.answer()
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    await cb.message.edit_text(
        (
            f"⚠️ Сбросить только demo-портфель?\n\n"
            f"Баланс вернётся к ${PAPER_BANKROLL:,.0f}, все открытые demo-позиции будут отменены.\n"
            f"История калибровки, сигналы и отчёты при этом не очищаются."
        ),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Сбросить demo", callback_data="demo:reset:confirm"),
                    InlineKeyboardButton(text="❌ Отмена", callback_data="back:portfolio"),
                ]
            ]
        ),
    )


@router.callback_query(F.data == "demo:reset:confirm")
async def cb_demo_reset_confirm(cb: CallbackQuery):
    await cb.answer()
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE portfolio SET bankroll=$1, invested=0, total_pnl=0, win_count=0, loss_count=0 WHERE user_id=$2",
            PAPER_BANKROLL,
            DEMO_USER_ID,
        )
        await conn.execute(
            "UPDATE paper_trades SET status='cancelled', closed_at=NOW() WHERE user_id=$1 AND status='open'",
            DEMO_USER_ID,
        )
    await cb.message.edit_text(
        f"✅ Demo-портфель сброшен. Баланс: ${PAPER_BANKROLL:,.0f}\n\n"
        f"<i>Калибровка и история сигналов не затронуты.</i>",
        parse_mode="HTML",
    )


@router.message(Command("report"))
async def cmd_report(message: Message):
    """Daily/weekly PnL report + Skills System status + upcoming expirations."""
    msg = await message.answer("📅 Формирую отчёт...")

    lines = ["📅 <b>Отчёт по стратегии</b>\n"]

    # ── Demo portfolio ─────────────────────────────────────────────────
    try:
        stats_1d = await get_demo_stats(days=1, strategy_id=1)
        stats_7d = await get_demo_stats(days=7, strategy_id=1)

        if stats_1d:
            equity = stats_1d["equity"]
            roi = stats_1d["roi_total"]
            pnl_1d = stats_1d["pnl_today"]
            closed_1d = stats_1d["closed_count"]
            wr_1d = stats_1d["winrate"]

            roi_emoji = "📈" if roi >= 0 else "📉"
            lines.append(
                f"💰 <b>Демо-портфель</b> {roi_emoji}\n"
                f"  Баланс: <b>${equity:,.2f}</b> ({_sign(roi)}{roi:.1f}% от старта ${PAPER_BANKROLL:,.0f})\n"
                f"  Сегодня: <b>{_sign(pnl_1d)}${pnl_1d:.2f}</b> | Закрыто: {closed_1d}"
            )
            if wr_1d > 0:
                lines[-1] += f" | WR: {wr_1d:.0f}%"

        if stats_7d and stats_7d.get("closed_count", 0) > 0:
            pnl_7d = stats_7d.get("pnl_period", 0)
            wr_7d = stats_7d["winrate"]
            closed_7d = stats_7d["closed_count"]
            avg_edge_7d = stats_7d.get("avg_edge_pct", 0)
            lines.append(
                f"\n  <b>За 7 дней:</b>\n"
                f"  PnL: {_sign(pnl_7d)}${pnl_7d:.2f} | Закрыто: {closed_7d}\n"
                f"  WR: {wr_7d:.0f}% | Avg edge: {avg_edge_7d:.1f}%"
            )
    except Exception as e:
        lines.append(f"  ⚠️ Данные портфеля недоступны: {e}")

    # ── Real portfolio ─────────────────────────────────────────────────
    try:
        from services.real_trader import get_real_budget_status
        from data.bot_settings import get_real_budget_usd
        import os as _os_r, json as _json_r
        s = await get_real_budget_status()
        budget = get_real_budget_usd()
        clob = s.get("clob_balance_usd") or 0.0
        realized_pnl = s.get("realized_pnl", 0.0)
        wins_r = s.get("wins", 0)
        losses_r = s.get("losses", 0)
        wr_r = round(wins_r / (wins_r + losses_r) * 100, 1) if (wins_r + losses_r) > 0 else 0.0
        pnl_emoji_r = "📈" if realized_pnl >= 0 else "📉"
        # Use balance_cache for market-value positions (not cost basis)
        _bc_path_r = _os_r.path.join(_os_r.path.dirname(_os_r.path.dirname(_os_r.path.dirname(
            _os_r.path.abspath(__file__)))), "balance_cache.json")
        try:
            with open(_bc_path_r) as _f_r:
                _bc_r = _json_r.load(_f_r)
            pos_val = float(_bc_r.get("positions_value") or 0)
            total_wallet = clob + pos_val
        except Exception:
            pos_val = float(s["in_open_orders"])
            total_wallet = clob + pos_val
        lines.append(
            f"💵 <b>Реальный портфель</b> {pnl_emoji_r}\n"
            f"  Кошелёк: <b>${total_wallet:.2f}</b> (CLOB ${clob:.2f} + позиции ${pos_val:.2f})\n"
            f"  Бюджет: ${budget:.0f} · Свободно: ${s['remaining_usd']:.2f}\n"
            f"  Закрыто: {wins_r + losses_r} ({wins_r}✅/{losses_r}❌) · WR: {wr_r:.0f}%\n"
            f"  Реализованный PnL: <b>{_sign(realized_pnl)}${realized_pnl:.2f}</b>"
        )
    except Exception as e:
        lines.append(f"  💵 Реальный портфель: ⚠️ {e}")

    lines.append("")

    # ── Open positions summary ─────────────────────────────────────────
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            open_trades = await conn.fetch("""
                SELECT pt.market_id, pt.side, pt.size_usd, pt.entry_price,
                       pt.opened_at, m.title, m.end_date, m.slug
                FROM paper_trades pt
                JOIN markets m ON pt.market_id = m.market_id
                WHERE pt.user_id = $1 AND pt.status = 'open'
                ORDER BY m.end_date ASC NULLS LAST
                LIMIT 5
            """, DEMO_USER_ID)
            open_real = await conn.fetch("""
                SELECT r.side, r.size_usd, r.price, m.title, m.end_date, m.slug
                FROM real_orders r
                JOIN markets m ON r.market_id = m.market_id
                WHERE r.user_id = 1 AND r.status IN ('open','filled','pending_stub')
                  AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '12 hours')
                ORDER BY m.end_date ASC NULLS LAST
                LIMIT 5
            """)

        from bot.handlers.real_portfolio import _time_until as _tu

        def _market_link(title, slug):
            label = fmt_market_title(str(title or ""))
            if slug:
                return f'<a href="https://polymarket.com/event/{slug}">{label}</a>'
            return label

        if open_trades:
            lines.append(f"📂 <b>Демо — ближайшие экспирации ({len(open_trades)} из открытых):</b>")
            for t in open_trades:
                side_icon = "🟢" if t["side"] == "YES" else "🔴"
                link = _market_link(t['title'], t.get('slug'))
                time_left = _tu(t["end_date"]) if t.get("end_date") else "—"
                lines.append(
                    f"  {side_icon} {link}\n"
                    f"  ${t['size_usd']:.0f} @ {t['entry_price']:.3f} | ⏰ {time_left}"
                )
            lines.append("")
        if open_real:
            lines.append(f"💰 <b>Реал — ближайшие экспирации ({len(open_real)} из открытых):</b>")
            for t in open_real:
                side_icon = "🟢" if t["side"] == "YES" else "🔴"
                link = _market_link(t['title'], t.get('slug'))
                time_left = _tu(t["end_date"]) if t.get("end_date") else "—"
                lines.append(
                    f"  {side_icon} {link}\n"
                    f"  ${t['size_usd']:.2f} @ {t['price']:.3f} | ⏰ {time_left}"
                )
            lines.append("")
    except Exception:
        pass

    # ── Skills System status ───────────────────────────────────────────
    try:
        from services.skills_system import load_skills
        skills = load_skills()
        v = skills.get("version", 0)
        updated = fmt_dt(skills.get("updated_at") or skills.get("generated_at"))
        trades_analyzed = skills.get("trades_analyzed", 0)
        rules = skills.get("rules", {})

        if v > 0:
            city_biases = rules.get("city_temp_bias_c", {})
            edge_mults = rules.get("min_edge_multiplier", {})
            min_models = rules.get("min_n_models", 1)
            max_days = rules.get("max_days_ahead", 0)

            lines.append(f"🧠 <b>Skills System v{v}</b>")
            lines.append(f"  Обновлено: {updated} | По {trades_analyzed} сделкам")
            if city_biases:
                bias_str = ", ".join(f"{c}: {b:+.1f}°" for c, b in list(city_biases.items())[:5])
                lines.append(f"  City bias: {bias_str}")
            if edge_mults:
                mults_str = ", ".join(f"{t}: ×{m}" for t, m in edge_mults.items())
                lines.append(f"  Edge mult: {mults_str}")
            if min_models > 1:
                lines.append(f"  Мин. моделей: {min_models}")
            if max_days > 0:
                lines.append(f"  Макс. горизонт: {max_days}дн.")
        else:
            lines.append("🧠 <b>Skills System</b>: не активен (нужно ≥5 закрытых сделок)")
    except Exception as e:
        lines.append(f"🧠 Skills: ⚠️ {e}")

    lines.append("")

    # ── Signal activity ────────────────────────────────────────────────
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            last_scan_ts = await conn.fetchval(
                "SELECT MAX(created_at) FROM signals WHERE created_at > NOW() - INTERVAL '2 hours'"
            )
            sig_last = await conn.fetchrow("""
                SELECT
                    COUNT(*) FILTER (WHERE advice IN ('BUY_YES','BUY_NO')) AS buy_count,
                    COUNT(*) AS total,
                    ROUND(AVG(ABS(edge)) * 100, 1) AS avg_edge_pct
                FROM signals
                WHERE created_at > NOW() - INTERVAL '20 minutes'
                  AND ensemble_mode = 'full'
            """)
            pt_stats = await conn.fetchrow("""
                SELECT COUNT(*) AS open_cnt,
                       SUM(size_usd) AS invested
                FROM paper_trades WHERE user_id=0 AND status='open'
            """)
        if sig_last and last_scan_ts:
            last_scan_str = fmt_dt(last_scan_ts) if last_scan_ts else "—"
            lines.append(
                f"⚡ <b>Последний скан (full-ensemble):</b>\n"
                f"  BUY-сигналов: {sig_last['buy_count'] or 0} | Проанализировано: {sig_last['total'] or 0}\n"
                f"  Avg edge: {sig_last['avg_edge_pct'] or 0}% | Скан: {last_scan_str}"
            )
            if pt_stats:
                lines.append(
                    f"  Открытых позиций: {pt_stats['open_cnt'] or 0}"
                    + (f" | Инвестировано: ${float(pt_stats['invested'] or 0):,.0f}" if pt_stats['open_cnt'] else "")
                )
    except Exception:
        pass

    lines.append("")

    # ── Readiness check ────────────────────────────────────────────────
    try:
        readiness = await check_readiness_for_real_money()
        ready_icon = "🟢" if readiness["ready"] else "🔴"
        lines.append(f"{ready_icon} <b>Готовность к реальным деньгам: {readiness['progress']}</b>")
        for cr_name, cr in readiness["criteria"].items():
            icon = "✅" if cr["pass"] else "❌"
            lines.append(f"  {icon} {cr['need']}: {cr['value']}")
    except Exception as e:
        lines.append(f"🔴 Readiness: ⚠️ {e}")

    await message.answer(safe_truncate("\n".join(lines), 4000), parse_mode="HTML")




async def _build_trade_card(trade_id: int) -> str:
    """Full trade detail card with signal info, forecast, and result."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT
                t.id, t.side, t.size_usd, t.entry_price, t.exit_price, t.pnl,
                t.status, t.opened_at, t.closed_at,
                t.ensemble_mode, t.edge_at_open,
                m.title, m.slug, m.end_date,
                s.city, s.target_date, s.forecast_temp_c, s.uncertainty_c,
                s.model_spread_c, s.n_models, s.sources, s.market_type,
                s.p_market, s.p_model, s.p_final, s.edge,
                s.days_ahead, s.metar_temp_c, s.metar_icao, s.parse_confidence,
                s.created_at AS signal_at
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            LEFT JOIN signals s ON s.id = t.signal_id
            WHERE t.id = $1 AND t.user_id = 0
        """, trade_id)

    if not row:
        return "❌ Сделка не найдена"

    row = dict(row)
    side = row["side"]
    size = float(row["size_usd"])
    entry = float(row["entry_price"])
    pnl = float(row["pnl"] or 0) if row["status"] == "closed" else None
    status = row["status"]
    ensemble = row.get("ensemble_mode") or "—"
    edge_at_open = float(row.get("edge_at_open") or row.get("edge") or 0)

    result_icon = "✅" if (pnl or 0) > 0 else ("❌" if (pnl or 0) < 0 else "⏳")
    side_icon = "🟢" if side == "YES" else "🔴"

    title = str(row["title"] or "")
    slug = str(row.get("slug") or "").strip()
    city = str(row.get("city") or "—").title()
    target_date = str(row.get("target_date") or "—")
    market_type = str(row.get("market_type") or "—")
    signal_at = fmt_dt(row.get("signal_at")) if row.get("signal_at") else "—"
    opened_at = fmt_dt(row.get("opened_at")) if row.get("opened_at") else "—"
    closed_at = fmt_dt(row.get("closed_at")) if row.get("closed_at") else None

    p_market = float(row.get("p_market") or 0)
    p_model = float(row.get("p_final") or row.get("p_model") or 0)
    forecast_c = row.get("forecast_temp_c")
    uncertainty_c = row.get("uncertainty_c")
    n_models = row.get("n_models") or "—"
    model_spread = row.get("model_spread_c")

    lines = [
        f"{result_icon} <b>BUY {side} — {city}, {target_date}</b>",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"",
        f"📊 <b>Рынок:</b> {title[:80]}",
    ]
    if slug:
        lines.append(f"🔗 polymarket.com/event/{slug}")

    lines += [
        f"",
        f"🌡 <b>Сигнал ({signal_at}):</b>",
        f"  Ансамбль: <b>{ensemble}</b> ({n_models} моделей)",
    ]
    if forecast_c is not None:
        unc_str = f" ± {uncertainty_c:.1f}°C" if uncertainty_c else ""
        lines.append(f"  Прогноз: <b>{float(forecast_c):.1f}°C{unc_str}</b>")
    if model_spread is not None:
        lines.append(f"  Разброс моделей: {float(model_spread):.1f}°C")
    lines += [
        f"  Рынок: YES {p_market:.1%} → Модель: {p_model:.1%}",
        f"  Edge: <b>{edge_at_open:+.1%}</b> ({market_type})",
    ]

    lines += [
        f"",
        f"💰 <b>Сделка:</b>",
        f"  {side_icon} Вход: <b>${size:.0f}</b> @ {entry:.3f}",
        f"  Открыта: {opened_at}",
    ]

    if status == "closed" and pnl is not None:
        exit_price = float(row.get("exit_price") or 0)
        roi_pct = pnl / size * 100 if size else 0
        pnl_sign = "+" if pnl >= 0 else ""
        closed_str = closed_at or "—"
        lines += [
            f"  Закрыта: {closed_str}",
            f"  Выход: @ {exit_price:.3f}",
            f"",
            f"{'✅' if pnl > 0 else '❌'} <b>Результат: {pnl_sign}${pnl:.2f} ({pnl_sign}{roi_pct:.1f}%)</b>",
        ]
    elif status == "open":
        lines.append(f"  <i>Позиция открыта, ждём резолюции рынка</i>")
    else:
        lines.append(f"  <i>Статус: {status}</i>")

    return "\n".join(lines)


@router.callback_query(F.data.startswith("demo:wins"))
async def cb_demo_wins(cb: CallbackQuery):
    """Show list of winning closed trades for a given period."""
    from datetime import timedelta
    parts = cb.data.split(":")
    days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 7
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.pnl, t.size_usd, t.side, t.closed_at,
                   m.title, s.city, s.target_date
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            LEFT JOIN signals s ON s.id = t.signal_id
            WHERE t.user_id = 0 AND t.status = 'closed' AND t.pnl > 0
              AND t.closed_at >= NOW() - $1::INTERVAL
            ORDER BY t.pnl DESC
            LIMIT 10
        """, timedelta(days=days))

    period_label = {1: "1 день", 3: "3 дня", 7: "7 дней", 30: "30 дней"}.get(days, f"{days}д")
    if not rows:
        await cb.message.edit_text(
            f"📭 <b>Удачных сделок за {period_label} нет</b>\n\nПозиции закроются после резолюции рынков.",
            reply_markup=back_portfolio_kb(), parse_mode="HTML"
        )
        return

    total_pnl = sum(float(r["pnl"]) for r in rows)
    lines = [f"✅ <b>Удачные сделки — {period_label} (топ {len(rows)})</b>"]
    lines.append(f"💰 Итого прибыль: <b>+${total_pnl:,.2f}</b>\n")
    lines.append(f"<code>{'Дата':<6} {'Город':<14} {'Side':<4} {'PnL':>7}  {'ROI':>6}</code>")
    for r in rows:
        pnl = float(r["pnl"])
        size = float(r["size_usd"])
        roi = pnl / size * 100
        city = (str(r.get("city") or "").title() or str(r.get("title") or ""))[:13]
        td = r.get("target_date")
        date_str = td.strftime("%d.%m") if td else "—"
        side = r["side"]
        lines.append(f"<code>{date_str:<6} {city:<14} {side:<4} +${pnl:>5.2f}  +{roi:>4.0f}%</code>")

    await cb.message.edit_text(
        safe_truncate("\n".join(lines), 3800),
        reply_markup=back_portfolio_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("demo:losses"))
async def cb_demo_losses(cb: CallbackQuery):
    """Show list of losing closed trades for a given period."""
    from datetime import timedelta
    parts = cb.data.split(":")
    days = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 7
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.pnl, t.size_usd, t.side, t.closed_at,
                   m.title, s.city, s.target_date
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            LEFT JOIN signals s ON s.id = t.signal_id
            WHERE t.user_id = 0 AND t.status = 'closed' AND t.pnl <= 0
              AND t.closed_at >= NOW() - $1::INTERVAL
            ORDER BY t.pnl ASC
            LIMIT 10
        """, timedelta(days=days))

    period_label = {1: "1 день", 3: "3 дня", 7: "7 дней", 30: "30 дней"}.get(days, f"{days}д")
    if not rows:
        await cb.message.edit_text(
            f"🎉 <b>Неудачных сделок за {period_label} нет!</b>\n\nВсе закрытые позиции прибыльные.",
            reply_markup=back_portfolio_kb(), parse_mode="HTML"
        )
        return

    total_loss = sum(float(r["pnl"]) for r in rows)
    lines = [f"❌ <b>Неудачные сделки — {period_label} ({len(rows)})</b>"]
    lines.append(f"📉 Итого убыток: <b>${total_loss:,.2f}</b>\n")
    lines.append(f"<code>{'Дата':<6} {'Город':<14} {'Side':<4} {'PnL':>7}  {'ROI':>6}</code>")
    for r in rows:
        pnl = float(r["pnl"])
        size = float(r["size_usd"])
        roi = pnl / size * 100
        city = (str(r.get("city") or "").title() or str(r.get("title") or ""))[:13]
        td = r.get("target_date")
        date_str = td.strftime("%d.%m") if td else "—"
        side = r["side"]
        lines.append(f"<code>{date_str:<6} {city:<14} {side:<4}  ${pnl:>5.2f}  {roi:>4.0f}%</code>")

    await cb.message.edit_text(
        safe_truncate("\n".join(lines), 3800),
        reply_markup=back_portfolio_kb(),
        parse_mode="HTML"
    )


@router.callback_query(F.data.startswith("demo:trade:"))
async def cb_trade_detail(cb: CallbackQuery):
    """Full trade detail card."""
    try:
        trade_id = int(cb.data.split(":")[-1])
    except (ValueError, IndexError):
        await cb.answer("Ошибка ID")
        return

    await cb.answer()
    text = await _build_trade_card(trade_id)
    await cb.message.edit_text(
        safe_truncate(text, 4000),
        reply_markup=back_portfolio_kb(),
        parse_mode="HTML"
    )

@router.message(Command("history"))
@router.message(F.text == "📈 История")
async def cmd_history(message: Message):
    from db.repo.analysis_repo import get_analysis_history

    history = await get_analysis_history(message.from_user.id, limit=10)
    if not history:
        await message.answer("📭 История анализов пуста")
        return

    lines = ["📈 <b>История анализов:</b>\n"]
    for item in history:
        advice = item["advice"] or "N/A"
        edge = float(item.get("edge") or 0) * 100
        lines.append(
            f"{'🟢' if 'BUY' in advice else '⏸'} <b>{_html.escape(fmt_market_title(str(item.get('title', ''))))}</b>\n"
            f"  {advice} | Edge:{_sign(edge)}{edge:.1f}% | {fmt_dt(item['created_at'])}\n"
        )
    await message.answer(safe_truncate("\n".join(lines), 4000), parse_mode="HTML")


@router.callback_query(F.data.startswith("trade:open:"))
async def cb_trade_open(cb: CallbackQuery):
    """Open a paper trade from signal."""
    parts = cb.data.split(":")
    market_id = parts[2]
    signal_id = int(parts[3]) if len(parts) > 3 else None
    await cb.answer()

    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    pool = await get_pool()
    async with pool.acquire() as conn:
        if signal_id:
            sig = await conn.fetchrow("SELECT * FROM signals WHERE id=$1", signal_id)
        else:
            sig = await conn.fetchrow(
                "SELECT * FROM signals WHERE market_id=$1 ORDER BY created_at DESC LIMIT 1",
                market_id,
            )

    if not sig:
        await cb.message.edit_text("❌ Сигнал не найден")
        return

    sig = dict(sig)
    side = "YES" if sig["advice"] == "BUY_YES" else "NO"
    entry_price = float(market.get("last_price_yes") or 0.5)
    if side == "NO":
        entry_price = 1 - entry_price
    size = float(sig.get("position_usd") or 10)

    await cb.message.edit_text(
        f"📥 <b>Открыть позицию?</b>\n\n"
        f"Рынок: {market['title'][:60]}\n"
        f"Сторона: <b>{side}</b>\n"
        f"Цена входа: {entry_price:.3f}\n"
        f"Размер: <b>${size:.2f}</b>\n\n"
        f"Edge: {float(sig['edge']) * 100:+.1f}%",
        reply_markup=trade_confirm_kb(market_id, side, size),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("trade:confirm:"))
async def cb_trade_confirm(cb: CallbackQuery):
    parts = cb.data.split(":")
    market_id = parts[2]
    side = parts[3]
    size = float(parts[4].replace("_", "."))
    await cb.answer()

    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    entry_price = float(market.get("last_price_yes") or 0.5)
    if side == "NO":
        entry_price = 1 - entry_price

    portfolio = await get_or_create_portfolio(cb.from_user.id)
    available = float(portfolio["bankroll"]) - float(portfolio["invested"])

    if size > available:
        await cb.message.edit_text(
            f"❌ Недостаточно средств\nДоступно: ${available:.2f}, нужно: ${size:.2f}"
        )
        return

    trade_id = await open_trade(
        {
            "user_id": cb.from_user.id,
            "market_id": market_id,
            "side": side,
            "size_usd": size,
            "entry_price": entry_price,
        }
    )

    await cb.message.edit_text(
        f"✅ <b>Позиция открыта!</b>\n\n"
        f"Рынок: {market['title'][:60]}\n"
        f"Сторона: {side}\n"
        f"Цена входа: {entry_price:.3f}\n"
        f"Размер: ${size:.2f}\n\n"
        f"ID сделки: #{trade_id}",
        parse_mode="HTML",
    )
