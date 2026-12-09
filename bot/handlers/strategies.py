"""
Strategies handler — multi-strategy demo portfolio UI.
"""
from aiogram import F, Router
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton

from config import DEMO_USER_ID
from db.database import get_pool
from db.repo.strategies_repo import get_all_strategies, get_strategy, create_strategy, update_strategy
from db.repo.portfolio_repo import get_or_create_portfolio
from bot.utils import fmt_dt

router = Router()


def _sign(v: float) -> str:
    return "+" if v >= 0 else ""


def strategies_list_kb(strategies: list) -> InlineKeyboardMarkup:
    rows = []
    for s in strategies:
        icon = "✅" if s["is_active"] else "⏸"
        rows.append([InlineKeyboardButton(
            text=f"{icon} {s['name']}",
            callback_data=f"strat:view:{s['id']}",
        )])
    rows.append([InlineKeyboardButton(text="➕ Создать стратегию", callback_data="strat:create")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="back:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def strategy_detail_kb(strategy_id: int, is_active: bool, auto_trade: bool) -> InlineKeyboardMarkup:
    active_icon = "✅" if is_active else "❌"
    trade_icon = "🤖" if auto_trade else "⏸"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Позиции", callback_data=f"strat:positions:{strategy_id}"),
            InlineKeyboardButton(text="📜 История", callback_data=f"strat:history:{strategy_id}"),
        ],
        [
            InlineKeyboardButton(text="📈 Статистика 7д", callback_data=f"strat:stats:{strategy_id}"),
            InlineKeyboardButton(text=f"{trade_icon} Авто-торговля", callback_data=f"strat:toggle_trade:{strategy_id}"),
        ],
        [InlineKeyboardButton(text=f"{active_icon} Активна", callback_data=f"strat:toggle_active:{strategy_id}")],
        [InlineKeyboardButton(text="◀️ Стратегии", callback_data="strat:list")],
    ])


async def _strategy_summary(strategy_id: int) -> str:
    pool = await get_pool()
    async with pool.acquire() as conn:
        portfolio = await conn.fetchrow(
            "SELECT * FROM portfolio WHERE user_id=$1 AND strategy_id=$2",
            DEMO_USER_ID, strategy_id
        )
        if not portfolio:
            return "Портфель не найден."
        open_count = await conn.fetchval(
            "SELECT COUNT(*) FROM paper_trades WHERE user_id=$1 AND strategy_id=$2 AND status='open'",
            DEMO_USER_ID, strategy_id
        )
        closed_total = await conn.fetchrow(
            "SELECT COUNT(*) as cnt, COALESCE(SUM(pnl),0) as total_pnl, "
            "SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) as wins "
            "FROM paper_trades WHERE user_id=$1 AND strategy_id=$2 AND status='closed'",
            DEMO_USER_ID, strategy_id
        )
        unrealized = await conn.fetchval(
            "SELECT COALESCE(SUM(size_usd),0) FROM paper_trades WHERE user_id=$1 AND strategy_id=$2 AND status='open'",
            DEMO_USER_ID, strategy_id
        )
        # Fetch open positions with latest signal price for PnL estimate
        open_positions = await conn.fetch(
            """SELECT pt.id, pt.side, pt.size_usd, pt.entry_price,
                      m.slug, m.station_name, m.market_type, m.end_date, m.title,
                      s.p_market as cur_yes_price
               FROM paper_trades pt
               LEFT JOIN markets m ON pt.market_id = m.market_id
               LEFT JOIN LATERAL (
                   SELECT p_market FROM signals
                   WHERE market_id = pt.market_id
                   ORDER BY created_at DESC LIMIT 1
               ) s ON true
               WHERE pt.status='open' AND pt.user_id=$1 AND pt.strategy_id=$2""",
            DEMO_USER_ID, strategy_id
        )

    bankroll = float(portfolio["bankroll"])
    invested = float(portfolio["invested"])
    total_pnl = float(portfolio["total_pnl"])
    wins = int(closed_total["wins"] or 0)
    total_closed = int(closed_total["cnt"] or 0)
    win_rate = wins / total_closed * 100 if total_closed > 0 else 0

    # Calculate estimated PnL per position
    pos_with_pnl = []
    for p in open_positions:
        entry = float(p["entry_price"] or 0)
        size = float(p["size_usd"] or 0)
        cur_yes = p["cur_yes_price"]
        if cur_yes is not None and entry > 0:
            cur_price = 1 - float(cur_yes) if p["side"] == "NO" else float(cur_yes)
            pnl_est = (cur_price - entry) * size / entry
        else:
            pnl_est = None
        pos_with_pnl.append({"p": p, "pnl": pnl_est})

    # Sort by PnL descending (None last)
    pos_with_pnl.sort(key=lambda x: x["pnl"] if x["pnl"] is not None else -999)
    pos_with_pnl.reverse()

    n = len(pos_with_pnl)
    n_plus = sum(1 for x in pos_with_pnl if x["pnl"] is not None and x["pnl"] > 0)
    n_minus = sum(1 for x in pos_with_pnl if x["pnl"] is not None and x["pnl"] < 0)

    from bot.utils import fmt_market_title as _fmt_title

    def _fmt_pos(x) -> str:
        p, pnl = x["p"], x["pnl"]
        slug = p["slug"] or ""
        url = f"https://polymarket.com/event/{slug}" if slug else ""
        label = _fmt_title(p["title"] or slug)
        title_html = f'<a href="{url}">{label}</a>' if url else label
        pnl_str = f"({_sign(pnl)}${pnl:.2f})" if pnl is not None else ""
        dot = "🟢" if pnl and pnl > 0 else ("🔴" if pnl and pnl < 0 else "⚪")
        return f"  {dot} {title_html} [{p['side']}] ${float(p['size_usd']):.0f} {pnl_str}".strip()

    lines = [
        f"💰 Баланс: <b>${bankroll:.2f}</b> ({_sign(total_pnl)}${total_pnl:.2f} PnL)",
        f"📜 Закрыто: <b>{total_closed}</b> сделок | WR: <b>{win_rate:.0f}%</b>",
        "",
        f"<b>Открытые позиции ({n}):</b>",
    ]
    if n <= 10:
        for x in pos_with_pnl:
            lines.append(_fmt_pos(x))
    else:
        top5 = pos_with_pnl[:5]
        bot5 = pos_with_pnl[-5:]
        lines.append(f"  📈 <i>В плюсе ({n_plus} из {n}):</i>")
        for x in top5:
            lines.append(_fmt_pos(x))
        lines.append(f"  📉 <i>В минусе ({n_minus} из {n}):</i>")
        for x in bot5:
            lines.append(_fmt_pos(x))
    return "\n".join(lines)


@router.message(F.text == "📊 Стратегии")
async def strategies_menu(message: Message):
    from bot.keyboards import main_menu_kb, admin_main_menu_kb
    from config import ADMIN_IDS
    kb = admin_main_menu_kb() if message.from_user.id in ADMIN_IDS else main_menu_kb()
    await message.answer("Функция отключена. Используй: 💰 Портфель · 🤖 AI-анализ", reply_markup=kb)
@router.callback_query(F.data == "strat:list")
async def cb_strategies_list(cq: CallbackQuery):
    strategies = await get_all_strategies()
    text = "<b>📊 Демо-стратегии</b>\n\nВыберите стратегию для просмотра или создайте новую:"
    await cq.message.edit_text(text, reply_markup=strategies_list_kb(strategies), parse_mode="HTML")
    await cq.answer()


@router.callback_query(F.data.startswith("strat:view:"))
async def cb_strategy_view(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    strat = await get_strategy(strategy_id)
    if not strat:
        await cq.answer("Стратегия не найдена", show_alert=True)
        return

    summary = await _strategy_summary(strategy_id)
    trade_badge = "🤖 Авто-торговля" if strat["auto_trade"] else "⏸ Авто-торговля отключена"
    active_badge = "✅ Активна" if strat["is_active"] else "❌ Приостановлена"

    text = (
        f"<b>{strat['name']}</b>\n\n"
        f"<i>{strat['description'] or 'Описание не задано'}</i>\n\n"
        f"{summary}\n\n"
        f"{active_badge} | {trade_badge}"
    )
    await cq.message.edit_text(
        text,
        reply_markup=strategy_detail_kb(strategy_id, strat["is_active"], strat["auto_trade"]),
        parse_mode="HTML"
    )
    await cq.answer()


@router.callback_query(F.data.startswith("strat:stats:"))
async def cb_strategy_stats(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    from services.demo_trader import get_demo_stats
    stats = await get_demo_stats(days=7, strategy_id=strategy_id)
    strat = await get_strategy(strategy_id)

    if not stats:
        await cq.answer("Нет данных", show_alert=True)
        return

    closed = stats.get("closed", [])
    wins = sum(1 for t in closed if float(t.get("pnl") or 0) > 0)
    pnl_7d = sum(float(t.get("pnl") or 0) for t in closed)
    wr = wins / len(closed) * 100 if closed else 0
    bankroll = stats.get("bankroll", 0)
    open_count = stats.get("open_count", 0)
    total_pnl = stats.get("total_pnl", 0)

    text = (
        f"<b>📈 {strat['name']} — Статистика 7д</b>\n\n"
        f"💰 Баланс: <b>${bankroll:.2f}</b>\n"
        f"📊 Открытых позиций: <b>{open_count}</b>\n"
        f"📜 Закрыто за 7д: <b>{len(closed)}</b>\n"
        f"✅ Побед: <b>{wins}</b> | ❌ Поражений: <b>{len(closed)-wins}</b>\n"
        f"🎯 Win Rate: <b>{wr:.1f}%</b>\n"
        f"💵 PnL 7д: <b>{_sign(pnl_7d)}${pnl_7d:.2f}</b>\n"
        f"💵 PnL всего: <b>{_sign(total_pnl)}${total_pnl:.2f}</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"strat:view:{strategy_id}")]
    ])
    await cq.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await cq.answer()


@router.callback_query(F.data.startswith("strat:positions:"))
async def cb_strategy_positions(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    strat = await get_strategy(strategy_id)

    pool = await get_pool()
    async with pool.acquire() as conn:
        trades = await conn.fetch(
            """SELECT t.*, m.title, m.slug, m.last_price_yes, m.last_price_no
               FROM paper_trades t JOIN markets m ON t.market_id=m.market_id
               WHERE t.user_id=$1 AND t.strategy_id=$2 AND t.status='open'
               ORDER BY t.opened_at DESC LIMIT 15""",
            DEMO_USER_ID, strategy_id
        )

    if not trades:
        text = f"<b>{strat['name']}</b>\n\n📭 Открытых позиций нет."
    else:
        lines = [f"<b>{strat['name']} — Позиции ({len(trades)})</b>\n"]
        for t in trades:
            cur = float(t["last_price_yes"] if t["side"] == "YES" else (1 - float(t["last_price_yes"] or 0.5)))
            entry = float(t["entry_price"])
            unreal = round((cur - entry) * float(t["size_usd"]) / entry, 2)
            sign = "+" if unreal >= 0 else ""
            lines.append(
                f"#{t['id']} {t['side']} ${t['size_usd']:.2f} @ {entry:.3f} "
                f"→ {cur:.3f} (<b>{sign}${unreal:.2f}</b>)\n"
                f"  {(str(t['title'] or '')[:40])}"
            )
        text = "\n".join(lines)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"strat:view:{strategy_id}")]
    ])
    await cq.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await cq.answer()


@router.callback_query(F.data.startswith("strat:history:"))
async def cb_strategy_history(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    strat = await get_strategy(strategy_id)

    pool = await get_pool()
    async with pool.acquire() as conn:
        trades = await conn.fetch(
            """SELECT t.*, m.title FROM paper_trades t JOIN markets m ON t.market_id=m.market_id
               WHERE t.user_id=$1 AND t.strategy_id=$2 AND t.status='closed'
               ORDER BY t.closed_at DESC LIMIT 15""",
            DEMO_USER_ID, strategy_id
        )

    if not trades:
        text = f"<b>{strat['name']}</b>\n\n📭 Закрытых сделок нет."
    else:
        lines = [f"<b>{strat['name']} — История ({len(trades)})</b>\n"]
        for t in trades:
            pnl = float(t["pnl"] or 0)
            icon = "✅" if pnl > 0 else "❌"
            sign = "+" if pnl >= 0 else ""
            lines.append(
                f"{icon} #{t['id']} {t['side']} ${t['size_usd']:.2f} → <b>{sign}${pnl:.2f}</b>\n"
                f"  {(str(t['title'] or '')[:40])}"
            )
        text = "\n".join(lines)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Назад", callback_data=f"strat:view:{strategy_id}")]
    ])
    await cq.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await cq.answer()


@router.callback_query(F.data.startswith("strat:toggle_active:"))
async def cb_toggle_active(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    strat = await get_strategy(strategy_id)
    new_val = not strat["is_active"]
    await update_strategy(strategy_id, is_active=new_val)
    await cq.answer(f"{'Активирована' if new_val else 'Приостановлена'}")
    # Refresh view
    strat["is_active"] = new_val
    await cb_strategy_view(cq)


@router.callback_query(F.data.startswith("strat:toggle_trade:"))
async def cb_toggle_trade(cq: CallbackQuery):
    strategy_id = int(cq.data.split(":")[2])
    strat = await get_strategy(strategy_id)
    new_val = not strat["auto_trade"]
    await update_strategy(strategy_id, auto_trade=new_val)
    await cq.answer(f"{'Авто-торговля включена' if new_val else 'Авто-торговля отключена'}")
    strat["auto_trade"] = new_val
    await cb_strategy_view(cq)


@router.callback_query(F.data == "strat:create")
async def cb_create_strategy(cq: CallbackQuery):
    from aiogram.fsm.context import FSMContext
    # Get all strategies to determine next number
    strategies = await get_all_strategies()
    n = len(strategies) + 1
    name = f"Демо Стратегия {n}"
    new_id = await create_strategy(name, "Новая стратегия — настройте параметры.")
    await cq.answer(f"✅ Создана: {name}", show_alert=True)
    # Go to new strategy view
    cq.data = f"strat:view:{new_id}"
    await cb_strategy_view(cq)
