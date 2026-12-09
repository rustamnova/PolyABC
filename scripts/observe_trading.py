#!/usr/bin/env python3
"""Independent read-only observer. Never imports a trader or calls exchange APIs.

DB sessions and transactions are read-only. Writes are limited to observer files
and optional messages to the bot's existing admin recipients. Ledger results are
not assumed to reconcile with wallet cash flows. All timestamps in JSON are UTC.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BOT_DIR))
UTC = timezone.utc

QUERIES = {
    "latest_equity": "SELECT ts,cash_usd,positions_value_usd,equity_usd FROM real_equity_snapshots ORDER BY ts DESC LIMIT 1",
    "signals": "SELECT max(created_at) latest,count(*) observations,count(*) FILTER (WHERE advice LIKE 'BUY%') buy_observations,count(DISTINCT market_id) FILTER (WHERE advice LIKE 'BUY%') buy_markets FROM signals WHERE created_at >= $1",
    "orders": """SELECT ro.id,ro.market_id,ro.created_at,ro.updated_at,ro.resolved_at,
        ro.side,ro.status,ro.size_usd,ro.price,ro.pnl_usd,m.end_date,
        s.id context_signal_id,s.created_at signal_at,s.city,s.metar_icao,
        s.weather_station_verified,s.p_final,s.p_market,s.edge,
        r.source outcome_source,r.actual_outcome official_outcome
        FROM real_orders ro LEFT JOIN markets m ON m.market_id=ro.market_id
        LEFT JOIN LATERAL (SELECT * FROM signals WHERE market_id=ro.market_id
            AND created_at<=ro.created_at ORDER BY created_at DESC,id DESC LIMIT 1) s ON TRUE
        LEFT JOIN resolutions r ON r.market_id=ro.market_id
        WHERE ro.user_id=1 AND ro.created_at >= $1 ORDER BY ro.created_at,ro.id""",
}


def encode(value):
    if isinstance(value, (datetime, Decimal)):
        return str(value) if isinstance(value, Decimal) else value.isoformat()
    raise TypeError(type(value).__name__)


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=20)
    return result.returncode, result.stdout


def journal_health(text, now):
    import re
    scans = []
    for line in text.splitlines():
        match = re.search(r"Weather scan done: (\d+) markets, (\d+) signals", line)
        if match:
            scans.append({"at": line.split()[0], "markets": int(match[1]), "signals": int(match[2])})
    alerts = []
    if not scans:
        alerts.append("NO_SCAN_IN_24H")
    else:
        latest = scans[-1]
        try:
            at = datetime.fromisoformat(latest["at"])
            if now - at > timedelta(hours=18):
                alerts.append("SCAN_STALE")
        except ValueError:
            alerts.append("SCAN_TIMESTAMP_UNKNOWN")
        if latest["markets"] > 0 and latest["signals"] == 0:
            alerts.append("ZERO_ANALYSIS")
    count429 = sum("429" in line for line in text.splitlines())
    if count429:
        alerts.append("API_RATE_LIMIT_24H")
    return {"recent_scans": scans[-4:], "http429_log_lines_24h": count429}, alerts


async def collect(now):
    import asyncpg
    from config import DATABASE_URL
    from data.bot_settings import get_real_enabled

    settings = json.loads((BOT_DIR / "data/bot_settings.json").read_text())
    profile = settings.get("real_experiment") or {}
    start = datetime.fromisoformat(profile.get("started_at", "2026-10-15T12:18:28+00:00"))
    if start.tzinfo is None:
        raise ValueError("experiment start has no timezone")
    result = {"captured_at": now.isoformat(), "cohort_start": start.isoformat(),
              "real_entries_enabled": get_real_enabled(),
              "experiment": {k: profile.get(k) for k in ("enabled", "started_at", "expires_at")},
              "limits": ["DB snapshots, not independent live wallet reads",
                         "Ledger PnL not reconciled to fills, fees and cash flows",
                         "Nearest prior signal is context, not a verified order-signal link",
                         "No trading or settings changes; no profit guarantee"]}
    conn = await asyncpg.connect(DATABASE_URL, command_timeout=30,
        server_settings={"default_transaction_read_only": "on", "statement_timeout": "30000"})
    try:
        async with conn.transaction(readonly=True, isolation="repeatable_read"):
            for key, query in QUERIES.items():
                args = () if key == "latest_equity" else (start,)
                result[key] = [dict(row) for row in await conn.fetch(query, *args)]
    finally:
        await conn.close()
    code, state = command("systemctl", "is-active", "polymarket.service")
    result["bot_service"] = state.strip() or "unknown"
    log_code, log = command("journalctl", "-u", "polymarket.service", "--since", "24 hours ago",
                            "--no-pager", "-o", "short-iso", "--utc")
    result["scanner"], alerts = journal_health(log, now)
    if code:
        alerts.append("BOT_NOT_ACTIVE")
    if log_code:
        alerts.append("JOURNAL_UNAVAILABLE")
    equity = result["latest_equity"]
    if not equity or now - equity[0]["ts"] > timedelta(hours=1):
        alerts.append("EQUITY_STALE_OR_MISSING")
    expiry = profile.get("expires_at")
    if expiry and now >= datetime.fromisoformat(expiry):
        alerts.append("EXPERIMENT_EXPIRED")
    orders = result["orders"]
    if len({row["id"] for row in orders}) != len(orders):
        raise ValueError("order join changed grain")
    result["alerts"] = sorted(alerts)
    result["ledger_pnl_usd"] = sum((r["pnl_usd"] or Decimal(0)) for r in orders
        if r["status"] in ("resolved_win", "resolved_loss", "stop_loss"))
    return result


def summary(data):
    eq = data["latest_equity"]
    amount = f'${float(eq[0]["equity_usd"]):.2f} (снимок {eq[0]["ts"]})' if eq else "нет снимка"
    lines = ["PolyABC: независимый контроль", f"Капитал по БД: {amount}",
             "Новые реальные заявки: " + ({True: "включены", False: "ОТКЛЮЧЕНЫ"}.get(data.get("real_entries_enabled"), "статус неизвестен")),
             "Последний сохранённый сигнал: " + str((data.get("signals") or [{}])[0].get("latest", "неизвестно")),
             f'С начала эксперимента: {len(data["orders"])} заявок; PnL реестра ${float(data["ledger_pnl_usd"]):+.2f}.',
             "PnL не сверен с комиссиями и денежными потоками.",
             "Проверки: " + (", ".join(data["alerts"]) or "аварий не обнаружено")]
    for row in data["orders"][-12:]:
        lines.append(f'#{row["id"]}: {row["city"] or "?"}, {row["side"]}, {row["status"]}, PnL {row["pnl_usd"]}')
    lines.append("Мониторинг не совершает сделок и не меняет торговые настройки.")
    return "\n".join(lines)


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, default=encode, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


async def run(args):
    now = datetime.now(UTC)
    data = await collect(now)
    if args.check:
        print(json.dumps(data, default=encode, ensure_ascii=False))
        return
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_json(output / "latest.json", data)
    atomic_json(output / (now.strftime("%Y-%m-%d") + ".json"), data)
    fingerprint = hashlib.sha256(json.dumps({
        "alerts": data["alerts"],
        "real_entries_enabled": data["real_entries_enabled"],
        "orders": [(r["id"], r["status"], r["pnl_usd"]) for r in data["orders"]],
    }, default=encode, sort_keys=True).encode()).hexdigest()
    state_path = output / "notification_state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    day = now.date().isoformat()
    daily_due = now.hour >= 18 and state.get("daily_sent") != day
    changed = state.get("fingerprint") != fingerprint
    if changed:
        with (output / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(data, default=encode, ensure_ascii=False) + "\n")
    if args.notify and (changed or daily_due):
        from aiogram import Bot
        from config import ADMIN_IDS, BOT_TOKEN
        if not ADMIN_IDS:
            raise ValueError("no existing admin recipients")
        bot = Bot(token=BOT_TOKEN)
        try:
            for recipient in ADMIN_IDS:
                from services.report_change_gate import send_if_changed
                await send_if_changed(bot, recipient, summary(data), channel="observer", alerts=data["alerts"])
        finally:
            await bot.session.close()
        state["fingerprint"] = fingerprint
        if daily_due:
            state["daily_sent"] = day
        atomic_json(state_path, state)
    print(f'{now.isoformat()} observer_ok orders={len(data["orders"])} alerts={data["alerts"]} notify={args.notify and (changed or daily_due)}')


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read only; print JSON; no files/messages")
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--output", default=str(BOT_DIR / "observer_reports"))
    options = parser.parse_args()
    try:
        asyncio.run(run(options))
    except Exception as exc:
        # Never log DSNs, bot credentials, request URLs or full exception payloads.
        print(f"observer_failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
