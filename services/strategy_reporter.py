"""Периодические отчеты по торговле и калибровке стратегии."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Optional

import aiohttp
from loguru import logger

from config import (
    DEEPSEEK_API_KEY,
    DEEPSEEK_MODEL,
    DEMO_USER_ID,
    OPENAI_API_KEY,
    OPENAI_MODEL,
    PAPER_BANKROLL,
    XAI_API_KEY,
    XAI_MODEL,
)
from db.database import get_pool
from services.ai_calibrator import save_ai_calibration_log
from services.calibration_tracker import get_calibration_report
from services.demo_trader import get_demo_stats
from services.resolution_tracker import get_analytics

TIMEOUT = aiohttp.ClientTimeout(total=90)
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
XAI_URL = "https://api.x.ai/v1/chat/completions"


def _fmt_money(value: float) -> str:
    return f"${value:,.2f}"


def _fmt_pct(value: float) -> str:
    return f"{value:+.2f}%"


def _fmt_prob(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.1f}%"


def _fmt_dt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, str):
        return value[:16].replace("T", " ")
    try:
        return value.strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(value)


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _market_url(slug: Optional[str]) -> str:
    slug = (slug or "").strip()
    return f"https://polymarket.com/event/{slug}" if slug else "n/a"


def _normalize_text_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _trade_unrealized_pnl(trade: dict) -> float:
    entry = _safe_float(trade.get("entry_price"))
    size = _safe_float(trade.get("size_usd"))
    if entry <= 0 or size <= 0:
        return 0.0

    if trade.get("side") == "YES":
        cur = trade.get("last_price_yes")
        cur = entry if cur is None else float(cur)
        return round((cur - entry) / entry * size, 2)

    cur_no = trade.get("last_price_no")
    if cur_no is not None:
        return round((entry - float(cur_no)) / entry * size, 2)

    cur_yes = trade.get("last_price_yes")
    if cur_yes is not None:
        cur_no = max(0.0, min(1.0, 1.0 - float(cur_yes)))
        return round((entry - cur_no) / entry * size, 2)

    return 0.0


async def _call_chat(messages: list[dict], model: str, api_url: str, api_key: str) -> Optional[str]:
    if not api_key:
        return None

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": 1400,
    }
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
            async with session.post(api_url, headers=headers, json=payload) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    logger.warning(f"Strategy LLM {resp.status}: {text[:200]}")
                    return None
                data = await resp.json()
                return data["choices"][0]["message"]["content"]
    except Exception as exc:
        logger.error(f"Strategy report LLM error: {exc}")
        return None


async def _call_best_llm(system_prompt: str, user_payload: dict) -> tuple[Optional[str], Optional[str]]:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, default=str)},
    ]
    providers = [
        (DEEPSEEK_API_KEY, DEEPSEEK_MODEL, DEEPSEEK_URL),
        (OPENAI_API_KEY, OPENAI_MODEL, OPENAI_URL),
        (XAI_API_KEY, XAI_MODEL, XAI_URL),
    ]
    for api_key, model, url in providers:
        if not api_key:
            continue
        response = await _call_chat(messages, model, url, api_key)
        if response:
            return model, response
    return None, None


async def _recent_signal_snapshot(hours: int = 6) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE advice IN ('BUY_YES', 'BUY_NO')) AS buy_total,
                AVG(ABS(edge)) FILTER (WHERE advice IN ('BUY_YES', 'BUY_NO')) AS avg_abs_edge,
                MAX(ABS(edge)) FILTER (WHERE advice IN ('BUY_YES', 'BUY_NO')) AS max_abs_edge
            FROM signals
            WHERE created_at > NOW() - make_interval(hours => $1)
            """,
            hours,
        )
        top_rows = await conn.fetch(
            """
            SELECT title, slug, advice, edge, p_market, p_final, ensemble_mode, execution_quality, created_at
            FROM (
                SELECT
                    m.title,
                    m.slug,
                    s.advice,
                    s.edge,
                    s.p_market,
                    s.p_final,
                    s.ensemble_mode,
                    s.execution_quality,
                    s.created_at,
                    ROW_NUMBER() OVER (PARTITION BY s.market_id ORDER BY s.created_at DESC) AS rn
                FROM signals s
                JOIN markets m ON m.market_id = s.market_id
                WHERE s.created_at > NOW() - make_interval(hours => $1)
                  AND s.advice IN ('BUY_YES', 'BUY_NO')
            ) q
            WHERE rn = 1
            ORDER BY ABS(edge) DESC
            LIMIT 5
            """,
            hours,
        )

    row = dict(row) if row else {}
    return {
        "hours": hours,
        "signals_total": int(row.get("total") or 0),
        "buy_total": int(row.get("buy_total") or 0),
        "avg_abs_edge_pct": round(float(row.get("avg_abs_edge") or 0) * 100, 2),
        "max_abs_edge_pct": round(float(row.get("max_abs_edge") or 0) * 100, 2),
        "top_signals": [
            {
                "title": str(item["title"]),
                "slug": item["slug"],
                "advice": item["advice"],
                "edge_pct": round(float(item["edge"] or 0) * 100, 2),
                "market_pct": round(float(item["p_market"] or 0) * 100, 2),
                "final_pct": round(float(item["p_final"] or item["p_market"] or 0) * 100, 2),
                "ensemble_mode": item.get("ensemble_mode") or "unknown",
                "execution_quality": item.get("execution_quality") or "unknown",
                "created_at": _fmt_dt(item["created_at"]),
            }
            for item in top_rows
        ],
    }


async def _fetch_trade_report_payload(hours: int = 2) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        trades = await conn.fetch(
            """
            SELECT
                t.id,
                t.market_id,
                t.side,
                t.size_usd,
                t.entry_price,
                t.exit_price,
                t.pnl,
                t.status,
                t.opened_at,
                t.closed_at,
                t.signal_id,
                t.edge_at_open,
                t.ensemble_mode AS trade_ensemble_mode,
                t.consensus_quality,
                m.title,
                m.slug,
                m.end_date,
                m.market_type,
                m.last_price_yes,
                m.last_price_no,
                s.p_market,
                s.p_model,
                s.p_final,
                s.p_llm,
                s.edge,
                s.forecast_temp_c,
                s.temp_range,
                s.city,
                s.target_date,
                s.sources,
                s.n_models,
                s.execution_quality,
                s.ensemble_mode AS signal_ensemble_mode,
                r.actual_temp_c,
                r.actual_outcome,
                r.source AS resolution_source,
                r.resolved_at
            FROM paper_trades t
            JOIN markets m ON m.market_id = t.market_id
            LEFT JOIN signals s ON s.id = t.signal_id
            LEFT JOIN resolutions r ON r.market_id = t.market_id
            WHERE t.user_id = $1
              AND t.status IN ('open', 'closed')
              AND (
                t.status = 'open'
                OR t.opened_at > NOW() - make_interval(hours => $2)
                OR t.closed_at > NOW() - make_interval(hours => $2)
              )
            ORDER BY COALESCE(t.closed_at, t.opened_at) DESC
            """,
            DEMO_USER_ID,
            hours,
        )

    all_trades = [dict(row) for row in trades]
    now_utc = datetime.now(UTC)
    opened_recent = []
    closed_recent = []
    open_now = []
    for trade in all_trades:
        if trade["status"] == "open":
            open_now.append(trade)
        if trade.get("opened_at") and (now_utc - trade["opened_at"].astimezone(UTC)).total_seconds() <= hours * 3600:
            opened_recent.append(trade)
        if trade.get("closed_at") and (now_utc - trade["closed_at"].astimezone(UTC)).total_seconds() <= hours * 3600:
            closed_recent.append(trade)

    opened_stake = sum(_safe_float(t.get("size_usd")) for t in opened_recent)
    closed_realized = sum(_safe_float(t.get("pnl")) for t in closed_recent)
    open_unrealized = sum(_trade_unrealized_pnl(t) for t in open_now)

    return {
        "hours": hours,
        "generated_at": _fmt_dt(datetime.now(UTC)),
        "opened_recent": opened_recent,
        "closed_recent": closed_recent,
        "open_now": open_now,
        "opened_stake": round(opened_stake, 2),
        "closed_realized": round(closed_realized, 2),
        "open_unrealized": round(open_unrealized, 2),
    }


def _render_trade_block(trade: dict, include_live_pnl: bool = False) -> list[str]:
    pnl = _safe_float(trade.get("pnl"))
    size = _safe_float(trade.get("size_usd"))
    roi = (pnl / size * 100.0) if size else 0.0
    if include_live_pnl:
        pnl = _trade_unrealized_pnl(trade)
        roi = (pnl / size * 100.0) if size else 0.0

    signal_edge = _safe_float(trade.get("edge")) * 100.0
    model_edge = _safe_float(trade.get("edge_at_open")) * 100.0
    ensemble_mode = trade.get("signal_ensemble_mode") or trade.get("trade_ensemble_mode") or "unknown"
    execution_quality = trade.get("execution_quality") or "unknown"

    lines = [
        f"Рынок: {trade.get('title')}",
        f"Ссылка: {_market_url(trade.get('slug'))}",
        (
            f"Сделка: {trade.get('side')} | объем {_fmt_money(size)} | "
            f"вход {(_safe_float(trade.get('entry_price'))):.3f} | открыта {_fmt_dt(trade.get('opened_at'))}"
        ),
    ]
    if trade.get("status") == "closed":
        lines.append(
            f"Выход: {(_safe_float(trade.get('exit_price'))):.3f} | закрыта {_fmt_dt(trade.get('closed_at'))}"
        )
        lines.append(
            f"Результат рынка: {trade.get('actual_outcome') or 'n/a'} | "
            f"факт. температура: {trade.get('actual_temp_c') if trade.get('actual_temp_c') is not None else 'n/a'}°C | "
            f"источник: {trade.get('resolution_source') or 'n/a'}"
        )
    else:
        lines.append(
            f"Текущее состояние: открыта | нереализованный PnL {_fmt_money(pnl)} ({roi:+.1f}%)"
        )

    lines.append(
        "Сигнал: "
        f"рынок {_fmt_prob(trade.get('p_market'))} | "
        f"модель {_fmt_prob(trade.get('p_model'))} | "
        f"final {_fmt_prob(trade.get('p_final'))}"
        + (f" | LLM {_fmt_prob(trade.get('p_llm'))}" if trade.get("p_llm") is not None else "")
    )
    lines.append(
        f"Контекст: edge сигнала {signal_edge:+.1f}% | edge при входе {model_edge:+.1f}% | "
        f"прогноз {trade.get('forecast_temp_c') if trade.get('forecast_temp_c') is not None else 'n/a'}°C | "
        f"диапазон {trade.get('temp_range') or 'n/a'}"
    )
    lines.append(
        f"Режим: {ensemble_mode}/{execution_quality} | моделей {trade.get('n_models') or 'n/a'} | "
        f"город {trade.get('city') or 'n/a'} | дата {trade.get('target_date') or 'n/a'}"
    )
    lines.append(f"Доходность: {_fmt_money(pnl)} ({roi:+.1f}%)")
    return lines


async def build_trading_report_text(hours: int = 2) -> str:
    trade_payload = await _fetch_trade_report_payload(hours=hours)
    demo = await get_demo_stats(days=7)

    lines = [
        "ОТЧЕТ ПО ТОРГОВЛЕ",
        f"Сформирован: {trade_payload['generated_at']}",
        f"Окно отчета: последние {hours} часа",
        "",
        "Сводка",
        f"- Баланс демо-кошелька: {_fmt_money(_safe_float(demo.get('equity')))}",
        f"- Реализованный PnL за окно: {_fmt_money(trade_payload['closed_realized'])}",
        f"- Нереализованный PnL по открытым: {_fmt_money(trade_payload['open_unrealized'])}",
        f"- Новых входов: {len(trade_payload['opened_recent'])} на {_fmt_money(trade_payload['opened_stake'])}",
        f"- Закрытых сделок: {len(trade_payload['closed_recent'])}",
        f"- Открытых позиций сейчас: {len(trade_payload['open_now'])}",
        "",
        "Новые входы",
    ]

    if trade_payload["opened_recent"]:
        for idx, trade in enumerate(trade_payload["opened_recent"], start=1):
            lines.append(f"{idx}.")
            lines.extend(_render_trade_block(trade))
            lines.append("")
    else:
        lines.append("За окно новых входов не было.")
        lines.append("")

    lines.append("Закрытые сделки")
    if trade_payload["closed_recent"]:
        for idx, trade in enumerate(trade_payload["closed_recent"], start=1):
            lines.append(f"{idx}.")
            lines.extend(_render_trade_block(trade))
            lines.append("")
    else:
        lines.append("За окно закрытых сделок не было.")
        lines.append("")

    lines.append("Открытые позиции")
    if trade_payload["open_now"]:
        for idx, trade in enumerate(trade_payload["open_now"], start=1):
            lines.append(f"{idx}.")
            lines.extend(_render_trade_block(trade, include_live_pnl=True))
            lines.append("")
    else:
        lines.append("Открытых позиций нет.")

    return "\n".join(lines).strip()


def _render_regime_section(analytics: dict) -> list[str]:
    lines: list[str] = []

    signal_regimes = analytics.get("signal_regimes") or []
    if signal_regimes:
        lines.append("Режимы сигналов (7д)")
        for row in signal_regimes[:6]:
            lines.append(
                f"- {row['ensemble_mode']}: {row['count']} сигналов | средний edge {row['avg_abs_edge_pct']:.1f}% | "
                f"моделей {row['avg_models']:.1f} | spread источников {row['avg_source_spread_c']:.1f}°C | "
                f"рыночный spread {row['avg_market_spread']:.3f}"
            )
        lines.append("")

    execution_regimes = analytics.get("execution_regimes") or []
    if execution_regimes:
        lines.append("Режимы исполнения (7д)")
        for row in execution_regimes[:6]:
            lines.append(
                f"- {row['execution_quality']}: {row['count']} сигналов | средний edge {row['avg_abs_edge_pct']:.1f}% | "
                f"spread {row['avg_market_spread']:.3f} | ликвидность {_fmt_money(_safe_float(row['avg_liquidity']))}"
            )
        lines.append("")

    calibration_regimes = analytics.get("calibration_regimes") or []
    if calibration_regimes:
        lines.append("Калибровка по режимам (7д)")
        for row in calibration_regimes[:6]:
            lines.append(
                f"- {row['ensemble_mode']}/{row['execution_quality']}: {row['closed_count']} закрыто | "
                f"WR {row['win_rate']:.0f}% | PnL {_fmt_money(row['pnl'])}"
            )
        lines.append("")

    return lines


async def build_calibration_report_text(days: int = 7, signal_hours: int = 6) -> str:
    calibration = await get_calibration_report(days=days)
    analytics = await get_analytics(days=days)
    demo = await get_demo_stats(days=days)
    signals = await _recent_signal_snapshot(hours=signal_hours)

    lines = [
        "ОТЧЕТ ПО КАЛИБРОВКЕ",
        f"Сформирован: {_fmt_dt(datetime.now(UTC))}",
        f"Окно калибровки: последние {days} дней",
        "",
        "Сводка",
        f"- Сигналов за {signal_hours}ч: {signals['signals_total']} всего / {signals['buy_total']} BUY",
        f"- Средний abs edge за {signal_hours}ч: {signals['avg_abs_edge_pct']:.2f}%",
        f"- Максимальный abs edge за {signal_hours}ч: {signals['max_abs_edge_pct']:.2f}%",
        f"- Разрешенных рынков за {days}д: {analytics.get('resolved_markets', 0)}",
        f"- Calibration trades: {calibration['closed_trades']} закрыто / {calibration['open_trades']} открыто",
        f"- Calibration PnL: {_fmt_money(calibration['total_pnl'])}",
        f"- Calibration ROI: {_fmt_pct(calibration['roi_pct'])}",
        f"- Calibration WR: {calibration['win_rate']:.1f}%",
        f"- Средний Brier: {calibration['avg_brier'] if calibration['avg_brier'] is not None else 'n/a'}",
        "",
        "Демо-портфель",
        f"- Equity: {_fmt_money(_safe_float(demo.get('equity')))}",
        f"- Реализованный PnL: {_fmt_money(_safe_float(demo.get('total_pnl')))}",
        f"- Нереализованный PnL: {_fmt_money(_safe_float(demo.get('unreal_pnl')))}",
        f"- Закрыто за {days}д: {demo.get('closed_count', 0)} | открыто: {demo.get('open_count', 0)} | WR: {demo.get('winrate', 0):.1f}%",
        "",
    ]

    lines.extend(_render_regime_section(analytics))

    if calibration.get("edge_buckets"):
        lines.append("Калибровка по силе сигнала")
        for bucket in calibration["edge_buckets"]:
            lines.append(
                f"- {bucket['label']}: {bucket['count']} сделок | WR {bucket['win_rate']:.1f}% | PnL {_fmt_money(bucket['pnl'])}"
            )
        lines.append("")

    if calibration.get("buckets"):
        lines.append("Калибровка по уверенности модели")
        for bucket in calibration["buckets"]:
            lines.append(
                f"- {bucket['bucket']}%: {bucket['count']} сделок | WR {bucket['win_rate']:.1f}% | PnL {_fmt_money(bucket['pnl'])}"
            )
        lines.append("")

    if calibration.get("city_stats"):
        lines.append("Города")
        for city in calibration["city_stats"][:10]:
            lines.append(
                f"- {city['city']}: {city['count']} сделок | WR {city['win_rate']:.1f}% | PnL {_fmt_money(city['pnl'])}"
            )
        lines.append("")

    if signals["top_signals"]:
        lines.append("Топ сигналов за последнее окно")
        for signal in signals["top_signals"][:5]:
            lines.append(
                f"- {signal['advice']} | edge {signal['edge_pct']:+.1f}% | "
                f"{signal['ensemble_mode']}/{signal['execution_quality']} | {signal['title']}"
            )
            lines.append(f"  {_market_url(signal.get('slug'))}")

    return "\n".join(lines).strip()


async def _build_trade_ai_review(trading_payload: dict, calibration_payload: dict) -> tuple[Optional[str], Optional[str]]:
    system_prompt = (
        "Ты анализируешь торговый отчет погодной стратегии на Polymarket. "
        "Нужно сравнить прибыльные и убыточные сделки, выявить повторяемые рабочие паттерны, "
        "отдельно выделить провальные паттерны и предложить точечные изменения правил. "
        "Не придумывай новые данные. Если статистики мало, скажи это явно. "
        "Ответь JSON-объектом с ключами summary, keep_patterns, failing_patterns, adjustments, immediate_actions. "
        "Каждый список должен содержать короткие русские строки."
    )
    payload = {
        "trade_report": trading_payload,
        "calibration_snapshot": calibration_payload,
        "starting_bankroll": PAPER_BANKROLL,
    }
    return await _call_best_llm(system_prompt, payload)


async def build_trade_ai_review_text(hours: int = 2, days: int = 7) -> str:
    trading_payload = await _fetch_trade_report_payload(hours=hours)
    calibration_payload = {
        "calibration": await get_calibration_report(days=days),
        "analytics": await get_analytics(days=days),
        "demo": await get_demo_stats(days=days),
    }
    model_used, raw = await _build_trade_ai_review(trading_payload, calibration_payload)
    if not raw:
        return (
            "AI-РАЗБОР ТОРГОВОГО ОТЧЕТА\n"
            f"Сформирован: {_fmt_dt(datetime.now(UTC))}\n\n"
            "AI-анализ недоступен: не настроен провайдер или сервис не ответил."
        )

    summary = ""
    keep_patterns: list[str] = []
    failing_patterns: list[str] = []
    adjustments: list[str] = []
    immediate_actions: list[str] = []

    try:
        text = raw.strip()
        if "```" in text:
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        parsed = json.loads(text.strip())
        summary = parsed.get("summary", "")
        if isinstance(summary, (list, tuple)):
            summary = " ".join(str(item) for item in summary if item is not None)
        else:
            summary = str(summary or "")
        keep_patterns = _normalize_text_list(parsed.get("keep_patterns"))
        failing_patterns = _normalize_text_list(parsed.get("failing_patterns"))
        adjustments = _normalize_text_list(parsed.get("adjustments"))
        immediate_actions = _normalize_text_list(parsed.get("immediate_actions"))
    except Exception as exc:
        logger.warning(f"Failed to parse trade AI review: {exc}")
        summary = raw[:3500]

    demo = calibration_payload["demo"]
    equity = _safe_float(demo.get("equity"))
    roi_total = _safe_float(demo.get("roi_total"))
    await save_ai_calibration_log(
        trigger_reason="trade_report_2h",
        equity=equity,
        roi_pct=roi_total,
        analysis_text=raw,
    )

    lines = [
        "AI-РАЗБОР ТОРГОВОГО ОТЧЕТА",
        f"Сформирован: {_fmt_dt(datetime.now(UTC))}",
        f"Модель: {model_used or 'unknown'}",
        "",
        "Краткий вывод",
        summary or "AI вернул пустой разбор.",
        "",
        "Что оставляем",
    ]
    if keep_patterns:
        lines.extend(f"- {item}" for item in keep_patterns[:8])
    else:
        lines.append("- Явных устойчивых паттернов пока не выделено.")

    lines.extend(["", "Что ломает стратегию"])
    if failing_patterns:
        lines.extend(f"- {item}" for item in failing_patterns[:8])
    else:
        lines.append("- Явных провальных паттернов не найдено.")

    lines.extend(["", "Что изменить"])
    if adjustments:
        lines.extend(f"- {item}" for item in adjustments[:8])
    else:
        lines.append("- Изменения не предложены.")

    lines.extend(["", "Действия на ближайший цикл"])
    if immediate_actions:
        lines.extend(f"- {item}" for item in immediate_actions[:8])
    else:
        lines.append("- Немедленных действий не требуется.")

    return "\n".join(lines).strip()


async def build_report_documents(report_hours: int = 2, analytics_days: int = 7) -> list[dict]:
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M")
    trading_text = await build_trading_report_text(hours=report_hours)
    calibration_text = await build_calibration_report_text(days=analytics_days)
    ai_text = await build_trade_ai_review_text(hours=report_hours, days=analytics_days)
    return [
        {
            "filename": f"trading_report_{stamp}.txt",
            "caption": "Отчет по торговле",
            "content": trading_text,
        },
        {
            "filename": f"calibration_report_{stamp}.txt",
            "caption": "Отчет по калибровке",
            "content": calibration_text,
        },
        {
            "filename": f"ai_review_{stamp}.txt",
            "caption": "AI-разбор торгового отчета",
            "content": ai_text,
        },
    ]


async def build_real_ai_review_text() -> str:
    """AI-разбор реального портфеля: анализирует resolved real_orders."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT ro.id, ro.side, ro.size_usd, ro.price, ro.outcome, ro.pnl_usd,
                      ro.status, ro.created_at, ro.resolved_at,
                      m.title, m.market_type,
                      s.city, s.edge, s.execution_quality, s.p_final, s.p_market
               FROM real_orders ro
               LEFT JOIN markets m ON ro.market_id = m.market_id
               LEFT JOIN signals s ON s.id = ro.signal_id
               WHERE ro.user_id = 1 AND ro.status IN ('resolved_win','resolved_loss')
               ORDER BY ro.resolved_at DESC
               LIMIT 30""",
        )
        open_rows = await conn.fetch(
            """SELECT ro.side, ro.size_usd, ro.price, m.title, s.city, s.edge
               FROM real_orders ro
               LEFT JOIN markets m ON ro.market_id = m.market_id
               LEFT JOIN signals s ON s.id = ro.signal_id
               WHERE ro.user_id = 1 AND ro.status IN ('open','filled')
                 AND (m.end_date IS NULL OR m.end_date > NOW() - INTERVAL '36 hours' OR m.end_date::date >= CURRENT_DATE)""",
        )
        live_equity_row = await conn.fetchrow(
            """
            SELECT ts, cash_usd, positions_value_usd, equity_usd,
                   positions_pnl_usd, active_db_risk_usd, active_db_count, source
            FROM real_equity_snapshots
            ORDER BY ts DESC
            LIMIT 1
            """
        )

    closed = [dict(r) for r in rows]
    wins = [t for t in closed if t["status"] == "resolved_win"]
    losses = [t for t in closed if t["status"] == "resolved_loss"]
    total_pnl = sum(float(t["pnl_usd"] or 0) for t in closed)
    wr = round(len(wins) / len(closed) * 100, 1) if closed else 0

    from data.bot_settings import get_real_portfolio_start_usd, get_real_budget_usd
    start_usd = get_real_portfolio_start_usd()
    live_equity = {}
    if live_equity_row:
        equity_usd = float(live_equity_row["equity_usd"] or 0)
        live_equity = {
            "source_of_truth": "cash_usd + live Polymarket positions_value_usd",
            "snapshot_ts": str(live_equity_row["ts"]),
            "source": str(live_equity_row["source"] or "real_equity_snapshots"),
            "cash_usd": float(live_equity_row["cash_usd"] or 0),
            "positions_value_usd": float(live_equity_row["positions_value_usd"] or 0),
            "equity_usd": equity_usd,
            "capital_delta_from_start_usd": round(equity_usd - start_usd, 2),
            "positions_pnl_usd": (
                None if live_equity_row["positions_pnl_usd"] is None
                else float(live_equity_row["positions_pnl_usd"])
            ),
            "active_db_risk_usd": float(live_equity_row["active_db_risk_usd"] or 0),
            "active_db_count": int(live_equity_row["active_db_count"] or 0),
        }

    payload = {
        "portfolio": "REAL (реальные деньги)",
        "start_balance_usd": start_usd,
        "live_equity": live_equity,
        "capital_truth_note": "Оценивай рост только по live_equity.equity_usd; DB PnL закрытых сделок справочный.",
        "closed_trades_total": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "winrate_pct": wr,
        "win_pnl_usd": round(sum(float(t["pnl_usd"] or 0) for t in wins), 2),
        "loss_pnl_usd": round(sum(float(t["pnl_usd"] or 0) for t in losses), 2),
        "db_closed_pnl_usd_reference_only": round(total_pnl, 2),
        "open_positions": len(open_rows),
        "recent_trades": [
            {
                "title": (t["title"] or "")[:60],
                "city": t["city"],
                "side": t["side"],
                "size_usd": float(t["size_usd"]),
                "entry_price": float(t["price"]),
                "outcome": t["outcome"],
                "pnl_usd": float(t["pnl_usd"] or 0),
                "edge_signal": float(t["edge"] or 0),
                "execution_quality": t["execution_quality"],
                "won": t["status"] == "resolved_win",
            }
            for t in closed
        ],
    }

    system_prompt = (
        "Ты анализируешь РЕАЛЬНЫЙ торговый портфель на Polymarket (погодная стратегия). "
        "Средства реальные, нужен осторожный и честный анализ. "
        "Главная метрика капитала — live_equity.equity_usd, а не DB PnL и не wins-losses. "
        "Если DB PnL расходится с live equity, верь live equity. "
        "Найди паттерны в выигрышах и проигрышах (город, сторона YES/NO, edge, размер). "
        "Ключевой вопрос: что нужно изменить чтобы портфель рос, а не стоял на месте? "
        "Предложи конкретные изменения city_blacklist, паузы городов, лимиты edge. "
        "Если сделок мало — скажи явно и не придумывай паттерны. "
        "Ответь JSON с ключами: summary, equity_analysis, winning_patterns, losing_patterns, risk_notes, adjustments."
    )

    model_used, raw = await _call_best_llm(system_prompt, payload)

    header = (
        f"AI-РАЗБОР РЕАЛЬНОГО ПОРТФЕЛЯ\n"
        f"Сформирован: {_fmt_dt(datetime.now(UTC))}\n"
        f"Закрыто: {len(closed)} | WR: {wr:.0f}% | DB PnL: {'+' if total_pnl >= 0 else ''}${total_pnl:.2f}\n"
        f"Главная метрика: live equity из real_equity_snapshots.\n\n"
    )

    if not raw:
        return header + "AI-анализ недоступен: провайдер не ответил."

    try:
        text = raw.strip()
        if "```" in text:
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        parsed = json.loads(text.strip())
        lines = [header]
        if parsed.get("summary"):
            lines.append(f"📋 ИТОГ:\n{parsed['summary']}\n")
        if parsed.get("equity_analysis"):
            lines.append(f"💼 LIVE EQUITY:\n{parsed['equity_analysis']}\n")
        for key, label in [
            ("winning_patterns", "✅ РАБОЧИЕ ПАТТЕРНЫ"),
            ("losing_patterns", "❌ ПРОВАЛЬНЫЕ ПАТТЕРНЫ"),
            ("risk_notes", "⚠️ РИСКИ"),
            ("adjustments", "🔧 КОРРЕКТИРОВКИ"),
        ]:
            items = parsed.get(key, [])
            if items:
                lines.append(f"{label}:")
                for item in items:
                    lines.append(f"  • {item}")
                lines.append("")
        return "\n".join(lines)
    except Exception:
        return header + raw[:3000]


async def build_strategy_report_text() -> str:
    """Совместимость со старым вызовом: возвращаем краткую сводку по калибровке."""
    calibration = await get_calibration_report(days=7)
    demo = await get_demo_stats(days=7)
    signals = await _recent_signal_snapshot(hours=6)
    return (
        "Краткая сводка стратегии\n"
        f"- Сигналов за 6ч: {signals['signals_total']} / BUY {signals['buy_total']}\n"
        f"- Calibration WR: {calibration['win_rate']:.1f}% | ROI: {_fmt_pct(calibration['roi_pct'])}\n"
        f"- Demo equity: {_fmt_money(_safe_float(demo.get('equity')))} | "
        f"Unrealized: {_fmt_money(_safe_float(demo.get('unreal_pnl')))}"
    )


async def _call_llm_by_name(
    model_name: str, system_prompt: str, user_payload: dict
) -> tuple[Optional[str], Optional[str]]:
    """Call specific LLM by name: deepseek | grok | openai. Falls back to best if key missing."""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, default=str)},
    ]
    providers = {
        "deepseek": (DEEPSEEK_API_KEY, DEEPSEEK_MODEL, DEEPSEEK_URL),
        "grok": (XAI_API_KEY, XAI_MODEL, XAI_URL),
        "openai": (OPENAI_API_KEY, OPENAI_MODEL, OPENAI_URL),
    }
    entry = providers.get(model_name)
    if entry:
        api_key, model, url = entry
        if api_key:
            response = await _call_chat(messages, model, url, api_key)
            if response:
                return model, response
            return None, None
    return await _call_best_llm(system_prompt, user_payload)


async def build_ai_analysis_report(
    model_name: str = "deepseek", portfolio: str = "demo", days: int = 7
) -> tuple[str, str]:
    """Build AI strategy analysis. Returns (brief_html, full_document_text)."""
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    demo_stats = await get_demo_stats(days=days) or {}
    calibration = await get_calibration_report(days=days) or {}
    signals = await _recent_signal_snapshot(hours=6)

    real_stats: dict = {}
    if portfolio in ("real", "both"):
        try:
            import os as _os, json as _json
            from services.real_trader import get_real_budget_status
            from data.bot_settings import get_real_budget_usd
            s = await get_real_budget_status()
            budget = get_real_budget_usd()
            _bc_path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(
                _os.path.abspath(__file__)))), "balance_cache.json")
            try:
                with open(_bc_path) as _f:
                    _bc = _json.load(_f)
                pos_val = float(_bc.get("positions_value") or 0)
            except Exception:
                pos_val = float(s.get("in_open_orders") or 0)
            clob = float(s.get("clob_balance_usd") or 0)
            realized_pnl = float(s.get("realized_pnl") or 0)
            wins_r = int(s.get("wins") or 0)
            losses_r = int(s.get("losses") or 0)
            wr_r = round(wins_r / (wins_r + losses_r) * 100, 1) if (wins_r + losses_r) > 0 else 0.0
            latest_live = {}
            try:
                _pool = await get_pool()
                async with _pool.acquire() as _conn:
                    _live = await _conn.fetchrow(
                        """
                        SELECT ts, cash_usd, positions_value_usd, equity_usd,
                               positions_pnl_usd, active_db_risk_usd, active_db_count, source
                        FROM real_equity_snapshots
                        ORDER BY ts DESC
                        LIMIT 1
                        """
                    )
                if _live:
                    equity_usd = float(_live["equity_usd"] or 0)
                    latest_live = {
                        "snapshot_ts": str(_live["ts"]),
                        "source": str(_live["source"] or "real_equity_snapshots"),
                        "cash_usd": float(_live["cash_usd"] or 0),
                        "positions_value_usd": float(_live["positions_value_usd"] or 0),
                        "equity_usd": equity_usd,
                        "positions_pnl_usd": (
                            None if _live["positions_pnl_usd"] is None
                            else float(_live["positions_pnl_usd"])
                        ),
                        "active_db_risk_usd": float(_live["active_db_risk_usd"] or 0),
                        "active_db_count": int(_live["active_db_count"] or 0),
                    }
            except Exception:
                latest_live = {}
            real_stats = {
                "budget": budget,
                "clob_balance": clob,
                "positions_value": pos_val,
                "total_wallet": clob + pos_val,
                "live_equity_source_of_truth": latest_live,
                "db_realized_pnl_reference_only": realized_pnl,
                "wins": wins_r,
                "losses": losses_r,
                "winrate_pct": wr_r,
                "capital_truth_note": "Use live_equity_source_of_truth.equity_usd to judge growth toward $200; DB realized PnL is diagnostic only.",
            }
        except Exception as exc:
            real_stats = {"error": str(exc)}

    try:
        from services.skills_system import load_skills
        skills = load_skills()
        rules = skills.get("rules", {})
    except Exception:
        rules = {}

    # Execution gap: how many BUY signals actually became trades
    _execution_gap_stats: dict = {}
    try:
        _pool = await get_pool()
        async with _pool.acquire() as _conn:
            _gap = await _conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE s.advice IN ('BUY_YES','BUY_NO')) AS buy_signals,
                    COUNT(DISTINCT pt.id) AS opened_trades
                FROM signals s
                LEFT JOIN paper_trades pt ON pt.signal_id = s.id AND pt.user_id = 0
                WHERE s.created_at > NOW() - make_interval(days => $1)
                """,
                days,
            )
        if _gap:
            _buy_sig = int(_gap["buy_signals"] or 0)
            _opened = int(_gap["opened_trades"] or 0)
            _rate = round(_opened / _buy_sig * 100, 1) if _buy_sig > 0 else 0.0
            _execution_gap_stats = {
                "buy_signals_flagged": _buy_sig,
                "trades_actually_opened": _opened,
                "signals_skipped": _buy_sig - _opened,
                "execution_rate_pct": _rate,
                "WARNING": f"Из {_buy_sig} BUY-сигналов реально открыто {_opened} ({_rate}%). Анализировать только opened.",
            }
    except Exception as _eg_exc:
        _execution_gap_stats = {"error": str(_eg_exc)}

    equity = _safe_float(demo_stats.get("equity"))
    roi_total = _safe_float(demo_stats.get("roi_total"))
    pnl_period = _safe_float(demo_stats.get("pnl_period"))

    payload: dict = {
        "analysis_period_days": days,
        "portfolio_mode": portfolio,
        "timestamp": stamp,
        "demo_portfolio": {
            "equity": equity,
            "roi_pct": roi_total,
            "pnl_period": pnl_period,
            "winrate_pct": _safe_float(demo_stats.get("winrate")),
            "closed_count": demo_stats.get("closed_count", 0),
            "open_count": demo_stats.get("open_count", 0),
            "avg_edge_pct": _safe_float(demo_stats.get("avg_edge_pct")),
        } if portfolio in ("demo", "both") else None,
        "real_portfolio": real_stats if portfolio in ("real", "both") else None,
        "calibration": {
            "win_rate_pct": calibration.get("win_rate", 0),
            "roi_pct": calibration.get("roi_pct", 0),
            "trades_total": calibration.get("trades_total", 0),
            "avg_edge_pct": calibration.get("avg_edge_pct", 0),
        },
        "signals_last_6h": {
            "total": signals.get("signals_total", 0),
            "buy_flagged": signals.get("buy_total", 0),
            "avg_edge_pct": signals.get("avg_abs_edge_pct", 0),
            "NOTE": "buy_flagged = BUY-сигналы стратегии; НЕ равно реально открытым позициям",
        },
        "execution_gap": _execution_gap_stats,
        "skills_rules": rules,
    }

    system_prompt = (
        "Ты аналитик торговой стратегии на Polymarket (погодные рынки). "
        f"Проанализируй данные за {days} дней. "
        "Оцени: 1) Эффективность стратегии по WR, ROI, edge. "
        "2) Качество калибровки сигналов. "
        "3) Работоспособность текущих Skills-правил. "
        "4) Рекомендации по улучшению (конкретные параметры). "
        "5) Прогноз на следующий период. "
        "Ответь JSON с ключами: "
        "summary (3-4 предложения), "
        "strategy_assessment (list строк), "
        "calibration_notes (list строк), "
        "recommendations (list строк, конкретные), "
        "forecast (1-2 предложения). "
        "Будь конкретен, избегай общих фраз. "
        "ВАЖНО: поле execution_gap показывает разрыв между BUY-сигналами и реально открытыми сделками. "
        "execution_rate_pct может быть 0-30%: стратегия генерирует BUY, но execution отклоняет большинство. "
        "Не путай buy_flagged (сигналы стратегии) с trades_actually_opened (реальные позиции). "
        "Анализируй эффективность только по trades_actually_opened и demo_portfolio. "
        "Все ответы строго на русском языке."
    )

    model_used, raw = await _call_llm_by_name(model_name, system_prompt, payload)

    model_display = {
        "deepseek": f"DeepSeek ({DEEPSEEK_MODEL})",
        "grok": f"Grok ({XAI_MODEL})",
        "openai": f"OpenAI ({OPENAI_MODEL})",
    }.get(model_name, model_used or model_name)

    header_brief = (
        f"<b>\U0001f916 AI-анализ стратегии</b>\n"
        f"Модель: {model_display} | Период: {days}д | Портфель: {portfolio}\n"
        f"Время: {stamp}\n\n"
    )
    sep = "=" * 60
    header_doc = (
        "AI-АНАЛИЗ СТРАТЕГИИ POLYMARKET\n"
        f"Модель: {model_display}\n"
        f"Период анализа: {days} дней\n"
        f"Портфель: {portfolio}\n"
        f"Время: {stamp}\n"
        f"{sep}\n\n"
    )

    if not raw:
        brief = header_brief + "⚠️ AI-провайдер недоступен или ключ не настроен."
        doc = header_doc + "AI-анализ недоступен: провайдер не ответил.\n"
        return brief, doc

    summary = ""
    strategy_assessment: list[str] = []
    calibration_notes: list[str] = []
    recommendations: list[str] = []
    forecast = ""

    try:
        text = raw.strip()
        if "```" in text:
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        parsed = json.loads(text.strip())
        summary = str(parsed.get("summary") or "")
        strategy_assessment = _normalize_text_list(parsed.get("strategy_assessment"))
        calibration_notes = _normalize_text_list(parsed.get("calibration_notes"))
        recommendations = _normalize_text_list(parsed.get("recommendations"))
        forecast = str(parsed.get("forecast") or "")
    except Exception:
        summary = raw[:2000]

    brief_lines = [header_brief]
    if summary:
        brief_lines.append(f"<b>📋 Итог:</b>\n{summary}\n")
    if recommendations:
        brief_lines.append("<b>🔧 Рекомендации:</b>")
        for r in recommendations[:5]:
            brief_lines.append(f"  • {r}")
    if forecast:
        brief_lines.append(f"\n<b>🔮 Прогноз:</b> {forecast}")
    brief_lines.append("\n<i>Полный отчёт — в прикреплённом документе</i>")
    brief = "\n".join(brief_lines)

    doc_lines = [header_doc]
    if summary:
        doc_lines.extend(["ИТОГ", summary, ""])
    if strategy_assessment:
        doc_lines.append("ОЦЕНКА СТРАТЕГИИ")
        doc_lines.extend(f"  • {item}" for item in strategy_assessment)
        doc_lines.append("")
    if calibration_notes:
        doc_lines.append("КАЛИБРОВКА")
        doc_lines.extend(f"  • {item}" for item in calibration_notes)
        doc_lines.append("")
    if recommendations:
        doc_lines.append("РЕКОМЕНДАЦИИ")
        doc_lines.extend(f"  • {item}" for item in recommendations)
        doc_lines.append("")
    if forecast:
        doc_lines.extend(["ПРОГНОЗ", forecast, ""])

    doc_lines.extend([
        sep,
        "ДАННЫЕ ДЛЯ АНАЛИЗА",
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
    ])
    doc = "\n".join(doc_lines)

    return brief, doc
