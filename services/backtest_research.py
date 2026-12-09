"""Read-only historical replay for weather trading strategy research.

This module intentionally does not write to the database or change live
calibration. It replays saved signals against resolved markets to estimate how
different strategy gates and sizing profiles would have behaved historically.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from db.database import get_pool


PERIOD_LABELS = {
    "7d": "7 дней",
    "30d": "30 дней",
    "ytd": "с 1 января",
    "all": "вся история",
}


@dataclass(frozen=True)
class StrategyVariant:
    key: str
    title: str
    description: str
    no_only: bool = False
    min_edge: float = 0.12
    entry_cap: float = 0.72
    quality_gates: bool = True
    sizing: str = "demo_bucket"


VARIANTS: tuple[StrategyVariant, ...] = (
    StrategyVariant(
        key="current",
        title="Current",
        description="Текущие BUY-фильтры: full ensemble, quality gates, edge >= 12%, entry <= 72c.",
    ),
    StrategyVariant(
        key="no_only",
        title="NO-only",
        description="Текущие фильтры, но только BUY_NO.",
        no_only=True,
    ),
    StrategyVariant(
        key="sweet_spot",
        title="NO sweet spot",
        description="NO-only, edge 16%+, entry <= 68c. Консервативная версия ядра.",
        no_only=True,
        min_edge=0.16,
        entry_cap=0.68,
        sizing="real_bucket",
    ),
    StrategyVariant(
        key="loose",
        title="Loose BUY",
        description="Все BUY-сигналы с edge >= 8% без execution-quality отсечек. Нужен как негативный baseline.",
        min_edge=0.08,
        entry_cap=0.80,
        quality_gates=False,
        sizing="flat5",
    ),
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt_money(value: float) -> str:
    return f"${value:,.2f}"


def _fmt_pct(value: float) -> str:
    return f"{value:+.1f}%"


def _fmt_dt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, str):
        return value[:16].replace("T", " ")
    try:
        return value.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(value)


def _period_bounds(period: str) -> tuple[datetime, datetime, str]:
    now = datetime.now(UTC)
    if period == "7d":
        return now - timedelta(days=7), now, PERIOD_LABELS["7d"]
    if period == "30d":
        return now - timedelta(days=30), now, PERIOD_LABELS["30d"]
    if period == "all":
        return datetime(2020, 1, 1, tzinfo=UTC), now, PERIOD_LABELS["all"]
    return datetime(date.today().year, 1, 1, tzinfo=UTC), now, PERIOD_LABELS["ytd"]


def _edge_bucket(edge_abs: float) -> str:
    if edge_abs < 0.12:
        return "<12%"
    if edge_abs < 0.16:
        return "12-16%"
    if edge_abs < 0.20:
        return "16-20%"
    if edge_abs < 0.25:
        return "20-25%"
    return "25%+"


def _price_bucket(entry: float) -> str:
    if entry < 0.25:
        return "<25c"
    if entry < 0.45:
        return "25-45c"
    if entry < 0.60:
        return "45-60c"
    if entry < 0.72:
        return "60-72c"
    return "72c+"


def _bucket_size(edge_abs: float, sizing: str) -> float:
    if sizing == "flat5":
        return 5.0

    if edge_abs < 0.12:
        mult = 0.60
    elif edge_abs < 0.16:
        mult = 0.80
    elif edge_abs < 0.25:
        mult = 1.00
    else:
        mult = 0.85

    if sizing == "real_bucket":
        bet_min, bet_max = 0.5, 2.5
    else:
        bet_min, bet_max = 3.0, 7.0
    return round(bet_min + (bet_max - bet_min) * mult, 2)


def _passes_quality(row: dict[str, Any], variant: StrategyVariant) -> tuple[bool, str]:
    advice = str(row.get("advice") or "")
    if advice not in ("BUY_YES", "BUY_NO"):
        return False, "not_buy"
    if variant.no_only and advice != "BUY_NO":
        return False, "not_no"

    p_market = _safe_float(row.get("p_market"), 0.5)
    side = "YES" if advice == "BUY_YES" else "NO"
    entry = p_market if side == "YES" else (1.0 - p_market)
    edge_abs = abs(_safe_float(row.get("edge")))

    if edge_abs < variant.min_edge:
        return False, "edge_low"
    if not 0.01 <= entry <= variant.entry_cap:
        return False, "entry_out_of_range"
    if p_market >= 0.92 or p_market <= 0.08:
        return False, "market_too_confident"

    if variant.quality_gates:
        if str(row.get("ensemble_mode") or "").strip() != "full":
            return False, "not_full_ensemble"
        execution = str(row.get("execution_quality") or "").strip()
        if execution == "last_trade_only":
            return False, "last_trade_only"
        if execution == "thin" and edge_abs < 0.17:
            return False, "thin_low_edge"
        if execution == "wide" and edge_abs < 0.12:
            return False, "wide_low_edge"

    return True, "ok"


def _trade_pnl(stake: float, entry: float, won: bool) -> float:
    if not won:
        return -stake
    if entry <= 0:
        return 0.0
    return stake * ((1.0 / entry) - 1.0)


def _calc_drawdown(pnls: list[float]) -> float:
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    return max_dd


def _summarize_group(trades: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for trade in trades:
        groups.setdefault(str(trade.get(key) or "n/a"), []).append(trade)
    rows = []
    for name, items in groups.items():
        pnl = sum(_safe_float(t.get("pnl")) for t in items)
        wins = sum(1 for t in items if _safe_float(t.get("pnl")) > 0)
        stake = sum(_safe_float(t.get("stake")) for t in items)
        rows.append(
            {
                "name": name,
                "trades": len(items),
                "wins": wins,
                "losses": len(items) - wins,
                "winrate": round(wins / len(items) * 100, 1) if items else 0.0,
                "stake": round(stake, 2),
                "pnl": round(pnl, 2),
                "roi": round(pnl / stake * 100, 1) if stake else 0.0,
            }
        )
    return sorted(rows, key=lambda r: (r["pnl"], r["trades"]), reverse=True)


async def _fetch_signal_rows(start: datetime, end: datetime) -> tuple[dict[str, int], list[dict[str, Any]]]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        coverage = await conn.fetchrow(
            """
            SELECT
                COUNT(*) AS total_signals,
                COUNT(*) FILTER (WHERE advice IN ('BUY_YES', 'BUY_NO')) AS buy_signals,
                COUNT(DISTINCT market_id) AS markets_seen,
                MIN(created_at) AS first_signal,
                MAX(created_at) AS last_signal
            FROM signals
            WHERE created_at >= $1 AND created_at < $2
            """,
            start,
            end,
        )
        rows = await conn.fetch(
            """
            SELECT
                s.id AS signal_id,
                s.market_id,
                s.created_at,
                s.advice,
                s.p_market,
                s.p_model,
                s.p_final,
                s.edge,
                s.position_usd,
                s.city,
                s.target_date,
                s.forecast_temp_c,
                s.base_forecast_c,
                s.uncertainty_c,
                s.model_spread_c,
                s.source_spread_c,
                s.market_spread,
                s.n_models,
                s.days_ahead,
                s.ensemble_mode,
                s.execution_quality,
                s.liquidity_at_signal,
                s.volume_24h_at_signal,
                m.title,
                m.slug,
                m.end_date,
                r.actual_outcome,
                r.actual_temp_c,
                r.resolved_at
            FROM signals s
            JOIN markets m ON m.market_id = s.market_id
            LEFT JOIN resolutions r ON r.market_id = s.market_id
            WHERE s.created_at >= $1
              AND s.created_at < $2
              AND s.advice IN ('BUY_YES', 'BUY_NO')
            ORDER BY s.created_at ASC, s.id ASC
            """,
            start,
            end,
        )

    cov = dict(coverage or {})
    return {
        "total_signals": int(cov.get("total_signals") or 0),
        "buy_signals": int(cov.get("buy_signals") or 0),
        "markets_seen": int(cov.get("markets_seen") or 0),
        "first_signal": cov.get("first_signal"),
        "last_signal": cov.get("last_signal"),
    }, [dict(r) for r in rows]


def _simulate_variant(rows: list[dict[str, Any]], variant: StrategyVariant) -> dict[str, Any]:
    taken_keys: set[str] = set()
    skip_reasons: dict[str, int] = {}
    trades: list[dict[str, Any]] = []
    unresolved = 0

    for row in rows:
        ok, reason = _passes_quality(row, variant)
        if not ok:
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
            continue

        event_key = str(row.get("slug") or row.get("market_id"))
        if event_key in taken_keys:
            skip_reasons["duplicate_event"] = skip_reasons.get("duplicate_event", 0) + 1
            continue
        taken_keys.add(event_key)

        actual = str(row.get("actual_outcome") or "").upper()
        if actual not in ("YES", "NO"):
            unresolved += 1
            continue

        advice = str(row.get("advice") or "")
        side = "YES" if advice == "BUY_YES" else "NO"
        p_market = _safe_float(row.get("p_market"), 0.5)
        entry = p_market if side == "YES" else (1.0 - p_market)
        edge_abs = abs(_safe_float(row.get("edge")))
        stake = _bucket_size(edge_abs, variant.sizing)
        won = actual == side
        pnl = round(_trade_pnl(stake, entry, won), 2)

        trades.append(
            {
                "signal_id": row.get("signal_id"),
                "market_id": row.get("market_id"),
                "created_at": row.get("created_at"),
                "resolved_at": row.get("resolved_at"),
                "title": row.get("title"),
                "slug": row.get("slug"),
                "city": row.get("city") or "n/a",
                "target_date": row.get("target_date"),
                "days_ahead": row.get("days_ahead"),
                "side": side,
                "actual_outcome": actual,
                "won": won,
                "entry": round(entry, 4),
                "stake": stake,
                "pnl": pnl,
                "roi": round(pnl / stake * 100, 1) if stake else 0.0,
                "edge_pct": round(edge_abs * 100, 2),
                "edge_bucket": _edge_bucket(edge_abs),
                "price_bucket": _price_bucket(entry),
                "p_market_pct": round(p_market * 100, 1),
                "p_final_pct": round(_safe_float(row.get("p_final"), p_market) * 100, 1),
                "forecast_temp_c": row.get("forecast_temp_c"),
                "actual_temp_c": row.get("actual_temp_c"),
                "n_models": row.get("n_models"),
                "ensemble_mode": row.get("ensemble_mode") or "n/a",
                "execution_quality": row.get("execution_quality") or "n/a",
            }
        )

    pnl = sum(_safe_float(t.get("pnl")) for t in trades)
    stake = sum(_safe_float(t.get("stake")) for t in trades)
    wins = sum(1 for t in trades if _safe_float(t.get("pnl")) > 0)
    losses = len(trades) - wins
    pnls = [_safe_float(t.get("pnl")) for t in trades]

    return {
        "variant": variant,
        "trades": trades,
        "trade_count": len(trades),
        "wins": wins,
        "losses": losses,
        "winrate": round(wins / len(trades) * 100, 1) if trades else 0.0,
        "stake": round(stake, 2),
        "pnl": round(pnl, 2),
        "roi": round(pnl / stake * 100, 1) if stake else 0.0,
        "avg_trade": round(pnl / len(trades), 2) if trades else 0.0,
        "max_drawdown": round(_calc_drawdown(pnls), 2),
        "unresolved": unresolved,
        "skip_reasons": dict(sorted(skip_reasons.items(), key=lambda kv: kv[1], reverse=True)),
        "by_city": _summarize_group(trades, "city"),
        "by_side": _summarize_group(trades, "side"),
        "by_edge_bucket": _summarize_group(trades, "edge_bucket"),
        "by_price_bucket": _summarize_group(trades, "price_bucket"),
    }


def _top(rows: list[dict[str, Any]], n: int = 8) -> list[dict[str, Any]]:
    return rows[:n]


def _bottom(rows: list[dict[str, Any]], n: int = 8) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (r["pnl"], -r["trades"]))[:n]


def _render_table(rows: list[dict[str, Any]], title: str) -> list[str]:
    lines = [title]
    if not rows:
        lines.append("  нет данных")
        return lines
    for row in rows:
        lines.append(
            f"  {row['name']}: {row['trades']} сделок, WR {row['winrate']:.1f}%, "
            f"PnL {_fmt_money(row['pnl'])}, ROI {_fmt_pct(row['roi'])}"
        )
    return lines


def _recommendations(results: list[dict[str, Any]]) -> list[str]:
    if not results:
        return ["Недостаточно resolved-сигналов для рекомендаций."]

    current = next((r for r in results if r["variant"].key == "current"), results[0])
    no_only = next((r for r in results if r["variant"].key == "no_only"), None)
    recs = []

    side_rows = {row["name"]: row for row in current["by_side"]}
    yes = side_rows.get("YES")
    no = side_rows.get("NO")
    if yes and yes["pnl"] < 0:
        recs.append("YES остается слабым режимом: держать минимальный размер или отдельный жесткий фильтр.")
    if no and no["pnl"] > 0:
        recs.append("NO-ядро подтверждается на истории: масштабировать в первую очередь его, не весь BUY-поток.")
    if no_only and no_only["pnl"] >= current["pnl"] and no_only["trade_count"] < current["trade_count"]:
        recs.append("NO-only дает сопоставимый/лучший PnL меньшим числом сделок: хороший кандидат на safe-mode.")

    edge_rows = {row["name"]: row for row in current["by_edge_bucket"]}
    if "25%+" in edge_rows and edge_rows["25%+"]["winrate"] < max((r["winrate"] for r in edge_rows.values()), default=0):
        recs.append("25%+ edge не обязательно самый надежный bucket: не увеличивать размер линейно до максимума.")

    bad_cities = [row for row in _bottom(current["by_city"], 5) if row["pnl"] < 0 and row["trades"] >= 3]
    if bad_cities:
        names = ", ".join(row["name"] for row in bad_cities[:4])
        recs.append(f"Города для observe-only/пониженного риска по истории: {names}.")

    if current["max_drawdown"] < -max(25.0, abs(current["pnl"]) * 0.35):
        recs.append("Просадка заметная относительно прибыли: нужен лимит дневной/городской экспозиции.")

    return recs or ["Явных красных флагов по выбранному периоду не найдено, но выборку нужно расширять."]


def _render_full_report(payload: dict[str, Any]) -> str:
    lines = [
        "BACKTEST / RESEARCH REPORT",
        f"Период: {payload['period_label']}",
        f"Диапазон сигналов: {_fmt_dt(payload['coverage'].get('first_signal'))} -> {_fmt_dt(payload['coverage'].get('last_signal'))}",
        f"Сформировано: {_fmt_dt(payload['generated_at'])}",
        "",
        "Важно: replay использует только сохраненные сигналы и резолюции. Это не полный market-universe backtest, если в ранней истории не сохранялись HOLD/forecast snapshots.",
        "",
        "COVERAGE",
        f"  signals total: {payload['coverage']['total_signals']}",
        f"  BUY signals: {payload['coverage']['buy_signals']}",
        f"  markets seen: {payload['coverage']['markets_seen']}",
        "",
        "STRATEGY COMPARISON",
    ]
    for result in payload["results"]:
        variant = result["variant"]
        lines.append(
            f"  {variant.title}: {result['trade_count']} сделок, WR {result['winrate']:.1f}%, "
            f"PnL {_fmt_money(result['pnl'])}, ROI {_fmt_pct(result['roi'])}, "
            f"avg/trade {_fmt_money(result['avg_trade'])}, maxDD {_fmt_money(result['max_drawdown'])}, "
            f"unresolved {result['unresolved']}"
        )
        lines.append(f"    {variant.description}")
    lines.append("")

    primary = payload["primary"]
    lines.extend(_render_table(primary["by_side"], "CURRENT BY SIDE"))
    lines.append("")
    lines.extend(_render_table(primary["by_edge_bucket"], "CURRENT BY EDGE BUCKET"))
    lines.append("")
    lines.extend(_render_table(primary["by_price_bucket"], "CURRENT BY PRICE BUCKET"))
    lines.append("")
    lines.extend(_render_table(_top(primary["by_city"], 12), "BEST CITIES"))
    lines.append("")
    lines.extend(_render_table(_bottom(primary["by_city"], 12), "WORST CITIES"))
    lines.append("")
    lines.append("TOP SKIP REASONS")
    for reason, count in list(primary["skip_reasons"].items())[:12]:
        lines.append(f"  {reason}: {count}")
    lines.append("")
    lines.append("RECOMMENDATIONS")
    for rec in payload["recommendations"]:
        lines.append(f"  - {rec}")
    return "\n".join(lines)


def _render_brief(payload: dict[str, Any]) -> str:
    primary = payload["primary"]
    best = max(payload["results"], key=lambda r: (r["pnl"], r["roi"]))
    lines = [
        "🧪 <b>Backtest / обучение стратегии</b>",
        f"Период: <b>{payload['period_label']}</b>",
        "",
        f"Сигналов: <b>{payload['coverage']['total_signals']}</b> | BUY: <b>{payload['coverage']['buy_signals']}</b>",
        f"Current: <b>{primary['trade_count']}</b> сделок, WR <b>{primary['winrate']:.1f}%</b>, "
        f"PnL <b>{_fmt_money(primary['pnl'])}</b>, ROI <b>{_fmt_pct(primary['roi'])}</b>, "
        f"maxDD <b>{_fmt_money(primary['max_drawdown'])}</b>",
        f"Лучший вариант: <b>{best['variant'].title}</b> — PnL <b>{_fmt_money(best['pnl'])}</b>, WR <b>{best['winrate']:.1f}%</b>",
        "",
        "<b>Выводы:</b>",
    ]
    for rec in payload["recommendations"][:5]:
        lines.append(f"• {rec}")
    lines.append("")
    lines.append("<i>Модуль read-only: калибровки и торговые настройки не применяются.</i>")
    return "\n".join(lines)


def _render_csv(trades: list[dict[str, Any]]) -> str:
    output = io.StringIO()
    fieldnames = [
        "signal_id",
        "market_id",
        "created_at",
        "resolved_at",
        "city",
        "target_date",
        "side",
        "actual_outcome",
        "won",
        "entry",
        "stake",
        "pnl",
        "roi",
        "edge_pct",
        "edge_bucket",
        "price_bucket",
        "p_market_pct",
        "p_final_pct",
        "days_ahead",
        "n_models",
        "ensemble_mode",
        "execution_quality",
        "title",
        "slug",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for trade in trades:
        row = dict(trade)
        row["created_at"] = _fmt_dt(row.get("created_at"))
        row["resolved_at"] = _fmt_dt(row.get("resolved_at"))
        writer.writerow(row)
    return output.getvalue()


async def build_backtest_report(period: str = "ytd") -> tuple[str, str, str]:
    """Build brief HTML, full text report and CSV for current-strategy trades."""
    start, end, label = _period_bounds(period)
    coverage, rows = await _fetch_signal_rows(start, end)
    results = [_simulate_variant(rows, variant) for variant in VARIANTS]
    primary = next((r for r in results if r["variant"].key == "current"), results[0])
    payload = {
        "period": period,
        "period_label": label,
        "generated_at": datetime.now(UTC),
        "coverage": coverage,
        "results": results,
        "primary": primary,
        "recommendations": _recommendations(results),
    }
    return _render_brief(payload), _render_full_report(payload), _render_csv(primary["trades"])
