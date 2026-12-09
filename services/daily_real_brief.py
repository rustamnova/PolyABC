"""Deterministic previous-day real-trading brief for Telegram."""

from __future__ import annotations

import html
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

from data.bot_settings import (
    get_real_allowed_cities,
    get_real_max_active_risk_pct,
)


MOSCOW_TZ = timezone(timedelta(hours=3), name="Europe/Moscow")
REAL_USER_ID = 1
ACTIVE_STATUSES = ("open", "filled", "resolved_win", "resolved_loss", "stop_loss")
RESOLVED_STATUSES = ("resolved_win", "resolved_loss", "stop_loss")


def previous_moscow_day(now: datetime | None = None) -> date:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(MOSCOW_TZ).date() - timedelta(days=1)


def utc_bounds_for_moscow_day(target_day: date) -> tuple[datetime, datetime]:
    start_local = datetime.combine(target_day, time.min, tzinfo=MOSCOW_TZ)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


async def _snapshot_at_or_before(conn, ts: datetime):
    return await conn.fetchrow(
        """
        SELECT ts, cash_usd, positions_value_usd, equity_usd,
               positions_pnl_usd, active_db_risk_usd, active_db_count
        FROM real_equity_snapshots
        WHERE ts < $1
        ORDER BY ts DESC
        LIMIT 1
        """,
        ts,
    )


async def collect_daily_real_brief(target_day: date) -> dict:
    from db.database import get_pool

    start_utc, end_utc = utc_bounds_for_moscow_day(target_day)
    allowed_cities = get_real_allowed_cities()
    risk_pct = get_real_max_active_risk_pct()
    pool = await get_pool()

    async with pool.acquire() as conn:
        entries = await conn.fetch(
            """
            SELECT
                ro.id, ro.side, ro.size_usd, ro.price, ro.status, ro.created_at,
                m.title, m.slug, m.end_date,
                s.city, s.temp_range, s.p_model, s.p_final, s.p_market, s.edge,
                s.n_models, s.days_ahead, s.execution_quality, s.ensemble_mode
            FROM real_orders ro
            JOIN markets m ON m.market_id = ro.market_id
            LEFT JOIN LATERAL (
                SELECT *
                FROM signals
                WHERE market_id = ro.market_id AND created_at <= ro.created_at
                ORDER BY created_at DESC
                LIMIT 1
            ) s ON TRUE
            WHERE ro.user_id = $1
              AND ro.created_at >= $2 AND ro.created_at < $3
              AND ro.status = ANY($4::text[])
            ORDER BY ro.created_at
            """,
            REAL_USER_ID,
            start_utc,
            end_utc,
            list(ACTIVE_STATUSES),
        )
        closed = await conn.fetch(
            """
            SELECT
                ro.id, ro.side, ro.size_usd, ro.price, ro.status, ro.pnl_usd,
                ro.outcome, ro.created_at, ro.resolved_at,
                m.title, m.slug, m.end_date,
                s.city, s.temp_range, s.p_model, s.p_final, s.p_market, s.edge,
                s.n_models, s.days_ahead, s.execution_quality, s.ensemble_mode
            FROM real_orders ro
            JOIN markets m ON m.market_id = ro.market_id
            LEFT JOIN LATERAL (
                SELECT *
                FROM signals
                WHERE market_id = ro.market_id AND created_at <= ro.created_at
                ORDER BY created_at DESC
                LIMIT 1
            ) s ON TRUE
            WHERE ro.user_id = $1
              AND ro.status = ANY($4::text[])
              AND COALESCE(ro.resolved_at, ro.updated_at, ro.created_at) >= $2
              AND COALESCE(ro.resolved_at, ro.updated_at, ro.created_at) < $3
            ORDER BY COALESCE(ro.resolved_at, ro.updated_at, ro.created_at)
            """,
            REAL_USER_ID,
            start_utc,
            end_utc,
            list(RESOLVED_STATUSES),
        )
        start_snapshot = await _snapshot_at_or_before(conn, start_utc)
        end_snapshot = await _snapshot_at_or_before(conn, end_utc)
        risk_row = await conn.fetchrow(
            """
            SELECT
                COALESCE(MAX(active_db_risk_usd), 0) AS peak_risk,
                COALESCE(MAX(active_db_count), 0) AS peak_count
            FROM real_equity_snapshots
            WHERE ts >= $1 AND ts < $2
            """,
            start_utc,
            end_utc,
        )
        signal_count = await conn.fetchval(
            """
            SELECT COUNT(DISTINCT market_id)
            FROM signals
            WHERE created_at >= $1 AND created_at < $2
              AND advice IN ('BUY_YES', 'BUY_NO')
              AND LOWER(TRIM(city)) = ANY($3::text[])
            """,
            start_utc,
            end_utc,
            allowed_cities,
        )

    def row_dict(row) -> dict:
        return dict(row) if row else {}

    start = row_dict(start_snapshot)
    end = row_dict(end_snapshot)
    start_equity = float(start.get("equity_usd") or 0)
    end_equity = float(end.get("equity_usd") or 0)
    equity_change = end_equity - start_equity
    equity_change_pct = (
        equity_change / start_equity * 100 if start_equity > 0 else 0.0
    )
    end_risk = float(end.get("active_db_risk_usd") or 0)
    allowed_risk = end_equity * risk_pct / 100 if end_equity > 0 else 0.0

    entry_rows = [row_dict(row) for row in entries]
    closed_rows = [row_dict(row) for row in closed]
    wins = sum(row.get("status") == "resolved_win" for row in closed_rows)
    losses = len(closed_rows) - wins
    realized_pnl = sum(float(row.get("pnl_usd") or 0) for row in closed_rows)

    cities: dict[str, dict] = defaultdict(
        lambda: {"entries": 0, "closed": 0, "wins": 0, "pnl": 0.0}
    )
    for row in entry_rows:
        city = str(row.get("city") or "неизвестно").strip().lower()
        cities[city]["entries"] += 1
    for row in closed_rows:
        city = str(row.get("city") or "неизвестно").strip().lower()
        cities[city]["closed"] += 1
        cities[city]["wins"] += row.get("status") == "resolved_win"
        cities[city]["pnl"] += float(row.get("pnl_usd") or 0)

    return {
        "date": target_day,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "entries": entry_rows,
        "closed": closed_rows,
        "wins": wins,
        "losses": losses,
        "realized_pnl": realized_pnl,
        "start_equity": start_equity,
        "end_equity": end_equity,
        "equity_change": equity_change,
        "equity_change_pct": equity_change_pct,
        "end_cash": float(end.get("cash_usd") or 0),
        "end_positions_value": float(end.get("positions_value_usd") or 0),
        "end_positions_pnl": float(end.get("positions_pnl_usd") or 0),
        "end_risk": end_risk,
        "end_risk_count": int(end.get("active_db_count") or 0),
        "peak_risk": float((risk_row or {}).get("peak_risk") or 0),
        "peak_risk_count": int((risk_row or {}).get("peak_count") or 0),
        "risk_pct": risk_pct,
        "allowed_risk": allowed_risk,
        "risk_utilization_pct": end_risk / allowed_risk * 100 if allowed_risk else 0,
        "signal_count": int(signal_count or 0),
        "allowed_cities": allowed_cities,
        "cities": dict(cities),
        "has_start_snapshot": bool(start),
        "has_end_snapshot": bool(end),
    }


def _signed_money(value: float) -> str:
    return f"{'+' if value >= 0 else '−'}${abs(value):.2f}"


def _signed_pct(value: float) -> str:
    return f"{'+' if value >= 0 else '−'}{abs(value):.1f}%"


def _entry_reason(row: dict) -> str:
    side = str(row.get("side") or "")
    model = row.get("p_final")
    if model is None:
        model = row.get("p_model")
    market = row.get("p_market")
    edge = row.get("edge")
    quality = str(row.get("execution_quality") or "").lower()
    parts = []
    if model is not None and market is not None:
        if side.endswith("NO"):
            parts.append(
                f"YES: модель {float(model):.0%} против рынка {float(market):.0%}"
            )
        else:
            parts.append(
                f"YES: модель {float(model):.0%} против рынка {float(market):.0%}"
            )
    if edge is not None:
        parts.append(f"edge {abs(float(edge)):.1%}")
    if row.get("n_models"):
        parts.append(f"{int(row['n_models'])} моделей")
    if quality:
        parts.append(f"качество {quality}")
    return ", ".join(parts) or "сигнал прошёл фильтры стратегии и risk guard"


def _trade_label(row: dict) -> str:
    city = html.escape(str(row.get("city") or "—").title())
    temp_range = html.escape(str(row.get("temp_range") or "").strip())
    side = "NO" if str(row.get("side") or "").endswith("NO") else "YES"
    market = f" · {temp_range}" if temp_range else ""
    return f"{city} {side}{market}"


def render_daily_real_brief(data: dict) -> str:
    target_day: date = data["date"]
    date_label = target_day.strftime("%d.%m.%Y")
    start_equity = data["start_equity"]
    end_equity = data["end_equity"]
    closed_count = len(data["closed"])
    wr = data["wins"] / closed_count * 100 if closed_count else 0.0

    lines = [
        f"☀️ <b>Утренний бриф — {date_label}</b>",
        "<i>Итоги предыдущего календарного дня, МСК</i>",
        "",
        "💼 <b>Портфель</b>",
    ]
    if data["has_start_snapshot"] and data["has_end_snapshot"]:
        lines.append(
            f"${start_equity:.2f} → <b>${end_equity:.2f}</b>: "
            f"<b>{_signed_money(data['equity_change'])} "
            f"({_signed_pct(data['equity_change_pct'])})</b>"
        )
    else:
        lines.append(f"На конец дня: <b>${end_equity:.2f}</b> · нет полной пары snapshots")
    lines.append(
        f"Cash ${data['end_cash']:.2f} · позиции ${data['end_positions_value']:.2f} "
        f"· PnL поз. {_signed_money(data['end_positions_pnl'])}"
    )
    lines.append(
        f"🛡 Риск на конец: <b>${data['end_risk']:.2f}</b> / "
        f"${data['allowed_risk']:.2f} ({data['risk_pct']:.0f}% капитала) "
        f"· занято {data['risk_utilization_pct']:.0f}% лимита "
        f"· пик дня ${data['peak_risk']:.2f}"
    )

    lines += ["", f"📥 <b>Входы: {len(data['entries'])}</b>"]
    if data["entries"]:
        for row in data["entries"][:4]:
            lines.append(
                f"• {_trade_label(row)} · ${float(row.get('size_usd') or 0):.2f} "
                f"по {float(row.get('price') or 0):.0%}"
            )
            lines.append(f"  Причина: {html.escape(_entry_reason(row))}")
        if len(data["entries"]) > 4:
            lines.append(f"• …ещё {len(data['entries']) - 4}")
    else:
        lines.append(
            f"Фактических входов не было; BUY-рынков по активным городам: "
            f"{data['signal_count']}."
        )

    lines += [
        "",
        f"📤 <b>Закрыто: {closed_count}</b> "
        f"({data['wins']}✅/{data['losses']}❌"
        f"{f' · WR {wr:.0f}%' if closed_count else ''}) "
        f"· реализовано <b>{_signed_money(data['realized_pnl'])}</b>",
    ]
    for row in data["closed"][:4]:
        status = str(row.get("status") or "")
        result = "✅ WIN" if status == "resolved_win" else "❌ LOSS"
        if status == "stop_loss":
            exit_reason = "защитный stop-loss"
        elif status == "resolved_win":
            exit_reason = "рынок рассчитан в пользу позиции"
        else:
            exit_reason = "рынок рассчитан против позиции"
        lines.append(
            f"• {_trade_label(row)} · {result} "
            f"{_signed_money(float(row.get('pnl_usd') or 0))}"
        )
        lines.append(f"  Выход: {exit_reason}.")
    if not data["closed"]:
        lines.append("Расчётов сделок за день не было.")

    if data["cities"]:
        city_parts = []
        for city, stats in sorted(data["cities"].items()):
            city_parts.append(
                f"{city.title()}: {stats['entries']} вх., "
                f"{stats['closed']} закр., {_signed_money(stats['pnl'])}"
            )
        lines += ["", f"🏙 <b>Города:</b> {'; '.join(city_parts)}"]

    if data["equity_change_pct"] > 0.5:
        conclusion = "день завершён ростом капитала"
    elif data["equity_change_pct"] < -0.5:
        conclusion = "день завершён снижением капитала — контролируем риск и новые входы"
    else:
        conclusion = "капитал за день практически не изменился"
    if closed_count:
        conclusion += f"; закрытые сделки дали {_signed_money(data['realized_pnl'])}"
    lines += [
        "",
        f"🔎 <b>Итог:</b> {conclusion}.",
        "<i>Изменение equity включает рыночную переоценку открытых позиций; "
        "реализованный результат указан отдельно.</i>",
    ]
    return "\n".join(lines)[:3900]


def render_daily_real_markdown(data: dict) -> str:
    text = render_daily_real_brief(data)
    replacements = {
        "<b>": "**",
        "</b>": "**",
        "<i>": "_",
        "</i>": "_",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    return html.unescape(text)
