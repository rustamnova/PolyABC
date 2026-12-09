"""AI-анализ стратегии — handlers для бота."""
from __future__ import annotations

import io
import os
from datetime import datetime, UTC

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.keyboards import ai_analysis_kb
from bot.utils import safe_truncate

router = Router()


@router.message(F.text == "🤖 AI-анализ")
async def cmd_ai_analysis(message: Message):
    await message.answer(
        "🤖 <b>AI-анализ стратегии</b>\n\n"
        "Выберите модель, портфель и период, затем нажмите <b>Запустить анализ</b>.\n"
        "AI проанализирует текущие стратегии, доходность и калибровку, "
        "выдаст краткий отчёт + полный документ с рекомендациями.",
        reply_markup=ai_analysis_kb(),
    )


@router.callback_query(F.data.startswith("ai:menu:"))
async def cb_ai_menu(call: CallbackQuery):
    parts = call.data.split(":")
    # ai:menu:model:portfolio:period
    model = parts[2] if len(parts) > 2 else "deepseek"
    portfolio = parts[3] if len(parts) > 3 else "demo"
    period = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 7
    await call.message.edit_reply_markup(reply_markup=ai_analysis_kb(model, portfolio, period))
    await call.answer()


@router.callback_query(F.data.startswith("ai:run:"))
async def cb_ai_run(call: CallbackQuery):
    parts = call.data.split(":")
    model = parts[2] if len(parts) > 2 else "deepseek"
    portfolio = parts[3] if len(parts) > 3 else "demo"
    period = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 7

    model_labels = {"deepseek": "DeepSeek", "grok": "Grok", "openai": "OpenAI"}
    label = model_labels.get(model, model.upper())

    await call.answer(f"Запускаю анализ ({label}, {period}д)...")
    await call.message.edit_text(
        f"⏳ Запускаю AI-анализ через <b>{label}</b>...\n"
        f"Портфель: {portfolio} | Период: {period}д\n\n"
        "Это может занять 30–60 секунд."
    )

    try:
        from services.strategy_reporter import build_ai_analysis_report
        brief, doc_text = await build_ai_analysis_report(
            model_name=model, portfolio=portfolio, days=period
        )
    except Exception as exc:
        await call.message.answer(
            f"❌ Ошибка при запуске AI-анализа:\n<code>{exc}</code>",
            reply_markup=ai_analysis_kb(model, portfolio, period),
        )
        return

    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M")
    filename = f"ai_analysis_{model}_{portfolio}_{period}d_{stamp}.txt"
    doc_bytes = doc_text.encode("utf-8")
    doc_file = BufferedInputFile(doc_bytes, filename=filename)

    await call.message.answer(
        safe_truncate(brief, 4000),
        parse_mode="HTML",
        reply_markup=ai_analysis_kb(model, portfolio, period),
    )
    await call.message.answer_document(
        doc_file,
        caption=f"📄 Полный AI-анализ — {label} | {period}д | {portfolio}",
    )


@router.callback_query(F.data == "ai:report")
async def cb_ai_report(call: CallbackQuery):
    await call.answer("Формирую отчёт...")
    from bot.handlers.portfolio import cmd_report
    await cmd_report(call.message)
