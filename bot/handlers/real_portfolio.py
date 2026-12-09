"""
Real money portfolio handlers — shows real_orders table as a portfolio view.
"""
import json
import os
import html
from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from bot.keyboards import back_kb, real_portfolio_kb, real_history_period_kb
from config import REAL_TRADING_ENABLED, POLY_ADDRESS
from db.database import get_pool
from bot.utils import safe_truncate, fmt_dt, fmt_market_title
from datetime import datetime, timezone, timedelta

router = Router()
from bot.handlers.experiment_settings import router as experiment_router
router.include_router(experiment_router)
from bot.handlers.equity_floor_settings import router as equity_floor_router
router.include_router(equity_floor_router)

REAL_USER_ID = 1


def _sign(v: float) -> str:
    return "+" if v >= 0 else ""



def _time_until(dt) -> str:
    """Return human-readable time until dt (e.g. 'через 3ч', 'через 2д').
    Accepts datetime, date, or ISO string. Date-only strings treated as 23:59:59 UTC."""
    if not dt:
        return ""
    now = datetime.now(timezone.utc)
    # Handle string input
    if isinstance(dt, str):
        dt = dt.replace("Z", "+00:00").strip()
        if "T" in dt or ("+" in dt[1:] and len(dt) > 10):
            try:
                dt = datetime.fromisoformat(dt)
            except Exception:
                return ""
        else:
            # date-only "2026-04-19" → end of day UTC
            try:
                from datetime import date as _d
                d = _d.fromisoformat(dt[:10])
                dt = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
            except Exception:
                return ""
    # Handle date (not datetime)
    from datetime import date as _d2
    if type(dt) is _d2:
        dt = datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=timezone.utc)
    # Ensure timezone-aware
    if hasattr(dt, "tzinfo") and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    diff = dt - now
    secs = diff.total_seconds()
    if secs <= 0:
        return "завершён"
    elif secs < 3600:
        return f"{int(secs/60)}м"
    elif secs < 172800:
        return f"{secs/3600:.0f}ч"
    else:
        return f"{int(secs/86400)}д"

async def _fetch_polymarket_positions() -> dict:
    """Fetch live portfolio data from Polymarket Data API + balance_cache.json."""
    result = {"cash": None, "positions_value": None, "portfolio": None, "pnl": None,
              "positions": [], "cache_age_min": None, "pending_settlement_count": 0,
              "pending_settlement_value": 0.0, "redeemable_count": 0, "redeemable_value": 0.0}

    def _is_ended(end_date) -> bool:
        if not end_date:
            return False
        try:
            raw = str(end_date).replace("Z", "+00:00").strip()
            now = datetime.now(timezone.utc)
            if "T" in raw or "+" in raw[1:]:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt <= now
            d = datetime.fromisoformat(raw[:10]).date()
            end_of_day = datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
            return end_of_day <= now
        except Exception:
            return False

    def _settlement_stats(active_positions: list[dict]) -> dict:
        pending = []
        redeemable = []
        for p in active_positions:
            value = float(p.get("currentValue", 0) or 0)
            if value <= 0:
                continue
            if bool(p.get("redeemable")):
                redeemable.append(p)
            elif _is_ended(p.get("endDate") or p.get("end_date")):
                pending.append(p)
        return {
            "pending_settlement_count": len(pending),
            "pending_settlement_value": round(sum(float(p.get("currentValue", 0) or 0) for p in pending), 2),
            "redeemable_count": len(redeemable),
            "redeemable_value": round(sum(float(p.get("currentValue", 0) or 0) for p in redeemable), 2),
        }

    try:
        import aiohttp
        from data.polymarket_data_v2 import fetch_positions
        addr = POLY_ADDRESS or ""
        if addr:
            async with aiohttp.ClientSession() as session:
                positions = await fetch_positions(session, addr)
                active = [p for p in positions if p["currentValue"] > 0]
                result["positions"] = active
                result["positions_value"] = round(sum(p["currentValue"] for p in active), 2)
                result["pnl"] = round(sum(p["cashPnl"] for p in active), 2)
                result.update(_settlement_stats(active))
    except Exception:
        pass

    try:
        cache_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "balance_cache.json")
        with open(cache_path) as f:
            cache = json.load(f)
        clob = cache.get("clob_balance", -1)
        if clob >= 0:
            result["cash"] = round(clob, 2)
        updated = cache.get("updated_at", "")
        if updated:
            try:
                dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - dt).total_seconds() / 60
                result["cache_age_min"] = round(age, 1)
            except Exception:
                pass
        # Write fresh positions + clob_balance back to cache so all screens stay in sync
        if result["pnl"] is not None:
            cache["positions_pnl"] = result["pnl"]
            cache["positions_value"] = result["positions_value"]
            cache["positions"] = result["positions"]  # only active, not expired
            cache["pending_settlement_count"] = result["pending_settlement_count"]
            cache["pending_settlement_value"] = result["pending_settlement_value"]
            cache["redeemable_count"] = result["redeemable_count"]
            cache["redeemable_value"] = result["redeemable_value"]
            cache["positions_updated_at"] = datetime.now(timezone.utc).isoformat()
            try:
                from services.real_trader import get_clob_balance as _gcb
                _live_clob = await _gcb()
                if _live_clob >= 0:
                    cache["clob_balance"] = _live_clob
                    cache["updated_at"] = datetime.now(timezone.utc).isoformat() + "Z"
                    result["cash"] = round(_live_clob, 2)
                    result["portfolio"] = round(_live_clob + (result["positions_value"] or 0), 2)
            except Exception:
                pass
            with open(cache_path, "w") as _fw:
                json.dump(cache, _fw)
    except Exception:
        pass

    if result["cash"] is not None and result["positions_value"] is not None:
        result["portfolio"] = round(result["positions_value"] + result["cash"], 2)

    return result


async def _fetch_latest_live_equity() -> dict:
    """Latest audited real-wallet equity snapshot: CLOB cash + live position value."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT ts, cash_usd, positions_value_usd, equity_usd,
                       positions_pnl_usd, active_db_risk_usd, active_db_count, source
                FROM real_equity_snapshots
                ORDER BY ts DESC
                LIMIT 1
                """
            )
        if not row:
            return {}
        age_min = (datetime.now(timezone.utc) - row["ts"]).total_seconds() / 60
        return {
            "ts": row["ts"],
            "cash": float(row["cash_usd"] or 0),
            "positions_value": float(row["positions_value_usd"] or 0),
            "equity": float(row["equity_usd"] or 0),
            "positions_pnl": None if row["positions_pnl_usd"] is None else float(row["positions_pnl_usd"]),
            "active_risk": float(row["active_db_risk_usd"] or 0),
            "active_count": int(row["active_db_count"] or 0),
            "source": str(row["source"] or "real_equity_snapshots"),
            "age_min": max(0.0, age_min),
        }
    except Exception:
        return {}


async def _fetch_real_guard_status() -> dict:
    """Current real-entry guard status, using the same logic as live trading."""
    try:
        from services.real_trader import _real_equity_guard
        ok, reason = await _real_equity_guard()
        return {"ok": bool(ok), "reason": str(reason or "")}
    except Exception as exc:
        return {"ok": False, "reason": f"guard unavailable: {exc}"}


async def _fetch_risk_release_forecast(limit: int = 3) -> list[dict]:
    """Upcoming active-risk release buckets aligned with the 36h real settlement lag."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            live = await conn.fetchrow(
                """
                SELECT equity_usd, active_db_risk_usd
                FROM real_equity_snapshots
                ORDER BY ts DESC
                LIMIT 1
                """
            )
            rows = await conn.fetch(
                """
                SELECT
                    m.end_date::date AS end_day,
                    m.end_date + INTERVAL '36 hours' AS release_at,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(ro.size_usd), 0) AS risk
                FROM real_orders ro
                LEFT JOIN markets m ON ro.market_id = m.market_id
                WHERE ro.user_id=$1
                  AND ro.status IN ('open','filled')
                  AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
                GROUP BY 1, 2
                ORDER BY 2 NULLS LAST
                LIMIT $2
                """,
                REAL_USER_ID, limit,
            )
        if not rows:
            return []
        equity = float(live["equity_usd"] or 0) if live else 0.0
        current_risk = float(live["active_db_risk_usd"] or 0) if live else sum(float(r["risk"] or 0) for r in rows)
        from services.real_trader import _risk_cap_for_equity
        allowed_risk = equity * _risk_cap_for_equity(equity) if equity > 0 else 0.0
        released = 0.0
        out = []
        for row in rows:
            risk = float(row["risk"] or 0)
            released += risk
            remaining_after = max(0.0, current_risk - released)
            out.append({
                "release_at": row["release_at"],
                "cnt": int(row["cnt"] or 0),
                "risk": risk,
                "remaining_after": remaining_after,
                "unlocks": bool(allowed_risk and remaining_after <= allowed_risk),
            })
        return out
    except Exception:
        return []


def _format_risk_release_forecast(rows: list[dict]) -> str:
    if not rows:
        return ""
    lines = ["⏱ <b>Разгрузка риска:</b>"]
    for row in rows[:3]:
        release_at = row.get("release_at")
        when = fmt_dt(release_at) if release_at else "без даты"
        unlock = " → unlock" if row.get("unlocks") else ""
        lines.append(
            f"  {when}: -${float(row['risk']):.2f}/{int(row['cnt'])} поз. "
            f"· риск после ~${float(row['remaining_after']):.2f}{unlock}"
        )
    return "\n".join(lines) + "\n"


async def _get_real_portfolio_text() -> str:
    from services.real_trader import get_real_budget_status, sync_real_orders_from_clob
    await sync_real_orders_from_clob()
    s = await get_real_budget_status()
    pm = await _fetch_polymarket_positions()
    guard = await _fetch_real_guard_status()
    release_forecast = await _fetch_risk_release_forecast()

    total = s["total_orders"]
    spent = s["spent_usd"]
    remaining = s["remaining_usd"]
    budget = s["budget_usd"]
    in_open = s["in_open_orders"]
    enabled = s["enabled"]

    status_icon = "🟢" if enabled else "🔴"
    guard_icon = "🟢" if guard.get("ok") else "🛡"
    guard_label = "готов к новым входам" if guard.get("ok") else "пауза новых входов"
    guard_reason = html.escape(str(guard.get("reason") or ""))
    pct = (spent / budget * 100) if budget > 0 else 0.0

    def _money(v, decimals=2): return f"<b>${v:.{decimals}f}</b>" if v is not None else "<i>—</i>"
    def _pnl(v):
        if v is None: return "<i>—</i>"
        sign = "+" if v >= 0 else ""
        color = "📈" if v >= 0 else "📉"
        return f"{color} <b>{sign}${v:.2f}</b>"

    age_str = f" <i>({pm['cache_age_min']:.1f} мин)</i>" if pm.get("cache_age_min") is not None else ""

    lines = [
        "<b>💰 Реальный портфель</b>",
        "https://polymarket.com/portfolio",
        "",
        f"💼 Портфель{age_str}: {_money(pm['portfolio'])}",
        f"💵 Cash (CLOB): {_money(pm['cash'])}",
        f"📊 Позиции (рын. цена): {_money(pm['positions_value'])}",
        f"📈 PnL позиций: {_pnl(pm['pnl'])}",
        f"⏳ Ожидает settlement: <b>${pm['pending_settlement_value']:.2f}</b> / {pm['pending_settlement_count']} поз.",
        f"♻️ Redeemable сейчас: <b>${pm['redeemable_value']:.2f}</b> / {pm['redeemable_count']} поз.",
        "",
        f"{status_icon} Торговля: {'включена' if enabled else 'отключена'}",
        f"{guard_icon} Real guard: <b>{guard_label}</b>",
        f"   <code>{guard_reason}</code>",
    ]
    release_block = _format_risk_release_forecast(release_forecast)
    if release_block:
        lines.append(release_block.rstrip())
    lines += [
        f"📊 Лимит бота: <b>${budget:.2f}</b>  · Свободно: <b>${remaining:.2f}</b>",
        f"📋 Всего ордеров: <b>{total}</b>",
    ]

    # Positions breakdown
    positions = pm.get("positions", [])
    if positions:
        import re as _re
        _month_abbr = {"january":"янв","february":"фев","march":"мар","april":"апр",
                       "may":"май","june":"июн","july":"июл","august":"авг",
                       "september":"сен","october":"окт","november":"ноя","december":"дек"}

        def _date_from_slug(slug: str) -> str:
            m = _re.search(r"on-(\w+)-(\d+)-(\d{4})$", slug or "")
            if not m:
                return ""
            mon = _month_abbr.get(m.group(1).lower(), m.group(1)[:3])
            return f"{m.group(2)} {mon}"

        # Filter out resolved/expired positions
        now_utc = datetime.now(timezone.utc)
        today_utc = now_utc.date()
        def _is_active(p) -> bool:
            ed = p.get("endDate") or p.get("end_date_iso") or ""
            if not ed:
                return True
            try:
                ed = str(ed).replace("Z", "+00:00")
                if "T" in ed or "+" in ed[1:] or ed.endswith("00:00"):
                    end_dt = datetime.fromisoformat(ed)
                    if end_dt.tzinfo is None:
                        end_dt = end_dt.replace(tzinfo=timezone.utc)
                    return end_dt > now_utc
                else:
                    # date-only string like "2026-04-19" — treat as end of that day UTC
                    from datetime import date as _date
                    end_date = _date.fromisoformat(ed[:10])
                    return end_date >= today_utc
            except Exception:
                return True
        active_positions = [p for p in positions if _is_active(p)]

        # Sort by cashPnl descending — most profitable on top
        active_positions.sort(key=lambda p: float(p.get("cashPnl", 0)), reverse=True)

        def _fmt_position(p) -> str:
            raw_title = p.get("title") or ""
            outcome = p.get("outcome", "")
            cur_val = float(p.get("currentValue", 0))
            pnl_p = float(p.get("cashPnl", 0))
            pnl_str = f"{'+' if pnl_p >= 0 else ''}${pnl_p:.2f}"
            dot = "🟢" if pnl_p > 0 else ("🔴" if pnl_p < 0 else "⚪")
            slug = p.get("eventSlug", "")
            url = f"https://polymarket.com/event/{slug}" if slug else ""
            short = fmt_market_title(raw_title)
            date_str = _date_from_slug(slug)
            label = f"{short} {date_str}".strip()
            title_html = f'<a href="{url}">{label}</a>' if url else label
            close_str = ""
            end_date_raw = p.get("endDate") or p.get("end_date_iso") or ""
            if end_date_raw:
                t = _time_until(end_date_raw)
                if t:
                    close_str = f"  ⏰ {t}"
            return f"  {dot} {title_html} [{outcome}] ${cur_val:.2f} ({pnl_str}){close_str}"

        n = len(active_positions)
        lines.append("")
        lines.append(f"<b>Открытые позиции ({n}):</b>")
        if n <= 10:
            for p in active_positions:
                lines.append(_fmt_position(p))
        else:
            top5 = active_positions[:5]
            n_plus = sum(1 for p in active_positions if float(p.get("cashPnl", 0)) > 0)
            n_minus = sum(1 for p in active_positions if float(p.get("cashPnl", 0)) < 0)
            bot5 = active_positions[-5:]
            lines.append(f"  📈 <i>В плюсе ({n_plus} из {n}):</i>")
            for p in top5:
                lines.append(_fmt_position(p))
            lines.append(f"  📉 <i>В минусе ({n_minus} из {n}):</i>")
            for p in bot5:
                lines.append(_fmt_position(p))

    return "\n".join(lines)


@router.message(F.text == "💰 Реальный")
@router.message(F.text == "💰 Реальный портфель")
@router.message(F.text == "💰 Портфель")
async def cmd_real_portfolio(message: Message):
    text = await _get_real_portfolio_text()
    await message.answer(text, parse_mode="HTML", reply_markup=real_portfolio_kb())


@router.callback_query(F.data == "back:real_portfolio")
async def cb_back_real_portfolio(cb: CallbackQuery):
    text = await _get_real_portfolio_text()
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=real_portfolio_kb())
    except Exception:
        await cb.message.answer(text, parse_mode="HTML", reply_markup=real_portfolio_kb())
    await cb.answer()



def _real_positions_html(rows_with_pnl: list) -> bytes:
    """HTML report for real open positions — same format as demo."""
    from datetime import datetime as dt
    now_str = dt.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    total_pnl = sum(pnl for pnl, _ in rows_with_pnl)
    wins = sum(1 for pnl, _ in rows_with_pnl if pnl >= 0)

    rows_html = ""
    for i, (pnl_est, r) in enumerate(rows_with_pnl, 1):
        entry = float(r["price"])
        size = float(r["size_usd"])
        roi = pnl_est / size * 100 if size else 0
        cur_price = entry + (pnl_est / size * entry) if size > 0 else entry
        slug = r.get("slug") or ""
        url = f"https://polymarket.com/event/{slug}" if slug else "#"
        title = str(r["title"] or r["market_id"])
        pnl_color = "#27ae60" if pnl_est >= 0 else "#e74c3c"
        side_color = "#27ae60" if r["side"] == "YES" else "#e74c3c"
        end_date = r.get("end_date")
        close_str = _time_until(end_date) if end_date else ""
        forecast = f"{float(r['forecast_temp_c']):.1f}" if r.get("forecast_temp_c") is not None else ""
        temp_range = str(r.get("temp_range") or "")
        p_model = f"{float(r['p_model'])*100:.1f}%" if r.get("p_model") is not None else ""
        p_market = f"{float(r['p_market'])*100:.1f}%" if r.get("p_market") is not None else ""
        edge = f"{float(r['sig_edge'])*100:+.1f}%" if r.get("sig_edge") is not None else ""
        n_models = str(r.get("n_models") or "")
        status = r["status"]
        rows_html += f"""
        <tr>
          <td>{i}</td>
          <td><a href="{url}" target="_blank">{title}</a></td>
          <td style="color:{side_color};font-weight:bold">{r['side']}</td>
          <td>${size:.2f}</td>
          <td>{entry:.3f}</td>
          <td>{cur_price:.3f}</td>
          <td style="color:{pnl_color};font-weight:bold">{pnl_est:+.2f}$</td>
          <td style="color:{pnl_color}">{roi:+.1f}%</td>
          <td>{close_str}</td>
          <td>{forecast}{"°C" if forecast else ""}</td>
          <td>{temp_range}</td>
          <td>{p_model}</td>
          <td>{p_market}</td>
          <td style="font-weight:bold">{edge}</td>
          <td>{n_models}</td>
          <td>{status}</td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<title>Реальные позиции — {now_str}</title>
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
<h1>💰 Реальные открытые позиции</h1>
<div class="summary">
  <span>🕐 {now_str}</span>
  <span>📦 Всего: <b>{len(rows_with_pnl)}</b></span>
  <span>✅ В плюсе: <b>{wins}</b></span>
  <span>❌ В минусе: <b>{len(rows_with_pnl)-wins}</b></span>
  <span style="color:{'#27ae60' if total_pnl>=0 else '#e74c3c'}">💰 Unrealized PnL: <b>{total_pnl:+.2f}$</b></span>
</div>
<table>
<thead>
  <tr>
    <th>#</th><th>Рынок</th><th>Сторона</th><th>Размер</th>
    <th>Вход</th><th>Тек.</th><th>PnL</th><th>ROI</th>
    <th>Закрытие</th><th>Прогноз</th><th>Диапазон</th>
    <th>Модель</th><th>Рынок был</th><th>Edge</th><th>N мод.</th>
    <th>Статус</th>
  </tr>
</thead>
<tbody>{rows_html}
</tbody>
</table>
</body>
</html>"""
    return html.encode("utf-8")


async def _build_real_positions_data(pool) -> list:
    """Fetch real open positions with PnL estimates. Returns list of (pnl, row) tuples."""
    import json as _json
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT r.id, r.market_id, r.token_id, r.side, r.size_usd, r.price, r.status,
                      r.created_at, r.relayer_order_id,
                      m.title, m.slug, m.last_price_yes, m.end_date, m.clob_token_ids,
                      s.forecast_temp_c, s.temp_range, s.p_model, s.p_market, s.edge AS sig_edge,
                      s.n_models, s.city, s.uncertainty_c, s.sources
               FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               LEFT JOIN signals s ON s.market_id = r.market_id
                 AND s.created_at = (
                   SELECT MAX(s2.created_at) FROM signals s2 WHERE s2.market_id = r.market_id
                 )
               WHERE r.user_id = $1 AND r.status IN ('open','filled','pending_stub')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
               ORDER BY r.created_at DESC LIMIT 200""",
            REAL_USER_ID,
        )
    rows_with_pnl = []
    for r in rows:
        entry = float(r["price"])
        last_yes = float(r["last_price_yes"] or 0.5)
        tids = r.get("clob_token_ids") or []
        if isinstance(tids, str):
            try:
                tids = _json.loads(tids)
            except Exception:
                tids = []
        is_no = len(tids) >= 2 and str(r.get("token_id") or "") == str(tids[1])
        cur_price = float(1.0 - last_yes) if is_no else float(last_yes)
        pnl_est = (cur_price - entry) * float(r["size_usd"]) / entry if entry > 0 else 0.0
        rows_with_pnl.append((pnl_est, r))
    rows_with_pnl.sort(key=lambda x: x[0], reverse=True)
    return rows_with_pnl


def _real_positions_csv(rows_with_pnl: list) -> bytes:
    """CSV export for real open positions — same columns as demo."""
    import csv, io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "#", "Рынок", "URL", "Сторона", "Размер $",
        "Вход", "Текущая цена", "PnL $", "ROI %",
        "Закрытие (UTC)", "Прогноз °C", "Диапазон", "Edge %", "N моделей", "Статус"
    ])
    for i, (pnl_est, r) in enumerate(rows_with_pnl, 1):
        entry = float(r["price"])
        size = float(r["size_usd"])
        roi = round(pnl_est / size * 100, 2) if size else ""
        cur_price = round(entry + (pnl_est / size * entry), 4) if size > 0 else entry
        slug = r.get("slug") or ""
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        title = str(r.get("title") or r["market_id"])
        end_date = r.get("end_date")
        close_str = _time_until(end_date) if end_date else ""
        forecast = round(float(r["forecast_temp_c"]), 1) if r.get("forecast_temp_c") is not None else ""
        temp_range = str(r.get("temp_range") or "")
        edge = round(float(r["sig_edge"]) * 100, 2) if r.get("sig_edge") is not None else ""
        n_models = r.get("n_models") or ""
        writer.writerow([i, title, url, r["side"], size, round(entry, 4), cur_price,
                         round(pnl_est, 2), roi, close_str, forecast, temp_range, edge, n_models, r["status"]])
    return buf.getvalue().encode("utf-8-sig")

@router.callback_query(F.data == "real:open")
async def cb_real_open_positions(cb: CallbackQuery):
    await cb.answer()
    import os as _os2, json as _json2
    from datetime import datetime as _dt2, timezone as _tz2

    # ── Primary source: balance_cache (real API positions with actual PnL) ──
    _bc_path = _os2.path.join(_os2.path.dirname(_os2.path.dirname(_os2.path.dirname(
        _os2.path.abspath(__file__)))), "balance_cache.json")
    api_positions = []
    api_total_pnl = None
    api_total_value = 0.0
    api_age_str = ""
    try:
        with open(_bc_path) as _f2:
            _bc2 = _json2.load(_f2)
        api_positions = [p for p in (_bc2.get("positions") or []) if float(p.get("currentValue", 0)) > 0]
        api_total_pnl = float(_bc2.get("positions_pnl") or 0)
        api_total_value = float(_bc2.get("positions_value") or 0)
        _upd_str2 = _bc2.get("positions_updated_at") or _bc2.get("updated_at", "")
        if _upd_str2:
            _upd2 = _dt2.fromisoformat(_upd_str2.replace("Z", "+00:00"))
            _age2 = (_dt2.now(_tz2.utc) - _upd2).total_seconds() / 60
            api_age_str = f"{_age2:.0f} мин назад"
    except Exception:
        pass

    # ── Secondary source: DB — for pending orders not yet in API ──
    pool = await get_pool()
    async with pool.acquire() as conn:
        db_rows = await conn.fetch(
            """SELECT r.id, r.market_id, r.side, r.size_usd, r.price, r.status,
                      m.title, m.slug, m.end_date
               FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               WHERE r.user_id = $1 AND r.status IN ('open','filled','pending_stub')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
               ORDER BY r.created_at DESC
               LIMIT 200""",
            REAL_USER_ID,
        )

    if not api_positions and not db_rows:
        await cb.message.edit_text(
            "📂 <b>Открытые позиции</b>\n\nОткрытых ордеров нет.",
            parse_mode="HTML",
            reply_markup=back_kb(),
        )
        return

    # Build set of (slug, outcome.upper()) from API for matching
    api_slugs = {
        (str(p.get("eventSlug") or ""), str(p.get("outcome") or "").upper())
        for p in api_positions
    }

    # Pending = DB orders not yet reflected in API
    pending_rows = [
        r for r in db_rows
        if (str(r.get("slug") or ""), str(r.get("side") or "").upper()) not in api_slugs
    ]
    pending_count = len(pending_rows)

    # Total invested from DB
    total_invested = sum(float(r["size_usd"]) for r in db_rows)

    # Sort API positions by cashPnl descending
    api_sorted = sorted(api_positions, key=lambda p: float(p.get("cashPnl") or 0), reverse=True)
    total_api_count = len(api_positions)

    pnl_icon = "🟢" if (api_total_pnl or 0) >= 0 else "🔴"
    pnl_str = f"{_sign(api_total_pnl)}${api_total_pnl:.2f}" if api_total_pnl is not None else "н/д"
    age_label = f" [{api_age_str}]" if api_age_str else ""

    lines = [f"📂 <b>Открытые позиции: {total_api_count}</b>" +
             (f" + {pending_count} ожидают" if pending_count > 0 else "") + "\n"]
    lines.append(
        f"{pnl_icon} Нереализованный PnL: <b>{pnl_str}</b><i>{age_label}</i>\n"
        f"  💼 Текущая стоимость: ${api_total_value:.2f}  |  Инвестировано: ${total_invested:.2f}\n"
    )

    # Top profitable from API
    top_profit = [p for p in api_sorted if float(p.get("cashPnl") or 0) > 0][:5]
    if top_profit:
        lines.append("🏆 <b>Лучшие позиции:</b>")
        for p in top_profit:
            pnl = float(p.get("cashPnl") or 0)
            val = float(p.get("currentValue") or 0)
            slug = p.get("eventSlug") or ""
            side = str(p.get("outcome") or "").upper()
            title = fmt_market_title(str(p.get("title") or slug))
            url = f"https://polymarket.com/event/{slug}" if slug else ""
            link = f'<a href="{url}">{title}</a>' if url else f"<b>{title}</b>"
            end_date = p.get("endDate")
            end_str = f" ⏰ {_time_until(end_date)}" if end_date else ""
            roi = pnl / (val - pnl) * 100 if (val - pnl) > 0 else 0
            lines.append(f"  🟢 {link} | {side} | <b>+${pnl:.2f} ({roi:+.1f}%)</b>{end_str}")

    lines.append("")

    # Top losing from API
    top_loss = [p for p in reversed(api_sorted) if float(p.get("cashPnl") or 0) < 0][:5]
    if top_loss:
        lines.append("📉 <b>Худшие позиции:</b>")
        for p in top_loss:
            pnl = float(p.get("cashPnl") or 0)
            val = float(p.get("currentValue") or 0)
            slug = p.get("eventSlug") or ""
            side = str(p.get("outcome") or "").upper()
            title = fmt_market_title(str(p.get("title") or slug))
            url = f"https://polymarket.com/event/{slug}" if slug else ""
            link = f'<a href="{url}">{title}</a>' if url else f"<b>{title}</b>"
            end_date = p.get("endDate")
            end_str = f" ⏰ {_time_until(end_date)}" if end_date else ""
            cost = val - pnl
            roi = pnl / cost * 100 if cost > 0 else 0
            lines.append(f"  🔴 {link} | {side} | <b>${pnl:.2f} ({roi:+.1f}%)</b>{end_str}")

    # Pending orders section
    if pending_rows:
        lines.append(f"\n⏳ <b>Ожидают исполнения ({pending_count}):</b>")
        for r in pending_rows[:5]:
            title = fmt_market_title(str(r.get("title") or r["market_id"]))
            lines.append(f"  ○ {title} | {r['side']} | ${float(r['size_usd']):.2f}")

    lines.append("\n<i>📥 HTML и CSV со всеми позициями отправлены ниже.</i>")

    from bot.keyboards import back_to_real_kb
    from aiogram.types import BufferedInputFile

    # Build HTML/CSV: deduplicate db_rows by (slug, side) to avoid legacy duplicates.
    # For each (slug, side) keep only the most recent DB row; use API PnL if available.
    import json as _json
    seen_keys: set = set()
    deduped_rows = []
    for r in db_rows:  # db_rows already sorted by created_at DESC
        key = (str(r.get("slug") or ""), str(r.get("side") or "").upper())
        if key not in seen_keys:
            seen_keys.add(key)
            deduped_rows.append(r)
    rows_with_pnl = []
    for r in deduped_rows:
        slug_r = str(r.get("slug") or "")
        side_r = str(r.get("side") or "").upper()
        api_match = next(
            (p for p in api_positions
             if str(p.get("eventSlug") or "") == slug_r
             and str(p.get("outcome") or "").upper() == side_r),
            None,
        )
        pnl_est = float(api_match.get("cashPnl") or 0) if api_match else 0.0
        rows_with_pnl.append((pnl_est, r))
    rows_with_pnl.sort(key=lambda x: x[0], reverse=True)

    html_bytes = _real_positions_html(rows_with_pnl)
    csv_bytes = _real_positions_csv(rows_with_pnl)
    html_file = BufferedInputFile(html_bytes, filename="real_positions.html")
    csv_file = BufferedInputFile(csv_bytes, filename="real_positions.csv")

    await cb.message.edit_text(
        safe_truncate("\n".join(lines), 4000),
        parse_mode="HTML",
        reply_markup=back_to_real_kb(),
        disable_web_page_preview=True,
    )
    await cb.message.answer_document(html_file, caption=f"💰 Реальные позиции ({len(db_rows)}) — HTML")
    await cb.message.answer_document(csv_file, caption=f"💰 Реальные позиции ({len(db_rows)}) — CSV")




async def _real_settings_text(s2=None) -> str:
    from data.experiment_policy import experiment_label
    experiment_note = experiment_label()
    from services.real_trader import get_real_budget_status
    from data.bot_settings import (
        get_real_bet_range,
        get_real_budget_usd,
        get_real_city_bet_range,
        get_real_city_second_position_enabled,
        get_real_enabled,
        get_real_max_active_risk_pct,
        get_real_primary_second_position_enabled,
        get_real_secondary_city,
        get_real_secondary_city_enabled,
        get_real_strategy_city,
    )
    if s2 is None:
        s2 = await get_real_budget_status()
    budget = get_real_budget_usd()
    bet_min, bet_max = get_real_bet_range()
    from data.bot_settings import get_real_goal_usd
    goal = get_real_goal_usd()
    risk_pct = get_real_max_active_risk_pct()
    enabled = get_real_enabled()
    primary_city = get_real_strategy_city()
    primary_second = get_real_primary_second_position_enabled()
    secondary_city = get_real_secondary_city()
    secondary_enabled = get_real_secondary_city_enabled()
    primary_bet_min, primary_bet_max = get_real_city_bet_range(primary_city)
    secondary_second = (
        get_real_city_second_position_enabled(secondary_city)
        if secondary_city else False
    )
    secondary_bet = (
        get_real_city_bet_range(secondary_city)
        if secondary_city else (0.0, 0.0)
    )
    pnl = s2.get("realized_pnl", 0.0)
    pnl_sign = "+" if pnl >= 0 else ""
    wins = s2.get("wins", 0)
    losses = s2.get("losses", 0)
    icon = "🟢" if enabled else "🔴"
    live = await _fetch_latest_live_equity()
    pm = await _fetch_polymarket_positions()
    guard = await _fetch_real_guard_status()
    release_forecast = await _fetch_risk_release_forecast()
    guard_icon = "🟢" if guard.get("ok") else "🛡"
    guard_label = "готов к новым входам" if guard.get("ok") else "пауза новых входов"
    guard_reason = html.escape(str(guard.get("reason") or ""))
    live_block = ""
    if live:
        progress = min(live["equity"] / goal * 100, 100) if goal > 0 else 0
        pos_pnl = live.get("positions_pnl")
        pos_pnl_text = ""
        if pos_pnl is not None:
            pos_pnl_text = f" · PnL поз. {'+' if pos_pnl >= 0 else '-'}${abs(pos_pnl):.2f}"
        live_block = (
            f"💼 Live equity: <b>${live['equity']:.2f}</b> ({progress:.0f}% цели)"
            f" · риск ${live['active_risk']:.2f}/{live['active_count']} поз.\n"
            f"🧾 Snapshot: {live['source']}, {live['age_min']:.0f} мин назад{pos_pnl_text}\n"
        )
    settlement_block = ""
    if pm.get("pending_settlement_value", 0) or pm.get("redeemable_value", 0):
        settlement_block = (
            f"⏳ Settlement pending: ${pm['pending_settlement_value']:.2f}/{pm['pending_settlement_count']} поз. · "
            f"redeemable ${pm['redeemable_value']:.2f}/{pm['redeemable_count']} поз.\n"
        )
    release_block = _format_risk_release_forecast(release_forecast)
    secondary_line = (
        f"🌍 Второй город: <b>{secondary_city.title()}</b>"
        f" ({'включён' if secondary_enabled else 'выключен'})"
        f" · до <b>{2 if secondary_second else 1}</b>"
        f" · ставка <b>${secondary_bet[0]:.1f}–${secondary_bet[1]:.1f}</b>\n"
        if secondary_city
        else "🌍 Второй город: <b>не выбран</b> (выключен)\n"
    )
    return (
        f"⚙️ <b>Настройки реального портфеля</b>\n\n"
        + (f"🧪 <b>Сбор статистики</b>\n{html.escape(experiment_note)}\n\n" if experiment_note else '')
        +
        f"{icon} Торговля: <b>{'включена' if enabled else 'отключена'}</b>\n"
        f"{guard_icon} Real guard: <b>{guard_label}</b>\n"
        f"<code>{guard_reason}</code>\n"
        f"{live_block}"
        f"{settlement_block}"
        f"{release_block}"
        f"💰 Бюджет: <b>${budget:.0f}</b>  · Свободно: ${s2['remaining_usd']:.2f}\n"
        f"📏 Ставки: <b>${bet_min:.0f}–${bet_max:.0f}</b> (edge-пропорционально)\n"
        f"🏙 {primary_city.title()}: <b>до {2 if primary_second else 1}</b>"
        f" · ставка <b>${primary_bet_min:.1f}–${primary_bet_max:.1f}</b>\n"
        f"{secondary_line}"
        f"🎯 Цель: <b>${goal:.0f}</b>\n"
        f"🛡 Макс. активный риск: <b>{risk_pct:.0f}% капитала</b>\n"
        f"📊 Закрыто DB: {wins}W / {losses}L · DB PnL: <b>{pnl_sign}${pnl:.2f}</b>\n"
        f"⚠️ Рост оцениваем по Live equity, DB PnL только справочно."
    )


@router.callback_query(F.data == "real:settings")
async def cb_real_settings(cb: CallbackQuery):
    await cb.answer()
    from services.real_trader import get_real_budget_status
    from data.bot_settings import (
        get_real_bet_range,
        get_real_budget_usd,
        get_real_enabled,
        get_real_goal_usd,
        get_real_max_active_risk_pct,
        get_real_city_bet_range,
        get_real_city_second_position_enabled,
        get_real_primary_second_position_enabled,
        get_real_secondary_city,
        get_real_secondary_city_enabled,
        get_real_strategy_city,
    )
    from bot.keyboards import real_settings_kb
    s2 = await get_real_budget_status()
    text = await _real_settings_text(s2)
    budget = get_real_budget_usd()
    bet_min, bet_max = get_real_bet_range()
    enabled = get_real_enabled()
    goal = get_real_goal_usd()
    risk_pct = get_real_max_active_risk_pct()
    primary_city = get_real_strategy_city()
    primary_second = get_real_primary_second_position_enabled()
    secondary_city = get_real_secondary_city()
    secondary_enabled = get_real_secondary_city_enabled()
    primary_bet = get_real_city_bet_range(primary_city)
    secondary_second = (
        get_real_city_second_position_enabled(secondary_city)
        if secondary_city else False
    )
    secondary_bet = (
        get_real_city_bet_range(secondary_city)
        if secondary_city else (None, None)
    )
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
            reply_markup=real_settings_kb(
                enabled, budget, bet_min, bet_max, goal,
                primary_city, primary_second, secondary_city, secondary_enabled,
                primary_bet[0], primary_bet[1], secondary_second,
                secondary_bet[0], secondary_bet[1], risk_pct,
            ))
    except Exception:
        await cb.message.answer(text, parse_mode="HTML",
            reply_markup=real_settings_kb(
                enabled, budget, bet_min, bet_max, goal,
                primary_city, primary_second, secondary_city, secondary_enabled,
                primary_bet[0], primary_bet[1], secondary_second,
                secondary_bet[0], secondary_bet[1], risk_pct,
            ))


@router.callback_query(F.data.startswith("real_cfg:"))
async def cb_real_cfg(cb: CallbackQuery):
    await cb.answer()
    parts = cb.data.split(":")
    param = parts[1]
    if param == "noop":
        return
    from data.bot_settings import (
        get_real_budget_usd, set_real_budget_usd,
        get_real_bet_range, set_real_bet_range,
        get_real_enabled, set_real_enabled,
        get_real_max_active_risk_pct, set_real_max_active_risk_pct,
        get_real_city_bet_range, set_real_city_bet_range,
        get_real_city_second_position_enabled,
        set_real_city_second_position_enabled,
        get_real_primary_second_position_enabled,
        set_real_primary_second_position_enabled,
        get_real_secondary_city,
        get_real_secondary_city_enabled,
        set_real_secondary_city,
        set_real_secondary_city_enabled,
    )
    from bot.keyboards import real_settings_kb

    if param == "toggle":
        set_real_enabled(not get_real_enabled())
    elif param == "primary_second":
        set_real_primary_second_position_enabled(
            not get_real_primary_second_position_enabled()
        )
    elif param == "city_profile":
        city = parts[2].replace("_", " ")
        from bot.keyboards import real_city_profile_kb
        city_min, city_max = get_real_city_bet_range(city)
        await cb.message.edit_text(
            f"⚙️ <b>{city.title()}: профиль торговли</b>\n\n"
            "Лимит относится только к этому городу. Вторая сделка "
            "должна быть другим рынком/event. Диапазон ставки также "
            "применяется только к этому городу.",
            parse_mode="HTML",
            reply_markup=real_city_profile_kb(
                city,
                get_real_city_second_position_enabled(city),
                city_min,
                city_max,
            ),
        )
        return
    elif param == "city_second":
        city = parts[2].replace("_", " ")
        set_real_city_second_position_enabled(
            city, not get_real_city_second_position_enabled(city)
        )
        from bot.keyboards import real_city_profile_kb
        city_min, city_max = get_real_city_bet_range(city)
        await cb.message.edit_reply_markup(reply_markup=real_city_profile_kb(
            city,
            get_real_city_second_position_enabled(city),
            city_min,
            city_max,
        ))
        return
    elif param in {"city_bet_min", "city_bet_max"}:
        city = parts[2].replace("_", " ")
        delta = float(parts[3])
        city_min, city_max = get_real_city_bet_range(city)
        if param == "city_bet_min":
            city_min = min(city_max, max(0.5, city_min + delta))
        else:
            city_max = max(city_min, city_max + delta)
        set_real_city_bet_range(city, city_min, city_max)
        from bot.keyboards import real_city_profile_kb
        city_min, city_max = get_real_city_bet_range(city)
        await cb.message.edit_reply_markup(reply_markup=real_city_profile_kb(
            city,
            get_real_city_second_position_enabled(city),
            city_min,
            city_max,
        ))
        return
    elif param == "city_menu":
        from data.bot_settings import (
            REAL_CONFIGURABLE_CITIES,
            get_real_strategy_city,
        )
        from bot.keyboards import real_city_settings_kb
        await cb.message.edit_text(
            "🌍 <b>Второй город</b>\n\n"
            "Выберите город, затем отдельно включите торговлю. "
            "Включение снимает ручную паузу города, но сохраняет "
            "его фильтры качества, auto-disable и общий лимит риска.",
            parse_mode="HTML",
            reply_markup=real_city_settings_kb(
                get_real_strategy_city(),
                get_real_secondary_city(),
                get_real_secondary_city_enabled(),
                REAL_CONFIGURABLE_CITIES,
            ),
        )
        return
    elif param == "city_select":
        set_real_secondary_city(parts[2].replace("_", " "))
        from data.bot_settings import REAL_CONFIGURABLE_CITIES, get_real_strategy_city
        from bot.keyboards import real_city_settings_kb
        await cb.message.edit_reply_markup(reply_markup=real_city_settings_kb(
            get_real_strategy_city(),
            get_real_secondary_city(),
            get_real_secondary_city_enabled(),
            REAL_CONFIGURABLE_CITIES,
        ))
        return
    elif param == "city_toggle":
        try:
            set_real_secondary_city_enabled(not get_real_secondary_city_enabled())
        except ValueError:
            await cb.message.answer("Сначала выберите второй город.")
        from data.bot_settings import REAL_CONFIGURABLE_CITIES, get_real_strategy_city
        from bot.keyboards import real_city_settings_kb
        await cb.message.edit_reply_markup(reply_markup=real_city_settings_kb(
            get_real_strategy_city(),
            get_real_secondary_city(),
            get_real_secondary_city_enabled(),
            REAL_CONFIGURABLE_CITIES,
        ))
        return
    else:
        delta = float(parts[2])
        budget = get_real_budget_usd()
        bet_min, bet_max = get_real_bet_range()
        def _r05(v): return round(round(v * 2) / 2, 1)  # round to nearest 0.5
        if param == "budget":
            set_real_budget_usd(max(1.0, round(budget + delta)))
        elif param == "bet_min":
            new_min = max(0.5, _r05(bet_min + delta))
            set_real_bet_range(float(min(new_min, _r05(bet_max) - 0.5)), bet_max)
        elif param == "bet_max":
            new_max = max(_r05(bet_min) + 0.5, _r05(bet_max + delta))
            set_real_bet_range(bet_min, float(new_max))
        elif param == "goal":
            from data.bot_settings import get_real_goal_usd, set_real_goal_usd
            set_real_goal_usd(get_real_goal_usd() + delta)
        elif param == "risk":
            set_real_max_active_risk_pct(get_real_max_active_risk_pct() + delta)

    from data.bot_settings import (
        get_real_bet_range,
        get_real_budget_usd,
        get_real_enabled,
        get_real_goal_usd,
        get_real_max_active_risk_pct,
        get_real_city_bet_range,
        get_real_city_second_position_enabled,
        get_real_primary_second_position_enabled,
        get_real_secondary_city,
        get_real_secondary_city_enabled,
        get_real_strategy_city,
    )
    from services.real_trader import get_real_budget_status
    s2 = await get_real_budget_status()
    text = await _real_settings_text(s2)
    budget = get_real_budget_usd()
    bet_min, bet_max = get_real_bet_range()
    enabled = get_real_enabled()
    goal = get_real_goal_usd()
    risk_pct = get_real_max_active_risk_pct()
    primary_city = get_real_strategy_city()
    primary_second = get_real_primary_second_position_enabled()
    secondary_city = get_real_secondary_city()
    secondary_enabled = get_real_secondary_city_enabled()
    primary_bet = get_real_city_bet_range(primary_city)
    secondary_second = (
        get_real_city_second_position_enabled(secondary_city)
        if secondary_city else False
    )
    secondary_bet = (
        get_real_city_bet_range(secondary_city)
        if secondary_city else (None, None)
    )
    try:
        await cb.message.edit_text(text, parse_mode="HTML",
            reply_markup=real_settings_kb(
                enabled, budget, bet_min, bet_max, goal,
                primary_city, primary_second, secondary_city, secondary_enabled,
                primary_bet[0], primary_bet[1], secondary_second,
                secondary_bet[0], secondary_bet[1], risk_pct,
            ))
    except Exception:
        pass

@router.callback_query(F.data == "real:history")
async def cb_real_history(cb: CallbackQuery):
    await cb.answer()
    await _show_real_history(cb.message, days=7)


@router.callback_query(F.data.startswith("real:history:"))
async def cb_real_history_period(cb: CallbackQuery):
    days = int(cb.data.split(":")[2])
    await cb.answer()
    await _show_real_history(cb.message, days=days)


async def _show_real_history(message, days: int):
    pool = await get_pool()
    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with pool.acquire() as conn:
        resolved = await conn.fetch(
            """SELECT r.side, r.size_usd, r.price, r.status, r.pnl_usd, r.created_at,
                      r.resolved_at, m.title, s.city, s.temp_range
               FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               LEFT JOIN signals s ON s.id = r.signal_id
               WHERE r.user_id = $1 AND r.status IN ('resolved_win','resolved_loss')
                 AND r.created_at >= $2
               ORDER BY COALESCE(r.resolved_at, r.created_at) DESC LIMIT 30""",
            REAL_USER_ID, since,
        )
        active = await conn.fetch(
            """SELECT r.side, r.size_usd, r.price, r.status, r.created_at,
                      m.title, m.last_price_yes, m.clob_token_ids, r.token_id, s.city, s.temp_range
               FROM real_orders r
               LEFT JOIN markets m ON r.market_id = m.market_id
               LEFT JOIN signals s ON s.id = r.signal_id
               WHERE r.user_id = $1 AND r.status IN ('filled','open')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)
               ORDER BY r.created_at DESC""",
            REAL_USER_ID,
        )
        counts = await conn.fetch(
            """SELECT status, COUNT(*) as cnt, COALESCE(SUM(size_usd),0) as usd
               FROM real_orders WHERE user_id=$1 AND created_at >= $2
               GROUP BY status""",
            REAL_USER_ID, since,
        )

    import json as _jj
    wins = [r for r in resolved if r["status"] == "resolved_win"]
    losses = [r for r in resolved if r["status"] == "resolved_loss"]
    total_win_pnl = sum(float(r["pnl_usd"] or 0) for r in wins)
    total_loss_pnl = sum(float(r["pnl_usd"] or 0) for r in losses)
    net_pnl = total_win_pnl + total_loss_pnl
    winrate = round(len(wins) / (len(wins) + len(losses)) * 100, 1) if (wins or losses) else 0.0
    cnt_map = {r["status"]: (int(r["cnt"]), float(r["usd"])) for r in counts}
    cancelled_cnt = cnt_map.get("cancelled", (0, 0))[0]
    failed_cnt = cnt_map.get("failed", (0, 0))[0]

    pnl_sign = "+" if net_pnl >= 0 else ""
    pnl_icon = "📈" if net_pnl >= 0 else "📉"
    lines = [
        f"📜 <b>Отчёт за {days}д</b>",
        "",
        f"🏆 Закрытые сделки: {len(wins)}✅ / {len(losses)}❌  |  Winrate: <b>{winrate:.1f}%</b>",
        f"{pnl_icon} DB PnL закрытых сделок: <b>{pnl_sign}${net_pnl:.2f}</b> <i>(не равно росту капитала)</i>",
        f"   Побед: +${total_win_pnl:.2f}  ·  Убытков: ${total_loss_pnl:.2f}",
    ]
    if cancelled_cnt or failed_cnt:
        lines.append(f"↩️ Не исполнено: {cancelled_cnt} отменено · {failed_cnt} ошибок")
    lines.append("")

    if active:
        lines.append(f"📂 <b>Активные позиции ({len(active)}):</b>")
        for r in active:
            entry = float(r["price"])
            last_yes = float(r["last_price_yes"] or entry)
            tids = r.get("clob_token_ids") or []
            if isinstance(tids, str):
                try: tids = _jj.loads(tids)
                except: tids = []
            is_no = len(tids) >= 2 and str(r.get("token_id") or "") == str(tids[1])
            cur = float(1.0 - last_yes) if is_no else float(last_yes)
            pnl_est = (cur - entry) / entry * float(r["size_usd"]) if entry > 0 else 0.0
            pnl_str = f"{'+' if pnl_est >= 0 else ''}${pnl_est:.2f}"
            city = str(r.get("city") or "")
            rng = str(r.get("temp_range") or "")
            label = f"{city} {rng}".strip() or fmt_market_title(r["title"] or "—")
            st_icon = "🔵" if r["status"] == "open" else "📌"
            lines.append(f"  {st_icon} {r['side']} ${float(r['size_usd']):.2f} @ {entry:.3f}  {pnl_str}  — {label}")
        lines.append("")

    if resolved:
        lines.append(f"📋 <b>Закрытые ({len(resolved)}):</b>")
        for r in resolved[:15]:
            pnl = float(r["pnl_usd"] or 0)
            pnl_str = f"{'+' if pnl >= 0 else ''}${pnl:.2f}"
            icon = "🟢" if r["status"] == "resolved_win" else "🔴"
            city = str(r.get("city") or "")
            rng = str(r.get("temp_range") or "")
            label = f"{city} {rng}".strip() or fmt_market_title(r["title"] or "—")
            lines.append(f"  {icon} {r['side']} ${float(r['size_usd']):.2f}  {pnl_str}  — {label}")

    try:
        await message.edit_text(
            safe_truncate("\n".join(lines), 4000),
            parse_mode="HTML",
            reply_markup=real_history_period_kb(days),
        )
    except Exception:
        await message.answer(
            safe_truncate("\n".join(lines), 4000),
            parse_mode="HTML",
            reply_markup=real_history_period_kb(days),
        )


@router.callback_query(F.data == "real:stats")
async def cb_real_stats(cb: CallbackQuery):
    await cb.answer()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT status, COUNT(*) AS cnt, COALESCE(SUM(size_usd),0) AS total_usd
               FROM real_orders WHERE user_id=$1
               GROUP BY status ORDER BY cnt DESC""",
            REAL_USER_ID,
        )
        total_orders = await conn.fetchval(
            "SELECT COUNT(*) FROM real_orders WHERE user_id=$1", REAL_USER_ID
        )
        week_orders = await conn.fetchval(
            "SELECT COUNT(*) FROM real_orders WHERE user_id=$1 AND created_at >= NOW()-INTERVAL '7 days'",
            REAL_USER_ID,
        )

    from services.real_trader import get_real_budget_status, sync_real_orders_from_clob
    await sync_real_orders_from_clob()
    s = await get_real_budget_status()
    pm = await _fetch_polymarket_positions()

    pct = (s["spent_usd"] / s["budget_usd"] * 100) if s["budget_usd"] > 0 else 0.0

    def _money(v): return f"<b>${v:.2f}</b>" if v is not None else "<i>—</i>"
    def _pnl(v):
        if v is None: return "<i>—</i>"
        sign = "+" if v >= 0 else ""
        icon = "📈" if v >= 0 else "📉"
        return f"{icon} <b>{sign}${v:.2f}</b>"

    age_str = f" <i>({pm['cache_age_min']:.1f} мин)</i>" if pm.get("cache_age_min") is not None else ""

    lines = [
        "<b>📈 Статистика реального портфеля</b>",
        "",
        f"💼 Портфель{age_str}: {_money(pm['portfolio'])}",
        f"💵 Cash (CLOB): {_money(pm['cash'])}",
        f"📊 Позиции (рын. цена): {_money(pm['positions_value'])}",
        f"📈 PnL позиций: {_pnl(pm['pnl'])}",
        "",
        f"💵 Лимит бота: <b>${s['budget_usd']:.2f}</b>  · Свободно: <b>${s['remaining_usd']:.2f}</b>",
        f"📋 Всего ордеров: <b>{total_orders}</b>  |  За 7д: <b>{week_orders}</b>",
        "",
        "<b>По статусам:</b>",
    ]
    for r in rows:
        lines.append(f"  {r['status']}: {r['cnt']} шт  (${float(r['total_usd']):.2f})")

    from bot.keyboards import back_to_real_kb
    try:
        await cb.message.edit_text(
            "\n".join(lines), parse_mode="HTML", reply_markup=back_to_real_kb()
        )
    except Exception:
        await cb.message.answer(
            "\n".join(lines), parse_mode="HTML", reply_markup=back_to_real_kb()
        )
