"""
Signals and market scan handlers
"""
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command

from db.repo.signal_repo import get_recent_signals
from bot.keyboards import back_kb, signal_actions_kb
from bot.utils import safe_truncate, fmt_dt, fmt_market_timers, fmt_market_title
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

_SIG_PER_PAGE = 1

router = Router()


def _market_url(signal: dict) -> str | None:
    slug = str(signal.get("slug") or "").strip()
    if slug:
        return f"https://polymarket.com/event/{slug}"
    return None


_MARKET_TYPE_RU = {
    "max_temp": "макс. температура дня",
    "min_temp": "мин. температура дня",
    "range_temp": "температура в диапазоне",
    "above_temp": "температура выше порога",
    "below_temp": "температура ниже порога",
    "precipitation": "осадки",
}

_ADVICE_RU = {
    "BUY_YES": "🟢 КУПИТЬ YES",
    "BUY_NO":  "🔴 КУПИТЬ NO",
    "HOLD":    "⏸ ДЕРЖАТЬ",
    "AVOID":   "⛔ ИЗБЕГАТЬ",
}


def _format_signal_card(s: dict) -> str:
    import json as _json

    advice_ru = _ADVICE_RU.get(s["advice"], s["advice"])
    edge_pct = float(s["edge"]) * 100
    sign = "+" if edge_pct > 0 else ""
    p_market = float(s["p_market"])
    p_model = float(s["p_model"])
    p_final = float(s.get("p_final") or p_model)
    position_usd = float(s.get("position_usd") or 0)
    liq = float(s.get("liquidity") or 0)
    market_url = _market_url(s)
    title = fmt_market_title(str(s.get("title", "")))

    city = s.get("city") or ""
    target_date = str(s.get("target_date") or "")[:10]
    fc = s.get("forecast_temp_c")
    base_fc = s.get("base_forecast_c")
    unc = s.get("uncertainty_c")
    spread = s.get("model_spread_c")
    metar = s.get("metar_temp_c")
    metar_icao = s.get("metar_icao") or ""
    temp_range = s.get("temp_range") or ""
    mtype = _MARKET_TYPE_RU.get(s.get("market_type") or "", s.get("market_type") or "")
    n_models = s.get("n_models") or 1
    days_ahead = s.get("days_ahead")
    p_llm = s.get("p_llm")
    station = s.get("station_code") or ""
    resolution_url = s.get("resolution_url") or ""

    raw_sources = s.get("sources")
    try:
        sources_list = _json.loads(raw_sources) if raw_sources else []
    except Exception:
        sources_list = []
    sources_str = ", ".join(sources_list) if sources_list else "open-meteo"

    raw_per_source = s.get("per_source_data")
    try:
        per_source = _json.loads(raw_per_source) if raw_per_source else {}
    except Exception:
        per_source = {}

    # Entry status
    trade_id = s.get("trade_id")
    trade_status = s.get("trade_status") or ""
    trade_size = float(s.get("trade_size_usd") or 0)

    lines = []

    # --- Заголовок ---
    if trade_id:
        if trade_status == "open":
            lines.append(f"✅ <b>ОТКРЫТА ПОЗИЦИЯ</b> #{trade_id} · ${trade_size:.0f}")
        elif trade_status == "closed":
            lines.append(f"🔒 <b>СДЕЛКА ЗАКРЫТА</b> #{trade_id}")
        else:
            lines.append(f"📋 <b>Позиция</b> #{trade_id}")
    else:
        lines.append(f"⛔ <b>Позиция не открыта</b> (не прошёл фильтр)")
    lines.append(f"{advice_ru}")
    lines.append(f"📊 <b>{title}</b>")
    timers = fmt_market_timers(s.get("created_at"), s.get("end_date"))
    if timers:
        lines.append(f"<i>{timers}</i>")
    lines.append("")

    # --- Неэффективность рынка ---
    lines.append("💡 <b>В чём неэффективность:</b>")
    if s["advice"] == "BUY_NO":
        diff = p_market - p_final
        lines.append(
            f"  Рынок оценивает YES в <b>{p_market:.1%}</b>, "
            f"наша модель — <b>{p_final:.1%}</b>.\n"
            f"  Рынок завышает вероятность на <b>{diff:.1%}</b> → "
            f"NO недооценён."
        )
    elif s["advice"] == "BUY_YES":
        diff = p_final - p_market
        lines.append(
            f"  Рынок оценивает YES в <b>{p_market:.1%}</b>, "
            f"наша модель — <b>{p_final:.1%}</b>.\n"
            f"  Рынок занижает вероятность на <b>{diff:.1%}</b> → "
            f"YES недооценён."
        )
    lines.append("")

    # --- Откуда данные ---
    if fc is not None:
        lines.append("🌡 <b>Данные прогноза погоды:</b>")
        if city:
            city_str = city.title()
            date_str = f" на {target_date}" if target_date else ""
            ahead_str = f" (через {days_ahead} дн.)" if days_ahead is not None else ""
            lines.append(f"  Город: <b>{city_str}</b>{date_str}{ahead_str}")
        lines.append(f"  Тип: {mtype}")
        lines.append(f"  Диапазон рынка: <b>{temp_range}</b>" if temp_range else "")

        # Per-source breakdown
        _SOURCE_NAMES = {
            "open-meteo": "Open-Meteo",
            "weatherapi": "WeatherAPI",
            "met-norway": "MET Norway",
        }
        is_max = (s.get("market_type") or "") in ("max_temp", "range_temp", "above_temp")
        if per_source:
            for src_key, src_data in per_source.items():
                src_name = _SOURCE_NAMES.get(src_key, src_key)
                n_tag = f" ({src_data['n']} мод.)" if src_data.get("n") and src_data["n"] > 1 else ""
                temp_val = src_data.get("max" if is_max else "min")
                if temp_val is not None:
                    lines.append(f"  {src_name}{n_tag}: <b>{temp_val}°C</b>")
        else:
            lines.append(f"  Источники ({n_models} мод.): <i>{sources_str}</i>")

        if metar is not None:
            lines.append(
                f"  METAR {metar_icao} (факт): <b>{metar}°C</b>"
            )

        # Ensemble summary
        lines.append(f"  Ансамбль: <b>{fc}°C</b> ±{unc}°C" if unc is not None else f"  Ансамбль: <b>{fc}°C</b>")
        if spread is not None and spread > 0:
            lines.append(f"  Разброс источников: ±{spread}°C")

        if station:
            lines.append(f"  Станция разрешения: {station}")
            if resolution_url:
                lines.append(f"  Источник: <a href=\"{resolution_url}\">Weather Underground</a>")
        lines.append("")

    # --- LLM подтверждение ---
    if p_llm is not None:
        lines.append("🤖 <b>Оценка LLM (DeepSeek/Grok):</b>")
        lines.append(
            f"  p_llm={p_llm:.1%} | p_model={p_model:.1%} → "
            f"финал: <b>{p_final:.1%}</b> (логит-ансамбль)"
        )
        lines.append("")

    # --- Edge и ставка ---
    lines.append("📈 <b>Торговые параметры:</b>")
    lines.append(f"  Цена рынка YES: {p_market:.1%} / NO: {1-p_market:.1%}")
    lines.append(f"  Модель YES: {p_model:.1%} | Финал: {p_final:.1%}")
    lines.append(f"  Edge (валовый): <b>{sign}{edge_pct:.1f}%</b>")
    net_approx = edge_pct - 2.0  # taker fee approx
    net_sign = "+" if net_approx > 0 else ""
    lines.append(f"  Net edge (~taker 2%): {net_sign}{net_approx:.1f}%")
    lines.append(f"  Kelly ставка: <b>${position_usd:.2f}</b>")
    if liq > 0:
        lines.append(f"  Ликвидность рынка: ${liq:,.0f}")
    lines.append("")

    # --- Как заработать ---
    side = "NO" if s["advice"] == "BUY_NO" else "YES"
    price_side = (1 - p_market) if side == "NO" else p_market
    lines.append(f"💰 <b>Как заработать:</b>")
    lines.append(
        f"  Купить <b>{side}</b> по цене ~{price_side:.3f} (${position_usd:.0f})\n"
        f"  Если прогноз верен → прибыль ~${position_usd * (1/price_side - 1):.0f}\n"
        f"  Стратегия: лимитный ордер (maker rebate +0.5% вместо taker fee -2%)"
    )
    lines.append("")

    # --- Метка времени со ссылкой ---
    slug = str(s.get("slug") or "").strip()
    sig_time = fmt_dt(s["created_at"])
    if slug:
        poly_url = f"https://polymarket.com/event/{slug}"
        lines.append(f'<i><a href="{poly_url}">Сигнал: {sig_time}</a></i>')
    else:
        lines.append(f"<i>Сигнал: {sig_time}</i>")

    return "\n".join(lines)


def _signal_kb(s: dict, page: int, total: int) -> InlineKeyboardMarkup:
    """4 action buttons + navigation + back for a single signal."""
    market_id = str(s.get("market_id") or "")
    signal_id = s.get("id")
    slug = str(s.get("slug") or "").strip()
    poly_url = f"https://polymarket.com/event/{slug}" if slug else None

    rows = []

    # Row 1: re-analyze (link moved to post text)
    row1 = [InlineKeyboardButton(text="🔄 Переанализировать", callback_data=f"signal:reanalyze:{market_id}")]
    rows.append(row1)

    # Row 2: Paper position + Update card
    row2 = []
    if signal_id:
        row2.append(InlineKeyboardButton(text="📥 Открыть позицию", callback_data=f"trade:open:{market_id}:{signal_id}"))
    row2.append(InlineKeyboardButton(text="🔃 Обновить", callback_data=f"signal:refresh:{signal_id}"))
    if row2:
        rows.append(row2)

    # Row 3: navigation prev / counter / next
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Пред", callback_data=f"signals:page:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total}", callback_data="noop"))
    if page + 1 < total:
        nav.append(InlineKeyboardButton(text="След ▶️", callback_data=f"signals:page:{page + 1}"))
    if nav:
        rows.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _fetch_buy_signals(limit: int = 200, fresh_only: bool = True) -> list:
    from db.database import get_pool
    pool = await get_pool()
    freshness = "AND s.created_at > NOW() - INTERVAL '40 minutes'" if fresh_only else ""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT DISTINCT ON (s.market_id)
                s.*, m.title, m.category, m.slug, m.end_date, m.liquidity,
                pt.id AS trade_id, pt.status AS trade_status,
                pt.size_usd AS trade_size_usd, pt.entry_price AS trade_entry_price
            FROM signals s
            JOIN markets m ON s.market_id = m.market_id
            LEFT JOIN paper_trades pt ON pt.signal_id = s.id AND pt.user_id = 0
            WHERE s.advice IN ('BUY_YES', 'BUY_NO')
              {freshness}
              AND m.end_date > NOW() + INTERVAL '2 hours'
            ORDER BY s.market_id, ABS(s.edge) DESC, s.created_at DESC
            LIMIT $1
            """,
            limit,
        )
    rows = sorted(rows, key=lambda r: abs(float(r["edge"])), reverse=True)
    return [dict(r) for r in rows]


def _render_signal_page(signals: list, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Render single signal card with action buttons + navigation."""
    total = len(signals)
    page = max(0, min(page, total - 1))
    s = signals[page]

    header = f"📊 <b>BUY-сигналы</b> — {page + 1} из {total}\n\n"
    text = header + _format_signal_card(s)
    kb = _signal_kb(s, page, total)
    return safe_truncate(text), kb




def _signals_html_report(signals: list) -> bytes:
    """HTML report for all current signals."""
    from datetime import datetime as dt
    now_str = dt.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    buy_yes = sum(1 for s in signals if s["advice"] == "BUY_YES")
    buy_no = len(signals) - buy_yes
    rows_html = ""
    for i, s in enumerate(signals, 1):
        edge_pct = float(s["edge"]) * 100
        p_mkt = float(s["p_market"]) * 100
        p_fin = float(s.get("p_final") or s.get("p_model") or 0) * 100
        slug = str(s.get("slug") or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else "#"
        title = str(s.get("title") or "")
        city = str(s.get("city") or "").title()
        advice = "BUY YES" if s["advice"] == "BUY_YES" else "BUY NO"
        advice_color = "#27ae60" if s["advice"] == "BUY_YES" else "#e74c3c"
        edge_color = "#27ae60" if edge_pct > 0 else "#e74c3c"
        fc = s.get("forecast_temp_c")
        unc = s.get("uncertainty_c")
        rng = s.get("temp_range") or "—"
        liq = float(s.get("liquidity") or 0)
        end_date = s.get("end_date")
        close_str = ""
        if end_date:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
            if hasattr(end_date, "tzinfo") and end_date.tzinfo is None:
                end_date = end_date.replace(tzinfo=timezone.utc)
            secs = (end_date - now).total_seconds()
            if secs > 0:
                close_str = f"через {secs/3600:.0f}ч" if secs >= 3600 else f"через {int(secs/60)}м"
        target = str(s.get("target_date") or "")[:10]
        created = s["created_at"].strftime("%H:%M UTC") if s.get("created_at") else ""
        rows_html += f"""
        <tr>
          <td>{i}</td>
          <td>{target}</td>
          <td><a href="{url}" target="_blank">{city} — {title}</a></td>
          <td style="color:{advice_color};font-weight:bold">{advice}</td>
          <td style="color:{edge_color};font-weight:bold">{edge_pct:+.1f}%</td>
          <td>{p_mkt:.1f}%</td>
          <td>{p_fin:.1f}%</td>
          <td>{f"{fc}°C" if fc is not None else "—"} {f"±{unc}" if unc else ""}</td>
          <td>{rng}</td>
          <td>{s.get("n_models") or "—"}</td>
          <td>${liq:,.0f}</td>
          <td>{close_str}</td>
          <td>{created}</td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="UTF-8">
<title>Сигналы — {now_str}</title>
<style>
  body{{font-family:Arial,sans-serif;font-size:13px;background:#f5f5f5;margin:20px}}
  h1{{color:#2c3e50}}
  .sum{{background:#fff;padding:12px 20px;border-radius:8px;margin-bottom:16px;display:flex;gap:24px;flex-wrap:wrap;box-shadow:0 1px 4px rgba(0,0,0,.1)}}
  table{{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.1);border-radius:8px;overflow:hidden}}
  th{{background:#2c3e50;color:#fff;padding:8px 10px;text-align:left;font-size:12px}}
  td{{padding:7px 10px;border-bottom:1px solid #eee;vertical-align:middle}}
  tr:last-child td{{border-bottom:none}}
  tr:hover td{{background:#f0f8ff}}
  a{{color:#2980b9;text-decoration:none}}
</style></head><body>
<h1>📊 Актуальные BUY-сигналы</h1>
<div class="sum">
  <span>🕐 {now_str}</span>
  <span>📦 Всего: <b>{len(signals)}</b></span>
  <span>🟢 BUY YES: <b>{buy_yes}</b></span>
  <span>🔴 BUY NO: <b>{buy_no}</b></span>
</div>
<table><thead><tr>
  <th>#</th><th>Дата</th><th>Рынок</th><th>Сигнал</th><th>Edge</th>
  <th>Рынок%</th><th>Модель%</th><th>Прогноз</th><th>Диапазон</th>
  <th>N мод.</th><th>Ликвидность</th><th>Закроется</th><th>Создан</th>
</tr></thead><tbody>{rows_html}
</tbody></table></body></html>"""
    return html.encode("utf-8")


def _signals_csv_report(signals: list) -> bytes:
    """CSV export for all current signals."""
    import csv, io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["#", "Дата", "Город", "Рынок", "URL", "Сигнал", "Edge%",
                     "Рынок%", "Модель%", "p_final%", "Прогноз°C", "Неопред.",
                     "Диапазон", "N мод.", "Ликвид.$", "Закроется", "Создан UTC"])
    for i, s in enumerate(signals, 1):
        edge_pct = round(float(s["edge"]) * 100, 2)
        p_mkt = round(float(s["p_market"]) * 100, 1)
        p_mod = round(float(s["p_model"]) * 100, 1) if s.get("p_model") else ""
        p_fin = round(float(s["p_final"]) * 100, 1) if s.get("p_final") else ""
        slug = str(s.get("slug") or "").strip()
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        city = str(s.get("city") or "").title()
        advice = "BUY YES" if s["advice"] == "BUY_YES" else "BUY NO"
        liq = round(float(s.get("liquidity") or 0))
        end_date = s.get("end_date")
        close_str = ""
        if end_date:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
            if hasattr(end_date, "tzinfo") and end_date.tzinfo is None:
                end_date = end_date.replace(tzinfo=timezone.utc)
            secs = (end_date - now).total_seconds()
            if secs > 0:
                close_str = f"через {secs/3600:.0f}ч" if secs >= 3600 else f"через {int(secs/60)}м"
        created = s["created_at"].strftime("%Y-%m-%d %H:%M") if s.get("created_at") else ""
        writer.writerow([i, str(s.get("target_date") or "")[:10], city,
                         str(s.get("title") or ""), url, advice, edge_pct,
                         p_mkt, p_mod, p_fin,
                         s.get("forecast_temp_c") or "", s.get("uncertainty_c") or "",
                         s.get("temp_range") or "", s.get("n_models") or "",
                         liq, close_str, created])
    return buf.getvalue().encode("utf-8-sig")

@router.message(Command("signals"))
@router.message(F.text == "📊 Сигналы")
async def cmd_signals(message: Message):
    from bot.keyboards import main_menu_kb, admin_main_menu_kb
    from config import ADMIN_IDS
    kb = admin_main_menu_kb() if message.from_user.id in ADMIN_IDS else main_menu_kb()
    await message.answer("Функция отключена. Используй: 💰 Портфель · 🤖 AI-анализ", reply_markup=kb)
@router.callback_query(F.data.startswith("signals:page:"))
async def cb_signals_page(cb: CallbackQuery):
    page = int(cb.data.split(":")[-1])
    await cb.answer()

    signals = await _fetch_buy_signals()
    if not signals:
        await cb.message.edit_text("📭 Сигналов нет", parse_mode="HTML")
        return

    text, kb = _render_signal_page(signals, page)
    await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("signal:refresh:"))
async def cb_refresh_signal(cb: CallbackQuery):
    signal_id = int(cb.data.split(":")[-1])
    await cb.answer("🔄 Обновление...")

    from db.database import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        s = await conn.fetchrow("""
            SELECT s.*, m.title, m.category, m.slug FROM signals s
            JOIN markets m ON s.market_id=m.market_id
            WHERE s.id=$1
        """, signal_id)

    if not s:
        await cb.message.edit_text("❌ Сигнал не найден")
        return

    s = dict(s)
    # Find position in current signals list for navigation
    signals = await _fetch_buy_signals()
    page = next((i for i, sig in enumerate(signals) if sig.get("id") == signal_id), 0)
    text = f"📊 <b>BUY-сигналы</b> — {page + 1} из {len(signals)}\n\n" + _format_signal_card(s)
    kb = _signal_kb(s, page, len(signals))

    await cb.message.edit_text(safe_truncate(text), reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data.startswith("signal:reanalyze:"))
async def cb_reanalyze_signal(cb: CallbackQuery):
    """Re-run full weather analysis for this market and update the card."""
    market_id = cb.data.split(":")[-1]
    await cb.answer("🔄 Переанализирую...")

    from db.repo.market_repo import get_market
    from analysis.weather_analyzer import analyze_weather_market
    from db.repo.signal_repo import save_signal

    market = await get_market(market_id)
    if not market:
        await cb.message.edit_text("❌ Рынок не найден")
        return

    await cb.message.edit_text(
        f"⏳ <b>Переанализирую рынок...</b>\n<i>{str(market.get('title',''))[:80]}</i>",
        parse_mode="HTML"
    )

    result = await analyze_weather_market(market)
    if not result:
        await cb.message.edit_text(
            f"⚠️ <b>Не удалось проанализировать</b>\n<i>{str(market.get('title',''))[:80]}</i>\n\n"
            "Рынок не распознан как погодный или нет данных прогноза.",
            parse_mode="HTML"
        )
        return

    # Save new signal
    new_id = None
    try:
        new_id = await save_signal({
            "market_id": market_id,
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
            "per_source": result.get("per_source", {}),
            "days_ahead": result.get("days_ahead"),
            "p_llm": result.get("p_llm"),
        })
    except Exception:
        pass

    # Build fresh signal dict for display
    fresh = {**market, **result, "id": new_id, "created_at": None, "end_date": market.get("end_date")}
    text = f"📊 <b>Свежий анализ</b>\n\n" + _format_signal_card(fresh)
    signals = await _fetch_buy_signals()
    page = next((i for i, s in enumerate(signals) if s.get("id") == new_id), 0)
    kb = _signal_kb(fresh, page, max(len(signals), 1))

    await cb.message.edit_text(safe_truncate(text), reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
