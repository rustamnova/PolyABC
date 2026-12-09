"""Telegram UI for read-only strategy backtesting."""
from __future__ import annotations

from datetime import UTC, datetime

from aiogram import F, Router
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.keyboards import backtest_kb
from bot.utils import safe_truncate
from services.backtest_research import PERIOD_LABELS, build_backtest_report

router = Router()


@router.message(F.text == "🧪 Бэктест")
async def cmd_backtest(message: Message):
    from bot.keyboards import main_menu_kb, admin_main_menu_kb
    from config import ADMIN_IDS
    kb = admin_main_menu_kb() if message.from_user.id in ADMIN_IDS else main_menu_kb()
    await message.answer("Функция отключена. Используй: 💰 Портфель · 🤖 AI-анализ", reply_markup=kb)
@router.callback_query(F.data.startswith("bt:menu:"))
async def cb_backtest_menu(call: CallbackQuery):
    period = call.data.split(":")[2] if len(call.data.split(":")) > 2 else "ytd"
    if period not in PERIOD_LABELS:
        period = "ytd"
    await call.message.edit_reply_markup(reply_markup=backtest_kb(period))
    await call.answer()


@router.callback_query(F.data.startswith("bt:run:"))
async def cb_backtest_run(call: CallbackQuery):
    period = call.data.split(":")[2] if len(call.data.split(":")) > 2 else "ytd"
    if period not in PERIOD_LABELS:
        period = "ytd"

    await call.answer("Запускаю replay...")
    await call.message.edit_text(
        f"⏳ Запускаю historical replay за период <b>{PERIOD_LABELS[period]}</b>...\n\n"
        "Считаю стратегии, города, edge/price buckets и drawdown."
    )

    try:
        brief, report_text, csv_text = await build_backtest_report(period)
    except Exception as exc:
        await call.message.answer(
            f"❌ Ошибка backtest-модуля:\n<code>{exc}</code>",
            reply_markup=backtest_kb(period),
        )
        return

    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M")
    txt_file = BufferedInputFile(
        report_text.encode("utf-8"),
        filename=f"backtest_report_{period}_{stamp}.txt",
    )
    csv_file = BufferedInputFile(
        csv_text.encode("utf-8"),
        filename=f"backtest_trades_current_{period}_{stamp}.csv",
    )

    await call.message.answer(
        safe_truncate(brief, 4000),
        reply_markup=backtest_kb(period),
    )
    await call.message.answer_document(
        txt_file,
        caption=f"📄 Backtest report — {PERIOD_LABELS[period]}",
    )
    await call.message.answer_document(
        csv_file,
        caption="📊 Сделки replay для Current strategy",
    )
