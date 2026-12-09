#!/usr/bin/env python3
"""Send a concise deterministic brief for the previous Moscow calendar day."""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BOT_DIR))
DAILY_DIR = BOT_DIR / "daily_analysis"


async def main() -> None:
    from aiogram import Bot
    from config import ADMIN_IDS, BOT_TOKEN
    from db.database import close_pool, init_db
    from services.daily_real_brief import (
        collect_daily_real_brief,
        previous_moscow_day,
        render_daily_real_brief,
        render_daily_real_markdown,
    )

    target_day = previous_moscow_day()
    print(
        f"[{datetime.now(timezone.utc).isoformat()}] "
        f"daily real brief starting for {target_day}",
        file=sys.stderr,
    )
    await init_db()
    try:
        data = await collect_daily_real_brief(target_day)
        message = render_daily_real_brief(data)
        DAILY_DIR.mkdir(exist_ok=True)
        report_path = DAILY_DIR / f"{target_day.isoformat()}.md"
        report_path.write_text(render_daily_real_markdown(data), encoding="utf-8")

        bot = Bot(token=BOT_TOKEN)
        try:
            for admin_id in ADMIN_IDS:
                from services.report_change_gate import send_if_changed
                await send_if_changed(bot,
                    admin_id,
                    message,
                    channel="brief",
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
        finally:
            await bot.session.close()
        print(
            f"Daily real brief change gate checked for {target_day}; report={report_path}",
            file=sys.stderr,
        )
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(main())
