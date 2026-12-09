"""
Polymarket Analyzer Bot — main entry point.
"""
import asyncio

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from bot.auth_middleware import AllowlistMiddleware
from bot.handlers import admin, ai_analysis, analyze, backtest, portfolio, real_portfolio, signals, start, strategies, trading, weather
from config import (
    ADMIN_IDS,
    ALLOWED_USER_IDS,
    AUTO_REDEEM_ENABLED,
    AUTO_REDEEM_INTERVAL_MINUTES,
    BOT_TOKEN,
    POLY_PROXY,
)
from data.polymarket_api import close_session
from db.database import close_pool, init_db


import os as _os
import logging as _logging
from loguru import logger as _loguru_logger

# ── File logging setup ────────────────────────────────────────────────────────
_LOG_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "logs")
_os.makedirs(_LOG_DIR, exist_ok=True)

# Worklog: INFO+, daily rotation, 30 days
_loguru_logger.add(
    _os.path.join(_LOG_DIR, "worklog.txt"),
    level="INFO",
    rotation="00:00",
    retention="30 days",
    compression="gz",
    enqueue=True,
    format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{line} - {message}",
)
# Errors: ERROR+, 10MB rotation, 60 days
_loguru_logger.add(
    _os.path.join(_LOG_DIR, "errors.log"),
    level="ERROR",
    rotation="10 MB",
    retention="60 days",
    compression="gz",
    enqueue=True,
    backtrace=False,
    diagnose=False,
    format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
)
# Suppress noisy loggers
for _noisy in ("httpx", "httpcore", "aiogram.event", "aiogram.dispatcher", "apscheduler", "asyncio"):
    _logging.getLogger(_noisy).setLevel(_logging.WARNING)
# ─────────────────────────────────────────────────────────────────────────────

async def on_startup(bot: Bot):
    if POLY_PROXY:
        import httpx
        import py_clob_client_v2.http_helpers.helpers as _hh
        _hh._http_client = httpx.Client(http2=True, proxy=POLY_PROXY)
        logger.info("CLOB proxy configured")
    await init_db()
    logger.info("Database initialized")

    from bot.keyboards import admin_main_menu_kb
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                "✅ Бот запущен.",
                reply_markup=admin_main_menu_kb(),
            )
        except Exception:
            pass


async def on_shutdown(bot: Bot, scheduler: AsyncIOScheduler):
    scheduler.shutdown(wait=False)
    await close_pool()
    await close_session()
    logger.info("Bot stopped")


async def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN not set in .env")
    if not ALLOWED_USER_IDS:
        raise ValueError("ALLOWED_USER_IDS must contain at least one Telegram user ID")

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)

    dp.update.outer_middleware(AllowlistMiddleware())

    dp.include_router(start.router)
    dp.include_router(signals.router)
    dp.include_router(portfolio.router)
    dp.include_router(real_portfolio.router)
    dp.include_router(admin.router)
    dp.include_router(weather.router)
    dp.include_router(trading.router)
    dp.include_router(ai_analysis.router)
    dp.include_router(backtest.router)
    dp.include_router(strategies.router)
    dp.include_router(analyze.router)

    scheduler = AsyncIOScheduler(timezone="UTC")

    async def scan_job():
        try:
            from scheduler.tasks import notify_scan_report, notify_signals, run_weather_scan

            results = await run_weather_scan()
            # Scheduled scans stay quiet unless a real/demo position was opened.
            await notify_scan_report(bot, results, only_if_opened=True)
            # Mark all unnotified signals as seen (suppress old per-signal spam)
            await notify_signals(bot, opened_trade_ids=None)
            logger.info(f"Scheduled scan: {results}")
        except Exception as exc:
            logger.error(f"Scheduled scan error: {exc}")

    async def reconciliation_job():
        try:
            from services.resolution_tracker import settle_expired_by_price
            price_result = await settle_expired_by_price()
            if price_result["price_settled"]:
                logger.info(f"Price settlement: {price_result}")
        except Exception as exc:
            logger.error(f"Price settlement error: {exc}")
        try:
            from scheduler.tasks import run_reconciliation

            result = await run_reconciliation()
            logger.info(f"Reconciliation: {result}")
        except Exception as exc:
            logger.error(f"Reconciliation error: {exc}")

    async def auto_redeem_job():
        if not AUTO_REDEEM_ENABLED:
            return
        try:
            from services.auto_redeemer import auto_redeem_positions

            result = await auto_redeem_positions()
            if result.get("redeemed"):
                value = float(result.get("redeemed_value") or 0)
                tx_hashes = [
                    item.get("transaction_hash")
                    for item in result.get("transactions", [])
                    if item.get("transaction_hash")
                ]
                suffix = f"\nTx: <code>{tx_hashes[0]}</code>" if tx_hashes else ""
                text = (
                    f"♻️ <b>Auto Redeem выполнен</b>\n"
                    f"Позиций: <b>{result['redeemed']}</b>\n"
                    f"Возвращено в Cash: <b>${value:.2f}</b>"
                    f"{suffix}"
                )
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_message(admin_id, text, parse_mode="HTML")
                    except Exception as notify_exc:
                        logger.warning(
                            f"Auto Redeem notification failed for {admin_id}: {notify_exc}"
                        )
            elif result.get("errors"):
                logger.error(f"Auto Redeem errors: {result['errors']}")
        except Exception as exc:
            logger.error(f"Auto Redeem job error: {exc}")

    async def price_snapshot_job():
        try:
            from scheduler.tasks import run_price_snapshot

            await run_price_snapshot()
        except Exception as exc:
            logger.error(f"Price snapshot error: {exc}")
        try:
            from services.real_trader import get_clob_balance, get_wallet_balance
            import json, datetime, os, aiohttp
            from config import POLY_ADDRESS
            clob = await get_clob_balance()
            wallet = await get_wallet_balance()
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "balance_cache.json")
            previous_cache = {}
            try:
                with open(path) as _previous_file:
                    previous_cache = json.load(_previous_file)
            except Exception:
                previous_cache = {}
            snapshot_source = "price_snapshot"
            if clob is None or float(clob) < 0:
                previous_clob = previous_cache.get("clob_balance")
                if previous_clob is not None and float(previous_clob) >= 0:
                    clob = float(previous_clob)
                    snapshot_source = "price_snapshot_clob_fallback"
                    logger.warning(f"CLOB balance unavailable; using last valid ${clob:.2f}")
                elif wallet is not None and float(wallet) >= 0:
                    clob = float(wallet)
                    snapshot_source = "price_snapshot_wallet_fallback"
                    logger.warning(f"CLOB balance unavailable; using wallet ${clob:.2f}")
                else:
                    logger.warning("Balance snapshot skipped: CLOB and fallback balances unavailable")
                    return
            if wallet is None or float(wallet) < 0:
                previous_wallet = previous_cache.get("wallet_balance")
                wallet = (
                    float(previous_wallet)
                    if previous_wallet is not None and float(previous_wallet) >= 0
                    else None
                )
            # Fetch live positions from Data API
            positions_pnl = None
            positions_value = None
            positions_list = []
            try:
                addr = POLY_ADDRESS or ""
                if addr:
                    from data.polymarket_data_v2 import fetch_positions
                    async with aiohttp.ClientSession() as _sess:
                        _pos = await fetch_positions(_sess, addr)
                        _active_pos = [p for p in _pos if p["currentValue"] > 0]
                        positions_pnl = round(sum(p["cashPnl"] for p in _active_pos), 2)
                        positions_value = round(sum(p["currentValue"] for p in _active_pos), 2)
                        positions_list = [
                            {
                                "title": p.get("title", ""),
                                "outcome": p.get("outcome", ""),
                                "currentValue": p["currentValue"],
                                "cashPnl": p["cashPnl"],
                                "eventSlug": p.get("eventSlug", ""),
                                "endDate": p.get("endDate", ""),
                            }
                            for p in _pos
                        ]
            except Exception as _e:
                logger.warning(f"Data API positions fetch error: {_e}")
            if positions_value is None:
                previous_positions = previous_cache.get("positions_value")
                if previous_positions is not None and float(previous_positions) >= 0:
                    positions_value = float(previous_positions)
                    positions_pnl = previous_cache.get("positions_pnl")
                    positions_list = list(previous_cache.get("positions") or [])
                    snapshot_source += "_positions_fallback"
                    logger.warning("Positions API unavailable; using last valid cached positions")
                else:
                    logger.warning("Balance snapshot skipped: positions and fallback unavailable")
                    return
            cache = {
                "clob_balance": clob,
                "wallet_balance": wallet,
                "positions_pnl": positions_pnl,
                "positions_value": positions_value,
                "positions": positions_list,
                "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
            }
            with open(path, "w") as _f:
                json.dump(cache, _f)
            try:
                from services.real_equity_tracker import record_live_equity_snapshot
                await record_live_equity_snapshot(
                    cash_usd=clob,
                    wallet_usd=wallet,
                    positions_value_usd=positions_value,
                    positions_pnl_usd=positions_pnl,
                    live_positions_count=len([
                        p for p in positions_list
                        if float(p.get("currentValue", 0) or 0) > 0
                    ]),
                    source=snapshot_source,
                )
            except Exception as _e:
                logger.warning(f"Real equity snapshot error: {_e}")
        except Exception as exc:
            logger.warning(f"Balance cache update error: {exc}")
        # Stop-loss disabled — hold positions to expiration like demo strategy
        # try:
        #     from services.real_trader import run_stop_loss_check
        #     closed = await run_stop_loss_check(bot)
        #     if closed:
        #         logger.info(f"Stop-loss check: closed {closed} position(s)")
        # except Exception as exc:
        #     logger.error(f"Stop-loss check error: {exc}")

    async def periodic_reports_job():
        try:
            from scheduler.tasks import send_periodic_reports

            await send_periodic_reports(bot)
        except Exception as exc:
            logger.error(f"Periodic reports error: {exc}")

    async def portfolio_snapshot_job():
        try:
            from scheduler.tasks import run_portfolio_daily_snapshot

            await run_portfolio_daily_snapshot()
        except Exception as exc:
            logger.error(f"Portfolio snapshot job error: {exc}")

    async def daily_report_job():
        try:
            from scheduler.tasks import send_daily_report

            await send_daily_report(bot)
        except Exception as exc:
            logger.error(f"Daily report job error: {exc}")

    async def daily_real_report_job():
        try:
            from scheduler.tasks import send_daily_real_report
            await send_daily_real_report(bot)
        except Exception as exc:
            logger.error(f"Daily real report job error: {exc}")

    async def daily_briefing_job():
        try:
            from scheduler.tasks import send_daily_briefing
            await send_daily_briefing(bot)
        except Exception as exc:
            logger.error(f"Daily briefing job error: {exc}")

    async def ai_calibration_job():
        try:
            from scheduler.tasks import run_ai_calibration_check

            await run_ai_calibration_check(bot)
        except Exception as exc:
            logger.error(f"AI calibration job error: {exc}")

    async def skills_update_job():
        try:
            from scheduler.tasks import run_skills_update

            await run_skills_update()
        except Exception as exc:
            logger.error(f"Skills update job error: {exc}")

    async def post_trade_calibration_job():
        try:
            from scheduler.tasks import run_post_trade_calibration
            await run_post_trade_calibration(force=True)
        except Exception as exc:
            logger.error(f"Post-trade calibration job error: {exc}")

    async def city_audit_job():
        try:
            from scheduler.tasks import run_city_audit
            await run_city_audit(bot=bot)
        except Exception as exc:
            logger.error(f"City audit job error: {exc}")

    async def city_bias_update_job():
        """Refresh only enabled real-city corrections from complete weather days."""
        try:
            from data.bot_settings import get_real_allowed_cities
            from services.skills_system import update_city_biases_from_calibration

            updated = await update_city_biases_from_calibration(
                cities=set(get_real_allowed_cities())
            )
            if updated:
                logger.info(f"City bias update applied: {updated}")
        except Exception as exc:
            logger.error(f"City bias update job error: {exc}")

    async def clob_sync_job():
        try:
            from services.real_trader import sync_real_orders_from_clob, cancel_stale_open_orders, repair_cancelled_real_orders
            await repair_cancelled_real_orders()
            await sync_real_orders_from_clob()
            await cancel_stale_open_orders(max_age_minutes=60)
        except Exception as exc:
            logger.error(f"CLOB sync job error: {exc}")

    # Restore the scan cadence used by the profitable 25 Jun - 23 Jul window.
    # Exact daytime runs avoid acting on unstable overnight forecast snapshots.
    for hour, minute, job_id in (
        (8, 30, "weather_scan_0830"),
        (13, 0, "weather_scan_1300"),
        (16, 30, "weather_scan_1630"),
    ):
        scheduler.add_job(
            scan_job,
            "cron",
            hour=hour,
            minute=minute,
            id=job_id,
            coalesce=True,
            max_instances=1,
        )
    # City audit every 12 hours: auto-disable bad cities, refresh score cache
    scheduler.add_job(city_audit_job, "cron", hour="8,20", minute=45, id="city_audit")
    scheduler.add_job(
        city_bias_update_job,
        "cron",
        hour=4,
        minute=20,
        id="city_bias_update",
        coalesce=True,
        max_instances=1,
    )
    # Core maintenance jobs
    scheduler.add_job(reconciliation_job, "interval", minutes=30, id="reconciliation")
    scheduler.add_job(
        auto_redeem_job,
        "interval",
        minutes=AUTO_REDEEM_INTERVAL_MINUTES,
        id="auto_redeem",
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(clob_sync_job, "interval", minutes=10, id="clob_sync")
    scheduler.add_job(price_snapshot_job, "interval", minutes=10, id="price_snapshot")
    # Daily wallet growth report only
    scheduler.add_job(daily_real_report_job, "cron", hour=23, minute=5, id="daily_real_report")
    # DISABLED: periodic_reports, portfolio_snapshot, daily_report (demo),
    #           daily_briefing, post_trade_calibration, ai_calibration, skills_update
    scheduler.start()

    @dp.startup()
    async def _startup():
        await on_startup(bot)
        if AUTO_REDEEM_ENABLED:
            try:
                await auto_redeem_job()
                logger.info("Startup Auto Redeem check completed")
            except Exception as exc:
                logger.warning(f"Startup Auto Redeem check failed: {exc}")
        try:
            await price_snapshot_job()
            logger.info("Startup price/equity snapshot completed")
        except Exception as exc:
            logger.warning(f"Startup price/equity snapshot failed: {exc}")

    logger.info(
        "Starting Polymarket Analyzer Bot "
        "(weather scans at 08:30, 13:00 and 16:30 UTC)"
    )

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await on_shutdown(bot, scheduler)


if __name__ == "__main__":
    asyncio.run(main())
