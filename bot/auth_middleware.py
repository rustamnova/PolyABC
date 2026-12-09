"""
Access control middleware.

Only users from ALLOWED_USER_IDS can interact with the bot.
All others get a single rejection message to avoid chat spam.
"""
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update
from loguru import logger

from config import ALLOWED_USER_IDS


class AllowlistMiddleware(BaseMiddleware):
    """Block all updates from users not in ALLOWED_USER_IDS."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not ALLOWED_USER_IDS:
            logger.error("ALLOWED_USER_IDS is empty; blocking update in private mode")
            return None

        user_id: int | None = None
        if isinstance(event, Update):
            if event.message:
                user_id = event.message.from_user.id if event.message.from_user else None
            elif event.callback_query:
                user_id = event.callback_query.from_user.id
            elif event.inline_query:
                user_id = event.inline_query.from_user.id

        if user_id is None:
            return await handler(event, data)

        if user_id in ALLOWED_USER_IDS:
            return await handler(event, data)

        logger.warning(f"Access denied for user_id={user_id}")
        if isinstance(event, Update) and event.message:
            try:
                await event.message.answer(
                    "⛔ Бот работает в приватном режиме.\n"
                    "Доступ ограничен."
                )
            except Exception:
                pass
        return None
