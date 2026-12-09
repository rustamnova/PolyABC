from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from bot.keyboards import admin_main_menu_kb, main_menu_kb
from config import ADMIN_IDS
from db.database import get_pool

router = Router()


async def _upsert_user(user_id: int, username: str, first_name: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (id, username, first_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (id) DO UPDATE SET username=$2, first_name=$3
            """,
            user_id,
            username,
            first_name,
        )


def _menu_for_user(user_id: int):
    return admin_main_menu_kb() if user_id in ADMIN_IDS else main_menu_kb()


@router.message(CommandStart())
async def cmd_start(message: Message):
    user = message.from_user
    await _upsert_user(user.id, user.username or "", user.first_name or "")

    kb = _menu_for_user(user.id)

    await message.answer(
        f"💰 <b>Polymarket Weather Trader</b>\n\n"
        f"Привет, {user.first_name}!\n\n"
        f"Торгую погодными рынками Polymarket. Цель: рост реального кошелька.\n\n"
        f"<b>Меню:</b>\n"
        f"💰 Портфель — реальный счёт: позиции, статистика, история\n"
        f"🤖 AI-анализ — аналитика стратегии через LLM\n"
        f"🛠 Управление — скан, настройки (только Admin)\n\n"
        f"<i>Сканы: 05:30 / 08:30 / 13:00 / 16:30 / 20:30 UTC. Режим: London-only.</i>",
        reply_markup=kb,
        parse_mode="HTML",
    )


@router.message(Command("help"))
@router.message(F.text == "❓ Помощь")
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Справка — Polymarket Weather Trader</b>\n\n"
        "<b>Кнопки:</b>\n"
        "💰 <b>Портфель</b> — реальный счёт: позиции, статистика, история сделок\n"
        "🤖 <b>AI-анализ</b> — LLM-анализ стратегии и портфеля\n"
        "🛠 <b>Управление</b> — скан, force settle (только для Admin)\n\n"
        "<b>Стратегия:</b>\n"
        "• London-only: одна качественная BUY_NO позиция\n"
        "• Edge от 24%, размер до $3.30 с лимитом риска\n"
        "• 5 сканов: 05:30 / 08:30 / 13:00 / 16:30 / 20:30 UTC\n"
        "• Ближайшая цель: $50, затем $100",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery):
    try:
        await cb.message.delete()
    except Exception:
        await cb.message.edit_text("❌ Действие отменено")
    await cb.message.answer("Главное меню:", reply_markup=_menu_for_user(cb.from_user.id))
    await cb.answer()


@router.callback_query(F.data == "back:main")
async def cb_back_main(cb: CallbackQuery):
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.message.answer("Главное меню:", reply_markup=_menu_for_user(cb.from_user.id))
    await cb.answer()
