"""
Weather markets handler.
🎯 Топ рынки — дейт-пикер по датам экспирации (сегодня/завтра/послезавтра),
затем пагинированный список рынков с BUY-сигналами и ссылками на Polymarket.
Ручной анализ Polymarket URL — полный ансамбль прогнозов.
"""
import re
from datetime import date, timedelta, timezone
from datetime import datetime as _dt
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command
from loguru import logger

from data.polymarket_api import fetch_market_by_url
from analysis.weather_analyzer import analyze_weather_market, format_weather_analysis
from db.repo.market_repo import upsert_market
from bot.keyboards import back_kb, signal_actions_kb, top_dates_kb, top_date_page_kb
from bot.utils import safe_truncate, fmt_dt, fmt_market_timers, fmt_market_title


router = Router()

_ADVICE_ICON = {"BUY_YES": "🟢", "BUY_NO": "🔴", "HOLD": "⏸"}
_PER_PAGE = 8  # markets per page


def _date_label(d: date) -> str:
    """Return human label: Сегодня / Завтра / Послезавтра / DD.MM."""
    today = _dt.now(timezone.utc).date()
    delta = (d - today).days
    if delta == 0:
        return "Сегодня"
    elif delta == 1:
        return "Завтра"
    elif delta == 2:
        return "Послезавтра"
    else:
        return d.strftime("%d.%m")


@router.message(Command("top"))
@router.message(F.text == "🎯 Топ рынки")
async def cmd_top_markets(message: Message):
    from bot.keyboards import main_menu_kb, admin_main_menu_kb
    from config import ADMIN_IDS
    kb = admin_main_menu_kb() if message.from_user.id in ADMIN_IDS else main_menu_kb()
    await message.answer("Функция отключена. Используй: 💰 Портфель · 🤖 AI-анализ", reply_markup=kb)
async def _show_date_picker(message: Message, edit_msg=None) -> None:
    """Query DB for BUY-signal counts per date and show date-picker keyboard."""
    from db.database import get_pool
    from config import (DEMO_USER_ID, DEMO_MIN_POSITION_USD, DEMO_MAX_POSITION_USD,
                        DEMO_BUDGET_PCT, MAKER_REBATE, EDGE_THRESHOLD,
                        MAX_DAYS_AHEAD, MIN_WEATHER_SOURCES)
    pool = await get_pool()

    async with pool.acquire() as conn:
        last_scan = await conn.fetchval(
            "SELECT MAX(created_at) FROM signals WHERE created_at > NOW() - INTERVAL '6 hours'"
        )
        rows = await conn.fetch("""
            SELECT s.target_date, COUNT(DISTINCT s.market_id) AS cnt,
                   ROUND(MAX(ABS(s.edge)) * 100, 1) AS max_edge,
                   ROUND(AVG(ABS(s.edge)) * 100, 1) AS avg_edge
            FROM signals s
            JOIN markets m ON s.market_id = m.market_id
            WHERE s.advice IN ('BUY_YES', 'BUY_NO')
              AND s.ensemble_mode = 'full'
              AND s.created_at > NOW() - INTERVAL '40 minutes'
              AND m.end_date > NOW()
            GROUP BY s.target_date
            ORDER BY s.target_date
        """)
        weather_total = await conn.fetchval("SELECT COUNT(*) FROM markets WHERE is_active=TRUE AND market_type IN ('max_temp','min_temp','range_temp')")
        open_count = await conn.fetchval(
            "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND strategy_id=1 AND status='open'", DEMO_USER_ID
        )
        pf = await conn.fetchrow(
            "SELECT bankroll, invested FROM portfolio WHERE user_id=$1 AND strategy_id=1", DEMO_USER_ID
        )
        real_open_count = await conn.fetchval(
            """SELECT COUNT(*) FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               WHERE r.user_id=1 AND r.status IN ('open','filled','pending_stub')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '12 hours')"""
        )
        real_spent = await conn.fetchval(
            """SELECT COALESCE(SUM(r.size_usd),0) FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               WHERE r.user_id=1 AND r.status IN ('open','filled','pending_stub')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '12 hours')"""
        )
        # PnL from DB with correct YES/NO formula (jsonb->>1 = NO token id)
        real_pnl_row = await conn.fetchval(
            """SELECT COALESCE(SUM(
                 CASE WHEN m.clob_token_ids IS NOT NULL
                       AND r.token_id = (m.clob_token_ids::jsonb->>1)
                 THEN ((1.0 - COALESCE(m.last_price_yes, 0.5)) - r.price) * r.size_usd / NULLIF(r.price, 0)
                 ELSE (COALESCE(m.last_price_yes, r.price) - r.price) * r.size_usd / NULLIF(r.price, 0)
                 END
               ), 0)
               FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               WHERE r.user_id = 1 AND r.status IN ('open','filled','pending_stub')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '12 hours')"""
        )
        demo_pnl_row = await conn.fetchval(
            """SELECT COALESCE(SUM(
                 CASE WHEN pt.side = 'YES'
                 THEN (COALESCE(m.last_price_yes, pt.entry_price) - pt.entry_price) * pt.size_usd / NULLIF(pt.entry_price, 0)
                 ELSE ((1.0 - COALESCE(m.last_price_yes, 0.5)) - pt.entry_price) * pt.size_usd / NULLIF(pt.entry_price, 0)
                 END
               ), 0)
               FROM paper_trades pt
               LEFT JOIN markets m ON pt.market_id = m.market_id
               WHERE pt.user_id = $1 AND pt.status = 'open'""",
            DEMO_USER_ID
        )
        # Last scan actions
        _scan_from = last_scan if last_scan else None
        if _scan_from:
            last_scan_opened = await conn.fetchval(
                "SELECT COUNT(*) FROM real_orders WHERE user_id=1 AND created_at >= $1",
                _scan_from
            )
            last_scan_cancelled = await conn.fetchval(
                "SELECT COUNT(*) FROM real_orders WHERE user_id=1 AND status='cancelled' AND updated_at >= $1",
                _scan_from
            )
        else:
            last_scan_opened = 0
            last_scan_cancelled = 0

    if not rows:
        txt = "📭 <b>Нет full-ensemble BUY-сигналов</b>\n\nСкан каждые 15 минут. 5+ моделей, ликвидность $1000+."
        if edit_msg:
            await edit_msg.edit_text(txt, parse_mode="HTML")
        else:
            await message.answer(txt, parse_mode="HTML")
        return

    scan_str = fmt_dt(last_scan) if last_scan else "—"
    total_buy = sum(r["cnt"] for r in rows)
    bankroll = float(pf["bankroll"]) if pf else 100000.0
    invested = float(pf["invested"]) if pf else 0.0
    free = bankroll - invested
    maker_pct = MAKER_REBATE * 100
    edge_pct = EDGE_THRESHOLD * 100

    from data.bot_settings import get_demo_budget_usd as _get_demo_budget_usd
    demo_budget = _get_demo_budget_usd()
    demo_pnl = float(demo_pnl_row or 0)
    demo_pnl_icon = "📈" if demo_pnl >= 0 else "📉"
    demo_pnl_sign = "+" if demo_pnl >= 0 else ""
    pos_usd = max(DEMO_MIN_POSITION_USD, min(DEMO_MAX_POSITION_USD, (free * DEMO_BUDGET_PCT / total_buy) if total_buy > 0 else DEMO_MIN_POSITION_USD))
    lines = [
        "🎯 <b>Обзор погодных рынков Polymarket</b>",
        f"<i>Скан: {scan_str}</i>",
        "",
        "📊 <b>Текущая обстановка:</b>",
        f"  Погодных рынков на платформе: <b>{weather_total}</b>",
        f"  Full-ensemble BUY-сигналов (скан): <b>{total_buy}</b>",
        "",
        "📊 <b>Демо-портфель:</b>",
        f"  Капитал: <b>${bankroll:,.0f}</b>",
        f"  Открытых позиций: <b>{open_count}</b>",
        f"  Бюджет: ${demo_budget:,.0f} · Свободно: ${free:,.0f}",
        f"  {demo_pnl_icon} Unrealized PnL: <b>{demo_pnl_sign}${demo_pnl:.2f}</b>",
        "",
    ]

    # Real portfolio block — prefer Data API pnl from balance_cache
    from data.bot_settings import get_real_budget_usd
    from services.real_trader import get_clob_balance as _get_clob_balance
    import os as _os, json as _json
    real_budget = get_real_budget_usd()
    _clob_bal = await _get_clob_balance()
    real_remaining = min(_clob_bal, real_budget) if _clob_bal >= 0 else max(0.0, real_budget - float(real_spent or 0))
    real_pnl = float(real_pnl_row or 0)
    # Override with Data API pnl if available and fresh (< 15 min)
    _cache_path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(
        _os.path.abspath(__file__)))), "balance_cache.json")
    try:
        with open(_cache_path) as _cf:
            _bc = _json.load(_cf)
        if _bc.get("positions_pnl") is not None:
            from datetime import datetime as _dt, timezone as _tz
            # Prefer positions_updated_at (set by live fetch) over updated_at (set by scheduler)
            _upd_str = _bc.get("positions_updated_at") or _bc.get("updated_at", "")
            if _upd_str:
                _upd = _dt.fromisoformat(_upd_str.replace("Z", "+00:00"))
                _age = (_dt.now(_tz.utc) - _upd).total_seconds() / 60
                if _age < 10:
                    real_pnl = float(_bc["positions_pnl"])
    except Exception:
        pass
    real_pnl_icon = "📈" if real_pnl >= 0 else "📉"
    real_pnl_sign = "+" if real_pnl >= 0 else ""
    try:
        with open(_cache_path) as _cf2:
            _bc2b = _json.load(_cf2)
        _real_clob = float(_bc2b.get("clob_balance") or _clob_bal)
        _real_pos_val = float(_bc2b.get("positions_value") or 0)
        _real_total = _real_clob + _real_pos_val
    except Exception:
        _real_total = _clob_bal if _clob_bal >= 0 else 0.0
    lines += [
        "💰 <b>Реальный портфель:</b>",
        f"  Капитал: <b>${_real_total:.2f}</b>",
        f"  Открытых позиций: <b>{real_open_count or 0}</b>",
        f"  Бюджет: ${real_budget:.0f} · Свободно: ${real_remaining:.2f}",
        f"  {real_pnl_icon} Unrealized PnL: <b>{real_pnl_sign}${real_pnl:.2f}</b>",
        "",
    ]
    from data.bot_settings import get_real_bet_range as _get_real_bet_range, get_demo_bet_range as _get_demo_bet_range
    _real_min, _real_max = _get_real_bet_range()
    _demo_min, _demo_max = _get_demo_bet_range()
    lines += [
        "🔍 <b>Последний скан:</b>",
        f"  {scan_str} · <b>{total_buy}</b> BUY-сигналов",
        f"  Реал: открыто <b>{last_scan_opened}</b> · отменено <b>{last_scan_cancelled}</b>",
        "",
        "🧮 <b>Стратегия:</b>",
        f"  📊 Демо: позиция <b>${_demo_min:.1f}–${_demo_max:.1f}</b> (perf-based) | бюджет ${demo_budget:.0f}",
        f"  💰 Реал: позиция <b>${_real_min:.1f}–${_real_max:.1f}</b> (perf-based) | бюджет ${real_budget:.0f}",
        f"  Maker-ордера (rebate +{maker_pct:.1f}%) | мин. net edge >{edge_pct:.0f}%",
        f"  Consensus-only: full-ensemble ({MIN_WEATHER_SOURCES}+ источника, 5+ моделей)",
        f"  Горизонт: 0–{MAX_DAYS_AHEAD} дня | Выход: по резолюции | Стоп-лосс реал: -80%",
        "",
        "📅 <b>Выбери дату экспирации:</b>",
    ]

    dates = []
    for r in rows:
        d = r["target_date"]
        label = _date_label(d)
        dates.append({
            "date": str(d),
            "label": f"{label} {d.strftime('%d.%m')} | edge до {r['max_edge']}% (ср. {r['avg_edge']}%)",
            "count": r["cnt"],
        })

    text = "\n".join(lines)
    kb = top_dates_kb(dates)
    if edit_msg:
        await edit_msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=kb)


def _signals_html(rows: list, date_label: str) -> bytes:
    """Generate HTML report for signals on a given date."""
    from datetime import datetime as dt
    now_str = dt.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    buy_yes = sum(1 for r in rows if r["advice"] == "BUY_YES")
    buy_no = len(rows) - buy_yes
    avg_edge = sum(abs(float(r["edge"])) for r in rows) / len(rows) * 100 if rows else 0

    rows_html = ""
    for i, r in enumerate(rows, 1):
        edge_pct = float(r["edge"]) * 100
        p_mkt = float(r["p_market"]) * 100
        p_mod = float(r["p_final"] if r["p_final"] else r["p_model"]) * 100
        slug = str(r["slug"] or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else "#"
        title = str(r["title"] or "")
        city = str(r["city"] or "").title()
        advice = "BUY YES" if r["advice"] == "BUY_YES" else "BUY NO"
        advice_color = "#27ae60" if r["advice"] == "BUY_YES" else "#e74c3c"
        edge_color = "#27ae60" if edge_pct > 0 else "#e74c3c"
        fc = r.get("forecast_temp_c")
        unc = r.get("uncertainty_c")
        rng = r.get("temp_range") or "—"
        liq = float(r.get("liquidity") or 0)
        end_date = r.get("end_date")
        close_str = ""
        if end_date:
            from bot.handlers.real_portfolio import _time_until
            close_str = _time_until(end_date)
        created = r["created_at"].strftime("%H:%M UTC") if r.get("created_at") else ""
        rows_html += f"""
        <tr>
          <td>{i}</td>
          <td><a href="{url}" target="_blank">{city} — {title}</a></td>
          <td style="color:{advice_color};font-weight:bold">{advice}</td>
          <td style="color:{edge_color};font-weight:bold">{edge_pct:+.1f}%</td>
          <td>{p_mkt:.1f}%</td>
          <td>{p_mod:.1f}%</td>
          <td>{f"{fc}°C" if fc is not None else "—"} {f"±{unc}" if unc else ""}</td>
          <td>{rng}</td>
          <td>{r.get("n_models") or "—"}</td>
          <td>${liq:,.0f}</td>
          <td>{close_str}</td>
          <td>{created}</td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<title>Сигналы {date_label} — {now_str}</title>
<style>
  body {{ font-family: Arial, sans-serif; font-size: 13px; background: #f5f5f5; margin: 20px; }}
  h1 {{ color: #2c3e50; }}
  .summary {{ background: #fff; padding: 12px 20px; border-radius: 8px; margin-bottom: 16px;
              display: flex; gap: 24px; flex-wrap: wrap; box-shadow: 0 1px 4px rgba(0,0,0,.1); }}
  .summary span {{ font-size: 14px; }}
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
<h1>📊 Сигналы на {date_label}</h1>
<div class="summary">
  <span>🕐 {now_str}</span>
  <span>📦 Всего: <b>{len(rows)}</b></span>
  <span>🟢 BUY YES: <b>{buy_yes}</b></span>
  <span>🔴 BUY NO: <b>{buy_no}</b></span>
  <span>📈 Средний edge: <b>{avg_edge:.1f}%</b></span>
</div>
<table>
<thead>
  <tr>
    <th>#</th><th>Рынок</th><th>Сигнал</th><th>Edge</th>
    <th>Рынок %</th><th>Модель %</th><th>Прогноз</th>
    <th>Диапазон</th><th>N мод.</th><th>Ликвидность</th>
    <th>Закроется</th><th>Создан</th>
  </tr>
</thead>
<tbody>{rows_html}
</tbody>
</table>
</body>
</html>"""
    return html.encode("utf-8")


def _signals_csv(rows: list) -> bytes:
    """Generate CSV export for signals."""
    import csv, io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "#", "Город", "Рынок", "URL", "Сигнал", "Edge %",
        "Рынок %", "Модель %", "p_final %", "Прогноз °C", "Неопред.",
        "Диапазон", "N моделей", "Ликвидность $", "Закроется", "Создан UTC"
    ])
    for i, r in enumerate(rows, 1):
        edge_pct = round(float(r["edge"]) * 100, 2)
        p_mkt = round(float(r["p_market"]) * 100, 1)
        p_mod = round(float(r["p_model"]) * 100, 1) if r.get("p_model") else ""
        p_fin = round(float(r["p_final"]) * 100, 1) if r.get("p_final") else ""
        slug = str(r["slug"] or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        city = str(r["city"] or "").title()
        advice = "BUY YES" if r["advice"] == "BUY_YES" else "BUY NO"
        liq = round(float(r.get("liquidity") or 0), 0)
        end_date = r.get("end_date")
        close_str = ""
        if end_date:
            from bot.handlers.real_portfolio import _time_until
            close_str = _time_until(end_date)
        created = r["created_at"].strftime("%Y-%m-%d %H:%M") if r.get("created_at") else ""
        writer.writerow([
            i, city, str(r["title"] or ""), url, advice, edge_pct,
            p_mkt, p_mod, p_fin,
            r.get("forecast_temp_c") or "", r.get("uncertainty_c") or "",
            r.get("temp_range") or "", r.get("n_models") or "",
            liq, close_str, created
        ])
    return buf.getvalue().encode("utf-8-sig")

@router.callback_query(F.data.startswith("top:date:"))
async def cb_top_date(cb: CallbackQuery):
    """Show signal summary for a date, then send HTML+CSV files."""
    parts = cb.data.split(":")
    date_str = parts[2]

    await cb.answer()
    from db.database import get_pool
    pool = await get_pool()

    try:
        date_obj = date.fromisoformat(date_str)
    except ValueError:
        await cb.message.edit_text("❌ Неверный формат даты")
        return

    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT DISTINCT ON (s.market_id)
                s.advice, s.edge, s.p_market, s.p_final, s.p_model,
                s.city, s.temp_range, s.forecast_temp_c, s.uncertainty_c,
                s.days_ahead, s.n_models, s.market_type, s.created_at,
                m.title, m.slug, m.liquidity, m.end_date
            FROM signals s
            JOIN markets m ON s.market_id = m.market_id
            WHERE s.target_date = $1
              AND s.advice IN ('BUY_YES', 'BUY_NO')
              AND s.created_at > NOW() - INTERVAL '40 minutes'
              AND m.end_date > NOW() + INTERVAL '2 hours'
            ORDER BY s.market_id, ABS(s.edge) DESC
            LIMIT 500
        """, date_obj)

    # Sort by edge descending
    rows = sorted(rows, key=lambda r: abs(float(r["edge"])), reverse=True)

    label = _date_label(date_obj)
    date_label = f"{label} {date_obj.strftime('%d.%m')}"

    from bot.keyboards import back_kb as back_to_dates_kb
    from aiogram.types import BufferedInputFile
    from bot.keyboards import top_dates_kb as _td

    if not rows:
        from bot.keyboards import back_kb
        await cb.message.edit_text(
            f"📭 <b>Нет актуальных сигналов на {date_label}</b>\n\n"
            f"<i>Сигналы действительны 40 минут после скана. Дождитесь следующего скана.</i>",
            parse_mode="HTML",
            reply_markup=back_kb(),
        )
        return

    buy_yes = sum(1 for r in rows if r["advice"] == "BUY_YES")
    buy_no = len(rows) - buy_yes
    avg_edge = sum(abs(float(r["edge"])) for r in rows) / len(rows) * 100
    max_edge = max(abs(float(r["edge"])) for r in rows) * 100
    total_liq = sum(float(r.get("liquidity") or 0) for r in rows)

    # Last signal time
    last_sig = max((r["created_at"] for r in rows if r.get("created_at")), default=None)
    sig_age = ""
    if last_sig:
        from datetime import timezone
        now_utc = last_sig.replace(tzinfo=None)
        import datetime as _dt
        age_min = (_dt.datetime.utcnow() - now_utc).total_seconds() / 60
        sig_age = f"<i>Скан: {fmt_dt(last_sig)}, {age_min:.0f} мин назад</i>\n"

    # Top 5 by edge for preview
    top5 = rows[:5]
    top_lines = []
    for r in top5:
        icon = "🟢" if r["advice"] == "BUY_YES" else "🔴"
        edge_pct = abs(float(r["edge"])) * 100
        city = str(r["city"] or "").title()
        title = fmt_market_title(str(r["title"] or ""))
        slug = str(r["slug"] or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        lnk = f'<a href="{url}">{city} — {title}</a>' if url else f"{city} — {title}"
        p_mod = float(r["p_final"] if r["p_final"] else r["p_model"]) * 100
        p_mkt = float(r["p_market"]) * 100
        top_lines.append(f"  {icon} {lnk} | edge <b>{edge_pct:.1f}%</b> ({p_mkt:.0f}%→{p_mod:.0f}%)")

    lines = [
        f"📊 <b>Сигналы на {date_label}</b>",
        sig_age,
        f"  Всего сигналов: <b>{len(rows)}</b> (🟢 YES: {buy_yes} | 🔴 NO: {buy_no})",
        f"  Edge: средний <b>{avg_edge:.1f}%</b>, макс <b>{max_edge:.1f}%</b>",
        f"  Суммарная ликвидность: <b>${total_liq:,.0f}</b>",
        "",
        "🏆 <b>Топ по edge:</b>",
    ] + top_lines + [
        "",
        "<i>📥 HTML и CSV со всеми сигналами отправлены ниже.</i>",
    ]

    from bot.keyboards import back_kb
    await cb.message.edit_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=back_kb(),
        disable_web_page_preview=True,
    )

    html_bytes = _signals_html(rows, date_label)
    csv_bytes = _signals_csv(rows)
    html_file = BufferedInputFile(html_bytes, filename=f"signals_{date_str}.html")
    csv_file = BufferedInputFile(csv_bytes, filename=f"signals_{date_str}.csv")

    await cb.message.answer_document(html_file, caption=f"📊 Сигналы {date_label} ({len(rows)} шт) — HTML")
    await cb.message.answer_document(csv_file, caption=f"📊 Сигналы {date_label} ({len(rows)} шт) — CSV")


@router.callback_query(F.data == "top:back")
async def cb_top_back(cb: CallbackQuery):
    """Return to date picker (edit in-place)."""
    await cb.answer()
    await _show_date_picker(cb.message, edit_msg=cb.message)


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.message(F.text.regexp(r"https?://.*polymarket\.com/event/"))
async def handle_polymarket_url(message: Message):
    """Intercept Polymarket URLs and run weather analysis."""
    url = message.text.strip()
    msg = await message.answer("⏳ Загружаю рынок...")

    market = await fetch_market_by_url(url)
    if not market:
        await msg.edit_text(
            "❌ Не удалось загрузить рынок.\n"
            "Проверь ссылку — формат: <code>https://polymarket.com/event/...</code>",
            parse_mode="HTML",
        )
        return

    await upsert_market(market)
    await _analyze_and_show(msg, market, message.from_user.id)


@router.callback_query(F.data.startswith("weather:analyze:"))
async def cb_analyze_market(cb: CallbackQuery):
    market_id = cb.data.split(":")[-1]
    await cb.answer("Анализирую...")

    from db.repo.market_repo import get_market
    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    await _analyze_and_show(cb.message, market, cb.from_user.id)


async def _analyze_and_show(msg, market: dict, user_id: int):
    """Run full weather analysis and display result."""
    await msg.edit_text("🔬 Анализирую (ансамбль GFS+ECMWF+WeatherAPI)...")

    result = await analyze_weather_market(market)

    if result is None:
        price_yes = float(market.get("last_price_yes") or 0)
        liq = float(market.get("liquidity") or 0)
        await msg.edit_text(
            f"⚠️ <b>Не удалось разобрать как погодный рынок</b>\n\n"
            f"📊 {market['title']}\n"
            f"YES: {price_yes:.1%} | 💧 ${liq:,.0f}\n\n"
            f"Поддерживаемые форматы:\n"
            f"• Will the highest temperature in [City] be above/below X°C on [Date]?\n"
            f"• Will it be between X and Y°C?",
            reply_markup=back_kb(),
            parse_mode="HTML",
        )
        return

    text = format_weather_analysis(market, result)

    signal_id = None
    if result["advice"] in ("BUY_YES", "BUY_NO"):
        from db.repo.signal_repo import save_signal
        from services.calibration_tracker import register_signal_for_calibration
        try:
            signal_id = await save_signal({
                "market_id": market["market_id"],
                "p_market": result["p_market"],
                "p_model": result["p_model"],
                "p_final": result.get("p_final", result["p_model"]),
                "edge": result["gross_edge"],
                "advice": result["advice"],
                "kelly_fraction": result["position_usd"] / 1000 if result["position_usd"] else 0,
                "position_usd": result["position_usd"],
                "city": result.get("city"),
                "target_date": result.get("target_date"),
                "forecast_temp_c": result.get("forecast_temp_c"),
                "base_forecast_c": result.get("base_forecast_c"),
                "uncertainty_c": result.get("uncertainty_c"),
                "model_spread_c": result.get("model_spread_c"),
                "metar_temp_c": result.get("metar_temp_c"),
                "metar_icao": result.get("metar_icao"),
                "temp_range": result.get("temp_range"),
                "market_type": result.get("market_type"),
                "n_models": result.get("n_models"),
                "sources": result.get("sources", []),
                "days_ahead": result.get("days_ahead"),
                "p_llm": result.get("p_llm"),
            })
            await register_signal_for_calibration(signal_id)
        except Exception as e:
            logger.error(f"Error saving signal: {e}")

    kb = signal_actions_kb(market["market_id"], signal_id, market.get("slug")) if signal_id else back_kb()
    await msg.edit_text(safe_truncate(text, 4000), reply_markup=kb, parse_mode="HTML")
